"""Bounded non-blocking alert thread (pure stdlib HTTP), redaction, and UNKNOWN escalation (doc/05 §3.2)."""

from __future__ import annotations

import http.client
import json
import logging
import re
import threading
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from qp_contracts.ids import AccountId
from qp_contracts.model.ctl_views import ObsStatus, RuntimeAlertView

_LOGGER = logging.getLogger(__name__)

_SECRET_KEY_RE = re.compile(
    r"(?i)(?:password|passwd|passphrase|pwd|token|api[_-]?key|secret|authorization|cookie|credential)"
)
_LIVE_DIGIT_ACCT_RE = re.compile(r"\b\d{6,}\b")


class AlertSeverity(StrEnum):
    P0 = "P0"
    P1 = "P1"
    P2 = "P2"
    P3 = "P3"


_SEVERITY_RANK: dict[AlertSeverity, int] = {
    AlertSeverity.P0: 0,
    AlertSeverity.P1: 1,
    AlertSeverity.P2: 2,
    AlertSeverity.P3: 3,
}


def redact_value(key: str, value: Any) -> Any:
    """Mask secret-like keys and long raw numeric account identifiers before outbound webhook emission."""
    if _SECRET_KEY_RE.search(key):
        return "<REDACTED>"
    if isinstance(value, Mapping):
        return redact_payload(value)
    if isinstance(value, (list, tuple)):
        return [redact_value(key, item) for item in value]
    if isinstance(value, str):
        return _LIVE_DIGIT_ACCT_RE.sub("<REDACTED_NUM>", value)
    return value


def redact_payload(data: Mapping[str, Any]) -> dict[str, Any]:
    return {str(k): redact_value(str(k), v) for k, v in data.items()}


@dataclass(frozen=True, slots=True)
class AlertEvent:
    severity: AlertSeverity
    kind: str
    title: str
    summary: str
    ts_us: int
    account_id: AccountId | None = None
    fields: Mapping[str, Any] = field(default_factory=dict)

    def to_redacted_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity.value,
            "kind": self.kind,
            "title": redact_value("title", self.title),
            "summary": redact_value("summary", self.summary),
            "ts_us": self.ts_us,
            "account_id": self.account_id,
            "fields": redact_payload(self.fields),
        }


HttpPostFn = Callable[[str, dict[str, Any], float], None]


