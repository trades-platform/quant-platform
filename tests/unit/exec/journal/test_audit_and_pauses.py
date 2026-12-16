"""`request_key` + digest `D` idempotency, append-only audit, two-phase UnitOfWork and MANUAL pause CAS."""

from __future__ import annotations

import sqlite3

import pytest

from qp_exec.journal import audit, pauses
from qp_exec.journal.audit import AuditOutcome, WriteBody, WriteRequest
from qp_exec.journal.canonical import canonical_json, request_digest
from qp_exec.journal.db import UnitOfWork
from qp_exec.journal.errors import (
    ConflictError,
    IdempotencyConflictError,
    JournalFaultError,
    StaleVersionError,
)
from qp_exec.journal.journal import Journal
from qp_exec.journal.pauses import PauseScope


def _counting_body(calls: list[int]):
    def body(uow: UnitOfWork) -> WriteBody:
        calls.append(uow.now_us)
        return WriteBody(AuditOutcome("OK", {"n": len(calls)}, before_state={"v": 0}, after_state={"v": 1}))

    return body


def test_digest_is_canonical_over_param_order() -> None:
    a = request_digest("pause", "GLOBAL", "", {"b": 1, "a": [1, 2]}, None)
    b = request_digest("pause", "GLOBAL", "", {"a": [1, 2], "b": 1}, None)
    assert a == b and len(a) == 64
    assert a != request_digest("pause", "GLOBAL", "", {"a": [1, 2], "b": 2}, None)
    assert a != request_digest("pause", "GLOBAL", "", {"a": [1, 2], "b": 1}, "e" * 64)
    with pytest.raises(TypeError, match="float"):
        canonical_json({"price": 1.5})


def test_same_key_same_digest_replays_first_result(journal: Journal) -> None:
    calls: list[int] = []
    req = WriteRequest("rk-1", "freeze", "ACCOUNT:ACC-A", {"reason": "x", "n": 1}, os_user="alice", peer_pid=42)
    first = journal.execute(req, _counting_body(calls))
    again = journal.execute(
        WriteRequest("rk-1", "freeze", "ACCOUNT:ACC-A", {"n": 1, "reason": "x"}), _counting_body(calls)
    )
    assert not first.replayed and again.replayed
    assert again.result == first.result == {"n": 1}
    assert len(calls) == 1
    record = audit.lookup(journal.conn, "rk-1")
    assert record is not None and record.digest == req.digest
    row = journal.conn.execute(
        "SELECT os_user, peer_pid, before_state_json, after_state_json FROM audit_log WHERE request_key = 'rk-1'"
    ).fetchone()
    assert row == ("alice", 42, '{"v":0}', '{"v":1}')


def test_same_key_different_digest_is_conflict_and_writes_nothing(journal: Journal) -> None:
    journal.execute(WriteRequest("rk-1", "freeze", "ACCOUNT:ACC-A", {"n": 1}), _counting_body([]))
    before = journal.conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()
    for changed in (
        WriteRequest("rk-1", "freeze", "ACCOUNT:ACC-A", {"n": 2}),
        WriteRequest("rk-1", "freeze", "ACCOUNT:ACC-B", {"n": 1}),
        WriteRequest("rk-1", "pause", "ACCOUNT:ACC-A", {"n": 1}),
        WriteRequest("rk-1", "freeze", "ACCOUNT:ACC-A", {"n": 1}, target_ref="t"),
    ):
        with pytest.raises(IdempotencyConflictError) as info:
            journal.execute(changed, _counting_body([]))
        assert info.value.code == "E_CONFLICT"
    assert journal.conn.execute("SELECT COUNT(*) FROM audit_log").fetchone() == before


