"""Read-only boot preflight: capital caps vs activated allocations, checked inside `Journal.open` before cold start."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from qp_exec.journal import BootPreflightError, ExecDbLock, Journal, pauses, strategies
from qp_exec.journal.model import STOPPED_CLEAN

META_KEYS = ("boot_seq", "clean_shutdown", "exec_lifecycle_state")


def _meta(db: Path) -> dict[str, object]:
    conn = sqlite3.connect(db)
    try:
        return dict(conn.execute("SELECT key, value FROM exec_meta").fetchall())
    finally:
        conn.close()


def _cap_preflight(caps: dict[str, int]):  # type: ignore[no-untyped-def]
    def check(conn: sqlite3.Connection) -> None:
        conflicts = strategies.boot_allocation_conflicts(conn, caps)
        if conflicts:
            raise BootPreflightError("E_CAPITAL_CAP_BELOW_ALLOCATION", details=tuple(c.as_detail() for c in conflicts))

    return check


def test_boot_allocation_conflicts_sum_every_activated_strategy(journal: Journal, kit) -> None:  # type: ignore[no-untyped-def]
    kit.caps = {"ACC-A": 1000, "ACC-B": 1000}
    kit.strategy(journal, "s1", {"ACC-A": 600, "ACC-B": 100})
    kit.strategy(journal, "s2", {"ACC-A": 400})
    conn = journal.conn
    assert strategies.boot_allocation_conflicts(conn, {"ACC-A": 1000, "ACC-B": 100}) == []

    over = strategies.boot_allocation_conflicts(conn, {"ACC-A": 999, "ACC-B": 1000})
    assert [c.as_detail() for c in over] == [
        {"account_id": "ACC-A", "total_allocation_e4": 1000, "capital_cap_e4": 999, "strategies": ["s1", "s2"]}
    ]
    missing = strategies.boot_allocation_conflicts(conn, {"ACC-A": 1000})
    assert [(c.account_id, c.capital_cap_e4, c.strategies) for c in missing] == [("ACC-B", None, ("s1",))]
    assert "no configured allocation cap" in missing[0].reason
    assert not conn.in_transaction


def _set_clean_stop(db: Path) -> None:
    conn = sqlite3.connect(db, isolation_level=None)
    try:
        conn.execute("UPDATE exec_meta SET value = ? WHERE key = 'exec_lifecycle_state'", (STOPPED_CLEAN,))
        conn.execute("UPDATE exec_meta SET value = '1' WHERE key = 'clean_shutdown'")
    finally:
        conn.close()


def test_failed_preflight_leaves_exec_meta_untouched_then_fixed_caps_boot_clean(  # type: ignore[no-untyped-def]
    opener, fresh_db: Path, identity, kit
) -> None:
    kit.caps = {"ACC-A": 1000}
    j = opener()
    kit.strategy(j, "s1", {"ACC-A": 800})
    j.close()
    _set_clean_stop(fresh_db)
    before = _meta(fresh_db)
    raw_before = fresh_db.read_bytes()

    for caps in ({"ACC-A": 500}, {}):
        with pytest.raises(BootPreflightError) as info:
            Journal.open(fresh_db, identity, boot_preflight=_cap_preflight(caps))
        assert info.value.code == "E_CAPITAL_CAP_BELOW_ALLOCATION"
        assert info.value.details == (
            {
                "account_id": "ACC-A",
                "total_allocation_e4": 800,
                "capital_cap_e4": caps.get("ACC-A"),
                "strategies": ["s1"],
            },
        )
        assert _meta(fresh_db) == before
        assert fresh_db.read_bytes() == raw_before
        with ExecDbLock.acquire(fresh_db):  # the refusal path released the lock
            pass
    assert {k: before[k] for k in META_KEYS} == {
        "boot_seq": "1",
        "clean_shutdown": "1",
        "exec_lifecycle_state": STOPPED_CLEAN,
    }

    with Journal.open(fresh_db, identity, boot_preflight=_cap_preflight({"ACC-A": 800})) as ok:
        assert (ok.cold_start_report.branch, ok.boot_seq) == ("CLEAN", 2)
        kinds = [p.kind for p in pauses.list_active(ok.conn) if p.scope.scope_type == "GLOBAL"]
        assert "EMERGENCY" not in kinds


def test_preflight_sees_the_verified_db_before_cold_start(fresh_db: Path, identity) -> None:  # type: ignore[no-untyped-def]
    seen: list[str] = []

    def probe(conn: sqlite3.Connection) -> None:
        seen.append(conn.execute("SELECT value FROM exec_meta WHERE key = 'boot_seq'").fetchone()[0])
        assert not conn.in_transaction

    with Journal.open(fresh_db, identity, boot_preflight=probe) as j:
        assert seen == ["0"] and j.boot_seq == 1
