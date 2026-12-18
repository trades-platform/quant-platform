"""Static qp-exec runtime configuration handed in by the assembly root (`qp_cli`; doc/03 §1, doc/06 §1.2)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from qp_contracts.enums import AccountType, OrderBiz
from qp_contracts.rules import FeeSchedule
from qp_exec.journal.model import ExecDomain
from qp_exec.link.hub import LinkHubConfig


@dataclass(frozen=True, slots=True)
class AccountSpec:
    account_id: str
    account_type: AccountType
    entity_id: str
    capital_cap_e4: int
    enabled_biz: tuple[OrderBiz, ...] = (OrderBiz.BUY, OrderBiz.SELL)


@dataclass(frozen=True, slots=True)
class AlertConfig:
    """Bounded alert thread (doc/05 §3.2): event webhook + off-box dead-man heartbeat (both optional)."""

    webhook_url: str | None = None
    heartbeat_url: str | None = None
    heartbeat_interval_ms: int = 30_000
    queue_max: int = 256
    http_timeout_ms: int = 5_000
    loop_stale_ms: int = 10_000


@dataclass(frozen=True, slots=True)
class TimingConfig:
    pump_tick_ms: int = 100
    drain_poll_ms: int = 500
    drain_quiet_polls: int = 2
    verify_timeout_ms: int = 120_000
    spawn_timeout_ms: int = 30_000
    stop_grace_ms: int = 5_000
    status_sample_ms: int = 1_000
    cash_refresh_ms: int = 5_000
    recon_interval_ms: int = 5_000


@dataclass(frozen=True, slots=True)
class ExecRuntimeConfig:
    env: str
    execution_group: str
    db_path: Path
    run_dir: Path
    domain: ExecDomain
    trading_day: str
    fee_schedule: FeeSchedule
    accounts: tuple[AccountSpec, ...]
    db_id: str | None = None
    ctl_host: str = "127.0.0.1"
    ctl_port: int = 0
    # Reported as platform_config.config_sha256; qp_cli passes the exec-scope fingerprint (exec_config_sha256), so
    # data-only (Tier 2-D) config changes never look like a pending qp-exec restart.
    config_sha256: str = "0" * 64
    enabled_algos: tuple[str, ...] = ("DirectLimit",)
    max_strategies: int = 16
    refuse_outer_job: bool = True
    link: LinkHubConfig = field(default_factory=LinkHubConfig)
    alerts: AlertConfig = field(default_factory=AlertConfig)
    timing: TimingConfig = field(default_factory=TimingConfig)

    @property
    def status_path(self) -> Path:
        return self.run_dir / "exec.status.json"

    def account(self, account_id: str) -> AccountSpec | None:
        for spec in self.accounts:
            if spec.account_id == account_id:
                return spec
        return None
