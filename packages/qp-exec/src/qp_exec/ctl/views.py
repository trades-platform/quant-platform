"""Read-only qp-ctl/1 view builders over an independent `mode=ro` journal connection (doc/02 §9.2, doc/03 §8.1).

Every function takes a plain `sqlite3.Connection` and never writes; the server runs them in a worker thread
on a dedicated read-only connection so history queries never block the Actor writer.
"""

from __future__ import annotations

import sqlite3
from typing import Literal, cast

from qp_contracts.ctl.actions import AuditTailParams, OperationQueryParams
from qp_contracts.ctl.errors import CtlCode
from qp_contracts.enums import AccountType, LongOpState, PauseKind, Readiness
from qp_contracts.model.ctl_views import (
    AccountGateView,
    AuditEntryView,
    AuditTailPage,
    BarrierRowView,
    BarriersView,
    ConfigBlobView,
    GenerationSummaryView,
    LastRunRef,
    LongOperationsView,
    LongOperationView,
    PauseRowView,
    ReplayMarkRowView,
    StrategyCatalogItem,
    StrategyCatalogView,
    StrategyGenerationsPage,
    WatermarkRowView,
)
from qp_exec.ctl.errors import CtlError
from qp_exec.journal import orders
from qp_exec.journal.model import ExecDomain
from qp_exec.journal.rows import as_int, as_opt_int, as_opt_str, as_str, fetch_all, fetch_one, scalar_int

_OP_SELECT = (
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


def _op_view(r: tuple[object, ...]) -> LongOperationView:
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
        row = fetch_one(conn, _OP_SELECT + "WHERE operation_id = ?", (params.operation_id,))
    elif params.request_key is not None:
        row = fetch_one(conn, _OP_SELECT + "WHERE request_key = ?", (params.request_key,))
    else:
        raise CtlError(CtlCode.E_INVALID_PARAMS, "operation_id")
    if row is None:
        raise CtlError(CtlCode.E_NOT_FOUND, "operation_id")
    return _op_view(row)


def operations(conn: sqlite3.Connection, *, active_only: bool, limit: int = 200) -> LongOperationsView:
    where = "WHERE state IN ('ACCEPTED','RUNNING') " if active_only else ""
    rows = fetch_all(conn, _OP_SELECT + where + "ORDER BY created_us DESC, operation_id LIMIT ?", (limit,))
    return LongOperationsView(items=tuple(_op_view(r) for r in rows))


def audit_tail(conn: sqlite3.Connection, params: AuditTailParams) -> AuditTailPage:
    clauses: list[str] = []
    args: list[object] = []
    if params.scope is not None:
        clauses.append("(scope_key = ? OR scope_key LIKE ?)")
        args += [params.scope, params.scope + ":%"]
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
        " updated_us FROM resync_barriers WHERE broker_id = ? AND gateway_id = ? AND exec_identity = ?"
        " AND state != 'VERIFIED' ORDER BY barrier_id LIMIT ?",
        (*dom, limit),
    )
    wms = fetch_all(
        conn,
        "SELECT account_id, segment, last_applied_seq, replay_head_seq, resync_next_seq, verified_seq, verified_by,"
        " baseline_id FROM stream_watermarks WHERE broker_id = ? AND gateway_id = ? AND exec_identity = ?"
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
        " s.last_run_boot_seq, s.last_run_generation, s.last_run_prev_exit, s.note"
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
