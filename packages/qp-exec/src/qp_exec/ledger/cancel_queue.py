"""P0-P3 cancel scheduler with exact rational token bucket, 3:1 WDRR, and C1-C3 fences (doc/03 §7)."""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from fractions import Fraction
from typing import Literal

from qp_contracts.enums import Readiness
from qp_contracts.model.common import SessionToken

CancelPriority = Literal[0, 1, 2, 3]


@dataclass(slots=True)
class CancelTask:
    local_order_id: int
    account_id: str
    strategy_id: str
    book_id: str
    cid: str
    cancel_key: str
    attempt_no: int
    priority: CancelPriority
    gateway_order_uid: str | None = None
    retry_after_us: int = 0
    book_quota_charged: bool = False


@dataclass(frozen=True, slots=True)
class CancelFenceContext:
    session: SessionToken | None
    readiness: Readiness
    gate_open: bool
    is_closed: bool
    state_source: str | None = None


def check_cancel_fence(priority: CancelPriority, ctx: CancelFenceContext) -> str | None:
    """Validate C1 (P0/P1) or C2 (P2/P3) cancel fence; returns None if allowed, else reject reason."""
    if ctx.is_closed:
        return "already_closed"
    if priority in (0, 1):
        # C1: authenticated session suffices (require_live=False); ignores READY & new-order gate!
        return "c1_no_session" if ctx.session is None else None
    # C2: must be LIVE + READY; P3 additionally requires new-order gate OPEN
    if ctx.session is None or ctx.session.authenticated_only:
        return "c2_not_live"
    if ctx.readiness is not Readiness.READY:
        return "c2_not_ready"
    return "c2_p3_gate_closed" if (priority == 3 and not ctx.gate_open) else None


def check_c3_lookup_allowed(ctx: CancelFenceContext) -> bool:
    """C3 read-only cancel_uid rebind: ONLY allowed for BROKER-evidenced closed orders (doc/02 §6.2)."""
    return ctx.session is not None and ctx.is_closed and ctx.state_source == "BROKER"


