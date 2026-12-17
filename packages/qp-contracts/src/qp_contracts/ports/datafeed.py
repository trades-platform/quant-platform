"""DataFeed, SessionCalendar, WindowFeed, and Clock protocols (doc/02 §6.3)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Protocol

from qp_contracts.enums import AdjustMode
from qp_contracts.ids import Symbol, TradingDay
from qp_contracts.model.market import BarBatch, HistoryRequest, TickBatch, TradingCalendar
from qp_contracts.model.trigger import (
    FeedStatus,
    TriggerId,
    TriggerPeriod,
    WindowClose,
    WindowSubscribeAck,
)


class Clock(Protocol):
    """Monotonic/virtual microsecond clock injected into strategies and backtest."""

    def now_us(self) -> int: ...


class SessionCalendar(Protocol):
    """Read-only exchange calendar and session/window schedule exposed on StrategyContext."""

    def trading_day(self) -> TradingDay | None: ...

    def is_trading_day(self, day: TradingDay) -> bool: ...

    def next_trading_day(self, day: TradingDay) -> TradingDay | None: ...

    def prev_trading_day(self, day: TradingDay) -> TradingDay | None: ...

    def at_us(self, day: TradingDay, hms: str) -> int: ...

    def sessions(self, day: TradingDay) -> tuple[tuple[int, int], ...]: ...

    def windows(self, day: TradingDay, period: TriggerPeriod) -> tuple[tuple[int, int], ...]: ...


class DataFeed(Protocol):
    """Pull-only read-only market data feed consumed by strategies (bound to callback snapshot).

    `adjust_mode` (default NONE; on `history()` it travels in `req.adjust_mode`) is served only when it is in
    `caps.supported_adjust_modes & M1_ADJUST_MODES`, otherwise `E_ADJUST_UNSUPPORTED`. The returned batch echoes
    `adjust_mode`; front-adjusted batches carry `anchor_day` = the read anchor day D, NONE batches carry None.
    Pushed bars (`WindowClose`, `PeriodSlice`) are always unadjusted NONE prices.
    """

    async def bars(
        self,
        *,
        symbol: Symbol,
        period: str,
        count: int,
        require_single_source: bool = False,
        adjust_mode: AdjustMode = "NONE",
    ) -> BarBatch: ...

    async def history(self, req: HistoryRequest) -> BarBatch | TickBatch: ...


class WindowSubscription(Protocol):
    """Closable host-side window subscription handle returned by WindowFeed.subscribe_windows."""

    @property
    def ack(self) -> WindowSubscribeAck: ...

    async def close(self) -> None: ...


class WindowFeed(Protocol):
    """Host-only read-only window subscription capability (never exposed directly to strategies)."""

    async def subscribe_windows(
        self,
        *,
        group_id: TriggerId,
        symbols: Sequence[Symbol],
        periods: Sequence[TriggerPeriod],
        on_close: Callable[[WindowClose], Awaitable[None]],
        on_status: Callable[[FeedStatus], Awaitable[None]],
    ) -> WindowSubscription: ...

    async def calendar(self) -> TradingCalendar: ...

    async def sessions(self, day: TradingDay) -> tuple[tuple[int, int], ...]: ...
