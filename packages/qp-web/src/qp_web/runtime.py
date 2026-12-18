"""qp-web runtime: dual qp-ctl/1 link, per-key view cache, subscriptions, platform launcher and deploy jobs."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import re
import secrets
import subprocess
import sys
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, get_args

import msgspec

from qp_contracts.ctl.actions import CtlTopic, EmptyParams, WatchParams, WatchResult
from qp_contracts.ctl.canonical import resume_preview_digest
from qp_contracts.ctl.messages import CTL_CAPABILITIES, CtlEvent, CtlWelcome
from qp_contracts.model.ctl_views import ResumePreviewView
from qp_web.ctlconn import CtlAnswer, CtlConn, CtlConnectError, CtlDisconnected, now_us
from qp_web.datafeed import InspectorClient
from qp_web.intcodec import to_wire
from qp_web.meta import Expected, WebIdentity, dec
from qp_web.offline import (
    Observed,
    StatusFile,
    process_alive,
    process_create_us,
    read_json,
    read_status,
    resolve_exec,
    write_json_atomic,
)
from qp_web.settings import SettingsStore
from qp_web.sse import SseHub
from qp_web.views import ParsedKey, Priority, parse_full_key

ALL_TOPICS: tuple[CtlTopic, ...] = get_args(CtlTopic)
SUB_GLOBAL_MAX = 256
SUB_CLIENT_MAX = 64
READ_THROUGH_KEYS_MAX = 32
READ_THROUGH_WAITERS_MAX = 32
UNSUBSCRIBED_LRU_MAX = 64
VIEW_RESULT_MAX_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class Timing:
    ping_interval_s: float = 2.0
    unresponsive_after_s: float = 5.0
    read_timeout_s: float = 2.0
    write_timeout_s: float = 10.0
    read_through_wait_s: float = 2.0
    lag_stale_s: float = 2.0
    reconnect_backoff_s: tuple[float, ...] = (0.5, 1.0, 2.0, 5.0)
    retry_backoff_s: tuple[float, ...] = (0.5, 1.0, 2.0, 5.0)
    sse_ping_s: float = 15.0
    tick_s: float = 0.05
    per_key_min_interval_s: float = 0.5
    fresh_push_min_interval_s: float = 1.0
    state_poll_s: float = 0.5
    job_poll_s: float = 1.0
    runtime_info_idle_s: float = 10.0


@dataclass(frozen=True, slots=True)
class WebConfig:
    port: int
    expected: Expected
    qp_home: Path | None = None
    ctl_host: str = "127.0.0.1"
    ctl_port: int | None = None
    capabilities: tuple[str, ...] = CTL_CAPABILITIES
    launch_command: tuple[str, ...] | None = None
    deploy_command: tuple[str, ...] | None = None
    # `qp account` prefix (account onboarding page); None -> the onboarding routes answer 501.
    account_command: tuple[str, ...] | None = None
    # `qp config` prefix (config overview and writes); None ([web].config_management = "off") -> degraded overview.
    config_command: tuple[str, ...] | None = None
    # [web].config_management as handed over by `qp up`; only "web_accept" exposes POST /api/config/accept.
    config_management: str = "off"
    timing: Timing = Timing()
    max_sse_clients: int = 4
    client_name: str = "qp-web"
    gateway_url: str | None = None

    @property
    def run_dir(self) -> Path | None:
        return None if self.qp_home is None else self.qp_home / "run"

    @property
    def jobs_dir(self) -> Path | None:
        return None if self.qp_home is None else self.qp_home / "jobs"


def mono() -> float:
    return time.monotonic()


# ---------------------------------------------------------------------------------------------- read budget


class Budget:
    """Three token buckets (P0 2/s, P1 6/s, P2 12/s = 20/s total); lower classes may borrow unused higher tokens."""

    RATES: dict[Priority, float] = {"P0": 2.0, "P1": 6.0, "P2": 12.0}
    BORROW: dict[Priority, tuple[Priority, ...]] = {"P0": ("P0",), "P1": ("P1", "P0"), "P2": ("P2", "P1", "P0")}
    READ_THROUGH_RATE = 6.0

    def __init__(self) -> None:
        self.tokens: dict[Priority, float] = dict(self.RATES)
        self.rt_tokens = self.READ_THROUGH_RATE
        self._last = mono()
        self.concurrency = asyncio.Semaphore(2)

    def _refill(self) -> None:
        now = mono()
        dt = now - self._last
        self._last = now
        for cls, rate in self.RATES.items():
            self.tokens[cls] = min(rate, self.tokens[cls] + dt * rate)
        self.rt_tokens = min(self.READ_THROUGH_RATE, self.rt_tokens + dt * self.READ_THROUGH_RATE)

    def take(self, cls: Priority, *, read_through: bool = False) -> bool:
        self._refill()
        if read_through and cls == "P2" and self.rt_tokens < 1:
            return False
        for c in self.BORROW[cls]:
            if self.tokens[c] >= 1:
                self.tokens[c] -= 1
                if read_through and cls == "P2":
                    self.rt_tokens -= 1
                return True
        return False


class TokenBucket:
    """A single token bucket outside the P0/P1/P2 read budget (cached-bar view, data inspection, data_maint writes)."""

    def __init__(self, rate: float, burst: float) -> None:
        self.rate = rate
        self.burst = burst
        self.tokens = burst
        self._last = mono()

    def take(self) -> bool:
        now = mono()
        self.tokens = min(self.burst, self.tokens + (now - self._last) * self.rate)
        self._last = now
        if self.tokens < 1:
            return False
        self.tokens -= 1
        return True

    def retry_after_s(self) -> int:
        """Whole seconds until the next token (at least 1), for a `Retry-After` header."""
        return max(1, math.ceil((1 - self.tokens) / self.rate))


DATA_QUERY_RATE = 2.0
DATA_QUERY_BURST = 4.0
DATA_INSPECT_RATE = 4.0
DATA_INSPECT_BURST = 8.0
# `data_maint` writes from this console: 6 per minute, burst 2 (refused locally with 429 E_RATE, never forwarded).
DATA_MAINT_WRITE_RATE = 6 / 60
DATA_MAINT_WRITE_BURST = 2.0


@dataclass(frozen=True, slots=True)
class DataTarget:
    feed_addr: str
    run_id: str | None


# ---------------------------------------------------------------------------------------------- qp-exec link


class ExecLink:
    """Read/watch connection plus write connection to one qp-exec instance; both must agree on identity and caps."""

    def __init__(self, cfg: WebConfig, runtime: WebRuntime) -> None:
        self.cfg = cfg
        self.rt = runtime
        self.read: CtlConn | None = None
        self.write: CtlConn | None = None
        self.attempted = False
        self.last_welcome: CtlWelcome | None = None
        self.exec_fresh_us: int | None = None
        self.reconnects = 0
        self.capabilities: frozenset[str] = frozenset()
        self._stopping = False
        self._identity_mismatch = False
        self.topic_vers: dict[str, int] = {}
        self._drop_task: asyncio.Task[None] | None = None

    @property
    def connected(self) -> bool:
        return self.read is not None and self.read.is_open and self.write is not None and self.write.is_open

    def responsive(self) -> bool:
        fresh = self.exec_fresh_us
        return fresh is not None and now_us() - fresh <= int(self.cfg.timing.unresponsive_after_s * 1_000_000)

    def is_live(self) -> bool:
        return self.connected and self.responsive()

    @property
    def welcome(self) -> CtlWelcome | None:
        return self.read.welcome if self.connected and self.read is not None else None

    def _address(self, status: StatusFile | None | str) -> tuple[str, int] | None:
        if self.cfg.ctl_port is not None:
            return self.cfg.ctl_host, self.cfg.ctl_port
        if isinstance(status, StatusFile) and status.ctl_addr:
            host, _, port = status.ctl_addr.rpartition(":")
            if host in ("127.0.0.1", "localhost") and port.isdigit():
                return "127.0.0.1", int(port)
        return None

    def _on_frame(self, ts: int) -> None:
        was_live = self.is_live()
        self.exec_fresh_us = ts
        self.rt.on_fresh(ts)
        if not was_live and self.is_live():
            self.rt.on_link_maybe_changed()

    def _mk_conn(self, name: str, *, watch: bool) -> CtlConn:
        exp = self.cfg.expected
        return CtlConn(
            client_name=name,
            expected_env=exp.env,
            expected_execution_group=exp.execution_group,
            expected_db_id=exp.db_id,
            capabilities=self.cfg.capabilities,
            on_event=self.rt.on_ctl_event if watch else None,
            on_frame=self._on_frame if watch else None,
        )

    @staticmethod
    def _ident(w: CtlWelcome) -> tuple[str, str, str, int]:
        return (w.env, w.execution_group, w.db_id, w.boot_seq)

    async def _connect_pair(self, host: str, port: int) -> None:
        read = self._mk_conn(f"{self.cfg.client_name}-r", watch=True)
        write = self._mk_conn(f"{self.cfg.client_name}-w", watch=False)
        try:
            w_read = await read.connect(host, port)
            w_write = await write.connect(host, port)
        except CtlConnectError:
            await read.aclose()
            await write.aclose()
            raise
        if self._ident(w_read) != self._ident(w_write) or read.capabilities != write.capabilities:
            self._identity_mismatch = True
            await read.aclose("identity mismatch")
            await write.aclose("identity mismatch")
            raise CtlConnectError("read and write connections disagree on identity or capabilities")
        self._identity_mismatch = False
        self.last_welcome = w_read
        self.topic_vers = {}
        try:
            ans = await read.request("watch", WatchParams(topics=ALL_TOPICS), timeout_s=self.cfg.timing.read_timeout_s)
            if ans.resp.status != "OK" or isinstance(ans.resp.result, msgspec.UnsetType):
                code = ans.resp.code.value if ans.resp.code is not None else "?"
                raise CtlConnectError(f"watch rejected: {code}")
            watched = msgspec.msgpack.decode(ans.resp.result, type=WatchResult)
        except (CtlConnectError, CtlDisconnected, TimeoutError, msgspec.DecodeError, msgspec.ValidationError) as exc:
            await read.aclose("watch failed")
            await write.aclose("watch failed")
            raise CtlConnectError(f"watch failed: {exc}") from exc
        self.topic_vers = {str(t): v for t, v in watched.topic_vers.items()}
        # The link is published (connected / live, usable for cache reads) only once the watch is established.
        self.read, self.write = read, write
        self.capabilities = read.capabilities
        self.exec_fresh_us = now_us()

    def check_event(self, event: CtlEvent) -> str:
        """'ok', 'gap' (topic_ver not exactly last+1: new cache epoch) or 'boot' (another qp-exec boot: drop link)."""
        w = self.last_welcome
        if w is None or event.boot_seq != w.boot_seq:
            return "boot"
        topic = str(event.topic)
        last = self.topic_vers.get(topic)
        self.topic_vers[topic] = event.topic_ver if last is None else max(last, event.topic_ver)
        if last is not None and event.topic_ver != last + 1:
            return "gap"
        return "ok"

    def drop(self, reason: str) -> None:
        """Abandon the current pair from inside an event callback: not live at once, reconnect re-watches."""
        self.exec_fresh_us = None
        if self._drop_task is None or self._drop_task.done():
            self._drop_task = asyncio.ensure_future(self._close_pair(reason))

    async def run(self) -> None:
        backoff = self.cfg.timing.reconnect_backoff_s
        attempt = 0
        while not self._stopping:
            status = self.rt.status_file()
            addr = self._address(status)
            if addr is None:
                self.attempted = True
                self.rt.on_link_maybe_changed()
                await asyncio.sleep(backoff[min(attempt, len(backoff) - 1)])
                attempt += 1
                continue
            try:
                await self._connect_pair(*addr)
            except (CtlConnectError, CtlDisconnected, TimeoutError):
                self.attempted = True
                self.rt.on_link_maybe_changed()
                await asyncio.sleep(backoff[min(attempt, len(backoff) - 1)])
                attempt += 1
                continue
            attempt = 0
            self.attempted = True
            if self.reconnects or self.rt.cache.epoch:
                self.reconnects += 1
            self.rt.on_connected()
            try:
                await self._ping_until_closed()
            finally:
                await self._close_pair()
                self.rt.on_disconnected()

    async def _ping_until_closed(self) -> None:
        assert self.read is not None and self.write is not None  # noqa: S101 - set by _connect_pair
        read, write = self.read, self.write
        while not self._stopping and read.is_open and write.is_open:
            sleeper = asyncio.ensure_future(asyncio.sleep(self.cfg.timing.ping_interval_s))
            closed_r = asyncio.ensure_future(read.closed.wait())
            closed_w = asyncio.ensure_future(write.closed.wait())
            await asyncio.wait({sleeper, closed_r, closed_w}, return_when=asyncio.FIRST_COMPLETED)
            for t in (sleeper, closed_r, closed_w):
                t.cancel()
            if read.closed.is_set() or write.closed.is_set():
                break
            self.rt.budget.take("P0")
            with contextlib.suppress(CtlDisconnected, TimeoutError):
                await read.request("ping", EmptyParams(), timeout_s=self.cfg.timing.ping_interval_s)

    async def _close_pair(self, reason: str = "reconnect") -> None:
        for conn in (self.read, self.write):
            if conn is not None:
                await conn.aclose(reason)
        self.read = self.write = None
        self.capabilities = frozenset()

    async def stop(self) -> None:
        self._stopping = True
        if self._drop_task is not None:
            await self._drop_task
        await self._close_pair()


# ---------------------------------------------------------------------------------------------- cache


class ViewError(Exception):
    def __init__(
        self, status: int, code: str, *, retry_after: int | None = None, capability: str | None = None
    ) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.retry_after = retry_after
        self.capability = capability


@dataclass
class Entry:
    parsed: ParsedKey
    data: bytes | None = None
    ver: int | None = None
    as_of_us: int | None = None
    as_of_src: str = "exec_frame"
    stale: bool = True
    stale_reason: str | None = "EXEC_LINK"
    dirty: bool = True
    dirty_since: float = field(default_factory=mono)
    in_flight: bool = False
    again: bool = False
    last_read: float = float("-inf")
    last_ok: float = float("-inf")
    fails: int = 0
    read_seq: int = 0
    committed_seq: int = 0
    next_retry: float = 0.0
    subs: int = 0
    pinned: bool = False
    read_through: bool = False
    last_access: float = field(default_factory=mono)
    waiters: list[asyncio.Future[None]] = field(default_factory=list)

    @property
    def key(self) -> str:
        return self.parsed.key


class ViewCache:
    def __init__(self, runtime: WebRuntime) -> None:
        self.rt = runtime
        self.epoch = 0
        self._ver = 0
        self.entries: dict[str, Entry] = {}
        self._lru: OrderedDict[str, None] = OrderedDict()
        self.read_through_waiters = 0
        self.timing = runtime.cfg.timing

    # ---------------- bookkeeping
    def entry(self, parsed: ParsedKey) -> Entry:
        e = self.entries.get(parsed.key)
        if e is None:
            e = Entry(parsed=parsed, pinned=parsed.key == "runtime_info")
            self.entries[parsed.key] = e
        e.last_access = mono()
        self._touch(e)
        return e

    def _touch(self, e: Entry) -> None:
        if e.subs > 0 or e.pinned:
            self._lru.pop(e.key, None)
            return
        self._lru[e.key] = None
        self._lru.move_to_end(e.key)
        while len(self._lru) > UNSUBSCRIBED_LRU_MAX:
            old, _ = self._lru.popitem(last=False)
            victim = self.entries.get(old)
            if victim is not None and victim.subs == 0 and not victim.pinned and not victim.in_flight:
                self.entries.pop(old, None)

    def subscribed_keys(self) -> set[str]:
        return {k for k, e in self.entries.items() if e.subs > 0}

    def effective_stale(self, e: Entry) -> tuple[bool, str | None]:
        if not self.rt.link.is_live():
            return True, "EXEC_LINK"
        return e.stale, e.stale_reason if e.stale else None

    def meta(self, e: Entry) -> dict[str, Any]:
        stale, reason = self.effective_stale(e)
        age = None if e.as_of_us is None else max(0, (now_us() - e.as_of_us) // 1000)
        boot = self.rt.link.last_welcome.boot_seq if self.rt.link.last_welcome else None
        return {
            "key": e.key,
            "web_instance": self.rt.ident.web_instance,
            "cache_epoch": dec(self.epoch),
            "boot_seq": None if boot is None else dec(boot),
            "ver": None if e.ver is None else dec(e.ver),
            "as_of_us": None if e.as_of_us is None else dec(e.as_of_us),
            "as_of_src": e.as_of_src,
            "age_ms": None if age is None else dec(age),
            "stale": stale,
            "stale_reason": reason,
        }

    def etag(self, e: Entry) -> str:
        import hashlib

        stale, _ = self.effective_stale(e)
        raw = f"{self.rt.ident.web_instance}|{self.epoch}|{e.key}|{e.ver}|{int(stale)}"
        return '"' + hashlib.sha256(raw.encode()).hexdigest()[:32] + '"'

    # ---------------- lifecycle
    def reset(self) -> None:
        """New cache epoch: every entry is dirty and stale; data is kept only until it is re-read."""
        self.epoch += 1
        for e in list(self.entries.values()):
            if e.subs == 0 and not e.pinned:
                self.entries.pop(e.key, None)
                self._lru.pop(e.key, None)
                continue
            e.dirty = True
            e.dirty_since = mono()
            e.stale = True
            e.stale_reason = "EXEC_LINK"
            e.data = None
            e.ver = None
            e.as_of_us = None
            e.fails = 0
            e.next_retry = 0.0

    def mark_all_stale(self) -> None:
        """Link lost or unresponsive: every entry is stale and must be re-read once the link is live again."""
        for e in self.entries.values():
            e.stale = True
            e.stale_reason = "EXEC_LINK"
            self._mark_dirty(e)

    def invalidate_topic(self, topic: str) -> None:
        for e in list(self.entries.values()):
            if topic not in e.parsed.spec.topics:
                continue
            if e.subs == 0 and not e.pinned:
                self.entries.pop(e.key, None)
                self._lru.pop(e.key, None)
                continue
            self._mark_dirty(e)

    def _mark_dirty(self, e: Entry) -> None:
        if e.in_flight:
            e.again = True
        if not e.dirty:
            e.dirty = True
            e.dirty_since = mono()

    # ---------------- subscriptions
    def subscribe(self, key: str) -> Entry:
        e = self.entry(parse_full_key(key))
        e.subs += 1
        self._lru.pop(e.key, None)
        return e

    def unsubscribe(self, key: str) -> None:
        e = self.entries.get(key)
        if e is None:
            return
        e.subs = max(0, e.subs - 1)
        if e.subs == 0 and not e.pinned:
            self._touch(e)

    # ---------------- reads
    def _begin(self, e: Entry) -> int:
        e.read_seq += 1
        return e.read_seq

    def _commit(self, e: Entry, answer: CtlAnswer, epoch: int, seq: int) -> msgspec.Struct | None:
        """Decode and publish one answer; an answer to an older read than the last published one is dropped."""
        if epoch != self.epoch or seq <= e.committed_seq:
            return None
        resp = answer.resp
        if resp.status != "OK" or isinstance(resp.result, msgspec.UnsetType):
            self._fail(e, "READ_FAILED", seq)
            return None
        try:
            result = msgspec.msgpack.decode(resp.result, type=e.parsed.spec.result_type)
        except (msgspec.DecodeError, msgspec.ValidationError):
            self._fail(e, "DECODE_ERROR", seq)
            return None
        if isinstance(result, ResumePreviewView) and resume_preview_digest(result) != result.evidence_digest:
            self._fail(e, "DIGEST_MISMATCH", seq)
            return None
        body = json.dumps(to_wire(result), separators=(",", ":"), ensure_ascii=False, sort_keys=True).encode()
        if len(body) > VIEW_RESULT_MAX_BYTES:
            self._fail(e, "TOO_LARGE", seq)
            return None
        e.committed_seq = seq
        if body != e.data:
            self._ver += 1
            e.ver = self._ver
            e.data = body
        now = now_us()
        if answer.ts_us is None or answer.ts_us > now + 1_000_000:
            e.as_of_us, e.as_of_src = now, "web_recv"
        else:
            e.as_of_us, e.as_of_src = answer.ts_us, "exec_frame"
        e.stale, e.stale_reason = False, None
        e.last_ok = mono()
        e.fails = 0
        e.dirty = e.again
        e.again = False
        if e.dirty:
            e.dirty_since = mono()
        assert e.ver is not None  # noqa: S101 - set above on first success
        self.rt.hub.upd(e.key, e.ver, self.epoch)
        return result

    def _fail(self, e: Entry, reason: str, seq: int | None = None) -> None:
        if seq is not None and seq < e.committed_seq:
            return
        was_stale = e.stale
        e.stale, e.stale_reason = True, reason
        e.dirty = True
        backoff = self.timing.retry_backoff_s
        e.next_retry = mono() + backoff[min(e.fails, len(backoff) - 1)]
        e.fails += 1
        if not was_stale:
            self.rt.hub.stale([e.key])

    async def _read(self, e: Entry, *, read_through: bool = False) -> None:
        link = self.rt.link
        e.in_flight = True
        e.again = False
        e.last_read = mono()
        epoch = self.epoch
        seq = self._begin(e)
        try:
            async with self.rt.budget.concurrency:
                conn = link.read
                if conn is None or not conn.is_open:
                    raise CtlDisconnected("no read connection")
                answer = await conn.request(e.parsed.spec.name, e.parsed.params, timeout_s=self.timing.read_timeout_s)
            self._commit(e, answer, epoch, seq)
        except (CtlDisconnected, TimeoutError):
            if epoch == self.epoch:
                self._fail(e, "READ_FAILED", seq)
        finally:
            e.in_flight = False
            for w in e.waiters:
                if not w.done():
                    w.set_result(None)
            e.waiters.clear()
            if read_through:
                e.read_through = False

    def _due(self, e: Entry, now: float) -> bool:
        if e.in_flight or now < e.next_retry or now - e.last_read < self.timing.per_key_min_interval_s:
            return False
        if e.dirty:
            return True
        timer = e.parsed.spec.timer_s
        if e.pinned and not self.rt.hub.clients:
            timer = self.timing.runtime_info_idle_s
        return timer is not None and now - e.last_read >= timer

    def tick(self) -> None:
        if not self.rt.link.is_live():
            return
        now = mono()
        lagging: list[str] = []
        due = [
            e
            for e in self.entries.values()
            if (e.subs > 0 or e.pinned) and self._due(e, now) and self._cap_missing(e.parsed) is None
        ]
        order = {"P0": 0, "P1": 1, "P2": 2}
        due.sort(key=lambda x: (order[x.parsed.spec.priority], x.dirty_since))
        for e in due:
            if self.rt.budget.take(e.parsed.spec.priority):
                asyncio.ensure_future(self._read(e))
        for e in self.entries.values():
            if e.subs > 0 and e.dirty and not e.stale and now - e.dirty_since > self.timing.lag_stale_s:
                e.stale, e.stale_reason = True, "LAGGING"
                lagging.append(e.key)
        if lagging:
            self.rt.hub.stale(lagging)

    def _cap_missing(self, parsed: ParsedKey) -> str | None:
        cap = parsed.required_capability
        return cap if cap is not None and cap not in self.rt.link.capabilities else None

    def _check_cap(self, parsed: ParsedKey) -> None:
        cap = self._cap_missing(parsed)
        if cap is not None:
            raise ViewError(503, "E_CAPABILITY", capability=cap)

    async def read_through(self, parsed: ParsedKey) -> Entry:
        e = self.entry(parsed)
        if not self.rt.link.is_live():
            if e.data is not None:
                return e
            raise ViewError(503, "E_EXEC_UNAVAILABLE")
        self._check_cap(parsed)
        if not e.dirty and e.data is not None and not e.stale and not self._expired(e):
            return e
        if self.read_through_waiters >= READ_THROUGH_WAITERS_MAX:
            raise ViewError(503, "E_VIEW_PENDING", retry_after=1)
        inflight_rt = sum(1 for x in self.entries.values() if x.read_through)
        if not e.in_flight:
            if inflight_rt >= READ_THROUGH_KEYS_MAX:
                raise ViewError(503, "E_VIEW_PENDING", retry_after=1)
            if self.rt.budget.take(parsed.spec.priority, read_through=True):
                e.read_through = True
                asyncio.ensure_future(self._read(e, read_through=True))
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        e.waiters.append(fut)
        self.read_through_waiters += 1
        try:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(fut), self.timing.read_through_wait_s)
        finally:
            self.read_through_waiters -= 1
            if fut in e.waiters:
                e.waiters.remove(fut)
        if e.data is None:
            raise ViewError(503, "E_VIEW_PENDING", retry_after=1)
        if (e.dirty or self._expired(e)) and not e.stale:
            e.stale, e.stale_reason = True, "LAGGING"
        return e

    def _expired(self, e: Entry) -> bool:
        """Timer views (no change events) are only current for timer_s after the last successful read."""
        timer = e.parsed.spec.timer_s
        return timer is not None and mono() - e.last_ok >= timer

    async def fresh_read(self, parsed: ParsedKey) -> tuple[Entry, msgspec.Struct]:
        """Bypass the cache (resume_preview confirmation): one new qp-exec read, not joined with in-flight reads."""
        link = self.rt.link
        if not link.is_live() or link.read is None:
            raise ViewError(503, "E_EXEC_UNAVAILABLE")
        self._check_cap(parsed)
        if not self.rt.budget.take("P1"):
            raise ViewError(503, "E_VIEW_PENDING", retry_after=1)
        e = self.entry(parsed)
        epoch = self.epoch
        seq = self._begin(e)
        try:
            answer = await link.read.request(parsed.spec.name, parsed.params, timeout_s=self.timing.read_through_wait_s)
        except (CtlDisconnected, TimeoutError) as exc:
            raise ViewError(503, "E_VIEW_PENDING", retry_after=1) from exc
        if answer.resp.status != "OK" or isinstance(answer.resp.result, msgspec.UnsetType):
            code = answer.resp.code.value if answer.resp.code is not None else "E_INTERNAL"
            raise ViewError(409, code)
        result = self._commit(e, answer, epoch, seq)
        if result is None:
            if e.stale_reason == "DECODE_ERROR":
                raise ViewError(502, "E_EXEC_BAD_RESULT")
            if e.stale_reason == "DIGEST_MISMATCH":
                raise ViewError(502, "E_DIGEST_MISMATCH")
            raise ViewError(503, "E_VIEW_PENDING", retry_after=1)
        return e, result


# ---------------------------------------------------------------------------------------------- subscriptions


@dataclass
class ClientSubs:
    rev: int = -1
    keys: frozenset[str] = frozenset()
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class SubError(Exception):
    def __init__(self, status: int, code: str, detail: str | None = None) -> None:
        super().__init__(code)
        self.status, self.code, self.detail = status, code, detail


# ---------------------------------------------------------------------------------------------- launcher & jobs


LAUNCH_KEY_ENV = "QP_LAUNCH_KEY"  # qp_cli.bootrefusal.LAUNCH_KEY_ENV
LAUNCH_LOG = "qp-web-launch.log"


def latest_launch_attempt(rec: Any) -> dict[str, Any] | None:
    """Newest attempt of run/launch.json (`{"attempts": [...]}`, written by `qp up`); a legacy flat record as is."""
    if not isinstance(rec, dict):
        return None
    attempts = rec.get("attempts")
    if isinstance(attempts, list):
        items = [a for a in attempts if isinstance(a, dict)]
        return items[-1] if items else None
    return rec if "launch_key" in rec else None


class Launcher:
    """"Start platform": runs the operator-configured launch command (with `web_accept`: `qp up --no-web --wait 0`,
    which owns run/launch.lock, run/launch.json and the qp-exec log). qp-web never writes run/launch.json; the command's
    own output goes to logs/qp-web-launch.log and the launch key reaches qp-exec as QP_LAUNCH_KEY."""

    def __init__(self, runtime: WebRuntime) -> None:
        self.rt = runtime
        self.proc: subprocess.Popen[bytes] | None = None
        self.lock = asyncio.Lock()
        self.spawned: dict[str, Any] | None = None

    @property
    def path(self) -> Path | None:
        rd = self.rt.cfg.run_dir
        return None if rd is None else rd / "launch.json"

    def record(self) -> dict[str, Any] | None:
        if self.spawned is not None:
            return self.spawned
        p = self.path
        latest = None if p is None else latest_launch_attempt(read_json(p))
        if latest is None:
            return None
        started = latest.get("started_us", latest.get("requested_us"))
        return {"launch_key": latest.get("launch_key"), "started_us": started, "pid": latest.get("pid")}

    @property
    def in_flight(self) -> bool:
        if self.proc is None:
            return False
        if self.proc.poll() is not None:
            self._persist_exit()
            return False
        return not self.rt.link.connected

    def _persist_exit(self) -> None:
        if self.spawned is not None and self.proc is not None and "exit_code" not in self.spawned:
            self.spawned["exit_code"] = self.proc.returncode

    def payload(self, last_known: dict[str, Any] | None) -> dict[str, Any] | None:
        rec = self.record()
        if rec is None:
            return None
        known = self.proc is not None and self.proc.poll() is not None and rec.get("pid") == self.proc.pid
        started = rec.get("started_us")
        sampled = None if last_known is None else last_known.get("sampled_us")
        newer = (
            isinstance(started, int)
            and not self.rt.link.connected
            and (sampled is None or (isinstance(sampled, int) and started > sampled))
        )
        key = str(rec.get("launch_key", ""))
        pid = rec.get("pid")
        return {
            "launch_key_tail": key[-6:],
            "started_us": None if not isinstance(started, int) else dec(started),
            "in_flight": self.in_flight,
            "pid": None if not isinstance(pid, int) else dec(pid),
            "exit_code_known": known,
            "exit_code": dec(self.proc.returncode) if known and self.proc is not None else None,
            "newer_than_status": bool(newer),
        }

    def spawn(self, launch_key: str) -> dict[str, Any]:
        cmd = self.rt.cfg.launch_command
        home = self.rt.cfg.qp_home
        if cmd is None or home is None:
            raise SubError(501, "E_LAUNCH_UNCONFIGURED")
        log_path = home / "logs" / LAUNCH_LOG
        log_path.parent.mkdir(parents=True, exist_ok=True)
        kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stderr": subprocess.STDOUT,
            "close_fds": True,
            "env": {**os.environ, LAUNCH_KEY_ENV: launch_key},
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        with open(log_path, "ab") as log:
            self.proc = subprocess.Popen(list(cmd), stdout=log, **kwargs)  # noqa: S603 - fixed argv, no shell
        self.spawned = {"launch_key": launch_key, "started_us": now_us(), "pid": self.proc.pid, "result": "SPAWNED"}
        return self.spawned


TERMINAL_JOB_STATES = frozenset({"SUCCEEDED", "FAILED", "CANCELLED", "ABANDONED"})

# ------------------------------------------------------------------ deploy tool argv (`qp deploy ...`)
# `deploy_command` is the operator-configured `qp deploy` prefix, e.g. ["qp", "deploy", "--config", "/srv/qp.toml"];
# every argv below is an exact `qp deploy` subcommand (qp_cli/commands/deploy.py), never a made-up flag.

DEPLOY_TOOLS: tuple[str, ...] = ("catalog", "envs", "check-params")
BUILD_MODES: tuple[str, ...] = ("online", "offline")
TOOL_REFUSED_EXIT = 5  # qp_cli.exitcodes.REFUSED: check-params ran and printed {"ok": false, ...}
TOOL_FAILED_EXIT = 1  # qp_cli.exitcodes.FAILED: job-status of an unknown job / cancel that could not be requested
JOB_TOOL_TIMEOUT_S = 10.0
_JOB_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")  # qp_cli.deploy.jobs.JOB_ID_RE ∩ qp-web job ids
_TOOL_ARG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_WHEEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+!-]{0,199}\.whl")


def build_env_argv(request: dict[str, Any], job_id: str) -> list[str]:
    """`deploy build-env --wheel W --job-id J [--mode M]`; raises ValueError(field) on a bad request."""
    wheel = request.get("wheel")
    if not isinstance(wheel, str) or _WHEEL_NAME.fullmatch(wheel) is None:
        raise ValueError("wheel")
    if not _safe_id(job_id) or not job_id[0].isalnum():
        raise ValueError("job_id")
    argv = ["build-env", "--wheel", wheel, "--job-id", job_id]
    mode = request.get("mode")
    if mode is not None:
        if mode not in BUILD_MODES:
            raise ValueError("mode")
        argv += ["--mode", mode]
    return argv


def tool_argv(tool: str, **params: Any) -> list[str]:
    """Read-only tool argv: catalog -> `list`, envs -> `gc --list`, check-params -> `check-params ...`."""
    if tool == "catalog":
        return ["list"]
    if tool == "envs":
        return ["gc", "--list"]
    if tool == "check-params":
        env_id, entry_point, params_file = params.get("env_id"), params.get("entry_point"), params.get("params_file")
        if not isinstance(env_id, str) or _TOOL_ARG_RE.fullmatch(env_id) is None:
            raise ValueError("env_id")
        if not isinstance(entry_point, str) or _TOOL_ARG_RE.fullmatch(entry_point) is None:
            raise ValueError("entry_point")
        if not isinstance(params_file, Path):
            raise ValueError("params_file")
        return ["check-params", "--env-id", env_id, "--entry-point", entry_point, "--params-file", str(params_file)]
    raise KeyError(tool)


def job_argv(sub: str, job_id: str) -> list[str]:
    """`deploy job-status --job-id J` / `deploy cancel --job-id J`; raises ValueError("job_id") on a bad id."""
    if sub not in ("job-status", "cancel"):
        raise KeyError(sub)
    if _JOB_ID_RE.fullmatch(job_id) is None:
        raise ValueError("job_id")
    return [sub, "--job-id", job_id]


# Detached children (deploy tool runs) outlive any request; keep them referenced (by job id) and reap them when done.
_DETACHED: dict[str, subprocess.Popen[bytes]] = {}


def _reap_detached() -> None:
    for job_id, proc in list(_DETACHED.items()):
        if proc.poll() is not None:
            del _DETACHED[job_id]


class JobStore:
    """Deploy jobs live on disk; qp-web keeps no job state in memory.

    The tool owns `<qp_home>/jobs/<id>/state.json + log.txt` and creates that directory itself (it refuses an
    existing one). qp-web only records its own launch in `<qp_home>/jobs/.web/<id>.json` (+ the tool's stderr in
    `<id>.log`) so a run that fails before the tool records anything (unknown wheel, no host wheels) is still visible.
    """

    LAUNCH_DIR = ".web"

    def __init__(self, runtime: WebRuntime) -> None:
        self.rt = runtime
        self._seen: dict[str, tuple[int, ...]] = {}

    @property
    def root(self) -> Path | None:
        return self.rt.cfg.jobs_dir

    def _launch_path(self, root: Path, job_id: str) -> Path:
        return root / self.LAUNCH_DIR / f"{job_id}.json"

    def _launch_state(self, root: Path, job_id: str) -> dict[str, Any] | None:
        path = self._launch_path(root, job_id)
        rec = read_json(path)
        if rec is None or rec.get("state") != "PENDING":
            return rec
        proc = _DETACHED.get(job_id)
        if proc is not None:
            code = proc.poll()
            if code is None:
                return rec
            rec.update(state="FAILED", exit_code=code)
        elif process_alive(rec.get("pid"), rec.get("proc_create_us")) is False:
            rec["state"] = "ABANDONED"
        else:
            return rec
        if read_json(root / job_id / "state.json") is None:
            write_json_atomic(path, rec)
        return rec

    def _state(self, root: Path, job_id: str) -> dict[str, Any] | None:
        st = read_json(root / job_id / "state.json")
        if st is None:
            st = self._launch_state(root, job_id)
            if st is None:
                return None
        else:
            st = {**(read_json(self._launch_path(root, job_id)) or {}), **st}
            st.setdefault("created_us", st.get("started_us"))
            state = st.get("state")
            if state not in TERMINAL_JOB_STATES:
                pid, create = st.get("pid"), st.get("proc_create_us")
                if isinstance(pid, int) and isinstance(create, int) and process_alive(pid, create) is False:
                    st["state"] = "ABANDONED"
        st["job_id"] = job_id
        st["cancel_requested"] = (root / job_id / "cancel").exists()
        return st

    def _job_ids(self, root: Path) -> set[str]:
        ids = {d.name for d in root.iterdir() if d.is_dir() and _safe_id(d.name)}
        launches = root / self.LAUNCH_DIR
        if launches.is_dir():
            ids |= {f.stem for f in launches.glob("*.json") if _safe_id(f.stem)}
        return ids

    # Listing and change polling stay file-based: `qp deploy` has no list command (only per-job job-status).
    def list_jobs(self) -> list[dict[str, Any]]:
        root = self.root
        if root is None or not root.is_dir():
            return []
        jobs = [s for j in sorted(self._job_ids(root)) if (s := self._state(root, j)) is not None]
        jobs.sort(key=lambda s: int(s.get("created_us") or 0), reverse=True)
        return jobs[:50]

    async def get(self, job_id: str) -> dict[str, Any] | None:
        """One job via `qp deploy job-status`, merged with qp-web's launch record and log tail."""
        root, cmd = self.root, self.rt.cfg.deploy_command
        if root is None or _JOB_ID_RE.fullmatch(job_id) is None:
            return None
        if cmd is None:
            st = self._state(root, job_id)  # no tool configured: read the tool-owned files directly
        else:
            rc, out, err = await exec_tool(cmd, job_argv("job-status", job_id), timeout_s=JOB_TOOL_TIMEOUT_S)
            if rc == TOOL_FAILED_EXIT:
                st = self._launch_state(root, job_id)  # unknown to the tool: only qp-web's launch record (if any)
            elif rc != 0:
                raise SubError(502, "E_TOOL_FAILED", _fail_detail(rc, err))
            else:
                try:
                    tool = parse_tool_output(out)
                except ValueError as exc:
                    raise SubError(502, "E_TOOL_OUTPUT") from exc
                if not isinstance(tool, dict):
                    raise SubError(502, "E_TOOL_OUTPUT")
                st = {**(read_json(self._launch_path(root, job_id)) or {}), **tool}
                st.setdefault("created_us", st.get("started_us"))
        if st is None:
            return None
        st["job_id"] = job_id
        st["cancel_requested"] = (root / job_id / "cancel").exists()
        for log in (root / job_id / "log.txt", root / self.LAUNCH_DIR / f"{job_id}.log"):
            if log.is_file() and log.stat().st_size > 0:
                st["log_tail"] = log.read_bytes()[-16384:].decode("utf-8", errors="replace")
                break
        return st

    def create(self, kind: str, request: dict[str, Any]) -> dict[str, Any]:
        root, cmd = self.root, self.rt.cfg.deploy_command
        if root is None or cmd is None:
            raise SubError(501, "E_DEPLOY_UNCONFIGURED")
        if kind != "build-env":
            raise SubError(400, "E_INVALID_BODY")
        job_id = f"{now_us()}-{secrets.token_hex(4)}"
        try:
            argv = build_env_argv(request, job_id)
        except ValueError as exc:
            raise SubError(400, "E_INVALID_PARAMS", str(exc)) from exc
        launches = root / self.LAUNCH_DIR
        launches.mkdir(parents=True, exist_ok=True)
        kwargs: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "close_fds": True}
        if sys.platform == "win32":
            kwargs["creationflags"] = 0x00000008 | 0x00000200
        else:
            kwargs["start_new_session"] = True
        created = now_us()
        with (launches / f"{job_id}.log").open("ab") as log:
            kwargs["stderr"] = log
            proc = subprocess.Popen([*cmd, *argv], **kwargs)  # noqa: S603 - fixed argv
        _DETACHED[job_id] = proc
        state = {
            "job_id": job_id,
            "kind": kind,
            "state": "PENDING",
            "created_us": created,
            "pid": proc.pid,
            "proc_create_us": process_create_us(proc.pid),
            "request": {k: request[k] for k in ("wheel", "mode") if k in request},
        }
        write_json_atomic(self._launch_path(root, job_id), state)
        _reap_detached()
        return state

    async def cancel(self, job_id: str) -> bool:
        """`qp deploy cancel --job-id J` (the tool drops the cancel marker); False = not cancelled."""
        cmd = self.rt.cfg.deploy_command
        if cmd is None:
            raise SubError(501, "E_DEPLOY_UNCONFIGURED")
        if self.root is None or _JOB_ID_RE.fullmatch(job_id) is None:
            return False
        rc, out, _err = await exec_tool(cmd, job_argv("cancel", job_id), timeout_s=JOB_TOOL_TIMEOUT_S)
        if rc != 0:
            return False
        try:
            res = parse_tool_output(out)
        except ValueError:
            return False
        return isinstance(res, dict) and res.get("job_id") == job_id and res.get("cancel_requested") is True

    def poll_changes(self) -> list[dict[str, Any]]:
        root = self.root
        if root is not None:
            for job_id, proc in list(_DETACHED.items()):
                if proc.poll() is not None:
                    self._launch_state(root, job_id)  # persists FAILED when the tool exited before recording
        _reap_detached()
        if root is None or not root.is_dir():
            return []
        changed: list[dict[str, Any]] = []
        for job_id in self._job_ids(root):
            sig: list[int] = []
            for f in (root / job_id / "state.json", self._launch_path(root, job_id)):
                try:
                    stt = f.stat()
                except OSError:
                    sig += [0, 0]
                    continue
                sig += [stt.st_mtime_ns, stt.st_size]
            key = tuple(sig)
            if self._seen.get(job_id) != key:
                self._seen[job_id] = key
                st = self._state(root, job_id)
                if st is not None:
                    changed.append(st)
        return changed


