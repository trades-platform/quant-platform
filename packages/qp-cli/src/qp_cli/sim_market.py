"""The `[sim.market]` synthetic price path shared by qp-data (`data.source = "sim"`) and the qp-exec sim driver.

Both processes build `SyntheticMarket` from the same config inputs (seed, max_dev_bp, sim.calendar, instrument
grid), so qp-data SIGNAL quotes, qp-exec REFERENCE quotes and the sim exchange's 1m execution bars are one path.
"""

from __future__ import annotations

from collections.abc import Iterable

from qp_cli.config import InstrumentCfg, PlatformConfig, sim_market_calendar
from qp_contracts.model.market import Bar, Quote, TradingCalendar
from qp_contracts.rules import trading_day_of_us
from qp_data.sources.synthetic import Bar1m, SyntheticInstrument, SyntheticMarket


def build_market(cfg: PlatformConfig, instruments: Iterable[InstrumentCfg]) -> SyntheticMarket:
    """The synthetic market of `instruments` (each must carry `ref_px_e4`) over `sim.calendar`."""
    sim = cfg.sim
    if sim is None:
        raise ValueError("the sim market needs a [sim] section")
    insts = []
    for i in instruments:
        if i.ref_px_e4 is None:
            raise ValueError(f"sim market instrument {i.symbol!r} needs ref_px_e4")
        insts.append(
            SyntheticInstrument(
                symbol=i.symbol,
                ref_px_e4=i.ref_px_e4,
                tick_e4=i.tick_e4,
                up_limit_e4=i.up_limit_e4,
                down_limit_e4=i.down_limit_e4,
            )
        )
    return SyntheticMarket(
        sim.market.seed,
        insts,
        max_dev_bp=sim.market.max_dev_bp,
        calendar=TradingCalendar(market="CN_A", days=sim_market_calendar(sim)),
    )


def execution_bar(b: Bar1m, *, source: str = "sim") -> Bar:
    """One synthetic minute as a complete, final 1m execution bar for `SimExchange.schedule_bars`."""
    return Bar(
        symbol=b.symbol,
        period="1m",
        bar_start_us=b.bar_start_us,
        bar_end_us=b.bar_end_us,
        open_e4=b.open_e4,
        high_e4=b.high_e4,
        low_e4=b.low_e4,
        close_e4=b.close_e4,
        volume=b.volume,
        amount_e4=b.amount_e4,
        source=source,
        src_gen=0,
        derivation="NATIVE",
        final=True,
        complete=True,
    )


def bars_after(market: SyntheticMarket, symbols: Iterable[str], day: str, after_us: int) -> list[Bar]:
    """Every 1m bar of `day` (all `symbols`) whose `bar_end_us > after_us`, ordered by end time then symbol."""
    if day not in market.calendar.days:
        return []
    out = [execution_bar(b) for sym in symbols for b in market.minute_bars(sym, day) if b.bar_end_us > after_us]
    out.sort(key=lambda b: (b.bar_end_us, b.symbol))
    return out


def reference_quote(market: SyntheticMarket, symbol: str, tick_e4: int, now_us: int) -> Quote | None:
    """The REFERENCE quote of `symbol` at `now_us`: the latest reveal (`state_at`), bid = last, ask = last + tick.

    None before the day's first trade. The quote carries the reveal's own instant, never `now_us`.
    """
    st = market.state_at(symbol, now_us)
    if st is None:
        return None
    return Quote(
        symbol=symbol,
        exch_ts_ms=st.exch_us // 1000,
        recv_us=now_us,
        last_e4=st.last_e4,
        prev_close_e4=market.prev_close_e4(symbol, trading_day_of_us(st.exch_us)),
        volume=st.cum_volume,
        amount_e4=st.cum_amount_e4,
        bid_px_e4=(st.last_e4,),
        ask_px_e4=(st.last_e4 + tick_e4,),
        source="sim",
        src_gen=0,
    )
