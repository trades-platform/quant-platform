"""Unit tests for deterministic SyntheticMarket and SIGNAL-only SyntheticSource."""

from __future__ import annotations

import asyncio

import pytest

from qp_contracts.enums import BarPeriod
from qp_contracts.model.market import Bar, HistoryRequest, Quote, TradingCalendar
from qp_contracts.rules import at_us, bar_windows, cn_a_sessions, is_bar_period
from qp_data.service import DataFeedServer, SourceRouter
from qp_data.sources import (
    DataSourceError,
    ReferenceRoleForbiddenError,
    SyntheticInstrument,
    SyntheticMarket,
    SyntheticSource,
    SyntheticSourceConfig,
)

DAY1 = "20260105"  # Monday
DAY2 = "20260106"  # Tuesday
DAY3 = "20260109"  # Friday
DAY4 = "20260112"  # Next Monday (spans weekend 20260110-20260111)
SYM_A = "600519.SH"
SYM_B = "000001.SZ"


class _FakeClock:
    def __init__(self, now_us: int) -> None:
        self.t = now_us

    def now_us(self) -> int:
        return self.t


def _calendar() -> TradingCalendar:
    return TradingCalendar(market="CN_A", days=(DAY1, DAY2, DAY3, DAY4))


def _instruments() -> tuple[SyntheticInstrument, ...]:
    return (
        SyntheticInstrument(
            symbol=SYM_A,
            ref_px_e4=15_000_000,
            tick_e4=100,
            up_limit_e4=16_500_000,
            down_limit_e4=13_500_000,
        ),
        SyntheticInstrument(
            symbol=SYM_B,
            ref_px_e4=120_000,
            tick_e4=100,
            up_limit_e4=132_000,
            down_limit_e4=108_000,
        ),
    )


def _make_market(*, seed: int = 42, max_dev_bp: int = 500) -> SyntheticMarket:
    return SyntheticMarket(seed=seed, instruments=_instruments(), max_dev_bp=max_dev_bp, calendar=_calendar())


def test_deterministic_path_limits_ticks_and_day_continuity() -> None:
    m1 = _make_market(seed=7)
    m2 = _make_market(seed=7)
    m3 = _make_market(seed=8)

    for sym in (SYM_A, SYM_B):
        inst = m1.instrument(sym)
        bars_d1 = m1.minute_bars(sym, DAY1)
        assert bars_d1 == m2.minute_bars(sym, DAY1)
        assert len(bars_d1) == 240
        assert bars_d1[0].open_e4 == inst.ref_px_e4
        assert bars_d1 != m3.minute_bars(sym, DAY1)

        bars_d2 = m1.minute_bars(sym, DAY2)
        assert bars_d2[0].open_e4 == bars_d1[-1].close_e4
        assert m1.prev_close_e4(sym, DAY2) == bars_d1[-1].close_e4

        lo_dev = (inst.ref_px_e4 * (10_000 - 500) + 9_999) // 10_000
        hi_dev = (inst.ref_px_e4 * (10_000 + 500)) // 10_000
        lo = max(inst.down_limit_e4, lo_dev)
        hi = min(inst.up_limit_e4, hi_dev)
        for b in (*bars_d1, *bars_d2):
            for px in (b.open_e4, b.high_e4, b.low_e4, b.close_e4):
                assert lo <= px <= hi
                assert px % inst.tick_e4 == 0
            assert b.low_e4 <= b.open_e4 <= b.high_e4
            assert b.low_e4 <= b.close_e4 <= b.high_e4
            assert b.volume > 0 and b.volume % 100 == 0
            assert b.amount_e4 > 0


