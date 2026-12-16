"""WAL connections and the two-phase `UnitOfWork` (doc/04 §1.2-§1.3, §1.5)."""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from qp_exec.journal.errors import DatabaseUnavailableError, JournalError, JournalFaultError, ProjectionConflictError
from qp_exec.journal.model import ExecDomain
from qp_exec.journal.rows import as_int, as_str, fetch_one

BUSY_TIMEOUT_MS = 5000
SYNCHRONOUS_FULL = 2

Clock = Callable[[], int]
FaultHandler = Callable[[BaseException], None]
GateListener = Callable[[str, str], None]
PostCommitErrorHandler = Callable[[BaseException], None]


def _uri(path: Path, mode: str) -> str:
    return f"{path.resolve().as_uri()}?mode={mode}"


def _pragma_value(conn: sqlite3.Connection, sql: str) -> object:
    row = fetch_one(conn, sql)
    return None if row is None else row[0]


def open_writer(path: Path, *, create: bool = False) -> sqlite3.Connection:
    """Single writer connection: WAL, synchronous=FULL, foreign_keys=ON, busy_timeout=5000, temp_store=MEMORY."""
    try:
        conn = sqlite3.connect(
            _uri(path, "rwc" if create else "rw"),
            uri=True,
            isolation_level=None,
            timeout=BUSY_TIMEOUT_MS / 1000,
        )
    except sqlite3.Error as exc:
        raise DatabaseUnavailableError(f"cannot open exec DB {path}: {exc}") from exc
    try:
        mode = as_str(_pragma_value(conn, "PRAGMA journal_mode = WAL"))
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA temp_store = MEMORY")
        sync = as_int(_pragma_value(conn, "PRAGMA synchronous"))
        fks = as_int(_pragma_value(conn, "PRAGMA foreign_keys"))
    except (sqlite3.Error, JournalError) as exc:
        conn.close()
        raise DatabaseUnavailableError(f"exec DB {path} rejected connection PRAGMAs: {exc}") from exc
    if mode.lower() != "wal" or sync != SYNCHRONOUS_FULL or fks != 1:
        conn.close()
        raise DatabaseUnavailableError(f"exec DB {path} PRAGMA mismatch: journal_mode={mode} sync={sync} fk={fks}")
    return conn


def open_reader(path: Path, *, timeout_ms: int = 1000) -> sqlite3.Connection:
    """Independent read-only connection (`mode=ro` + `query_only=ON`, bounded busy timeout)."""
    if timeout_ms <= 0 or timeout_ms > BUSY_TIMEOUT_MS:
        raise ValueError("reader timeout must be within (0, 5000] ms")
    try:
        conn = sqlite3.connect(_uri(path, "ro"), uri=True, isolation_level=None, timeout=timeout_ms / 1000)
        conn.execute("PRAGMA query_only = ON")
        conn.execute(f"PRAGMA busy_timeout = {int(timeout_ms)}")
    except sqlite3.Error as exc:
        raise DatabaseUnavailableError(f"cannot open read-only exec DB {path}: {exc}") from exc
    return conn


@dataclass(slots=True)
class UnitOfWork:
    """One short `BEGIN IMMEDIATE` write transaction; no awaits or network I/O may happen inside it."""

    conn: sqlite3.Connection
    now_us: int
    domain: ExecDomain
    boot_seq: int
    _after_commit: list[Callable[[], None]] = field(default_factory=list)
    frozen: list[tuple[str, str]] = field(default_factory=list)

    def after_commit(self, fn: Callable[[], None]) -> None:
        """Queue an in-memory projection update / network send that runs only after COMMIT succeeds."""
        self._after_commit.append(fn)

    def freeze_gate(self, account_id: str, reason: str) -> None:
        """Record that this commit closes the account's new-order gate (published right after COMMIT)."""
        self.frozen.append((account_id, reason))


class TxManager:
    """Serial write-transaction runner; any `sqlite3.Error`/`OSError` triggers the fault handler (FROZEN)."""

    def __init__(  # noqa: PLR0913 - two optional post-commit listeners next to the fault handler
        self,
        conn: sqlite3.Connection,
        clock: Clock,
        domain: ExecDomain,
        on_fault: FaultHandler,
        *,
        on_gate_frozen: GateListener | None = None,
        on_post_commit_error: PostCommitErrorHandler | None = None,
    ) -> None:
        self._conn = conn
        self._clock = clock
        self._domain = domain
        self._on_fault = on_fault
        self._on_gate_frozen = on_gate_frozen
        self._on_post_commit_error = on_post_commit_error
        self.boot_seq = 0
        self.faulted = False
        self.post_commit_errors = 0

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    @property
    def domain(self) -> ExecDomain:
        return self._domain

    def _fault(self, exc: BaseException) -> JournalFaultError:
        self.faulted = True
        self._on_fault(exc)
        return JournalFaultError(f"journal write failed; all account gates must freeze: {exc}")

    def _rollback(self) -> None:
        if self._conn.in_transaction:
            try:
                self._conn.execute("ROLLBACK")
            except sqlite3.Error:
                return

    @contextmanager
    def transaction(self) -> Iterator[UnitOfWork]:
        if self._conn.in_transaction:
            raise JournalError("nested journal transactions are not allowed")
        try:
            self._conn.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as exc:
            raise self._fault(exc) from exc
        uow = UnitOfWork(self._conn, self._clock(), self._domain, self.boot_seq)
        try:
            yield uow
            self._conn.execute("COMMIT")
        except (sqlite3.Error, OSError) as exc:
            self._rollback()
            raise self._fault(exc) from exc
        except ProjectionConflictError:
            # Conflicting replays are fail-closed: the freeze is published even though the write rolled back.
            self._rollback()
            try:
                self._publish_freezes(uow)
            except Exception as pub_exc:
                self._fault(pub_exc)
            raise
        except BaseException:
            self._rollback()
            raise
        self._post_commit(uow)

    def _post_commit(self, uow: UnitOfWork) -> None:
        """The transaction is committed: nothing here may raise back into the caller (doc/04 §1.3).

        A failed gate-freeze publication leaves the in-memory gates untrustworthy, so it faults (fail-closed);
        a failed `after_commit` callback is only reported and never skips the remaining callbacks.
        """
        try:
            self._publish_freezes(uow)
        except Exception as exc:
            self._fault(exc)
        for fn in uow._after_commit:
            try:
                fn()
            except Exception as exc:
                self.post_commit_errors += 1
                if self._on_post_commit_error is not None:
                    with contextlib.suppress(Exception):
                        self._on_post_commit_error(exc)

    def _publish_freezes(self, uow: UnitOfWork) -> None:
        if self._on_gate_frozen is not None:
            failure: Exception | None = None
            for account_id, reason in uow.frozen:
                try:
                    self._on_gate_frozen(account_id, reason)
                except Exception as exc:
                    failure = failure or exc
            if failure is not None:
                raise failure
