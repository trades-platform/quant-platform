"""Read-only qp-ctl/1 view builders over an independent `mode=ro` journal connection (doc/02 §9.2, doc/03 §8.1).

Every function takes a plain `sqlite3.Connection` and never writes; the server runs them in a worker thread
on a dedicated read-only connection so history queries never block the Actor writer.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from typing import Literal, cast

from qp_contracts.ctl.actions import (
    OPEN_INTENTS_MAX_ITEMS,
    ActivityParams,
    AuditTailParams,
    OpenIntentsResult,
    OperationQueryParams,
    TargetDetailParams,
)
from qp_contracts.ctl.errors import CtlCode
from qp_contracts.enums import (
    AccountType,
    CancelState,
    DispatchState,
    LongOpState,
    OrderBiz,
    OrderState,
    PauseKind,
    Readiness,
    TargetState,
)
from qp_contracts.model.common import ExecDomain as WireDomain
from qp_contracts.model.ctl_views import (
    AccountGateView,
    ActivityPage,
    ActivityRecordView,
    AnomalyRowView,
    AuditEntryView,
    AuditTailPage,
    BarrierRowView,
    BarriersView,
    BaselinesView,
    BookCashRowView,
    BookLedgerView,
    BookPositionRowView,
    ConfigBlobView,
    DataSubscribersPage,
    DataSubscriberView,
    DirectionLockView,
    EnvRefItem,
    EnvRefsView,
    GenerationSummaryView,
    LastRunRef,
    LedgerDetailView,
    LongOperationsView,
    LongOperationView,
    ManualBaselineView,
    OpenIntentView,
    ParentProgressView,
    PauseRowView,
    ReplayMarkRowView,
    StrategyCatalogItem,
    StrategyCatalogView,
    StrategyGenerationsPage,
    TargetDetailView,
    TargetLegRouteView,
    UnallocatedView,
    WatermarkRowView,
)
from qp_contracts.rules import biz_side
from qp_exec.ctl.errors import CtlError
from qp_exec.journal import orders, strategies
from qp_exec.journal.model import ExecDomain
from qp_exec.journal.rows import as_int, as_opt_int, as_opt_str, as_str, fetch_all, fetch_one, scalar_int

OP_SELECT = (
    "SELECT operation_id, request_key, action, strategy_id, scope_key, boot_seq, phase, state, reason,"
    " created_us, updated_us, finished_us FROM long_operations "
)
_GEN_SELECT = (
    "SELECT generation, state, entry_point, wheel_sha256, env_id, params_hash, book_cfg_hash, spec_hash,"
    " registered_us, promoted_us FROM strategy_generations WHERE strategy_id = ? "
)
_AUDIT_SELECT = (
    "SELECT audit_id, request_key, action, scope_key, target_ref, operation_id, os_user, peer_pid, result_code,"
    " ts_us FROM audit_log "
)
_PAUSE_SELECT = (
    "SELECT pause_id, scope_type, scope_key, kind, pause_ver, state, reason, verify_audit_id, created_us,"
    " released_us FROM pauses "
)


def op_view(r: tuple[object, ...]) -> LongOperationView:
    return LongOperationView(
        operation_id=as_str(r[0]),
        request_key=as_str(r[1]),
        action=as_str(r[2]),
        strategy_id=as_opt_str(r[3]),
        scope_key=as_str(r[4]),
        boot_seq=as_int(r[5]),
        phase=as_str(r[6]),
        state=cast(LongOpState, as_str(r[7])),
        reason=as_opt_str(r[8]),
        created_us=as_int(r[9]),
        updated_us=as_int(r[10]),
        finished_us=as_opt_int(r[11]),
    )


def operation(conn: sqlite3.Connection, params: OperationQueryParams) -> LongOperationView:
    if params.operation_id is not None:
        row = fetch_one(conn, OP_SELECT + "WHERE operation_id = ?", (params.operation_id,))
    elif params.request_key is not None:
        row = fetch_one(conn, OP_SELECT + "WHERE request_key = ?", (params.request_key,))
    else:
        raise CtlError(CtlCode.E_INVALID_PARAMS, "operation_id")
    if row is None:
        raise CtlError(CtlCode.E_NOT_FOUND, "operation_id")
    return op_view(row)


def operations(conn: sqlite3.Connection, *, active_only: bool, limit: int = 200) -> LongOperationsView:
    where = "WHERE state IN ('ACCEPTED','RUNNING') " if active_only else ""
    rows = fetch_all(conn, OP_SELECT + where + "ORDER BY created_us DESC, operation_id LIMIT ?", (limit,))
    return LongOperationsView(items=tuple(op_view(r) for r in rows))


def _audit_scope_filter(scope: str) -> tuple[str, list[object]]:
    """Exact scope plus every `<scope>:` child; `STRATEGY:<id>` also covers that strategy's `BOOK:<id>:<book>` rows.

    Prefixes are compared with `substr(...) = ?` (case-sensitive, no LIKE wildcards such as `_` or `%`).
    """
    prefixes = [scope + ":"]
    if scope.startswith("STRATEGY:"):
        prefixes.append("BOOK:" + scope.removeprefix("STRATEGY:") + ":")
    clause = " OR ".join(["scope_key = ?", *("substr(scope_key, 1, ?) = ?" for _ in prefixes)])
    args: list[object] = [scope]
    for prefix in prefixes:
        args += [len(prefix), prefix]
    return f"({clause})", args


def audit_tail(conn: sqlite3.Connection, params: AuditTailParams) -> AuditTailPage:
    clauses: list[str] = []
    args: list[object] = []
    if params.scope is not None:
        clause, scope_args = _audit_scope_filter(params.scope)
        clauses.append(clause)
        args += scope_args
    if params.before is not None:
        clauses.append("audit_id < ?")
        args.append(params.before)
    where = ("WHERE " + " AND ".join(clauses) + " ") if clauses else ""
    rows = fetch_all(conn, _AUDIT_SELECT + where + "ORDER BY audit_id DESC LIMIT ?", (*args, params.limit + 1))
    items = tuple(
        AuditEntryView(
            audit_id=as_int(r[0]),
            request_key=as_str(r[1]),
            action=as_str(r[2]),
            scope_key=as_str(r[3]),
            target_ref=as_str(r[4]),
            operation_id=as_opt_str(r[5]),
            os_user=as_str(r[6]),
            peer_pid=as_int(r[7]),
            result_code=as_str(r[8]),
            ts_us=as_int(r[9]),
        )
        for r in rows[: params.limit]
    )
    next_before = items[-1].audit_id if len(rows) > params.limit and items else None
    return AuditTailPage(items=items, next_before=next_before)


def pause_rows(conn: sqlite3.Connection, *, include_released: bool = False) -> tuple[PauseRowView, ...]:
    where = "" if include_released else "WHERE state = 'ACTIVE' "
    rows = fetch_all(conn, _PAUSE_SELECT + where + "ORDER BY created_us, pause_id")
    return tuple(
        PauseRowView(
            pause_id=as_str(r[0]),
            scope_type=cast(Literal["GLOBAL", "ACCOUNT", "STRATEGY", "BOOK"], as_str(r[1])),
            scope_key=as_str(r[2]),
            kind=PauseKind(as_str(r[3])),
            pause_ver=as_int(r[4]),
            state=cast(Literal["ACTIVE", "RELEASED"], as_str(r[5])),
            reason=as_str(r[6]),
            verify_audit_id=as_opt_int(r[7]),
            created_us=as_int(r[8]),
            released_us=as_opt_int(r[9]),
        )
        for r in rows
    )


def barriers_view(conn: sqlite3.Connection, domain: ExecDomain, *, limit: int = 500) -> BarriersView:
    dom = domain.as_tuple()
    brs = fetch_all(
        conn,
        "SELECT barrier_id, account_id, scope_level, symbol, reason, state, state_ver, baseline_id, created_us,"
        " updated_us, segment FROM resync_barriers WHERE broker_id = ? AND gateway_id = ? AND exec_identity = ?"
        " AND state != 'VERIFIED' ORDER BY barrier_id LIMIT ?",
        (*dom, limit),
    )
    wms = fetch_all(
        conn,
        "SELECT account_id, segment, last_applied_seq, replay_head_seq, resync_next_seq, verified_seq, verified_by,"
        " baseline_id, observe_all FROM stream_watermarks WHERE broker_id = ? AND gateway_id = ? AND exec_identity = ?"
        " ORDER BY account_id",
        dom,
    )
    marks = fetch_all(
        conn,
        "SELECT account_id, segment, broker_session_gen, start_cursor_seq, cursor_seq, trusted_origin, recorded_us"
        " FROM replay_done_marks WHERE broker_id = ? AND gateway_id = ? AND exec_identity = ?"
        " ORDER BY recorded_us DESC LIMIT ?",
        (*dom, limit),
    )
    wire = WireDomain(broker_id=domain.broker_id, gateway_id=domain.gateway_id, identity=domain.exec_identity)
    return BarriersView(
        barriers=tuple(
            BarrierRowView(
                barrier_id=as_int(r[0]),
                account_id=as_str(r[1]),
                scope_level=cast(Literal["ACCOUNT", "SYMBOL"], as_str(r[2])),
                symbol=as_opt_str(r[3]),
                reason=as_str(r[4]),
                state=as_str(r[5]),
                state_ver=as_int(r[6]),
                baseline_id=as_opt_str(r[7]),
                created_us=as_int(r[8]),
                updated_us=as_int(r[9]),
                domain=wire,
                segment=as_int(r[10]),
            )
            for r in brs
        ),
        watermarks=tuple(
            WatermarkRowView(
                account_id=as_str(r[0]),
                segment=as_int(r[1]),
                last_applied_seq=as_int(r[2]),
                replay_head_seq=as_int(r[3]),
                resync_next_seq=as_opt_int(r[4]),
                verified_seq=as_int(r[5]),
                verified_by=as_str(r[6]),
                baseline_id=as_opt_str(r[7]),
                observe_all=bool(as_int(r[8])),
                domain=wire,
            )
            for r in wms
        ),
        replay_marks=tuple(
            ReplayMarkRowView(
                account_id=as_str(r[0]),
                segment=as_int(r[1]),
                broker_session_gen=as_str(r[2]),
                start_cursor_seq=as_int(r[3]),
                cursor_seq=as_int(r[4]),
                trusted_origin=bool(as_int(r[5])),
                recorded_us=as_int(r[6]),
                domain=wire,
            )
            for r in marks
        ),
    )


def account_gate_view(
    conn: sqlite3.Connection, account_id: str, account_type: AccountType, readiness: Readiness, actor_ready: bool
) -> AccountGateView:
    """Durable gate (barriers / UNKNOWN / pauses) AND the live Actor gate; reasons list every closing cause."""
    gate = orders.account_gate(conn, account_id)
    reasons = list(gate.reasons)
    if not actor_ready:
        reasons.append(f"actor:{readiness.value}")
    open_barriers = scalar_int(
        conn,
        "SELECT COUNT(*) FROM resync_barriers WHERE account_id = ? AND state != 'VERIFIED'",
        (account_id,),
    )
    unknown = scalar_int(
        conn, "SELECT COUNT(*) FROM outbound_orders WHERE account_id = ? AND dispatch_state = 'UNKNOWN'", (account_id,)
    )
    return AccountGateView(
        account_id=account_id,
        account_type=account_type,
        gate_open=gate.open and actor_ready,
        readiness=readiness,
        open_barriers=open_barriers,
        unknown_cnt=unknown,
        reasons=tuple(r[:64] for r in reasons[:16]),
    )


def _gen_view(r: tuple[object, ...]) -> GenerationSummaryView:
    return GenerationSummaryView(
        generation=as_int(r[0]),
        state=cast(Literal["REGISTERED", "ACTIVE", "RETIRED"], as_str(r[1])),
        entry_point=as_str(r[2]),
        wheel_sha256=as_str(r[3]),
        env_id=as_str(r[4]),
        params_hash=as_str(r[5]),
        book_cfg_hash=as_str(r[6]),
        spec_hash=as_str(r[7]),
        registered_us=as_int(r[8]),
        promoted_us=as_opt_int(r[9]),
    )


def strategy_catalog(conn: sqlite3.Connection, strategy_id: str | None, *, recent: int = 3) -> StrategyCatalogView:
    sql = (
        "SELECT s.strategy_id, s.desired_state, s.desired_ver, s.stop_reason, s.cleared, a.active_generation,"
        " (SELECT MAX(generation) FROM strategy_generations g WHERE g.strategy_id = s.strategy_id),"
        " s.last_run_boot_seq, s.last_run_generation, s.last_run_prev_exit, s.note,"
        " (SELECT MAX(book_ver) FROM book_versions v WHERE v.strategy_id = s.strategy_id)"
        " FROM strategies s LEFT JOIN strategy_active_gen a ON a.strategy_id = s.strategy_id"
    )
    rows = (
        fetch_all(conn, sql + " WHERE s.strategy_id = ?", (strategy_id,))
        if strategy_id is not None
        else fetch_all(conn, sql + " ORDER BY s.strategy_id")
    )
    items: list[StrategyCatalogItem] = []
    for r in rows:
        sid = as_str(r[0])
        last_run = None
        if r[7] is not None and r[8] is not None and r[9] is not None:
            last_run = LastRunRef(
                boot_seq=as_int(r[7]),
                generation=as_int(r[8]),
                prev_exit=cast(Literal["CLEAN", "UNCLEAN"], as_str(r[9])),
            )
        gens = fetch_all(conn, _GEN_SELECT + "ORDER BY generation DESC LIMIT ?", (sid, recent))
        items.append(
            StrategyCatalogItem(
                strategy_id=sid,
                desired_state=cast(Literal["STOPPED", "RUNNING"], as_str(r[1])),
                desired_ver=as_int(r[2]),
                stop_reason=as_opt_str(r[3]),
                cleared=bool(as_int(r[4])),
                active_generation=as_opt_int(r[5]),
                latest_generation=as_opt_int(r[6]),
                last_run=last_run,
                note=as_opt_str(r[10]) or "",
                recent_generations=tuple(_gen_view(g) for g in gens),
                book_ver=as_opt_int(r[11]),
            )
        )
    if strategy_id is not None and not items:
        raise CtlError(CtlCode.E_NOT_FOUND, "strategy_id")
    return StrategyCatalogView(items=tuple(items))


def strategy_generations(
    conn: sqlite3.Connection, strategy_id: str, before: int | None, limit: int
) -> StrategyGenerationsPage:
    args: tuple[object, ...] = (strategy_id, before, limit + 1) if before is not None else (strategy_id, limit + 1)
    cond = "AND generation < ? " if before is not None else ""
    rows = fetch_all(conn, _GEN_SELECT + cond + "ORDER BY generation DESC LIMIT ?", args)
    items = tuple(_gen_view(r) for r in rows[:limit])
    nxt = items[-1].generation if len(rows) > limit and items else None
    return StrategyGenerationsPage(strategy_id=strategy_id, items=items, next_before=nxt)


def config_blob(conn: sqlite3.Connection, kind: str, digest: str) -> ConfigBlobView:
    row = fetch_one(conn, "SELECT body, created_us FROM config_blobs WHERE kind = ? AND sha256 = ?", (kind, digest))
    if row is None:
        raise CtlError(CtlCode.E_NOT_FOUND, "sha256")
    return ConfigBlobView(
        kind=cast(Literal["PARAMS", "BOOK_CONFIG"], kind), sha256=digest, body=as_str(row[0]), created_us=as_int(row[1])
    )


# ----------------------------------------------------------------------------- ledger / intents / baselines

_CASH_SELECT = (
    "SELECT account_id, strategy_id, book_id, budget_cap_e4, settled_cash_e4, reserved_cash_e4, pending_fill_cash_e4,"
    " fee_est_e4, commission_obs_e4, commission_obs_missing_cnt, fee_settled_e4, fee_adj_e4, realized_pnl_e4"
    " FROM book_ledger_cash "
)
_POS_SELECT = (
    "SELECT account_id, strategy_id, book_id, symbol, total_qty, yesterday_sellable_qty, today_bought_qty,"
    " reserved_sell_qty, pending_fill_signed_qty, avg_cost_e4 FROM book_ledger_positions "
)
_INTENT_SELECT = (
    "SELECT cid, account_id, strategy_id, book_id, generation, target_id, symbol, biz, qty, filled_qty, price_e4,"
    " dispatch_state, gateway_state, cancel_state, created_us FROM outbound_orders "
)


def _cash_rows(rows: list[tuple[object, ...]]) -> tuple[BookCashRowView, ...]:
    return tuple(
        BookCashRowView(
            account_id=as_str(r[0]),
            strategy_id=as_str(r[1]),
            book=as_str(r[2]),
            budget_cap_e4=as_int(r[3]),
            settled_cash_e4=as_int(r[4]),
            reserved_cash_e4=as_int(r[5]),
            pending_fill_cash_e4=as_int(r[6]),
            fee_est_e4=as_int(r[7]),
            commission_obs_e4=as_int(r[8]),
            commission_obs_missing_cnt=as_int(r[9]),
            fee_settled_e4=as_int(r[10]),
            fee_adj_e4=as_int(r[11]),
            realized_pnl_e4=as_int(r[12]),
        )
        for r in rows
    )


def _pos_rows(rows: list[tuple[object, ...]]) -> tuple[BookPositionRowView, ...]:
    return tuple(
        BookPositionRowView(
            account_id=as_str(r[0]),
            strategy_id=as_str(r[1]),
            book=as_str(r[2]),
            symbol=as_str(r[3]),
            total_qty=as_int(r[4]),
            yesterday_sellable_qty=as_int(r[5]),
            today_bought_qty=as_int(r[6]),
            reserved_sell_qty=as_int(r[7]),
            pending_fill_signed_qty=as_int(r[8]),
            avg_cost_e4=as_int(r[9]),
        )
        for r in rows
    )


def book_ledger(conn: sqlite3.Connection, account_id: str) -> BookLedgerView:
    cash = fetch_all(conn, _CASH_SELECT + "WHERE account_id = ? ORDER BY strategy_id, book_id", (account_id,))
    pos = fetch_all(conn, _POS_SELECT + "WHERE account_id = ? ORDER BY strategy_id, book_id, symbol", (account_id,))
    return BookLedgerView(account_id=account_id, cash_rows=_cash_rows(cash), position_rows=_pos_rows(pos))


def _pos_or_none(value: object) -> int | None:
    v = as_opt_int(value)
    return v if v is not None and v > 0 else None


_OPEN_WHERE = "WHERE account_id = ? AND is_closed = 0 AND dispatch_state != 'ABORTED_BEFORE_SEND' "


def open_intents(conn: sqlite3.Connection, account_id: str, *, bounded: bool = True) -> OpenIntentsResult:
    """Open intents in stable `(created_us, cid)` order.

    With `bounded_intents` the first 512 are returned with `truncated`/`total`; without it a larger set is
    `E_UNSUPPORTED{NEEDS_BOUNDED_INTENTS}` (an old reader must never take a silently cut list as complete).
    """
    total = scalar_int(
        conn,
        "SELECT COUNT(*) FROM outbound_orders WHERE account_id = ? AND is_closed = 0"
        " AND dispatch_state != 'ABORTED_BEFORE_SEND'",
        (account_id,),
    )
    if total > OPEN_INTENTS_MAX_ITEMS and not bounded:
        raise CtlError(CtlCode.E_UNSUPPORTED, "open_intents", reason="NEEDS_BOUNDED_INTENTS")
    rows = fetch_all(
        conn,
        _INTENT_SELECT + _OPEN_WHERE + "ORDER BY created_us, cid LIMIT ?",
        (account_id, OPEN_INTENTS_MAX_ITEMS),
    )
    items: list[OpenIntentView] = []
    for r in rows:
        biz = OrderBiz(as_str(r[7]))
        gw = as_opt_str(r[12])
        items.append(
            OpenIntentView(
                cid=as_str(r[0]),
                account_id=as_str(r[1]),
                strategy_id=as_str(r[2]),
                book=as_str(r[3]),
                generation=as_int(r[4]),
                target_id=as_int(r[5]),
                symbol=as_opt_str(r[6]),
                biz=biz,
                side=biz_side(biz),
                qty=_pos_or_none(r[8]),
                filled_qty=as_int(r[9]),
                price_e4=_pos_or_none(r[10]),
                dispatch_state=DispatchState(as_str(r[11])),
                gateway_state=None if gw is None else OrderState(gw),
                cancel_state=CancelState(as_str(r[13])),
                created_us=as_int(r[14]),
            )
        )
    if not bounded:
        return OpenIntentsResult(items=tuple(items))
    return OpenIntentsResult(items=tuple(items), truncated=total > len(items), total=total)


def ledger_detail(conn: sqlite3.Connection, strategy_id: str | None) -> LedgerDetailView:
    where, args = ("WHERE strategy_id = ? ", (strategy_id,)) if strategy_id is not None else ("", ())
    cash = fetch_all(conn, _CASH_SELECT + where + "ORDER BY account_id, strategy_id, book_id", args)
    pos = fetch_all(conn, _POS_SELECT + where + "ORDER BY account_id, strategy_id, book_id, symbol", args)
    locks = fetch_all(
        conn,
        "SELECT l.entity_id, l.symbol, l.side, l.account_id, l.local_order_id FROM symbol_direction_locks l"
        " JOIN outbound_orders o ON o.local_order_id = l.local_order_id"
        " WHERE ? IS NULL OR o.strategy_id = ? ORDER BY l.entity_id, l.symbol, l.local_order_id",
        (strategy_id, strategy_id),
    )
    un_cash = {
        as_str(r[0]): as_int(r[1]) for r in fetch_all(conn, "SELECT account_id, cash_delta_e4 FROM unallocated_cash")
    }
    un_pos: dict[str, list[tuple[str, int]]] = {}
    for r in fetch_all(
        conn, "SELECT account_id, symbol, total_qty FROM unallocated_positions ORDER BY account_id, symbol"
    ):
        un_pos.setdefault(as_str(r[0]), []).append((as_str(r[1]), as_int(r[2])))
    unallocated = tuple(
        UnallocatedView(account_id=a, cash_delta_e4=un_cash.get(a, 0), positions=tuple(un_pos.get(a, ())))
        for a in sorted(set(un_cash) | set(un_pos))
    )
    return LedgerDetailView(
        cash_rows=_cash_rows(cash),
        position_rows=_pos_rows(pos),
        direction_locks=tuple(
            DirectionLockView(
                entity_id=as_str(r[0]),
                symbol=as_str(r[1]),
                side=cast(Literal["BUY", "SELL"], as_str(r[2])),
                account_id=as_str(r[3]),
                local_order_id=as_int(r[4]),
            )
            for r in locks
        ),
        unallocated=unallocated,
    )


def baselines(conn: sqlite3.Connection, *, limit: int = 500) -> BaselinesView:
    mb = fetch_all(
        conn,
        "SELECT baseline_id, barrier_id, account_id, scope_level, symbol, covered_seq, evidence_sha256, evidence_ref,"
        " operator, approved_us FROM manual_baselines ORDER BY approved_us DESC LIMIT ?",
        (limit,),
    )
    an = fetch_all(
        conn,
        "SELECT anomaly_id, account_id, kind, symbol, resolved, detected_us FROM external_anomaly_audit"
        " WHERE resolved = 0 ORDER BY anomaly_id LIMIT ?",
        (limit,),
    )
    return BaselinesView(
        manual_baselines=tuple(
            ManualBaselineView(
                baseline_id=as_str(r[0]),
                barrier_id=as_int(r[1]),
                account_id=as_str(r[2]),
                scope_level=cast(Literal["ACCOUNT", "SYMBOL"], as_str(r[3])),
                symbol=as_opt_str(r[4]),
                covered_seq=as_opt_int(r[5]),
                evidence_sha256=as_str(r[6]),
                evidence_ref=as_str(r[7]),
                operator=as_str(r[8]),
                approved_us=as_int(r[9]),
            )
            for r in mb
        ),
        open_anomalies=tuple(
            AnomalyRowView(
                anomaly_id=as_int(r[0]),
                account_id=as_str(r[1]),
                kind=as_str(r[2]),
                symbol=as_opt_str(r[3]),
                resolved=bool(as_int(r[4])),
                detected_us=as_int(r[5]),
            )
            for r in an
        ),
    )


# ----------------------------------------------------------------------------- target detail / activity / env refs


def _signed_open_for_target(conn: sqlite3.Connection, key: tuple[object, ...]) -> dict[tuple[str, str], int]:
    rows = fetch_all(
        conn,
        "SELECT account_id, symbol, SUM(CASE WHEN biz IN ('BUY','COLLATERAL_BUY') THEN qty - filled_qty"
        " ELSE filled_qty - qty END) FROM outbound_orders WHERE is_closed = 0"
        " AND dispatch_state != 'ABORTED_BEFORE_SEND' AND strategy_id = ? AND book_id = ? AND generation = ?"
        " AND target_id = ? GROUP BY account_id, symbol",
        key,
    )
    return {(as_str(r[0]), as_str(r[1])): as_int(r[2]) for r in rows if r[1] is not None}


def target_detail(conn: sqlite3.Connection, p: TargetDetailParams) -> TargetDetailView:
    key = (p.strategy_id, p.book, p.generation, p.target_id)
    row = fetch_one(
        conn,
        "SELECT state, state_ver, abs_deadline_us, payload FROM strategy_targets WHERE strategy_id = ? AND book_id = ?"
        " AND generation = ? AND target_id = ?",
        key,
    )
    if row is None:
        raise CtlError(CtlCode.E_NOT_FOUND, "target_id")
    payload = json.loads(as_str(row[3]))
    legs = {str(leg["symbol"]): leg.get("qty") for leg in payload.get("legs", []) if isinstance(leg, dict)}
    accounts = [r.account_id for r in strategies.book_config_for(conn, p.strategy_id, p.generation).routes]
    held = {
        (as_str(r[0]), as_str(r[1])): as_int(r[2])
        for r in fetch_all(
            conn,
            "SELECT account_id, symbol, total_qty FROM book_ledger_positions WHERE strategy_id = ? AND book_id = ?",
            (p.strategy_id, p.book),
        )
    }
    flight = _signed_open_for_target(conn, key)
    symbols = sorted(set(legs) | {s for (_, s), q in held.items() if q} | {s for (_, s) in flight})
    routes: list[TargetLegRouteView] = []
    for acct in accounts:
        for sym in symbols:
            h, f = held.get((acct, sym), 0), flight.get((acct, sym), 0)
            want = legs.get(sym)
            # per-account desired is only exact for a single-route book; otherwise report the committed path
            desired = want if len(accounts) == 1 and isinstance(want, int) else h + f
            routes.append(TargetLegRouteView(account_id=acct, symbol=sym, desired=desired, held=h, in_flight=f))
    parents = fetch_all(
        conn,
        "SELECT o.parent_id, o.account_id, o.symbol, o.algo_name, p.total_qty, COUNT(*), SUM(o.filled_qty),"
        " MAX(CASE WHEN o.is_closed = 0 THEN o.cid END), p.state FROM outbound_orders o"
        " JOIN parent_orders p ON p.parent_id = o.parent_id WHERE o.strategy_id = ? AND o.book_id = ?"
        " AND o.generation = ? AND o.target_id = ? GROUP BY o.parent_id ORDER BY o.parent_id",
        key,
    )
    return TargetDetailView(
        strategy_id=p.strategy_id,
        book=p.book,
        generation=p.generation,
        target_id=p.target_id,
        state=TargetState(as_str(row[0])),
        state_ver=as_int(row[1]),
        abs_deadline_us=as_opt_int(row[2]),
        routes=tuple(routes),
        parents=tuple(
            ParentProgressView(
                parent_id=as_str(r[0]),
                account_id=as_str(r[1]),
                symbol=as_str(r[2]),
                algo_name=as_str(r[3]),
                total_qty=as_int(r[4]),
                emitted_slices=as_int(r[5]),
                filled_qty=as_int(r[6]),
                active_cid=as_opt_str(r[7]),
                state=as_str(r[8]),
            )
            for r in parents
        ),
    )


def _activity_rows(conn: sqlite3.Connection, p: ActivityParams) -> list[tuple[object, ...]]:
    args: tuple[object, ...] = (p.strategy_id, p.strategy_id, p.before, p.before, p.limit + 1)
    if p.kind == "targets":
        return fetch_all(
            conn,
            "SELECT strategy_id || '/' || book_id || '/' || generation || '/' || target_id, created_us, NULL,"
            " strategy_id, book_id, generation, target_id, NULL, state || ' ' || mode FROM strategy_targets t"
            " WHERE (? IS NULL OR strategy_id = ?) AND (? IS NULL OR created_us < ?)"
            " AND (? IS NULL OR EXISTS (SELECT 1 FROM outbound_orders o WHERE o.account_id = ?"
            " AND o.strategy_id = t.strategy_id AND o.book_id = t.book_id AND o.target_id = t.target_id))"
            " ORDER BY created_us DESC, target_id DESC LIMIT ?",
            (*args[:4], p.account_id, p.account_id, args[4]),
        )
    if p.kind == "orders":
        return fetch_all(
            conn,
            "SELECT cid, created_us, account_id, strategy_id, book_id, generation, target_id, symbol,"
            " biz || ' ' || COALESCE(qty, 0) || '@' || COALESCE(price_e4, 0) || ' ' || dispatch_state"
            " FROM outbound_orders WHERE (? IS NULL OR strategy_id = ?) AND (? IS NULL OR created_us < ?)"
            " AND (? IS NULL OR account_id = ?) ORDER BY created_us DESC, local_order_id DESC LIMIT ?",
            (*args[:4], p.account_id, p.account_id, args[4]),
        )
    return fetch_all(
        conn,
        "SELECT 't' || t.id, t.applied_us, t.account_id, o.strategy_id, o.book_id, o.generation, o.target_id,"
        " t.symbol, t.side || ' ' || t.qty || '@' || t.price_e4 FROM applied_trades t JOIN outbound_orders o"
        " ON o.cid = t.cid AND o.broker_id = t.broker_id AND o.gateway_id = t.gateway_id"
        " AND o.exec_identity = t.exec_identity WHERE (? IS NULL OR o.strategy_id = ?)"
        " AND (? IS NULL OR t.applied_us < ?) AND (? IS NULL OR t.account_id = ?)"
        " ORDER BY t.applied_us DESC, t.id DESC LIMIT ?",
        (*args[:4], p.account_id, p.account_id, args[4]),
    )


def activity(conn: sqlite3.Connection, p: ActivityParams) -> ActivityPage:
    rows = _activity_rows(conn, p)
    items = tuple(
        ActivityRecordView(
            kind=p.kind,
            record_id=as_str(r[0])[:64],
            ts_us=as_int(r[1]),
            account_id=as_opt_str(r[2]),
            strategy_id=as_str(r[3]),
            book=as_str(r[4]),
            generation=as_int(r[5]),
            target_id=as_int(r[6]),
            symbol=as_opt_str(r[7]),
            summary=as_str(r[8])[:64],
        )
        for r in rows[: p.limit]
    )
    nxt = items[-1].ts_us if len(rows) > p.limit and items else None
    return ActivityPage(items=items, next_before=nxt)


def data_subscribers(
    subscribers: Sequence[DataSubscriberView], *, after: str | None, limit: int
) -> DataSubscribersPage:
    """Cursor page over the latest qp-data health frame's subscribers, ordered by `strategy_id`."""
    ordered = sorted(subscribers, key=lambda s: s.strategy_id)
    if after is not None:
        ordered = [s for s in ordered if s.strategy_id > after]
    items = tuple(ordered[:limit])
    return DataSubscribersPage(items=items, next_cursor=items[-1].strategy_id if len(ordered) > limit else None)


def env_refs(conn: sqlite3.Connection, env_id: str | None) -> EnvRefsView:
    rows = fetch_all(
        conn,
        "SELECT env_id, strategy_id, generation FROM strategy_generations WHERE ? IS NULL OR env_id = ?"
        " ORDER BY env_id, strategy_id, generation",
        (env_id, env_id),
    )
    refs: dict[str, list[str]] = {}
    for r in rows:
        refs.setdefault(as_str(r[0]), []).append(f"{as_str(r[1])}@{as_int(r[2])}")
    return EnvRefsView(
        catalog_ver=scalar_int(conn, "SELECT COUNT(*) FROM strategy_generations"),
        items=tuple(EnvRefItem(env_id=e, refs=tuple(v)) for e, v in sorted(refs.items())),
    )
