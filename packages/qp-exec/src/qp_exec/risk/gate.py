"""9-item synchronous pre-dispatch gate and post-commit zero-await re-check (doc/03 §3.2)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from qp_contracts.enums import BlockedReason, Side
from qp_contracts.model.common import SessionToken
from qp_contracts.model.market import InstrumentMeta, Quote
from qp_contracts.rules import check_limit_price, reference_block
from qp_exec.journal import barriers, orders, pauses, strategies
from qp_exec.journal.errors import InterlockConflictError
from qp_exec.journal.rows import as_int, as_str, fetch_one


@dataclass(frozen=True, slots=True)
class PreDispatchInput:
    """All synchronous inputs needed for the 9-item pre-dispatch gate inside BEGIN IMMEDIATE."""

    strategy_id: str
    book_id: str
    account_id: str
    symbol: str
    side: Side
    entity_id: str
    conn_gen: str
    expected_conn_gen: str | None
    generation: int
    target_id: int
    abs_deadline_us: int
    now_us: int
    session: SessionToken | None
    expected_conn_instance: str | None
    ref_healthy: bool
    ref_gen: int
    expected_ref_gen: int
    quote: Quote | None
    max_quote_age_ms: int
    meta: InstrumentMeta | None
    price_e4: int
    limit_px_e4: int | None = None
    allow_fast_path_target: bool = False
    gateway_paused: bool = False
    fee_overflow_account_frozen: bool = False
    fee_overflow_book_frozen: bool = False
    is_opening: bool = True


@dataclass(frozen=True, slots=True)
class RiskDecision:
    ok: bool
    failed_item: int | None = None
    code: str | None = None
    blocked: BlockedReason | None = None
    detail: str = ""


def _check_items_1_to_4(conn: sqlite3.Connection, inp: PreDispatchInput) -> RiskDecision | None:
    # Item 1: strategy in-memory lease conn_gen
    if inp.expected_conn_gen is None or inp.conn_gen != inp.expected_conn_gen:
        return RiskDecision(
            False, 1, "E_NOT_LEASE_HOLDER", BlockedReason.ACCOUNT_GATE_CLOSED, "conn_gen lease mismatch"
        )
    # Item 2: generation == active_generation
    active_gen = strategies.active_generation(conn, inp.strategy_id)
    if active_gen != inp.generation:
        return RiskDecision(
            False, 2, "E_FENCED", BlockedReason.ACCOUNT_GATE_CLOSED, f"active_gen={active_gen} != {inp.generation}"
        )
    # Item 3: current active target is target_id & WORKING (or same-txn fast-path)
    if not inp.allow_fast_path_target:
        row = fetch_one(
            conn,
            "SELECT t.state, b.active_target_id FROM book_versions b"
            " LEFT JOIN strategy_targets t ON t.strategy_id = b.strategy_id AND t.book_id = b.book_id"
            " AND t.generation = b.generation AND t.target_id = ?"
            " WHERE b.strategy_id = ? AND b.book_id = ?",
            (inp.target_id, inp.strategy_id, inp.book_id),
        )
        if row is None or row[0] is None or row[1] is None:
            return RiskDecision(False, 3, "E_STALE_TARGET", BlockedReason.ACCOUNT_GATE_CLOSED, "target not active")
        if as_int(row[1]) != inp.target_id or as_str(row[0]) not in ("ACCEPTED", "WORKING"):
            return RiskDecision(False, 3, "E_STALE_TARGET", BlockedReason.ACCOUNT_GATE_CLOSED, f"target state={row[0]}")
    # Item 4: strict now_us < abs_deadline_us
    if inp.now_us >= inp.abs_deadline_us:
        return RiskDecision(False, 4, "E_TTL_EXPIRED", BlockedReason.ACCOUNT_GATE_CLOSED, "target deadline expired")
    return None


def _check_item_5_pauses_and_barriers(conn: sqlite3.Connection, inp: PreDispatchInput) -> RiskDecision | None:
    if inp.gateway_paused:
        return RiskDecision(False, 5, "E_PAUSED", BlockedReason.ACCOUNT_GATE_CLOSED, "gateway paused")
    if pauses.active_hits(conn, account_id=inp.account_id, strategy_id=inp.strategy_id, book_id=inp.book_id):
        return RiskDecision(False, 5, "E_PAUSED", BlockedReason.ACCOUNT_GATE_CLOSED, "active persistent pause")
    if inp.is_opening and (inp.fee_overflow_account_frozen or inp.fee_overflow_book_frozen):
        return RiskDecision(False, 5, "E_PAUSED", BlockedReason.ACCOUNT_GATE_CLOSED, "FEE_OVERFLOW opening freeze")
    for b in barriers.open_barriers(conn, inp.account_id):
        if b.scope_level == "ACCOUNT" or (b.scope_level == "SYMBOL" and b.symbol == inp.symbol):
            return RiskDecision(
                False, 5, "E_FROZEN", BlockedReason.ACCOUNT_GATE_CLOSED, f"open barrier {b.barrier_id}:{b.reason}"
            )
    return None


def _check_items_5_to_8(conn: sqlite3.Connection, inp: PreDispatchInput) -> RiskDecision | None:
    item5 = _check_item_5_pauses_and_barriers(conn, inp)
    if item5 is not None:
        return item5
    # Item 6: live SessionToken & conn_instance match
    if (
        inp.session is None
        or inp.session.authenticated_only
        or inp.expected_conn_instance is None
        or inp.session.conn_instance != inp.expected_conn_instance
    ):
        return RiskDecision(
            False, 6, "E_NOT_READY", BlockedReason.ACCOUNT_GATE_CLOSED, "session not LIVE or conn_instance moved"
        )
    # Item 7: account gate OPEN (no open account barrier, zero UNKNOWN)
    gate = orders.account_gate(conn, inp.account_id)
    if not gate.open:
        return RiskDecision(
            False, 7, "E_FROZEN", BlockedReason.ACCOUNT_GATE_CLOSED, f"account gate closed: {gate.reasons}"
        )
    # Item 8: cross-account opposite-direction interlock
    if inp.side in (Side.BUY, Side.SELL):
        try:
            orders.check_interlock(conn, inp.entity_id, inp.symbol, inp.side.value)
        except InterlockConflictError as exc:
            return RiskDecision(False, 8, "E_INTERLOCK", BlockedReason.INTERLOCK, str(exc))
    return None


def _check_price_guardrails(inp: PreDispatchInput) -> RiskDecision | None:
    meta = inp.meta
    if meta is None:
        return RiskDecision(False, 9, "REF_UNAVAILABLE", BlockedReason.REF_UNAVAILABLE, "missing meta")
    px_err = check_limit_price(inp.price_e4, meta.tick_e4, meta.down_limit_e4, meta.up_limit_e4)
    if px_err is not None:
        return RiskDecision(False, 9, px_err.code, BlockedReason.LIMIT_UP_DOWN, px_err.detail or px_err.code)
    if inp.limit_px_e4 is not None:
        if inp.side is Side.BUY and inp.price_e4 > inp.limit_px_e4:
            return RiskDecision(False, 9, "INVALID_PRICE", BlockedReason.LIMIT_UP_DOWN, "buy price > limit_px_e4")
        if inp.side is Side.SELL and inp.price_e4 < inp.limit_px_e4:
            return RiskDecision(False, 9, "INVALID_PRICE", BlockedReason.LIMIT_UP_DOWN, "sell price < limit_px_e4")
    return None


def _check_item_9_ref_and_price(inp: PreDispatchInput) -> RiskDecision | None:
    if not inp.ref_healthy or inp.meta is None:
        return RiskDecision(False, 9, "REF_UNAVAILABLE", BlockedReason.REF_UNAVAILABLE, "ref unhealthy or missing meta")
    blk = reference_block(inp.meta)
    if blk == "SUSPENDED":
        return RiskDecision(False, 9, "SUSPENDED", BlockedReason.SUSPENDED, "symbol suspended")
    if blk is not None:
        return RiskDecision(False, 9, "REF_UNAVAILABLE", BlockedReason.REF_UNAVAILABLE, "incomplete ref meta")
    stale_quote = (
        inp.ref_gen != inp.expected_ref_gen
        or inp.quote is None
        or inp.quote.stale
        or inp.now_us - inp.quote.recv_us > inp.max_quote_age_ms * 1000
    )
    if stale_quote:
        return RiskDecision(False, 9, "QUOTE_STALE", BlockedReason.QUOTE_STALE, "ref_gen moved or quote stale")
    return _check_price_guardrails(inp)


def check_nine_items(conn: sqlite3.Connection, inp: PreDispatchInput) -> RiskDecision:
    """Evaluate all 9 pre-dispatch checks synchronously inside the Actor write transaction."""
    fail = _check_items_1_to_4(conn, inp) or _check_items_5_to_8(conn, inp) or _check_item_9_ref_and_price(inp)
    return fail if fail is not None else RiskDecision(True)


@dataclass(frozen=True, slots=True)
class PostCommitRecheck:
    now_us: int
    abs_deadline_us: int
    quote: Quote | None
    max_quote_age_ms: int
    current_session: SessionToken | None
    committed_conn_instance: str


def check_post_commit(chk: PostCommitRecheck) -> str | None:
    """Zero-await post-commit re-check right before BrokerPort.place (doc/03 §3.2)."""
    if chk.now_us >= chk.abs_deadline_us:
        return "ttl_expired_after_commit"
    if chk.quote is None or chk.quote.stale or chk.now_us - chk.quote.recv_us > chk.max_quote_age_ms * 1000:
        return "quote_stale_after_commit"
    if (
        chk.current_session is None
        or chk.current_session.authenticated_only
        or chk.current_session.conn_instance != chk.committed_conn_instance
    ):
        return "session_changed_after_commit"
    return None
