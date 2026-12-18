"""`qp config stage|apply|discard|revert|rollback`: audited writes of `<qp_home>/qp.managed.toml` (Tier 2-D keys).

- `stage`: validate `{request_key, expected:{base_sha256, managed_sha256}, changes:[{key, value}]}` (whitelist, ranges,
  full `load_config` of qp.toml + the would-be overlay, effective diff == exactly `changes`) and park it in
  `run/config.pending.json`. Nothing reads that file at boot, so a qp-data crash/restart never picks up a staged change.
- `apply --scope data`: CAS on both file shas (request and pending), back up the current overlay, append the audit, then
  replace qp.managed.toml atomically (tmp + fsync + os.replace). qp-data only picks it up when it is restarted, which is
  a separate, explicit step (`data_restart`); nothing here talks to qp-exec.
- `discard`: drop the pending change. `revert <key>`: remove one override (works on a broken overlay too, so a hand-
  edited Tier 3 key can always be removed). `rollback --scope data`: restore the overlay as it was before the latest
  not-yet-rolled-back apply/revert (also the way out of an overlay that is not even valid TOML).

Every write holds `run/config.lock` (shared with `qp account`), takes a monotonic `seq` from `run/config.seq` and
appends one line to `run/config_audit.jsonl`, which is never rewritten. secrets.toml is never opened, parsed or stat-ed.
Requests come as one JSON document on stdin (`--request -`, the qp-web path) or are built from the command line with the
current disk fingerprints. Results are one JSON line on stdout; refusals exit `REFUSED` with
`{"ok": false, "status": <http>, "code": ..., "field": ...}`.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import re
import secrets
import sys
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from qp_cli.config import (
    MANAGED_FILE_NAME,
    MANAGED_SCHEMA_VER,
    ConfigError,
    LayeredConfig,
    ManagedKeyRef,
    PlatformConfig,
    check_managed_value,
    config_tree,
    is_exec_scope_key,
    load_config_layers,
    managed_key_ref,
    overlay,
    render_managed,
    unflatten,
)
from qp_cli.deploy.locks import FileLock
from qp_cli.runstate import ExecStatusFile, read_json, write_json_atomic

CONFIG_AUDIT_FILE = "config_audit.jsonl"
ONBOARD_AUDIT_FILE = "onboard_audit.jsonl"  # qp_cli.commands.account.AUDIT_FILE
SEQ_FILE = "config.seq"
PENDING_FILE = "config.pending.json"
LOCK_FILE = "config.lock"
BACKUP_DIR = "config_backups"

STAGE = "STAGE"
APPLY = "APPLY"
DISCARD = "DISCARD"
REVERT = "REVERT"
ROLLBACK = "ROLLBACK"
REJECT_FORBIDDEN = "REJECT_FORBIDDEN"
OPS: dict[str, str] = {"stage": STAGE, "apply": APPLY, "discard": DISCARD, "revert": REVERT, "rollback": ROLLBACK}
ROLLBACKABLE = (APPLY, REVERT)
RECENT_AUDITS = 20
MAX_CHANGES = 16
MAX_REQUEST_BYTES = 256 * 1024
SCOPES = ("data", "exec")

REQUEST_KEY_RE = re.compile(r"^(web|cli)\.[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
DEC_RE = re.compile(r"^(0|[1-9][0-9]{0,18})$")
KEY_RE = re.compile(r"^[ -~]{1,256}$")
AUDIT_ID_RE = re.compile(r"^cfg\.[0-9]+\.[0-9a-f]{8}$")
OS_USER_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_EXPECTED_SHAS = ("base_sha256", "managed_sha256")
_BODY_KEYS: dict[str, set[str]] = {
    "stage": {"request_key", "expected", "changes"},
    "apply": {"request_key", "expected", "scope"},
    "discard": {"request_key", "expected"},
    "revert": {"request_key", "expected", "key"},
    "rollback": {"request_key", "expected", "scope"},
}


class ConfigWriteError(Exception):
    def __init__(self, status: int, code: str, field: str | None = None, **extra: Any) -> None:
        super().__init__(code)
        self.status, self.code, self.field, self.extra = status, code, field, extra

    def payload(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": False, "status": self.status, "code": self.code, **self.extra}
        if self.field is not None:
            out["field"] = self.field
        return out


# ------------------------------------------------------------------------------------------------ files


def wall_us() -> int:
    return time.time_ns() // 1000


def os_user() -> str:
    try:
        user = getpass.getuser()
    except Exception:
        return "unknown"
    return user if OS_USER_RE.fullmatch(user) else "unknown"


def audit_path(run_dir: Path) -> Path:
    return run_dir / CONFIG_AUDIT_FILE


def pending_path(run_dir: Path) -> Path:
    return run_dir / PENDING_FILE


def lock_path(run_dir: Path) -> Path:
    return run_dir / LOCK_FILE


def read_config_audits(run_dir: Path) -> list[dict[str, Any]]:
    """Well-formed audit records, oldest first (missing log: empty; a torn last line is skipped)."""
    return _read_jsonl(audit_path(run_dir))


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return []
    out: list[dict[str, Any]] = []
    for line in raw.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and isinstance(rec.get("action"), str):
            out.append(rec)
    return out


def _fsync_write(path: Path, data: bytes, *, exclusive: bool = False) -> None:
    with open(path, "xb" if exclusive else "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


def _fsync_dir(path: Path) -> None:
    # Directories cannot be opened with os.open for fsync on Windows.
    if sys.platform != "win32":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def next_seq(run_dir: Path, audits: list[dict[str, Any]]) -> int:
    """`last + 1` from run/config.seq (never below any audited seq), written back atomically. Call under the lock."""
    last = 0
    try:
        text = (run_dir / SEQ_FILE).read_text(encoding="ascii").strip()
        last = int(text) if DEC_RE.fullmatch(text) else 0
    except (FileNotFoundError, UnicodeDecodeError):
        pass
    # Account onboarding shares the sequence (run/onboard_audit.jsonl): one watermark orders every exec-scope change.
    for r in [*audits, *_read_jsonl(run_dir / ONBOARD_AUDIT_FILE)]:
        s = r.get("seq")
        if isinstance(s, int) and not isinstance(s, bool):
            last = max(last, s)
    seq = last + 1
    tmp = run_dir / f".{SEQ_FILE}.{secrets.token_hex(6)}.tmp"
    try:
        _fsync_write(tmp, f"{seq}\n".encode("ascii"), exclusive=True)
        os.replace(tmp, run_dir / SEQ_FILE)
    finally:
        tmp.unlink(missing_ok=True)
    return seq


def append_config_audit(run_dir: Path, audits: list[dict[str, Any]], action: str, **fields: Any) -> dict[str, Any]:
    """Append one record (fsync'ed); existing lines are never touched. Call under the lock."""
    run_dir.mkdir(parents=True, exist_ok=True)
    ts = wall_us()
    rec: dict[str, Any] = {
        "audit_id": f"cfg.{ts}.{secrets.token_hex(4)}",
        "seq": next_seq(run_dir, audits),
        "ts_us": ts,
        "os_user": os_user(),
        "action": action,
        "request_key": None,
        "request_digest": None,
        "scope": None,
    }
    rec.update(fields)
    line = (json.dumps(rec, separators=(",", ":"), sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    with open(audit_path(run_dir), "ab") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())
    audits.append(rec)
    return rec


def read_pending(run_dir: Path) -> dict[str, Any] | None:
    rec = read_json(pending_path(run_dir))
    return rec if isinstance(rec, dict) and isinstance(rec.get("audit_id"), str) else None


def _replace_managed(cfg: PlatformConfig, data: bytes | None) -> None:
    """tmp (fsync) -> os.replace; `None` removes the overlay. Either way the old or the new file is on disk."""
    target = cfg.managed_path
    if data is None:
        target.unlink(missing_ok=True)
    else:
        tmp = target.with_name(f".{target.name}.{secrets.token_hex(6)}.tmp")
        try:
            _fsync_write(tmp, data, exclusive=True)
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
    _fsync_dir(target.parent)


def _backup(cfg: PlatformConfig, data: bytes | None) -> str | None:
    """Pre-image of qp.managed.toml under run/config_backups (None: there was no overlay to keep)."""
    if data is None:
        return None
    d = cfg.run_dir / BACKUP_DIR
    d.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    name = f"{MANAGED_FILE_NAME}.{hashlib.sha256(data).hexdigest()[:12]}.{stamp}"
    _fsync_write(d / name, data, exclusive=True)
    return name


# ------------------------------------------------------------------------------------------------ helpers


def fingerprints(cfg: PlatformConfig | None, layers: LayeredConfig | None = None) -> dict[str, Any]:
    c = cfg if cfg is not None else (layers.base_cfg if layers is not None else None)
    assert c is not None  # noqa: S101 - one of both is always given
    return {
        "base_sha256": c.base_sha256,
        "managed_sha256": c.managed_sha256,
        "exec_config_sha256": c.exec_config_sha256 if cfg is not None else None,
        "data_config_sha256": c.data_config_sha256 if cfg is not None else None,
        "managed_exec_sha256": c.managed_exec_sha256,
    }


def restart_hint(cfg: PlatformConfig, scope: str = "data") -> str:
    """How a change becomes live: `data_restart` (separate console step), `exec_accept_restart` (accept, then restart
    qp-exec), or nothing to restart."""
    if scope == "exec":
        return "exec_accept_restart"
    if not cfg.data.enabled:
        return "data_disabled"
    status = ExecStatusFile.load(cfg.status_path)
    if status is None or not status.process_alive():
        return "exec_offline"
    return "data_restart"


_EXPANDED_ARRAYS = {"exec.accounts": "account_id", "sim.instruments": "symbol"}


def _flat_tree(tree: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
    """Leaves of the effective config; account and instrument arrays are expanded by their index key."""
    out: dict[str, Any] = {}
    for k, v in tree.items():
        path = f"{prefix}{k}"
        index_key = _EXPANDED_ARRAYS.get(path)
        if index_key is not None and isinstance(v, list) and all(isinstance(i, dict) for i in v):
            for item in v:
                out.update(_flat_tree({f: x for f, x in item.items()}, f"{path}.{item.get(index_key)}."))
        elif isinstance(v, dict):
            out.update(_flat_tree(v, f"{path}."))
        else:
            out[path] = v
    return out


def effective_diff(old: PlatformConfig, new: PlatformConfig) -> dict[str, tuple[Any, Any]]:
    a, b = _flat_tree(config_tree(old)), _flat_tree(config_tree(new))
    return {k: (a.get(k), b.get(k)) for k in sorted(set(a) | set(b)) if a.get(k) != b.get(k)}


def key_scope(key: str) -> str:
    return "exec" if is_exec_scope_key(key) else "data"


def request_digest(op: str, raw: Mapping[str, Any]) -> str:
    canon = {"op": op, **{k: v for k, v in raw.items() if k != "request_key"}}
    data = json.dumps(canon, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def new_cli_request_key() -> str:
    return f"cli.{uuid.uuid4()}"


@dataclass(frozen=True, slots=True)
class Request:
    op: str
    raw: dict[str, Any]
    request_key: str
    digest: str


def parse_request(op: str, raw: Any) -> Request:
    if not isinstance(raw, dict) or set(raw) != _BODY_KEYS[op]:
        raise ConfigWriteError(400, "E_INVALID_BODY", "body")
    rk = raw["request_key"]
    if not isinstance(rk, str) or not REQUEST_KEY_RE.fullmatch(rk):
        raise ConfigWriteError(400, "E_INVALID_PARAMS", "request_key")
    exp = raw["expected"]
    if op == "discard":
        if not isinstance(exp, dict) or set(exp) != {"stage_audit_id"}:
            raise ConfigWriteError(400, "E_INVALID_PARAMS", "expected")
        if not isinstance(exp["stage_audit_id"], str) or not AUDIT_ID_RE.fullmatch(exp["stage_audit_id"]):
            raise ConfigWriteError(400, "E_INVALID_PARAMS", "expected.stage_audit_id")
    else:
        if not isinstance(exp, dict) or set(exp) != set(_EXPECTED_SHAS):
            raise ConfigWriteError(400, "E_INVALID_PARAMS", "expected")
        for k in _EXPECTED_SHAS:
            if not isinstance(exp[k], str) or not SHA256_RE.fullmatch(exp[k]):
                raise ConfigWriteError(400, "E_INVALID_PARAMS", f"expected.{k}")
    if "scope" in raw:
        if raw["scope"] not in SCOPES:
            raise ConfigWriteError(400, "E_INVALID_PARAMS", "scope")
    if "key" in raw and (not isinstance(raw["key"], str) or not KEY_RE.fullmatch(raw["key"])):
        raise ConfigWriteError(400, "E_INVALID_PARAMS", "key")
    return Request(op, raw, rk, request_digest(op, raw))


def _api_value(ref: ManagedKeyRef, value: Any, field: str) -> Any:
    """Wire value (decimal strings for integers, string lists, booleans, strings) -> TOML value, validated like the
    overlay loader."""
    key = ref.key
    kind = ref.definition.kind
    if kind in ("symbols", "names", "days"):
        if not isinstance(value, list) or not all(isinstance(s, str) for s in value):
            raise ConfigWriteError(400, "E_INVALID_PARAMS", field, detail="a list of strings")
        value = list(dict.fromkeys(value))
    elif kind == "int":
        if not isinstance(value, str) or not DEC_RE.fullmatch(value):
            raise ConfigWriteError(400, "E_INVALID_PARAMS", field, detail="a decimal integer string")
        value = int(value)
    elif kind == "bool":
        if not isinstance(value, bool):
            raise ConfigWriteError(400, "E_INVALID_PARAMS", field, detail="a boolean")
    elif not isinstance(value, str):
        raise ConfigWriteError(400, "E_INVALID_PARAMS", field, detail="a string")
    try:
        return check_managed_value(key, value)
    except ConfigError as exc:
        raise ConfigWriteError(400, "E_INVALID_PARAMS", field, detail=str(exc)[:200]) from None


def _wire(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int):
        return str(value)
    if isinstance(value, list | tuple):
        return [_wire(v) for v in value]
    if isinstance(value, dict):
        return {k: _wire(v) for k, v in value.items()}
    return value


def _check_expected(req: Request, layers: LayeredConfig) -> None:
    disk = {"base_sha256": layers.base_cfg.base_sha256, "managed_sha256": layers.base_cfg.managed_sha256}
    if any(req.raw["expected"][k] != disk[k] for k in _EXPECTED_SHAS):
        raise ConfigWriteError(
            409,
            "E_CONFLICT",
            "expected",
            disk_base_sha256=disk["base_sha256"],
            disk_managed_sha256=disk["managed_sha256"],
        )


def _prior(audits: list[dict[str, Any]], req: Request) -> dict[str, Any] | None:
    prior = [r for r in audits if r.get("request_key") == req.request_key and r.get("action") in OPS.values()]
    if not prior:
        return None
    rec = prior[0]
    if rec.get("action") != OPS[req.op] or rec.get("request_digest") != req.digest:
        raise ConfigWriteError(409, "E_CONFLICT", "request_key")
    return rec


def _require_merged(layers: LayeredConfig) -> PlatformConfig:
    if layers.merged_cfg is None:
        raise ConfigWriteError(
            409,
            "E_MANAGED_INVALID",
            "managed",
            managed_errors=[i.to_json() for i in layers.managed_errors],
            detail="repair qp.managed.toml first (revert the listed keys or rollback)",
        )
    return layers.merged_cfg


def _no_pending(run_dir: Path) -> None:
    pending = read_pending(run_dir)
    if pending is not None:
        raise ConfigWriteError(409, "E_STAGE_PENDING", "pending", stage_audit_id=pending["audit_id"])


def _compose(
    layers: LayeredConfig, changes: list[tuple[str, Any]]
) -> tuple[bytes, PlatformConfig, list[dict[str, Any]]]:
    """New overlay bytes for `changes` on top of the current overlay, its merged config and the key-level diff."""
    old = _require_merged(layers)
    refs: list[ManagedKeyRef] = []
    for i, (key, _) in enumerate(changes):
        ref = managed_key_ref(key)
        assert ref is not None  # noqa: S101 - callers only pass catalogue keys
        refs.append(ref)
        cond = ref.definition.when
        if cond is not None:
            got = old.env if cond[0] == "platform.env" else old.data.source
            if got != cond[1]:
                raise ConfigWriteError(
                    409, "E_CONFIG_KEY_INACTIVE", f"changes[{i}].key", reason=f"{cond[0]} != {cond[1]!r}"
                )
        if ref.table is not None and ref.effective_key not in _flat_tree(config_tree(old)):
            raise ConfigWriteError(
                409, "E_CONFIG_KEY_INACTIVE", f"changes[{i}].key", reason=f"{ref.index!r} is not in qp.toml"
            )
    entries = {"schema_ver": MANAGED_SCHEMA_VER, **dict(layers.managed_entries)}
    entries.update(changes)
    try:
        data = render_managed(unflatten(entries))
    except ConfigError as exc:
        raise ConfigWriteError(422, "E_CONFIG_INVALID", "changes", detail=str(exc)[:200]) from None
    base = layers.base_cfg
    _, _, issues, merged = overlay(base.path, layers.base_raw, layers.base_doc, base, data)
    if merged is None:
        raise ConfigWriteError(422, "E_CONFIG_INVALID", "changes", detail="; ".join(i.message for i in issues)[:300])
    diff = effective_diff(old, merged)
    for i, ref in enumerate(refs):
        if ref.effective_key not in diff:
            raise ConfigWriteError(409, "E_NO_CHANGE", f"changes[{i}].value")
    extra = sorted(set(diff) - {r.effective_key for r in refs})
    data_only = all(r.definition.scope == "data" for r in refs)
    if extra or (data_only and merged.exec_config_sha256 != old.exec_config_sha256):
        raise ConfigWriteError(422, "E_CONFIG_INJECTION", "changes", detail=f"unexpected effective changes: {extra}")
    out = [
        {"key": r.key, "before": _wire(diff[r.effective_key][0]), "after": _wire(diff[r.effective_key][1])}
        for r in refs
    ]
    return data, merged, out


# ------------------------------------------------------------------------------------------------ operations


def stage(layers: LayeredConfig, raw: Any) -> dict[str, Any]:
    req = parse_request("stage", raw)
    run_dir = layers.base_cfg.run_dir
    items = req.raw["changes"]
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_CHANGES:
        raise ConfigWriteError(400, "E_INVALID_PARAMS", "changes")
    changes: list[tuple[str, Any]] = []
    scopes: set[str] = set()
    for i, ch in enumerate(items):
        if not isinstance(ch, dict) or set(ch) != {"key", "value"} or not isinstance(ch["key"], str):
            raise ConfigWriteError(400, "E_INVALID_PARAMS", f"changes[{i}]")
        key = ch["key"]
        ref = managed_key_ref(key)
        if ref is None:
            run_dir.mkdir(parents=True, exist_ok=True)
            with FileLock.acquire(lock_path(run_dir), timeout_s=10):
                append_config_audit(
                    run_dir,
                    read_config_audits(run_dir),
                    REJECT_FORBIDDEN,
                    request_key=req.request_key,
                    request_digest=req.digest,
                    scope=key_scope(key) if KEY_RE.fullmatch(key) else None,
                    rejected_key=key[:256],
                    rejected_code="E_CONFIG_KEY_FORBIDDEN",
                )
            raise ConfigWriteError(400, "E_CONFIG_KEY_FORBIDDEN", f"changes[{i}].key", key=key[:256])
        if any(k == key for k, _ in changes):
            raise ConfigWriteError(400, "E_INVALID_PARAMS", f"changes[{i}].key", detail="duplicate key")
        changes.append((key, _api_value(ref, ch["value"], f"changes[{i}].value")))
        scopes.add(ref.definition.scope)
    if len(scopes) != 1:
        raise ConfigWriteError(400, "E_SCOPE_MIXED", "changes", detail="stage data and exec keys separately")
    scope = scopes.pop()
    run_dir.mkdir(parents=True, exist_ok=True)
    with FileLock.acquire(lock_path(run_dir), timeout_s=10):
        audits = read_config_audits(run_dir)
        prior = _prior(audits, req)
        if prior is not None:
            return _stage_result(prior, idempotent=True)
        fresh = load_config_layers(layers.base_cfg.path)
        _check_expected(req, fresh)
        _no_pending(run_dir)
        _, merged, diff = _compose(fresh, changes)
        old = _require_merged(fresh)
        rec = append_config_audit(
            run_dir,
            audits,
            STAGE,
            request_key=req.request_key,
            request_digest=req.digest,
            scope=scope,
            changes=diff,
            prev=fingerprints(old),
            preview=fingerprints(merged),
        )
        write_json_atomic(
            pending_path(run_dir),
            {
                "audit_id": rec["audit_id"],
                "seq": rec["seq"],
                "request_key": req.request_key,
                "scope": scope,
                "changes": [{"key": k, "value": v} for k, v in changes],
                "diff": diff,
                "base_sha256": old.base_sha256,
                "managed_sha256": old.managed_sha256,
                "preview_data_config_sha256": merged.data_config_sha256,
                "ts_us": rec["ts_us"],
                "os_user": rec["os_user"],
            },
        )
        return _stage_result(rec, idempotent=False)


def _stage_result(rec: Mapping[str, Any], *, idempotent: bool) -> dict[str, Any]:
    return {
        "ok": True,
        "op": "stage",
        "idempotent": idempotent,
        "audit_id": rec["audit_id"],
        "seq": rec["seq"],
        "scope": rec.get("scope"),
        "changes": rec.get("changes"),
        "prev": rec.get("prev"),
        "preview": rec.get("preview"),
    }


def apply(layers: LayeredConfig, raw: Any) -> dict[str, Any]:
    req = parse_request("apply", raw)
    run_dir = layers.base_cfg.run_dir
    run_dir.mkdir(parents=True, exist_ok=True)
    with FileLock.acquire(lock_path(run_dir), timeout_s=10):
        audits = read_config_audits(run_dir)
        prior = _prior(audits, req)
        if prior is not None:
            return _write_result(prior, load_config_layers(layers.base_cfg.path), idempotent=True)
        fresh = load_config_layers(layers.base_cfg.path)
        pending = read_pending(run_dir)
        if pending is None:
            raise ConfigWriteError(409, "E_NO_PENDING", "pending")
        if pending.get("scope") != req.raw["scope"]:
            raise ConfigWriteError(409, "E_CONFLICT", "scope", pending_scope=pending.get("scope"))
        _check_expected(req, fresh)
        if (pending.get("base_sha256"), pending.get("managed_sha256")) != (
            fresh.base_cfg.base_sha256,
            fresh.base_cfg.managed_sha256,
        ):
            raise ConfigWriteError(409, "E_PENDING_STALE", "pending", stage_audit_id=pending["audit_id"])
        items = pending.get("changes")
        if not isinstance(items, list):
            raise ConfigWriteError(409, "E_PENDING_STALE", "pending", stage_audit_id=pending["audit_id"])
        changes: list[tuple[str, Any]] = []
        for i, ch in enumerate(items):
            key = ch.get("key") if isinstance(ch, dict) else None
            if not isinstance(key, str) or managed_key_ref(key) is None:
                raise ConfigWriteError(409, "E_PENDING_STALE", f"pending.changes[{i}]")
            try:
                changes.append((key, check_managed_value(key, ch.get("value"))))
            except ConfigError:
                raise ConfigWriteError(409, "E_PENDING_STALE", f"pending.changes[{i}]") from None
        data, merged, diff = _compose(fresh, changes)
        old = _require_merged(fresh)
        backup = _backup(old, fresh.managed_raw)
        # The audit precedes the replace: a crash in between leaves an audit for an overlay that is not on disk
        # (inert; `qp config state` shows the shas), never an applied overlay without its audit.
        rec = append_config_audit(
            run_dir,
            audits,
            APPLY,
            request_key=req.request_key,
            request_digest=req.digest,
            scope=req.raw["scope"],
            stage_audit_id=pending["audit_id"],
            changes=diff,
            prev=fingerprints(old),
            new=fingerprints(merged),
            backup=backup,
            prev_managed_absent=fresh.managed_raw is None,
            prev_valid=True,
        )
        _replace_managed(old, data)
        pending_path(run_dir).unlink(missing_ok=True)
        return _write_result(rec, None, idempotent=False, cfg=merged)


def _sub(rec: Mapping[str, Any], key: str) -> dict[str, Any]:
    val = rec.get(key)
    return val if isinstance(val, dict) else {}


def _write_result(
    rec: Mapping[str, Any],
    layers: LayeredConfig | None,
    *,
    idempotent: bool,
    cfg: PlatformConfig | None = None,
) -> dict[str, Any]:
    new = _sub(rec, "new")
    now = cfg if cfg is not None else (layers.cfg if layers is not None else None)
    out: dict[str, Any] = {
        "ok": True,
        "op": str(rec["action"]).lower(),
        "idempotent": idempotent,
        "audit_id": rec["audit_id"],
        "seq": rec["seq"],
        "scope": rec.get("scope"),
        "changes": rec.get("changes"),
        "key": rec.get("key"),
        "prev": rec.get("prev"),
        "new": new,
        "base_sha256": new.get("base_sha256"),
        "managed_sha256": new.get("managed_sha256"),
        "exec_config_sha256": new.get("exec_config_sha256"),
        "data_config_sha256": new.get("data_config_sha256"),
        "restart_hint": None if now is None else restart_hint(now, str(rec.get("scope") or "data")),
    }
    if layers is not None:
        out["applied"] = layers.base_cfg.managed_sha256 == new.get("managed_sha256")
    if "managed_errors" in rec:
        out["managed_errors"] = rec["managed_errors"]
    return out


def discard(layers: LayeredConfig, raw: Any) -> dict[str, Any]:
    req = parse_request("discard", raw)
    run_dir = layers.base_cfg.run_dir
    run_dir.mkdir(parents=True, exist_ok=True)
    with FileLock.acquire(lock_path(run_dir), timeout_s=10):
        audits = read_config_audits(run_dir)
        prior = _prior(audits, req)
        if prior is None:
            pending = read_pending(run_dir)
            if pending is None:
                raise ConfigWriteError(409, "E_NO_PENDING", "pending")
            if pending["audit_id"] != req.raw["expected"]["stage_audit_id"]:
                raise ConfigWriteError(409, "E_CONFLICT", "expected.stage_audit_id", stage_audit_id=pending["audit_id"])
            prior = append_config_audit(
                run_dir,
                audits,
                DISCARD,
                request_key=req.request_key,
                request_digest=req.digest,
                scope=pending.get("scope"),
                stage_audit_id=pending["audit_id"],
                changes=pending.get("diff"),
            )
            pending_path(run_dir).unlink(missing_ok=True)
            idempotent = False
        else:
            idempotent = True
        return {
            "ok": True,
            "op": "discard",
            "idempotent": idempotent,
            "audit_id": prior["audit_id"],
            "seq": prior["seq"],
            "stage_audit_id": prior.get("stage_audit_id"),
        }


def revert(layers: LayeredConfig, raw: Any) -> dict[str, Any]:
    req = parse_request("revert", raw)
    run_dir = layers.base_cfg.run_dir
    key = req.raw["key"]
    run_dir.mkdir(parents=True, exist_ok=True)
    with FileLock.acquire(lock_path(run_dir), timeout_s=10):
        audits = read_config_audits(run_dir)
        prior = _prior(audits, req)
        if prior is not None:
            return _write_result(prior, load_config_layers(layers.base_cfg.path), idempotent=True)
        fresh = load_config_layers(layers.base_cfg.path)
        _check_expected(req, fresh)
        _no_pending(run_dir)
        if fresh.managed_raw is None:
            raise ConfigWriteError(409, "E_NOT_OVERRIDDEN", "key")
        if fresh.managed_doc is None:
            raise ConfigWriteError(
                409, "E_MANAGED_UNPARSEABLE", "managed", detail="not valid TOML: use `qp config rollback --scope data`"
            )
        entries = dict(fresh.managed_entries)
        # `schema_ver` stays repairable when missing (E_MANAGED_SCHEMA_VER): reverting it writes the current one.
        ver_ok = entries.get("schema_ver") == MANAGED_SCHEMA_VER and not isinstance(entries.get("schema_ver"), bool)
        if (key == "schema_ver" and ver_ok) or (key != "schema_ver" and key not in entries):
            raise ConfigWriteError(409, "E_NOT_OVERRIDDEN", "key")
        removed = entries.get(key)
        if key == "schema_ver":
            entries["schema_ver"] = MANAGED_SCHEMA_VER
        else:
            del entries[key]
        entries.setdefault("schema_ver", MANAGED_SCHEMA_VER)
        try:
            data = render_managed(unflatten(entries))
        except ConfigError as exc:
            raise ConfigWriteError(422, "E_CONFIG_INVALID", "key", detail=str(exc)[:200]) from None
        base = fresh.base_cfg
        _, _, issues, merged = overlay(base.path, fresh.base_raw, fresh.base_doc, base, data)
        if fresh.merged_cfg is not None and merged is None:
            raise ConfigWriteError(422, "E_CONFIG_INVALID", "key", detail="; ".join(i.message for i in issues)[:300])
        backup = _backup(base, fresh.managed_raw)
        after = base if merged is None else merged
        rec = append_config_audit(
            run_dir,
            audits,
            REVERT,
            request_key=req.request_key,
            request_digest=req.digest,
            scope=key_scope(key),
            key=key,
            removed_value=_wire(removed),
            changes=[{"key": key, "before": _wire(removed), "after": None}],
            prev={**fingerprints(fresh.merged_cfg, fresh), "managed_sha256": base.managed_sha256},
            new={
                **fingerprints(merged, fresh),
                "managed_sha256": hashlib.sha256(data).hexdigest(),
                "base_sha256": base.base_sha256,
            },
            backup=backup,
            prev_managed_absent=False,
            prev_valid=fresh.merged_cfg is not None,
            managed_errors=[i.to_json() for i in issues],
        )
        _replace_managed(base, data)
        return _write_result(rec, None, idempotent=False, cfg=after if merged is not None else None)


def rollback_candidate(audits: list[dict[str, Any]], scope: str) -> dict[str, Any] | None:
    """Latest apply/revert of `scope` not rolled back yet whose pre-image was a valid overlay.

    Repeated rollbacks walk further back; reverts made to repair a broken overlay are skipped, so the pre-apply
    backup is what gets restored.
    """
    undone = {r.get("reverted_audit_id") for r in audits if r.get("action") == ROLLBACK}
    found = [
        r
        for r in audits
        if r.get("action") in ROLLBACKABLE
        and r.get("scope") == scope
        and r.get("audit_id") not in undone
        and r.get("prev_valid") is not False
    ]
    return found[-1] if found else None


def rollback(layers: LayeredConfig, raw: Any) -> dict[str, Any]:
    req = parse_request("rollback", raw)
    run_dir = layers.base_cfg.run_dir
    run_dir.mkdir(parents=True, exist_ok=True)
    with FileLock.acquire(lock_path(run_dir), timeout_s=10):
        audits = read_config_audits(run_dir)
        prior = _prior(audits, req)
        if prior is not None:
            return _write_result(prior, load_config_layers(layers.base_cfg.path), idempotent=True)
        fresh = load_config_layers(layers.base_cfg.path)
        _check_expected(req, fresh)
        _no_pending(run_dir)
        target = rollback_candidate(audits, req.raw["scope"])
        if target is None:
            raise ConfigWriteError(409, "E_NOTHING_TO_ROLLBACK", "scope")
        base = fresh.base_cfg
        tnew = _sub(target, "new")
        # The overlay must still be what that change wrote, unless it no longer loads at all (repair path).
        if fresh.merged_cfg is not None and base.managed_sha256 != tnew.get("managed_sha256"):
            raise ConfigWriteError(
                409,
                "E_ROLLBACK_CAS",
                "managed",
                reverted_audit_id=target.get("audit_id"),
                detail="qp.managed.toml changed since that write; use `qp config revert <key>`",
            )
        data: bytes | None = None
        if not target.get("prev_managed_absent"):
            name = target.get("backup")
            tprev = _sub(target, "prev")
            path = (
                run_dir / BACKUP_DIR / name if isinstance(name, str) and "/" not in name and "\\" not in name else None
            )
            try:
                data = path.read_bytes() if path is not None else None
            except OSError:
                data = None
            if data is None or hashlib.sha256(data).hexdigest() != tprev.get("managed_sha256"):
                raise ConfigWriteError(409, "E_BACKUP_MISSING", "backup", reverted_audit_id=target.get("audit_id"))
        _, _, issues, merged = overlay(base.path, fresh.base_raw, fresh.base_doc, base, data)
        if merged is None:
            raise ConfigWriteError(422, "E_CONFIG_INVALID", "backup", detail="; ".join(i.message for i in issues)[:300])
        backup = _backup(base, fresh.managed_raw)
        rec = append_config_audit(
            run_dir,
            audits,
            ROLLBACK,
            request_key=req.request_key,
            request_digest=req.digest,
            scope=req.raw["scope"],
            reverted_audit_id=target.get("audit_id"),
            reverted_action=target.get("action"),
            changes=[
                {"key": k, "before": _wire(b), "after": _wire(a)}
                for k, (b, a) in (
                    effective_diff(fresh.merged_cfg, merged) if fresh.merged_cfg is not None else {}
                ).items()
            ],
            prev={**fingerprints(fresh.merged_cfg, fresh), "managed_sha256": base.managed_sha256},
            new=fingerprints(merged),
            backup=backup,
            restored_from=target.get("backup"),
        )
        _replace_managed(base, data)
        return _write_result(rec, None, idempotent=False, cfg=merged)


# ------------------------------------------------------------------------------------------------ CLI requests


def terminal_request(op: str, layers: LayeredConfig, args: Any) -> dict[str, Any]:
    """A request for the current disk state, built from command-line arguments."""
    rk = new_cli_request_key()
    expected = {"base_sha256": layers.base_cfg.base_sha256, "managed_sha256": layers.base_cfg.managed_sha256}
    if op == "stage":
        changes = []
        for item in args.set or []:
            key, sep, value = item.partition("=")
            if not sep:
                raise ConfigWriteError(400, "E_INVALID_PARAMS", "set", detail="use --set KEY=VALUE")
            ref = managed_key_ref(key)
            wire: Any = value
            kind = None if ref is None else ref.definition.kind
            if kind in ("symbols", "names", "days"):
                parts = [p.strip() for p in re.split(r"[\s,]+", value) if p.strip()]
                wire = [p.upper() for p in parts] if kind == "symbols" else parts
            elif kind == "bool":
                if value.lower() not in ("true", "false"):
                    raise ConfigWriteError(400, "E_INVALID_PARAMS", "set", detail=f"{key} takes true or false")
                wire = value.lower() == "true"
            changes.append({"key": key, "value": wire})
        return {"request_key": rk, "expected": expected, "changes": changes}
    if op == "discard":
        pending = read_pending(layers.base_cfg.run_dir)
        if pending is None:
            raise ConfigWriteError(409, "E_NO_PENDING", "pending")
        return {"request_key": rk, "expected": {"stage_audit_id": pending["audit_id"]}}
    if op == "revert":
        if not args.key:
            raise ConfigWriteError(400, "E_INVALID_PARAMS", "key", detail="usage: qp config revert <key>")
        return {"request_key": rk, "expected": expected, "key": args.key}
    return {"request_key": rk, "expected": expected, "scope": args.scope}


def read_stdin_request() -> Any:
    data = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
    if len(data) > MAX_REQUEST_BYTES:
        raise ConfigWriteError(400, "E_INVALID_BODY", "body")
    try:
        return json.loads(data)
    except ValueError:
        raise ConfigWriteError(400, "E_INVALID_BODY", "body") from None


WRITERS = {"stage": stage, "apply": apply, "discard": discard, "revert": revert, "rollback": rollback}


def public_audit(r: Mapping[str, Any]) -> dict[str, Any]:
    return {k: r.get(k) for k in sorted(r) if k != "request_digest"}


def recent_audits(run_dir: Path) -> list[dict[str, Any]]:
    return [public_audit(r) for r in read_config_audits(run_dir)[-RECENT_AUDITS:]]
