"""Deterministic JSON Schema and golden vector generator for qp-contracts (G1 drift gate)."""

from __future__ import annotations

import argparse
import json
import struct
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import msgspec

from qp_contracts import __version__ as CONTRACTS_VERSION
from qp_contracts.canonical import full_canonical_json, params_canonical, sha256_hex
from qp_contracts.ctl.actions import (
    ACTIONS,
    AccountOptParams,
    BarrierCloseParams,
    DataMaintParams,
    DataRestartParams,
    EmptyParams,
    FreezeParams,
    InstanceCtx,
    PauseParams,
    ResumeParams,
    ShutdownAbortParams,
    ShutdownParams,
    ShutdownVerifyParams,
    StratDeployParams,
    StratStartParams,
    StratStopParams,
    StratSwitchParams,
    WatchParams,
    WithdrawParams,
    check_scope,
    expected_scope_key,
)
from qp_contracts.ctl.canonical import ctl_params_digest, with_resume_preview_digest
from qp_contracts.ctl.client import CtlClient, CtlClosed, CtlRequestMeta
from qp_contracts.ctl.errors import CtlCode
from qp_contracts.ctl.messages import (
    CTL_CAPABILITIES,
    CTL_MESSAGES,
    CTL_PROTO_MINOR,
    CTL_PROTO_MINOR_ABSENT,
    CtlBye,
    CtlErrDetail,
    CtlEvent,
    CtlHello,
    CtlLimits,
    CtlReject,
    CtlReq,
    CtlResp,
    CtlWelcome,
)
from qp_contracts.ctl.scope import format_scope_key, parse_scope_key
from qp_contracts.ctl.server import CtlServerConn, CtlServerIdentity
from qp_contracts.enums import (
    AccountType,
    BizGroup,
    ControlOp,
    ExecLifecycleState,
    ExecState,
    FreezeReason,
    HostState,
    InstrumentClass,
    OrderBiz,
    PauseKind,
    PriceType,
    Readiness,
    TargetState,
)
from qp_contracts.ids import (
    INT64_MAX,
    INT64_MIN,
    IdKind,
    format_cancel_key,
    format_cid,
    is_valid,
    parse_client_key,
)
from qp_contracts.lifecycle import (
    ShutdownDrainCheck,
    decide_drain_commit,
    plan_cold_start,
)
from qp_contracts.link.connection import LinkConnection
from qp_contracts.link.errors import LinkCode
from qp_contracts.link.messages import (
    MESSAGES as LINK_MESSAGES,
)
from qp_contracts.link.messages import (
    Bye,
    Control,
    FeedChanged,
    FeedEndpoint,
    Hello,
    HostHeartbeat,
    Init,
    LinkLimits,
    Reject,
    ServerHeartbeat,
    Welcome,
    WelcomeBook,
    Withdraw,
)
from qp_contracts.model.ctl_views import (
    EvidenceBlob,
    PlatformConfigView,
    PreviewAccount,
    PreviewBarrierRef,
    PreviewLeg,
    PreviewPath,
    PreviewPause,
    PreviewStrategy,
    PreviewTarget,
    ResumePreviewView,
)
from qp_contracts.model.market import InstrumentMeta
from qp_contracts.model.order import OrderRequest
from qp_contracts.model.target import (
    AlgoParams,
    BookAccountView,
    BookConfig,
    BookTotals,
    BookView,
    DirectLimitParams,
    ExecProfile,
    GenerationSpec,
    LegProgress,
    LimitWithChaseParams,
    ProfileBounds,
    ReservedLine,
    RouteEntry,
    StrategyTarget,
    TargetAck,
    TargetLeg,
    TargetStatus,
    TwapFixedParams,
    UniverseConfig,
)
from qp_contracts.model.trigger import ScheduleSpec, TriggerPlan, WindowSpec
from qp_contracts.money import (
    CENT_E4,
    E4,
    E8,
    MAX_VALID_LIMIT_PRICE_E4,
    MoneyError,
    apply_slippage_buy_e4,
    apply_slippage_sell_e4,
    avg_price_e4,
    ceil_to_cent_e4,
    is_tick_aligned,
    notional_e4,
    ratio_bp,
    round_half_up_cent_e4,
    to_e4,
    trunc_div,
)
from qp_contracts.rules import (
    BAR_PERIODS,
    BIZ_GROUPS,
    CN_A_SESSION_TEMPLATE_VER,
    CN_A_UTC_OFFSET_SEC,
    FeeComponent,
    FeeSchedule,
    PriceCheck,
    RuleError,
    at_us,
    bar_windows,
    biz_risk_class,
    biz_side,
    check_buy_qty,
    check_limit_price,
    check_order_request,
    check_order_tags,
    check_sell_qty,
    classify_symbol,
    fee_est_e4,
    fee_upper_bound_e4,
    limits_valid,
    lot_rule,
    normalize_trigger_plan,
    notional_to_shares,
    periods_due_at,
    reference_block,
    resolve_biz,
    round_buy_qty,
    t1_applies,
    validate_price_fields,
    weight_to_shares,
    window_for_event_us,
    windows_enclosing,
    windows_for_event_us,
    windows_touched,
)
from qp_contracts.wire.errors import WireCode, WireError
from qp_contracts.wire.frame import (
    MAX_FRAME_BYTES,
    Envelope,
    FrameDecoder,
    decode_envelope,
    encode_frame,
)
from qp_contracts.wire.prescan import MAX_DEPTH

_T0_US = 1_760_000_000_000_000
_SAMPLE_SHA = "a" * 64
_SAMPLE_DB_ID = "0123456789abcdef0123456789abcdef"
_SAMPLE_BOOT_ID = "fedcba9876543210fedcba9876543210"
_SAMPLE_ENV_ID = "e" * 64


def _dump_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    path.write_bytes(text.encode("utf-8"))


def _build_schema_bundle(title: str, types: list[type[Any]]) -> dict[str, Any]:
    ordered = sorted(set(types), key=lambda t: f"{t.__module__}.{t.__qualname__}")
    schemas, components = msgspec.json.schema_components(ordered)
    named: dict[str, Any] = {}
    for cls, schema in zip(ordered, schemas, strict=True):
        named[cls.__name__] = schema
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": title,
        "contracts_version": CONTRACTS_VERSION,
        "types": named,
        "$defs": components,
    }


def _gen_schemas(out_dir: Path) -> None:
    link_types: list[type[Any]] = [Envelope, *LINK_MESSAGES.values()]
    _dump_json(out_dir / "schemas/qp_link.schema.json", _build_schema_bundle("qp-link/1", link_types))

    ctl_types: list[type[Any]] = [Envelope, *CTL_MESSAGES.values()]
    for spec in ACTIONS.values():
        ctl_types.append(spec.params_type)
        ctl_types.append(spec.result_type)
    _dump_json(out_dir / "schemas/qp_ctl.schema.json", _build_schema_bundle("qp-ctl/1", ctl_types))

    cfg_types: list[type[Any]] = [
        BookConfig,
        RouteEntry,
        UniverseConfig,
        ProfileBounds,
        ExecProfile,
        GenerationSpec,
        PlatformConfigView,
    ]
    _dump_json(out_dir / "schemas/book_config.schema.json", _build_schema_bundle("book_config", cfg_types))


