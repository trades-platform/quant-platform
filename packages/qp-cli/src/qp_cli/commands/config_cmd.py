"""`qp config`: the platform config catalogue, its current values and the audited Tier 2-D writes.

- `schema --json`: every qp.toml section/key with its tier (`1`/`2-D`/`2-X`/`3`), scope, type/constraints, the lock
  reason of Tier 3 keys and the terminal command that edits a key ("where to edit").
- `state --json`: the config fingerprints and, per key, `base_value` (qp.toml), `managed_value` (qp.managed.toml),
  `effective_value` (merged), tier, scope and `inactive`; plus the overlay's errors (it is reported, never fatal here),
  the pending staged change, the rollback candidate and recent config audits.
- `stage|apply|discard|revert|rollback`: see `qp_cli.commands.config_write`.

Every subcommand loads the config in layers (`load_config_layers`), so a broken qp.managed.toml never prevents
inspecting or repairing it. None of them ever opens, parses or stats secrets.toml: secret keys only ever show their
`secret://<section>/<name>` reference. qp-web runs this command (`--config-command`) instead of parsing qp.toml itself.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from qp_cli import exitcodes
from qp_cli.config import (
    ACCOUNT_OVERRIDES,
    INSTRUMENT_OVERRIDES,
    MANAGED_KEYS,
    LayeredConfig,
    PlatformConfig,
    config_tree,
    keyed_key,
)
from qp_cli.output import emit
from qp_cli.secrets import is_secret_ref

SCHEMA_VER = 1
TIERS = ("1", "2-D", "2-X", "3")

LOCK_REASONS: dict[str, str] = {
    "LIVE_SWITCH": "decides whether this platform trades live; the web console must not flip it",
    "IDENTITY": "identity or namespace root (gateway identities, account interlock subjects)",
    "INDEX_KEY": "array index key; add or remove entries by editing qp.toml",
    "TOPOLOGY": "deployment topology (paths, ports, instance root)",
    "CODE_ENTRY": "the value is imported or executed",
    "SAFETY_SWITCH": "safety switch",
    "NOT_ENFORCED": "qp-exec does not enforce this value; making it editable would fake a control",
    "CONTRACT": "contract or data-contract commitment of the deployer",
    "OUTBOUND": "outbound target of trading data or alerts",
    "SECRET": "secret reference; values live in secrets.toml, which the web chain never reads",
    "SOURCE_SWITCH": "switching the data source needs a complete gateway/secrets set; a gap crash-loops qp-data",
    "REFRESH_DEFECT": "running clients do not refresh the calendar yet",
    "CHANNEL_SECURITY": "transport channel security",
    "TRUST_ROOT": "transport trust root or key material",
    "WEB_PRIVILEGE": "widens what the web console may do; only the terminal may switch it",
    "SUPPLY_CHAIN": "supply-chain policy of strategy environments",
    "LIVE_CLOCK": "live trading takes the trading day from the clock and calendar",
}


@dataclass(frozen=True, slots=True)
class KeyDef:
    name: str
    type: str
    tier: str
    lock: str | None = None
    scope: str | None = None  # defaults to the section scope
    constraints: Mapping[str, Any] | None = None
    default: Any = None
    ref_section: str | None = None  # secret reference into this secrets.toml section
    redact: bool = False  # plaintext URL that may embed credentials: show scheme://host only
    not_enforced_by_exec: bool = False
    note: str | None = None


@dataclass(frozen=True, slots=True)
class SectionDef:
    path: str  # dotted path, e.g. "exec.accounts"
    scope: str
    keys: tuple[KeyDef, ...]
    array: bool = False
    index_key: str | None = None
    active_when: Mapping[str, str] | None = None  # {"platform.env": "sim"} / {"data.source": "qmt"}

    @property
    def header(self) -> str:
        return f"[[{self.path}]]" if self.array else f"[{self.path}]"


def _k(name: str, type_: str, tier: str, lock: str | None = None, **kw: Any) -> KeyDef:
    return KeyDef(name=name, type=type_, tier=tier, lock=lock, **kw)


_SIM = {"platform.env": "sim"}
_QMT = {"data.source": "qmt"}
_TICKFLOW = {"data.source": "tickflow"}
_U63 = {"min": 1, "max": 2**63 - 1}

SECTIONS: tuple[SectionDef, ...] = (
    SectionDef(
        "platform",
        "exec",
        (
            _k("env", "enum", "3", "LIVE_SWITCH", constraints={"enum": ["sim", "live"]}),
            _k("execution_group", "string", "3", "IDENTITY", note="must not start with 'data-'"),
            _k("home", "path", "3", "TOPOLOGY", default="."),
            _k(
                "trading_day",
                "yyyymmdd",
                "2-X",
                "LIVE_CLOCK",
                note="2-X only with platform.env = 'sim'; live takes it from the clock",
            ),
        ),
    ),
    SectionDef(
        "exec",
        "exec",
        (
            _k("db", "path", "3", "TOPOLOGY", default="data/exec.db"),
            _k("broker_id", "string", "3", "IDENTITY"),
            _k("gateway_id", "string", "3", "IDENTITY"),
            _k("identity", "string", "3", "IDENTITY"),
            _k("monitor_identity", "string", "3", "IDENTITY"),
            _k("ctl_port", "int", "3", "TOPOLOGY", constraints={"min": 0, "max": 65535}, default=0),
            _k("broker_factory", "import_ref", "3", "CODE_ENTRY"),
            _k("reference_factory", "import_ref", "3", "CODE_ENTRY"),
            _k("monitor_factory", "import_ref", "3", "CODE_ENTRY", note="live: required (no monitor opt-out)"),
            _k("refuse_outer_job", "bool", "3", "SAFETY_SWITCH"),
            _k("enabled_algos", "string[]", "2-X", default=["DirectLimit"]),
            _k("max_strategies", "int", "3", "NOT_ENFORCED", default=16, not_enforced_by_exec=True),
        ),
    ),
    SectionDef(
        "exec.fees",
        "exec",
        (
            _k("schedule_id", "string", "3", "CONTRACT", default="default"),
            _k(
                "components",
                "table[]",
                "3",
                "CONTRACT",
                constraints={
                    "name": ["COMMISSION", "STAMP_DUTY", "TRANSFER_FEE", "REG_FEE", "OTHER"],
                    "side": ["BUY", "SELL", "BOTH"],
                    "rate_e8": {"min": 0},
                    "min_e4": {"min": 0},
                },
            ),
        ),
    ),
    SectionDef(
        "exec.alerts",
        "exec",
        (
            _k("webhook_url", "url", "3", "OUTBOUND", redact=True),
            _k("heartbeat_url", "url", "3", "OUTBOUND", redact=True),
        ),
    ),
    SectionDef(
        "exec.reference",
        "exec",
        (
            _k("identity", "string", "3", "IDENTITY", note="default qpd-<execution_group>"),
            _k("url", "url", "3", "OUTBOUND"),
            _k("secret", "secret_ref", "3", "SECRET", ref_section="exec"),
        ),
    ),
    *(
        SectionDef(
            f"exec.{name}",
            "exec",
            (
                _k("url", "url", "3", "OUTBOUND", note=note),
                _k("secret", "secret_ref", "3", "SECRET", ref_section="exec"),
                _k("seq_store", "path", "3", "TOPOLOGY", default=f"<exec.db dir>/{prefix}.seq.json"),
                _k("channel_mode", "enum", "3", "CHANNEL_SECURITY", constraints={"enum": ["multiplexed", "split"]}),
                _k(
                    "channel_binding",
                    "enum",
                    "3",
                    "CHANNEL_SECURITY",
                    constraints={"enum": ["required", "allow_none"]},
                ),
            ),
        )
        for name, prefix, note in (
            ("broker", "qpx", "read by qp_cli.factories.qmt:broker"),
            ("monitor", "qpm", "default [exec.broker].url; the secret is never inherited"),
        )
    ),
    SectionDef(
        "exec.accounts",
        "exec",
        (
            _k("account_id", "string", "3", "INDEX_KEY"),
            _k("account_type", "enum", "3", "IDENTITY", constraints={"enum": ["STOCK", "CREDIT"]}),
            _k("entity_id", "string", "3", "IDENTITY"),
            _k("capital_cap_e4", "int_e4", "2-X", constraints=_U63),
            _k(
                "enabled_biz",
                "string[]",
                "3",
                "NOT_ENFORCED",
                not_enforced_by_exec=True,
                note="business scope is bounded by the broker counter and each strategy's BookConfig",
            ),
        ),
        array=True,
        index_key="account_id",
    ),
    SectionDef(
        "sim",
        "exec",
        (
            _k("calendar", "yyyymmdd[]", "2-X"),
            _k(
                "start",
                "hh:mm:ss",
                "2-X",
                default="09:30:00",
                note="qp.toml may also say 'wall' (sim clock = wall clock; trading_day must be today)",
            ),
            _k("max_participation_bp", "int", "2-X", default=1000),
            _k("cancel_propagation_ms", "int", "2-X", default=1900),
        ),
        active_when=_SIM,
    ),
    SectionDef(
        "sim.market",
        "exec",
        (
            _k("seed", "int", "3", "CONTRACT", default=0, note="one synthetic path for qp-data and the sim exchange"),
            _k("max_dev_bp", "int", "3", "CONTRACT", constraints={"min": 1, "max": 2000}, default=500),
            _k("quote_interval_ms", "int", "3", "CONTRACT", constraints={"min": 100, "max": 60_000}, default=1000),
        ),
        active_when=_SIM,
    ),
    SectionDef(
        "sim.instruments",
        "exec",
        (
            _k("symbol", "symbol", "3", "INDEX_KEY"),
            _k("exchange", "string", "3", "INDEX_KEY"),
            _k("inst_class", "string", "2-X", default="MAIN"),
            _k("tick_e4", "int_e4", "2-X", constraints={"min": 1}),
            _k("up_limit_e4", "int_e4", "2-X", note=">= down_limit_e4"),
            _k("down_limit_e4", "int_e4", "2-X", note="<= up_limit_e4"),
            _k("lot", "int", "2-X", constraints={"min": 1}, default=100),
            _k("suspended", "bool", "2-X", default=False),
            _k("t0", "bool", "2-X", default=False),
            _k("ref_px_e4", "int_e4", "2-X"),
        ),
        array=True,
        index_key="symbol",
        active_when=_SIM,
    ),
    SectionDef(
        "data",
        "data",
        (
            _k("enabled", "bool", "2-X", scope="exec", default=False),
            _k(
                "source",
                "enum",
                "3",
                "SOURCE_SWITCH",
                constraints={"enum": ["none", "tickflow", "qmt", "sim"]},
                note="'sim' (platform.env = 'sim' only) serves the [sim.market] synthetic path",
            ),
            _k("calendar", "yyyymmdd[]", "3", "REFRESH_DEFECT"),
            _k("symbols", "symbol[]", "2-D", constraints={"max_items": 500, "unique": True}),
            _k("port", "int", "3", "TOPOLOGY", default=0),
            _k("allowed_lateness_ms", "int", "2-D", constraints={"min": 0, "max": 10_000}, default=3000),
        ),
    ),
    SectionDef(
        "data.tickflow",
        "data",
        (
            _k("base_url", "url", "3", "OUTBOUND"),
            _k("token", "secret_ref", "3", "SECRET", ref_section="data"),
            _k("final_lag_ms", "int", "2-D", constraints={"min": 0, "max": 3_600_000}, default=60_000),
            _k("adjust_modes", "enum[]", "3", "CONTRACT", constraints={"enum": ["NONE", "FRONT_RATIO"]}),
        ),
        active_when=_TICKFLOW,
    ),
    SectionDef(
        "data.qmt",
        "data",
        (
            _k("url", "url", "3", "OUTBOUND"),
            _k("gateway_id", "string", "3", "IDENTITY"),
            _k("identity", "string", "3", "IDENTITY", note="default qpd-data-<execution_group>"),
            _k("secret", "secret_ref", "3", "SECRET", ref_section="data"),
            _k("accounts", "string[]", "3", "IDENTITY", constraints={"items": 1}),
            _k("channel_mode", "enum", "3", "CHANNEL_SECURITY", constraints={"enum": ["multiplexed", "split"]}),
            _k("channel_binding", "enum", "3", "CHANNEL_SECURITY", constraints={"enum": ["required", "allow_none"]}),
            _k("max_symbols_per_call", "int", "2-D", constraints={"min": 1, "max": 500}, default=50),
            _k("adjust_modes", "enum[]", "3", "CONTRACT", constraints={"enum": ["NONE", "FRONT_RATIO"]}),
        ),
        active_when=_QMT,
    ),
    SectionDef(
        "data.qmt.tls",
        "data",
        (
            _k("ca_file", "path", "3", "TRUST_ROOT"),
            _k("cert_file", "path", "3", "TRUST_ROOT"),
            _k("key_file", "path", "3", "TRUST_ROOT"),
            _k("server_cert_sha256", "string[]", "3", "TRUST_ROOT"),
            _k("min_version", "enum", "3", "TRUST_ROOT", constraints={"enum": ["TLSv1_3", "TLSv1_2"]}),
        ),
        active_when=_QMT,
    ),
    SectionDef(
        "data.qmt.zmq",
        "data",
        (
            _k("server_public_key", "string", "3", "TRUST_ROOT"),
            _k("quote_server_public_key", "string", "3", "TRUST_ROOT"),
            _k("client_public_key", "string", "3", "TRUST_ROOT"),
            _k("client_secret_key", "secret_ref", "3", "SECRET", ref_section="data"),
        ),
        active_when=_QMT,
    ),
    SectionDef(
        "web",
        "web",
        (
            _k("port", "int", "3", "TOPOLOGY", constraints={"min": 1, "max": 65535}, default=8780),
            _k("argv", "string[]", "3", "CODE_ENTRY"),
            _k("account_onboarding", "bool", "3", "WEB_PRIVILEGE", default=False),
            _k(
                "config_management",
                "enum",
                "3",
                "WEB_PRIVILEGE",
                constraints={"enum": ["off", "terminal_accept", "web_accept"]},
                default="off",
            ),
        ),
    ),
    SectionDef(
        "deploy",
        "deploy",
        (
            _k("mode", "enum", "3", "SUPPLY_CHAIN", constraints={"enum": ["offline", "online"]}, default="offline"),
            _k("wheelhouse", "path", "3", "SUPPLY_CHAIN", default="wheelhouse"),
            _k("host_wheels", "path", "3", "SUPPLY_CHAIN", default="wheelhouse/host"),
        ),
    ),
)

_RESTART = {
    "exec": ["qp down --config <qp.toml> --wait 60", "qp up --config <qp.toml>"],
    "data": [
        "# restart qp-data (console: Modules > restart qp-data) or restart qp-exec:",
        "qp down --config <qp.toml> --wait 60",
        "qp up --config <qp.toml>",
    ],
    "web": ["qp down --web-only --config <qp.toml>", "qp up --web-only --config <qp.toml>"],
    "deploy": ["# takes effect on the next `qp deploy` run"],
}


def cli_command(section: SectionDef, key: KeyDef) -> str:
    """Terminal command card text for one key; `<...>` runs are placeholders the operator must replace."""
    if key.ref_section is not None:
        return "\n".join(
            [
                f"qp secrets set --config <qp.toml> --section {key.ref_section} --name <name>",
                f'# then in qp.toml {section.header}: {key.name} = "secret://{key.ref_section}/<name>"',
                *_RESTART[key.scope or section.scope],
            ]
        )
    where = section.header
    if section.array and section.index_key is not None and key.name != section.index_key:
        where = f"{section.header} ({section.index_key} = <{section.index_key}>)"
    path = _overlay_pattern(section.path, key.name)
    d = MANAGED_KEYS.get(path)
    if d is not None:
        value = {"symbols": "<symbol>,<symbol>", "names": "<name>,<name>", "days": "<YYYYMMDD>,<YYYYMMDD>",
                 "bool": "true|false"}.get(d.kind, "<value>")
        target = path.replace("*", f"<{section.index_key}>") if section.index_key else path
        if d.scope == "data":
            follow = f"# then restart qp-data (Settings > restart qp-data); `qp config revert {target}` drops it"
            return "\n".join(
                [f"qp config stage --config <qp.toml> --set {target}={value}", "qp config apply --config <qp.toml>"
                 " --scope data", follow]
            )
        return "\n".join(
            [
                f"qp config stage --config <qp.toml> --set {target}={value}",
                "qp config apply --config <qp.toml> --scope exec",
                "# qp-exec boots it only once accepted: stop qp-exec, then",
                "qp up --accept-config --config <qp.toml>",
            ]
        )
    lines = [f"# edit <qp.toml>: {where} {key.name} = <value>"]
    if section.path == "exec.accounts" and key.name == section.index_key:
        lines = ["# add an account: Accounts page onboarding, or `qp account onboard` (JSON request on stdin)"]
    return "\n".join([*lines, *_RESTART[key.scope or section.scope]])


def schema_doc() -> dict[str, Any]:
    sections = []
    for sec in SECTIONS:
        keys = []
        for key in sec.keys:
            scope = key.scope or sec.scope
            item: dict[str, Any] = {
                "name": key.name,
                "key": f"{sec.path}.*.{key.name}" if sec.array else f"{sec.path}.{key.name}",
                "type": key.type,
                "tier": key.tier,
                "scope": scope,
                "web_writable": _overlay_pattern(sec.path, key.name) in MANAGED_KEYS,
                "constraints": dict(key.constraints) if key.constraints else None,
                "default": key.default,
                "secret_ref": key.ref_section is not None,
                "redacted": key.redact,
                "not_enforced_by_exec": key.not_enforced_by_exec,
                "note": key.note,
                "lock": None,
                "cli_command": cli_command(sec, key),
            }
            if key.tier == "3":
                assert key.lock is not None  # noqa: S101 - every Tier 3 key carries a lock reason
                item["lock"] = {"code": key.lock, "reason": LOCK_REASONS[key.lock]}
            elif key.lock is not None:
                # Conditional tier (e.g. platform.trading_day is 2-X only in sim): the lock that applies otherwise.
                item["lock_otherwise"] = {"code": key.lock, "reason": LOCK_REASONS[key.lock]}
            keys.append(item)
        sections.append(
            {
                "path": sec.path,
                "header": sec.header,
                "scope": sec.scope,
                "array": sec.array,
                "index_key": sec.index_key,
                "active_when": dict(sec.active_when) if sec.active_when else None,
                "keys": keys,
            }
        )
    return {
        "schema_ver": SCHEMA_VER,
        "tiers": list(TIERS),
        "lock_reasons": LOCK_REASONS,
        "sections": sections,
        "managed_keys": [
            {
                "key": d.key,
                "kind": d.kind,
                "min": d.lo,
                "max": d.hi,
                "active_when": None if d.when is None else {d.when[0]: d.when[1]},
                "scope": d.scope,
                "tier": d.tier,
            }
            for d in MANAGED_KEYS.values()
        ],
    }


# ---------------------------------------------------------------------------------------------- state

_OVERLAY_TABLES = {"exec.accounts": ACCOUNT_OVERRIDES, "sim.instruments": INSTRUMENT_OVERRIDES}


def _overlay_pattern(section: str, name: str) -> str:
    """Catalogue key of a schema key (`exec.accounts` rows map to `exec.account_overrides.*.<name>`)."""
    table = _OVERLAY_TABLES.get(section)
    return f"{table}.*.{name}" if table is not None else f"{section}.{name}"


def _overlay_key(section: str, index: str | None, name: str) -> str:
    table = _OVERLAY_TABLES.get(section)
    if table is not None and index is not None:
        return keyed_key(table, index, name)
    return f"{section}.{name}"


def _get(tree: Any, path: str) -> Any:
    node = tree
    for part in path.split("."):
        if not isinstance(node, Mapping):
            return None
        node = node.get(part)
    return node


def _redact_url(value: Any) -> tuple[Any, bool]:
    if not isinstance(value, str) or is_secret_ref(value):
        return value, False
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port is not None else ""
    except ValueError:
        return "<redacted>", True
    if not parts.scheme or not host:
        return "<redacted>", True
    return f"{parts.scheme}://{host}{port}/…", True


def _inactive(sec: SectionDef, cfg: PlatformConfig) -> str | None:
    if sec.active_when:
        for path, want in sec.active_when.items():
            got = cfg.env if path == "platform.env" else cfg.data.source
            if got != want:
                return f"{path} != {want!r}"
    return None


def _tier(sec: SectionDef, key: KeyDef, cfg: PlatformConfig) -> str:
    if key.tier != "3" and (sec.path == "sim" or sec.path == "sim.instruments" or key.name == "trading_day"):
        return key.tier if cfg.env == "sim" else "3"
    return key.tier


def _entries(sec: SectionDef, tree: Mapping[str, Any], raw: Mapping[str, Any]) -> list[tuple[str | None, Any, Any]]:
    """(index, effective table, raw qp.toml table) for each table of the section."""
    if sec.array:
        assert sec.index_key is not None  # noqa: S101 - array sections always have an index key
        eff_list = _get(tree, sec.path) or []
        raw_list = _get(raw, sec.path) or []
        out: list[tuple[str | None, Any, Any]] = []
        for i, eff in enumerate(eff_list):
            raw_t = raw_list[i] if isinstance(raw_list, list) and i < len(raw_list) else {}
            out.append((str(eff.get(sec.index_key)), eff, raw_t if isinstance(raw_t, Mapping) else {}))
        return out
    eff = _get(tree, sec.path)
    raw_t = _get(raw, sec.path)
    raw_t = raw_t if isinstance(raw_t, Mapping) else {}
    if eff is None:
        # Not loaded by qp-exec (e.g. [data.qmt] while data.source != "qmt"): show what qp.toml says, unvalidated.
        eff = {k: v for k, v in raw_t.items() if not isinstance(v, Mapping)}
    return [(None, eff, raw_t)]


def _managed_status(layers: LayeredConfig) -> dict[str, str]:
    """Per overlay entry: "active" | "inactive" | "error"."""
    errors = {i.key for i in layers.managed_errors if i.key is not None}
    inactive = set(layers.cfg.managed_inactive) if layers.merged_cfg is not None else set()
    out: dict[str, str] = {}
    for key in layers.managed_entries:
        if key == "schema_ver" and key not in errors:
            continue
        out[key] = "error" if key in errors else "inactive" if key in inactive else "active"
    if layers.merged_cfg is None:
        for key in out:
            if out[key] == "active":
                out[key] = "unmerged"
    return out


def state_doc(layers: LayeredConfig) -> dict[str, Any]:
    from qp_cli.commands.config_write import read_config_audits, read_pending, recent_audits, rollback_candidate

    base = layers.base_cfg
    cfg = layers.cfg
    merged = layers.merged_cfg is not None
    base_tree = config_tree(base)
    tree = config_tree(cfg)
    raw = layers.base_doc
    status = _managed_status(layers)
    writable_mode = cfg.web.config_management != "off"
    keys: list[dict[str, Any]] = []
    for sec in SECTIONS:
        base_rows = {index: b for index, b, _ in _entries(sec, base_tree, raw)}
        for index, eff, raw_t in _entries(sec, tree, raw):
            base_t = base_rows.get(index)
            for key in sec.keys:
                value = eff.get(key.name) if isinstance(eff, Mapping) else None
                base_value = base_t.get(key.name) if isinstance(base_t, Mapping) else None
                redacted = False
                if key.redact:
                    value, redacted = _redact_url(value)
                    base_value, _ = _redact_url(base_value)
                inactive = _inactive(sec, cfg)
                path = f"{sec.path}.{index}.{key.name}" if index is not None else f"{sec.path}.{key.name}"
                mkey = _overlay_key(sec.path, index, key.name)
                mdef = MANAGED_KEYS.get(_overlay_pattern(sec.path, key.name))
                managed = layers.managed_entries.get(mkey) if mdef is not None else None
                if mdef is not None and mdef.when is not None and inactive is None:
                    got = cfg.env if mdef.when[0] == "platform.env" else cfg.data.source
                    inactive = None if got == mdef.when[1] else f"{mdef.when[0]} != {mdef.when[1]!r}"
                writable = writable_mode and merged and mdef is not None and inactive is None
                keys.append(
                    {
                        "key": path,
                        "schema_key": f"{sec.path}.*.{key.name}" if sec.array else f"{sec.path}.{key.name}",
                        "section": sec.path,
                        "index": index,
                        "tier": _tier(sec, key, cfg),
                        "scope": key.scope or sec.scope,
                        "base_value": base_value,
                        "managed_value": managed,
                        "managed_key": mkey if mdef is not None else None,
                        "managed_kind": None
                        if mdef is None
                        else {
                            "kind": mdef.kind,
                            "min": str(mdef.lo),
                            "max": str(mdef.hi),
                            "choices": list(mdef.choices),
                            "scope": mdef.scope,
                        },
                        "managed_status": status.get(mkey) if mdef is not None else None,
                        "effective_value": value,
                        "explicit": key.name in raw_t,
                        "redacted": redacted,
                        "inactive": inactive is not None,
                        "inactive_reason": inactive,
                        "web_writable": writable,
                    }
                )
    run_dir = base.run_dir
    audits = read_config_audits(run_dir)
    candidate = rollback_candidate(audits, "data")
    candidate_exec = rollback_candidate(audits, "exec")
    pending = read_pending(run_dir)
    from qp_cli.bootrefusal import BOOT_REFUSAL_FILE
    from qp_cli.commands.config_accept import gate_state
    from qp_cli.runstate import read_json

    accept = gate_state(cfg).to_json()
    return {
        "schema_ver": SCHEMA_VER,
        "config_management": cfg.web.config_management,
        "env": cfg.env,
        "execution_group": cfg.execution_group,
        "data_source": cfg.data.source,
        "data_enabled": cfg.data.enabled,
        "merged": merged,
        "base_sha256": cfg.base_sha256,
        "raw_sha256": cfg.raw_sha256,
        "managed_sha256": base.managed_sha256,
        "exec_config_sha256": cfg.exec_config_sha256,
        "managed_exec_sha256": cfg.managed_exec_sha256,
        "data_config_sha256": cfg.data_config_sha256,
        "managed_file": {
            "present": layers.managed_raw is not None,
            "applied": merged and layers.managed_raw is not None,
            "schema_ver": layers.managed_entries.get("schema_ver"),
        },
        "managed_errors": [i.to_json() for i in layers.managed_errors],
        "managed_entries": [
            {"key": k, "value": layers.managed_entries[k], "status": s} for k, s in sorted(status.items())
        ],
        "pending": pending,
        "rollback": _candidate(candidate),
        "rollback_exec": _candidate(candidate_exec),
        "accept": accept,
        "boot_refusal": read_json(run_dir / BOOT_REFUSAL_FILE),
        "recent_audits": recent_audits(run_dir),
        "warnings": list(cfg.warnings),
        "keys": keys,
    }


def _candidate(rec: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if rec is None:
        return None
    return {k: rec.get(k) for k in ("audit_id", "action", "scope", "ts_us", "key", "changes")}


def _text(doc: Mapping[str, Any], kind: str) -> None:
    from qp_cli.output import note

    if kind == "schema":
        for sec in doc["sections"]:
            for k in sec["keys"]:
                note(f"{k['key']:<44} tier {k['tier']:<4} scope {k['scope']}")
        return
    for k in doc["keys"]:
        flag = " (inactive)" if k["inactive"] else ""
        note(f"{k['key']:<44} tier {k['tier']:<4} = {k['effective_value']!r}{flag}")


def run_config(layers: LayeredConfig, args: argparse.Namespace) -> int:
    from qp_cli.commands import config_write as cw
    from qp_cli.deploy.locks import LockTimeout
    from qp_cli.output import note

    if args.config_cmd in ("schema", "state"):
        doc = schema_doc() if args.config_cmd == "schema" else state_doc(layers)
        if args.json:
            emit(doc)
        else:
            _text(doc, args.config_cmd)
        return exitcodes.OK
    op = args.config_cmd
    try:
        if op == "accept":
            from qp_cli.commands import config_accept as ca

            if getattr(args, "request", None) == "-":
                raw = cw.read_stdin_request()
            else:
                raw = ca.terminal_request(layers, manual=args.manual)
            result = ca.accept(layers, raw, origin=args.origin)
        else:
            if getattr(args, "request", None) == "-":
                raw = cw.read_stdin_request()
            else:
                raw = cw.terminal_request(op, layers, args)
            result = cw.WRITERS[op](layers, raw)
    except cw.ConfigWriteError as exc:
        emit(exc.payload())
        return exitcodes.REFUSED
    except LockTimeout as exc:
        emit(cw.ConfigWriteError(409, "E_CONFIG_LOCKED", detail=str(exc)).payload())
        return exitcodes.REFUSED
    except OSError as exc:
        note(f"qp config {op}: {exc}")
        return exitcodes.FAILED
    if result.get("restart_hint") == "exec_accept_restart":
        note("written to qp.managed.toml; qp-exec boots it once accepted (`qp up --accept-config`) and restarted")
    if result.get("restart_hint") == "data_restart":
        note("written to qp.managed.toml; restart qp-data to make it live (console: Settings > restart qp-data)")
    emit(result)
    return exitcodes.OK


def add_parser(sub: Any) -> None:
    p = sub.add_parser("config", help="platform config catalogue, values and audited Tier 2-D writes (qp.managed.toml)")
    cs = p.add_subparsers(dest="config_cmd", required=True)
    for name, help_ in (
        ("schema", "every qp.toml key with tier, scope, constraints and where to edit it"),
        ("state", "config fingerprints and the base/managed/effective value of every key"),
    ):
        c = cs.add_parser(name, help=help_)
        c.add_argument("--json", action="store_true", help="one JSON document on stdout")
    req_help = "read the JSON request from stdin ('-'; qp-web path) instead of building it from the current disk state"
    st = cs.add_parser("stage", help="validate Tier 2-D changes and park them in run/config.pending.json")
    st.add_argument("--set", action="append", metavar="KEY=VALUE", help="one change (symbols: comma separated)")
    ap = cs.add_parser("apply", help="write the staged change to qp.managed.toml (restart qp-data separately)")
    ap.add_argument("--scope", choices=("data", "exec"), default="data")
    cs.add_parser("discard", help="drop the staged change")
    rv = cs.add_parser("revert", help="remove one override from qp.managed.toml (back to the qp.toml value)")
    rv.add_argument("key", nargs="?", help="dotted key, e.g. data.symbols (required unless --request -)")
    rb = cs.add_parser("rollback", help="restore qp.managed.toml as it was before the latest apply/revert")
    rb.add_argument("--scope", choices=("data", "exec"), default="data")
    ac = cs.add_parser("accept", help="accept the pending exec-scope changes so `qp exec run` boots them")
    ac.add_argument("--manual", action="store_true", help="also accept hand edits of qp.managed.toml exec keys")
    ac.add_argument("--origin", choices=("terminal", "web"), default="terminal", help=argparse.SUPPRESS)
    for c in (st, ap, cs.choices["discard"], rv, rb, ac):
        c.add_argument("--request", choices=("-",), help=req_help)