def _safe_id(job_id: str) -> bool:
    return 0 < len(job_id) <= 64 and all(c.isalnum() or c in "-_" for c in job_id)


def parse_tool_output(out: bytes) -> Any:
    """`qp deploy` prints exactly one JSON document per run as the last stdout line (qp_cli.output.emit)."""
    lines = [ln for ln in out.decode("utf-8", errors="replace").splitlines() if ln.strip()]
    if not lines:
        raise ValueError("no output")
    return json.loads(lines[-1])


async def exec_tool(
    cmd: tuple[str, ...], args: list[str], *, timeout_s: float, stdin_data: bytes | None = None
) -> tuple[int, bytes, bytes]:
    """Run `[*cmd, *args]` without blocking the event loop; (returncode, stdout, stderr)."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        *args,
        stdin=asyncio.subprocess.DEVNULL if stdin_data is None else asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin_data), timeout_s)
    except TimeoutError as exc:
        proc.kill()
        await proc.wait()
        raise SubError(504, "E_TOOL_TIMEOUT") from exc
    return proc.returncode if proc.returncode is not None else -1, out, err


def _fail_detail(rc: int, err: bytes) -> str:
    tail = err.decode("utf-8", errors="replace").strip().splitlines()[-1:] or [""]
    return f"exit {rc}: {tail[0][:200]}".rstrip(": ")


async def run_tool(
    cmd: tuple[str, ...],
    args: list[str],
    *,
    ok_codes: tuple[int, ...] = (0,),
    timeout_s: float = 30.0,
    stdin_data: bytes | None = None,
) -> Any:
    rc, out, err = await exec_tool(cmd, args, timeout_s=timeout_s, stdin_data=stdin_data)
    if rc not in ok_codes:
        raise SubError(502, "E_TOOL_FAILED", _fail_detail(rc, err))
    try:
        return parse_tool_output(out)
    except ValueError as exc:
        raise SubError(502, "E_TOOL_OUTPUT") from exc


# ---------------------------------------------------------------------------------------------- runtime


class WebRuntime:
    def __init__(self, cfg: WebConfig, ident: WebIdentity) -> None:
        self.cfg = cfg
        self.ident = ident
        self.budget = Budget()
        self.hub = SseHub(
            max_clients=cfg.max_sse_clients,
            ping_interval_s=cfg.timing.sse_ping_s,
            hello=self.hello,
            ping=self.ping_payload,
            on_disconnect=self._client_gone,
        )
        self.link = ExecLink(cfg, self)
        self.cache = ViewCache(self)
        self.subs: dict[str, ClientSubs] = {}
        self.launcher = Launcher(self)
        self.jobs = JobStore(self)
        # One config write at a time from this console: `qp account onboard` and `qp config stage/apply/...` share
        # it (the CLI also holds run/config.lock).
        self.config_lock = asyncio.Lock()
        self.settings = SettingsStore(cfg.qp_home)
        # `qp config schema` is loaded lazily on the first request (never during lifespan) and cached by schema_ver.
        self.config_schema: dict[str, Any] | None = None
        self.config_tool_lock = asyncio.Lock()
        self._tasks: list[asyncio.Task[Any]] = []
        self._last_state: str | None = None
        self._last_fresh_push = 0.0
        self.cache.entry(parse_full_key("runtime_info"))
        self.data_bucket = TokenBucket(DATA_QUERY_RATE, DATA_QUERY_BURST)
        self.inspect_bucket = TokenBucket(DATA_INSPECT_RATE, DATA_INSPECT_BURST)
        # Per write route; a route without a bucket is not rate-limited by qp-web.
        self.write_buckets: dict[str, TokenBucket] = {
            "data-maint": TokenBucket(DATA_MAINT_WRITE_RATE, DATA_MAINT_WRITE_BURST)
        }
        self.inspector = InspectorClient()

    def gateway_url(self) -> str | None:
        """The Gateway workbench link: the web setting when set, else the `--gateway-url` launch argument."""
        return self.settings.snapshot().settings["gateway_url"] or self.cfg.gateway_url

    async def load_config_schema(self, *, schema_ver: int | None = None) -> dict[str, Any]:
        """`qp config schema --json`, cached until a `state` answer reports another schema_ver."""
        cmd = self.cfg.config_command
        if cmd is None:
            raise SubError(501, "E_CONFIG_UNCONFIGURED")
        async with self.config_tool_lock:
            cached = self.config_schema
            if cached is not None and (schema_ver is None or cached.get("schema_ver") == schema_ver):
                return cached
            out = await run_tool(cmd, ["schema", "--json"])
            if (
                not isinstance(out, dict)
                or not isinstance(out.get("schema_ver"), int)
                or not isinstance(out.get("sections"), list)
            ):
                raise SubError(502, "E_TOOL_OUTPUT")
            self.config_schema = out
            return out

    async def load_config_state(self) -> dict[str, Any]:
        cmd = self.cfg.config_command
        if cmd is None:
            raise SubError(501, "E_CONFIG_UNCONFIGURED")
        async with self.config_tool_lock:
            out = await run_tool(cmd, ["state", "--json"])
        if (
            not isinstance(out, dict)
            or not isinstance(out.get("schema_ver"), int)
            or not isinstance(out.get("keys"), list)
        ):
            raise SubError(502, "E_TOOL_OUTPUT")
        cached = self.config_schema
        if cached is not None and cached.get("schema_ver") != out["schema_ver"]:
            self.config_schema = None
        return out

    def running_data_config_sha256(self) -> str | None:
        """`config_sha256` the live qp-data reported (from the cached runtime_info), when there is one."""
        if not self.link.is_live():
            return None
        entry = self.cache.entries.get("runtime_info")
        if entry is None or entry.data is None:
            return None
        try:
            data = json.loads(entry.data).get("data")
        except (ValueError, AttributeError):
            return None
        sha = data.get("config_sha256") if isinstance(data, dict) else None
        return sha if isinstance(sha, str) else None

    def data_target(self) -> DataTarget:
        """The live qp-data feed address from the cached `runtime_info`; `E_DATA_UNAVAILABLE` when there is none."""
        unavailable = ViewError(503, "E_DATA_UNAVAILABLE")
        if not self.link.is_live():
            raise unavailable
        entry = self.cache.entries.get("runtime_info")
        if entry is None or entry.data is None:
            raise unavailable
        data = json.loads(entry.data).get("data")
        if not isinstance(data, dict) or data.get("proc_state") != "LIVE":
            raise unavailable
        addr, run_id = data.get("feed_addr"), data.get("run_id")
        if not isinstance(addr, str) or not addr:
            raise unavailable
        return DataTarget(feed_addr=addr, run_id=run_id if isinstance(run_id, str) else None)

    # ---------------- helpers for payloads
    def status_file(self) -> StatusFile | None | str:
        rd = self.cfg.run_dir
        return None if rd is None else read_status(rd / "exec.status.json")

    def resolve(self) -> tuple[str, int | None, dict[str, Any] | None, str | None]:
        link = self.link
        w = link.welcome
        obs = Observed(
            connected=link.connected,
            responsive=link.responsive(),
            attempted=link.attempted,
            connected_boot_seq=w.boot_seq if w else None,
            connected_db_id=w.db_id if w else None,
            last_welcome_boot_seq=link.last_welcome.boot_seq if link.last_welcome else None,
            last_welcome_db_id=link.last_welcome.db_id if link.last_welcome else None,
            launch_in_flight=self.launcher.in_flight,
        )
        exp = self.cfg.expected
        return resolve_exec(obs, exp.env, exp.execution_group, exp.db_id, self.status_file())

    def exec_link_state(self) -> str:
        return self.resolve()[0]

    def hello(self, client_id: str) -> dict[str, Any]:
        w = self.link.welcome
        return {
            "web_instance": self.ident.web_instance,
            "web_ver": self.ident.web_ver,
            "build_id": self.ident.build_id,
            "client_id": client_id,
            "cache_epoch": dec(self.cache.epoch),
            "boot_seq": None if w is None else dec(w.boot_seq),
        }

    def ping_payload(self) -> dict[str, Any]:
        fresh = self.link.exec_fresh_us
        return {"web_now_us": dec(now_us()), "exec_fresh_us": None if fresh is None else dec(fresh)}

    def link_payload(self, state: str) -> dict[str, Any]:
        w = self.link.welcome
        fresh = self.link.exec_fresh_us
        return {
            "state": state,
            "boot_seq": None if w is None else dec(w.boot_seq),
            "cache_epoch": dec(self.cache.epoch),
            "exec_fresh_us": None if fresh is None else dec(fresh),
        }

    def meta(self) -> dict[str, Any]:
        state, observed, last_known, reason = self.resolve()
        w = self.link.welcome
        exp = self.cfg.expected
        fresh = self.link.exec_fresh_us
        connected = None
        if w is not None and state in ("live", "unresponsive"):
            connected = {
                "env": w.env,
                "execution_group": w.execution_group,
                "db_id": w.db_id,
                "boot_seq": dec(w.boot_seq),
                "exec_boot_id": w.exec_boot_id,
                "lifecycle_state": w.lifecycle_state.value,
                "capabilities": sorted(self.link.capabilities),
            }
        lk = None
        if last_known is not None:
            lk = {k: (dec(v) if isinstance(v, int) and not isinstance(v, bool) else v) for k, v in last_known.items()}
        return {
            "web": {
                "web_ver": self.ident.web_ver,
                "build_id": self.ident.build_id,
                "web_instance": self.ident.web_instance,
                "started_us": dec(self.ident.started_us),
                "server_us": dec(now_us()),
                "sse_clients": dec(len(self.hub.clients)),
                "sse_clients_max": dec(self.cfg.max_sse_clients),
                "cache_entries": dec(len(self.cache.entries)),
                "exec_reconnects": dec(self.link.reconnects),
                "gateway_url": self.gateway_url(),
                "account_onboarding": self.cfg.account_command is not None,
                "config_overview": self.cfg.config_command is not None,
                "config_management": self.cfg.config_management if self.cfg.config_command is not None else "off",
            },
            "expected": {"env": exp.env, "execution_group": exp.execution_group, "db_id": exp.db_id},
            "exec": {
                "state": state,
                "cache_epoch": dec(self.cache.epoch),
                "exec_fresh_us": None if fresh is None else dec(fresh),
                "observed_boot_seq": None if observed is None else dec(observed),
                "start": {"allowed": reason is None and state in ("stopped_clean", "not_running"), "reason": reason},
                "connected": connected,
                "last_known": lk,
            },
            "launch": self.launcher.payload(last_known),
        }

    # ---------------- event hooks
    def on_ctl_event(self, event: CtlEvent) -> None:
        verdict = self.link.check_event(event)
        if verdict == "boot":
            self.link.drop("boot_seq changed")
            self.cache.mark_all_stale()
            self.hub.stale(None)
            self.on_link_maybe_changed()
            return
        if verdict == "gap":
            self.cache.reset()
            self.hub.rehello()
            self.hub.broadcast("link", self.link_payload(self.exec_link_state()), "link")
            return
        self.cache.invalidate_topic(event.topic)

    def on_fresh(self, ts: int) -> None:
        now = mono()
        if now - self._last_fresh_push >= self.cfg.timing.fresh_push_min_interval_s:
            self._last_fresh_push = now
            self.hub.broadcast("fresh", {"web_now_us": dec(now_us()), "exec_fresh_us": dec(ts)}, "fresh")

    def on_connected(self) -> None:
        self.cache.reset()
        self.hub.rehello()
        self.on_link_maybe_changed()

    def on_disconnected(self) -> None:
        self.cache.mark_all_stale()
        self.hub.stale(None)
        self.on_link_maybe_changed()

    def on_link_maybe_changed(self) -> None:
        state = self.exec_link_state()
        if state != self._last_state:
            if self._last_state == "live":
                self.cache.mark_all_stale()
                self.hub.stale(None)
            self._last_state = state
            self.hub.broadcast("link", self.link_payload(state), "link")

    def _client_gone(self, client_id: str) -> None:
        subs = self.subs.pop(client_id, None)
        if subs is not None:
            for k in subs.keys:
                self.cache.unsubscribe(k)

    # ---------------- subscriptions
    async def set_subscriptions(self, client_id: str, rev: int, keys: list[str]) -> int:
        if not self.hub.has_client(client_id):
            raise SubError(409, "E_NO_CLIENT")
        cs = self.subs.setdefault(client_id, ClientSubs())
        async with cs.lock:
            if rev <= cs.rev:
                raise SubError(409, "E_SUB_REV")
            if len(keys) > SUB_CLIENT_MAX or len(set(keys)) != len(keys):
                raise SubError(400, "E_SUB_LIMIT")
            parsed = []
            for k in keys:
                try:
                    p = parse_full_key(k)
                except KeyError as exc:
                    raise SubError(400, "E_BAD_KEY", k) from exc
                except ValueError as exc:
                    raise SubError(400, "E_BAD_KEY", str(exc)) from exc
                if not p.subscribable:
                    raise SubError(400, "E_NOT_SUBSCRIBABLE", k)
                parsed.append(p)
            new = frozenset(keys)
            others = set().union(*(c.keys for cid, c in self.subs.items() if cid != client_id))
            if len(others | new) > SUB_GLOBAL_MAX:
                raise SubError(400, "E_SUB_LIMIT")
            if not self.hub.has_client(client_id):
                raise SubError(409, "E_NO_CLIENT")
            added, removed = new - cs.keys, cs.keys - new
            for k in removed:
                self.cache.unsubscribe(k)
            for k in added:
                e = self.cache.subscribe(k)
                if not e.dirty and e.ver is not None and not e.stale:
                    self.hub.upd(e.key, e.ver, self.cache.epoch, client_id)
            cs.rev, cs.keys = rev, new
            return len(new)

    # ---------------- background tasks
    async def _ticker(self) -> None:
        while True:
            self.cache.tick()
            await asyncio.sleep(self.cfg.timing.tick_s)

    async def _state_poller(self) -> None:
        while True:
            self.on_link_maybe_changed()
            for job in self.jobs.poll_changes():
                self.hub.broadcast("job", to_wire_job(job), f"job:{job.get('job_id')}")
            await asyncio.sleep(self.cfg.timing.state_poll_s)

    async def start(self) -> None:
        self._tasks = [
            asyncio.create_task(self.link.run(), name="qp-web-link"),
            asyncio.create_task(self._ticker(), name="qp-web-ticker"),
            asyncio.create_task(self._state_poller(), name="qp-web-state"),
        ]

    async def stop(self) -> None:
        await self.link.stop()
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t


def to_wire_job(job: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in job.items():
        out[k] = dec(v) if isinstance(v, int) and not isinstance(v, bool) else v
    return out