def _gen_money_golden(out_dir: Path) -> None:
    to_e4_cases: list[dict[str, Any]] = []
    inputs: list[tuple[str, Any]] = [
        ("str", "0"),
        ("str", "1"),
        ("str", "12.34"),
        ("str", "12.3456"),
        ("str", "0.0001"),
        ("str", "-0.0001"),
        ("str", "  100.5000  "),
        ("str", "0.00000"),
        ("str", "12.345600"),
        ("str", "922337203685477.5807"),
        ("str", "-922337203685477.5808"),
        ("decimal", Decimal("18.75")),
        ("decimal", Decimal("-0.1234")),
        ("str_err", "12.34567"),
        ("str_err", "NaN"),
        ("str_err", "Infinity"),
        ("str_err", "-Infinity"),
        ("str_err", "abc"),
        ("str_err", ""),
        ("str_err", "922337203685477.5808"),
        ("str_err", "-922337203685477.5809"),
        ("bad_type", 12.34),
        ("bad_type", 100),
        ("bad_type", True),
    ]
    for kind_label, raw in inputs:
        entry: dict[str, Any] = {"kind": kind_label, "input": str(raw) if isinstance(raw, Decimal) else raw}
        try:
            entry["ok"] = to_e4(raw)
        except MoneyError as exc:
            entry["err_kind"] = exc.kind
        to_e4_cases.append(entry)
    _dump_json(
        out_dir / "golden/money/to_e4.json",
        {
            "constants": {
                "E4": E4,
                "E8": E8,
                "CENT_E4": CENT_E4,
                "MAX_VALID_LIMIT_PRICE_E4": MAX_VALID_LIMIT_PRICE_E4,
            },
            "cases": to_e4_cases,
        },
    )

    arith = {
        "notional_e4": [
            {"price_e4": p, "qty": q, "out": notional_e4(p, q)}
            for p, q in [(100_000, 100), (123_456, 300), (0, 100), (10_000, -200)]
        ],
        "avg_price_e4": [
            {"amount_e4": a, "qty": q, "out": avg_price_e4(a, q)}
            for a, q in [(100_000, 100), (100_001, 2), (100_003, 2), (-100_001, 2), (100_000, 0), (100_000, -5)]
        ],
        "slippage": [
            {
                "price_e4": p,
                "bp": bp,
                "buy": apply_slippage_buy_e4(p, bp),
                "sell": apply_slippage_sell_e4(p, bp),
            }
            for p, bp in [(100_000, 0), (100_000, 15), (123_456, 37)]
        ],
        "ratio_bp": [
            {"delta_e4": d, "base_e4": b, "out": ratio_bp(d, b)}
            for d, b in [(100, 10_000), (1, 20_000), (-1, 20_000), (100, 0)]
        ],
        "ceil_to_cent_e4": [
            {"num": n, "den": d, "out": ceil_to_cent_e4(n, d)}
            for n, d in [(0, E8), (1, E8), (100 * E8, E8), (100 * E8 + 1, E8), (250_000 * 30_000, E8)]
        ],
        "round_half_up_cent_e4": [
            {"num": n, "den": d, "out": round_half_up_cent_e4(n, d)}
            for n, d in [(0, E8), (49 * E8, E8), (50 * E8, E8), (150 * E8, E8), (149 * E8, E8)]
        ],
        "trunc_div": [
            {"n": n, "d": d, "out": trunc_div(n, d)} for n, d in [(7, 2), (-7, 2), (7, -2), (-7, -2), (0, 5)]
        ],
        "tick_aligned": [
            {"price_e4": p, "tick_e4": t, "aligned": is_tick_aligned(p, t)}
            for p, t in [(100_000, 100), (100_050, 100), (12_340, 10), (12_345, 10), (100, 0)]
        ],
    }
    _dump_json(out_dir / "golden/money/arith.json", arith)


def _gen_rules_ids_and_classify(out_dir: Path) -> None:
    id_samples: list[tuple[IdKind, str]] = [
        ("strategy_id", "alpha_1"),
        ("strategy_id", "a"),
        ("strategy_id", "bad space"),
        ("strategy_id", "alpha_1\n"),
        ("strategy_id", ""),
        ("broker_id", "qmt-prod_01"),
        ("broker_id", "bad/id"),
        ("account_id", "acct_1001"),
        ("account_id", "acct:1001"),
        ("client_key", "20260401:1:000001"),
        ("client_key", "c:20260401:1:000001"),
        ("client_key", ""),
        ("symbol", "600519.SH"),
        ("symbol", "000001.SZ"),
        ("symbol", "430047.BJ"),
        ("symbol", "600519.sh"),
        ("symbol", "600519.SH\n"),
        ("trading_day", "20260401"),
        ("trading_day", "2026040"),
        ("repay_symbol", ""),
        ("repay_symbol", "600519.SH"),
        ("repay_symbol", "CASH_REPAY"),
        ("repay_symbol", "bad/sym"),
        ("source_id", "tickflow-cn"),
        ("source_id", "bad source"),
        ("short_str", "ok label"),
        ("short_str", "bad\x00char"),
        ("sha256_hex", _SAMPLE_SHA),
        ("sha256_hex", "A" * 64),
        ("hex16", _SAMPLE_DB_ID),
        ("hex16", "0123456789abcde"),
        ("hex8", "0123456789abcdef"),
        ("hex8", "0123456789ABCDEF"),
        ("hex8", _SAMPLE_DB_ID),
        ("run_id", "1:1"),
        ("run_id", "0:1"),
        ("run_id", "run-001"),
        ("session_gen", "2:3"),
        ("session_gen", "gen_001"),
        ("request_key", "req-2026-0001"),
        ("request_key", "bad key"),
    ]
    _dump_json(
        out_dir / "golden/rules/ids.json",
        {"cases": [{"kind": k, "value": v, "valid": is_valid(k, v)} for k, v in id_samples]},
    )

    ck_cases: list[dict[str, Any]] = []
    for td, actor_no, seq in [
        ("20260401", 1, 1),
        ("20260401", 9999, 1_234_567),
        ("20260401", 0, 1),
        ("20260401", 1, 0),
    ]:
        row: dict[str, Any] = {"trading_day": td, "actor_no": actor_no, "seq": seq}
        try:
            cid = format_cid(td, actor_no, seq)
            ck = format_cancel_key(td, actor_no, seq)
            row["cid"] = cid
            row["cancel_key"] = ck
            row["parsed_cid"] = list(parse_client_key(cid))
            row["parsed_cancel"] = list(parse_client_key(ck))
        except ValueError as exc:
            row["error"] = str(exc)
        ck_cases.append(row)
    _dump_json(out_dir / "golden/rules/client_keys.json", {"cases": ck_cases})

    syms = [
        "600519.SH",
        "601318.SH",
        "688981.SH",
        "689009.SH",
        "510300.SH",
        "560050.SH",
        "588000.SH",
        "110059.SH",
        "113050.SH",
        "118000.SH",
        "000001.SZ",
        "002594.SZ",
        "300750.SZ",
        "301001.SZ",
        "159915.SZ",
        "123001.SZ",
        "127001.SZ",
        "128001.SZ",
    ]
    _dump_json(
        out_dir / "golden/rules/classify.json",
        {"cases": [{"symbol": s, "class": classify_symbol(s).value} for s in syms]},
    )


def _rule_err_dict(err: RuleError | None) -> dict[str, str | None] | None:
    if err is None:
        return None
    return {"code": err.code, "field": err.field, "detail": err.detail}


