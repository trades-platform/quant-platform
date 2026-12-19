"""Static platform configuration `qp.toml` (doc/01 §6.1, doc/06 §1.1).

Only `secret://<section>/<name>` references may appear for credentials; plaintext tokens/passwords in this
file are refused. Relative paths are resolved against `[platform].home` (itself relative to the config file).

`<qp_home>/qp.managed.toml` (written only by `qp config`, see `qp_cli.commands.config_write`) is merged over
it: only the Tier 2-D keys of `MANAGED_KEYS` may appear there, anything else makes `load_config` fail;
`load_config_layers` keeps the qp.toml layer usable for the repair commands.

    [platform]
    env = "sim"                  # "sim" | "live"
    execution_group = "g1"
    home = "."                   # <qp_home>
    trading_day = "20260401"     # optional (defaults to today's UTC+8 date)

    [exec]
    db = "data/exec.db"
    broker_id = "sim"; gateway_id = "gw1"; identity = "qpx-g1"; monitor_identity = "qpm-g1"
    ctl_port = 0
    # live: all three factories are required (fail closed); built-in QMT factories shown
    broker_factory = "qp_cli.factories.qmt:broker"       # (PlatformConfig, SecretResolver, boot_seq) -> BrokerPort
    reference_factory = "qp_cli.factories.qmt:reference" # (PlatformConfig, SecretResolver) -> MarketDataSource
    monitor_factory = "qp_cli.factories.qmt:monitor"     # (PlatformConfig, SecretResolver) -> (boot_seq -> port)
    [exec.broker]                # exec session `identity` (qpx-); read by qp_cli.factories.qmt:broker
    url = "tcp://127.0.0.1:9000"
    secret = "secret://exec/qmt_exec_secret"
    seq_store = "data/qpx.seq.json"   # default <exec.db dir>/qpx.seq.json; must differ from the monitor's
    [exec.monitor]               # observe-all session `monitor_identity` (qpm-); read by ...qmt:monitor
    url = "tcp://127.0.0.1:9000" # default: [exec.broker].url
    secret = "secret://exec/qmt_monitor_secret"  # always explicit, never inherited from [exec.broker]
    seq_store = "data/qpm.seq.json"   # default <exec.db dir>/qpm.seq.json
    # both tables also take channel_mode, channel_binding, [*.tls] and [*.zmq] like [data.qmt]
    [[exec.accounts]]
    account_id = "a1"; account_type = "STOCK"; entity_id = "E1"; capital_cap_e4 = 5000000000
    [exec.fees]
    schedule_id = "cn_a"
    [[exec.fees.components]]
    name = "COMMISSION"; side = "BOTH"; rate_e8 = 25000; min_e4 = 50000
    [exec.alerts]
    webhook_url = "secret://exec/webhook_url"
    [exec.reference]             # optional; REFERENCE session identity used by every reference factory
    identity = "qpd-g1"          # default f"qpd-{execution_group}"; must start with qpd- but never qpd-data-
    url = "tcp://127.0.0.1:9000" # only read by qp_cli.factories.qmt:reference
    secret = "secret://exec/qmt_reference_secret"

    [sim]
    calendar = ["20260401"]
    start = "09:30:00"           # sim clock start on trading_day (exchange time); "wall": now, trading_day = today
    [sim.market]                 # the synthetic price path of data.source = "sim" (also drives sim fills)
    seed = 0
    max_dev_bp = 500             # 1..2000: max deviation from ref_px_e4
    quote_interval_ms = 1000     # 100..60000: qp-data quote emission interval
    [[sim.instruments]]
    symbol = "600519.SH"; exchange = "SH"; inst_class = "MAIN"; tick_e4 = 100
    up_limit_e4 = 110000; down_limit_e4 = 90000; lot = 100; ref_px_e4 = 100000

    [data]
    enabled = false              # spawn qp-data as a qp-exec child
    source = "none"              # "none" | "tickflow" | "qmt" | "sim" (sim env only: [sim.market] path)
    calendar = ["20260401"]
    symbols = ["600519.SH"]
    [data.tickflow]
    base_url = "https://..."
    token = "secret://data/tickflow_token"
    final_lag_ms = 60000         # optional, >= 0: a bar of today is final this long after its window ends
    adjust_modes = ["NONE", "FRONT_RATIO"]  # optional subset of {NONE, FRONT_RATIO}; must include NONE
    [data.qmt]                   # source = "qmt": SIGNAL-only qmt-gateway session of qp-data
    url = "tcp://127.0.0.1:9000"
    identity = "qpd-data-g1"     # default f"qpd-data-{execution_group}"; must start with qpd-data-
    secret = "secret://data/qmt_signal_secret"   # must live in the [data] section of secrets.toml
    accounts = ["a1"]            # exactly one account

    [web]
    port = 8780
    argv = ["qp-web"]            # executable launched detached by `qp up` (never imported)
    account_onboarding = false   # true: qp-web gets `--account-command` (account onboarding page writes qp.toml)
    config_management = "off"   # "off" | "terminal_accept" | "web_accept"; not "off": qp-web gets `--config-command`

    [deploy]
    mode = "offline"             # "offline" | "online"
    wheelhouse = "wheelhouse"
    host_wheels = "wheelhouse/host"
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast

import msgspec

from qp_cli.secrets import is_secret_ref
from qp_contracts.ids import SYMBOL_PATTERN
from qp_contracts.rules import FeeComponent

_SECRET_KEYS = ("token", "password", "passwd", "secret", "api_key")
MANAGED_FILE_NAME = "qp.managed.toml"
MANAGED_SCHEMA_VER = 1
ZERO_SHA256 = "0" * 64
ConfigManagement = Literal["off", "terminal_accept", "web_accept"]
CONFIG_MANAGEMENT_MODES: tuple[ConfigManagement, ...] = ("off", "terminal_accept", "web_accept")
_TICKFLOW_ADJUST_MODES = frozenset({"NONE", "FRONT_RATIO"})


class ConfigError(ValueError):
    pass


def _table(doc: Mapping[str, Any], key: str) -> dict[str, Any]:
    val = doc.get(key, {})
    if not isinstance(val, dict):
        raise ConfigError(f"[{key}] must be a table")
    return val


def _str(t: Mapping[str, Any], key: str, default: str | None = None, *, where: str) -> str:
    val = t.get(key, default)
    if not isinstance(val, str) or not val:
        raise ConfigError(f"{where}.{key} must be a non-empty string")
    return val


def _int(t: Mapping[str, Any], key: str, default: int | None = None, *, where: str) -> int:
    val = t.get(key, default)
    if isinstance(val, bool) or not isinstance(val, int):
        raise ConfigError(f"{where}.{key} must be an integer")
    return val


def _strs(t: Mapping[str, Any], key: str, *, where: str) -> tuple[str, ...]:
    val = t.get(key, [])
    if not isinstance(val, list) or not all(isinstance(v, str) for v in val):
        raise ConfigError(f"{where}.{key} must be a list of strings")
    return tuple(val)


def _tickflow_final_lag_ms(tick: Mapping[str, Any]) -> int:
    val = _int(tick, "final_lag_ms", 60_000, where="data.tickflow")
    if val < 0:
        raise ConfigError("data.tickflow.final_lag_ms must be >= 0")
    return val


def _tickflow_adjust_modes(tick: Mapping[str, Any]) -> tuple[str, ...] | None:
    if "adjust_modes" not in tick:
        return None
    modes = _strs(tick, "adjust_modes", where="data.tickflow")
    if not modes:
        raise ConfigError("data.tickflow.adjust_modes must not be empty")
    unknown = sorted(set(modes) - _TICKFLOW_ADJUST_MODES)
    if unknown:
        raise ConfigError(f"data.tickflow.adjust_modes allows only NONE and FRONT_RATIO, got {unknown}")
    if "NONE" not in modes:
        raise ConfigError("data.tickflow.adjust_modes must include NONE")
    return tuple(dict.fromkeys(modes))


def _check_no_plaintext_secrets(obj: Any, where: str) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            name = str(k).lower()
            if isinstance(v, str) and any(s in name for s in _SECRET_KEYS) and not is_secret_ref(v):
                raise ConfigError(f"{where}.{k}: credentials must be secret://<section>/<name> references")
            _check_no_plaintext_secrets(v, f"{where}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _check_no_plaintext_secrets(v, f"{where}[{i}]")


def today_exchange_day(now: datetime | None = None) -> str:
    local = (now or datetime.now(UTC)) + timedelta(hours=8)
    return local.strftime("%Y%m%d")


@dataclass(frozen=True, slots=True)
class AccountCfg:
    account_id: str
    account_type: str
    entity_id: str
    capital_cap_e4: int
    enabled_biz: tuple[str, ...] = ("BUY", "SELL")


@dataclass(frozen=True, slots=True)
class FeeComponentCfg:
    name: str
    side: str
    rate_e8: int
    min_e4: int


@dataclass(frozen=True, slots=True)
class InstrumentCfg:
    symbol: str
    exchange: str
    inst_class: str
    tick_e4: int
    up_limit_e4: int
    down_limit_e4: int
    lot: int
    suspended: bool = False
    t0: bool = False
    ref_px_e4: int | None = None


@dataclass(frozen=True, slots=True)
class ExecCfg:
    db: Path
    broker_id: str
    gateway_id: str
    identity: str
    monitor_identity: str
    ctl_port: int
    accounts: tuple[AccountCfg, ...]
    fee_schedule_id: str
    fee_components: tuple[FeeComponentCfg, ...]
    enabled_algos: tuple[str, ...] = ("DirectLimit",)
    max_strategies: int = 16
    refuse_outer_job: bool = True
    webhook_url: str | None = None
    heartbeat_url: str | None = None
    broker_factory: str | None = None
    reference_factory: str | None = None
    reference_identity: str | None = None
    reference_url: str | None = None
    reference_secret: str | None = None
    monitor_factory: str | None = None
    broker: QmtSessionCfg | None = None
    monitor: QmtSessionCfg | None = None


@dataclass(frozen=True, slots=True)
class SimMarketCfg:
    """`[sim.market]`: the deterministic synthetic price path behind `data.source = "sim"`."""

    seed: int = 0
    max_dev_bp: int = 500
    quote_interval_ms: int = 1000


SIM_START_WALL = "wall"


@dataclass(frozen=True, slots=True)
class SimCfg:
    calendar: tuple[str, ...]
    start: str = "09:30:00"  # HH:MM:SS on trading_day, or "wall" (the wall clock now; trading_day must be today)
    instruments: tuple[InstrumentCfg, ...] = ()
    max_participation_bp: int = 1000
    cancel_propagation_ms: int = 1900
    market: SimMarketCfg = field(default_factory=SimMarketCfg)


@dataclass(frozen=True, slots=True)
class QmtTlsCfg:
    ca_file: str = ""
    cert_file: str = ""
    key_file: str = ""
    server_cert_sha256: tuple[str, ...] = ()
    min_version: str = "TLSv1_3"


@dataclass(frozen=True, slots=True)
class QmtZmqCfg:
    server_public_key: str | None = None
    quote_server_public_key: str | None = None
    client_public_key: str | None = None
    client_secret_key: str | None = None  # secret://data/... reference


@dataclass(frozen=True, slots=True)
class QmtSessionCfg:
    """`[exec.broker]` / `[exec.monitor]`: one qmt-gateway session of qp-exec (secrets only from section `exec`)."""

    url: str | None = None
    secret: str | None = None  # secret://exec/... reference
    seq_store: Path | None = None  # resolved; never shared between sessions
    channel_mode: Literal["multiplexed", "split"] = "multiplexed"
    channel_binding: Literal["required", "allow_none"] = "required"
    tls: QmtTlsCfg | None = None
    zmq: QmtZmqCfg | None = None


@dataclass(frozen=True, slots=True)
class QmtDataSectionCfg:
    """`[data.qmt]`: the SIGNAL-only qmt-gateway session of qp-data (identity `qpd-data-<execution_group>`)."""

    url: str
    gateway_id: str
    identity: str
    secret: str
    accounts: tuple[str, ...]
    channel_mode: Literal["multiplexed", "split"] = "multiplexed"
    channel_binding: Literal["required", "allow_none"] = "required"
    max_symbols_per_call: int = 50
    adjust_modes: tuple[str, ...] = ("NONE",)
    tls: QmtTlsCfg | None = None
    zmq: QmtZmqCfg | None = None


@dataclass(frozen=True, slots=True)
class DataCfg:
    enabled: bool = False
    source: Literal["none", "tickflow", "qmt", "sim"] = "none"
    calendar: tuple[str, ...] = ()
    symbols: tuple[str, ...] = ()
    port: int = 0
    allowed_lateness_ms: int = 3000
    tickflow_base_url: str | None = None
    tickflow_token: str | None = None
    qmt: QmtDataSectionCfg | None = None
    tickflow_final_lag_ms: int = 60_000
    tickflow_adjust_modes: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class WebCfg:
    port: int = 8780
    argv: tuple[str, ...] = ()
    account_onboarding: bool = False
    # Terminal-only switch of the web config layer; anything but "off" hands qp-web the `qp config` prefix.
    config_management: ConfigManagement = "off"


@dataclass(frozen=True, slots=True)
class DeployCfg:
    mode: Literal["online", "offline"] = "offline"
    wheelhouse: Path = Path("wheelhouse")
    host_wheels: Path = Path("wheelhouse/host")


@dataclass(frozen=True, slots=True)
class PlatformConfig:
    path: Path
    env: str
    execution_group: str
    home: Path
    trading_day: str
    exec: ExecCfg
    sim: SimCfg | None
    data: DataCfg = field(default_factory=DataCfg)
    web: WebCfg = field(default_factory=WebCfg)
    deploy: DeployCfg = field(default_factory=DeployCfg)
    # sha256 of the raw qp.toml bytes (the CAS of qp.toml writes); `base_sha256` is the same value.
    raw_sha256: str = ZERO_SHA256
    # Fingerprint of the effective [data] config; qp-data reports it on its ready/health frames so the console can tell
    # whether a data config change is live. None only for hand-built configs (nothing is reported then).
    data_config_sha256: str | None = None
    # sha256 of the raw qp.managed.toml bytes; all zeros while the file does not exist.
    managed_sha256: str = ZERO_SHA256
    # Fingerprint of the exec-scope overrides applied from qp.managed.toml; all zeros while it holds none (no exec-scope
    # key is web-manageable yet, so it is always all zeros for a config that loads).
    managed_exec_sha256: str = ZERO_SHA256
    # Fingerprint of the effective exec-scope config: everything except [data] (but data.enabled), [web] and [deploy].
    exec_config_sha256: str = ZERO_SHA256
    # Overrides of qp.managed.toml merged into this config, dotted key -> value (empty for the qp.toml-only layer).
    managed_values: Mapping[str, Any] = field(default_factory=dict)
    # Overrides of qp.managed.toml that do not apply under this config (e.g. data.qmt.* while data.source != "qmt").
    managed_inactive: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def base_sha256(self) -> str:
        return self.raw_sha256

    @property
    def is_sim(self) -> bool:
        return self.env == "sim"

    @property
    def run_dir(self) -> Path:
        return self.home / "run"

    @property
    def log_dir(self) -> Path:
        return self.home / "logs"

    @property
    def status_path(self) -> Path:
        return self.run_dir / "exec.status.json"

    @property
    def secrets_path(self) -> Path:
        return self.home / "secrets.toml"

    @property
    def managed_path(self) -> Path:
        return self.home / MANAGED_FILE_NAME


def canonical_json(obj: Any, *, default: Any = None) -> bytes:
    """Canonical JSON of a config subtree: sorted keys, compact separators, integers verbatim."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=default).encode("utf-8")


