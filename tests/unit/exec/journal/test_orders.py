"""Targets, cid allocation, write-ahead slices, interlock, UNKNOWN immediate freeze, projection and fills."""

from __future__ import annotations

import dataclasses

import pytest

from qp_exec.journal import barriers, orders
from qp_exec.journal.errors import (
    ConflictError,
    InterlockConflictError,
    InvalidTransitionError,
    JournalFaultError,
    ProjectionConflictError,
    StaleVersionError,
)
from qp_exec.journal.journal import Journal

ACC = "ACC-A"


@pytest.fixture
def acct(journal: Journal, kit) -> Journal:
    kit.account(journal, ACC)
    kit.account(journal, "ACC-B")
    return journal


def _count(j: Journal, table: str) -> int:
    return int(j.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])  # noqa: S608


def test_actor_numbers_are_fixed_and_cids_monotonic_across_days(acct: Journal) -> None:
    with acct.transaction() as uow:
        assert orders.register_actor(uow, ACC) == 1
        assert orders.register_actor(uow, "ACC-B") == 2
        c1 = orders.allocate_cid(uow, ACC, "20261216")
        c2 = orders.allocate_cid(uow, ACC, "20261217")
        b1 = orders.allocate_cid(uow, "ACC-B", "20261217")
    assert (c1, c2, b1) == ("20261216:1:000001", "20261217:1:000002", "20261217:2:000001")


def test_prepare_slice_writes_ahead_everything(acct: Journal, kit) -> None:
    sl = kit.order(acct, state="PREPARED")
    row = orders.get_outbound(acct.conn, sl.local_order_id)
    assert row is not None and (row.dispatch_state, row.is_closed, row.cid) == ("PREPARED", 0, sl.cid)
    assert acct.conn.execute("SELECT state FROM reservations").fetchall() == [("HELD",)]
    lock = acct.conn.execute("SELECT entity_id, symbol, side, account_id FROM symbol_direction_locks").fetchall()
    assert lock == [("ENT-1", "600000.SH", "BUY", ACC)]
    with acct.transaction() as uow:
        orders.mark_dispatching(uow, sl.local_order_id)
        orders.apply_order_fact(uow, orders.OrderProjection(sl.local_order_id, "u1", 1, "ACCEPTED", "GATEWAY", False))
    row = orders.get_outbound(acct.conn, sl.local_order_id)
    assert row is not None and row.dispatch_state == "ACKED"


def test_cross_account_opposite_direction_is_interlocked(acct: Journal, kit) -> None:
    kit.order(acct, ACC, side="BUY")
    before = (_count(acct, "outbound_orders"), _count(acct, "reservations"), _count(acct, "cid_counters"))
    with pytest.raises(InterlockConflictError):
        kit.order(acct, "ACC-B", side="SELL")
    assert (_count(acct, "outbound_orders"), _count(acct, "reservations"), _count(acct, "cid_counters")) == before
    kit.order(acct, "ACC-B", side="BUY")
    kit.order(acct, "ACC-B", side="SELL", entity="ENT-2")
    kit.order(acct, "ACC-B", side="SELL", symbol="000001.SZ")


def test_unknown_freezes_gate_in_same_commit_and_keeps_resources(acct: Journal, kit, recorder) -> None:
    sl = kit.order(acct, state="DISPATCHING")
    recorder.frozen.clear()
    assert orders.account_gate(acct.conn, ACC).open
    seen_inside: list[bool] = []
    with acct.transaction() as uow:
        bid = orders.mark_unknown(uow, sl.local_order_id)
        seen_inside.append(bool(recorder.frozen))
    assert seen_inside == [False]  # published only after COMMIT
    assert recorder.frozen == [(ACC, "unknown_order")]
    b = barriers.get(acct.conn, bid)
    assert b is not None and (b.scope_level, b.reason, b.state) == ("ACCOUNT", "unknown_order", "MANUAL_HOLD")
    gate = orders.account_gate(acct.conn, ACC)
    assert not gate.open and "unknown_order" in gate.reasons
    row = orders.get_outbound(acct.conn, sl.local_order_id)
    assert row is not None and row.dispatch_state == "UNKNOWN"
    assert acct.conn.execute("SELECT unknown_since_us IS NOT NULL FROM outbound_orders").fetchone() == (1,)
    assert acct.conn.execute("SELECT state FROM reservations").fetchall() == [("HELD",)]
    assert _count(acct, "symbol_direction_locks") == 1
    with acct.transaction() as uow, pytest.raises(InvalidTransitionError):
        orders.abort_before_send(uow, sl.local_order_id)
    assert orders.account_gate(acct.conn, "ACC-B").open


