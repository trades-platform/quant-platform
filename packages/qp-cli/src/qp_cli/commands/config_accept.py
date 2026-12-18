"""Unified accept gate for exec-scope config changes (`qp config accept`, `qp up --accept-config`, `qp exec run`).

Every audited change qp-exec would boot differently with -- account onboarding/rollback (`run/onboard_audit.jsonl`)
and `qp config apply|revert|rollback` of exec-scope keys (`run/config_audit.jsonl`) -- carries a monotonic `seq`
(`run/config.seq`). Acceptance is a watermark: `run/config_accept.json` holds the highest accepted seq `A` plus the
accepted `exec_config_sha256` / `managed_exec_sha256`. `qp exec run` refuses to boot (read-only check: no lock, no
write) when

1. a change with `seq > A` exists, or (no snapshot yet) a pre-seq onboarding/rollback is unaccepted under the original
   byte rule (legacy records are never rewritten): `E_CONFIG_UNACCEPTED`;
2. the exec-scope entries of the machine-written `qp.managed.toml` differ from the accepted ones (hand edit outside the
   audit trail): `E_CONFIG_MANAGED_EDITED`, cleared by `accept --manual` or `qp config revert/rollback`.

Hand edits of qp.toml itself are trusted (terminal) and never gated. Accepting appends `ACCEPT_CONFIG` to
`run/config_audit.jsonl` (with its own seq) and atomically replaces the snapshot; audit files are append-only.
Web acceptance (`[web].config_management = "web_accept"`) additionally needs qp-exec to be stopped (checked under
`run/launch.lock`, then `run/config.lock`), the typed `ACCEPT <sha8>` text and, for account onboardings, the gateway
confirmation and `[web].account_onboarding`.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from qp_cli.commands import account as acc
from qp_cli.commands import config_write as cw
from qp_cli.config import ZERO_SHA256, LayeredConfig, PlatformConfig, load_config_layers
from qp_cli.deploy.locks import FileLock
from qp_cli.runstate import ExecStatusFile, read_json, write_json_atomic

ACCEPT_FILE = "config_accept.json"
ACCEPT_CONFIG = "ACCEPT_CONFIG"
ONBOARD_CHANGES = (acc.ONBOARD_ACCOUNT, acc.ROLLBACK_ONBOARD)
CONFIG_CHANGES = (cw.APPLY, cw.REVERT, cw.ROLLBACK)
E_UNACCEPTED = "E_CONFIG_UNACCEPTED"
E_MANAGED_EDITED = "E_CONFIG_MANAGED_EDITED"
_DEC = re.compile(r"^(0|[1-9][0-9]{0,18})$")
_SHA = re.compile(r"^[0-9a-f]{64}$")
_BODY = {"request_key", "expected", "manual", "confirm_text", "gateway_authorized_confirmed"}


def snapshot_path(run_dir: Path) -> Path:
    return run_dir / ACCEPT_FILE


def read_snapshot(run_dir: Path) -> dict[str, Any] | None:
    snap = read_json(snapshot_path(run_dir))
    if not isinstance(snap, dict) or not isinstance(snap.get("accepted_upto_seq"), int):
        return None
    return snap


def _seq(r: dict[str, Any]) -> int | None:
    s = r.get("seq")
    return s if isinstance(s, int) and not isinstance(s, bool) else None


def exec_changes(run_dir: Path, onboard: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Exec-scope change records that carry a seq, oldest first, each tagged with its `log`."""
    out = [{**r, "log": acc.AUDIT_FILE} for r in onboard if r.get("action") in ONBOARD_CHANGES and _seq(r) is not None]
    out += [
        {**r, "log": cw.CONFIG_AUDIT_FILE}
        for r in cw.read_config_audits(run_dir)
        if r.get("action") in CONFIG_CHANGES and r.get("scope") == "exec" and _seq(r) is not None
    ]
    return sorted(out, key=lambda r: _seq(r) or 0)