def _jsonable(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, tuple | list):
        return [_jsonable(v) for v in value]
    return value


def config_tree(cfg: PlatformConfig) -> dict[str, Any]:
    """The effective configuration as one JSON tree laid out like qp.toml (defaults applied, paths absolute).

    Secrets are only ever `secret://` references here; secrets.toml is never read.
    """
    ex = cfg.exec
    data = cfg.data
    qmt: dict[str, Any] | None = None
    if data.qmt is not None:
        q = data.qmt
        qmt = {
            "url": q.url,
            "gateway_id": q.gateway_id,
            "identity": q.identity,
            "secret": q.secret,
            "accounts": list(q.accounts),
            "channel_mode": q.channel_mode,
            "channel_binding": q.channel_binding,
            "max_symbols_per_call": q.max_symbols_per_call,
            "adjust_modes": list(q.adjust_modes),
            "tls": None if q.tls is None else {k: _jsonable(v) for k, v in dataclasses.asdict(q.tls).items()},
            "zmq": None if q.zmq is None else dataclasses.asdict(q.zmq),
        }
    sim: dict[str, Any] | None = None
    if cfg.sim is not None:
        sim = {
            "calendar": list(cfg.sim.calendar),
            "start": cfg.sim.start,
            "max_participation_bp": cfg.sim.max_participation_bp,
            "cancel_propagation_ms": cfg.sim.cancel_propagation_ms,
            "instruments": [dataclasses.asdict(i) for i in cfg.sim.instruments],
            "market": dataclasses.asdict(cfg.sim.market),
        }
    return {
        "platform": {
            "env": cfg.env,
            "execution_group": cfg.execution_group,
            "home": str(cfg.home),
            "trading_day": cfg.trading_day,
        },
        "exec": {
            "db": str(ex.db),
            "broker_id": ex.broker_id,
            "gateway_id": ex.gateway_id,
            "identity": ex.identity,
            "monitor_identity": ex.monitor_identity,
            "ctl_port": ex.ctl_port,
            "broker_factory": ex.broker_factory,
            "reference_factory": ex.reference_factory,
            "refuse_outer_job": ex.refuse_outer_job,
            "enabled_algos": list(ex.enabled_algos),
            "max_strategies": ex.max_strategies,
            "accounts": [{k: _jsonable(v) for k, v in dataclasses.asdict(a).items()} for a in ex.accounts],
            "fees": {
                "schedule_id": ex.fee_schedule_id,
                "components": [dataclasses.asdict(c) for c in ex.fee_components],
            },
            "alerts": {"webhook_url": ex.webhook_url, "heartbeat_url": ex.heartbeat_url},
            "reference": {
                "identity": _reference_identity(ex, cfg.execution_group),
                "url": ex.reference_url,
                "secret": ex.reference_secret,
            },
            "monitor_factory": ex.monitor_factory,
            "broker": _session_tree(ex.broker),
            "monitor": _session_tree(ex.monitor),
        },
        "sim": sim,
        "data": {
            "enabled": data.enabled,
            "source": data.source,
            "calendar": list(data.calendar),
            "symbols": list(data.symbols),
            "port": data.port,
            "allowed_lateness_ms": data.allowed_lateness_ms,
            "tickflow": {
                "base_url": data.tickflow_base_url,
                "token": data.tickflow_token,
                "final_lag_ms": data.tickflow_final_lag_ms,
                "adjust_modes": None if data.tickflow_adjust_modes is None else list(data.tickflow_adjust_modes),
            },
            "qmt": qmt,
            **({"sim": _data_sim_tree(cfg)} if data.source == "sim" else {}),
        },
        "web": {
            "port": cfg.web.port,
            "argv": list(cfg.web.argv),
            "account_onboarding": cfg.web.account_onboarding,
            "config_management": cfg.web.config_management,
        },
        "deploy": {
            "mode": cfg.deploy.mode,
            "wheelhouse": str(cfg.deploy.wheelhouse),
            "host_wheels": str(cfg.deploy.host_wheels),
        },
    }


