"""MarketDataSource and Subscription protocols (doc/02 §6.3, doc/05 §2)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Protocol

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


class Subscription(Protocol):
    def close(self) -> None: ...


class MarketDataSource(Protocol):
    """Market data source adapter implemented by QmtMarketDataSource (REFERENCE+SIGNAL) and external SIGNAL sources."""

    def caps(self) -> DataCaps: ...

    async def history(self, req: HistoryRequest) -> BarBatch | TickBatch:
        """Upstream history with prices fetched already adjusted by the source (never adjusted locally).

        Must reject `req.adjust_mode not in caps().supported_adjust_modes & M1_ADJUST_MODES`, and any non-NONE
        mode for ticks or periods outside the seven bar periods, with `E_ADJUST_UNSUPPORTED`; the returned batch
        echoes the requested `adjust_mode` (and `anchor_day` for front-adjusted modes).
        """
        ...

    async def subscribe_quotes(
        self,
        symbols: Sequence[Symbol],
        on_quote: Callable[[Quote], Awaitable[None]],
    ) -> Subscription: ...

    # Read-only reference / anchor-integrity check port; qp-data never caches or applies factors.
    async def dividend_factors(
        self,
        *,
        symbols: Sequence[Symbol],
        start_day: TradingDay,
        end_day: TradingDay,
    ) -> tuple[DividendFactor, ...]: ...

    # REFERENCE-only methods (must fail-closed on external SIGNAL sources)
    async def calendar(self, *, market: str) -> TradingCalendar: ...

    async def instrument(self, *, symbol: Symbol) -> InstrumentMeta: ...

    async def snapshot(self, *, symbols: Sequence[Symbol]) -> tuple[Quote, ...]: ...

    # M2 offline download hooks
    async def download_history(self, req: DownloadRequest) -> DownloadJob: ...

    async def download_status(self, *, job_id: str) -> DownloadJob: ...

    async def close(self) -> None: ...
