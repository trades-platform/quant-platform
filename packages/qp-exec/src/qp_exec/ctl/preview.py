"""Read-only `resume_preview`: what resuming one MANUAL pause would open, from one committed snapshot.

Paths come from each strategy's *active* book configuration (not ledger rows). Gates mirror items 1-7 of
`risk/gate.py`, computed as if the previewed pause were already released: the account gate is split into
ACCOUNT_BARRIER / ACCOUNT_UNKNOWN / OTHER_PAUSE (`orders.account_gate()` would count the previewed pause
itself). Items 8-9 (interlock, reference/price guards) are per-order and never predicted.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import cast

from qp_contracts.ctl.actions import ResumePreviewParams
from qp_contracts.ctl.canonical import with_resume_preview_digest
from qp_contracts.ctl.errors import CtlCode
from qp_contracts.enums import DesiredState, ExecLifecycleState, ExecState, PauseKind, ProcState, Readiness, TargetState
from qp_contracts.model.ctl_views import (
    PREVIEW_MAX_ACCOUNT_BARRIERS,
    PREVIEW_MAX_ACCOUNTS,
    PREVIEW_MAX_LEGS_TOTAL,
    PREVIEW_MAX_PATHS,
    PREVIEW_MAX_PAUSES,
    PREVIEW_MAX_STRATEGIES,
    PREVIEW_MAX_SYMBOL_BARRIERS,
    PREVIEW_TARGET_ONLY_BLOCKERS,
    PreviewAccount,
    PreviewBarrierRef,
    PreviewBlocker,
    PreviewLeg,
    PreviewPartial,
    PreviewPath,
    PreviewPause,
    PreviewStrategy,
    PreviewTarget,
    ResumePreviewView,
)
from qp_exec.ctl.errors import CtlError
from qp_exec.journal import barriers, pauses, strategies
from qp_exec.journal.errors import JournalError
from qp_exec.journal.rows import as_int, as_opt_int, as_str, fetch_all, fetch_one, scalar_int

_BLOCKER_ORDER: tuple[PreviewBlocker, ...] = (
    "NO_LEASE",
    "NO_ACTIVE_TARGET",
    "TARGET_EXPIRED",
    "GATEWAY_PAUSED",
    "OTHER_PAUSE",
    "ACCOUNT_BARRIER",
    "ALL_LEGS_SYMBOL_HELD",
    "SESSION_NOT_LIVE",
    "ACCOUNT_UNKNOWN",
)
_LIVE_TARGET_STATES = (TargetState.ACCEPTED, TargetState.WORKING)
_PLACEHOLDER_DIGEST = "0" * 64


@dataclass(frozen=True, slots=True)
class StrategyLive:
    proc_state: ProcState
    lease_live: bool


@dataclass(frozen=True, slots=True)
class LiveFacts:
    """In-memory facts sampled on the event loop right before the read snapshot."""

    exec_state: ExecState
    session_live: bool
    gateway_paused: bool = False
    fee_overflow_accounts: frozenset[str] = frozenset()
    readiness: Mapping[str, Readiness] = field(default_factory=dict)
    strategies: Mapping[str, StrategyLive] = field(default_factory=dict)


@dataclass(slots=True)
class _Strategy:
    strategy_id: str
    generation: int
    desired_state: DesiredState
    book: str
    accounts: tuple[str, ...]
    target: PreviewTarget | None
    leg_symbols: tuple[str, ...]


@dataclass(slots=True)
class _Incomplete:
    reason: str | None = None

    def mark(self, reason: str) -> None:
        if self.reason is None:
            self.reason = reason


def _pause_ref(p: pauses.Pause) -> PreviewPause:
    return PreviewPause(pause_id=p.pause_id, kind=PauseKind(p.kind), scope_key=p.scope.scope_key, pause_ver=p.pause_ver)


def _require_pause(conn: sqlite3.Connection, params: ResumePreviewParams) -> pauses.Pause:
    pause = pauses.get(conn, params.pause_id)
    if pause is None:
        raise CtlError(CtlCode.E_NOT_FOUND, "pause_id")
    if pause.kind != PauseKind.MANUAL.value:
        raise CtlError(CtlCode.E_CONFLICT, "pause_id", reason="PAUSE_NOT_MANUAL")
    if pause.state != "ACTIVE":
        raise CtlError(CtlCode.E_CONFLICT, "pause_id", reason="PAUSE_NOT_ACTIVE")
    if pause.pause_ver != params.pause_ver:
        raise CtlError(CtlCode.E_CONFLICT, "pause_ver", reason="VERSION_MISMATCH")
    return pause


def _target(conn: sqlite3.Connection, sid: str, book: str) -> tuple[PreviewTarget | None, tuple[str, ...]]:
    row = fetch_one(
        conn,
        "SELECT t.generation, t.target_id, t.state, t.state_ver, t.abs_deadline_us, t.payload FROM book_versions b"
        " JOIN strategy_targets t ON t.strategy_id = b.strategy_id AND t.book_id = b.book_id"
        " AND t.generation = b.generation AND t.target_id = b.active_target_id"
        " WHERE b.strategy_id = ? AND b.book_id = ?",
        (sid, book),
    )
    if row is None:
        return None, ()
    payload = json.loads(as_str(row[5]))
    legs = payload.get("legs", []) if isinstance(payload, dict) else []
    symbols = tuple(sorted({str(leg["symbol"]) for leg in legs if isinstance(leg, dict) and "symbol" in leg}))
    target = PreviewTarget(
        book=book,
        generation=as_int(row[0]),
        target_id=as_int(row[1]),
        state=TargetState(as_str(row[2])),
        state_ver=as_int(row[3]),
        abs_deadline_us=as_opt_int(row[4]),
    )
    return target, symbols


def _strategies(conn: sqlite3.Connection, incomplete: _Incomplete) -> list[_Strategy]:
    rows = fetch_all(
        conn,
        "SELECT s.strategy_id, s.desired_state, a.active_generation FROM strategies s"
        " JOIN strategy_active_gen a ON a.strategy_id = s.strategy_id ORDER BY s.strategy_id",
    )
    out: list[_Strategy] = []
    for r in rows:
        sid, gen = as_str(r[0]), as_int(r[2])
        try:
            cfg = strategies.book_config_for(conn, sid, gen)
            target, legs = _target(conn, sid, cfg.book_id)
        except (JournalError, ValueError, KeyError, TypeError):
            incomplete.mark("INCONSISTENT")
            continue
        if scalar_int(conn, "SELECT COUNT(*) FROM book_versions WHERE strategy_id = ?", (sid,)) > 1:
            incomplete.mark("INCONSISTENT")
        accounts = tuple(sorted(rt.account_id for rt in cfg.routes))
        out.append(_Strategy(sid, gen, cast(DesiredState, as_str(r[1])), cfg.book_id, accounts, target, legs))
    return out


def _paths_for(scope: pauses.PauseScope, strats: list[_Strategy]) -> list[tuple[_Strategy, str]]:
    key = scope.scope_key
    out: list[tuple[_Strategy, str]] = []
    for s in strats:
        for acct in s.accounts:
            if (
                scope.scope_type == "GLOBAL"
                or (scope.scope_type == "ACCOUNT" and key == f"ACCOUNT:{acct}")
                or (scope.scope_type == "STRATEGY" and key == f"STRATEGY:{s.strategy_id}")
                or (scope.scope_type == "BOOK" and key == f"BOOK:{s.strategy_id}:{s.book}")
            ):
                out.append((s, acct))
    out.sort(key=lambda p: (p[0].strategy_id, p[0].book, p[1]))
    return out


def _barrier_ref(b: barriers.Barrier) -> PreviewBarrierRef:
    return PreviewBarrierRef(barrier_id=b.barrier_id, state_ver=b.state_ver, state=b.state, symbol=b.symbol)


def _account(conn: sqlite3.Connection, acct: str, live: LiveFacts, incomplete: _Incomplete) -> PreviewAccount:
    open_b = barriers.open_barriers(conn, acct)
    acct_b = sorted((b for b in open_b if b.scope_level == "ACCOUNT"), key=lambda b: b.barrier_id)
    sym_b = sorted((b for b in open_b if b.scope_level == "SYMBOL"), key=lambda b: (b.symbol or "", b.barrier_id))
    if len(acct_b) > PREVIEW_MAX_ACCOUNT_BARRIERS or len(sym_b) > PREVIEW_MAX_SYMBOL_BARRIERS:
        incomplete.mark("BARRIERS_OVER_LIMIT")
    unknown = scalar_int(
        conn, "SELECT COUNT(*) FROM outbound_orders WHERE account_id = ? AND dispatch_state = 'UNKNOWN'", (acct,)
    )
    return PreviewAccount(
        account_id=acct,
        readiness=live.readiness.get(acct, Readiness.OFFLINE),
        unknown_cnt=unknown,
        account_barriers=tuple(_barrier_ref(b) for b in acct_b[:PREVIEW_MAX_ACCOUNT_BARRIERS]),
        symbol_barriers=tuple(_barrier_ref(b) for b in sym_b[:PREVIEW_MAX_SYMBOL_BARRIERS]),
    )


def _legs(s: _Strategy, held: Mapping[str, barriers.Barrier]) -> tuple[PreviewLeg, ...]:
    out: list[PreviewLeg] = []
    for sym in s.leg_symbols:
        b = held.get(sym)
        out.append(
            PreviewLeg(
                symbol=sym,
                barrier_id=None if b is None else b.barrier_id,
                barrier_state_ver=None if b is None else b.state_ver,
            )
        )
    return tuple(out)


def _blockers(  # noqa: PLR0913 - every gate source of one path, keyword-only
    s: _Strategy, acct: PreviewAccount, live: LiveFacts, *, now_us: int, others: list[str], hits: int, legs: int
) -> tuple[PreviewBlocker, ...]:
    sl = live.strategies.get(s.strategy_id)
    target = s.target
    found: set[PreviewBlocker] = set()
    if sl is None or not sl.lease_live:
        found.add("NO_LEASE")
    if target is None or target.state not in _LIVE_TARGET_STATES:
        found.add("NO_ACTIVE_TARGET")
    if target is not None and target.abs_deadline_us is not None and now_us >= target.abs_deadline_us:
        found.add("TARGET_EXPIRED")
    if live.gateway_paused:
        found.add("GATEWAY_PAUSED")
    if others:
        found.add("OTHER_PAUSE")
    if acct.account_barriers:
        found.add("ACCOUNT_BARRIER")
    if legs and hits == legs:
        found.add("ALL_LEGS_SYMBOL_HELD")
    if not live.session_live:
        found.add("SESSION_NOT_LIVE")
    if acct.unknown_cnt > 0:
        found.add("ACCOUNT_UNKNOWN")
    return tuple(b for b in _BLOCKER_ORDER if b in found)


def _path(  # noqa: PLR0913 - snapshot, path keys and the previewed pause, keyword-only
    conn: sqlite3.Connection, s: _Strategy, acct: PreviewAccount, *, pause: pauses.Pause, live: LiveFacts, now_us: int
) -> PreviewPath:
    held: dict[str, barriers.Barrier] = {}
    for b in sorted(barriers.open_barriers(conn, acct.account_id), key=lambda b: b.barrier_id):
        if b.scope_level == "SYMBOL" and b.symbol is not None:
            held.setdefault(b.symbol, b)
    legs = _legs(s, held) if s.target is not None else ()
    hits = sum(1 for leg in legs if leg.barrier_id is not None)
    others = sorted(
        p.pause_id
        for p in pauses.active_hits(conn, account_id=acct.account_id, strategy_id=s.strategy_id, book_id=s.book)
        if p.pause_id != pause.pause_id
    )
    blockers = _blockers(s, acct, live, now_us=now_us, others=others, hits=hits, legs=len(legs))
    new_blockers = tuple(b for b in blockers if b not in PREVIEW_TARGET_ONLY_BLOCKERS)
    partial: list[PreviewPartial] = []
    if acct.account_id in live.fee_overflow_accounts:
        partial.append("FEE_OVERFLOW_OPENING")
    if 0 < hits < len(legs):
        partial.append("SOME_LEGS_SYMBOL_HELD")
    return PreviewPath(
        strategy_id=s.strategy_id,
        book=s.book,
        account_id=acct.account_id,
        blockers=blockers,
        new_target_blockers=new_blockers,
        partial=tuple(partial),
        other_pause_ids=tuple(others),
        legs=legs,
        legs_total=len(legs),
        may_trade=not blockers,
        open_for_new=not new_blockers,
    )


def _cap_legs(paths: list[PreviewPath], incomplete: _Incomplete) -> list[PreviewPath]:
    budget = PREVIEW_MAX_LEGS_TOTAL
    out: list[PreviewPath] = []
    for p in paths:
        if len(p.legs) > budget:
            incomplete.mark("LEGS_OVER_LIMIT")
            p = PreviewPath(
                strategy_id=p.strategy_id,
                book=p.book,
                account_id=p.account_id,
                blockers=p.blockers,
                new_target_blockers=p.new_target_blockers,
                partial=p.partial,
                other_pause_ids=p.other_pause_ids,
                legs=p.legs[:budget],
                legs_total=p.legs_total,
                may_trade=p.may_trade,
                open_for_new=p.open_for_new,
            )
        budget -= len(p.legs)
        out.append(p)
    return out


def resume_preview(
    conn: sqlite3.Connection,
    params: ResumePreviewParams,
    live: LiveFacts,
    *,
    now_us: int,
    lifecycle_state: str,
) -> ResumePreviewView:
    """Build the preview inside the caller's read transaction (one committed observation point)."""
    pause = _require_pause(conn, params)
    incomplete = _Incomplete()
    other = sorted((p for p in pauses.list_active(conn) if p.pause_id != pause.pause_id), key=lambda p: p.pause_id)
    if len(other) > PREVIEW_MAX_PAUSES:
        incomplete.mark("PAUSES_OVER_LIMIT")
    strats = _strategies(conn, incomplete)
    pairs = _paths_for(pause.scope, strats)
    if len(pairs) > PREVIEW_MAX_PATHS:
        incomplete.mark("PATHS_OVER_LIMIT")
        pairs = pairs[:PREVIEW_MAX_PATHS]
    acct_ids = sorted({acct for _s, acct in pairs})
    if len(acct_ids) > PREVIEW_MAX_ACCOUNTS:
        incomplete.mark("ACCOUNTS_OVER_LIMIT")
    accounts = {a: _account(conn, a, live, incomplete) for a in acct_ids}
    in_paths = sorted({s.strategy_id: s for s, _a in pairs}.values(), key=lambda s: s.strategy_id)
    if len(in_paths) > PREVIEW_MAX_STRATEGIES:
        incomplete.mark("STRATEGIES_OVER_LIMIT")
    paths = _cap_legs(
        [_path(conn, s, accounts[a], pause=pause, live=live, now_us=now_us) for s, a in pairs], incomplete
    )
    strategy_views = tuple(
        PreviewStrategy(
            strategy_id=s.strategy_id,
            active_generation=s.generation,
            desired_state=s.desired_state,
            proc_state=(live.strategies[s.strategy_id].proc_state if s.strategy_id in live.strategies else "ABSENT"),
            lease_live=s.strategy_id in live.strategies and live.strategies[s.strategy_id].lease_live,
            target=s.target,
        )
        for s in in_paths[:PREVIEW_MAX_STRATEGIES]
    )
    view = ResumePreviewView(
        pause=_pause_ref(pause),
        lifecycle_state=ExecLifecycleState(lifecycle_state),
        exec_state=live.exec_state,
        as_of_us=now_us,
        complete=incomplete.reason is None,
        incomplete_reason=incomplete.reason,
        other_pauses=tuple(_pause_ref(p) for p in other[:PREVIEW_MAX_PAUSES]),
        accounts=tuple(accounts[a] for a in acct_ids[:PREVIEW_MAX_ACCOUNTS]),
        strategies=strategy_views,
        paths=tuple(paths),
        last_gate=any(p.may_trade or p.open_for_new for p in paths),
        evidence_digest=_PLACEHOLDER_DIGEST,
    )
    return with_resume_preview_digest(view)
