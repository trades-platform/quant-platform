"""Market data: REFERENCE fail-closed, visibility, source switch vs reconnect, window seals, snapshots."""

from __future__ import annotations

from types import ModuleType

import pytest

from qp_broker_sim import SimClock, SimDataError, SimDataset, SimMarketDataSource, SimSessionCalendar, SimWindowFeed
from qp_contracts.model.market import Bar, HistoryRequest, Quote, TradingCalendar
from qp_contracts.model.trigger import FeedStatus, WindowClose
from qp_contracts.rules import bar_windows

SYM3 = "600001.SH"
LATE = 3_000_000


def _bars(
    kit: ModuleType, symbol: str, period: str, *, skip: frozenset[int] = frozenset(), day: str | None = None
) -> list[Bar]:
    d = day or kit.DAY
    return [
        Bar(
            symbol=symbol,
            period=period,
            bar_start_us=s,
            bar_end_us=e,
            open_e4=kit.PX,
            high_e4=kit.PX,
            low_e4=kit.PX,
            close_e4=kit.PX,
            volume=100,
            amount_e4=100 * kit.PX,
            source="sim",
            src_gen=0,
            derivation="AGGREGATED",
        )
        for s, e in bar_windows(d, period)
        if e not in skip
    ]


def _dataset(kit: ModuleType, **kw: object) -> SimDataset:
    t = kit.t
    bars = (
        _bars(kit, kit.SYM, "5m")
        + _bars(kit, kit.SYM, "60m")
        + _bars(kit, kit.SYM2, "5m", skip=frozenset({t("09:40:00"), t("09:45:00"), t("09:50:00")}))
        + _bars(kit, kit.SYM2, "60m")
        + _bars(kit, kit.SYM, "5m", day="20261215")
    )
    return SimDataset(
        calendar=TradingCalendar(market="CN_A", days=("20261215", kit.DAY, kit.NEXT_DAY)),
        instruments={kit.SYM: kit.inst(kit.SYM), kit.SYM2: kit.inst(kit.SYM2), SYM3: kit.inst(SYM3, suspended=True)},
        bars=tuple(bars),
        no_trade=frozenset({(kit.SYM2, "5m", t("09:40:00"))}),
        gaps=((kit.SYM2, t("09:40:00"), t("09:45:00")),),
        **kw,  # type: ignore[arg-type]
    )


class _Host:
    def __init__(self) -> None:
        self.closes: list[WindowClose] = []
        self.statuses: list[FeedStatus] = []
        self.order: list[str] = []

    async def on_close(self, wc: WindowClose) -> None:
        self.closes.append(wc)
        self.order.append(f"close {wc.group_id} {wc.end_us}")

    async def on_status(self, st: FeedStatus) -> None:
        self.statuses.append(st)
        self.order.append(f"status {st.event.kind}")


def test_reference_methods_fail_closed_on_signal_only_source(kit: ModuleType) -> None:
    src = SimMarketDataSource(_dataset(kit), SimClock(kit.t("09:00:00")), roles=frozenset({"SIGNAL"}))

    async def scenario() -> None:
        for call in (src.calendar(market="CN_A"), src.instrument(symbol=kit.SYM), src.snapshot(symbols=[kit.SYM])):
            with pytest.raises(SimDataError, match="E_ROLE"):
                await call
        with pytest.raises(SimDataError, match="E_UNSUPPORTED"):
            await src.download_status(job_id="j1")
        assert src.caps().roles == frozenset({"SIGNAL"})

    kit.run(scenario())


