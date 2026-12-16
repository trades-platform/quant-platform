"""Two-tier conservative reservation engine for STOCK & CREDIT (doc/03 §6.1-§6.2)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Literal

from qp_contracts.enums import AccountType, BlockedReason, OrderBiz, Side
from qp_contracts.money import notional_e4
from qp_contracts.rules import FeeSchedule, fee_upper_bound_e4
from qp_exec.journal.db import UnitOfWork
from qp_exec.journal.rows import as_int, fetch_one, scalar_int


@dataclass(frozen=True, slots=True)
class AccountCashSnapshot:
    """Latest broker AccountView cash/debt observation for physical tier checks (never coerce None -> 0)."""

    account_type: AccountType
    cash_e4: int | None = None
    frozen_cash_e4: int | None = None
    collateral_buy_available_e4: int | None = None
    obs_us: int | None = None
    fetched_us: int = 0
    freshness: Literal["FRESH", "CACHED", "UNKNOWN"] = "UNKNOWN"
    complete: bool = False
    has_unverified_debts: bool = False


@dataclass(frozen=True, slots=True)
class ReserveRequest:
    account_id: str
    account_type: AccountType
    strategy_id: str
    book_id: str
    symbol: str
    biz: OrderBiz
    side: Side
    qty: int
    price_e4: int
    fee_schedule: FeeSchedule
    allocation_e4: int
    t0: bool = False
    n_orders: int = 1
    worst_price_e4: int | None = None
    phys_sellable_qty: int | None = None


@dataclass(frozen=True, slots=True)
class ReserveOutcome:
    ok: bool
    blocked: BlockedReason | None = None
    reserved_cash_e4: int = 0
    reserved_fee_e4: int = 0
    reserved_sell_qty: int = 0
    detail: str = ""


def _book_used_cash_e4(conn: sqlite3.Connection, account_id: str, strategy_id: str, book_id: str) -> int:
    held = scalar_int(
        conn,
        "SELECT COALESCE(SUM(reserved_cash_e4 + reserved_fee_e4), 0) FROM reservations"
        " WHERE account_id = ? AND strategy_id = ? AND book_id = ? AND state != 'RELEASED'",
        (account_id, strategy_id, book_id),
    )
    row = fetch_one(
        conn,
        "SELECT settled_cash_e4, pending_fill_cash_e4, budget_cap_e4 FROM book_ledger_cash"
        " WHERE account_id = ? AND strategy_id = ? AND book_id = ?",
        (account_id, strategy_id, book_id),
    )
    if row is None:
        return held
    settled, pending, cap = as_int(row[0]), as_int(row[1]), as_int(row[2])
    spent = max(0, cap - settled)
    return spent + max(0, pending) + held


def _uncovered_account_cash_e4(conn: sqlite3.Connection, account_id: str) -> int:
    """Sum of active buy reservations NOT yet reflected in the broker's latest AccountView obs_us."""
    return scalar_int(
        conn,
        "SELECT COALESCE(SUM(reserved_cash_e4 + reserved_fee_e4), 0) FROM reservations"
        " WHERE account_id = ? AND state != 'RELEASED' AND covered_by_broker_obs = 0",
        (account_id,),
    )


def _uncovered_account_sell_qty(conn: sqlite3.Connection, account_id: str, symbol: str) -> int:
    return scalar_int(
        conn,
        "SELECT COALESCE(SUM(reserved_sell_qty), 0) FROM reservations"
        " WHERE account_id = ? AND symbol = ? AND state != 'RELEASED' AND covered_by_broker_obs = 0",
        (account_id, symbol),
    )


def _has_opening_baseline(conn: sqlite3.Connection, account_id: str) -> bool:
    return (
        scalar_int(
            conn,
            "SELECT COUNT(*) FROM ledger_opening_baselines WHERE account_id = ?",
            (account_id,),
        )
        > 0
    )