def test_unknown_rolled_back_with_its_transaction(acct: Journal, kit, recorder) -> None:
    sl = kit.order(acct, state="DISPATCHING")
    recorder.frozen.clear()
    with pytest.raises(RuntimeError), acct.transaction() as uow:
        orders.mark_unknown(uow, sl.local_order_id)
        raise RuntimeError("crash before commit")
    row = orders.get_outbound(acct.conn, sl.local_order_id)
    assert row is not None and row.dispatch_state == "DISPATCHING"
    assert barriers.open_barriers(acct.conn, ACC) == []
    assert recorder.frozen == []


def test_projection_is_version_monotonic_and_only_broker_closes(acct: Journal, kit, recorder) -> None:
    sl = kit.order(acct, state="DISPATCHING")
    oid = sl.local_order_id
    P = orders.OrderProjection
    with acct.transaction() as uow:
        assert orders.apply_order_fact(uow, P(oid, "u1", 2, "PARTIAL", "GATEWAY", False, 50, 5_000_000)) == "APPLIED"
        assert orders.apply_order_fact(uow, P(oid, "u1", 1, "NEW", "GATEWAY", False)) == "STALE"
        assert orders.apply_order_fact(uow, P(oid, "u1", 2, "PARTIAL", "GATEWAY", False, 50, 5_000_000)) == "DUPLICATE"
        assert orders.apply_order_fact(uow, P(oid, "u1", 3, "CANCELLED", "GATEWAY", True, 50, 5_000_000)) == "APPLIED"
    row = orders.get_outbound(acct.conn, oid)
    assert row is not None and (row.is_closed, row.dispatch_state) == (0, "ACKED")
    assert _count(acct, "symbol_direction_locks") == 1
    with pytest.raises(ProjectionConflictError), acct.transaction() as uow:
        orders.apply_order_fact(uow, P(oid, "u1", 3, "FILLED", "GATEWAY", True, 100, 10_000_000))
    assert (ACC, "projection_conflict") in recorder.frozen
    with acct.transaction() as uow:
        orders.apply_order_fact(uow, P(oid, "u1", 4, "CANCELLED", "BROKER", True, 50, 5_000_000))
    row = orders.get_outbound(acct.conn, oid)
    assert row is not None and (row.is_closed, row.dispatch_state) == (1, "TERMINAL")
    assert _count(acct, "symbol_direction_locks") == 0


def test_trades_dedupe_on_natural_key_and_settle_order(acct: Journal, kit) -> None:
    sl = kit.order(acct)
    t = orders.TradeSpec(ACC, "20261216", "SH", "T-1", "O-1", "600000.SH", 100_000, 30, 3_000_000, cid=sl.cid)
    with acct.transaction() as uow:
        assert orders.apply_trade(uow, t) is not None
        assert orders.apply_trade(uow, t) is None
        assert orders.apply_trade(uow, dataclasses.replace(t, broker_trade_id="T-2")) is not None
    row = acct.conn.execute("SELECT settled_trade_qty, settled_trade_amount_e4 FROM outbound_orders").fetchone()
    assert row == (60, 6_000_000)


