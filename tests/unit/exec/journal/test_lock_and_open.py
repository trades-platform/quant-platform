"""`<exec_db>.lock` fencing, B5 refusals, identity binding and close-and-reopen durability."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from qp_exec.journal import B5_EXIT_CODE, ExecDbLock, lock_path_for
from qp_exec.journal.errors import (
    BootRefusedError,
    CrossBootReplayError,
    DatabaseUnavailableError,
    IdentityMismatchError,
    LockConflictError,
)
from qp_exec.journal.journal import Journal, initialize_database
from qp_exec.journal.model import ExecDomain, JournalIdentity

SRC = Path(__file__).resolve().parents[4] / "packages" / "qp-exec" / "src"


def test_lock_is_exclusive_in_process_and_never_deleted(db_path: Path) -> None:
    lock = ExecDbLock.acquire(db_path)
    try:
        with pytest.raises(LockConflictError) as info:
            ExecDbLock.acquire(db_path)
        assert info.value.exit_code == B5_EXIT_CODE
        lock.verify()
    finally:
        lock.release()
    assert lock_path_for(db_path).exists()
    lock.release()  # idempotent
    with ExecDbLock.acquire(db_path) as again:
        assert again.held
    assert lock_path_for(db_path).exists()


def test_lock_conflict_across_processes(db_path: Path) -> None:
    script = textwrap.dedent(
        f"""
        import sys, time
        sys.path.insert(0, {str(SRC)!r})
        from pathlib import Path
        from qp_exec.journal.lock import ExecDbLock
        lock = ExecDbLock.acquire(Path({str(db_path)!r}))
        print("HELD", flush=True)
        sys.stdin.readline()
        lock.release()
        """
    )
    child = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    try:
        assert child.stdout is not None and child.stdout.readline().strip() == "HELD"
        with pytest.raises(LockConflictError, match="another process"):
            ExecDbLock.acquire(db_path)
    finally:
        child.communicate("\n", timeout=10)
    with ExecDbLock.acquire(db_path):
        pass


def test_symlink_lockfile_refused(tmp_path: Path, db_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.write_text("")
    os.symlink(target, lock_path_for(db_path))
    with pytest.raises(LockConflictError, match="symlink"):
        ExecDbLock.acquire(db_path)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows refuses to rename a held lockfile")
def test_replaced_lockfile_detected(db_path: Path) -> None:
    lock = ExecDbLock.acquire(db_path)
    try:
        path = lock_path_for(db_path)
        path.rename(path.with_suffix(".moved"))
        path.write_text("")
        with pytest.raises(LockConflictError, match="identity"):
            lock.verify()
    finally:
        lock.release()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows share-mode semantics only")
def test_held_lockfile_cannot_be_renamed_on_windows(db_path: Path) -> None:
    lock = ExecDbLock.acquire(db_path)
    try:
        path = lock_path_for(db_path)
        with pytest.raises(PermissionError):
            path.rename(path.with_suffix(".moved"))
        assert path.exists()
        lock.verify()
    finally:
        lock.release()


@pytest.mark.parametrize("mismatch", ["inode", "device", "unreadable"])
def test_verify_fails_closed_on_identity_mismatch(
    db_path: Path, monkeypatch: pytest.MonkeyPatch, mismatch: str
) -> None:
    lock = ExecDbLock.acquire(db_path)
    try:
        lock.verify()
        path = lock_path_for(db_path)
        real_stat = os.stat

        def fake_stat(target: Any, *args: Any, **kwargs: Any) -> os.stat_result:
            st = real_stat(target, *args, **kwargs)
            if Path(target) != path:
                return st
            if mismatch == "unreadable":
                raise FileNotFoundError(target)
            fields = list(tuple(st))
            fields[1 if mismatch == "inode" else 2] += 1
            return os.stat_result(fields)

        monkeypatch.setattr(os, "stat", fake_stat)
        with pytest.raises(LockConflictError, match="identity"):
            lock.verify()
        monkeypatch.undo()
        lock.verify()
    finally:
        lock.release()


def test_open_refused_while_locked_and_db_untouched(fresh_db: Path, identity: JournalIdentity) -> None:
    with ExecDbLock.acquire(fresh_db), pytest.raises(LockConflictError):
        Journal.open(fresh_db, identity)
    j = Journal.open(fresh_db, identity)
    try:
        assert j.boot_seq == 1  # the refused attempt did not run a cold start
    finally:
        j.close()


def test_second_journal_refused_while_first_open(journal: Journal, fresh_db: Path, identity: JournalIdentity) -> None:
    with pytest.raises(BootRefusedError):
        Journal.open(fresh_db, identity)
    assert journal.boot_seq == 1


def test_missing_db_never_auto_created(db_path: Path, identity: JournalIdentity) -> None:
    with pytest.raises(DatabaseUnavailableError, match="missing"):
        Journal.open(db_path, identity)
    assert not db_path.exists()


def test_reinitialise_refused(fresh_db: Path, identity: JournalIdentity) -> None:
    with pytest.raises(DatabaseUnavailableError, match="already exists"):
        initialize_database(fresh_db, identity, "20261216")


@pytest.mark.parametrize(
    "other",
    [
        JournalIdentity(ExecDomain("OTHERBROKER", "gw-test", "qpx-test")),
        JournalIdentity(ExecDomain("SIMBROKER", "gw-other", "qpx-test")),
        JournalIdentity(ExecDomain("SIMBROKER", "gw-test", "qpx-other")),
        JournalIdentity(ExecDomain("SIMBROKER", "gw-test", "qpx-test"), db_id="0" * 32),
    ],
)
def test_identity_mismatch_is_b5(fresh_db: Path, other: JournalIdentity) -> None:
    with pytest.raises(IdentityMismatchError) as info:
        Journal.open(fresh_db, other)
    assert info.value.exit_code == B5_EXIT_CODE
    with ExecDbLock.acquire(fresh_db):  # the lock was released on refusal
        pass


def test_hello_ack_gateway_mismatch(journal: Journal) -> None:
    journal.verify_gateway("gw-test")
    with pytest.raises(IdentityMismatchError):
        journal.verify_gateway("gw-evil")


def test_db_id_pinned_identity_accepted(journal: Journal, opener: object) -> None:
    db_id = journal.db_id
    journal.close()
    pinned = JournalIdentity(journal.domain, db_id=db_id)
    j2 = opener(pinned)  # type: ignore[operator]
    assert j2.db_id == db_id and j2.boot_seq == 2


def test_close_and_reopen_durability(journal: Journal, opener: object) -> None:
    from qp_exec.journal.audit import WriteRequest
    from qp_exec.journal.pauses import PauseScope

    res = journal.pause(WriteRequest("rk-pause", "pause", "ACCOUNT:ACC-A"), PauseScope.account("ACC-A"), "ops")
    journal.close()
    assert not journal.faulted
    j2 = opener()  # type: ignore[operator]
    row = j2.conn.execute("SELECT kind, state, pause_ver FROM pauses WHERE pause_id = ?", (res.result["pause_id"],))
    assert row.fetchone() == ("MANUAL", "ACTIVE", 1)
    assert j2.boot_seq == 2
    with pytest.raises(CrossBootReplayError):
        j2.pause(WriteRequest("rk-pause", "pause", "ACCOUNT:ACC-A"), PauseScope.account("ACC-A"), "ops")


def test_journal_closed_handle_rejects_use(journal: Journal) -> None:
    journal.close()
    with pytest.raises(Exception, match="closed"):
        journal.transaction()
