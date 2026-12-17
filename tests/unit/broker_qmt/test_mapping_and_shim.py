"""Unit tests for qp_broker_qmt config, _sdk_shim (G-SDK-1/2), and pure DTO/error mapping."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import msgspec
import pytest
from qmt_gateway import constants as gw_const
from qmt_gateway.domain import enums as gw_enums
from qmt_gateway.domain import models as gw_models
from qmt_gateway.domain import nb_wire as w
from qmt_gateway.errors import GatewayError
from qmt_gateway.sdk.client import GatewayClient
from qmt_gateway.sdk.types import ClientState, NbEvent

from qp_broker_qmt import QmtBrokerConfig, QmtDataConfig, QmtMonitorConfig, TlsClientSettings, ZmqClientSettings
from qp_broker_qmt import mapping as m
from qp_broker_qmt._sdk_shim import SdkShim, check_client_seams
from qp_contracts import enums as qp_enums
from qp_contracts.ids import is_valid
from qp_contracts.model.common import ExecDomain, SessionToken, StreamCoord
from qp_contracts.model.facts import CancelResultFact, ExtOrderKey, OrderFact, OwnOrderKey, SessionFact, TradeFact
from qp_contracts.model.order import CancelRequest, NotSent, OrderRequest, Unknown

DOMAIN = ExecDomain(broker_id="qmt", gateway_id="gw-prod-1", identity="qpx-main")
COORD = StreamCoord(
    domain=DOMAIN,
    session_gen="7:1",
    account_id="acc_stock_1",
    epoch="ep-2026-12-17",
    segment=1,
    seq=42,
    pseq=41,
)


def _assert_no_float(obj: object, path: str = "root") -> None:
    """Recursively verify zero float instances exist anywhere inside a qp_contracts DTO."""
    assert not isinstance(obj, float), f"float leaked into qp_contracts DTO at {path}: {obj!r}"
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


def _sample_order_snapshot(
    *,
    strategy_id: str = "qpx-main",
    client_order_id: str = "20261217:1:000001",
    order_uid: int = 1001,
    state: gw_enums.OrderState = gw_enums.OrderState.ACCEPTED,
    cancel_state: gw_enums.CancelState = gw_enums.CancelState.NONE,
    reject_code: str | None = None,
) -> gw_models.OrderSnapshot:
    return gw_models.OrderSnapshot(
        order_uid=order_uid,
        version=3,
        strategy_id=strategy_id,
        client_order_id=client_order_id,
        account_id="acc_stock_1",
        account_type=gw_enums.AccountType.STOCK,
        symbol="600000.SH",
        exchange="SH",
        biz=gw_enums.OrderBiz.BUY,
        risk_class=gw_enums.RiskClass.OPEN_LONG,
        side=gw_enums.Side.BUY,
        price_type=gw_enums.PriceType.LIMIT,
        price_e4=105_000,
        qty=500,
        state=state,
        state_source=gw_enums.StateSource.BROKER,
        cancel_state=cancel_state,
        filled_qty=200,
        filled_amount_e4=21_000_000,
        avg_price_e4=105_000,
        broker_tag="TAG00000001",
        broker_order_id="BRK-9901",
        reject_code=reject_code,
        created_us=1_700_000_000_000_000,
        updated_us=1_700_000_001_000_000,
    )


# ---------------------------------------------------------------------------
# 1. Config validation & secret hygiene
# ---------------------------------------------------------------------------


def test_configs_validate_and_hide_secret_from_repr(tmp_path: Path) -> None:
    qpx_seq = str(tmp_path / "qpx.seq.json")
    qpm_seq = str(tmp_path / "qpm.seq.json")
    tok_qpx = "synthetic-test-val-01"
    tok_qpd = "synthetic-test-val-02"
    tok_qpm = "synthetic-test-val-03"

    bcfg = QmtBrokerConfig(
        url="tcp://127.0.0.1:9001",
        identity="qpx-main",
        secret=tok_qpx,
        gateway_id="gw-prod-1",
        seq_store_path=qpx_seq,
        boot_seq=5,
        orders_per_min=120,
        cancels_per_min=60,
        cancel_propagation_ms=250,
    )
    assert bcfg.domain == DOMAIN
    assert tok_qpx not in repr(bcfg)
    kw = bcfg.client_kwargs()
    assert kw["expected_gateway_id"] == "gw-prod-1"
    assert kw["seq_store_path"] == qpx_seq
    assert kw["trade_timeout_s"] == 5.0

    dcfg = QmtDataConfig(
        url="tcp://127.0.0.1:9001",
        identity="qpd-main",
        secret=tok_qpd,
        gateway_id="gw-prod-1",
        accounts=("acc_stock_1",),
        supported_adjust_modes=frozenset({"NONE", "FRONT_RATIO", "BACK"}),
    )
    assert tok_qpd not in repr(dcfg)
    assert dcfg.effective_adjust_modes == frozenset({"NONE", "FRONT_RATIO"})
    assert dcfg.client_kwargs()["seq_store_path"] is None

    mcfg = QmtMonitorConfig(
        url="tcp://127.0.0.1:9001",
        identity="qpm-main",
        secret=tok_qpm,
        gateway_id="gw-prod-1",
        seq_store_path=qpm_seq,
        exec_identity="qpx-main",
        exec_seq_store_path=qpx_seq,
    )
    assert tok_qpm not in repr(mcfg)
    assert mcfg.domain.identity == "qpm-main"


def test_config_repr_hides_inline_zmq_and_tls_secrets(tmp_path: Path) -> None:
    tok = "synthetic-test-val-04"
    zmq_priv = "synthetic-curve-" + "key-99"
    tls_key = str(tmp_path / "client-private.key")
    zmq_cfg = ZmqClientSettings(secret_key=zmq_priv)
    tls_cfg = TlsClientSettings(key_file=tls_key)

    configs = (
        QmtBrokerConfig(
            url="zmq+tcp://127.0.0.1:9001",
            identity="qpx-main",
            secret=tok,
            gateway_id="gw-prod-1",
            zmq=zmq_cfg,
            tls=tls_cfg,
        ),
        QmtDataConfig(
            url="zmq+tcp://127.0.0.1:9001",
            identity="qpd-main",
            secret=tok,
            gateway_id="gw-prod-1",
            accounts=("acc_stock_1",),
            zmq=zmq_cfg,
            tls=tls_cfg,
        ),
        QmtMonitorConfig(
            url="zmq+tcp://127.0.0.1:9001",
            identity="qpm-main",
            secret=tok,
            gateway_id="gw-prod-1",
            zmq=zmq_cfg,
            tls=tls_cfg,
        ),
    )
    for cfg in configs:
        rendered = repr(cfg)
        assert tok not in rendered
        assert zmq_priv not in rendered
        assert tls_key not in rendered
        assert "zmq=" not in rendered
        assert "tls=" not in rendered


def test_config_rejects_float_rate_limits_and_monitor_collisions(tmp_path: Path) -> None:
    tok = "synthetic-test-val-00"
    shared_seq = str(tmp_path / "shared.seq.json")

    with pytest.raises(ValueError, match="orders_per_min"):
        QmtBrokerConfig(
            url="tcp://127.0.0.1:9001",
            identity="qpx-main",
            secret=tok,
            gateway_id="gw-1",
            orders_per_min=10.5,  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="cancels_per_min"):
        QmtBrokerConfig(
            url="tcp://127.0.0.1:9001",
            identity="qpx-main",
            secret=tok,
            gateway_id="gw-1",
            cancels_per_min=True,  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="exec_identity"):
        QmtMonitorConfig(
            url="tcp://127.0.0.1:9001",
            identity="qpx-main",
            secret=tok,
            gateway_id="gw-1",
            exec_identity="qpx-main",
        )
    with pytest.raises(ValueError, match="seq_store_path"):
        QmtMonitorConfig(
            url="tcp://127.0.0.1:9001",
            identity="qpm-main",
            secret=tok,
            gateway_id="gw-1",
            seq_store_path=shared_seq,
            exec_identity="qpx-main",
            exec_seq_store_path=shared_seq,
        )


# ---------------------------------------------------------------------------
# 2. Pure enum, DTO, and zero-float mapping tests
# ---------------------------------------------------------------------------


def test_enum_and_protocol_mappings_exhaustive() -> None:
    for e in gw_enums.AccountType:
        assert m.to_qp_account_type(e).value == e.value
    for e in gw_enums.Side:
        assert m.to_qp_side(e).value == e.value
    for e in gw_enums.OrderBiz:
        qp_b = m.to_qp_order_biz(e)
        assert qp_b.value == e.value
        assert m.to_gw_order_biz(qp_b) is e
    for e in gw_enums.RiskClass:
        assert m.to_qp_risk_class(e).value == e.value
    for e in gw_enums.PriceType:
        qp_p = m.to_qp_price_type(e)
        assert qp_p.value == e.value
        assert m.to_gw_price_type(qp_p) is e
    for e in gw_enums.InstrumentClass:
        assert m.to_qp_instrument_class(e).value == e.value
    for e in gw_enums.OrderState:
        assert m.to_qp_order_state(e).value == e.value
    for e in gw_enums.StateSource:
        assert m.to_qp_state_source(e).value == e.value
    for e in gw_enums.CancelState:
        assert m.to_qp_cancel_state(e).value == e.value
    for e in gw_enums.AccountReadiness:
        assert m.to_qp_readiness(e).value == e.value

    assert m.to_gw_dividend_type("NONE") == "none"
    assert m.to_gw_dividend_type("FRONT_RATIO") == "front_ratio"
    assert m.to_qp_resync_reason("server_resync") == "SERVER_RESYNC"
    assert m.to_qp_resync_reason("visibility_changed") == "VISIBILITY_CHANGED"
    assert m.to_qp_exchange("SSE") == "SH"
    assert m.to_qp_exchange("SZSE") == "SZ"
    assert m.to_qp_exchange("", symbol="000001.SZ") == "SZ"


def test_outbound_request_params_mapping() -> None:
    req = OrderRequest(
        cid="20261217:1:000001",
        account_id="acc_stock_1",
        biz=qp_enums.OrderBiz.BUY,
        symbol="600000.SH",
        qty=200,
        price_type=qp_enums.PriceType.LIMIT,
        price_e4=100_000,
        tags={"strat": "alpha"},
    )
    p = m.to_place_order_params(req)
    assert p.account_id == "acc_stock_1"
    assert p.client_order_id == "20261217:1:000001"
    assert p.biz is gw_enums.OrderBiz.BUY
    assert p.price_type is gw_enums.PriceType.LIMIT
    assert p.price_e4 == 100_000
    assert p.tags == {"strat": "alpha"}

    c_uid = m.to_cancel_order_params(
        CancelRequest(
            cancel_key="c:20261217:1:000001",
            account_id="acc_stock_1",
            cid="20261217:1:000001",
            gateway_order_uid="9001",
        )
    )
    assert c_uid.order_uid == 9001
    assert c_uid.client_order_id is None
    assert c_uid.client_cancel_id == "c:20261217:1:000001"

    c_cid = m.to_cancel_order_params(
        CancelRequest(
            cancel_key="c:20261217:1:000002",
            account_id="acc_stock_1",
            cid="20261217:1:000001",
        )
    )
    assert c_cid.order_uid is None
    assert c_cid.client_order_id == "20261217:1:000001"

    # Non-numeric broker_order_id in gateway_order_uid (as persisted by AccountActor) falls back to cid
    c_brk = m.to_cancel_order_params(
        CancelRequest(
            cancel_key="c:20261217:1:000003",
            account_id="acc_stock_1",
            cid="20261217:1:000001",
            gateway_order_uid="BRK-102",
        )
    )
    assert c_brk.order_uid is None
    assert c_brk.client_order_id == "20261217:1:000001"


def test_order_trade_ack_and_status_fact_mapping_and_ownership() -> None:
    own_snap = _sample_order_snapshot(strategy_id="qpx-main", client_order_id="20261217:1:000001")
    own_fact = m.map_order_snapshot(own_snap, coord=COORD)
    assert isinstance(own_fact.order_key, OwnOrderKey)
    assert own_fact.order_key.cid == "20261217:1:000001"
    assert own_fact.cid == "20261217:1:000001"
    _assert_no_float(own_fact)

    # Foreign / manual order must map to ExtOrderKey and never extrapolate own cid
    ext_snap = _sample_order_snapshot(strategy_id="manual-desk", client_order_id="manual-99", order_uid=2002)
    ext_fact = m.map_order_snapshot(ext_snap, coord=COORD)
    assert isinstance(ext_fact.order_key, ExtOrderKey)
    assert ext_fact.order_key.scope == "manual-desk"
    assert ext_fact.order_key.order_uid == "2002"
    assert ext_fact.cid is None
    _assert_no_float(ext_fact)

    tr = gw_models.TradeReport(
        trade_uid=501,
        order_uid=1001,
        strategy_id="qpx-main",
        client_order_id="20261217:1:000001",
        account_id="acc_stock_1",
        symbol="600000.SH",
        exchange="SH",
        trading_day="20261217",
        side=gw_enums.Side.BUY,
        biz=gw_enums.OrderBiz.BUY,
        price_e4=105_000,
        qty=200,
        amount_e4=21_000_000,
        commission_e4=5_000,
        broker_trade_id="TR-1",
        broker_order_id="BRK-9901",
        source="BROKER",
        recv_us=1_700_000_002_000_000,
    )
    ev_tr = NbEvent(acc="acc_stock_1", seq=42, pseq=41, type="trade", ts_us=tr.recv_us, payload=tr, own="qpx-main")
    tf = m.map_nb_event(ev_tr, domain=DOMAIN, session_gen="7:1", epoch="ep-1", segment=1)
    assert isinstance(tf, TradeFact)
    assert isinstance(tf.order_key, OwnOrderKey)
    assert tf.commission_obs_e4 == 5_000
    _assert_no_float(tf)

    cancel_ack = gw_models.AckPayload(
        kind="CANCEL",
        accepted=True,
        order=_sample_order_snapshot(cancel_state=gw_enums.CancelState.ACCEPTED),
        cancel_uid=77,
    )
    cf = m.map_ack_payload(cancel_ack, coord=COORD, cancel_key="c:20261217:1:000001")
    assert isinstance(cf, CancelResultFact)
    assert cf.cancel_uid == 77
    assert cf.accepted is True
    assert cf.cancel_state is qp_enums.CancelState.ACCEPTED
    _assert_no_float(cf)

    place_ack = gw_models.AckPayload(kind="PLACE", accepted=True, order=own_snap)
    pf = m.map_ack_payload(place_ack, coord=COORD)
    assert isinstance(pf, OrderFact)
    _assert_no_float(pf)

    placed = m.map_place_result(w.PlaceOrderResultDTO(order=own_snap, ack_seq=42, duplicate=True), coord=COORD)
    assert placed.duplicate is True
    _assert_no_float(placed)

    cack = m.map_cancel_result(
        w.CancelOrderResultDTO(cancel_uid=77, order=own_snap, cancel_state=gw_enums.CancelState.SENT, ack_seq=43),
        cancel_key="c:20261217:1:000001",
        coord=COORD,
    )
    assert cack.cancel_uid == 77
    _assert_no_float(cack)

    rf = m.map_account_status(
        w.AccountStatusDTO(
            account_id="acc_stock_1",
            account_type=gw_enums.AccountType.STOCK,
            readiness=gw_enums.AccountReadiness.READY,
            state_ver=9,
            ts_us=1_700_000_000_000_000,
        ),
        domain=DOMAIN,
    )
    assert rf.readiness is qp_enums.Readiness.READY
    assert rf.state_ver == 9
    _assert_no_float(rf)


def test_account_view_and_market_dtos_zero_float() -> None:
    stock_asset = w.GetAssetResultDTO(
        account_type=gw_enums.AccountType.STOCK,
        stock=gw_models.StockAsset(
            account_id="acc_stock_1",
            account_type="STOCK",
            total_asset_e4=10_000_000_000,
            available_cash_e4=5_000_000_000,
            frozen_cash_e4=100_000_000,
            market_value_e4=4_900_000_000,
            obs_us=1_700_000_000_000_000,
        ),
    )
    positions = w.GetPositionsResultDTO(
        positions=[
            gw_models.Position(
                account_id="acc_stock_1",
                symbol="600000.SH",
                total_qty=1000,
                available_qty=800,
                frozen_qty=200,
                cost_price_e4=101_200,
                last_price_e4=105_000,
                market_value_e4=105_000_000,
                obs_us=1_700_000_000_500_000,
            )
        ]
    )
    stock_view = m.build_account_view(
        account_id="acc_stock_1",
        asset_dto=stock_asset,
        positions_dto=positions,
        debts_dto=None,
        fetched_us=1_700_000_001_000_000,
    )
    assert stock_view.asset.value is not None
    assert stock_view.asset.value.cash_e4 == 5_000_000_000
    assert stock_view.debts.value == ()
    _assert_no_float(stock_view)

    credit_asset = w.GetAssetResultDTO(
        account_type=gw_enums.AccountType.CREDIT,
        credit=gw_models.CreditAsset(
            account_id="acc_credit_1",
            account_type="CREDIT",
            total_asset_e4=20_000_000_000,
            available_cash_e4=3_000_000_000,
            collateral_buy_available_e4=2_500_000_000,
            fin_debt_e4=1_000_000_000,
            maintenance_ratio_bp=23_500,
            obs_us=1_700_000_000_000_000,
        ),
    )
    debts = w.GetDebtsResultDTO(
        debts=[
            gw_models.CreditDebt(
                kind="FIN",
                compact_id="C-001",
                symbol="600000.SH",
                open_date="20261201",
                due_date="20270601",
                orig_amount_e4=1_000_000_000,
                remaining_amount_e4=1_000_000_000,
                rate_bp=835,
            )
        ]
    )
    credit_view = m.build_account_view(
        account_id="acc_credit_1",
        asset_dto=credit_asset,
        positions_dto=w.GetPositionsResultDTO(positions=[]),
        debts_dto=debts,
        fetched_us=1_700_000_001_000_000,
    )
    assert credit_view.debts.value is not None and len(credit_view.debts.value) == 1
    _assert_no_float(credit_view)

    quote = m.map_quote(
        gw_models.QuoteSnapshot(
            symbol="600000.SH",
            level="LEVEL_1",
            exch_ts_ms=1_700_000_000_000,
            recv_us=1_700_000_000_123_000,
            last_e4=105_000,
            pre_close_e4=104_000,
            bid_px_e4=[104_900],
            bid_vol=[500],
            ask_px_e4=[105_000],
            ask_vol=[600],
            stale=False,
        ),
        source="qmt_qpd",
        src_gen=2,
        age_ms=12,
    )
    assert quote.prev_close_e4 == 104_000
    assert quote.age_ms == 12
    _assert_no_float(quote)

    meta = m.map_instrument_detail(
        w.NbInstrumentDetail(
            symbol="510300.SH",
            exchange="SH",
            price_tick_e4=10,
            up_limit_e4=45_000,
            down_limit_e4=36_000,
            suspended=False,
        ),
        source="qmt_qpd",
    )
    assert meta.inst_class is qp_enums.InstrumentClass.ETF
    assert meta.t0 is True
    assert meta.lot == 100
    _assert_no_float(meta)

    div = m.map_dividend_factor(
        "600000.SH",
        gw_models.DividendFactor(
            ex_date="20260615",
            ex_ts_ms=1_781_481_600_000,
            interest_e4=3_200,
            allot_price_e4=0,
            stock_bonus_bp=0,
            stock_gift_bp=0,
            allot_num_bp=0,
            dr_e8=98_500_000,
        ),
        source="qmt_qpd",
    )
    assert div is not None and div.factor_e8 == 98_500_000
    _assert_no_float(div)

    job = m.map_download_job(
        w.NbDownloadJob(
            job_id="dl-1",
            state="DONE",
            total=10,
            done=10,
            failed=[],
            queued_us=1_700_000_000_000_000,
        )
    )
    assert job.state == "DONE"
    _assert_no_float(job)


def test_market_table_float64_to_e4_and_error_guards() -> None:
    # Out-of-order + duplicate (end-labelled) timestamps + float64 cells
    table = w.NbMarketTable(
        columns=["open", "high", "low", "close", "volume", "amount"],
        index=["20261217094000", "20261217093500", "20261217093500"],
        rows=[
            [10.25, 10.30, 10.20, 10.28, 1200.0, 12336.0],
            [10.10, 10.20, 10.05, 10.15, 800.0, 8120.0],
            [10.12, 10.22, 10.08, 10.18, 900.0, 9162.0],
        ],
    )
    bars = m.map_market_table_bars("600000.SH", "5m", table, source="qmt_qpd", src_gen=1)
    assert len(bars) == 2
    assert bars[0].bar_start_us < bars[1].bar_start_us
    assert bars[0].open_e4 == 101_200
    assert bars[1].close_e4 == 102_800
    assert bars[1].volume == 1200
    assert bars[1].amount_e4 == 123_360_000
    for bar in bars:
        _assert_no_float(bar)

    # NaN/None OHLC -> E_BAD_DATA
    bad_nan = w.NbMarketTable(
        columns=["open", "high", "low", "close"],
        index=["20261217"],
        rows=[[float("nan"), 10.5, 10.0, 10.2]],
    )
    with pytest.raises(m.MappingError) as exc_nan:
        m.map_market_table_bars("600000.SH", "1d", bad_nan, source="qmt_qpd", src_gen=1)
    assert exc_nan.value.code == "E_BAD_DATA"

    bad_none = w.NbMarketTable(
        columns=["open", "high", "low", "close"],
        index=["20261217"],
        rows=[[None, 10.5, 10.0, 10.2]],
    )
    with pytest.raises(m.MappingError) as exc_none:
        m.map_market_table_bars("600000.SH", "1d", bad_none, source="qmt_qpd", src_gen=1)
    assert exc_none.value.code == "E_BAD_DATA"

    # Non-positive OHLC after front adjustment -> E_ADJUST_RANGE
    bad_adj = w.NbMarketTable(
        columns=["open", "high", "low", "close"],
        index=["20261217"],
        rows=[[-0.5, 1.0, -0.8, 0.2]],
    )
    with pytest.raises(m.MappingError) as exc_adj:
        m.map_market_table_bars(
            "600000.SH", "1d", bad_adj, source="qmt_qpd", src_gen=1, adjust_mode="FRONT_RATIO"
        )
    assert exc_adj.value.code == "E_ADJUST_RANGE"

    # Missing required columns -> E_BAD_DATA
    missing_col = w.NbMarketTable(columns=["open", "close"], index=["20261217"], rows=[[10.0, 10.1]])
    with pytest.raises(m.MappingError) as exc_col:
        m.map_market_table_bars("600000.SH", "1d", missing_col, source="qmt_qpd", src_gen=1)
    assert exc_col.value.code == "E_BAD_DATA"

    # Zero-float helpers and runtime rejection if a float ever slips into an int field
    assert m.safe_float_to_e4(12.3456) == 123_456
    assert m.safe_float_to_e4(float("nan")) is None
    assert m.safe_float_to_e4(float("inf")) is None
    assert m.safe_float_to_e4(True) is None
    assert m.safe_float_to_e8(0.985) == 98_500_000
    assert m.safe_float_to_e8(float("nan")) is None

    bad_pos = gw_models.Position(
        account_id="acc_stock_1",
        symbol="600000.SH",
        total_qty=100,
        available_qty=100,
        cost_price_e4=10.5,  # type: ignore[arg-type]
        obs_us=1_700_000_000_000_000,
    )
    with pytest.raises(m.MappingError) as exc_flt:
        m.map_position(bad_pos)
    assert exc_flt.value.code == "E_BAD_DATA"


# ---------------------------------------------------------------------------
# 3. 3-way trade error classification (§3.1.1)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "data"),
    [
        (gw_const.E_TIMEOUT, {"outcome": "unknown"}),
        (gw_const.E_TIMEOUT, None),
        (gw_const.E_AGENT_OFFLINE, None),
        (gw_const.E_BAD_FRAME, {"outcome": "unknown"}),
        (gw_const.E_BAD_FRAME, None),
        (gw_const.E_INTERNAL, None),
        (gw_const.E_SESSION_CLOSED, {"outcome": "unknown"}),
        (gw_const.E_SESSION_CLOSED, None),
        (gw_const.E_QMT_EXCEPTION, None),
        ("E_FUTURE_UNRECOGNIZED", None),
        # Explicit unknown outcome ALWAYS wins even for normally NotSent codes
        (gw_const.E_RISK_RATE, {"outcome": "unknown"}),
        (gw_const.E_IDEMPOTENCY_CONFLICT, {"outcome": "unknown"}),
    ],
)
def test_classify_trade_error_uncertain_always_unknown(code: str, data: dict[str, Any] | None) -> None:
    out = m.classify_trade_error(GatewayError(code, "uncertain", data=data))
    assert isinstance(out, Unknown)
    assert out.source == "gateway"
    assert out.phase == "IN_FLIGHT"
    assert out.code == code


@pytest.mark.parametrize(
    ("code", "data", "expected_retryable"),
    [
        (gw_const.E_SESSION_CLOSED, {"outcome": "not_sent"}, False),
        (gw_const.E_INVALID_PARAM, {"outcome": "not_sent"}, False),
        (gw_const.E_INVALID_PARAM, None, False),
        (gw_const.E_RISK_RATE, None, True),
        (gw_const.E_RISK_CANCEL_RATE, None, True),
        (gw_const.E_BUSY, None, True),
        (gw_const.E_RISK_PAUSED, None, False),
        (gw_const.E_RISK_NOTIONAL, None, False),
        (gw_const.E_QMT_REJECTED, None, False),
        (gw_const.E_UNKNOWN_ACCOUNT, None, False),
        (gw_const.E_ACCOUNT_NOT_READY, None, False),
        (gw_const.E_SAFE_MODE, None, False),
        (gw_const.E_ORDER_NOT_FOUND, None, False),
        (gw_const.E_ORDER_TERMINAL, None, False),
        (gw_const.E_QMT_CANCEL_FAILED, None, False),
        (gw_const.E_QMT_API_UNAVAILABLE, None, False),
        (gw_const.E_QMT_PERMISSION, None, False),
        (gw_const.E_IDEMPOTENCY_CONFLICT, {"reason": "conflict"}, False),
    ],
)
def test_classify_trade_error_explicit_not_sent(
    code: str,
    data: dict[str, Any] | None,
    expected_retryable: bool,
) -> None:
    out = m.classify_trade_error(GatewayError(code, "rejected", data=data))
    assert isinstance(out, NotSent)
    assert out.code == code
    assert out.retryable is expected_retryable


# ---------------------------------------------------------------------------
# 4. _sdk_shim: structural self-check, G-SDK-1, and G-SDK-2
# ---------------------------------------------------------------------------


@dataclass
class _FakeGen:
    n: int
    usable: bool = True


@dataclass
class _FakeBook:
    gateway_id: str | None = "gw-prod-1"
    session_epoch: str = "ep-2026-12-17"
    observe_all: bool = False


@dataclass
class _FakeGatewayClient:
    state: ClientState = ClientState.CLOSED
    _gen: _FakeGen | None = None
    _book: _FakeBook = field(default_factory=_FakeBook)
    calls: list[tuple[_FakeGen, str, msgspec.Struct, float | None, dict[str, Any]]] = field(default_factory=list)

    async def _call_on(
        self,
        gen: _FakeGen,
        method: str,
        params: msgspec.Struct,
        timeout: float | None,
        extra: dict[str, Any],
    ) -> str:
        self.calls.append((gen, method, params, timeout, extra))
        return f"ok:{method}:gen={gen.n}"


def test_real_gateway_client_passes_shim_structural_self_check() -> None:
    """Prove the pinned qmt-gateway-sdk==0.1.0 GatewayClient exposes all seams SdkShim relies on."""
    client = GatewayClient(
        "tcp://127.0.0.1:19999",
        "qpx-test",
        "synthetic-test-val-99",
        accounts=["acc_stock_1"],
    )
    res = check_client_seams(client)
    assert res.ok is True
    assert res.auth_metadata_before_replay == "VERIFIED"
    assert res.session_bound_send == "VERIFIED"
    assert res.missing == ()

    shim = SdkShim(client, domain=DOMAIN, boot_seq=3)
    assert shim.verified is True
    assert shim.current_session(require_live=False) is None


@pytest.mark.parametrize("drop_attr", ["_gen", "_book", "_call_on", "state"])
def test_shim_degrades_to_unverified_when_private_seam_missing(drop_attr: str) -> None:
    class _BrokenClient:
        state = ClientState.LIVE
        _gen = _FakeGen(n=1, usable=True)
        _book = _FakeBook()

        async def _call_on(self, *args: Any, **kwargs: Any) -> Any:
            return "never"

    broken = _BrokenClient()
    delattr(_BrokenClient, drop_attr)

    shim = SdkShim(broken, domain=DOMAIN, boot_seq=1)
    assert shim.verified is False
    assert shim.auth_metadata_before_replay == "UNVERIFIED"
    assert shim.session_bound_send == "UNVERIFIED"
    assert shim.seams.missing
    assert shim.on_connection_state(ClientState.REPLAYING) is None
    assert shim.current_session(require_live=False) is None

    fake_tok = SessionToken(domain=DOMAIN, session_gen="1:1", conn_instance="gw-prod-1:1")
    out = asyncio.run(
        shim.call_on(
            session=fake_tok,
            require_live=True,
            method="place_order",
            params=w.SysPingParams(),
        )
    )
    assert isinstance(out, NotSent)
    assert out.code == "E_SESSION_MISMATCH"
    assert out.retryable is False


def test_shim_degrades_when_book_missing_required_fields() -> None:
    class _PartialBook:
        gateway_id = "gw-1"

    class _Client:
        state = ClientState.REPLAYING
        _gen = _FakeGen(n=1)
        _book = _PartialBook()

        async def _call_on(self, *args: Any, **kwargs: Any) -> Any:
            return None

    res = check_client_seams(_Client())
    assert res.ok is False
    assert res.auth_metadata_before_replay == "UNVERIFIED"
    assert res.session_bound_send == "UNVERIFIED"
    assert "_book.session_epoch" in res.missing
    assert "_book.observe_all" in res.missing


def test_shim_gsdk1_authenticated_fact_enqueued_before_replay_and_empty_epoch_is_none() -> None:
    client = _FakeGatewayClient()
    delivered: list[SessionFact] = []
    shim = SdkShim(client, domain=DOMAIN, boot_seq=12, enqueue_front=delivered.append)

    # Gen 1 with valid epoch
    client._gen = _FakeGen(n=1, usable=True)
    client._book = _FakeBook(gateway_id="gw-prod-1", session_epoch="ep-001", observe_all=False)
    client.state = ClientState.REPLAYING
    auth_fact = shim.on_connection_state(ClientState.REPLAYING, None)

    assert auth_fact == SessionFact(domain=DOMAIN, session_gen="12:1", state="AUTHENTICATED")
    assert delivered == [auth_fact]
    assert is_valid("session_gen", auth_fact.session_gen)
    assert shim.active_session is not None
    assert shim.active_session.epoch == "ep-001"
    assert shim.active_session.observe_all is False
    assert shim.active_session.conn_instance == "gw-prod-1:1"

    # Transition to LIVE
    client.state = ClientState.LIVE
    live_fact = shim.on_connection_state(ClientState.LIVE, None)
    assert live_fact == SessionFact(domain=DOMAIN, session_gen="12:1", state="LIVE")

    # Disconnect emits CLOSED and clears session
    client.state = ClientState.BACKOFF
    client._gen.usable = False
    closed_fact = shim.on_connection_state(ClientState.BACKOFF, "eof")
    assert closed_fact == SessionFact(domain=DOMAIN, session_gen="12:1", state="CLOSED")
    assert shim.active_session is None

    # Gen 2 with empty session_epoch -> epoch must surface as None (triggers MANUAL_HOLD upstream)
    client._gen = _FakeGen(n=2, usable=True)
    client._book = _FakeBook(gateway_id="gw-prod-1", session_epoch="", observe_all=True)
    client.state = ClientState.REPLAYING
    auth2 = shim.on_connection_state(ClientState.REPLAYING, None)
    assert auth2 == SessionFact(domain=DOMAIN, session_gen="12:2", state="AUTHENTICATED")
    assert shim.active_session is not None
    assert shim.active_session.epoch is None
    assert shim.active_session.observe_all is True
    assert shim.active_session.conn_instance == "gw-prod-1:2"


def test_shim_gsdk2_session_bound_send_blocks_cross_gen_and_non_live_synchronously() -> None:
    client = _FakeGatewayClient()
    shim = SdkShim(client, domain=DOMAIN, boot_seq=9)

    gen1 = _FakeGen(n=1, usable=True)
    client._gen = gen1
    client._book = _FakeBook(gateway_id="gw-prod-1", session_epoch="ep-1", observe_all=False)
    client.state = ClientState.REPLAYING
    shim.on_connection_state(ClientState.REPLAYING, None)
    assert len(shim.drain_pending_facts()) == 1
    assert shim.drain_pending_facts() == ()

    # During REPLAYING: require_live=True -> None; require_live=False -> authenticated_only token (C1/C3 cancel)
    assert shim.current_session(require_live=True) is None
    auth_tok = shim.current_session(require_live=False)
    assert auth_tok is not None
    assert auth_tok.authenticated_only is True
    assert auth_tok.conn_instance == "gw-prod-1:1"

    # Place (require_live=True) with authenticated_only token -> sync NotSent, never touches _call_on
    place_res = asyncio.run(
        shim.call_on(session=auth_tok, require_live=True, method="place_order", params=w.SysPingParams())
    )
    assert isinstance(place_res, NotSent)
    assert place_res.source == "adapter"
    assert place_res.phase == "PRE_SEND"
    assert place_res.code == "E_SESSION_MISMATCH"
    assert place_res.retryable is False
    assert client.calls == []

    # Cancel (require_live=False) during REPLAYING -> allowed on gen1
    cancel_res = asyncio.run(
        shim.call_on(session=auth_tok, require_live=False, method="cancel_order", params=w.SysPingParams())
    )
    assert cancel_res == "ok:cancel_order:gen=1"
    assert len(client.calls) == 1 and client.calls[0][0] is gen1

    # Enter LIVE: live token succeeds for place_order
    client.state = ClientState.LIVE
    shim.on_connection_state(ClientState.LIVE, None)
    live_tok1 = shim.current_session(require_live=True)
    assert live_tok1 is not None and live_tok1.authenticated_only is False
    live_res = asyncio.run(
        shim.call_on(session=live_tok1, require_live=True, method="place_order", params=w.SysPingParams())
    )
    assert live_res == "ok:place_order:gen=1"
    assert len(client.calls) == 2

    # Reconnect rotates to gen2: stale live_tok1 MUST fail immediately with NotSent without invoking _call_on
    gen1.usable = False
    gen2 = _FakeGen(n=2, usable=True)
    client._gen = gen2
    client.state = ClientState.REPLAYING
    shim.on_connection_state(ClientState.REPLAYING, None)
    client.state = ClientState.LIVE
    shim.on_connection_state(ClientState.LIVE, None)

    stale_res = asyncio.run(
        shim.call_on(session=live_tok1, require_live=True, method="place_order", params=w.SysPingParams())
    )
    assert isinstance(stale_res, NotSent)
    assert stale_res.code == "E_SESSION_MISMATCH"
    assert len(client.calls) == 2

    # Fresh gen2 token succeeds on gen2
    live_tok2 = shim.current_session(require_live=True)
    assert live_tok2 is not None and live_tok2.conn_instance == "gw-prod-1:2"
    fresh_res = asyncio.run(
        shim.call_on(session=live_tok2, require_live=True, method="place_order", params=w.SysPingParams())
    )
    assert fresh_res == "ok:place_order:gen=2"
    assert client.calls[-1][0] is gen2
