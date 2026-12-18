"""Fixtures for qp-exec runtime assembly tests.

Real sim broker + journal, scripted strategy-host child, sim-time driver.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import msgspec
import pytest

from qp_broker_sim import (
    SimAccountConfig,
    SimBrokerConfig,
    SimBrokerPort,
    SimClock,
    SimDataset,
    SimExchange,
    SimMarketDataSource,
)
from qp_contracts.enums import AccountType, CancelState, InstrumentClass, OrderBiz, OrderState, StateSource
from qp_contracts.model.account import OrderPage, PageReq, TradePage
from qp_contracts.model.common import ExecDomain as ContractDomain
from qp_contracts.model.common import StreamCoord
from qp_contracts.model.facts import OrderFact, OwnOrderKey, TradeFact, TradeKey
from qp_contracts.model.market import InstrumentMeta, Quote, TradingCalendar
from qp_contracts.model.target import (
    BookConfig,
    DirectLimitParams,
    ExecProfile,
    ProfileBounds,
    RouteEntry,
    UniverseConfig,
)
from qp_contracts.money import E4, E8
from qp_contracts.rules import FeeComponent, FeeSchedule, at_us
from qp_exec.app import AccountSpec, AlertConfig, ExecRuntime, ExecRuntimeConfig, LaunchSpec, RuntimePorts, TimingConfig
from qp_exec.ctl import book_config_body
from qp_exec.journal import initialize_database, strategies
from qp_exec.journal.model import ExecDomain, JournalIdentity
from qp_exec.link import LinkHubConfig, SpawnRegistration

DAY = "20260401"
SYM = "600519.SH"
CAP = 500_000 * E4
FEE = FeeSchedule(
    schedule_id="cn_a",
    components=(FeeComponent(name="COMMISSION", side="BOTH", rate_e8=25_000, min_e4=5 * E4),),
)
META = InstrumentMeta(
    symbol=SYM,
    exchange="SH",
    inst_class=InstrumentClass.MAIN,
    tick_e4=100,
    up_limit_e4=110_000,
    down_limit_e4=90_000,
    suspended=False,
    lot=100,
    t0=False,
    source="sim",
)
J_DOMAIN = ExecDomain("sim", "gw1", "qpx-g1")

CHILD = r"""
import os, sys
from qp_contracts.link.connection import Established, InitReceived, LinkConfig, LinkConnection, MessageReceived
from qp_contracts.link.messages import Hello, HostHeartbeat, ServerHeartbeat
from qp_contracts.enums import HostState
from qp_contracts.model.target import StrategyTarget, TargetAck, TargetLeg

mode, out_path = sys.argv[1], sys.argv[2]
conn = LinkConnection("host", now_us=0, config=LinkConfig(hb_timeout_ms=3_600_000))
init = welcome = None
sent = False
while conn.state != "CLOSED":
    data = os.read(0, 65536)
    if not data:
        break
    for ev in conn.receive_data(data, now_us=0):
        if isinstance(ev, InitReceived):
            init = ev.init
            conn.send_hello(Hello(strategy_id=init.strategy_id, book=init.book, run_id=init.run_id,
                                  generation=init.generation, spec_hash=init.spec_hash, host_ver="t"), now_us=0)
        elif isinstance(ev, Established):
            welcome = ev.welcome
            if mode == "crash":
                os.write(1, conn.data_to_send())
                os._exit(3)
        elif isinstance(ev, MessageReceived) and isinstance(ev.payload, ServerHeartbeat):
            conn.send(HostHeartbeat(state=HostState.READY, loop_lag_ms=0, data_lag_ms=0), now_us=0)
            if mode == "trade" and not sent:
                sent = True
                conn.send(StrategyTarget(strategy_id=init.strategy_id, book=init.book, generation=init.generation,
                                         target_id=welcome.book.last_target_id + 1, mode="FULL",
                                         legs=(TargetLeg(symbol="600519.SH", qty=200, limit_px_e4=100_000),),
                                         asof_us=ev.payload.server_us, ttl_ms=60_000), now_us=0, frame_id=1)
        elif isinstance(ev, MessageReceived) and isinstance(ev.payload, TargetAck):
            with open(out_path, "a") as fh:
                fh.write(ev.payload.status + "\n")
    out = conn.data_to_send()
    if out:
        os.write(1, out)