def sim_market_calendar(sim: SimCfg) -> tuple[str, ...]:
    """The trading days the synthetic market walks (qp-data and qp-exec must derive the same path)."""
    return tuple(sorted(set(sim.calendar)))


def sim_source_instruments(cfg: PlatformConfig) -> tuple[InstrumentCfg, ...]:
    """The `[sim].instruments` that `data.source = "sim"` serves: those listed in `data.symbols`."""
    if cfg.sim is None:
        return ()
    wanted = set(cfg.data.symbols)
    return tuple(i for i in cfg.sim.instruments if i.symbol in wanted)


def _data_sim_tree(cfg: PlatformConfig) -> dict[str, Any]:
    # Every input the qp-data synthetic source reads, so data_config_sha256 moves with any of them.
    assert cfg.sim is not None  # noqa: S101 - data.source = "sim" is refused without [sim]
    return {
        **dataclasses.asdict(cfg.sim.market),
        "calendar": list(sim_market_calendar(cfg.sim)),
        "instruments": [dataclasses.asdict(i) for i in sim_source_instruments(cfg)],
    }


def _session_tree(sess: QmtSessionCfg | None) -> dict[str, Any] | None:
    if sess is None:
        return None
    return {
        "url": sess.url,
        "secret": sess.secret,
        "seq_store": None if sess.seq_store is None else str(sess.seq_store),
        "channel_mode": sess.channel_mode,
        "channel_binding": sess.channel_binding,
        "tls": None if sess.tls is None else {k: _jsonable(v) for k, v in dataclasses.asdict(sess.tls).items()},
        "zmq": None if sess.zmq is None else dataclasses.asdict(sess.zmq),
    }


def exec_scope_tree(tree: Mapping[str, Any]) -> dict[str, Any]:
    """qp-exec's scope: all of the config minus [data] (except `enabled`), [web] and [deploy]."""
    return {
        "platform": tree["platform"],
        "exec": tree["exec"],
        "sim": tree["sim"],
        "data": {"enabled": tree["data"]["enabled"]},
    }


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def with_fingerprints(cfg: PlatformConfig, managed_raw: bytes | None) -> PlatformConfig:
    tree = config_tree(cfg)
    return dataclasses.replace(
        cfg,
        managed_sha256=ZERO_SHA256 if managed_raw is None else _sha256(managed_raw),
        managed_exec_sha256=managed_exec_fingerprint(cfg.managed_values),
        exec_config_sha256=_sha256(canonical_json(exec_scope_tree(tree))),
        data_config_sha256=_sha256(canonical_json(tree["data"])),
    )


def is_exec_scope_key(key: str) -> bool:
    return key == "data.enabled" or key.split(".", 1)[0] in ("platform", "exec", "sim")


def managed_exec_fingerprint(entries: Mapping[str, Any]) -> str:
    """sha256 of the exec-scope entries of qp.managed.toml (active, inactive or invalid); all zeros when none.

    The accept gate compares it with the accepted value to spot hand edits of the machine-written file.
    """
    subset = {k: v for k, v in entries.items() if is_exec_scope_key(k)}
    return _sha256(canonical_json(subset, default=str)) if subset else ZERO_SHA256


# ---------------------------------------------------------------------------------------------- qp.managed.toml
#
# Machine-written override layer (`qp config stage/apply/revert/rollback`). Only whitelisted keys may appear; they are
# merged over qp.toml, which is never rewritten by `qp config`. Anything else is a ConfigError for qp-exec and
# qp-data, while the repair commands still run on the qp.toml layer alone (`load_config_layers`).

_SYMBOL_RE = re.compile(SYMBOL_PATTERN)
MANAGED_SYMBOLS_MAX = 500
INT64_MAX = 2**63 - 1
_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
_DAY_RE = re.compile(r"^[0-9]{8}$")
_HMS_RE = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]$")
ManagedKind = Literal["symbols", "int", "bool", "names", "days", "hms", "day", "enum"]
ACCOUNT_OVERRIDES = "exec.account_overrides"
INSTRUMENT_OVERRIDES = "sim.instrument_overrides"


@dataclass(frozen=True, slots=True)
class ManagedKeyDef:
    """A web-manageable key. Keyed overrides use `*` for the account_id / symbol they apply to."""

    key: str
    kind: ManagedKind
    lo: int = 0
    hi: int = 0
    # (config key, required value): the override only applies while it holds, otherwise it is kept but inactive.
    when: tuple[str, str] | None = None
    scope: str = "data"
    tier: str = "2-D"
    choices: tuple[str, ...] = ()


def _x(key: str, kind: ManagedKind, lo: int = 0, hi: int = 0, **kw: Any) -> ManagedKeyDef:
    return ManagedKeyDef(key, kind, lo, hi, scope="exec", tier="2-X", **kw)