def stdlib_http_post(url: str, payload: dict[str, Any], timeout_s: float) -> None:
    """Pure stdlib http.client JSON POST supporting only http:// and https:// without embedded credentials."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"webhook/heartbeat URL must be http:// or https://, got {url!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL must not contain embedded credentials")
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False, allow_nan=False).encode(
        "utf-8"
    )
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": "qp-monitor-alert/1",
    }
    conn: http.client.HTTPConnection
    if parsed.scheme == "https":
        conn = http.client.HTTPSConnection(host, port, timeout=timeout_s)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout_s)
    try:
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        resp.read()
        if resp.status < 200 or resp.status >= 300:
            raise OSError(f"HTTP POST {parsed.scheme}://{host}:{port}{parsed.path} returned status {resp.status}")
    finally:
        conn.close()


@dataclass(frozen=True, slots=True)
class AlertConfig:
    webhook_url: str | None = None
    heartbeat_url: str | None = None
    max_queue_size: int = 256
    http_timeout_s: float = 3.0

    def __post_init__(self) -> None:
        if self.max_queue_size < 1:
            raise ValueError("max_queue_size must be >= 1")
        if self.http_timeout_s <= 0:
            raise ValueError("http_timeout_s must be > 0")


@dataclass(frozen=True, slots=True)
class _QueuedItem:
    channel: str  # "webhook" | "heartbeat"
    severity: AlertSeverity
    ts_us: int
    payload: dict[str, Any]


class BoundedAlertWorker:
    """Dedicated daemon thread sending redacted webhook alerts and dead-man's switch heartbeats.

    Never blocks Actor threads: when full, evicts the oldest strictly lower-severity item and
    increments per-severity drop counters; network failures are logged and isolated.
    """

    def __init__(
        self,
        config: AlertConfig,
        *,
        http_post: HttpPostFn | None = None,
    ) -> None:
        self._cfg = config
        self._post: HttpPostFn = http_post or stdlib_http_post
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._queue: list[_QueuedItem] = []
        self._dropped: dict[AlertSeverity, int] = {sev: 0 for sev in AlertSeverity}
        self._sent_webhooks: int = 0
        self._sent_heartbeats: int = 0
        self._send_errors: int = 0
        self._last_webhook_us: int | None = None
        self._last_heartbeat_us: int | None = None
        self._in_flight: int = 0
        self._stopping: bool = False
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stopping = False
            self._thread = threading.Thread(target=self._run, name="qp-monitor-alert", daemon=True)
            self._thread.start()

    def stop(self, *, timeout_s: float = 2.0) -> None:
        with self._cond:
            self._stopping = True
            self._cond.notify_all()
            thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout_s)

    def flush(self, *, timeout_s: float = 2.0) -> bool:
        """Wait until queued and in-flight alert deliveries finish (returns False on timeout)."""
        with self._cond:
            return self._cond.wait_for(lambda: not self._queue and self._in_flight == 0, timeout=timeout_s)

    def emit(self, event: AlertEvent) -> bool:
        """Non-blocking enqueue of a webhook alert; drops lowest-severity entry when full."""
        item = _QueuedItem(
            channel="webhook",
            severity=event.severity,
            ts_us=event.ts_us,
            payload=event.to_redacted_dict(),
        )
        return self._enqueue(item)

    def send_heartbeat(self, payload: Mapping[str, Any], *, ts_us: int) -> bool:
        """Non-blocking enqueue of an off-host dead-man's switch heartbeat."""
        item = _QueuedItem(
            channel="heartbeat",
            severity=AlertSeverity.P0,
            ts_us=ts_us,
            payload=redact_payload(payload),
        )
        return self._enqueue(item)

    def _enqueue(self, item: _QueuedItem) -> bool:
        with self._cond:
            if len(self._queue) < self._cfg.max_queue_size:
                self._queue.append(item)
                self._cond.notify()
                return True
            incoming_rank = _SEVERITY_RANK[item.severity]
            worst_idx = -1
            worst_rank = incoming_rank
            for idx, existing in enumerate(self._queue):
                rank = _SEVERITY_RANK[existing.severity]
                if rank > worst_rank:
                    worst_rank = rank
                    worst_idx = idx
            if worst_idx >= 0:
                evicted = self._queue.pop(worst_idx)
                self._dropped[evicted.severity] += 1
                self._queue.append(item)
                self._cond.notify()
                return True
            self._dropped[item.severity] += 1
            return False

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._stopping:
                    self._cond.wait()
                if not self._queue and self._stopping:
                    return
                # Deliver highest-severity item first (FIFO within same severity)
                best_idx = 0
                best_rank = _SEVERITY_RANK[self._queue[0].severity]
                for idx in range(1, len(self._queue)):
                    r = _SEVERITY_RANK[self._queue[idx].severity]
                    if r < best_rank:
                        best_rank = r
                        best_idx = idx
                item = self._queue.pop(best_idx)
                self._in_flight += 1

            self._deliver(item)

            with self._cond:
                self._in_flight -= 1
                if not self._queue and self._in_flight == 0:
                    self._cond.notify_all()

    def _deliver(self, item: _QueuedItem) -> None:
        url = self._cfg.heartbeat_url if item.channel == "heartbeat" else self._cfg.webhook_url
        if not url:
            return
        try:
            self._post(url, item.payload, self._cfg.http_timeout_s)
        except Exception as exc:
            _LOGGER.warning("alert delivery failed on %s: %s", item.channel, exc)
            with self._lock:
                self._send_errors += 1
            return
        with self._lock:
            if item.channel == "heartbeat":
                self._sent_heartbeats += 1
                self._last_heartbeat_us = item.ts_us
            else:
                self._sent_webhooks += 1
                self._last_webhook_us = item.ts_us

    @property
    def queue_depth(self) -> int:
        with self._lock:
            return len(self._queue)

    @property
    def dropped_counts(self) -> dict[AlertSeverity, int]:
        with self._lock:
            return dict(self._dropped)

    @property
    def total_dropped(self) -> int:
        with self._lock:
            return sum(self._dropped.values())

    @property
    def send_errors(self) -> int:
        with self._lock:
            return self._send_errors

    @property
    def sent_webhooks(self) -> int:
        with self._lock:
            return self._sent_webhooks

    @property
    def sent_heartbeats(self) -> int:
        with self._lock:
            return self._sent_heartbeats

    def runtime_alert_view(self, *, now_us: int, degraded_reason: str | None = None) -> RuntimeAlertView:
        with self._lock:
            enabled = bool(self._cfg.webhook_url or self._cfg.heartbeat_url)
            state: Any = "DISABLED" if not enabled else "OK"
            return RuntimeAlertView(
                obs=ObsStatus(state=state, sampled_us=now_us),
                queue_depth=len(self._queue),
                last_webhook_us=self._last_webhook_us,
                last_heartbeat_us=self._last_heartbeat_us,
                degraded_reason=degraded_reason[:64] if degraded_reason else None,
            )


class UnknownEscalationTracker:
    """Tracks UNKNOWN orders and emits immediate (0s), 30s, and 60s escalation alerts (doc/05 §3.2)."""

    _TIERS_US: tuple[tuple[int, AlertSeverity, str], ...] = (
        (0, AlertSeverity.P1, "UNKNOWN_IMMEDIATE"),
        (30_000_000, AlertSeverity.P0, "UNKNOWN_30S"),
        (60_000_000, AlertSeverity.P0, "UNKNOWN_60S"),
    )

    def __init__(self) -> None:
        self._first_seen: dict[tuple[AccountId, str], int] = {}
        self._emitted_tier: dict[tuple[AccountId, str], int] = {}

    def observe(self, account_id: AccountId, cid: str, *, now_us: int) -> list[AlertEvent]:
        key = (account_id, cid)
        first = self._first_seen.setdefault(key, now_us)
        elapsed = max(0, now_us - first)
        done = self._emitted_tier.get(key, -1)
        events: list[AlertEvent] = []
        for idx, (thresh_us, sev, kind) in enumerate(self._TIERS_US):
            if idx > done and elapsed >= thresh_us:
                self._emitted_tier[key] = idx
                events.append(
                    AlertEvent(
                        severity=sev,
                        kind=kind,
                        title=f"UNKNOWN order {cid}",
                        summary=f"account={account_id} cid={cid} elapsed_s={elapsed // 1_000_000}",
                        ts_us=now_us,
                        account_id=account_id,
                        fields={"cid": cid, "elapsed_us": elapsed},
                    )
                )
        return events

    def resolve(self, account_id: AccountId, cid: str) -> None:
        key = (account_id, cid)
        self._first_seen.pop(key, None)
        self._emitted_tier.pop(key, None)
