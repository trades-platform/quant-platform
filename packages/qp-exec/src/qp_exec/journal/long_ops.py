"""Long operations state table (doc/04 §2.2 table 16; doc/02 §9.1 rule 4)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from qp_exec.journal.db import UnitOfWork
from qp_exec.journal.errors import BusyError, InvalidTransitionError, NotFoundError
from qp_exec.journal.rows import as_int, as_opt_int, as_opt_str, as_str, fetch_all, fetch_one

ACTIVE_STATES = ("ACCEPTED", "RUNNING")
TERMINAL_STATES = ("SUCCEEDED", "FAILED", "TIMED_OUT", "INTERRUPTED")
SHUTDOWN_ACTION = "shutdown"
DATA_MAINT_ACTION = "data_maint"


@dataclass(frozen=True, slots=True)
class LongOpSpec:
    operation_id: str
    request_key: str
    action: str
    scope_key: str
    phase: str
    strategy_id: str | None = None


@dataclass(frozen=True, slots=True)
class LongOp:
    operation_id: str
    request_key: str
    action: str
    strategy_id: str | None
    scope_key: str
    boot_seq: int
    phase: str
    state: str
    reason: str | None
    accept_audit_id: int
    finish_audit_id: int | None


_SELECT = (
    "SELECT operation_id, request_key, action, strategy_id, scope_key, boot_seq, phase, state, reason,"
    " accept_audit_id, finish_audit_id FROM long_operations "
)


def _row(r: tuple[object, ...]) -> LongOp:
    return LongOp(
        operation_id=as_str(r[0]),
        request_key=as_str(r[1]),
        action=as_str(r[2]),
        strategy_id=as_opt_str(r[3]),
        scope_key=as_str(r[4]),
        boot_seq=as_int(r[5]),
        phase=as_str(r[6]),
        state=as_str(r[7]),
        reason=as_opt_str(r[8]),
        accept_audit_id=as_int(r[9]),
        finish_audit_id=as_opt_int(r[10]),
    )


def get(conn: sqlite3.Connection, operation_id: str) -> LongOp | None:
    row = fetch_one(conn, _SELECT + "WHERE operation_id = ?", (operation_id,))
    return None if row is None else _row(row)


def active_for_strategy(conn: sqlite3.Connection, strategy_id: str) -> LongOp | None:
    row = fetch_one(conn, _SELECT + "WHERE strategy_id = ? AND state IN ('ACCEPTED','RUNNING')", (strategy_id,))
    return None if row is None else _row(row)


def active_shutdown(conn: sqlite3.Connection) -> LongOp | None:
    row = fetch_one(conn, _SELECT + "WHERE action = 'shutdown' AND state IN ('ACCEPTED','RUNNING')")
    return None if row is None else _row(row)


def active_data_maint(conn: sqlite3.Connection) -> LongOp | None:
    """The single active qp-data maintenance operation, if any."""
    return next((op for op in list_unfinished(conn) if op.action == DATA_MAINT_ACTION), None)


def list_unfinished(conn: sqlite3.Connection) -> list[LongOp]:
    return [_row(r) for r in fetch_all(conn, _SELECT + "WHERE state IN ('ACCEPTED','RUNNING') ORDER BY created_us")]


def ensure_not_busy(conn: sqlite3.Connection, spec: LongOpSpec) -> None:
    """E_BUSY when the strategy (or the single shutdown slot) already has an active long operation."""
    if spec.strategy_id is not None:
        busy = active_for_strategy(conn, spec.strategy_id)
        if busy is not None:
            raise BusyError(f"strategy {spec.strategy_id} busy with {busy.action}", busy.operation_id)
    if spec.action == SHUTDOWN_ACTION:
        busy = active_shutdown(conn)
        if busy is not None:
            raise BusyError("shutdown already in progress", busy.operation_id)
    if spec.action == DATA_MAINT_ACTION:
        busy = active_data_maint(conn)
        if busy is not None:
            raise BusyError("a qp-data maintenance operation is already active", busy.operation_id)


def accept(uow: UnitOfWork, spec: LongOpSpec, accept_audit_id: int) -> LongOp:
    """Insert an ACCEPTED long operation; must run after its acceptance `audit_log` row (FK on request_key)."""
    ensure_not_busy(uow.conn, spec)
    uow.conn.execute(
        "INSERT INTO long_operations(operation_id, request_key, action, strategy_id, scope_key, boot_seq, phase, state,"
        " accept_audit_id, created_us, updated_us) VALUES (?,?,?,?,?,?,?,'ACCEPTED',?,?,?)",
        (
            spec.operation_id,
            spec.request_key,
            spec.action,
            spec.strategy_id,
            spec.scope_key,
            uow.boot_seq,
            spec.phase,
            accept_audit_id,
            uow.now_us,
            uow.now_us,
        ),
    )
    op = get(uow.conn, spec.operation_id)
    if op is None:
        raise NotFoundError(spec.operation_id)
    return op


def _require_active(conn: sqlite3.Connection, operation_id: str) -> LongOp:
    op = get(conn, operation_id)
    if op is None:
        raise NotFoundError(f"long operation {operation_id} not found")
    if op.state not in ACTIVE_STATES:
        raise InvalidTransitionError(f"long operation {operation_id} already {op.state}")
    return op


def advance(uow: UnitOfWork, operation_id: str, phase: str) -> None:
    _require_active(uow.conn, operation_id)
    uow.conn.execute(
        "UPDATE long_operations SET phase = ?, state = 'RUNNING', updated_us = ? WHERE operation_id = ?",
        (phase, uow.now_us, operation_id),
    )


def finish(uow: UnitOfWork, operation_id: str, state: str, reason: str | None, finish_audit_id: int) -> None:
    if state not in TERMINAL_STATES:
        raise ValueError(f"{state!r} is not a terminal long-operation state")
    _require_active(uow.conn, operation_id)
    uow.conn.execute(
        "UPDATE long_operations SET state = ?, reason = ?, finish_audit_id = ?, updated_us = ?, finished_us = ?"
        " WHERE operation_id = ?",
        (state, reason, finish_audit_id, uow.now_us, uow.now_us, operation_id),
    )


def interrupt_unfinished(uow: UnitOfWork) -> list[str]:
    """Startup: every leftover ACCEPTED/RUNNING row becomes INTERRUPTED(EXEC_RESTART); never resumed."""
    ids = [op.operation_id for op in list_unfinished(uow.conn)]
    uow.conn.execute(
        "UPDATE long_operations SET state = 'INTERRUPTED', reason = 'EXEC_RESTART', updated_us = ?, finished_us = ?"
        " WHERE state IN ('ACCEPTED','RUNNING')",
        (uow.now_us, uow.now_us),
    )
    return ids
