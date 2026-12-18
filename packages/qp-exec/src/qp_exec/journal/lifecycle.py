"""Cold-start matrix, lifecycle write gate and the shutdown state machine (doc/04 §6, doc/02 §9.1 rule 3)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from qp_exec.journal import audit, barriers, long_ops, meta, orders, pauses, strategies
from qp_exec.journal.audit import AuditOutcome, WriteBody, WriteRequest
from qp_exec.journal.canonical import derived_id
from qp_exec.journal.db import UnitOfWork
from qp_exec.journal.errors import ConflictError, LifecycleRejectedError, NotFoundError
from qp_exec.journal.model import DRAINING, RUNNING, STOPPED_CLEAN, STOPPING
from qp_exec.journal.pauses import PauseScope, PauseSpec

CLEAN = "CLEAN"
INTERRUPTED = "INTERRUPTED"
UNCLEAN = "UNCLEAN"

DRAINING_ALLOWED = frozenset({"shutdown", "shutdown_abort", "freeze"})


@dataclass(frozen=True, slots=True)
class ColdStartReport:
    branch: str
    prev_state: str | None
    prev_clean: str | None
    boot_seq: int
    audit_id: int
    interrupted_ops: tuple[str, ...]
    reset_strategies: tuple[str, ...]
    held_accounts: tuple[str, ...]
    added_pause_id: str | None
    aborted_targets: int
    aborted_slices: tuple[int, ...]
    unknown_slices: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class DrainCheck:
    """Callback of a drain double-scan, bound to `(boot_seq, shutdown_attempt)`, plus live Actor predicates."""

    boot_seq: int
    shutdown_attempt: int
    session_unchanged: bool
    mailbox_empty: bool
    since_anomaly_id: int = 0


@dataclass(frozen=True, slots=True)
class DrainOutcome:
    status: str  # DISCARDED | BLOCKED | STOPPING
    blockers: tuple[str, ...] = ()
    audit_id: int | None = None


def classify(prev_state: str | None, prev_clean: str | None) -> str:
    if prev_state == STOPPED_CLEAN and prev_clean == "1":
        return CLEAN
    if prev_state == STOPPING and prev_clean == "0":
        return INTERRUPTED
    return UNCLEAN


def lifecycle_state(conn: sqlite3.Connection) -> str:
    return meta.require(conn, "exec_lifecycle_state")


def _hold_all_accounts(uow: UnitOfWork, branch: str) -> list[str]:
    held: list[str] = []
    for account_id in orders.known_accounts(uow.conn, uow.domain):
        already = any(
            b.reason == "startup" and b.state == "MANUAL_HOLD" and b.scope_level == "ACCOUNT"
            for b in barriers.open_barriers(uow.conn, account_id)
        )
        if not already:
            barriers.open_barrier(
                uow, barriers.BarrierSpec(account_id, "startup", "MANUAL_HOLD", evidence={"cold_start": branch})
            )
        else:
            uow.freeze_gate(account_id, "startup")
        held.append(account_id)
    return held


def cold_start(uow: UnitOfWork) -> ColdStartReport:
    """Single startup transaction executed after open and before serving any request (doc/04 §6.1)."""
    conn = uow.conn
    prev_state = meta.get(conn, "exec_lifecycle_state")
    prev_clean = meta.get(conn, "clean_shutdown")
    prev_boot = meta.require_int(conn, "boot_seq")
    branch = classify(prev_state, prev_clean)
    boot = prev_boot + 1
    uow.boot_seq = boot
    for key, value in (
        ("boot_seq", str(boot)),
        ("shutdown_attempt", "0"),
        ("clean_shutdown", "0"),
        ("exec_lifecycle_state", RUNNING),
    ):
        meta.put(conn, key, value)
    summary: dict[str, object] = {"branch": branch, "prev_state": prev_state, "prev_clean": prev_clean}
    req = WriteRequest(audit.system_key(boot, "cold_start"), "cold_start", "GLOBAL", summary)
    audit_id = audit.append_system(
        conn,
        req,
        AuditOutcome("OK", summary, before_state={"boot_seq": prev_boot}, after_state={"boot_seq": boot}),
        uow.now_us,
    )
    interrupted = long_ops.interrupt_unfinished(uow)
    reset = strategies.reset_running_for_restart(uow, prev_boot, CLEAN if branch == CLEAN else UNCLEAN)
    aborted_targets = orders.abort_active_targets(uow, "EXEC_RESTART")
    aborted, unknown = orders.recover_inflight(uow)
    added: str | None = None
    held: list[str] = []
    if branch != CLEAN:
        kind = "SHUTDOWN" if branch == INTERRUPTED else "EMERGENCY"
        pause, created = pauses.ensure_active(
            uow, PauseSpec(PauseScope.global_(), kind, f"cold_start:{branch}"), audit_id
        )
        added = pause.pause_id if created else None
        held = _hold_all_accounts(uow, branch)
    return ColdStartReport(
        branch=branch,
        prev_state=prev_state,
        prev_clean=prev_clean,
        boot_seq=boot,
        audit_id=audit_id,
        interrupted_ops=tuple(interrupted),
        reset_strategies=tuple(reset),
        held_accounts=tuple(held),
        added_pause_id=added,
        aborted_targets=aborted_targets,
        aborted_slices=tuple(aborted),
        unknown_slices=tuple(unknown),
    )


def assert_write_allowed(conn: sqlite3.Connection, req: WriteRequest) -> None:
    """DRAINING: only shutdown (state-idempotent), current-attempt shutdown_abort and freeze. STOPPING+: nothing."""
    state = lifecycle_state(conn)
    if state in (STOPPING, STOPPED_CLEAN):
        raise LifecycleRejectedError(f"{state}: all write actions are rejected", state)
    if state != DRAINING:
        return
    if req.action not in DRAINING_ALLOWED:
        raise LifecycleRejectedError(f"DRAINING: action {req.action!r} is not allowed", DRAINING)
    if req.action == "shutdown_abort" and req.params.get("shutdown_attempt") != meta.require_int(
        conn, "shutdown_attempt"
    ):
        raise LifecycleRejectedError("shutdown_abort does not match the current shutdown_attempt", DRAINING)


# ----------------------------------------------------------------------------- shutdown bodies


def _ticket(uow: UnitOfWork, operation_id: str, attempt: int) -> dict[str, object]:
    return {"operation_id": operation_id, "boot_seq": uow.boot_seq, "shutdown_attempt": attempt}


def begin_shutdown(uow: UnitOfWork, req: WriteRequest) -> WriteBody:
    """RUNNING -> DRAINING: attempt += 1, long op CANCELLING, global SHUTDOWN pause (new, or reused with ver+1)."""
    conn = uow.conn
    state = lifecycle_state(conn)
    if state == DRAINING:
        op = long_ops.active_shutdown(conn)
        if op is None:
            raise NotFoundError("DRAINING without an active shutdown operation")
        result = _ticket(uow, op.operation_id, meta.require_int(conn, "shutdown_attempt"))
        return WriteBody(AuditOutcome("ALREADY_DRAINING", result, operation_id=op.operation_id))
    if state != RUNNING:
        raise LifecycleRejectedError(f"shutdown not allowed from {state}", state)
    operation_id = derived_id("op", req.request_key)
    spec = long_ops.LongOpSpec(operation_id, req.request_key, long_ops.SHUTDOWN_ACTION, "GLOBAL", "CANCELLING")
    long_ops.ensure_not_busy(conn, spec)
    attempt = meta.require_int(conn, "shutdown_attempt") + 1
    meta.put(conn, "shutdown_attempt", str(attempt))
    meta.put(conn, "exec_lifecycle_state", DRAINING)

    def finalize(u: UnitOfWork, audit_id: int) -> None:
        long_ops.accept(u, spec, audit_id)
        _end_data_maint(u, "SHUTDOWN")
        existing = pauses.find_active(u.conn, PauseScope.global_(), "SHUTDOWN")
        if existing is None:
            pauses.ensure_active(u, PauseSpec(PauseScope.global_(), "SHUTDOWN", "shutdown"), audit_id)
        else:
            pauses.bump(u, existing.pause_id, existing.pause_ver, None)

    outcome = AuditOutcome(
        "ACCEPTED",
        _ticket(uow, operation_id, attempt),
        operation_id=operation_id,
        before_state={"exec_lifecycle_state": RUNNING},
        after_state={"exec_lifecycle_state": DRAINING, "shutdown_attempt": attempt},
    )
    return WriteBody(outcome, finalize)


def _end_data_maint(uow: UnitOfWork, reason: str) -> list[str]:
    """Fail every active qp-data maintenance operation in this transaction (it has no trading side effect, so it must
    never hold up a shutdown drain); each ending is audited."""
    ended: list[str] = []
    for op in long_ops.list_unfinished(uow.conn):
        if op.action != long_ops.DATA_MAINT_ACTION:
            continue
        req = WriteRequest(
            audit.system_key(uow.boot_seq, "data_maint_abort", op.operation_id),
            "data_maint_finish",
            op.scope_key,
            {"state": "FAILED", "reason": reason},
        )
        outcome = AuditOutcome(reason, {"state": "FAILED"}, op.operation_id)
        audit_id = audit.append_system(uow.conn, req, outcome, uow.now_us)
        long_ops.finish(uow, op.operation_id, "FAILED", reason, audit_id)
        ended.append(op.operation_id)
    return ended


def abort_shutdown(uow: UnitOfWork, req: WriteRequest) -> WriteBody:
    """DRAINING -> RUNNING for the current attempt only; the SHUTDOWN pause is kept."""
    conn = uow.conn
    if lifecycle_state(conn) != DRAINING:
        raise LifecycleRejectedError("shutdown_abort is only accepted while DRAINING")
    op = long_ops.active_shutdown(conn)
    if op is None:
        raise NotFoundError("DRAINING without an active shutdown operation")
    meta.put(conn, "exec_lifecycle_state", RUNNING)

    def finalize(u: UnitOfWork, audit_id: int) -> None:
        long_ops.finish(u, op.operation_id, "FAILED", "SHUTDOWN_ABORTED", audit_id)

    return WriteBody(
        AuditOutcome(
            "OK",
            {"operation_id": op.operation_id, "exec_lifecycle_state": RUNNING},
            operation_id=op.operation_id,
            before_state={"exec_lifecycle_state": DRAINING},
            after_state={"exec_lifecycle_state": RUNNING},
        ),
        finalize,
    )


def commit_drain(uow: UnitOfWork, check: DrainCheck) -> DrainOutcome:
    """Serial commit point DRAINING -> STOPPING; stale-attempt callbacks are discarded without any write."""
    conn = uow.conn
    attempt = meta.require_int(conn, "shutdown_attempt")
    if check.boot_seq != uow.boot_seq or check.shutdown_attempt != attempt or lifecycle_state(conn) != DRAINING:
        return DrainOutcome("DISCARDED")
    blockers: list[str] = []
    if not check.session_unchanged:
        blockers.append("session/conn_instance changed")
    if not check.mailbox_empty:
        blockers.append("actor mailbox not empty")
    blockers += orders.drain_blockers(conn, check.since_anomaly_id)
    busy = [op.operation_id for op in long_ops.list_unfinished(conn) if op.action != long_ops.SHUTDOWN_ACTION]
    if busy:
        blockers.append(f"active long operations={len(busy)}")
    if blockers:
        return DrainOutcome("BLOCKED", tuple(blockers))
    op = long_ops.active_shutdown(conn)
    if op is None:
        raise NotFoundError("DRAINING without an active shutdown operation")
    req = WriteRequest(
        audit.system_key(uow.boot_seq, "shutdown_drain_verified", attempt),
        "shutdown_drain_verified",
        "GLOBAL",
        {"shutdown_attempt": attempt},
    )
    audit_id = audit.append_system(
        conn, req, AuditOutcome("OK", {"shutdown_attempt": attempt}, op.operation_id), uow.now_us
    )
    pause, _ = pauses.ensure_active(uow, PauseSpec(PauseScope.global_(), "SHUTDOWN", "shutdown"), audit_id)
    pauses.bump(uow, pause.pause_id, pause.pause_ver, audit_id)
    meta.put(conn, "exec_lifecycle_state", STOPPING)
    long_ops.advance(uow, op.operation_id, "STOPPING")
    return DrainOutcome("STOPPING", (), audit_id)


def finish_clean(uow: UnitOfWork) -> int:
    """STOPPING -> STOPPED_CLEAN with clean_shutdown='1' and the shutdown long op SUCCEEDED (last transaction)."""
    conn = uow.conn
    if lifecycle_state(conn) != STOPPING:
        raise LifecycleRejectedError("clean finish requires STOPPING")
    op = long_ops.active_shutdown(conn)
    req = WriteRequest(audit.system_key(uow.boot_seq, "shutdown_finished"), "shutdown_finished", "GLOBAL", {})
    audit_id = audit.append_system(
        conn, req, AuditOutcome("OK", {}, None if op is None else op.operation_id), uow.now_us
    )
    meta.put(conn, "exec_lifecycle_state", STOPPED_CLEAN)
    meta.put(conn, "clean_shutdown", "1")
    if op is not None:
        long_ops.finish(uow, op.operation_id, "SUCCEEDED", None, audit_id)
    return audit_id


def shutdown_verify(uow: UnitOfWork, pause_id: str, pause_ver: int) -> WriteBody:
    """CLI `shutdown_verify`: after a verified drain double scan, attach this audit as the pause's verify record."""
    pause = pauses.get(uow.conn, pause_id)
    if pause is None:
        raise NotFoundError(f"pause {pause_id} not found")
    if pause.kind not in ("SHUTDOWN", "EMERGENCY"):
        raise ConflictError("shutdown_verify only applies to SHUTDOWN/EMERGENCY pauses", reason="PAUSE_NOT_SHUTDOWN")
    blockers = orders.drain_blockers(uow.conn, 0)
    if blockers:
        raise ConflictError(f"drain predicates not satisfied: {blockers}", reason="DRAIN_NOT_QUIET")

    def finalize(u: UnitOfWork, audit_id: int) -> None:
        pauses.bump(u, pause_id, pause_ver, audit_id)

    return WriteBody(AuditOutcome("OK", {"pause_id": pause_id, "pause_ver": pause_ver + 1}), finalize)
