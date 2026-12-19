"""`qp data run`: the qp-data child process (doc/05 §2.3).

Binds the loopback DataFeed/WindowFeed server, reports `ready{feed_addr, feed_instance, run_id}` and 1 Hz
health frames on its stdout control channel to the parent qp-exec, seals windows by deadline and sends feed
heartbeats. Only the `[data]` section of `secrets.toml` is decrypted (TickFlow token / QMT `qpd-data-*` secret).
The SIGNAL quote subscription is never on the startup path: `ready` is reported first and a background loop
subscribes (and re-subscribes after reconnects) with a 1 s -> 2 s -> 5 s -> 10 s -> 30 s backoff, the source staying
`STALE` meanwhile. The process exits when its parent closes stdin, or on SIGTERM.

`data.source = "sim"` serves the `[sim.market]` synthetic path. In sim env qp-exec passes `--clock-offset-us=<n>`
(its fixed `sim t0 - wall t0`): qp-data then runs router, feed server, maintenance and health on `wall + n`, the
same instant as the qp-exec sim clock. The offset only applies to `data.source in ("none", "sim")`; a real source
(tickflow / qmt) always runs on the plain wall clock.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import secrets
import signal
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from qp_cli import exitcodes
from qp_cli.config import PlatformConfig
from qp_cli.output import note
from qp_cli.secrets import SecretResolver, SectionedSecrets
from qp_contracts.ids import SourceId, Symbol
from qp_contracts.model.market import TradingCalendar
from qp_data.service import DataFeedServer, SourceRouter, StdioHealthReporter
from qp_data.service.inspect import cache_brief
from qp_data.service.maint import LineSplitter, MaintService
from qp_data.service.stdio_health import StdioControlWriter

_LOG = logging.getLogger("qp.data")


class _WallClock:
    """Wall clock shifted by a fixed `offset_us` (the sim clock of a sim-env qp-exec; 0 otherwise)."""

    def __init__(self, offset_us: int = 0) -> None:
        self.offset_us = offset_us

    def now_us(self) -> int:
        return time.time_ns() // 1000 + self.offset_us


OFFSET_SOURCES = ("none", "sim")


# (state, terminal) connection hook of a SIGNAL source (`QmtMarketDataSource.add_connection_listener`).
ConnectionListener = Callable[[str, bool], None]
SUBSCRIBE_BACKOFF_S: tuple[float, ...] = (1.0, 2.0, 5.0, 10.0, 30.0)


def subscribe_backoff_s(failures: int, schedule: Sequence[float] = SUBSCRIBE_BACKOFF_S) -> float:
    """Delay after the `failures`-th consecutive failure: 1 s, 2 s, 5 s, 10 s, then 30 s (capped)."""
    return schedule[min(max(failures, 1), len(schedule)) - 1]


@dataclass(frozen=True, slots=True)
class SignalSourceHandle:
    source_id: SourceId
    add_connection_listener: Callable[[ConnectionListener], None] | None = None


def data_secrets(cfg: PlatformConfig) -> SecretResolver | None:
    if cfg.data.source not in ("tickflow", "qmt"):
        return None
    return SectionedSecrets(cfg.secrets_path, sections={"data"})


def _register_sources(
    cfg: PlatformConfig,
    router: SourceRouter,
    resolver: SecretResolver | None,
    *,
    now_us_fn: Callable[[], int] | None = None,
) -> SignalSourceHandle | None:
    if cfg.data.source == "sim":
        from qp_cli.config import sim_source_instruments
        from qp_cli.sim_market import build_market
        from qp_data.sources.synthetic import SyntheticSource, SyntheticSourceConfig

        if cfg.sim is None:
            raise ValueError("data.source sim requires a [sim] section")
        market = build_market(cfg, sim_source_instruments(cfg))
        syn = SyntheticSource(
            SyntheticSourceConfig(quote_interval_ms=cfg.sim.market.quote_interval_ms),
            market=market,
            now_us_fn=now_us_fn,
        )
        reg = router.register_source(syn, is_external=True, role="SIGNAL", make_active=True)
        return SignalSourceHandle(reg.source_id)
    if cfg.data.source == "tickflow":
        from qp_data.sources import TickFlowConfig, TickFlowSource

        if cfg.data.tickflow_token is None or resolver is None:
            raise ValueError("data.source tickflow requires data.tickflow.token as a secret reference in section data")
        token = resolver.resolve(cfg.data.tickflow_token)
        opts: dict[str, Any] = {
            "final_lag_us": cfg.data.tickflow_final_lag_ms * 1000,
        }
        if cfg.data.tickflow_base_url:
            opts["base_url"] = cfg.data.tickflow_base_url
        if cfg.data.tickflow_adjust_modes is not None:
            opts["supported_adjust_modes"] = frozenset(cfg.data.tickflow_adjust_modes)
        tf_cfg = TickFlowConfig(**opts)
        source = TickFlowSource(tf_cfg, token_provider=token.reveal)
        reg = router.register_source(source, is_external=True, role="SIGNAL", make_active=True)
        sid = reg.source_id
        # The source polls quotes itself once subscribed; a failed poll marks it STALE until a fresh quote arrives.
        source.add_poll_error_listener(lambda code: router.mark_source_stale(sid, f"quotes: {code}"))
        return SignalSourceHandle(sid)
    if cfg.data.source == "qmt":
        from qp_cli.factories.qmt import signal_source

        if cfg.data.qmt is None or resolver is None:
            raise ValueError("data.source qmt requires [data.qmt] with a secret://data/... secret")
        qmt = signal_source(cfg, resolver)
        # Trusted gateway source, SIGNAL only: qp-data never carries the REFERENCE role.
        reg = router.register_source(qmt, is_external=False, role="SIGNAL", make_active=True, exclusive_role=True)
        return SignalSourceHandle(reg.source_id, qmt.add_connection_listener)
    return None


def _brief(exc: BaseException) -> str:
    code = getattr(exc, "code", None)
    return code if isinstance(code, str) and code else type(exc).__name__


class SignalSubscriber:
    """Background SIGNAL quote subscription: retries with backoff, re-subscribes when the source is LIVE again.

    Never raises out of `run` (except cancellation). Failures and disconnects mark the source `STALE`; it turns `OK`
    only with its first non-stale quote (`SourceRouter.ingest_quote`), never on a mere successful subscription.
    """

    def __init__(
        self,
        router: SourceRouter,
        source_id: SourceId,
        symbols: Sequence[Symbol],
        *,
        backoff_s: Sequence[float] | None = None,
    ) -> None:
        self._router = router
        self._sid = source_id
        self._symbols = tuple(symbols)
        self._backoff = tuple(SUBSCRIBE_BACKOFF_S if backoff_s is None else backoff_s)
        self._wake = asyncio.Event()
        self._wake.set()
        self._live = asyncio.Event()
        # Bumped on every connection event: a subscribe call that saw one in flight must not clear its wake.
        self._conn_epoch = 0
        self._failures = 0
        self._delay = 0.0
        self.attempts = 0
        self.successes = 0
        self.delays: list[float] = []

    def _fail(self, error: str) -> None:
        self._failures += 1
        self._router.mark_source_stale(self._sid, error)
        self._delay = subscribe_backoff_s(self._failures, self._backoff)

    def on_connection(self, state: str, terminal: bool) -> None:
        self._conn_epoch += 1
        if state == "LIVE":
            self._live.set()
            self._wake.set()
            return
        # `_live` only ever means "the latest state is LIVE": a stale flag would cut every later backoff short.
        self._live.clear()
        if terminal:
            # The source opens a fresh client on the next call; retry after the backoff.
            self._fail(f"connection {state}")
            self._wake.set()
        else:
            self._router.mark_source_stale(self._sid, f"connection {state}")

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            if not self._wake.is_set():
                await _wait_any(self._wake, stop)
                continue
            self._wake.clear()
            delay, self._delay = self._delay, 0.0
            if delay > 0:
                # The backoff ends early when the source turns LIVE (e.g. the gateway came back meanwhile).
                self.delays.append(delay)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(_wait_any(stop, self._live), timeout=delay)
                if stop.is_set():
                    return
            self._live.clear()
            self.attempts += 1
            epoch = self._conn_epoch
            try:
                await self._router.subscribe_signal_quotes(self._symbols)
            except Exception as exc:
                self._fail(f"subscribe: {_brief(exc)}")
                _LOG.warning(
                    "SIGNAL subscribe failed (%s, attempt %d), retry in %.0fs", _brief(exc), self.attempts, self._delay
                )
                self._wake.set()
            else:
                self.successes += 1
                if self._conn_epoch == epoch:
                    # No connection event since the call started: it ran on the current live session.
                    self._failures = 0
                    self._delay = 0.0
                    self._wake.clear()
                    self._live.clear()
                # Otherwise keep the wake (and backoff) of the in-flight REPLACED / FAILED / reconnect event.


async def _wait_any(*events: asyncio.Event) -> None:
    waits = [asyncio.ensure_future(e.wait()) for e in events]
    try:
        await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for w in waits:
            w.cancel()
        await asyncio.gather(*waits, return_exceptions=True)


async def run_data(
    cfg: PlatformConfig,
    *,
    resolver: SecretResolver | None,
    write_fn: Callable[[bytes], Awaitable[None] | None],
    stop: asyncio.Event,
    tick_s: float = 1.0,
    config_sha256: str | None = None,
    run_id: str | None = None,
    start_stdin: Callable[[Callable[[bytes], None]], object] | None = None,
    clock_offset_us: int = 0,
) -> int:
    """Serve until `stop`; `config_sha256` (default `cfg.data_config_sha256`) is reported on ready/health frames.

    `run_id` is the identity qp-exec gave this child (`--run-id <boot_seq>:<n>`); standalone runs use `<pid>:1`.
    `start_stdin(on_line)` starts delivering qp-exec's stdin command lines once the maintenance service is up.
    Every stdout frame (ready, health, maint_ack, maint_result) goes through one `StdioControlWriter`.
    `clock_offset_us` shifts every clock of this process (sim env, `data.source in OFFSET_SOURCES` only).
    """
    check_clock_offset(cfg, clock_offset_us)
    reported_sha = cfg.data_config_sha256 if config_sha256 is None else config_sha256
    clock = _WallClock(clock_offset_us)
    calendar = TradingCalendar(market="CN_A", days=tuple(sorted(set(cfg.data.calendar))))
    router = SourceRouter(calendar=calendar, clock=clock, allowed_lateness_us=cfg.data.allowed_lateness_ms * 1000)
    signal_src = _register_sources(cfg, router, resolver, now_us_fn=clock.now_us)
    subscriber: SignalSubscriber | None = None
    if signal_src is not None and cfg.data.symbols:
        router.mark_source_stale(signal_src.source_id, "awaiting subscription")
        subscriber = SignalSubscriber(router, signal_src.source_id, cfg.data.symbols)
        if signal_src.add_connection_listener is not None:
            signal_src.add_connection_listener(subscriber.on_connection)
    run_id = run_id or f"{os.getpid()}:1"
    instance = f"qpd-{os.getpid()}-{secrets.token_hex(4)}"
    server = DataFeedServer(router=router, clock=clock, feed_instance=instance, run_id=run_id)
    writer = StdioControlWriter(write_fn)
    maint = MaintService(router, feed_instance=instance, clock=clock, write=writer.write)
    server.attach_maint(maint)
    reporter: StdioHealthReporter | None = None
    sub_task: asyncio.Task[None] | None = None
    maint_task: asyncio.Task[None] | None = None
    try:
        addr = await server.start(port=cfg.data.port)
        reporter = StdioHealthReporter(
            run_id=run_id,
            feed_instance=instance,
            feed_addr=addr,
            clock=clock,
            sources_fn=router.source_metrics,
            subscribers_fn=server.subscribers_snapshot,
            write_fn=writer.write,
            config_sha256=reported_sha,
            cache_fn=lambda: cache_brief(router),
            maint_ops=maint.ops,
        )
        await reporter.start()
        maint_task = asyncio.get_running_loop().create_task(maint.run(stop), name="qp-data-maint")
        if start_stdin is not None:
            start_stdin(maint.submit_line)
        if subscriber is not None:
            sub_task = asyncio.get_running_loop().create_task(subscriber.run(stop), name="qp-data-signal-subscribe")
        while not stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=tick_s)
            try:
                await server.seal_due_deadline()
                await server.send_heartbeats()
            except Exception:
                _LOG.exception("qp-data tick failed")
        return exitcodes.OK
    finally:
        for task in (sub_task, maint_task):
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        if reporter is not None:
            await reporter.stop()
        await server.stop()
        with contextlib.suppress(Exception):
            await router.close()


def check_clock_offset(cfg: PlatformConfig, clock_offset_us: int) -> None:
    """A real market source never runs on a shifted clock: its quotes carry real exchange time."""
    if clock_offset_us and cfg.data.source not in OFFSET_SOURCES:
        raise ValueError(
            f"--clock-offset-us={clock_offset_us} only applies to data.source 'none' or 'sim', not {cfg.data.source!r}"
        )


def start_stdin_reader(
    loop: asyncio.AbstractEventLoop,
    stop: asyncio.Event,
    on_line: Callable[[bytes], None],
    *,
    fd: int = 0,
) -> threading.Thread:
    """Read qp-exec's stdin on a thread: split lines (an over-long line is dropped up to its newline), hand each to
    `on_line` on the event loop without ever blocking the reader, and set `stop` at EOF (the parent closed stdin)."""
    splitter = LineSplitter()

    def read() -> None:
        try:
            while chunk := os.read(fd, 4096):
                dropped = splitter.dropped
                for line in splitter.feed(chunk):
                    loop.call_soon_threadsafe(on_line, line)
                if splitter.dropped != dropped:
                    _LOG.warning("qp-data stdin: dropped an over-long command line")
        except OSError:
            pass
        loop.call_soon_threadsafe(stop.set)

    thread = threading.Thread(target=read, name="qp-data-stdin", daemon=True)
    thread.start()
    return thread


def main_run(cfg: PlatformConfig, *, run_id: str | None = None, clock_offset_us: int = 0) -> int:
    # stdout is the control channel to qp-exec: keep a private copy and point fd 1 at stderr (crash log).
    sys.stdout.flush()
    ctrl_fd = os.dup(1)
    os.dup2(2, 1)
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        check_clock_offset(cfg, clock_offset_us)
    except ValueError as exc:
        note(f"qp-data boot refused: {exc}")
        return exitcodes.BOOT_REFUSED
    try:
        resolver = data_secrets(cfg)
    except Exception as exc:
        note(f"qp-data boot refused: secrets: {exc}")
        return exitcodes.BOOT_REFUSED

    def write(data: bytes) -> None:
        view = memoryview(data)
        while view:
            view = view[os.write(ctrl_fd, view) :]

    async def amain() -> int:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        if sys.platform != "win32":
            for sig in (signal.SIGTERM, signal.SIGINT):
                with contextlib.suppress(NotImplementedError, RuntimeError):
                    loop.add_signal_handler(sig, stop.set)
        return await run_data(
            cfg,
            resolver=resolver,
            write_fn=write,
            stop=stop,
            run_id=run_id,
            start_stdin=lambda on_line: start_stdin_reader(loop, stop, on_line),
            clock_offset_us=clock_offset_us,
        )

    try:
        return asyncio.run(amain())
    except KeyboardInterrupt:
        return exitcodes.OK