"""


def quote(ts_us: int, px: int = 100_000) -> Quote:
    return Quote(
        symbol=SYM,
        exch_ts_ms=ts_us // 1000,
        recv_us=ts_us,
        last_e4=px,
        bid_px_e4=(px,),
        ask_px_e4=(px + 100,),
        source="sim",
        src_gen=0,
    )


def book_config(accounts: tuple[str, ...] = ("a1",)) -> BookConfig:
    shares = [E8 // len(accounts)] * len(accounts)
    shares[0] += E8 - sum(shares)
    return BookConfig(
        book="main",
        capital_e4=CAP,
        routes=tuple(
            RouteEntry(account_id=a, share_e8=s, allocation_e4=CAP) for a, s in zip(accounts, shares, strict=True)
        ),
        universe=UniverseConfig(),
        enabled_biz=(OrderBiz.BUY, OrderBiz.SELL),
        exec_default=ExecProfile(name="dl", params=DirectLimitParams(price_anchor="LIMIT")),
        exec_allowed={"dl": ProfileBounds(algo="DirectLimit")},
        max_gross_e4=CAP,
        max_name_e4=CAP,
        max_daily_buy_e4=CAP,
        max_orders_per_min=60,
        max_open_orders=20,
        max_cancels_per_min=60,
        max_signal_age_ms=30_000,
        max_ttl_ms=120_000,
    )


class BrokerProxy:
    """Wraps the sim port: `offline` hides the session, `ghost_open` injects a live own order into scans and
    `bulk_terminal` appends that many broker-terminal own orders and trades, paged exactly like the sim
    (`truncated=True` with a `next_offset` on every non-final page)."""

    def __init__(self, inner: SimBrokerPort) -> None:
        self.inner = inner
        self.offline = False
        self.ghost_open = False
        self.bulk_terminal = 0
        self.scan_pages = 0

    def _coord(self, account_id: str) -> StreamCoord:
        sess = self.inner.current_session(require_live=False)
        gen = sess.session_gen if sess else "1:1"
        return StreamCoord(
            domain=self.inner.domain, session_gen=gen, account_id=account_id, epoch=None, segment=0, seq=0
        )

    def _bulk_orders(self, account_id: str, day: str) -> list[OrderFact]:
        dom = self.inner.domain
        return [
            OrderFact(
                coord=self._coord(account_id),
                order_key=OwnOrderKey(domain=dom, account_id=account_id, cid=f"{day}:8:{i:06d}"),
                owner=dom.identity,
                version=2,
                state=OrderState.CANCELLED,
                state_source=StateSource.BROKER,
                filled_qty=0,
                filled_amount_e4=0,
                cancel_state=CancelState.DONE,
            )
            for i in range(1, self.bulk_terminal + 1)
        ]

    def _bulk_trades(self, account_id: str, day: str) -> list[TradeFact]:
        dom = self.inner.domain
        return [
            TradeFact(
                coord=self._coord(account_id),
                trade_key=TradeKey(
                    domain=dom,
                    account_id=account_id,
                    trading_day=day,
                    exchange="SH",
                    broker_trade_id=f"T{i}",
                    broker_order_id=f"O{i}",
                ),
                order_key=OwnOrderKey(domain=dom, account_id=account_id, cid=f"{day}:8:{i:06d}"),
                owner=dom.identity,
                symbol=SYM,
                price_e4=100_000,
                qty=100,
                amount_e4=100_000 * 100,
                trade_us=1,
            )
            for i in range(1, self.bulk_terminal + 1)
        ]

    @staticmethod
    def _slice(items: list[Any], page: PageReq) -> tuple[tuple[Any, ...], int | None, bool]:
        more = page.offset + page.limit < len(items)
        nxt = page.offset + page.limit if more else None
        return tuple(items[page.offset : page.offset + page.limit]), nxt, more

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def current_session(self, *, require_live: bool = True) -> Any:
        return None if self.offline else self.inner.current_session(require_live=require_live)

    async def scan_orders(self, *, account_id: str, trading_day: str, page: PageReq) -> OrderPage:
        self.scan_pages += 1
        if self.bulk_terminal:
            everything = await self.inner.scan_orders(
                account_id=account_id, trading_day=trading_day, page=PageReq(offset=0, limit=1_000_000)
            )
            items, nxt, more = self._slice([*everything.items, *self._bulk_orders(account_id, trading_day)], page)
            return OrderPage(items=items, next_offset=nxt, truncated=more)
        got = await self.inner.scan_orders(account_id=account_id, trading_day=trading_day, page=page)
        if not self.ghost_open or page.offset != 0:
            return got
        dom = self.inner.domain
        sess = self.inner.current_session(require_live=False)
        ghost = OrderFact(
            coord=StreamCoord(
                domain=dom,
                session_gen=sess.session_gen if sess else "1:1",
                account_id=account_id,
                epoch=None,
                segment=0,
                seq=0,
            ),
            order_key=OwnOrderKey(domain=dom, account_id=account_id, cid=f"{trading_day}:9:000001"),
            owner=dom.identity,
            version=1,
            state=OrderState.ACCEPTED,
            state_source=StateSource.BROKER,
            filled_qty=0,
            filled_amount_e4=0,
            cancel_state=CancelState.NONE,
        )
        return msgspec.structs.replace(got, items=(*got.items, ghost))

    async def scan_trades(self, *, account_id: str, trading_day: str, page: PageReq) -> TradePage:
        if not self.bulk_terminal:
            return await self.inner.scan_trades(account_id=account_id, trading_day=trading_day, page=page)
        everything = await self.inner.scan_trades(
            account_id=account_id, trading_day=trading_day, page=PageReq(offset=0, limit=1_000_000)
        )
        items, nxt, more = self._slice([*everything.items, *self._bulk_trades(account_id, trading_day)], page)
        return TradePage(items=items, next_offset=nxt, truncated=more)


@dataclass
class PyLauncher:
    script: Path
    mode: str
    out: Path

    def launch_spec(self, reg: SpawnRegistration) -> LaunchSpec:
        return LaunchSpec(
            argv=(sys.executable, str(self.script), self.mode, str(self.out)),
            crash_log=self.out.with_suffix(".crash.log"),
        )


@dataclass
class Stack:
    tmp: Path
    clk: SimClock
    ex: SimExchange
    port: SimBrokerPort
    proxy: BrokerProxy
    runtime: ExecRuntime
    config: ExecRuntimeConfig
    alerts: list[bytes] = field(default_factory=list)
    _driver: asyncio.Task[None] | None = None

    def start_driver(self, step_us: int = 50_000) -> None:
        async def drive() -> None:
            while True:
                await self.clk.run_until(self.clk.now_us() + step_us)
                if self.runtime.started:
                    await self.runtime.c.ref.on_quote(quote(self.clk.now_us()))
                await asyncio.sleep(0.005)

        self._driver = asyncio.get_running_loop().create_task(drive())

    async def stop_driver(self) -> None:
        if self._driver is not None:
            self._driver.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._driver
            self._driver = None

    def deploy_and_activate(self, strategy_id: str = "s1", accounts: tuple[str, ...] = ("a1",)) -> BookConfig:
        """Register + activate generation 1 directly through the journal (no ctl round trip)."""
        cfg = book_config(accounts)
        j = self.runtime.journal
        with j.transaction() as uow:
            strategies.ensure_strategy(uow, strategy_id)
            ph = strategies.put_blob(uow, "PARAMS", "{}")
            bh = strategies.put_blob(uow, "BOOK_CONFIG", book_config_body(cfg))
            spec = strategies.GenerationSpec("demo:Strategy", "a" * 64, "e" * 64, ph, bh)
            strategies.register_generation(uow, strategy_id, spec, None)
            caps = {a: CAP for a in accounts}
            strategies.activate_generation(uow, strategies.ActivationRequest(strategy_id, 1, None, None, caps))
        self.runtime.c.ops.seed_book_cash(strategy_id, 1)
        return cfg

    def register_generation(self, cfg: BookConfig, strategy_id: str = "s1") -> int:
        j = self.runtime.journal
        with j.transaction() as uow:
            ph = strategies.put_blob(uow, "PARAMS", "{}")
            bh = strategies.put_blob(uow, "BOOK_CONFIG", book_config_body(cfg))
            spec = strategies.GenerationSpec("demo:Strategy", "b" * 64, "e" * 64, ph, bh)
            latest = strategies.latest_generation(uow.conn, strategy_id)
            return strategies.register_generation(uow, strategy_id, spec, latest)


StackFactory = Callable[..., Stack]


@pytest.fixture
def stack_factory(tmp_path: Path) -> Iterator[StackFactory]:
    def make(
        *,
        accounts: tuple[str, ...] = ("a1",),
        mode: str | None = None,
        webhook: bool = False,
        init_db: bool = True,
        boot_seq: int = 1,
        gateway: str = "gw1",
        cap: int = CAP,
    ) -> Stack:
        t0 = at_us(DAY, "09:30:00")
        clk = SimClock(t0)
        cfg = SimBrokerConfig(
            domain=ContractDomain(broker_id="sim", gateway_id=gateway, identity="qpx-g1"),
            monitor_identity="qpm-g1",
            trading_day=DAY,
            accounts=tuple(SimAccountConfig(a, CAP, AccountType.STOCK) for a in accounts),
            instruments={SYM: META},
            fees=FEE,
            max_participation_bp=1000,
            cancel_propagation_ms=1900,
            exec_period="1m",
            boot_seq=boot_seq,
        )
        ex = SimExchange(cfg, clk)
        port = SimBrokerPort(ex)
        clk.add_pump(port.drain)
        ds = SimDataset(calendar=TradingCalendar(market="CN_A", days=(DAY,)), instruments={SYM: META})
        ref_src = SimMarketDataSource(ds, clk, roles=frozenset({"REFERENCE"}))
        db = tmp_path / "exec.db"
        if init_db and not db.exists():
            initialize_database(db, JournalIdentity(J_DOMAIN), DAY)
        script = tmp_path / "child.py"
        script.write_text(CHILD, encoding="utf-8")
        launcher = PyLauncher(script, mode, tmp_path / "acks.txt") if mode is not None else None
        runtime_cfg = ExecRuntimeConfig(
            env="sim",
            execution_group="g1",
            db_path=db,
            run_dir=tmp_path / "run",
            domain=J_DOMAIN,
            trading_day=DAY,
            fee_schedule=FEE,
            accounts=tuple(AccountSpec(a, AccountType.STOCK, "E1", cap) for a in accounts),
            refuse_outer_job=False,  # sim, as qp_cli derives it; CI runners (e.g. GitHub Windows) sit in a Job
            link=LinkHubConfig(hb_interval_ms=1000, hb_timeout_ms=600_000, hello_timeout_ms=600_000, tick_ms=10),
            alerts=AlertConfig(webhook_url="http://127.0.0.1:9/hook" if webhook else None),
            timing=TimingConfig(
                pump_tick_ms=5,
                drain_poll_ms=20,
                verify_timeout_ms=600_000,
                spawn_timeout_ms=30_000,
                stop_grace_ms=2_000,
                status_sample_ms=50,
                cash_refresh_ms=200,
            ),
        )
        alerts: list[bytes] = []
        proxy = BrokerProxy(port)

        def transport(url: str, body: bytes, timeout_s: float) -> None:
            alerts.append(body)

        rt = ExecRuntime(
            runtime_cfg,
            RuntimePorts(
                broker_factory=lambda boot: proxy,  # type: ignore[arg-type,return-value]
                reference=ref_src,
                launcher=launcher,
                alert_transport=transport,
                broker_start="EARLIEST",
            ),
            clock=clk.now_us,
        )
        return Stack(tmp_path, clk, ex, port, proxy, rt, runtime_cfg, alerts)

    yield make
