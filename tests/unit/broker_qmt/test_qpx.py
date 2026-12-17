"""Unit tests for QmtBrokerPort (qpx): G-SDK-1/2, C1/C2/C3 cancels, 3-way errors, scans, lookup, views, caps."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

import msgspec
import pytest
from qmt_gateway import constants as gw_const
from qmt_gateway.domain import enums as gw_enums
from qmt_gateway.domain import models as gw_models
from qmt_gateway.domain import nb_wire as w
from qmt_gateway.errors import GatewayError
from qmt_gateway.sdk.types import ClientHandlers, ClientState, NbEvent

from qp_broker_qmt import QmtBrokerConfig, QmtBrokerPort
from qp_contracts import enums as qp_enums
from qp_contracts.model.account import PageReq
from qp_contracts.model.common import SessionToken
from qp_contracts.model.facts import (
    BrokerFact,
    ExtOrderKey,
    OrderFact,
    OwnOrderKey,
    ReadinessFact,
    ReplayDoneFact,
    ResyncFact,
    SessionFact,
    TradeFact,
)
from qp_contracts.model.order import CancelAck, CancelRequest, NotSent, OrderRequest, Placed, Unknown


def _assert_no_float(obj: object, path: str = "root") -> None:
    assert not isinstance(obj, float), f"float leaked at {path}: {obj!r}"
    if isinstance(obj, msgspec.Struct):
        for fname in obj.__struct_fields__:
            _assert_no_float(getattr(obj, fname), f"{path}.{fname}")
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_float(k, f"{path}[key={k!r}]")
            _assert_no_float(v, f"{path}[{k!r}]")
    elif isinstance(obj, (list, tuple, set, frozenset)):
        for idx, item in enumerate(obj):
            _assert_no_float(item, f"{path}[{idx}]")


def _order_snap(
    *,
    order_uid: int = 101,
    strategy_id: str = "qpx-g1",
    client_order_id: str = "20261217:1:000001",
    account_id: str = "acc_s1",
    state: gw_enums.OrderState = gw_enums.OrderState.ACCEPTED,
    cancel_state: gw_enums.CancelState = gw_enums.CancelState.NONE,
) -> gw_models.OrderSnapshot:
    return gw_models.OrderSnapshot(
        order_uid=order_uid,
        version=2,
        strategy_id=strategy_id,
        client_order_id=client_order_id,
        account_id=account_id,
        account_type=gw_enums.AccountType.STOCK,
        symbol="600000.SH",
        exchange="SH",
        biz=gw_enums.OrderBiz.BUY,
        risk_class=gw_enums.RiskClass.OPEN_LONG,
        side=gw_enums.Side.BUY,
        price_type=gw_enums.PriceType.LIMIT,
        price_e4=100_000,
        qty=500,
        state=state,
        state_source=gw_enums.StateSource.BROKER,
        cancel_state=cancel_state,
        filled_qty=0,
        filled_amount_e4=0,
        broker_tag="TAG00000001",
        broker_order_id=f"BRK-{order_uid}",
        created_us=1_700_000_000_000_000,
        updated_us=1_700_000_001_000_000,
    )


def _trade_rep(
    *,
    trade_uid: int = 501,
    order_uid: int = 101,
    strategy_id: str | None = "qpx-g1",
    client_order_id: str | None = "20261217:1:000001",
    account_id: str = "acc_s1",
) -> gw_models.TradeReport:
    return gw_models.TradeReport(
        trade_uid=trade_uid,
        order_uid=order_uid,
        strategy_id=strategy_id,
        client_order_id=client_order_id,
        account_id=account_id,
        symbol="600000.SH",
        exchange="SH",
        trading_day="20261217",
        side=gw_enums.Side.BUY,
        biz=gw_enums.OrderBiz.BUY,
        price_e4=100_000,
        qty=100,
        amount_e4=10_000_000,
        commission_e4=5_000,
        broker_trade_id=f"BT-{trade_uid}",
        broker_order_id=f"BRK-{order_uid}",
        source="BROKER",
        recv_us=1_700_000_002_000_000,
    )


@dataclass
class _FakeGen:
    n: int
    usable: bool = True


@dataclass
class _FakeBook:
    gateway_id: str | None = "gw-1"
    session_epoch: str = "ep-1"
    observe_all: bool = False


class _RecordingSink:
    def __init__(self) -> None:
        self.facts: list[BrokerFact] = []
        self.metadata_at_fact: list[Any] = []
        self.port: QmtBrokerPort | None = None

    async def on_fact(self, fact: BrokerFact) -> None:
        self.facts.append(fact)
        self.metadata_at_fact.append(self.port.session_metadata() if self.port is not None else None)


@dataclass
class _FakeClient:
    accounts: tuple[str, ...]
    initial_replay: str
    handlers: ClientHandlers
    state: ClientState = ClientState.CLOSED
    _gen: _FakeGen | None = None
    _book: _FakeBook = field(default_factory=_FakeBook)
    cursors: dict[str, int] = field(default_factory=dict)
    started: bool = False
    closed: bool = False
    call_on_log: list[tuple[_FakeGen, str, msgspec.Struct, float | None, dict[str, Any]]] = field(default_factory=list)
    call_on_impl: Any = None
    query_orders_calls: list[dict[str, Any]] = field(default_factory=list)
    query_orders_pages: dict[tuple[str, str | None, int], list[gw_models.OrderSnapshot]] = field(default_factory=dict)
    query_trades_calls: list[dict[str, Any]] = field(default_factory=list)
    query_trades_pages: dict[tuple[str, int], list[gw_models.TradeReport]] = field(default_factory=dict)
    read_events_calls: list[dict[str, Any]] = field(default_factory=list)
    read_events_records: list[w.EventRecordDTO] = field(default_factory=list)
    asset_result: w.GetAssetResultDTO | None = None
    positions_result: w.GetPositionsResultDTO = field(default_factory=lambda: w.GetPositionsResultDTO(positions=[]))
    debts_result: w.GetDebtsResultDTO = field(default_factory=lambda: w.GetDebtsResultDTO(debts=[]))
    debts_called: int = 0

    async def start(self) -> None:
        self.started = True

    async def close(self) -> None:
        self.closed = True
        self.state = ClientState.CLOSED
        if self._gen is not None:
            self._gen.usable = False
        if self.handlers.on_connection_state is not None:
            self.handlers.on_connection_state(ClientState.CLOSED, "closed")

    def simulate_establish(
        self,
        gen_n: int,
        *,
        gateway_id: str = "gw-1",
        session_epoch: str = "ep-1",
        observe_all: bool = False,
        cursors: dict[str, int] | None = None,
    ) -> _FakeGen:
        if self._gen is not None:
            self._gen.usable = False
        gen = _FakeGen(n=gen_n, usable=True)
        self._gen = gen
        self._book = _FakeBook(gateway_id=gateway_id, session_epoch=session_epoch, observe_all=observe_all)
        if cursors is not None:
            self.cursors = dict(cursors)
        self.state = ClientState.REPLAYING
        if self.handlers.on_connection_state is not None:
            self.handlers.on_connection_state(ClientState.REPLAYING, None)
        return gen

    def simulate_live(self, *, cursors: dict[str, int] | None = None) -> None:
        if cursors is not None:
            self.cursors = dict(cursors)
        self.state = ClientState.LIVE
        if self.handlers.on_connection_state is not None:
            self.handlers.on_connection_state(ClientState.LIVE, None)

    def simulate_disconnect(self) -> None:
        if self._gen is not None:
            self._gen.usable = False
        self.state = ClientState.BACKOFF
        if self.handlers.on_connection_state is not None:
            self.handlers.on_connection_state(ClientState.BACKOFF, "eof")

    async def _call_on(
        self,
        gen: _FakeGen,
        method: str,
        params: msgspec.Struct,
        timeout: float | None,
        extra: dict[str, Any],
    ) -> Any:
        self.call_on_log.append((gen, method, params, timeout, extra))
        if self.call_on_impl is not None:
            return await self.call_on_impl(gen, method, params, timeout, extra)
        raise AssertionError(f"unexpected _call_on({method})")

    async def query_orders(
        self,
        *,
        account_id: str | None = None,
        strategy_id: str | None = None,
        trading_day: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> w.QueryOrdersResultDTO:
        self.query_orders_calls.append(
            {
                "account_id": account_id,
                "strategy_id": strategy_id,
                "trading_day": trading_day,
                "limit": limit,
                "offset": offset,
            }
        )
        rows = self.query_orders_pages.get((trading_day or "", strategy_id, offset), [])
        return w.QueryOrdersResultDTO(orders=list(rows))

    async def query_trades(
        self,
        *,
        account_id: str | None = None,
        strategy_id: str | None = None,
        trading_day: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> w.QueryTradesResultDTO:
        self.query_trades_calls.append(
            {
                "account_id": account_id,
                "strategy_id": strategy_id,
                "trading_day": trading_day,
                "limit": limit,
                "offset": offset,
            }
        )
        rows = self.query_trades_pages.get((trading_day or "", offset), [])
        return w.QueryTradesResultDTO(trades=list(rows))

    async def read_events(
        self,
        *,
        account_id: str,
        after_seq: int,
        limit: int = 500,
        owner: str | None = None,
    ) -> w.ReadEventsResultDTO:
        self.read_events_calls.append(
            {"account_id": account_id, "after_seq": after_seq, "limit": limit, "owner": owner}
        )
        return w.ReadEventsResultDTO(events=list(self.read_events_records[:limit]))

    async def get_asset(self, *, account_id: str, max_age_ms: int = 1000) -> w.GetAssetResultDTO:
        assert self.asset_result is not None
        return self.asset_result

    async def get_positions(self, *, account_id: str, max_age_ms: int = 1000) -> w.GetPositionsResultDTO:
        return self.positions_result

    async def get_debts(self, *, account_id: str, max_age_ms: int = 1000) -> w.GetDebtsResultDTO:
        self.debts_called += 1
        return self.debts_result


def _make_port(
    *,
    boot_seq: int = 3,
    client_box: list[_FakeClient] | None = None,
) -> tuple[QmtBrokerPort, list[_FakeClient]]:
    box: list[_FakeClient] = client_box if client_box is not None else []
    tok = "synthetic-test-val-11"
    cfg = QmtBrokerConfig(
        url="tcp://127.0.0.1:9001",
        identity="qpx-g1",
        secret=tok,
        gateway_id="gw-1",
        boot_seq=boot_seq,
        orders_per_min=240,
        cancels_per_min=180,
        cancel_propagation_ms=400,
    )

    def factory(
        *,
        accounts: Sequence[str],
        initial_replay: Literal["live", "earliest"],
        handlers: ClientHandlers,
    ) -> _FakeClient:
        fc = _FakeClient(accounts=tuple(accounts), initial_replay=initial_replay, handlers=handlers)
        box.append(fc)
        return fc

    port = QmtBrokerPort(cfg, client_factory=factory, now_us=lambda: 1_700_000_009_000_000)
    return port, box


# ---------------------------------------------------------------------------
# 1. Caps & structural self-check
# ---------------------------------------------------------------------------


def test_caps_zero_float_and_reflects_shim_verification() -> None:
    async def run() -> None:
        port, box = _make_port()
        # Before open(): fail-closed UNVERIFIED
        pre = port.caps("acc_s1")
        assert pre.session_bound_send == "UNVERIFIED"
        assert pre.auth_metadata_before_replay == "UNVERIFIED"
        assert pre.orders_per_min == 240 and type(pre.orders_per_min) is int
        assert pre.cancels_per_min == 180 and type(pre.cancels_per_min) is int
        assert pre.cancel_propagation_ms == 400 and type(pre.cancel_propagation_ms) is int
        assert pre.lookup_by_cid == "NATIVE"
        assert pre.stream_replay is True
        assert pre.snapshot_watermark is True
        assert pre.debts_observed_at is True
        assert pre.empty_list_watermark is True
        assert pre.external_order_visibility == "PARTIAL"
        assert pre.cancel_all_idempotent is False
        _assert_no_float(pre)

        sink = _RecordingSink()
        await port.open(sink, ["acc_s1"], "STORED")
        assert box[0].initial_replay == "live"
        post = port.caps("acc_s1")
        assert post.session_bound_send == "VERIFIED"
        assert post.auth_metadata_before_replay == "VERIFIED"
        _assert_no_float(post)
        await port.close()

    asyncio.run(run())


def test_caps_degrades_when_client_missing_private_seams() -> None:
    class _StrippedClient:
        state = ClientState.CLOSED

        async def start(self) -> None:
            return None

        async def close(self) -> None:
            return None

    async def run() -> None:
        tok = "synthetic-test-val-12"
        cfg = QmtBrokerConfig(
            url="tcp://127.0.0.1:9001",
            identity="qpx-g1",
            secret=tok,
            gateway_id="gw-1",
        )
        port = QmtBrokerPort(cfg, client_factory=lambda **_: _StrippedClient())
        # Before open(): place and cancel fail closed with NotSent(E_SESSION_MISMATCH)
        dummy_tok = SessionToken(domain=port.domain, session_gen="1:1", conn_instance="gw-1:1")
        pre_place = await port.place(
            OrderRequest(
                cid="20261217:1:000001",
                account_id="acc_s1",
                biz=qp_enums.OrderBiz.BUY,
                symbol="600000.SH",
                qty=100,
                price_type=qp_enums.PriceType.LIMIT,
                price_e4=100_000,
            ),
            session=dummy_tok,
        )
        pre_cancel = await port.cancel(
            CancelRequest(cancel_key="c:20261217:1:000001", account_id="acc_s1", cid="20261217:1:000001"),
            session=dummy_tok,
        )
        assert isinstance(pre_place, NotSent) and pre_place.code == "E_SESSION_MISMATCH"
        assert isinstance(pre_cancel, NotSent) and pre_cancel.code == "E_SESSION_MISMATCH"

        await port.open(_RecordingSink(), ["acc_s1"], "EARLIEST")
        caps = port.caps("acc_s1")
        assert caps.session_bound_send == "UNVERIFIED"
        assert caps.auth_metadata_before_replay == "UNVERIFIED"
        assert port.current_session(require_live=False) is None
        await port.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 2. G-SDK-1 ordering, OwnOrderKey vs ExtOrderKey, Resync, ReplayDone, Readiness
# ---------------------------------------------------------------------------


def test_gsdk1_authenticated_precedes_replay_facts_and_handles_own_ext_and_resync() -> None:
    async def run() -> None:
        port, box = _make_port(boot_seq=4)
        sink = _RecordingSink()
        sink.port = port
        await port.open(sink, ["acc_s1"], "EARLIEST")
        client = box[0]
        assert client.initial_replay == "earliest"

        # Simulate _establish -> synchronous REPLAYING callback followed immediately by replay events
        client.simulate_establish(1, gateway_id="gw-1", session_epoch="ep-A", observe_all=False, cursors={"acc_s1": 0})
        assert client.handlers.on_event is not None
        assert client.handlers.on_resync is not None
        assert client.handlers.on_account_status is not None

        # Replay event 1: own order -> OwnOrderKey
        ev_own = NbEvent(
            acc="acc_s1",
            seq=1,
            pseq=0,
            type="order_update",
            ts_us=1_700_000_001_000_000,
            payload=_order_snap(order_uid=101, strategy_id="qpx-g1", client_order_id="20261217:1:000001"),
            own="qpx-g1",
        )
        res = client.handlers.on_event(ev_own)
        assert res is not None
        await res

        # Replay event 2: external/other strategy order -> ExtOrderKey (never extrapolates own cid)
        ev_ext = NbEvent(
            acc="acc_s1",
            seq=2,
            pseq=1,
            type="order_update",
            ts_us=1_700_000_002_000_000,
            payload=_order_snap(order_uid=202, strategy_id="other-strat", client_order_id="ext-1"),
            own="other-strat",
        )
        res = client.handlers.on_event(ev_ext)
        assert res is not None
        await res

        # Server resync increments segment for subsequent facts
        res = client.handlers.on_resync("acc_s1", 10, "server_resync")
        assert res is not None
        await res

        # Readiness update
        res = client.handlers.on_account_status(
            w.AccountStatusDTO(
                account_id="acc_s1",
                account_type=gw_enums.AccountType.STOCK,
                readiness=gw_enums.AccountReadiness.READY,
                state_ver=3,
                ts_us=1_700_000_003_000_000,
            )
        )
        assert res is not None
        await res

        # Transition to LIVE emits ReplayDoneFact on new segment=1 then SessionFact(LIVE)
        client.simulate_live(cursors={"acc_s1": 12})
        await asyncio.sleep(0)

        # Verify strict G-SDK-1 ordering: SessionFact(AUTHENTICATED) MUST be index 0
        assert isinstance(sink.facts[0], SessionFact)
        assert sink.facts[0].state == "AUTHENTICATED"
        assert sink.facts[0].session_gen == "4:1"
        assert sink.metadata_at_fact[0] is not None
        assert sink.metadata_at_fact[0].epoch == "ep-A"
        assert sink.metadata_at_fact[0].observe_all is False

        assert isinstance(sink.facts[1], OrderFact)
        assert isinstance(sink.facts[1].order_key, OwnOrderKey)
        assert sink.facts[1].coord.segment == 0
        assert sink.facts[1].coord.epoch == "ep-A"

        assert isinstance(sink.facts[2], OrderFact)
        assert isinstance(sink.facts[2].order_key, ExtOrderKey)
        assert sink.facts[2].cid is None

        assert isinstance(sink.facts[3], ResyncFact)
        assert sink.facts[3].coord.segment == 1
        assert sink.facts[3].coord.seq == 9
        assert sink.facts[3].next_seq == 10
        assert sink.facts[3].reason == "SERVER_RESYNC"

        assert isinstance(sink.facts[4], ReadinessFact)
        assert sink.facts[4].readiness is qp_enums.Readiness.READY

        assert isinstance(sink.facts[5], ReplayDoneFact)
        assert sink.facts[5].coord.segment == 1
        assert sink.facts[5].start_cursor_seq == 9
        assert sink.facts[5].cursor_seq == 12

        assert isinstance(sink.facts[6], SessionFact)
        assert sink.facts[6].state == "LIVE"

        await port.close()
        assert any(isinstance(f, SessionFact) and f.state == "CLOSED" for f in sink.facts)

    asyncio.run(run())


def test_gsdk1_empty_session_epoch_surfaces_as_none_on_facts() -> None:
    async def run() -> None:
        port, box = _make_port(boot_seq=2)
        sink = _RecordingSink()
        await port.open(sink, ["acc_s1"], "STORED")
        client = box[0]
        client.simulate_establish(1, gateway_id="gw-1", session_epoch="", observe_all=False, cursors={"acc_s1": 5})

        assert client.handlers.on_event is not None
        res = client.handlers.on_event(
            NbEvent(
                acc="acc_s1",
                seq=6,
                pseq=5,
                type="order_update",
                ts_us=1_700_000_001_000_000,
                payload=_order_snap(),
                own="qpx-g1",
            )
        )
        assert res is not None
        await res
        meta = port.session_metadata()
        assert meta is not None and meta.epoch is None
        order_facts = [f for f in sink.facts if isinstance(f, OrderFact)]
        assert len(order_facts) == 1 and order_facts[0].coord.epoch is None
        await port.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 3. G-SDK-2 place & cancel (incl. C1/C2/C3 cancel during REPLAYING) & 3-way errors
# ---------------------------------------------------------------------------


def test_gsdk2_place_and_c1_c2_c3_cancel_during_replaying_and_cross_gen_rejection() -> None:
    async def run() -> None:
        port, box = _make_port(boot_seq=6)
        await port.open(_RecordingSink(), ["acc_s1"], "STORED")
        client = box[0]

        async def ok_rpc(
            gen: _FakeGen,
            method: str,
            params: msgspec.Struct,
            timeout: float | None,
            extra: dict[str, Any],
        ) -> Any:
            if method == "place_order":
                assert isinstance(params, w.PlaceOrderParams)
                return w.PlaceOrderResultDTO(
                    order=_order_snap(client_order_id=params.client_order_id), ack_seq=21, duplicate=False
                )
            if method == "cancel_order":
                assert isinstance(params, w.CancelOrderParams)
                return w.CancelOrderResultDTO(
                    cancel_uid=88,
                    order=_order_snap(cancel_state=gw_enums.CancelState.SENT),
                    cancel_state=gw_enums.CancelState.SENT,
                    ack_seq=22,
                )
            raise AssertionError(method)

        client.call_on_impl = ok_rpc
        gen1 = client.simulate_establish(1, gateway_id="gw-1", session_epoch="ep-1")

        # During REPLAYING: place MUST be blocked synchronously; C1/C3 cancel with authenticated_only token ALLOWED
        assert port.current_session(require_live=True) is None
        auth_tok = port.current_session(require_live=False)
        assert auth_tok is not None and auth_tok.authenticated_only is True

        req_place = OrderRequest(
            cid="20261217:1:000001",
            account_id="acc_s1",
            biz=qp_enums.OrderBiz.BUY,
            symbol="600000.SH",
            qty=200,
            price_type=qp_enums.PriceType.LIMIT,
            price_e4=100_000,
        )
        blocked_place = await port.place(req_place, session=auth_tok)
        assert isinstance(blocked_place, NotSent)
        assert blocked_place.code == "E_SESSION_MISMATCH"
        assert blocked_place.retryable is False
        assert client.call_on_log == []

        # C1/C3 cancel during REPLAYING always targets native client_order_id (even with numeric broker sysid)
        req_cancel_uid = CancelRequest(
            cancel_key="c:20261217:1:000001",
            account_id="acc_s1",
            cid="20261217:1:000001",
            gateway_order_uid="0012345",
        )
        cancel_res = await port.cancel(req_cancel_uid, session=auth_tok)
        assert isinstance(cancel_res, CancelAck)
        assert cancel_res.cancel_uid == 88
        assert client.call_on_log[-1][0] is gen1
        sent_cancel_params = client.call_on_log[-1][2]
        assert isinstance(sent_cancel_params, w.CancelOrderParams)
        assert sent_cancel_params.order_uid is None and sent_cancel_params.client_order_id == "20261217:1:000001"

        # Transition to LIVE: place & C2 cancel (by cid) succeed on gen1
        client.simulate_live(cursors={"acc_s1": 20})
        live_tok1 = port.current_session(require_live=True)
        assert live_tok1 is not None and live_tok1.authenticated_only is False

        placed = await port.place(req_place, session=live_tok1)
        assert isinstance(placed, Placed)
        assert placed.order.cid == "20261217:1:000001"
        assert client.call_on_log[-1][0] is gen1
        _assert_no_float(placed)

        req_cancel_cid = CancelRequest(
            cancel_key="c:20261217:1:000002",
            account_id="acc_s1",
            cid="20261217:1:000001",
        )
        c2_res = await port.cancel(req_cancel_cid, session=live_tok1)
        assert isinstance(c2_res, CancelAck)
        sent_c2 = client.call_on_log[-1][2]
        assert isinstance(sent_c2, w.CancelOrderParams)
        assert sent_c2.order_uid is None and sent_c2.client_order_id == "20261217:1:000001"

        # Disconnect + reconnect to gen2: stale live_tok1 MUST return NotSent synchronously without calling _call_on
        prev_calls = len(client.call_on_log)
        client.simulate_disconnect()
        client.simulate_establish(2, gateway_id="gw-1", session_epoch="ep-1")
        client.simulate_live(cursors={"acc_s1": 22})

        stale_place = await port.place(req_place, session=live_tok1)
        stale_cancel = await port.cancel(req_cancel_cid, session=live_tok1)
        assert isinstance(stale_place, NotSent) and stale_place.code == "E_SESSION_MISMATCH"
        assert isinstance(stale_cancel, NotSent) and stale_cancel.code == "E_SESSION_MISMATCH"
        assert len(client.call_on_log) == prev_calls

        # Bogus foreign token also rejected
        bogus = SessionToken(domain=port.domain, session_gen="6:2", conn_instance="gw-1:999")
        assert isinstance(await port.place(req_place, session=bogus), NotSent)

        await port.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("exc", "expected_cls", "expected_retryable"),
    [
        (GatewayError(gw_const.E_TIMEOUT, "t/o", data={"outcome": "unknown"}), Unknown, None),
        (GatewayError(gw_const.E_AGENT_OFFLINE, "offline"), Unknown, None),
        (GatewayError(gw_const.E_BAD_FRAME, "bad"), Unknown, None),
        (GatewayError(gw_const.E_INTERNAL, "boom"), Unknown, None),
        (GatewayError(gw_const.E_SESSION_CLOSED, "drop", data={"outcome": "unknown"}), Unknown, None),
        (GatewayError(gw_const.E_SESSION_CLOSED, "pre", data={"outcome": "not_sent"}), NotSent, False),
        (GatewayError(gw_const.E_RISK_RATE, "rate"), NotSent, True),
        (GatewayError(gw_const.E_RISK_CANCEL_RATE, "cancel_rate"), NotSent, True),
        (GatewayError(gw_const.E_QMT_REJECTED, "rej"), NotSent, False),
        (GatewayError(gw_const.E_ORDER_TERMINAL, "done"), NotSent, False),
    ],
)
def test_place_and_cancel_3way_error_classification(
    exc: GatewayError,
    expected_cls: type[NotSent] | type[Unknown],
    expected_retryable: bool | None,
) -> None:
    async def run() -> None:
        port, box = _make_port()
        await port.open(_RecordingSink(), ["acc_s1"], "STORED")
        client = box[0]

        async def fail_rpc(*_args: Any) -> Any:
            raise exc

        client.call_on_impl = fail_rpc
        client.simulate_establish(1)
        client.simulate_live(cursors={"acc_s1": 1})
        tok = port.current_session(require_live=True)
        assert tok is not None

        p_out = await port.place(
            OrderRequest(
                cid="20261217:1:000001",
                account_id="acc_s1",
                biz=qp_enums.OrderBiz.BUY,
                symbol="600000.SH",
                qty=100,
                price_type=qp_enums.PriceType.LIMIT,
                price_e4=100_000,
            ),
            session=tok,
        )
        c_out = await port.cancel(
            CancelRequest(cancel_key="c:20261217:1:000001", account_id="acc_s1", cid="20261217:1:000001"),
            session=tok,
        )
        for out in (p_out, c_out):
            assert isinstance(out, expected_cls)
            assert out.code == exc.code
            if isinstance(out, NotSent):
                assert out.retryable is expected_retryable
            else:
                assert out.source == "gateway" and out.phase == "IN_FLIGHT"
        await port.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 4. lookup_order, scan_orders, scan_trades, read_stream, account_view
# ---------------------------------------------------------------------------


def test_lookup_order_found_and_not_found_in_scope() -> None:
    async def run() -> None:
        port, box = _make_port()
        await port.open(_RecordingSink(), ["acc_s1"], "STORED")
        client = box[0]
        client.simulate_establish(1)
        client.simulate_live()

        target = _order_snap(order_uid=301, strategy_id="qpx-g1", client_order_id="20261217:1:000009")
        other = _order_snap(order_uid=300, strategy_id="qpx-g1", client_order_id="20261217:1:000001")
        client.query_orders_pages[("20261216", "qpx-g1", 0)] = [other]
        client.query_orders_pages[("20261217", "qpx-g1", 0)] = [target]

        found = await port.lookup_order(
            account_id="acc_s1",
            cid="20261217:1:000009",
            trading_days=("20261216", "20261217"),
        )
        assert found.status == "FOUND"
        assert found.order is not None and found.order.cid == "20261217:1:000009"
        assert found.scope.owner == "qpx-g1"
        assert found.scope.pages == 2
        assert found.scope.truncated is False
        assert found.scope.trading_days == ("20261216", "20261217")
        assert all(c["strategy_id"] == "qpx-g1" and c["limit"] == 1000 for c in client.query_orders_calls)
        _assert_no_float(found)

        missing = await port.lookup_order(
            account_id="acc_s1",
            cid="20261217:1:999999",
            trading_days=("20261216", "20261217"),
        )
        assert missing.status == "NOT_FOUND_IN_SCOPE"
        assert missing.order is None
        assert missing.scope.owner == "qpx-g1"
        assert missing.scope.pages == 2
        assert missing.scope.truncated is False
        _assert_no_float(missing)

        await port.close()

    asyncio.run(run())


def test_scan_orders_trades_read_stream_and_account_view() -> None:
    async def run() -> None:
        port, box = _make_port()
        await port.open(_RecordingSink(), ["acc_s1"], "STORED")
        client = box[0]
        client.simulate_establish(1)
        client.simulate_live()

        # scan_orders MUST pass strategy_id=None and compute truncated = (len == limit)
        own_o = _order_snap(order_uid=1, strategy_id="qpx-g1", client_order_id="20261217:1:000001")
        ext_o = _order_snap(order_uid=2, strategy_id="manual", client_order_id="m-1")
        client.query_orders_pages[("20261217", None, 0)] = [own_o, ext_o]
        opage = await port.scan_orders(account_id="acc_s1", trading_day="20261217", page=PageReq(offset=0, limit=2))
        assert client.query_orders_calls[-1]["strategy_id"] is None
        assert len(opage.items) == 2
        assert isinstance(opage.items[0].order_key, OwnOrderKey)
        assert isinstance(opage.items[1].order_key, ExtOrderKey)
        assert opage.truncated is True
        assert opage.next_offset == 2
        _assert_no_float(opage)

        # scan_trades
        client.query_trades_pages[("20261217", 0)] = [_trade_rep(trade_uid=700)]
        tpage = await port.scan_trades(account_id="acc_s1", trading_day="20261217", page=PageReq(offset=0, limit=10))
        assert client.query_trades_calls[-1]["strategy_id"] is None
        assert len(tpage.items) == 1
        assert tpage.truncated is False
        assert tpage.next_offset is None
        _assert_no_float(tpage)

        # read_stream decodes JSON and msgpack EventRecordDTO payloads
        client.read_events_records = [
            w.EventRecordDTO(
                account_id="acc_s1",
                seq=11,
                pseq=10,
                own="qpx-g1",
                type="order_update",
                order_uid=1,
                ts_us=1_700_000_001_000_000,
                payload=msgspec.Raw(msgspec.json.encode(own_o)),
            ),
            w.EventRecordDTO(
                account_id="acc_s1",
                seq=12,
                pseq=11,
                own="qpx-g1",
                type="trade",
                order_uid=1,
                ts_us=1_700_000_002_000_000,
                payload=msgspec.Raw(msgspec.msgpack.encode(_trade_rep(trade_uid=701))),
            ),
        ]
        spage = await port.read_stream(account_id="acc_s1", after_seq=10, limit=2)
        assert client.read_events_calls[-1] == {"account_id": "acc_s1", "after_seq": 10, "limit": 2, "owner": None}
        assert len(spage.facts) == 2
        assert isinstance(spage.facts[0], OrderFact)
        assert isinstance(spage.facts[1], TradeFact)
        assert spage.next_seq == 12
        assert spage.truncated is True
        _assert_no_float(spage)

        # account_view: STOCK skips get_debts; CREDIT calls get_debts
        client.asset_result = w.GetAssetResultDTO(
            account_type=gw_enums.AccountType.STOCK,
            stock=gw_models.StockAsset(
                account_id="acc_s1",
                account_type="STOCK",
                total_asset_e4=10_000_000_000,
                available_cash_e4=8_000_000_000,
                frozen_cash_e4=0,
                market_value_e4=2_000_000_000,
                obs_us=1_700_000_005_000_000,
            ),
        )
        stock_view = await port.account_view(account_id="acc_s1", max_age_ms=1000)
        assert client.debts_called == 0
        assert stock_view.debts.value == ()
        assert stock_view.asset.freshness == "FRESH" and stock_view.asset.complete is True
        _assert_no_float(stock_view)

        client.asset_result = w.GetAssetResultDTO(
            account_type=gw_enums.AccountType.CREDIT,
            credit=gw_models.CreditAsset(
                account_id="acc_c1",
                account_type="CREDIT",
                total_asset_e4=20_000_000_000,
                available_cash_e4=5_000_000_000,
                collateral_buy_available_e4=4_000_000_000,
                fin_debt_e4=1_000_000_000,
                maintenance_ratio_bp=24_000,
                obs_us=1_700_000_005_000_000,
            ),
        )
        client.debts_result = w.GetDebtsResultDTO(
            debts=[gw_models.CreditDebt(kind="FIN", compact_id="C-9", orig_amount_e4=1_000_000_000)]
        )
        credit_view = await port.account_view(account_id="acc_c1", max_age_ms=1000)
        assert client.debts_called == 1
        assert credit_view.debts.value is not None and len(credit_view.debts.value) == 1
        _assert_no_float(credit_view)

        await port.close()

    asyncio.run(run())


def test_package_exports_and_segment_seeding() -> None:
    import qp_broker_qmt

    for name in (
        "QmtBrokerConfig",
        "QmtDataConfig",
        "QmtMonitorConfig",
        "QmtBrokerPort",
        "QmtMarketDataSource",
        "QmtMonitorEventPort",
    ):
        assert name in qp_broker_qmt.__all__
        assert hasattr(qp_broker_qmt, name)

    async def run() -> None:
        port, box = _make_port(boot_seq=2)
        with pytest.raises(ValueError, match="non-negative int"):
            port.seed_segments({"acc_s1": -1})
        with pytest.raises(ValueError, match="non-negative int"):
            port.seed_segments({"acc_s1": True})

        port.seed_segments({"acc_s1": 3})
        sink = _RecordingSink()
        await port.open(sink, ["acc_s1"], "STORED")
        with pytest.raises(RuntimeError, match="open"):
            port.seed_segments({"acc_s1": 4})

        client = box[0]
        client.simulate_establish(1, gateway_id="gw-1", session_epoch="ep-2", cursors={"acc_s1": 5})
        assert client.handlers.on_event is not None
        res = client.handlers.on_event(
            NbEvent(
                acc="acc_s1",
                seq=6,
                pseq=5,
                type="order_update",
                ts_us=1_700_000_001_000_000,
                payload=_order_snap(),
                own="qpx-g1",
            )
        )
        assert res is not None
        await res
        client.simulate_live(cursors={"acc_s1": 6})
        await asyncio.sleep(0)

        order_fact = next(f for f in sink.facts if isinstance(f, OrderFact))
        replay_done = next(f for f in sink.facts if isinstance(f, ReplayDoneFact))
        assert order_fact.coord.segment == 3
        assert replay_done.coord.segment == 3

        assert client.handlers.on_resync is not None
        r_res = client.handlers.on_resync("acc_s1", 1, "server_resync")
        assert r_res is not None
        await r_res
        resync = next(f for f in sink.facts if isinstance(f, ResyncFact))
        assert (resync.coord.segment, resync.coord.seq, resync.next_seq) == (4, 0, 1)

        await port.close()

    asyncio.run(run())
