"""Cold-start transition matrix (doc/04 §6.1) on real close-and-reopen SQLite databases."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from qp_exec.journal import barriers, orders, pauses, strategies
from qp_exec.journal.audit import WriteRequest
from qp_exec.journal.journal import Journal
from qp_exec.journal.pauses import PauseScope


def _set_meta(path: Path, **values: str | None) -> None:
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        for key, value in values.items():
            if value is None:
                conn.execute("DELETE FROM exec_meta WHERE key = ?", (key,))
            else:
                conn.execute("UPDATE exec_meta SET value = ? WHERE key = ?", (value, key))
    finally:
        conn.close()


def _global_pauses(j: Journal) -> dict[str, int]:
    return {p.kind: p.pause_ver for p in pauses.list_active(j.conn) if p.scope.scope_type == "GLOBAL"}


def _startup_holds(j: Journal) -> list[str]:
    return sorted(
        b.account_id
        for b in barriers.open_barriers(j.conn)
        if b.reason == "startup" and b.state == "MANUAL_HOLD" and b.scope_level == "ACCOUNT"
    )


def test_fresh_db_first_boot_is_clean(journal: Journal) -> None:
    report = journal.cold_start_report
    assert (report.branch, report.boot_seq, report.held_accounts, report.added_pause_id) == ("CLEAN", 1, (), None)
    meta = journal.meta_snapshot()
    assert (meta["exec_lifecycle_state"], meta["clean_shutdown"], meta["shutdown_attempt"]) == ("RUNNING", "0", "0")
    row = journal.conn.execute("SELECT action, result_code FROM audit_log WHERE request_key = 'sys:1:cold_start'")
    assert row.fetchone() == ("cold_start", "OK")


def test_clean_restart_keeps_every_pause_and_adds_no_barrier(opener, fresh_db, kit) -> None:
    j1 = opener()
    kit.account(j1, "ACC-A")
    j1.pause(WriteRequest("rk-1", "pause", "GLOBAL"), PauseScope.global_(), "ops")
    j1.close()
    _set_meta(fresh_db, exec_lifecycle_state="STOPPED_CLEAN", clean_shutdown="1")
    j2 = opener()
    assert j2.cold_start_report.branch == "CLEAN"
    assert _global_pauses(j2) == {"MANUAL": 1}
    assert _startup_holds(j2) == []
    assert orders.account_gate(j2.conn, "ACC-A").reasons[0].startswith("pause:")


@pytest.mark.parametrize(
    ("state", "clean"),
    [
        ("RUNNING", "0"),
        ("DRAINING", "0"),
        ("DRAINED", "0"),
        ("garbage", "1"),
        ("STOPPED_CLEAN", "0"),
        ("STOPPING", "1"),
        (None, "1"),
        ("STOPPED_CLEAN", None),
    ],
)
def test_unclean_combinations_add_emergency_and_hold_all_accounts(
    opener, fresh_db, kit, recorder, state, clean
) -> None:
    j1 = opener()
    kit.account(j1, "ACC-A")
    kit.account(j1, "ACC-B")
    j1.close()
    _set_meta(fresh_db, exec_lifecycle_state=state, clean_shutdown=clean)
    recorder.frozen.clear()
    j2 = opener()
    report = j2.cold_start_report
    assert report.branch == "UNCLEAN"
    assert report.added_pause_id is not None
    assert _global_pauses(j2) == {"EMERGENCY": 1}
    assert _startup_holds(j2) == ["ACC-A", "ACC-B"] == list(report.held_accounts)
    assert sorted(recorder.frozen) == [("ACC-A", "startup"), ("ACC-B", "startup")]
    assert not orders.account_gate(j2.conn, "ACC-A").open
    meta = j2.meta_snapshot()
    assert (meta["exec_lifecycle_state"], meta["clean_shutdown"], meta["boot_seq"]) == ("RUNNING", "0", "2")


def test_crash_while_running_is_unclean_even_with_shutdown_pause(opener, kit) -> None:
    j1 = opener()
    kit.account(j1, "ACC-A")
    j1.shutdown(WriteRequest("rk-sd", "shutdown", "GLOBAL"))
    j1.close()  # crash in DRAINING
    j2 = opener()
    assert j2.cold_start_report.branch == "UNCLEAN"
    assert set(_global_pauses(j2)) == {"SHUTDOWN", "EMERGENCY"}


def test_interrupted_stopping_adds_shutdown_only_if_missing(opener, fresh_db, kit) -> None:
    j1 = opener()
    kit.account(j1, "ACC-A")
    j1.close()
    _set_meta(fresh_db, exec_lifecycle_state="STOPPING", clean_shutdown="0")
    j2 = opener()
    assert j2.cold_start_report.branch == "INTERRUPTED"
    assert j2.cold_start_report.added_pause_id is not None
    assert _global_pauses(j2) == {"SHUTDOWN": 1}
    assert _startup_holds(j2) == ["ACC-A"]
    j2.close()
    _set_meta(fresh_db, exec_lifecycle_state="STOPPING", clean_shutdown="0")
    j3 = opener()
    assert j3.cold_start_report.branch == "INTERRUPTED"
    assert j3.cold_start_report.added_pause_id is None
    assert _global_pauses(j3) == {"SHUTDOWN": 1}
    assert _startup_holds(j3) == ["ACC-A"]  # no duplicate startup barrier
    assert len([b for b in barriers.open_barriers(j3.conn) if b.reason == "startup"]) == 1


def test_restart_interrupts_long_ops_and_resets_running_strategies(opener, kit) -> None:
    j1 = opener()
    gen = kit.strategy(j1, "s1", {"ACC-A": 1000})
    kit.strategy(j1, "s2", {"ACC-A": 1000})
    with j1.transaction() as uow:
        strategies.set_desired(uow, "s1", "RUNNING", 1, None)
    op = j1.accept_long_op(WriteRequest("rk-stop", "strat_stop", "STRATEGY:s2"), "s2", "FENCE")
    j1.close()
    j2 = opener()
    report = j2.cold_start_report
    assert report.reset_strategies == ("s1",)
    assert report.interrupted_ops == (op.result["operation_id"],)
    s1 = strategies.get_strategy(j2.conn, "s1")
    assert s1 is not None
    assert (s1.desired_state, s1.desired_ver, s1.stop_reason) == ("STOPPED", 3, "PLATFORM_RESTART")
    assert (s1.last_run_boot_seq, s1.last_run_generation, s1.last_run_prev_exit) == (1, gen, "UNCLEAN")
    s2 = strategies.get_strategy(j2.conn, "s2")
    assert s2 is not None and s2.last_run_boot_seq is None and s2.desired_ver == 1
    row = j2.conn.execute(
        "SELECT state, reason, finished_us IS NOT NULL FROM long_operations WHERE operation_id = ?",
        (op.result["operation_id"],),
    ).fetchone()
    assert row == ("INTERRUPTED", "EXEC_RESTART", 1)


def test_clean_restart_records_clean_prev_exit(opener, fresh_db, kit) -> None:
    j1 = opener()
    kit.strategy(j1, "s1", {"ACC-A": 1000})
    with j1.transaction() as uow:
        strategies.set_desired(uow, "s1", "RUNNING", 1, None)
    j1.close()
    _set_meta(fresh_db, exec_lifecycle_state="STOPPED_CLEAN", clean_shutdown="1")
    j2 = opener()
    s1 = strategies.get_strategy(j2.conn, "s1")
    assert s1 is not None and s1.last_run_prev_exit == "CLEAN" and s1.desired_state == "STOPPED"


def test_b1_b2_inflight_recovery_on_restart(opener, kit) -> None:
    j1 = opener()
    kit.account(j1, "ACC-A")
    queued = kit.order(j1, state="PREPARED", symbol="600000.SH")
    sent = kit.order(j1, state="DISPATCHING", symbol="600001.SH")
    j1.close()
    j2 = opener()
    report = j2.cold_start_report
    assert report.aborted_slices == (queued.local_order_id,)
    assert report.unknown_slices == (sent.local_order_id,)
    q = orders.get_outbound(j2.conn, queued.local_order_id)
    s = orders.get_outbound(j2.conn, sent.local_order_id)
    assert q is not None and (q.dispatch_state, q.is_closed) == ("ABORTED_BEFORE_SEND", 1)
    assert s is not None and (s.dispatch_state, s.is_closed) == ("UNKNOWN", 0)
    res = dict(j2.conn.execute("SELECT reservation_id, state FROM reservations").fetchall())
    assert res == {queued.reservation_id: "RELEASED", sent.reservation_id: "HELD"}
    locks = j2.conn.execute("SELECT local_order_id FROM symbol_direction_locks").fetchall()
    assert locks == [(sent.local_order_id,)]
    reasons = {b.reason for b in barriers.open_barriers(j2.conn, "ACC-A")}
    assert {"unknown_order", "startup"} <= reasons