def test_reveals_have_positive_delta_vol_and_exact_off_session_stamps() -> None:
    m = _make_market(seed=11)
    open_us = cn_a_sessions(DAY1)[0][0]
    morning_end = cn_a_sessions(DAY1)[0][1]
    close_us = cn_a_sessions(DAY1)[-1][1]

    # Pre-open and non-trading days return None.
    assert m.state_at(SYM_A, open_us - 1) is None
    assert m.state_at(SYM_A, at_us("20260110", "10:00:00")) is None

    # Every minute produces 4 strictly positive-volume reveals matching bar volume and amount.
    reveals = m.reveals_between(SYM_A, open_us - 1, close_us)
    assert len(reveals) == 240 * 4
    prev_vol = 0
    prev_amt = 0
    prev_ts = -1
    for rev in reveals:
        assert rev.exch_us > prev_ts
        dv = rev.cum_volume - prev_vol
        da = rev.cum_amount_e4 - prev_amt
        assert dv > 0 and dv % 100 == 0
        assert da == rev.last_e4 * dv
        prev_vol = rev.cum_volume
        prev_amt = rev.cum_amount_e4
        prev_ts = rev.exch_us

    # Outside sessions after trading, state_at keeps the reveal's own timestamp (never re-stamped).
    lunch_state = m.state_at(SYM_A, at_us(DAY1, "12:00:00"))
    assert lunch_state is not None
    assert lunch_state.exch_us == morning_end - 1_000_000

    after_close = m.state_at(SYM_A, at_us(DAY1, "16:30:00"))
    assert after_close is not None
    assert after_close.exch_us == close_us - 1_000_000
    assert after_close == reveals[-1]


async def _run_day_with_interval(
    market: SyntheticMarket,
    day: str,
    step_s: int,
) -> dict[tuple[BarPeriod, int, int], Bar]:
    """Feed a whole day of emitted quotes (observed before open) through SourceRouter and collect sealed Live(D)."""
    start_us = at_us(day, "09:29:50")
    clock = _FakeClock(start_us)
    router = SourceRouter(calendar=market.calendar, clock=clock, allowed_lateness_us=3_000_000)
    src = SyntheticSource(
        SyntheticSourceConfig(quote_interval_ms=step_s * 1000),
        market=market,
        now_us_fn=clock.now_us,
    )
    router.register_source(src, is_external=True, role="SIGNAL", make_active=True)
    server = DataFeedServer(router=router, clock=clock, feed_instance="sim-test")

    received: list[Quote] = []

    async def on_quote(q: Quote) -> None:
        received.append(q)
        await router.ingest_quote(q)

    # Start observing before the open (known zero baseline) and drive emit_once deterministically.
    router.aggregator.observe((SYM_A,), start_us)
    sub = await src.subscribe_quotes((SYM_A,), on_quote)
    # Pause background sleep loop by testing emit_once directly; cancel task cleanly via close at the end.
    await src.emit_once()
    assert received == []

    end_us = at_us(day, "15:00:10")
    cur = start_us
    while cur < end_us:
        cur = min(end_us, cur + step_s * 1_000_000)
        clock.t = cur
        await src.emit_once()
        await server.seal_due_deadline(cur)

    sub.close()
    await src.close()

    out: dict[tuple[BarPeriod, int, int], Bar] = {}
    for p in ("1m", "5m", "15m", "30m", "60m", "120m", "1d"):
        assert is_bar_period(p)
        rows, gaps = router.cache.visible(SYM_A, p, None)
        assert gaps == []
        for b in rows:
            out[(p, b.bar_start_us, b.bar_end_us)] = b
    return out


def test_live_aggregation_matches_history_ohlcv_across_all_periods_and_intervals() -> None:
    async def scenario() -> None:
        market = _make_market(seed=99)
        sealed_1s = await _run_day_with_interval(market, DAY1, step_s=1)
        sealed_10s = await _run_day_with_interval(market, DAY1, step_s=10)

        # Different polling intervals emit identical sealed Live(D) bars (no skipped reveals).
        assert set(sealed_1s) == set(sealed_10s)
        for key, b1 in sealed_1s.items():
            b10 = sealed_10s[key]
            assert (b1.open_e4, b1.high_e4, b1.low_e4, b1.close_e4, b1.volume, b1.amount_e4, b1.complete) == (
                b10.open_e4,
                b10.high_e4,
                b10.low_e4,
                b10.close_e4,
                b10.volume,
                b10.amount_e4,
                b10.complete,
            )

        # Compare every period's sealed Live(D) bars against history (OHLCV + amount_e4 + complete; derivation differs).
        after_close = _FakeClock(at_us(DAY2, "09:00:00"))
        src = SyntheticSource(SyntheticSourceConfig(), market=market, now_us_fn=after_close.now_us)
        for period in ("1m", "5m", "15m", "30m", "60m", "1d"):
            assert is_bar_period(period)
            wins = bar_windows(DAY1, period)
            batch = await src.history(
                HistoryRequest(
                    symbols=(SYM_A,),
                    period=period,
                    start_us=at_us(DAY1, "00:00:00"),
                    end_us=at_us(DAY1, "00:00:00") + 86_400_000_000,
                    adjust_mode="NONE",
                )
            )
            cols = batch.columns
            assert len(cols["bar_start_us"]) == len(wins)
            for i, (ws, we) in enumerate(wins):
                live_bar = sealed_1s[(period, ws, we)]
                assert live_bar.derivation == "AGGREGATED"
                assert batch.derivations[i] == "NATIVE"
                assert (
                    live_bar.open_e4,
                    live_bar.high_e4,
                    live_bar.low_e4,
                    live_bar.close_e4,
                    live_bar.volume,
                    live_bar.amount_e4,
                    int(live_bar.complete),
                ) == (
                    cols["open_e4"][i],
                    cols["high_e4"][i],
                    cols["low_e4"][i],
                    cols["close_e4"][i],
                    cols["volume"][i],
                    cols["amount_e4"][i],
                    cols["complete"][i],
                )
        await src.close()

    asyncio.run(scenario())


