"""Recovery / freeze barriers, the 5 atomic re-checks before VERIFIED, and manual baselines (doc/04 §4-§5)."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field

from qp_exec.journal.canonical import canonical_json
from qp_exec.journal.db import UnitOfWork
from qp_exec.journal.errors import ConflictError, InvalidTransitionError, NotFoundError, StaleVersionError
from qp_exec.journal.model import ExecDomain
from qp_exec.journal.rows import as_int, as_opt_int, as_opt_str, as_str, fetch_all, fetch_one, scalar_int

REASONS = (
    "startup",
    "SERVER_RESYNC",
    "VISIBILITY_CHANGED",
    "reconnect_gap",
    "unknown_order",
    "external_diff",
    "monitor_freeze",
    "manual",
)
RESYNC_REASONS = ("SERVER_RESYNC", "VISIBILITY_CHANGED")
PENDING_CANCEL_STATES = ("QUEUED", "SENT", "NOT_SENT_RETRY", "UNKNOWN")

# Automatic scan progression; VERIFIED only through `verify`, MANUAL_HOLD only closes through manual paths.
_TRANSITIONS: dict[str, frozenset[str]] = {
    "OPEN": frozenset({"SCANNED_1", "MANUAL_HOLD", "FAILED"}),
    "SCANNED_1": frozenset({"SCANNED_STABLE", "OPEN", "MANUAL_HOLD", "FAILED"}),
    "SCANNED_STABLE": frozenset({"VIEW_CHECKED", "OPEN", "MANUAL_HOLD", "FAILED"}),
    "VIEW_CHECKED": frozenset({"OPEN", "MANUAL_HOLD", "FAILED"}),
    "FAILED": frozenset({"OPEN", "MANUAL_HOLD"}),
    "MANUAL_HOLD": frozenset(),
    "VERIFIED": frozenset(),
}


@dataclass(frozen=True, slots=True)
class BarrierSpec:
    account_id: str
    reason: str
    state: str = "OPEN"
    scope_level: str = "ACCOUNT"
    symbol: str | None = None
    next_seq: int | None = None
    segment: int | None = None  # None: the account's current watermark segment (0 if uninitialised)
    epoch: str | None = None
    broker_session_gen: str = ""
    evidence: Mapping[str, object] | None = None


@dataclass(frozen=True, slots=True)
class Barrier:
    barrier_id: int
    domain: ExecDomain
    segment: int
    epoch: str | None
    account_id: str
    scope_level: str
    symbol: str | None
    reason: str
    next_seq: int | None
    state: str
    state_ver: int
    baseline_id: str | None


@dataclass(frozen=True, slots=True)
class LiveView:
    """In-memory facts the Actor supplies at commit time (session, readiness, mailbox, freeze queue)."""

    session_gen: str
    conn_instance: str
    readiness: str
    gate_state_ver: int
    actor_pending_inputs: int = 0
    pending_freeze_requests: int = 0


@dataclass(frozen=True, slots=True)
class ScanBaseline:
    """Snapshot taken at the start of the last stable double scan; compared in the 5 re-checks."""

    barrier_id: int
    account_id: str
    segment: int
    inbox_max_seq: int
    max_anomaly_id: int
    session_gen: str
    conn_instance: str
    gate_state_ver: int


@dataclass(frozen=True, slots=True)
class VerifyRequest:
    barrier_id: int
    expected_state_ver: int
    baseline: ScanBaseline
    live: LiveView
    evidence_covered_seq: int
    verified_by_actor: str = "system:exec"
    evidence: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ManualEvidence:
    baseline_id: str
    t_e: int
    p_e: int
    evidence_sha256: str
    evidence_ref: str
    operator: str


@dataclass(frozen=True, slots=True)
class ManualCloseRequest:
    barrier_id: int
    expected_state_ver: int
    baseline: ScanBaseline
    live: LiveView
    evidence: ManualEvidence


@dataclass(frozen=True, slots=True)
class VerifyOutcome:
    verified: bool
    failures: tuple[str, ...] = ()
    state_ver: int = 0
    covered_seq: int | None = None


_SELECT = (
    "SELECT barrier_id, broker_id, gateway_id, exec_identity, segment, epoch, account_id, scope_level, symbol,"
    " reason, next_seq, state, state_ver, baseline_id FROM resync_barriers "
)


def _row(r: tuple[object, ...]) -> Barrier:
    return Barrier(
        barrier_id=as_int(r[0]),
        domain=ExecDomain(as_str(r[1]), as_str(r[2]), as_str(r[3])),
        segment=as_int(r[4]),
        epoch=as_opt_str(r[5]),
        account_id=as_str(r[6]),
        scope_level=as_str(r[7]),
        symbol=as_opt_str(r[8]),
        reason=as_str(r[9]),
        next_seq=as_opt_int(r[10]),
        state=as_str(r[11]),
        state_ver=as_int(r[12]),
        baseline_id=as_opt_str(r[13]),
    )


def get(conn: sqlite3.Connection, barrier_id: int) -> Barrier | None:
    row = fetch_one(conn, _SELECT + "WHERE barrier_id = ?", (barrier_id,))
    return None if row is None else _row(row)


def open_barriers(conn: sqlite3.Connection, account_id: str | None = None) -> list[Barrier]:
    if account_id is None:
        rows = fetch_all(conn, _SELECT + "WHERE state != 'VERIFIED' ORDER BY barrier_id")
    else:
        rows = fetch_all(
            conn, _SELECT + "WHERE state != 'VERIFIED' AND account_id = ? ORDER BY barrier_id", (account_id,)
        )
    return [_row(r) for r in rows]


def has_open_account_barrier(conn: sqlite3.Connection, account_id: str) -> bool:
    return any(b.scope_level == "ACCOUNT" for b in open_barriers(conn, account_id))


def current_segment(conn: sqlite3.Connection, domain: ExecDomain, account_id: str) -> int:
    row = fetch_one(
        conn,
        "SELECT MAX(segment) FROM stream_watermarks WHERE broker_id = ? AND gateway_id = ? AND exec_identity = ?"
        " AND account_id = ?",
        (*domain.as_tuple(), account_id),
    )
    seg = None if row is None else as_opt_int(row[0])
    return 0 if seg is None else seg


def open_barrier(uow: UnitOfWork, spec: BarrierSpec) -> int:
    """Insert a barrier (OPEN / MANUAL_HOLD) and close the account gate after commit."""
    if spec.reason not in REASONS:
        raise ValueError(f"unknown barrier reason {spec.reason!r}")
    if spec.state not in ("OPEN", "MANUAL_HOLD"):
        raise ValueError("new barriers start as OPEN or MANUAL_HOLD")
    segment = current_segment(uow.conn, uow.domain, spec.account_id) if spec.segment is None else spec.segment
    cur = uow.conn.execute(
        "INSERT INTO resync_barriers(broker_id, gateway_id, exec_identity, segment, epoch, broker_session_gen,"
        " account_id, scope_level, symbol, reason, next_seq, state, evidence_json, created_us, updated_us)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            *uow.domain.as_tuple(),
            segment,
            spec.epoch,
            spec.broker_session_gen,
            spec.account_id,
            spec.scope_level,
            spec.symbol,
            spec.reason,
            spec.next_seq,
            spec.state,
            None if spec.evidence is None else canonical_json(dict(spec.evidence)),
            uow.now_us,
            uow.now_us,
        ),
    )
    if cur.lastrowid is None:
        raise sqlite3.DatabaseError("resync_barriers insert returned no rowid")
    uow.freeze_gate(spec.account_id, spec.reason)
    return cur.lastrowid


def _require(conn: sqlite3.Connection, barrier_id: int, expected_state_ver: int) -> Barrier:
    barrier = get(conn, barrier_id)
    if barrier is None:
        raise NotFoundError(f"barrier {barrier_id} not found")
    if barrier.state_ver != expected_state_ver:
        raise StaleVersionError(f"barrier {barrier_id} state_ver {barrier.state_ver} != {expected_state_ver}")
    return barrier


def advance(uow: UnitOfWork, barrier_id: int, expected_state_ver: int, new_state: str) -> int:
    barrier = _require(uow.conn, barrier_id, expected_state_ver)
    if new_state not in _TRANSITIONS.get(barrier.state, frozenset()):
        raise InvalidTransitionError(f"barrier {barrier_id}: {barrier.state} -> {new_state} not allowed")
    uow.conn.execute(
        "UPDATE resync_barriers SET state = ?, state_ver = state_ver + 1, updated_us = ? WHERE barrier_id = ?",
        (new_state, uow.now_us, barrier_id),
    )
    return expected_state_ver + 1


# ----------------------------------------------------------------------------- 5 atomic re-checks


def _inbox_max_seq(conn: sqlite3.Connection, domain: ExecDomain, account_id: str, segment: int) -> int:
    return scalar_int(
        conn,
        "SELECT COALESCE(MAX(seq), 0) FROM event_inbox WHERE broker_id = ? AND gateway_id = ? AND exec_identity = ?"
        " AND account_id = ? AND segment = ?",
        (*domain.as_tuple(), account_id, segment),
    )


def _max_anomaly_id(conn: sqlite3.Connection, account_id: str) -> int:
    return scalar_int(
        conn, "SELECT COALESCE(MAX(anomaly_id), 0) FROM external_anomaly_audit WHERE account_id = ?", (account_id,)
    )


def capture_baseline(conn: sqlite3.Connection, barrier_id: int, live: LiveView) -> ScanBaseline:
    barrier = get(conn, barrier_id)
    if barrier is None:
        raise NotFoundError(f"barrier {barrier_id} not found")
    segment = current_segment(conn, barrier.domain, barrier.account_id)
    return ScanBaseline(
        barrier_id=barrier_id,
        account_id=barrier.account_id,
        segment=segment,
        inbox_max_seq=_inbox_max_seq(conn, barrier.domain, barrier.account_id, segment),
        max_anomaly_id=_max_anomaly_id(conn, barrier.account_id),
        session_gen=live.session_gen,
        conn_instance=live.conn_instance,
        gate_state_ver=live.gate_state_ver,
    )


def _in_flight(conn: sqlite3.Connection, account_id: str) -> tuple[int, int]:
    orders = scalar_int(
        conn,
        "SELECT COUNT(*) FROM outbound_orders WHERE account_id = ? AND dispatch_state IN ('DISPATCHING','UNKNOWN')",
        (account_id,),
    )
    cancels = scalar_int(
        conn,
        "SELECT COUNT(*) FROM outbound_cancels WHERE account_id = ?"
        " AND state IN ('QUEUED','SENT','NOT_SENT_RETRY','UNKNOWN')",
        (account_id,),
    )
    return orders, cancels


def recheck(conn: sqlite3.Connection, barrier: Barrier, baseline: ScanBaseline, live: LiveView) -> list[str]:
    """The five atomic re-checks shared by automatic and manual barrier closure (doc/04 §5.3)."""
    failures: list[str] = []
    if baseline.barrier_id != barrier.barrier_id or baseline.account_id != barrier.account_id:
        return ["baseline does not belong to this barrier"]
    segment = current_segment(conn, barrier.domain, barrier.account_id)
    inbox_seq = _inbox_max_seq(conn, barrier.domain, barrier.account_id, segment)
    if segment != baseline.segment or inbox_seq != baseline.inbox_max_seq or live.actor_pending_inputs:
        failures.append("1:inbox/segment changed or actor has pending input")
    if live.session_gen != baseline.session_gen or live.conn_instance != baseline.conn_instance:
        failures.append("2:session_gen or conn_instance changed")
    if live.readiness != "READY" or live.gate_state_ver != baseline.gate_state_ver:
        failures.append("3:readiness not READY or gate state_ver changed")
    if any(_in_flight(conn, barrier.account_id)):
        failures.append("4:DISPATCHING/UNKNOWN orders or pending cancels exist")
    if _max_anomaly_id(conn, barrier.account_id) != baseline.max_anomaly_id or live.pending_freeze_requests:
        failures.append("5:new anomaly or pending freeze request")
    return failures


def _close(
    uow: UnitOfWork, barrier: Barrier, actor: str, evidence: Mapping[str, object], baseline_id: str | None
) -> int:
    uow.conn.execute(
        "UPDATE resync_barriers SET state = 'VERIFIED', state_ver = state_ver + 1, verified_by_actor = ?,"
        " evidence_json = ?, baseline_id = ?, updated_us = ?, closed_us = ? WHERE barrier_id = ?",
        (actor, canonical_json(dict(evidence)), baseline_id, uow.now_us, uow.now_us, barrier.barrier_id),
    )
    return barrier.state_ver + 1


def _watermark_verified(conn: sqlite3.Connection, barrier: Barrier) -> int:
    row = fetch_one(
        conn,
        "SELECT verified_seq FROM stream_watermarks WHERE broker_id = ? AND gateway_id = ? AND exec_identity = ?"
        " AND account_id = ? ORDER BY segment DESC LIMIT 1",
        (*barrier.domain.as_tuple(), barrier.account_id),
    )
    return 0 if row is None else as_int(row[0])


def _set_watermark(
    uow: UnitOfWork, barrier: Barrier, verified_seq: int, verified_by: str, baseline_id: str | None
) -> None:
    uow.conn.execute(
        "UPDATE stream_watermarks SET verified_seq = :seq, verified_by = :by, baseline_id = COALESCE(:bl, baseline_id),"
        " updated_us = :now WHERE broker_id = :b AND gateway_id = :g AND exec_identity = :e AND account_id = :a"
        " AND segment = (SELECT MAX(segment) FROM stream_watermarks WHERE broker_id = :b AND gateway_id = :g"
        " AND exec_identity = :e AND account_id = :a)",
        {
            "seq": verified_seq,
            "by": verified_by,
            "bl": baseline_id,
            "now": uow.now_us,
            "b": barrier.domain.broker_id,
            "g": barrier.domain.gateway_id,
            "e": barrier.domain.exec_identity,
            "a": barrier.account_id,
        },
    )


def verify(uow: UnitOfWork, req: VerifyRequest) -> VerifyOutcome:
    """Automatic VIEW_CHECKED -> VERIFIED; any re-check failure sends the barrier back to OPEN (rescan)."""
    barrier = _require(uow.conn, req.barrier_id, req.expected_state_ver)
    if barrier.state != "VIEW_CHECKED":
        raise InvalidTransitionError(
            f"barrier {barrier.barrier_id} is {barrier.state}; automatic verify needs VIEW_CHECKED"
        )
    failures = recheck(uow.conn, barrier, req.baseline, req.live)
    if failures:
        new_ver = advance(uow, barrier.barrier_id, barrier.state_ver, "OPEN")
        return VerifyOutcome(False, tuple(failures), new_ver)
    new_ver = _close(uow, barrier, req.verified_by_actor, req.evidence, None)
    covered: int | None = None
    if barrier.scope_level == "ACCOUNT":
        covered = max(_watermark_verified(uow.conn, barrier), req.evidence_covered_seq)
        _set_watermark(uow, barrier, covered, "BARRIER_VERIFIED", None)
    return VerifyOutcome(True, (), new_ver, covered)


def _manual_close(uow: UnitOfWork, req: ManualCloseRequest, scope_level: str) -> VerifyOutcome:
    barrier = _require(uow.conn, req.barrier_id, req.expected_state_ver)
    if barrier.state == "VERIFIED":
        raise ConflictError(f"barrier {barrier.barrier_id} already VERIFIED", reason="BARRIER_ALREADY_VERIFIED")
    if barrier.scope_level != scope_level:
        raise ConflictError(
            f"barrier {barrier.barrier_id} is {barrier.scope_level}-scoped, not {scope_level}",
            reason="BARRIER_SCOPE_LEVEL",
        )
    failures = recheck(uow.conn, barrier, req.baseline, req.live)
    if failures:
        return VerifyOutcome(False, tuple(failures), barrier.state_ver)
    ev = req.evidence
    covered = max(_watermark_verified(uow.conn, barrier), ev.p_e) if scope_level == "ACCOUNT" else None
    uow.conn.execute(
        "INSERT INTO manual_baselines(baseline_id, barrier_id, broker_id, gateway_id, exec_identity, account_id,"
        " scope_level, symbol, segment, epoch, t_e, p_e, covered_seq, evidence_sha256, evidence_ref, operator,"
        " approved_us) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            ev.baseline_id,
            barrier.barrier_id,
            *barrier.domain.as_tuple(),
            barrier.account_id,
            barrier.scope_level,
            barrier.symbol,
            barrier.segment,
            barrier.epoch,
            ev.t_e,
            ev.p_e,
            covered,
            ev.evidence_sha256,
            ev.evidence_ref,
            ev.operator,
            uow.now_us,
        ),
    )
    new_ver = _close(uow, barrier, ev.operator, {"evidence_sha256": ev.evidence_sha256}, ev.baseline_id)
    if covered is not None:
        _set_watermark(uow, barrier, covered, "BASELINE", ev.baseline_id)
    return VerifyOutcome(True, (), new_ver, covered)


def barrier_close(uow: UnitOfWork, req: ManualCloseRequest) -> VerifyOutcome:
    """CLI `barrier-close` (ACCOUNT): baseline covered_seq=max(verified_seq, p_e) becomes the BASELINE watermark."""
    return _manual_close(uow, req, "ACCOUNT")


def unfreeze(uow: UnitOfWork, req: ManualCloseRequest) -> VerifyOutcome:
    """CLI `unfreeze` (SYMBOL): closes the symbol barrier, never touches the account-level verified_seq."""
    return _manual_close(uow, req, "SYMBOL")
