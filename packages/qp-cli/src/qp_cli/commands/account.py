"""`qp account`: narrow-permission `qp.toml` account onboarding (doc/06 §1.4).

- `onboard-state`: disk config sha + `[[exec.accounts]]`, fee schedule, gateway identities to authorise, pending
  acceptance and recent audits. `gateway_discovery` is `UNOBSERVED` unless the operator passes `--discover`, which
  runs a short read-only Gateway account catalog query as `[exec.monitor]` (`OK` / `ERROR` inside the payload). The
  Gateway admits one session per identity, so `--discover` refuses (`ERROR`) unless qp-exec is known to be offline.
- `onboard`: reads one JSON request `{request_key, expected_config_sha256, params}` on stdin and only ever appends one
  `[[exec.accounts]]` table: strict per-field validation, templated write, then a semantic proof that the new config
  equals the old one plus exactly that account. CAS on the disk sha, idempotent per `request_key`.
- `rollback --to <prev_sha256>`: undo the latest onboarding (CAS on audit + current sha + backup bytes).
- `accept --sha <sha256>`: alias of `qp config accept --manual` (the unified accept gate); `qp exec run` refuses
  exec-scope changes nobody accepted (`BOOT_REFUSED`), `qp up --accept-config` accepts them. Onboarding and rollback
  records take their `seq` from the shared run/config.seq.

Only `onboard-state --discover` decrypts `secrets.toml` (the `[exec]` section, for the monitor session secret);
qp-web never passes `--discover`. Nothing here talks to qp-exec or hot-reloads anything. Every change is appended to the
independent audit log `<qp_home>/run/onboard_audit.jsonl`. Results are one JSON line on stdout; refusals exit
`REFUSED` with `{"ok": false, "status": <http>, "code": ..., "field": ...}`.
"""

from __future__ import annotations

import argparse
import copy
import getpass
import hashlib
import json
import os
import re
import secrets
import sys
import time
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from qp_cli import exitcodes
from qp_cli.config import ConfigError, PlatformConfig, load_config, reference_identity_of
from qp_cli.deploy.locks import FileLock, LockTimeout
from qp_cli.output import emit, note
from qp_contracts.ids import ACCOUNT_ID_PATTERN

AUDIT_FILE = "onboard_audit.jsonl"
ONBOARD_ACCOUNT = "ONBOARD_ACCOUNT"
ROLLBACK_ONBOARD = "ROLLBACK_ONBOARD"
ACCEPT_CONFIG = "ACCEPT_CONFIG"
REJECT_INJECTION = "REJECT_INJECTION"
CONFIG_CHANGES = (ONBOARD_ACCOUNT, ROLLBACK_ONBOARD)
RECENT_AUDITS = 20
MAX_REQUEST_BYTES = 1 << 20