def test_history_spans_weekends_errors_adjust_and_120m_rollup() -> None:
    async def scenario() -> None:
        market = _make_market(seed=123)
        clock = _FakeClock(at_us(DAY4, "10:00:00"))
        src = SyntheticSource(SyntheticSourceConfig(), market=market, now_us_fn=clock.now_us)

        # Weekend span returns empty BarBatch (never E_BAD_REQUEST).
        weekend = await src.history(
            HistoryRequest(
                symbols=(SYM_A,),
                period="1d",
                start_us=at_us("20260110", "00:00:00"),
                end_us=at_us("20260112", "00:00:00"),
            )
        )
        assert len(weekend.columns["bar_start_us"]) == 0

        # 00:00 -> 00:00 multi-day span across weekend returns exactly the trading days before today.
        multi = await src.history(
            HistoryRequest(
                symbols=(SYM_A,),
                period="1d",
                start_us=at_us(DAY1, "00:00:00"),
                end_us=at_us(DAY4, "00:00:00"),
            )
        )
        assert len(multi.columns["bar_start_us"]) == 3
        assert all(f == 1 for f in multi.columns["final"])

        # Intraday today: only windows ended by `now` (10:00:00) are served, all finalised.
        intraday = await src.history(
            HistoryRequest(
                symbols=(SYM_A,),
                period="5m",
                start_us=at_us(DAY4, "00:00:00"),
                end_us=at_us(DAY4, "23:59:59"),
            )
        )
        assert len(intraday.columns["bar_start_us"]) == 6  # 09:30..10:00 = six 5m bars
        assert intraday.columns["bar_end_us"][-1] == at_us(DAY4, "10:00:00")
        assert all(f == 1 for f in intraday.columns["final"])

        # start_us >= end_us -> E_BAD_REQUEST
        with pytest.raises(DataSourceError) as exc_info:
            await src.history(
                HistoryRequest(
                    symbols=(SYM_A,), period="1m", start_us=at_us(DAY1, "10:00:00"), end_us=at_us(DAY1, "10:00:00")
                )
            )
        assert exc_info.value.code == "E_BAD_REQUEST"

        # Unknown symbol -> E_BAD_REQUEST
        with pytest.raises(DataSourceError) as exc_info:
            await src.history(
                HistoryRequest(
                    symbols=("600000.SH",),
                    period="1m",
                    start_us=at_us(DAY1, "09:30:00"),
                    end_us=at_us(DAY1, "10:00:00"),
                )
            )
        assert exc_info.value.code == "E_BAD_REQUEST"

        # FRONT_RATIO -> E_ADJUST_UNSUPPORTED
        with pytest.raises(DataSourceError) as exc_info:
            await src.history(
                HistoryRequest(
                    symbols=(SYM_A,),
                    period="5m",
                    start_us=at_us(DAY1, "09:30:00"),
                    end_us=at_us(DAY1, "10:00:00"),
                    adjust_mode="FRONT_RATIO",
                )
            )
        assert exc_info.value.code == "E_ADJUST_UNSUPPORTED"

        # tick -> E_UNSUPPORTED
        with pytest.raises(DataSourceError) as exc_info:
            await src.history(
                HistoryRequest(
                    symbols=(SYM_A,), period="tick", start_us=at_us(DAY1, "09:30:00"), end_us=at_us(DAY1, "10:00:00")
                )
            )
        assert exc_info.value.code == "E_UNSUPPORTED"

        # 120m through SourceRouter / HistoryService rolls up cleanly from native 60m.
        router = SourceRouter(calendar=market.calendar, clock=clock, allowed_lateness_us=3_000_000)
        router.register_source(src, is_external=True, role="SIGNAL", make_active=True)
        rolled = await router.history_service.read(
            symbol=SYM_A,
            period="120m",
            adjust_mode="NONE",
            t_us=at_us(DAY4, "09:30:00"),
            max_seq=None,
            gen=router.generation,
            start_us=at_us(DAY1, "00:00:00"),
            end_us=at_us(DAY1, "00:00:00") + 86_400_000_000,
        )
        assert len(rolled.columns["bar_start_us"]) == 2
        expected_am = market.bar(SYM_A, "120m", at_us(DAY1, "09:30:00"), at_us(DAY1, "11:30:00"))
        expected_pm = market.bar(SYM_A, "120m", at_us(DAY1, "13:00:00"), at_us(DAY1, "15:00:00"))
        for idx, exp in enumerate((expected_am, expected_pm)):
            assert (
                rolled.columns["open_e4"][idx],
                rolled.columns["high_e4"][idx],
                rolled.columns["low_e4"][idx],
                rolled.columns["close_e4"][idx],
                rolled.columns["volume"][idx],
                rolled.columns["amount_e4"][idx],
            ) == (exp.open_e4, exp.high_e4, exp.low_e4, exp.close_e4, exp.volume, exp.amount_e4)

        # dividend_factors returns empty tuple; REFERENCE methods fail closed.
        assert await src.dividend_factors(symbols=(SYM_A,), start_day=DAY1, end_day=DAY2) == ()
        with pytest.raises(ReferenceRoleForbiddenError):
            await src.calendar(market="CN_A")
        with pytest.raises(ReferenceRoleForbiddenError):
            await src.instrument(symbol=SYM_A)
        with pytest.raises(ReferenceRoleForbiddenError):
            await src.snapshot(symbols=(SYM_A,))

        await src.close()

    asyncio.run(scenario())


