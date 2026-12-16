"""`SimBrokerPort`: the deterministic `BrokerPort` used by offline simulation and paper trading."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

from qp_broker_sim.exchange import PlacedRef, SimExchange, SimOrder, SimTrade
from qp_broker_sim.session import SessionPort, SimSessionError
from qp_contracts.enums import InstrumentClass, OrderBiz, PriceType
from qp_contracts.model.account import AccountView, LookupScope, OrderLookup, OrderPage, PageReq, TradePage
from qp_contracts.model.caps import BrokerCaps
from qp_contracts.model.common import SessionToken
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
from qp_contracts.ports.broker import BrokerEventSink


class _ViewMixin(SessionPort):
    """Order/trade scans shared by the trading and the observe-all ports (each with its own coordinates)."""

    include_external = False

    def _visible_order(self, o: SimOrder) -> bool:
        return self.include_external or not o.external

    def _visible_trade(self, t: SimTrade) -> bool:
        return self.include_external or not t.order.external

    async def scan_orders(self, *, account_id: str, trading_day: str, page: PageReq) -> OrderPage:
        self._require_session(account_id)
        items = [
            o
            for o in sorted(self._ex.orders.values(), key=lambda x: x.uid)
            if o.account_id == account_id and o.trading_day == trading_day and self._visible_order(o)
        ]
        chunk = items[page.offset : page.offset + page.limit]
        more = page.offset + page.limit < len(items)
        facts = []
        for o in chunk:
            entry, build = o.snaps[self._log_name]
            facts.append(build(self.entry_coord(o.account_id, entry)))
        return OrderPage(
            items=tuple(facts),
            next_offset=page.offset + page.limit if more else None,
            truncated=more,
            obs_us=self._ex.now(),
        )

    async def scan_trades(self, *, account_id: str, trading_day: str, page: PageReq) -> TradePage:
        self._require_session(account_id)
        items = [
            t
            for t in self._ex.trades
            if t.account_id == account_id and t.trading_day == trading_day and self._visible_trade(t)
        ]
        chunk = items[page.offset : page.offset + page.limit]
        more = page.offset + page.limit < len(items)
        facts = tuple(t.build(self.entry_coord(t.account_id, t.entries.get(self._log_name))) for t in chunk)
        return TradePage(
            items=facts,
            next_offset=page.offset + page.limit if more else None,
            truncated=more,
            obs_us=self._ex.now(),
        )

    async def account_view(self, *, account_id: str, max_age_ms: int) -> AccountView:
        self._require_session(account_id)
        return self._ex.account_view(account_id, max_age_ms)

    def _require_session(self, account_id: str) -> None:
        if self.state == "CLOSED":
            raise SimSessionError("E_SESSION_CLOSED", "query requires an authenticated session")
        if account_id not in self._ex.accounts:
            raise SimSessionError("E_UNKNOWN_ACCOUNT", account_id)


class SimBrokerPort(_ViewMixin):
    """Trading identity session: own orders only, session-bound sends, scripted ACK/session faults."""

    def __init__(self, exchange: SimExchange) -> None:
        super().__init__(exchange, domain=exchange.domain, log="broker", observe_all=False)

    @property
    def exchange(self) -> SimExchange:
        return self._ex

    def caps(self, account_id: str) -> BrokerCaps:
        cfg = self._ex.cfg
        return BrokerCaps(
            biz=frozenset({OrderBiz.BUY, OrderBiz.SELL, OrderBiz.COLLATERAL_BUY, OrderBiz.COLLATERAL_SELL}),
            price_types=frozenset({PriceType.LIMIT}),
            markets=frozenset({"SH", "SZ"}),
            instrument_classes=frozenset(InstrumentClass),
            repay_amount_unit_e4=None,
            lookup_by_cid="NATIVE",
            stream_replay=True,
            snapshot_watermark=True,
            debts_observed_at=False,
            empty_list_watermark=True,
            session_bound_send="VERIFIED",
            auth_metadata_before_replay="VERIFIED" if self._ex.epoch is not None else "UNVERIFIED",
            external_order_visibility="PARTIAL",
            orders_per_min=cfg.risk.orders_per_min,
            cancels_per_min=cfg.risk.cancels_per_min,
            cancel_propagation_ms=cfg.cancel_propagation_ms,
        )

    async def open(
        self,
        sink: BrokerEventSink,
        accounts: Sequence[str],
        start: Literal["STORED", "EARLIEST"],
    ) -> None:
        await self._open(sink, accounts, start)

    async def place(self, req: OrderRequest, *, session: SessionToken) -> PlaceOutcome:
        stale = self.check_token(session, require_live=True)
        if stale is not None:
            return stale
        res = self._ex.place(req)
        if isinstance(res, (NotSent, Unknown)):
            return res
        return self._placed(res)

    def _placed(self, ref: PlacedRef) -> Placed:
        return Placed(order=ref.build(self.entry_coord(ref.order.account_id, ref.entry)), duplicate=ref.duplicate)

    async def cancel(self, req: CancelRequest, *, session: SessionToken) -> CancelOutcome:
        stale = self.check_token(session, require_live=False)
        if stale is not None:
            return stale
        res = self._ex.cancel(req.account_id, req.cid, req.cancel_key)
        if isinstance(res, (NotSent, Unknown)):
            return res
        return CancelAck(
            cancel_key=res.cancel_key,
            cancel_uid=res.cancel_uid,
            cancel_state=res.cancel_state,
            order=res.build(self.entry_coord(res.order.account_id, res.entry)),
        )

    async def lookup_order(self, *, account_id: str, cid: str, trading_days: Sequence[str]) -> OrderLookup:
        self._require_session(account_id)
        order = self._ex.find_order(account_id, cid)
        scope = LookupScope(
            trading_days=tuple(trading_days),
            owner=self.domain.identity,
            pages=1,
            truncated=False,
            obs_us=self._ex.now(),
        )
        if order is None or order.trading_day not in trading_days:
            return OrderLookup(status="NOT_FOUND_IN_SCOPE", scope=scope)
        entry, build = order.snaps["broker"]
        return OrderLookup(status="FOUND", order=build(self.entry_coord(account_id, entry)), scope=scope)
