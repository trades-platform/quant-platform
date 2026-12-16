"""DataFeed and Clock protocols consumed by strategies (doc/02 §6.3)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Protocol

from qp_contracts.ids import Symbol
from qp_contracts.model.market import Bar, BarBatch, DataStatusEvent, HistoryRequest, Quote, TickBatch


class Clock(Protocol):
    """Monotonic/virtual microsecond clock injected into strategies and backtest."""

    def now_us(self) -> int: ...


class DataFeed(Protocol):
    """Read-only market data feed consumed by L3 strategies (never carries control commands)."""

    async def bars(
        self,
        *,
        symbol: Symbol,
        period: str,
        count: int,
        require_single_source: bool = False,
    ) -> BarBatch: ...

    async def history(self, req: HistoryRequest) -> BarBatch | TickBatch: ...

    async def subscribe(
        self,
        symbols: Sequence[Symbol],
        *,
        on_quote: Callable[[Quote], Awaitable[None]] | None = None,
        on_bar: Callable[[Bar], Awaitable[None]] | None = None,
    ) -> None: ...

    def on_status(self, callback: Callable[[DataStatusEvent], Awaitable[None]]) -> None: ...