def test_subscription_task_lifecycle_and_clean_close() -> None:
    async def scenario() -> None:
        market = _make_market(seed=5)
        clock = _FakeClock(at_us(DAY1, "09:30:05"))
        src = SyntheticSource(
            SyntheticSourceConfig(quote_interval_ms=10),
            market=market,
            now_us_fn=clock.now_us,
        )
        got_a: list[Quote] = []
        got_b: list[Quote] = []

        async def on_a(q: Quote) -> None:
            got_a.append(q)

        async def on_b(q: Quote) -> None:
            got_b.append(q)

        assert src._task is None
        sub1 = await src.subscribe_quotes((SYM_A,), on_a)
        task1 = src._task
        assert task1 is not None and not task1.done()

        sub2 = await src.subscribe_quotes((SYM_B,), on_b)
        assert src._task is task1

        # Advance clock past the next reveal and let the background loop tick.
        await asyncio.sleep(0.03)
        assert len(got_a) == 1 and got_a[0].symbol == SYM_A
        assert len(got_b) == 1 and got_b[0].symbol == SYM_B

        clock.t = at_us(DAY1, "09:30:20")
        await asyncio.sleep(0.03)
        assert len(got_a) == 2 and got_a[-1].exch_ts_ms == at_us(DAY1, "09:30:15") // 1000
        assert len(got_b) == 2 and got_b[-1].exch_ts_ms == at_us(DAY1, "09:30:15") // 1000

        # Closing one sub keeps the background task alive; closing the last stops it.
        sub1.close()
        assert src._task is task1 and not task1.done()
        sub2.close()
        await asyncio.sleep(0.02)
        assert task1.done() and src._task is None

        # Re-subscribing starts a fresh task, and close() cancels and awaits everything cleanly.
        sub3 = await src.subscribe_quotes((SYM_A,), on_a)
        task2 = src._task
        assert task2 is not None and task2 is not task1
        await src.close()
        assert task2.done()
        assert src._task is None
        assert not src._retired_tasks
        assert sub3.closed

        with pytest.raises(DataSourceError) as exc_info:
            await src.subscribe_quotes((SYM_A,), on_a)
        assert exc_info.value.code == "E_CLOSED"

    asyncio.run(scenario())
