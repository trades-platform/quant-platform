"""Seven bar periods in the simulated window feed, rules A/B completeness, and anchor-day FRONT_RATIO reads."""

from __future__ import annotations

from types import ModuleType

import pytest

from qp_broker_sim import SimClock, SimDataError, SimDataset, SimMarketDataSource, SimWindowFeed
from qp_contracts.model.market import Bar, BarBatch, HistoryRequest, Quote, TradingCalendar
from qp_contracts.model.trigger import FeedStatus, WindowClose
from qp_contracts.rules import BAR_PERIODS, bar_windows

LATE = 3_000_000
PREV = "20261215"  # Tuesday
FRI = "20261218"
MON = "20261221"
CAL = TradingCalendar(market="CN_A", days=(PREV, "20261216", "20261217", FRI, MON))


def _bars(symbol: str, period: str, day: str, px: int) -> list[Bar]:
    return [
        Bar(
            symbol=symbol,
            period=period,
            bar_start_us=s,
            bar_end_us=e,
            open_e4=px,
            high_e4=px,
            low_e4=px,
            close_e4=px,
            volume=100,
            amount_e4=100 * px,
            source="sim",
            src_gen=0,
            derivation="NATIVE",
        )
        for s, e in bar_windows(day, period)
    ]


def _all_periods(kit: ModuleType, day: str) -> tuple[Bar, ...]:
    return tuple(b for p in BAR_PERIODS for b in _bars(kit.SYM, p, day, kit.PX))


class _Host:
    def __init__(self) -> None:
        self.closes: list[WindowClose] = []
        self.statuses: list[FeedStatus] = []

    async def on_close(self, wc: WindowClose) -> None:
        self.closes.append(wc)

    async def on_status(self, st: FeedStatus) -> None:
        self.statuses.append(st)


def _incomplete(host: _Host) -> set[tuple[str, int, int]]:
    out: set[tuple[str, int, int]] = set()
    for c in host.closes:
        for sl in c.slices:
            if not sl.complete:
                out.add((sl.period, sl.start_us, sl.end_us))
    return out


def test_seven_period_group_seals_short_to_long_one_seq_per_instant(kit: ModuleType) -> None:
    clock = SimClock(kit.t("09:00:00"))
    src = SimMarketDataSource(SimDataset(calendar=CAL, instruments={}, bars=_all_periods(kit, kit.DAY)), clock)
    feed = SimWindowFeed(src, clock)
    host = _Host()

    async def scenario() -> None:
        sub = await feed.subscribe_windows(
            group_id="g",
            symbols=[kit.SYM],
            periods=list(reversed(BAR_PERIODS)),
            on_close=host.on_close,
            on_status=host.on_status,
        )
        assert sub.ack.periods == BAR_PERIODS
        await clock.run_to_tail(kit.DAY, allowed_lateness_us=LATE)

    kit.run(scenario())
    assert len(host.closes) == 240  # one callback per shortest-period window
    assert [c.feed_seq for c in host.closes] == list(range(1, 241))
    by_end = {c.end_us: [s.period for s in c.slices] for c in host.closes}
    assert by_end[kit.t("15:00:00")] == list(BAR_PERIODS)
    assert by_end[kit.t("11:30:00")] == ["1m", "5m", "15m", "30m", "60m", "120m"]
    assert by_end[kit.t("10:30:00")] == ["1m", "5m", "15m", "30m", "60m"]
    assert all(c.complete for c in host.closes)
    daily = next(s for c in host.closes for s in c.slices if s.period == "1d")
    assert (daily.start_us, daily.end_us) == (kit.t("09:30:00"), kit.t("15:00:00"))


def test_boundaries_only_for_subscribed_or_dataset_periods(kit: ModuleType) -> None:
    clock = SimClock(kit.t("09:00:00"))
    five = tuple(_bars(kit.SYM, "5m", kit.DAY, kit.PX))
    feed = SimWindowFeed(SimMarketDataSource(SimDataset(calendar=CAL, instruments={}, bars=five), clock), clock)
    assert feed.scheduled_periods() == ("5m",) and clock.pending == 48
    host = _Host()

    async def scenario() -> None:
        await feed.subscribe_windows(
            group_id="g", symbols=[kit.SYM], periods=["120m"], on_close=host.on_close, on_status=host.on_status
        )

    kit.run(scenario())
    assert feed.scheduled_periods() == ("5m", "120m") and clock.pending == 48  # 120m ends are 5m ends too


