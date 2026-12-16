"""Append-only `audit_log` with `request_key` idempotency (doc/04 §2.2 table 14, doc/02 §9.1)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from qp_exec.journal.canonical import canonical_json, request_digest, sha256_hex
from qp_exec.journal.errors import CrossBootReplayError, IdempotencyConflictError
from qp_exec.journal.rows import as_int, as_opt_str, as_str, fetch_one

if TYPE_CHECKING:
    from qp_exec.journal.db import UnitOfWork

SYSTEM_USER = "system:exec"
SYSTEM_KEY_PREFIX = "sys:"


@dataclass(frozen=True, slots=True)
class WriteRequest:
    """A control-plane write: the digest `D` is recomputed server-side from these fields.

    External qp-ctl writes carry the CTL canonical envelope and its digest (`ValidatedCtlRequest`); those are
    what `audit_log` stores and what replay compares, so `sha256(params_canonical) == digest` for every external
    row. `target_ref` / `evidence_sha256` stay display-only columns for such rows. Internal system rows keep the
    journal formula.
    """

    request_key: str
    action: str
    scope_key: str
    params: Mapping[str, object] = field(default_factory=dict)
    target_ref: str = ""
    evidence_sha256: str | None = None
    os_user: str = SYSTEM_USER
    peer_pid: int = 0
    ctl_canonical: str | None = None
    ctl_digest: str | None = None

    def __post_init__(self) -> None:
        if not self.request_key or not self.action or not self.scope_key:
            raise ValueError("request_key, action and scope_key must be non-empty")
        if (self.ctl_canonical is None) != (self.ctl_digest is None):
            raise ValueError("ctl_canonical and ctl_digest must be given together")
        if self.ctl_canonical is not None and sha256_hex(self.ctl_canonical) != self.ctl_digest:
            raise ValueError("ctl_digest does not match sha256(ctl_canonical)")

    @property
    def digest(self) -> str:
        if self.ctl_digest is not None:
            return self.ctl_digest
        return request_digest(self.action, self.scope_key, self.target_ref, self.params, self.evidence_sha256)

    @property
    def params_canonical(self) -> str:
        if self.ctl_canonical is not None:
            return self.ctl_canonical
        return canonical_json(dict(self.params))


@dataclass(frozen=True, slots=True)
class AuditOutcome:
    """What gets stored alongside the request: first business response is replayed verbatim on retry."""

    result_code: str
    result: Mapping[str, object] = field(default_factory=dict)
    operation_id: str | None = None
    before_state: Mapping[str, object] | None = None
    after_state: Mapping[str, object] | None = None


@dataclass(frozen=True, slots=True)
class WriteBody:
    """Result of a ctl write body; `finalize(uow, audit_id)` writes rows that FK to the new audit row."""

    outcome: AuditOutcome
    finalize: Callable[[UnitOfWork, int], None] | None = None


@dataclass(frozen=True, slots=True)
class WriteResult:
    audit_id: int
    result_code: str
    result: dict[str, object]
    replayed: bool


@dataclass(frozen=True, slots=True)
class AuditRecord:
    audit_id: int
    request_key: str
    action: str
    digest: str
    operation_id: str | None
    result_code: str
    result_json: str

    @property
    def result(self) -> dict[str, object]:
        value = json.loads(self.result_json)
        return value if isinstance(value, dict) else {"value": value}


def _opt_json(value: Mapping[str, object] | None) -> str | None:
    return None if value is None else canonical_json(dict(value))


def append(conn: sqlite3.Connection, req: WriteRequest, outcome: AuditOutcome, ts_us: int) -> int:
    cur = conn.execute(
        "INSERT INTO audit_log(request_key, action, scope_key, target_ref, params_canonical, digest, operation_id,"
        " os_user, peer_pid, evidence_sha256, before_state_json, after_state_json, result_code, result_json, ts_us)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            req.request_key,
            req.action,
            req.scope_key,
            req.target_ref,
            req.params_canonical,
            req.digest,
            outcome.operation_id,
            req.os_user,
            req.peer_pid,
            req.evidence_sha256,
            _opt_json(outcome.before_state),
            _opt_json(outcome.after_state),
            outcome.result_code,
            canonical_json(dict(outcome.result)),
            ts_us,
        ),
    )
    rowid = cur.lastrowid
    if rowid is None:
        raise sqlite3.DatabaseError("audit_log insert returned no rowid")
    return rowid


def lookup(conn: sqlite3.Connection, request_key: str) -> AuditRecord | None:
    row = fetch_one(
        conn,
        "SELECT audit_id, request_key, action, digest, operation_id, result_code, result_json"
        " FROM audit_log WHERE request_key = ?",
        (request_key,),
    )
    if row is None:
        return None
    return AuditRecord(
        audit_id=as_int(row[0]),
        request_key=as_str(row[1]),
        action=as_str(row[2]),
        digest=as_str(row[3]),
        operation_id=as_opt_str(row[4]),
        result_code=as_str(row[5]),
        result_json=as_str(row[6]),
    )


def check_replay(conn: sqlite3.Connection, req: WriteRequest) -> AuditRecord | None:
    """Same key + same `D` -> first record (replay); same key + different `D` -> E_CONFLICT; new key -> None."""
    record = lookup(conn, req.request_key)
    if record is None:
        return None
    if record.digest != req.digest:
        raise IdempotencyConflictError(f"request_key {req.request_key!r} reused with a different digest")
    return record


def same_boot_replay(conn: sqlite3.Connection, req: WriteRequest, boot_audit_id: int) -> AuditRecord | None:
    """`check_replay` plus the boot fence: a record older than this boot's cold-start audit row is never replayed.

    Shared by `Journal.execute` and the post-failure re-check so both decide exactly alike.
    """
    record = check_replay(conn, req)
    if record is not None and record.audit_id < boot_audit_id:
        raise CrossBootReplayError(f"request_key {req.request_key!r} belongs to an earlier boot_seq")
    return record


def system_key(boot_seq: int, *parts: object) -> str:
    """Deterministic system request key `sys:<boot_seq>:...`."""
    return SYSTEM_KEY_PREFIX + ":".join([str(boot_seq), *(str(p) for p in parts)])


def append_system(conn: sqlite3.Connection, req: WriteRequest, outcome: AuditOutcome, ts_us: int) -> int:
    """System audit (e.g. cold_start, shutdown_drain_verified): idempotent on its deterministic key."""
    existing = check_replay(conn, req)
    if existing is not None:
        return existing.audit_id
    return append(conn, req, outcome, ts_us)
