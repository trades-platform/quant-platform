"""Unit tests for loopback TCP DataFeed/WindowFeed, feed_changed, stdio health frames, and R6 lightness."""

from __future__ import annotations

import asyncio
import json
import struct
import subprocess
import sys
from collections.abc import Awaitable, Callable, Sequence

import pytest

from qp_contracts.ids import Symbol, TradingDay
from qp_contracts.model.caps import DataCaps
from qp_contracts.model.ctl_views import DataSubscriberView
from qp_contracts.model.market import (
    Bar,
    BarBatch,
    DividendFactor,
    DownloadJob,
    DownloadRequest,
    HistoryRequest,
    InstrumentMeta,
    Quote,
    TickBatch,
    TradingCalendar,
)
from qp_contracts.model.trigger import FeedStatus, WindowClose
from qp_contracts.rules import CN_A_SESSION_TEMPLATE_VER, at_us
from qp_contracts.wire.errors import WireError
from qp_data.client import (
    InstanceMismatchError,
    MixedSourceError,
    SnapshotAheadError,
    TcpDataClient,
)
from qp_data.client.protocol import DataFrameDecoder, decode_data_body
from qp_data.service import (
    DataFeedServer,
    HealthFrame,
    ReadyFrame,
    SourceRouter,
    StdioFrameDecoder,
    StdioHealthReporter,
)
from qp_data.service.stdio_health import decode_stdio_frame
from qp_data.store import build_bar_batch

DAY: TradingDay = "20261216"
SYM: Symbol = "600000.SH"
CAL = TradingCalendar(market="CN_A", days=(DAY, "20261217"))


class FakeClock:
    def __init__(self, now_us: int) -> None:
        self.t = now_us

    def now_us(self) -> int:
        return self.t


class _NoopSub:
    def close(self) -> None:
        pass


class _StubSignalSource:
    def __init__(self, source_id: str) -> None:
        self._source_id = source_id

    def caps(self) -> DataCaps:
        return DataCaps(
            source_id=self._source_id,
            roles=frozenset({"SIGNAL"}),
            heavy_gate=False,
            max_symbols_per_call=500,
        )

    async def history(self, req: HistoryRequest) -> BarBatch | TickBatch:
        return build_bar_batch(req.symbols[0], req.period, ())

    async def subscribe_quotes(
        self,
        symbols: Sequence[Symbol],
        on_quote: Callable[[Quote], Awaitable[None]],
    ) -> _NoopSub:
        return _NoopSub()

    async def dividend_factors(
        self, *, symbols: Sequence[Symbol], start_day: TradingDay, end_day: TradingDay
    ) -> tuple[DividendFactor, ...]:
        return ()

    async def calendar(self, *, market: str) -> TradingCalendar:
        raise NotImplementedError

    async def instrument(self, *, symbol: Symbol) -> InstrumentMeta:
        raise NotImplementedError

    async def snapshot(self, *, symbols: Sequence[Symbol]) -> tuple[Quote, ...]:
        raise NotImplementedError

    async def download_history(self, req: DownloadRequest) -> DownloadJob:
        raise NotImplementedError

    async def download_status(self, *, job_id: str) -> DownloadJob:
        raise NotImplementedError

    async def close(self) -> None:
        pass


def _q(hms: str, px_e4: int, vol: int, *, source: str = "vendor_a", src_gen: int = 1) -> Quote:
    exch_ms = at_us(DAY, hms) // 1000
    return Quote(
        symbol=SYM,
        exch_ts_ms=exch_ms,
        recv_us=exch_ms * 1000 + 10_000,
        last_e4=px_e4,
        volume=vol,
        amount_e4=vol * px_e4,
        source=source,
        src_gen=src_gen,
    )


def test_tcp_server_refuses_non_loopback_host() -> None:
    clock = FakeClock(at_us(DAY, "09:29:00"))
    router = SourceRouter(calendar=CAL, clock=clock)
    server = DataFeedServer(router=router, clock=clock, feed_instance="inst-1")

    async def scenario() -> None:
        with pytest.raises(ValueError, match="127.0.0.1"):
            await server.start(host="0.0.0.0", port=0)  # noqa: S104

    asyncio.run(scenario())


