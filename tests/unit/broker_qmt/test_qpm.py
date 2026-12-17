"""QmtMonitorEventPort (qpm): no trading surface, observe-all gate, ordered facts and full-account scans."""

from __future__ import annotations

import ast
import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from qmt_gateway.domain import enums as gw_enums
from qmt_gateway.domain import models as gw_models
from qmt_gateway.domain import nb_wire as w
from qmt_gateway.sdk.types import ClientHandlers, ClientState, NbEvent

import qp_broker_qmt.monitor as monitor_mod
from qp_broker_qmt import QmtMonitorConfig
from qp_broker_qmt.monitor import MonitorPrivilegeError, MonitorSessionError, QmtMonitorEventPort
from qp_contracts.model.account import PageReq
from qp_contracts.model.facts import BrokerFact, ExtOrderKey, OrderFact, ReplayDoneFact, ResyncFact, SessionFact

ACC = "acc_stock_1"
TRADE_CALLS = frozenset({"place_order", "cancel_order", "cancel_all"})


def _cfg(**over: Any) -> QmtMonitorConfig:
    kw: dict[str, Any] = {
        "url": "tcp://127.0.0.1:9001",
        "identity": "qpm-main",
        "secret": "synthetic-test-val-00",
        "gateway_id": "gw-1",
    }
    kw.update(over)
    return QmtMonitorConfig(**kw)


def _order(order_uid: int, *, strategy_id: str = "qpx-main") -> gw_models.OrderSnapshot:
    return gw_models.OrderSnapshot(
        order_uid=order_uid,
        version=1,
        strategy_id=strategy_id,
        client_order_id=f"20261217:1:{order_uid:06d}",
        account_id=ACC,
        account_type=gw_enums.AccountType.STOCK,
        symbol="600000.SH",
        exchange="SH",
        biz=gw_enums.OrderBiz.BUY,
        risk_class=gw_enums.RiskClass.OPEN_LONG,
        side=gw_enums.Side.BUY,
        price_type=gw_enums.PriceType.LIMIT,
        price_e4=105_000,
        qty=100,
        state=gw_enums.OrderState.ACCEPTED,
        state_source=gw_enums.StateSource.BROKER,
        cancel_state=gw_enums.CancelState.NONE,
        filled_qty=0,
        filled_amount_e4=0,
        avg_price_e4=None,
        broker_tag="TAG00000001",
        broker_order_id=f"BRK-{order_uid}",
        reject_code=None,
        created_us=1_700_000_000_000_000,
        updated_us=1_700_000_001_000_000,
    )


def _trade() -> gw_models.TradeReport:
    return gw_models.TradeReport(
        trade_uid=501,
        order_uid=1001,
        strategy_id="manual",
        client_order_id=None,
        account_id=ACC,
        symbol="600000.SH",
        exchange="SH",
        trading_day="20261217",
        side=gw_enums.Side.BUY,
        biz=gw_enums.OrderBiz.BUY,
        price_e4=105_000,
        qty=100,
        amount_e4=10_500_000,
        commission_e4=500,
        broker_trade_id="TR-1",
        broker_order_id="BRK-1001",
        source="BROKER",
        recv_us=1_700_000_002_000_000,
    )


def _event(seq: int) -> NbEvent:
    return NbEvent(
        acc=ACC, seq=seq, pseq=seq - 1, type="order_update", ts_us=1, payload=_order(1000 + seq), own="qpx-main"
    )


@dataclass
class FakeGen:
    n: int
    usable: bool = True


@dataclass
class FakeBook:
    gateway_id: str
    session_epoch: str
    observe_all: bool


