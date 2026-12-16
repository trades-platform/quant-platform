"""Shared simulation kit for broker-sim tests (fixed day, instruments, fees, and a recording sink).

Tests receive this module through the `kit` fixture (importlib import mode forbids sibling imports).
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from types import ModuleType
from typing import Any

import pytest

from qp_broker_sim import (
    SimAccountConfig,
    SimBrokerConfig,
    SimBrokerPort,
    SimClock,
    SimExchange,
    SimMonitorEventPort,
    SimPosition,
)
from qp_contracts.enums import InstrumentClass, OrderBiz
from qp_contracts.model.common import ExecDomain, SessionToken
from qp_contracts.model.facts import BrokerFact, OrderFact, TradeFact
from qp_contracts.model.market import Bar, InstrumentMeta
from qp_contracts.model.order import CancelRequest, OrderRequest
from qp_contracts.rules import FeeComponent, FeeSchedule, at_us

DAY = "20261216"
NEXT_DAY = "20261217"
SYM = "600000.SH"
SYM2 = "000001.SZ"
ACC = "acc_a"
PX = 100_000  # 10.0000
CASH = 10_000_000_000  # 1,000,000.0000
DOMAIN = ExecDomain(broker_id="simbroker", gateway_id="gw-sim", identity="qpx-g1")
FEES = FeeSchedule(
    schedule_id="std",
    components=(
        FeeComponent(name="COMMISSION", side="BOTH", rate_e8=25_000, min_e4=50_000),
        FeeComponent(name="STAMP_DUTY", side="SELL", rate_e8=50_000),
    ),
)


def t(hms: str, day: str = DAY) -> int:
    return at_us(day, hms)


def inst(symbol: str = SYM, *, suspended: bool = False, t0: bool = False) -> InstrumentMeta:
    return InstrumentMeta(
        symbol=symbol,
        exchange="SH" if symbol.endswith(".SH") else "SZ",
        inst_class=InstrumentClass.MAIN,
        tick_e4=100,
        up_limit_e4=110_000,
        down_limit_e4=90_000,
        suspended=suspended,
        lot=100,
        min_buy_qty=100,
        t0=t0,
        source="sim",
    )


def bar(
    start_hms: str,
    minutes: int = 1,
    *,
    symbol: str = SYM,
    o: int = PX,
    h: int = PX + 1000,
    lo: int = PX - 1000,
    c: int = PX,
    volume: int = 10_000,
    complete: bool = True,
    day: str = DAY,
    source: str = "sim",
) -> Bar:
    start = t(start_hms, day)
    return Bar(
        symbol=symbol,
        period=f"{minutes}m",
        bar_start_us=start,
        bar_end_us=start + minutes * 60_000_000,
        open_e4=o,
        high_e4=h,
        low_e4=lo,
        close_e4=c,
        volume=volume,
        amount_e4=volume * c,
        source=source,
        src_gen=0,
        derivation="NATIVE",
        complete=complete,
    )


def cid(n: int) -> str:
    return f"{DAY}:1:{n:06d}"


def buy(n: int, qty: int = 100, px: int = PX, *, symbol: str = SYM, biz: OrderBiz = OrderBiz.BUY) -> OrderRequest:
    return OrderRequest(cid=cid(n), account_id=ACC, biz=biz, symbol=symbol, qty=qty, price_e4=px)


def sell(n: int, qty: int = 100, px: int = PX, *, symbol: str = SYM) -> OrderRequest:
    return OrderRequest(cid=cid(n), account_id=ACC, biz=OrderBiz.SELL, symbol=symbol, qty=qty, price_e4=px)


def cancel_req(n: int, key_n: int | None = None) -> CancelRequest:
    return CancelRequest(cancel_key=f"c:{DAY}:1:{key_n or n:06d}", account_id=ACC, cid=cid(n))


@dataclass
class RecordingSink:
    facts: list[BrokerFact] = field(default_factory=list)
    hook: Callable[[BrokerFact], Awaitable[None]] | None = None

    async def on_fact(self, fact: BrokerFact) -> None:
        self.facts.append(fact)
        if self.hook is not None:
            await self.hook(fact)

    def kinds(self) -> list[str]:
        return [type(f).__name__ for f in self.facts]

    def orders(self, cid_: str | None = None) -> list[OrderFact]:
        return [f for f in self.facts if isinstance(f, OrderFact) and (cid_ is None or f.cid == cid_)]

    def trades(self) -> list[TradeFact]:
        return [f for f in self.facts if isinstance(f, TradeFact)]


@dataclass
class Env:
    clock: SimClock
    ex: SimExchange
    broker: SimBrokerPort
    monitor: SimMonitorEventPort
    sink: RecordingSink
    msink: RecordingSink

    async def open(self) -> None:
        await self.broker.open(self.sink, [ACC], "EARLIEST")
        await self.monitor.subscribe(self.msink, [ACC], "EARLIEST")

    def token(self) -> SessionToken:
        tok = self.broker.current_session()
        assert tok is not None
        return tok

    def pos(self, symbol: str = SYM) -> Any:
        return self.ex.accounts[ACC].positions[symbol]


def make_env(
    *,
    start: str = "09:30:00",
    accounts: tuple[SimAccountConfig, ...] | None = None,
    instruments: dict[str, InstrumentMeta] | None = None,
    **cfg: Any,
) -> Env:
    clock = SimClock(t(start))
    config = SimBrokerConfig(
        domain=DOMAIN,
        monitor_identity="qpm-g1",
        trading_day=DAY,
        accounts=accounts
        or (SimAccountConfig(account_id=ACC, cash_e4=CASH, positions=(SimPosition(SYM, 1000, 1000),)),),
        instruments=instruments or {SYM: inst(SYM), SYM2: inst(SYM2)},
        fees=FEES,
        **cfg,
    )
    ex = SimExchange(config, clock)
    broker = SimBrokerPort(ex)
    monitor = SimMonitorEventPort(ex)
    clock.add_pump(broker.drain)
    clock.add_pump(monitor.drain)
    return Env(clock, ex, broker, monitor, RecordingSink(), RecordingSink())


def run(coro: Coroutine[Any, Any, None]) -> None:
    asyncio.run(coro)


@pytest.fixture
def kit() -> ModuleType:
    return sys.modules[__name__]