ACCOUNT_ID_RE = re.compile(ACCOUNT_ID_PATTERN)
ENTITY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
CAPITAL_RE = re.compile(r"^[1-9][0-9]{0,18}$")
REQUEST_KEY_RE = re.compile(r"^web\.[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SCHEDULE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
OS_USER_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
INT64_MAX = 2**63 - 1
# M1: CREDIT accounts only ever get collateral buy/sell; margin business is never offered.
ENABLED_BIZ: dict[str, frozenset[str]] = {
    "STOCK": frozenset({"BUY", "SELL"}),
    "CREDIT": frozenset({"COLLATERAL_BUY", "COLLATERAL_SELL"}),
}
REQUIRED_PARAMS = (
    "account_id",
    "account_type",
    "entity_id",
    "capital_cap_e4",
    "enabled_biz",
    "expected_fee_schedule_id",
    "fee_schedule_confirmed",
    "gateway_authorized_confirmed",
)
CREDIT_ACK = "credit_failclosed_acknowledged"
CREDIT_FAILCLOSED_TEXT = (
    "托管后，若该 CREDIT 账户存在未核实负债，买入将 fail-closed（UNSUPPORTED），直到期初基线录入；"
    "本平台目前没有基线录入工具（另开 issue 跟踪），卖出不受此限。"
)
_ACCOUNTS_TABLE_RE = re.compile(r"^[ \t]*\[\[[ \t]*exec[ \t]*\.[ \t]*accounts[ \t]*\]\]", re.MULTILINE)


class OnboardError(Exception):
    """A refusal with its HTTP-style status; `injection` holds the offending raw value when it carried TOML syntax."""

    def __init__(
        self, status: int, code: str, field: str | None = None, *, injection: Any = None, **extra: Any
    ) -> None:
        super().__init__(code)
        self.status, self.code, self.field, self.injection, self.extra = status, code, field, injection, extra

    def payload(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": False, "status": self.status, "code": self.code, **self.extra}
        if self.field is not None:
            out["field"] = self.field
        return out


@dataclass(frozen=True, slots=True)
class OnboardRequest:
    request_key: str
    expected_config_sha256: str
    account_id: str
    account_type: str
    entity_id: str
    capital_cap_e4: int
    enabled_biz: tuple[str, ...]
    digest: str

    def account_table(self) -> dict[str, Any]:
        return {
            "account_id": self.account_id,
            "account_type": self.account_type,
            "entity_id": self.entity_id,
            "capital_cap_e4": self.capital_cap_e4,
            "enabled_biz": list(self.enabled_biz),
        }


# ------------------------------------------------------------------------------------------------ helpers


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def wall_us() -> int:
    return time.time_ns() // 1000


def utc_stamp() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def has_toml_syntax(value: str) -> bool:
    """Any control character (incl. newlines), quote, backslash, bracket, `=` or `#`."""
    return any(ord(c) < 0x20 or c in '"\\[]=#' for c in value)


def toml_basic_string(value: str) -> str:
    out = ['"']
    for c in value:
        if c in ('"', "\\"):
            out.append("\\" + c)
        elif ord(c) < 0x20 or ord(c) == 0x7F:
            out.append(f"\\u{ord(c):04X}")
        else:
            out.append(c)
    out.append('"')
    return "".join(out)


def os_user() -> tuple[str, bool]:
    """(user, sanitized): an environment value, never a request input — cleaned, never refused."""
    try:
        user = getpass.getuser()
    except Exception:
        return "unknown", True
    if OS_USER_RE.fullmatch(user):
        return user, False
    return "unknown", True


def gateway_identities(cfg: PlatformConfig) -> list[str]:
    """The three Hello identities whose gateway `allowed_accounts` must list a newly managed account."""
    return [cfg.exec.identity, cfg.exec.monitor_identity, reference_identity_of(cfg)]


def audit_path(cfg: PlatformConfig) -> Path:
    return cfg.run_dir / AUDIT_FILE


def read_audits(cfg: PlatformConfig) -> list[dict[str, Any]]:
    """Every well-formed audit record, oldest first (a missing log is empty; torn lines are skipped)."""
    try:
        raw = audit_path(cfg).read_bytes()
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


def append_audit(cfg: PlatformConfig, action: str, *, seq: bool = False, **fields: Any) -> dict[str, Any]:
    """Append one record; `seq=True` (only under run/config.lock) gives it the next shared config seq."""
    user, sanitized = os_user()
    rec: dict[str, Any] = {
        "audit_id": f"aud.{wall_us()}.{secrets.token_hex(4)}",
        "request_key": None,
        "request_digest": None,
        "ts_us": wall_us(),
        "os_user": user,
        "action": action,
        "account_id": None,
        "account_type": None,
        "entity_id": None,
        "capital_cap_e4": None,
        "enabled_biz": None,
        "prev_config_sha256": None,
        "new_config_sha256": None,
    }
    if sanitized:
        rec["os_user_sanitized"] = True
    if seq:
        from qp_cli.commands.config_write import next_seq, read_config_audits

        rec["seq"] = next_seq(cfg.run_dir, read_config_audits(cfg.run_dir))
    rec.update(fields)
    path = audit_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(rec, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
    with open(path, "ab") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())
    return rec


def pending_audits(records: list[dict[str, Any]], sha: str) -> list[dict[str, Any]]:
    """Onboard/rollback records that produced `sha` and were never accepted."""
    accepted: set[str] = set()
    for r in records:
        if r.get("action") == ACCEPT_CONFIG:
            accepted.update(x for x in r.get("accepted_audit_ids") or () if isinstance(x, str))
    return [
        r
        for r in records
        if r.get("action") in CONFIG_CHANGES and r.get("new_config_sha256") == sha and r.get("audit_id") not in accepted
    ]


def pending_acceptance(cfg: PlatformConfig) -> list[dict[str, Any]]:
    """Exec-scope changes (onboardings, rollbacks, exec-scope `qp config` writes) the accept gate still waits for."""
    from qp_cli.commands.config_accept import gate_state

    return gate_state(cfg).pending


def describe_pending(sha: str, pending: list[dict[str, Any]]) -> str:
    lines = [f"qp.toml sha256 {sha[:12]}… comes from an account change that was never accepted:"]
    for r in pending:
        if r.get("action") == ONBOARD_ACCOUNT:
            lines.append(
                f"  + account {r.get('account_id')} ({r.get('account_type')}, entity {r.get('entity_id')}, "
                f"capital_cap_e4 {r.get('capital_cap_e4')}, biz {','.join(r.get('enabled_biz') or ())}) "
                f"[audit {r.get('audit_id')}]"
            )
        else:
            lines.append(f"  - rollback of account {r.get('account_id')} [audit {r.get('audit_id')}]")
    lines.append(f"review it, then run `qp up --accept-config` (or `qp account accept --sha {sha}`)")
    return "\n".join(lines)


def accept_pending(cfg: PlatformConfig, sha: str) -> list[dict[str, Any]] | None:
    """Terminal acceptance through the unified gate (`qp config accept`); `sha` must be the disk qp.toml sha.

    Returns the accepted changes, or None when nothing was pending.
    """
    from qp_cli.commands.config_accept import accept_terminal
    from qp_cli.commands.config_write import ConfigWriteError

    disk = sha256_hex(cfg.path.read_bytes())
    if disk != sha:
        raise OnboardError(409, "E_CONFLICT", "sha", disk_config_sha256=disk)
    try:
        before, result = accept_terminal(cfg.path, manual=True)
    except ConfigWriteError as exc:
        raise OnboardError(exc.status, exc.code, exc.field, **exc.extra) from None
    return None if result is None else before.pending


def _public_audit(r: dict[str, Any]) -> dict[str, Any]:
    return {k: r.get(k) for k in sorted(r) if k != "request_digest"}


# ------------------------------------------------------------------------------------------------ state


def _exec_maybe_running(cfg: PlatformConfig) -> str | None:
    """Why qp-exec may currently hold the monitor session (None only when it is known to be offline)."""
    from qp_cli.runstate import ExecStatusFile, LaunchRecord, attempt_in_progress

    status = ExecStatusFile.load(cfg.status_path)
    if status is None and cfg.status_path.exists():
        return "qp-exec liveness is unknown (exec.status.json is unreadable)"
    if status is not None and status.process_alive():
        return f"qp-exec is running (lifecycle {status.lifecycle_state or 'unknown'})"
    if attempt_in_progress(LaunchRecord(cfg.run_dir / "launch.json").latest(), status):
        return "a qp-exec launch is in progress"
    return None


def _discover_gateway(cfg: PlatformConfig, disk_account_ids: frozenset[str]) -> dict[str, Any]:
    """Opt-in read-only Gateway catalog query via `[exec.monitor]`; fails gracefully inside the JSON payload."""
    if cfg.exec.monitor is None or cfg.exec.monitor.url is None or cfg.exec.monitor.secret is None:
        return {
            "state": "UNOBSERVED",
            "items": [],
            "needs_gateway_grant": [],
            "detail": "[exec.monitor] url/secret is not configured for gateway discovery",
        }
    # The Gateway keeps one session per identity: connecting as the monitor identity would replace qp-exec's live
    # monitor session (reconciliation goes dark) or be refused as a duplicate. Online discovery would need a
    # dedicated catalog identity, which does not exist yet.
    busy = _exec_maybe_running(cfg)
    if busy is not None:
        return {
            "state": "ERROR",
            "items": [],
            "needs_gateway_grant": [],
            "detail": (
                f"discovery refused: {busy}; the gateway allows one session per identity and "
                f"{cfg.exec.monitor_identity} is qp-exec's monitor session. Stop qp-exec (qp down) and retry"
            ),
        }
    import asyncio

    from qp_broker_qmt import CatalogError, fetch_account_catalog
    from qp_cli.factories.qmt import catalog_config
    from qp_cli.secrets import SecretError, SectionedSecrets

    try:
        # Loads (and decrypts) every [exec] secret eagerly, although only the monitor session secret is used.
        secrets_store = SectionedSecrets(cfg.secrets_path, sections=("exec",))
        cat_cfg = catalog_config(cfg, secrets_store)
        snap = asyncio.run(fetch_account_catalog(cat_cfg, status="pending"))
    except (SecretError, ValueError) as exc:
        return {
            "state": "ERROR",
            "items": [],
            "needs_gateway_grant": [],
            "detail": str(exc)[:200],
        }
    except CatalogError as exc:
        return {
            "state": "ERROR",
            "items": [],
            "needs_gateway_grant": [],
            "detail": f"{exc.code}: {exc.detail}"[:200],
        }

    items = [
        {
            "account_id": m.account_id,
            "reported_account_type": m.account_type,
            "mapped_at_us": str(m.updated_us) if m.updated_us is not None else None,
            "approved_by": None,
        }
        for m in snap.mappings
        if m.effective and m.account_id not in disk_account_ids
    ]
    # `in_scope` is evaluated by the Gateway for the querying session only, so only that identity is proven missing.
    needs_grant = [
        {"account_id": m.account_id, "missing_identities": [cfg.exec.monitor_identity]}
        for m in snap.mappings
        if m.effective and not m.in_scope
    ]
    discovered_pending = [
        {
            "discovery_id": str(d.discovery_id),
            "agent_id": d.agent_id,
            "provider": d.provider,
            "broker_account_mask": d.broker_account_mask,
            "declared_account_types": list(d.declared_account_types),
            "present": d.present,
            "stale": d.stale,
            "last_reported_us": str(d.last_reported_us),
            "effective_status": d.effective_status,
        }
        for d in snap.discovered
    ]
    return {
        "state": "OK",
        "items": items,
        "needs_gateway_grant": needs_grant,
        "discovered_pending": discovered_pending,
        "server_us": str(snap.server_us),
        "detail": None,
    }


def onboard_state(cfg: PlatformConfig, *, discover: bool = False) -> dict[str, Any]:
    raw = cfg.path.read_bytes()
    disk = sha256_hex(raw)
    disk_cfg = cfg if disk == cfg.raw_sha256 else load_config(cfg.path)
    records = read_audits(cfg)
    pending = pending_acceptance(disk_cfg)
    disk_account_ids = frozenset(a.account_id for a in disk_cfg.exec.accounts)
    discovery = (
        _discover_gateway(disk_cfg, disk_account_ids)
        if discover
        else {
            "state": "UNOBSERVED",
            "items": [],
            "needs_gateway_grant": [],
            "detail": "pass --discover to query the gateway account catalog",
        }
    )
    return {
        "disk_config_sha256": disk,
        # What qp-exec reports as platform_config.config_sha256 once it runs this config (pending_restart compares it).
        "disk_exec_config_sha256": disk_cfg.exec_config_sha256,
        "disk_accounts": [
            {
                "account_id": a.account_id,
                "account_type": a.account_type,
                "entity_id": a.entity_id,
                "capital_cap_e4": str(a.capital_cap_e4),
                "enabled_biz": list(a.enabled_biz),
            }
            for a in disk_cfg.exec.accounts
        ],
        "fee_schedule": {
            "schedule_id": disk_cfg.exec.fee_schedule_id,
            "components": [
                {"name": c.name, "side": c.side, "rate_e8": str(c.rate_e8), "min_e4": str(c.min_e4)}
                for c in disk_cfg.exec.fee_components
            ],
        },
        "gateway_discovery": discovery,
        "gateway_identities": gateway_identities(disk_cfg),
        "accept_pending": (
            {
                "sha256": disk,
                "audit_ids": [r["audit_id"] for r in pending],
                "items": [_public_audit(r) for r in pending],
            }
            if pending
            else None
        ),
        "recent_audits": [_public_audit(r) for r in records[-RECENT_AUDITS:]],
        "credit_failclosed_text": CREDIT_FAILCLOSED_TEXT,
    }


# ------------------------------------------------------------------------------------------------ validation


def _bad(field: str, value: Any) -> OnboardError:
    strings = (
        [value]
        if isinstance(value, str)
        else [v for v in value if isinstance(v, str)]
        if isinstance(value, list)
        else []
    )
    injection = value if any(has_toml_syntax(s) for s in strings) else None
    return OnboardError(400, "E_INVALID_PARAMS", field, injection=injection)


def _confirmed(params: dict[str, Any], key: str) -> None:
    if params.get(key) is not True:
        raise OnboardError(400, "E_INVALID_PARAMS", f"params.{key}")


def request_digest(raw: dict[str, Any]) -> str:
    canon = {"expected_config_sha256": raw["expected_config_sha256"], "params": raw["params"]}
    return sha256_hex(json.dumps(canon, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def validate_request(raw: Any, cfg: PlatformConfig) -> OnboardRequest:
    if not isinstance(raw, dict) or set(raw) != {"request_key", "expected_config_sha256", "params"}:
        raise OnboardError(400, "E_INVALID_BODY", "body")
    rk = raw["request_key"]
    if not isinstance(rk, str) or not REQUEST_KEY_RE.fullmatch(rk):
        raise _bad("request_key", rk)
    sha = raw["expected_config_sha256"]
    if not isinstance(sha, str) or not SHA256_RE.fullmatch(sha):
        raise _bad("expected_config_sha256", sha)
    params = raw["params"]
    if not isinstance(params, dict):
        raise OnboardError(400, "E_INVALID_PARAMS", "params")
    allowed = {*REQUIRED_PARAMS, CREDIT_ACK}
    for key in params:
        if key not in allowed:
            raise _bad("params", key) if isinstance(key, str) else OnboardError(400, "E_INVALID_PARAMS", "params")
    for key in REQUIRED_PARAMS:
        if key not in params:
            raise OnboardError(400, "E_INVALID_PARAMS", f"params.{key}")

    account_id = params["account_id"]
    if not isinstance(account_id, str) or not ACCOUNT_ID_RE.fullmatch(account_id):
        raise _bad("params.account_id", account_id)
    account_type = params["account_type"]
    if not isinstance(account_type, str) or account_type not in ENABLED_BIZ:
        raise _bad("params.account_type", account_type)
    entity_id = params["entity_id"]
    if not isinstance(entity_id, str) or not ENTITY_ID_RE.fullmatch(entity_id):
        raise _bad("params.entity_id", entity_id)
    cap = params["capital_cap_e4"]
    if not isinstance(cap, str) or not CAPITAL_RE.fullmatch(cap) or int(cap) > INT64_MAX:
        raise _bad("params.capital_cap_e4", cap)
    biz = params["enabled_biz"]
    if (
        not isinstance(biz, list)
        or not biz
        or not all(isinstance(b, str) for b in biz)
        or len(set(biz)) != len(biz)
        or not set(biz) <= ENABLED_BIZ[account_type]
    ):
        raise _bad("params.enabled_biz", biz)
    fee_id = params["expected_fee_schedule_id"]
    if not isinstance(fee_id, str) or not SCHEDULE_ID_RE.fullmatch(fee_id):
        raise _bad("params.expected_fee_schedule_id", fee_id)
    _confirmed(params, "fee_schedule_confirmed")
    _confirmed(params, "gateway_authorized_confirmed")
    if account_type == "CREDIT":
        _confirmed(params, CREDIT_ACK)
    elif CREDIT_ACK in params:
        raise OnboardError(400, "E_INVALID_PARAMS", f"params.{CREDIT_ACK}")
    if fee_id != cfg.exec.fee_schedule_id:
        raise OnboardError(
            409, "E_CONFLICT", "params.expected_fee_schedule_id", fee_schedule_id=cfg.exec.fee_schedule_id
        )
    return OnboardRequest(
        request_key=rk,
        expected_config_sha256=sha,
        account_id=account_id,
        account_type=account_type,
        entity_id=entity_id,
        capital_cap_e4=int(cap),
        enabled_biz=tuple(sorted(biz)),
        digest=request_digest(raw),
    )


def _audit_rejection(cfg: PlatformConfig, exc: OnboardError, raw: Any) -> None:
    rk = raw.get("request_key") if isinstance(raw, dict) else None
    append_audit(
        cfg,
        REJECT_INJECTION,
        request_key=rk if isinstance(rk, str) and REQUEST_KEY_RE.fullmatch(rk) else None,
        rejected_field=exc.field,
        rejected_value=json.dumps(exc.injection)[:256],
        rejected_code=exc.code,
    )


# ------------------------------------------------------------------------------------------------ onboard


def render_account(req: OnboardRequest, *, stamp: str, user: str) -> str:
    return (
        f"\n# qp account onboard: request_key={req.request_key} ts={stamp} os_user={user}\n"
        "[[exec.accounts]]\n"
        f"account_id = {toml_basic_string(req.account_id)}\n"
        f"account_type = {toml_basic_string(req.account_type)}\n"
        f"entity_id = {toml_basic_string(req.entity_id)}\n"
        f"capital_cap_e4 = {req.capital_cap_e4}\n"
        f"enabled_biz = [{', '.join(toml_basic_string(b) for b in req.enabled_biz)}]\n"
    )


def semantic_append_ok(old: dict[str, Any], new: dict[str, Any], expected: dict[str, Any]) -> bool:
    """`new` is exactly `old` plus `expected` appended to `exec.accounts` (no other key added or changed)."""
    accounts = new.get("exec", {}).get("accounts") if isinstance(new.get("exec"), dict) else None
    if not isinstance(accounts, list) or not accounts or accounts[-1] != expected:
        return False
    stripped = copy.deepcopy(new)
    stripped["exec"]["accounts"].pop()
    return bool(stripped == old)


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


def _replace_config(cfg: PlatformConfig, new_bytes: bytes) -> None:
    """tmp (flush + fsync) -> full `load_config` check -> os.replace."""
    tmp = cfg.path.with_name(f".{cfg.path.name}.{secrets.token_hex(6)}.tmp")
    try:
        _fsync_write(tmp, new_bytes, exclusive=True)
        try:
            load_config(tmp)
        except ConfigError as exc:
            raise OnboardError(422, "E_CONFIG_INVALID", "config", detail=str(exc)[:200]) from exc
        os.replace(tmp, cfg.path)
    finally:
        tmp.unlink(missing_ok=True)
    _fsync_dir(cfg.path.parent)


def _backup(cfg: PlatformConfig, data: bytes, sha: str) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    path = cfg.path.with_name(f"{cfg.path.name}.bak.{sha[:12]}.{stamp}")
    _fsync_write(path, data, exclusive=True)
    return path


def _onboard_result(rec: dict[str, Any], *, idempotent: bool) -> dict[str, Any]:
    return {
        "ok": True,
        "idempotent": idempotent,
        "audit_id": rec["audit_id"],
        "request_key": rec["request_key"],
        "account_id": rec["account_id"],
        "account_type": rec["account_type"],
        "prev_config_sha256": rec["prev_config_sha256"],
        "new_config_sha256": rec["new_config_sha256"],
        "backup": rec.get("backup"),
    }


def onboard(cfg: PlatformConfig, raw: Any) -> dict[str, Any]:
    try:
        req = validate_request(raw, cfg)
    except OnboardError as exc:
        if exc.injection is not None:
            _audit_rejection(cfg, exc, raw)
        raise
    with FileLock.acquire(cfg.run_dir / "config.lock", timeout_s=10):
        records = read_audits(cfg)
        prior = [r for r in records if r.get("action") == ONBOARD_ACCOUNT and r.get("request_key") == req.request_key]
        if prior:
            if prior[0].get("request_digest") == req.digest:
                return _onboard_result(prior[0], idempotent=True)
            raise OnboardError(409, "E_CONFLICT", "request_key")
        old_bytes = cfg.path.read_bytes()
        prev = sha256_hex(old_bytes)
        if prev != req.expected_config_sha256:
            raise OnboardError(409, "E_CONFLICT", "expected_config_sha256", disk_config_sha256=prev)
        try:
            old_text = old_bytes.decode("utf-8")
            old = tomllib.loads(old_text)
            load_config(cfg.path)
        except (UnicodeDecodeError, tomllib.TOMLDecodeError, ConfigError) as exc:
            raise OnboardError(422, "E_CONFIG_INVALID", "config", detail=str(exc)[:200]) from exc
        accounts = old.get("exec", {}).get("accounts")
        if not _ACCOUNTS_TABLE_RE.search(old_text) or not isinstance(accounts, list):
            raise OnboardError(422, "E_CONFIG_LAYOUT", "exec.accounts", detail="use [[exec.accounts]] tables")
        if any(isinstance(a, dict) and a.get("account_id") == req.account_id for a in accounts):
            raise OnboardError(409, "E_ACCOUNT_EXISTS", "params.account_id")

        user, _ = os_user()
        sep = "" if old_text.endswith("\n") or not old_text else "\n"
        new_text = old_text + sep + render_account(req, stamp=utc_stamp(), user=user)
        try:
            new = tomllib.loads(new_text)
        except tomllib.TOMLDecodeError:
            new = {}
        if not semantic_append_ok(old, new, req.account_table()):
            refusal = OnboardError(422, "E_CONFIG_INJECTION", "config")
            append_audit(
                cfg,
                REJECT_INJECTION,
                request_key=req.request_key,
                request_digest=req.digest,
                account_id=req.account_id,
                rejected_field="config",
                rejected_value=json.dumps(req.account_table())[:256],
                rejected_code=refusal.code,
            )
            raise refusal
        new_bytes = new_text.encode("utf-8")
        new_sha = sha256_hex(new_bytes)
        backup = _backup(cfg, old_bytes, prev)
        fields: dict[str, Any] = {
            "request_key": req.request_key,
            "request_digest": req.digest,
            "account_id": req.account_id,
            "account_type": req.account_type,
            "entity_id": req.entity_id,
            "capital_cap_e4": str(req.capital_cap_e4),
            "enabled_biz": list(req.enabled_biz),
            "prev_config_sha256": prev,
            "new_config_sha256": new_sha,
            "backup": backup.name,
        }
        # The audit precedes the replace: a crash in between leaves an audit for a sha that is not on disk (inert),
        # never an onboarded config without its audit.
        rec = append_audit(cfg, ONBOARD_ACCOUNT, seq=True, **fields)
        _replace_config(cfg, new_bytes)
        return _onboard_result(rec, idempotent=False)


# ------------------------------------------------------------------------------------------------ rollback


def _backups_for(cfg: PlatformConfig, sha: str) -> list[Path]:
    """Backups named for `sha` whose bytes really hash to it, newest first."""
    out = []
    for p in sorted(cfg.path.parent.glob(f"{cfg.path.name}.bak.{sha[:12]}.*"), reverse=True):
        try:
            if sha256_hex(p.read_bytes()) == sha:
                out.append(p)
        except OSError:
            continue
    return out


def rollback(cfg: PlatformConfig, to_sha: str) -> dict[str, Any]:
    if not SHA256_RE.fullmatch(to_sha):
        raise OnboardError(400, "E_INVALID_PARAMS", "to")
    with FileLock.acquire(cfg.run_dir / "config.lock", timeout_s=10):
        cur_bytes = cfg.path.read_bytes()
        cur = sha256_hex(cur_bytes)
        records = read_audits(cfg)
        match = [
            r
            for r in records
            if r.get("action") == ONBOARD_ACCOUNT
            and r.get("prev_config_sha256") == to_sha
            and r.get("new_config_sha256") == cur
        ]
        candidates = _backups_for(cfg, to_sha)
        if not match or not candidates:
            code = "E_ROLLBACK_CAS" if not match else "E_BACKUP_MISSING"
            raise OnboardError(
                409,
                code,
                "to",
                current_config_sha256=cur,
                candidate_backups=[p.name for p in sorted(cfg.path.parent.glob(f"{cfg.path.name}.bak.*"))][-10:],
            )
        rec = match[-1]
        named = [p for p in candidates if p.name == rec.get("backup")]
        source = (named or candidates)[0]
        data = source.read_bytes()
        out = append_audit(
            cfg,
            ROLLBACK_ONBOARD,
            seq=True,
            account_id=rec.get("account_id"),
            account_type=rec.get("account_type"),
            prev_config_sha256=cur,
            new_config_sha256=to_sha,
            reverted_audit_id=rec.get("audit_id"),
            backup=source.name,
        )
        _replace_config(cfg, data)
        return {
            "ok": True,
            "audit_id": out["audit_id"],
            "account_id": rec.get("account_id"),
            "prev_config_sha256": cur,
            "new_config_sha256": to_sha,
            "restored_from": source.name,
            "next": "qp up --accept-config",
        }


# ------------------------------------------------------------------------------------------------ CLI


def add_parser(sub: Any) -> None:
    acc = sub.add_parser(
        "account",
        help="account onboarding: append [[exec.accounts]] (audited; only onboard-state --discover decrypts [exec])",
    )
    a_sub = acc.add_subparsers(dest="account_cmd", required=True)
    st = a_sub.add_parser("onboard-state", help="disk config, fee schedule, gateway identities, pending acceptance")
    st.add_argument(
        "--discover",
        action="store_true",
        help="read-only gateway account catalog query as [exec.monitor]; decrypts [exec] secrets and refuses "
        "while qp-exec may be running (one gateway session per identity)",
    )
    a_sub.add_parser("onboard", help="append one [[exec.accounts]] table; JSON request on stdin")
    rb = a_sub.add_parser("rollback", help="undo the latest onboarding (CAS on audit, disk sha and backup)")
    rb.add_argument("--to", required=True, help="prev_config_sha256 recorded by the onboarding to undo")
    ac = a_sub.add_parser("accept", help="accept the onboarded/rolled-back config so `qp exec run` may boot it")
    ac.add_argument("--sha", required=True, help="disk qp.toml sha256 to accept")


def _refused(exc: OnboardError) -> int:
    emit(exc.payload())
    return exitcodes.REFUSED


def run_account(cfg: PlatformConfig, args: argparse.Namespace) -> int:
    try:
        if args.account_cmd == "onboard-state":
            emit(onboard_state(cfg, discover=bool(args.discover)))
            return exitcodes.OK
        if args.account_cmd == "onboard":
            data = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
            if len(data) > MAX_REQUEST_BYTES:
                return _refused(OnboardError(400, "E_INVALID_BODY", "body"))
            try:
                raw = json.loads(data)
            except ValueError:
                return _refused(OnboardError(400, "E_INVALID_BODY", "body"))
            emit(onboard(cfg, raw))
            return exitcodes.OK
        if args.account_cmd == "rollback":
            result = rollback(cfg, args.to)
            note(f"rolled back to {args.to[:12]}…; review and run `qp up --accept-config`")
            emit(result)
            return exitcodes.OK
        if args.account_cmd == "accept":
            if not SHA256_RE.fullmatch(args.sha):
                return _refused(OnboardError(400, "E_INVALID_PARAMS", "sha"))
            accepted = accept_pending(cfg, args.sha)
            emit(
                {"ok": True, "accepted": accepted is not None, "sha256": args.sha}
                | ({"audit_ids": [r["audit_id"] for r in accepted]} if accepted else {"reason": "NOTHING_PENDING"})
            )
            return exitcodes.OK
    except OnboardError as exc:
        return _refused(exc)
    except LockTimeout as exc:
        return _refused(OnboardError(409, "E_CONFIG_LOCKED", detail=str(exc)))
    except (OSError, ConfigError) as exc:
        note(f"qp account {args.account_cmd}: {exc}")
        return exitcodes.FAILED
    note(f"unknown account command {args.account_cmd}")
    return exitcodes.USAGE
