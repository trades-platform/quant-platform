"""Read-only SessionCalendar implementation backed by TradingCalendar + Clock (doc/02 §6.3)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from qp_contracts.ids import TradingDay
from qp_contracts.model.market import TradingCalendar
from qp_contracts.model.trigger import TriggerPeriod
from qp_contracts.ports.datafeed import Clock
from qp_contracts.rules import CN_A_UTC_OFFSET_SEC, at_us, bar_windows, cn_a_sessions

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def exchange_trading_day(ts_us: int) -> TradingDay:
    """Convert UTC microsecond timestamp to fixed UTC+8 CN_A calendar date YYYYMMDD."""
    local = _EPOCH + timedelta(microseconds=ts_us + CN_A_UTC_OFFSET_SEC * 1_000_000)
    return local.strftime("%Y%m%d")


class FeedSessionCalendar:
    """Implements qp_contracts.ports.datafeed.SessionCalendar over a trusted TradingCalendar."""

    def __init__(self, calendar: TradingCalendar, clock: Clock) -> None:
        self._calendar = calendar
        self._clock = clock

    def trading_day(self) -> TradingDay | None:
        day = exchange_trading_day(self._clock.now_us())
        return day if self._calendar.is_trading_day(day) else None

    def is_trading_day(self, day: TradingDay) -> bool:
        return self._calendar.is_trading_day(day)

    def next_trading_day(self, day: TradingDay) -> TradingDay | None:
        return self._calendar.next_day(day)

    def prev_trading_day(self, day: TradingDay) -> TradingDay | None:
        return self._calendar.prev_day(day)

    def at_us(self, day: TradingDay, hms: str) -> int:
        return at_us(day, hms)

    def sessions(self, day: TradingDay) -> tuple[tuple[int, int], ...]:
        return cn_a_sessions(day) if self._calendar.is_trading_day(day) else ()

    def windows(self, day: TradingDay, period: TriggerPeriod) -> tuple[tuple[int, int], ...]:
        return bar_windows(day, period) if self._calendar.is_trading_day(day) else ()
