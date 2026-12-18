"""Loopback 127.0.0.1 TCP server exposing DataFeed (pull) and WindowFeed (push) (doc/05 §2.2-§2.3)."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from qp_contracts.ids import RunId, Symbol, TradingDay
from qp_contracts.model.ctl_views import DataSubscribersPage, DataSubscriberView
from qp_contracts.model.market import BarBatch, DataStatusEvent, Quote, SourceSegment, TickBatch
from qp_contracts.model.trigger import (
    FeedStatus,
    TriggerId,
    TriggerPeriod,
    TriggerPlanLimits,
    WindowClose,
    WindowSubscribeAck,
)
from qp_contracts.ports.datafeed import Clock
from qp_contracts.rules import (
    CN_A_SESSION_TEMPLATE_VER,
    TRIGGER_PERIOD_MINUTES,
    bar_windows,
    cn_a_sessions,
    is_bar_period,
)
from qp_contracts.wire.errors import WireCode, WireError
from qp_contracts.wire.frame import MAX_FRAME_BYTES
from qp_data.client.calendar import exchange_trading_day
from qp_data.client.errors import MixedSourceError
from qp_data.client.protocol import (
    ADJUST_MODES,
    DataFrameDecoder,
    bar_batch_to_dict,
    calendar_to_dict,
    decode_data_body,
    encode_data_frame,
    feed_status_to_dict,
    history_req_from_dict,
    tick_batch_to_dict,
    window_ack_to_dict,
    window_close_to_dict,
)
from qp_data.service.aggregator import SealedWindow
from qp_data.service.inspect import (
    INSPECT_MAX_FRAME_BYTES,
    INSPECT_REQUESTS,
    InspectContext,
    InspectError,
    MaintStatus,
)
from qp_data.service.inspect import handle as handle_inspect
from qp_data.service.read_path import Generation
from qp_data.service.router import SourceRouter
from qp_data.service.stdio_health import paginate_subscribers
from qp_data.sources.base import DataSourceError
from qp_data.store.memory import assert_single_source


@dataclass
class _WindowSubState:
    subscription_id: str
    group_id: TriggerId
    symbols: tuple[Symbol, ...]
    periods: tuple[TriggerPeriod, ...]
    effective_from_us: int
    ack: WindowSubscribeAck


@dataclass
class _ClientConn:
    client_id: str
    writer: asyncio.StreamWriter
    max_queue: int
    subs: dict[str, _WindowSubState] = field(default_factory=dict)
    outbound: deque[bytes] = field(default_factory=deque)
    sent_seqs: set[int] = field(default_factory=set)
    delivered_upto: int = 0
    dropped_cnt: int = 0
    last_delivered_us: int | None = None
    closed: bool = False

    def mark_sent(self, seq: int) -> int:
        self.sent_seqs.add(seq)
        while self.delivered_upto + 1 in self.sent_seqs:
            self.delivered_upto += 1
        return self.delivered_upto

    def upto_if_sent(self, seq: int) -> int:
        """The contiguous watermark this connection would reach once `seq` is sent (no state change)."""
        upto = self.delivered_upto
        while upto + 1 == seq or upto + 1 in self.sent_seqs:
            upto += 1
        return upto

    async def send_frame(self, raw: bytes, *, now_us: int) -> bool:
        if self.closed:
            return False
        if len(self.outbound) >= self.max_queue:
            self.dropped_cnt += 1
            return False
        self.outbound.append(raw)
        try:
            while self.outbound:
                chunk = self.outbound.popleft()
                self.writer.write(chunk)
            await self.writer.drain()
            self.last_delivered_us = now_us
            return True
        except OSError:
            self.closed = True
            return False


class DataFeedServer:
    """Loopback 127.0.0.1 TCP server backing qp-data's DataFeed and WindowFeed endpoints."""

    def __init__(
        self,
        *,
        router: SourceRouter,
        clock: Clock,
        feed_instance: str,
        run_id: RunId = "1:1",
        max_frame_bytes: int = MAX_FRAME_BYTES,
        max_client_queue: int = 512,
        max_window_cells: int = TriggerPlanLimits().max_window_cells,
    ) -> None:
        self._router = router
        self._clock = clock
        self._feed_instance = feed_instance
        self._run_id = run_id
        self._max_frame_bytes = max_frame_bytes
        self._max_client_queue = max_client_queue
        self._max_window_cells = max_window_cells
        self.isolated_cnt: int = 0
        self._maint: MaintStatus | None = None

        self._server: asyncio.Server | None = None
        self._addr: str | None = None
        self._clients: list[_ClientConn] = []
        self._next_sub_n: int = 0
        self._seq: int = 0
        self._published_seqs: set[int] = set()
        self._global_delivered_upto: int = 0
        # T(s): the market time a snapshot frozen at seq s may see. Window seqs carry their boundary; seqs without a
        # window (day barrier) inherit the previous value; the instance starts at started_us - allowed_lateness.
        agg = router.aggregator
        self._seq_t: dict[int, int] = {0: agg.started_us - agg.allowed_lateness_us}

        self._router.add_status_listener(self._on_status_event)
        self._router.add_roll_listener(self._on_roll)

    def attach_maint(self, maint: MaintStatus) -> None:
        """Serve `maint_result_req` and the summary's maintenance fields from `maint` (read-only)."""
        self._maint = maint

    @property
    def feed_instance(self) -> str:
        return self._feed_instance

    @property
    def run_id(self) -> RunId:
        return self._run_id

    @property
    def feed_addr(self) -> str | None:
        return self._addr

    @property
    def current_seq(self) -> int:
        return self._seq

    async def start(self, *, host: str = "127.0.0.1", port: int = 0) -> str:
        """Bind loopback TCP server strictly on 127.0.0.1 (refuses any non-loopback address)."""
        if host != "127.0.0.1":
            raise ValueError(f"DataFeedServer must bind strictly to 127.0.0.1, got {host!r}")
        self._server = await asyncio.start_server(self._handle_client, host=host, port=port)
        socks = self._server.sockets
        if not socks:
            raise RuntimeError("DataFeedServer failed to bind socket")
        bound_host, bound_port = socks[0].getsockname()[:2]
        self._addr = f"{bound_host}:{bound_port}"
        return self._addr

    async def stop(self) -> None:
        for client in list(self._clients):
            client.closed = True
            client.writer.close()
            try:
                await client.writer.wait_closed()
            except OSError:
                pass
        self._clients.clear()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    def subscribers_snapshot(self) -> tuple[DataSubscriberView, ...]:
        out: list[DataSubscriberView] = []
        for client in self._clients:
            if client.closed:
                continue
            out.append(
                DataSubscriberView(
                    strategy_id=client.client_id,
                    queue_depth=len(client.outbound),
                    dropped_cnt=client.dropped_cnt,
                    last_delivered_us=client.last_delivered_us,
                )
            )
        return tuple(out)

    def data_subscribers(self, *, after: str | None = None, limit: int = 100) -> DataSubscribersPage:
        return paginate_subscribers(self.subscribers_snapshot(), after=after, limit=limit)

    # ------------------------------------------------------------------ Sealing & Push

    async def ingest_quote(self, quote: Quote) -> list[DataStatusEvent]:
        return await self._router.ingest_quote(quote)

    async def seal_due_deadline(self, now_us: int | None = None) -> list[SealedWindow]:
        """Seal all windows whose deadline `end_us + allowed_lateness_us <= now_us` has passed and push batches."""
        now = self._clock.now_us() if now_us is None else now_us
        self._router.ensure_day(now)
        sealed = self._router.aggregator.check_deadline_seals(now)
        await self._publish_sealed_windows(sealed)
        self._router.history_service.maybe_schedule(now)
        return sealed

    # ------------------------------------------------------------------ sequence numbers

    @property
    def epoch_seq(self) -> int:
        return self._router.epoch_seq

    def _alloc_seq(self, t_us: int | None) -> int:
        """The single sequence allocation point (window seals and day barriers), never interleaved."""
        prev_t = self._t_of(self._seq)
        self._seq += 1
        self._seq_t[self._seq] = prev_t if t_us is None else t_us
        return self._seq

    def _t_of(self, vis: int | None) -> int:
        seq = self._seq if vis is None else vis
        t = self._seq_t.get(seq)
        if t is not None:
            return t
        known = [k for k in self._seq_t if k <= seq]
        return self._seq_t[max(known)] if known else self._seq_t[min(self._seq_t)]

    def _publish_seq(self, seq: int) -> None:
        self._published_seqs.add(seq)
        while self._global_delivered_upto + 1 in self._published_seqs:
            self._global_delivered_upto += 1

    def _on_roll(self, day: TradingDay | None) -> None:
        """epoch_seq(D), atomically: record it, advance the global watermark, mark it sent on every connection
        (new connections get it in their handshake base); then recycle the previous day's sequence indices."""
        seq = self._alloc_seq(None)
        self._router.epoch_seq = seq
        self._publish_seq(seq)
        for client in self._clients:
            if not client.closed:
                client.mark_sent(seq)
        for old in [k for k in self._seq_t if k < seq]:
            del self._seq_t[old]
        self._published_seqs = {s for s in self._published_seqs if s > self._global_delivered_upto}
        for client in self._clients:
            client.sent_seqs = {s for s in client.sent_seqs if s > client.delivered_upto}

    async def advance_watermark(
        self,
        source_id: str,
        src_gen: int,
        watermark_us: int,
        *,
        covers_inclusive: bool = False,
        now_us: int | None = None,
    ) -> list[SealedWindow]:
        """Seal all windows proven complete by upstream watermark and push batches."""
        now = self._clock.now_us() if now_us is None else now_us
        self._router.ensure_day(now)
        sealed = self._router.aggregator.check_watermark_seals(
            source_id,
            src_gen,
            watermark_us,
            covers_inclusive=covers_inclusive,
            now_us=now,
        )
        await self._publish_sealed_windows(sealed)
        return sealed

    async def send_heartbeats(self) -> None:
        now = self._clock.now_us()
        self._router.ensure_day(now)
        for client in list(self._clients):
            if client.closed:
                continue
            await client.send_frame(self._heartbeat_frame(client, now), now_us=now)

    def _heartbeat_frame(self, client: _ClientConn, now: int) -> bytes:
        return encode_data_frame(
            "heartbeat",
            {
                "feed_instance": self._feed_instance,
                "delivered_upto": client.delivered_upto,
                "server_us": now,
            },
            ts_us=now,
            max_frame_bytes=self._max_frame_bytes,
        )

    async def _publish_sealed_windows(self, sealed_list: Sequence[SealedWindow]) -> None:
        if not sealed_list:
            return
        # Group sealed periods sharing the same (day, end_us) boundary so multi-period WindowClose merges them.
        by_boundary: dict[tuple[TradingDay, int], list[SealedWindow]] = {}
        for sw in sealed_list:
            by_boundary.setdefault((sw.day, sw.end_us), []).append(sw)

        for (day, end_us), windows in sorted(by_boundary.items()):
            windows.sort(key=lambda w: TRIGGER_PERIOD_MINUTES[w.period])
            by_period = {w.period: w for w in windows}
            released_us = max(w.released_us for w in windows)
            seq = self._alloc_seq(end_us)
            for sw in windows:
                self._router.publish_sealed(sw, publish_seq=seq)
            self._publish_seq(seq)

            now = self._clock.now_us()
            for client in list(self._clients):
                if client.closed:
                    continue
                due_subs = [
                    sub
                    for sub in sorted(client.subs.values(), key=lambda s: s.group_id)
                    if end_us > sub.effective_from_us and any(p in by_period for p in sub.periods)
                ]
                if not due_subs:
                    # Boundary not subscribed by this client still advances its contiguous watermark.
                    client.mark_sent(seq)
                    continue
                upto = client.upto_if_sent(seq)
                frames: list[bytes] = []
                try:
                    for sub in due_subs:
                        slices = tuple(
                            self._router.aggregator.build_slice(sw, symbols=sub.symbols)
                            for sw in (by_period.get(period) for period in sub.periods)
                            if sw is not None
                        )
                        wc = WindowClose(
                            subscription_id=sub.subscription_id,
                            feed_instance=self._feed_instance,
                            feed_seq=seq,
                            delivered_upto=upto,
                            group_id=sub.group_id,
                            trading_day=day,
                            end_us=end_us,
                            released_us=released_us,
                            slices=slices,
                            complete=all(s.complete for s in slices),
                        )
                        frames.append(
                            encode_data_frame(
                                "window_close",
                                window_close_to_dict(wc),
                                ts_us=now,
                                max_frame_bytes=self._max_frame_bytes,
                            )
                        )
                except WireError:
                    # Frame over the limit: isolate only this connection (it reconnects and rebuilds); the
                    # sequence is never recorded as delivered to it and the other subscribers still get theirs.
                    self._isolate(client)
                    continue
                client.mark_sent(seq)
                for frame in frames:
                    await client.send_frame(frame, now_us=now)

    def _isolate(self, client: _ClientConn) -> None:
        self.isolated_cnt += 1
        client.closed = True
        client.writer.close()

    async def _on_status_event(self, ev: DataStatusEvent) -> None:
        now = self._clock.now_us()
        day = exchange_trading_day(ev.ts_us)
        is_td = self._router.calendar.is_trading_day(day)
        for client in list(self._clients):
            if client.closed:
                continue
            for sub in list(client.subs.values()):
                if ev.symbols and not any(s in sub.symbols for s in ev.symbols):
                    continue
                aff_start: int | None = None
                aff_end: int | None = None
                if is_td:
                    hits = [(s, e) for p in sub.periods for s, e in bar_windows(day, p) if s <= ev.ts_us < e]
                    if hits:
                        aff_start = min(s for s, _ in hits)
                        aff_end = max(e for _, e in hits)
                fs = FeedStatus(
                    subscription_id=sub.subscription_id,
                    feed_instance=self._feed_instance,
                    event=ev,
                    affected_periods=sub.periods,
                    affected_start_us=aff_start,
                    affected_end_us=aff_end,
                )
                if ev.kind == "RECOVERED":
                    # Watermark first: the connection must hold every sequence the recovery depends on.
                    await client.send_frame(self._heartbeat_frame(client, now), now_us=now)
                frame = encode_data_frame(
                    "feed_status",
                    feed_status_to_dict(fs),
                    ts_us=now,
                    max_frame_bytes=self._max_frame_bytes,
                )
                await client.send_frame(frame, now_us=now)

    # ------------------------------------------------------------------ Client Connection Handling

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        decoder = DataFrameDecoder(max_frame_bytes=self._max_frame_bytes)
        client: _ClientConn | None = None
        try:
            hello_env = await self._read_handshake(reader, decoder)
            if hello_env is None or hello_env.t != "hello":
                return
            expected_inst = hello_env.p.get("expected_instance")
            now = self._clock.now_us()
            if expected_inst is not None and expected_inst != self._feed_instance:
                rej = encode_data_frame(
                    "reject",
                    {"code": "E_INSTANCE_MISMATCH", "reason": f"instance {self._feed_instance!r} != {expected_inst!r}"},
                    ts_us=now,
                    max_frame_bytes=self._max_frame_bytes,
                )
                writer.write(rej)
                await writer.drain()
                return
            client_id = str(hello_env.p.get("client_id", "unknown"))
            client = _ClientConn(client_id=client_id, writer=writer, max_queue=self._max_client_queue)
            # Barrier first: a connection made after midnight gets epoch_seq(D) in its handshake base.
            self._router.ensure_day(now)
            client.delivered_upto = self._global_delivered_upto
            self._clients.append(client)

            welcome = encode_data_frame(
                "welcome",
                {
                    "feed_instance": self._feed_instance,
                    "base_feed_seq": client.delivered_upto,
                    "delivered_upto": client.delivered_upto,
                    "session_template_ver": CN_A_SESSION_TEMPLATE_VER,
                    "server_us": now,
                    "active_source": self._router.active_signal_source_id,
                },
                ts_us=now,
                max_frame_bytes=self._max_frame_bytes,
            )
            await client.send_frame(welcome, now_us=now)

            while not client.closed:
                chunk = await reader.read(65536)
                if not chunk:
                    break
                for body in decoder.feed(chunk):
                    env = decode_data_body(body)
                    await self._handle_request(client, env.t, env.p)
        except (OSError, WireError, asyncio.CancelledError):
            pass
        finally:
            if client is not None:
                client.closed = True
                if client in self._clients:
                    self._clients.remove(client)
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def _read_handshake(self, reader: asyncio.StreamReader, decoder: DataFrameDecoder) -> Any:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                return None
            frames = decoder.feed(chunk)
            if frames:
                return decode_data_body(frames[0])

    async def _send_resp(self, client: _ClientConn, msg_type: str, payload: dict[str, Any]) -> None:
        now = self._clock.now_us()
        frame = encode_data_frame(msg_type, payload, ts_us=now, max_frame_bytes=self._max_frame_bytes)
        await client.send_frame(frame, now_us=now)

    async def _handle_request(self, client: _ClientConn, msg_type: str, p: dict[str, Any]) -> None:
        req_id = int(p.get("req_id", 0))
        resp_type = msg_type[:-4] + "_resp" if msg_type.endswith("_req") else "err_resp"
        try:
            self._router.ensure_day()
            if msg_type == "bars_req":
                batch = await self._handle_bars_req(client, p)
                await self._send_resp(
                    client,
                    resp_type,
                    {"req_id": req_id, "status": "OK", "batch": bar_batch_to_dict(batch)},
                )
            elif msg_type == "history_req":
                res = await self._handle_history_req(client, p)
                if isinstance(res, BarBatch):
                    await self._send_resp(
                        client,
                        resp_type,
                        {"req_id": req_id, "status": "OK", "bar_batch": bar_batch_to_dict(res), "tick_batch": None},
                    )
                else:
                    await self._send_resp(
                        client,
                        resp_type,
                        {"req_id": req_id, "status": "OK", "bar_batch": None, "tick_batch": tick_batch_to_dict(res)},
                    )
            elif msg_type == "calendar_req":
                await self._send_resp(
                    client,
                    resp_type,
                    {"req_id": req_id, "status": "OK", "calendar": calendar_to_dict(self._router.calendar)},
                )
            elif msg_type == "sessions_req":
                day = str(p["day"])
                sess = cn_a_sessions(day) if self._router.calendar.is_trading_day(day) else ()
                await self._send_resp(
                    client,
                    resp_type,
                    {"req_id": req_id, "status": "OK", "sessions": [[s, e] for s, e in sess]},
                )
            elif msg_type == "sub_windows_req":
                ack = self._handle_sub_windows(client, p)
                await self._send_resp(
                    client,
                    resp_type,
                    {"req_id": req_id, "status": "OK", "ack": window_ack_to_dict(ack)},
                )
            elif msg_type == "unsub_windows_req":
                sub_id = str(p["subscription_id"])
                client.subs.pop(sub_id, None)
                await self._send_resp(client, resp_type, {"req_id": req_id, "status": "OK"})
            elif msg_type in INSPECT_REQUESTS:
                await self._send_inspect(client, msg_type, resp_type, req_id, p)
            else:
                await self._send_resp(
                    client,
                    resp_type,
                    {"req_id": req_id, "status": "ERR", "code": "E_UNKNOWN_MSG", "detail": f"unknown {msg_type!r}"},
                )
        except MixedSourceError as exc:
            await self._send_resp(
                client,
                resp_type,
                {"req_id": req_id, "status": "ERR", "code": exc.code, "detail": str(exc)},
            )
        except DataSourceError as exc:
            await self._send_resp(
                client,
                resp_type,
                {"req_id": req_id, "status": "ERR", "code": exc.code, "detail": str(exc)},
            )
        except InspectError as exc:
            await self._send_resp(
                client,
                resp_type,
                {"req_id": req_id, "status": "ERR", "code": exc.code, "detail": exc.detail},
            )
        except _ServerReqError as exc:
            await self._send_resp(
                client,
                resp_type,
                {"req_id": req_id, "status": "ERR", "code": exc.code, "detail": exc.detail},
            )
        except (KeyError, ValueError, TypeError) as exc:
            await self._send_resp(
                client,
                resp_type,
                {"req_id": req_id, "status": "ERR", "code": "E_BAD_REQUEST", "detail": str(exc)},
            )

    async def _send_inspect(
        self, client: _ClientConn, msg_type: str, resp_type: str, req_id: int, p: dict[str, Any]
    ) -> None:
        """Read-only cache inspection: answered from the in-memory stores, never larger than 512 KiB.

        Every answer is stamped with the server clock reading (`as_of_us`) and the read-path generation
        `{day, rolls}`, so a paged inspection can tell when the trading day changed between two pages.
        """
        now = self._clock.now_us()
        day, rolls = self._router.generation
        ctx = InspectContext(
            router=self._router,
            feed_instance=self._feed_instance,
            run_id=self._run_id,
            current_seq=self._seq,
            t_cut_us=self._t_of(None),
            isolated_conns=self.isolated_cnt,
            now_us=now,
            maint=self._maint,
        )
        key, body = handle_inspect(ctx, msg_type, p)
        payload = {
            "req_id": req_id,
            "status": "OK",
            "as_of_us": now,
            "generation": {"day": day, "rolls": rolls},
            key: body,
        }
        try:
            frame = encode_data_frame(
                resp_type,
                payload,
                ts_us=now,
                max_frame_bytes=min(self._max_frame_bytes, INSPECT_MAX_FRAME_BYTES),
            )
        except WireError as exc:
            if exc.code is not WireCode.E_FRAME_TOO_LARGE:
                raise
            raise InspectError("E_CAPACITY", f"inspection answer exceeds {INSPECT_MAX_FRAME_BYTES} bytes") from exc
        await client.send_frame(frame, now_us=now)

    def _check_snapshot(self, client: _ClientConn, p: dict[str, Any], *, period: str | None = None) -> int | None:
        inst = str(p["feed_instance"])
        if inst != self._feed_instance:
            raise _ServerReqError("E_INSTANCE_MISMATCH", f"requested {inst!r} != active {self._feed_instance!r}")
        if period is not None and is_bar_period(period) and self._router.day is None:
            # Checked before any snapshot-expiry check: there is no read anchor at all.
            raise _ServerReqError("E_CALENDAR", "the trading calendar does not cover today: no read anchor day")
        vis = p.get("visible_seq")
        if vis is None:
            return None
        if isinstance(vis, bool) or not isinstance(vis, int) or vis < 0:
            raise _ServerReqError("E_BAD_REQUEST", f"invalid visible_seq {vis!r}")
        if vis > client.delivered_upto:
            raise _ServerReqError("E_SNAPSHOT_AHEAD", f"visible_seq {vis} > delivered_upto {client.delivered_upto}")
        if vis < self._router.epoch_seq:
            raise _ServerReqError(
                "E_SNAPSHOT_EXPIRED", f"visible_seq {vis} predates today's day barrier {self._router.epoch_seq}"
            )
        return vis

    def _expect_gen(self, gen: Generation) -> None:
        self._router.ensure_day()
        if self._router.generation != gen:
            raise _ServerReqError("E_SNAPSHOT_EXPIRED", "the trading day changed during the read")

    @staticmethod
    def _adjust_mode(raw: object) -> str:
        mode = "NONE" if raw is None else raw
        if not isinstance(mode, str) or mode not in ADJUST_MODES:
            raise _ServerReqError("E_ADJUST_UNSUPPORTED", f"unknown adjust_mode {mode!r}")
        return mode

    async def _handle_bars_req(self, client: _ClientConn, p: dict[str, Any]) -> BarBatch:
        vis = self._check_snapshot(client, p, period=str(p["period"]))
        gen = self._router.generation
        period = str(p["period"])
        mode = self._adjust_mode(p.get("adjust_mode"))
        single = bool(p.get("require_single_source", False))
        if is_bar_period(period):
            batch = await self._router.history_service.read(
                symbol=str(p["symbol"]),
                period=period,
                adjust_mode=mode,
                t_us=self._t_of(vis),
                max_seq=vis,
                gen=gen,
                count=int(p["count"]),
                require_single_source=single,
            )
        else:
            if mode != "NONE":
                raise _ServerReqError("E_ADJUST_UNSUPPORTED", f"{period} is served unadjusted only")
            batch = self._router.cache.bars(
                symbol=str(p["symbol"]), period=period, count=int(p["count"]), max_seq=vis, require_single_source=single
            )
        self._expect_gen(gen)
        return batch

    async def _handle_history_req(self, client: _ClientConn, p: dict[str, Any]) -> BarBatch | TickBatch:
        raw_req = p["request"]
        vis = self._check_snapshot(client, p, period=str(raw_req["period"]) if isinstance(raw_req, dict) else None)
        gen = self._router.generation
        if isinstance(raw_req, dict):
            self._adjust_mode(raw_req.get("adjust_mode"))
        req = history_req_from_dict(raw_req)
        req_single = bool(p.get("require_single_source", False))
        t_us = self._t_of(vis)

        if is_bar_period(req.period):
            if len(req.symbols) != 1:
                raise _ServerReqError("E_BAD_REQUEST", "history() serves exactly one symbol per request")
            batch = await self._router.history_service.read(
                symbol=req.symbols[0],
                period=req.period,
                adjust_mode=req.adjust_mode,
                t_us=t_us,
                max_seq=vis,
                gen=gen,
                start_us=req.start_us,
                end_us=req.end_us,
                require_single_source=req_single,
            )
            self._expect_gen(gen)
            return batch

        # Ticks and periods outside the vocabulary: unadjusted passthrough fenced at the snapshot's market time.
        if req.adjust_mode != "NONE":
            raise _ServerReqError("E_ADJUST_UNSUPPORTED", f"{req.period} history is served unadjusted only")
        upstream = await self._router.history(req, require_single_source=False)
        self._expect_gen(gen)
        if isinstance(upstream, TickBatch):
            fenced_tick = _fence_tick_batch(upstream, start_us=req.start_us, end_us=req.end_us, cutoff_us=t_us)
            if req_single:
                assert_single_source(fenced_tick)
            return fenced_tick
        fenced_bar = _fence_bar_batch(upstream, start_us=req.start_us, end_us=req.end_us, cutoff_us=t_us, lateness_us=0)
        if req_single:
            assert_single_source(fenced_bar)
        return fenced_bar

    def _handle_sub_windows(self, client: _ClientConn, p: dict[str, Any]) -> WindowSubscribeAck:
        group_id = str(p["group_id"])
        raw_syms = p["symbols"]
        raw_periods = p["periods"]
        if not isinstance(raw_syms, list) or not raw_syms or len(set(raw_syms)) != len(raw_syms):
            raise _ServerReqError("E_BAD_REQUEST", "symbols must be non-empty and unique")
        if not isinstance(raw_periods, list) or not raw_periods or len(set(raw_periods)) != len(raw_periods):
            raise _ServerReqError("E_BAD_REQUEST", "periods must be non-empty and unique")
        periods: list[TriggerPeriod] = []
        for per in raw_periods:
            if not isinstance(per, str) or not is_bar_period(per):
                raise _ServerReqError("E_UNSUPPORTED", f"unsupported trigger period {per!r}")
            periods.append(per)
        cells = len(raw_syms) * len(periods)
        if cells > self._max_window_cells:
            raise _ServerReqError(
                "E_CAPACITY", f"{cells} symbol-period cells exceed max_window_cells={self._max_window_cells}"
            )
        sorted_periods = tuple(sorted(periods, key=lambda x: TRIGGER_PERIOD_MINUTES[x]))
        sorted_syms = tuple(sorted(str(s) for s in raw_syms))
        self._next_sub_n += 1
        sub_id = f"sub-{self._next_sub_n}"
        now = self._clock.now_us()
        ack = WindowSubscribeAck(
            subscription_id=sub_id,
            feed_instance=self._feed_instance,
            base_feed_seq=client.delivered_upto,
            symbols=sorted_syms,
            periods=sorted_periods,
            session_template_ver=CN_A_SESSION_TEMPLATE_VER,
            effective_from_us=now,
        )
        client.subs[sub_id] = _WindowSubState(
            subscription_id=sub_id,
            group_id=group_id,
            symbols=sorted_syms,
            periods=sorted_periods,
            effective_from_us=now,
            ack=ack,
        )
        return ack