def test_loopback_tcp_window_feed_snapshot_isolation_and_status_precedence() -> None:
    clock = FakeClock(at_us(DAY, "09:29:00"))
    router = SourceRouter(calendar=CAL, clock=clock, allowed_lateness_us=3_000_000)
    router.register_source(_StubSignalSource("vendor_a"), is_external=True, make_active=True)
    router.register_source(_StubSignalSource("vendor_b"), is_external=True)
    server = DataFeedServer(router=router, clock=clock, feed_instance="inst-1", run_id="1:1")
    client = TcpDataClient(client_id="strat_alpha", now_us_fn=clock.now_us)

    timeline: list[tuple[str, object]] = []
    got_close_1 = asyncio.Event()
    got_close_2 = asyncio.Event()

    async def on_close(wc: WindowClose) -> None:
        timeline.append(("close", wc))
        if len([x for x in timeline if x[0] == "close"]) == 1:
            got_close_1.set()
        else:
            got_close_2.set()

    async def on_status(fs: FeedStatus) -> None:
        timeline.append(("status", fs))

    async def scenario() -> None:
        addr = await server.start(host="127.0.0.1", port=0)
        await client.connect(addr, expected_instance="inst-1")
        try:
            scal = await client.session_calendar(clock)
            assert scal.is_trading_day(DAY) is True
            assert len(scal.sessions(DAY)) == 2
            assert len(await client.sessions(DAY)) == 2

            sub = await client.subscribe_windows(
                group_id="g_main",
                symbols=[SYM],
                periods=["60m", "5m"],
                on_close=on_close,
                on_status=on_status,
            )
            assert sub.ack.periods == ("5m", "60m")
            assert sub.ack.session_template_ver == CN_A_SESSION_TEMPLATE_VER
            assert sub.ack.feed_instance == "inst-1"

            await server.ingest_quote(_q("09:31:00", 100_000, 200, source="vendor_a", src_gen=1))
            clock.t = at_us(DAY, "09:35:03")
            await server.seal_due_deadline(clock.t)
            await asyncio.wait_for(got_close_1.wait(), timeout=2.0)

            # 1m boundaries 09:31..09:34 are unsubscribed sequences; 09:35 (1m + 5m) is seq 5.
            assert client.delivered_upto == 5
            snap1 = client.snapshot(visible_seq=5)
            b1 = await snap1.bars(symbol=SYM, period="5m", count=5, require_single_source=True)
            assert b1.sources == ("vendor_a",) and b1.columns["close_e4"] == (100_000,)

            with pytest.raises(SnapshotAheadError):
                client.snapshot(visible_seq=6)
            with pytest.raises(SnapshotAheadError):
                await client.fetch_bars(feed_instance="inst-1", visible_seq=99, symbol=SYM, period="5m", count=1)
            with pytest.raises(InstanceMismatchError):
                await client.fetch_bars(feed_instance="wrong-inst", visible_seq=5, symbol=SYM, period="5m", count=1)

            clock.t = at_us(DAY, "09:36:00")
            await router.switch_signal_source("vendor_b", ts_us=clock.t)
            await server.ingest_quote(_q("09:36:30", 101_000, 500, source="vendor_b", src_gen=2))
            await server.ingest_quote(_q("09:41:00", 102_000, 700, source="vendor_b", src_gen=2))
            clock.t = at_us(DAY, "09:45:03")
            await server.seal_due_deadline(clock.t)
            await asyncio.wait_for(got_close_2.wait(), timeout=2.0)

            kinds_after_c1 = [
                (tag, obj.event.kind if isinstance(obj, FeedStatus) else obj.end_us) for tag, obj in timeline[1:]
            ]
            assert kinds_after_c1[0] == ("status", "SOURCE_CHANGED")
            assert kinds_after_c1[1] == ("status", "GAP")
            assert kinds_after_c1[2][0] == "close"

            b1_again = await snap1.bars(symbol=SYM, period="5m", count=10, require_single_source=True)
            assert b1_again.sources == ("vendor_a",)
            hist1 = await snap1.history(
                HistoryRequest(
                    symbols=(SYM,),
                    period="5m",
                    start_us=at_us(DAY, "09:35:00"),
                    end_us=at_us(DAY, "09:50:00"),
                )
            )
            assert isinstance(hist1, BarBatch) and hist1.sources == ()

            snap_latest = client.snapshot()
            with pytest.raises(MixedSourceError):
                await snap_latest.bars(symbol=SYM, period="5m", count=10, require_single_source=True)

            await sub.close()
        finally:
            await client.close()
            await server.stop()

    asyncio.run(scenario())


