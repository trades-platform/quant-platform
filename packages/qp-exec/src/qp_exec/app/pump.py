"""AccountActor mailbox host, periodic pump and REFERENCE quote relay (doc/03 §3, §7).

Each `AccountActor` is single-writer: every app-originated call (target batch, quote, timer, cancel pump,
two-phase PREPARED dispatch) goes through one `asyncio.Lock` per account. Broker facts reach the actor directly
through `BrokerEventSink.on_fact` (the broker adapter already serialises them per session).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TypeVar

from qp_contracts.enums import Readiness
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
from qp_contracts.model.order import CancelRequest, NotSent
from qp_contracts.ports.broker import BrokerPort
from qp_contracts.ports.data_source import MarketDataSource, Subscription
from qp_exec.actor import AccountActor, AccountTargetBatch, DispatchResult
from qp_exec.app.config import AccountSpec
from qp_exec.journal import Journal, orders
from qp_exec.journal.rows import as_int, as_opt_str, as_str, fetch_all
from qp_exec.ledger import CancelFenceContext, CancelPriority, CancelTask, check_cancel_fence
from qp_exec.reserve import AccountCashSnapshot

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class HostOptions:
    """`cleanup_retry_ms`: minimum gap before an unresolved C1 cleanup cancel is re-enqueued (same cancel_key)."""

    cleanup_retry_ms: int = 2_000
    cancels_per_min: int = 60


class ActorHost:
    def __init__(
        self,
        spec: AccountSpec,
        actor: AccountActor,
        journal: Journal,
        *,
        clock: Callable[[], int],
        options: HostOptions | None = None,
    ) -> None:
        opts = options or HostOptions()
        self.spec = spec
        self.actor = actor
        self._journal = journal
        self._clock = clock
        self._lock = asyncio.Lock()
        self._inflight = 0
        self._retry_us = opts.cleanup_retry_ms * 1000
        self._per_cancel_us = 60_000_000 * 100 // (85 * max(1, opts.cancels_per_min))
        self._cleanup_enqueued: dict[int, int] = {}
        self.last_progress_us: int = clock()
        self.pump_errors = 0
        self.frozen_reason: str | None = None

    @property
    def account_id(self) -> str:
        return self.spec.account_id

    @property
    def mailbox_depth(self) -> int:
        """Calls waiting for the mailbox *plus* the one currently running (including its awaited broker RPC)."""
        return self._inflight

    @property
    def frozen(self) -> bool:
        return self.frozen_reason is not None

    @property
    def gate_open(self) -> bool:
        return not self.frozen and self.actor.state == "READY"

    def freeze(self, reason: str) -> None:
        """Fail-closed in-memory freeze (e.g. journal write fault): no new slices, no algo/P3 activity."""
        if self.frozen_reason is None:
            self.frozen_reason = reason
        self.actor.set_gateway_paused(True)

    async def call(self, fn: Callable[[AccountActor], Awaitable[T]]) -> T:
        self._inflight += 1
        try:
            async with self._lock:
                result = await fn(self.actor)
                self.last_progress_us = self._clock()
                return result
        finally:
            self._inflight -= 1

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

    async def pump_once(self, broker: BrokerPort, *, max_cancels: int = 8, max_prepared: int = 8) -> int:
        """One mailbox turn: algo timers, up to N cancels from the P0-P3 scheduler, then PREPARED dispatches.

        While frozen only C1 (P0/P1) and C2-P2 cancels run: no algo timers, no P3, no PREPARED dispatch.
        """

        async def turn(actor: AccountActor) -> int:
            if self.frozen:
                return await self._frozen_cancels(actor, broker, max_cancels)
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

    async def _frozen_cancels(self, actor: AccountActor, broker: BrokerPort, limit: int) -> int:
        sched = actor.cancel_scheduler
        work = 0
        for _ in range(limit):
            now = self._clock()
            task = sched.pop_next(now_us=now, allow_p2=actor.readiness is Readiness.READY, allow_p3=False)
            if task is None:
                break
            work += 1
            row = orders.get_outbound(self._journal.conn, task.local_order_id)
            sess = broker.current_session(require_live=task.priority in (2, 3))
            fence = check_cancel_fence(
                task.priority,
                CancelFenceContext(
                    session=sess,
                    readiness=actor.readiness,
                    gate_open=False,
                    is_closed=row is None or row.is_closed == 1,
                    state_source=None if row is None else row.gateway_state_source,
                ),
            )
            if fence is not None or sess is None:
                continue
            req = CancelRequest(
                cancel_key=task.cancel_key,
                account_id=task.account_id,
                cid=task.cid,
                gateway_order_uid=task.gateway_order_uid,
            )
            try:
                outcome = await broker.cancel(req, session=sess)
            except Exception:
                self.pump_errors += 1
                continue
            if isinstance(outcome, NotSent) and outcome.code == "E_RISK_CANCEL_RATE":
                sched.requeue_rate_limited(task, retry_after_us=now + self._retry_us)
        return work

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

    def book_busy(self, strategy_id: str, book_id: str) -> bool:
        """The book has a superseded target awaiting re-planning, an open order or an unsettled fill."""
        return self.actor.book_busy(strategy_id, book_id)

    def enqueue_cleanup(self, priority: CancelPriority, strategy_id: str | None, book_id: str | None = None) -> int:
        """Enqueue C1 (P0/P1) cancels for every known non-terminal order of the scope (never `cancel_all`).

        An order stays tracked until it is broker-terminal; if it is still open `retry` after its last enqueue
        (the actor drops C1 tasks on a missing session or a non-rate-limit `NotSent`) the same stable
        `cancel_key` is enqueued again. The retry gap grows with the scheduler backlog so a slow token bucket
        never accumulates duplicates.
        """
        now = self._clock()
        live_ids = {oid for oid, *_ in self.open_orders(None)}
        self._cleanup_enqueued = {oid: t for oid, t in self._cleanup_enqueued.items() if oid in live_ids}
        retry_us = self._retry_us + 2 * self.actor.cancel_scheduler.pending_count * self._per_cancel_us
        count = 0
        for oid, sid, bid, cid, gw_uid in self.open_orders(strategy_id, book_id):
            last = self._cleanup_enqueued.get(oid)
            if last is not None and now - last < retry_us:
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
            self._cleanup_enqueued[oid] = now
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
                    if not host.frozen:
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
