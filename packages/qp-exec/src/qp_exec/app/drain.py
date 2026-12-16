"""Quiet paginated broker double scan used by the shutdown drain and `shutdown_verify` (doc/04 §5.2, §6).

A scan reads every page of `scan_orders` + `scan_trades` for each account and trading day. It is *clean* when no
page is truncated, a live authenticated session exists, and every own (`owner == exec identity`) order is
broker-evidenced terminal. Two consecutive clean scans must produce the same signature (nothing moved in the
quiet window) before STOPPING / `verify_audit_id` may be committed.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import TypeVar

from qp_contracts.enums import OrderState, StateSource
from qp_contracts.model.account import OrderPage, PageReq, TradePage
from qp_contracts.ports.broker import BrokerPort

TERMINAL = frozenset({OrderState.FILLED, OrderState.CANCELLED, OrderState.REJECTED, OrderState.EXPIRED})
MAX_PAGES = 1000
P = TypeVar("P", OrderPage, TradePage)


@dataclass(frozen=True, slots=True)
class ScanResult:
    clean: bool
    signature: tuple[object, ...] = ()
    session: tuple[str, str] | None = None
    blockers: tuple[str, ...] = field(default_factory=tuple)


async def _pages(fetch: Callable[[int], Awaitable[P]], label: str) -> tuple[list[P], list[str]]:
    """Follow `next_offset` to the final page. `truncated` with a continuation is normal paging; it is a blocker
    only when no `next_offset` is offered, or when the offsets stop advancing / exceed `MAX_PAGES`."""
    pages: list[P] = []
    offset: int | None = 0
    seen: set[int] = set()
    while offset is not None:
        if len(pages) >= MAX_PAGES:
            return pages, [f"{label} scan exceeded {MAX_PAGES} pages"]
        seen.add(offset)
        page = await fetch(offset)
        pages.append(page)
        nxt = page.next_offset
        if nxt is None:
            return pages, [f"{label} scan truncated without continuation"] if page.truncated else []
        if nxt <= offset or nxt in seen:
            return pages, [f"{label} scan offset did not advance ({offset} -> {nxt})"]
        offset = nxt
    return pages, []


async def _scan_orders(
    broker: BrokerPort, acct: str, day: str, owner: str, page_limit: int
) -> tuple[list[object], list[str]]:
    async def fetch(offset: int) -> OrderPage:
        return await broker.scan_orders(account_id=acct, trading_day=day, page=PageReq(offset=offset, limit=page_limit))

    pages, blockers = await _pages(fetch, f"{acct}/{day}: order")
    sig: list[object] = []
    for page in pages:
        for o in page.items:
            sig.append(("o", acct, o.order_key, o.version, o.state.value, o.filled_qty))
            if o.owner == owner and (o.state not in TERMINAL or o.state_source is not StateSource.BROKER):
                blockers.append(f"{acct}/{day}: own order not broker-terminal ({o.state.value})")
    return sig, blockers


async def _scan_trades(broker: BrokerPort, acct: str, day: str, page_limit: int) -> tuple[list[object], list[str]]:
    async def fetch(offset: int) -> TradePage:
        return await broker.scan_trades(account_id=acct, trading_day=day, page=PageReq(offset=offset, limit=page_limit))

    pages, blockers = await _pages(fetch, f"{acct}/{day}: trade")
    sig: list[object] = [("t", acct, t.trade_key, t.qty, t.amount_e4) for page in pages for t in page.items]
    return sig, blockers


async def broker_scan(
    broker: BrokerPort, accounts: Sequence[str], days: Sequence[str], *, page_limit: int = 500
) -> ScanResult:
    sess = broker.current_session(require_live=True)
    if sess is None:
        return ScanResult(False, blockers=("broker session not LIVE",))
    owner = broker.domain.identity
    blockers: list[str] = []
    sig: list[object] = []
    for acct in sorted(accounts):
        for day in sorted(set(days)):
            for part in (
                await _scan_orders(broker, acct, day, owner, page_limit),
                await _scan_trades(broker, acct, day, page_limit),
            ):
                sig.extend(part[0])
                blockers.extend(part[1])
    after = broker.current_session(require_live=True)
    if after is None or (after.session_gen, after.conn_instance) != (sess.session_gen, sess.conn_instance):
        blockers.append("broker session changed during scan")
    return ScanResult(not blockers, tuple(sig), (sess.session_gen, sess.conn_instance), tuple(blockers))


def stable(first: ScanResult | None, second: ScanResult) -> bool:
    """Second consecutive clean scan with identical signature on the same session."""
    return (
        first is not None
        and first.clean
        and second.clean
        and first.signature == second.signature
        and first.session == second.session
    )