@dataclass(frozen=True, slots=True)
class GateState:
    upto_seq: int
    accepted_upto_seq: int
    snapshot: dict[str, Any] | None
    unaccepted: list[dict[str, Any]] = field(default_factory=list)
    legacy: list[dict[str, Any]] = field(default_factory=list)
    managed_exec_sha256: str = ZERO_SHA256
    accepted_managed_exec_sha256: str = ZERO_SHA256
    exec_config_sha256: str | None = None
    base_sha256: str = ZERO_SHA256

    @property
    def managed_edited(self) -> bool:
        return self.managed_exec_sha256 != self.accepted_managed_exec_sha256

    @property
    def code(self) -> str | None:
        if self.legacy or self.unaccepted:
            return E_UNACCEPTED
        if self.managed_edited:
            return E_MANAGED_EDITED
        return None

    @property
    def pending(self) -> list[dict[str, Any]]:
        return [*self.legacy, *self.unaccepted]

    def to_json(self) -> dict[str, Any]:
        return {
            "required": self.code is not None,
            "code": self.code,
            "upto_seq": self.upto_seq,
            "accepted_upto_seq": self.accepted_upto_seq,
            "managed_edited": self.managed_edited,
            "managed_exec_sha256": self.managed_exec_sha256,
            "accepted_managed_exec_sha256": self.accepted_managed_exec_sha256,
            "exec_config_sha256": self.exec_config_sha256,
            "accepted_exec_config_sha256": None
            if self.snapshot is None
            else self.snapshot.get("accepted_exec_config_sha256"),
            "includes_onboarding": any(r.get("action") == acc.ONBOARD_ACCOUNT for r in self.pending),
            "snapshot": None
            if self.snapshot is None
            else {k: self.snapshot.get(k) for k in ("origin", "kind", "audit_id", "ts_us", "accepted_upto_seq")},
            "pending": [public_change(r) for r in self.pending],
        }


def public_change(r: dict[str, Any]) -> dict[str, Any]:
    keep = (
        "audit_id",
        "seq",
        "action",
        "scope",
        "log",
        "ts_us",
        "os_user",
        "account_id",
        "account_type",
        "entity_id",
        "capital_cap_e4",
        "enabled_biz",
        "key",
        "changes",
        "reverted_audit_id",
    )
    return {k: r.get(k) for k in keep if k in r}


def gate_state(cfg: PlatformConfig) -> GateState:
    """Read-only evaluation (no lock, no write): safe on the boot path."""
    run_dir = cfg.run_dir
    onboard = acc.read_audits(cfg)
    snap = read_snapshot(run_dir)
    changes = exec_changes(run_dir, onboard)
    upto = max((_seq(r) or 0 for r in changes), default=0)
    accepted = snap["accepted_upto_seq"] if snap is not None else 0
    legacy: list[dict[str, Any]] = []
    if snap is None:
        legacy = [
            {**r, "log": acc.AUDIT_FILE}
            for r in acc.pending_audits([r for r in onboard if _seq(r) is None], cfg.raw_sha256)
        ]
    accepted_mexec = snap.get("accepted_managed_exec_sha256") if snap is not None else None
    return GateState(
        upto_seq=upto,
        accepted_upto_seq=accepted,
        snapshot=snap,
        unaccepted=[r for r in changes if (_seq(r) or 0) > accepted],
        legacy=legacy,
        managed_exec_sha256=cfg.managed_exec_sha256,
        accepted_managed_exec_sha256=accepted_mexec if isinstance(accepted_mexec, str) else ZERO_SHA256,
        exec_config_sha256=cfg.exec_config_sha256,
        base_sha256=cfg.base_sha256,
    )


def describe(state: GateState) -> str:
    if state.code == E_MANAGED_EDITED:
        return (
            "qp.managed.toml exec-scope entries were edited outside `qp config` "
            f"(managed_exec_sha256 {state.managed_exec_sha256[:12]}… != accepted "
            f"{state.accepted_managed_exec_sha256[:12]}…); review it, then run `qp config accept --manual` "
            "(or `qp config revert <key>` / `qp config rollback --scope exec`)"
        )
    lines = ["exec-scope config changes were never accepted:"]
    for r in state.pending:
        tag = (
            f"[seq {r.get('seq')} · audit {r.get('audit_id')}]"
            if _seq(r) is not None
            else f"[audit {r.get('audit_id')}]"
        )
        if r.get("action") == acc.ONBOARD_ACCOUNT:
            lines.append(
                f"  + account {r.get('account_id')} ({r.get('account_type')}, entity {r.get('entity_id')}, "
                f"capital_cap_e4 {r.get('capital_cap_e4')}, biz {','.join(r.get('enabled_biz') or ())}) {tag}"
            )
        elif r.get("action") == acc.ROLLBACK_ONBOARD:
            lines.append(f"  - rollback of account {r.get('account_id')} {tag}")
        else:
            keys = ", ".join(str(c.get("key")) for c in r.get("changes") or () if isinstance(c, dict))
            lines.append(f"  * {r.get('action')} {keys} {tag}")
    lines.append("review them, then run `qp up --accept-config` (or `qp config accept`)")
    return "\n".join(lines)


