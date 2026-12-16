"""End-to-end AccountActor unit tests with real SQLite Journal and stub BrokerPort (doc/03 §3-§4)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Literal

from qp_contracts.enums import (
    AccountType,
    CancelState,
    InstrumentClass,
    OrderBiz,
    OrderState,
    PriceType,
    Readiness,
    StateSource,
)
from qp_contracts.ids import AccountId, ClientKey, Symbol, TradingDay
from qp_contracts.model.account import AccountView, OrderLookup, OrderPage, PageReq, StreamPage, TradePage
from qp_contracts.model.caps import BrokerCaps, DataCaps
from qp_contracts.model.common import ExecDomain as ContractDomain
from qp_contracts.model.common import SessionToken, StreamCoord
from qp_contracts.model.facts import (
    CancelResultFact,
    OrderFact,
    OwnOrderKey,
    ReadinessFact,
    ReplayDoneFact,
    ResyncFact,
    SessionFact,
    TradeFact,
    TradeKey,
)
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
from qp_contracts.model.order import (
    CancelAck,
    CancelOutcome,
    CancelRequest,
    NotSent,
    OrderRequest,
    Placed,
    PlaceOutcome,
    Unknown,
)
from qp_contracts.model.target import DirectLimitParams, ExecProfile, LimitWithChaseParams, TwapFixedParams
from qp_contracts.money import E4
from qp_contracts.ports.broker import BrokerEventSink
from qp_contracts.rules import FeeComponent, FeeSchedule
from qp_exec.actor import AccountActor, AccountTargetBatch, AccountTargetLeg, ActorConfig, ActorDeps
from qp_exec.journal import (
    ExecDomain,
    Journal,
    JournalIdentity,
    barriers,
    initialize_database,
    orders,
    strategies,
    streams,
)
from qp_exec.ledger import get_book_position, init_book_cash
from qp_exec.ref import RefCache
from qp_exec.reserve import AccountCashSnapshot

_FEE = FeeSchedule(
    schedule_id="std",
    components=(FeeComponent(name="COMMISSION", side="BOTH", rate_e8=25_000, min_e4=5 * E4),),
)


class _StubRefSource:
    def caps(self) -> DataCaps:
        return DataCaps(source_id="qmt", roles=frozenset({"REFERENCE"}), heavy_gate=False, max_symbols_per_call=100)

    async def history(self, req: HistoryRequest) -> BarBatch | TickBatch:
        raise NotImplementedError

    async def subscribe_quotes(self, symbols: Sequence[Symbol], on_quote: Callable[[Quote], Awaitable[None]]) -> object:
        _ = (symbols, on_quote)

        class _S:
            def close(self) -> None:
                return None

        return _S()

    async def dividend_factors(
        self, *, symbols: Sequence[Symbol], start_day: TradingDay, end_day: TradingDay
    ) -> tuple[DividendFactor, ...]:
        return ()

    async def calendar(self, *, market: str) -> TradingCalendar:
        return TradingCalendar(market="CN_A", days=("20260401",))

    async def instrument(self, *, symbol: Symbol) -> InstrumentMeta:
        return InstrumentMeta(
            symbol=symbol,
            exchange="SH" if symbol.endswith(".SH") else "SZ",
            inst_class=InstrumentClass.MAIN,
            tick_e4=100,
            up_limit_e4=110_000,
            down_limit_e4=90_000,
            suspended=False,
            lot=100,
            t0=False,
            source="qmt",
        )

    async def snapshot(self, *, symbols: Sequence[Symbol]) -> tuple[Quote, ...]:
        return ()

    async def download_history(self, req: DownloadRequest) -> DownloadJob:
        raise NotImplementedError

    async def download_status(self, *, job_id: str) -> DownloadJob:
        raise NotImplementedError

    async def close(self) -> None:
        return None


class _StubBroker:
    def __init__(self, domain: ContractDomain) -> None:
        self.domain = domain
        self.session: SessionToken | None = SessionToken(domain=domain, session_gen="1:s1", conn_instance="ci-1")
        self.placed: list[OrderRequest] = []
        self.cancelled: list[CancelRequest] = []
        self.next_place_mode: Literal["PLACED", "NOT_SENT", "UNKNOWN", "RAISE"] = "PLACED"
        self.next_cancel_mode: Literal["ACK", "RATE_LIMIT", "UNKNOWN", "RAISE"] = "ACK"

    def caps(self, account_id: AccountId) -> BrokerCaps:
        _ = account_id
        return BrokerCaps(
            biz=frozenset({OrderBiz.BUY, OrderBiz.SELL}),
            price_types=frozenset({PriceType.LIMIT}),
            markets=frozenset({"SH", "SZ"}),
            instrument_classes=frozenset({InstrumentClass.MAIN}),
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

    async def open(
        self, sink: BrokerEventSink, accounts: Sequence[AccountId], start: Literal["STORED", "EARLIEST"]
    ) -> None:
        _ = (sink, accounts, start)

    def current_session(self, *, require_live: bool = True) -> SessionToken | None:
        if self.session is None:
            return None
        if require_live and self.session.authenticated_only:
            return None
        return self.session

    async def place(self, req: OrderRequest, *, session: SessionToken) -> PlaceOutcome:
        _ = session
        self.placed.append(req)
        if self.next_place_mode == "RAISE":
            raise ConnectionResetError("socket dropped mid-place")
        if self.next_place_mode == "NOT_SENT":
            return NotSent(source="gateway", phase="pre", code="E_REJECT", retryable=False)
        if self.next_place_mode == "UNKNOWN":
            return Unknown(source="gateway", phase="send", code="E_TIMEOUT")
        coord = StreamCoord(
            domain=self.domain, session_gen="1:s1", account_id=req.account_id, epoch="ep1", segment=0, seq=1
        )
        return Placed(
            order=OrderFact(
                coord=coord,
                order_key=OwnOrderKey(domain=self.domain, account_id=req.account_id, cid=req.cid),
                cid=req.cid,
                owner=self.domain.identity,
                version=1,
                state=OrderState.ACCEPTED,
                state_source=StateSource.GATEWAY,
                filled_qty=0,
                filled_amount_e4=0,
                cancel_state=CancelState.NONE,
                broker_order_id=f"BO-{req.cid}",
            )
        )

    async def cancel(self, req: CancelRequest, *, session: SessionToken) -> CancelOutcome:
        _ = session
        self.cancelled.append(req)
        if self.next_cancel_mode == "RAISE":
            raise ConnectionResetError("socket dropped mid-cancel")
        if self.next_cancel_mode == "RATE_LIMIT":
            return NotSent(source="gateway", phase="rate", code="E_RISK_CANCEL_RATE", retryable=True)
        if self.next_cancel_mode == "UNKNOWN":
            return Unknown(source="gateway", phase="send", code="E_TIMEOUT")
        coord = StreamCoord(
            domain=self.domain, session_gen="1:s1", account_id=req.account_id, epoch="ep1", segment=0, seq=2
        )
        return CancelAck(
            cancel_key=req.cancel_key,
            cancel_uid=1,
            cancel_state=CancelState.SENT,
            order=OrderFact(
                coord=coord,
                order_key=OwnOrderKey(domain=self.domain, account_id=req.account_id, cid=req.cid),
                cid=req.cid,
                owner=self.domain.identity,
                version=2,
                state=OrderState.CANCEL_PENDING,
                state_source=StateSource.GATEWAY,
                filled_qty=0,
                filled_amount_e4=0,
                cancel_state=CancelState.SENT,
            ),
        )

    async def lookup_order(
        self, *, account_id: AccountId, cid: ClientKey, trading_days: Sequence[TradingDay]
    ) -> OrderLookup:
        raise NotImplementedError

    async def scan_orders(self, *, account_id: AccountId, trading_day: TradingDay, page: PageReq) -> OrderPage:
        raise NotImplementedError

    async def scan_trades(self, *, account_id: AccountId, trading_day: TradingDay, page: PageReq) -> TradePage:
        raise NotImplementedError

    async def read_stream(self, *, account_id: AccountId, after_seq: int, limit: int) -> StreamPage:
        raise NotImplementedError

    async def account_view(self, *, account_id: AccountId, max_age_ms: int) -> AccountView:
        raise NotImplementedError

    async def close(self) -> None:
        return None


def _build_env(tmp_path: Path) -> tuple[Journal, _StubBroker, RefCache, AccountActor, list[int]]:
    now = [10_000_000]
    db = tmp_path / "exec.db"
    j_dom = ExecDomain("qmt", "gw1", "qpx-g1")
    c_dom = ContractDomain(broker_id="qmt", gateway_id="gw1", identity="qpx-g1")
    ident = JournalIdentity(j_dom)
    initialize_database(db, ident, "20260401")
    j = Journal.open(db, ident, clock=lambda: now[0])
    with j.transaction() as uow:
        orders.register_actor(uow, "a1")
        streams.init_domain(uow, "a1", observe_all=False, epoch="ep1")
        for sid in ("s1", "s2"):
            strategies.ensure_strategy(uow, sid)
            ph = strategies.put_blob(uow, "PARAMS", "{}")
            bh = strategies.put_blob(
                uow, "BOOK_CONFIG", '{"book":"main","routes":[{"account_id":"a1","allocation_e4":500000000}]}'
            )
            strategies.register_generation(uow, sid, strategies.GenerationSpec("ep", "a" * 64, "e" * 64, ph, bh), None)
            strategies.activate_generation(uow, strategies.ActivationRequest(sid, 1, None, None, {"a1": 2_000_000_000}))
            init_book_cash(uow, "a1", sid, "main", 500_000 * E4)

    broker = _StubBroker(c_dom)
    ref = RefCache(_StubRefSource())
    leases = {"s1": "cg:s1", "s2": "cg:s2"}
    actor = AccountActor(
        ActorConfig("a1", AccountType.STOCK, "E1", "20260401", _FEE),
        ActorDeps(j, broker, ref, lambda: now[0], lambda sid: leases.get(sid)),
    )
    actor.update_cash_snapshot(
        AccountCashSnapshot(AccountType.STOCK, cash_e4=1_000_000 * E4, obs_us=now[0], freshness="FRESH", complete=True)
    )
    return j, broker, ref, actor, now


def test_actor_fast_path_superseded_isolation_facts_and_cancel_retry(tmp_path: Path) -> None:
    async def _run() -> None:
        j, broker, ref, actor, now = _build_env(tmp_path)
        try:
            await ref.ensure_instruments(["600519.SH", "000001.SZ"])
            await ref.subscribe(["600519.SH", "000001.SZ"])
            for sym in ("600519.SH", "000001.SZ"):
                await ref.on_quote(
                    Quote(
                        symbol=sym,
                        exch_ts_ms=now[0] // 1000,
                        recv_us=now[0],
                        last_e4=100_000,
                        bid_px_e4=(100_000,),
                        ask_px_e4=(100_100,),
                        source="qmt",
                        src_gen=1,
                    )
                )

            # Bring actor READY via SessionFact + ReadinessFact + ReplayDoneFact
            c_dom = broker.domain
            await actor.on_fact(SessionFact(domain=c_dom, session_gen="1:s1", state="LIVE"))
            await actor.on_fact(ReadinessFact(domain=c_dom, account_id="a1", readiness=Readiness.READY, state_ver=1))
            await actor.on_fact(
                ReplayDoneFact(
                    coord=StreamCoord(domain=c_dom, session_gen="1:s1", account_id="a1", epoch="ep1", segment=0, seq=0),
                    account_id="a1",
                    start_cursor_seq=0,
                    cursor_seq=0,
                )
            )
            assert actor.state == "READY"

            # 1) Single-commit fast path for s1 (target 1) -> 1 commit before place + 1 on Placed!
            prof = ExecProfile(name="def", params=DirectLimitParams(price_anchor="LIMIT"))
            res1 = await actor.submit_target_batch(
                AccountTargetBatch(
                    "s1",
                    "main",
                    1,
                    1,
                    "cg:s1",
                    now[0],
                    30_000,
                    now[0] + 30_000_000,
                    500_000 * E4,
                    prof,
                    (AccountTargetLeg("600519.SH", 100, limit_px_e4=100_000),),
                )
            )
            assert res1.status == "FAST_PATH_SENT" and len(broker.placed) == 1
            oid_s1 = res1.local_order_ids[0]
            cid_s1 = res1.cids[0]

            # Also place an order for s2 on another symbol
            res_s2 = await actor.submit_target_batch(
                AccountTargetBatch(
                    "s2",
                    "main",
                    1,
                    1,
                    "cg:s2",
                    now[0],
                    30_000,
                    now[0] + 30_000_000,
                    500_000 * E4,
                    prof,
                    (AccountTargetLeg("000001.SZ", 100, limit_px_e4=100_000),),
                )
            )
            assert res_s2.status == "FAST_PATH_SENT"

            # 2) SUPERSEDED on s1 (target 2): enqueues P1 cancel ONLY for s1 (never touches s2!)
            res_sup = await actor.submit_target_batch(
                AccountTargetBatch(
                    "s1",
                    "main",
                    1,
                    2,
                    "cg:s1",
                    now[0],
                    30_000,
                    now[0] + 30_000_000,
                    500_000 * E4,
                    prof,
                    (AccountTargetLeg("600519.SH", 0),),
                )
            )
            assert res_sup.status == "SUPERSEDING" and actor.cancel_scheduler.pending_count == 1

            # 3) Cancel encounters E_RISK_CANCEL_RATE -> retries with EXACT SAME cancel_key!
            broker.next_cancel_mode = "RATE_LIMIT"
            assert await actor.process_next_cancel() == "RETRY_RATE_LIMITED"
            first_ckey = broker.cancelled[-1].cancel_key
            now[0] += 1_000_000
            broker.next_cancel_mode = "ACK"
            assert (await actor.process_next_cancel()) == "ACK:SENT"
            assert broker.cancelled[-1].cancel_key == first_ckey and broker.cancelled[-1].cid == cid_s1

            # 4) CancelResultFact(FAILED) allocates a fresh cancel_key (attempt 2)
            await actor.on_fact(
                CancelResultFact(
                    coord=StreamCoord(domain=c_dom, session_gen="1:s1", account_id="a1", epoch="ep1", segment=0, seq=1),
                    cancel_uid=99,
                    cancel_key=first_ckey,
                    cid=cid_s1,
                    owner=c_dom.identity,
                    accepted=False,
                    cancel_state=CancelState.FAILED,
                )
            )
            assert actor.cancel_scheduler.pending_count == 1

            # 5) BROKER terminal OrderFact + TradeFact (and B4 duplicate dedupe)
            await actor.on_fact(
                OrderFact(
                    coord=StreamCoord(domain=c_dom, session_gen="1:s1", account_id="a1", epoch="ep1", segment=0, seq=2),
                    order_key=OwnOrderKey(domain=c_dom, account_id="a1", cid=cid_s1),
                    cid=cid_s1,
                    owner=c_dom.identity,
                    version=5,
                    state=OrderState.FILLED,
                    state_source=StateSource.BROKER,
                    filled_qty=100,
                    filled_amount_e4=100 * 100_000,
                    cancel_state=CancelState.NONE,
                )
            )
            tf = TradeFact(
                coord=StreamCoord(domain=c_dom, session_gen="1:s1", account_id="a1", epoch="ep1", segment=0, seq=3),
                trade_key=TradeKey(
                    domain=c_dom,
                    account_id="a1",
                    trading_day="20260401",
                    exchange="SH",
                    broker_trade_id="BT1",
                    broker_order_id="BO1",
                ),
                order_key=OwnOrderKey(domain=c_dom, account_id="a1", cid=cid_s1),
                cid=cid_s1,
                owner=c_dom.identity,
                symbol="600519.SH",
                price_e4=100_000,
                qty=100,
                amount_e4=100 * 100_000,
                commission_obs_e4=5 * E4,
                trade_us=now[0],
            )
            await actor.on_fact(tf)
            await actor.on_fact(tf)  # B4 inbox dedupe
            pos = get_book_position(j.conn, "a1", "s1", "main", "600519.SH")
            assert pos is not None and pos.total_qty == 100
            assert orders.get_outbound(j.conn, oid_s1).is_closed == 1  # type: ignore[union-attr]

            # 6) Queued PREPARED -> dispatch_prepared -> UNKNOWN freezes actor with MANUAL_HOLD barrier!
            res_q = await actor.submit_target_batch(
                AccountTargetBatch(
                    "s1",
                    "main",
                    1,
                    3,
                    "cg:s1",
                    now[0],
                    30_000,
                    now[0] + 30_000_000,
                    500_000 * E4,
                    prof,
                    (AccountTargetLeg("600519.SH", 200, limit_px_e4=100_000),),
                    prefer_fast_path=False,
                )
            )
            assert res_q.status == "QUEUED"
            oid_q = res_q.local_order_ids[0]
            assert orders.get_outbound(j.conn, oid_q).dispatch_state == "PREPARED"  # type: ignore[union-attr]

            broker.next_place_mode = "UNKNOWN"
            res_unk = await actor.dispatch_prepared(oid_q)
            assert res_unk.status == "UNKNOWN" and actor.state == "FROZEN"
            assert any(
                b.reason == "unknown_order" and b.state == "MANUAL_HOLD" for b in barriers.open_barriers(j.conn, "a1")
            )

            # 7) ResyncFact transitions actor to RECONCILING and opens barrier
            await actor.on_fact(
                ResyncFact(
                    coord=StreamCoord(domain=c_dom, session_gen="1:s1", account_id="a1", epoch="ep2", segment=0, seq=4),
                    next_seq=10,
                    reason="SERVER_RESYNC",
                )
            )
            assert actor.state in ("FROZEN", "RECONCILING")
            assert any(b.reason == "SERVER_RESYNC" for b in barriers.open_barriers(j.conn, "a1"))
        finally:
            j.close()

    asyncio.run(_run())


def test_actor_post_commit_recheck_aborts_before_send_without_calling_broker(tmp_path: Path) -> None:
    async def _run() -> None:
        j, broker, ref, actor, now = _build_env(tmp_path)
        try:
            await ref.ensure_instruments(["600519.SH"])
            await ref.subscribe(["600519.SH"])
            await ref.on_quote(
                Quote(
                    symbol="600519.SH",
                    exch_ts_ms=now[0] // 1000,
                    recv_us=now[0],
                    last_e4=100_000,
                    source="qmt",
                    src_gen=1,
                )
            )

            # Advance clock past abs_deadline_us right after commit via custom clock hook!
            calls = [0]
            base_t = now[0]

            def ticking_clock() -> int:
                calls[0] += 1
                # Call 1 (submit_target_batch entry) returns base_t; call 2 (post-commit recheck) is past deadline!
                return base_t + 60_000_000 if calls[0] >= 2 else base_t

            actor._clock = ticking_clock
            prof = ExecProfile(name="def", params=DirectLimitParams(price_anchor="LIMIT"))
            res = await actor.submit_target_batch(
                AccountTargetBatch(
                    "s1",
                    "main",
                    1,
                    1,
                    "cg:s1",
                    base_t,
                    5_000,
                    base_t + 5_000_000,
                    500_000 * E4,
                    prof,
                    (AccountTargetLeg("600519.SH", 100, limit_px_e4=100_000),),
                )
            )
            assert res.status == "ABORTED" and broker.placed == []
            row = orders.get_outbound(j.conn, res.local_order_ids[0])
            assert row is not None and row.dispatch_state == "ABORTED_BEFORE_SEND" and row.is_closed == 1
        finally:
            j.close()

    asyncio.run(_run())


def test_actor_b1_b2_restart_recovery_and_not_sent_release(tmp_path: Path) -> None:
    async def _run() -> None:
        j, broker, ref, actor, now = _build_env(tmp_path)
        db = tmp_path / "exec.db"
        ident = JournalIdentity(ExecDomain("qmt", "gw1", "qpx-g1"))
        await ref.ensure_instruments(["600519.SH", "000001.SZ"])
        await ref.subscribe(["600519.SH", "000001.SZ"])
        for sym in ("600519.SH", "000001.SZ"):
            await ref.on_quote(
                Quote(symbol=sym, exch_ts_ms=now[0] // 1000, recv_us=now[0], last_e4=100_000, source="qmt", src_gen=1)
            )

        prof = ExecProfile(name="def", params=DirectLimitParams(price_anchor="LIMIT"))
        # 1) NotSent on fast path -> ABORTED_BEFORE_SEND + reservation released + interlock removed
        broker.next_place_mode = "NOT_SENT"
        res_ns = await actor.submit_target_batch(
            AccountTargetBatch(
                "s1",
                "main",
                1,
                1,
                "cg:s1",
                now[0],
                30_000,
                now[0] + 30_000_000,
                500_000 * E4,
                prof,
                (AccountTargetLeg("600519.SH", 100, limit_px_e4=100_000),),
            )
        )
        assert res_ns.status == "ABORTED"
        assert j.conn.execute("SELECT COUNT(*) FROM symbol_direction_locks").fetchone() == (0,)

        # 2) Queue 2 PREPARED slices; mark one DISPATCHING (simulate crash before send = B2), leave one PREPARED (B1)
        res_q = await actor.submit_target_batch(
            AccountTargetBatch(
                "s1",
                "main",
                1,
                2,
                "cg:s1",
                now[0],
                30_000,
                now[0] + 30_000_000,
                500_000 * E4,
                prof,
                (
                    AccountTargetLeg("600519.SH", 100, limit_px_e4=100_000),
                    AccountTargetLeg("000001.SZ", 100, limit_px_e4=100_000),
                ),
                prefer_fast_path=False,
            )
        )
        assert res_q.status == "QUEUED" and len(res_q.local_order_ids) == 2
        oid_b1, oid_b2 = res_q.local_order_ids
        with j.transaction() as uow:
            orders.mark_dispatching(uow, oid_b2)
        j.close()

        # Reopen (crash restart): B1 PREPARED -> ABORTED_BEFORE_SEND, B2 DISPATCHING -> UNKNOWN + MANUAL_HOLD!
        j2 = Journal.open(db, ident, clock=lambda: now[0] + 1000)
        try:
            r1 = orders.get_outbound(j2.conn, oid_b1)
            r2 = orders.get_outbound(j2.conn, oid_b2)
            assert r1 is not None and r1.dispatch_state == "ABORTED_BEFORE_SEND" and r1.is_closed == 1
            assert r2 is not None and r2.dispatch_state == "UNKNOWN" and r2.is_closed == 0
            assert not orders.account_gate(j2.conn, "a1").open
            assert j2.conn.execute(
                "SELECT COUNT(*) FROM symbol_direction_locks WHERE local_order_id=?", (oid_b2,)
            ).fetchone() == (1,)
            assert j2.conn.execute(
                "SELECT COUNT(*) FROM symbol_direction_locks WHERE local_order_id=?", (oid_b1,)
            ).fetchone() == (0,)
        finally:
            j2.close()

    asyncio.run(_run())


def test_actor_broker_place_and_cancel_exceptions_fail_closed(tmp_path: Path) -> None:
    async def _run() -> None:
        j, broker, ref, actor, now = _build_env(tmp_path)
        try:
            await ref.ensure_instruments(["600519.SH", "000001.SZ"])
            await ref.subscribe(["600519.SH", "000001.SZ"])
            for sym in ("600519.SH", "000001.SZ"):
                await ref.on_quote(
                    Quote(
                        symbol=sym, exch_ts_ms=now[0] // 1000, recv_us=now[0], last_e4=100_000, source="qmt", src_gen=1
                    )
                )
            c_dom = broker.domain
            await actor.on_fact(SessionFact(domain=c_dom, session_gen="1:s1", state="LIVE"))
            await actor.on_fact(ReadinessFact(domain=c_dom, account_id="a1", readiness=Readiness.READY, state_ver=1))
            assert actor.state == "READY"

            # 1) place() raises ConnectionResetError -> UNKNOWN + MANUAL_HOLD + FROZEN + blocks s2!
            prof = ExecProfile(name="def", params=DirectLimitParams(price_anchor="LIMIT"))
            broker.next_place_mode = "RAISE"
            res_err = await actor.submit_target_batch(
                AccountTargetBatch(
                    "s1",
                    "main",
                    1,
                    1,
                    "cg:s1",
                    now[0],
                    30_000,
                    now[0] + 30_000_000,
                    500_000 * E4,
                    prof,
                    (AccountTargetLeg("600519.SH", 100, limit_px_e4=100_000),),
                )
            )
            assert res_err.status == "UNKNOWN" and actor.state == "FROZEN"
            assert not orders.account_gate(j.conn, "a1").open
            row = orders.get_outbound(j.conn, res_err.local_order_ids[0])
            assert row is not None and row.dispatch_state == "UNKNOWN"

            # Another strategy on the same account MUST be blocked by the closed gate!
            broker.next_place_mode = "PLACED"
            res_s2 = await actor.submit_target_batch(
                AccountTargetBatch(
                    "s2",
                    "main",
                    1,
                    1,
                    "cg:s2",
                    now[0],
                    30_000,
                    now[0] + 30_000_000,
                    500_000 * E4,
                    prof,
                    (AccountTargetLeg("000001.SZ", 100, limit_px_e4=100_000),),
                )
            )
            assert res_s2.status == "BLOCKED" and len(broker.placed) == 1
        finally:
            j.close()

        # 2) cancel() raising ConnectionResetError also fails closed (MANUAL_HOLD + FROZEN)
        j2, broker2, ref2, actor2, now2 = _build_env(tmp_path / "c2")
        try:
            await ref2.ensure_instruments(["600519.SH"])
            await ref2.subscribe(["600519.SH"])
            await ref2.on_quote(
                Quote(
                    symbol="600519.SH",
                    exch_ts_ms=now2[0] // 1000,
                    recv_us=now2[0],
                    last_e4=100_000,
                    source="qmt",
                    src_gen=1,
                )
            )
            c_dom2 = broker2.domain
            await actor2.on_fact(SessionFact(domain=c_dom2, session_gen="1:s1", state="LIVE"))
            await actor2.on_fact(ReadinessFact(domain=c_dom2, account_id="a1", readiness=Readiness.READY, state_ver=1))
            prof = ExecProfile(name="def", params=DirectLimitParams(price_anchor="LIMIT"))
            r1 = await actor2.submit_target_batch(
                AccountTargetBatch(
                    "s1",
                    "main",
                    1,
                    1,
                    "cg:s1",
                    now2[0],
                    30_000,
                    now2[0] + 30_000_000,
                    500_000 * E4,
                    prof,
                    (AccountTargetLeg("600519.SH", 100, limit_px_e4=100_000),),
                )
            )
            assert r1.status == "FAST_PATH_SENT"
            await actor2.submit_target_batch(
                AccountTargetBatch(
                    "s1",
                    "main",
                    1,
                    2,
                    "cg:s1",
                    now2[0],
                    30_000,
                    now2[0] + 30_000_000,
                    500_000 * E4,
                    prof,
                    (AccountTargetLeg("600519.SH", 0),),
                )
            )
            broker2.next_cancel_mode = "RAISE"
            c_res = await actor2.process_next_cancel()
            assert c_res == "CANCEL_UNKNOWN:ConnectionResetError"
            assert actor2.state == "FROZEN" and not orders.account_gate(j2.conn, "a1").open
        finally:
            j2.close()

    (tmp_path / "c2").mkdir()
    asyncio.run(_run())


def test_actor_drives_twap_fixed_four_slices_and_limit_with_chase_reprice(tmp_path: Path) -> None:
    async def _run() -> None:
        # --- Part A: TwapFixed(400, 4 slices over 40s) emits all 4x100 slices via on_timer ---
        j, broker, ref, actor, now = _build_env(tmp_path)
        try:
            await ref.ensure_instruments(["600519.SH"])
            await ref.subscribe(["600519.SH"])
            await ref.on_quote(
                Quote(
                    symbol="600519.SH",
                    exch_ts_ms=now[0] // 1000,
                    recv_us=now[0],
                    last_e4=100_000,
                    bid_px_e4=(100_000,),
                    ask_px_e4=(100_100,),
                    source="qmt",
                    src_gen=1,
                )
            )
            c_dom = broker.domain
            await actor.on_fact(SessionFact(domain=c_dom, session_gen="1:s1", state="LIVE"))
            await actor.on_fact(ReadinessFact(domain=c_dom, account_id="a1", readiness=Readiness.READY, state_ver=1))

            twap_prof = ExecProfile(
                name="twap",
                params=TwapFixedParams(duration_ms=40_000, num_slices=4, cancel_unfilled_prev=False),
            )
            res = await actor.submit_target_batch(
                AccountTargetBatch(
                    "s1",
                    "main",
                    1,
                    1,
                    "cg:s1",
                    now[0],
                    120_000,
                    now[0] + 120_000_000,
                    500_000 * E4,
                    twap_prof,
                    (AccountTargetLeg("600519.SH", 400, limit_px_e4=105_000),),
                )
            )
            assert res.status == "FAST_PATH_SENT" and [r.qty for r in broker.placed] == [100]
            assert len(actor.scheduled_wakeups) == 1

            for step in range(1, 4):
                now[0] += 10_000_000
                await actor.on_quote(
                    Quote(
                        symbol="600519.SH",
                        exch_ts_ms=now[0] // 1000,
                        recv_us=now[0],
                        last_e4=100_000,
                        bid_px_e4=(100_000,),
                        ask_px_e4=(100_100,),
                        source="qmt",
                        src_gen=1,
                    )
                )
                await actor.on_timer(now[0])
                assert len(broker.placed) == step + 1
            assert [r.qty for r in broker.placed] == [100, 100, 100, 100]
        finally:
            j.close()

        # --- Part B: LimitWithChase on_quote -> P3 cancel -> partial-fill terminal + TradeFact -> re-place ---
        (tmp_path / "chase").mkdir()
        j2, broker2, ref2, actor2, now2 = _build_env(tmp_path / "chase")
        try:
            await ref2.ensure_instruments(["600519.SH"])
            await ref2.subscribe(["600519.SH"])
            await ref2.on_quote(
                Quote(
                    symbol="600519.SH",
                    exch_ts_ms=now2[0] // 1000,
                    recv_us=now2[0],
                    last_e4=100_000,
                    bid_px_e4=(100_000,),
                    ask_px_e4=(100_100,),
                    source="qmt",
                    src_gen=1,
                )
            )
            c_dom2 = broker2.domain
            await actor2.on_fact(SessionFact(domain=c_dom2, session_gen="1:s1", state="LIVE"))
            await actor2.on_fact(ReadinessFact(domain=c_dom2, account_id="a1", readiness=Readiness.READY, state_ver=1))

            chase_prof = ExecProfile(
                name="chase",
                params=LimitWithChaseParams(
                    init_offset_ticks=0,
                    reprice_interval_ms=3000,
                    trigger_ticks=2,
                    chase_step_ticks=1,
                    max_chase_times=2,
                    max_slippage_bp=50,
                ),
            )
            r0 = await actor2.submit_target_batch(
                AccountTargetBatch(
                    "s1",
                    "main",
                    1,
                    1,
                    "cg:s1",
                    now2[0],
                    60_000,
                    now2[0] + 60_000_000,
                    500_000 * E4,
                    chase_prof,
                    (AccountTargetLeg("600519.SH", 500, limit_px_e4=105_000),),
                )
            )
            assert r0.status == "FAST_PATH_SENT" and len(broker2.placed) == 1
            cid1 = r0.cids[0]
            assert broker2.placed[0].price_e4 == 100_000 and broker2.placed[0].qty == 500

            # Advance +3.5s with market bid drifting +3 ticks -> triggers P3 CANCEL_SLICE
            now2[0] += 3_500_000
            await actor2.on_quote(
                Quote(
                    symbol="600519.SH",
                    exch_ts_ms=now2[0] // 1000,
                    recv_us=now2[0],
                    last_e4=100_300,
                    bid_px_e4=(100_300,),
                    ask_px_e4=(100_400,),
                    source="qmt",
                    src_gen=1,
                )
            )
            assert actor2.cancel_scheduler.pending_count == 1
            assert await actor2.process_next_cancel() == "ACK:SENT"

            # BROKER CANCELLED with filled=100 (unsettled) -> MUST NOT re-place yet!
            await actor2.on_fact(
                OrderFact(
                    coord=StreamCoord(
                        domain=c_dom2, session_gen="1:s1", account_id="a1", epoch="ep1", segment=0, seq=1
                    ),
                    order_key=OwnOrderKey(domain=c_dom2, account_id="a1", cid=cid1),
                    cid=cid1,
                    owner=c_dom2.identity,
                    version=5,
                    state=OrderState.CANCELLED,
                    state_source=StateSource.BROKER,
                    filled_qty=100,
                    filled_amount_e4=100 * 100_000,
                    cancel_state=CancelState.DONE,
                )
            )
            assert len(broker2.placed) == 1

            # TradeFact settles 100 -> reservation RELEASED -> LimitWithChase re-places 400 @ 100_100!
            await actor2.on_fact(
                TradeFact(
                    coord=StreamCoord(
                        domain=c_dom2, session_gen="1:s1", account_id="a1", epoch="ep1", segment=0, seq=2
                    ),
                    trade_key=TradeKey(
                        domain=c_dom2,
                        account_id="a1",
                        trading_day="20260401",
                        exchange="SH",
                        broker_trade_id="T1",
                        broker_order_id="B1",
                    ),
                    order_key=OwnOrderKey(domain=c_dom2, account_id="a1", cid=cid1),
                    cid=cid1,
                    owner=c_dom2.identity,
                    symbol="600519.SH",
                    price_e4=100_000,
                    qty=100,
                    amount_e4=100 * 100_000,
                    commission_obs_e4=5 * E4,
                    trade_us=now2[0],
                )
            )
            assert len(broker2.placed) == 2
            assert broker2.placed[1].qty == 400 and broker2.placed[1].price_e4 == 100_100
        finally:
            j2.close()

    asyncio.run(_run())
