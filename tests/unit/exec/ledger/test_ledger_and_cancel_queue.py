"""Unit tests for sub-ledger accounting, OVER_ALLOC, FEE_OVERFLOW, and P0-P3/C1-C3 cancel queue."""

from __future__ import annotations

from pathlib import Path

from qp_contracts.enums import Readiness, Side
from qp_contracts.model.common import ExecDomain as ContractDomain
from qp_contracts.model.common import SessionToken
from qp_contracts.money import E4
from qp_exec.journal import ExecDomain, Journal, JournalIdentity, barriers, initialize_database, orders, pauses
from qp_exec.ledger import (
    CancelFenceContext,
    CancelScheduler,
    CancelTask,
    FillInput,
    apply_fill,
    check_c3_lookup_allowed,
    check_cancel_fence,
    get_book_cash,
    get_book_position,
    init_book_cash,
    rollover_trading_day,
)


def _open(tmp_path: Path) -> tuple[Path, JournalIdentity, Journal]:
    db = tmp_path / "exec.db"
    ident = JournalIdentity(ExecDomain("qmt", "gw1", "qpx-g1"))
    initialize_database(db, ident, "20260401")
    j = Journal.open(db, ident, clock=lambda: 1000)
    with j.transaction() as uow:
        orders.register_actor(uow, "a1")
        init_book_cash(uow, "a1", "s1", "main", 20_000 * E4)
    return db, ident, j


def test_subledger_fills_over_alloc_durable_and_fee_overflow_tiers(tmp_path: Path) -> None:
    db, ident, j = _open(tmp_path)
    with j.transaction() as uow:
        orders.create_parent(
            uow,
            orders.ParentOrderSpec(
                "p1", "a1", "s1", "main", "20260401", "600519.SH", "BUY", "def", "m", "def", 9999, total_qty=100
            ),
        )
        sl = orders.prepare_slice(
            uow,
            orders.SliceIntent(
                "p1",
                1,
                "a1",
                "s1",
                "main",
                1,
                1,
                "20260401",
                "600519.SH",
                "BUY",
                "E1",
                "BUY",
                100,
                "1:s1",
                "cg:1",
                9999,
                price_e4=100 * E4,
                dispatch_state="DISPATCHING",
                reservation=orders.ReservationSpec(reserved_cash_e4=10_000 * E4, reserved_fee_e4=5 * E4),
            ),
        )
        t1 = orders.TradeSpec(
            "a1", "20260401", "SH", "T1", "O1", "600519.SH", 100 * E4, 100, 10_000 * E4, cid=sl.cid, side="BUY"
        )
        # Observed commission 12 yuan > reserved_fee_e4 5 yuan -> Tier A FEE_OVERFLOW!
        out1 = apply_fill(uow, FillInput(t1, "s1", "main", Side.BUY, fee_est_e4=5 * E4, commission_obs_e4=12 * E4))
        assert out1.applied and out1.fee_overflow_tier == "A"
        # Duplicate natural key -> idempotent no-op
        assert apply_fill(uow, FillInput(t1, "s1", "main", Side.BUY)).duplicate

        # Excess fill T2 (qty=10 -> settled 110 > order qty 100) -> OVER_ALLOC durable barrier + refused!
        t2 = orders.TradeSpec(
            "a1", "20260401", "SH", "T2", "O1", "600519.SH", 100 * E4, 10, 1_000 * E4, cid=sl.cid, side="BUY"
        )
        out2 = apply_fill(uow, FillInput(t2, "s1", "main", Side.BUY))
        assert not out2.applied and out2.over_alloc

    pos = get_book_position(j.conn, "a1", "s1", "main", "600519.SH")
    assert pos is not None and pos.total_qty == 100 and pos.yesterday_sellable_qty == 0 and pos.today_bought_qty == 100
    cash = get_book_cash(j.conn, "a1", "s1", "main")
    assert cash is not None and cash.settled_cash_e4 == (20_000 - 10_012) * E4 and cash.commission_obs_e4 == 12 * E4

    # Day rollover converts today bought into yesterday sellable
    with j.transaction() as uow:
        rollover_trading_day(uow, "a1")
    pos2 = get_book_position(j.conn, "a1", "s1", "main", "600519.SH")
    assert pos2 is not None and pos2.yesterday_sellable_qty == 100 and pos2.today_bought_qty == 0

    # Tier B FEE_OVERFLOW (settled cash < 0) creates persistent BOOK pause
    with j.transaction() as uow:
        t3 = orders.TradeSpec("a1", "20260401", "SH", "T3", "O3", "000001.SZ", 100 * E4, 200, 20_000 * E4, side="BUY")
        out3 = apply_fill(uow, FillInput(t3, "s1", "main", Side.BUY, fee_est_e4=10 * E4))
        assert out3.applied and out3.fee_overflow_tier == "B"
    assert pauses.active_hits(j.conn, strategy_id="s1", book_id="main")
    j.close()

    # Reopen DB to verify OVER_ALLOC MANUAL_HOLD barrier survived close & reopen!
    j2 = Journal.open(db, ident, clock=lambda: 2000)
    try:
        assert any(
            b.state == "MANUAL_HOLD" and b.reason == "external_diff" for b in barriers.open_barriers(j2.conn, "a1")
        )
        assert j2.conn.execute("SELECT COUNT(*) FROM external_anomaly_audit WHERE kind='OVER_ALLOC'").fetchone() == (1,)
    finally:
        j2.close()