_SIM = ("platform.env", "sim")
MANAGED_KEYS: dict[str, ManagedKeyDef] = {
    d.key: d
    for d in (
        ManagedKeyDef("data.symbols", "symbols", 0, MANAGED_SYMBOLS_MAX),
        ManagedKeyDef("data.allowed_lateness_ms", "int", 0, 10_000),
        ManagedKeyDef("data.qmt.max_symbols_per_call", "int", 1, 500, when=("data.source", "qmt")),
        ManagedKeyDef("data.tickflow.final_lag_ms", "int", 0, 3_600_000, when=("data.source", "tickflow")),
        _x("exec.enabled_algos", "names", 1, 16),
        _x(f"{ACCOUNT_OVERRIDES}.*.capital_cap_e4", "int", 1, INT64_MAX),
        _x("data.enabled", "bool"),
        _x("platform.trading_day", "day", when=_SIM),
        _x("sim.calendar", "days", 1, 3660, when=_SIM),
        _x("sim.start", "hms", when=_SIM),
        _x("sim.max_participation_bp", "int", 1, 10_000, when=_SIM),
        _x("sim.cancel_propagation_ms", "int", 0, 600_000, when=_SIM),
        _x(f"{INSTRUMENT_OVERRIDES}.*.inst_class", "enum", when=_SIM, choices=("MAIN", "STAR", "GEM", "ETF", "CB")),
        _x(f"{INSTRUMENT_OVERRIDES}.*.tick_e4", "int", 1, INT64_MAX, when=_SIM),
        _x(f"{INSTRUMENT_OVERRIDES}.*.up_limit_e4", "int", 0, INT64_MAX, when=_SIM),
        _x(f"{INSTRUMENT_OVERRIDES}.*.down_limit_e4", "int", 0, INT64_MAX, when=_SIM),
        _x(f"{INSTRUMENT_OVERRIDES}.*.lot", "int", 1, 1_000_000, when=_SIM),
        _x(f"{INSTRUMENT_OVERRIDES}.*.suspended", "bool", when=_SIM),
        _x(f"{INSTRUMENT_OVERRIDES}.*.t0", "bool", when=_SIM),
        _x(f"{INSTRUMENT_OVERRIDES}.*.ref_px_e4", "int", 1, INT64_MAX, when=_SIM),
    )
}
# Keyed overrides: overlay table -> (qp.toml array, its index key).
_KEYED: dict[str, tuple[str, str]] = {
    ACCOUNT_OVERRIDES: ("exec.accounts", "account_id"),
    INSTRUMENT_OVERRIDES: ("sim.instruments", "symbol"),
}
# Prefixes whose overrides are inactive (kept, never an error) while their condition does not hold.
_INACTIVE_PREFIXES: tuple[tuple[str, str, str], ...] = (
    ("data.qmt.", "data.source", "qmt"),
    ("sim.", "platform.env", "sim"),
)


@dataclass(frozen=True, slots=True)
class ManagedKeyRef:
    """A concrete overlay key resolved against the catalogue."""

    key: str
    definition: ManagedKeyDef
    table: str | None = None  # keyed overrides: ACCOUNT_OVERRIDES / INSTRUMENT_OVERRIDES
    index: str | None = None  # the account_id / symbol
    field: str | None = None

    @property
    def effective_key(self) -> str:
        """Path of the overridden value in the flattened effective config (arrays expanded by their index key)."""
        if self.table is None:
            return self.key
        array, _ = _KEYED[self.table]
        return f"{array}.{self.index}.{self.field}"


def managed_key_ref(key: str) -> ManagedKeyRef | None:
    """The catalogue entry of an overlay key (None: not web-manageable)."""
    d = MANAGED_KEYS.get(key)
    if d is not None and "*" not in key:
        return ManagedKeyRef(key, d)
    try:
        parts = split_key(key)
    except ConfigError:
        return None
    if len(parts) == 4:
        table = f"{parts[0]}.{parts[1]}"
        if table in _KEYED:
            d = MANAGED_KEYS.get(f"{table}.*.{parts[3]}")
            if d is not None and parts[2]:
                return ManagedKeyRef(key, d, table, parts[2], parts[3])
    return None


def keyed_key(table: str, index: str, field: str) -> str:
    """Overlay key of one keyed override, e.g. `exec.account_overrides.a1.capital_cap_e4`."""
    return f"{table}.{_toml_key(index)}.{field}"


@dataclass(frozen=True, slots=True)
class ManagedIssue:
    """One reason qp.managed.toml cannot be merged; `key` is what `qp config revert` would remove (None: whole file)."""

    key: str | None
    code: str
    message: str

    def to_json(self) -> dict[str, Any]:
        return {"key": self.key, "code": self.code, "message": self.message, "revertable": self.key is not None}


def _revert_hint(key: str) -> str:
    return f"run `qp config revert {key}` (or `qp config rollback --scope data`)"


def check_managed_value(key: str, value: Any) -> Any:
    """Validate one override value of a whitelisted key (TOML types); ConfigError on a bad value."""
    ref = managed_key_ref(key)
    if ref is None:
        raise ConfigError(f"{key} is not a web-managed key")
    d = ref.definition
    if d.kind in ("symbols", "names", "days"):
        if not isinstance(value, list) or not all(isinstance(s, str) for s in value):
            raise ConfigError(f"{key} must be a list of strings")
        pattern, what = {"symbols": (_SYMBOL_RE, "symbol (6 digits + .SH/.SZ)"), "names": (_NAME_RE, "name"),
                         "days": (_DAY_RE, "YYYYMMDD day")}[d.kind]
        bad = [s for s in value if not pattern.fullmatch(s)]
        if bad:
            raise ConfigError(f"{key}: invalid {what} {bad[0]!r}")
        if len(set(value)) != len(value):
            raise ConfigError(f"{key} must not repeat an item")
        if not d.lo <= len(value) <= d.hi:
            raise ConfigError(f"{key} needs {d.lo}..{d.hi} items")
        return list(value)
    if d.kind == "bool":
        if not isinstance(value, bool):
            raise ConfigError(f"{key} must be a boolean")
        return value
    if d.kind in ("hms", "day", "enum"):
        ok = isinstance(value, str) and (
            (d.kind == "hms" and _HMS_RE.fullmatch(value) is not None)
            or (d.kind == "day" and _DAY_RE.fullmatch(value) is not None)
            or (d.kind == "enum" and value in d.choices)
        )
        if not ok:
            want = {"hms": "HH:MM:SS", "day": "YYYYMMDD", "enum": " | ".join(d.choices)}[d.kind]
            raise ConfigError(f"{key} must be {want}")
        return value
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{key} must be an integer")
    if not d.lo <= value <= d.hi:
        raise ConfigError(f"{key} must be within {d.lo}..{d.hi}")
    return value


def _is_array_of_tables(value: Any) -> bool:
    return isinstance(value, list) and any(isinstance(v, dict) for v in value)


