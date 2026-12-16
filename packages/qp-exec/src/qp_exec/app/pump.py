"""AccountActor mailbox host, periodic pump and REFERENCE quote relay (doc/03 §3, §7).

Each `AccountActor` is single-writer: every app-originated call (target batch, quote, timer, cancel pump,
two-phase PREPARED dispatch) goes through one `asyncio.Lock` per account. Broker facts reach the actor directly
through `BrokerEventSink.on_fact` (the broker adapter already serialises them per session).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import TypeVar

from qp_contracts.ids import Symbol, TradingDay, format_cancel_key, parse_client_key
from qp_contracts.model.caps import DataCaps
from qp_contracts.model.market import (
    BarBatch,
    DividendFactor,
    DownloadJob,
    DownloadRequest,
    HistoryRequest,
    InstrumentMeta,
    Quote,
    TickBatch,
    TradingCalendar,
)
from qp_contracts.ports.broker import BrokerPort
from qp_contracts.ports.data_source import MarketDataSource, Subscription
from qp_exec.actor import AccountActor, AccountTargetBatch, DispatchResult
from qp_exec.app.config import AccountSpec
from qp_exec.journal import Journal
from qp_exec.journal.rows import as_int, as_opt_str, as_str, fetch_all
from qp_exec.ledger import CancelPriority, CancelTask
from qp_exec.reserve import AccountCashSnapshot

T = TypeVar("T")


class ActorHost:
    def __init__(self, spec: AccountSpec, actor: AccountActor, journal: Journal, *, clock: Callable[[], int]) -> None:
        self.spec = spec
        self.actor = actor
        self._journal = journal
        self._clock = clock
        self._lock = asyncio.Lock()
        self._waiting = 0
        self._cleanup_enqueued: set[int] = set()
        self.last_progress_us: int = clock()
        self.pump_errors = 0

    @property
    def account_id(self) -> str:
        return self.spec.account_id

    @property
    def mailbox_depth(self) -> int:
        return self._waiting

    async def call(self, fn: Callable[[AccountActor], Awaitable[T]]) -> T:
        self._waiting += 1
        try:
            await self._lock.acquire()
        finally:
            self._waiting -= 1
        try:
            result = await fn(self.actor)
            self.last_progress_us = self._clock()
            return result
        finally:
            self._lock.release()

    async def submit(self, batch: AccountTargetBatch) -> DispatchResult:
        return await self.call(lambda a: a.submit_target_batch(batch))

    async def on_quote(self, quote: Quote) -> None:
        await self.call(lambda a: a.on_quote(quote))

    def _prepared_ids(self, limit: int) -> list[int]:
        rows = fetch_all(
            self._journal.conn,
            "SELECT local_order_id FROM outbound_orders WHERE account_id = ? AND dispatch_state = 'PREPARED'"
            " ORDER BY local_order_id LIMIT ?",
            (self.account_id, limit),
        )
        return [as_int(r[0]) for r in rows]

    async def refresh_cash(self, broker: BrokerPort, *, max_age_ms: int = 5_000) -> bool:
        """Feed the latest broker `AccountView` cash observation to the actor (None stays None, never 0)."""
        view = await broker.account_view(account_id=self.account_id, max_age_ms=max_age_ms)
        asset = view.asset.value
        if asset is None:
            return False
        snap = AccountCashSnapshot(
            account_type=asset.account_type,
            cash_e4=asset.cash_e4,
            frozen_cash_e4=asset.frozen_cash_e4,
            collateral_buy_available_e4=asset.collateral_buy_available_e4,
            obs_us=view.asset.obs_us,
            fetched_us=view.asset.fetched_us,
            freshness=view.asset.freshness,
            complete=view.asset.complete,
        )

        async def apply(actor: AccountActor) -> bool:
            actor.update_cash_snapshot(snap)
            return True

        return await self.call(apply)

    async def pump_once(self, *, max_cancels: int = 8, max_prepared: int = 8) -> int:
        """One mailbox turn: algo timers, up to N cancels from the P0-P3 scheduler, then PREPARED dispatches."""

        async def turn(actor: AccountActor) -> int:
            work = len(await actor.on_timer(self._clock()))
            for _ in range(max_cancels):
                if await actor.process_next_cancel() is None:
                    break
                work += 1
            for oid in self._prepared_ids(max_prepared):
                await actor.dispatch_prepared(oid)
                work += 1
            return work

        return await self.call(turn)

    def open_orders(
        self, strategy_id: str | None, book_id: str | None = None
    ) -> list[tuple[int, str, str, str, str | None]]:
        sql = (
            "SELECT local_order_id, strategy_id, book_id, cid, gateway_order_uid FROM outbound_orders"
            " WHERE account_id = ? AND is_closed = 0 AND dispatch_state != 'ABORTED_BEFORE_SEND'"
        )
        args: list[object] = [self.account_id]
        if strategy_id is not None:
            sql += " AND strategy_id = ?"
            args.append(strategy_id)
        if book_id is not None:
            sql += " AND book_id = ?"
            args.append(book_id)
        rows = fetch_all(self._journal.conn, sql + " ORDER BY local_order_id", tuple(args))
        return [(as_int(r[0]), as_str(r[1]), as_str(r[2]), as_str(r[3]), as_opt_str(r[4])) for r in rows]

    def enqueue_cleanup(self, priority: CancelPriority, strategy_id: str | None, book_id: str | None = None) -> int:
        """Enqueue C1 (P0/P1) cancels for every known non-terminal order of the scope (never `cancel_all`)."""
        live = self.open_orders(strategy_id, book_id)
        self._cleanup_enqueued &= {oid for oid, *_ in self.open_orders(None)}
        count = 0
        for oid, sid, bid, cid, gw_uid in live:
            if oid in self._cleanup_enqueued:
                continue
            _, day, actor_no, seq = parse_client_key(cid)
            self.actor.cancel_scheduler.enqueue(
                CancelTask(
                    local_order_id=oid,
                    account_id=self.account_id,
                    strategy_id=sid,
                    book_id=bid,
                    cid=cid,
                    cancel_key=format_cancel_key(day, actor_no, seq),
                    attempt_no=1,
                    priority=priority,
                    gateway_order_uid=gw_uid,
                )
            )
            self._cleanup_enqueued.add(oid)
            count += 1
        return count


class QuoteRelay:
    """Latest-per-symbol coalescing hand-off from the REFERENCE subscription to every account actor."""

    def __init__(self) -> None:
        self._pending: dict[str, Quote] = {}
        self._event = asyncio.Event()
        self.relayed = 0

    def offer(self, quote: Quote) -> None:
        if quote.stale:
            return
        self._pending[quote.symbol] = quote
        self._event.set()

    async def run(self, hosts: Sequence[ActorHost]) -> None:
        while True:
            await self._event.wait()
            self._event.clear()
            batch, self._pending = self._pending, {}
            for sym in sorted(batch):
                for host in hosts:
                    await host.on_quote(batch[sym])
                self.relayed += 1


class RelayingSource:
    """`MarketDataSource` decorator: RefCache ingests first, then non-stale quotes are relayed to the actors."""

    def __init__(self, inner: MarketDataSource, relay: QuoteRelay) -> None:
        self._inner = inner
        self._relay = relay

    def caps(self) -> DataCaps:
        return self._inner.caps()

    async def history(self, req: HistoryRequest) -> BarBatch | TickBatch:
        return await self._inner.history(req)

    async def subscribe_quotes(
        self, symbols: Sequence[Symbol], on_quote: Callable[[Quote], Awaitable[None]]
    ) -> Subscription:
        relay = self._relay

        async def both(q: Quote) -> None:
            await on_quote(q)
            relay.offer(q)

        return await self._inner.subscribe_quotes(symbols, both)

    async def dividend_factors(
        self, *, symbols: Sequence[Symbol], start_day: TradingDay, end_day: TradingDay
    ) -> tuple[DividendFactor, ...]:
        return await self._inner.dividend_factors(symbols=symbols, start_day=start_day, end_day=end_day)

    async def calendar(self, *, market: str) -> TradingCalendar:
        return await self._inner.calendar(market=market)

    async def instrument(self, *, symbol: Symbol) -> InstrumentMeta:
        return await self._inner.instrument(symbol=symbol)

    async def snapshot(self, *, symbols: Sequence[Symbol]) -> tuple[Quote, ...]:
        return await self._inner.snapshot(symbols=symbols)

    async def download_history(self, req: DownloadRequest) -> DownloadJob:
        return await self._inner.download_history(req)

    async def download_status(self, *, job_id: str) -> DownloadJob:
        return await self._inner.download_status(job_id=job_id)

    async def close(self) -> None:
        await self._inner.close()
