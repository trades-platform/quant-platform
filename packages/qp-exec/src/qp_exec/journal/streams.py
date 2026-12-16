"""Stream watermarks, event inbox, ResyncFact handling and the 4-predicate ReplayDoneFact (doc/04 §3.4, §5)."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field

from qp_exec.journal import barriers
from qp_exec.journal.canonical import canonical_json
from qp_exec.journal.db import UnitOfWork
from qp_exec.journal.errors import NotFoundError, ProjectionConflictError
from qp_exec.journal.model import ExecDomain
from qp_exec.journal.rows import as_int, as_opt_int, as_opt_str, as_str, fetch_one

FACT_TYPES = ("OrderFact", "TradeFact", "CancelResultFact", "ResyncFact")
PRED_2_BARRIER = "2:an unclosed ResyncFact barrier exists in this segment"
PRED_4_BARRIER = "4:account is inside an unclosed barrier"
BARRIER_ONLY_FAILURES = frozenset({PRED_2_BARRIER, PRED_4_BARRIER})


@dataclass(frozen=True, slots=True)
class Watermark:
    account_id: str
    segment: int
    epoch: str | None
    observe_all: int
    last_applied_seq: int
    replay_head_seq: int
    resync_next_seq: int | None
    verified_seq: int
    verified_by: str


@dataclass(frozen=True, slots=True)
class InboxFact:
    account_id: str
    segment: int
    seq: int
    broker_session_gen: str
    fact_type: str
    ts_us: int
    payload: Mapping[str, object] = field(default_factory=dict)
    pseq: int | None = None
    epoch: str | None = None
    owner: str | None = None
    order_uid: str | None = None
    cancel_uid: int | None = None
    trade_uid: str | None = None


@dataclass(frozen=True, slots=True)
class ResyncSpec:
    account_id: str
    reason: str  # SERVER_RESYNC | VISIBILITY_CHANGED
    next_seq: int
    epoch: str | None
    continuity_provable: bool
    observe_all: bool | None = None  # required for VISIBILITY_CHANGED


@dataclass(frozen=True, slots=True)
class ReplayDoneFact:
    domain: ExecDomain
    account_id: str
    segment: int
    broker_session_gen: str
    epoch: str | None
    start_cursor_seq: int
    cursor_seq: int
    auth_observe_all: bool


@dataclass(frozen=True, slots=True)
class ReplayDoneOutcome:
    trusted: bool
    failed_predicates: tuple[str, ...]
    verified_seq: int
    hold_barrier_id: int | None = None


_WM_SELECT = (
    "SELECT account_id, segment, epoch, observe_all, last_applied_seq, replay_head_seq, resync_next_seq,"
    " verified_seq, verified_by FROM stream_watermarks"
    " WHERE broker_id = ? AND gateway_id = ? AND exec_identity = ? AND account_id = ? ORDER BY segment DESC LIMIT 1"
)


def get_watermark(conn: sqlite3.Connection, domain: ExecDomain, account_id: str) -> Watermark | None:
    row = fetch_one(conn, _WM_SELECT, (*domain.as_tuple(), account_id))
    if row is None:
        return None
    return Watermark(
        account_id=as_str(row[0]),
        segment=as_int(row[1]),
        epoch=as_opt_str(row[2]),
        observe_all=as_int(row[3]),
        last_applied_seq=as_int(row[4]),
        replay_head_seq=as_int(row[5]),
        resync_next_seq=as_opt_int(row[6]),
        verified_seq=as_int(row[7]),
        verified_by=as_str(row[8]),
    )


def _require_watermark(uow: UnitOfWork, account_id: str) -> Watermark:
    wm = get_watermark(uow.conn, uow.domain, account_id)
    if wm is None:
        raise NotFoundError(f"stream domain not initialised for account {account_id}")
    return wm


def init_domain(uow: UnitOfWork, account_id: str, observe_all: bool, epoch: str | None) -> bool:
    """Domain initialisation is one of only two places the persisted `observe_all` is written."""
    if get_watermark(uow.conn, uow.domain, account_id) is not None:
        return False
    uow.conn.execute(
        "INSERT INTO stream_watermarks(broker_id, gateway_id, exec_identity, account_id, segment, epoch, observe_all,"
        " verified_by, updated_us) VALUES (?,?,?,?,0,?,?,'EVENT',?)",
        (*uow.domain.as_tuple(), account_id, epoch, 1 if observe_all else 0, uow.now_us),
    )
    return True


def record_fact(uow: UnitOfWork, fact: InboxFact) -> bool:
    """Insert into `event_inbox`; replayed duplicate -> False (B4 dedupe); same key, other payload -> FROZEN."""
    if fact.fact_type not in FACT_TYPES:
        raise ValueError(f"unknown fact_type {fact.fact_type!r}")
    payload_json = canonical_json(dict(fact.payload))
    key = (*uow.domain.as_tuple(), fact.account_id, fact.segment, fact.seq)
    existing = fetch_one(
        uow.conn,
        "SELECT payload_json, fact_type FROM event_inbox WHERE broker_id = ? AND gateway_id = ? AND exec_identity = ?"
        " AND account_id = ? AND segment = ? AND seq = ?",
        key,
    )
    if existing is not None:
        if (as_str(existing[0]), as_str(existing[1])) != (payload_json, fact.fact_type):
            uow.freeze_gate(fact.account_id, "inbox_conflict")
            raise ProjectionConflictError(f"event_inbox key {key} replayed with different content")
        return False
    wm = _require_watermark(uow, fact.account_id)
    uow.conn.execute(
        "INSERT INTO event_inbox(broker_id, gateway_id, exec_identity, account_id, segment, seq, pseq,"
        " broker_session_gen, epoch, fact_type, owner, order_uid, cancel_uid, trade_uid, ts_us, payload_json,"
        " processed_us) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            *key,
            fact.pseq,
            fact.broker_session_gen,
            fact.epoch,
            fact.fact_type,
            fact.owner,
            fact.order_uid,
            fact.cancel_uid,
            fact.trade_uid,
            fact.ts_us,
            payload_json,
            uow.now_us,
        ),
    )
    if fact.segment == wm.segment:
        _apply_event_watermark(uow, wm, fact.seq)
    return True


def _apply_event_watermark(uow: UnitOfWork, wm: Watermark, seq: int) -> None:
    contiguous = seq == wm.verified_seq + 1 and not barriers.open_barriers(uow.conn, wm.account_id)
    uow.conn.execute(
        "UPDATE stream_watermarks SET last_applied_seq = MAX(last_applied_seq, ?),"
        " verified_seq = CASE WHEN ? THEN MAX(verified_seq, ?) ELSE verified_seq END,"
        " verified_by = CASE WHEN ? THEN 'EVENT' ELSE verified_by END, updated_us = ?"
        " WHERE broker_id = ? AND gateway_id = ? AND exec_identity = ? AND account_id = ? AND segment = ?",
        (seq, contiguous, seq, contiguous, uow.now_us, *uow.domain.as_tuple(), wm.account_id, wm.segment),
    )


def on_resync(uow: UnitOfWork, spec: ResyncSpec) -> int:
    """ResyncFact: open a new immutable segment row, record resync_next_seq, barrier OPEN and gate closed.

    Earlier segment rows are never mutated. Progress is carried only within the same authenticated epoch;
    a new or unproved (`None`) epoch starts from `verified_seq = 0` so prior-epoch seqs cannot leak in.
    Without an authenticated epoch or provable same-epoch coverage the barrier is MANUAL_HOLD.
    """
    if spec.reason not in barriers.RESYNC_REASONS:
        raise ValueError(f"{spec.reason!r} is not a ResyncFact reason")
    if spec.reason == "VISIBILITY_CHANGED" and spec.observe_all is None:
        raise ValueError("VISIBILITY_CHANGED must carry the new observe_all")
    wm = _require_watermark(uow, spec.account_id)
    new_segment = wm.segment + 1
    observe_all = wm.observe_all if spec.observe_all is None else int(spec.observe_all)
    carry = spec.epoch is not None and spec.epoch == wm.epoch
    d = uow.domain
    uow.conn.execute(
        "INSERT INTO stream_watermarks(broker_id, gateway_id, exec_identity, account_id, segment, epoch, observe_all,"
        " last_applied_seq, replay_head_seq, resync_next_seq, verified_seq, verified_by, baseline_id, updated_us)"
        " SELECT broker_id, gateway_id, exec_identity, account_id, :seg, :epoch, :obs,"
        " CASE WHEN :carry THEN last_applied_seq ELSE 0 END, CASE WHEN :carry THEN replay_head_seq ELSE 0 END,"
        " :next_seq, CASE WHEN :carry THEN verified_seq ELSE 0 END,"
        " CASE WHEN :carry THEN verified_by ELSE 'EVENT' END, CASE WHEN :carry THEN baseline_id END, :now"
        " FROM stream_watermarks WHERE broker_id = :b AND gateway_id = :g AND exec_identity = :e"
        " AND account_id = :a AND segment = :old_seg",
        {
            "seg": new_segment,
            "epoch": spec.epoch,
            "obs": observe_all,
            "carry": carry,
            "next_seq": spec.next_seq,
            "now": uow.now_us,
            "b": d.broker_id,
            "g": d.gateway_id,
            "e": d.exec_identity,
            "a": spec.account_id,
            "old_seg": wm.segment,
        },
    )
    provable = spec.epoch is not None and spec.continuity_provable
    return barriers.open_barrier(
        uow,
        barriers.BarrierSpec(
            account_id=spec.account_id,
            reason=spec.reason,
            state="OPEN" if provable else "MANUAL_HOLD",
            next_seq=spec.next_seq,
            segment=new_segment,
            epoch=spec.epoch,
        ),
    )


def _resync_open_in_segment(conn: sqlite3.Connection, account_id: str, segment: int) -> bool:
    return any(
        b.reason in barriers.RESYNC_REASONS and b.segment == segment for b in barriers.open_barriers(conn, account_id)
    )


def trusted_origin_failures(conn: sqlite3.Connection, domain: ExecDomain, fact: ReplayDoneFact) -> list[str]:
    """Evaluate the four `trusted_origin` predicates; empty list means trusted."""
    wm = get_watermark(conn, domain, fact.account_id)
    if wm is None:
        return ["0:stream domain not initialised"]
    failed: list[str] = []
    if fact.domain != domain:
        failed.append("1:different ExecDomain")
    if fact.segment != wm.segment:
        failed.append("2:segment differs from the persisted watermark")
    if _resync_open_in_segment(conn, fact.account_id, wm.segment):
        failed.append(PRED_2_BARRIER)
    if fact.auth_observe_all or wm.observe_all != 0:
        failed.append("3:observe_all is not false in both the authenticated session and the persisted watermark")
    if fact.start_cursor_seq > wm.verified_seq:
        failed.append("4:start_cursor_seq > verified_seq")
    if barriers.open_barriers(conn, fact.account_id):
        failed.append(PRED_4_BARRIER)
    return failed


def apply_replay_done(uow: UnitOfWork, fact: ReplayDoneFact) -> ReplayDoneOutcome:
    """Persist an independent ReplayDoneFact mark; only a fully trusted origin may advance verified_seq."""
    if not fact.broker_session_gen.startswith(f"{uow.boot_seq}:"):
        raise ValueError("broker_session_gen must be prefixed with the persisted boot_seq")
    if fact.start_cursor_seq > fact.cursor_seq:
        raise ValueError("start_cursor_seq must not exceed cursor_seq")
    prior = fetch_one(
        uow.conn,
        "SELECT trusted_origin FROM replay_done_marks WHERE broker_id = ? AND gateway_id = ? AND exec_identity = ?"
        " AND account_id = ? AND segment = ? AND broker_session_gen = ?",
        (*fact.domain.as_tuple(), fact.account_id, fact.segment, fact.broker_session_gen),
    )
    if prior is not None:
        wm_prior = _require_watermark(uow, fact.account_id)
        return ReplayDoneOutcome(as_int(prior[0]) == 1, ("duplicate ReplayDoneFact ignored",), wm_prior.verified_seq)
    failed = trusted_origin_failures(uow.conn, uow.domain, fact)
    trusted = not failed
    uow.conn.execute(
        "INSERT INTO replay_done_marks(broker_id, gateway_id, exec_identity, account_id, segment, broker_session_gen,"
        " epoch, start_cursor_seq, cursor_seq, trusted_origin, recorded_us) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            *fact.domain.as_tuple(),
            fact.account_id,
            fact.segment,
            fact.broker_session_gen,
            fact.epoch,
            fact.start_cursor_seq,
            fact.cursor_seq,
            1 if trusted else 0,
            uow.now_us,
        ),
    )
    wm = get_watermark(uow.conn, uow.domain, fact.account_id)
    if wm is None:
        raise NotFoundError(f"stream domain not initialised for account {fact.account_id}")
    if not trusted:
        hold: int | None = None
        # Failures caused only by barriers already open (e.g. a lost-cursor `startup` or provable SERVER_RESYNC
        # OPEN barrier awaiting LIVE) are resolved by that barrier's own verification; only an untrusted origin
        # escalates to MANUAL_HOLD.
        origin_failed = [f for f in failed if f not in BARRIER_ONLY_FAILURES]
        already_held = any(
            b.scope_level == "ACCOUNT" and b.state == "MANUAL_HOLD"
            for b in barriers.open_barriers(uow.conn, fact.account_id)
        )
        if origin_failed and not already_held:
            hold = barriers.open_barrier(
                uow, barriers.BarrierSpec(fact.account_id, "reconnect_gap", "MANUAL_HOLD", segment=wm.segment)
            )
        return ReplayDoneOutcome(False, tuple(failed), wm.verified_seq, hold)
    verified = max(wm.verified_seq, fact.cursor_seq)
    uow.conn.execute(
        "UPDATE stream_watermarks SET verified_seq = ?, verified_by = 'REPLAY_DONE',"
        " replay_head_seq = MAX(replay_head_seq, ?), updated_us = ?"
        " WHERE broker_id = ? AND gateway_id = ? AND exec_identity = ? AND account_id = ? AND segment = ?",
        (verified, fact.cursor_seq, uow.now_us, *uow.domain.as_tuple(), fact.account_id, wm.segment),
    )
    return ReplayDoneOutcome(True, (), verified)


def reconcile_cursor(uow: UnitOfWork, account_id: str, seq_store: int | None) -> int | None:
    """Startup DB-vs-seq_store check: lost cursor -> startup barrier; `seq_store > verified_seq` -> MANUAL_HOLD."""
    wm = _require_watermark(uow, account_id)
    if seq_store is None:
        return barriers.open_barrier(uow, barriers.BarrierSpec(account_id, "startup", "OPEN", segment=wm.segment))
    if seq_store > wm.verified_seq:
        return barriers.open_barrier(
            uow,
            barriers.BarrierSpec(
                account_id,
                "startup",
                "MANUAL_HOLD",
                segment=wm.segment,
                evidence={"seq_store": seq_store, "verified_seq": wm.verified_seq},
            ),
        )
    return None
