"""Shutdown state machine with `boot_seq + shutdown_attempt` isolation (doc/04 §6, doc/02 §9.1 rule 3)."""

from __future__ import annotations

import pytest

from qp_exec.journal import long_ops, orders, pauses
from qp_exec.journal.audit import AuditOutcome, WriteBody, WriteRequest
from qp_exec.journal.db import UnitOfWork
from qp_exec.journal.errors import ConflictError, LifecycleRejectedError
from qp_exec.journal.journal import Journal
from qp_exec.journal.lifecycle import DrainCheck
from qp_exec.journal.pauses import PauseScope


def _sd(key: str) -> WriteRequest:
    return WriteRequest(key, "shutdown", "GLOBAL")


def _abort(key: str, attempt: int) -> WriteRequest:
    return WriteRequest(key, "shutdown_abort", "GLOBAL", {"shutdown_attempt": attempt})


def _shutdown_pause(j: Journal) -> pauses.Pause:
    p = pauses.find_active(j.conn, PauseScope.global_(), "SHUTDOWN")
    assert p is not None
    return p


def _audit_count(j: Journal) -> int:
    return int(j.conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0])


def _freeze(j: Journal, key: str) -> None:
    def body(_uow: UnitOfWork) -> WriteBody:
        return WriteBody(AuditOutcome("OK"))

    j.execute(WriteRequest(key, "freeze", "ACCOUNT:ACC-A"), body)


def test_begin_shutdown_enters_draining(journal: Journal) -> None:
    res = journal.shutdown(_sd("rk-1"))
    assert res.result_code == "ACCEPTED"
    assert res.result["boot_seq"] == 1 and res.result["shutdown_attempt"] == 1
    meta = journal.meta_snapshot()
    assert (meta["exec_lifecycle_state"], meta["shutdown_attempt"]) == ("DRAINING", "1")
    op = long_ops.get(journal.conn, str(res.result["operation_id"]))
    assert op is not None and (op.action, op.phase, op.state) == ("shutdown", "CANCELLING", "ACCEPTED")
    pause = _shutdown_pause(journal)
    assert (pause.pause_ver, pause.created_audit_id, pause.verify_audit_id) == (1, res.audit_id, None)


def test_shutdown_is_state_idempotent_while_draining(journal: Journal) -> None:
    first = journal.shutdown(_sd("rk-1"))
    assert journal.shutdown(_sd("rk-1")) == first.__class__(first.audit_id, first.result_code, first.result, True)
    other = journal.shutdown(_sd("rk-2"))
    assert other.result_code == "ALREADY_DRAINING"
    assert other.result["operation_id"] == first.result["operation_id"]
    assert journal.meta_snapshot()["shutdown_attempt"] == "1"


def test_draining_allow_list(journal: Journal) -> None:
    journal.shutdown(_sd("rk-1"))
    with pytest.raises(LifecycleRejectedError, match="not allowed"):
        journal.pause(WriteRequest("rk-p", "pause", "GLOBAL"), PauseScope.global_(), "ops")
    _freeze(journal, "rk-freeze")
    with pytest.raises(LifecycleRejectedError, match="shutdown_attempt"):
        journal.shutdown_abort(_abort("rk-a0", 7))


def test_abort_keeps_pause_and_reuse_bumps_version(journal: Journal) -> None:
    first = journal.shutdown(_sd("rk-1"))
    aborted = journal.shutdown_abort(_abort("rk-a1", 1))
    assert aborted.result["exec_lifecycle_state"] == "RUNNING"
    op = long_ops.get(journal.conn, str(first.result["operation_id"]))
    assert op is not None and (op.state, op.reason) == ("FAILED", "SHUTDOWN_ABORTED")
    assert _shutdown_pause(journal).pause_ver == 1
    second = journal.shutdown(_sd("rk-2"))
    assert second.result["shutdown_attempt"] == 2
    assert second.result["operation_id"] != first.result["operation_id"]
    pause = _shutdown_pause(journal)
    assert (pause.pause_ver, pause.verify_audit_id) == (2, None)


def test_stale_attempt_and_stale_boot_callbacks_are_discarded(journal: Journal) -> None:
    journal.shutdown(_sd("rk-1"))
    journal.shutdown_abort(_abort("rk-a1", 1))
    journal.shutdown(_sd("rk-2"))
    before = _audit_count(journal)
    stale_attempt = journal.commit_drain(DrainCheck(1, 1, session_unchanged=True, mailbox_empty=True))
    stale_boot = journal.commit_drain(DrainCheck(0, 2, session_unchanged=True, mailbox_empty=True))
    assert stale_attempt.status == stale_boot.status == "DISCARDED"
    assert _audit_count(journal) == before
    assert journal.meta_snapshot()["exec_lifecycle_state"] == "DRAINING"


def test_drain_commit_point_rechecks_everything(journal: Journal, kit) -> None:
    kit.account(journal, "ACC-A")
    sl = kit.order(journal, state="DISPATCHING")
    journal.shutdown(_sd("rk-1"))
    blocked = journal.commit_drain(DrainCheck(1, 1, session_unchanged=False, mailbox_empty=False))
    assert blocked.status == "BLOCKED"
    assert {"session/conn_instance changed", "actor mailbox not empty", "open orders=1"} <= set(blocked.blockers)
    with journal.transaction() as uow:
        orders.apply_order_fact(
            uow, orders.OrderProjection(sl.local_order_id, "u1", 3, "FILLED", "BROKER", True, 100, 10_000_000)
        )
    blocked = journal.commit_drain(DrainCheck(1, 1, session_unchanged=True, mailbox_empty=True))
    assert blocked.blockers == ("unsettled fills=1",)
    with journal.transaction() as uow:
        orders.apply_trade(
            uow,
            orders.TradeSpec("ACC-A", "20261216", "SH", "t1", "o1", "600000.SH", 100_000, 100, 10_000_000, cid=sl.cid),
        )
    done = journal.commit_drain(DrainCheck(1, 1, session_unchanged=True, mailbox_empty=True))
    assert done.status == "STOPPING" and done.audit_id is not None
    row = journal.conn.execute(
        "SELECT action FROM audit_log WHERE request_key = 'sys:1:shutdown_drain_verified:1'"
    ).fetchone()
    assert row == ("shutdown_drain_verified",)
    pause = _shutdown_pause(journal)
    assert (pause.pause_ver, pause.verify_audit_id) == (2, done.audit_id)
    op = long_ops.active_shutdown(journal.conn)
    assert op is not None and (op.phase, op.state) == ("STOPPING", "RUNNING")