def flatten_managed(doc: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
    """Leaf entries of a qp.managed.toml document, dotted key -> value (arrays of tables are one leaf).

    Key segments that are not bare TOML keys are quoted (`sim.instrument_overrides."600519.SH".lot`); `split_key`
    is the inverse.
    """
    out: dict[str, Any] = {}
    for k, v in doc.items():
        key = f"{prefix}{_toml_key(k)}"
        if isinstance(v, dict):
            out.update(flatten_managed(v, f"{key}."))
        else:
            out[key] = v
    return out


_BARE_DOTTED = re.compile(r"^[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*$")


def split_key(key: str) -> list[str]:
    """Segments of a dotted TOML key (quoted segments allowed); ConfigError when it is not one."""
    if _BARE_DOTTED.fullmatch(key):
        return key.split(".")
    try:
        node: Any = tomllib.loads(f"{key} = 0")
    except tomllib.TOMLDecodeError:
        raise ConfigError(f"not a TOML key: {key!r}") from None
    parts: list[str] = []
    while isinstance(node, dict) and len(node) == 1:
        (k, node), = node.items()
        parts.append(k)
    return parts


def _condition(key: str, env: str, source: str) -> tuple[str, str] | None:
    """The unmet condition that makes an override of `key` inactive, if any."""
    ref = managed_key_ref(key)
    conds = [ref.definition.when] if ref is not None and ref.definition.when is not None else []
    conds += [(ck, want) for prefix, ck, want in _INACTIVE_PREFIXES if key.startswith(prefix)]
    for ck, want in conds:
        got = env if ck == "platform.env" else source
        if got != want:
            return ck, want
    return None


def _array_indexes(doc: Mapping[str, Any]) -> dict[str, set[str]]:
    """account_ids / symbols present in qp.toml, per keyed-override table."""
    out: dict[str, set[str]] = {}
    for table, (array, index_key) in _KEYED.items():
        node: Any = doc
        for part in array.split("."):
            node = node.get(part) if isinstance(node, Mapping) else None
        items = node if isinstance(node, list) else []
        out[table] = {str(i.get(index_key)) for i in items if isinstance(i, Mapping) and i.get(index_key) is not None}
    return out


@dataclass(frozen=True, slots=True)
class ManagedAnalysis:
    entries: dict[str, Any]
    overrides: dict[str, Any]
    inactive: tuple[str, ...]
    issues: tuple[ManagedIssue, ...]


def analyse_managed(
    doc: Mapping[str, Any], *, env: str, source: str, indexes: Mapping[str, set[str]] | None = None
) -> ManagedAnalysis:
    """Split overlay entries into applied overrides, inactive ones (unmet condition, or an account/instrument
    override whose target is not in qp.toml: an orphan) and issues."""
    entries = flatten_managed(doc)
    overrides: dict[str, Any] = {}
    inactive: list[str] = []
    issues: list[ManagedIssue] = []
    ver = entries.get("schema_ver")
    if isinstance(ver, bool) or ver != MANAGED_SCHEMA_VER:
        issues.append(
            ManagedIssue(
                "schema_ver",
                "E_MANAGED_SCHEMA_VER",
                f"{MANAGED_FILE_NAME}: schema_ver must be {MANAGED_SCHEMA_VER}, got {ver!r}; "
                f"{_revert_hint('schema_ver')}",
            )
        )
    for key, value in entries.items():
        if key == "schema_ver":
            continue
        if _is_array_of_tables(value):
            issues.append(
                ManagedIssue(
                    key,
                    "E_MANAGED_ARRAY_TABLE",
                    f"{MANAGED_FILE_NAME}: [[{key}]] is not allowed (array entries live in qp.toml only); "
                    f"{_revert_hint(key)}",
                )
            )
            continue
        if _condition(key, env, source) is not None:
            inactive.append(key)
            continue
        ref = managed_key_ref(key)
        if ref is not None and ref.table is not None and ref.index not in (indexes or {}).get(ref.table, set()):
            inactive.append(key)
            continue
        if ref is None:
            issues.append(
                ManagedIssue(
                    key,
                    "E_MANAGED_FORBIDDEN",
                    f"{MANAGED_FILE_NAME}: {key} is not a web-managed key (only edit it in qp.toml); "
                    f"{_revert_hint(key)}",
                )
            )
            continue
        try:
            overrides[key] = check_managed_value(key, value)
        except ConfigError as exc:
            issues.append(ManagedIssue(key, "E_MANAGED_VALUE", f"{MANAGED_FILE_NAME}: {exc}; {_revert_hint(key)}"))
    return ManagedAnalysis(entries, overrides, tuple(inactive), tuple(issues))


def merge_overrides(doc: Mapping[str, Any], overrides: Mapping[str, Any]) -> dict[str, Any]:
    """Deep copy of the qp.toml document with each override set (whole-value replacement, lists included).

    Keyed overrides land on the qp.toml array element with that account_id / symbol, wherever it sits in the array.
    """
    out: dict[str, Any] = _deep_copy(doc)
    for key, value in overrides.items():
        ref = managed_key_ref(key)
        if ref is not None and ref.table is not None:
            array, index_key = _KEYED[ref.table]
            node: Any = out
            for part in array.split("."):
                node = node.get(part) if isinstance(node, dict) else None
            for item in node if isinstance(node, list) else []:
                if isinstance(item, dict) and str(item.get(index_key)) == ref.index:
                    item[ref.field or ""] = value
            continue
        node = out
        *parents, leaf = split_key(key)
        for p in parents:
            child = node.get(p)
            if not isinstance(child, dict):
                child = {}
                node[p] = child
            node = child
        node[leaf] = value
    return out


def _deep_copy(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _deep_copy(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_deep_copy(v) for v in value]
    return value


_BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")


def _toml_key(key: str) -> str:
    return key if _BARE_KEY.fullmatch(key) else _toml_str(key)


def _toml_str(value: str) -> str:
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


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value:
            return "nan"
        if value in (float("inf"), float("-inf")):
            return "inf" if value > 0 else "-inf"
        return repr(value)
    if isinstance(value, str):
        return _toml_str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_toml_key(k)} = {_toml_value(v)}" for k, v in value.items()) + "}"
    if hasattr(value, "isoformat"):
        return str(value.isoformat())
    raise ConfigError(f"cannot write {type(value).__name__} to {MANAGED_FILE_NAME}")


def _render_table(path: list[str], table: Mapping[str, Any], lines: list[str], *, array: bool = False) -> None:
    scalars = [(k, v) for k, v in table.items() if not isinstance(v, dict) and not _is_array_of_tables(v)]
    if path and (array or scalars):
        header = ".".join(_toml_key(p) for p in path)
        lines.append("")
        lines.append(f"[[{header}]]" if array else f"[{header}]")
    lines.extend(f"{_toml_key(k)} = {_toml_value(v)}" for k, v in scalars)
    for k, v in table.items():
        if isinstance(v, dict):
            _render_table([*path, k], v, lines)
    for k, v in table.items():
        if _is_array_of_tables(v):
            for item in v:
                _render_table([*path, k], item if isinstance(item, dict) else {}, lines, array=True)


def render_managed(doc: Mapping[str, Any]) -> bytes:
    """qp.managed.toml bytes for `doc` (schema_ver first); refuses anything that would not read back identically."""
    body = {k: v for k, v in doc.items() if k != "schema_ver"}
    lines = [
        "# qp.managed.toml - written by `qp config` (web console / terminal). Do not edit by hand:",
        "# `qp config revert <key>` drops an override, `qp config rollback --scope data` undoes the last change.",
        f"schema_ver = {_toml_value(doc.get('schema_ver', MANAGED_SCHEMA_VER))}",
    ]
    _render_table([], body, lines)
    out = ("\n".join(lines) + "\n").encode("utf-8")
    if tomllib.loads(out.decode("utf-8")) != {"schema_ver": doc.get("schema_ver", MANAGED_SCHEMA_VER), **body}:
        raise ConfigError(f"{MANAGED_FILE_NAME}: rendered document does not read back identically")
    return out


def unflatten(entries: Mapping[str, Any]) -> dict[str, Any]:
    """Inverse of `flatten_managed` (dotted key -> nested tables)."""
    out: dict[str, Any] = {}
    for key, value in entries.items():
        node = out
        *parents, leaf = split_key(key)
        for p in parents:
            node = node.setdefault(p, {})
        node[leaf] = value
    return out


def _accounts(ex: Mapping[str, Any]) -> tuple[AccountCfg, ...]:
    raw = ex.get("accounts", [])
    if not isinstance(raw, list) or not raw:
        raise ConfigError("[[exec.accounts]] needs at least one account")
    out = []
    for i, a in enumerate(raw):
        w = f"exec.accounts[{i}]"
        if not isinstance(a, dict):
            raise ConfigError(f"{w} must be a table")
        out.append(
            AccountCfg(
                account_id=_str(a, "account_id", where=w),
                account_type=_str(a, "account_type", "STOCK", where=w),
                entity_id=_str(a, "entity_id", where=w),
                capital_cap_e4=_int(a, "capital_cap_e4", where=w),
                enabled_biz=_strs(a, "enabled_biz", where=w) or ("BUY", "SELL"),
            )
        )
    return tuple(out)


def _fees(ex: Mapping[str, Any]) -> tuple[str, tuple[FeeComponentCfg, ...]]:
    fees = _table(ex, "fees")
    comps = []
    for i, c in enumerate(fees.get("components", [])):
        w = f"exec.fees.components[{i}]"
        if not isinstance(c, dict):
            raise ConfigError(f"{w} must be a table")
        comp = FeeComponentCfg(
            _str(c, "name", where=w), _str(c, "side", "BOTH", where=w), _int(c, "rate_e8", where=w),
            _int(c, "min_e4", 0, where=w),
        )
        # The contract struct is the single source of the allowed names/sides and non-negative amounts; building it
        # directly (as the exec wiring does) would skip that validation.
        try:
            msgspec.convert(
                {"name": comp.name, "side": comp.side, "rate_e8": comp.rate_e8, "min_e4": comp.min_e4}, FeeComponent
            )
        except msgspec.ValidationError as exc:
            raise ConfigError(f"{w}: {exc}") from None
        comps.append(comp)
    return _str(fees, "schedule_id", "default", where="exec.fees"), tuple(comps)


def _instruments(sim: Mapping[str, Any]) -> tuple[InstrumentCfg, ...]:
    out = []
    for i, it in enumerate(sim.get("instruments", [])):
        w = f"sim.instruments[{i}]"
        if not isinstance(it, dict):
            raise ConfigError(f"{w} must be a table")
        out.append(
            InstrumentCfg(
                symbol=_str(it, "symbol", where=w),
                exchange=_str(it, "exchange", where=w),
                inst_class=_str(it, "inst_class", "MAIN", where=w),
                tick_e4=_int(it, "tick_e4", where=w),
                up_limit_e4=_int(it, "up_limit_e4", where=w),
                down_limit_e4=_int(it, "down_limit_e4", where=w),
                lot=_int(it, "lot", 100, where=w),
                suspended=bool(it.get("suspended", False)),
                t0=bool(it.get("t0", False)),
                ref_px_e4=_int(it, "ref_px_e4", where=w) if "ref_px_e4" in it else None,
            )
        )
        inst = out[-1]
        if inst.tick_e4 <= 0:
            raise ConfigError(f"{w}.tick_e4 must be > 0")
        if inst.lot <= 0:
            raise ConfigError(f"{w}.lot must be > 0")
        if inst.down_limit_e4 > inst.up_limit_e4:
            raise ConfigError(f"{w}.down_limit_e4 must be <= up_limit_e4")
    return tuple(out)


