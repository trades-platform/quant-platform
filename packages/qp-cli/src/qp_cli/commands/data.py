"""`qp data run`: the qp-data child process (doc/05 §2.3).

Binds the loopback DataFeed/WindowFeed server, reports `ready{feed_addr, feed_instance, run_id}` and 1 Hz
health frames on its stdout control channel to the parent qp-exec, seals windows by deadline and sends feed
heartbeats. Only the `[data]` section of `secrets.toml` is decrypted (TickFlow token). The process exits when
its parent closes stdin, or on SIGTERM.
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
from collections.abc import Awaitable, Callable

from qp_cli import exitcodes
from qp_cli.config import PlatformConfig
from qp_cli.output import note
from qp_cli.secrets import SecretResolver, SectionedSecrets
from qp_contracts.model.market import TradingCalendar
from qp_data.service import DataFeedServer, SourceRouter, StdioHealthReporter

_LOG = logging.getLogger("qp.data")


class _WallClock:
    def now_us(self) -> int:
        return time.time_ns() // 1000


def data_secrets(cfg: PlatformConfig) -> SecretResolver | None:
    if cfg.data.source != "tickflow":
        return None
    return SectionedSecrets(cfg.secrets_path, sections={"data"})


def _register_sources(cfg: PlatformConfig, router: SourceRouter, resolver: SecretResolver | None) -> bool:
    if cfg.data.source != "tickflow":
        return False
    from qp_data.sources import TickFlowConfig, TickFlowSource

    if cfg.data.tickflow_token is None or resolver is None:
        raise ValueError("data.source tickflow requires data.tickflow.token as a secret reference in section data")
    token = resolver.resolve(cfg.data.tickflow_token)
    tf_cfg = TickFlowConfig(base_url=cfg.data.tickflow_base_url) if cfg.data.tickflow_base_url else TickFlowConfig()
    source = TickFlowSource(tf_cfg, token_provider=token.reveal)
    router.register_source(source, is_external=True, role="SIGNAL", make_active=True)
    return True


async def run_data(
    cfg: PlatformConfig,
    *,
    resolver: SecretResolver | None,
    write_fn: Callable[[bytes], Awaitable[None] | None],
    stop: asyncio.Event,
    tick_s: float = 1.0,
) -> int:
    clock = _WallClock()
    calendar = TradingCalendar(market="CN_A", days=tuple(sorted(set(cfg.data.calendar))))
    router = SourceRouter(calendar=calendar, clock=clock, allowed_lateness_us=cfg.data.allowed_lateness_ms * 1000)
    has_source = _register_sources(cfg, router, resolver)
    run_id = f"{os.getpid()}:1"
    instance = f"qpd-{os.getpid()}-{secrets.token_hex(4)}"
    server = DataFeedServer(router=router, clock=clock, feed_instance=instance, run_id=run_id)
    reporter: StdioHealthReporter | None = None
    try:
        addr = await server.start(port=cfg.data.port)
        if has_source and cfg.data.symbols:
            await router.subscribe_signal_quotes(cfg.data.symbols)
        reporter = StdioHealthReporter(
            run_id=run_id,
            feed_instance=instance,
            feed_addr=addr,
            clock=clock,
            sources_fn=router.source_metrics,
            subscribers_fn=server.subscribers_snapshot,
            write_fn=write_fn,
        )
        await reporter.start()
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
        if reporter is not None:
            await reporter.stop()
        await server.stop()
        with contextlib.suppress(Exception):
            await router.close()


def _watch_stdin_eof(loop: asyncio.AbstractEventLoop, stop: asyncio.Event) -> None:
    def watch() -> None:
        try:
            while os.read(0, 4096):
                pass
        except OSError:
            pass
        loop.call_soon_threadsafe(stop.set)

    threading.Thread(target=watch, name="qp-data-stdin", daemon=True).start()


def main_run(cfg: PlatformConfig) -> int:
    # stdout is the control channel to qp-exec: keep a private copy and point fd 1 at stderr (crash log).
    sys.stdout.flush()
    ctrl_fd = os.dup(1)
    os.dup2(2, 1)
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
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
        _watch_stdin_eof(loop, stop)
        return await run_data(cfg, resolver=resolver, write_fn=write, stop=stop)

    try:
        return asyncio.run(amain())
    except KeyboardInterrupt:
        return exitcodes.OK
