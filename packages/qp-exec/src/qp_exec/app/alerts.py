"""Bounded alert thread: event Webhook + off-box dead-man heartbeat (doc/05 §3.2).

Pure stdlib HTTP on a dedicated thread: the event loop only does a non-blocking `put`; when the queue is full
the lowest-severity entry is dropped and counted. HTTP failures are only counted, never raised. The heartbeat is
sent only while `health()` reports the loop/actors/reconciler alive; otherwise a degraded payload is sent instead
so an external monitor can tell "qp-exec stuck / reconciler dead / power loss" from "all green".
"""

from __future__ import annotations

import heapq
import http.client
import itertools
import json
import threading
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from qp_exec.app.config import AlertConfig

Severity = Literal["CRITICAL", "WARN", "INFO"]
_RANK: dict[Severity, int] = {"CRITICAL": 0, "WARN": 1, "INFO": 2}
Transport = Callable[[str, bytes, float], None]


@dataclass(frozen=True, slots=True)
class Health:
    ok: bool
    reason: str | None = None


@dataclass(slots=True)
class AlertStats:
    sent: int = 0
    failed: int = 0
    dropped: int = 0
    heartbeats_ok: int = 0
    heartbeats_degraded: int = 0
    last_webhook_us: int | None = None
    last_heartbeat_us: int | None = None
    degraded_reason: str | None = None


@dataclass(order=True, slots=True)
class _Item:
    rank: int
    seq: int
    payload: dict[str, object] = field(compare=False)


def check_http_url(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("alert URLs must be absolute http(s) URLs")
    return url


def http_post(url: str, body: bytes, timeout_s: float) -> None:
    parts = urllib.parse.urlsplit(check_http_url(url))
    conn_cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(parts.netloc, timeout=timeout_s)
    try:
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        conn.request("POST", path, body=body, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        resp.read()
        if resp.status >= 400:
            raise OSError(f"alert endpoint returned HTTP {resp.status}")
    finally:
        conn.close()


class AlertDispatcher:
    def __init__(
        self,
        config: AlertConfig,
        *,
        clock: Callable[[], int],
        health: Callable[[], Health],
        source: str,
        transport: Transport = http_post,
    ) -> None:
        self._cfg = config
        if config.webhook_url is not None:
            check_http_url(config.webhook_url)
        if config.heartbeat_url is not None:
            check_http_url(config.heartbeat_url)
        self._clock = clock
        self._health = health
        self._source = source
        self._transport = transport
        self._heap: list[_Item] = []
        self._seq = itertools.count()
        self._cond = threading.Condition()
        self._stop = False
        self.stats = AlertStats()
        self._thread: threading.Thread | None = None

    @property
    def queue_depth(self) -> int:
        with self._cond:
            return len(self._heap)

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="qp-exec-alerts", daemon=True)
            self._thread.start()

    def stop(self, timeout_s: float = 5.0) -> None:
        with self._cond:
            self._stop = True
            self._cond.notify_all()
        if self._thread is not None:
            self._thread.join(timeout_s)
            self._thread = None

    def alert(self, severity: Severity, kind: str, summary: str, **fields: object) -> bool:
        """Non-blocking enqueue; returns False when this (or a lower-severity) entry had to be dropped."""
        if self._cfg.webhook_url is None:
            return False
        payload: dict[str, object] = {
            "source": self._source,
            "severity": severity,
            "kind": kind,
            "summary": summary[:256],
            "ts_us": self._clock(),
            **{k: v for k, v in fields.items() if isinstance(v, str | int | bool) or v is None},
        }
        item = _Item(_RANK[severity], next(self._seq), payload)
        with self._cond:
            if len(self._heap) >= self._cfg.queue_max:
                worst = max(self._heap)
                if item.rank >= worst.rank:
                    self.stats.dropped += 1
                    return False
                self._heap.remove(worst)
                heapq.heapify(self._heap)
                self.stats.dropped += 1
            heapq.heappush(self._heap, item)
            self._cond.notify()
        return True

    def heartbeat_now(self) -> bool:
        """Send one dead-man heartbeat synchronously (used by the thread; exposed for tests)."""
        url = self._cfg.heartbeat_url
        if url is None:
            return False
        h = self._health()
        status = "OK" if h.ok else "DEGRADED"
        body: dict[str, object] = {"source": self._source, "ts_us": self._clock(), "status": status}
        if not h.ok:
            body["reason"] = (h.reason or "unknown")[:128]
        try:
            self._transport(url, json.dumps(body, sort_keys=True).encode("utf-8"), self._cfg.http_timeout_ms / 1000)
        except (OSError, http.client.HTTPException, ValueError):
            self.stats.failed += 1
            return False
        self.stats.last_heartbeat_us = self._clock()
        if h.ok:
            self.stats.heartbeats_ok += 1
            self.stats.degraded_reason = None
        else:
            self.stats.heartbeats_degraded += 1
            self.stats.degraded_reason = h.reason
        return True

    def _send_one(self, item: _Item) -> None:
        url = self._cfg.webhook_url
        if url is None:
            return
        try:
            body = json.dumps(item.payload, sort_keys=True).encode("utf-8")
            self._transport(url, body, self._cfg.http_timeout_ms / 1000)
        except (OSError, http.client.HTTPException, ValueError):
            self.stats.failed += 1
            return
        self.stats.sent += 1
        self.stats.last_webhook_us = self._clock()

    def _run(self) -> None:
        interval_s = self._cfg.heartbeat_interval_ms / 1000
        hb_enabled = self._cfg.heartbeat_url is not None
        next_hb = time.monotonic()
        while True:
            with self._cond:
                while not self._heap and not self._stop:
                    if not hb_enabled:
                        self._cond.wait()
                        continue
                    remaining = next_hb - time.monotonic()
                    if remaining <= 0:
                        break
                    self._cond.wait(remaining)
                if self._stop and not self._heap:
                    return
                item = heapq.heappop(self._heap) if self._heap else None
            if item is not None:
                self._send_one(item)
            if hb_enabled and time.monotonic() >= next_hb:
                self.heartbeat_now()
                next_hb = time.monotonic() + interval_s