def _gen_rules_trading_golden(out_dir: Path) -> None:
    buy_cases = [
        {
            "inst_class": ic.value,
            "qty": qty,
            "min_buy_qty": lot_rule(ic).min_buy_qty,
            "lot": lot_rule(ic).lot,
            "rounded": round_buy_qty(ic, qty),
            "err": _rule_err_dict(check_buy_qty(ic, qty)),
        }
        for ic, qty in [
            (InstrumentClass.MAIN, 100),
            (InstrumentClass.MAIN, 150),
            (InstrumentClass.STAR, 200),
            (InstrumentClass.STAR, 201),
            (InstrumentClass.STAR, 199),
            (InstrumentClass.CB, 10),
            (InstrumentClass.CB, 15),
            (InstrumentClass.ETF, 0),
        ]
    ]
    sell_cases = [
        {
            "inst_class": ic.value,
            "qty": qty,
            "held_qty": held,
            "err": _rule_err_dict(check_sell_qty(ic, qty, held)),
        }
        for ic, qty, held in [
            (InstrumentClass.MAIN, 50, 50),
            (InstrumentClass.MAIN, 50, 150),
            (InstrumentClass.MAIN, 100, 150),
            (InstrumentClass.MAIN, 0, 100),
            (InstrumentClass.STAR, 150, 150),
            (InstrumentClass.STAR, 150, 250),
        ]
    ]
    _dump_json(out_dir / "golden/rules/lots.json", {"buy_cases": buy_cases, "sell_cases": sell_cases})

    limit_cases = [
        {
            "px_e4": px,
            "tick_e4": tk,
            "down_e4": dn,
            "up_e4": up,
            "limits_valid": limits_valid(dn, up),
            "err": _rule_err_dict(check_limit_price(px, tk, dn, up)),
        }
        for px, tk, dn, up in [
            (100_000, 100, 90_000, 110_000),
            (90_000, 100, 90_000, 110_000),
            (110_000, 100, 90_000, 110_000),
            (110_100, 100, 90_000, 110_000),
            (100_050, 100, 90_000, 110_000),
            (100_000, None, 90_000, 110_000),
            (100_000, 100, 0, 110_000),
            (100_000, 100, 110_000, 90_000),
            (100_000, 100, 90_000, MAX_VALID_LIMIT_PRICE_E4),
        ]
    ]
    _dump_json(out_dir / "golden/rules/limits.json", {"cases": limit_cases})

    pf_cases: list[dict[str, Any]] = []
    for pt in PriceType:
        for ex in ("SH", "SZ"):
            for ic in (InstrumentClass.MAIN, InstrumentClass.STAR, InstrumentClass.CB):
                for prot in (None, 100_000):
                    px_val = 100_000 if pt is PriceType.LIMIT else None
                    chk = PriceCheck(
                        price_type=pt,
                        exchange=ex,
                        inst_class=ic,
                        tick_e4=10 if ic is InstrumentClass.CB else 100,
                        price_e4=px_val,
                        protect_price_e4=prot,
                    )
                    res = validate_price_fields(chk)
                    item: dict[str, Any] = {
                        "price_type": pt.value,
                        "exchange": ex,
                        "inst_class": ic.value,
                        "protect_price_e4": prot,
                    }
                    if isinstance(res, RuleError):
                        item["err"] = _rule_err_dict(res)
                    else:
                        item["ok"] = list(res)
                    pf_cases.append(item)
    _dump_json(out_dir / "golden/rules/price_fields.json", {"cases": pf_cases})

    biz_cases: list[dict[str, Any]] = []
    for acct_type in AccountType:
        for grp in BizGroup:
            res_b = resolve_biz(acct_type, grp)
            row_b: dict[str, Any] = {"account_type": acct_type.value, "group": grp.value}
            if isinstance(res_b, RuleError):
                row_b["err"] = _rule_err_dict(res_b)
            else:
                row_b["biz"] = res_b.value
                row_b["side"] = biz_side(res_b).value
                row_b["risk_class"] = biz_risk_class(res_b).value
            biz_cases.append(row_b)
    _dump_json(
        out_dir / "golden/rules/biz.json",
        {
            "groups": {
                k.value: {"stock": v.stock.value if v.stock else None, "credit": v.credit.value}
                for k, v in BIZ_GROUPS.items()
            },
            "meta": {b.value: {"side": biz_side(b).value, "risk_class": biz_risk_class(b).value} for b in OrderBiz},
            "cases": biz_cases,
        },
    )

    _dump_json(
        out_dir / "golden/rules/weights.json",
        {
            "weight_cases": [
                {
                    "weight_e8": w,
                    "capital_e4": cap,
                    "ref_px_e4": px,
                    "out": weight_to_shares(w, cap, px),
                }
                for w, cap, px in [
                    (50_000_000, 1_000_000 * E4, 100 * E4),
                    (12_345_678, 1_000_000 * E4, 33 * E4),
                    (-25_000_000, 1_000_000 * E4, 100 * E4),
                    (0, 1_000_000 * E4, 100 * E4),
                ]
            ],
            "notional_cases": [
                {"notional_e4": n, "ref_px_e4": px, "out": notional_to_shares(n, px)}
                for n, px in [(100_000 * E4, 33 * E4), (-100_000 * E4, 33 * E4), (0, 100 * E4)]
            ],
        },
    )


def _gen_rules_orders_tags_ref_fees(out_dir: Path) -> None:
    orders = [
        (
            "valid_limit",
            OrderRequest(
                cid="20260401:1:000001",
                account_id="acct_1",
                biz=OrderBiz.BUY,
                symbol="600519.SH",
                qty=100,
                price_type=PriceType.LIMIT,
                price_e4=1_500 * E4,
            ),
            None,
        ),
        (
            "valid_direct_repay",
            OrderRequest(
                cid="20260401:1:000002",
                account_id="acct_1",
                biz=OrderBiz.DIRECT_REPAY,
                symbol="",
                amount_e4=500 * E4,
            ),
            CENT_E4,
        ),
        (
            "bad_direct_repay_unit",
            OrderRequest(
                cid="20260401:1:000003",
                account_id="acct_1",
                biz=OrderBiz.DIRECT_REPAY,
                symbol="",
                amount_e4=500 * E4 + 50,
            ),
            CENT_E4,
        ),
        (
            "valid_return_stock",
            OrderRequest(
                cid="20260401:1:000004",
                account_id="acct_1",
                biz=OrderBiz.RETURN_STOCK,
                symbol="600519.SH",
                qty=100,
            ),
            None,
        ),
        (
            "bad_limit_missing_px",
            OrderRequest(
                cid="20260401:1:000005",
                account_id="acct_1",
                biz=OrderBiz.BUY,
                symbol="600519.SH",
                qty=100,
                price_type=PriceType.LIMIT,
            ),
            None,
        ),
    ]
    _dump_json(
        out_dir / "golden/rules/order_fields.json",
        {
            "cases": [
                {
                    "name": name,
                    "repay_unit_e4": unit,
                    "err": _rule_err_dict(check_order_request(req, repay_amount_unit_e4=unit)),
                }
                for name, req, unit in orders
            ]
        },
    )

    tag_samples: list[tuple[str, dict[str, str] | None]] = [
        ("none", None),
        ("ok", {"k1": "v1", "src": "m1"}),
        ("oversize", {"k": "x" * 1020}),
        ("bad_ctrl", {"k": "v\x01"}),
    ]
    _dump_json(
        out_dir / "golden/rules/tags.json",
        {"cases": [{"name": n, "err": _rule_err_dict(check_order_tags(t))} for n, t in tag_samples]},
    )

    metas = [
        (
            "complete_active",
            InstrumentMeta(
                symbol="600519.SH",
                exchange="SH",
                inst_class=InstrumentClass.MAIN,
                lot=100,
                tick_e4=100,
                up_limit_e4=1650 * E4,
                down_limit_e4=1350 * E4,
                t0=False,
                suspended=False,
                source="qmt-ref",
            ),
        ),
        (
            "etf_t0",
            InstrumentMeta(
                symbol="510300.SH",
                exchange="SH",
                inst_class=InstrumentClass.ETF,
                lot=100,
                tick_e4=10,
                up_limit_e4=44_000,
                down_limit_e4=36_000,
                t0=True,
                suspended=False,
                source="qmt-ref",
            ),
        ),
        (
            "suspended",
            InstrumentMeta(
                symbol="000001.SZ",
                exchange="SZ",
                inst_class=InstrumentClass.MAIN,
                lot=100,
                tick_e4=100,
                up_limit_e4=110_000,
                down_limit_e4=90_000,
                t0=False,
                suspended=True,
                source="qmt-ref",
            ),
        ),
        (
            "missing_tick",
            InstrumentMeta(
                symbol="000001.SZ",
                exchange="SZ",
                inst_class=InstrumentClass.MAIN,
                lot=100,
                tick_e4=None,
                up_limit_e4=110_000,
                down_limit_e4=90_000,
                t0=False,
                suspended=False,
                source="qmt-ref",
            ),
        ),
    ]
    _dump_json(
        out_dir / "golden/rules/reference.json",
        {"cases": [{"name": name, "block": reference_block(m), "t1_applies": t1_applies(m)} for name, m in metas]},
    )

    sched = FeeSchedule(
        schedule_id="cn_a_std",
        components=(
            FeeComponent(name="COMMISSION", side="BOTH", rate_e8=25_000, min_e4=5 * E4),
            FeeComponent(name="STAMP_DUTY", side="SELL", rate_e8=50_000, min_e4=0),
            FeeComponent(name="TRANSFER_FEE", side="BOTH", rate_e8=1_000, min_e4=0),
        ),
    )
    fee_cases: list[dict[str, Any]] = []
    sides: tuple[Literal["BUY", "SELL"], ...] = ("BUY", "SELL")
    for side in sides:
        for px, qty, n_orders in [(100_000, 100, 1), (100_000, 1000, 1), (100_000, 1000, 5), (500_000, 2000, 3)]:
            fee_cases.append(
                {
                    "side": side,
                    "px_e4": px,
                    "qty": qty,
                    "n_orders": n_orders,
                    "upper_bound_e4": fee_upper_bound_e4(sched, side, px, qty, n_orders=n_orders),
                    "est_e4": fee_est_e4(sched, side, px, qty),
                }
            )
    _dump_json(out_dir / "golden/rules/fees.json", {"schedule_id": sched.schedule_id, "cases": fee_cases})


