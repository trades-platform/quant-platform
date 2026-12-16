"""Deterministic microsecond `SimClock` with the same-timestamp five-step event order (doc/05 §4.2).

At one timestamp events always run in phase order: (1) publish visible market data and sealed windows,
(2) match resting orders and report fills, (3) wake timers and execution algos (they only enqueue work),
(4) serial strategy callbacks, (5) qp-exec place/cancel enqueue. Within a phase, events are ordered by an
explicit rank, then by the `(account_id, strategy_id, book_id, symbol, cid)` tie-break, then by insertion.
"""

from __future__ import annotations

import heapq
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import IntEnum
from typing import NamedTuple

from qp_contracts.rules import cn_a_sessions

Action = Callable[[], Awaitable[None]]
Pump = Callable[[], Awaitable[None]]


class Phase(IntEnum):
    MARKET = 1
    MATCH = 2
    TIMER = 3
    STRATEGY = 4
    EXEC_ENQUEUE = 5


class TieBreak(NamedTuple):
    account_id: str = ""
    strategy_id: str = ""
    book_id: str = ""
    symbol: str = ""
    cid: str = ""


class CallbackKind(IntEnum):
    """Fixed same-instant strategy callback order (doc/05 §4.2 step 4)."""

    DATA_STATUS = 0
    TARGET_STATUS = 1
    SCHEDULE = 2
    BAR_CLOSE = 3


Rank = tuple[int, int, str]


def strategy_callback_rank(kind: CallbackKind, *, trigger_id: str = "", min_period_minutes: int = 0) -> Rank:
    """Rank for phase-4 callbacks: status first, then schedules by id, then bar closes by (min period, id)."""
    if kind is CallbackKind.SCHEDULE:
        return (int(kind), 0, trigger_id)
    if kind is CallbackKind.BAR_CLOSE:
        return (int(kind), min_period_minutes, trigger_id)
    return (int(kind), 0, "")


class TraceEntry(NamedTuple):
    ts_us: int
    phase: Phase
    label: str


@dataclass(order=True, frozen=True)
class _Key:
    ts_us: int
    phase: int
    rank: Rank
    tie: TieBreak
    seq: int


@dataclass(order=True)
class _Event:
    key: _Key
    label: str = field(compare=False)
    action: Action = field(compare=False)


class SimClock:
    """Virtual exchange clock: `now_us()` only moves when the event loop advances; no real sleeping."""

    def __init__(self, start_us: int) -> None:
        self._now = start_us
        self._heap: list[_Event] = []
        self._seq = 0
        self._running: _Key | None = None
        self._pumps: list[Pump] = []
        self.trace: list[TraceEntry] = []

    def now_us(self) -> int:
        return self._now

    @property
    def pending(self) -> int:
        return len(self._heap)

    def add_pump(self, pump: Pump) -> None:
        """Register an async delivery pump (e.g. a port's fact drain) awaited after every event."""
        self._pumps.append(pump)

    def schedule(
        self,
        ts_us: int,
        phase: Phase,
        action: Action,
        *,
        label: str,
        tie: TieBreak = TieBreak(),  # noqa: B008 -- immutable NamedTuple default
        rank: Rank = (0, 0, ""),
    ) -> None:
        """Schedule `action` at `(ts_us, phase)`; scheduling into the past or an earlier same-instant phase fails."""
        if ts_us < self._now:
            raise ValueError(f"cannot schedule {label!r} in the past ({ts_us} < {self._now})")
        running = self._running
        if running is not None and ts_us == running.ts_us and int(phase) < running.phase:
            raise ValueError(f"cannot schedule {label!r} into earlier phase {phase.name} of the current instant")
        self._seq += 1
        heapq.heappush(self._heap, _Event(_Key(ts_us, int(phase), rank, tie, self._seq), label, action))

    def can_schedule(self, ts_us: int, phase: Phase) -> bool:
        running = self._running
        if ts_us < self._now:
            return False
        return running is None or ts_us != running.ts_us or int(phase) >= running.phase

    def peek_ts(self) -> int | None:
        return self._heap[0].key.ts_us if self._heap else None

    async def run_until(self, ts_us: int) -> int:
        """Run every event with timestamp <= `ts_us` in order, park the clock at `ts_us`, and pump deliveries."""
        if ts_us < self._now:
            raise ValueError(f"cannot rewind clock to {ts_us} (< {self._now})")
        count = 0
        while self._heap and self._heap[0].key.ts_us <= ts_us:
            ev = heapq.heappop(self._heap)
            self._now = ev.key.ts_us
            self._running = ev.key
            self.trace.append(TraceEntry(ev.key.ts_us, Phase(ev.key.phase), ev.label))
            try:
                await ev.action()
                for pump in self._pumps:
                    await pump()
            finally:
                self._running = None
            count += 1
        self._now = ts_us
        for pump in self._pumps:
            await pump()
        return count

    async def run_all(self) -> int:
        count = 0
        while self._heap:
            count += await self.run_until(self._heap[0].key.ts_us)
        return count

    async def run_to_tail(self, day: str, *, allowed_lateness_us: int) -> int:
        """Advance through the trading day until the last session's tail window (15:00) has been sealed."""
        if allowed_lateness_us <= 0:
            raise ValueError("allowed_lateness_us must be > 0")
        tail_end = cn_a_sessions(day)[-1][1]
        return await self.run_until(tail_end + allowed_lateness_us)
