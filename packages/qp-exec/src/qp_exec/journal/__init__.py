"""qp_exec.journal — SQLite WAL v1 persistence, lifecycle lock, cold start and repositories (doc/04).

Pure standard library (`sqlite3` + OS file locks); the lowest layer of `qp_exec` (R7), importing no other
`qp_exec` subpackage.
"""

from qp_exec.journal.audit import AuditOutcome, WriteBody, WriteRequest, WriteResult
from qp_exec.journal.errors import (
    B5_EXIT_CODE,
    BootPreflightError,
    BootRefusedError,
    BusyError,
    ConflictError,
    DatabaseUnavailableError,
    IdempotencyConflictError,
    IdentityMismatchError,
    JournalError,
    JournalFaultError,
    LifecycleRejectedError,
    LockConflictError,
    SchemaMismatchError,
    StaleVersionError,
)
from qp_exec.journal.journal import Journal, initialize_database
from qp_exec.journal.lifecycle import ColdStartReport, DrainCheck, DrainOutcome
from qp_exec.journal.lock import ExecDbLock, lock_path_for
from qp_exec.journal.model import ExecDomain, JournalIdentity
from qp_exec.journal.pauses import PauseScope
from qp_exec.journal.schema import EXPECTED_TABLES, EXPECTED_TRIGGERS, SCHEMA_VERSION

__all__ = [
    "B5_EXIT_CODE",
    "EXPECTED_TABLES",
    "EXPECTED_TRIGGERS",
    "SCHEMA_VERSION",
    "AuditOutcome",
    "BootPreflightError",
    "BootRefusedError",
    "BusyError",
    "ColdStartReport",
    "ConflictError",
    "DatabaseUnavailableError",
    "DrainCheck",
    "DrainOutcome",
    "ExecDbLock",
    "ExecDomain",
    "IdempotencyConflictError",
    "IdentityMismatchError",
    "Journal",
    "JournalError",
    "JournalFaultError",
    "JournalIdentity",
    "LifecycleRejectedError",
    "LockConflictError",
    "PauseScope",
    "SchemaMismatchError",
    "StaleVersionError",
    "WriteBody",
    "WriteRequest",
    "WriteResult",
    "initialize_database",
    "lock_path_for",
]