def _gen_wire_and_link_golden(out_dir: Path) -> None:
    _dump_json(
        out_dir / "golden/wire/limits.json",
        {
            "HEADER_BYTES": 4,
            "PROTO_VERSION": 1,
            "MAX_FRAME_BYTES": MAX_FRAME_BYTES,
            "MAX_DEPTH": MAX_DEPTH,
            "INT64_MIN": INT64_MIN,
            "INT64_MAX": INT64_MAX,
            "wire_codes": [c.value for c in WireCode],
            "link_codes": [c.value for c in LinkCode],
            "ctl_codes": [c.value for c in CtlCode],
        },
    )

    sample_init = Init(
        strategy_id="alpha_1",
        book="main",
        generation=1,
        run_id="1:1",
        entry_point="alpha_1",
        params_canonical='{"k":1}',
        params_hash=_SAMPLE_SHA,
        spec_hash=_SAMPLE_SHA,
        feed=FeedEndpoint(addr="127.0.0.1:19100", instance="data-001"),
    )
    sample_hello = Hello(
        strategy_id="alpha_1",
        book="main",
        run_id="1:1",
        generation=1,
        spec_hash=_SAMPLE_SHA,
        host_ver=CONTRACTS_VERSION,
    )
    sample_welcome = Welcome(
        session_id="sess_001",
        conn_gen="cg_001",
        active_generation=1,
        book=WelcomeBook(book="main", last_target_id=0, book_ver=0),
        hb_interval_ms=1000,
        hb_timeout_ms=5000,
        limits=LinkLimits(),
        exec_state=ExecState.READY,
    )
    sample_target = StrategyTarget(
        strategy_id="alpha_1",
        book="main",
        generation=1,
        target_id=1,
        mode="FULL",
        legs=(TargetLeg(symbol="600519.SH", qty=100, limit_px_e4=1500 * E4),),
        asof_us=_T0_US,
        ttl_ms=30_000,
        exec=ExecProfile(name="default", params=DirectLimitParams(price_anchor="LIMIT")),
    )
    sample_ack = TargetAck(
        target_id=1,
        status="ACCEPTED",
        payload_sha256=_SAMPLE_SHA,
        abs_deadline_us=_T0_US + 30_000_000,
        book_ver=1,
    )
    frame_samples: list[tuple[str, Any, int | None]] = [
        ("init", sample_init, None),
        ("hello", sample_hello, None),
        ("welcome", sample_welcome, None),
        ("reject", Reject(code=LinkCode.E_FENCED, field="generation"), None),
        ("hb", HostHeartbeat(state=HostState.READY, loop_lag_ms=2, data_lag_ms=5), None),
        ("hb", ServerHeartbeat(server_us=_T0_US, exec_state=ExecState.READY, active_generation=1), None),
        ("target", sample_target, 1),
        ("target_ack", sample_ack, None),
        (
            "target_status",
            TargetStatus(
                target_id=1,
                state=TargetState.WORKING,
                state_ver=1,
                blocked=(),
                legs=(LegProgress(symbol="600519.SH", desired=100, held=0, in_flight=100),),
            ),
            None,
        ),
        ("withdraw", Withdraw(book="main", reason="rebalance"), 2),
        (
            "book_view",
            BookView(
                book_ver=1,
                per_account=(
                    BookAccountView(
                        account_id="acct_1",
                        positions=(),
                        open_orders=(),
                        reserved=ReservedLine(cash_e4=150_000 * E4, sell=()),
                    ),
                ),
                totals=BookTotals(positions=(), reserved_cash_e4=150_000 * E4),
            ),
            None,
        ),
        ("control", Control(op=ControlOp.PAUSE, reason="risk pause"), None),
        ("feed_changed", FeedChanged(addr="127.0.0.1:19101", instance="data-002"), None),
        ("bye", Bye(code=LinkCode.E_NORMAL, reason="clean shutdown"), None),
    ]
    _dump_json(
        out_dir / "golden/link/frames.json",
        {
            "frames": [
                {"t": t, "id": fid, "hex": encode_frame(t, msg, ts_us=_T0_US, frame_id=fid).hex()}
                for t, msg, fid in frame_samples
            ]
        },
    )

    srv = LinkConnection("server", now_us=_T0_US)
    hst = LinkConnection("host", now_us=_T0_US)
    transcript: list[dict[str, Any]] = []

    def _step(sender: str, src: LinkConnection, dst: LinkConnection, ts: int) -> None:
        raw = src.data_to_send()
        evs = dst.receive_data(raw, now_us=ts)
        transcript.append({"from": sender, "hex": raw.hex(), "events": [type(e).__name__ for e in evs]})

    srv.start_init(sample_init, now_us=_T0_US)
    _step("server", srv, hst, _T0_US + 10)
    hst.send_hello(sample_hello, now_us=_T0_US + 20)
    _step("host", hst, srv, _T0_US + 30)
    srv.accept(sample_welcome, now_us=_T0_US + 40)
    _step("server", srv, hst, _T0_US + 50)
    hst.send(sample_target, now_us=_T0_US + 60, frame_id=1)
    _step("host", hst, srv, _T0_US + 70)
    srv.send(sample_ack, now_us=_T0_US + 80)
    _step("server", srv, hst, _T0_US + 90)
    hst.close(LinkCode.E_NORMAL, "done", now_us=_T0_US + 100)
    _step("host", hst, srv, _T0_US + 110)
    _dump_json(
        out_dir / "golden/link/session_basic.json",
        {"final_server_state": srv.state, "final_host_state": hst.state, "steps": transcript},
    )

    def _raw_frame(body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + body

    invalid_raws: list[tuple[str, bytes]] = [
        ("zero_len", struct.pack(">I", 0)),
        ("oversize_hdr", struct.pack(">I", MAX_FRAME_BYTES + 1)),
        ("bad_version", _raw_frame(msgspec.msgpack.encode({"v": 2, "t": "hb", "ts_us": 1, "p": {}}))),
        ("dup_key", _raw_frame(b"\x82\xa1a\x01\xa1a\x02")),
        ("float64", _raw_frame(msgspec.msgpack.encode({"v": 1, "t": "hb", "ts_us": 1, "p": {"x": 1.5}}))),
        ("bin_type", _raw_frame(msgspec.msgpack.encode({"v": 1, "t": "hb", "ts_us": 1, "p": {"b": b"abc"}}))),
        ("uint64_overflow", _raw_frame(b"\xcf\x80\x00\x00\x00\x00\x00\x00\x00")),
        ("deep_nesting", _raw_frame(b"\x91" * (MAX_DEPTH + 1) + b"\x00")),
        ("ctrl_char", _raw_frame(msgspec.msgpack.encode({"v": 1, "t": "hb\x00", "ts_us": 1, "p": {}}))),
        ("never_used_0xc1", _raw_frame(b"\xc1")),
        ("trailing_bytes", _raw_frame(msgspec.msgpack.encode({"v": 1, "t": "hb", "ts_us": 1, "p": {}}) + b"\x00")),
    ]
    inv_out: list[dict[str, Any]] = []
    for name, raw_bytes in invalid_raws:
        dec = FrameDecoder()
        err_code: str | None = None
        try:
            bodies = dec.feed(raw_bytes)
            for b in bodies:
                decode_envelope(b)
        except WireError as exc:
            err_code = exc.code.value
        inv_out.append({"name": name, "hex": raw_bytes.hex(), "wire_code": err_code})
    _dump_json(out_dir / "golden/link/invalid.json", {"cases": inv_out})

    plans: list[tuple[str, AlgoParams]] = [
        ("direct_limit_default", DirectLimitParams()),
        ("twap_default", TwapFixedParams(duration_ms=300_000, num_slices=5)),
        (
            "chase_custom",
            LimitWithChaseParams(
                reprice_interval_ms=3000,
                trigger_ticks=2,
                chase_step_ticks=1,
                max_chase_times=3,
                max_slippage_bp=30,
            ),
        ),
    ]
    _dump_json(
        out_dir / "golden/link/canonical.json",
        {
            "cases": [
                {
                    "name": name,
                    "params_canonical": params_canonical(p),
                    "full_canonical": full_canonical_json(p).decode("utf-8"),
                    "sha256": sha256_hex(params_canonical(p).encode("utf-8")),
                }
                for name, p in plans
            ]
        },
    )


def _sample_book_config() -> BookConfig:
    return BookConfig(
        book="main",
        capital_e4=1_000_000 * E4,
        routes=(RouteEntry(account_id="acct_1", share_e8=E8, allocation_e4=1_000_000 * E4),),
        universe=UniverseConfig(),
        enabled_biz=(OrderBiz.BUY, OrderBiz.SELL),
        exec_default=ExecProfile(name="default", params=DirectLimitParams()),
        exec_allowed={"default": ProfileBounds(algo="DirectLimit")},
        max_gross_e4=1_000_000 * E4,
        max_name_e4=200_000 * E4,
        max_daily_buy_e4=500_000 * E4,
        max_orders_per_min=60,
        max_open_orders=100,
        max_cancels_per_min=60,
        max_signal_age_ms=5000,
        max_ttl_ms=300_000,
    )


def _sample_deploy_params() -> StratDeployParams:
    return StratDeployParams(
        strategy_id="alpha_1",
        spec=GenerationSpec(
            wheel_sha256=_SAMPLE_SHA,
            entry_point="alpha_1",
            env_id=_SAMPLE_ENV_ID,
            params_hash=_SAMPLE_SHA,
            book_cfg_hash=_SAMPLE_SHA,
        ),
        params_canonical='{"lookback":20}',
        book_config=_sample_book_config(),
    )


def _gen_ctl_and_lifecycle_golden(out_dir: Path) -> None:
    scope_inputs = [
        "GLOBAL",
        "ACCOUNT:acct_1",
        "SYMBOL:acct_1:600519.SH",
        "STRATEGY:alpha_1",
        "BOOK:alpha_1:main",
        "",
        "UNKNOWN:foo",
        "ACCOUNT:bad:id",
        "BOOK:only_one",
    ]
    scope_cases: list[dict[str, Any]] = []
    for raw in scope_inputs:
        row: dict[str, Any] = {"raw": raw}
        try:
            sc = parse_scope_key(raw)
            row["ok"] = {
                "kind": sc.kind,
                "account_id": sc.account_id,
                "symbol": sc.symbol,
                "strategy_id": sc.strategy_id,
                "book": sc.book,
                "formatted": format_scope_key(sc),
            }
        except ValueError as exc:
            row["error"] = str(exc)
        scope_cases.append(row)
    _dump_json(out_dir / "golden/ctl/scope_keys.json", {"cases": scope_cases})

    ev_blob = EvidenceBlob(
        media_type="application/json",
        source_ref="broker-export-20260401",
        captured_us=_T0_US,
        content='{"raw_statement":"MUST_NOT_APPEAR_IN_CANONICAL"}',
    )
    sample_book_cfg = _sample_book_config()
    canon_samples: list[tuple[str, str, msgspec.Struct]] = [
        ("pause", "GLOBAL", PauseParams(reason="manual pause")),
        ("freeze", "ACCOUNT:acct_1", FreezeParams(account_id="acct_1", reason=FreezeReason.OPERATOR)),
        ("shutdown", "GLOBAL", ShutdownParams(reason="eod")),
        (
            "barrier_close",
            "ACCOUNT:acct_1",
            BarrierCloseParams(
                barrier_id=1,
                barrier_state_ver=1,
                evidence=ev_blob,
                reason="verified with broker",
            ),
        ),
        (
            "strat_switch",
            "STRATEGY:alpha_1",
            StratSwitchParams(strategy_id="alpha_1", target_generation=2, expected_active_generation=1),
        ),
        (
            "strat_deploy",
            "STRATEGY:alpha_1",
            StratDeployParams(
                strategy_id="alpha_1",
                spec=GenerationSpec(
                    wheel_sha256=_SAMPLE_SHA,
                    entry_point="alpha_1",
                    env_id=_SAMPLE_ENV_ID,
                    params_hash=_SAMPLE_SHA,
                    book_cfg_hash=_SAMPLE_SHA,
                ),
                params_canonical='{"lookback":20}',
                book_config=sample_book_cfg,
            ),
        ),
    ]
    _dump_json(
        out_dir / "golden/ctl/canonical_params.json",
        {
            "cases": [
                {
                    "action": act,
                    "scope_key": sk,
                    "canonical": ctl_params_digest(act, sk, prm)[0].decode("utf-8"),
                    "digest": ctl_params_digest(act, sk, prm)[1],
                }
                for act, sk, prm in canon_samples
            ]
        },
    )

    _dump_json(
        out_dir / "golden/ctl/actions.json",
        {
            "count": len(ACTIONS),
            "actions": [
                {
                    "name": spec.name,
                    "kind": spec.kind,
                    "idempotency": spec.idempotency,
                    "long_op": spec.long_op,
                    "web_allowed": spec.web_allowed,
                    "params_type": spec.params_type.__name__,
                    "result_type": spec.result_type.__name__,
                    "scope_kinds": sorted(spec.scope_kinds),
                    "scope_source": spec.scope_source,
                }
                for _, spec in sorted(ACTIONS.items())
            ],
        },
    )

    ctx = InstanceCtx(env="paper", execution_group="g1", db_id=_SAMPLE_DB_ID, boot_seq=1)
    ctl_frame_samples: list[tuple[str, Any]] = [
        (
            "hello",
            CtlHello(
                client="qp-web",
                proto_minor=CTL_PROTO_MINOR,
                expected_env="paper",
                expected_execution_group="g1",
                expected_db_id=_SAMPLE_DB_ID,
            ),
        ),
        (
            "welcome",
            CtlWelcome(
                env="paper",
                execution_group="g1",
                db_id=_SAMPLE_DB_ID,
                boot_seq=1,
                exec_boot_id=_SAMPLE_BOOT_ID,
                proto_minor=CTL_PROTO_MINOR,
                lifecycle_state=ExecLifecycleState.RUNNING,
                limits=CtlLimits(),
                server_us=_T0_US,
            ),
        ),
        ("reject", CtlReject(code=CtlCode.E_MISMATCH, reason="env mismatch")),
        (
            "req",
            CtlReq(
                req_id=1,
                action="pause",
                scope_key="GLOBAL",
                ctx=ctx,
                request_key="req-0001",
                params=msgspec.Raw(msgspec.msgpack.encode(PauseParams(reason="test"))),
            ),
        ),
        ("resp", CtlResp(req_id=1, status="OK", result=msgspec.Raw(msgspec.msgpack.encode({"ok": True})))),
        ("resp", CtlResp(req_id=2, status="ERR", code=CtlCode.E_STALE_CONTEXT, field="ctx")),
        (
            "event",
            CtlEvent(
                sub_id=1,
                topic="strategy_changed",
                boot_seq=1,
                topic_ver=1,
                ts_us=_T0_US,
                keys=("alpha_1",),
            ),
        ),
        ("bye", CtlBye(code=CtlCode.E_NORMAL, reason="done")),
    ]
    _dump_json(
        out_dir / "golden/ctl/frames.json",
        {"frames": [{"t": t, "hex": encode_frame(t, msg, ts_us=_T0_US).hex()} for t, msg in ctl_frame_samples]},
    )

    ident = CtlServerIdentity(
        env="paper",
        execution_group="g1",
        db_id=_SAMPLE_DB_ID,
        boot_seq=1,
        exec_boot_id=_SAMPLE_BOOT_ID,
        lifecycle_state=ExecLifecycleState.RUNNING,
    )
    cli_ok = CtlClient(
        client_name="qp-cli",
        expected_env="paper",
        expected_execution_group="g1",
        expected_db_id=_SAMPLE_DB_ID,
    )
    srv_ok = CtlServerConn(ident)
    cli_ok.start(now_us=_T0_US)
    ok_hello_hex = cli_ok.data_to_send()
    ev_s1 = srv_ok.receive_data(ok_hello_hex, now_us=_T0_US + 1)
    ok_welcome_hex = srv_ok.data_to_send(now_us=_T0_US + 2)
    ev_c1 = cli_ok.receive_data(ok_welcome_hex, now_us=_T0_US + 3)
    cli_ok.request("account_gates", AccountOptParams(), now_us=_T0_US + 4, meta=CtlRequestMeta())
    cli_ok.request("watch", WatchParams(topics=("strategy_changed",)), now_us=_T0_US + 5)
    cli_ok.request("ping", EmptyParams(), now_us=_T0_US + 6)
    req_bytes = cli_ok.data_to_send()
    ev_s2 = srv_ok.receive_data(req_bytes, now_us=_T0_US + 7)

    cli_bad = CtlClient(client_name="qp-cli", expected_env="live", expected_execution_group="g1")
    srv_bad = CtlServerConn(ident)
    cli_bad.start(now_us=_T0_US)
    bad_hello_hex = cli_bad.data_to_send()
    ev_sb = srv_bad.receive_data(bad_hello_hex, now_us=_T0_US + 1)
    bad_rej_hex = srv_bad.data_to_send(now_us=_T0_US + 2)
    ev_cb = cli_bad.receive_data(bad_rej_hex, now_us=_T0_US + 3)

    _dump_json(
        out_dir / "golden/ctl/handshake.json",
        {
            "ok_flow": {
                "hello_hex": ok_hello_hex.hex(),
                "welcome_hex": ok_welcome_hex.hex(),
                "server_hello_events": [type(e).__name__ for e in ev_s1],
                "client_welcome_events": [type(e).__name__ for e in ev_c1],
                "server_req_events": [type(e).__name__ for e in ev_s2],
                "client_state": cli_ok.state,
                "server_state": srv_ok.state,
            },
            "mismatch_flow": {
                "hello_hex": bad_hello_hex.hex(),
                "reject_hex": bad_rej_hex.hex(),
                "server_events": [type(e).__name__ for e in ev_sb],
                "client_events": [type(e).__name__ for e in ev_cb],
                "client_state": cli_bad.state,
                "server_state": srv_bad.state,
            },
        },
    )

    drain_inputs = [
        (
            "drained_ok",
            ShutdownDrainCheck(
                callback_boot_seq=2,
                callback_attempt=1,
                current_boot_seq=2,
                current_attempt=1,
                lifecycle_state=ExecLifecycleState.DRAINING,
                session_unchanged=True,
                mailbox_empty=True,
                open_orders_cnt=0,
                unknown_orders_cnt=0,
                unsettled_fills_cnt=0,
                pending_cancels_cnt=0,
                open_anomalies_cnt=0,
            ),
        ),
        (
            "stale_boot",
            ShutdownDrainCheck(
                callback_boot_seq=1,
                callback_attempt=1,
                current_boot_seq=2,
                current_attempt=1,
                lifecycle_state=ExecLifecycleState.DRAINING,
                session_unchanged=True,
                mailbox_empty=True,
                open_orders_cnt=0,
                unknown_orders_cnt=0,
                unsettled_fills_cnt=0,
                pending_cancels_cnt=0,
                open_anomalies_cnt=0,
            ),
        ),
        (
            "stale_attempt",
            ShutdownDrainCheck(
                callback_boot_seq=2,
                callback_attempt=1,
                current_boot_seq=2,
                current_attempt=2,
                lifecycle_state=ExecLifecycleState.DRAINING,
                session_unchanged=True,
                mailbox_empty=True,
                open_orders_cnt=0,
                unknown_orders_cnt=0,
                unsettled_fills_cnt=0,
                pending_cancels_cnt=0,
                open_anomalies_cnt=0,
            ),
        ),
        (
            "not_draining",
            ShutdownDrainCheck(
                callback_boot_seq=2,
                callback_attempt=1,
                current_boot_seq=2,
                current_attempt=1,
                lifecycle_state=ExecLifecycleState.RUNNING,
                session_unchanged=True,
                mailbox_empty=True,
                open_orders_cnt=0,
                unknown_orders_cnt=0,
                unsettled_fills_cnt=0,
                pending_cancels_cnt=0,
                open_anomalies_cnt=0,
            ),
        ),
        (
            "session_changed",
            ShutdownDrainCheck(
                callback_boot_seq=2,
                callback_attempt=1,
                current_boot_seq=2,
                current_attempt=1,
                lifecycle_state=ExecLifecycleState.DRAINING,
                session_unchanged=False,
                mailbox_empty=True,
                open_orders_cnt=0,
                unknown_orders_cnt=0,
                unsettled_fills_cnt=0,
                pending_cancels_cnt=0,
                open_anomalies_cnt=0,
            ),
        ),
        (
            "mailbox_non_empty",
            ShutdownDrainCheck(
                callback_boot_seq=2,
                callback_attempt=1,
                current_boot_seq=2,
                current_attempt=1,
                lifecycle_state=ExecLifecycleState.DRAINING,
                session_unchanged=True,
                mailbox_empty=False,
                open_orders_cnt=0,
                unknown_orders_cnt=0,
                unsettled_fills_cnt=0,
                pending_cancels_cnt=0,
                open_anomalies_cnt=0,
            ),
        ),
        (
            "open_orders_left",
            ShutdownDrainCheck(
                callback_boot_seq=2,
                callback_attempt=1,
                current_boot_seq=2,
                current_attempt=1,
                lifecycle_state=ExecLifecycleState.DRAINING,
                session_unchanged=True,
                mailbox_empty=True,
                open_orders_cnt=1,
                unknown_orders_cnt=0,
                unsettled_fills_cnt=0,
                pending_cancels_cnt=0,
                open_anomalies_cnt=0,
            ),
        ),
        (
            "unknown_orders_left",
            ShutdownDrainCheck(
                callback_boot_seq=2,
                callback_attempt=1,
                current_boot_seq=2,
                current_attempt=1,
                lifecycle_state=ExecLifecycleState.DRAINING,
                session_unchanged=True,
                mailbox_empty=True,
                open_orders_cnt=0,
                unknown_orders_cnt=1,
                unsettled_fills_cnt=0,
                pending_cancels_cnt=0,
                open_anomalies_cnt=0,
            ),
        ),
        (
            "anomalies_left",
            ShutdownDrainCheck(
                callback_boot_seq=2,
                callback_attempt=1,
                current_boot_seq=2,
                current_attempt=1,
                lifecycle_state=ExecLifecycleState.DRAINING,
                session_unchanged=True,
                mailbox_empty=True,
                open_orders_cnt=0,
                unknown_orders_cnt=0,
                unsettled_fills_cnt=0,
                pending_cancels_cnt=0,
                open_anomalies_cnt=1,
            ),
        ),
    ]
    _dump_json(
        out_dir / "golden/lifecycle/drain_decisions.json",
        {
            "cases": [
                {
                    "name": name,
                    "input": msgspec.structs.asdict(chk),
                    "decision": msgspec.structs.asdict(decide_drain_commit(chk)),
                }
                for name, chk in drain_inputs
            ]
        },
    )

    cold_cases: list[dict[str, Any]] = []
    for prev_state in (None, "RUNNING", "DRAINING", "STOPPING", "STOPPED_CLEAN"):
        for prev_clean in (None, "0", "1"):
            for kinds in (
                frozenset(),
                frozenset({PauseKind.SHUTDOWN}),
                frozenset({PauseKind.EMERGENCY}),
                frozenset({PauseKind.SHUTDOWN, PauseKind.EMERGENCY}),
            ):
                plan = plan_cold_start(prev_state, prev_clean, kinds)
                cold_cases.append(
                    {
                        "prev_state": prev_state,
                        "prev_clean": prev_clean,
                        "active_global_kinds": sorted(k.value for k in kinds),
                        "case": plan.case,
                        "insert_global_pause": plan.insert_global_pause.value if plan.insert_global_pause else None,
                        "manual_hold_all_accounts": plan.manual_hold_all_accounts,
                        "last_run_prev_exit": plan.last_run_prev_exit,
                    }
                )
    _dump_json(out_dir / "golden/lifecycle/cold_start.json", {"cases": cold_cases})


def _write_scope_samples() -> list[tuple[str, msgspec.Struct, list[str]]]:
    ev_blob = EvidenceBlob(
        media_type="text/csv", source_ref="broker-export", captured_us=_T0_US, content="symbol,qty\n600519.SH,0\n"
    )
    close = BarrierCloseParams(barrier_id=7, barrier_state_ver=3, evidence=ev_blob, reason="verified with broker")
    pause_like = ["GLOBAL", "ACCOUNT:acct_1", "STRATEGY:alpha_1", "BOOK:alpha_1:main", "SYMBOL:acct_1:600519.SH"]
    strat_scopes = ["STRATEGY:alpha_1", "STRATEGY:beta_1", "GLOBAL", "BOOK:alpha_1:main"]
    global_scopes = ["GLOBAL", "ACCOUNT:acct_1"]
    return [
        ("pause", PauseParams(reason="manual pause", cancel_open=True), pause_like),
        (
            "freeze",
            FreezeParams(account_id="acct_1", reason=FreezeReason.OPERATOR),
            ["ACCOUNT:acct_1", "ACCOUNT:acct_2", "GLOBAL"],
        ),
        (
            "freeze",
            FreezeParams(account_id="acct_1", symbol="600519.SH", reason=FreezeReason.OPERATOR),
            ["SYMBOL:acct_1:600519.SH", "ACCOUNT:acct_1", "SYMBOL:acct_1:000001.SZ"],
        ),
        (
            "resume",
            ResumeParams(pause_id="p-1", pause_ver=2, reason="resume", require_kind=PauseKind.MANUAL),
            pause_like,
        ),
        ("shutdown_verify", ShutdownVerifyParams(pause_id="p-2", pause_ver=1, reason="verified"), pause_like),
        ("barrier_close", close, ["ACCOUNT:acct_1", "SYMBOL:acct_1:600519.SH", "GLOBAL"]),
        ("unfreeze", close, ["SYMBOL:acct_1:600519.SH", "ACCOUNT:acct_1"]),
        ("strat_deploy", _sample_deploy_params(), strat_scopes),
        ("strat_switch", StratSwitchParams(strategy_id="alpha_1", target_generation=2), strat_scopes),
        ("strat_start", StratStartParams(strategy_id="alpha_1", generation=2, expected_desired_ver=4), strat_scopes),
        (
            "strat_stop",
            StratStopParams(strategy_id="alpha_1", generation=2, expected_desired_ver=5, run_id="3:1"),
            strat_scopes,
        ),
        (
            "strat_restart",
            StratStopParams(strategy_id="alpha_1", generation=2, expected_desired_ver=5, run_id="3:1"),
            strat_scopes,
        ),
        (
            "withdraw",
            WithdrawParams(strategy_id="alpha_1", book="main", generation=2, target_id=9, reason="withdraw"),
            ["BOOK:alpha_1:main", "BOOK:alpha_1:other", "STRATEGY:alpha_1"],
        ),
        ("data_restart", DataRestartParams(run_id="3:2", reason="restart"), global_scopes),
        (
            "data_maint",
            DataMaintParams(
                run_id="3:2",
                feed_instance="qpd-4242-0a1b2c3d",
                op="VERIFY",
                source_id="tickflow",
                symbol="600519.SH",
                period="1m",
                adjust_mode="NONE",
                start_day="20260401",
                end_day="20260410",
                reason="verify",
            ),
            global_scopes,
        ),
        ("shutdown", ShutdownParams(reason="eod"), global_scopes),
        ("shutdown_abort", ShutdownAbortParams(shutdown_attempt=1, reason="abort"), global_scopes),
    ]


def _handshake(
    client_caps: tuple[str, ...], server_caps: tuple[str, ...]
) -> tuple[CtlClient, CtlServerConn, bytes, bytes, list[Any]]:
    ident = CtlServerIdentity(
        env="paper",
        execution_group="g1",
        db_id=_SAMPLE_DB_ID,
        boot_seq=1,
        exec_boot_id=_SAMPLE_BOOT_ID,
        lifecycle_state=ExecLifecycleState.RUNNING,
        capabilities=server_caps,
    )
    cli = CtlClient(
        client_name="qp-web",
        expected_env="paper",
        expected_execution_group="g1",
        expected_db_id=_SAMPLE_DB_ID,
        capabilities=client_caps,
    )
    srv = CtlServerConn(ident)
    cli.start(now_us=_T0_US)
    hello = cli.data_to_send()
    srv.receive_data(hello, now_us=_T0_US + 1)
    welcome = srv.data_to_send(now_us=_T0_US + 2)
    events = cli.receive_data(welcome, now_us=_T0_US + 3)
    return cli, srv, hello, welcome, events


def _welcome_frame(**overrides: Any) -> bytes:
    fields: dict[str, Any] = {
        "env": "paper",
        "execution_group": "g1",
        "db_id": _SAMPLE_DB_ID,
        "boot_seq": 1,
        "exec_boot_id": _SAMPLE_BOOT_ID,
        "lifecycle_state": ExecLifecycleState.RUNNING,
        "limits": CtlLimits(),
        "server_us": _T0_US,
    }
    fields.update(overrides)
    return encode_frame("welcome", CtlWelcome(**fields), ts_us=_T0_US)


def _preview_view(*, held_symbol: str, held_ver: int, as_of_us: int) -> ResumePreviewView:
    legs = tuple(
        PreviewLeg(symbol=sym, barrier_id=11, barrier_state_ver=held_ver)
        if sym == held_symbol
        else PreviewLeg(symbol=sym)
        for sym in ("000001.SZ", "600519.SH")
    )
    path = PreviewPath(
        strategy_id="alpha_1",
        book="main",
        account_id="acct_1",
        partial=("SOME_LEGS_SYMBOL_HELD",),
        legs=legs,
        legs_total=2,
        may_trade=True,
        open_for_new=True,
    )
    view = ResumePreviewView(
        pause=PreviewPause(pause_id="p-1", kind=PauseKind.MANUAL, scope_key="GLOBAL", pause_ver=2),
        lifecycle_state=ExecLifecycleState.RUNNING,
        exec_state=ExecState.READY,
        as_of_us=as_of_us,
        complete=True,
        accounts=(
            PreviewAccount(
                account_id="acct_1",
                readiness=Readiness.READY,
                unknown_cnt=0,
                symbol_barriers=(
                    PreviewBarrierRef(barrier_id=11, state_ver=held_ver, state="MANUAL_HOLD", symbol=held_symbol),
                ),
            ),
        ),
        strategies=(
            PreviewStrategy(
                strategy_id="alpha_1",
                active_generation=2,
                desired_state="RUNNING",
                proc_state="LIVE",
                lease_live=True,
                target=PreviewTarget(
                    book="main",
                    generation=2,
                    target_id=9,
                    state=TargetState.WORKING,
                    state_ver=4,
                    abs_deadline_us=_T0_US + 60_000_000,
                ),
            ),
        ),
        paths=(path,),
        last_gate=True,
        evidence_digest="0" * 64,
    )
    return with_resume_preview_digest(view)


def _gen_ctl_ext_golden(out_dir: Path) -> None:
    scope_rows: list[dict[str, Any]] = []
    for action, params, scopes in _write_scope_samples():
        spec = ACTIONS[action]
        scope_rows.append(
            {
                "action": action,
                "scope_kinds": sorted(spec.scope_kinds),
                "scope_source": spec.scope_source,
                "params": msgspec.to_builtins(params),
                "expected_scope_key": expected_scope_key(action, params),
                "cases": [
                    {"scope_key": sk, "accepted": check_scope(spec, parse_scope_key(sk), params)} for sk in scopes
                ],
            }
        )
    _dump_json(out_dir / "golden/ctl/write_scopes.json", {"writes": scope_rows})

    all_caps = CTL_CAPABILITIES
    server_caps = ("audit_receipt", "err_detail", "scoped_writes")
    flows: dict[str, Any] = {}
    for name, ccaps, scaps in (
        ("both_new", all_caps, server_caps),
        ("old_client_new_server", (), server_caps),
        ("new_client_old_server", all_caps, ()),
    ):
        cli, srv, hello, welcome, events = _handshake(ccaps, scaps)
        flows[name] = {
            "client_capabilities": list(ccaps),
            "server_capabilities": list(scaps),
            "hello_hex": hello.hex(),
            "welcome_hex": welcome.hex(),
            "negotiated": sorted(cli.capabilities),
            "server_negotiated": sorted(srv.capabilities),
            "client_events": [type(e).__name__ for e in events],
            "client_state": cli.state,
        }

    def _client_reaction(welcome: bytes, offered: tuple[str, ...]) -> dict[str, Any]:
        cli = CtlClient(client_name="qp-web", expected_env="paper", expected_execution_group="g1", capabilities=offered)
        cli.start(now_us=_T0_US)
        cli.data_to_send()
        events = cli.receive_data(welcome, now_us=_T0_US + 1)
        closed = [e for e in events if isinstance(e, CtlClosed)]
        return {
            "welcome_hex": welcome.hex(),
            "offered": list(offered),
            "client_state": cli.state,
            "close_code": closed[0].code.value if closed else None,
        }

    flows["superset_welcome"] = _client_reaction(
        _welcome_frame(capabilities=("err_detail", "scoped_writes")), ("err_detail",)
    )
    flows["welcome_minor_2"] = _client_reaction(_welcome_frame(proto_minor=2), ())
    legacy_hello = CtlHello(client="qp-web", expected_env="paper", expected_execution_group="g1")
    err = CtlResp(req_id=3, status="ERR", code=CtlCode.E_BUSY, detail=CtlErrDetail(operation_id="op-7"))
    _dump_json(
        out_dir / "golden/ctl/capabilities.json",
        {
            "proto_minor": CTL_PROTO_MINOR,
            "proto_minor_absent": CTL_PROTO_MINOR_ABSENT,
            "capabilities": list(CTL_CAPABILITIES),
            "flows": flows,
            "legacy_hello_hex": encode_frame("hello", legacy_hello, ts_us=_T0_US).hex(),
            "minor_2_hello_hex": encode_frame(
                "hello", msgspec.structs.replace(legacy_hello, proto_minor=2), ts_us=_T0_US
            ).hex(),
            "err_detail_resp_hex": encode_frame("resp", err, ts_us=_T0_US).hex(),
        },
    )

    base = _preview_view(held_symbol="000001.SZ", held_ver=1, as_of_us=_T0_US)
    variants = {
        "base": base,
        "later_as_of": _preview_view(held_symbol="000001.SZ", held_ver=1, as_of_us=_T0_US + 5_000_000),
        "hold_moved_to_other_leg": _preview_view(held_symbol="600519.SH", held_ver=1, as_of_us=_T0_US),
        "hold_state_ver_bumped": _preview_view(held_symbol="000001.SZ", held_ver=2, as_of_us=_T0_US),
    }
    _dump_json(
        out_dir / "golden/ctl/resume_preview.json",
        {
            "cases": [
                {"name": name, "view": msgspec.to_builtins(view), "evidence_digest": view.evidence_digest}
                for name, view in variants.items()
            ]
        },
    )


def _gen_trigger_golden(out_dir: Path) -> None:
    day = "20260401"
    w5 = bar_windows(day, "5m")
    w60 = bar_windows(day, "60m")
    norm_ok, errs_ok = normalize_trigger_plan(
        TriggerPlan(
            schedules=(
                ScheduleSpec(id="rebalance", at="14:50:00"),
                ScheduleSpec(id="open_prep", at="09:25:00", max_delay_ms=10_000),
            ),
            windows=(
                WindowSpec(
                    id="main",
                    symbols=("600519.SH", "000001.SZ"),
                    periods=("60m", "5m"),
                ),
            ),
        )
    )
    _, errs_dup_focus = normalize_trigger_plan(
        TriggerPlan(
            windows=(
                WindowSpec(id="g1", symbols=("600519.SH",), periods=("5m",)),
                WindowSpec(id="g2", symbols=("600519.SH",), periods=("5m",)),
            )
        )
    )
    _dump_json(
        out_dir / "golden/rules/triggers.json",
        {
            "cn_a_utc_offset_sec": CN_A_UTC_OFFSET_SEC,
            "session_template_ver": CN_A_SESSION_TEMPLATE_VER,
            "at_us_cases": [
                {"day": d, "hms": h, "us": at_us(d, h)}
                for d, h in [
                    ("20240101", "00:00:00"),
                    ("20240229", "14:50:00"),
                    ("20251231", "23:59:59"),
                    ("20260401", "09:30:00"),
                    ("20260401", "10:30:00"),
                    ("20260401", "11:30:00"),
                    ("20260401", "13:00:00"),
                    ("20260401", "15:00:00"),
                ]
            ],
            "day": day,
            "windows_5m_count": len(w5),
            "windows_5m": [list(pair) for pair in w5],
            "windows_60m_count": len(w60),
            "windows_60m": [list(pair) for pair in w60],
            "event_routing": [
                {
                    "period": p,
                    "hms": h,
                    "win": list(res) if (res := window_for_event_us(day, p, at_us(day, h))) is not None else None,
                }
                for p, h in [
                    ("5m", "09:30:00"),
                    ("5m", "10:30:00"),
                    ("5m", "11:30:00"),
                    ("5m", "12:00:00"),
                    ("5m", "15:00:00"),
                    ("60m", "10:30:00"),
                    ("60m", "11:30:00"),
                    ("60m", "15:00:00"),
                ]
            ],
            "normalized_ok": {
                "plan_json": full_canonical_json(norm_ok).decode("utf-8"),
                "plan_hash": sha256_hex(full_canonical_json(norm_ok)),
                "errors": [_rule_err_dict(e) for e in errs_ok],
            },
            "dup_focus_errors": [_rule_err_dict(e) for e in errs_dup_focus],
            "bar_periods": list(BAR_PERIODS),
            "windows_count": {p: len(bar_windows(day, p)) for p in BAR_PERIODS},
            "windows_120m": [list(pair) for pair in bar_windows(day, "120m")],
            "windows_1d": [list(pair) for pair in bar_windows(day, "1d")],
            "event_windows": [
                {"hms": h, "wins": [[p, list(w)] for p, w in windows_for_event_us(day, at_us(day, h))]}
                for h in ("09:30:00", "10:30:00", "11:30:00", "12:00:00", "13:00:00", "14:59:59", "15:00:00")
            ],
            "periods_due": [
                {"hms": h, "periods": list(periods_due_at(day, at_us(day, h)))}
                for h in ("09:31:00", "09:35:00", "10:30:00", "11:30:00", "12:00:00", "14:00:00", "15:00:00")
            ],
            "rule_a_enclosing": [
                {"ts_us": ts, "wins": [[p, list(w)] for p, w in windows_enclosing(day, ts)]}
                for ts in (at_us(day, "10:17:00") + 1, at_us(day, "10:30:00"), at_us(day, "12:10:00"))
            ],
            "rule_b_touched": [
                {"lo_us": lo, "hi_us": hi, "wins": [[p, list(w)] for p, w in windows_touched(day, lo, hi)]}
                for lo, hi in (
                    (at_us(day, "12:10:00"), at_us(day, "13:00:00")),
                    (at_us(day, "13:00:00"), at_us(day, "13:00:02")),
                    (at_us(day, "11:30:00"), at_us(day, "11:30:00")),
                    (at_us(day, "15:00:00"), None),
                )
            ],
        },
    )


def generate_all(out_dir: Path) -> None:
    _gen_schemas(out_dir)
    _gen_money_golden(out_dir)
    _gen_rules_ids_and_classify(out_dir)
    _gen_rules_trading_golden(out_dir)
    _gen_rules_orders_tags_ref_fees(out_dir)
    _gen_trigger_golden(out_dir)
    _gen_wire_and_link_golden(out_dir)
    _gen_ctl_and_lifecycle_golden(out_dir)
    _gen_ctl_ext_golden(out_dir)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate qp-contracts JSON Schemas and golden vectors")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Output directory (default: repo root; the drift gate passes a temp dir)",
    )
    args = parser.parse_args(argv)
    generate_all(args.out_dir)
    sys.stdout.write(f"generated schemas and golden vectors under {args.out_dir}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
