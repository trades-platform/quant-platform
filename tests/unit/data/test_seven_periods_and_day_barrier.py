"""Seven-period live aggregation, completeness rules A/B, the day barrier and the adjust-mode wire contract."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import pytest

from qp_contracts.ids import Symbol, TradingDay
from qp_contracts.model.caps import DataCaps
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
from qp_contracts.model.trigger import FeedStatus, TriggerPeriod, WindowClose
from qp_contracts.rules import at_us
from qp_contracts.wire.errors import WireError
from qp_data.client import TcpDataClient
from qp_data.client.errors import DataClientError
from qp_data.client.protocol import (
    DATA_PROTO_MINOR,
    bar_batch_from_dict,
    bar_batch_to_dict,
    history_req_from_dict,
    history_req_to_dict,
    read_anchor_day,
)
from qp_data.service import BarAggregator, DataFeedServer, HeavyGateGuard, SourceRouter
from qp_data.sources import DataSourceError
from qp_data.store import MemoryBarCache, build_bar_batch

DAY: TradingDay = "20261216"
NEXT: TradingDay = "20261217"
SYM: Symbol = "600000.SH"
SYM2: Symbol = "000001.SZ"
CAL = TradingCalendar(market="CN_A", days=(DAY, NEXT, "20261218"))


def t(hms: str, day: str = DAY) -> int:
    return at_us(day, hms)


def quote(
    hms: str,
    px: int,
    vol: int,
    *,
    sym: Symbol = SYM,
    day: str = DAY,
    source: str = "vendor_a",
    src_gen: int = 1,
    src_seq: int | None = None,
    offset_us: int = 0,
) -> Quote:
    ms = (t(hms, day) + offset_us) // 1000
    return Quote(
        symbol=sym,
        exch_ts_ms=ms,
        recv_us=ms * 1000,
        last_e4=px,
        volume=vol,
        amount_e4=vol * px,
        source=source,
        src_gen=src_gen,
        src_seq=src_seq,
    )


def native_bar(period: str, start: int, end: int, *, final: bool = True, sym: Symbol = SYM) -> Bar:
    return Bar(
        symbol=sym,
        period=period,
        bar_start_us=start,
        bar_end_us=end,
        open_e4=100_000,
        high_e4=100_000,
        low_e4=100_000,
        close_e4=100_000,
        volume=10,
        amount_e4=1_000_000,
        source="vendor_a",
        src_gen=1,
        derivation="NATIVE",
        final=final,
    )


def sealed_by(sealed: Sequence[Any]) -> dict[tuple[str, int], Any]:
    return {(sw.period, sw.start_us): sw for sw in sealed}


class FakeClock:
    def __init__(self, now_us: int) -> None:
        self.t = now_us

    def now_us(self) -> int:
        return self.t


class _NoopSub:
    def close(self) -> None:
        pass


class StubSource:
    def __init__(self, source_id: str = "vendor_a", *, caps: DataCaps | None = None, batch: BarBatch | None = None):
        self._caps = caps or DataCaps(
            source_id=source_id, roles=frozenset({"SIGNAL"}), heavy_gate=False, max_symbols_per_call=500
        )
        self._batch = batch

    def caps(self) -> DataCaps:
        return self._caps

    async def history(self, req: HistoryRequest) -> BarBatch | TickBatch:
        return self._batch if self._batch is not None else build_bar_batch(req.symbols[0], req.period, ())

    async def subscribe_quotes(
        self, symbols: Sequence[Symbol], on_quote: Callable[[Quote], Awaitable[None]]
    ) -> _NoopSub:
        return _NoopSub()

    async def dividend_factors(
        self, *, symbols: Sequence[Symbol], start_day: TradingDay, end_day: TradingDay
    ) -> tuple[DividendFactor, ...]:
        return (DividendFactor(symbol=SYM, ex_date=DAY, factor_e8=100_000_000, source=self._caps.source_id),)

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


# ---------------------------------------------------------------- P1 / P2: per-symbol observation


def test_p1_mid_day_start_is_partial_start_not_a_full_day_volume_bar() -> None:
    clock = FakeClock(t("10:02:00"))
    router = SourceRouter(calendar=CAL, clock=clock)
    router.register_source(StubSource(), make_active=True)
    agg = router.aggregator

    async def feed() -> None:
        await router.ingest_quote(quote("10:02:30", 100_000, 50_000))  # whole-day cumulative volume
        await router.ingest_quote(quote("10:03:10", 101_000, 50_100))
        await router.ingest_quote(quote("10:06:00", 102_000, 50_300))

    asyncio.run(feed())
    sealed = sealed_by(agg.check_deadline_seals(t("10:30:00") + 3_000_000))
    for period, start in (("5m", "10:00:00"), ("60m", "09:30:00"), ("15m", "10:00:00"), ("1m", "10:02:00")):
        sw = sealed[(period, t(start))]
        assert SYM not in sw.bars and sw.is_partial(SYM)
        assert agg.build_slice(sw, symbols=[SYM]).missing[0].reason == "PARTIAL_START"
    # Windows entirely before the takeover are not the live layer's: never sealed.
    assert ("1m", t("10:01:00")) not in sealed
    clean = sealed[("1m", t("10:03:00"))].bars[SYM]
    assert clean.complete and clean.volume == 100
    assert sealed[("5m", t("10:05:00"))].bars[SYM].volume == 200

    for sw in sealed.values():
        router.publish_sealed(sw, publish_seq=7)
    cache = router.cache
    five = cache.history(HistoryRequest(symbols=(SYM,), period="5m", start_us=t("09:30:00"), end_us=t("10:30:00")))
    assert five.columns["bar_start_us"] == (t("10:05:00"),)
    assert (t("10:00:00"), t("10:05:00")) in five.gaps
    hidden = cache.history(
        HistoryRequest(symbols=(SYM,), period="5m", start_us=t("09:30:00"), end_us=t("10:30:00")), max_seq=6
    )
    assert hidden.gaps == () and hidden.columns["bar_start_us"] == ()


def test_p2_slice_follows_service_observation_not_subscription_time() -> None:
    agg = BarAggregator(calendar=CAL, started_us=t("09:00:00"))
    agg.observe([SYM], t("09:00:00"))
    agg.on_quote(quote("09:30:30", 100_000, 100))
    agg.on_quote(quote("10:10:00", 101_000, 300))
    sealed = sealed_by(agg.check_deadline_seals(t("10:30:00") + 3_000_000))
    hour = sealed[("60m", t("09:30:00"))]
    # A host subscribing at 09:31 still gets the complete bar the cache holds.
    sl = agg.build_slice(hour, symbols=[SYM], effective_from_us=t("09:31:00"))
    assert sl.complete and sl.bars[0].volume == 300 and not sl.missing


def test_symbol_added_mid_day_and_no_first_quote_yet() -> None:
    agg = BarAggregator(calendar=CAL, started_us=t("09:00:00"))
    agg.observe([SYM], t("09:00:00"))
    agg.observe([SYM2], t("10:01:00"))  # enters the quote subscription mid-session
    agg.observe([SYM2], t("10:20:00"))  # sticky: the first takeover point stands
    agg.on_quote(quote("09:31:00", 100_000, 100))
    sealed = sealed_by(agg.check_deadline_seals(t("10:10:00") + 3_000_000))
    # Until its first quote every window ending after its takeover is PARTIAL_START; earlier ones are NO_DATA.
    assert agg.build_slice(sealed[("5m", t("10:00:00"))], symbols=[SYM2]).missing[0].reason == "PARTIAL_START"
    assert agg.build_slice(sealed[("5m", t("10:05:00"))], symbols=[SYM2]).missing[0].reason == "PARTIAL_START"
    assert agg.build_slice(sealed[("5m", t("09:55:00"))], symbols=[SYM2]).missing[0].reason == "NO_DATA"
    assert agg.build_slice(sealed[("5m", t("10:00:00"))], symbols=[SYM]).missing[0].reason == "NO_DATA"


# ---------------------------------------------------------------- rules A and B


def test_rule_a_and_b_on_source_change_inside_windows() -> None:
    agg = BarAggregator(calendar=CAL, started_us=t("09:00:00"))
    agg.on_quote(quote("10:16:00", 100_000, 100))
    agg.on_quote(quote("10:17:00", 100_500, 150))  # old source trusted up to exactly 10:17:00
    agg.on_quote(quote("10:17:00", 101_000, 200, source="vendor_b", offset_us=1000))
    agg.on_quote(quote("10:17:30", 102_000, 300, source="vendor_b"))
    sealed = agg.check_deadline_seals(t("15:00:00") + 3_000_000)
    incomplete = {
        (sw.period, sw.start_us) for sw in sealed if SYM in sw.gapped or (SYM in sw.bars and not sw.bars[SYM].complete)
    }
    assert incomplete == {
        ("1m", t("10:17:00")),
        ("5m", t("10:15:00")),
        ("15m", t("10:15:00")),
        ("30m", t("10:00:00")),
        ("60m", t("09:30:00")),
        ("120m", t("09:30:00")),
        ("1d", t("09:30:00")),
    }
    by = sealed_by(sealed)
    # Rule A truncation: the 1m window keeps only the old source's segment and takes no new input.
    old_seg = by[("1m", t("10:17:00"))].bars[SYM]
    assert old_seg.source == "vendor_a" and old_seg.close_e4 == 100_500 and not old_seg.complete
    assert by[("1m", t("10:18:00"))].bars == {} and by[("5m", t("10:20:00"))].bars == {}


def test_rule_b_lunch_reconnect_and_close_tail() -> None:
    agg = BarAggregator(calendar=CAL, started_us=t("09:00:00"))
    agg.on_quote(quote("11:00:00", 100_000, 100))
    agg.interrupt(kind="RECONNECT", new_source="vendor_a", new_src_gen=2, ts_us=t("12:10:00"))
    agg.on_quote(quote("13:00:02", 101_000, 900, src_gen=2))  # first quote after the lunch reconnect
    agg.on_quote(quote("13:30:00", 102_000, 950, src_gen=2))
    agg.on_quote(quote("15:00:00", 103_000, 990, src_gen=2))  # last trusted quote exactly at the close
    agg.interrupt(
        kind="RECONNECT", new_source="vendor_a", new_src_gen=3, ts_us=t("15:00:01"), gap_start_us=t("15:00:00")
    )
    sealed = sealed_by(agg.check_deadline_seals(t("15:00:00") + 3_000_000))

    def bad(period: str, start: str) -> bool:
        sw = sealed[(period, t(start))]
        return SYM in sw.gapped or sw.window_gapped

    for period in ("1m", "5m", "15m", "30m", "60m", "120m"):
        assert bad(period, "13:00:00"), period
    assert bad("1d", "09:30:00")
    assert not bad("5m", "13:30:00")
    # Close tails: lo == 15:00:00 reaches every tail window.
    for period, start in (("1m", "14:59:00"), ("5m", "14:55:00"), ("60m", "14:00:00"), ("120m", "13:00:00")):
        assert bad(period, start), period


def test_rule_b_starts_at_each_symbols_last_trusted_quote() -> None:
    # Router-style reconnect without an explicit gap start, before the previous windows' deadlines.
    agg = BarAggregator(calendar=CAL, started_us=t("09:00:00"))
    agg.on_quote(quote("10:14:50", 100_000, 100))
    agg.interrupt(kind="RECONNECT", new_source="vendor_a", new_src_gen=2, ts_us=t("10:15:01"))
    agg.on_quote(quote("10:15:30", 101_000, 300, src_gen=2))
    by = sealed_by(agg.check_deadline_seals(t("10:15:00") + 3_000_000))
    assert not by[("1m", t("10:14:00"))].bars[SYM].complete
    assert not by[("5m", t("10:10:00"))].bars[SYM].complete
    assert by[("1m", t("10:13:00"))].bars == {}

    # Implicit reconnect (newer src_gen on a quote) right after the close tail: every tail bar is incomplete.
    tail = BarAggregator(calendar=CAL, started_us=t("09:00:00"))
    tail.on_quote(quote("11:29:00", 100_000, 100))
    tail.on_quote(quote("11:30:00", 100_500, 200))
    tail.on_quote(quote("11:30:01", 100_500, 260, src_gen=2))
    tails = [sw for sw in tail.check_deadline_seals(t("11:30:00") + 3_000_000) if sw.end_us == t("11:30:00")]
    assert {sw.period: sw.bars[SYM].complete for sw in tails} == dict.fromkeys(
        ("1m", "5m", "15m", "30m", "60m", "120m"), False
    )


def test_baseline_quote_after_reconnect_makes_no_bar_and_no_ohlc() -> None:
    agg = BarAggregator(calendar=CAL, started_us=t("09:00:00"))
    agg.on_quote(quote("11:00:00", 100_000, 100))
    agg.interrupt(kind="RECONNECT", new_source="vendor_a", new_src_gen=2, ts_us=t("12:10:00"))
    agg.on_quote(quote("13:00:02", 102_000, 50_000, src_gen=2))  # only re-establishes the baseline
    agg.on_quote(quote("13:01:30", 101_000, 50_010, src_gen=2))
    by = sealed_by(agg.check_deadline_seals(t("13:05:00") + 3_000_000))
    first = by[("1m", t("13:00:00"))]
    sl = agg.build_slice(first, symbols=[SYM])
    assert sl.bars == () and [(m.symbol, m.reason) for m in sl.missing] == [(SYM, "GAP")]
    five = by[("5m", t("13:00:00"))].bars[SYM]
    assert (five.open_e4, five.high_e4, five.low_e4, five.close_e4, five.volume) == (101_000,) * 4 + (10,)
    assert not five.complete


def test_mid_day_reset_seals_only_windows_after_the_takeover() -> None:
    agg = BarAggregator(calendar=CAL, started_us=t("09:00:00"))
    agg.reset_day(NEXT, now_us=t("10:02:00", NEXT))
    sealed = agg.check_deadline_seals(t("10:05:00", NEXT) + 3_000_000)
    assert sealed and min(sw.end_us for sw in sealed) == t("10:03:00", NEXT)
    assert all(sw.end_us > t("10:02:00", NEXT) for sw in sealed)


def test_rule_b_seq_drop_marks_every_touched_window() -> None:
    agg = BarAggregator(calendar=CAL, started_us=t("09:00:00"))
    agg.on_quote(quote("10:28:00", 100_000, 100, src_seq=1))
    agg.on_quote(quote("10:31:30", 101_000, 200, src_seq=5))
    by = sealed_by(agg.check_deadline_seals(t("11:30:00") + 3_000_000))
    for key in (("1m", "10:28:00"), ("1m", "10:30:00"), ("1m", "10:31:00"), ("5m", "10:25:00"), ("5m", "10:30:00")):
        assert SYM in by[(key[0], t(key[1]))].gapped, key
    assert SYM not in by[("1m", t("10:27:00"))].gapped
    assert SYM in by[("60m", t("09:30:00"))].gapped and SYM in by[("60m", t("10:30:00"))].gapped


# ---------------------------------------------------------------- native bars and sealing order


def test_native_bars_keep_their_period_and_reject_unfinalised_or_misaligned() -> None:
    agg = BarAggregator(calendar=CAL, started_us=t("09:00:00"))
    agg.on_bar(native_bar("1m", t("09:30:00"), t("09:31:00")))
    agg.on_bar(native_bar("15m", t("09:30:00"), t("09:45:00"), final=False))
    agg.on_bar(native_bar("5m", t("09:31:00"), t("09:36:00")))
    agg.on_bar(native_bar("2m", t("09:30:00"), t("09:32:00")))
    agg.on_bar(native_bar("5m", t("09:30:00", NEXT), t("09:35:00", NEXT)))
    assert agg.rejected_bars == 3 and agg.dropped_off_day == 1
    sealed = agg.check_deadline_seals(t("09:45:00") + 3_000_000)
    by = sealed_by(sealed)
    assert SYM in by[("1m", t("09:30:00"))].bars
    assert SYM not in by[("15m", t("09:30:00"))].bars
    # Periods closing at one boundary seal together, short to long.
    at_0945 = [sw.period for sw in sealed if sw.end_us == t("09:45:00")]
    assert at_0945 == ["1m", "5m", "15m"]


# ---------------------------------------------------------------- P4 and the day barrier


def test_p4_day_roll_resets_state_and_drops_old_day_inputs_before_router_state() -> None:
    clock = FakeClock(t("14:00:00"))
    router = SourceRouter(calendar=CAL, clock=clock)
    reg = router.register_source(StubSource(), make_active=True)

    async def scenario() -> None:
        await router.subscribe_signal_quotes([SYM])
        await router.ingest_quote(quote("14:00:30", 100_000, 100, src_seq=1000))
        assert router.day == DAY

        clock.t = t("08:00:00", NEXT)
        assert router.ensure_day() == NEXT and router.aggregator.day == NEXT
        last_recv = reg.last_recv_us
        # A late quote of the previous day (even with a newer src_gen) is dropped before health / src_gen change.
        assert await router.ingest_quote(quote("14:59:00", 100_000, 200, src_gen=9)) == []
        assert router.dropped_off_day == 1 and reg.src_gen == 1 and reg.last_recv_us == last_recv

        # The source restarted its sequence numbers for the new day: not mistaken for old sequence numbers.
        clock.t = t("09:30:10", NEXT)
        await router.ingest_quote(quote("09:30:10", 100_000, 10, day=NEXT, src_seq=1))
        await router.ingest_quote(quote("09:31:10", 101_000, 30, day=NEXT, src_seq=2))

    asyncio.run(scenario())
    sealed = sealed_by(router.aggregator.check_deadline_seals(t("09:35:00", NEXT) + 3_000_000))
    bar = sealed[("5m", t("09:30:00", NEXT))].bars[SYM]
    # Observed since the roll (before the open): known zero baseline, complete bar.
    assert bar.complete and bar.volume == 30
    # Yesterday's late watermark is ignored too.
    router.aggregator.set_watermark_capability("vendor_a", supports_watermark=True)
    assert router.aggregator.check_watermark_seals("vendor_a", 1, t("15:00:00"), now_us=t("09:40:00", NEXT)) == []


def test_read_anchor_day_rules() -> None:
    assert read_anchor_day(CAL, t("00:00:00", NEXT)) == NEXT
    assert read_anchor_day(CAL, t("23:59:59", DAY)) == DAY
    weekend = TradingCalendar(market="CN_A", days=("20261218", "20261221"))
    assert read_anchor_day(weekend, at_us("20261219", "10:00:00")) == "20261218"
    assert read_anchor_day(CAL, at_us("20261219", "10:00:00")) is None  # calendar does not cover today
    clock = FakeClock(at_us("20261219", "10:00:00"))
    router = SourceRouter(calendar=CAL, clock=clock)
    router.register_source(StubSource(), make_active=True)
    assert router.day is None
    assert asyncio.run(router.ingest_quote(quote("10:00:00", 100_000, 1, day="20261219"))) == []


# ---------------------------------------------------------------- caps, history gating, store


def test_heavy_gate_caps_carry_every_field_and_router_adjust_gating() -> None:
    caps = DataCaps(
        source_id="qmt_qpd",
        roles=frozenset({"SIGNAL", "REFERENCE"}),
        heavy_gate=True,
        max_symbols_per_call=500,
        native_bar_periods=frozenset({"1m", "5m", "60m", "1d"}),
        rollup_pairs=frozenset({("120m", "60m")}),
        stable_final_history=True,
        supported_adjust_modes=frozenset({"NONE", "FRONT_RATIO"}),
    )
    inner = StubSource("qmt_qpd", caps=caps, batch=build_bar_batch(SYM, "60m", ()))
    guarded = HeavyGateGuard(inner).caps()
    assert guarded.native_bar_periods == caps.native_bar_periods and guarded.rollup_pairs == caps.rollup_pairs
    assert guarded.stable_final_history and guarded.supported_adjust_modes == caps.supported_adjust_modes
    assert guarded.max_symbols_per_call == 50

    router = SourceRouter(calendar=CAL, clock=FakeClock(t("16:00:00")))
    router.register_source(inner, is_external=False, make_active=True)
    plain = SourceRouter(calendar=CAL, clock=FakeClock(t("16:00:00")))
    plain.register_source(StubSource(), make_active=True)

    async def scenario() -> None:
        fr = HistoryRequest(
            symbols=(SYM,), period="60m", start_us=t("09:30:00"), end_us=t("15:00:00"), adjust_mode="FRONT_RATIO"
        )
        with pytest.raises(DataSourceError) as no_decl:
            await plain.history(fr)
        assert no_decl.value.code == "E_ADJUST_UNSUPPORTED"
        # Declared, but the source answered unadjusted rows: never relabelled.
        with pytest.raises(DataSourceError) as echo:
            await router.history(fr)
        assert echo.value.code == "E_BAD_DATA"
        factors = await router.dividend_factors(symbols=[SYM], start_day=DAY, end_day=DAY)
        assert len(factors) == 1

    asyncio.run(scenario())
    assert not hasattr(router.cache, "put_dividend_factors") and not hasattr(router.cache, "dividend_factors")


def test_cache_batches_carry_final_and_seq_stamped_gaps() -> None:
    cache = MemoryBarCache()
    cache.put_bar(native_bar("5m", t("09:30:00"), t("09:35:00")), publish_seq=1)
    cache.record_gap(SYM, "5m", t("09:35:00"), t("09:40:00"), publish_seq=2)
    b1 = cache.bars(symbol=SYM, period="5m", count=5, max_seq=1)
    assert b1.columns["final"] == (1,) and b1.gaps == ()
    req = HistoryRequest(symbols=(SYM,), period="5m", start_us=t("09:30:00"), end_us=t("10:00:00"))
    assert cache.history(req, max_seq=1).gaps == ()
    assert cache.history(req, max_seq=2).gaps == ((t("09:35:00"), t("09:40:00")),)


# ---------------------------------------------------------------- wire protocol


def test_protocol_adjust_mode_round_trip_and_validation() -> None:
    assert DATA_PROTO_MINOR == 1
    fr = BarBatch(
        symbol=SYM,
        period="1d",
        columns={},
        sources=(),
        derivations=(),
        segments=(),
        adjust_mode="FRONT_RATIO",
        anchor_day=DAY,
    )
    assert bar_batch_from_dict(bar_batch_to_dict(fr)) == fr
    legacy = {k: v for k, v in bar_batch_to_dict(fr).items() if k not in ("adjust_mode", "anchor_day")}
    assert bar_batch_from_dict(legacy).adjust_mode == "NONE"
    for bad in ({"adjust_mode": "QFQ", "anchor_day": None}, {"adjust_mode": "FRONT_RATIO", "anchor_day": None}):
        with pytest.raises(WireError):
            bar_batch_from_dict({**legacy, **bad})
    req = HistoryRequest(symbols=(SYM,), period="60m", start_us=0, end_us=1, adjust_mode="FRONT_RATIO")
    assert history_req_from_dict(history_req_to_dict(req)) == req
    old_client = {k: v for k, v in history_req_to_dict(req).items() if k != "adjust_mode"}
    assert history_req_from_dict(old_client).adjust_mode == "NONE"


async def _noop_close(wc: WindowClose) -> None:
    return None


async def _noop_status(fs: FeedStatus) -> None:
    return None


def test_tcp_adjust_mode_capacity_and_echo_checks() -> None:
    clock = FakeClock(t("09:29:00"))
    router = SourceRouter(calendar=CAL, clock=clock)
    router.register_source(StubSource(), make_active=True)
    server = DataFeedServer(router=router, clock=clock, feed_instance="inst-adj")
    client = TcpDataClient(client_id="strat_adj", now_us_fn=clock.now_us)
    seven: list[TriggerPeriod] = ["1m", "5m", "15m", "30m", "60m", "120m", "1d"]
    syms = [f"{600000 + i:06d}.SH" for i in range(1143)]

    async def scenario() -> None:
        addr = await server.start(host="127.0.0.1", port=0)
        await client.connect(addr, expected_instance="inst-adj")
        try:
            with pytest.raises(DataClientError) as cap:
                await client.subscribe_windows(
                    group_id="big", symbols=syms, periods=seven, on_close=_noop_close, on_status=_noop_status
                )
            assert cap.value.code == "E_CAPACITY"
            ok = await client.subscribe_windows(
                group_id="big", symbols=syms[:1142], periods=seven, on_close=_noop_close, on_status=_noop_status
            )
            assert ok.ack.periods == tuple(seven)

            snap = client.snapshot()
            with pytest.raises(DataClientError) as adj:
                await snap.bars(symbol=SYM, period="5m", count=1, adjust_mode="FRONT_RATIO")
            assert adj.value.code == "E_ADJUST_UNSUPPORTED"
            assert (await snap.bars(symbol=SYM, period="5m", count=1)).adjust_mode == "NONE"

            # An older server ignores adjust_mode and answers NONE rows: the client refuses them.
            service = router.history_service
            real_read = service.read

            async def old_server_read(**kw: Any) -> BarBatch:
                return await real_read(**{**kw, "adjust_mode": "NONE"})

            service.read = old_server_read  # type: ignore[method-assign]
            with pytest.raises(DataClientError) as old:
                await snap.bars(symbol=SYM, period="5m", count=1, adjust_mode="FRONT_RATIO")
            assert old.value.code == "E_PROTOCOL"
            with pytest.raises(DataClientError) as old_hist:
                await snap.history(
                    HistoryRequest(symbols=(SYM,), period="5m", start_us=0, end_us=1, adjust_mode="FRONT_RATIO")
                )
            assert old_hist.value.code == "E_PROTOCOL"
            service.read = real_read  # type: ignore[method-assign]

            # A front-adjusted answer must carry the client's own read anchor day.
            right = BarBatch(
                symbol=SYM,
                period="1d",
                columns={},
                sources=(),
                derivations=(),
                segments=(),
                adjust_mode="FRONT_RATIO",
                anchor_day=DAY,
            )
            await client._check_echo(right, "FRONT_RATIO")
            wrong = BarBatch(
                symbol=SYM,
                period="1d",
                columns={},
                sources=(),
                derivations=(),
                segments=(),
                adjust_mode="FRONT_RATIO",
                anchor_day=NEXT,
            )
            with pytest.raises(DataClientError):
                await client._check_echo(wrong, "FRONT_RATIO")
        finally:
            await client.close()
            await server.stop()

    asyncio.run(scenario())


def test_feed_changed_refreshes_calendar_so_cross_day_anchor_is_not_stale() -> None:
    """An instance switch after the old calendar ran out must check the new anchor day on the new calendar."""
    clock = FakeClock(t("09:29:00"))
    old_cal = TradingCalendar(market="CN_A", days=(DAY,))
    router1 = SourceRouter(calendar=old_cal, clock=clock)
    router1.register_source(StubSource(), make_active=True)
    server1 = DataFeedServer(router=router1, clock=clock, feed_instance="inst-day1")
    router2 = SourceRouter(calendar=CAL, clock=clock)
    router2.register_source(StubSource(), make_active=True)
    server2 = DataFeedServer(router=router2, clock=clock, feed_instance="inst-day2")
    client = TcpDataClient(client_id="strat_cal", now_us_fn=clock.now_us)

    def anchored(day: TradingDay) -> BarBatch:
        return BarBatch(
            symbol=SYM,
            period="1d",
            columns={},
            sources=(),
            derivations=(),
            segments=(),
            adjust_mode="FRONT_RATIO",
            anchor_day=day,
        )

    async def scenario() -> None:
        addr1 = await server1.start(host="127.0.0.1", port=0)
        await client.connect(addr1, expected_instance="inst-day1")
        try:
            scal = await client.session_calendar(clock)
            assert scal.next_trading_day(DAY) is None
            await client._check_echo(anchored(DAY), "FRONT_RATIO")
            await client.subscribe_windows(
                group_id="g", symbols=[SYM], periods=["5m"], on_close=_noop_close, on_status=_noop_status
            )

            clock.t = t("09:29:00", NEXT)
            addr2 = await server2.start(host="127.0.0.1", port=0)
            await client.handle_feed_changed(addr=addr2, instance="inst-day2")
            assert client.feed_instance == "inst-day2"
            assert client._calendar == CAL

            await client._check_echo(anchored(NEXT), "FRONT_RATIO")
            with pytest.raises(DataClientError) as stale:
                await client._check_echo(anchored(DAY), "FRONT_RATIO")
            assert stale.value.code == "E_PROTOCOL"
        finally:
            await client.close()
            await server1.stop()
            await server2.stop()

    asyncio.run(scenario())


def test_reconnect_drops_cached_calendar_even_when_eager_refresh_fails() -> None:
    clock = FakeClock(t("09:29:00"))
    router1 = SourceRouter(calendar=TradingCalendar(market="CN_A", days=(DAY,)), clock=clock)
    router1.register_source(StubSource(), make_active=True)
    server1 = DataFeedServer(router=router1, clock=clock, feed_instance="inst-a")
    router2 = SourceRouter(calendar=CAL, clock=clock)
    router2.register_source(StubSource(), make_active=True)
    server2 = DataFeedServer(router=router2, clock=clock, feed_instance="inst-b")
    client = TcpDataClient(client_id="strat_cal2", now_us_fn=clock.now_us)

    async def scenario() -> None:
        await client.connect(await server1.start(host="127.0.0.1", port=0), expected_instance="inst-a")
        try:
            await client.calendar()
            real_calendar = client.calendar
            calls = 0

            async def failing_once() -> TradingCalendar:
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise DataClientError("E_TIMEOUT", "calendar_req timed out")
                return await real_calendar()

            client.calendar = failing_once  # type: ignore[method-assign]
            clock.t = t("09:29:00", NEXT)
            await client.handle_feed_changed(addr=await server2.start(host="127.0.0.1", port=0), instance="inst-b")
            assert client.feed_instance == "inst-b" and client._calendar is None
            batch = BarBatch(
                symbol=SYM,
                period="1d",
                columns={},
                sources=(),
                derivations=(),
                segments=(),
                adjust_mode="FRONT_RATIO",
                anchor_day=NEXT,
            )
            await client._check_echo(batch, "FRONT_RATIO")
            assert calls == 2 and client._calendar == CAL
        finally:
            await client.close()
            await server1.stop()
            await server2.stop()

    asyncio.run(scenario())


def test_oversized_window_close_isolates_only_that_connection() -> None:
    clock = FakeClock(t("09:29:00"))
    router = SourceRouter(calendar=CAL, clock=clock)
    router.register_source(StubSource(), make_active=True)
    server = DataFeedServer(router=router, clock=clock, feed_instance="inst-big", max_frame_bytes=6000)
    big = TcpDataClient(client_id="big", now_us_fn=clock.now_us)
    small = TcpDataClient(client_id="small", now_us_fn=clock.now_us)
    got: list[WindowClose] = []

    async def on_small(wc: WindowClose) -> None:
        got.append(wc)

    async def scenario() -> None:
        addr = await server.start(host="127.0.0.1", port=0)
        await big.connect(addr, expected_instance="inst-big")
        await small.connect(addr, expected_instance="inst-big")
        try:
            many = [f"{600000 + i:06d}.SH" for i in range(300)]
            await big.subscribe_windows(
                group_id="big", symbols=many, periods=["1m"], on_close=_noop_close, on_status=_noop_status
            )
            await small.subscribe_windows(
                group_id="small", symbols=[SYM], periods=["1m"], on_close=on_small, on_status=_noop_status
            )
            await server.seal_due_deadline(t("09:31:00") + 3_000_000)
            await asyncio.sleep(0.05)
            assert server.isolated_cnt == 1
            assert len(got) == 1 and got[0].feed_seq == 1 and got[0].delivered_upto == 1
            assert [s.strategy_id for s in server.subscribers_snapshot()] == ["small"]
        finally:
            await big.close()
            await small.close()
            await server.stop()

    asyncio.run(scenario())