def test_abort_before_send_releases_reservation_and_lock(acct: Journal, kit) -> None:
    sl = kit.order(acct, state="PREPARED")
    with acct.transaction() as uow:
        orders.abort_before_send(uow, sl.local_order_id)
    assert acct.conn.execute("SELECT state FROM reservations").fetchall() == [("RELEASED",)]
    assert _count(acct, "symbol_direction_locks") == 0
    kit.order(acct, "ACC-B", side="SELL")  # interlock released


def test_failed_slice_write_is_fault_and_consumes_no_cid(acct: Journal, kit, recorder) -> None:
    kit.order(acct)
    with pytest.raises(JournalFaultError), acct.transaction() as uow:
        orders.create_parent(uow, orders.ParentOrderSpec("par-x", ACC, "s1", "b1", "d", "X", "BUY", "p", "m", "X", 9))
        orders.prepare_slice(
            uow,
            orders.SliceIntent(
                "par-x",
                1,
                ACC,
                "s1",
                "b1",
                1,
                1,
                "20261216",
                "X",
                "BUY",
                "ENT-1",
                "BUY",
                1,
                "1:s",
                "1:1",
                9,
                allocation=orders.SliceAllocation(1, 10),
            ),
        )
    assert recorder.faults and acct.faulted
    assert acct.conn.execute("SELECT last_seq FROM cid_counters WHERE account_id = ?", (ACC,)).fetchone() == (1,)


def test_targets_supersede_and_require_active_generation(acct: Journal, kit) -> None:
    kit.strategy(acct, "s1", {ACC: 100})

    def tgt(target_id: int, generation: int = 1) -> orders.TargetSpec:
        return orders.TargetSpec("s1", "b1", generation, target_id, "FULL", "X", 1, 5000, 9_999, "{}", {"w": target_id})

    with acct.transaction() as uow:
        orders.accept_target(uow, tgt(1))
        orders.accept_target(uow, tgt(2))
        with pytest.raises(StaleVersionError):
            orders.accept_target(uow, tgt(2))
        with pytest.raises(ConflictError):
            orders.accept_target(uow, tgt(3, generation=2))
    rows = acct.conn.execute("SELECT target_id, state FROM strategy_targets ORDER BY target_id").fetchall()
    assert rows == [(1, "SUPERSEDED"), (2, "ACCEPTED")]
    assert acct.conn.execute("SELECT last_target_id, active_target_id FROM book_versions").fetchone() == (2, 2)


def test_revival_after_broker_terminal_freezes_and_keeps_order_closed(acct: Journal, kit, recorder) -> None:
    sl = kit.order(acct, state="DISPATCHING")
    proj = orders.OrderProjection
    with acct.transaction() as uow:
        orders.apply_order_fact(uow, proj(sl.local_order_id, "u1", 2, "CANCELLED", "BROKER", True))
    with pytest.raises(ProjectionConflictError, match="revived"), acct.transaction() as uow:
        orders.apply_order_fact(uow, proj(sl.local_order_id, "u1", 3, "WORKING", "GATEWAY", False))
    assert (ACC, "order_revived") in recorder.frozen
    row = orders.get_outbound(acct.conn, sl.local_order_id)
    assert row is not None and (row.is_closed, row.gateway_version) == (1, 2)


@pytest.mark.parametrize("aborted", [True, False])
def test_order_fact_on_never_sent_order_fails_closed(acct: Journal, kit, recorder, aborted: bool) -> None:
    sl = kit.order(acct, state="PREPARED")
    if aborted:
        with acct.transaction() as uow:
            orders.abort_before_send(uow, sl.local_order_id)
    before = orders.get_outbound(acct.conn, sl.local_order_id)
    recorder.frozen.clear()
    with pytest.raises(ProjectionConflictError, match="never sent"), acct.transaction() as uow:
        orders.apply_order_fact(uow, orders.OrderProjection(sl.local_order_id, "u1", 1, "ACCEPTED", "GATEWAY", False))
    assert recorder.frozen == [(ACC, "unexpected_order_fact")]
    assert orders.get_outbound(acct.conn, sl.local_order_id) == before