class CancelScheduler:
    """Per-account P0-P3 cancel queue using exact rational `0.85 * cancels_per_min / 60` tokens."""

    def __init__(self, cancels_per_min: int, *, now_us: int = 0) -> None:
        if cancels_per_min < 1:
            raise ValueError(f"cancels_per_min must be >= 1, got {cancels_per_min}")
        self._rate = Fraction(85 * cancels_per_min, 100 * 60)  # cancels per second (exact!)
        self._burst: int = max(1, int(self._rate * 2))
        if self._burst >= 2:
            self._reserve_floor: int = min(self._burst - 1, max(1, math.ceil(Fraction(self._burst, 4))))
            self._p3_yield_us: int = 0
        else:
            self._reserve_floor = 0
            self._p3_yield_us = math.ceil(Fraction(1000, self._rate)) * 1000

        self._tokens: Fraction = Fraction(self._burst, 1)
        self._last_refill_us: int = now_us
        self._p3_yield_until_us: int = 0
        self._p0_streak: int = 0

        self._p0: deque[CancelTask] = deque()
        self._p1: deque[CancelTask] = deque()
        self._p2: deque[CancelTask] = deque()
        self._p3_by_book: dict[tuple[str, str], deque[CancelTask]] = {}
        self._p3_order: deque[tuple[str, str]] = deque()
        self._book_p23_timestamps: dict[tuple[str, str], deque[int]] = {}

    @property
    def burst(self) -> int:
        return self._burst

    @property
    def reserve_floor(self) -> int:
        return self._reserve_floor

    @property
    def p3_yield_ms(self) -> int:
        return self._p3_yield_us // 1000

    @property
    def pending_count(self) -> int:
        p3_cnt = sum(len(q) for q in self._p3_by_book.values())
        return len(self._p0) + len(self._p1) + len(self._p2) + p3_cnt

    def _refill(self, now_us: int) -> None:
        if now_us <= self._last_refill_us:
            return
        elapsed_us = now_us - self._last_refill_us
        self._last_refill_us = now_us
        added = self._rate * Fraction(elapsed_us, 1_000_000)
        self._tokens = min(Fraction(self._burst, 1), self._tokens + added)

    def enqueue(self, task: CancelTask) -> None:
        if task.priority == 0:
            self._p0.append(task)
        elif task.priority == 1:
            self._p1.append(task)
        elif task.priority == 2:
            self._p2.append(task)
        else:
            key = (task.strategy_id, task.book_id)
            if key not in self._p3_by_book:
                self._p3_by_book[key] = deque()
                self._p3_order.append(key)
            self._p3_by_book[key].append(task)

    def has_pending(self, local_order_id: int, priority: int = 1) -> bool:
        """True while a task for `local_order_id` waits in the `priority` queue (rate-limit backoff included)."""
        if priority == 0:
            queues: list[deque[CancelTask]] = [self._p0]
        elif priority == 1:
            queues = [self._p1]
        elif priority == 2:
            queues = [self._p2]
        else:
            queues = list(self._p3_by_book.values())
        return any(t.local_order_id == local_order_id for q in queues for t in q)

    def requeue_rate_limited(self, task: CancelTask, *, retry_after_us: int) -> None:
        """E_RISK_CANCEL_RATE: keep EXACT same cancel_key & attempt_no; never double-charge book quota."""
        task.retry_after_us = retry_after_us
        self.enqueue(task)

    def _pop_ready(self, q: deque[CancelTask], now_us: int) -> CancelTask | None:
        for _ in range(len(q)):
            item = q.popleft()
            if item.retry_after_us <= now_us:
                return item
            q.append(item)
        return None

    def _has_ready(self, q: deque[CancelTask], now_us: int) -> bool:
        return any(item.retry_after_us <= now_us for item in q)

    def _book_quota_ok(self, key: tuple[str, str], now_us: int, cap: int | None) -> bool:
        if cap is None:
            return True
        hist = self._book_p23_timestamps.setdefault(key, deque())
        cutoff = now_us - 60_000_000
        while hist and hist[0] <= cutoff:
            hist.popleft()
        return len(hist) < cap

    def _charge_book_quota(self, task: CancelTask, now_us: int) -> None:
        if task.book_quota_charged:
            return
        task.book_quota_charged = True
        self._book_p23_timestamps.setdefault((task.strategy_id, task.book_id), deque()).append(now_us)

    def _pop_p0_or_p1(self, now_us: int) -> CancelTask | None:
        """3:1 WDRR between P0 and P1: at most 3 consecutive P0s when P1 is waiting."""
        p0_ready = self._has_ready(self._p0, now_us)
        p1_ready = self._has_ready(self._p1, now_us)
        if not p0_ready and not p1_ready:
            return None
        if p0_ready and (not p1_ready or self._p0_streak < 3):
            self._p0_streak += 1
            return self._pop_ready(self._p0, now_us)
        self._p0_streak = 0
        return self._pop_ready(self._p1, now_us)

    def _pop_eligible_p23(self, q: deque[CancelTask], now_us: int, book_cap: int | None) -> CancelTask | None:
        """Pop first ready item in `q` whose book quota is already charged or within `book_cap`."""
        for _ in range(len(q)):
            item = q.popleft()
            key = (item.strategy_id, item.book_id)
            if item.retry_after_us <= now_us and (
                item.book_quota_charged or self._book_quota_ok(key, now_us, book_cap)
            ):
                return item
            q.append(item)
        return None

    def _pop_p3_drr(self, now_us: int, book_cap: int | None) -> CancelTask | None:
        for _ in range(len(self._p3_order)):
            key = self._p3_order.popleft()
            q = self._p3_by_book[key]
            if not q:
                del self._p3_by_book[key]
                continue
            self._p3_order.append(key)
            item = self._pop_eligible_p23(q, now_us, book_cap)
            if item is not None:
                return item
        return None

    def pop_next(
        self,
        *,
        now_us: int,
        allow_p2: bool = True,
        allow_p3: bool = True,
        book_p23_cap: int | None = None,
    ) -> CancelTask | None:
        """Pop the next eligible cancel task obeying token bucket, 3:1 WDRR, reserve_floor, and P3 yield."""
        self._refill(now_us)
        if self._tokens < 1:
            return None

        # P0 / P1 (exempt from reserve_floor & book P2/P3 cap)
        urgent = self._pop_p0_or_p1(now_us)
        if urgent is not None:
            self._tokens -= 1
            return urgent

        # P2 / P3 only when P0/P1 empty and tokens >= reserve_floor + 1
        if self._p0 or self._p1 or self._tokens < self._reserve_floor + 1:
            return None

        if allow_p2 and self._p2:
            item = self._pop_eligible_p23(self._p2, now_us, book_p23_cap)
            if item is not None:
                self._charge_book_quota(item, now_us)
                self._tokens -= 1
                return item

        if allow_p3 and now_us >= self._p3_yield_until_us:
            p3 = self._pop_p3_drr(now_us, book_p23_cap)
            if p3 is not None:
                self._charge_book_quota(p3, now_us)
                self._tokens -= 1
                if self._p3_yield_us > 0:
                    self._p3_yield_until_us = now_us + self._p3_yield_us
                return p3
        return None
