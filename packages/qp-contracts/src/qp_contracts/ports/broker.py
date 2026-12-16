"""BrokerPort and BrokerEventSink protocols (doc/02 §6.2)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal, Protocol

from qp_contracts.ids import AccountId, ClientKey, TradingDay
from qp_contracts.model.account import AccountView, OrderLookup, OrderPage, PageReq, StreamPage, TradePage
from qp_contracts.model.caps import BrokerCaps
from qp_contracts.model.common import ExecDomain, SessionToken
from qp_contracts.model.facts import (
    BrokerFact,
    CancelResultFact,
    OrderFact,
    ReadinessFact,
    ReplayDoneFact,
    ResyncFact,
    SessionFact,
    TradeFact,
)
from qp_contracts.model.order import (
    CancelAck,
    CancelOutcome,
    CancelRequest,
    NotSent,
    OrderRequest,
    Placed,
    PlaceOutcome,
    Unknown,
)

__all__ = [
    "AccountView",
    "BrokerCaps",
    "BrokerEventSink",
    "BrokerFact",
    "BrokerPort",
    "CancelAck",
    "CancelOutcome",
    "CancelResultFact",
    "NotSent",
    "OrderFact",
    "OrderLookup",
    "OrderPage",
    "PageReq",
    "PlaceOutcome",
    "Placed",
    "ReadinessFact",
    "ReplayDoneFact",
    "ResyncFact",
    "SessionFact",
    "StreamPage",
    "TradeFact",
    "TradePage",
    "Unknown",
]


class BrokerEventSink(Protocol):
    async def on_fact(self, fact: BrokerFact) -> None: ...


class BrokerPort(Protocol):
    """Trading port consumed exclusively by qp_exec (L2)."""

    domain: ExecDomain

    def caps(self, account_id: AccountId) -> BrokerCaps: ...

    async def open(
        self,
        sink: BrokerEventSink,
        accounts: Sequence[AccountId],
        start: Literal["STORED", "EARLIEST"],
    ) -> None: ...

    def current_session(self, *, require_live: bool = True) -> SessionToken | None: ...

    async def place(self, req: OrderRequest, *, session: SessionToken) -> PlaceOutcome: ...

    async def cancel(self, req: CancelRequest, *, session: SessionToken) -> CancelOutcome: ...

    async def lookup_order(
        self,
        *,
        account_id: AccountId,
        cid: ClientKey,
        trading_days: Sequence[TradingDay],
    ) -> OrderLookup: ...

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

    async def read_stream(
        self,
        *,
        account_id: AccountId,
        after_seq: int,
        limit: int,
    ) -> StreamPage: ...

    async def account_view(
        self,
        *,
        account_id: AccountId,
        max_age_ms: int,
    ) -> AccountView: ...

    async def close(self) -> None: ...
