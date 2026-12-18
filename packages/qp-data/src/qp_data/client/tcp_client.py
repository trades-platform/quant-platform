"""Lightweight loopback TCP DataFeed & WindowFeed client for strategy hosts (doc/05 §2.3, R6)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from qp_contracts.enums import AdjustMode
from qp_contracts.ids import Symbol, TradingDay
from qp_contracts.model.market import BarBatch, DataStatusEvent, HistoryRequest, TickBatch, TradingCalendar
from qp_contracts.model.trigger import (
    FeedStatus,
    TriggerId,
    TriggerPeriod,
    WindowClose,
    WindowSubscribeAck,
)
from qp_contracts.ports.datafeed import Clock
from qp_contracts.wire.errors import WireError
from qp_contracts.wire.frame import MAX_FRAME_BYTES
from qp_data.client.calendar import FeedSessionCalendar
from qp_data.client.errors import (
    DataClientError,
    InstanceMismatchError,
    MixedSourceError,
    SnapshotAheadError,
)
from qp_data.client.protocol import (
    DATA_PROTO_MINOR,
    DataFrameDecoder,
    bar_batch_from_dict,
    calendar_from_dict,
    decode_data_body,
    encode_data_frame,
    feed_status_from_dict,
    history_req_to_dict,
    parse_loopback_addr,
    read_anchor_day,
    tick_batch_from_dict,
    window_ack_from_dict,
    window_close_from_dict,
)

WindowCloseCallback = Callable[[WindowClose], Awaitable[None]]
FeedStatusCallback = Callable[[FeedStatus], Awaitable[None]]
_CallbackItem = tuple[str, Literal["close", "status"], WindowClose | FeedStatus]

_LOGGER = logging.getLogger(__name__)


def _default_now_us() -> int:
    return time.time_ns() // 1000


@dataclass
class _RegisteredSub:
    group_id: TriggerId
    symbols: tuple[Symbol, ...]
    periods: tuple[TriggerPeriod, ...]
    on_close: WindowCloseCallback
    on_status: FeedStatusCallback
    ack: WindowSubscribeAck
    closed: bool = False
    queue: asyncio.Queue[_CallbackItem] = field(default_factory=asyncio.Queue)
    worker: asyncio.Task[None] | None = None


class TcpWindowSubscription:
    """Closable host-side WindowSubscription backed by TcpDataClient."""

    def __init__(self, client: TcpDataClient, entry: _RegisteredSub) -> None:
        self._client = client
        self._entry = entry

    @property
    def ack(self) -> WindowSubscribeAck:
        return self._entry.ack

    async def close(self) -> None:
        if self._entry.closed:
            return
        self._entry.closed = True
        await self._client._unsubscribe(self._entry)


class SnapshotDataFeed:
    """Pull-only DataFeed bound strictly to a callback's frozen `(feed_instance, visible_seq)` snapshot."""

    def __init__(self, client: TcpDataClient, *, feed_instance: str, visible_seq: int) -> None:
        if visible_seq < 0:
            raise ValueError(f"visible_seq must be >= 0, got {visible_seq}")
        self._client = client
        self.feed_instance = feed_instance
        self.visible_seq = visible_seq

    async def bars(
        self,
        *,
        symbol: Symbol,
        period: str,
        count: int,
        require_single_source: bool = False,
        adjust_mode: AdjustMode = "NONE",
    ) -> BarBatch:
        if count < 1:
            raise ValueError("count must be >= 1")
        return await self._client.fetch_bars(
            feed_instance=self.feed_instance,
            visible_seq=self.visible_seq,
            symbol=symbol,
            period=period,
            count=count,
            require_single_source=require_single_source,
            adjust_mode=adjust_mode,
        )

    async def history(self, req: HistoryRequest) -> BarBatch | TickBatch:
        return await self._client.fetch_history(
            feed_instance=self.feed_instance,
            visible_seq=self.visible_seq,
            req=req,
        )


def _raise_for_error(code: str, detail: str) -> None:
    if code == "E_MIXED_SOURCE":
        raise MixedSourceError(detail)
    if code == "E_INSTANCE_MISMATCH":
        raise InstanceMismatchError(detail)
    if code == "E_SNAPSHOT_AHEAD":
        raise SnapshotAheadError(detail)
    raise DataClientError(code, detail)