def test_quotes_snapshot_age_stale_and_source_switch(kit: ModuleType) -> None:
    clock = SimClock(kit.t("09:30:00"))
    quotes = tuple(
        Quote(symbol=kit.SYM, exch_ts_ms=kit.t(h) // 1000, recv_us=kit.t(h), last_e4=kit.PX, source="sim", src_gen=0)
        for h in ("09:30:01", "09:30:02", "09:30:03")
    )
    src = SimMarketDataSource(_dataset(kit, quotes=quotes), clock, stale_ms=5_000, ref_gen=7)
    got: list[Quote] = []

    async def on_quote(q: Quote) -> None:
        got.append(q)

    async def scenario() -> None:
        await src.subscribe_quotes([kit.SYM], on_quote)
        src.schedule_quotes()
        await clock.run_until(kit.t("09:30:01"))
        snap = await src.snapshot(symbols=[kit.SYM, kit.SYM2])
        assert len(snap) == 1 and (snap[0].ref_gen, snap[0].age_ms, snap[0].stale) == (7, 0, False)
        await clock.run_until(kit.t("09:30:01") + 999_000)
        events = src.switch_source("vendor_b")
        assert [e.kind for e in events] == ["SOURCE_CHANGED", "GAP"] and events[0].src_gen == 1
        await clock.run_until(kit.t("09:30:03"))
        assert [(q.source, q.src_gen, q.source_changed) for q in got] == [
            ("sim", 0, False),
            ("vendor_b", 1, True),
            ("vendor_b", 1, False),
        ]
        await clock.run_until(kit.t("09:30:09"))
        late = await src.snapshot(symbols=[kit.SYM])
        assert late[0].age_ms == 6000 and late[0].stale
        assert [e.kind for e in src.reconnect()] == ["GAP"] and src.current.src_gen == 2
        with pytest.raises(ValueError):
            src.switch_source("vendor_b")

    kit.run(scenario())


def test_history_has_no_look_ahead(kit: ModuleType) -> None:
    clock = SimClock(kit.t("09:35:00"))
    src = SimMarketDataSource(_dataset(kit), clock, allowed_lateness_us=LATE)
    req = HistoryRequest(symbols=(kit.SYM,), period="5m", start_us=kit.t("09:30:00"), end_us=kit.t("10:00:00"))

    async def scenario() -> None:
        assert (await src.history(req)).columns["bar_start_us"] == ()  # type: ignore[union-attr]
        await clock.run_until(kit.t("09:35:00") + LATE)
        assert (await src.history(req)).columns["bar_end_us"] == (kit.t("09:35:00"),)  # type: ignore[union-attr]

    kit.run(scenario())


def test_full_day_5m_and_60m_group_seals(kit: ModuleType) -> None:
    clock = SimClock(kit.t("09:00:00"))
    src = SimMarketDataSource(_dataset(kit), clock, allowed_lateness_us=LATE)
    feed = SimWindowFeed(src, clock)
    host = _Host()

    async def scenario() -> None:
        sub = await feed.subscribe_windows(
            group_id="main",
            symbols=[kit.SYM2, SYM3, kit.SYM],
            periods=["60m", "5m"],
            on_close=host.on_close,
            on_status=host.on_status,
        )
        assert sub.ack.periods == ("5m", "60m") and sub.ack.symbols == (kit.SYM2, kit.SYM, SYM3)
        await clock.run_to_tail(kit.DAY, allowed_lateness_us=LATE)

    kit.run(scenario())
    closes = host.closes
    assert len(closes) == 48
    doubles = [c for c in closes if len(c.slices) == 2]
    assert [c.end_us for c in doubles] == [kit.t(h) for h in ("10:30:00", "11:30:00", "14:00:00", "15:00:00")]
    assert all([s.period for s in c.slices] == ["5m", "60m"] for c in doubles)
    assert all(c.released_us == c.end_us + LATE > c.end_us for c in closes)
    assert [c.feed_seq for c in closes] == list(range(1, 49))
    assert all(c.delivered_upto == c.feed_seq for c in closes)
    for c in closes:
        for sl in c.slices:
            syms = sorted([b.symbol for b in sl.bars] + [m.symbol for m in sl.missing])
            assert syms == sorted(sub_syms := (kit.SYM, kit.SYM2, SYM3)) and len(set(syms)) == len(sub_syms)
            assert sl.seal_reason == "DEADLINE" and sl.complete == (not sl.missing and all(b.complete for b in sl.bars))
    reasons = {
        (c.end_us, m.symbol): m.reason for c in closes for sl in c.slices if sl.period == "5m" for m in sl.missing
    }
    assert reasons[(kit.t("09:40:00"), kit.SYM2)] == "NO_TRADE"
    assert reasons[(kit.t("09:45:00"), kit.SYM2)] == "GAP"
    assert reasons[(kit.t("09:50:00"), kit.SYM2)] == "NO_DATA"
    assert reasons[(kit.t("09:35:00"), SYM3)] == "SUSPENDED"
    assert not any(c.complete for c in closes)  # the suspended symbol is never dropped from the set


def test_source_switch_marks_interrupted_windows_and_status_precedes_close(kit: ModuleType) -> None:
    clock = SimClock(kit.t("10:00:00"))
    src = SimMarketDataSource(_dataset(kit), clock, allowed_lateness_us=LATE)
    feed = SimWindowFeed(src, clock)
    host = _Host()

    async def scenario() -> None:
        await feed.subscribe_windows(
            group_id="g", symbols=[kit.SYM], periods=["5m", "60m"], on_close=host.on_close, on_status=host.on_status
        )
        await clock.run_until(kit.t("10:17:00"))
        src.switch_source("vendor_b")
        await clock.run_until(kit.t("10:35:00") + LATE)
        src.reconnect()
        await clock.run_until(kit.t("10:40:00") + LATE)

    kit.run(scenario())
    assert [s.event.kind for s in host.statuses] == ["SOURCE_CHANGED", "GAP", "GAP"]
    assert host.statuses[0].affected_start_us == kit.t("09:30:00") and host.statuses[0].affected_end_us == kit.t(
        "10:30:00"
    )
    assert host.order.index("status SOURCE_CHANGED") < host.order.index(f"close g {kit.t('10:20:00')}")
    by_end = {c.end_us: c for c in host.closes}
    w1020 = by_end[kit.t("10:20:00")].slices[0].bars[0]
    w1025 = by_end[kit.t("10:25:00")].slices[0].bars[0]
    assert (w1020.complete, w1020.source) == (False, "sim")
    assert (w1025.complete, w1025.source, w1025.src_gen, w1025.source_changed) == (True, "vendor_b", 1, True)
    sixty = by_end[kit.t("10:30:00")].slices[1]
    assert sixty.period == "60m" and not sixty.complete
    w1040 = by_end[kit.t("10:40:00")].slices[0].bars[0]
    assert (w1040.complete, w1040.source, w1040.source_changed) == (False, "vendor_b", False)
    with pytest.raises(SimDataError, match="E_MIXED_SOURCE"):
        kit.run(
            feed.snapshot(feed.delivered_upto()).bars(symbol=kit.SYM, period="5m", count=5, require_single_source=True)
        )


def test_contiguous_delivery_watermark_and_frozen_snapshots(kit: ModuleType) -> None:
    clock = SimClock(kit.t("09:25:00"))  # observed before the open: the first window is complete
    src = SimMarketDataSource(_dataset(kit), clock, allowed_lateness_us=LATE)
    feed = SimWindowFeed(src, clock)
    feed.reorder_same_instant = True
    host = _Host()

    async def scenario() -> None:
        for gid, sym in (("a", kit.SYM), ("b", kit.SYM2)):
            await feed.subscribe_windows(
                group_id=gid, symbols=[sym], periods=["5m"], on_close=host.on_close, on_status=host.on_status
            )
        assert feed.delivered_upto() == 0
        await clock.run_until(kit.t("09:35:00") + LATE)
        first = feed.snapshot(0)
        hist = await first.bars(symbol=kit.SYM, period="5m", count=100)
        assert len(hist.columns["bar_start_us"]) == 48  # previous day = sequence 0
        snap1 = feed.snapshot(1)
        await clock.run_until(kit.t("09:40:00") + LATE)
        a = await snap1.bars(symbol=kit.SYM, period="5m", count=100)
        b = await snap1.bars(symbol=kit.SYM2, period="5m", count=100)
        assert a.columns["bar_end_us"][-1] == kit.t("09:35:00")  # later seals stay invisible to a frozen snapshot
        assert b.columns["bar_end_us"] == ()
        later = await feed.snapshot(feed.delivered_upto()).bars(symbol=kit.SYM, period="5m", count=2)
        assert later.columns["bar_end_us"] == (kit.t("09:35:00"), kit.t("09:40:00"))
        with pytest.raises(SimDataError, match="E_SNAPSHOT_AHEAD"):
            feed.snapshot(feed.delivered_upto() + 1)

    kit.run(scenario())
    assert [(c.group_id, c.feed_seq, c.delivered_upto) for c in host.closes[:4]] == [
        ("b", 2, 0),
        ("a", 1, 2),
        ("b", 4, 2),
        ("a", 3, 4),
    ]


def test_partial_start_subscription_and_session_calendar(kit: ModuleType) -> None:
    clock = SimClock(kit.t("10:02:00"))
    src = SimMarketDataSource(_dataset(kit), clock, allowed_lateness_us=LATE)
    feed = SimWindowFeed(src, clock)
    host = _Host()

    async def scenario() -> None:
        sub = await feed.subscribe_windows(
            group_id="g", symbols=[kit.SYM], periods=["5m"], on_close=host.on_close, on_status=host.on_status
        )
        assert sub.ack.effective_from_us == kit.t("10:02:00") and sub.ack.base_feed_seq == 0
        await clock.run_until(kit.t("10:10:00") + LATE)
        await sub.close()
        await clock.run_until(kit.t("10:15:00") + LATE)
        with pytest.raises(SimDataError, match="E_UNSUPPORTED"):
            await feed.subscribe_windows(
                group_id="x",
                symbols=[kit.SYM],
                periods=["1w"],  # type: ignore[list-item]
                on_close=host.on_close,
                on_status=host.on_status,
            )

    kit.run(scenario())
    assert [c.end_us for c in host.closes] == [kit.t("10:05:00"), kit.t("10:10:00")]
    assert [m.reason for m in host.closes[0].slices[0].missing] == ["PARTIAL_START"]
    assert host.closes[1].complete
    cal = SimSessionCalendar(src.dataset.calendar, clock)
    assert cal.trading_day() == kit.DAY and cal.next_trading_day(kit.DAY) == kit.NEXT_DAY
    assert cal.prev_trading_day(kit.DAY) == "20261215" and not cal.is_trading_day("20261219")
    assert cal.sessions("20261219") == () and len(cal.windows(kit.DAY, "60m")) == 4
    assert cal.at_us(kit.DAY, "14:50:00") == kit.t("14:50:00")


def test_reference_only_source_supports_quote_subscription(kit: ModuleType) -> None:
    clock = SimClock(kit.t("09:30:00"))
    quote = Quote(symbol=kit.SYM, exch_ts_ms=0, recv_us=kit.t("09:30:01"), last_e4=kit.PX, source="sim", src_gen=0)
    src = SimMarketDataSource(_dataset(kit, quotes=(quote,)), clock, roles=frozenset({"REFERENCE"}))
    got: list[Quote] = []

    async def on_quote(q: Quote) -> None:
        got.append(q)

    async def scenario() -> None:
        sub = await src.subscribe_quotes([kit.SYM], on_quote)
        src.schedule_quotes()
        await clock.run_until(kit.t("09:30:01"))
        assert [q.symbol for q in got] == [kit.SYM]
        sub.close()
        with pytest.raises(SimDataError, match="E_ROLE"):
            await src.history(HistoryRequest(symbols=(kit.SYM,), period="5m", start_us=0, end_us=1))

    kit.run(scenario())


def test_schedule_only_connection_sees_sealed_intraday_bars(kit: ModuleType) -> None:
    clock = SimClock(kit.t("09:00:00"))
    src = SimMarketDataSource(_dataset(kit), clock, allowed_lateness_us=LATE)
    feed = SimWindowFeed(src, clock)  # no window subscription at all

    async def scenario() -> None:
        await clock.run_until(kit.t("14:50:00"))
        upto = feed.delivered_upto()
        assert upto > 0
        snap = feed.snapshot(upto)
        five = await snap.bars(symbol=kit.SYM, period="5m", count=200)
        today = [e for e in five.columns["bar_end_us"] if e > kit.t("09:00:00")]
        assert today[-1] == kit.t("14:45:00") and len(today) == 24 + 21  # 14:50 bar seals at 14:50:03
        hist = await snap.history(
            HistoryRequest(symbols=(kit.SYM2,), period="60m", start_us=kit.t("09:30:00"), end_us=kit.t("15:00:00"))
        )
        assert hist.columns["bar_end_us"] == (kit.t("10:30:00"), kit.t("11:30:00"), kit.t("14:00:00"))  # type: ignore[union-attr]
        early = await feed.snapshot(1).bars(symbol=kit.SYM, period="5m", count=200)
        assert [e for e in early.columns["bar_end_us"] if e > kit.t("09:00:00")] == [kit.t("09:35:00")]

    kit.run(scenario())


def test_front_ratio_fails_closed_when_anchored_history_misses_pre_anchor_days(kit: ModuleType) -> None:
    d0, d1, d2 = "20261214", "20261215", kit.DAY
    days = (d0, d1, d2)
    bars = (
        [b for d in days for b in _bars(kit, kit.SYM, "1d", day=d)]
        + [b for d in days for b in _bars(kit, kit.SYM, "5m", day=d)]
        + [b for d in days for b in _bars(kit, kit.SYM2, "1d", day=d)]
        + _bars(kit, SYM3, "1d", day=d2)  # listed on d2: no history before the anchor day
    )

    def dataset(fr: tuple[Bar, ...]) -> SimDataset:
        return SimDataset(
            calendar=TradingCalendar(market="CN_A", days=days),
            instruments={},
            bars=tuple(bars),
            front_ratio_bars={d2: fr},
        )

    full = tuple(b for d in (d0, d1) for b in _bars(kit, kit.SYM, "1d", day=d))
    clock = SimClock(kit.t("09:00:00"))

    async def scenario() -> None:
        src = SimMarketDataSource(dataset(full), clock)
        snap = SimWindowFeed(src, clock).snapshot(0)
        for sym, period in ((kit.SYM2, "1d"), (kit.SYM, "5m")):  # no anchored series for this (symbol, period)
            with pytest.raises(SimDataError, match="E_HISTORY_UNAVAILABLE"):
                await snap.bars(symbol=sym, period=period, count=100, adjust_mode="FRONT_RATIO")
            with pytest.raises(SimDataError, match="E_HISTORY_UNAVAILABLE"):
                await src.history(
                    HistoryRequest(
                        symbols=(sym,), period=period, start_us=0, end_us=kit.t("15:00:00"), adjust_mode="FRONT_RATIO"
                    )
                )
        assert (
            len(
                (await snap.bars(symbol=kit.SYM, period="1d", count=100, adjust_mode="FRONT_RATIO")).columns["close_e4"]
            )
            == 2
        )
        ipo = await snap.bars(symbol=SYM3, period="1d", count=100, adjust_mode="FRONT_RATIO")
        assert ipo.anchor_day == d2 and ipo.columns["close_e4"] == ()

        partial = SimMarketDataSource(dataset(full[1:]), clock)  # d0 missing from the anchored series
        with pytest.raises(SimDataError, match=r"E_HISTORY_UNAVAILABLE.*20261214"):
            await (
                SimWindowFeed(partial, clock)
                .snapshot(0)
                .bars(symbol=kit.SYM, period="1d", count=100, adjust_mode="FRONT_RATIO")
            )

    kit.run(scenario())