@dataclass
class FakeMonitorClient:
    handlers: ClientHandlers
    accounts: tuple[str, ...]
    initial_replay: str
    observe_all: bool = True
    replay: tuple[NbEvent, ...] = ()
    account_type: gw_enums.AccountType = gw_enums.AccountType.STOCK
    rows: int = 2
    state: ClientState = ClientState.CLOSED
    cursors: dict[str, int] = field(default_factory=dict)
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    started: bool = False
    closed: bool = False
    failure: BaseException | None = None
    _gen: FakeGen | None = None
    _book: FakeBook | None = None
    _task: asyncio.Task[None] | None = None

    def __post_init__(self) -> None:
        self._book = FakeBook("gw-1", "ep-1", self.observe_all)

    async def _call_on(self, gen: Any, method: str, params: Any, timeout: Any, extra: Any) -> Any:
        raise AssertionError("the monitor must never send on a pinned generation")

    def _set(self, st: ClientState) -> None:
        self.state = st
        cb = self.handlers.on_connection_state
        assert cb is not None
        cb(st, None)

    async def start(self) -> None:
        self.started = True
        self._set(ClientState.CONNECTING)
        self._task = asyncio.get_running_loop().create_task(self._run())

    async def _run(self) -> None:
        await asyncio.sleep(0)
        self._gen = FakeGen(1)
        self._set(ClientState.REPLAYING)
        on_event = self.handlers.on_event
        assert on_event is not None
        for ev in self.replay:
            if self.closed:
                return
            try:
                await on_event(ev)
            except Exception as exc:  # mirrors the SDK: a handler error fails the client, cursor not advanced
                self.failure = exc
                self.state = ClientState.FAILED
                return
            self.cursors[ev.acc] = ev.seq
        self._set(ClientState.LIVE)

    def drop_and_reauthenticate(self, *, observe_all: bool) -> None:
        """Session loss, then a new session whose authentication metadata carries `observe_all`."""
        assert self._gen is not None and self._book is not None
        self._gen.usable = False
        self._set(ClientState.BACKOFF)
        self._set(ClientState.CONNECTING)
        self._book.observe_all = observe_all
        self._gen = FakeGen(self._gen.n + 1)
        self._set(ClientState.REPLAYING)

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            if self._gen is not None:
                self._gen.usable = False
            self._set(ClientState.CLOSED)

    async def query_orders(self, **kw: Any) -> w.QueryOrdersResultDTO:
        self.calls.append(("query_orders", kw))
        return w.QueryOrdersResultDTO(orders=[_order(1, strategy_id="manual"), _order(2)][: self.rows])

    async def query_trades(self, **kw: Any) -> w.QueryTradesResultDTO:
        self.calls.append(("query_trades", kw))
        return w.QueryTradesResultDTO(trades=[_trade()])

    async def get_asset(self, **kw: Any) -> w.GetAssetResultDTO:
        self.calls.append(("get_asset", kw))
        if self.account_type is gw_enums.AccountType.CREDIT:
            return w.GetAssetResultDTO(
                account_type=gw_enums.AccountType.CREDIT,
                credit=gw_models.CreditAsset(
                    account_id=ACC, account_type="CREDIT", total_asset_e4=1, available_cash_e4=1, obs_us=1
                ),
            )
        return w.GetAssetResultDTO(
            account_type=gw_enums.AccountType.STOCK,
            stock=gw_models.StockAsset(
                account_id=ACC,
                account_type="STOCK",
                total_asset_e4=10_000,
                available_cash_e4=5_000,
                frozen_cash_e4=0,
                market_value_e4=5_000,
                obs_us=1,
            ),
        )

    async def get_positions(self, **kw: Any) -> w.GetPositionsResultDTO:
        self.calls.append(("get_positions", kw))
        return w.GetPositionsResultDTO(positions=[])

    async def get_debts(self, **kw: Any) -> w.GetDebtsResultDTO:
        self.calls.append(("get_debts", kw))
        return w.GetDebtsResultDTO(debts=[])


class Sink:
    def __init__(self) -> None:
        self.facts: list[BrokerFact] = []

    async def on_fact(self, fact: BrokerFact) -> None:
        self.facts.append(fact)


def _port(**client_kw: Any) -> tuple[QmtMonitorEventPort, list[FakeMonitorClient]]:
    made: list[FakeMonitorClient] = []

    def factory(
        _cfg: QmtMonitorConfig, accounts: tuple[str, ...], initial_replay: str, handlers: ClientHandlers
    ) -> FakeMonitorClient:
        c = FakeMonitorClient(handlers=handlers, accounts=accounts, initial_replay=initial_replay, **client_kw)
        made.append(c)
        return c

    return QmtMonitorEventPort(_cfg(), client_factory=factory, now_us=lambda: 1_700_000_009_000_000), made


async def _until(pred: Any) -> None:
    for _ in range(200):
        if pred():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition not reached")


# ---------------------------------------------------------------------------
# static: zero trading surface
# ---------------------------------------------------------------------------