def _sim_start(sim: Mapping[str, Any], *, env: str, day: str) -> str:
    start = _str(sim, "start", "09:30:00", where="sim")
    if start == SIM_START_WALL:
        if env == "sim" and day != today_exchange_day():
            raise ConfigError(
                f"sim.start = 'wall' runs the sim clock on the wall clock: platform.trading_day ({day}) must be today "
                f"({today_exchange_day()})"
            )
        return start
    if _HMS_RE.fullmatch(start) is None:
        raise ConfigError("sim.start must be HH:MM:SS or 'wall'")
    return start


def _sim_market(sim: Mapping[str, Any]) -> SimMarketCfg:
    mk = _table(sim, "market")
    w = "sim.market"
    seed = _int(mk, "seed", 0, where=w)
    if not -(2**63) <= seed <= INT64_MAX:
        raise ConfigError(f"{w}.seed must be a signed 64-bit integer")
    out = SimMarketCfg(
        seed=seed,
        max_dev_bp=_int(mk, "max_dev_bp", 500, where=w),
        quote_interval_ms=_int(mk, "quote_interval_ms", 1000, where=w),
    )
    if not 1 <= out.max_dev_bp <= 2000:
        raise ConfigError(f"{w}.max_dev_bp must be in 1..2000")
    if not 100 <= out.quote_interval_ms <= 60_000:
        raise ConfigError(f"{w}.quote_interval_ms must be in 100..60000")
    return out


def _check_sim_source(sim: SimCfg, data: DataCfg, day: str) -> None:
    """`data.source = "sim"`: qp-data and the sim exchange must walk one and the same synthetic path."""
    priced = {i.symbol: i for i in sim.instruments if i.ref_px_e4 is not None}
    for sym in data.symbols:
        inst = priced.get(sym)
        if inst is None:
            raise ConfigError(
                f"data.source 'sim': data.symbols entry {sym!r} is not a [[sim.instruments]] symbol with ref_px_e4"
            )
        assert inst.ref_px_e4 is not None  # noqa: S101 - filtered above
        if inst.ref_px_e4 < 1:
            raise ConfigError(f"data.source 'sim': sim.instruments {sym!r} ref_px_e4 must be >= 1")
    if tuple(sorted(set(data.calendar))) != sim_market_calendar(sim):
        raise ConfigError("data.source 'sim': data.calendar must equal sim.calendar (one synthetic day sequence)")
    if day not in sim.calendar:
        raise ConfigError(f"data.source 'sim': platform.trading_day {day} must be in sim.calendar")


def _opt_str(t: Mapping[str, Any], key: str, *, where: str) -> str | None:
    val = t.get(key)
    if val is None:
        return None
    if not isinstance(val, str) or not val:
        raise ConfigError(f"{where}.{key} must be a non-empty string")
    return val


REFERENCE_IDENTITY_PREFIX = "qpd-"
# Reserved for qp-data SIGNAL sessions: no execution group may start with "data-" and no REFERENCE identity with
# "qpd-data-", so platform-generated REFERENCE and SIGNAL identities never meet on one gateway.
DATA_SIGNAL_IDENTITY_PREFIX = "qpd-data-"
_RESERVED_GROUP_PREFIX = "data-"
_QMT_ADJUST_MODES = ("NONE", "FRONT_RATIO")


def _reference_identity(exec_cfg: ExecCfg, execution_group: str) -> str:
    return exec_cfg.reference_identity or REFERENCE_IDENTITY_PREFIX + execution_group


def reference_identity_of(cfg: PlatformConfig) -> str:
    """The one REFERENCE session identity (`[exec.reference].identity`, default `qpd-<execution_group>`).

    Every reference factory, the built-in `qp_cli.factories.qmt:reference` included, must use this value; the load-time
    identity collision checks use the same function.
    """
    return _reference_identity(cfg.exec, cfg.execution_group)


def _choice(t: Mapping[str, Any], key: str, default: str, choices: tuple[str, ...], *, where: str) -> str:
    val = _str(t, key, default, where=where)
    if val not in choices:
        raise ConfigError(f"{where}.{key} must be one of {', '.join(repr(c) for c in choices)}")
    return val


def _section_secret(t: Mapping[str, Any], key: str, section: str, *, where: str, required: bool) -> str | None:
    val = _str(t, key, where=where) if required else _opt_str(t, key, where=where)
    if val is not None and not val.startswith(f"secret://{section}/"):
        raise ConfigError(f"{where}.{key} must be a secret://{section}/<name> reference")
    return val


def _sub_table(t: Mapping[str, Any], key: str, *, where: str) -> dict[str, Any] | None:
    if key not in t:
        return None
    val = t[key]
    if not isinstance(val, dict):
        raise ConfigError(f"[{where}.{key}] must be a table")
    return val


def _qmt_tls(t: Mapping[str, Any], *, where: str, home: Path) -> QmtTlsCfg | None:
    tls = _sub_table(t, "tls", where=where)
    if tls is None:
        return None
    w = f"{where}.tls"

    def path(key: str) -> str:
        val = _opt_str(tls, key, where=w)
        return str(home / val) if val else ""

    return QmtTlsCfg(
        ca_file=path("ca_file"),
        cert_file=path("cert_file"),
        key_file=path("key_file"),
        server_cert_sha256=_strs(tls, "server_cert_sha256", where=w),
        min_version=_choice(tls, "min_version", "TLSv1_3", ("TLSv1_3", "TLSv1_2"), where=w),
    )


def _qmt_zmq(t: Mapping[str, Any], *, where: str, section: str) -> QmtZmqCfg | None:
    zmq = _sub_table(t, "zmq", where=where)
    if zmq is None:
        return None
    w = f"{where}.zmq"
    return QmtZmqCfg(
        server_public_key=_opt_str(zmq, "server_public_key", where=w),
        quote_server_public_key=_opt_str(zmq, "quote_server_public_key", where=w),
        client_public_key=_opt_str(zmq, "client_public_key", where=w),
        client_secret_key=_section_secret(zmq, "client_secret_key", section, where=w, required=False),
    )


def _qmt_data(data: Mapping[str, Any], *, group: str, gateway_id: str, home: Path) -> QmtDataSectionCfg:
    w = "data.qmt"
    q = _sub_table(data, "qmt", where="data")
    if q is None:
        raise ConfigError("data.source 'qmt' needs a [data.qmt] table")
    identity = _str(q, "identity", DATA_SIGNAL_IDENTITY_PREFIX + group, where=w)
    if not identity.startswith(DATA_SIGNAL_IDENTITY_PREFIX) or identity == DATA_SIGNAL_IDENTITY_PREFIX:
        raise ConfigError(f"{w}.identity must be '{DATA_SIGNAL_IDENTITY_PREFIX}<name>', got {identity!r}")
    accounts = _strs(q, "accounts", where=w)
    if len(accounts) != 1 or not accounts[0]:
        raise ConfigError(f"{w}.accounts must list exactly one account")
    max_symbols = _int(q, "max_symbols_per_call", 50, where=w)
    if not 1 <= max_symbols <= 500:
        raise ConfigError(f"{w}.max_symbols_per_call must be within 1..500")
    modes = tuple(dict.fromkeys(_strs(q, "adjust_modes", where=w) or ("NONE",)))
    bad = [m for m in modes if m not in _QMT_ADJUST_MODES]
    if bad or "NONE" not in modes:
        raise ConfigError(f"{w}.adjust_modes must include 'NONE' and only use {', '.join(_QMT_ADJUST_MODES)}")
    channel_mode = _choice(q, "channel_mode", "multiplexed", ("multiplexed", "split"), where=w)
    channel_binding = _choice(q, "channel_binding", "required", ("required", "allow_none"), where=w)
    return QmtDataSectionCfg(
        url=_str(q, "url", where=w),
        gateway_id=_str(q, "gateway_id", gateway_id, where=w),
        identity=identity,
        secret=cast(str, _section_secret(q, "secret", "data", where=w, required=True)),
        accounts=accounts,
        channel_mode="split" if channel_mode == "split" else "multiplexed",
        channel_binding="allow_none" if channel_binding == "allow_none" else "required",
        max_symbols_per_call=max_symbols,
        adjust_modes=modes,
        tls=_qmt_tls(q, where=w, home=home),
        zmq=_qmt_zmq(q, where=w, section="data"),
    )


