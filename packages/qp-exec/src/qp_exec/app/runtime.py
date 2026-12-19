"""`qp exec run` assembly: lock -> journal cold start -> actors/link/ctl -> serve -> shutdown state machine.

Start order (doc/04 §1, §6.1; doc/06 §1.2):
1. take `<exec_db>.lock` first; only the lock holder may write `exec.status.json` (STARTING), so a refused second
   instance never clobbers the live instance's status file; then the process-tree Job guard (outer Job refused);
2. `Journal.open` (with that lock) verifies identity (B5) and runs the single cold-start transaction;
3. status gets `db_id` / `boot_seq`; RefCache, one `AccountActor` per account, link hub, intake, children;
4. broker session opened with a per-account fact router; `qp-ctl` starts on loopback; pumps start; the optional
   out-of-band monitor (`RuntimePorts.monitor_factory`) starts on its own session and ticks periodically.

Shutdown (doc/04 §6): `shutdown` -> DRAINING (journal) -> P0 per known order + quiet DB double check ->
serial `commit_drain` -> STOPPING -> reap children, close link + broker -> `finish_clean` -> STOPPED_CLEAN in
`exec.status.json` -> close DB and release the lock -> `wait_stopped()` returns.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sqlite3
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

from qp_contracts.ctl.actions import DataMaintParams
from qp_contracts.ctl.messages import CtlLimits
from qp_contracts.ctl.server import CtlServerIdentity
from qp_contracts.enums import ExecLifecycleState, ExecState, FreezeReason, Readiness
from qp_contracts.link.errors import LinkCode
from qp_contracts.link.lease import LeaseTable
from qp_contracts.link.messages import FeedEndpoint, Withdraw
from qp_contracts.model.common import ExecDomain as WireDomain
from qp_contracts.model.ctl_views import (
    DataSubscriberView,
    Evidence,
    FreezeAck,
    FreezeScope,
    PlatformConfigView,
    QueueDepthView,
    RuntimeInfoView,
    StrategySessionsView,
)
from qp_contracts.model.facts import BrokerFact, ReadinessFact, ReplayDoneFact, SessionFact
from qp_contracts.model.target import StrategyTarget, TargetAck
from qp_contracts.ports.broker import BrokerPort
from qp_contracts.ports.data_source import MarketDataSource
from qp_exec.actor import AccountActor, ActorConfig, ActorDeps
from qp_exec.app import observe
from qp_exec.app.alerts import AlertDispatcher, Health, Transport, http_post
from qp_exec.app.children import (
    ChildOptions,
    DataChannel,
    DataChild,
    DataChildOptions,
    LaunchSpec,
    StrategyChildren,
    StrategyLauncher,
)
from qp_exec.app.config import ExecRuntimeConfig
from qp_exec.app.data_maint import DataMaintRelay
from qp_exec.app.drain import ScanResult, broker_scan, stable
from qp_exec.app.intake import IntakeDeps, TargetIntake
from qp_exec.app.job import JobGuard, process_create_us
from qp_exec.app.ops import OpsDeps, StrategyOps
from qp_exec.app.pump import ActorHost, HostOptions, QuoteRelay, RelayingSource
from qp_exec.app.seams import DataHealthSource, DataMaintPort, MonitorFactory, ReconMonitor
from qp_exec.app.status import STARTING, ExecStatus, StatusFileWriter
from qp_exec.ctl import (
    CTL_SERVER_CAPABILITIES,
    AccountInfo,
    CommittedWrite,
    CtlServer,
    CtlServerOptions,
    CtlService,
    LiveFacts,
    StrategyLive,
    TopicBus,
)
from qp_exec.ctl.service import STRATEGY_LONG_ACTIONS
from qp_exec.journal import (
    DrainCheck,
    Journal,
    JournalIdentity,
    barriers,
    lifecycle,
    meta,
    orders,
    pauses,
    strategies,
    streams,
)
from qp_exec.journal.errors import BootPreflightError, IdentityMismatchError
from qp_exec.journal.journal import wall_clock_us
from qp_exec.journal.lock import ExecDbLock
from qp_exec.journal.model import DRAINING, RUNNING, STOPPED_CLEAN, STOPPING
from qp_exec.journal.rows import fetch_one, scalar_int
from qp_exec.link.hub import LinkHub, LinkSessionInfo, SpawnRegistration, WelcomeState
from qp_exec.ref import RefCache

ReconHealth = Callable[[], Health]


# Retry delays of a failed monitor start: 1/2/5/10 s, then every 30 s until it starts or qp-exec shuts down.
MONITOR_START_BACKOFF_S: tuple[float, ...] = (1.0, 2.0, 5.0, 10.0, 30.0)


@runtime_checkable
class _SegmentSeedable(Protocol):
    def seed_segments(self, segments: Mapping[str, int]) -> None: ...


@dataclass(frozen=True, slots=True)
class RuntimePorts:
    """Concrete adapters injected by the assembly root (`qp_cli`); qp_exec never imports a broker package.

    `broker_factory(boot_seq)` is preferred: the adapter must stamp `session_gen` with the persisted `boot_seq`,
    which is only known after the cold-start transaction.
    """

    reference: MarketDataSource
    broker: BrokerPort | None = None
    broker_factory: Callable[[int], BrokerPort] | None = None
    launcher: StrategyLauncher | None = None
    data_launch: LaunchSpec | None = None
    data_channel: DataChannel | None = None
    alert_transport: Transport = http_post
    recon_health: ReconHealth | None = None
    broker_start: Literal["STORED", "EARLIEST"] = "STORED"
    monitor_factory: MonitorFactory | None = None
    data_health: DataHealthSource | None = None
    data_maint: DataMaintPort | None = None


class FactRouter:
    """`BrokerEventSink` fan-in: account-scoped facts go to that account's actor, session facts to all.

    A `SessionFact` from a foreign `ExecDomain` (gateway_id / identity drift) is never delivered: the router
    calls `on_identity_mismatch` so the runtime freezes every account (doc/04 §1.4, fail-closed).
    After an account-scoped order / trade / cancel fact was handled, `on_applied(account_id)` lets the runtime
    invalidate the ledger views (`ledger_changed`).
    """

    def __init__(
        self,
        actors: dict[str, AccountActor],
        domain: WireDomain | None = None,
        on_identity_mismatch: Callable[[str], None] | None = None,
        on_applied: Callable[[str], None] | None = None,
    ) -> None:
        self._actors = actors
        self._domain = domain
        self._on_mismatch = on_identity_mismatch
        self._on_applied = on_applied
        self.unrouted = 0
        self.rejected = 0

    async def on_fact(self, fact: BrokerFact) -> None:
        if isinstance(fact, SessionFact) and self._domain is not None and fact.domain != self._domain:
            self.rejected += 1
            if self._on_mismatch is not None:
                self._on_mismatch(f"session domain {fact.domain.gateway_id}/{fact.domain.identity}")
            return
        if isinstance(fact, SessionFact):
            for acct in sorted(self._actors):
                await self._actors[acct].on_fact(fact)
            return
        acct = fact.account_id if isinstance(fact, ReadinessFact | ReplayDoneFact) else fact.coord.account_id
        actor = self._actors.get(acct)
        if actor is None:
            self.unrouted += 1
            return
        await actor.on_fact(fact)
        if self._on_applied is not None and not isinstance(fact, ReadinessFact | ReplayDoneFact):
            self._on_applied(acct)


class ExecRuntime:
    """One qp-exec instance; implements `link.TargetHandler` and `ctl.RuntimeHooks` for its servers."""

    def __init__(
        self,
        config: ExecRuntimeConfig,
        ports: RuntimePorts,
        *,
        clock: Callable[[], int] = wall_clock_us,
        exec_boot_id: str | None = None,
    ) -> None:
        self.config = config
        self.ports = ports
        self.clock = clock
        self.exec_boot_id = exec_boot_id or os.urandom(16).hex()
        base = ExecStatus(config.env, config.execution_group, os.getpid(), process_create_us())
        self.status = StatusFileWriter(config.status_path, base, clock=clock)
        self.started_us = clock()
        self._journal: Journal | None = None
        self._broker: BrokerPort | None = None
        self._job: JobGuard | None = None
        self._components: _Components | None = None
        self._stopped = asyncio.Event()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._drain_task: asyncio.Task[None] | None = None
        self._drain_attempt = 0
        self._gate_vers: dict[str, int] = {}
        self.loop_lag_ms = 0
        self.loop_lag_max_ms = 0
        self.loop_sampled_us: int | None = None
        self.journal_faults = 0
        self.post_commit_errors = 0
        self.monitor: ReconMonitor | None = None
        # Retry delays of a failed monitor start (seconds; the last one repeats).
        self.monitor_start_backoff_s: tuple[float, ...] = MONITOR_START_BACKOFF_S
        self.monitor_errors = 0

    # ------------------------------------------------------------------ accessors

    @property
    def journal(self) -> Journal:
        if self._journal is None:
            raise RuntimeError("qp-exec runtime not started")
        return self._journal

    @property
    def broker(self) -> BrokerPort:
        if self._broker is None:
            raise RuntimeError("broker port not assembled")
        return self._broker

    @property
    def c(self) -> _Components:
        if self._components is None:
            raise RuntimeError("qp-exec runtime not started")
        return self._components

    @property
    def started(self) -> bool:
        return self._components is not None

    def lifecycle_state(self) -> str:
        return lifecycle.lifecycle_state(self.journal.conn)

    def shutdown_attempt(self) -> int:
        return meta.require_int(self.journal.conn, "shutdown_attempt")

    # ------------------------------------------------------------------ start / stop

    async def start(self) -> None:
        cfg = self.config
        try:
            # The lock comes first, and STARTING is only written by an instance that holds exec.db.lock and has
            # passed the read-only boot preflight: a refused start leaves exec.status.json and exec_meta untouched.
            lock: ExecDbLock | None = ExecDbLock.acquire(cfg.db_path)
        except BaseException:
            await self.close()
            raise
        try:
            self._job = JobGuard.establish(refuse_outer=cfg.refuse_outer_job)
            owned, lock = lock, None
            self._journal = Journal.open(
                cfg.db_path,
                JournalIdentity(cfg.domain, cfg.db_id),
                clock=self.clock,
                on_fault=self._on_fault,
                on_gate_frozen=self._on_gate_frozen,
                on_post_commit_error=self._on_post_commit_error,
                lock=owned,
                boot_preflight=self._boot_preflight,
            )
            self.status.publish(lifecycle_state=STARTING)
            await self._assemble()
            # `start()` returning means discoverable: the status file on disk already advertises ctl_addr.
            await asyncio.to_thread(self.status.flush)
        except BaseException:
            if lock is not None:
                lock.release()
            await self.close()
            raise

    def _boot_preflight(self, conn: sqlite3.Connection) -> None:
        """Refuse to boot when the activated strategies' routes no longer fit the configured capital caps."""
        caps = {spec.account_id: spec.capital_cap_e4 for spec in self.config.accounts}
        conflicts = strategies.boot_allocation_conflicts(conn, caps)
        if conflicts:
            raise BootPreflightError(
                "E_CAPITAL_CAP_BELOW_ALLOCATION",
                "; ".join(c.reason for c in conflicts),
                details=tuple(c.as_detail() for c in conflicts),
            )

    async def _assemble(self) -> None:
        cfg, ports, j = self.config, self.ports, self.journal
        if ports.broker_factory is not None:
            self._broker = ports.broker_factory(j.boot_seq)
        elif ports.broker is not None:
            self._broker = ports.broker
        else:
            raise ValueError("RuntimePorts needs broker or broker_factory")
        broker = self._broker
        self._verify_broker_identity(broker)
        self.status.publish(lifecycle_state=self.lifecycle_state(), db_id=j.db_id, boot_seq=j.boot_seq)
        with j.transaction() as uow:
            for spec in cfg.accounts:
                orders.register_actor(uow, spec.account_id)
                # Unknown session metadata: observe_all=False / epoch=None is the fail-closed default (doc/04 §3).
                streams.init_domain(uow, spec.account_id, observe_all=False, epoch=None)
        relay = QuoteRelay()
        ref = RefCache(RelayingSource(ports.reference, relay))
        bus = TopicBus(j.boot_seq, self.clock)
        alerts = AlertDispatcher(
            cfg.alerts,
            clock=self.clock,
            health=self.health,
            source=f"qp-exec:{cfg.env}:{cfg.execution_group}",
            transport=ports.alert_transport,
        )
        hub = LinkHub(
            self,
            LeaseTable(self.exec_boot_id),
            clock=self.clock,
            feed=FeedEndpoint(addr="none", instance="none"),
            config=cfg.link,
        )
        actors: dict[str, AccountActor] = {}
        hosts: dict[str, ActorHost] = {}
        for spec in cfg.accounts:
            actor = AccountActor(
                ActorConfig(spec.account_id, spec.account_type, spec.entity_id, cfg.trading_day, cfg.fee_schedule),
                ActorDeps(j, broker, ref, self.clock, hub.lease_lookup),
            )
            actors[spec.account_id] = actor
            hosts[spec.account_id] = ActorHost(
                spec,
                actor,
                j,
                clock=self.clock,
                options=HostOptions(cancels_per_min=broker.caps(spec.account_id).cancels_per_min),
            )
        intake = TargetIntake(
            IntakeDeps(j, hosts, ref, broker.caps, self.clock, hub.lease_lookup, cfg.enabled_algos, cfg.trading_day)
        )
        ops = StrategyOps(OpsDeps(cfg, j, hub, hosts, bus, alerts, self.clock))
        children = StrategyChildren(
            hub,
            ports.launcher,
            clock=self.clock,
            on_exit=ops.on_child_exit,
            options=ChildOptions(j.boot_seq, cfg.timing.stop_grace_ms),
        )
        ops.bind(children)
        data = None
        if ports.data_launch is not None:
            data = DataChild(
                ports.data_launch,
                clock=self.clock,
                on_ready=self._on_feed_ready,
                options=DataChildOptions(j.boot_seq, ports.data_channel, on_exit=self._on_data_exit),
            )
        maint = None
        if data is not None and ports.data_maint is not None:
            maint = DataMaintRelay(j, bus, alerts, ports.data_maint)
        service = CtlService(j, self, bus, clock=self.clock)
        ctl = CtlServer(
            service, self.ctl_identity, clock=self.clock, options=CtlServerOptions(cfg.ctl_host, cfg.ctl_port)
        )
        self._components = _Components(
            ref, relay, bus, alerts, hub, hosts, intake, ops, children, data, ctl, service, maint
        )
        router = FactRouter(actors, self._wire_domain(), self._on_identity_mismatch, self._on_fact_applied)
        if isinstance(broker, _SegmentSeedable):
            persisted_segments = {
                spec.account_id: wm.segment
                for spec in cfg.accounts
                if (wm := streams.get_watermark(j.conn, j.domain, spec.account_id)) is not None
            }
            broker.seed_segments(persisted_segments)
        await broker.open(router, [s.account_id for s in cfg.accounts], ports.broker_start)
        with contextlib.suppress(Exception):
            await ref.load_calendar()
        await self._serve(relay)

    async def _serve(self, relay: QuoteRelay) -> None:
        comp, j = self.c, self.journal
        host, port = await comp.ctl.start()
        self.status.publish(ctl_addr=f"{host}:{port}")
        comp.alerts.start()
        self._spawn(self._pump_loop())
        self._spawn(relay.run(list(comp.hosts.values())))
        self._spawn(self._lag_loop())
        self._spawn(self._cash_loop())
        if comp.data is not None:
            comp.data.start()
        if self.ports.monitor_factory is not None:
            await self._start_monitor(self.ports.monitor_factory)
        report = j.cold_start_report
        if report.branch != "CLEAN":
            comp.alerts.alert(
                "CRITICAL", "cold_start", f"unclean previous exit: {report.branch}", boot_seq=report.boot_seq
            )

    def _verify_broker_identity(self, broker: BrokerPort) -> None:
        """B5: the adapter's ExecDomain must equal exec_meta (gateway_id) and the configured identity."""
        dom = broker.domain
        self.journal.verify_gateway(dom.gateway_id)
        expected = self.config.domain
        if (dom.broker_id, dom.identity) != (expected.broker_id, expected.exec_identity):
            got = f"{dom.broker_id}/{dom.identity}"
            raise IdentityMismatchError(
                f"broker domain {got} != configured {expected.broker_id}/{expected.exec_identity}"
            )

    def _wire_domain(self) -> WireDomain:
        d = self.journal.domain
        return WireDomain(broker_id=d.broker_id, gateway_id=d.gateway_id, identity=d.exec_identity)

    def _on_fact_applied(self, account_id: str) -> None:
        comp = self._components
        if comp is not None:
            comp.bus.publish("ledger_changed", (f"ACCOUNT:{account_id}",))

    def _on_identity_mismatch(self, detail: str) -> None:
        self.freeze_all(f"identity:{detail}"[:64])

    def freeze_all(self, reason: str) -> None:
        comp = self._components
        if comp is None:
            return
        for acct, host in comp.hosts.items():
            already = host.frozen
            host.freeze(reason)
            if not already:
                comp.bus.publish("gate_changed", (f"ACCOUNT:{acct}",))
        comp.alerts.alert("CRITICAL", "accounts_frozen", reason)

    async def _start_monitor(self, factory: MonitorFactory) -> None:
        """The monitor runs on its own observe-all session. A failure to start is alerted (CRITICAL) and retried with
        backoff until it starts or shutdown cancels the retry; meanwhile health is not OK and recon reports STALE."""
        if not await self._try_start_monitor(factory):
            self._spawn(self._retry_monitor_start(factory))

    async def _try_start_monitor(self, factory: MonitorFactory) -> bool:
        monitor: ReconMonitor | None = None
        try:
            monitor = factory(self)
            await monitor.start()
        except Exception as exc:
            self.monitor_errors += 1
            self.c.alerts.alert("CRITICAL", "monitor_start", f"monitor not started: {type(exc).__name__}")
            if monitor is not None:
                with contextlib.suppress(Exception):
                    await monitor.close()
            return False
        self.monitor = monitor
        self._spawn(self._monitor_loop(monitor))
        return True

    async def _retry_monitor_start(self, factory: MonitorFactory) -> None:
        attempt = 0
        while self.monitor is None:
            delay = self.monitor_start_backoff_s[min(attempt, len(self.monitor_start_backoff_s) - 1)]
            await asyncio.sleep(delay)
            attempt += 1
            if await self._try_start_monitor(factory):
                return

    async def _monitor_loop(self, monitor: ReconMonitor) -> None:
        interval = self.config.timing.recon_interval_ms / 1000
        while True:
            try:
                await monitor.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                self.monitor_errors += 1
            await asyncio.sleep(interval)

    async def _close_monitor(self) -> None:
        monitor, self.monitor = self.monitor, None
        if monitor is not None:
            with contextlib.suppress(Exception):
                await monitor.close()

    def _spawn(self, coro: Coroutine[Any, Any, Any]) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def wait_stopped(self) -> None:
        await self._stopped.wait()

    async def _cancel_tasks(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with contextlib.suppress(BaseException):
                await task

    async def close(self) -> None:
        """Abnormal teardown (no clean flag): the next boot takes the UNCLEAN cold-start branch."""
        if self._drain_task is not None:
            self._drain_task.cancel()
        await self._cancel_tasks()
        await self._close_monitor()
        comp = self._components
        if comp is not None:
            await comp.ops.drain_tasks()
            with contextlib.suppress(Exception):
                await comp.children.terminate_all()
            if comp.maint is not None:
                comp.maint.close()
            if comp.data is not None:
                with contextlib.suppress(Exception):
                    await comp.data.stop()
            comp.hub.close_all()
            await comp.ctl.close()
            with contextlib.suppress(Exception):
                await self.broker.close()
            comp.alerts.stop()
            comp.ref.close()
        if self._journal is not None:
            self._journal.close()
            self._journal = None
        self.status.flush()
        self.status.close()
        self._stopped.set()

    # ------------------------------------------------------------------ background loops

    async def _pump_loop(self) -> None:
        tick = self.config.timing.pump_tick_ms / 1000
        while True:
            work = 0
            for host in self.c.hosts.values():
                try:
                    work += await host.pump_once(self.broker)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    host.pump_errors += 1
            await asyncio.sleep(0 if work else tick)

    async def _cash_loop(self) -> None:
        interval = self.config.timing.cash_refresh_ms / 1000
        while True:
            for host in self.c.hosts.values():
                try:
                    await host.refresh_cash(self.broker)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    host.pump_errors += 1
            await asyncio.sleep(interval)

    async def _lag_loop(self) -> None:
        loop = asyncio.get_running_loop()
        interval = self.config.timing.status_sample_ms / 1000
        while True:
            t0 = loop.time()
            await asyncio.sleep(interval)
            lag = max(0, int((loop.time() - t0 - interval) * 1000))
            self.loop_lag_ms = lag
            self.loop_lag_max_ms = max(self.loop_lag_max_ms, lag)
            self.loop_sampled_us = self.clock()

    def health(self) -> Health:
        """Dead-man heartbeat predicate (called from the alert thread; reads plain attributes only)."""
        comp = self._components
        if comp is None:
            return Health(False, "not started")
        now = self.clock()
        stale_us = self.config.alerts.loop_stale_ms * 1000
        if self.loop_sampled_us is None or now - self.loop_sampled_us > stale_us:
            return Health(False, "event loop stalled")
        for host in comp.hosts.values():
            if host.mailbox_depth and now - host.last_progress_us > stale_us:
                return Health(False, f"actor {host.account_id} stalled")
        if self.journal_faults:
            return Health(False, "journal write fault")
        if self.monitor is None and self.ports.monitor_factory is not None:
            # A configured monitor that is not running is never reported healthy (no false green).
            return Health(False, "monitor not started")
        recon = self.monitor.health if self.monitor is not None else self.ports.recon_health
        return Health(True) if recon is None else recon()

    # ------------------------------------------------------------------ journal listeners

    def _on_fault(self, exc: BaseException) -> None:
        """Any sqlite3.Error / OSError on a write: freeze every account gate immediately (doc/04 §1.3)."""
        self.journal_faults += 1
        comp = self._components
        if comp is not None:
            self.freeze_all(f"journal_fault:{type(exc).__name__}"[:64])
            comp.bus.publish("module_changed", ("journal",))

    def _on_post_commit_error(self, exc: BaseException) -> None:
        """A committed write's `after_commit` callback failed: report and degrade, never fault the gates."""
        self.post_commit_errors += 1
        comp = self._components
        if comp is not None:
            comp.service.on_post_commit_error(exc)
            comp.alerts.alert("WARN", "post_commit", f"after_commit failed: {type(exc).__name__}")

    def _on_gate_frozen(self, account_id: str, reason: str) -> None:
        self._gate_vers[account_id] = self._gate_vers.get(account_id, 0) + 1
        comp = self._components
        if comp is None:
            return
        comp.bus.publish("gate_changed", (f"ACCOUNT:{account_id}",))
        if reason in ("manual", "monitor_freeze"):
            comp.bus.publish("barrier_updated", (f"ACCOUNT:{account_id}",))
        if reason == "unknown_order":
            comp.bus.publish("unknown_detected", (f"ACCOUNT:{account_id}",))
            comp.alerts.alert("CRITICAL", "unknown_order", f"account {account_id} frozen", account_id=account_id)

    def _on_feed_ready(self, feed: FeedEndpoint) -> None:
        self.c.hub.broadcast_feed_changed(feed)
        self.c.bus.publish("module_changed", ("data",))

    def _on_data_exit(self, run_id: str, feed_instance: str | None) -> None:
        """The qp-data process exited: its last health frame no longer describes any running instance."""
        if self.ports.data_health is not None:
            self.ports.data_health.clear()
        if self.c.maint is not None:
            self.c.maint.on_data_exit()
        self.c.bus.publish("module_changed", ("data",))

    # ------------------------------------------------------------------ link.TargetHandler

    def exec_state(self) -> ExecState:
        if self.lifecycle_state() != RUNNING or any(
            p.scope.scope_type == "GLOBAL" for p in pauses.list_active(self.journal.conn)
        ):
            return ExecState.PAUSED
        if any(h.actor.state != "READY" for h in self.c.hosts.values()):
            return ExecState.RECOVERING
        return ExecState.READY

    def welcome_state(self, reg: SpawnRegistration) -> WelcomeState:
        row = fetch_one(
            self.journal.conn,
            "SELECT generation, last_target_id, book_ver FROM book_versions WHERE strategy_id = ? AND book_id = ?",
            (reg.strategy_id, reg.book),
        )
        gen, last, ver = (reg.generation, 0, 0) if row is None else (int(row[0]), int(row[1]), int(row[2]))
        return WelcomeState(active_generation=gen, last_target_id=last, book_ver=ver, exec_state=self.exec_state())

    async def on_target(self, info: LinkSessionInfo, target: StrategyTarget) -> TargetAck:
        res = await self.c.intake.submit(info, target)
        if res.status is not None:
            self.c.hub.send_target_status(info.strategy_id, res.status)
        self.c.bus.publish("strategy_changed", (f"BOOK:{info.strategy_id}:{info.book}",))
        return res.ack

    async def on_withdraw(self, info: LinkSessionInfo, withdraw: Withdraw) -> None:
        with self.journal.transaction() as uow:
            uow.conn.execute(
                "UPDATE strategy_targets SET state = 'WITHDRAWN', abort_or_reject_code = ?, state_ver = state_ver + 1,"
                " updated_us = ? WHERE strategy_id = ? AND book_id = ? AND state IN ('ACCEPTED','WORKING')",
                (withdraw.reason[:64], uow.now_us, info.strategy_id, withdraw.book),
            )
            uow.conn.execute(
                "UPDATE book_versions SET active_target_id = NULL, updated_us = ?"
                " WHERE strategy_id = ? AND book_id = ?",
                (uow.now_us, info.strategy_id, withdraw.book),
            )
        for host in self.c.hosts.values():
            host.enqueue_cleanup(1, info.strategy_id, withdraw.book)
        self.c.bus.publish("strategy_changed", (f"BOOK:{info.strategy_id}:{withdraw.book}",))

    async def on_disconnect(self, info: LinkSessionInfo, code: LinkCode, detail: str) -> None:
        await self.c.ops.on_disconnect(info)

    def on_established(self, info: LinkSessionInfo) -> None:
        self.c.ops.on_established(info)

    # ------------------------------------------------------------------ ctl.RuntimeHooks

    def ctl_identity(self) -> CtlServerIdentity:
        return CtlServerIdentity(
            env=self.config.env,
            execution_group=self.config.execution_group,
            db_id=self.journal.db_id,
            boot_seq=self.journal.boot_seq,
            exec_boot_id=self.exec_boot_id,
            lifecycle_state=ExecLifecycleState(self.lifecycle_state()),
            limits=CtlLimits(),
            capabilities=CTL_SERVER_CAPABILITIES,
        )

    def accounts(self) -> Sequence[AccountInfo]:
        out: list[AccountInfo] = []
        for spec in self.config.accounts:
            actor = self.c.hosts[spec.account_id].actor
            ready = self.c.hosts[spec.account_id].gate_open
            out.append(AccountInfo(spec.account_id, spec.account_type, actor.readiness, ready))
        return out

    def queues(self) -> tuple[QueueDepthView, ...]:
        return ()

    def fee_overflow_accounts(self) -> tuple[str, ...]:
        return tuple(a for a, h in sorted(self.c.hosts.items()) if h.actor.fee_overflow_account_frozen)

    def runtime_info(self) -> RuntimeInfoView:
        return observe.runtime_info(self)

    def strategy_sessions(self) -> StrategySessionsView:
        return observe.strategy_sessions(self)

    def platform_config(self) -> PlatformConfigView:
        return observe.platform_config(self.config)

    def live_view(self, account_id: str) -> barriers.LiveView:
        host = self.c.hosts.get(account_id)
        sess = self.broker.current_session(require_live=False)
        readiness = host.actor.readiness if host is not None else Readiness.OFFLINE
        return barriers.LiveView(
            session_gen="" if sess is None else sess.session_gen,
            conn_instance="" if sess is None else sess.conn_instance,
            readiness=readiness.value,
            gate_state_ver=self._gate_vers.get(account_id, 0),
            actor_pending_inputs=0 if host is None else host.mailbox_depth,
        )

    def live_facts(self) -> LiveFacts:
        comp = self.c
        session = self.broker.current_session(require_live=True)
        strategies: dict[str, StrategyLive] = {}
        for snap in comp.children.snapshots():
            strategies[snap.strategy_id] = StrategyLive(snap.state, comp.hub.lease_lookup(snap.strategy_id) is not None)
        for link in comp.hub.snapshots():
            if link.strategy_id not in strategies:
                strategies[link.strategy_id] = StrategyLive(
                    "ABSENT", comp.hub.lease_lookup(link.strategy_id) is not None
                )
        return LiveFacts(
            exec_state=self.exec_state(),
            session_live=session is not None and not session.authenticated_only,
            fee_overflow_accounts=frozenset(self.fee_overflow_accounts()),
            readiness={a: h.actor.readiness for a, h in comp.hosts.items()},
            strategies=strategies,
        )

    def data_subscribers(self) -> tuple[DataSubscriberView, ...]:
        src = self.ports.data_health
        return () if src is None else src.subscribers()

    def monitor_freeze(self, scope: FreezeScope, reason: FreezeReason, evidence: Evidence) -> FreezeAck:
        """`ExecControlPort.freeze` target: one audited, idempotent MANUAL_HOLD barrier (gate closes on commit)."""
        ack = self.c.service.freeze_internal(scope, reason, evidence)
        self.c.alerts.alert(
            "CRITICAL", "monitor_freeze", f"{scope.account_id} frozen: {reason.value}", account_id=scope.account_id
        )
        return ack

    def strategy_run_id(self, strategy_id: str) -> str | None:
        key = self.c.children.current(strategy_id)
        return None if key is None else key.run_id

    def data_run_id(self) -> str | None:
        data = self.c.data
        return None if data is None else data.status.run_id

    def data_feed_instance(self) -> str | None:
        data = self.c.data
        if data is None or data.status.state != "LIVE" or data.status.feed is None:
            return None
        return data.status.feed.instance

    def data_maint_ops(self) -> tuple[str, ...]:
        instance = self.data_feed_instance()
        health = self.ports.data_health
        frame = None if health is None or self.c.maint is None else health.runtime_data()
        if instance is None or frame is None or frame.feed_instance != instance:
            return ()
        return tuple(frame.maint_ops)

    def after_write(self, committed: CommittedWrite) -> None:
        action = committed.action
        result = committed.result.result
        if action in ("shutdown", "shutdown_abort"):
            self.status.publish(lifecycle_state=self.lifecycle_state())
        if action == "shutdown":
            self._after_shutdown(result.get("shutdown_attempt"))
        elif action == "shutdown_abort" and self._drain_task is not None:
            self._drain_task.cancel()
            self._drain_task = None
        elif action in STRATEGY_LONG_ACTIONS:
            op_id = result.get("operation_id")
            if isinstance(op_id, str):
                self.c.ops.launch(action, committed.params, op_id)
        elif action == "withdraw":
            sid, book = getattr(committed.params, "strategy_id", None), getattr(committed.params, "book", None)
            for host in self.c.hosts.values():
                host.enqueue_cleanup(1, sid, book)
        elif action == "pause" and result.get("cancel_open") is True:
            self._pause_cleanup(committed)
        elif action == "data_restart" and self.c.data is not None:
            self.c.data.request_restart()
        elif action == "data_maint" and self.c.maint is not None:
            op_id = result.get("operation_id")
            if isinstance(op_id, str) and isinstance(committed.params, DataMaintParams):
                self.c.maint.start(op_id, committed.params)

    def _after_shutdown(self, attempt: object) -> None:
        if isinstance(attempt, int):
            self._start_drain(attempt)
        if self.c.maint is not None:
            self.c.maint.on_shutdown()

    def _pause_cleanup(self, committed: CommittedWrite) -> None:
        scope = committed.scope
        for acct, host in self.c.hosts.items():
            if scope.kind == "ACCOUNT" and scope.account_id != acct:
                continue
            host.enqueue_cleanup(1, scope.strategy_id, scope.book)

    # ------------------------------------------------------------------ shutdown state machine

    def _start_drain(self, attempt: int) -> None:
        if self._drain_task is not None and not self._drain_task.done() and self._drain_attempt == attempt:
            return
        if self._drain_task is not None:
            self._drain_task.cancel()
        self._drain_attempt = attempt
        self._drain_task = asyncio.get_running_loop().create_task(self._drain(attempt))

    def _scan_days(self) -> list[str]:
        """Today plus every historical day that still has an open or not-fully-settled own order."""
        rows = self.journal.conn.execute(
            "SELECT DISTINCT trading_day FROM outbound_orders WHERE is_closed = 0 OR settled_trade_qty != filled_qty"
            " OR settled_trade_amount_e4 != filled_amount_e4"
        ).fetchall()
        return sorted({self.config.trading_day, *(str(r[0]) for r in rows)})

    async def broker_scan(self) -> ScanResult:
        return await broker_scan(self.broker, [a.account_id for a in self.config.accounts], self._scan_days())

    async def broker_quiet_blockers(self) -> list[str]:
        """`shutdown_verify` evidence: two consecutive clean, identical broker scans separated by a quiet window."""
        first = await self.broker_scan()
        if not first.clean:
            return list(first.blockers)
        await asyncio.sleep(self.config.timing.drain_poll_ms / 1000)
        second = await self.broker_scan()
        if not stable(first, second):
            return list(second.blockers) or ["broker state moved between the two scans"]
        return []

    def _mailboxes_empty(self) -> bool:
        return all(h.mailbox_depth == 0 and h.actor.cancel_scheduler.pending_count == 0 for h in self.c.hosts.values())

    async def _drain(self, attempt: int) -> None:
        j = self.journal
        timing = self.config.timing
        since = scalar_int(j.conn, "SELECT COALESCE(MAX(anomaly_id), 0) FROM external_anomaly_audit")
        prev: ScanResult | None = None
        while True:
            if self.lifecycle_state() != DRAINING or self.shutdown_attempt() != attempt:
                return
            for host in self.c.hosts.values():
                host.enqueue_cleanup(0, None)
            current: ScanResult | None = None
            if self._mailboxes_empty() and not orders.drain_blockers(j.conn, since):
                current = await self.broker_scan()
            if current is not None and stable(prev, current) and self._mailboxes_empty():
                live = self.broker.current_session(require_live=True)
                unchanged = live is not None and (live.session_gen, live.conn_instance) == current.session
                outcome = j.commit_drain(DrainCheck(j.boot_seq, attempt, unchanged, self._mailboxes_empty(), since))
                if outcome.status == "STOPPING":
                    self.c.bus.publish("lifecycle_changed", ("GLOBAL",))
                    await self._finish_shutdown()
                    return
                if outcome.status == "DISCARDED":
                    return
                current = None
            prev = current if current is not None and current.clean else None
            await asyncio.sleep(timing.drain_poll_ms / 1000)

    async def _finish_shutdown(self) -> None:
        comp = self.c
        self.status.publish(lifecycle_state=STOPPING)
        for host in comp.hosts.values():
            host.actor.set_stopped()
        await comp.ops.drain_tasks()
        await comp.children.terminate_all()
        if comp.maint is not None:
            comp.maint.close()
        if comp.data is not None:
            await comp.data.stop()
        comp.hub.close_all()
        await self._cancel_tasks()
        await self._close_monitor()
        with contextlib.suppress(Exception):
            await self.broker.close()
        self.journal.finish_clean()
        self.status.publish(lifecycle_state=STOPPED_CLEAN)
        self.status.flush()
        await comp.ctl.close()
        comp.alerts.stop()
        comp.ref.close()
        self.journal.close()
        self._journal = None
        self.status.close()
        self._stopped.set()


@dataclass(slots=True)
class _Components:
    ref: RefCache
    relay: QuoteRelay
    bus: TopicBus
    alerts: AlertDispatcher
    hub: LinkHub
    hosts: dict[str, ActorHost]
    intake: TargetIntake
    ops: StrategyOps
    children: StrategyChildren
    data: DataChild | None
    ctl: CtlServer
    service: CtlService
    maint: DataMaintRelay | None = None
