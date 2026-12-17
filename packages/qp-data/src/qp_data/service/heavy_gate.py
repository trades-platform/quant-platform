"""Gateway heavy_concurrency=2 throttling and range limits for qmt_qpd (doc/05 §2.1)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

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
from qp_contracts.ports.data_source import MarketDataSource, Subscription
from qp_contracts.ports.datafeed import Clock
from qp_contracts.rules import cn_a_sessions
from qp_data.client.calendar import exchange_trading_day
from qp_data.sources.base import DataSourceError

_DAY_US: int = 86_400 * 1_000_000


@dataclass(frozen=True, slots=True)
class HeavyGateConfig:
    heavy_concurrency: int = 2
    max_symbols_per_call: int = 50
    max_tick_days: int = 1
    max_minute_days: int = 31
    max_daily_days: int = 3660
    block_intraday_download: bool = True

    def __post_init__(self) -> None:
        if self.heavy_concurrency < 1:
            raise ValueError("heavy_concurrency must be >= 1")
        if self.max_symbols_per_call < 1:
            raise ValueError("max_symbols_per_call must be >= 1")


class HeavyGateGuard:
    """MarketDataSource wrapper enforcing Gateway heavy-gate concurrency, symbol, range, and intraday rules."""

    def __init__(
        self,
        inner: MarketDataSource,
        *,
        config: HeavyGateConfig | None = None,
        clock: Clock | None = None,
        calendar: TradingCalendar | None = None,
    ) -> None:
        self._inner = inner
        self._cfg = config or HeavyGateConfig()
        self._clock = clock
        self._calendar = calendar
        self._sem = asyncio.Semaphore(self._cfg.heavy_concurrency)

    def caps(self) -> DataCaps:
        """The inner caps with every field carried through (history periods, rollups, stability, adjust modes);
        only `heavy_gate` and the symbol cap are overridden."""
        inner_caps = self._inner.caps()
        fields: dict[str, Any] = {name: getattr(inner_caps, name) for name in DataCaps.__struct_fields__}
        fields["heavy_gate"] = True
        fields["max_symbols_per_call"] = min(inner_caps.max_symbols_per_call, self._cfg.max_symbols_per_call)
        return DataCaps(**fields)

    def _check_symbol_limit(self, symbols: Sequence[Symbol]) -> None:
        cap = min(self._inner.caps().max_symbols_per_call, self._cfg.max_symbols_per_call)
        if not symbols or len(symbols) > cap:
            raise DataSourceError("E_HEAVY_LIMIT", f"symbols count {len(symbols)} exceeds heavy limit {cap}")

    def _check_history_span(self, req: HistoryRequest) -> None:
        span_us = req.end_us - req.start_us
        if span_us <= 0:
            raise DataSourceError("E_BAD_REQUEST", "history end_us must be > start_us")
        period = req.period
        if period == "tick":
            max_days = self._cfg.max_tick_days
        elif period.endswith("m"):
            max_days = self._cfg.max_minute_days
        elif period.endswith("d"):
            max_days = self._cfg.max_daily_days
        else:
            raise DataSourceError("E_UNSUPPORTED", f"unsupported history period {period!r}")
        if span_us > max_days * _DAY_US:
            raise DataSourceError(
                "E_HEAVY_LIMIT",
                f"period {period!r} range exceeds limit of {max_days} day(s)",
            )

    def _is_intraday(self) -> bool:
        if self._clock is None:
            return False
        now = self._clock.now_us()
        day = exchange_trading_day(now)
        if self._calendar is not None and not self._calendar.is_trading_day(day):
            return False
        return any(start <= now <= end for start, end in cn_a_sessions(day))

    async def history(self, req: HistoryRequest) -> BarBatch | TickBatch:
        self._check_symbol_limit(req.symbols)
        self._check_history_span(req)
        async with self._sem:
            return await self._inner.history(req)

    async def subscribe_quotes(
        self,
        symbols: Sequence[Symbol],
        on_quote: Callable[[Quote], Awaitable[None]],
    ) -> Subscription:
        return await self._inner.subscribe_quotes(symbols, on_quote)

    async def dividend_factors(
        self,
        *,
        symbols: Sequence[Symbol],
        start_day: TradingDay,
        end_day: TradingDay,
    ) -> tuple[DividendFactor, ...]:
        self._check_symbol_limit(symbols)
        async with self._sem:
            return await self._inner.dividend_factors(symbols=symbols, start_day=start_day, end_day=end_day)

    async def calendar(self, *, market: str) -> TradingCalendar:
        return await self._inner.calendar(market=market)

    async def instrument(self, *, symbol: Symbol) -> InstrumentMeta:
        return await self._inner.instrument(symbol=symbol)

    async def snapshot(self, *, symbols: Sequence[Symbol]) -> tuple[Quote, ...]:
        self._check_symbol_limit(symbols)
        return await self._inner.snapshot(symbols=symbols)

    async def download_history(self, req: DownloadRequest) -> DownloadJob:
        if self._cfg.block_intraday_download and self._is_intraday():
            raise DataSourceError("E_INTRADAY_DOWNLOAD_FORBIDDEN", "offline history download forbidden intraday")
        self._check_symbol_limit(req.symbols)
        async with self._sem:
            return await self._inner.download_history(req)

    async def download_status(self, *, job_id: str) -> DownloadJob:
        return await self._inner.download_status(job_id=job_id)

    async def close(self) -> None:
        await self._inner.close()
