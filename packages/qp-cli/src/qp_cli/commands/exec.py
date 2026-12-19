"""`qp exec run` / `qp exec init`: assemble and run the qp-exec writer process (doc/03, doc/04 §1, doc/06 §1.1).

Sim mode wires `SimBrokerPort` + `SimMarketDataSource(REFERENCE)` on a `SimClock` that tracks wall time;
live mode loads `[exec].broker_factory` / `reference_factory` (adapters live in qp_broker_qmt — this module
never touches the gateway SDK). Only the `[exec]` section of `secrets.toml` is ever decrypted here.

Strategy children are launched from their sealed environment (`<qp_home>/envs/<env_id>/`) as
`<env python> -I -m qp_cli.host`; qp-data is launched as `python -I -m qp_cli data run` with its stdout as the
ready/health control channel; its latest `health` frame feeds `runtime_info.data` and `data_subscribers`.

Sim time is `t0 = at_us(trading_day, sim.start)` (or the wall clock now for `sim.start = "wall"`) plus elapsed wall
time; the fixed `t0 - wall0` offset is handed to qp-data as `--clock-offset-us=<n>` so both processes share one
clock. With `data.source = "sim"` the REFERENCE quotes and the exchange's 1m execution bars come from the
`[sim.market]` synthetic path (`qp_cli.sim_market`); any other source keeps flat `ref_px_e4` quotes and no bars,
so sim orders then never fill.

In sim mode the out-of-band monitor (`qp_cli.monitoring.MonitorWiring`: reconciler + dead-man watchdog) runs
on an independent observe-all `qpm` session over the same simulated counter.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import importlib
import json
import logging
import signal
import sys
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from qp_cli import exitcodes
from qp_cli.bootctx import cli_argv, env_argv
from qp_cli.bootrefusal import archive_boot_refusal, write_boot_refusal
from qp_cli.config import SIM_START_WALL, PlatformConfig, today_exchange_day
from qp_cli.output import note
from qp_cli.secrets import SecretError, SecretResolver, SectionedSecrets, is_secret_ref
from qp_contracts.ctl.actions import DataMaintParams
from qp_contracts.enums import AccountType, InstrumentClass, OrderBiz
from qp_contracts.link.messages import FeedEndpoint
from qp_contracts.model.ctl_views import DataSubscriberView, RuntimeDataView
from qp_contracts.model.market import InstrumentMeta, Quote, TradingCalendar
from qp_contracts.ports.broker import BrokerPort
from qp_contracts.ports.data_source import MarketDataSource
from qp_contracts.ports.monitor import MonitorEventPort
from qp_contracts.rules import FeeComponent, FeeSchedule, at_us
from qp_exec.app import (
    AccountSpec,
    AlertConfig,
    ExecRuntime,
    ExecRuntimeConfig,
    LaunchSpec,
    MaintOutcome,
    MonitorFactory,
    OuterJobError,
    RuntimePorts,
)
from qp_exec.app.children import DataReady
from qp_exec.journal import initialize_database
from qp_exec.journal.errors import BootRefusedError, DatabaseUnavailableError, LockConflictError
from qp_exec.journal.model import ExecDomain, JournalIdentity
from qp_exec.link import SpawnRegistration

Driver = Callable[[ExecRuntime], Coroutine[Any, Any, None]]
_LOG = logging.getLogger("qp.exec")


def fee_schedule(cfg: PlatformConfig) -> FeeSchedule:
    comps = tuple(
        FeeComponent(name=c.name, side=c.side, rate_e8=c.rate_e8, min_e4=c.min_e4)  # type: ignore[arg-type]
        for c in cfg.exec.fee_components
    )
    return FeeSchedule(schedule_id=cfg.exec.fee_schedule_id, components=comps)


def journal_domain(cfg: PlatformConfig) -> ExecDomain:
    return ExecDomain(cfg.exec.broker_id, cfg.exec.gateway_id, cfg.exec.identity)


def exec_secret_refs(cfg: PlatformConfig) -> dict[str, str | None]:
    """Every `[exec]` value that may be a `secret://exec/...` reference, by config key."""
    ex = cfg.exec
    refs: dict[str, str | None] = {
        "exec.alerts.webhook_url": ex.webhook_url,
        "exec.alerts.heartbeat_url": ex.heartbeat_url,
        "exec.reference.secret": ex.reference_secret,
    }
    for key in ("broker", "monitor"):
        sess = getattr(ex, key)
        if sess is not None:
            refs[f"exec.{key}.secret"] = sess.secret
            refs[f"exec.{key}.zmq.client_secret_key"] = None if sess.zmq is None else sess.zmq.client_secret_key
    return refs


def exec_secrets(cfg: PlatformConfig) -> SecretResolver | None:
    """`[exec]` only. A config that references a secret without a secrets file is a boot refusal."""
    if cfg.secrets_path.exists():
        return SectionedSecrets(cfg.secrets_path, sections={"exec"})
    used = [k for k, v in exec_secret_refs(cfg).items() if v is not None and is_secret_ref(v)]
    if used:
        raise FileNotFoundError(f"{cfg.secrets_path.name} is required but missing (referenced by {', '.join(used)})")
    return None


def _maybe_secret(value: str | None, resolver: SecretResolver | None) -> str | None:
    if value is None or not is_secret_ref(value):
        return value
    if resolver is None:
        raise FileNotFoundError("secret reference used but no secrets file is available")
    return resolver.resolve(value).reveal()


def build_exec_runtime_config(cfg: PlatformConfig, resolver: SecretResolver | None) -> ExecRuntimeConfig:
    accounts = tuple(
        AccountSpec(
            a.account_id,
            AccountType(a.account_type),
            a.entity_id,
            a.capital_cap_e4,
            tuple(OrderBiz(b) for b in a.enabled_biz),
        )
        for a in cfg.exec.accounts
    )
    return ExecRuntimeConfig(
        env=cfg.env,
        execution_group=cfg.execution_group,
        db_path=cfg.exec.db,
        run_dir=cfg.run_dir,
        domain=journal_domain(cfg),
        trading_day=cfg.trading_day,
        fee_schedule=fee_schedule(cfg),
        accounts=accounts,
        ctl_port=cfg.exec.ctl_port,
        config_sha256=cfg.exec_config_sha256,
        enabled_algos=cfg.exec.enabled_algos,
        max_strategies=cfg.exec.max_strategies,
        refuse_outer_job=cfg.exec.refuse_outer_job,
        alerts=AlertConfig(
            webhook_url=_maybe_secret(cfg.exec.webhook_url, resolver),
            heartbeat_url=_maybe_secret(cfg.exec.heartbeat_url, resolver),
        ),
    )


# ---------------------------------------------------------------------- child launch specs


@dataclass
class EnvLauncher:
    """`StrategyLauncher`: the strategy host runs from its sealed environment only (single load root, doc/01 §4.2)."""

    home: Path
    log_dir: Path
    env_lookup: Callable[[SpawnRegistration], str]

    def launch_spec(self, reg: SpawnRegistration) -> LaunchSpec:
        env_id = self.env_lookup(reg)
        root = self.home / "envs" / env_id
        if not (root / "manifest.json").is_file():
            raise FileNotFoundError(f"strategy environment {env_id} is missing")
        tag = f"{reg.strategy_id}-{reg.run_id.replace(':', '_')}"
        return LaunchSpec(
            argv=tuple(env_argv(root, "qp_cli.host", "--log-file", str(self.log_dir / f"{tag}.log"))),
            cwd=root,
            crash_log=self.log_dir / f"{reg.strategy_id}.crash.log",
        )


def journal_env_lookup(holder: dict[str, Any]) -> Callable[[SpawnRegistration], str]:
    def lookup(reg: SpawnRegistration) -> str:
        rt: ExecRuntime = holder["runtime"]
        row = rt.journal.conn.execute(
            "SELECT env_id FROM strategy_generations WHERE strategy_id = ? AND generation = ?",
            (reg.strategy_id, reg.generation),
        ).fetchone()
        if row is None:
            raise LookupError(f"generation {reg.strategy_id}/{reg.generation} not registered")
        return str(row[0])

    return lookup


def data_launch_spec(cfg: PlatformConfig, *, clock_offset_us: int | None = None) -> LaunchSpec:
    """`qp data run` argv; `clock_offset_us` (sim env) is passed as `--clock-offset-us=<n>`.

    The `=` form keeps a negative offset from ever being parsed as an option.
    """
    argv: tuple[str, ...] = tuple(cli_argv("data", "run", "--config", str(cfg.path)))
    if clock_offset_us is not None:
        argv = (*argv, f"--clock-offset-us={clock_offset_us}")
    return LaunchSpec(
        argv=argv,
        cwd=cfg.home,
        crash_log=cfg.log_dir / "qp-data.crash.log",
    )


@dataclass
class DataHealth:
    """`qp_exec.app.DataHealthSource`: the latest qp-data stdio health frame (None until the first one).

    `rejected` / `unknown` count, over every qp-data process of this qp-exec boot, the stdio lines that were refused
    and the well-formed frames of an unknown kind that were skipped.
    """

    latest: Any = None
    frames: int = 0
    rejected: int = 0
    unknown: int = 0

    def runtime_data(self) -> RuntimeDataView | None:
        frame = self.latest
        return None if frame is None else cast(RuntimeDataView, frame.to_runtime_data_view())

    def subscribers(self) -> tuple[DataSubscriberView, ...]:
        frame = self.latest
        return () if frame is None else tuple(frame.subscribers)

    def clear(self) -> None:
        self.latest = None

    def decode_counters(self) -> tuple[int, int]:
        return self.rejected, self.unknown


MaintAck = Callable[[str, str], None]
MaintResult = Callable[[MaintOutcome], None]
MaintFailure = Callable[[str, str], None]


class StdinMaintPort:
    """`qp_exec.app.DataMaintPort` over the stdin of the live qp-data process (doc/05 §2.8).

    Bound to one process's writer and feed instance between its `ready` frame and its exit; commands for any other
    instance are refused. A single task writes the queued lines in order and waits at most `drain_timeout_s` for each
    to drain: a broken or stuck pipe fails the command (`on_failure`) and drops the writer. Nothing is ever resent.
    """

    def __init__(self, *, drain_timeout_s: float = 2.0) -> None:
        self._drain_timeout_s = drain_timeout_s
        self._writer: asyncio.StreamWriter | None = None
        self._instance: str | None = None
        self._queue: asyncio.Queue[tuple[str, bytes, bool]] | None = None
        self._task: asyncio.Task[None] | None = None
        self._on_ack: MaintAck | None = None
        self._on_result: MaintResult | None = None
        self._on_failure: MaintFailure | None = None

    @property
    def bound_instance(self) -> str | None:
        return self._instance

    def set_handlers(self, on_ack: MaintAck, on_result: MaintResult, on_failure: MaintFailure) -> None:
        self._on_ack, self._on_result, self._on_failure = on_ack, on_result, on_failure

    def bind(self, writer: asyncio.StreamWriter, feed_instance: str) -> None:
        self.invalidate()
        queue: asyncio.Queue[tuple[str, bytes, bool]] = asyncio.Queue()
        self._writer, self._instance, self._queue = writer, feed_instance, queue
        self._task = asyncio.get_running_loop().create_task(self._pump(writer, queue))

    def unbind(self, writer: asyncio.StreamWriter) -> None:
        if self._writer is writer:
            self.invalidate()

    def submit(self, op_id: str, feed_instance: str, params: DataMaintParams) -> bool:
        if self._queue is None or feed_instance != self._instance:
            return False
        cmd = {
            "kind": "maint",
            "op_id": op_id,
            "feed_instance": feed_instance,
            "op": params.op,
            "source_id": params.source_id,
            "symbol": params.symbol,
            "period": params.period,
            "adjust_mode": params.adjust_mode,
            "start_day": params.start_day,
            "end_day": params.end_day,
        }
        self._queue.put_nowait((op_id, _command_line(cmd), False))
        return True

    def cancel(self, op_id: str) -> None:
        if self._queue is not None:
            self._queue.put_nowait((op_id, _command_line({"kind": "maint_cancel", "op_id": op_id}), True))

    def invalidate(self) -> None:
        task, self._task = self._task, None
        self._writer = self._instance = self._queue = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def on_frame(self, frame: Any) -> None:
        """A `maint_ack` / `maint_result` frame read from the bound process's stdout."""
        from qp_data.service.stdio_health import MaintAckFrame, MaintResultFrame

        if isinstance(frame, MaintAckFrame) and self._on_ack is not None:
            self._on_ack(frame.op_id, frame.feed_instance)
        elif isinstance(frame, MaintResultFrame) and self._on_result is not None:
            counts = dict(frame.counts)
            self._on_result(
                MaintOutcome(
                    frame.op_id, frame.feed_instance, frame.state, frame.summary, counts.get("conflict", 0), frame.code
                )
            )

    async def _pump(self, writer: asyncio.StreamWriter, queue: asyncio.Queue[tuple[str, bytes, bool]]) -> None:
        while True:
            op_id, line, best_effort = await queue.get()
            try:
                writer.write(line)
                await asyncio.wait_for(writer.drain(), self._drain_timeout_s)
            except (OSError, RuntimeError, TimeoutError) as exc:
                _LOG.warning("qp-data stdin: %s not delivered (%s)", op_id, type(exc).__name__)
                if self._writer is writer:
                    self.invalidate()
                if not best_effort and self._on_failure is not None:
                    self._on_failure(op_id, type(exc).__name__)
                return


