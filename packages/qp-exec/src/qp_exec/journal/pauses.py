"""Persistent four-scope pauses with exact-version CAS (doc/04 §2.2 table 15, §6)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from qp_exec.journal.canonical import derived_id
from qp_exec.journal.db import UnitOfWork
from qp_exec.journal.errors import ConflictError, NotFoundError, StaleVersionError
from qp_exec.journal.rows import as_int, as_opt_int, as_str, fetch_all, fetch_one

KINDS = ("MANUAL", "SHUTDOWN", "EMERGENCY")
_SELECT = (
    "SELECT pause_id, scope_type, scope_key, kind, pause_ver, state, reason, created_audit_id, verify_audit_id"
    " FROM pauses "
)


@dataclass(frozen=True, slots=True)
class PauseScope:
    scope_type: str
    scope_key: str

    @classmethod
    def global_(cls) -> PauseScope:
        return cls("GLOBAL", "GLOBAL")

    @classmethod
    def account(cls, account_id: str) -> PauseScope:
        return cls("ACCOUNT", f"ACCOUNT:{account_id}")

    @classmethod
    def strategy(cls, strategy_id: str) -> PauseScope:
        return cls("STRATEGY", f"STRATEGY:{strategy_id}")

    @classmethod
    def book(cls, strategy_id: str, book_id: str) -> PauseScope:
        return cls("BOOK", f"BOOK:{strategy_id}:{book_id}")


@dataclass(frozen=True, slots=True)
class PauseSpec:
    scope: PauseScope
    kind: str
    reason: str
    pause_id: str | None = None  # None: derived from (scope, kind, created_audit_id)


@dataclass(frozen=True, slots=True)
class Pause:
    pause_id: str
    scope: PauseScope
    kind: str
    pause_ver: int
    state: str
    reason: str
    created_audit_id: int
    verify_audit_id: int | None


def _row(row: tuple[object, ...]) -> Pause:
    return Pause(
        pause_id=as_str(row[0]),
        scope=PauseScope(as_str(row[1]), as_str(row[2])),
        kind=as_str(row[3]),
        pause_ver=as_int(row[4]),
        state=as_str(row[5]),
        reason=as_str(row[6]),
        created_audit_id=as_int(row[7]),
        verify_audit_id=as_opt_int(row[8]),
    )


def get(conn: sqlite3.Connection, pause_id: str) -> Pause | None:
    row = fetch_one(conn, _SELECT + "WHERE pause_id = ?", (pause_id,))
    return None if row is None else _row(row)


def find_active(conn: sqlite3.Connection, scope: PauseScope, kind: str) -> Pause | None:
    row = fetch_one(
        conn,
        _SELECT + "WHERE scope_type = ? AND scope_key = ? AND kind = ? AND state = 'ACTIVE'",
        (scope.scope_type, scope.scope_key, kind),
    )
    return None if row is None else _row(row)


def list_active(conn: sqlite3.Connection) -> list[Pause]:
    rows = fetch_all(conn, _SELECT + "WHERE state = 'ACTIVE' ORDER BY created_us, pause_id")
    return [_row(r) for r in rows]


def active_hits(
    conn: sqlite3.Connection,
    *,
    account_id: str | None = None,
    strategy_id: str | None = None,
    book_id: str | None = None,
) -> list[Pause]:
    """Active pauses that block the given account / strategy / book (GLOBAL always applies)."""
    keys = ["GLOBAL"]
    if account_id is not None:
        keys.append(PauseScope.account(account_id).scope_key)
    if strategy_id is not None:
        keys.append(PauseScope.strategy(strategy_id).scope_key)
        if book_id is not None:
            keys.append(PauseScope.book(strategy_id, book_id).scope_key)
    return [p for p in list_active(conn) if p.scope.scope_key in keys]


def ensure_active(uow: UnitOfWork, spec: PauseSpec, audit_id: int) -> tuple[Pause, bool]:
    """Return the existing ACTIVE pause for (scope, kind) or create one; second item tells whether it was created."""
    if spec.kind not in KINDS:
        raise ValueError(f"unknown pause kind {spec.kind!r}")
    scope = spec.scope
    existing = find_active(uow.conn, scope, spec.kind)
    if existing is not None:
        return existing, False
    pause_id = spec.pause_id or derived_id("pz", f"{scope.scope_key}|{spec.kind}|{audit_id}")
    uow.conn.execute(
        "INSERT INTO pauses(pause_id, scope_type, scope_key, kind, pause_ver, state, reason, created_audit_id,"
        " created_us) VALUES (?,?,?,?,1,'ACTIVE',?,?,?)",
        (pause_id, scope.scope_type, scope.scope_key, spec.kind, spec.reason, audit_id, uow.now_us),
    )
    created = get(uow.conn, pause_id)
    if created is None:
        raise NotFoundError(pause_id)
    return created, True


def _require(conn: sqlite3.Connection, pause_id: str, pause_ver: int) -> Pause:
    pause = get(conn, pause_id)
    if pause is None:
        raise NotFoundError(f"pause {pause_id} not found")
    if pause.state != "ACTIVE":
        raise ConflictError(f"pause {pause_id} is already {pause.state}", reason="PAUSE_NOT_ACTIVE")
    if pause.pause_ver != pause_ver:
        raise StaleVersionError(f"pause {pause_id} pause_ver {pause.pause_ver} != expected {pause_ver}")
    return pause


def bump(uow: UnitOfWork, pause_id: str, pause_ver: int, verify_audit_id: int | None) -> int:
    """Strictly increase `pause_ver` and (re)set `verify_audit_id` (NULL on shutdown reuse)."""
    _require(uow.conn, pause_id, pause_ver)
    uow.conn.execute(
        "UPDATE pauses SET pause_ver = pause_ver + 1, verify_audit_id = ? WHERE pause_id = ?",
        (verify_audit_id, pause_id),
    )
    return pause_ver + 1


def release(uow: UnitOfWork, pause_id: str, pause_ver: int, require_kind: str) -> Pause:
    """Exact `(pause_id, pause_ver)` resume; the DB kind must equal `require_kind`.

    SHUTDOWN / EMERGENCY pauses additionally need a recorded `verify_audit_id` (CLI `shutdown_verify`).
    """
    pause = get(uow.conn, pause_id)
    if pause is None:
        raise NotFoundError(f"pause {pause_id} not found")
    # fixed order: kind / state (E_CONFLICT short codes) before the exact version (VERSION_MISMATCH)
    if pause.state != "ACTIVE":
        raise ConflictError(f"pause {pause_id} is already {pause.state}", reason="PAUSE_NOT_ACTIVE")
    if pause.kind != require_kind:
        reason = "PAUSE_NOT_MANUAL" if require_kind == "MANUAL" else "PAUSE_KIND_MISMATCH"
        raise ConflictError(f"pause {pause_id} kind is {pause.kind}, not {require_kind}", reason=reason)
    _require(uow.conn, pause_id, pause_ver)
    if pause.kind != "MANUAL" and pause.verify_audit_id is None:
        raise ConflictError(
            f"{pause.kind} pause {pause_id} has no verify_audit_id; run shutdown_verify first",
            reason="PAUSE_NOT_VERIFIED",
        )
    uow.conn.execute(
        "UPDATE pauses SET state = 'RELEASED', pause_ver = pause_ver + 1, released_us = ? WHERE pause_id = ?",
        (uow.now_us, pause_id),
    )
    released = get(uow.conn, pause_id)
    if released is None:
        raise NotFoundError(pause_id)
    return released