def test_window_cell_capacity(kit: ModuleType) -> None:
    clock = SimClock(kit.t("09:00:00"))
    feed = SimWindowFeed(SimMarketDataSource(SimDataset(calendar=CAL, instruments={}), clock), clock)
    host = _Host()
    syms = [f"{600000 + i:06d}.SH" for i in range(1143)]

    async def scenario() -> None:
        with pytest.raises(SimDataError, match="E_CAPACITY"):
            await feed.subscribe_windows(
                group_id="a", symbols=syms, periods=list(BAR_PERIODS), on_close=host.on_close, on_status=host.on_status
            )
        await feed.subscribe_windows(
            group_id="b",
            symbols=syms[:1142],
            periods=list(BAR_PERIODS),
            on_close=host.on_close,
            on_status=host.on_status,
        )

    kit.run(scenario())


def test_rule_a_and_b_on_source_switch_inside_windows(kit: ModuleType) -> None:
    clock = SimClock(kit.t("09:00:00"))
    src = SimMarketDataSource(SimDataset(calendar=CAL, instruments={}, bars=_all_periods(kit, kit.DAY)), clock)
    feed = SimWindowFeed(src, clock)
    host = _Host()

    async def scenario() -> None:
        await feed.subscribe_windows(
            group_id="g",
            symbols=[kit.SYM],
            periods=list(BAR_PERIODS),
            on_close=host.on_close,
            on_status=host.on_status,
        )
        await clock.run_until(kit.t("10:17:00") + 1)
        src.switch_source("vendor_b")
        await clock.run_to_tail(kit.DAY, allowed_lateness_us=LATE)

    kit.run(scenario())
    t = kit.t
    assert _incomplete(host) == {
        ("1m", t("10:17:00"), t("10:18:00")),
        ("5m", t("10:15:00"), t("10:20:00")),
        ("15m", t("10:15:00"), t("10:30:00")),
        ("30m", t("10:00:00"), t("10:30:00")),
        ("60m", t("09:30:00"), t("10:30:00")),
        ("120m", t("09:30:00"), t("11:30:00")),
        ("1d", t("09:30:00"), t("15:00:00")),
    }


