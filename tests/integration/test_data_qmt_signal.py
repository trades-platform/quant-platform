"""`qp data run` with `[data] source = "qmt"` against a programmable stand-in for the gateway client.

Covers the background SIGNAL subscription: `ready` before any gateway contact, `STALE` until the first quote,
backoff retries while the gateway is down, re-subscription after reconnects and replacement of terminal clients.
"""

from __future__ import annotations

import asyncio
import gc
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from qmt_gateway.domain import models as gw_models
from qmt_gateway.domain import nb_wire as w
from qmt_gateway.errors import GatewayError
from qmt_gateway.sdk.types import ClientHandlers, ClientState

import qp_broker_qmt.data_source as qpd_mod
from qp_broker_qmt.data_source import QmtMarketDataSource
from qp_cli import exitcodes
from qp_cli.commands import data as data_cmd
from qp_cli.commands.data import data_secrets, run_data
from qp_cli.commands.exec import DataHealth, make_data_channel
from qp_cli.config import PlatformConfig, load_config, today_exchange_day
from qp_cli.secrets import put_secret
from qp_contracts.link.messages import FeedEndpoint

SYM = "600519.SH"
SIGNAL_KEY = "synthetic-qpd-data-val-02"


def _load(home: Path, *, symbols: str = f'"{SYM}"') -> PlatformConfig:
    today = today_exchange_day()
    home.mkdir(parents=True, exist_ok=True)
    path = home / "qp.toml"
    path.write_text(
        f"""
[platform]
env = "live"
execution_group = "g1"
home = "."
trading_day = "{today}"
[exec]
broker_id = "qmt"
gateway_id = "gw1"
identity = "qpx-g1"
monitor_identity = "qpm-g1"
broker_factory = "tests.fake:broker"
reference_factory = "tests.fake:reference"
monitor_factory = "tests.fake:monitor"
[[exec.accounts]]
account_id = "a1"
entity_id = "E1"
capital_cap_e4 = 5000000000
[data]
enabled = true
source = "qmt"
symbols = [{symbols}]
calendar = ["{today}"]
[data.qmt]
url = "tcp://127.0.0.1:9"
secret = "secret://data/qmt_signal_secret"
accounts = ["a1"]
""",
        encoding="utf-8",
    )
    cfg = load_config(path)
    # The production writer: DPAPI blobs on Windows (plaintext is refused there), owner-only plaintext on POSIX.
    put_secret(cfg.secrets_path, "data", "qmt_signal_secret", SIGNAL_KEY)
    return cfg


class _World:
    """Programmable stand-in for the qmt-gateway: `down` fails every subscribe call like an unreachable gateway."""

    def __init__(self) -> None:
        self.down = True
        self.clients: list[_FakeGatewayClient] = []
        self.sub_calls = 0
        self.unsub_calls = 0

    @property
    def client(self) -> _FakeGatewayClient:
        return self.clients[-1]

    @property
    def source(self) -> QmtMarketDataSource:
        on_quote: Any = self.client.handlers.on_quote
        src: QmtMarketDataSource = on_quote.__self__
        return src

    def set_state(self, state: ClientState) -> None:
        self.client.state = state
        cb = self.client.handlers.on_connection_state
        assert cb is not None
        cb(state, None)

    async def push_quote(self) -> None:
        now_us = time.time_ns() // 1000
        snap = gw_models.QuoteSnapshot(
            symbol=SYM,
            level="LEVEL_1",
            exch_ts_ms=now_us // 1000,
            recv_us=now_us,
            last_e4=105_000,
            pre_close_e4=104_000,
            bid_px_e4=[104_900],
            bid_vol=[500],
            ask_px_e4=[105_000],
            ask_vol=[600],
            stale=False,
        )
        on_quote: Any = self.client.handlers.on_quote
        await on_quote(snap)


class _FakeGatewayClient:
    def __init__(self, world: _World, handlers: ClientHandlers) -> None:
        self.world = world
        self.handlers = handlers
        self.state = ClientState.CLOSED
        self.closed = False

    async def start(self) -> None:
        self.world.clients.append(self)
        self.state = ClientState.CONNECTING

    async def close(self) -> None:
        self.closed = True

    async def subscribe_quotes(self, symbols: Sequence[str]) -> w.SubscribeQuotesResultDTO:
        self.world.sub_calls += 1
        await asyncio.sleep(0.005)
        if self.world.down:
            raise GatewayError("E_SESSION_CLOSED", "no session within the call timeout")
        return w.SubscribeQuotesResultDTO(subscribed=list(symbols), newly_subscribed=list(symbols), failed={})

    async def unsubscribe_quotes(self, symbols: Sequence[str]) -> w.UnsubscribeQuotesResultDTO:
        self.world.unsub_calls += 1
        if self.world.down:
            raise GatewayError("E_SESSION_CLOSED", "no session within the call timeout")
        return w.UnsubscribeQuotesResultDTO(unsubscribed=list(symbols))


