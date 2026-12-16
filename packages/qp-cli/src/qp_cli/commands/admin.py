"""`qp admin ...`: qp-ctl/1 operator commands (doc/02 §9.3, doc/04 §5, doc/06 §4).

CLI-only open-door actions (`barrier-close`, `unfreeze`, `shutdown-verify`, non-MANUAL `resume`) live here and
nowhere in qp-web. `barrier-close` is ACCOUNT-scope only and `unfreeze` is SYMBOL-scope only: the CLI builds
the scope key itself and refuses a barrier whose level/account/symbol does not match before sending anything.

Every write prints its `request_key` first; on a timeout the outcome is unknown and the operator re-queries
(`qp admin operation --request-key K`) instead of blindly re-sending. Re-sending with `--request-key K` is
safe: the server returns the first result for the same key and digest.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import msgspec

from qp_cli import exitcodes
from qp_cli.config import PlatformConfig
from qp_cli.ctlclient import CtlCallError, CtlSession, CtlTimeout, CtlUnavailable, new_request_key
from qp_cli.output import emit, note
from qp_cli.runstate import ExecStatusFile, classify_exec
from qp_contracts.ctl.actions import (
    BarrierCloseParams,
    EmptyParams,
    FreezeParams,
    OperationQueryParams,
    PauseParams,
    ResumeParams,
    ShutdownAbortParams,
    ShutdownParams,
    ShutdownVerifyParams,
)
from qp_contracts.ctl.errors import CtlCode
from qp_contracts.ctl.scope import cli_scope, format_scope_key, parse_scope_key
from qp_contracts.enums import FreezeReason, PauseKind
from qp_contracts.model.ctl_views import BarriersView, EvidenceBlob

MAX_EVIDENCE_BYTES = 1 << 20
_SHORT_SAFE = re.compile(r"[^!-~]")


class AdminUsageError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class AdminRequest:
    action: str
    params: msgspec.Struct
    scope_key: str


def compact_json(text: str) -> str:
    """Valid JSON -> single line: drop insignificant whitespace outside strings, keep every token verbatim.

    Raw control characters can only appear outside strings as JSON whitespace (inside strings they are invalid
    JSON), so the result has none; DEL (allowed raw by JSON, refused by the wire prescan) is escaped.
    """
    json.loads(text)
    out: list[str] = []
    in_str = escaped = False
    for ch in text:
        if in_str:
            out.append("\\u007f" if ch == "\x7f" else ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
            out.append(ch)
        elif ch not in " \t\r\n":
            out.append(ch)
    return "".join(out)


def csv_evidence_json(text: str, source_sha256: str) -> str:
    """Multi-line CSV -> one-line JSON `{"format":"csv","rows":[...],"source_sha256":...}` (lossless rows)."""
    rows = list(csv.reader(io.StringIO(text, newline="")))
    body = json.dumps(
        {"format": "csv", "rows": rows, "source_sha256": source_sha256},
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return body.replace("\x7f", "\\u007f")


def load_evidence(path: Path, *, captured_us: int | None = None) -> EvidenceBlob:
    """Broker-terminal export -> EvidenceBlob whose content is one control-character-free line.

    qp-ctl/1 strings may not carry control characters, so a `.json` export is compacted to one line and a
    `.csv` export is carried as JSON rows (media type application/json) plus the original file's SHA-256.
    """
    suffix = path.suffix.lower()
    if suffix not in (".csv", ".json"):
        raise AdminUsageError("evidence must be a .csv or .json export from the broker terminal")
    raw = path.read_bytes()
    if len(raw) > MAX_EVIDENCE_BYTES:
        raise AdminUsageError(f"evidence file exceeds {MAX_EVIDENCE_BYTES} bytes")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise AdminUsageError("evidence file must be UTF-8") from None
    try:
        content = compact_json(text) if suffix == ".json" else csv_evidence_json(text, hashlib.sha256(raw).hexdigest())
    except (ValueError, csv.Error) as exc:
        raise AdminUsageError(f"evidence file is not valid {suffix[1:].upper()}: {exc}") from None
    ref = _SHORT_SAFE.sub("_", path.name)[:64].strip("_") or "evidence"
    when = captured_us if captured_us is not None else int(path.stat().st_mtime * 1_000_000)
    return EvidenceBlob(media_type="application/json", content=content, captured_us=when, source_ref=ref)


def account_scope(account: str) -> str:
    return format_scope_key(parse_scope_key(f"ACCOUNT:{account}"))


def symbol_scope(account: str, symbol: str) -> str:
    return format_scope_key(parse_scope_key(f"SYMBOL:{account}:{symbol}"))


def build_request(args: argparse.Namespace) -> AdminRequest:
    """Pure mapping argv -> (action, params, scope_key); raises AdminUsageError on any scope misuse."""
    cmd = args.admin_cmd
    try:
        if cmd == "pause":
            scope = cli_scope(args.scope, args.target)
            return AdminRequest("pause", PauseParams(cancel_open=args.cancel_open, reason=args.reason), scope)
        if cmd == "resume":
            kind = PauseKind(args.kind) if args.kind else None
            params: msgspec.Struct = ResumeParams(
                pause_id=args.pause_id,
                pause_ver=args.pause_ver,
                reason=args.reason,
                require_kind=kind,
                verify_audit_id=args.verify_audit_id,
            )
            return AdminRequest("resume", params, cli_scope(args.scope, args.target))
        if cmd == "freeze":
            evidence = load_evidence(args.evidence) if args.evidence else None
            scope = symbol_scope(args.account, args.symbol) if args.symbol else account_scope(args.account)
            params = FreezeParams(
                account_id=args.account, symbol=args.symbol, reason=FreezeReason(args.freeze_reason), evidence=evidence
            )
            return AdminRequest("freeze", params, scope)
        if cmd in ("barrier-close", "unfreeze"):
            if cmd == "barrier-close" and getattr(args, "symbol", None):
                raise AdminUsageError("barrier-close is ACCOUNT-scope only; use `qp admin unfreeze` for a symbol")
            if cmd == "unfreeze" and not getattr(args, "symbol", None):
                raise AdminUsageError("unfreeze is SYMBOL-scope only; it needs --symbol")
            evidence = load_evidence(args.evidence, captured_us=args.captured_us)
            params = BarrierCloseParams(
                barrier_id=args.barrier_id, barrier_state_ver=args.barrier_ver, evidence=evidence, reason=args.reason
            )
            if cmd == "barrier-close":
                return AdminRequest("barrier_close", params, account_scope(args.account))
            return AdminRequest("unfreeze", params, symbol_scope(args.account, args.symbol))
        if cmd == "shutdown":
            return AdminRequest("shutdown", ShutdownParams(reason=args.reason), "GLOBAL")
        if cmd == "shutdown-abort":
            abort = ShutdownAbortParams(shutdown_attempt=args.attempt, reason=args.reason)
            return AdminRequest("shutdown_abort", abort, "GLOBAL")
        if cmd == "shutdown-verify":
            params = ShutdownVerifyParams(pause_id=args.pause_id, pause_ver=args.pause_ver, reason=args.reason)
            return AdminRequest("shutdown_verify", params, "GLOBAL")
    except (msgspec.ValidationError, ValueError) as exc:
        if isinstance(exc, AdminUsageError):
            raise
        raise AdminUsageError(str(exc)) from None
    raise AdminUsageError(f"unknown admin command {cmd!r}")


def check_barrier_target(view: BarriersView, req: AdminRequest) -> None:
    """Local guard: the barrier must exist at the level, account (and symbol) the scope names."""
    if req.action not in ("barrier_close", "unfreeze"):
        return
    params = req.params
    if not isinstance(params, BarrierCloseParams):
        return
    scope = parse_scope_key(req.scope_key)
    row = next((b for b in view.barriers if b.barrier_id == params.barrier_id), None)
    if row is None:
        raise AdminUsageError(f"barrier {params.barrier_id} not found")
    want = "ACCOUNT" if req.action == "barrier_close" else "SYMBOL"
    if row.scope_level != want:
        raise AdminUsageError(f"barrier {row.barrier_id} is {row.scope_level}-level; `{req.action}` closes {want} only")
    if row.account_id != scope.account_id:
        raise AdminUsageError(f"barrier {row.barrier_id} belongs to account {row.account_id}, not {scope.account_id}")
    if want == "SYMBOL" and row.symbol != scope.symbol:
        raise AdminUsageError(f"barrier {row.barrier_id} is for {row.symbol}, not {scope.symbol}")


def ctl_target(cfg: PlatformConfig, override: str | None) -> tuple[str | None, ExecStatusFile | None]:
    status = ExecStatusFile.load(cfg.status_path)
    if override:
        return override, status
    return (status.ctl_addr if status is not None else None), status


async def open_session(cfg: PlatformConfig, override: str | None) -> tuple[CtlSession | None, ExecStatusFile | None]:
    addr, status = ctl_target(cfg, override)
    if addr is None:
        return None, status
    try:
        sess = await CtlSession.connect(addr, env=cfg.env, execution_group=cfg.execution_group)
    except CtlUnavailable:
        return None, status
    return sess, status


def report_offline(status: ExecStatusFile | None) -> int:
    view = classify_exec(status, ctl_ok=False)
    emit(
        {
            "exec": view,
            "last_known": None
            if status is None
            else {
                "boot_seq": status.boot_seq,
                "lifecycle_state": status.lifecycle_state,
                "pid": status.pid,
                "sampled_us": status.sampled_us,
                "stale": True,
            },
        }
    )
    if view == "UNREACHABLE":
        note("qp-exec process is alive but qp-ctl is not answering: investigate; never delete exec.db.lock")
    return exitcodes.UNREACHABLE


async def write_action(sess: CtlSession, req: AdminRequest, *, request_key: str | None = None) -> int:
    rk = request_key or new_request_key()
    note(f"{req.action}: request_key={rk} scope={req.scope_key}")
    try:
        result = await sess.write(req.action, req.params, scope_key=req.scope_key, request_key=rk, timeout_s=30.0)
    except CtlTimeout:
        note(f"no response: outcome UNKNOWN. Check with `qp admin operation --request-key {rk}` before retrying")
        return exitcodes.OUTCOME_UNKNOWN
    except CtlUnavailable as exc:
        note(f"connection lost: outcome UNKNOWN ({exc}). Re-check with `qp admin operation --request-key {rk}`")
        return exitcodes.OUTCOME_UNKNOWN
    except CtlCallError as exc:
        emit({"ok": False, "action": req.action, "request_key": rk, "code": exc.code, "field": exc.field})
        if exc.code is CtlCode.E_STALE_CONTEXT:
            note("qp-exec instance changed since it was observed: re-read `qp admin status`; nothing was applied")
        return exitcodes.REFUSED
    emit({"ok": True, "action": req.action, "request_key": rk, "result": result})
    return exitcodes.OK


async def run_admin(cfg: PlatformConfig, args: argparse.Namespace) -> int:
    sess, status = await open_session(cfg, args.ctl)
    if sess is None:
        return report_offline(status)
    try:
        if args.admin_cmd == "status":
            info = await sess.read("runtime_info", EmptyParams())
            barriers = await sess.read("barriers", EmptyParams())
            emit({"exec": "LIVE", "runtime_info": info, "barriers": barriers})
            return exitcodes.OK
        if args.admin_cmd == "barriers":
            emit(await sess.read("barriers", EmptyParams()))
            return exitcodes.OK
        if args.admin_cmd == "operation":
            q = OperationQueryParams(operation_id=args.operation_id, request_key=args.request_key)
            emit(await sess.read("operation", q))
            return exitcodes.OK
        req = build_request(args)
        check_barrier_target(await sess.read("barriers", EmptyParams()), req)
        rc = await write_action(sess, req, request_key=args.request_key)
        if rc == exitcodes.OK and req.action == "shutdown" and args.wait:
            closed = await sess.wait_closed(args.wait)
            note("qp-exec stopped" if closed else "shutdown accepted; qp-exec still draining")
        return rc
    except AdminUsageError as exc:
        note(f"refused locally: {exc}")
        return exitcodes.USAGE
    except CtlCallError as exc:
        emit({"ok": False, "action": exc.action, "code": exc.code, "field": exc.field})
        return exitcodes.REFUSED
    finally:
        await sess.close()


def add_parser(sub: Any) -> None:
    p = sub.add_parser("admin", help="operator actions over qp-ctl/1")
    p.add_argument("--ctl", default=None, help="qp-ctl address 127.0.0.1:<port> (default: from exec.status.json)")
    p.add_argument("--request-key", default=None, help="reuse a request key (safe idempotent retry)")
    a = p.add_subparsers(dest="admin_cmd", required=True)
    a.add_parser("status", help="runtime_info + barriers (or last-known state when qp-exec is offline)")
    a.add_parser("barriers", help="list barriers")
    op = a.add_parser("operation", help="query a long operation / request outcome")
    op.add_argument("--operation-id", default=None)

    pa = a.add_parser("pause", help="close the gate (pause) for a scope")
    pa.add_argument("--scope", required=True, choices=("GLOBAL", "ACCOUNT", "STRATEGY", "BOOK"))
    pa.add_argument("--target", default=None, help="ACCOUNT: <acct>; STRATEGY: <sid>; BOOK: <sid>:<book>")
    pa.add_argument("--cancel-open", action="store_true")
    pa.add_argument("--reason", required=True)

    re_ = a.add_parser("resume", help="lift a pause (exact pause_id/pause_ver)")
    re_.add_argument("--pause-id", required=True)
    re_.add_argument("--pause-ver", type=int, required=True)
    re_.add_argument("--kind", choices=("MANUAL", "SHUTDOWN", "EMERGENCY"), default=None)
    re_.add_argument("--verify-audit-id", type=int, default=None)
    re_.add_argument("--scope", default="GLOBAL", choices=("GLOBAL", "ACCOUNT", "STRATEGY", "BOOK"))
    re_.add_argument("--target", default=None)
    re_.add_argument("--reason", required=True)

    fr = a.add_parser("freeze", help="freeze an account (or one symbol of it)")
    fr.add_argument("--account", required=True)
    fr.add_argument("--symbol", default=None)
    fr.add_argument("--freeze-reason", default="OPERATOR", choices=[r.value for r in FreezeReason])
    fr.add_argument("--evidence", type=Path, default=None)

    for name, helptext in (
        ("barrier-close", "close an ACCOUNT-level barrier with broker-terminal evidence"),
        ("unfreeze", "close a SYMBOL-level barrier with broker-terminal evidence"),
    ):
        bc = a.add_parser(name, help=helptext)
        bc.add_argument("--account", required=True)
        if name == "unfreeze":
            bc.add_argument("--symbol", required=True)
        bc.add_argument("--barrier-id", type=int, required=True)
        bc.add_argument("--barrier-ver", type=int, required=True)
        bc.add_argument("--evidence", type=Path, required=True)
        bc.add_argument("--captured-us", type=int, default=None)
        bc.add_argument("--reason", required=True)

    sd = a.add_parser("shutdown", help="drain and stop qp-exec (state-idempotent)")
    sd.add_argument("--reason", default="operator shutdown")
    sd.add_argument("--wait", type=float, default=0.0, help="seconds to wait for qp-exec to stop")
    sa = a.add_parser("shutdown-abort", help="abort a DRAINING shutdown attempt")
    sa.add_argument("--attempt", type=int, required=True)
    sa.add_argument("--reason", required=True)
    sv = a.add_parser("shutdown-verify", help="verify a SHUTDOWN pause after a clean stop")
    sv.add_argument("--pause-id", required=True)
    sv.add_argument("--pause-ver", type=int, required=True)
    sv.add_argument("--reason", required=True)