def test_feed_changed_handles_port_reuse_drops_stale_instance_and_emits_source_changed_gap() -> None:
    clock = FakeClock(at_us(DAY, "09:29:00"))
    router1 = SourceRouter(calendar=CAL, clock=clock)
    router1.register_source(_StubSignalSource("vendor_a"), is_external=True, make_active=True)
    server1 = DataFeedServer(router=router1, clock=clock, feed_instance="inst-old", run_id="1:1")

    client = TcpDataClient(client_id="strat_beta", now_us_fn=clock.now_us)
    statuses: list[FeedStatus] = []
    closes: list[WindowClose] = []

    async def on_close(wc: WindowClose) -> None:
        closes.append(wc)

    async def on_status(fs: FeedStatus) -> None:
        statuses.append(fs)

    async def scenario() -> None:
        addr = await server1.start(host="127.0.0.1", port=0)
        port = int(addr.rpartition(":")[2])
        await client.connect(addr, expected_instance="inst-old")
        await client.subscribe_windows(
            group_id="g1", symbols=[SYM], periods=["5m"], on_close=on_close, on_status=on_status
        )
        await server1.stop()

        router2 = SourceRouter(calendar=CAL, clock=clock)
        router2.register_source(_StubSignalSource("vendor_b"), is_external=True, make_active=True)
        server2 = DataFeedServer(router=router2, clock=clock, feed_instance="inst-new", run_id="1:2")
        try:
            try:
                addr2 = await server2.start(host="127.0.0.1", port=port)
            except OSError:
                addr2 = await server2.start(host="127.0.0.1", port=0)

            await client.handle_feed_changed(addr=addr2, instance="inst-new")
            assert client.feed_instance == "inst-new"
            assert [s.event.kind for s in statuses] == ["SOURCE_CHANGED", "GAP"]

            await client._dispatch(
                "heartbeat",
                {"feed_instance": "inst-old", "delivered_upto": 999, "server_us": clock.now_us()},
                "inst-new",
            )
            assert client.delivered_upto == 0 and client.stale_dropped_cnt == 1

            await server2.ingest_quote(_q("09:31:00", 105_000, 300, source="vendor_b", src_gen=1))
            clock.t = at_us(DAY, "09:35:03")
            await server2.seal_due_deadline(clock.t)
            await asyncio.sleep(0.05)
            assert len(closes) == 1 and closes[0].feed_instance == "inst-new"
        finally:
            await client.close()
            await server2.stop()

    asyncio.run(scenario())


def test_stdio_health_frames_and_paginated_subscribers() -> None:
    clock = FakeClock(at_us(DAY, "09:29:00"))
    router = SourceRouter(calendar=CAL, clock=clock)
    router.register_source(_StubSignalSource("tickflow"), is_external=True, supports_watermark=True, make_active=True)
    router.aggregator.on_quote(_q("09:31:00", 100_000, 100, source="tickflow", src_gen=1))
    clock.t = at_us(DAY, "09:35:05")
    router.aggregator.check_watermark_seals("tickflow", 1, at_us(DAY, "09:35:00"), now_us=clock.now_us())
    router.aggregator.on_quote(_q("09:32:00", 100_000, 150, source="tickflow", src_gen=1))

    subs = (
        DataSubscriberView(strategy_id="strat_c", queue_depth=1, dropped_cnt=0, last_delivered_us=clock.t),
        DataSubscriberView(strategy_id="strat_a", queue_depth=0, dropped_cnt=2, last_delivered_us=clock.t),
        DataSubscriberView(strategy_id="strat_b", queue_depth=3, dropped_cnt=0, last_delivered_us=clock.t),
    )
    buf = bytearray()

    reporter = StdioHealthReporter(
        run_id="2:1",
        feed_instance="inst-stdio",
        feed_addr="127.0.0.1:45678",
        clock=clock,
        sources_fn=router.source_metrics,
        subscribers_fn=lambda: subs,
        write_fn=lambda data: buf.extend(data),
        interval_s=0.05,
    )

    async def scenario() -> None:
        await reporter.emit_ready()
        await reporter.emit_health()

    asyncio.run(scenario())

    decoder = StdioFrameDecoder()
    frames = decoder.feed(bytes(buf[:15])) + decoder.feed(bytes(buf[15:]))
    assert len(frames) == 2
    assert isinstance(frames[0], ReadyFrame) and frames[0].run_id == "2:1" and frames[0].feed_addr == "127.0.0.1:45678"
    assert isinstance(frames[1], HealthFrame)
    hf = frames[1]
    assert hf.sampled_us == clock.t
    assert len(hf.sources) == 1
    assert hf.sources[0].supports_watermark is True
    assert hf.sources[0].sealed_watermark == 6
    assert hf.sources[0].late_count == 1
    rv = hf.to_runtime_data_view()
    assert rv.obs.sampled_us == clock.t and rv.run_id == "2:1"

    p1 = hf.paginate_subscribers(limit=2)
    assert [s.strategy_id for s in p1.items] == ["strat_a", "strat_b"]
    assert p1.next_cursor == "strat_b"
    p2 = hf.paginate_subscribers(after=p1.next_cursor, limit=2)
    assert [s.strategy_id for s in p2.items] == ["strat_c"]
    assert p2.next_cursor is None