def _reference_cfg(ex: Mapping[str, Any]) -> tuple[str | None, str | None, str | None]:
    w = "exec.reference"
    ref = _sub_table(ex, "reference", where="exec") or {}
    identity = _opt_str(ref, "identity", where=w)
    if identity is not None:
        if not identity.startswith(REFERENCE_IDENTITY_PREFIX) or identity == REFERENCE_IDENTITY_PREFIX:
            raise ConfigError(f"{w}.identity must be '{REFERENCE_IDENTITY_PREFIX}<name>', got {identity!r}")
        if identity.startswith(DATA_SIGNAL_IDENTITY_PREFIX):
            raise ConfigError(
                f"{w}.identity must not start with '{DATA_SIGNAL_IDENTITY_PREFIX}' (reserved for qp-data)"
            )
    url = _opt_str(ref, "url", where=w)
    secret = _section_secret(ref, "secret", "exec", where=w, required=False)
    return identity, url, secret


QMT_BROKER_FACTORY = "qp_cli.factories.qmt:broker"
QMT_MONITOR_FACTORY = "qp_cli.factories.qmt:monitor"
QMT_REFERENCE_FACTORY = "qp_cli.factories.qmt:reference"
MONITOR_IDENTITY_PREFIX = "qpm-"


def _qmt_session(
    ex: Mapping[str, Any], key: str, *, home: Path, default_seq: Path, default_url: str | None = None
) -> QmtSessionCfg:
    """`[exec.<key>]`; seq_store resolves against platform.home (default next to exec.db)."""
    w = f"exec.{key}"
    t = _sub_table(ex, key, where="exec") or {}
    seq = _opt_str(t, "seq_store", where=w)
    channel_mode = _choice(t, "channel_mode", "multiplexed", ("multiplexed", "split"), where=w)
    channel_binding = _choice(t, "channel_binding", "required", ("required", "allow_none"), where=w)
    return QmtSessionCfg(
        url=_opt_str(t, "url", where=w) or default_url,
        secret=_section_secret(t, "secret", "exec", where=w, required=False),
        seq_store=(home / seq).resolve() if seq else default_seq.resolve(),
        channel_mode="split" if channel_mode == "split" else "multiplexed",
        channel_binding="allow_none" if channel_binding == "allow_none" else "required",
        tls=_qmt_tls(t, where=w, home=home),
        zmq=_qmt_zmq(t, where=w, section="exec"),
    )


def _check_live_exec(exec_cfg: ExecCfg) -> None:
    """Live boots fail closed: every factory, the monitor identity and independent seq stores, checked at load."""
    missing = [
        k for k in ("broker_factory", "reference_factory", "monitor_factory") if getattr(exec_cfg, k) is None
    ]
    if missing:
        raise ConfigError(f"live mode needs [exec] {', '.join(missing)} (no monitor opt-out)")
    mid = exec_cfg.monitor_identity
    if not mid.startswith(MONITOR_IDENTITY_PREFIX) or mid == MONITOR_IDENTITY_PREFIX:
        raise ConfigError(f"exec.monitor_identity must be '{MONITOR_IDENTITY_PREFIX}<name>', got {mid!r}")
    broker, monitor = exec_cfg.broker, exec_cfg.monitor
    assert broker is not None and monitor is not None  # noqa: S101 - always parsed
    stores = {
        "exec.broker.seq_store": broker.seq_store,
        "exec.monitor.seq_store": monitor.seq_store,
        "exec.db": exec_cfg.db.resolve(),
    }
    seen: dict[Path | None, str] = {}
    for name, p in stores.items():
        if p in seen:
            raise ConfigError(f"{name} must differ from {seen[p]} (each session keeps its own sequence store)")
        seen[p] = name
    if exec_cfg.broker_factory == QMT_BROKER_FACTORY:
        for k in ("url", "secret"):
            if getattr(broker, k) is None:
                raise ConfigError(f"{QMT_BROKER_FACTORY} needs [exec.broker].{k}")
    if exec_cfg.monitor_factory == QMT_MONITOR_FACTORY:
        if monitor.url is None:
            raise ConfigError(f"{QMT_MONITOR_FACTORY} needs [exec.monitor].url (or [exec.broker].url)")
        if monitor.secret is None:
            raise ConfigError(f"{QMT_MONITOR_FACTORY} needs [exec.monitor].secret (never inherited from the broker)")
    if exec_cfg.reference_factory == QMT_REFERENCE_FACTORY:
        for k in ("url", "secret"):
            if getattr(exec_cfg, f"reference_{k}") is None:
                raise ConfigError(f"{QMT_REFERENCE_FACTORY} needs [exec.reference].{k}")


def _check_identity_collisions(exec_cfg: ExecCfg, group: str, data_cfg: DataCfg) -> None:
    named = [
        ("exec.identity", exec_cfg.identity),
        ("exec.monitor_identity", exec_cfg.monitor_identity),
        ("exec.reference.identity", _reference_identity(exec_cfg, group)),
    ]
    if data_cfg.qmt is not None:
        named.append(("data.qmt.identity", data_cfg.qmt.identity))
    seen: dict[str, str] = {}
    for name, identity in named:
        if identity in seen:
            raise ConfigError(f"{name} {identity!r} collides with {seen[identity]}: gateway identities must differ")
        seen[identity] = name


def _web_bool(t: Mapping[str, Any], key: str) -> bool:
    val = t.get(key, False)
    if not isinstance(val, bool):
        raise ConfigError(f"web.{key} must be a boolean")
    return val


