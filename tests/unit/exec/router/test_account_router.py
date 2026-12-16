"""Unit tests for pure AccountRouter routing invariants and 8-level checks (doc/03 §2)."""

from __future__ import annotations

import msgspec

from qp_contracts.enums import BlockedReason, InstrumentClass, OrderBiz, PriceType
from qp_contracts.model.caps import BrokerCaps
from qp_contracts.model.market import InstrumentMeta, Quote
from qp_contracts.model.target import (
    BookConfig,
    DirectLimitParams,
    ExecProfile,
    ProfileBounds,
    RouteEntry,
    StrategyTarget,
    TargetLeg,
    UniverseConfig,
)
from qp_contracts.money import E4
from qp_exec.router import AccountRouter, LedgerView, RefView, RouteOptions

_T0 = 10_000_000


def _caps(biz: frozenset[OrderBiz] = frozenset({OrderBiz.BUY, OrderBiz.SELL})) -> BrokerCaps:
    return BrokerCaps(
        biz=biz,
        price_types=frozenset({PriceType.LIMIT}),
        markets=frozenset({"SH", "SZ"}),
        instrument_classes=frozenset({InstrumentClass.MAIN, InstrumentClass.ETF}),
        repay_amount_unit_e4=None,
        lookup_by_cid="NATIVE",
        stream_replay=True,
        snapshot_watermark=True,
        debts_observed_at=False,
        empty_list_watermark=True,
        session_bound_send="VERIFIED",
        auth_metadata_before_replay="VERIFIED",
        external_order_visibility="PARTIAL",
        orders_per_min=120,
        cancels_per_min=120,
        cancel_propagation_ms=1900,
    )


def _book_cfg(
    shares: tuple[tuple[str, int, int], ...] = (("a1", 50_000_000, 500_000 * E4), ("a2", 50_000_000, 500_000 * E4)),
) -> BookConfig:
    return BookConfig(
        book="main",
        capital_e4=1_000_000 * E4,
        routes=tuple(RouteEntry(account_id=a, share_e8=s, allocation_e4=al) for a, s, al in shares),
        universe=UniverseConfig(),
        enabled_biz=(OrderBiz.BUY, OrderBiz.SELL),
        exec_default=ExecProfile(name="def", params=DirectLimitParams()),
        exec_allowed={"def": ProfileBounds(algo="DirectLimit")},
        max_gross_e4=1_000_000 * E4,
        max_name_e4=600_000 * E4,
        max_daily_buy_e4=600_000 * E4,
        max_orders_per_min=60,
        max_open_orders=10,
        max_cancels_per_min=60,
        max_signal_age_ms=5000,
        max_ttl_ms=60_000,
    )


