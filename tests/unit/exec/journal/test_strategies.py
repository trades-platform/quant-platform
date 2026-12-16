"""Strategy catalog, immutable generations and `strat_switch` atomic activation re-checks (doc/03 §8.2, 06 §5.3)."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from qp_exec.journal import long_ops, strategies
from qp_exec.journal.audit import WriteRequest
from qp_exec.journal.canonical import canonical_json
from qp_exec.journal.db import TxManager, open_writer
from qp_exec.journal.errors import BusyError, NotFoundError, StaleVersionError
from qp_exec.journal.journal import Journal
from qp_exec.journal.model import JournalIdentity


def _book_state(j: Journal, sid: str) -> list[tuple[object, ...]]:
    return j.conn.execute(
        "SELECT book_id, book_ver, generation, last_target_id, active_target_id FROM book_versions"
        " WHERE strategy_id = ?",
        (sid,),
    ).fetchall()


def _gen_states(j: Journal, sid: str) -> dict[int, str]:
    rows = j.conn.execute("SELECT generation, state FROM strategy_generations WHERE strategy_id = ?", (sid,))
    return dict(rows.fetchall())


def test_generations_start_at_one_and_cas_on_latest(journal: Journal, kit) -> None:
    assert kit.register(journal, "s1", {"ACC-A": 1}) == 1
    assert kit.register(journal, "s1", {"ACC-A": 2}) == 2
    with journal.transaction() as uow:
        spec = strategies.GenerationSpec("e:p", "a" * 64, "b" * 64, "c" * 64, "d" * 64)
        with pytest.raises(StaleVersionError):
            strategies.register_generation(uow, "s1", spec, 1)
        with pytest.raises(NotFoundError, match="blob"):
            strategies.register_generation(uow, "s1", spec, 2)
        with pytest.raises(NotFoundError, match="not registered"):
            strategies.register_generation(uow, "ghost", spec, None)
    assert _gen_states(journal, "s1") == {1: "REGISTERED", 2: "REGISTERED"}
    spec_hash = journal.conn.execute("SELECT spec_hash FROM strategy_generations WHERE generation = 1").fetchone()[0]
    assert len(spec_hash) == 64


def test_blobs_are_canonical_and_content_addressed(journal: Journal) -> None:
    body = canonical_json({"book": "b1", "routes": [{"account_id": "ACC-A", "allocation_e4": 5}]})
    with journal.transaction() as uow:
        h1 = strategies.put_blob(uow, "BOOK_CONFIG", body)
        assert strategies.put_blob(uow, "BOOK_CONFIG", body) == h1
        with pytest.raises(ValueError, match="canonical"):
            strategies.put_blob(uow, "PARAMS", '{"b": 1, "a": 2}')
        with pytest.raises(ValueError, match="duplicate"):
            dup = [{"account_id": "A", "allocation_e4": 1}, {"account_id": "A", "allocation_e4": 2}]
            strategies.put_blob(uow, "BOOK_CONFIG", canonical_json({"book": "b", "routes": dup}))
        with pytest.raises(ValueError, match="route"):
            strategies.put_blob(
                uow, "BOOK_CONFIG", canonical_json({"book": "b", "routes": [{"account_id": "A", "allocation_e4": -1}]})
            )
    assert journal.conn.execute("SELECT COUNT(*) FROM config_blobs").fetchone() == (1,)


def test_first_activation_creates_active_row_and_book_ver_zero(journal: Journal, kit) -> None:
    gen = kit.register(journal, "s1", {"ACC-A": 100})
    out = kit.activate(journal, "s1", gen)
    assert out.activated and out.book_ver == 0
    assert strategies.active_generation(journal.conn, "s1") == 1
    assert _book_state(journal, "s1") == [("b1", 0, 1, 0, None)]
    assert _gen_states(journal, "s1") == {1: "ACTIVE"}


def test_switch_retires_old_generation_and_bumps_book(journal: Journal, kit) -> None:
    kit.strategy(journal, "s1", {"ACC-A": 100})
    journal.conn.execute("UPDATE book_versions SET last_target_id = 7, active_target_id = 7")
    gen2 = kit.register(journal, "s1", {"ACC-A": 200, "ACC-B": 50})
    out = kit.activate(journal, "s1", gen2)
    assert out.activated and out.book_ver == 1
    assert _book_state(journal, "s1") == [("b1", 1, 2, 0, None)]
    assert _gen_states(journal, "s1") == {1: "RETIRED", 2: "ACTIVE"}


@pytest.mark.parametrize(
    ("mutate", "needle"),
    [
        (
            lambda r: strategies.ActivationRequest(
                r.strategy_id, r.target_generation, 9, r.expected_book_ver, r.account_caps_e4
            ),
            "active generation",
        ),
        (
            lambda r: strategies.ActivationRequest(
                r.strategy_id, r.target_generation, r.expected_active_generation, 5, r.account_caps_e4
            ),
            "book_ver",
        ),
        (
            lambda r: strategies.ActivationRequest(
                r.strategy_id, 1, r.expected_active_generation, r.expected_book_ver, r.account_caps_e4
            ),
            "not REGISTERED",
        ),
        (
            lambda r: strategies.ActivationRequest(
                r.strategy_id, 99, r.expected_active_generation, r.expected_book_ver, r.account_caps_e4
            ),
            "None",
        ),
        (
            lambda r: strategies.ActivationRequest(
                r.strategy_id, r.target_generation, r.expected_active_generation, r.expected_book_ver, {"ACC-A": 10**9}
            ),
            "no configured allocation cap",
        ),
    ],
)
def test_switch_version_and_cap_conflicts_write_nothing(journal: Journal, kit, mutate, needle) -> None:
    kit.strategy(journal, "s1", {"ACC-A": 100})
    gen2 = kit.register(journal, "s1", {"ACC-A": 100, "ACC-B": 1})
    before = (_book_state(journal, "s1"), _gen_states(journal, "s1"))
    with journal.transaction() as uow:
        req = mutate(kit.activation_request(uow.conn, "s1", gen2))
        out = strategies.activate_generation(uow, req)
    assert not out.activated and any(needle in c for c in out.conflicts), out.conflicts
    assert (_book_state(journal, "s1"), _gen_states(journal, "s1")) == before


def test_book_name_is_fixed_and_routes_with_holdings_cannot_be_removed(journal: Journal, kit) -> None:
    kit.strategy(journal, "s1", {"ACC-A": 100, "ACC-B": 100})
    renamed = kit.register(journal, "s1", {"ACC-A": 100, "ACC-B": 100}, book="b2")
    out = kit.activate(journal, "s1", renamed)
    assert not out.activated and "book name is fixed" in out.conflicts[0]
    journal.conn.execute(
        "INSERT INTO book_ledger_positions(account_id, strategy_id, book_id, symbol, total_qty, updated_us)"
        " VALUES ('ACC-B', 's1', 'b1', '600000.SH', 100, 1)"
    )
    dropped = kit.register(journal, "s1", {"ACC-A": 100})
    out = kit.activate(journal, "s1", dropped)
    assert not out.activated and "uncleared" in " ".join(out.conflicts)
    journal.conn.execute("UPDATE book_ledger_positions SET total_qty = 0")
    assert kit.activate(journal, "s1", dropped).activated


def test_shared_allocation_counts_other_activated_strategies_once(journal: Journal, kit) -> None:
    kit.caps = {"ACC-A": 1000, "ACC-B": 1000}
    kit.strategy(journal, "s-other", {"ACC-A": 600})  # STOPPED but activated: still counted
    kit.strategy(journal, "s1", {"ACC-A": 400})
    same_size = kit.register(journal, "s1", {"ACC-A": 400, "ACC-B": 1000})
    assert kit.activate(journal, "s1", same_size).activated  # own old generation not double counted
    bigger = kit.register(journal, "s1", {"ACC-A": 401, "ACC-B": 1000})
    out = kit.activate(journal, "s1", bigger)
    assert not out.activated and out.conflicts == ("account ACC-A shared allocation 1001 exceeds cap 1000",)


def test_concurrent_switch_cap_race_has_exactly_one_winner(opener, fresh_db: Path, kit, clock) -> None:
    kit.caps = {"ACC-A": 1000}
    j = opener()
    gen_a = kit.register(j, "sa", {"ACC-A": 700})
    gen_b = kit.register(j, "sb", {"ACC-A": 700})
    identity: JournalIdentity = JournalIdentity(j.domain)
    j.close()
    results: dict[str, strategies.ActivationOutcome] = {}
    errors: list[BaseException] = []
    gate = threading.Barrier(2)

    def worker(sid: str, gen: int) -> None:
        try:
            conn = open_writer(fresh_db)
            try:
                tx = TxManager(conn, clock, identity.domain, errors.append)
                req = kit.activation_request(conn, sid, gen)
                assert strategies.activation_conflicts(conn, req) == []  # pre-check passes for both
                gate.wait(timeout=5)
                with tx.transaction() as uow:
                    results[sid] = strategies.activate_generation(uow, req)
            finally:
                conn.close()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=a) for a in (("sa", gen_a), ("sb", gen_b))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert errors == []
    winners = [sid for sid, out in results.items() if out.activated]
    losers = [out for out in results.values() if not out.activated]
    assert len(winners) == 1 and len(losers) == 1
    assert "exceeds cap 1000" in losers[0].conflicts[0]
    j2 = opener()
    rows = j2.conn.execute("SELECT strategy_id FROM strategy_active_gen").fetchall()
    assert rows == [(winners[0],)]


def test_long_op_accept_busy_and_activation_finishes_operation(journal: Journal, kit) -> None:
    gen = kit.register(journal, "s1", {"ACC-A": 100})
    acc = journal.accept_long_op(WriteRequest("rk-sw", "strat_switch", "STRATEGY:s1", {"g": gen}), "s1", "FENCE")
    op_id = str(acc.result["operation_id"])
    with pytest.raises(BusyError) as info:
        journal.accept_long_op(WriteRequest("rk-sw2", "strat_stop", "STRATEGY:s1"), "s1", "FENCE")
    assert info.value.operation_id == op_id and info.value.code == "E_BUSY"
    with journal.transaction() as uow:
        long_ops.advance(uow, op_id, "CANCEL")
    with journal.transaction() as uow:
        req = kit.activation_request(uow.conn, "s1", gen)
    out = journal.activate_generation(op_id, req)
    assert out.activated
    op = long_ops.get(journal.conn, op_id)
    assert op is not None and op.state == "SUCCEEDED" and op.finish_audit_id is not None
    finish = journal.conn.execute(
        "SELECT action, result_code, operation_id FROM audit_log WHERE audit_id = ?", (op.finish_audit_id,)
    ).fetchone()
    assert finish == ("strat_switch_finish", "OK", op_id)


def test_activation_conflict_fails_long_op_without_activating(journal: Journal, kit) -> None:
    kit.caps = {"ACC-A": 50}
    gen = kit.register(journal, "s1", {"ACC-A": 100})
    acc = journal.accept_long_op(WriteRequest("rk-sw", "strat_switch", "STRATEGY:s1"), "s1", "FENCE")
    op_id = str(acc.result["operation_id"])
    with journal.transaction() as uow:
        req = kit.activation_request(uow.conn, "s1", gen)
    out = journal.activate_generation(op_id, req)
    assert not out.activated
    op = long_ops.get(journal.conn, op_id)
    assert op is not None and (op.state, op.reason) == ("FAILED", "E_CONFLICT")
    assert strategies.active_generation(journal.conn, "s1") is None
    assert _book_state(journal, "s1") == []


def test_desired_state_cas(journal: Journal, kit) -> None:
    kit.register(journal, "s1", {"ACC-A": 1})
    with journal.transaction() as uow, pytest.raises(Exception, match="no active generation"):
        strategies.set_desired(uow, "s1", "RUNNING", 1, None)
    kit.activate(journal, "s1", 1)
    with journal.transaction() as uow:
        with pytest.raises(StaleVersionError):
            strategies.set_desired(uow, "s1", "RUNNING", 5, None)
        assert strategies.set_desired(uow, "s1", "RUNNING", 1, None) == 2


def test_activation_commit_respects_lifecycle_gate(journal: Journal, kit) -> None:
    from qp_exec.journal.errors import LifecycleRejectedError
    from qp_exec.journal.lifecycle import DrainCheck

    gen = kit.register(journal, "s1", {"ACC-A": 100})
    acc = journal.accept_long_op(WriteRequest("rk-sw", "strat_switch", "STRATEGY:s1"), "s1", "FENCE")
    op_id = str(acc.result["operation_id"])
    journal.shutdown(WriteRequest("rk-sd", "shutdown", "GLOBAL"))
    blocked = journal.commit_drain(DrainCheck(1, 1, True, True))
    assert blocked.status == "BLOCKED" and blocked.blockers == ("active long operations=1",)
    with journal.transaction() as uow:
        req = kit.activation_request(uow.conn, "s1", gen)
    out = journal.activate_generation(op_id, req)
    assert not out.activated and "DRAINING" in out.conflicts[0]
    assert strategies.active_generation(journal.conn, "s1") is None
    op = long_ops.get(journal.conn, op_id)
    assert op is not None and op.state == "FAILED"
    assert journal.commit_drain(DrainCheck(1, 1, True, True)).status == "STOPPING"
    with pytest.raises(LifecycleRejectedError):
        journal.activate_generation(op_id, req)
