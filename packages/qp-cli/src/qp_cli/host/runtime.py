"""Strategy host: drives one strategy instance over qp-link/1 (doc/02 §5, §8; doc/05 §2.3).

Lifecycle: `init` (verify params hash, load the registered entry point, strict Params decode, trigger-plan
normalization + capability check) -> `hello` -> `welcome` -> connect the qp-data feed -> `on_start` -> window
subscriptions + fixed-time schedules -> serial callbacks (`on_target_status`, `on_data_status`,
`on_schedule`, `on_bar_close`) -> `bye`/EOF -> `on_stop`.

Every strategy callback runs on one serial worker; the link reader keeps running meanwhile, so a callback can
`await ctx.submit(...)` and receive its `target_ack`. Each trigger callback reads data only through the
snapshot `(feed_instance, visible_seq)` frozen at dispatch.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from qp_cli import exitcodes
from qp_cli.host.context import HostLogger, MemoryKV, RootedFiles, SeededRng
from qp_cli.host.loader import load_entry_point
from qp_cli.host.transport import LinkTransport
from qp_cli.host.triggers import Counters, ScheduleBook, Slot
from qp_contracts.canonical import sha256_hex
from qp_contracts.enums import AdjustMode, ControlOp, ExecState, HostState
from qp_contracts.link.connection import (
    ConnectionClosed,
    Established,
    HeartbeatDue,
    InitReceived,
    LinkConfig,
    LinkConnection,
    LinkEvent,
    MessageReceived,
    PeerBye,
    Rejected,
)
from qp_contracts.link.errors import LinkCode
from qp_contracts.link.messages import (
    Control,
    FeedChanged,
    Hello,
    HostHeartbeat,
    Init,
    ServerHeartbeat,
    Welcome,
    Withdraw,
)
from qp_contracts.model.market import DataStatusEvent, HistoryRequest
from qp_contracts.model.target import BookTotals, BookView, StrategyTarget, TargetAck, TargetStatus
from qp_contracts.model.trigger import BarCloseEvent, FeedStatus, ScheduleEvent, SlotStatus, TriggerPlan, WindowClose
from qp_contracts.ports.datafeed import Clock, DataFeed, SessionCalendar, WindowSubscription
from qp_contracts.strategy_api import (
    STRATEGY_API_VERSION,
    IncompleteWindowError,
    ResolvedTriggerPlan,
    TriggerCapabilityError,
    check_incomplete_window_target,
    resolve_trigger_plan,
    validate_strategy_params,
)
from qp_data.client import TcpDataClient, exchange_trading_day

HOST_VER = "qp-cli-host/1"
_LOG = logging.getLogger("qp.host")
_CLEAN_CODES = frozenset({LinkCode.E_NORMAL, LinkCode.E_FENCED, LinkCode.E_SHUTDOWN})


class SystemClock:
    def now_us(self) -> int:
        return time.time_ns() // 1000


class SyncedClock:
    """Strategy clock re-based on qp-exec's `server_us` (qp-exec is the time authority; a sim qp-exec runs a SimClock).

    Before the first sync it reads the base clock but records nothing, so a sync to an earlier (historical
    sim) time is honoured. After that it never goes backwards: a re-sync that would move time back only
    slows the clock until it catches up. Link heartbeat/timeout timing never uses this clock.
    """

    def __init__(self, base: Clock | None = None) -> None:
        self._base = base or SystemClock()
        self._offset = 0
        self._last = 0
        self.synced = False

    def sync(self, server_us: int) -> None:
        self._offset = server_us - self._base.now_us()
        if not self.synced:
            self.synced = True
            self._last = 0

    def now_us(self) -> int:
        now = self._base.now_us() + self._offset
        if not self.synced:
            return now
        now = max(self._last, now)
        self._last = now
        return now


class DataClient(Protocol):
    """The subset of `qp_data.client.TcpDataClient` the host uses (lets tests inject fakes)."""

    @property
    def feed_instance(self) -> str | None: ...

    @property
    def delivered_upto(self) -> int: ...

    async def connect(self, addr: str, *, expected_instance: str | None = None) -> None: ...

    async def handle_feed_changed(self, *, addr: str, instance: str) -> None: ...

    def snapshot(self, visible_seq: int | None = None) -> DataFeed: ...

    async def session_calendar(self, clock: Clock) -> SessionCalendar: ...

    async def subscribe_windows(
        self,
        *,
        group_id: str,
        symbols: tuple[str, ...],
        periods: tuple[Any, ...],
        on_close: Callable[[WindowClose], Awaitable[None]],
        on_status: Callable[[FeedStatus], Awaitable[None]],
    ) -> WindowSubscription: ...

    async def close(self) -> None: ...


class _NoFeed:
    """`ctx.data` when no qp-data feed is attached: every pull fails loudly (never returns empty data).

    Same signature as `DataFeed`; with a feed attached `ctx.data` is the client's snapshot feed itself, so
    `adjust_mode` (and `HistoryRequest.adjust_mode`) reach qp-data verbatim and its structured read errors
    (`E_ADJUST_UNSUPPORTED`, `E_HISTORY_UNAVAILABLE`, ...) reach the strategy unchanged.
    """

    async def bars(
        self,
        *,
        symbol: str,
        period: str,
        count: int,
        require_single_source: bool = False,
        adjust_mode: AdjustMode = "NONE",
    ) -> Any:
        raise RuntimeError("no qp-data feed is attached to this strategy host")

    async def history(self, req: HistoryRequest) -> Any:
        raise RuntimeError("no qp-data feed is attached to this strategy host")


@dataclass(frozen=True, slots=True)
class HostOptions:
    host_ver: str = HOST_VER
    handshake_timeout_ms: int = 30_000
    submit_timeout_s: float = 30.0
    tick_ms: int = 100
    stop_timeout_s: float = 10.0
    files_root: Path | None = None


@dataclass(slots=True)
class _Frame:
    """The callback currently running on the serial worker."""

    name: str
    feed: DataFeed
    visible_until_us: int | None = None
    bar_event: BarCloseEvent | None = None


@dataclass(slots=True)
class _TriggerView:
    plan: TriggerPlan
    book: ScheduleBook
    released: dict[str, int] = field(default_factory=dict)

    def slot(self, schedule_id: str) -> SlotStatus:
        return self.book.status(schedule_id)

    def last_released_end_us(self, window_id: str) -> int | None:
        return self.released.get(window_id)


class HostContext:
    """`StrategyContext` implementation (plus read-only `book`, `generation`, `next_target_id()` helpers)."""

    def __init__(self, host: StrategyHost, params: Any) -> None:
        self._host = host
        self._params = params

    @property
    def strategy_id(self) -> str:
        return self._host.init.strategy_id

    @property
    def book(self) -> str:
        return self._host.init.book

    @property
    def generation(self) -> int:
        return self._host.init.generation

    @property
    def params(self) -> Any:
        return self._params

    @property
    def clock(self) -> Clock:
        return self._host.clock

    @property
    def calendar(self) -> SessionCalendar:
        cal = self._host.calendar
        if cal is None:
            raise RuntimeError("no trusted trading calendar is available (qp-data feed not attached)")
        return cal

    @property
    def triggers(self) -> _TriggerView:
        return self._host.triggers

    @property
    def rng(self) -> SeededRng:
        return self._host.rng

    @property
    def data(self) -> DataFeed:
        return self._host.current_feed()

    @property
    def state(self) -> MemoryKV:
        return self._host.kv

    @property
    def files(self) -> RootedFiles:
        return self._host.files

    @property
    def logger(self) -> HostLogger:
        return self._host.strategy_logger

    def book_view(self) -> BookView:
        return self._host.book_view

    def next_target_id(self) -> int:
        return self._host.last_target_id + 1

    async def submit(self, target: StrategyTarget) -> TargetAck:
        return await self._host.submit(target)

    async def withdraw(self, reason: str) -> None:
        await self._host.withdraw(reason)


Loader = Callable[[str], Any]
DataClientFactory = Callable[[str, Clock], DataClient]


def _default_data_client(client_id: str, clock: Clock) -> DataClient:
    return TcpDataClient(client_id=client_id, now_us_fn=clock.now_us)


def _wall_us() -> int:
    return time.time_ns() // 1000


class StrategyHost:
    _link_now = staticmethod(_wall_us)

    def __init__(
        self,
        transport: LinkTransport,
        *,
        clock: Clock | None = None,
        loader: Loader = load_entry_point,
        data_client_factory: DataClientFactory = _default_data_client,
        calendar: SessionCalendar | None = None,
        options: HostOptions | None = None,
    ) -> None:
        self._transport = transport
        self._synced: SyncedClock | None = None
        if clock is None:
            self._synced = SyncedClock()
            clock = self._synced
        self.clock: Clock = clock
        self._loader = loader
        self._data_factory = data_client_factory
        self._fallback_calendar = calendar
        self._opt = options or HostOptions()
        self._conn = LinkConnection(
            "host",
            now_us=self._link_now(),
            config=LinkConfig(hb_timeout_ms=self._opt.handshake_timeout_ms),
        )
        self.kv = MemoryKV()
        self.files = RootedFiles(self._opt.files_root)
        self.strategy_logger = HostLogger(logging.getLogger("qp.strategy"))
        self.counters = Counters()
        self.calendar: SessionCalendar | None = None
        self.book_view = BookView(book_ver=0, per_account=(), totals=BookTotals(positions=(), reserved_cash_e4=0))
        self.last_target_id = 0
        self._init: Init | None = None
        self._welcome: Welcome | None = None
        self._entry: Any = None
        self._strategy: Any = None
        self._params: Any = None
        self._resolved: ResolvedTriggerPlan | None = None
        self._ctx: HostContext | None = None
        self._triggers: _TriggerView | None = None
        self._rng: SeededRng | None = None
        self._data: DataClient | None = None
        self._subs: list[WindowSubscription] = []
        self._pending: dict[int, asyncio.Future[TargetAck]] = {}
        self._frame_id = 0
        self._frame: _Frame | None = None
        self._queue: asyncio.Queue[tuple[str, Callable[[], _Frame], Callable[[_Frame], Awaitable[None]]]] = (
            asyncio.Queue()
        )
        self._tasks: set[asyncio.Task[Any]] = set()
        self._worker: asyncio.Task[None] | None = None
        self._started = False
        self._stopping = False
        self._closed_code: LinkCode | None = None
        self._failure: str | None = None
        self.state = HostState.WARMING
        self.exec_state: ExecState | None = None
        self.exec_paused = False
        self.loop_lag_ms = 0
        self._closed_evt = asyncio.Event()
        self._sync_evt = asyncio.Event()
        self._feed_lock = asyncio.Lock()
        self._calendar_evt = asyncio.Event()
        self._subscribed: set[str] = set()

    # ------------------------------------------------------------------ accessors

    @property
    def init(self) -> Init:
        if self._init is None:
            raise RuntimeError("init not received")
        return self._init

    @property
    def triggers(self) -> _TriggerView:
        if self._triggers is None:
            raise RuntimeError("trigger plan not resolved")
        return self._triggers

    @property
    def rng(self) -> SeededRng:
        if self._rng is None:
            raise RuntimeError("rng not seeded")
        return self._rng

    @property
    def resolved_plan(self) -> ResolvedTriggerPlan | None:
        return self._resolved

    @property
    def failure(self) -> str | None:
        return self._failure

    def current_feed(self) -> DataFeed:
        if self._frame is not None:
            return self._frame.feed
        return self._snapshot(None)

    def _snapshot(self, visible_seq: int | None) -> DataFeed:
        if self._data is None or self._data.feed_instance is None:
            return _NoFeed()
        return self._data.snapshot(visible_seq)

    # ------------------------------------------------------------------ main loop

    async def run(self) -> int:
        loop = asyncio.get_running_loop()
        self._worker = loop.create_task(self._worker_loop())
        ticker = loop.create_task(self._tick_loop())
        try:
            while self._conn.state != "CLOSED":
                reader = loop.create_task(self._transport.read())
                closed = loop.create_task(self._closed_evt.wait())
                await asyncio.wait({reader, closed}, return_when=asyncio.FIRST_COMPLETED)
                closed.cancel()
                if not reader.done():
                    reader.cancel()
                    break
                data = reader.result()
                now = self._link_now()
                if not data:
                    self._handle(self._conn.receive_eof(now_us=now))
                    break
                self._handle(self._conn.receive_data(data, now_us=now))
                await self._flush()
        finally:
            ticker.cancel()
            with contextlib.suppress(BaseException):
                await ticker
            await self._shutdown()
        if self._failure is None and self._closed_code in _CLEAN_CODES:
            return exitcodes.OK
        return exitcodes.HOST_PROTOCOL

    async def _flush(self) -> None:
        out = self._conn.data_to_send()
        if out:
            self._transport.write(out)
            with contextlib.suppress(OSError):
                await self._transport.drain()

    def _spawn(self, coro: Awaitable[Any]) -> None:
        task: asyncio.Task[Any] = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _tick_loop(self) -> None:
        loop = asyncio.get_running_loop()
        interval = self._opt.tick_ms / 1000
        while True:
            t0 = loop.time()
            await asyncio.sleep(interval)
            self.loop_lag_ms = max(0, int((loop.time() - t0 - interval) * 1000))
            self._handle(self._conn.tick(now_us=self._link_now()))
            await self._flush()
            if self._conn.state == "CLOSED":
                self._closed_evt.set()
                return

    def _fail(self, code: LinkCode, reason: str) -> None:
        self._failure = reason
        _LOG.error("host failure %s: %s", code.value, reason)
        if self._conn.state != "CLOSED":
            self._conn.close(code, reason, now_us=self._link_now())
        self._closed_code = code

    # ------------------------------------------------------------------ link events

    def _handle(self, events: list[LinkEvent]) -> None:
        for ev in events:
            if isinstance(ev, InitReceived):
                self._on_init(ev.init)
            elif isinstance(ev, Established):
                self._welcome = ev.welcome
                self.last_target_id = ev.welcome.book.last_target_id
                self.exec_state = ev.welcome.exec_state
                self._spawn(self._start())
            elif isinstance(ev, MessageReceived):
                self._on_message(ev.payload)
            elif isinstance(ev, HeartbeatDue):
                self._send_heartbeat()
            elif isinstance(ev, Rejected):
                self._failure = f"rejected by qp-exec: {ev.reject.code.value}"
            elif isinstance(ev, PeerBye):
                self._closed_code = ev.bye.code
            elif isinstance(ev, ConnectionClosed):
                if self._closed_code is None:
                    self._closed_code = ev.code
                self._fail_pending(ConnectionError(f"link closed: {ev.code.value}"))

    def _on_init(self, init: Init) -> None:
        self._init = init
        if sha256_hex(init.params_canonical.encode("utf-8")) != init.params_hash:
            self._fail(LinkCode.E_CONFLICT, "params_hash does not match params_canonical")
            return
        try:
            entry = self._loader(init.entry_point)
            params, _canon, _hash = validate_strategy_params(entry.Params, init.params_canonical)
            resolved = resolve_trigger_plan(entry, params)
            strategy = entry.create()
        except TriggerCapabilityError as exc:
            self._fail(LinkCode.E_UNSUPPORTED, f"{exc.code}: {exc}")
            return
        except Exception as exc:
            self._fail(LinkCode.E_UNREGISTERED, f"cannot prepare {init.entry_point}: {type(exc).__name__}: {exc}")
            return
        self._entry, self._params, self._resolved, self._strategy = entry, params, resolved, strategy
        self._triggers = _TriggerView(resolved.plan, ScheduleBook(resolved.plan.schedules, self.counters))
        self._rng = SeededRng.for_instance(init.strategy_id, init.spec_hash, init.generation)
        self._ctx = HostContext(self, params)
        hello = Hello(
            strategy_id=init.strategy_id,
            book=init.book,
            run_id=init.run_id,
            generation=init.generation,
            spec_hash=init.spec_hash,
            host_ver=self._opt.host_ver,
            api_version=STRATEGY_API_VERSION,
            plan_hash=resolved.plan_hash,
            plan_summary=resolved.summary,
        )
        self._conn.send_hello(hello, now_us=self._link_now())

    def _on_message(self, payload: object) -> None:
        if isinstance(payload, TargetAck):
            fut = self._pending.pop(payload.target_id, None)
            if fut is not None and not fut.done():
                fut.set_result(payload)
        elif isinstance(payload, TargetStatus):
            self._enqueue("on_target_status", lambda: self._plain_frame("on_target_status"), self._cb_status(payload))
        elif isinstance(payload, BookView):
            self.book_view = payload
        elif isinstance(payload, ServerHeartbeat):
            self.exec_state = payload.exec_state
            if self._synced is not None:
                self._synced.sync(payload.server_us)
                self._sync_evt.set()
        elif isinstance(payload, Control):
            self._on_control(payload)
        elif isinstance(payload, FeedChanged):
            self._spawn(self._on_feed_changed(payload))

    def _on_control(self, ctl: Control) -> None:
        if ctl.op == ControlOp.PAUSE:
            self.exec_paused = True
        elif ctl.op == ControlOp.RESUME:
            self.exec_paused = False
        elif ctl.op == ControlOp.TERMINATE:
            self._spawn(self.request_stop(f"terminate: {ctl.reason}"))

    def _send_heartbeat(self) -> None:
        if self._conn.state != "OPEN":
            return
        hb = HostHeartbeat(
            state=self.state, loop_lag_ms=self.loop_lag_ms, data_lag_ms=0, triggers=self.counters.snapshot()
        )
        self._handle(self._conn.send(hb, now_us=self._link_now()))

    def _fail_pending(self, exc: BaseException) -> None:
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(exc)
        self._pending.clear()

    # ------------------------------------------------------------------ start-up after welcome

    async def _attach_feed(self, addr: str, instance: str) -> bool:
        """Connect a fresh data client; on failure keep the current feed/calendar untouched. Caller holds the lock."""
        client = self._data_factory(self.init.strategy_id, self.clock)
        try:
            await client.connect(addr, expected_instance=instance)
            calendar = await client.session_calendar(self.clock)
        except Exception as exc:
            _LOG.warning("data feed %s unavailable (%s: %s)", addr, type(exc).__name__, exc)
            self.state = HostState.DEGRADED
            with contextlib.suppress(Exception):
                await client.close()
            return False
        self._data = client
        self._set_calendar(calendar)
        return True

    def _set_calendar(self, calendar: SessionCalendar | None) -> None:
        """Install a (new) trusted calendar and wake the schedule loop so its ScheduleBook re-plans on it."""
        self.calendar = calendar
        self._calendar_evt.set()

    async def _refresh_calendar(self) -> None:
        """Re-pull the calendar from the (switched) feed; on failure keep the current one. Caller holds the lock."""
        if self._data is None:
            return
        try:
            calendar = await self._data.session_calendar(self.clock)
        except Exception as exc:
            _LOG.warning("calendar refresh after feed_changed failed: %s: %s", type(exc).__name__, exc)
            self.state = HostState.DEGRADED
            return
        self._set_calendar(calendar)

    async def _await_clock_sync(self) -> None:
        """Strategy time comes from qp-exec.

        Wait (bounded) for the first `ServerHeartbeat.server_us` before on_start.
        """
        if self._synced is None or self._synced.synced:
            return
        interval_ms = self._welcome.hb_interval_ms if self._welcome is not None else 1000
        try:
            await asyncio.wait_for(self._sync_evt.wait(), timeout=interval_ms * 3 / 1000)
        except TimeoutError:
            _LOG.warning("no qp-exec heartbeat within %d ms; strategy clock not yet synced to qp-exec", interval_ms * 3)

    async def _start(self) -> None:
        init = self.init
        async with self._feed_lock:
            if init.feed.addr != "none" and self._data is None:
                await self._attach_feed(init.feed.addr, init.feed.instance)
            if self.calendar is None:
                self._set_calendar(self._fallback_calendar)
        await self._await_clock_sync()
        done = asyncio.get_running_loop().create_future()

        async def on_start(_frame: _Frame) -> None:
            try:
                await self._strategy.on_start(self._ctx)
            finally:
                if not done.done():
                    done.set_result(None)

        self._enqueue("on_start", lambda: self._plain_frame("on_start"), on_start)
        await done
        if self._failure is not None or self._stopping:
            return
        self._started = True
        async with self._feed_lock:
            await self._subscribe_windows()
        if self.triggers.plan.schedules:
            self._spawn(self._schedule_loop())
        if self.state == HostState.WARMING:
            self.state = HostState.READY
        self._send_heartbeat()
        await self._flush()

    async def _subscribe_windows(self) -> None:
        """Exactly one subscription per WindowSpec id (caller holds `_feed_lock`)."""
        plan = self.triggers.plan
        if not plan.windows:
            return
        if self._data is None:
            _LOG.warning("trigger plan declares windows but no qp-data feed is attached")
            self.state = HostState.DEGRADED
            return
        for ws in plan.windows:
            if ws.id in self._subscribed:
                continue
            sub = await self._data.subscribe_windows(
                group_id=ws.id,
                symbols=ws.symbols,
                periods=ws.periods,
                on_close=self._on_window_close,
                on_status=self._on_feed_status,
            )
            self._subscribed.add(ws.id)
            self._subs.append(sub)

    async def _on_feed_changed(self, msg: FeedChanged) -> None:
        async with self._feed_lock:
            if self._data is None:
                # Before on_start finishes, `_start` subscribes; afterwards only the missing windows are added.
                if await self._attach_feed(msg.addr, msg.instance) and self._started:
                    await self._subscribe_windows()
            else:
                try:
                    await self._data.handle_feed_changed(addr=msg.addr, instance=msg.instance)
                except Exception as exc:
                    _LOG.warning("feed_changed handling failed: %s: %s", type(exc).__name__, exc)
                    self.state = HostState.DEGRADED
                else:
                    await self._refresh_calendar()
        if not self._subs:
            gap = DataStatusEvent(
                kind="GAP",
                source="unknown",
                src_gen=0,
                ts_us=self.clock.now_us(),
                gap_start_us=self.clock.now_us(),
                gap_end_us=self.clock.now_us(),
                detail="feed_changed",
            )
            self._enqueue("on_data_status", lambda: self._plain_frame("on_data_status"), self._cb_data(gap))

    # ------------------------------------------------------------------ serial callback worker

    def _plain_frame(self, name: str) -> _Frame:
        return _Frame(name=name, feed=self._snapshot(None))

    def _enqueue(
        self, name: str, frame: Callable[[], _Frame], fn: Callable[[_Frame], Awaitable[None]]
    ) -> None:
        if not self._stopping:
            self._queue.put_nowait((name, frame, fn))

    async def _worker_loop(self) -> None:
        while True:
            name, make_frame, fn = await self._queue.get()
            try:
                if self._stopping and name != "on_stop":
                    continue
                frame = make_frame()
                self._frame = frame
                t0 = time.monotonic_ns()
                try:
                    await fn(frame)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    _LOG.exception("strategy callback %s raised", name)
                    if name == "on_start":
                        self._fail(LinkCode.E_NOT_READY, f"on_start raised {type(exc).__name__}")
                        await self._flush()
                    else:
                        self.state = HostState.DEGRADED
                finally:
                    self._frame = None
                    self.counters.last_callback = name
                    self.counters.last_callback_ms = (time.monotonic_ns() - t0) // 1_000_000
            finally:
                self._queue.task_done()

    def _cb_status(self, status: TargetStatus) -> Callable[[_Frame], Awaitable[None]]:
        async def run(_frame: _Frame) -> None:
            await self._strategy.on_target_status(self._ctx, status)

        return run

    def _cb_data(self, ev: DataStatusEvent) -> Callable[[_Frame], Awaitable[None]]:
        async def run(_frame: _Frame) -> None:
            await self._strategy.on_data_status(self._ctx, ev)

        return run

    async def _on_feed_status(self, fs: FeedStatus) -> None:
        self._enqueue("on_data_status", lambda: self._plain_frame("on_data_status"), self._cb_data(fs.event))

    async def _on_window_close(self, wc: WindowClose) -> None:
        self.triggers.released[wc.group_id] = wc.end_us

        def frame() -> _Frame:
            ev = BarCloseEvent(
                id=wc.group_id,
                trading_day=wc.trading_day,
                end_us=wc.end_us,
                released_us=wc.released_us,
                dispatched_us=self.clock.now_us(),
                visible_seq=wc.delivered_upto,
                visible_until_us=wc.released_us,
                slices=wc.slices,
                complete=wc.complete,
            )
            return _Frame("on_bar_close", self._snapshot(wc.delivered_upto), ev.visible_until_us, ev)

        async def run(f: _Frame) -> None:
            if f.bar_event is None:
                return
            self.counters.dispatched += 1
            await self._strategy.on_bar_close(self._ctx, f.bar_event)

        self._enqueue("on_bar_close", frame, run)

    # ------------------------------------------------------------------ fixed-time schedules

    async def _sleep_until(self, target_us: int) -> bool:
        """Sleep until `target_us`; False when woken early by a calendar change (or stopping)."""
        while not self._stopping:
            if self._calendar_evt.is_set():
                return False
            remaining = target_us - self.clock.now_us()
            if remaining <= 0:
                return True
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._calendar_evt.wait(), min(remaining / 1_000_000, 1.0))
        return False

    async def _wait_calendar_change(self) -> None:
        while not self._stopping and not self._calendar_evt.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._calendar_evt.wait(), 1.0)

    def _schedule_day(self, cal: SessionCalendar, done_day: str | None) -> str | None:
        if done_day is not None:
            return cal.next_trading_day(done_day)
        today = exchange_trading_day(self.clock.now_us())
        return today if cal.is_trading_day(today) else cal.next_trading_day(today)

    async def _schedule_loop(self) -> None:
        """Serve the ScheduleBook day by day; a calendar change (FeedChanged) re-plans on the new calendar instead of
        letting a stale or exhausted calendar halt fixed-time triggers for good."""
        book = self.triggers.book
        done_day: str | None = None
        while not self._stopping:
            self._calendar_evt.clear()
            cal = self.calendar
            if cal is None:
                book.halt_all()
                _LOG.warning("schedules HALTED: no trusted trading calendar")
                await self._wait_calendar_change()
                continue
            day = self._schedule_day(cal, done_day)
            if day is None:
                await self._wait_calendar_change()
                continue
            if day != book.day:
                book.open_day(day, now_us=self.clock.now_us(), calendar=cal)
            replan = False
            while (nxt := book.next_pending_us()) is not None and not self._stopping:
                if not await self._sleep_until(nxt):
                    replan = True
                    break
                for slot in book.due(self.clock.now_us()):
                    if book.claim(slot, self.clock.now_us()):
                        await self._dispatch_schedule(slot)
            if not replan:
                done_day = day

    async def _dispatch_schedule(self, slot: Slot) -> None:
        book = self.triggers.book
        done = asyncio.get_running_loop().create_future()
        events: list[ScheduleEvent] = []

        def frame() -> _Frame:
            now = self.clock.now_us()
            feed = self._snapshot(None)
            ev = ScheduleEvent(
                id=slot.spec.id,
                trading_day=slot.trading_day,
                scheduled_us=slot.scheduled_us,
                dispatched_us=now,
                visible_seq=getattr(feed, "visible_seq", 0),
                visible_until_us=now,
            )
            events.append(ev)
            return _Frame("on_schedule", feed, ev.visible_until_us)

        async def run(_f: _Frame) -> None:
            try:
                await self._strategy.on_schedule(self._ctx, events[-1])
                book.finish(slot, ok=True)
            except BaseException:
                book.finish(slot, ok=False)
                raise
            finally:
                if not done.done():
                    done.set_result(None)

        self._enqueue("on_schedule", frame, run)
        await done

    # ------------------------------------------------------------------ ctx.submit / ctx.withdraw

    def _check_open(self) -> None:
        if self._conn.state != "OPEN" or self._welcome is None:
            raise ConnectionError("qp-link session is not open")

    async def submit(self, target: StrategyTarget) -> TargetAck:
        self._check_open()
        init = self.init
        if (target.strategy_id, target.book, target.generation) != (init.strategy_id, init.book, init.generation):
            raise ValueError("target strategy_id/book/generation must match this host instance")
        if target.target_id in self._pending:
            raise ValueError(f"target_id {target.target_id} is already awaiting its ack")
        frame = self._frame
        if frame is not None and frame.bar_event is not None:
            missing = check_incomplete_window_target(frame.bar_event, target)
            if missing:
                raise IncompleteWindowError(missing)
        if frame is not None and frame.visible_until_us is not None and target.asof_us > frame.visible_until_us:
            raise ValueError("target.asof_us must not exceed the callback's visible_until_us")
        fut: asyncio.Future[TargetAck] = asyncio.get_running_loop().create_future()
        self._pending[target.target_id] = fut
        self._frame_id += 1
        self._handle(self._conn.send(target, now_us=self._link_now(), frame_id=self._frame_id))
        await self._flush()
        try:
            ack = await asyncio.wait_for(fut, timeout=self._opt.submit_timeout_s)
        finally:
            self._pending.pop(target.target_id, None)
        self.last_target_id = max(self.last_target_id, target.target_id)
        return ack

    async def withdraw(self, reason: str) -> None:
        self._check_open()
        self._frame_id += 1
        msg = Withdraw(book=self.init.book, reason=reason)
        self._handle(self._conn.send(msg, now_us=self._link_now(), frame_id=self._frame_id))
        await self._flush()

    # ------------------------------------------------------------------ shutdown

    async def request_stop(self, reason: str) -> None:
        """Strategy-side graceful stop: run `on_stop`, then send `bye{E_NORMAL}`."""
        await self._stop_strategy()
        if self._conn.state != "CLOSED":
            self._conn.close(LinkCode.E_NORMAL, reason[:200], now_us=self._link_now())
            self._closed_code = LinkCode.E_NORMAL
            await self._flush()
        self._closed_evt.set()

    async def _stop_strategy(self) -> None:
        if self._stopping:
            return
        self._stopping = True
        for task in list(self._tasks):
            if task is not asyncio.current_task():
                task.cancel()
        for sub in self._subs:
            with contextlib.suppress(Exception):
                await sub.close()
        self._subs.clear()
        if self._worker is not None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(self._queue.join()), timeout=self._opt.stop_timeout_s)
            self._worker.cancel()
            with contextlib.suppress(BaseException):
                await self._worker
            self._worker = None
        if self._started and self._strategy is not None:
            try:
                await asyncio.wait_for(self._strategy.on_stop(self._ctx), timeout=self._opt.stop_timeout_s)
            except Exception:
                _LOG.exception("strategy on_stop raised")
        if self._data is not None:
            with contextlib.suppress(Exception):
                await self._data.close()

    async def _shutdown(self) -> None:
        self._fail_pending(ConnectionError("host shutting down"))
        await self._stop_strategy()
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with contextlib.suppress(BaseException):
                await task
        if self._conn.state != "CLOSED":
            self._conn.close(LinkCode.E_NORMAL, "host exit", now_us=self._link_now())
        await self._flush()
        self._transport.close()
