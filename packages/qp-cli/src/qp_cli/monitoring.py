"""Out-of-band monitor assembly for `qp exec run`: `MonitorReconciler` + `DeadManWatchdog` on the qp-exec seams.

The reconciler runs on its own observe-all `qpm` session and may only call `ExecControlPort.freeze` (the
runtime's audited MANUAL_HOLD barrier). The watchdog combines loop / actor / qpm liveness into the qp-exec
heartbeat predicate (`recon_health`) and freezes every account when qpm goes inactive -- but only after the
first verification or the start-up grace period, so a cold start is not mistaken for a qpm outage.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from qp_contracts.model.ctl_views import RuntimeReconView
from qp_contracts.ports.monitor import MonitorEventPort
from qp_exec.app import ExecControlAdapter, ExecRuntime, Health, LedgerReadAdapter
from qp_monitor import (
    ActorHealthSample,
    AlertConfig,
    BoundedAlertWorker,
    DeadManWatchdog,
    LoopHealthSample,
    MonitorConfig,
    MonitorReconciler,
    WatchdogConfig,
)


@dataclass(frozen=True, slots=True)
class FnClock:
    fn: Callable[[], int]

    def now_us(self) -> int:
        return self.fn()


@dataclass(frozen=True, slots=True)
class MonitorOptions:
    exec_owner: str
    monitor_identity: str
    trading_day: str | None = None
    start: str = "STORED"
    startup_grace_us: int = 30_000_000
    max_verify_stale_us: int = 60_000_000


class MonitorWiring:
    """`qp_exec.app.ReconMonitor` implementation (built per runtime by `monitor_factory`)."""

    def __init__(
        self,
        rt: ExecRuntime,
        port: MonitorEventPort,
        options: MonitorOptions,
        *,
        alert_worker: BoundedAlertWorker | None = None,
    ) -> None:
        self._rt = rt
        self._opts = options
        clock = FnClock(rt.clock)
        self._clock = clock
        accounts = tuple(a.account_id for a in rt.config.accounts)
        control = ExecControlAdapter(rt)
        self._alerts = alert_worker or BoundedAlertWorker(AlertConfig())
        self.reconciler = MonitorReconciler(
            config=MonitorConfig(
                execution_group=rt.config.execution_group,
                accounts=accounts,
                expected_exec_owner=options.exec_owner,
                expected_monitor_identity=options.monitor_identity,
                trading_day=options.trading_day,
            ),
            monitor_port=port,
            ledger=LedgerReadAdapter(rt),
            control=control,
            clock=clock,
            alert_worker=self._alerts,
        )
        self.watchdog = DeadManWatchdog(
            config=WatchdogConfig(accounts=accounts, max_verify_stale_us=options.max_verify_stale_us),
            clock=clock,
            loop_sample_fn=lambda: LoopHealthSample(rt.loop_sampled_us, rt.loop_lag_ms),
            actors_sample_fn=self._actor_samples,
            recon_sample_fn=self.reconciler.health_sample,
            control=control,
            alert_worker=self._alerts,
        )
        self._started_us: int | None = None
        self.ticks = 0

    def _actor_samples(self) -> tuple[ActorHealthSample, ...]:
        return tuple(
            ActorHealthSample(acct, host.mailbox_depth, host.last_progress_us)
            for acct, host in sorted(self._rt.c.hosts.items())
        )

    async def start(self) -> None:
        self._started_us = self._clock.now_us()
        await self.reconciler.start(start="EARLIEST" if self._opts.start == "EARLIEST" else "STORED")

    async def tick(self) -> None:
        await self.reconciler.drain_all()
        await self.reconciler.reconcile_all()
        self.ticks += 1
        started = self._started_us or 0
        if self.reconciler.last_verify_us is not None or self._clock.now_us() - started > self._opts.startup_grace_us:
            await self.watchdog.tick()

    async def close(self) -> None:
        await self.reconciler.close()

    def recon_view(self) -> RuntimeReconView:
        return self.reconciler.runtime_recon_view(max_verify_stale_us=self._opts.max_verify_stale_us)

    def health(self) -> Health:
        healthy, _qpm, reasons = self.watchdog.evaluate()
        return Health(healthy, None if healthy else ",".join(reasons)[:64])
