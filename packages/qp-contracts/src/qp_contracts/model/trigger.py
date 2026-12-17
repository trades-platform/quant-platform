"""Declarative schedule and multi-period bar-close trigger DTOs (doc/02 §5, §6.3, §8, §9.2)."""

from __future__ import annotations

from typing import Annotated, Literal

from msgspec import Meta

from qp_contracts.enums import BarPeriod
from qp_contracts.ids import (
    Int64,
    NonNegI64,
    PosI64,
    ShortStr,
    Symbol,
    TradingDay,
)
from qp_contracts.model.base import QpStruct
from qp_contracts.model.market import Bar, DataStatusEvent

TRIGGER_ID_PATTERN = r"^[a-z][a-z0-9_]{0,31}$"
HHMMSS_PATTERN = r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]$"

TriggerPeriod = BarPeriod
TriggerId = Annotated[str, Meta(pattern=TRIGGER_ID_PATTERN)]
HHMMSS = Annotated[str, Meta(pattern=HHMMSS_PATTERN)]
MissingReason = Literal["SUSPENDED", "NO_TRADE", "NO_DATA", "GAP", "PARTIAL_START"]
SealReason = Literal["WATERMARK", "DEADLINE"]
SlotStatus = Literal["PENDING", "DONE", "INTERRUPTED", "CONSUMED", "MISSED_START", "MISSED_LATE", "HALTED"]


class ScheduleSpec(QpStruct, frozen=True, kw_only=True):
    """Fixed exchange-local time trigger, firing at most once per trading day."""

    id: TriggerId
    at: HHMMSS
    max_delay_ms: PosI64 = 5000


class WindowSpec(QpStruct, frozen=True, kw_only=True):
    """Cross-sectional bar-close trigger group combining all periods closing at the same boundary."""

    id: TriggerId
    symbols: tuple[Symbol, ...]
    periods: tuple[TriggerPeriod, ...]


class TriggerPlan(QpStruct, frozen=True, kw_only=True):
    """Declarative trigger plan derived purely from a strategy's Params."""

    schedules: tuple[ScheduleSpec, ...] = ()
    windows: tuple[WindowSpec, ...] = ()


class TriggerPlanLimits(QpStruct, frozen=True, kw_only=True):
    """Platform capacity and delay bounds enforced during trigger plan normalization."""

    max_schedules: PosI64 = 32
    max_windows: PosI64 = 4
    max_total_symbols: PosI64 = 2000
    min_delay_ms: PosI64 = 1000
    max_delay_ms: PosI64 = 600_000
    # Per group len(symbols) x len(periods): keeps one sealed WindowClose frame under the 4 MiB link limit.
    max_window_cells: PosI64 = 8000


class ScheduleEvent(QpStruct, frozen=True, kw_only=True):
    """Fixed-time schedule callback event paired with the callback's frozen data snapshot."""

    id: TriggerId
    trading_day: TradingDay
    scheduled_us: Int64
    dispatched_us: Int64
    visible_seq: NonNegI64
    visible_until_us: Int64


class Missing(QpStruct, frozen=True, kw_only=True):
    """Explicit absence conclusion for a symbol inside a sealed bar-close window."""

    symbol: Symbol
    reason: MissingReason


class PeriodSlice(QpStruct, frozen=True, kw_only=True):
    """Sealed cross-sectional bar slice for one period at a window boundary."""

    period: TriggerPeriod
    start_us: Int64
    end_us: Int64
    bars: tuple[Bar, ...]
    missing: tuple[Missing, ...]
    complete: bool
    seal_reason: SealReason


class BarCloseEvent(QpStruct, frozen=True, kw_only=True):
    """Merged multi-period bar-close callback event for one WindowSpec group."""

    id: TriggerId
    trading_day: TradingDay
    end_us: Int64
    released_us: Int64
    dispatched_us: Int64
    visible_seq: NonNegI64
    visible_until_us: Int64
    slices: tuple[PeriodSlice, ...]
    complete: bool
    skipped: NonNegI64 = 0


class WindowSubscribeAck(QpStruct, frozen=True, kw_only=True):
    """Authoritative handshake acknowledgement returned by WindowFeed.subscribe_windows."""

    subscription_id: ShortStr
    feed_instance: ShortStr
    base_feed_seq: NonNegI64
    symbols: tuple[Symbol, ...]
    periods: tuple[TriggerPeriod, ...]
    session_template_ver: ShortStr
    effective_from_us: Int64


class WindowClose(QpStruct, frozen=True, kw_only=True):
    """Sealed window batch emitted by qp-data for one (subscription, boundary) pair."""

    subscription_id: ShortStr
    feed_instance: ShortStr
    feed_seq: PosI64
    delivered_upto: NonNegI64
    group_id: TriggerId
    trading_day: TradingDay
    end_us: Int64
    released_us: Int64
    slices: tuple[PeriodSlice, ...]
    complete: bool


class FeedStatus(QpStruct, frozen=True, kw_only=True):
    """Internal market-data channel status carrying subscription and period/interval scope."""

    subscription_id: ShortStr
    feed_instance: ShortStr
    event: DataStatusEvent
    affected_periods: tuple[TriggerPeriod, ...] = ()
    affected_start_us: Int64 | None = None
    affected_end_us: Int64 | None = None


class ScheduleSummary(QpStruct, frozen=True, kw_only=True):
    id: TriggerId
    at: HHMMSS


class WindowSummary(QpStruct, frozen=True, kw_only=True):
    id: TriggerId
    periods: tuple[TriggerPeriod, ...]
    symbol_count: NonNegI64


class TriggerPlanSummary(QpStruct, frozen=True, kw_only=True):
    """Compact read-only trigger plan overview echoed on Hello and strategy_sessions."""

    schedules: tuple[ScheduleSummary, ...] = ()
    windows: tuple[WindowSummary, ...] = ()


class TriggerCounters(QpStruct, frozen=True, kw_only=True):
    """Observational trigger telemetry reported on HostHeartbeat and strategy_sessions."""

    dispatched: NonNegI64 = 0
    missed_start: NonNegI64 = 0
    missed_late: NonNegI64 = 0
    halted: NonNegI64 = 0
    skipped_windows: NonNegI64 = 0
    max_delay_ms: NonNegI64 = 0
    clock_suspect: bool = False
    last_callback: ShortStr | None = None
    last_callback_ms: NonNegI64 | None = None