def _command_line(cmd: dict[str, str]) -> bytes:
    return json.dumps(cmd, separators=(",", ":"), ensure_ascii=True).encode("ascii") + b"\n"


def make_data_channel(health: DataHealth, maint: StdinMaintPort | None = None) -> Callable[..., Awaitable[None]]:
    from qp_data.service.stdio_health import HealthFrame, ReadyFrame, StdioFrameDecoder

    async def channel(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, ready: DataReady) -> None:
        # One decoder per process; each refused line is dropped alone and the rest of the chunk still decodes.
        dec = StdioFrameDecoder()
        try:
            while chunk := await reader.read(65536):
                rejected, unknown = dec.rejected, dec.unknown
                frames = dec.feed(chunk)
                if dec.rejected != rejected or dec.unknown != unknown:
                    health.rejected += dec.rejected - rejected
                    health.unknown += dec.unknown - unknown
                    _LOG.warning("qp-data stdio: dropped a control line (%s)", dec.last_error)
                for fr in frames:
                    if isinstance(fr, ReadyFrame):
                        if maint is not None:
                            maint.bind(writer, fr.feed_instance)
                        ready(FeedEndpoint(addr=fr.feed_addr, instance=fr.feed_instance))
                    elif isinstance(fr, HealthFrame):
                        health.latest = fr
                        health.frames += 1
                    elif maint is not None:  # maint_ack / maint_result
                        maint.on_frame(fr)
        finally:
            if maint is not None:
                maint.unbind(writer)

    return channel


