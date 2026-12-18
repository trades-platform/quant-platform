"""Journal error taxonomy (doc/04 §1, §6; doc/02 §9.1 write semantics)."""

from __future__ import annotations

from collections.abc import Mapping

# Dedicated "refuse to boot" exit code for B5 (lock conflict / DB damage / identity mismatch).
# Chosen as sysexits EX_CONFIG so it never collides with Python's 1/2 or signal-derived codes.
B5_EXIT_CODE = 78


class JournalError(Exception):
    """Base class for every journal-raised error."""


class BootRefusedError(JournalError):
    """B5: qp-exec must refuse to start (never delete or replace the lock, never degrade)."""

    exit_code = B5_EXIT_CODE


class LockConflictError(BootRefusedError):
    """The `<exec_db>.lock` exclusive lock is held by someone else (or is not a plain local file)."""


class SchemaMismatchError(BootRefusedError):
    """`user_version` or the structural schema fingerprint differs from the authoritative v1 DDL."""


class DatabaseUnavailableError(BootRefusedError):
    """Business DB missing or damaged; an empty DB is never auto-created for production use."""


class IdentityMismatchError(BootRefusedError):
    """`exec_meta` identity (broker/gateway/exec_identity/db_id) differs from configuration or hello_ack."""


class BootPreflightError(BootRefusedError):
    """A read-only boot preflight refused the start before cold start touched `exec_meta`.

    Raised from `Journal.open(boot_preflight=...)` after identity verification and before any write transaction,
    so `boot_seq`, `clean_shutdown` and `exec_lifecycle_state` stay exactly as the previous run left them.
    """

    def __init__(self, code: str, message: str = "", *, details: tuple[Mapping[str, object], ...] = ()) -> None:
        super().__init__(message or code)
        self.code = code
        self.details = details


class JournalFaultError(JournalError):
    """A `sqlite3.Error`/`OSError` hit a write transaction; all account gates must be FROZEN."""


class CorruptRowError(JournalError):
    """A persisted value has an unexpected type or shape."""


class ConflictError(JournalError):
    """E_CONFLICT: CAS / re-check failure or request_key reuse with a different digest.

    `reason` is the fixed short code surfaced to qp-ctl clients (e.g. `PAUSE_NOT_ACTIVE`).
    """

    code = "E_CONFLICT"
    default_reason = "CONFLICT"

    def __init__(self, message: str = "", *, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason: str = reason or self.default_reason


class IdempotencyConflictError(ConflictError):
    """Same `request_key`, different canonical digest `D`."""

    default_reason = "REQUEST_KEY_DIGEST_MISMATCH"


class CrossBootReplayError(ConflictError):
    """A `request_key` recorded in an earlier `boot_seq` is never replayed (stale client context)."""

    code = "E_STALE_CONTEXT"
    default_reason = "REQUEST_KEY_PRIOR_BOOT"


class StaleVersionError(ConflictError):
    """Exact-version CAS (pause_ver / state_ver / desired_ver / generation) did not match."""

    default_reason = "VERSION_MISMATCH"


class BusyError(JournalError):
    """E_BUSY: another long operation is already active for the same scope."""

    code = "E_BUSY"

    def __init__(self, message: str, operation_id: str) -> None:
        super().__init__(message)
        self.operation_id = operation_id


class LifecycleRejectedError(JournalError):
    """Write rejected by the lifecycle gate (DRAINING allow-list, or STOPPING and later)."""

    code = "E_LIFECYCLE"

    def __init__(self, message: str = "", state: str | None = None) -> None:
        super().__init__(message)
        self.state: str | None = state


class NotFoundError(JournalError):
    """Referenced row does not exist."""


class InvalidTransitionError(JournalError):
    """Requested state-machine transition is not permitted from the current state."""


class InterlockConflictError(JournalError):
    """Opposite-direction in-flight order for the same entity and symbol."""


class ProjectionConflictError(JournalError):
    """Same `gateway_version` with different content, or same inbox key with different payload (FROZEN)."""
