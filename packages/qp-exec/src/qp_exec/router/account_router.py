"""Pure deterministic AccountRouter with 1-share precision and 8-level checks (doc/03 §2)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

from qp_contracts.enums import BlockedReason, OrderBiz
from qp_contracts.ids import AccountId, Symbol
from qp_contracts.model.caps import BrokerCaps
from qp_contracts.model.market import InstrumentMeta, Quote
from qp_contracts.model.target import BookConfig, RouteEntry, StrategyTarget, TargetLeg
from qp_contracts.money import E8, notional_e4
from qp_contracts.rules import (
    check_target_structure,
    classify_symbol,
    notional_to_shares,
    reference_block,
    weight_to_shares,
)


@dataclass(frozen=True, slots=True)
class LedgerView:
    """Immutable read-only snapshot fed into pure AccountRouter.route."""

    positions: Mapping[tuple[AccountId, Symbol], int] = field(default_factory=dict)
    used_allocation_e4: Mapping[AccountId, int] = field(default_factory=dict)
    account_caps: Mapping[AccountId, BrokerCaps] = field(default_factory=dict)
    account_gate_open: Mapping[AccountId, bool] = field(default_factory=dict)
    active_pauses: tuple[str, ...] = ()
    expected_conn_gen: str | None = None
    active_generation: int | None = None
    daily_buy_e4: int = 0
    open_orders_cnt: int = 0  # includes UNKNOWN orders!
    orders_last_min: int = 0
    cancels_last_min: int = 0


@dataclass(frozen=True, slots=True)
class RefView:
    """Immutable read-only RefCache snapshot fed into pure AccountRouter.route."""

    metas: Mapping[Symbol, InstrumentMeta] = field(default_factory=dict)
    quotes: Mapping[Symbol, Quote] = field(default_factory=dict)
    healthy: bool = True
    ref_gen: int = 0


@dataclass(frozen=True, slots=True)
class RouteOptions:
    now_us: int
    conn_gen: str
    abs_deadline_us: int
    skew_tol_ms: int = 500
    milestone: str = "M1"


@dataclass(frozen=True, slots=True)
class RoutedLeg:
    account_id: AccountId
    symbol: Symbol
    desired_qty: int  # 1-share precision; lot rounding deferred to Actor Phase A!
    limit_px_e4: int | None = None
    blocked: tuple[BlockedReason, ...] = ()


@dataclass(frozen=True, slots=True)
class RouteResult:
    accepted: bool
    reject_code: str | None = None
    reject_field: str | None = None
    routed_legs: tuple[RoutedLeg, ...] = ()


def _largest_remainder(total: int, weights: list[int]) -> list[int]:
    """Allocate integer `total` (>= 0) across `weights` (>= 0) by largest remainder (tie -> index order)."""
    denom = sum(weights)
    if total <= 0 or denom <= 0:
        return [0] * len(weights)
    floors = [(total * w) // denom for w in weights]
    rems = [((total * w) % denom, -idx) for idx, w in enumerate(weights)]
    leftover = total - sum(floors)
    order = sorted(range(len(weights)), key=lambda i: rems[i], reverse=True)
    for idx in order[:leftover]:
        floors[idx] += 1
    return floors


def _split_symbol_across_accounts(
    target_qty: int,
    held_by_acct: list[int],
    routes: tuple[RouteEntry, ...],
) -> list[int]:
    """Exact doc/03 §2.1 routing invariants (1-share precision, no migration, no redistribution)."""
    n = len(routes)
    if target_qty == 0:
        return [0] * n

    sign = 1 if target_qty > 0 else -1
    same_idx = [i for i, h in enumerate(held_by_acct) if h * target_qty > 0]
    h_rem = sum(held_by_acct[i] for i in same_idx)

    # Pure zero-crossing with no same-sign holdings: flatten opposite accounts first (desired = 0)
    if not same_idx and any(h != 0 for h in held_by_acct):
        return [0] * n

    # Step A: opposite-sign accounts are always set to 0
    out = [held_by_acct[i] if i in same_idx else 0 for i in range(n)]
    delta_rem = target_qty - h_rem
    if delta_rem == 0:
        return out

    # Step B1: same-direction reduction (|T| < |H_rem|) -> deduct ONLY from same-sign accounts
    if abs(target_qty) < abs(h_rem):
        reduce_abs = abs(h_rem) - abs(target_qty)
        weights = [abs(held_by_acct[i]) for i in same_idx]
        deducts = _largest_remainder(reduce_abs, weights)
        for pos, idx in enumerate(same_idx):
            out[idx] = held_by_acct[idx] - sign * deducts[pos]
        return out

    # Step B2: same-direction add / new open (|T| > |H_rem|) -> split delta_rem by static share_e8
    add_abs = abs(delta_rem)
    shares = [r.share_e8 for r in routes]
    adds = _largest_remainder(add_abs, shares)
    for i in range(n):
        out[i] += sign * adds[i]
    return out


def _ref_price_for_leg(leg: TargetLeg, ref: RefView) -> int | None:
    if leg.limit_px_e4 is not None:
        return leg.limit_px_e4
    q = ref.quotes.get(leg.symbol)
    if q is not None and not q.stale and q.last_e4 is not None and q.last_e4 > 0:
        return q.last_e4
    return None


def _resolve_logical_qty(leg: TargetLeg, book_cfg: BookConfig, ref: RefView) -> int | None:
    if leg.qty is not None:
        return leg.qty
    px = _ref_price_for_leg(leg, ref)
    if px is None or px <= 0:
        return None
    if leg.weight_e8 is not None:
        return weight_to_shares(leg.weight_e8, book_cfg.capital_e4, px)
    if leg.notional_e4 is not None:
        return notional_to_shares(leg.notional_e4, px)
    return None


def _check_book_rate_quotas(ledger: LedgerView, book_cfg: BookConfig) -> RouteResult | None:
    if ledger.open_orders_cnt >= book_cfg.max_open_orders:
        return RouteResult(False, "E_QUOTA", "max_open_orders")
    if ledger.orders_last_min >= book_cfg.max_orders_per_min:
        return RouteResult(False, "E_QUOTA", "max_orders_per_min")
    if ledger.cancels_last_min >= book_cfg.max_cancels_per_min:
        return RouteResult(False, "E_QUOTA", "max_cancels_per_min")
    return None


def _check_levels_1_2(
    target: StrategyTarget,
    ledger: LedgerView,
    book_cfg: BookConfig,
    opts: RouteOptions,
) -> RouteResult | None:
    if ledger.active_pauses:
        return RouteResult(False, "E_PAUSED", "pauses")
    if ledger.expected_conn_gen is None or opts.conn_gen != ledger.expected_conn_gen:
        return RouteResult(False, "E_NOT_LEASE_HOLDER", "conn_gen")
    if ledger.active_generation != target.generation:
        return RouteResult(False, "E_FENCED", "generation")
    if opts.now_us >= opts.abs_deadline_us:
        return RouteResult(False, "E_TTL_EXPIRED", "ttl_ms")
    max_age_us = (book_cfg.max_signal_age_ms + opts.skew_tol_ms) * 1000
    if opts.now_us - target.asof_us > max_age_us:
        return RouteResult(False, "E_STALE_SIGNAL", "asof_us")
    return _check_book_rate_quotas(ledger, book_cfg)


def _leg_blockers(
    leg_ctx: tuple[AccountId, Symbol, int],
    ledger: LedgerView,
    ref: RefView,
    book_cfg: BookConfig,
    now_us: int,
) -> tuple[BlockedReason, ...]:
    acct, symbol, delta_q = leg_ctx
    reasons: list[BlockedReason] = []
    # Level 3: universe & capability filter (never redistributed!)
    inst_class = classify_symbol(symbol)
    exch = symbol.split(".")[1]
    u = book_cfg.universe
    in_uni = exch in u.markets and inst_class in u.kinds and (not u.allow or symbol in u.allow) and symbol not in u.deny
    caps = ledger.account_caps.get(acct)
    enabled = set(book_cfg.enabled_biz)
    needed_biz = {OrderBiz.BUY, OrderBiz.COLLATERAL_BUY} if delta_q > 0 else {OrderBiz.SELL, OrderBiz.COLLATERAL_SELL}
    cap_ok = (
        caps is not None
        and exch in caps.markets
        and inst_class in caps.instrument_classes
        and bool(enabled & caps.biz & needed_biz)
    )
    if not in_uni or not cap_ok:
        reasons.append(BlockedReason.UNSUPPORTED)
    if not ledger.account_gate_open.get(acct, False):
        reasons.append(BlockedReason.ACCOUNT_GATE_CLOSED)

    # Level 7: RefCache meta & quote freshness
    if not ref.healthy:
        reasons.append(BlockedReason.REF_UNAVAILABLE)
    else:
        meta = ref.metas.get(symbol)
        if meta is None:
            reasons.append(BlockedReason.REF_UNAVAILABLE)
        else:
            blk = reference_block(meta)
            if blk == "SUSPENDED":
                reasons.append(BlockedReason.SUSPENDED)
            elif blk is not None:
                reasons.append(BlockedReason.REF_UNAVAILABLE)
        q = ref.quotes.get(symbol)
        if q is None or q.stale or now_us - q.recv_us > book_cfg.exec_default.max_quote_age_ms * 1000:
            reasons.append(BlockedReason.QUOTE_STALE)
    return tuple(dict.fromkeys(reasons))


def _check_book_and_alloc_exposure(
    routed: list[RoutedLeg],
    ledger: LedgerView,
    ref: RefView,
    book_cfg: BookConfig,
) -> RouteResult | None:
    gross_e4 = 0
    by_symbol_e4: dict[str, int] = {}
    new_buy_e4 = 0
    add_alloc_by_acct: dict[str, int] = {}
    for leg in routed:
        px = leg.limit_px_e4
        if px is None:
            q = ref.quotes.get(leg.symbol)
            px = q.last_e4 if q is not None and q.last_e4 is not None else 0
        if px <= 0:
            continue
        exp = notional_e4(px, abs(leg.desired_qty))
        gross_e4 += exp
        by_symbol_e4[leg.symbol] = by_symbol_e4.get(leg.symbol, 0) + exp
        held = ledger.positions.get((leg.account_id, leg.symbol), 0)
        if leg.desired_qty > held:
            buy_val = notional_e4(px, leg.desired_qty - held)
            new_buy_e4 += buy_val
            add_alloc_by_acct[leg.account_id] = add_alloc_by_acct.get(leg.account_id, 0) + buy_val

    if gross_e4 > book_cfg.max_gross_e4:
        return RouteResult(False, "E_QUOTA", "max_gross_e4")
    if any(val > book_cfg.max_name_e4 for val in by_symbol_e4.values()):
        return RouteResult(False, "E_QUOTA", "max_name_e4")
    if ledger.daily_buy_e4 + new_buy_e4 > book_cfg.max_daily_buy_e4:
        return RouteResult(False, "E_QUOTA", "max_daily_buy_e4")

    # Level 5: per-account static allocation_e4 (including held, in-flight, and UNKNOWN)
    for route in book_cfg.routes:
        used = ledger.used_allocation_e4.get(route.account_id, 0) + add_alloc_by_acct.get(route.account_id, 0)
        if used > route.allocation_e4:
            return RouteResult(False, "E_QUOTA", "account_allocation")
    return None


class AccountRouter:
    """Pure deterministic multi-account target router (doc/03 §2)."""

    @staticmethod
    def route(
        target: StrategyTarget,
        ledger: LedgerView,
        ref: RefView,
        book_cfg: BookConfig,
        opts: RouteOptions,
    ) -> RouteResult:
        ms: Literal["M1", "M2"] = "M2" if opts.milestone == "M2" else "M1"
        struct_err = check_target_structure(target, milestone=ms)
        if struct_err is not None:
            return RouteResult(False, struct_err.code, struct_err.field)

        early = _check_levels_1_2(target, ledger, book_cfg, opts)
        if early is not None:
            return early

        routes = book_cfg.routes
        if not routes or sum(r.share_e8 for r in routes) != E8:
            return RouteResult(False, "E_INVALID_TARGET", "routes")

        target_map: dict[Symbol, TargetLeg] = {leg.symbol: leg for leg in target.legs}
        held_syms = {sym for (_, sym), qty in ledger.positions.items() if qty != 0}
        all_syms = sorted(set(target_map) | (held_syms if target.mode == "FULL" else set()))

        routed: list[RoutedLeg] = []
        for sym in all_syms:
            leg = target_map.get(sym)
            if leg is None:
                logical_qty = 0
                limit_px = None
            else:
                resolved = _resolve_logical_qty(leg, book_cfg, ref)
                if resolved is None:
                    for r in routes:
                        routed.append(
                            RoutedLeg(
                                account_id=r.account_id,
                                symbol=sym,
                                desired_qty=ledger.positions.get((r.account_id, sym), 0),
                                limit_px_e4=leg.limit_px_e4,
                                blocked=(BlockedReason.REF_UNAVAILABLE,),
                            )
                        )
                    continue
                logical_qty = resolved
                limit_px = leg.limit_px_e4

            held_vec = [ledger.positions.get((r.account_id, sym), 0) for r in routes]
            desired_vec = _split_symbol_across_accounts(logical_qty, held_vec, routes)
            for idx, r in enumerate(routes):
                des = desired_vec[idx]
                delta = des - held_vec[idx]
                blk = (
                    _leg_blockers((r.account_id, sym, delta), ledger, ref, book_cfg, opts.now_us) if delta != 0 else ()
                )
                routed.append(
                    RoutedLeg(
                        account_id=r.account_id,
                        symbol=sym,
                        desired_qty=des,
                        limit_px_e4=limit_px,
                        blocked=blk,
                    )
                )

        exp_err = _check_book_and_alloc_exposure(routed, ledger, ref, book_cfg)
        if exp_err is not None:
            return exp_err
        return RouteResult(True, routed_legs=tuple(routed))