def _read_toml(path: Path) -> tuple[bytes, dict[str, Any]]:
    try:
        raw = path.read_bytes()
        doc = tomllib.loads(raw.decode("utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from None
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"{path.name}: invalid TOML: {exc}") from None
    return raw, doc


@dataclass(frozen=True, slots=True)
class LayeredConfig:
    """qp.toml alone (`base_cfg`) and merged with qp.managed.toml (`merged_cfg`, None when the overlay is invalid).

    Repair commands (`qp config state/revert/discard/rollback`, `qp up/down --web-only`) run on this so that a broken
    override file never locks the operator out; everything else uses `load_config`, which refuses it.
    """

    base_cfg: PlatformConfig
    base_raw: bytes
    base_doc: dict[str, Any]
    managed_raw: bytes | None
    managed_doc: dict[str, Any] | None
    managed_entries: dict[str, Any]
    managed_errors: tuple[ManagedIssue, ...]
    merged_cfg: PlatformConfig | None

    @property
    def cfg(self) -> PlatformConfig:
        return self.merged_cfg if self.merged_cfg is not None else self.base_cfg


def read_managed_raw(home: Path) -> bytes | None:
    try:
        return (home / MANAGED_FILE_NAME).read_bytes()
    except FileNotFoundError:
        return None


def overlay(
    path: Path, base_raw: bytes, base_doc: Mapping[str, Any], base_cfg: PlatformConfig, managed_raw: bytes | None
) -> tuple[dict[str, Any] | None, dict[str, Any], tuple[ManagedIssue, ...], PlatformConfig | None]:
    """(managed doc, entries, issues, merged config) of qp.toml + the given qp.managed.toml bytes (None: absent)."""
    if managed_raw is None:
        # No overlay: the merged config is qp.toml alone, so no managed fingerprint may leak from `base_cfg`.
        bare = dataclasses.replace(base_cfg, managed_values={}, managed_inactive=())
        return None, {}, (), with_fingerprints(bare, None)
    try:
        mdoc = tomllib.loads(managed_raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        issue = ManagedIssue(
            None,
            "E_MANAGED_TOML",
            f"{MANAGED_FILE_NAME}: invalid TOML: {exc}; run `qp config rollback --scope data` to restore the last "
            "applied version",
        )
        return None, {}, (issue,), None
    found = analyse_managed(mdoc, env=base_cfg.env, source=base_cfg.data.source, indexes=_array_indexes(base_doc))
    if found.issues:
        return mdoc, found.entries, found.issues, None
    try:
        merged = _build(
            path,
            base_raw,
            merge_overrides(base_doc, found.overrides),
            managed_raw=managed_raw,
            managed_values=found.overrides,
            managed_inactive=found.inactive,
        )
    except ConfigError as exc:
        keys = ", ".join(found.overrides) or "(none)"
        issue = ManagedIssue(None, "E_MANAGED_MERGE", f"qp.toml + {MANAGED_FILE_NAME} (overrides {keys}): {exc}")
        return mdoc, found.entries, (issue,), None
    merged = dataclasses.replace(merged, managed_exec_sha256=managed_exec_fingerprint(found.entries))
    return mdoc, found.entries, (), merged


def load_config_layers(path: Path) -> LayeredConfig:
    """qp.toml must load on its own (ConfigError otherwise); qp.managed.toml problems land in `managed_errors`."""
    raw, doc = _read_toml(path)
    probe = _build(path, raw, doc, managed_raw=None)
    try:
        managed_raw = read_managed_raw(probe.home)
    except OSError as exc:
        issue = ManagedIssue(None, "E_MANAGED_READ", f"cannot read {MANAGED_FILE_NAME}: {exc}")
        return LayeredConfig(probe, raw, doc, None, None, {}, (issue,), None)
    base = probe if managed_raw is None else with_fingerprints(probe, managed_raw)
    mdoc, entries, issues, merged = overlay(path, raw, doc, base, managed_raw)
    base = dataclasses.replace(base, managed_exec_sha256=managed_exec_fingerprint(entries))
    return LayeredConfig(base, raw, doc, managed_raw, mdoc, entries, issues, merged)


def describe_managed_errors(issues: tuple[ManagedIssue, ...]) -> str:
    return "; ".join(i.message for i in issues)


def load_config(path: Path) -> PlatformConfig:
    """qp.toml merged with qp.managed.toml; ConfigError when either is invalid."""
    layers = load_config_layers(path)
    if layers.merged_cfg is None:
        raise ConfigError(describe_managed_errors(layers.managed_errors))
    return layers.merged_cfg


def _build(
    path: Path,
    raw: bytes,
    doc: Mapping[str, Any],
    *,
    managed_raw: bytes | None,
    managed_values: Mapping[str, Any] | None = None,
    managed_inactive: tuple[str, ...] = (),
) -> PlatformConfig:
    _check_no_plaintext_secrets(doc, path.name)
    plat = _table(doc, "platform")
    env = _str(plat, "env", where="platform")
    if env not in ("sim", "live"):
        raise ConfigError("platform.env must be 'sim' or 'live'")
    home = (path.parent / _str(plat, "home", ".", where="platform")).resolve()
    day = plat.get("trading_day") or today_exchange_day()
    if not isinstance(day, str) or len(day) != 8 or not day.isdigit():
        raise ConfigError("platform.trading_day must be YYYYMMDD")
    group = _str(plat, "execution_group", where="platform")
    if group.startswith(_RESERVED_GROUP_PREFIX):
        raise ConfigError(
            f"platform.execution_group must not start with '{_RESERVED_GROUP_PREFIX}' "
            f"('{DATA_SIGNAL_IDENTITY_PREFIX}*' identities are reserved for qp-data)"
        )
    ex = _table(doc, "exec")
    alerts = _table(ex, "alerts")
    fee_id, fee_comps = _fees(ex)
    ref_identity, ref_url, ref_secret = _reference_cfg(ex)
    db_path = home / _str(ex, "db", "data/exec.db", where="exec")
    broker_session = _qmt_session(ex, "broker", home=home, default_seq=db_path.parent / "qpx.seq.json")
    monitor_session = _qmt_session(
        ex, "monitor", home=home, default_seq=db_path.parent / "qpm.seq.json", default_url=broker_session.url
    )
    exec_cfg = ExecCfg(
        db=db_path,
        broker_id=_str(ex, "broker_id", "sim" if env == "sim" else None, where="exec"),
        gateway_id=_str(ex, "gateway_id", where="exec"),
        identity=_str(ex, "identity", where="exec"),
        monitor_identity=_str(ex, "monitor_identity", "qpm-" + group, where="exec"),
        ctl_port=_int(ex, "ctl_port", 0, where="exec"),
        accounts=_accounts(ex),
        fee_schedule_id=fee_id,
        fee_components=fee_comps,
        enabled_algos=_strs(ex, "enabled_algos", where="exec") or ("DirectLimit",),
        max_strategies=_int(ex, "max_strategies", 16, where="exec"),
        refuse_outer_job=bool(ex.get("refuse_outer_job", env != "sim")),
        webhook_url=_opt_str(alerts, "webhook_url", where="exec.alerts"),
        heartbeat_url=_opt_str(alerts, "heartbeat_url", where="exec.alerts"),
        broker_factory=_opt_str(ex, "broker_factory", where="exec"),
        reference_factory=_opt_str(ex, "reference_factory", where="exec"),
        reference_identity=ref_identity,
        reference_url=ref_url,
        reference_secret=ref_secret,
        monitor_factory=_opt_str(ex, "monitor_factory", where="exec"),
        broker=broker_session,
        monitor=monitor_session,
    )
    if env == "live":
        _check_live_exec(exec_cfg)
    warnings: list[str] = []
    if env == "live" and "sim" in doc:
        warnings.append(
            "[sim] has no effect on live trading (platform.env = 'live'); only its calendar may still serve as the "
            "[data].calendar fallback"
        )
    sim_cfg: SimCfg | None = None
    if "sim" in doc or env == "sim":
        sim = _table(doc, "sim")
        sim_cfg = SimCfg(
            calendar=_strs(sim, "calendar", where="sim") or (day,),
            start=_sim_start(sim, env=env, day=day),
            instruments=_instruments(sim),
            max_participation_bp=_int(sim, "max_participation_bp", 1000, where="sim"),
            cancel_propagation_ms=_int(sim, "cancel_propagation_ms", 1900, where="sim"),
            market=_sim_market(sim),
        )
    data = _table(doc, "data")
    tick = _table(data, "tickflow")
    source = _choice(data, "source", "none", ("none", "tickflow", "qmt", "sim"), where="data")
    if source == "sim" and env != "sim":
        raise ConfigError("data.source 'sim' is only valid with platform.env = 'sim'")
    data_cfg = DataCfg(
        enabled=bool(data.get("enabled", False)),
        source=cast(Literal["none", "tickflow", "qmt", "sim"], source),
        calendar=_strs(data, "calendar", where="data") or (sim_cfg.calendar if sim_cfg else (day,)),
        symbols=_strs(data, "symbols", where="data"),
        port=_int(data, "port", 0, where="data"),
        allowed_lateness_ms=_int(data, "allowed_lateness_ms", 3000, where="data"),
        tickflow_base_url=_opt_str(tick, "base_url", where="data.tickflow"),
        tickflow_token=_opt_str(tick, "token", where="data.tickflow"),
        qmt=_qmt_data(data, group=group, gateway_id=exec_cfg.gateway_id, home=home) if source == "qmt" else None,
        tickflow_final_lag_ms=_tickflow_final_lag_ms(tick),
        tickflow_adjust_modes=_tickflow_adjust_modes(tick),
    )
    if source == "sim":
        assert sim_cfg is not None  # noqa: S101 - env == "sim" always builds [sim]
        _check_sim_source(sim_cfg, data_cfg, day)
    _check_identity_collisions(exec_cfg, group, data_cfg)
    web = _table(doc, "web")
    dep = _table(doc, "deploy")
    mode = _str(dep, "mode", "offline", where="deploy")
    if mode not in ("online", "offline"):
        raise ConfigError("deploy.mode must be 'online' or 'offline'")
    management = _choice(web, "config_management", "off", CONFIG_MANAGEMENT_MODES, where="web")
    cfg = PlatformConfig(
        path=path.resolve(),
        env=env,
        execution_group=group,
        home=home,
        trading_day=day,
        exec=exec_cfg,
        sim=sim_cfg,
        data=data_cfg,
        web=WebCfg(
            port=_int(web, "port", 8780, where="web"),
            argv=_strs(web, "argv", where="web"),
            account_onboarding=_web_bool(web, "account_onboarding"),
            config_management=cast(ConfigManagement, management),
        ),
        deploy=DeployCfg(
            mode="online" if mode == "online" else "offline",
            wheelhouse=home / _str(dep, "wheelhouse", "wheelhouse", where="deploy"),
            host_wheels=home / _str(dep, "host_wheels", "wheelhouse/host", where="deploy"),
        ),
        raw_sha256=_sha256(raw),
        managed_values=dict(managed_values or {}),
        managed_inactive=managed_inactive,
        warnings=tuple(warnings),
    )
    return with_fingerprints(cfg, managed_raw)