def test_stdio_frames_carry_the_optional_data_config_sha256() -> None:
    clock = FakeClock(at_us(DAY, "09:29:00"))
    router = SourceRouter(calendar=CAL, clock=clock)
    sha = "ab" * 32

    def frames(config_sha256: str | None) -> list[ReadyFrame | HealthFrame]:
        buf = bytearray()
        reporter = StdioHealthReporter(
            run_id="3:1",
            feed_instance="inst-cfg",
            feed_addr="127.0.0.1:45679",
            clock=clock,
            sources_fn=router.source_metrics,
            subscribers_fn=lambda: (),
            write_fn=lambda data: buf.extend(data),
            config_sha256=config_sha256,
        )

        async def scenario() -> None:
            await reporter.emit_ready()
            await reporter.emit_health()

        asyncio.run(scenario())
        if config_sha256 is None:
            assert b"config_sha256" not in buf  # unchanged bytes for a qp-data without a fingerprint
        return StdioFrameDecoder().feed(bytes(buf))

    ready, health = frames(sha)
    assert isinstance(ready, ReadyFrame) and ready.config_sha256 == sha
    assert isinstance(health, HealthFrame) and health.config_sha256 == sha
    assert health.to_runtime_data_view().config_sha256 == sha
    ready, health = frames(None)
    assert isinstance(ready, ReadyFrame) and ready.config_sha256 is None
    assert isinstance(health, HealthFrame) and health.to_runtime_data_view().config_sha256 is None
    assert router.runtime_data_view(config_sha256=sha).config_sha256 == sha
    assert router.runtime_data_view().config_sha256 is None

    # Frames of an older qp-data (no key) still decode; a malformed fingerprint is a bad frame.
    old = {"kind": "ready", "feed_addr": "a", "feed_instance": "i", "run_id": "1:1", "ts_us": 1}
    assert decode_stdio_frame(json.dumps(old).encode()) == ReadyFrame("a", "i", "1:1", 1)
    for bad in ("AB" * 32, "ab" * 31, 7):
        with pytest.raises(WireError):
            decode_stdio_frame(json.dumps({**old, "config_sha256": bad}).encode())
    with pytest.raises(ValueError):
        StdioHealthReporter(
            run_id="3:1",
            feed_instance="i",
            feed_addr="a",
            clock=clock,
            sources_fn=router.source_metrics,
            subscribers_fn=lambda: (),
            write_fn=lambda data: None,
            config_sha256="not-a-sha",
        )


def test_wire_protocol_rejects_floats_dup_keys_control_chars_and_oversize() -> None:
    dec = DataFrameDecoder(max_frame_bytes=64)
    with pytest.raises(WireError):
        dec.feed(struct.pack(">I", 0))
    with pytest.raises(WireError):
        dec.feed(struct.pack(">I", 65))

    with pytest.raises(WireError):
        decode_data_body(b'{"v":1,"t":"hb","ts_us":1,"p":{"x":1.5}}')
    with pytest.raises(WireError):
        decode_data_body(b'{"v":1,"t":"hb","ts_us":1,"p":{"a":1,"a":2}}')
    with pytest.raises(WireError):
        decode_data_body(json.dumps({"v": 1, "t": "hb", "ts_us": 1, "p": {"s": "bad\x01ctrl"}}).encode("utf-8"))


