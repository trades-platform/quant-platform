"""First-result projection shared by write responses and the read-only `audit_receipt` view.

`project_result(action, result, audit_id)` is the single mapping from a committed `audit_log.result_json` to
the typed qp-ctl result, so a write response, its same-boot replay and its receipt are always identical.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping

import msgspec

from qp_contracts.ctl.actions import (
    RECEIPT_FIELD_BY_ACTION,
    AcceptedOpResult,
    AuditReceiptView,
    BarrierCloseResult,
    OkResult,
    PauseResult,
    StratDeployResult,
)
from qp_contracts.ctl.errors import CtlCode
from qp_contracts.model.ctl_views import AuditEntryView, FreezeAck
from qp_exec.ctl import views
from qp_exec.ctl.errors import CtlError
from qp_exec.journal.rows import as_int, as_opt_str, as_str, fetch_one

UNPROJECTABLE = "RECEIPT_UNPROJECTABLE"


def result_int(result: Mapping[str, object], key: str) -> int:
    value = result.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise CtlError(CtlCode.E_INTERNAL, key, "missing integer in stored result", reason=UNPROJECTABLE)
    return value


def _str(result: Mapping[str, object], key: str) -> str:
    value = result.get(key)
    if not isinstance(value, str):
        raise CtlError(CtlCode.E_INTERNAL, key, "missing string in stored result", reason=UNPROJECTABLE)
    return value


def project_result(action: str, result: Mapping[str, object], audit_id: int) -> msgspec.Struct:
    """Typed first result of a committed write; a missing key is `E_INTERNAL{RECEIPT_UNPROJECTABLE}`."""
    field = RECEIPT_FIELD_BY_ACTION.get(action)
    if field == "pause":
        return PauseResult(
            pause_id=_str(result, "pause_id"), pause_ver=result_int(result, "pause_ver"), audit_id=audit_id
        )
    if field == "freeze":
        return FreezeAck(
            barrier_id=result_int(result, "barrier_id"),
            barrier_state_ver=result_int(result, "barrier_state_ver"),
            audit_id=audit_id,
        )
    if field == "deploy":
        return StratDeployResult(
            strategy_id=_str(result, "strategy_id"),
            generation=result_int(result, "generation"),
            spec_hash=_str(result, "spec_hash"),
            audit_id=audit_id,
        )
    if field == "accepted":
        return AcceptedOpResult(operation_id=_str(result, "operation_id"), audit_id=audit_id)
    if field == "barrier":
        return BarrierCloseResult(
            barrier_id=result_int(result, "barrier_id"),
            barrier_state_ver=result_int(result, "barrier_state_ver"),
            baseline_id=_str(result, "baseline_id"),
            audit_id=audit_id,
        )
    if field == "ok":
        return OkResult()
    raise CtlError(CtlCode.E_INTERNAL, "action", f"no receipt projection for {action!r}", reason=UNPROJECTABLE)


_RECEIPT_SELECT = (
    "SELECT audit_id, request_key, action, scope_key, target_ref, operation_id, os_user, peer_pid, result_code,"
    " ts_us, digest, result_json FROM audit_log WHERE request_key = ?"
)


def audit_receipt(
    conn: sqlite3.Connection, request_key: str, *, boot_seq: int, boot_audit_id: int, now_us: int
) -> AuditReceiptView:
    """Read-only receipt: the committed first result for `request_key`, or NOT_FOUND (never re-executes)."""
    row = fetch_one(conn, _RECEIPT_SELECT, (request_key,))
    if row is None:
        return AuditReceiptView(request_key=request_key, state="NOT_FOUND", boot_seq=boot_seq, as_of_us=now_us)
    audit_id = as_int(row[0])
    action = as_str(row[2])
    operation_id = as_opt_str(row[5])
    entry = AuditEntryView(
        audit_id=audit_id,
        request_key=as_str(row[1]),
        action=action,
        scope_key=as_str(row[3]),
        target_ref=as_str(row[4]),
        operation_id=operation_id,
        os_user=as_str(row[6]),
        peer_pid=as_int(row[7]),
        result_code=as_str(row[8]),
        ts_us=as_int(row[9]),
    )
    try:
        stored = json.loads(as_str(row[11]))
    except ValueError as exc:
        raise CtlError(CtlCode.E_INTERNAL, "result_json", reason=UNPROJECTABLE) from exc
    if not isinstance(stored, dict):
        raise CtlError(CtlCode.E_INTERNAL, "result_json", reason=UNPROJECTABLE)
    projected = project_result(action, stored, audit_id)
    field = RECEIPT_FIELD_BY_ACTION[action]
    op = None
    if operation_id is not None:
        op_row = fetch_one(conn, views.OP_SELECT + "WHERE operation_id = ?", (operation_id,))
        op = None if op_row is None else views.op_view(op_row)
    fields: dict[str, object] = {field: projected}
    return AuditReceiptView(
        request_key=request_key,
        state="COMMITTED",
        boot_seq=boot_seq,
        as_of_us=now_us,
        same_boot=audit_id >= boot_audit_id,
        entry=entry,
        digest=as_str(row[10]),
        operation=op,
        **fields,  # type: ignore[arg-type]
    )