def test_cancel_scheduler_wdrr_low_rate_yield_stable_key_and_fences() -> None:
    # 1) Normal rate: 300/min -> local_rate = 4.25/s -> burst=8, reserve_floor=2
    sched = CancelScheduler(300, now_us=0)
    assert sched.burst == 8 and sched.reserve_floor == 2
    for i in range(5):
        sched.enqueue(
            CancelTask(i + 1, "a1", "s1", "main", f"20260401:1:{i + 1:06d}", f"c:20260401:1:{i + 1:06d}", 1, 0)
        )
    for i in range(2):
        sched.enqueue(
            CancelTask(10 + i, "a1", "s1", "main", f"20260401:1:{10 + i:06d}", f"c:20260401:1:{10 + i:06d}", 1, 1)
        )
    # 3:1 WDRR: P0, P0, P0, P1, P0, P0, P1
    order = [sched.pop_next(now_us=0).priority for _ in range(7)]  # type: ignore[union-attr]
    assert order == [0, 0, 0, 1, 0, 0, 1]
    # Tokens now at 1 (<= reserve_floor=2): P2/P3 must NOT dequeue, but P0/P1 CAN!
    sched.enqueue(CancelTask(20, "a1", "s1", "main", "20260401:1:000020", "c:20260401:1:000020", 1, 2))
    assert sched.pop_next(now_us=0) is None
    sched.enqueue(CancelTask(21, "a1", "s1", "main", "20260401:1:000021", "c:20260401:1:000021", 1, 1))
    got_p1 = sched.pop_next(now_us=0)
    assert got_p1 is not None and got_p1.priority == 1

    # 2) Ultra-low-rate account (30/min -> burst=1, reserve_floor=0, p3_yield_ms > 0): no deadlock & P3 yields!
    low = CancelScheduler(30, now_us=0)
    assert low.burst == 1 and low.reserve_floor == 0 and low.p3_yield_ms > 0
    t_p3a = CancelTask(1, "a1", "s1", "main", "20260401:1:000001", "c:20260401:1:000001", 1, 3)
    t_p3b = CancelTask(2, "a1", "s1", "main", "20260401:1:000002", "c:20260401:1:000002", 1, 3)
    low.enqueue(t_p3a)
    low.enqueue(t_p3b)
    pop1 = low.pop_next(now_us=0, book_p23_cap=1)
    assert pop1 is t_p3a and pop1.book_quota_charged
    # Requeue on E_RISK_CANCEL_RATE: keeps exact cancel_key & does NOT double-charge book_p23_cap=1!
    low.requeue_rate_limited(pop1, retry_after_us=5_000_000)
    assert pop1.cancel_key == "c:20260401:1:000001" and pop1.attempt_no == 1
    assert low.pop_next(now_us=5_000_000, book_p23_cap=1) is pop1

    # 3) C1, C2, C3 fences
    dom = ContractDomain(broker_id="qmt", gateway_id="gw1", identity="qpx-g1")
    auth_only = SessionToken(domain=dom, session_gen="1:s1", conn_instance="c1", authenticated_only=True)
    live = SessionToken(domain=dom, session_gen="1:s1", conn_instance="c1", authenticated_only=False)
    assert check_cancel_fence(1, CancelFenceContext(auth_only, Readiness.OFFLINE, False, False)) is None
    assert check_cancel_fence(2, CancelFenceContext(auth_only, Readiness.READY, True, False)) == "c2_not_live"
    assert check_cancel_fence(3, CancelFenceContext(live, Readiness.READY, False, False)) == "c2_p3_gate_closed"
    assert check_cancel_fence(2, CancelFenceContext(live, Readiness.READY, False, False)) is None
    assert check_c3_lookup_allowed(CancelFenceContext(auth_only, Readiness.OFFLINE, False, True, "BROKER")) is True
    assert check_c3_lookup_allowed(CancelFenceContext(live, Readiness.READY, True, False, "BROKER")) is False
    assert check_c3_lookup_allowed(CancelFenceContext(live, Readiness.READY, True, True, "GATEWAY")) is False


def test_has_pending_covers_queued_and_rate_limited_p1_tasks() -> None:
    sched = CancelScheduler(120, now_us=0)
    task = CancelTask(7, "a1", "s1", "main", "20260401:1:000007", "c:20260401:1:000007", 1, 1)
    assert not sched.has_pending(7, 1)
    sched.enqueue(task)
    assert sched.has_pending(7, 1) and not sched.has_pending(7, 0) and not sched.has_pending(8, 1)
    popped = sched.pop_next(now_us=0)
    assert popped is task and not sched.has_pending(7, 1)
    sched.requeue_rate_limited(task, retry_after_us=5_000_000)  # backoff: not poppable yet, still pending
    assert sched.pop_next(now_us=1_000_000) is None and sched.has_pending(7, 1)
    assert sched.pop_next(now_us=5_000_000) is task and not sched.has_pending(7, 1)