def test_audit_log_is_append_only_through_journal_connection(journal: Journal) -> None:
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        journal.conn.execute("UPDATE audit_log SET result_code = 'X'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        journal.conn.execute("DELETE FROM audit_log")


def test_failed_body_rolls_back_and_is_not_recorded(journal: Journal) -> None:
    def body(uow: UnitOfWork) -> WriteBody:
        uow.conn.execute("INSERT INTO exec_meta(key, value) VALUES ('probe', '1')")
        raise ConflictError("nope")

    with pytest.raises(ConflictError):
        journal.execute(WriteRequest("rk-x", "freeze", "GLOBAL"), body)
    assert audit.lookup(journal.conn, "rk-x") is None
    assert journal.conn.execute("SELECT 1 FROM exec_meta WHERE key = 'probe'").fetchone() is None
    assert not journal.faulted


def test_sqlite_error_freezes_and_rolls_back(journal: Journal, recorder) -> None:
    hooks: list[str] = []
    with pytest.raises(JournalFaultError), journal.transaction() as uow:
        uow.after_commit(lambda: hooks.append("sent"))
        uow.conn.execute("INSERT INTO exec_meta(key, value) VALUES ('probe', '1')")
        uow.conn.execute("INSERT INTO actor_registry(account_id, actor_no) VALUES ('ACC-A', 0)")
    assert journal.faulted and len(recorder.faults) == 1
    assert isinstance(recorder.faults[0], sqlite3.IntegrityError)
    assert hooks == []
    assert journal.conn.execute("SELECT 1 FROM exec_meta WHERE key = 'probe'").fetchone() is None
    assert not journal.conn.in_transaction


def test_after_commit_runs_only_after_commit(journal: Journal) -> None:
    seen: list[bool] = []
    with journal.transaction() as uow:
        uow.after_commit(lambda: seen.append(journal.conn.in_transaction))
        assert seen == []
    assert seen == [False]


def test_nested_transaction_refused(journal: Journal) -> None:
    with journal.transaction(), pytest.raises(Exception, match="nested"), journal.transaction():
        pass


def test_manual_pause_state_idempotent_and_exact_version_resume(journal: Journal) -> None:
    scope = PauseScope.book("s1", "b1")
    created = journal.pause(WriteRequest("rk-p1", "pause", scope.scope_key), scope, "ops")
    pause_id = str(created.result["pause_id"])
    again = journal.pause(WriteRequest("rk-p2", "pause", scope.scope_key), scope, "ops")
    assert again.result_code == "ALREADY_PAUSED" and again.result["pause_id"] == pause_id
    with pytest.raises(StaleVersionError):
        journal.resume(WriteRequest("rk-r1", "resume", scope.scope_key), pause_id, 2, "MANUAL")
    with pytest.raises(ConflictError, match="kind is MANUAL"):
        journal.resume(WriteRequest("rk-r2", "resume", scope.scope_key), pause_id, 1, "EMERGENCY")
    done = journal.resume(WriteRequest("rk-r3", "resume", scope.scope_key), pause_id, 1, "MANUAL")
    assert done.result == {"pause_id": pause_id, "pause_ver": 2, "state": "RELEASED"}
    with pytest.raises(ConflictError, match="already RELEASED"):
        journal.resume(WriteRequest("rk-r4", "resume", scope.scope_key), pause_id, 2, "MANUAL")
    fresh = journal.pause(WriteRequest("rk-p3", "pause", scope.scope_key), scope, "ops")
    assert fresh.result_code == "OK" and fresh.result["pause_id"] != pause_id


def test_pause_scopes_hit_matching_targets(journal: Journal) -> None:
    for i, scope in enumerate(
        (PauseScope.account("ACC-A"), PauseScope.strategy("s1"), PauseScope.book("s2", "b9"), PauseScope.global_())
    ):
        journal.pause(WriteRequest(f"rk-{i}", "pause", scope.scope_key), scope, "ops")
    hits = pauses.active_hits(journal.conn, account_id="ACC-B", strategy_id="s2", book_id="b9")
    assert sorted(p.scope.scope_type for p in hits) == ["BOOK", "GLOBAL"]
    hits = pauses.active_hits(journal.conn, account_id="ACC-A", strategy_id="s1")
    assert sorted(p.scope.scope_type for p in hits) == ["ACCOUNT", "GLOBAL", "STRATEGY"]


def test_invalid_scope_key_rejected_by_trigger(journal: Journal, recorder) -> None:
    with pytest.raises(JournalFaultError):
        journal.pause(WriteRequest("rk-bad", "pause", "ACCOUNT:a:b"), PauseScope("ACCOUNT", "ACCOUNT:a:b"), "x")
    assert audit.lookup(journal.conn, "rk-bad") is None
    assert recorder.faults
