"""Fixed-time schedule slots with a monotonic consumed fence (doc/02 §5 定点触发).

Each `ScheduleSpec` fires at most once per trading day at the fixed UTC+8 exchange time. A slot whose time
already passed when the host opened the day is skipped (`MISSED_START`, never back-filled); a ready slot is
dispatched when no later than `max_delay_ms` after its time, otherwise recorded `MISSED_LATE`. Without a
trusted calendar the slots are `HALTED` (never guessed).
"""

from __future__ import annotations

from dataclasses import dataclass

from qp_contracts.model.trigger import ScheduleSpec, SlotStatus, TriggerCounters
from qp_contracts.ports.datafeed import SessionCalendar


@dataclass(slots=True)
class Slot:
    spec: ScheduleSpec
    trading_day: str
    scheduled_us: int
    status: SlotStatus = "PENDING"


@dataclass(slots=True)
class Counters:
    dispatched: int = 0
    missed_start: int = 0
    missed_late: int = 0
    halted: int = 0
    skipped_windows: int = 0
    max_delay_ms: int = 0
    last_callback: str | None = None
    last_callback_ms: int | None = None

    def snapshot(self) -> TriggerCounters:
        return TriggerCounters(
            dispatched=self.dispatched,
            missed_start=self.missed_start,
            missed_late=self.missed_late,
            halted=self.halted,
            skipped_windows=self.skipped_windows,
            max_delay_ms=self.max_delay_ms,
            last_callback=self.last_callback,
            last_callback_ms=self.last_callback_ms,
        )


class ScheduleBook:
    def __init__(self, specs: tuple[ScheduleSpec, ...], counters: Counters) -> None:
        self._specs = specs
        self._counters = counters
        self._slots: list[Slot] = []
        self._status: dict[str, SlotStatus] = {s.id: "PENDING" for s in specs}
        self.fence_us = 0
        self.day: str | None = None

    @property
    def slots(self) -> tuple[Slot, ...]:
        return tuple(self._slots)

    def status(self, schedule_id: str) -> SlotStatus:
        if schedule_id not in self._status:
            raise KeyError(schedule_id)
        return self._status[schedule_id]

    def _set(self, slot: Slot, status: SlotStatus) -> None:
        slot.status = status
        self._status[slot.spec.id] = status

    def open_day(self, day: str, *, now_us: int, calendar: SessionCalendar) -> None:
        self.day = day
        self._slots = []
        for spec in self._specs:
            slot = Slot(spec, day, calendar.at_us(day, spec.at))
            self._slots.append(slot)
            if slot.scheduled_us <= self.fence_us:
                self._set(slot, "CONSUMED")
            elif slot.scheduled_us < now_us:
                self._set(slot, "MISSED_START")
                self._counters.missed_start += 1
            else:
                self._set(slot, "PENDING")
        self._slots.sort(key=lambda s: (s.scheduled_us, s.spec.id))

    def halt_all(self) -> None:
        for spec in self._specs:
            if self._status[spec.id] == "PENDING":
                self._status[spec.id] = "HALTED"
                self._counters.halted += 1
        for slot in self._slots:
            slot.status = self._status[slot.spec.id]

    def next_pending_us(self) -> int | None:
        return next((s.scheduled_us for s in self._slots if s.status == "PENDING"), None)

    def due(self, now_us: int) -> list[Slot]:
        return [s for s in self._slots if s.status == "PENDING" and s.scheduled_us <= now_us]

    def claim(self, slot: Slot, now_us: int) -> bool:
        """Advance the fence past `slot`; True when it is still within `max_delay_ms` and must be dispatched."""
        self.fence_us = max(self.fence_us, slot.scheduled_us)
        delay_ms = max(0, (now_us - slot.scheduled_us) // 1000)
        if delay_ms > slot.spec.max_delay_ms:
            self._set(slot, "MISSED_LATE")
            self._counters.missed_late += 1
            return False
        self._counters.max_delay_ms = max(self._counters.max_delay_ms, delay_ms)
        return True

    def finish(self, slot: Slot, *, ok: bool) -> None:
        self._set(slot, "DONE" if ok else "INTERRUPTED")
        if ok:
            self._counters.dispatched += 1

    def interrupt(self, slot: Slot) -> None:
        self.fence_us = max(self.fence_us, slot.scheduled_us)
        self._set(slot, "INTERRUPTED")