class _ServerReqError(Exception):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


def _rebuild_bar_segments(batch: BarBatch) -> tuple[SourceSegment, ...]:
    n = len(batch.sources)
    segs: list[SourceSegment] = []
    start = 0
    for idx in range(1, n + 1):
        if idx == n or (batch.sources[idx], batch.derivations[idx]) != (
            batch.sources[start],
            batch.derivations[start],
        ):
            segs.append(
                SourceSegment(
                    start_idx=start,
                    end_idx=idx,
                    source=batch.sources[start],
                    derivation=batch.derivations[start],
                )
            )
            start = idx
    return tuple(segs)


def _fence_bar_batch(
    batch: BarBatch,
    *,
    start_us: int,
    end_us: int,
    cutoff_us: int,
    lateness_us: int,
) -> BarBatch:
    """Drop any row outside [start_us, end_us) or not proven sealed by cutoff_us (no lookahead)."""
    starts = batch.columns.get("bar_start_us", ())
    ends = batch.columns.get("bar_end_us", ())
    finals = batch.columns.get("final")
    n = min(len(batch.sources), len(batch.derivations), len(starts), len(ends))
    keep = [
        i
        for i in range(n)
        if start_us <= starts[i] < end_us and ends[i] + lateness_us <= cutoff_us and (finals is None or finals[i] != 0)
    ]
    cols = {k: tuple(v[i] for i in keep) for k, v in batch.columns.items()}
    srcs = tuple(batch.sources[i] for i in keep)
    derivs = tuple(batch.derivations[i] for i in keep)
    gap_hi = min(end_us, cutoff_us)
    gaps = tuple((gs, ge) for gs, ge in batch.gaps if gs < gap_hi and start_us < ge)
    out = BarBatch(
        symbol=batch.symbol,
        period=batch.period,
        columns=cols,
        sources=srcs,
        derivations=derivs,
        segments=(),
        gaps=gaps,
    )
    return BarBatch(
        symbol=out.symbol,
        period=out.period,
        columns=out.columns,
        sources=out.sources,
        derivations=out.derivations,
        segments=_rebuild_bar_segments(out),
        gaps=out.gaps,
    )