def _check_buy(conn: sqlite3.Connection, req: ReserveRequest, snap: AccountCashSnapshot) -> ReserveOutcome:
    if (
        req.account_type is AccountType.CREDIT
        and snap.has_unverified_debts
        and not _has_opening_baseline(conn, req.account_id)
    ):
        return ReserveOutcome(False, BlockedReason.UNSUPPORTED, detail="CREDIT unverified debts require baseline")

    px = req.worst_price_e4 if req.worst_price_e4 is not None else req.price_e4
    notional = notional_e4(px, req.qty)
    fee_ub = fee_upper_bound_e4(req.fee_schedule, "BUY", px, req.qty, n_orders=req.n_orders)
    need_e4 = notional + fee_ub

    # Tier 1: (strategy_id, book_id) static allocation & book settled cash
    used_book = _book_used_cash_e4(conn, req.account_id, req.strategy_id, req.book_id)
    if used_book + need_e4 > req.allocation_e4:
        return ReserveOutcome(False, BlockedReason.QUOTA, detail=f"book allocation exceeded: {used_book}+{need_e4}")

    row = fetch_one(
        conn,
        "SELECT settled_cash_e4, pending_fill_cash_e4 FROM book_ledger_cash"
        " WHERE account_id = ? AND strategy_id = ? AND book_id = ?",
        (req.account_id, req.strategy_id, req.book_id),
    )
    if row is not None:
        held_book = scalar_int(
            conn,
            "SELECT COALESCE(SUM(reserved_cash_e4 + reserved_fee_e4), 0) FROM reservations"
            " WHERE account_id = ? AND strategy_id = ? AND book_id = ? AND state != 'RELEASED'",
            (req.account_id, req.strategy_id, req.book_id),
        )
        avail_book = as_int(row[0]) - as_int(row[1]) - held_book
        if avail_book < need_e4:
            return ReserveOutcome(False, BlockedReason.QUOTA, detail=f"book cash {avail_book} < {need_e4}")

    # Tier 2: physical account available cash (deduplicated via covered_by_broker_obs)
    broker_avail = snap.cash_e4 if req.account_type is AccountType.STOCK else snap.collateral_buy_available_e4
    if broker_avail is None:
        return ReserveOutcome(False, BlockedReason.QUOTA, detail="broker available cash is None (unobserved)")
    uncovered = _uncovered_account_cash_e4(conn, req.account_id)
    if broker_avail - uncovered < need_e4:
        return ReserveOutcome(
            False,
            BlockedReason.QUOTA,
            detail=f"physical cash {broker_avail}-{uncovered} < {need_e4}",
        )
    return ReserveOutcome(True, None, reserved_cash_e4=notional, reserved_fee_e4=fee_ub)


def _check_sell(conn: sqlite3.Connection, req: ReserveRequest) -> ReserveOutcome:
    row = fetch_one(
        conn,
        "SELECT total_qty, yesterday_sellable_qty, internal_locked_today_qty, reserved_sell_qty"
        " FROM book_ledger_positions WHERE account_id = ? AND strategy_id = ? AND book_id = ? AND symbol = ?",
        (req.account_id, req.strategy_id, req.book_id, req.symbol),
    )
    if row is None:
        return ReserveOutcome(False, BlockedReason.T1_UNSELLABLE, detail="no position row for sell")
    total_qty, yest_qty, locked_today, res_sell = (
        as_int(row[0]),
        as_int(row[1]),
        as_int(row[2]),
        as_int(row[3]),
    )
    held_sell_res = scalar_int(
        conn,
        "SELECT COALESCE(SUM(reserved_sell_qty), 0) FROM reservations"
        " WHERE account_id = ? AND strategy_id = ? AND book_id = ? AND symbol = ? AND state != 'RELEASED'",
        (req.account_id, req.strategy_id, req.book_id, req.symbol),
    )
    eff_res = max(res_sell, held_sell_res)
    if req.t0:
        book_avail = total_qty - locked_today - eff_res
        if book_avail < req.qty:
            return ReserveOutcome(False, BlockedReason.QUOTA, detail=f"T+0 sellable {book_avail} < {req.qty}")
    else:
        book_avail = yest_qty - eff_res
        if book_avail < req.qty:
            return ReserveOutcome(False, BlockedReason.T1_UNSELLABLE, detail=f"T+1 sellable {book_avail} < {req.qty}")

    if req.phys_sellable_qty is not None:
        uncovered_sell = _uncovered_account_sell_qty(conn, req.account_id, req.symbol)
        if req.phys_sellable_qty - uncovered_sell < req.qty:
            return ReserveOutcome(
                False,
                BlockedReason.T1_UNSELLABLE,
                detail=f"physical sellable {req.phys_sellable_qty}-{uncovered_sell} < {req.qty}",
            )
    return ReserveOutcome(True, None, reserved_sell_qty=req.qty)


