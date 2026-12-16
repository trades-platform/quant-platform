"""Exec-side qp-link/1 session hub over inherited stdio pipes (doc/02 §8, doc/03 §3.1 gate 3).

The hub owns the in-memory `conn_gen` lease table (`qp_contracts.link.lease.LeaseTable`) and one session per
spawned strategy-host child. Handshake is exec-initiated (`init -> hello -> welcome`): `hello` is compared field by
field with the spawn registration before the lease is acquired. Business frames are handed to a `TargetHandler`; on any
disconnect the lease is released first and the handler is told so it can run P1 cleanup.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from qp_contracts.enums import ControlOp, ExecState, HostState
from qp_contracts.link.connection import (
    ConnectionClosed,
    HeartbeatDue,
    HelloReceived,
    LinkConfig,
    LinkConnection,
    LinkEvent,
    MessageReceived,
    TargetUndecodable,
)
from qp_contracts.link.errors import LinkCode
from qp_contracts.link.lease import LeaseTable
from qp_contracts.link.messages import (
    Control,
    FeedChanged,
    FeedEndpoint,
    Hello,
    HostHeartbeat,
    Init,
    LinkLimits,
    ServerHeartbeat,
    Welcome,
    WelcomeBook,
    Withdraw,
)
from qp_contracts.model.target import BookView, StrategyTarget, TargetAck, TargetStatus
from qp_contracts.model.trigger import TriggerCounters, TriggerPlanSummary


@dataclass(frozen=True, slots=True)
class SpawnRegistration:
    """What qp-exec recorded when it spawned the child; `hello` must match it exactly (doc/02 §8.1 step 3)."""

    boot_seq: int
    strategy_id: str
    book: str
    generation: int
    run_id: str
    entry_point: str
    params_canonical: str
    params_hash: str
    spec_hash: str


@dataclass(frozen=True, slots=True)
class LinkSessionInfo:
    strategy_id: str
    book: str
    generation: int
    run_id: str
    conn_gen: str
    session_id: str


@dataclass(frozen=True, slots=True)
class WelcomeState:
    active_generation: int
    last_target_id: int
    book_ver: int
    exec_state: ExecState


class TargetHandler(Protocol):
    """Business side of the link (implemented by `qp_exec.app` target intake)."""

    def welcome_state(self, reg: SpawnRegistration) -> WelcomeState: ...

    def exec_state(self) -> ExecState: ...

    async def on_target(self, info: LinkSessionInfo, target: StrategyTarget) -> TargetAck: ...

    async def on_withdraw(self, info: LinkSessionInfo, withdraw: Withdraw) -> None: ...

    async def on_disconnect(self, info: LinkSessionInfo, code: LinkCode, detail: str) -> None: ...

    def on_established(self, info: LinkSessionInfo) -> None: ...


@dataclass(slots=True)
class SessionStats:
    last_hb_us: int | None = None
    host_state: HostState | None = None
    triggers: TriggerCounters | None = None
    api_version: int | None = None
    plan_hash: str | None = None
    plan_summary: TriggerPlanSummary | None = None
    targets_rx: int = 0
    rejects_tx: int = 0
    loop_lag_ms: int | None = None
    data_lag_ms: int | None = None


@dataclass(slots=True, eq=False)
class _Session:
    reg: SpawnRegistration
    conn: LinkConnection
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    info: LinkSessionInfo | None = None
    stats: SessionStats = field(default_factory=SessionStats)
    close_code: LinkCode | None = None
    init_feed: FeedEndpoint | None = None


@dataclass(frozen=True, slots=True)
class LinkHubConfig:
    hb_interval_ms: int = 1000
    hb_timeout_ms: int = 5000
    hello_timeout_ms: int = 10_000
    tick_ms: int = 100
    limits: LinkLimits = field(default_factory=LinkLimits)


@dataclass(frozen=True, slots=True)
class SessionSnapshot:
    strategy_id: str
    run_id: str
    generation: int
    state: str
    conn_gen: str | None
    hi_queue: int
    lo_coalesced: int
    stats: SessionStats


def hello_mismatch(reg: SpawnRegistration, hello: Hello) -> str | None:
    """Return the first `hello` field that disagrees with the spawn registration (None when all match)."""
    for name, expected, got in (
        ("run_id", reg.run_id, hello.run_id),
        ("strategy_id", reg.strategy_id, hello.strategy_id),
        ("book", reg.book, hello.book),
        ("generation", reg.generation, hello.generation),
        ("spec_hash", reg.spec_hash, hello.spec_hash),
    ):
        if expected != got:
            return name
    return None


class LinkHub:
    """All qp-link/1 sessions of this qp-exec instance, keyed by `strategy_id` (at most one live session each)."""

    def __init__(
        self,
        handler: TargetHandler,
        leases: LeaseTable,
        *,
        clock: Callable[[], int],
        feed: FeedEndpoint,
        config: LinkHubConfig | None = None,
    ) -> None:
        self._handler = handler
        self._leases = leases
        self._clock = clock
        self._feed = feed
        self._cfg = config or LinkHubConfig()
        self._sessions: dict[str, _Session] = {}
        self._session_seq = 0

    # ------------------------------------------------------------------ queries

    def lease_lookup(self, strategy_id: str) -> str | None:
        """`ActorDeps.lease_lookup`: current `conn_gen` lease holder for a strategy (None when not connected)."""
        return self._leases.holder(strategy_id)

    @property
    def feed(self) -> FeedEndpoint:
        return self._feed

    def snapshots(self) -> list[SessionSnapshot]:
        out: list[SessionSnapshot] = []
        for sid, s in sorted(self._sessions.items()):
            out.append(
                SessionSnapshot(
                    strategy_id=sid,
                    run_id=s.reg.run_id,
                    generation=s.reg.generation,
                    state=s.conn.state,
                    conn_gen=None if s.info is None else s.info.conn_gen,
                    hi_queue=s.conn.hi_queue_depth,
                    lo_coalesced=s.conn.lo_coalesced_depth,
                    stats=s.stats,
                )
            )
        return out

    def is_open(self, strategy_id: str) -> bool:
        s = self._sessions.get(strategy_id)
        return s is not None and s.conn.state == "OPEN"

    # ------------------------------------------------------------------ outbound helpers

    def _open_session(self, strategy_id: str) -> _Session | None:
        s = self._sessions.get(strategy_id)
        if s is None or s.conn.state != "OPEN":
            return None
        return s

    def _send(
        self, s: _Session, msg: Control | FeedChanged | TargetStatus | BookView | ServerHeartbeat | TargetAck
    ) -> None:
        for ev in s.conn.send(msg, now_us=self._clock()):
            if isinstance(ev, ConnectionClosed):
                s.close_code = ev.code
        s.wake.set()

    def send_target_status(self, strategy_id: str, status: TargetStatus) -> bool:
        s = self._open_session(strategy_id)
        if s is None:
            return False
        self._send(s, status)
        return True

    def send_book_view(self, strategy_id: str, view: BookView) -> bool:
        s = self._open_session(strategy_id)
        if s is None:
            return False
        self._send(s, view)
        return True

    def send_control(self, strategy_id: str, op: ControlOp, reason: str) -> bool:
        s = self._open_session(strategy_id)
        if s is None:
            return False
        self._send(s, Control(op=op, reason=reason))
        return True

    def broadcast_feed_changed(self, feed: FeedEndpoint) -> int:
        """qp-data restarted: remember the endpoint for future `init` and tell every open strategy host (HI, ordered).

        Sessions still in handshake are reconciled right after their `welcome` (see `_on_hello`).
        """
        self._feed = feed
        sent = 0
        for sid in sorted(self._sessions):
            s = self._open_session(sid)
            if s is not None:
                self._send(s, FeedChanged(addr=feed.addr, instance=feed.instance))
                s.init_feed = feed
                sent += 1
        return sent

    def fence(self, strategy_id: str, code: LinkCode = LinkCode.E_FENCED, reason: str = "fenced") -> bool:
        """Seal the strategy's lease and close its session (`bye` is the last frame)."""
        s = self._sessions.get(strategy_id)
        if s is None:
            return False
        if s.info is not None:
            self._leases.release(strategy_id, s.info.conn_gen)
            s.info = None
        s.conn.close(code, reason, now_us=self._clock())
        s.close_code = code
        s.wake.set()
        return True

    def close_all(self, code: LinkCode = LinkCode.E_SHUTDOWN) -> None:
        for sid in list(self._sessions):
            self.fence(sid, code, "exec shutdown")

    # ------------------------------------------------------------------ session driver

    async def serve(
        self,
        reg: SpawnRegistration,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> LinkCode:
        """Drive one child session until it closes; returns the close code. Raises if one is already live."""
        if reg.strategy_id in self._sessions:
            raise RuntimeError(f"strategy {reg.strategy_id} already has a link session")
        now = self._clock()
        cfg = LinkConfig(
            max_frame_bytes=self._cfg.limits.max_frame_bytes,
            hb_interval_ms=self._cfg.hb_interval_ms,
            hb_timeout_ms=self._cfg.hello_timeout_ms,
        )
        s = _Session(reg, LinkConnection("server", now_us=now, config=cfg), init_feed=self._feed)
        self._sessions[reg.strategy_id] = s
        s.conn.start_init(
            Init(
                strategy_id=reg.strategy_id,
                book=reg.book,
                generation=reg.generation,
                run_id=reg.run_id,
                entry_point=reg.entry_point,
                params_canonical=reg.params_canonical,
                params_hash=reg.params_hash,
                spec_hash=reg.spec_hash,
                feed=self._feed,
            ),
            now_us=now,
        )
        try:
            await self._drive(s, reader, writer)
        finally:
            if self._sessions.get(reg.strategy_id) is s:
                del self._sessions[reg.strategy_id]
            if s.info is not None:
                self._leases.release(reg.strategy_id, s.info.conn_gen)
        return s.close_code or LinkCode.E_NORMAL

    async def _drive(
        self,
        s: _Session,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        tick_s = self._cfg.tick_ms / 1000
        read_task: asyncio.Task[bytes] | None = None
        try:
            while True:
                out = s.conn.data_to_send()
                if out:
                    writer.write(out)
                    await writer.drain()
                if s.conn.state == "CLOSED":
                    break
                if read_task is None:
                    read_task = asyncio.ensure_future(reader.read(65536))
                wake_task = asyncio.ensure_future(s.wake.wait())
                done, _ = await asyncio.wait(
                    {read_task, wake_task}, timeout=tick_s, return_when=asyncio.FIRST_COMPLETED
                )
                wake_task.cancel()
                s.wake.clear()
                events: list[LinkEvent]
                if read_task in done:
                    chunk = read_task.result()
                    read_task = None
                    now = self._clock()
                    events = s.conn.receive_data(chunk, now_us=now) if chunk else s.conn.receive_eof(now_us=now)
                else:
                    events = s.conn.tick(now_us=self._clock())
                for ev in events:
                    await self._on_event(s, ev)
        except (ConnectionError, OSError) as exc:
            if s.conn.state != "CLOSED":
                s.conn.close(LinkCode.E_PROTOCOL, f"transport error: {type(exc).__name__}", now_us=self._clock())
            await self._closed(s, LinkCode.E_PROTOCOL, "transport error")
        finally:
            if read_task is not None:
                read_task.cancel()
                with contextlib.suppress(BaseException):
                    await read_task
            with contextlib.suppress(Exception):
                writer.close()

    async def _on_event(self, s: _Session, ev: LinkEvent) -> None:
        now = self._clock()
        if isinstance(ev, HelloReceived):
            self._on_hello(s, ev.hello, now)
        elif isinstance(ev, MessageReceived):
            await self._on_message(s, ev, now)
        elif isinstance(ev, TargetUndecodable):
            s.stats.rejects_tx += 1
            s.conn.reject(
                LinkCode.E_INVALID_TARGET, now_us=now, field=(ev.field or "")[:64] or None, ref_id=ev.frame_id
            )
        elif isinstance(ev, HeartbeatDue):
            if s.conn.state == "OPEN":
                state = self._handler.exec_state()
                self._send(s, ServerHeartbeat(server_us=now, exec_state=state, active_generation=s.reg.generation))
        elif isinstance(ev, ConnectionClosed):
            await self._closed(s, ev.code, ev.detail)

    def _on_hello(self, s: _Session, hello: Hello, now: int) -> None:
        bad = hello_mismatch(s.reg, hello)
        if bad is not None:
            s.close_code = LinkCode.E_UNREGISTERED
            s.conn.reject(LinkCode.E_UNREGISTERED, now_us=now, field=bad)
            return
        lease = self._leases.acquire(s.reg.strategy_id)
        if isinstance(lease, LinkCode):
            s.close_code = lease
            s.conn.reject(lease, now_us=now)
            return
        self._session_seq += 1
        info = LinkSessionInfo(
            strategy_id=s.reg.strategy_id,
            book=s.reg.book,
            generation=s.reg.generation,
            run_id=s.reg.run_id,
            conn_gen=lease,
            session_id=f"{s.reg.boot_seq}:{self._session_seq}",
        )
        ws = self._handler.welcome_state(s.reg)
        s.info = info
        s.stats.api_version = hello.api_version
        s.stats.plan_hash = hello.plan_hash
        s.stats.plan_summary = hello.plan_summary
        s.conn.accept(
            Welcome(
                session_id=info.session_id,
                conn_gen=lease,
                active_generation=ws.active_generation,
                book=WelcomeBook(book=s.reg.book, last_target_id=ws.last_target_id, book_ver=ws.book_ver),
                hb_interval_ms=self._cfg.hb_interval_ms,
                hb_timeout_ms=self._cfg.hb_timeout_ms,
                limits=self._cfg.limits,
                exec_state=ws.exec_state,
            ),
            now_us=now,
        )
        if s.init_feed != self._feed:
            self._send(s, FeedChanged(addr=self._feed.addr, instance=self._feed.instance))
        s.init_feed = self._feed
        self._handler.on_established(info)

    async def _on_message(self, s: _Session, ev: MessageReceived, now: int) -> None:
        info = s.info
        if info is None:
            return
        payload = ev.payload
        if isinstance(payload, StrategyTarget):
            s.stats.targets_rx += 1
            if payload.strategy_id != info.strategy_id or payload.book != info.book:
                s.stats.rejects_tx += 1
                s.conn.reject(LinkCode.E_NOT_LEASE_HOLDER, now_us=now, field="strategy_id", ref_id=ev.frame_id)
                return
            try:
                ack = await self._handler.on_target(info, payload)
            except Exception:
                s.stats.rejects_tx += 1
                if s.conn.state == "OPEN":
                    s.conn.reject(LinkCode.E_NOT_READY, now_us=self._clock(), ref_id=ev.frame_id)
                    s.wake.set()
                return
            if s.conn.state == "OPEN":
                self._send(s, ack)
        elif isinstance(payload, Withdraw):
            await self._handler.on_withdraw(info, payload)
        elif isinstance(payload, HostHeartbeat):
            s.stats.last_hb_us = now
            s.stats.host_state = payload.state
            s.stats.loop_lag_ms = payload.loop_lag_ms
            s.stats.data_lag_ms = payload.data_lag_ms
            if payload.triggers is not None:
                s.stats.triggers = payload.triggers

    async def _closed(self, s: _Session, code: LinkCode, detail: str) -> None:
        if s.close_code is None:
            s.close_code = code
        info = s.info
        if info is None:
            return
        self._leases.release(info.strategy_id, info.conn_gen)
        s.info = None
        await self._handler.on_disconnect(info, s.close_code, detail)
