"""Shared simulated counter behind `SimBrokerPort` and `SimMonitorEventPort`.

One `SimExchange` holds the authoritative account, order and trade state and two per-account fact logs: the
`qpx` (trading identity) log and the independent `qpm` (observe-all) log. Ports only re-coordinate log entries
for their own session; they never mutate counter state except through `place`/`cancel`.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial
from typing import Literal

from qp_broker_sim.clock import Phase, SimClock, TieBreak
from qp_broker_sim.config import SimBrokerConfig
from qp_broker_sim.risk import GatewayRisk, RiskContext
from qp_contracts.enums import (
    AccountType,
    CancelState,
    OrderBiz,
    OrderState,
    PriceType,
    Side,
    StateSource,
)
from qp_contracts.model.account import AccountView, AssetView, DebtView, PositionView
from qp_contracts.model.common import ExecDomain, Observed, StreamCoord
from qp_contracts.model.facts import (
    BrokerFact,
    CancelResultFact,
    ExtOrderKey,
    OrderFact,
    OrderKey,
    OwnOrderKey,
    TradeFact,
    TradeKey,
)
from qp_contracts.model.market import Bar, InstrumentMeta
from qp_contracts.model.order import NotSent, OrderRequest, Unknown
from qp_contracts.money import E8, ceil_to_cent_e4, notional_e4
from qp_contracts.rules import biz_side, check_buy_qty, check_order_request, check_sell_qty, lot_rule

SRC_GATEWAY = "sim_gateway"
SRC_SDK = "sim_sdk"

AckFault = Literal["persisted", "lost"]
EpochMode = Literal["same", "changed", "null"]
LogName = Literal["broker", "monitor"]

FactBuilder = Callable[[StreamCoord], BrokerFact]
OrderBuilder = Callable[[StreamCoord], OrderFact]
TradeBuilder = Callable[[StreamCoord], TradeFact]

_STOCK_BIZ = frozenset({OrderBiz.BUY, OrderBiz.SELL})
_CREDIT_BIZ = frozenset({OrderBiz.COLLATERAL_BUY, OrderBiz.COLLATERAL_SELL})
_OPEN_STATES = frozenset({OrderState.SUBMITTED, OrderState.ACCEPTED, OrderState.PARTIALLY_FILLED})

# Same-instant MATCH-phase ranks: broker accept < bar matching < cancel effect < delayed trade report.
RANK_ACCEPT = (0, 0, "")
RANK_MATCH = (1, 0, "")
RANK_CANCEL = (2, 0, "")
RANK_LATE_REPORT = (3, 0, "")


@dataclass(frozen=True)
class LogEntry:
    seq: int
    epoch: str | None
    segment: int
    build: FactBuilder


EntryListener = Callable[[str, LogEntry], None]


class FactLog:
    """Append-only per-account stream; `seq` is 1-based and dense."""

    def __init__(self, account_id: str) -> None:
        self.account_id = account_id
        self.entries: list[LogEntry] = []
        self.listeners: list[EntryListener] = []

    @property
    def last_seq(self) -> int:
        return len(self.entries)

    def append(self, epoch: str | None, segment: int, build: FactBuilder) -> LogEntry:
        entry = LogEntry(len(self.entries) + 1, epoch, segment, build)
        self.entries.append(entry)
        for listener in tuple(self.listeners):
            listener(self.account_id, entry)
        return entry

    def after(self, seq: int) -> list[LogEntry]:
        return self.entries[max(0, seq) :]


@dataclass
class SimOrder:
    uid: int
    trading_day: str
    account_id: str
    order_key: OrderKey
    cid: str | None
    owner: str
    external: bool
    biz: OrderBiz
    side: Side
    symbol: str
    qty: int
    price_type: PriceType
    price_e4: int
    placed_us: int
    eligible_from_us: int
    version: int = 1
    state: OrderState = OrderState.SUBMITTED
    state_source: StateSource = StateSource.GATEWAY
    filled_qty: int = 0
    filled_amount_e4: int = 0
    fee_e4: int = 0
    cancel_state: CancelState = CancelState.NONE
    reject_code: str | None = None
    broker_order_id: str | None = None
    updated_us: int = 0
    reserved_cash_e4: int = 0
    frozen_qty: int = 0
    cancel_uid: int | None = None
    cancel_key: str | None = None
    snaps: dict[LogName, tuple[LogEntry | None, OrderBuilder]] = field(default_factory=dict)

    @property
    def remaining(self) -> int:
        return self.qty - self.filled_qty

    @property
    def is_open(self) -> bool:
        return self.state in _OPEN_STATES


@dataclass
class SimTrade:
    uid: int
    trading_day: str
    account_id: str
    order: SimOrder
    qty: int
    price_e4: int
    amount_e4: int
    fee_e4: int
    trade_us: int
    build: TradeBuilder
    entries: dict[LogName, LogEntry] = field(default_factory=dict)


@dataclass(frozen=True)
class PlacedRef:
    order: SimOrder
    entry: LogEntry | None
    build: OrderBuilder
    duplicate: bool


@dataclass(frozen=True)
class CancelRef:
    cancel_key: str
    cancel_uid: int
    cancel_state: CancelState
    order: SimOrder
    entry: LogEntry | None
    build: OrderBuilder


PlaceResult = PlacedRef | NotSent | Unknown
CancelResultT = CancelRef | NotSent | Unknown


@dataclass
class _Pos:
    total: int
    available: int
    frozen: int = 0
    today: int = 0
    cost_price_e4: int = 0


@dataclass
class _Account:
    account_id: str
    account_type: AccountType
    cash_e4: int
    positions: dict[str, _Pos]
    maintenance_ratio_bp: int | None
    debts: list[DebtView] = field(default_factory=list)
    day_buy_filled_e4: int = 0


@dataclass
class FaultPlan:
    """Scripted, consumable faults (each queued outcome applies to exactly one subsequent request)."""

    place_ack: deque[AckFault] = field(default_factory=deque)
    cancel_ack: deque[AckFault] = field(default_factory=deque)
    trade_report_delay_us: int = 0
    account_obs_us: int | None = None


class SimExchange:
    def __init__(self, cfg: SimBrokerConfig, clock: SimClock) -> None:
        self.cfg = cfg
        self.clock = clock
        self.domain = cfg.domain
        self.monitor_domain = ExecDomain(
            broker_id=cfg.domain.broker_id, gateway_id=cfg.domain.gateway_id, identity=cfg.monitor_identity
        )
        self.trading_day = cfg.trading_day
        self.epoch: str | None = cfg.epoch
        self.segment = 0
        self._epoch_n = 1
        self.accounts: dict[str, _Account] = {
            a.account_id: _Account(
                account_id=a.account_id,
                account_type=a.account_type,
                cash_e4=a.cash_e4,
                positions={
                    p.symbol: _Pos(p.total_qty, p.available_qty, cost_price_e4=p.cost_price_e4) for p in a.positions
                },
                maintenance_ratio_bp=a.maintenance_ratio_bp,
            )
            for a in cfg.accounts
        }
        self.logs: dict[LogName, dict[str, FactLog]] = {
            "broker": {a: FactLog(a) for a in self.accounts},
            "monitor": {a: FactLog(a) for a in self.accounts},
        }
        self.risk = GatewayRisk(cfg.risk, clock.now_us())
        self.faults = FaultPlan()
        self.orders: dict[int, SimOrder] = {}
        self.trades: list[SimTrade] = []
        self.suspended: set[str] = set()
        self.gaps: list[tuple[str, int, int]] = []
        self.last_px: dict[str, int] = {}
        self._by_cid: dict[tuple[str, str], SimOrder] = {}
        self._cancel_keys: dict[tuple[str, str], CancelRef] = {}
        self._pools: dict[tuple[str, int, int], int] = {}
        self._uid = 0
        self._trade_n = 0
        self._cancel_n = 0
        self.state_ver = 0

    # ------------------------------------------------------------------ helpers

    def now(self) -> int:
        return self.clock.now_us()

    def next_state_ver(self) -> int:
        self.state_ver += 1
        return self.state_ver

    def set_epoch(self, mode: EpochMode) -> None:
        """Server-side sequence epoch transition observed by the next (re)authentication."""
        if mode == "same":
            return
        self.segment += 1
        if mode == "changed":
            self._epoch_n += 1
            self.epoch = f"e{self._epoch_n}"
        else:
            self.epoch = None

    def instrument(self, symbol: str) -> InstrumentMeta | None:
        return self.cfg.instruments.get(symbol)

    def is_suspended(self, symbol: str) -> bool:
        inst = self.instrument(symbol)
        return symbol in self.suspended or bool(inst is not None and inst.suspended)

    def in_gap(self, symbol: str, start_us: int, end_us: int) -> bool:
        return any(s == symbol and gs < end_us and start_us < ge for s, gs, ge in self.gaps)

    def fee_total_e4(self, side: Side, amount_e4: int) -> int:
        """Ceiling-rounded fee for one order's cumulative notional (equals `fee_upper_bound_e4(n_orders=1)`)."""
        total = 0
        side_s = "BUY" if side is Side.BUY else "SELL"
        for comp in self.cfg.fees.components:
            if comp.side not in ("BOTH", side_s):
                continue
            total += max(comp.min_e4, ceil_to_cent_e4(amount_e4 * comp.rate_e8, E8))
        return total

    def _open_orders(self, account_id: str) -> list[SimOrder]:
        return [o for o in self.orders.values() if o.account_id == account_id and o.is_open]

    def available_cash_e4(self, account_id: str) -> int:
        acct = self.accounts[account_id]
        return acct.cash_e4 - sum(o.reserved_cash_e4 for o in self._open_orders(account_id))

    def find_order(self, account_id: str, cid: str) -> SimOrder | None:
        return self._by_cid.get((account_id, cid))

    # ------------------------------------------------------------------ fact emission

    def _order_builder(self, o: SimOrder) -> OrderBuilder:
        order_key, cid, owner, version, state = o.order_key, o.cid, o.owner, o.version, o.state
        state_source, filled_qty, filled_amount, cancel_state = (
            o.state_source,
            o.filled_qty,
            o.filled_amount_e4,
            o.cancel_state,
        )
        reject_code, symbol, biz, side, qty = o.reject_code, o.symbol, o.biz, o.side, o.qty
        price_type, price_e4, broker_order_id, updated_us = o.price_type, o.price_e4, o.broker_order_id, o.updated_us
        avg = filled_amount // filled_qty if filled_qty else None

        def build(coord: StreamCoord) -> OrderFact:
            return OrderFact(
                coord=coord,
                order_key=order_key,
                cid=cid,
                owner=owner,
                version=version,
                state=state,
                state_source=state_source,
                filled_qty=filled_qty,
                filled_amount_e4=filled_amount,
                cancel_state=cancel_state,
                reject_code=reject_code,
                symbol=symbol,
                biz=biz,
                side=side,
                qty=qty,
                price_type=price_type,
                price_e4=price_e4,
                avg_price_e4=avg,
                broker_order_id=broker_order_id,
                updated_us=updated_us,
            )

        return build

    def _append(self, name: LogName, account_id: str, build: FactBuilder) -> LogEntry:
        return self.logs[name][account_id].append(self.epoch, self.segment, build)

    def emit_order(self, o: SimOrder) -> LogEntry | None:
        build = self._order_builder(o)
        broker_entry: LogEntry | None = None
        if not o.external:
            broker_entry = self._append("broker", o.account_id, build)
            o.snaps["broker"] = (broker_entry, build)
        o.snaps["monitor"] = (self._append("monitor", o.account_id, build), build)
        return broker_entry

    def _emit_trade(self, t: SimTrade) -> None:
        if t.order.external:
            return
        t.entries["broker"] = self._append("broker", t.account_id, t.build)
        t.entries["monitor"] = self._append("monitor", t.account_id, t.build)

    def _emit_cancel_result(self, o: SimOrder, *, accepted: bool, state: CancelState, reason: str | None) -> None:
        cancel_uid, cancel_key, cid, owner = o.cancel_uid or 0, o.cancel_key, o.cid, o.owner

        def build(coord: StreamCoord) -> CancelResultFact:
            return CancelResultFact(
                coord=coord,
                cancel_uid=cancel_uid,
                cancel_key=cancel_key,
                cid=cid,
                owner=owner,
                accepted=accepted,
                cancel_state=state,
                reason_code=reason,
            )

        self._append("broker", o.account_id, build)
        self._append("monitor", o.account_id, build)

    def append_monitor_only(self, account_id: str, build: FactBuilder) -> LogEntry:
        return self._append("monitor", account_id, build)

    # ------------------------------------------------------------------ place / accept

    def _risk_context(self, account_id: str) -> RiskContext:
        acct = self.accounts[account_id]
        opens = self._open_orders(account_id)
        open_buy = sum(notional_e4(o.price_e4, o.remaining) for o in opens if o.side is Side.BUY)
        long_mv = sum(p.total * self.last_px.get(sym, 0) for sym, p in acct.positions.items())
        return RiskContext(
            open_orders=len(opens),
            day_buy_e4=acct.day_buy_filled_e4 + open_buy,
            gross_exposure_e4=long_mv + open_buy,
            maintenance_ratio_bp=acct.maintenance_ratio_bp,
        )

    def place(self, req: OrderRequest) -> PlaceResult:
        owner = self.domain.identity
        if req.account_id not in self.accounts:
            return NotSent(source=SRC_GATEWAY, phase="validate", code="E_UNKNOWN_ACCOUNT", retryable=False)
        dup = self._by_cid.get((req.account_id, req.cid))
        if dup is not None:
            entry, build = dup.snaps["broker"]
            return PlacedRef(dup, entry, build, duplicate=True)
        err = check_order_request(req, repay_amount_unit_e4=None)
        if err is not None:
            return NotSent(source=SRC_GATEWAY, phase="validate", code=err.code, retryable=False)
        if req.price_type is not PriceType.LIMIT or req.price_e4 is None:
            return NotSent(source=SRC_GATEWAY, phase="validate", code="E_UNSUPPORTED_PRICE_TYPE", retryable=False)
        if req.symbol is None or req.qty is None:
            return NotSent(source=SRC_GATEWAY, phase="validate", code="E_UNSUPPORTED", retryable=False)
        now = self.now()
        code = self.risk.pre_send(now, req.account_id, owner)
        if code is not None:
            return NotSent(source=SRC_GATEWAY, phase="risk", code=code, retryable=True)
        ack_fault = self.faults.place_ack.popleft() if self.faults.place_ack else None
        if ack_fault == "lost":
            return Unknown(source=SRC_SDK, phase="ack", code="E_ACK_TIMEOUT")
        self._uid += 1
        order = SimOrder(
            uid=self._uid,
            trading_day=self.trading_day,
            account_id=req.account_id,
            order_key=OwnOrderKey(domain=self.domain, account_id=req.account_id, cid=req.cid),
            cid=req.cid,
            owner=owner,
            external=False,
            biz=req.biz,
            side=biz_side(req.biz),
            symbol=req.symbol,
            qty=req.qty,
            price_type=req.price_type,
            price_e4=req.price_e4,
            placed_us=now,
            eligible_from_us=now + self.cfg.order_latency_us,
            updated_us=now,
        )
        rejected = self.risk.evaluate(
            biz=req.biz,
            symbol=req.symbol,
            qty=req.qty,
            price_e4=req.price_e4,
            inst=self.instrument(req.symbol),
            ctx=self._risk_context(req.account_id),
        )
        if rejected is not None:
            order.state = OrderState.REJECTED
            order.reject_code = rejected
        self.orders[order.uid] = order
        self._by_cid[(req.account_id, req.cid)] = order
        entry = self.emit_order(order)
        build = order.snaps["broker"][1]
        if rejected is None:
            if self.cfg.order_latency_us == 0:
                self._accept(order)
            else:
                self.clock.schedule(
                    order.eligible_from_us,
                    Phase.MATCH,
                    self._action(lambda: self._accept(order)),
                    label=f"accept {order.cid}",
                    tie=TieBreak(order.account_id, "", "", order.symbol, order.cid or ""),
                    rank=RANK_ACCEPT,
                )
        if ack_fault == "persisted":
            return Unknown(source=SRC_SDK, phase="ack", code="E_ACK_TIMEOUT")
        return PlacedRef(order, entry, build, duplicate=False)

    @staticmethod
    def _action(fn: Callable[[], object]) -> Callable[[], Awaitable[None]]:
        async def run() -> None:
            fn()

        return run

    def _counter_reject(self, o: SimOrder) -> str | None:
        acct = self.accounts[o.account_id]
        allowed = _STOCK_BIZ if acct.account_type is AccountType.STOCK else _CREDIT_BIZ
        if o.biz not in allowed:
            return "E_UNSUPPORTED_BIZ"
        inst = self.instrument(o.symbol)
        if inst is None:
            return "E_UNKNOWN_SYMBOL"
        if self.is_suspended(o.symbol):
            return "E_SUSPENDED"
        if o.side is Side.BUY:
            if check_buy_qty(inst.inst_class, o.qty) is not None:
                return "E_LOT"
            need = notional_e4(o.price_e4, o.qty) + self.fee_total_e4(Side.BUY, notional_e4(o.price_e4, o.qty))
            if need > self.available_cash_e4(o.account_id):
                return "E_CASH"
            return None
        pos = acct.positions.get(o.symbol)
        available = pos.available if pos is not None else 0
        if o.qty > available:
            return "E_SELLABLE"
        if check_sell_qty(inst.inst_class, o.qty, available) is not None:
            return "E_LOT"
        return None

    def _accept(self, o: SimOrder) -> None:
        if o.state is not OrderState.SUBMITTED:
            return
        reason = self._counter_reject(o)
        o.version += 1
        o.state_source = StateSource.BROKER
        o.updated_us = self.now()
        o.broker_order_id = f"B{o.uid:08d}"
        if reason is not None:
            o.state = OrderState.REJECTED
            o.reject_code = reason
            self.emit_order(o)
            if o.cancel_state is CancelState.DEFERRED:
                self._emit_cancel_result(o, accepted=False, state=CancelState.FAILED, reason="E_ORDER_TERMINAL")
            return
        if o.side is Side.BUY:
            amount = notional_e4(o.price_e4, o.qty)
            o.reserved_cash_e4 = amount + self.fee_total_e4(Side.BUY, amount)
        else:
            pos = self.accounts[o.account_id].positions[o.symbol]
            pos.available -= o.qty
            pos.frozen += o.qty
            o.frozen_qty = o.qty
        o.state = OrderState.ACCEPTED
        self.emit_order(o)
        if o.cancel_state is CancelState.DEFERRED:
            self._send_cancel(o)

    # ------------------------------------------------------------------ matching

    def schedule_bars(self, bars: tuple[Bar, ...] | list[Bar]) -> None:
        """Schedule base execution bars for matching at their end time (MATCH phase)."""
        for bar in bars:
            self.clock.schedule(
                bar.bar_end_us,
                Phase.MATCH,
                self._action(partial(self.match_bar, bar)),
                label=f"match {bar.symbol} {bar.period} {bar.bar_start_us}",
                tie=TieBreak("", "", "", bar.symbol, ""),
                rank=RANK_MATCH,
            )

    def match_bar(self, bar: Bar) -> int:
        """Match resting LIMIT orders against one base execution bar; returns filled qty (0 if halted)."""
        if bar.period != self.cfg.exec_period:
            return 0  # derived periods are views of the same trades and never add liquidity
        self.last_px[bar.symbol] = bar.close_e4
        if (
            not bar.complete
            or self.is_suspended(bar.symbol)
            or self.in_gap(bar.symbol, bar.bar_start_us, bar.bar_end_us)
        ):
            return 0
        key = (bar.symbol, bar.bar_start_us, bar.bar_end_us)
        if key not in self._pools:
            self._pools[key] = bar.volume * self.cfg.max_participation_bp // 10_000
        inst = self.instrument(bar.symbol)
        lot = lot_rule(inst.inst_class).lot if inst is not None else 100
        cands = [
            o
            for o in self.orders.values()
            if o.symbol == bar.symbol
            and o.state in (OrderState.ACCEPTED, OrderState.PARTIALLY_FILLED)
            and o.eligible_from_us <= bar.bar_start_us
        ]
        cands.sort(
            key=lambda o: (o.eligible_from_us, -o.price_e4 if o.side is Side.BUY else o.price_e4, o.cid or "", o.uid)
        )
        filled = 0
        for o in cands:
            pool = self._pools[key]
            if pool <= 0:
                break
            px = self._cross_price(o, bar, inst)
            if px is None:
                continue
            qty = min(o.remaining, pool)
            if qty < o.remaining:
                qty = qty // lot * lot
            if qty <= 0:
                continue
            self._pools[key] = pool - qty
            self._fill(o, qty, px, bar.bar_end_us)
            filled += qty
        return filled

    @staticmethod
    def _cross_price(o: SimOrder, bar: Bar, inst: InstrumentMeta | None) -> int | None:
        if o.side is Side.BUY:
            locked_up = inst is not None and inst.up_limit_e4 is not None and bar.low_e4 >= inst.up_limit_e4
            if bar.low_e4 > o.price_e4 or locked_up:
                return None
            return min(o.price_e4, bar.open_e4)
        locked_down = inst is not None and inst.down_limit_e4 is not None and bar.high_e4 <= inst.down_limit_e4
        if bar.high_e4 < o.price_e4 or locked_down:
            return None
        return max(o.price_e4, bar.open_e4)

    def _fill(self, o: SimOrder, qty: int, px: int, ts_us: int) -> SimTrade:
        acct = self.accounts[o.account_id]
        amount = notional_e4(px, qty)
        fee = self.fee_total_e4(o.side, o.filled_amount_e4 + amount) - o.fee_e4
        pos = acct.positions.setdefault(o.symbol, _Pos(0, 0))
        inst = self.instrument(o.symbol)
        if o.side is Side.BUY:
            acct.cash_e4 -= amount + fee
            o.reserved_cash_e4 = max(0, o.reserved_cash_e4 - amount - fee)
            pos.total += qty
            if inst is not None and inst.t0:
                pos.available += qty
            else:
                pos.today += qty
            acct.day_buy_filled_e4 += amount
        else:
            pos.total -= qty
            pos.frozen -= qty
            o.frozen_qty -= qty
            acct.cash_e4 += amount - fee
        o.filled_qty += qty
        o.filled_amount_e4 += amount
        o.fee_e4 += fee
        o.version += 1
        o.updated_us = ts_us
        o.state = OrderState.FILLED if o.remaining == 0 else OrderState.PARTIALLY_FILLED
        if o.state is OrderState.FILLED:
            self._release(o)
        self._trade_n += 1
        trade = SimTrade(
            uid=self._trade_n,
            trading_day=self.trading_day,
            account_id=o.account_id,
            order=o,
            qty=qty,
            price_e4=px,
            amount_e4=amount,
            fee_e4=fee,
            trade_us=ts_us,
            build=self._trade_builder(o, self._trade_n, qty, px, amount, fee, ts_us),
        )
        self.trades.append(trade)
        self.emit_order(o)
        delay = self.faults.trade_report_delay_us
        if delay > 0 and not o.external:
            self.clock.schedule(
                self.now() + delay,
                Phase.MATCH,
                self._action(lambda: self._emit_trade(trade)),
                label=f"late trade {trade.uid}",
                tie=TieBreak(o.account_id, "", "", o.symbol, o.cid or ""),
                rank=RANK_LATE_REPORT,
            )
        else:
            self._emit_trade(trade)
        return trade

    def _trade_builder(self, o: SimOrder, n: int, qty: int, px: int, amount: int, fee: int, ts_us: int) -> TradeBuilder:
        exchange: Literal["SH", "SZ"] = "SH" if o.symbol.endswith(".SH") else "SZ"
        trade_key = TradeKey(
            domain=self.domain,
            account_id=o.account_id,
            trading_day=self.trading_day,
            exchange=exchange,
            broker_trade_id=f"T{n:08d}",
            broker_order_id=o.broker_order_id or f"B{o.uid:08d}",
        )
        order_key, cid, owner, symbol, biz, side = o.order_key, o.cid, o.owner, o.symbol, o.biz, o.side

        def build(coord: StreamCoord) -> TradeFact:
            return TradeFact(
                coord=coord,
                trade_key=trade_key,
                order_key=order_key,
                cid=cid,
                owner=owner,
                symbol=symbol,
                biz=biz,
                side=side,
                price_e4=px,
                qty=qty,
                amount_e4=amount,
                commission_obs_e4=fee,
                trade_uid=f"T{n:08d}",
                trade_us=ts_us,
            )

        return build

    def _release(self, o: SimOrder) -> None:
        o.reserved_cash_e4 = 0
        if o.frozen_qty:
            pos = self.accounts[o.account_id].positions[o.symbol]
            pos.frozen -= o.frozen_qty
            pos.available += o.frozen_qty
            o.frozen_qty = 0

    # ------------------------------------------------------------------ cancel

    def cancel(self, account_id: str, cid: str, cancel_key: str) -> CancelResultT:
        if account_id not in self.accounts:
            return NotSent(source=SRC_GATEWAY, phase="validate", code="E_UNKNOWN_ACCOUNT", retryable=False)
        prior = self._cancel_keys.get((account_id, cancel_key))
        if prior is not None:
            return prior
        order = self._by_cid.get((account_id, cid))
        if order is None:
            return NotSent(source=SRC_GATEWAY, phase="validate", code="E_ORDER_NOT_FOUND", retryable=False)
        if not self.risk.cancel_allowed(self.now(), account_id):
            return NotSent(source=SRC_GATEWAY, phase="risk", code="E_RISK_CANCEL_RATE", retryable=True)
        if order.state.is_terminal:
            return NotSent(source=SRC_GATEWAY, phase="validate", code="E_ORDER_TERMINAL", retryable=False)
        ack_fault = self.faults.cancel_ack.popleft() if self.faults.cancel_ack else None
        if ack_fault == "lost":
            return Unknown(source=SRC_SDK, phase="ack", code="E_ACK_TIMEOUT")
        already_pending = order.cancel_state in (CancelState.SENT, CancelState.DEFERRED)
        if not already_pending:
            self._cancel_n += 1
            order.cancel_uid = self._cancel_n
            order.cancel_key = cancel_key
            order.cancel_state = CancelState.SENT if order.broker_order_id is not None else CancelState.DEFERRED
            order.version += 1
            order.updated_us = self.now()
            self.emit_order(order)
            if order.cancel_state is CancelState.SENT:
                self._schedule_cancel_effect(order)
        entry, build = order.snaps["broker"]
        ref = CancelRef(cancel_key, order.cancel_uid or 0, order.cancel_state, order, entry, build)
        self._cancel_keys[(account_id, cancel_key)] = ref
        if ack_fault == "persisted":
            return Unknown(source=SRC_SDK, phase="ack", code="E_ACK_TIMEOUT")
        return ref

    def _send_cancel(self, o: SimOrder) -> None:
        o.cancel_state = CancelState.SENT
        o.version += 1
        o.updated_us = self.now()
        self.emit_order(o)
        self._schedule_cancel_effect(o)

    def _schedule_cancel_effect(self, o: SimOrder) -> None:
        delay_us = self.cfg.cancel_propagation_ms * 1000
        if delay_us == 0:
            self._cancel_effect(o)
            return
        self.clock.schedule(
            self.now() + delay_us,
            Phase.MATCH,
            self._action(lambda: self._cancel_effect(o)),
            label=f"cancel effect {o.cid}",
            tie=TieBreak(o.account_id, "", "", o.symbol, o.cid or ""),
            rank=RANK_CANCEL,
        )

    def _cancel_effect(self, o: SimOrder) -> None:
        if o.state.is_terminal:
            o.cancel_state = CancelState.FAILED
            self._emit_cancel_result(o, accepted=False, state=CancelState.FAILED, reason="E_ORDER_TERMINAL")
            return
        o.state = OrderState.CANCELLED
        o.cancel_state = CancelState.DONE
        o.version += 1
        o.updated_us = self.now()
        self._release(o)
        self.emit_order(o)
        self._emit_cancel_result(o, accepted=True, state=CancelState.DONE, reason=None)

    # ------------------------------------------------------------------ day roll

    def roll_day(self, day: str) -> None:
        """End-of-day: expire open orders, settle T+1 positions, reset daily counters and liquidity pools."""
        for o in sorted(self.orders.values(), key=lambda x: x.uid):
            if o.is_open:
                o.state = OrderState.EXPIRED
                o.version += 1
                o.updated_us = self.now()
                self._release(o)
                self.emit_order(o)
        self.trading_day = day
        for acct in self.accounts.values():
            acct.day_buy_filled_e4 = 0
            for pos in acct.positions.values():
                pos.today = 0
                pos.available = pos.total - pos.frozen
        self._pools.clear()

    # ------------------------------------------------------------------ external faults (counter side)

    def _new_external(
        self, account_id: str, symbol: str, side: Side, qty: int, price_e4: int, *, owner: str, scope: str
    ) -> SimOrder:
        self._uid += 1
        now = self.now()
        order = SimOrder(
            uid=self._uid,
            trading_day=self.trading_day,
            account_id=account_id,
            order_key=ExtOrderKey(
                domain=self.monitor_domain, account_id=account_id, scope=scope, order_uid=f"X{self._uid:08d}"
            ),
            cid=None,
            owner=owner,
            external=True,
            biz=OrderBiz.BUY if side is Side.BUY else OrderBiz.SELL,
            side=side,
            symbol=symbol,
            qty=qty,
            price_type=PriceType.LIMIT,
            price_e4=price_e4,
            placed_us=now,
            eligible_from_us=now,
            state=OrderState.ACCEPTED,
            state_source=StateSource.BROKER,
            broker_order_id=f"B{self._uid:08d}",
            updated_us=now,
        )
        self.orders[order.uid] = order
        return order

    def inject_external_order(
        self, account_id: str, symbol: str, side: Side, qty: int, price_e4: int, *, owner: str = "manual"
    ) -> SimOrder:
        """A manual counter order outside the platform; a SELL freezes (encroaches on) sellable shares."""
        pos = self.accounts[account_id].positions.setdefault(symbol, _Pos(0, 0))
        if side is Side.SELL:
            qty = min(qty, pos.available)
            if qty <= 0:
                raise ValueError(f"no sellable {symbol} to encroach on in {account_id}")
        order = self._new_external(account_id, symbol, side, qty, price_e4, owner=owner, scope="manual")
        if side is Side.SELL:
            pos.available -= qty
            pos.frozen += qty
            order.frozen_qty = qty
        self.emit_order(order)
        return order

    def inject_forced_liquidation(self, account_id: str, symbol: str, qty: int, price_e4: int) -> SimTrade:
        """Broker-initiated forced sale: position and cash change, the fill is never in any trade stream."""
        pos = self.accounts[account_id].positions.setdefault(symbol, _Pos(0, 0))
        take = min(qty, pos.available)
        if take <= 0:
            raise ValueError(f"no available {symbol} to liquidate in {account_id}")
        order = self._new_external(account_id, symbol, Side.SELL, take, price_e4, owner="broker", scope="forced")
        pos.available -= take
        pos.frozen += take
        order.frozen_qty = take
        self.emit_order(order)
        return self._fill(order, take, price_e4, self.now())

    def inject_unexplained_debt(self, account_id: str, amount_e4: int) -> None:
        self.accounts[account_id].debts.append(
            DebtView(kind="FIN", orig_amount_e4=amount_e4, remaining_amount_e4=amount_e4)
        )

    def inject_unauthorized_owner_event(
        self, account_id: str, *, owner: str, cid: str, symbol: str, qty: int, price_e4: int
    ) -> LogEntry:
        """An order event under a foreign platform identity, visible only to the observe-all monitor session."""
        intruder = ExecDomain(broker_id=self.domain.broker_id, gateway_id=self.domain.gateway_id, identity=owner)
        order_key = OwnOrderKey(domain=intruder, account_id=account_id, cid=cid)
        now = self.now()

        def build(coord: StreamCoord) -> OrderFact:
            return OrderFact(
                coord=coord,
                order_key=order_key,
                cid=cid,
                owner=owner,
                version=1,
                state=OrderState.ACCEPTED,
                state_source=StateSource.BROKER,
                filled_qty=0,
                filled_amount_e4=0,
                cancel_state=CancelState.NONE,
                symbol=symbol,
                biz=OrderBiz.BUY,
                side=Side.BUY,
                qty=qty,
                price_type=PriceType.LIMIT,
                price_e4=price_e4,
                updated_us=now,
            )

        return self.append_monitor_only(account_id, build)

    # ------------------------------------------------------------------ views

    def account_view(self, account_id: str, max_age_ms: int) -> AccountView:
        acct = self.accounts[account_id]
        now = self.now()
        obs = self.faults.account_obs_us if self.faults.account_obs_us is not None else now
        fresh: Literal["FRESH", "CACHED"] = "FRESH" if now - obs <= max_age_ms * 1000 else "CACHED"
        positions: list[PositionView] = []
        mv_total = 0
        for sym in sorted(acct.positions):
            p = acct.positions[sym]
            last = self.last_px.get(sym)
            mv = p.total * last if last is not None else None
            mv_total += mv or 0
            positions.append(
                PositionView(
                    symbol=sym,
                    total_qty=p.total,
                    available_qty=p.available,
                    frozen_qty=p.frozen,
                    yesterday_qty=p.total - p.today,
                    today_qty=p.today,
                    cost_price_e4=p.cost_price_e4 or None,
                    last_price_e4=last,
                    market_value_e4=mv,
                )
            )
        frozen_cash = sum(o.reserved_cash_e4 for o in self._open_orders(account_id))
        debt_total = sum(d.remaining_amount_e4 or 0 for d in acct.debts)
        available_cash = acct.cash_e4 - frozen_cash
        credit = acct.account_type is AccountType.CREDIT
        asset = AssetView(
            account_type=acct.account_type,
            total_asset_e4=acct.cash_e4 + mv_total,
            cash_e4=available_cash,  # broker-reported available cash (already net of open-order freezes)
            frozen_cash_e4=None if credit else frozen_cash,
            collateral_buy_available_e4=available_cash if credit else None,
            market_value_e4=mv_total,
            net_asset_e4=acct.cash_e4 + mv_total - debt_total,
            fin_debt_e4=debt_total if acct.debts else None,
        )
        return AccountView(
            account_id=account_id,
            asset=Observed[AssetView](value=asset, obs_us=obs, fetched_us=now, freshness=fresh, complete=True),
            positions=Observed[tuple[PositionView, ...]](
                value=tuple(positions), obs_us=obs, fetched_us=now, freshness=fresh, complete=True
            ),
            debts=Observed[tuple[DebtView, ...]](
                value=tuple(acct.debts), obs_us=obs, fetched_us=now, freshness=fresh, complete=True
            ),
        )