class TcpDataClient:
    """Lightweight loopback TCP client implementing WindowFeed and issuing snapshot-bound DataFeed handles.

    Honors R6: stdlib + qp_contracts only (zero service/store/sources/heavy imports).
    """

    def __init__(
        self,
        *,
        client_id: str,
        now_us_fn: Callable[[], int] | None = None,
        max_frame_bytes: int = MAX_FRAME_BYTES,
        request_timeout_s: float = 10.0,
    ) -> None:
        self.client_id = client_id
        self._now_us = now_us_fn or _default_now_us
        self._max_frame_bytes = max_frame_bytes
        self._request_timeout_s = request_timeout_s

        self._addr: str | None = None
        self._feed_instance: str | None = None
        self._active_source: str | None = None
        self._base_feed_seq: int = 0
        self._delivered_upto: int = 0
        self._session_template_ver: str = ""
        self._stale_dropped_cnt: int = 0

        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._next_req_id: int = 1
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._subs_by_id: dict[str, _RegisteredSub] = {}
        self._subs: list[_RegisteredSub] = []
        self._closed: bool = False
        self._calendar: TradingCalendar | None = None

    @property
    def feed_addr(self) -> str | None:
        return self._addr

    @property
    def feed_instance(self) -> str | None:
        return self._feed_instance

    @property
    def active_source(self) -> str | None:
        return self._active_source

    @property
    def delivered_upto(self) -> int:
        return self._delivered_upto

    @property
    def stale_dropped_cnt(self) -> int:
        return self._stale_dropped_cnt

    async def connect(self, addr: str, *, expected_instance: str | None = None) -> None:
        """Connect to a loopback 127.0.0.1:<port> qp-data server and complete hello/welcome."""
        host, port = parse_loopback_addr(addr)
        reader, writer = await asyncio.open_connection(host, port)
        try:
            hello = {
                "client_id": self.client_id,
                "proto_minor": DATA_PROTO_MINOR,
                "expected_instance": expected_instance,
            }
            writer.write(encode_data_frame("hello", hello, ts_us=self._now_us(), max_frame_bytes=self._max_frame_bytes))
            await writer.drain()
            decoder = DataFrameDecoder(max_frame_bytes=self._max_frame_bytes)
            welcome_env = await self._read_one_frame(reader, decoder)
            if welcome_env.t == "reject":
                code = str(welcome_env.p.get("code", "E_REJECTED"))
                reason = str(welcome_env.p.get("reason", "rejected"))
                _raise_for_error(code, reason)
            if welcome_env.t != "welcome":
                raise DataClientError("E_PROTOCOL", f"expected 'welcome', got {welcome_env.t!r}")
            inst = str(welcome_env.p["feed_instance"])
            if expected_instance is not None and inst != expected_instance:
                raise InstanceMismatchError(f"expected feed_instance={expected_instance!r}, got {inst!r}")
            self._addr = addr
            self._feed_instance = inst
            raw_src = welcome_env.p.get("active_source")
            self._active_source = str(raw_src) if isinstance(raw_src, str) else None
            self._base_feed_seq = int(welcome_env.p["base_feed_seq"])
            self._delivered_upto = int(welcome_env.p["delivered_upto"])
            self._session_template_ver = str(welcome_env.p.get("session_template_ver", ""))
            # The cached calendar belongs to the previous instance; never check a new feed's anchor day against it.
            self._calendar = None
            self._reader = reader
            self._writer = writer
            self._closed = False
            self._reader_task = asyncio.create_task(self._read_loop(reader, decoder, inst))
        except Exception:
            writer.close()
            await writer.wait_closed()
            raise

    async def handle_feed_changed(self, *, addr: str, instance: str) -> None:
        """Switch to a new qp-data instance (even if port is reused), re-fetch its trading calendar, resubscribe,
        and emit GAP (+SOURCE_CHANGED)."""
        if instance == self._feed_instance:
            return
        old_source = self._active_source
        await self._disconnect_transport()
        await self.connect(addr, expected_instance=instance)
        try:
            await self.calendar()
        except Exception as exc:  # resubscription must still happen; `_check_echo` re-fetches lazily
            _LOGGER.warning("calendar refresh after feed_changed failed: %s: %s", type(exc).__name__, exc)
        new_source = self._active_source
        now = self._now_us()
        source_changed = old_source is not None and new_source is not None and new_source != old_source
        active_subs = [s for s in self._subs if not s.closed]
        self._subs_by_id.clear()
        for entry in active_subs:
            ack = await self._send_subscribe(entry.group_id, entry.symbols, entry.periods)
            entry.ack = ack
            entry.queue = asyncio.Queue()
            self._start_sub_worker(entry)
            ev_source = new_source or old_source or "unknown"
            if source_changed:
                sc_ev = DataStatusEvent(
                    kind="SOURCE_CHANGED",
                    source=ev_source,
                    src_gen=0,
                    ts_us=now,
                    symbols=entry.symbols,
                    detail="feed_changed",
                )
                entry.queue.put_nowait(
                    (
                        instance,
                        "status",
                        FeedStatus(
                            subscription_id=ack.subscription_id,
                            feed_instance=instance,
                            event=sc_ev,
                            affected_periods=entry.periods,
                        ),
                    )
                )
            gap_ev = DataStatusEvent(
                kind="GAP",
                source=ev_source,
                src_gen=0,
                ts_us=now,
                symbols=entry.symbols,
                gap_start_us=now,
                gap_end_us=now,
                detail="feed_changed",
            )
            entry.queue.put_nowait(
                (
                    instance,
                    "status",
                    FeedStatus(
                        subscription_id=ack.subscription_id,
                        feed_instance=instance,
                        event=gap_ev,
                        affected_periods=entry.periods,
                    ),
                )
            )
            self._subs_by_id[ack.subscription_id] = entry
            await entry.queue.join()

    def snapshot(self, visible_seq: int | None = None) -> SnapshotDataFeed:
        """Return a pull-only DataFeed frozen at `(feed_instance, visible_seq)`."""
        if self._feed_instance is None:
            raise DataClientError("E_NOT_CONNECTED", "client is not connected")
        seq = self._delivered_upto if visible_seq is None else visible_seq
        if seq > self._delivered_upto:
            raise SnapshotAheadError(f"visible_seq {seq} > delivered_upto {self._delivered_upto}")
        return SnapshotDataFeed(self, feed_instance=self._feed_instance, visible_seq=seq)

    async def session_calendar(self, clock: Clock) -> FeedSessionCalendar:
        """Fetch trusted calendar from qp-data and return a read-only SessionCalendar."""
        cal = await self.calendar()
        return FeedSessionCalendar(cal, clock)

    # ------------------------------------------------------------------ WindowFeed

    async def subscribe_windows(
        self,
        *,
        group_id: TriggerId,
        symbols: Sequence[Symbol],
        periods: Sequence[TriggerPeriod],
        on_close: WindowCloseCallback,
        on_status: FeedStatusCallback,
    ) -> TcpWindowSubscription:
        ack = await self._send_subscribe(group_id, tuple(symbols), tuple(periods))
        entry = _RegisteredSub(
            group_id=group_id,
            symbols=ack.symbols,
            periods=ack.periods,
            on_close=on_close,
            on_status=on_status,
            ack=ack,
        )
        self._start_sub_worker(entry)
        self._subs.append(entry)
        self._subs_by_id[ack.subscription_id] = entry
        return TcpWindowSubscription(self, entry)

    async def calendar(self) -> TradingCalendar:
        resp = await self._request("calendar_req", {})
        self._calendar = calendar_from_dict(resp["calendar"])
        return self._calendar

    async def sessions(self, day: TradingDay) -> tuple[tuple[int, int], ...]:
        resp = await self._request("sessions_req", {"day": day})
        raw_sessions = resp["sessions"]
        return tuple((int(pair[0]), int(pair[1])) for pair in raw_sessions)

    # ------------------------------------------------------------------ Pull requests

    async def fetch_bars(
        self,
        *,
        feed_instance: str,
        visible_seq: int | None,
        symbol: Symbol,
        period: str,
        count: int,
        require_single_source: bool = False,
        adjust_mode: AdjustMode = "NONE",
    ) -> BarBatch:
        if self._feed_instance is not None and feed_instance != self._feed_instance:
            raise InstanceMismatchError(f"stale feed_instance {feed_instance!r} != active {self._feed_instance!r}")
        resp = await self._request(
            "bars_req",
            {
                "feed_instance": feed_instance,
                "visible_seq": visible_seq,
                "symbol": symbol,
                "period": period,
                "count": count,
                "require_single_source": require_single_source,
                "adjust_mode": adjust_mode,
            },
        )
        batch = bar_batch_from_dict(resp["batch"])
        await self._check_echo(batch, adjust_mode)
        return batch

    async def _check_echo(self, batch: BarBatch, adjust_mode: AdjustMode) -> None:
        """The batch must echo the requested mode, and a front-adjusted one the anchor day D computed from this
        client's own calendar; otherwise it is a protocol error and nothing reaches the strategy (an older server
        that ignores `adjust_mode` answers unadjusted prices labelled NONE)."""
        if batch.adjust_mode != adjust_mode:
            raise DataClientError(
                "E_PROTOCOL", f"requested adjust_mode {adjust_mode} but the feed answered {batch.adjust_mode}"
            )
        if batch.anchor_day is None:
            return
        calendar = self._calendar if self._calendar is not None else await self.calendar()
        expected = read_anchor_day(calendar, self._now_us())
        if batch.anchor_day != expected:
            raise DataClientError(
                "E_PROTOCOL", f"anchor_day {batch.anchor_day} differs from the client's read anchor {expected}"
            )

    async def fetch_history(
        self,
        *,
        feed_instance: str,
        visible_seq: int | None,
        req: HistoryRequest,
        require_single_source: bool = False,
    ) -> BarBatch | TickBatch:
        if self._feed_instance is not None and feed_instance != self._feed_instance:
            raise InstanceMismatchError(f"stale feed_instance {feed_instance!r} != active {self._feed_instance!r}")
        resp = await self._request(
            "history_req",
            {
                "feed_instance": feed_instance,
                "visible_seq": visible_seq,
                "request": history_req_to_dict(req),
                "require_single_source": require_single_source,
            },
        )
        if resp.get("bar_batch") is not None:
            batch = bar_batch_from_dict(resp["bar_batch"])
            await self._check_echo(batch, req.adjust_mode)
            return batch
        if resp.get("tick_batch") is not None:
            if req.adjust_mode != "NONE":
                raise DataClientError("E_PROTOCOL", f"ticks cannot answer adjust_mode {req.adjust_mode}")
            return tick_batch_from_dict(resp["tick_batch"])
        raise DataClientError("E_BAD_FRAME", "history response missing batch payload")

    # ------------------------------------------------------------------ Lifecycle & internals

    async def close(self) -> None:
        self._closed = True
        await self._disconnect_transport()
        self._subs.clear()
        self._subs_by_id.clear()

    def _start_sub_worker(self, entry: _RegisteredSub) -> None:
        if entry.worker is not None and not entry.worker.done():
            return
        entry.worker = asyncio.create_task(self._sub_callback_loop(entry))

    async def _stop_sub_worker(self, entry: _RegisteredSub) -> None:
        worker = entry.worker
        entry.worker = None
        while not entry.queue.empty():
            try:
                entry.queue.get_nowait()
                entry.queue.task_done()
            except asyncio.QueueEmpty:
                break
        if worker is not None and not worker.done() and worker is not asyncio.current_task():
            worker.cancel()
            try:
                await worker
            except asyncio.CancelledError:
                pass

    @staticmethod
    def _is_sub_closed(entry: _RegisteredSub) -> bool:
        return entry.closed

    async def _sub_callback_loop(self, entry: _RegisteredSub) -> None:
        try:
            while not self._is_sub_closed(entry):
                item_instance, kind, payload = await entry.queue.get()
                try:
                    if item_instance != self._feed_instance:
                        self._stale_dropped_cnt += 1
                        continue
                    if self._is_sub_closed(entry):
                        continue
                    if kind == "close" and isinstance(payload, WindowClose):
                        await entry.on_close(payload)
                    elif kind == "status" and isinstance(payload, FeedStatus):
                        await entry.on_status(payload)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    _LOGGER.exception("unhandled exception in TcpDataClient %s callback", kind)
                finally:
                    entry.queue.task_done()
        except asyncio.CancelledError:
            raise

    async def _disconnect_transport(self) -> None:
        task = self._reader_task
        self._reader_task = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        for entry in list(self._subs):
            await self._stop_sub_worker(entry)
        writer = self._writer
        self._writer = None
        self._reader = None
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(DataClientError("E_DISCONNECTED", "connection closed"))
        self._pending.clear()

    async def _send_subscribe(
        self,
        group_id: TriggerId,
        symbols: Sequence[Symbol],
        periods: Sequence[TriggerPeriod],
    ) -> WindowSubscribeAck:
        resp = await self._request(
            "sub_windows_req",
            {"group_id": group_id, "symbols": list(symbols), "periods": list(periods)},
        )
        return window_ack_from_dict(resp["ack"])

    async def _unsubscribe(self, entry: _RegisteredSub) -> None:
        self._subs_by_id.pop(entry.ack.subscription_id, None)
        await self._stop_sub_worker(entry)
        if self._writer is None or self._closed:
            return
        try:
            await self._request("unsub_windows_req", {"subscription_id": entry.ack.subscription_id})
        except DataClientError:
            pass

    async def _request(self, msg_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        writer = self._writer
        if writer is None:
            raise DataClientError("E_NOT_CONNECTED", "client is not connected")
        req_id = self._next_req_id
        self._next_req_id += 1
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut
        body = dict(payload)
        body["req_id"] = req_id
        frame = encode_data_frame(msg_type, body, ts_us=self._now_us(), max_frame_bytes=self._max_frame_bytes)
        writer.write(frame)
        await writer.drain()
        try:
            resp = await asyncio.wait_for(fut, timeout=self._request_timeout_s)
        finally:
            self._pending.pop(req_id, None)
        if resp.get("status") != "OK":
            code = str(resp.get("code") or "E_ERROR")
            detail = str(resp.get("detail") or "request failed")
            _raise_for_error(code, detail)
        return resp

    async def _read_one_frame(self, reader: asyncio.StreamReader, decoder: DataFrameDecoder) -> Any:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                raise DataClientError("E_EOF", "server closed connection during handshake")
            frames = decoder.feed(chunk)
            if frames:
                return decode_data_body(frames[0])

    async def _read_loop(
        self,
        reader: asyncio.StreamReader,
        decoder: DataFrameDecoder,
        conn_instance: str,
    ) -> None:
        try:
            while True:
                chunk = await reader.read(65536)
                if not chunk:
                    break
                for raw in decoder.feed(chunk):
                    env = decode_data_body(raw)
                    await self._dispatch(env.t, env.p, conn_instance)
        except asyncio.CancelledError:
            raise
        except (OSError, WireError, DataClientError):
            pass
        finally:
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(DataClientError("E_DISCONNECTED", "server disconnected"))

    async def _dispatch(self, msg_type: str, payload: dict[str, Any], conn_instance: str) -> None:
        if conn_instance != self._feed_instance:
            self._stale_dropped_cnt += 1
            return
        if msg_type.endswith("_resp"):
            req_id = payload.get("req_id")
            if isinstance(req_id, int) and not isinstance(req_id, bool):
                fut = self._pending.get(req_id)
                if fut is not None and not fut.done():
                    fut.set_result(payload)
            return
        if msg_type == "window_close":
            wc = window_close_from_dict(payload)
            if wc.feed_instance != self._feed_instance:
                self._stale_dropped_cnt += 1
                return
            if wc.delivered_upto > self._delivered_upto:
                self._delivered_upto = wc.delivered_upto
            sub = self._subs_by_id.get(wc.subscription_id)
            if sub is not None and not sub.closed:
                sub.queue.put_nowait((wc.feed_instance, "close", wc))
            return
        if msg_type == "feed_status":
            fs = feed_status_from_dict(payload)
            if fs.feed_instance != self._feed_instance:
                self._stale_dropped_cnt += 1
                return
            if fs.event.kind == "SOURCE_CHANGED":
                self._active_source = fs.event.source
            sub = self._subs_by_id.get(fs.subscription_id)
            if sub is not None and not sub.closed:
                sub.queue.put_nowait((fs.feed_instance, "status", fs))
            return
        if msg_type == "heartbeat":
            inst = payload.get("feed_instance")
            if inst != self._feed_instance:
                self._stale_dropped_cnt += 1
                return
            upto = payload.get("delivered_upto")
            if isinstance(upto, int) and not isinstance(upto, bool) and upto > self._delivered_upto:
                self._delivered_upto = upto
            return
        if msg_type == "bye":
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(DataClientError("E_BYE", str(payload.get("reason") or "bye")))