def test_r6_qp_data_client_stays_lightweight_at_runtime() -> None:
    """Importing qp_data.client must never import service/store/sources/monitor/exec/pyarrow/duckdb."""
    code = (
        "import sys, qp_data.client; "
        "bad = [m for m in sys.modules if any(m == f or m.startswith(f + '.') for f in "
        "('qp_data.service','qp_data.store','qp_data.sources','qp_monitor','qp_exec','pyarrow','duckdb'))]; "
        "assert not bad, bad"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)  # noqa: S603
    assert proc.returncode == 0, proc.stderr


def test_in_callback_snapshot_pull_does_not_deadlock_and_preserves_serial_order() -> None:
    """Pulling bars()/history() inside on_close and on_status must not deadlock _read_loop and stays serialized."""
    clock = FakeClock(at_us(DAY, "09:29:00"))
    router = SourceRouter(calendar=CAL, clock=clock, allowed_lateness_us=3_000_000)
    router.register_source(_StubSignalSource("vendor_a"), is_external=True, make_active=True)
    router.register_source(_StubSignalSource("vendor_b"), is_external=True)
    server = DataFeedServer(router=router, clock=clock, feed_instance="inst-cb", run_id="1:1")
    client = TcpDataClient(client_id="strat_cb", now_us_fn=clock.now_us, request_timeout_s=2.0)

    order: list[str] = []
    in_callback = False
    reentered = False
    pulled_closes: list[tuple[int, ...]] = []
    done = asyncio.Event()

    async def on_status(fs: FeedStatus) -> None:
        nonlocal in_callback, reentered
        if in_callback:
            reentered = True
        in_callback = True
        try:
            order.append(f"status:{fs.event.kind}:start")
            await client.snapshot().bars(symbol=SYM, period="5m", count=1)
            order.append(f"status:{fs.event.kind}:end")
        finally:
            in_callback = False

    async def on_close(wc: WindowClose) -> None:
        nonlocal in_callback, reentered
        if in_callback:
            reentered = True
        in_callback = True
        try:
            order.append(f"close:{wc.feed_seq}:start")
            snap = client.snapshot(visible_seq=wc.delivered_upto)
            batch = await snap.bars(symbol=SYM, period="5m", count=5)
            pulled_closes.append(batch.columns["close_e4"])
            await snap.history(
                HistoryRequest(
                    symbols=(SYM,),
                    period="5m",
                    start_us=at_us(DAY, "09:30:00"),
                    end_us=at_us(DAY, "09:45:00"),
                )
            )
            order.append(f"close:{wc.feed_seq}:end")
            if len(pulled_closes) == 3:
                done.set()
        finally:
            in_callback = False

    async def scenario() -> None:
        addr = await server.start(host="127.0.0.1", port=0)
        await client.connect(addr, expected_instance="inst-cb")
        try:
            sub = await client.subscribe_windows(
                group_id="g_cb", symbols=[SYM], periods=["5m"], on_close=on_close, on_status=on_status
            )
            await server.ingest_quote(_q("09:31:00", 100_000, 200, source="vendor_a", src_gen=1))
            clock.t = at_us(DAY, "09:35:03")
            await server.seal_due_deadline(clock.t)

            # Emit SOURCE_CHANGED + GAP followed by interrupted close:2 and clean close:3 while callbacks pull over TCP
            clock.t = at_us(DAY, "09:36:00")
            await router.switch_signal_source("vendor_b", ts_us=clock.t)
            await server.ingest_quote(_q("09:36:30", 101_000, 500, source="vendor_b", src_gen=2))
            await server.ingest_quote(_q("09:41:00", 102_000, 700, source="vendor_b", src_gen=2))
            clock.t = at_us(DAY, "09:45:03")
            await server.seal_due_deadline(clock.t)

            await asyncio.wait_for(done.wait(), timeout=5.0)
            assert reentered is False
            assert pulled_closes == [(100_000,), (100_000,), (100_000, 102_000)]
            assert order == [
                "close:5:start",
                "close:5:end",
                "status:SOURCE_CHANGED:start",
                "status:SOURCE_CHANGED:end",
                "status:GAP:start",
                "status:GAP:end",
                "close:10:start",
                "close:10:end",
                "close:15:start",
                "close:15:end",
            ]
            await sub.close()
        finally:
            await client.close()
            await server.stop()

    asyncio.run(scenario())