def test_lunch_reconnect_breaks_daily_and_first_afternoon_windows(kit: ModuleType) -> None:
    clock = SimClock(kit.t("09:00:00"))
    quotes = tuple(
        Quote(symbol=kit.SYM, exch_ts_ms=kit.t(h) // 1000, recv_us=kit.t(h), last_e4=kit.PX, source="sim", src_gen=0)
        for h in ("09:30:01", "11:29:59", "13:00:02", "13:30:00")
    )
    ds = SimDataset(calendar=CAL, instruments={}, bars=_all_periods(kit, kit.DAY), quotes=quotes)
    src = SimMarketDataSource(ds, clock)
    feed = SimWindowFeed(src, clock)
    host = _Host()

    async def scenario() -> None:
        await feed.subscribe_windows(
            group_id="g",
            symbols=[kit.SYM],
            periods=list(BAR_PERIODS),
            on_close=host.on_close,
            on_status=host.on_status,
        )
        await clock.run_until(kit.t("12:10:00"))
        src.reconnect()
        await clock.run_to_tail(kit.DAY, allowed_lateness_us=LATE)

    kit.run(scenario())
    t = kit.t
    afternoon = {
        ("1m", t("13:00:00"), t("13:01:00")),
        ("5m", t("13:00:00"), t("13:05:00")),
        ("15m", t("13:00:00"), t("13:15:00")),
        ("30m", t("13:00:00"), t("13:30:00")),
        ("60m", t("13:00:00"), t("14:00:00")),
        ("120m", t("13:00:00"), t("15:00:00")),
    }
    assert _incomplete(host) == afternoon | {("1d", t("09:30:00"), t("15:00:00"))}


def test_mid_day_observation_marks_partial_start_in_push_and_pull(kit: ModuleType) -> None:
    clock = SimClock(kit.t("10:02:00"))
    src = SimMarketDataSource(SimDataset(calendar=CAL, instruments={}, bars=_all_periods(kit, kit.DAY)), clock)
    feed = SimWindowFeed(src, clock)
    host = _Host()

    async def scenario() -> BarBatch:
        await feed.subscribe_windows(
            group_id="g",
            symbols=[kit.SYM],
            periods=["5m", "30m", "60m"],
            on_close=host.on_close,
            on_status=host.on_status,
        )
        await clock.run_until(kit.t("10:35:00") + LATE)
        return await feed.snapshot(feed.delivered_upto()).bars(symbol=kit.SYM, period="5m", count=100)

    pulled = []

    async def run() -> None:
        pulled.append(await scenario())

    kit.run(run())
    t = kit.t
    partial = {
        (sl.period, sl.start_us)
        for c in host.closes
        for sl in c.slices
        for m in sl.missing
        if m.reason == "PARTIAL_START"
    }
    assert partial == {("5m", t("10:00:00")), ("30m", t("10:00:00")), ("60m", t("09:30:00"))}
    starts = pulled[0].columns["bar_start_us"]
    assert t("09:55:00") in starts  # ended before observation: prefix history, complete
    assert t("10:00:00") not in starts  # straddles the observation start: a gap in pulls as in pushes
    assert t("10:05:00") in starts


def test_subscription_after_observation_is_not_partial_start(kit: ModuleType) -> None:
    clock = SimClock(kit.t("09:00:00"))
    src = SimMarketDataSource(SimDataset(calendar=CAL, instruments={}, bars=_all_periods(kit, kit.DAY)), clock)
    feed = SimWindowFeed(src, clock)
    host = _Host()

    async def scenario() -> None:
        await clock.run_until(kit.t("09:31:00"))
        await feed.subscribe_windows(
            group_id="g", symbols=[kit.SYM], periods=["60m"], on_close=host.on_close, on_status=host.on_status
        )
        await clock.run_until(kit.t("10:30:00") + LATE)

    kit.run(scenario())
    first = host.closes[0].slices[0]
    assert (first.start_us, first.complete, len(first.bars)) == (kit.t("09:30:00"), True, 1)


# ---------------------------------------------------------------------------- FRONT_RATIO on the anchor day


def _fr_dataset(kit: ModuleType) -> SimDataset:
    # NONE: 10.00 on PREV and on DAY. An ex-dividend on DAY puts PREV at 9.00 on DAY's basis, and a later one on
    # NEXT_DAY puts it at 8.00 on NEXT_DAY's basis. Nothing is anchored at FRI.
    bars = _bars(kit.SYM, "5m", PREV, 100_000) + _bars(kit.SYM, "5m", kit.DAY, 100_000)
    return SimDataset(
        calendar=CAL,
        instruments={kit.SYM: kit.inst(kit.SYM)},
        bars=tuple(bars),
        front_ratio_bars={
            kit.DAY: tuple(_bars(kit.SYM, "5m", PREV, 90_000)),
            kit.NEXT_DAY: tuple(_bars(kit.SYM, "5m", PREV, 80_000) + _bars(kit.SYM, "5m", kit.DAY, 80_000)),
        },
    )


def _closes(batch: BarBatch) -> list[int]:
    return list(batch.columns["close_e4"])


def test_front_ratio_is_served_only_on_its_anchor_day(kit: ModuleType) -> None:
    clock = SimClock(kit.t("09:00:00"))
    src = SimMarketDataSource(_fr_dataset(kit), clock, allowed_lateness_us=LATE)
    feed = SimWindowFeed(src, clock)

    async def scenario() -> None:
        await clock.run_until(kit.t("10:00:00") + LATE)
        snap = feed.snapshot(feed.delivered_upto())
        fr = await snap.bars(symbol=kit.SYM, period="5m", count=100, adjust_mode="FRONT_RATIO")
        assert (fr.adjust_mode, fr.anchor_day) == ("FRONT_RATIO", kit.DAY)
        today = [e for e in fr.columns["bar_end_us"] if e > kit.t("09:00:00")]
        assert len(today) == 6 and today[-1] == kit.t("10:00:00")  # D rows: the snapshot's NONE rows only
        assert _closes(fr) == [90_000] * 48 + [100_000] * 6  # never the 8.00 basis of a later anchor day
        none = await snap.bars(symbol=kit.SYM, period="5m", count=100)
        assert (none.adjust_mode, none.anchor_day) == ("NONE", None) and set(_closes(none)) == {100_000}
        req = HistoryRequest(
            symbols=(kit.SYM,),
            period="5m",
            start_us=kit.t("09:30:00", PREV),
            end_us=kit.t("15:00:00"),
            adjust_mode="FRONT_RATIO",
        )
        up = await src.history(req)
        assert isinstance(up, BarBatch) and up.anchor_day == kit.DAY and _closes(up) == [90_000] * 48 + [100_000] * 6

        await clock.run_until(kit.t("09:00:00", kit.NEXT_DAY))
        with pytest.raises(SimDataError, match="E_SNAPSHOT_EXPIRED"):  # a day-D snapshot read on the next day
            await snap.bars(symbol=kit.SYM, period="5m", count=5, adjust_mode="FRONT_RATIO")
        nxt = await feed.snapshot(feed.delivered_upto()).bars(
            symbol=kit.SYM, period="5m", count=200, adjust_mode="FRONT_RATIO"
        )
        assert nxt.anchor_day == kit.NEXT_DAY and set(_closes(nxt)) == {80_000}

        await clock.run_until(kit.t("09:00:00", FRI))
        with pytest.raises(SimDataError, match="E_HISTORY_UNAVAILABLE"):  # missing anchor day: fail closed
            await feed.snapshot(feed.delivered_upto()).bars(
                symbol=kit.SYM, period="5m", count=5, adjust_mode="FRONT_RATIO"
            )
        with pytest.raises(SimDataError, match="E_HISTORY_UNAVAILABLE"):
            await src.history(req)

    kit.run(scenario())


def test_front_ratio_anchor_day_on_weekend_and_beyond_calendar(kit: ModuleType) -> None:
    ds = SimDataset(
        calendar=CAL,
        instruments={},
        bars=tuple(_bars(kit.SYM, "1d", FRI, 100_000)),
        front_ratio_bars={FRI: ()},
    )
    sat = SimClock(kit.t("10:00:00", "20261219"))
    src = SimMarketDataSource(ds, sat)
    assert src.read_anchor_day() == FRI
    req = HistoryRequest(
        symbols=(kit.SYM,), period="1d", start_us=0, end_us=kit.t("15:00:00", MON), adjust_mode="FRONT_RATIO"
    )
    batch = SimWindowFeed(src, sat).snapshot(0)

    async def scenario() -> None:
        got = await batch.history(req)
        assert isinstance(got, BarBatch) and got.anchor_day == FRI and _closes(got) == [100_000]

    kit.run(scenario())
    late = SimMarketDataSource(ds, SimClock(kit.t("10:00:00", "20261222")))
    with pytest.raises(SimDataError, match="E_CALENDAR"):
        late.read_anchor_day()


def test_adjust_mode_gate_and_dataset_rejects_look_ahead(kit: ModuleType) -> None:
    clock = SimClock(kit.t("10:00:00"))
    plain = SimMarketDataSource(SimDataset(calendar=CAL, instruments={}), clock)
    assert plain.caps().supported_adjust_modes == frozenset({"NONE"})
    src = SimMarketDataSource(_fr_dataset(kit), clock)
    assert src.caps().supported_adjust_modes == frozenset({"NONE", "FRONT_RATIO"})
    snap = SimWindowFeed(src, clock).snapshot(0)

    async def scenario() -> None:
        for mode in ("FRONT", "BACK", "BACK_RATIO"):
            with pytest.raises(SimDataError, match="E_ADJUST_UNSUPPORTED"):
                await snap.bars(symbol=kit.SYM, period="5m", count=1, adjust_mode=mode)  # type: ignore[arg-type]
        for target in (plain, src):
            with pytest.raises(SimDataError, match="E_ADJUST_UNSUPPORTED"):
                await target.history(
                    HistoryRequest(symbols=(kit.SYM,), period="tick", start_us=0, end_us=1, adjust_mode="FRONT_RATIO")
                )
        with pytest.raises(SimDataError, match="E_ADJUST_UNSUPPORTED"):
            await (
                SimWindowFeed(plain, clock)
                .snapshot(0)
                .bars(symbol=kit.SYM, period="5m", count=1, adjust_mode="FRONT_RATIO")
            )

    kit.run(scenario())
    with pytest.raises(ValueError, match="look-ahead"):
        SimDataset(calendar=CAL, instruments={}, front_ratio_bars={kit.DAY: tuple(_bars(kit.SYM, "5m", kit.DAY, 1))})
    with pytest.raises(ValueError, match="not a calendar trading day"):
        SimDataset(calendar=CAL, instruments={}, front_ratio_bars={"20261219": ()})


def test_front_ratio_never_reaches_pushes_or_matching_inputs(kit: ModuleType) -> None:
    ds = _fr_dataset(kit)
    assert {b.close_e4 for b in ds.bars} == {100_000}  # matching is fed `dataset.bars`: NONE only
    assert {b.close_e4 for b in ds.series(kit.SYM, "5m")} == {100_000}
    clock = SimClock(kit.t("09:00:00"))
    feed = SimWindowFeed(SimMarketDataSource(ds, clock, allowed_lateness_us=LATE), clock)
    host = _Host()

    async def scenario() -> None:
        await feed.subscribe_windows(
            group_id="g", symbols=[kit.SYM], periods=["5m"], on_close=host.on_close, on_status=host.on_status
        )
        await clock.run_to_tail(kit.DAY, allowed_lateness_us=LATE)

    kit.run(scenario())
    assert {b.close_e4 for c in host.closes for s in c.slices for b in s.bars} == {100_000}
    assert {b.close_e4 for _, b in feed.published} == {100_000}