def test_stopping_rejects_every_write_then_finishes_clean(opener) -> None:
    j = opener()
    first = j.shutdown(_sd("rk-1"))
    assert j.commit_drain(DrainCheck(1, 1, True, True)).status == "STOPPING"
    for req in (_abort("rk-a", 1), _sd("rk-2"), WriteRequest("rk-f", "freeze", "GLOBAL")):
        with pytest.raises(LifecycleRejectedError):
            j.execute(req, lambda _u: WriteBody(AuditOutcome("OK")))
    with pytest.raises(LifecycleRejectedError):
        j.pause(WriteRequest("rk-p", "pause", "GLOBAL"), PauseScope.global_(), "ops")
    assert j.commit_drain(DrainCheck(1, 1, True, True)).status == "DISCARDED"
    j.finish_clean()
    meta = j.meta_snapshot()
    assert (meta["exec_lifecycle_state"], meta["clean_shutdown"]) == ("STOPPED_CLEAN", "1")
    op = long_ops.get(j.conn, str(first.result["operation_id"]))
    assert op is not None and op.state == "SUCCEEDED" and op.finish_audit_id is not None
    with pytest.raises(LifecycleRejectedError):
        j.pause(WriteRequest("rk-p2", "pause", "GLOBAL"), PauseScope.global_(), "ops")
    j.close()
    j2 = opener()
    assert j2.cold_start_report.branch == "CLEAN"
    pause = _shutdown_pause(j2)
    assert pause.verify_audit_id is not None
    res = j2.resume(WriteRequest("rk-r", "resume", "GLOBAL"), pause.pause_id, pause.pause_ver, "SHUTDOWN")
    assert res.result["state"] == "RELEASED"


def test_attempt_isolation_across_boots(opener) -> None:
    j1 = opener()
    j1.shutdown(_sd("rk-1"))
    j1.close()  # crash while DRAINING (attempt 1, boot 1)
    j2 = opener()
    assert j2.meta_snapshot()["shutdown_attempt"] == "0"
    j2.shutdown(_sd("rk-2"))
    assert j2.meta_snapshot()["shutdown_attempt"] == "1"
    assert j2.commit_drain(DrainCheck(1, 1, True, True)).status == "DISCARDED"
    assert j2.commit_drain(DrainCheck(2, 1, True, True)).status == "STOPPING"


def test_unverified_shutdown_pause_needs_cli_verify(opener, fresh_db) -> None:
    import sqlite3

    j1 = opener()
    j1.close()
    conn = sqlite3.connect(fresh_db, isolation_level=None)
    conn.execute("UPDATE exec_meta SET value = 'STOPPING' WHERE key = 'exec_lifecycle_state'")
    conn.execute("UPDATE exec_meta SET value = '0' WHERE key = 'clean_shutdown'")
    conn.close()
    j2 = opener()
    pause = _shutdown_pause(j2)
    with pytest.raises(ConflictError, match="shutdown_verify"):
        j2.resume(WriteRequest("rk-r1", "resume", "GLOBAL"), pause.pause_id, pause.pause_ver, "SHUTDOWN")
    with pytest.raises(ConflictError, match="kind is SHUTDOWN"):
        j2.resume(WriteRequest("rk-r2", "resume", "GLOBAL"), pause.pause_id, pause.pause_ver, "MANUAL")
    verified = j2.shutdown_verify(WriteRequest("rk-v", "shutdown_verify", "GLOBAL"), pause.pause_id, pause.pause_ver)
    after = _shutdown_pause(j2)
    assert (after.pause_ver, after.verify_audit_id) == (pause.pause_ver + 1, verified.audit_id)
    res = j2.resume(WriteRequest("rk-r3", "resume", "GLOBAL"), after.pause_id, after.pause_ver, "SHUTDOWN")
    assert res.result["state"] == "RELEASED"


def test_replayed_request_keys_cannot_bypass_lifecycle_gate(journal: Journal) -> None:
    journal.pause(WriteRequest("rk-p", "pause", "GLOBAL"), PauseScope.global_(), "ops")
    journal.shutdown(_sd("rk-1"))
    with pytest.raises(LifecycleRejectedError, match="not allowed"):
        journal.pause(WriteRequest("rk-p", "pause", "GLOBAL"), PauseScope.global_(), "ops")
    journal.shutdown_abort(_abort("rk-ab1", 1))
    journal.shutdown(_sd("rk-2"))
    assert journal.commit_drain(DrainCheck(1, 2, True, True)).status == "STOPPING"
    before = _audit_count(journal)
    for req in (_abort("rk-ab1", 1), _sd("rk-2"), WriteRequest("rk-p", "pause", "GLOBAL")):
        with pytest.raises(LifecycleRejectedError):
            journal.execute(req, lambda _u: WriteBody(AuditOutcome("OK")))
    assert journal.meta_snapshot()["exec_lifecycle_state"] == "STOPPING"
    assert _audit_count(journal) == before