def test_history_fallback_enforces_snapshot_fence_without_lookahead() -> None:
    """Upstream history() fallback must never leak unsealed or future bars beyond the snapshot fence."""

    def _up_bar(start_hms: str, end_hms: str, px: int, *, final: bool = True) -> Bar:
        return Bar(
            symbol=SYM,
            period="5m",
            bar_start_us=at_us(DAY, start_hms),
            bar_end_us=at_us(DAY, end_hms),
            open_e4=px,
            high_e4=px,
            low_e4=px,
            close_e4=px,
            volume=100,
            amount_e4=100 * px,
            source="vendor_a",
            src_gen=1,
            derivation="NATIVE",
            final=final,
            complete=final,
        )

    class _LookaheadUpstream(_StubSignalSource):
        def caps(self) -> DataCaps:
            return DataCaps(
                source_id=self._source_id,
                roles=frozenset({"SIGNAL"}),
                heavy_gate=False,
                max_symbols_per_call=500,
                native_bar_periods=frozenset({"5m"}),
            )

        async def history(self, req: HistoryRequest) -> BarBatch | TickBatch:
            # Simulates an upstream ignoring req.end_us and returning already-sealed + unsealed bars
            return build_bar_batch(
                SYM,
                "5m",
                (
                    _up_bar("14:35:00", "14:40:00", 100_000, final=True),
                    _up_bar("14:40:00", "14:45:00", 101_000, final=False),
                    _up_bar("14:45:00", "14:50:00", 102_000, final=False),
                ),
            )

    clock = FakeClock(at_us(DAY, "14:44:00"))
    router = SourceRouter(calendar=CAL, clock=clock, allowed_lateness_us=3_000_000)
    router.register_source(_LookaheadUpstream("vendor_a"), is_external=True, make_active=True)
    server = DataFeedServer(router=router, clock=clock, feed_instance="inst-fence", run_id="1:1")
    client = TcpDataClient(client_id="strat_fence", now_us_fn=clock.now_us)

    async def scenario() -> None:
        addr = await server.start(host="127.0.0.1", port=0)
        await client.connect(addr, expected_instance="inst-fence")
        try:
            # At 14:50:00 with visible_seq=0, neither 14:40-14:45 nor unsealed 14:45-14:50 may leak;
            # only pre-start sealed 14:35-14:40 (14:40:00 + 3s <= 14:44:00) is visible.
            clock.t = at_us(DAY, "14:50:00")
            snap0 = client.snapshot()
            assert snap0.visible_seq == 0
            full_day_req = HistoryRequest(
                symbols=(SYM,),
                period="5m",
                start_us=at_us(DAY, "09:30:00"),
                end_us=at_us(DAY, "15:00:00"),
            )
            h0 = await snap0.history(full_day_req)
            assert isinstance(h0, BarBatch)
            assert h0.columns["bar_end_us"] == (at_us(DAY, "14:40:00"),)

            # Seal the 14:45 boundary at publish_seq=1; 14:45-14:50 remains unsealed. qp-data started at 14:44, so
            # 14:40-14:45 is PARTIAL_START (no bar, a gap at seq 1) instead of a bar holding the whole day's volume.
            await server.ingest_quote(_q("14:44:10", 101_500, 300, source="vendor_a", src_gen=1))
            await server.seal_due_deadline(at_us(DAY, "14:45:03"))
            await server.send_heartbeats()
            await asyncio.sleep(0.05)

            # Old snap0 (visible_seq=0) STILL excludes 14:40-14:45 and 14:45-14:50
            h0_again = await snap0.history(full_day_req)
            assert isinstance(h0_again, BarBatch)
            assert h0_again.columns["bar_end_us"] == (at_us(DAY, "14:40:00"),)

            assert (at_us(DAY, "14:40:00"), at_us(DAY, "14:45:00")) not in h0_again.gaps

            # Fresh snap1 (visible_seq=1): pre-start 14:35-14:40 plus the gap; upstream's unfinalised rows never leak.
            snap1 = client.snapshot(visible_seq=1)
            h1 = await snap1.history(full_day_req)
            assert isinstance(h1, BarBatch)
            assert h1.columns["bar_end_us"] == (at_us(DAY, "14:40:00"),)
            assert h1.columns["close_e4"] == (100_000,) and h1.columns["final"] == (1,)
            assert (at_us(DAY, "14:40:00"), at_us(DAY, "14:45:00")) in h1.gaps
        finally:
            await client.close()
            await server.stop()

    asyncio.run(scenario())