# ---------------------------------------------------------------------- sim wiring


def _inst_meta(cfg: PlatformConfig) -> dict[str, InstrumentMeta]:
    if cfg.sim is None:
        return {}
    return {
        i.symbol: InstrumentMeta(
            symbol=i.symbol,
            exchange=i.exchange,  # type: ignore[arg-type]
            inst_class=InstrumentClass(i.inst_class),
            tick_e4=i.tick_e4,
            up_limit_e4=i.up_limit_e4,
            down_limit_e4=i.down_limit_e4,
            suspended=i.suspended,
            lot=i.lot,
            t0=i.t0,
            source="sim",
        )
        for i in cfg.sim.instruments
    }


@dataclass
class SimWiring:
    broker: BrokerPort
    reference: MarketDataSource
    clock: Callable[[], int]
    drivers: list[Driver] = field(default_factory=list)
    monitor_port: MonitorEventPort | None = None
    # Fixed for the process lifetime: sim time = wall time + offset_us (handed to qp-data).
    offset_us: int = 0
    # The REFERENCE quotes the driver pushes at a sim instant.
    quotes: Callable[[int], list[Quote]] = field(default=lambda _now: [])
    sim_clock: Any = None
    exchange: Any = None
    market: Any = None  # SyntheticMarket when data.source == "sim"


