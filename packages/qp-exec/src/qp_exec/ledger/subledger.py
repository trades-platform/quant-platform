"""Conservative (strategy_id, book) sub-ledger accounting, OVER_ALLOC & FEE_OVERFLOW (doc/03 §6)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from qp_contracts.enums import Side
from qp_contracts.money import avg_price_e4
from qp_exec.journal import audit, barriers, orders, pauses
from qp_exec.journal.db import UnitOfWork
from qp_exec.journal.errors import ProjectionConflictError
from qp_exec.journal.rows import as_int, fetch_one


class OverAllocError(ProjectionConflictError):
    """Cumulative settled fills exceeded outbound order qty; account frozen immediately."""


@dataclass(frozen=True, slots=True)
class BookCashRow:
    account_id: str
    strategy_id: str
    book_id: str
    budget_cap_e4: int
    settled_cash_e4: int
    reserved_cash_e4: int
    pending_fill_cash_e4: int
    fee_est_e4: int
    commission_obs_e4: int
    commission_obs_missing_cnt: int
    fee_settled_e4: int
    fee_adj_e4: int
    realized_pnl_e4: int


@dataclass(frozen=True, slots=True)
class BookPositionRow:
    account_id: str
    strategy_id: str
    book_id: str
    symbol: str
    total_qty: int
    yesterday_sellable_qty: int
    today_bought_qty: int
    internal_locked_today_qty: int
    reserved_sell_qty: int
    pending_fill_signed_qty: int
    avg_cost_e4: int


@dataclass(frozen=True, slots=True)
class FillInput:
    trade: orders.TradeSpec
    strategy_id: str
    book_id: str
    side: Side
    t0: bool = False
    fee_est_e4: int = 0
    commission_obs_e4: int | None = None
    local_order_id: int | None = None


@dataclass(frozen=True, slots=True)
class FillOutcome:
    applied: bool
    duplicate: bool = False
    over_alloc: bool = False
    applied_trade_id: int | None = None
    fee_overflow_tier: str | None = None  # "A" | "B" | "AB" | None


def init_book_cash(
    uow: UnitOfWork,
    account_id: str,
    strategy_id: str,
    book_id: str,
    budget_cap_e4: int,
) -> None:
    """Create initial book_ledger_cash row if missing."""
    uow.conn.execute(
        "INSERT INTO book_ledger_cash(account_id, strategy_id, book_id, budget_cap_e4, settled_cash_e4, updated_us)"
        " VALUES (?,?,?,?,?,?) ON CONFLICT(account_id, strategy_id, book_id) DO NOTHING",
        (account_id, strategy_id, book_id, budget_cap_e4, budget_cap_e4, uow.now_us),
    )


def get_book_cash(conn: sqlite3.Connection, account_id: str, strategy_id: str, book_id: str) -> BookCashRow | None:
    row = fetch_one(
        conn,
        "SELECT budget_cap_e4, settled_cash_e4, reserved_cash_e4, pending_fill_cash_e4, fee_est_e4,"
        " commission_obs_e4, commission_obs_missing_cnt, fee_settled_e4, fee_adj_e4, realized_pnl_e4"
        " FROM book_ledger_cash WHERE account_id = ? AND strategy_id = ? AND book_id = ?",
        (account_id, strategy_id, book_id),
    )
    if row is None:
        return None
    return BookCashRow(
        account_id=account_id,
        strategy_id=strategy_id,
        book_id=book_id,
        budget_cap_e4=as_int(row[0]),
        settled_cash_e4=as_int(row[1]),
        reserved_cash_e4=as_int(row[2]),
        pending_fill_cash_e4=as_int(row[3]),
        fee_est_e4=as_int(row[4]),
        commission_obs_e4=as_int(row[5]),
        commission_obs_missing_cnt=as_int(row[6]),
        fee_settled_e4=as_int(row[7]),
        fee_adj_e4=as_int(row[8]),
        realized_pnl_e4=as_int(row[9]),
    )


def get_book_position(
    conn: sqlite3.Connection,
    account_id: str,
    strategy_id: str,
    book_id: str,
    symbol: str,
) -> BookPositionRow | None:
    row = fetch_one(
        conn,
        "SELECT total_qty, yesterday_sellable_qty, today_bought_qty, internal_locked_today_qty,"
        " reserved_sell_qty, pending_fill_signed_qty, avg_cost_e4"
        " FROM book_ledger_positions WHERE account_id = ? AND strategy_id = ? AND book_id = ? AND symbol = ?",
        (account_id, strategy_id, book_id, symbol),
    )
    if row is None:
        return None
    return BookPositionRow(
        account_id=account_id,
        strategy_id=strategy_id,
        book_id=book_id,
        symbol=symbol,
        total_qty=as_int(row[0]),
        yesterday_sellable_qty=as_int(row[1]),
        today_bought_qty=as_int(row[2]),
        internal_locked_today_qty=as_int(row[3]),
        reserved_sell_qty=as_int(row[4]),
        pending_fill_signed_qty=as_int(row[5]),
        avg_cost_e4=as_int(row[6]),
    )


def _log_anomaly(uow: UnitOfWork, account_id: str, trading_day: str, kind: str, detail: str) -> None:
    uow.conn.execute(
        "INSERT INTO external_anomaly_audit(account_id, trading_day, kind, detail_json, detected_us)"
        " VALUES (?,?,?,?,?)",
        (account_id, trading_day, kind, detail, uow.now_us),
    )


def _precheck_over_alloc(uow: UnitOfWork, fill: FillInput) -> tuple[bool, int | None, int]:
    """Check whether applying `fill` would exceed outbound order qty BEFORE writing the trade.

    On OVER_ALLOC, persists `external_anomaly_audit` + `MANUAL_HOLD` barrier in the SAME committed txn
    without applying the excess fill (so the freeze survives restart).
    """
    if fill.trade.cid is None:
        return False, None, 0
    row = fetch_one(
        uow.conn,
        "SELECT local_order_id, qty, settled_trade_qty, reservation_id FROM outbound_orders"
        " WHERE broker_id = ? AND gateway_id = ? AND exec_identity = ? AND cid = ?",
        (*uow.domain.as_tuple(), fill.trade.cid),
    )
    if row is None:
        return False, None, 0
    oid, qty_raw, settled_qty, res_id = as_int(row[0]), row[1], as_int(row[2]), as_int(row[3])
    if qty_raw is not None and settled_qty + fill.trade.qty > as_int(qty_raw):
        _log_anomaly(
            uow,
            fill.trade.account_id,
            fill.trade.trading_day,
            "OVER_ALLOC",
            f'{{"local_order_id":{oid},"qty":{as_int(qty_raw)},"settled":{settled_qty + fill.trade.qty}}}',
        )
        barriers.open_barrier(
            uow,
            barriers.BarrierSpec(
                account_id=fill.trade.account_id,
                reason="external_diff",
                state="MANUAL_HOLD",
                evidence={"kind": "OVER_ALLOC", "local_order_id": oid},
            ),
        )
        return True, res_id, 0
    fee_row = fetch_one(uow.conn, "SELECT reserved_fee_e4 FROM reservations WHERE reservation_id = ?", (res_id,))
    return False, res_id, (as_int(fee_row[0]) if fee_row is not None else 0)


def _update_position_on_fill(uow: UnitOfWork, fill: FillInput) -> int:
    """Update book_ledger_positions for BUY/SELL fill; returns realized PnL delta in _e4."""
    t = fill.trade
    pos = get_book_position(uow.conn, t.account_id, fill.strategy_id, fill.book_id, t.symbol)
    old_total = pos.total_qty if pos else 0
    old_yest = pos.yesterday_sellable_qty if pos else 0
    old_today = pos.today_bought_qty if pos else 0
    old_cost = pos.avg_cost_e4 if pos else 0

    realized_delta = 0
    if fill.side is Side.BUY:
        new_total = old_total + t.qty
        new_today = old_today + t.qty
        new_yest = old_yest + (t.qty if fill.t0 else 0)
        new_cost = avg_price_e4(old_total * old_cost + t.amount_e4, new_total) or 0
    else:
        new_total = old_total - t.qty
        new_yest = max(0, old_yest - t.qty)
        new_today = old_today if not fill.t0 else max(0, old_today - max(0, t.qty - old_yest))
        new_cost = old_cost if new_total > 0 else 0
        realized_delta = t.amount_e4 - old_cost * t.qty

    uow.conn.execute(
        "INSERT INTO book_ledger_positions(account_id, strategy_id, book_id, symbol, total_qty,"
        " yesterday_sellable_qty, today_bought_qty, avg_cost_e4, updated_us) VALUES (?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(account_id, strategy_id, book_id, symbol) DO UPDATE SET"
        " total_qty = excluded.total_qty, yesterday_sellable_qty = excluded.yesterday_sellable_qty,"
        " today_bought_qty = excluded.today_bought_qty, avg_cost_e4 = excluded.avg_cost_e4,"
        " updated_us = excluded.updated_us",
        (t.account_id, fill.strategy_id, fill.book_id, t.symbol, new_total, new_yest, new_today, new_cost, uow.now_us),
    )
    return realized_delta


def _check_fee_overflow(
    uow: UnitOfWork,
    fill: FillInput,
    reserved_fee_e4: int,
    new_settled_cash_e4: int,
) -> str | None:
    t = fill.trade
    tier_a = fill.commission_obs_e4 is not None and reserved_fee_e4 > 0 and fill.commission_obs_e4 > reserved_fee_e4
    tier_b = new_settled_cash_e4 < 0
    if tier_a:
        _log_anomaly(
            uow,
            t.account_id,
            t.trading_day,
            "FEE_OVERFLOW",
            f'{{"tier":"A","obs":{fill.commission_obs_e4},"reserved":{reserved_fee_e4}}}',
        )
        uow.freeze_gate(t.account_id, "fee_overflow_tier_a")
    if tier_b:
        _log_anomaly(
            uow,
            t.account_id,
            t.trading_day,
            "FEE_OVERFLOW",
            f'{{"tier":"B","settled_cash_e4":{new_settled_cash_e4}}}',
        )
        req = audit.WriteRequest(
            audit.system_key(uow.boot_seq, "fee_overflow_b", t.account_id, fill.strategy_id, fill.book_id, uow.now_us),
            "fee_overflow_pause",
            f"BOOK:{fill.strategy_id}:{fill.book_id}",
            {"settled_cash_e4": new_settled_cash_e4},
        )
        aid = audit.append_system(uow.conn, req, audit.AuditOutcome("OK"), uow.now_us)
        pauses.ensure_active(
            uow,
            pauses.PauseSpec(pauses.PauseScope.book(fill.strategy_id, fill.book_id), "MANUAL", "FEE_OVERFLOW_B"),
            aid,
        )
    if tier_a and tier_b:
        return "AB"
    if tier_a:
        return "A"
    return "B" if tier_b else None


def apply_fill(uow: UnitOfWork, fill: FillInput) -> FillOutcome:
    """Apply a deduplicated TradeFact to sub-ledger positions & cash with OVER_ALLOC/FEE_OVERFLOW checks."""
    # Check duplicate natural key first (idempotent replay never triggers OVER_ALLOC)
    d = uow.domain
    dup = fetch_one(
        uow.conn,
        "SELECT 1 FROM applied_trades WHERE broker_id = ? AND gateway_id = ? AND exec_identity = ? AND account_id = ?"
        " AND trading_day = ? AND exchange = ? AND broker_trade_id = ? AND broker_order_id = ?",
        (
            *d.as_tuple(),
            fill.trade.account_id,
            fill.trade.trading_day,
            fill.trade.exchange,
            fill.trade.broker_trade_id,
            fill.trade.broker_order_id,
        ),
    )
    if dup is not None:
        return FillOutcome(applied=False, duplicate=True)

    over_alloc, res_id, reserved_fee_e4 = _precheck_over_alloc(uow, fill)
    if over_alloc:
        return FillOutcome(applied=False, over_alloc=True)

    trade_id = orders.apply_trade(uow, fill.trade)
    if trade_id is None:
        return FillOutcome(applied=False, duplicate=True)
    realized_delta = _update_position_on_fill(uow, fill)

    t = fill.trade
    fee_charge = fill.commission_obs_e4 if fill.commission_obs_e4 is not None else fill.fee_est_e4
    cash_delta = -(t.amount_e4 + fee_charge) if fill.side is Side.BUY else (t.amount_e4 - fee_charge)
    obs_add = fill.commission_obs_e4 or 0
    missing_inc = 1 if fill.commission_obs_e4 is None else 0

    if get_book_cash(uow.conn, t.account_id, fill.strategy_id, fill.book_id) is None:
        init_book_cash(uow, t.account_id, fill.strategy_id, fill.book_id, 0)

    uow.conn.execute(
        "UPDATE book_ledger_cash SET settled_cash_e4 = settled_cash_e4 + ?,"
        " fee_est_e4 = fee_est_e4 + ?, commission_obs_e4 = commission_obs_e4 + ?,"
        " commission_obs_missing_cnt = commission_obs_missing_cnt + ?,"
        " realized_pnl_e4 = realized_pnl_e4 + ?, updated_us = ?"
        " WHERE account_id = ? AND strategy_id = ? AND book_id = ?",
        (
            cash_delta,
            fill.fee_est_e4,
            obs_add,
            missing_inc,
            realized_delta,
            uow.now_us,
            t.account_id,
            fill.strategy_id,
            fill.book_id,
        ),
    )
    updated_cash = get_book_cash(uow.conn, t.account_id, fill.strategy_id, fill.book_id)
    settled_after = updated_cash.settled_cash_e4 if updated_cash is not None else 0
    tier = _check_fee_overflow(uow, fill, reserved_fee_e4, settled_after)

    # Finalize reservation if order is already BROKER-terminal and all fills are now settled.
    if res_id is not None and t.cid is not None:
        orow = fetch_one(
            uow.conn,
            "SELECT is_closed, filled_qty, settled_trade_qty FROM outbound_orders"
            " WHERE broker_id = ? AND gateway_id = ? AND exec_identity = ? AND cid = ?",
            (*uow.domain.as_tuple(), t.cid),
        )
        if orow is not None and as_int(orow[0]) == 1 and as_int(orow[2]) >= as_int(orow[1]):
            uow.conn.execute(
                "UPDATE reservations SET reserved_cash_e4 = 0, reserved_fee_e4 = 0, reserved_sell_qty = 0,"
                " state = 'RELEASED', updated_us = ? WHERE reservation_id = ?",
                (uow.now_us, res_id),
            )
    return FillOutcome(applied=True, duplicate=False, applied_trade_id=trade_id, fee_overflow_tier=tier)


def rollover_trading_day(uow: UnitOfWork, account_id: str) -> int:
    """Day-cut: convert total_qty into yesterday_sellable_qty and clear today_bought_qty (doc/03 §6.2)."""
    cur = uow.conn.execute(
        "UPDATE book_ledger_positions SET yesterday_sellable_qty = total_qty, today_bought_qty = 0,"
        " internal_locked_today_qty = 0, updated_us = ? WHERE account_id = ?",
        (uow.now_us, account_id),
    )
    return cur.rowcount