def _health_obj(**extra: object) -> dict[str, object]:
    obj: dict[str, object] = {
        "kind": "health",
        "run_id": "4:2",
        "feed_instance": "inst-h",
        "feed_addr": "127.0.0.1:45680",
        "sampled_us": 7,
        "sources": [],
        "subscribers": [],
    }
    obj.update(extra)
    return obj


def test_health_frames_carry_optional_cache_counters_and_maint_ops() -> None:
    from qp_contracts.model.ctl_views import DataCacheBriefView
    from qp_data.service.inspect import cache_brief

    clock = FakeClock(at_us(DAY, "09:29:00"))
    router = SourceRouter(calendar=CAL, clock=clock)
    buf = bytearray()
    reporter = StdioHealthReporter(
        run_id="4:2",
        feed_instance="inst-h",
        feed_addr="127.0.0.1:45680",
        clock=clock,
        sources_fn=router.source_metrics,
        subscribers_fn=lambda: (),
        write_fn=lambda data: buf.extend(data),
        cache_fn=lambda: cache_brief(router),
        maint_ops=("PREFETCH", "VERIFY"),
    )

    async def scenario() -> None:
        await reporter.emit_ready()
        await reporter.emit_health()

    asyncio.run(scenario())
    ready, health = StdioFrameDecoder().feed(bytes(buf))
    assert isinstance(ready, ReadyFrame) and isinstance(health, HealthFrame)
    assert health.cache == DataCacheBriefView(
        history_rows=0,
        history_max_rows=4_000_000,
        digests=0,
        max_digests=1_000_000,
        live_series=0,
        staging_blocks=0,
        loader_inflight=0,
    )
    view = health.to_runtime_data_view()
    assert (view.feed_instance, view.cache, view.maint_ops) == ("inst-h", health.cache, ("PREFETCH", "VERIFY"))

    # Unset fields stay off the wire (frames of an older qp-data are byte-identical) and decode to the defaults.
    line = json.dumps(_health_obj()).encode()
    legacy = decode_stdio_frame(line)
    assert isinstance(legacy, HealthFrame) and legacy.cache is None and legacy.maint_ops == ()
    for bad in ({"cache": {"history_rows": -1}}, {"maint_ops": "VERIFY"}, {"maint_ops": ["bad\x01op"]}):
        with pytest.raises(WireError):
            decode_stdio_frame(json.dumps(_health_obj(**bad)).encode())


def test_stdio_decoder_drops_bad_lines_alone_and_counts_unknown_kinds() -> None:
    good = json.dumps(_health_obj()).encode() + b"\n"
    future = json.dumps({"kind": "maint_result", "op_id": "dm-1"}).encode() + b"\n"
    chunk = b"{not json\n" + good + b'{"kind":"ready","x":1.5}\n' + future + b"[1]\n" + good
    decoder = StdioFrameDecoder()
    frames = decoder.feed(chunk)
    assert [type(f) for f in frames] == [HealthFrame, HealthFrame]
    assert (decoder.rejected, decoder.unknown) == (3, 1)

    # An over-long line is discarded up to its newline without buffering it; the next line decodes.
    small = StdioFrameDecoder(max_line_bytes=len(good) + 8)
    assert small.feed(b"x" * (len(good) + 20)) == []
    assert small.feed(b"y" * 50) == []
    assert [type(f) for f in small.feed(b"tail\n" + good)] == [HealthFrame]
    assert (small.rejected, small.unknown) == (1, 0)
    # A complete line above the limit is refused alone as well.
    assert StdioFrameDecoder(max_line_bytes=16).feed(good) == []
