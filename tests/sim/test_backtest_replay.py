"""Multi-day backtest replay: each day reads FRONT_RATIO on its own anchor basis, and pushes stay unadjusted."""

from __future__ import annotations

import asyncio

from qp_broker_sim import SimClock, SimDataset, SimMarketDataSource, SimWindowFeed
from qp_contracts.model.market import Bar, TradingCalendar
from qp_contracts.model.trigger import FeedStatus, WindowClose
from qp_contracts.rules import BAR_PERIODS, at_us, bar_windows

SYM = "600000.SH"
LATE = 3_000_000
D0, D1, D2, D3 = "20261214", "20261215", "20261216", "20261217"
CAL = TradingCalendar(market="CN_A", days=(D0, D1, D2, D3))


def _bars(period: str, day: str, px: int) -> list[Bar]:
    return [
        Bar(
            symbol=SYM,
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


def _daily(days: tuple[str, ...], px: int) -> tuple[Bar, ...]:
    return tuple(b for d in days for b in _bars("1d", d, px))


def test_daily_replay_never_sees_a_future_ex_dividend() -> None:
    # Unadjusted close is 10.00 every day. D2 goes ex-dividend (earlier days become 9.00 on D2's basis) and so
    # does D3 (8.00 on D3's basis). On D1 nothing is adjusted yet.
    none_bars = tuple(b for d in (D0, D1, D2, D3) for p in BAR_PERIODS for b in _bars(p, d, 100_000))
    ds = SimDataset(
        calendar=CAL,
        instruments={},
        bars=none_bars,
        front_ratio_bars={
            D1: _daily((D0,), 100_000),
            D2: _daily((D0, D1), 90_000),
            D3: _daily((D0, D1, D2), 80_000),
        },
    )
    clock = SimClock(at_us(D1, "09:00:00"))
    feed = SimWindowFeed(SimMarketDataSource(ds, clock, allowed_lateness_us=LATE), clock)
    closes: list[WindowClose] = []
    seen: dict[str, list[int]] = {}

    async def on_close(wc: WindowClose) -> None:
        closes.append(wc)

    async def on_status(_: FeedStatus) -> None:
        return None

    async def replay() -> None:
        await feed.subscribe_windows(
            group_id="g", symbols=[SYM], periods=list(BAR_PERIODS), on_close=on_close, on_status=on_status
        )
        for day in (D1, D2, D3):
            feed.schedule_day(day)
            await clock.run_until(at_us(day, "15:00:00") + LATE)
            snap = feed.snapshot(feed.delivered_upto())
            batch = await snap.bars(symbol=SYM, period="1d", count=10, adjust_mode="FRONT_RATIO")
            assert batch.anchor_day == day
            seen[day] = list(batch.columns["close_e4"])

    asyncio.run(replay())
    assert seen == {
        D1: [100_000, 100_000],
        D2: [90_000, 90_000, 100_000],
        D3: [80_000, 80_000, 80_000, 100_000],
    }
    assert len(closes) == 3 * 240 and all(c.complete for c in closes)
    assert {b.close_e4 for c in closes for s in c.slices for b in s.bars} == {100_000}
    assert [c.trading_day for c in closes if any(s.period == "1d" for s in c.slices)] == [D1, D2, D3]