def _digest(raw: dict[str, Any]) -> str:
    canon = {k: v for k, v in raw.items() if k != "request_key"}
    return hashlib.sha256(json.dumps(canon, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _parse(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _BODY:
        raise cw.ConfigWriteError(400, "E_INVALID_BODY", "body")
    if not isinstance(raw["request_key"], str) or not cw.REQUEST_KEY_RE.fullmatch(raw["request_key"]):
        raise cw.ConfigWriteError(400, "E_INVALID_PARAMS", "request_key")
    exp = raw["expected"]
    if not isinstance(exp, dict) or set(exp) != {"upto_seq", "exec_config_sha256", "managed_exec_sha256"}:
        raise cw.ConfigWriteError(400, "E_INVALID_PARAMS", "expected")
    if not isinstance(exp["upto_seq"], str) or not _DEC.fullmatch(exp["upto_seq"]):
        raise cw.ConfigWriteError(400, "E_INVALID_PARAMS", "expected.upto_seq")
    for k in ("exec_config_sha256", "managed_exec_sha256"):
        if not isinstance(exp[k], str) or not _SHA.fullmatch(exp[k]):
            raise cw.ConfigWriteError(400, "E_INVALID_PARAMS", f"expected.{k}")
    for k in ("manual", "gateway_authorized_confirmed"):
        if not isinstance(raw[k], bool):
            raise cw.ConfigWriteError(400, "E_INVALID_PARAMS", k)
    if raw["confirm_text"] is not None and not isinstance(raw["confirm_text"], str):
        raise cw.ConfigWriteError(400, "E_INVALID_PARAMS", "confirm_text")
    return raw


def _exec_stopped(cfg: PlatformConfig) -> None:
    """Under launch.lock: no live qp-exec (status pid + creation time) and, when exec.db exists, a free exec.db.lock."""
    status = ExecStatusFile.load(cfg.status_path)
    if status is not None and status.process_alive():
        raise cw.ConfigWriteError(409, "E_EXEC_RUNNING", "exec", lifecycle=status.lifecycle_state)
    if cfg.exec.db.exists():
        from qp_exec.journal import ExecDbLock, LockConflictError

        try:
            ExecDbLock.acquire(cfg.exec.db).release()
        except LockConflictError as exc:
            raise cw.ConfigWriteError(409, "E_EXEC_RUNNING", "exec", detail=str(exc)[:200]) from None


def accept(layers: LayeredConfig, raw: Any, *, origin: str) -> dict[str, Any]:
    """Accept every pending exec-scope change (kind CHANGES) or, with `manual`, a hand-edited overlay (MANUAL_EDIT)."""
    req = _parse(raw)
    base = layers.base_cfg
    run_dir = base.run_dir
    if origin == "web" and base.web.config_management != "web_accept":
        raise cw.ConfigWriteError(403, "E_ACCEPT_TERMINAL_ONLY", "origin", detail="[web].config_management")
    run_dir.mkdir(parents=True, exist_ok=True)
    # Lock order: launch.lock (no qp-exec start can slip in) -> config.lock; nothing takes them the other way round.
    with FileLock.acquire(run_dir / "launch.lock", timeout_s=10), FileLock.acquire(cw.lock_path(run_dir), timeout_s=10):
        audits = cw.read_config_audits(run_dir)
        digest = _digest(req)
        prior = [r for r in audits if r.get("request_key") == req["request_key"] and r.get("action") == ACCEPT_CONFIG]
        if prior:
            if prior[0].get("request_digest") != digest:
                raise cw.ConfigWriteError(409, "E_CONFLICT", "request_key")
            return _result(prior[0], idempotent=True)
        fresh = load_config_layers(base.path)
        if fresh.merged_cfg is None:
            raise cw.ConfigWriteError(
                409, "E_MANAGED_INVALID", "managed", managed_errors=[i.to_json() for i in fresh.managed_errors]
            )
        cfg = fresh.merged_cfg
        if origin == "web":
            _exec_stopped(cfg)
        state = gate_state(cfg)
        exp = req["expected"]
        if (int(exp["upto_seq"]), exp["exec_config_sha256"], exp["managed_exec_sha256"]) != (
            state.upto_seq,
            cfg.exec_config_sha256,
            state.managed_exec_sha256,
        ):
            raise cw.ConfigWriteError(
                409,
                "E_CONFLICT",
                "expected",
                upto_seq=str(state.upto_seq),
                exec_config_sha256=cfg.exec_config_sha256,
                managed_exec_sha256=state.managed_exec_sha256,
            )
        if state.code is None:
            raise cw.ConfigWriteError(409, "E_NOTHING_TO_ACCEPT", "expected")
        kind = "CHANGES" if state.pending else "MANUAL_EDIT"
        if kind == "MANUAL_EDIT" and not req["manual"]:
            raise cw.ConfigWriteError(409, "E_MANUAL_REQUIRED", "manual", detail="qp.managed.toml was edited by hand")
        if origin == "web":
            want = f"ACCEPT {cfg.exec_config_sha256[:8]}"
            if req["confirm_text"] != want:
                raise cw.ConfigWriteError(400, "E_CONFIRM_TEXT", "confirm_text", expected_text=want)
            if any(r.get("action") == acc.ONBOARD_ACCOUNT for r in state.pending):
                if not cfg.web.account_onboarding:
                    raise cw.ConfigWriteError(403, "E_ACCEPT_TERMINAL_ONLY", "pending", detail="account onboarding")
                if not req["gateway_authorized_confirmed"]:
                    raise cw.ConfigWriteError(400, "E_INVALID_PARAMS", "gateway_authorized_confirmed")
        pending_ids = [r.get("audit_id") for r in state.pending]
        diff_digest = hashlib.sha256(
            json.dumps([public_change(r) for r in state.pending], sort_keys=True, default=str).encode()
        ).hexdigest()
        rec = cw.append_config_audit(
            run_dir,
            audits,
            ACCEPT_CONFIG,
            request_key=req["request_key"],
            request_digest=digest,
            scope="exec",
            origin=origin,
            kind=kind,
            accepted_upto_seq=state.upto_seq,
            accepted_exec_config_sha256=cfg.exec_config_sha256,
            accepted_managed_exec_sha256=state.managed_exec_sha256,
            accepted_base_sha256=cfg.base_sha256,
            accepted_audit_ids=pending_ids,
            diff_digest=diff_digest,
        )
        write_json_atomic(
            snapshot_path(run_dir),
            {
                "accepted_upto_seq": state.upto_seq,
                "accepted_exec_config_sha256": cfg.exec_config_sha256,
                "accepted_base_sha256": cfg.base_sha256,
                "accepted_managed_exec_sha256": state.managed_exec_sha256,
                "origin": origin,
                "kind": kind,
                "audit_id": rec["audit_id"],
                "ts_us": rec["ts_us"],
            },
        )
        return _result(rec, idempotent=False)


def _result(rec: dict[str, Any], *, idempotent: bool) -> dict[str, Any]:
    return {
        "ok": True,
        "op": "accept",
        "idempotent": idempotent,
        "audit_id": rec["audit_id"],
        "seq": rec["seq"],
        "origin": rec.get("origin"),
        "kind": rec.get("kind"),
        "accepted_upto_seq": rec.get("accepted_upto_seq"),
        "accepted_exec_config_sha256": rec.get("accepted_exec_config_sha256"),
        "accepted_managed_exec_sha256": rec.get("accepted_managed_exec_sha256"),
        "accepted_audit_ids": rec.get("accepted_audit_ids"),
    }


def terminal_request(layers: LayeredConfig, *, manual: bool) -> dict[str, Any]:
    """A terminal acceptance of whatever is pending on disk right now."""
    cfg = layers.cfg
    state = gate_state(cfg)
    return {
        "request_key": cw.new_cli_request_key(),
        "expected": {
            "upto_seq": str(state.upto_seq),
            "exec_config_sha256": cfg.exec_config_sha256,
            "managed_exec_sha256": state.managed_exec_sha256,
        },
        "manual": manual,
        "confirm_text": None,
        "gateway_authorized_confirmed": False,
    }


def accept_terminal(path: Path, *, manual: bool) -> tuple[GateState, dict[str, Any] | None]:
    """(state before, accept result or None when nothing was pending) for `qp up --accept-config` and friends."""
    layers = load_config_layers(path)
    before = gate_state(layers.cfg)
    if before.code is None:
        return before, None
    return before, accept(layers, terminal_request(layers, manual=manual), origin="terminal")