def _fence_tick_batch(
    batch: TickBatch,
    *,
    start_us: int,
    end_us: int,
    cutoff_us: int,
) -> TickBatch:
    """Drop any tick at or after min(end_us, cutoff_us) so snapshot history never looks ahead."""
    ts_ms_col = batch.columns.get("exch_ts_ms", ())
    hi_us = min(end_us, cutoff_us)
    n = min(len(batch.sources), len(ts_ms_col))
    keep = [i for i in range(n) if start_us <= ts_ms_col[i] * 1000 < hi_us]
    cols = {k: tuple(v[i] for i in keep) for k, v in batch.columns.items()}
    srcs = tuple(batch.sources[i] for i in keep)
    segs: list[SourceSegment] = []
    seg_start = 0
    for idx in range(1, len(srcs) + 1):
        if idx == len(srcs) or srcs[idx] != srcs[seg_start]:
            segs.append(SourceSegment(start_idx=seg_start, end_idx=idx, source=srcs[seg_start], derivation="NATIVE"))
            seg_start = idx
    gaps = tuple((gs, ge) for gs, ge in batch.gaps if gs < hi_us and start_us < ge)
    return TickBatch(symbol=batch.symbol, columns=cols, sources=srcs, segments=tuple(segs), gaps=gaps)