async def _until(pred: Any, what: str, timeout: float = 8.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not pred():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.01)


def _status(health: DataHealth) -> str | None:
    view = health.runtime_data()
    if view is None or not view.sources:
        return None
    return view.sources[0].status


def test_run_data_qmt_gateway_down_reports_ready_stale_then_recovers_and_resubscribes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _load(tmp_path)
    world = _World()
    monkeypatch.setattr(qpd_mod, "_default_client", lambda _cfg, handlers: _FakeGatewayClient(world, handlers))
    monkeypatch.setattr(data_cmd, "SUBSCRIBE_BACKOFF_S", (0.01, 0.02, 0.05, 0.1, 0.3))

    async def main() -> tuple[int, list[dict[str, Any]]]:
        errors: list[dict[str, Any]] = []
        asyncio.get_running_loop().set_exception_handler(lambda _loop, ctx: errors.append(ctx))
        stop = asyncio.Event()
        pipe = asyncio.StreamReader()
        ready: list[FeedEndpoint] = []
        health = DataHealth()
        channel: asyncio.Task[None] = asyncio.get_running_loop().create_task(
            make_data_channel(health)(pipe, None, ready.append)  # type: ignore[arg-type]
        )
        task = asyncio.get_running_loop().create_task(
            run_data(cfg, resolver=data_secrets(cfg), write_fn=pipe.feed_data, stop=stop, tick_s=0.05)
        )
        # Gateway down: ready is reported anyway, the source is STALE, retries never crash qp-data.
        await _until(lambda: bool(ready), "ready")
        await _until(lambda: world.sub_calls >= 4, "subscribe retries")
        await _until(lambda: _status(health) == "STALE", "STALE health frame")
        view = health.runtime_data()
        assert view is not None and view.sources[0].role == "SIGNAL" and view.sources[0].source_id == "qmt_qpd"
        assert not task.done() and len(world.clients) == 1
        assert len(world.source._bg) == 0 and world.unsub_calls == 0
        assert world.source.caps().roles == frozenset({"SIGNAL"})
        # Gateway back: the source turns LIVE, the loop subscribes; OK only with the first quote.
        world.down = False
        before = world.sub_calls
        world.set_state(ClientState.LIVE)
        await _until(lambda: world.sub_calls > before, "subscribe after LIVE")
        await asyncio.sleep(0.05)
        await world.push_quote()
        await _until(lambda: _status(health) == "OK", "OK health frame")
        # Disconnect: STALE; reconnect: re-subscribed (make before break, no unsubscribe), OK again with a quote.
        world.set_state(ClientState.BACKOFF)
        await _until(lambda: _status(health) == "STALE", "STALE after disconnect")
        before = world.sub_calls
        world.set_state(ClientState.LIVE)
        await _until(lambda: world.sub_calls > before, "re-subscribe after reconnect")
        await asyncio.sleep(0.05)
        assert world.unsub_calls == 0
        await world.push_quote()
        await _until(lambda: _status(health) == "OK", "OK after reconnect")
        # A terminal client (e.g. FAILED) is replaced by a fresh one and re-subscribed after the backoff.
        world.set_state(ClientState.FAILED)
        await _until(lambda: len(world.clients) == 2 and world.clients[0].closed, "replacement client")
        await _until(lambda: world.sub_calls > before + 1, "subscribe on the new client")
        assert not task.done()
        stop.set()
        rc = await asyncio.wait_for(task, 10)
        pipe.feed_eof()
        await asyncio.wait_for(channel, 5)
        assert world.clients[-1].closed
        return rc, errors

    rc, errors = asyncio.run(main())
    gc.collect()
    assert rc == exitcodes.OK and errors == []


def test_run_data_without_symbols_does_not_subscribe_or_mark_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _load(tmp_path, symbols="")
    world = _World()
    monkeypatch.setattr(qpd_mod, "_default_client", lambda _cfg, handlers: _FakeGatewayClient(world, handlers))

    async def main() -> int:
        stop = asyncio.Event()
        ready: list[bytes] = []
        task = asyncio.get_running_loop().create_task(
            run_data(cfg, resolver=data_secrets(cfg), write_fn=ready.append, stop=stop, tick_s=0.05)
        )
        await _until(lambda: bool(ready), "ready")
        stop.set()
        return await asyncio.wait_for(task, 10)

    assert asyncio.run(main()) == exitcodes.OK and world.sub_calls == 0 and not world.clients