def build_sim(cfg: PlatformConfig, *, tick_s: float = 0.05) -> SimWiring:
    from qp_broker_sim import (
        SimAccountConfig,
        SimBrokerConfig,
        SimBrokerPort,
        SimClock,
        SimDataset,
        SimExchange,
        SimMarketDataSource,
        SimMonitorEventPort,
    )
    from qp_contracts.model.common import ExecDomain as WireDomain

    sim = cfg.sim
    if sim is None:
        raise ValueError("[sim] section required in sim mode")
    wall0 = time.time_ns() // 1000
    t0 = wall0 if sim.start == SIM_START_WALL else at_us(cfg.trading_day, sim.start)
    offset_us = t0 - wall0
    clk = SimClock(t0)
    meta = _inst_meta(cfg)
    bcfg = SimBrokerConfig(
        domain=WireDomain(broker_id=cfg.exec.broker_id, gateway_id=cfg.exec.gateway_id, identity=cfg.exec.identity),
        monitor_identity=cfg.exec.monitor_identity,
        trading_day=cfg.trading_day,
        accounts=tuple(
            SimAccountConfig(a.account_id, a.capital_cap_e4, AccountType(a.account_type)) for a in cfg.exec.accounts
        ),
        instruments=meta,
        fees=fee_schedule(cfg),
        max_participation_bp=sim.max_participation_bp,
        cancel_propagation_ms=sim.cancel_propagation_ms,
    )
    ex = SimExchange(bcfg, clk)
    port = SimBrokerPort(ex)
    clk.add_pump(port.drain)
    # the observe-all monitor session is a second consumer of the same counter: it needs its own pump
    monitor = SimMonitorEventPort(ex)
    clk.add_pump(monitor.drain)
    ds = SimDataset(calendar=TradingCalendar(market="CN_A", days=tuple(sim.calendar)), instruments=meta)
    ref = SimMarketDataSource(ds, clk, roles=frozenset({"REFERENCE"}))
    priced = [i for i in sim.instruments if i.ref_px_e4 is not None]
    market: Any = None
    if cfg.data.source == "sim":
        from qp_cli.sim_market import bars_after, build_market, reference_quote

        market = build_market(cfg, priced)
        # Every remaining 1m bar of the day, once: the SimClock fires each at its bar_end_us.
        ex.schedule_bars(bars_after(market, [i.symbol for i in priced], cfg.trading_day, t0))

        def quotes(now_sim: int) -> list[Quote]:
            out = (reference_quote(market, i.symbol, i.tick_e4, now_sim) for i in priced)
            return [q for q in out if q is not None]
    else:

        def quotes(now_sim: int) -> list[Quote]:
            return [
                Quote(
                    symbol=i.symbol,
                    exch_ts_ms=now_sim // 1000,
                    recv_us=now_sim,
                    last_e4=i.ref_px_e4,
                    bid_px_e4=(i.ref_px_e4,),
                    ask_px_e4=(i.ref_px_e4 + i.tick_e4,),
                    source="sim",
                    src_gen=0,
                )
                for i in priced
                if i.ref_px_e4 is not None
            ]

    symbols = [i.symbol for i in sim.instruments]

    async def drive(rt: ExecRuntime) -> None:
        last_quote = 0
        warmed = False
        while True:
            now_sim = t0 + (time.time_ns() // 1000 - wall0)
            await clk.run_until(now_sim)
            if rt.started and not warmed and symbols:
                warmed = True
                with contextlib.suppress(Exception):
                    await rt.c.ref.ensure_instruments(symbols)
                    await rt.c.ref.subscribe(symbols)
            if rt.started and priced and now_sim - last_quote >= 1_000_000:
                last_quote = now_sim
                for q in quotes(now_sim):
                    with contextlib.suppress(Exception):
                        await rt.c.ref.on_quote(q)
            await asyncio.sleep(tick_s)

    return SimWiring(
        port,
        ref,
        clk.now_us,
        [drive],
        monitor,
        offset_us=offset_us,
        quotes=quotes,
        sim_clock=clk,
        exchange=ex,
        market=market,
    )


def check_sim_data_clock(cfg: PlatformConfig) -> None:
    """A real data source in sim env must share the wall clock: only `sim.start = "wall"` on today keeps offset 0."""
    if cfg.data.source not in ("tickflow", "qmt") or cfg.sim is None:
        return
    if cfg.sim.start != SIM_START_WALL or cfg.trading_day != today_exchange_day():
        raise ValueError(
            f"data.source {cfg.data.source!r} in sim env needs sim.start = 'wall' and platform.trading_day = today "
            f"({today_exchange_day()}): real quotes run on the wall clock, the sim clock would not"
        )


def monitor_factory(cfg: PlatformConfig, port: MonitorEventPort, *, start: str = "STORED") -> MonitorFactory:
    from qp_cli.monitoring import MonitorOptions, MonitorWiring

    opts = MonitorOptions(
        exec_owner=cfg.exec.identity,
        monitor_identity=cfg.exec.monitor_identity,
        trading_day=cfg.trading_day,
        start=start,
    )
    return lambda rt: MonitorWiring(rt, port, opts)


def live_monitor_factory(cfg: PlatformConfig, make_port: Callable[[int], MonitorEventPort]) -> MonitorFactory:
    """The live monitor: its port is built per boot from the journal's boot sequence (`Journal.boot_seq`)."""
    from qp_cli.monitoring import MonitorOptions, MonitorWiring

    opts = MonitorOptions(
        exec_owner=cfg.exec.identity,
        monitor_identity=cfg.exec.monitor_identity,
        trading_day=cfg.trading_day,
        start="STORED",
    )
    return lambda rt: MonitorWiring(rt, make_port(rt.journal.boot_seq), opts)


def _load_factory(spec: str) -> Callable[..., Any]:
    mod_name, _, attr = spec.partition(":")
    if not mod_name or not attr:
        raise ValueError(f"factory {spec!r} must be 'module:function'")
    try:
        module = importlib.import_module(mod_name)
    except ImportError as exc:
        raise ValueError(f"factory {spec!r} cannot be imported: {exc}") from None
    fn: object = getattr(module, attr, None)
    if not callable(fn):
        raise ValueError(f"factory {spec!r} is not callable")
    return cast(Callable[..., Any], fn)


def build_ports(
    cfg: PlatformConfig,
    resolver: SecretResolver | None,
    holder: dict[str, Any],
    *,
    launcher: Any = None,
    with_data: bool | None = None,
) -> tuple[RuntimePorts, Callable[[], int] | None, list[Driver], DataHealth]:
    health = DataHealth()
    use_data = cfg.data.enabled if with_data is None else with_data
    sim: SimWiring | None = None
    offset: int | None = None
    if cfg.is_sim:
        check_sim_data_clock(cfg)
        # Built before the qp-data launch spec: its fixed clock offset is part of the qp-data argv.
        sim = build_sim(cfg)
        if cfg.data.source in ("none", "sim"):
            offset = sim.offset_us
    data_kw: dict[str, Any] = {}
    if use_data:
        maint = StdinMaintPort()
        data_kw = {
            "data_launch": data_launch_spec(cfg, clock_offset_us=offset),
            "data_channel": make_data_channel(health, maint),
            "data_health": health,
            "data_maint": maint,
        }
    strat_launcher = launcher or EnvLauncher(cfg.home, cfg.log_dir, journal_env_lookup(holder))
    if sim is not None:
        if sim.monitor_port is not None:
            data_kw["monitor_factory"] = monitor_factory(cfg, sim.monitor_port, start="EARLIEST")
        ports = RuntimePorts(
            reference=sim.reference,
            broker_factory=lambda _boot: sim.broker,
            launcher=strat_launcher,
            broker_start="EARLIEST",
            **data_kw,
        )
        return ports, sim.clock, sim.drivers, health
    ex = cfg.exec
    if ex.broker_factory is None or ex.reference_factory is None or ex.monitor_factory is None:
        raise ValueError("live mode needs [exec].broker_factory, reference_factory and monitor_factory")
    broker_fn = _load_factory(ex.broker_factory)
    reference = _load_factory(ex.reference_factory)(cfg, resolver)
    # Eager phase: secrets and the monitor session are validated now, so a bad monitor config refuses the boot.
    make_monitor = _load_factory(ex.monitor_factory)(cfg, resolver)
    if not callable(make_monitor):
        raise ValueError(f"monitor_factory {ex.monitor_factory!r} must return a callable (boot_seq -> port)")
    data_kw["monitor_factory"] = live_monitor_factory(cfg, make_monitor)
    ports = RuntimePorts(
        reference=reference,
        broker_factory=lambda boot: broker_fn(cfg, resolver, boot),
        launcher=strat_launcher,
        **data_kw,
    )
    return ports, None, [], health


# ---------------------------------------------------------------------- entry points


def init_db(cfg: PlatformConfig) -> int:
    cfg.exec.db.parent.mkdir(parents=True, exist_ok=True)
    try:
        db_id = initialize_database(cfg.exec.db, JournalIdentity(journal_domain(cfg)), cfg.trading_day)
    except DatabaseUnavailableError as exc:
        note(f"qp exec init refused: {exc}")
        return exitcodes.REFUSED
    except LockConflictError as exc:
        note(f"qp exec init refused (lock held): {exc}")
        return exitcodes.LOCK_HELD
    note(f"initialised {cfg.exec.db.name} db_id={db_id}")
    return exitcodes.OK


async def run_exec(
    cfg: PlatformConfig,
    *,
    resolver: SecretResolver | None = None,
    launcher: Any = None,
    stop: asyncio.Event | None = None,
    on_started: Callable[[ExecRuntime], None] | None = None,
) -> int:
    # ExecRuntime.start takes exec.db.lock before it writes exec.status.json (STARTING): a refused second instance
    # never clobbers the live instance's status file.
    holder: dict[str, Any] = {}
    try:
        runtime_cfg = build_exec_runtime_config(cfg, resolver)
        ports, clock, drivers, _health = build_ports(cfg, resolver, holder, launcher=launcher)
    except (ValueError, OSError, SecretError) as exc:
        # A factory, secret or port assembly failure is a boot refusal, never a traceback (exec.db untouched).
        msg = f"{type(exc).__name__}: {exc}"
        note(f"qp-exec boot refused: ports: {msg}")
        write_boot_refusal(cfg, "E_PORTS", msg)
        return exitcodes.BOOT_REFUSED
    rt = ExecRuntime(runtime_cfg, ports, clock=clock) if clock is not None else ExecRuntime(runtime_cfg, ports)
    holder["runtime"] = rt
    stop_evt = stop or asyncio.Event()
    loop = asyncio.get_running_loop()
    if sys.platform != "win32" and stop is None:
        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(sig, stop_evt.set)
    tasks = [loop.create_task(d(rt)) for d in drivers]
    try:
        try:
            await rt.start()
        except LockConflictError as exc:
            note(f"qp-exec refused: exec.db lock is held by another instance ({exc})")
            return exitcodes.LOCK_HELD
        except OuterJobError as exc:
            note(f"qp-exec refused: {exc}. Start it from the login item or Explorer, not from a Job-wrapping tool.")
            write_boot_refusal(cfg, "E_OUTER_JOB", str(exc))
            return exitcodes.OUTER_JOB
        except BootRefusedError as exc:
            note(f"qp-exec boot refused: {type(exc).__name__}: {exc}")
            code = getattr(exc, "code", None)
            write_boot_refusal(
                cfg,
                code if isinstance(code, str) else f"E_{type(exc).__name__}",
                str(exc),
                getattr(exc, "details", ()),
            )
            return exitcodes.BOOT_REFUSED
        except OSError as exc:
            if exc.errno in (errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", -1)):
                note("qp-exec refused: qp-ctl port is already in use")
                return exitcodes.PORT_IN_USE
            raise
        archive_boot_refusal(cfg.run_dir)
        if on_started is not None:
            on_started(rt)
        stopped = loop.create_task(rt.wait_stopped())
        interrupted = loop.create_task(stop_evt.wait())
        await asyncio.wait({stopped, interrupted}, return_when=asyncio.FIRST_COMPLETED)
        interrupted.cancel()
        if stopped.done():
            return exitcodes.OK
        stopped.cancel()
        note("qp-exec interrupted without a qp-ctl shutdown: closing uncleanly (next boot takes the cold-start path)")
        await rt.close()
        return exitcodes.FAILED
    finally:
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(BaseException):
                await t


def main_run(cfg: PlatformConfig, *, on_started: Callable[[ExecRuntime], None] | None = None) -> int:
    from qp_cli.commands.config_accept import describe, gate_state, public_change

    try:
        gate = gate_state(cfg)
    except OSError as exc:
        note(f"qp-exec boot refused: cannot read the config audit trail: {exc}")
        write_boot_refusal(cfg, "E_CONFIG_AUDIT_UNREADABLE", str(exc))
        return exitcodes.BOOT_REFUSED
    if gate.code is not None:
        # qp-web has no authentication: an exec-scope change made through it boots only after it was accepted.
        reason = describe(gate)
        note("qp-exec boot refused: " + reason)
        write_boot_refusal(cfg, gate.code, reason, [public_change(r) for r in gate.pending])
        return exitcodes.BOOT_REFUSED
    try:
        resolver = exec_secrets(cfg)
    except Exception as exc:
        note(f"qp-exec boot refused: secrets: {exc}")
        write_boot_refusal(cfg, "E_SECRETS", str(exc))
        return exitcodes.BOOT_REFUSED
    try:
        return asyncio.run(run_exec(cfg, resolver=resolver, on_started=on_started))
    except KeyboardInterrupt:
        return exitcodes.FAILED