def test_monitor_module_has_zero_trade_call_references() -> None:
    source = Path(monitor_mod.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in TRADE_CALLS:
            hits.append(f"attr {node.attr}@{node.lineno}")
        elif isinstance(node, ast.Name) and node.id in TRADE_CALLS:
            hits.append(f"name {node.id}@{node.lineno}")
        elif (
            isinstance(node, ast.Constant) and isinstance(node.value, str) and any(t in node.value for t in TRADE_CALLS)
        ):
            hits.append(f"str@{node.lineno}")
        elif isinstance(node, ast.alias) and node.name.rsplit(".", 1)[-1] in TRADE_CALLS:
            hits.append(f"import {node.name}")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in TRADE_CALLS:
            hits.append(f"def {node.name}@{node.lineno}")
    assert hits == []
    assert not any(t in source for t in TRADE_CALLS)
    proto_members = set(vars(monitor_mod._MonitorClient))
    assert not proto_members & TRADE_CALLS


# ---------------------------------------------------------------------------
# config: qpm- identity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("identity", ["qpx-main", "qpd-main", "main", "qpm-"])
def test_monitor_config_requires_qpm_prefixed_identity(identity: str) -> None:
    with pytest.raises(ValueError, match="qpm-"):
        _cfg(identity=identity)
    assert _cfg(identity="qpm-g1").identity == "qpm-g1"
    assert _cfg().domain.identity == "qpm-main"


# ---------------------------------------------------------------------------
# stream: observe-all gate and fact ordering
# ---------------------------------------------------------------------------


def test_visibility_is_fixed_observe_all_partial() -> None:
    vis = _port()[0].visibility()
    assert (vis.observe_all, vis.external_orders, vis.unlinked_fills) == (True, "PARTIAL", "HIDDEN_IN_STREAM")


def test_subscribe_orders_authenticated_before_replay_then_replay_done_and_live() -> None:
    async def main() -> None:
        port, made = _port(replay=(_event(1), _event(2)))
        sink = Sink()
        await port.subscribe(sink, [ACC], "EARLIEST")
        client = made[0]
        assert client.initial_replay == "earliest" and client.accounts == (ACC,)
        await _until(lambda: any(isinstance(f, SessionFact) and f.state == "LIVE" for f in sink.facts))
        kinds = [type(f).__name__ + (f":{f.state}" if isinstance(f, SessionFact) else "") for f in sink.facts]
        assert kinds == [
            "SessionFact:AUTHENTICATED",
            "OrderFact",
            "OrderFact",
            "ReplayDoneFact",
            "SessionFact:LIVE",
        ]
        orders = [f for f in sink.facts if isinstance(f, OrderFact)]
        # The monitor never owns orders: even the exec identity's own orders are external to qpm.
        assert all(isinstance(f.order_key, ExtOrderKey) and f.cid is None for f in orders)
        assert [f.coord.seq for f in orders] == [1, 2] and orders[0].coord.epoch == "ep-1"
        assert orders[0].coord.session_gen == "1:1"
        done = next(f for f in sink.facts if isinstance(f, ReplayDoneFact))
        assert (done.account_id, done.start_cursor_seq, done.cursor_seq) == (ACC, 0, 2)
        on_resync = client.handlers.on_resync
        assert on_resync is not None
        await on_resync(ACC, 10, "server_resync")
        resync = sink.facts[-1]
        assert isinstance(resync, ResyncFact)
        assert (resync.reason, resync.next_seq, resync.coord.segment) == ("SERVER_RESYNC", 10, 1)
        await port.close()
        assert client.closed

    asyncio.run(main())


def test_subscribe_rejects_session_without_observe_all_and_closes_client() -> None:
    async def main() -> None:
        port, made = _port(observe_all=False, replay=(_event(1),))
        sink = Sink()
        with pytest.raises(MonitorPrivilegeError):
            await port.subscribe(sink, [ACC], "STORED")
        client = made[0]
        assert client.initial_replay == "live"
        assert client.closed
        assert sink.facts == []
        # The replay event that raced the close was refused: the client failed and the cursor never advanced.
        assert isinstance(client.failure, MonitorPrivilegeError)
        assert client.cursors == {}
        with pytest.raises(MonitorPrivilegeError):
            await port.scan_orders(account_id=ACC, trading_day="20261217", page=PageReq())

    asyncio.run(main())


def test_reconnect_without_observe_all_closes_the_stream_and_reports_the_failure() -> None:
    async def main() -> None:
        port, made = _port(replay=(_event(1),))
        sink = Sink()
        await port.subscribe(sink, [ACC], "STORED")
        await _until(lambda: any(isinstance(f, SessionFact) and f.state == "LIVE" for f in sink.facts))
        client = made[0]
        assert port.failure is None
        client.drop_and_reauthenticate(observe_all=False)
        failure = await asyncio.wait_for(port.wait_failed(), 1)
        assert isinstance(failure, MonitorPrivilegeError) and port.failure is failure
        sessions = [(f.session_gen, f.state) for f in sink.facts if isinstance(f, SessionFact)]
        # The sink learns the privileged session ended; nothing from the refused session ever reaches it.
        assert sessions == [("1:1", "AUTHENTICATED"), ("1:1", "LIVE"), ("1:1", "CLOSED")]
        assert client.closed
        on_event = client.handlers.on_event
        assert on_event is not None
        with pytest.raises(MonitorPrivilegeError):
            await on_event(_event(2))
        with pytest.raises(MonitorPrivilegeError):
            await port.scan_orders(account_id=ACC, trading_day="20261217", page=PageReq())
        await port.close()

    asyncio.run(main())


def test_subscribe_time_refusal_reports_failure_without_session_facts() -> None:
    async def main() -> None:
        port, _ = _port(observe_all=False)
        sink = Sink()
        with pytest.raises(MonitorPrivilegeError):
            await port.subscribe(sink, [ACC], "STORED")
        assert isinstance(await asyncio.wait_for(port.wait_failed(), 1), MonitorPrivilegeError)
        assert sink.facts == []

    asyncio.run(main())


def test_subscribe_fails_closed_when_sdk_seams_cannot_verify_observe_all() -> None:
    async def main() -> None:
        made: list[Any] = []

        class NoSeams(FakeMonitorClient):
            _call_on = None  # type: ignore[assignment]

        def factory(_cfg: QmtMonitorConfig, accounts: tuple[str, ...], replay: str, handlers: ClientHandlers) -> Any:
            c = NoSeams(handlers=handlers, accounts=accounts, initial_replay=replay)
            made.append(c)
            return c

        port = QmtMonitorEventPort(_cfg(), client_factory=factory)
        with pytest.raises(MonitorPrivilegeError, match="seams"):
            await port.subscribe(Sink(), [ACC], "STORED")
        assert made and not made[0].started

    asyncio.run(main())


# ---------------------------------------------------------------------------
# scans: every owner (strategy_id=None)
# ---------------------------------------------------------------------------


def test_scans_query_all_owners_with_paging_and_account_view() -> None:
    async def main() -> None:
        port, made = _port()
        with pytest.raises(MonitorSessionError):
            await port.scan_orders(account_id=ACC, trading_day="20261217", page=PageReq())
        await port.subscribe(Sink(), [ACC], "STORED")
        client = made[0]
        page = await port.scan_orders(account_id=ACC, trading_day="20261217", page=PageReq(offset=4, limit=2))
        assert client.calls[-1] == (
            "query_orders",
            {"account_id": ACC, "strategy_id": None, "trading_day": "20261217", "limit": 2, "offset": 4},
        )
        assert (len(page.items), page.truncated, page.next_offset) == (2, True, 6)
        assert {f.owner for f in page.items} == {"manual", "qpx-main"}
        assert all(isinstance(f.order_key, ExtOrderKey) for f in page.items)
        await port.scan_orders(account_id=ACC, trading_day="20261217", page=PageReq(limit=5000))
        assert client.calls[-1][1]["limit"] == 1000
        trades = await port.scan_trades(account_id=ACC, trading_day="20261217", page=PageReq(limit=500))
        assert client.calls[-1][1]["strategy_id"] is None
        assert (len(trades.items), trades.truncated, trades.next_offset) == (1, False, None)
        view = await port.account_view(account_id=ACC, max_age_ms=250)
        assert view.account_id == ACC and view.debts.value == ()
        assert [n for n, _ in client.calls].count("get_debts") == 0
        assert ("get_asset", {"account_id": ACC, "max_age_ms": 250}) in client.calls
        await port.close()

    asyncio.run(main())


def test_credit_account_view_includes_debts() -> None:
    async def main() -> None:
        port, made = _port(account_type=gw_enums.AccountType.CREDIT)
        await port.subscribe(Sink(), [ACC], "STORED")
        await port.account_view(account_id=ACC, max_age_ms=1000)
        assert [n for n, _ in made[0].calls].count("get_debts") == 1
        await port.close()

    asyncio.run(main())