def _ref(*syms: str, suspended: bool = False, stale: bool = False) -> RefView:
    metas = {
        s: InstrumentMeta(
            symbol=s,
            exchange="SH" if s.endswith(".SH") else "SZ",
            inst_class=InstrumentClass.MAIN,
            tick_e4=100,
            up_limit_e4=110_000,
            down_limit_e4=90_000,
            suspended=suspended,
            lot=100,
            t0=False,
            source="qmt",
        )
        for s in syms
    }
    quotes = {
        s: Quote(symbol=s, exch_ts_ms=_T0 // 1000, recv_us=_T0, last_e4=10 * E4, source="qmt", src_gen=1, stale=stale)
        for s in syms
    }
    return RefView(metas=metas, quotes=quotes, healthy=True, ref_gen=1)


def _ledger(
    positions: dict[tuple[str, str], int] | None = None,
    *,
    a2_open: bool = True,
    a2_biz: frozenset[OrderBiz] = frozenset({OrderBiz.BUY, OrderBiz.SELL}),
    **kw: object,
) -> LedgerView:
    opts: dict[str, object] = {"expected_conn_gen": "cg:1", "active_generation": 1}
    opts.update(kw)
    return LedgerView(
        positions=positions or {},
        account_caps={"a1": _caps(), "a2": _caps(a2_biz)},
        account_gate_open={"a1": True, "a2": a2_open},
        **opts,  # type: ignore[arg-type]
    )


def _opts(milestone: str = "M1", now_us: int = _T0) -> RouteOptions:
    return RouteOptions(now_us=now_us, conn_gen="cg:1", abs_deadline_us=now_us + 30_000_000, milestone=milestone)


def _target(legs: tuple[TargetLeg, ...], *, allow_flatten: bool = False, asof_us: int = _T0) -> StrategyTarget:
    return StrategyTarget(
        strategy_id="alpha",
        book="main",
        generation=1,
        target_id=1,
        mode="FULL",
        legs=legs,
        allow_flatten=allow_flatten,
        asof_us=asof_us,
        ttl_ms=30_000,
    )


def test_router_one_share_precision_and_no_redistribution_when_blocked() -> None:
    cfg = _book_cfg((("a1", 33_333_333, 500_000 * E4), ("a2", 66_666_667, 500_000 * E4)))
    # weight producing 153 shares stays 1-share precise (NO lot rounding before Actor Phase A!)
    t = _target((TargetLeg(symbol="600519.SH", qty=153),))
    res = AccountRouter.route(t, _ledger(a2_open=False), _ref("600519.SH"), cfg, _opts())
    assert res.accepted
    by_acct = {leg.account_id: leg for leg in res.routed_legs}
    # 153 * 33.333333% = 51, 153 * 66.666667% = 102; a2 is frozen -> blocked, NEVER redistributed to a1!
    assert by_acct["a1"].desired_qty == 51 and by_acct["a1"].blocked == ()
    assert by_acct["a2"].desired_qty == 102 and BlockedReason.ACCOUNT_GATE_CLOSED in by_acct["a2"].blocked

    # Largest remainder tie-break follows route declaration order (50/50 split of 3 -> a1=2, a2=1)
    cfg50 = _book_cfg()
    res_tie = AccountRouter.route(
        _target((TargetLeg(symbol="600519.SH", qty=3),)), _ledger(), _ref("600519.SH"), cfg50, _opts()
    )
    assert [leg.desired_qty for leg in res_tie.routed_legs] == [2, 1]


def test_router_flatten_two_step_and_no_cross_account_migration() -> None:
    cfg = _book_cfg()
    ref = _ref("600519.SH")

    # 1) Flatten zero (including M2 mixed (200, -100) -> T=0 => (0, 0))
    res_flat = AccountRouter.route(
        _target((), allow_flatten=True),
        _ledger({("a1", "600519.SH"): 200, ("a2", "600519.SH"): -100}),
        ref,
        cfg,
        _opts(milestone="M2"),
    )
    assert res_flat.accepted and [leg.desired_qty for leg in res_flat.routed_legs] == [0, 0]

    # 2) Mixed (200, -100) -> T=150 => (150, 0) (never asks a2 to buy/sell beyond flattening)
    res_mix = AccountRouter.route(
        _target((TargetLeg(symbol="600519.SH", qty=150),)),
        _ledger({("a1", "600519.SH"): 200, ("a2", "600519.SH"): -100}),
        ref,
        cfg,
        _opts(milestone="M2"),
    )
    assert res_mix.accepted and [leg.desired_qty for leg in res_mix.routed_legs] == [150, 0]

    # 3) Same-direction reduce (200, 0) -> T=150 => (150, 0) (no cross-account migration!)
    res_red = AccountRouter.route(
        _target((TargetLeg(symbol="600519.SH", qty=150),)),
        _ledger({("a1", "600519.SH"): 200, ("a2", "600519.SH"): 0}),
        ref,
        cfg,
        _opts(),
    )
    assert res_red.accepted and [leg.desired_qty for leg in res_red.routed_legs] == [150, 0]

    # 4) Short reduce (-200, 0) -> T=-100 => (-100, 0)
    res_short = AccountRouter.route(
        _target((TargetLeg(symbol="600519.SH", qty=-100),)),
        _ledger({("a1", "600519.SH"): -200, ("a2", "600519.SH"): 0}),
        ref,
        cfg,
        _opts(milestone="M2"),
    )
    assert res_short.accepted and [leg.desired_qty for leg in res_short.routed_legs] == [-100, 0]

    # 5) Pure zero-crossing (200, 0) -> T=-100 => (0, 0) (flatten first, reverse next round)
    res_cross = AccountRouter.route(
        _target((TargetLeg(symbol="600519.SH", qty=-100),)),
        _ledger({("a1", "600519.SH"): 200, ("a2", "600519.SH"): 0}),
        ref,
        cfg,
        _opts(milestone="M2"),
    )
    assert res_cross.accepted and [leg.desired_qty for leg in res_cross.routed_legs] == [0, 0]


def test_router_eight_level_quota_and_risk_checks() -> None:
    cfg = _book_cfg()
    ref = _ref("600519.SH")
    t = _target((TargetLeg(symbol="600519.SH", qty=200),))

    # Level 1: pause
    r1 = AccountRouter.route(t, _ledger(active_pauses=("GLOBAL",)), ref, cfg, _opts())
    assert not r1.accepted and r1.reject_code == "E_PAUSED"

    # Level 2: lease, generation, TTL, signal age
    assert (
        AccountRouter.route(t, _ledger(expected_conn_gen="cg:other"), ref, cfg, _opts()).reject_code
        == "E_NOT_LEASE_HOLDER"
    )
    assert AccountRouter.route(t, _ledger(active_generation=2), ref, cfg, _opts()).reject_code == "E_FENCED"
    assert (
        AccountRouter.route(
            t,
            _ledger(),
            ref,
            cfg,
            msgspec.structs.replace(_opts(), abs_deadline_us=_T0) if False else RouteOptions(_T0, "cg:1", _T0),
        ).reject_code
        == "E_TTL_EXPIRED"
    )
    stale_t = _target((TargetLeg(symbol="600519.SH", qty=200),), asof_us=_T0 - 10_000_000)
    assert AccountRouter.route(stale_t, _ledger(), ref, cfg, _opts()).reject_code == "E_STALE_SIGNAL"

    # Level 3: capability filter blocks a2 without redistributing to a1
    r3 = AccountRouter.route(t, _ledger(a2_biz=frozenset({OrderBiz.SELL})), ref, cfg, _opts())
    assert (
        r3.accepted
        and r3.routed_legs[0].desired_qty == 100
        and r3.routed_legs[1].blocked == (BlockedReason.UNSUPPORTED,)
    )

    # Level 4: max_open_orders (counts UNKNOWN!), max_name_e4, max_daily_buy_e4
    assert AccountRouter.route(t, _ledger(open_orders_cnt=10), ref, cfg, _opts()).reject_code == "E_QUOTA"
    big_t = _target((TargetLeg(symbol="600519.SH", qty=70_000),))  # 700,000 yuan > max_name_e4=600,000
    assert AccountRouter.route(big_t, _ledger(), ref, cfg, _opts()).reject_field == "max_name_e4"
    assert (
        AccountRouter.route(t, _ledger(daily_buy_e4=599_500 * E4), ref, cfg, _opts()).reject_field == "max_daily_buy_e4"
    )

    # Level 5: account_allocation_e4
    r5 = AccountRouter.route(t, _ledger(used_allocation_e4={"a1": 499_500 * E4}), ref, cfg, _opts())
    assert not r5.accepted and r5.reject_code == "E_QUOTA" and r5.reject_field == "account_allocation"

    # Level 7: suspended & stale quote
    r7_susp = AccountRouter.route(t, _ledger(), _ref("600519.SH", suspended=True), cfg, _opts())
    assert r7_susp.accepted and BlockedReason.SUSPENDED in r7_susp.routed_legs[0].blocked
    r7_stale = AccountRouter.route(t, _ledger(), _ref("600519.SH", stale=True), cfg, _opts())
    assert r7_stale.accepted and BlockedReason.QUOTE_STALE in r7_stale.routed_legs[0].blocked
