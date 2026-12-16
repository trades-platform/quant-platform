"""Static platform configuration `qp.toml` (doc/01 §6.1, doc/06 §1.1).

Only `secret://<section>/<name>` references may appear for credentials; plaintext tokens/passwords in this
file are refused. Relative paths are resolved against `[platform].home` (itself relative to the config file).

    [platform]
    env = "sim"                  # "sim" | "live"
    execution_group = "g1"
    home = "."                   # <qp_home>
    trading_day = "20260401"     # optional (defaults to today's UTC+8 date)

    [exec]
    db = "data/exec.db"
    broker_id = "sim"; gateway_id = "gw1"; identity = "qpx-g1"; monitor_identity = "qpm-g1"
    ctl_port = 0
    broker_factory = "pkg.module:function"     # live only: (PlatformConfig, SecretResolver, boot_seq) -> BrokerPort
    reference_factory = "pkg.module:function"  # live only: (PlatformConfig, SecretResolver) -> MarketDataSource
    [[exec.accounts]]
    account_id = "a1"; account_type = "STOCK"; entity_id = "E1"; capital_cap_e4 = 5000000000
    [exec.fees]
    schedule_id = "cn_a"
    [[exec.fees.components]]
    name = "COMMISSION"; side = "BOTH"; rate_e8 = 25000; min_e4 = 50000
    [exec.alerts]
    webhook_url = "secret://exec/webhook_url"

    [sim]
    calendar = ["20260401"]
    start = "09:30:00"           # sim clock start (exchange local time) on trading_day
    [[sim.instruments]]
    symbol = "600519.SH"; exchange = "SH"; inst_class = "MAIN"; tick_e4 = 100
    up_limit_e4 = 110000; down_limit_e4 = 90000; lot = 100

    [data]
    enabled = false              # spawn qp-data as a qp-exec child
    source = "none"              # "none" | "tickflow"
    calendar = ["20260401"]
    symbols = ["600519.SH"]
    [data.tickflow]
    base_url = "https://..."
    token = "secret://data/tickflow_token"

    [web]
    port = 8780
    argv = ["qp-web"]            # executable launched detached by `qp up` (never imported)

    [deploy]
    mode = "offline"             # "offline" | "online"
    wheelhouse = "wheelhouse"
    host_wheels = "wheelhouse/host"
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from qp_cli.secrets import is_secret_ref

_SECRET_KEYS = ("token", "password", "passwd", "secret", "api_key")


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


@dataclass(frozen=True, slots=True)
class SimCfg:
    calendar: tuple[str, ...]
    start: str = "09:30:00"
    instruments: tuple[InstrumentCfg, ...] = ()
    max_participation_bp: int = 1000
    cancel_propagation_ms: int = 1900


@dataclass(frozen=True, slots=True)
class DataCfg:
    enabled: bool = False
    source: Literal["none", "tickflow"] = "none"
    calendar: tuple[str, ...] = ()
    symbols: tuple[str, ...] = ()
    port: int = 0
    allowed_lateness_ms: int = 3000
    tickflow_base_url: str | None = None
    tickflow_token: str | None = None


@dataclass(frozen=True, slots=True)
class WebCfg:
    port: int = 8780
    argv: tuple[str, ...] = ()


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
    raw_sha256: str = "0" * 64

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
        comps.append(
            FeeComponentCfg(
                _str(c, "name", where=w), _str(c, "side", "BOTH", where=w), _int(c, "rate_e8", where=w),
                _int(c, "min_e4", 0, where=w),
            )
        )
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
    return tuple(out)


def _opt_str(t: Mapping[str, Any], key: str, *, where: str) -> str | None:
    val = t.get(key)
    if val is None:
        return None
    if not isinstance(val, str) or not val:
        raise ConfigError(f"{where}.{key} must be a non-empty string")
    return val


def load_config(path: Path) -> PlatformConfig:
    import hashlib

    try:
        raw = path.read_bytes()
        doc = tomllib.loads(raw.decode("utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from None
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"{path.name}: invalid TOML: {exc}") from None
    _check_no_plaintext_secrets(doc, path.name)
    plat = _table(doc, "platform")
    env = _str(plat, "env", where="platform")
    if env not in ("sim", "live"):
        raise ConfigError("platform.env must be 'sim' or 'live'")
    home = (path.parent / _str(plat, "home", ".", where="platform")).resolve()
    day = plat.get("trading_day") or today_exchange_day()
    if not isinstance(day, str) or len(day) != 8 or not day.isdigit():
        raise ConfigError("platform.trading_day must be YYYYMMDD")
    ex = _table(doc, "exec")
    alerts = _table(ex, "alerts")
    fee_id, fee_comps = _fees(ex)
    exec_cfg = ExecCfg(
        db=home / _str(ex, "db", "data/exec.db", where="exec"),
        broker_id=_str(ex, "broker_id", "sim" if env == "sim" else None, where="exec"),
        gateway_id=_str(ex, "gateway_id", where="exec"),
        identity=_str(ex, "identity", where="exec"),
        monitor_identity=_str(ex, "monitor_identity", "qpm-" + str(plat.get("execution_group", "g")), where="exec"),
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
    )
    sim_cfg: SimCfg | None = None
    if "sim" in doc or env == "sim":
        sim = _table(doc, "sim")
        sim_cfg = SimCfg(
            calendar=_strs(sim, "calendar", where="sim") or (day,),
            start=_str(sim, "start", "09:30:00", where="sim"),
            instruments=_instruments(sim),
            max_participation_bp=_int(sim, "max_participation_bp", 1000, where="sim"),
            cancel_propagation_ms=_int(sim, "cancel_propagation_ms", 1900, where="sim"),
        )
    data = _table(doc, "data")
    tick = _table(data, "tickflow")
    source = _str(data, "source", "none", where="data")
    if source not in ("none", "tickflow"):
        raise ConfigError("data.source must be 'none' or 'tickflow'")
    data_cfg = DataCfg(
        enabled=bool(data.get("enabled", False)),
        source="tickflow" if source == "tickflow" else "none",
        calendar=_strs(data, "calendar", where="data") or (sim_cfg.calendar if sim_cfg else (day,)),
        symbols=_strs(data, "symbols", where="data"),
        port=_int(data, "port", 0, where="data"),
        allowed_lateness_ms=_int(data, "allowed_lateness_ms", 3000, where="data"),
        tickflow_base_url=_opt_str(tick, "base_url", where="data.tickflow"),
        tickflow_token=_opt_str(tick, "token", where="data.tickflow"),
    )
    web = _table(doc, "web")
    dep = _table(doc, "deploy")
    mode = _str(dep, "mode", "offline", where="deploy")
    if mode not in ("online", "offline"):
        raise ConfigError("deploy.mode must be 'online' or 'offline'")
    return PlatformConfig(
        path=path.resolve(),
        env=env,
        execution_group=_str(plat, "execution_group", where="platform"),
        home=home,
        trading_day=day,
        exec=exec_cfg,
        sim=sim_cfg,
        data=data_cfg,
        web=WebCfg(port=_int(web, "port", 8780, where="web"), argv=_strs(web, "argv", where="web")),
        deploy=DeployCfg(
            mode="online" if mode == "online" else "offline",
            wheelhouse=home / _str(dep, "wheelhouse", "wheelhouse", where="deploy"),
            host_wheels=home / _str(dep, "host_wheels", "wheelhouse/host", where="deploy"),
        ),
        raw_sha256=hashlib.sha256(raw).hexdigest(),
    )