def evaluate_reservation(
    conn: sqlite3.Connection,
    req: ReserveRequest,
    snap: AccountCashSnapshot,
) -> ReserveOutcome:
    """Pure DB-read two-tier reservation validation inside the Actor's BEGIN IMMEDIATE transaction."""
    if req.qty <= 0 or req.price_e4 <= 0:
        return ReserveOutcome(False, BlockedReason.QUOTA, detail="qty and price_e4 must be positive")
    if req.side is Side.BUY:
        return _check_buy(conn, req, snap)
    if req.side is Side.SELL:
        return _check_sell(conn, req)
    return ReserveOutcome(False, BlockedReason.UNSUPPORTED, detail=f"unsupported side {req.side}")


def mark_covered_by_broker_obs(uow: UnitOfWork, account_id: str, obs_us: int) -> int:
    """Mark reservations created at or before a fresh AccountView.obs_us as broker-covered."""
    cur = uow.conn.execute(
        "UPDATE reservations SET covered_by_broker_obs = 1, obs_us = ?, updated_us = ?"
        " WHERE account_id = ? AND state != 'RELEASED' AND covered_by_broker_obs = 0 AND created_us <= ?",
        (obs_us, uow.now_us, account_id, obs_us),
    )
    return cur.rowcount


def sync_reservation_after_terminal(uow: UnitOfWork, local_order_id: int) -> int:
    """Release ONLY unfilled remainder `qty - max(filled, settled)` on BROKER terminal (doc/03 §6.1 rule 3).

    Returns the released unfilled share quantity. Keeps unsettled-fill freeze until all TradeFacts arrive.
    """
    row = fetch_one(
        uow.conn,
        "SELECT reservation_id, qty, filled_qty, settled_trade_qty, price_e4, is_closed"
        " FROM outbound_orders WHERE local_order_id = ?",
        (local_order_id,),
    )
    if row is None or as_int(row[5]) != 1:
        return 0
    res_id, qty_raw, filled, settled, px_raw = (
        as_int(row[0]),
        row[1],
        as_int(row[2]),
        as_int(row[3]),
        row[4],
    )
    qty = as_int(qty_raw) if qty_raw is not None else 0
    unfilled = max(0, qty - max(filled, settled))
    unsettled = max(0, filled - settled)
    if unsettled == 0:
        uow.conn.execute(
            "UPDATE reservations SET reserved_cash_e4 = 0, reserved_fee_e4 = 0, reserved_sell_qty = 0,"
            " state = 'RELEASED', updated_us = ? WHERE reservation_id = ? AND state != 'RELEASED'",
            (uow.now_us, res_id),
        )
        return unfilled

    # Terminal with fills not yet fully settled: retain ONLY unsettled portion, never release early.
    px = as_int(px_raw) if px_raw is not None else 0
    keep_cash = notional_e4(px, unsettled) if px > 0 else 0
    uow.conn.execute(
        "UPDATE reservations SET"
        " reserved_cash_e4 = CASE WHEN reserved_cash_e4 > 0 THEN MIN(reserved_cash_e4, ?) ELSE 0 END,"
        " reserved_sell_qty = CASE WHEN reserved_sell_qty > 0 THEN MIN(reserved_sell_qty, ?) ELSE 0 END,"
        " state = 'SETTLED_PENDING_BROKER', updated_us = ?"
        " WHERE reservation_id = ? AND state != 'RELEASED'",
        (keep_cash, unsettled, uow.now_us, res_id),
    )
    return unfilled
