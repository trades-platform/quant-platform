"""Read-only MonitorEventPort and MonitorSink protocols (doc/02 §6.3; no place/cancel)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal, Protocol

from qp_contracts.ids import AccountId, TradingDay
from qp_contracts.model.account import AccountView, OrderPage, PageReq, TradePage
from qp_contracts.model.caps import Visibility
from qp_contracts.model.common import ExecDomain
from qp_contracts.model.facts import BrokerFact


class MonitorSink(Protocol):
    async def on_fact(self, fact: BrokerFact) -> None: ...


class MonitorEventPort(Protocol):
    """Read-only observe_all reconciliation port consumed by qp_monitor."""

    domain: ExecDomain

    def visibility(self) -> Visibility: ...

    async def subscribe(
        self,
        sink: MonitorSink,
        accounts: Sequence[AccountId],
        start: Literal["STORED", "EARLIEST"],
    ) -> None: ...

    async def scan_orders(
        self,
        *,
        account_id: AccountId,
        trading_day: TradingDay,
        page: PageReq,
    ) -> OrderPage: ...

    async def scan_trades(
        self,
        *,
        account_id: AccountId,
        trading_day: TradingDay,
        page: PageReq,
    ) -> TradePage: ...

    async def account_view(
        self,
        *,
        account_id: AccountId,
        max_age_ms: int,
    ) -> AccountView: ...

    async def close(self) -> None: ...
