"""Unit tests for qp_exec.ref.RefCache (doc/03 §5)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import Literal

import pytest

from qp_contracts.enums import InstrumentClass
from qp_contracts.ids import Symbol, TradingDay
from qp_contracts.model.caps import DataCaps
from qp_contracts.model.market import (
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
from qp_exec.ref import RefCache, RefSourceError


class _FakeSub:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _FakeRefSource:
    def __init__(self, roles: frozenset[Literal["SIGNAL", "REFERENCE"]]) -> None:
        self._roles = roles
        self.cb: Callable[[Quote], Awaitable[None]] | None = None
        self.subs: list[_FakeSub] = []
        self.snap_quotes: list[Quote] = []

    def caps(self) -> DataCaps:
        return DataCaps(source_id="qmt_ref", roles=self._roles, heavy_gate=False, max_symbols_per_call=100)

    async def history(self, req: HistoryRequest) -> BarBatch | TickBatch:
        raise NotImplementedError

    async def subscribe_quotes(
        self, symbols: Sequence[Symbol], on_quote: Callable[[Quote], Awaitable[None]]
    ) -> _FakeSub:
        _ = symbols
        self.cb = on_quote
        sub = _FakeSub()
        self.subs.append(sub)
        return sub

    async def dividend_factors(
        self, *, symbols: Sequence[Symbol], start_day: TradingDay, end_day: TradingDay
    ) -> tuple[DividendFactor, ...]:
        _ = (symbols, start_day, end_day)
        return ()

    async def calendar(self, *, market: str) -> TradingCalendar:
        _ = market
        return TradingCalendar(market="CN_A", days=("20260401", "20260402"))

    async def instrument(self, *, symbol: Symbol) -> InstrumentMeta:
        return InstrumentMeta(
            symbol=symbol,
            exchange="SH" if symbol.endswith(".SH") else "SZ",
            inst_class=InstrumentClass.MAIN,
            tick_e4=100,
            up_limit_e4=110_000,
            down_limit_e4=90_000,
            suspended=False,
            lot=100,
            t0=False,
            source="qmt_ref",
        )

    async def snapshot(self, *, symbols: Sequence[Symbol]) -> tuple[Quote, ...]:
        _ = symbols
        return tuple(self.snap_quotes)

    async def download_history(self, req: DownloadRequest) -> DownloadJob:
        raise NotImplementedError

    async def download_status(self, *, job_id: str) -> DownloadJob:
        raise NotImplementedError

    async def close(self) -> None:
        return None


def _q(sym: str, recv_us: int, *, stale: bool = False, age_ms: int | None = None) -> Quote:
    return Quote(
        symbol=sym,
        exch_ts_ms=recv_us // 1000,
        recv_us=recv_us,
        last_e4=100_000,
        bid_px_e4=(99_900,),
        ask_px_e4=(100_100,),
        source="qmt_ref",
        src_gen=1,
        stale=stale,
        age_ms=age_ms,
    )


def test_ref_cache_rejects_signal_only_source() -> None:
    with pytest.raises(RefSourceError, match="REFERENCE"):
        RefCache(_FakeRefSource(frozenset({"SIGNAL"})))


def test_ref_cache_ref_gen_bumps_on_resub_snapshot_reconnect_and_stale() -> None:
    async def _run() -> None:
        src = _FakeRefSource(frozenset({"REFERENCE"}))
        cache = RefCache(src, max_symbols=2)

        cal = await cache.load_calendar()
        assert cal.is_trading_day("20260401")

        loaded = await cache.ensure_instruments(["600519.SH", "000001.SZ", "300750.SZ"])
        assert loaded == ("600519.SH", "000001.SZ")
        assert cache.get_meta("300750.SZ") is None  # capacity overflow stays uncached

        g1 = await cache.subscribe(["600519.SH", "000001.SZ", "300750.SZ"])
        assert g1 == 1 and cache.subscribed_symbols == ("600519.SH", "000001.SZ")
        await cache.on_quote(_q("600519.SH", 10_000_000))
        ok, err = cache.check_fresh("600519.SH", now_us=10_500_000, max_age_ms=3000, expected_ref_gen=g1)
        assert ok and err is None

        # Quote age > max_age_ms -> QUOTE_STALE
        ok_old, err_old = cache.check_fresh("600519.SH", now_us=14_000_000, max_age_ms=3000, expected_ref_gen=g1)
        assert not ok_old and err_old == "QUOTE_STALE"

        # Same-connection snapshot refresh bumps ref_gen -> prior expected_ref_gen fails
        src.snap_quotes = [_q("600519.SH", 15_000_000)]
        g2 = await cache.refresh_snapshot(["600519.SH"])
        assert g2 == 2
        assert cache.check_fresh("600519.SH", now_us=15_100_000, max_age_ms=3000, expected_ref_gen=g1) == (
            False,
            "QUOTE_STALE",
        )
        assert cache.check_fresh("600519.SH", now_us=15_100_000, max_age_ms=3000, expected_ref_gen=g2) == (True, None)

        # Outer stale=True bumps ref_gen and invalidates cache
        await cache.on_quote(_q("600519.SH", 16_000_000, stale=True))
        assert cache.ref_gen == 3 and not cache.healthy
        assert cache.check_fresh("600519.SH", now_us=16_000_000, max_age_ms=3000) == (False, "REF_UNAVAILABLE")

        # Reconnect bumps ref_gen and clears quotes
        g4 = cache.on_reconnect()
        assert g4 == 4 and cache.get_quote("600519.SH")[0] is None

        # Resubscribe closes previous sub and bumps ref_gen
        g5 = await cache.subscribe(["600519.SH"])
        assert g5 == 5 and src.subs[0].closed
        cache.close()
        assert src.subs[1].closed

    asyncio.run(_run())
