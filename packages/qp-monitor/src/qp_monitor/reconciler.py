"""Read-only out-of-band reconciler: independent qpm session, unauthorized owner capture, and dual-source checks.

Honors R1 (imports only qp_contracts + stdlib), consumes only MonitorEventPort, LedgerReadPort,
and ExecControlPort (freeze-only), and isolates all exceptions from writer/Actor tasks (doc/05 §3.1).
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

from qp_contracts.canonical import full_canonical_json, sha256_hex
from qp_contracts.enums import DispatchState, FreezeReason, Side
from qp_contracts.ids import AccountId, Symbol, TradingDay
from qp_contracts.model.account import AccountView, DebtView, PageReq
from qp_contracts.model.ctl_views import (
    Evidence,
    FreezeAck,
    FreezeScope,
    ObsStatus,
    RuntimeReconView,
    UnallocatedView,
)
from qp_contracts.model.facts import (
    BrokerFact,
    CancelResultFact,
    ExtOrderKey,
    OrderFact,
    OwnOrderKey,
    ReadinessFact,
    ReplayDoneFact,
    ResyncFact,
    SessionFact,
    TradeFact,
)
from qp_contracts.ports.control import ExecControlPort
from qp_contracts.ports.datafeed import Clock
from qp_contracts.ports.ledger import LedgerReadPort
from qp_contracts.ports.monitor import MonitorEventPort
from qp_monitor.alert import AlertEvent, AlertSeverity, BoundedAlertWorker
from qp_monitor.seq_store import MonitorSeqStore

_LOGGER = logging.getLogger(__name__)


class MonitorConfigError(ValueError):
    """Raised when MonitorReconciler is wired with an invalid or non-independent qpm session."""


@dataclass(frozen=True, slots=True)
class ReservationSnapshot:
    """Read-only view of an active qp-exec reservation carrying covered_by_broker_obs (doc/05 §3.1)."""

    account_id: AccountId
    symbol: Symbol
    side: Side
    reserved_sell_qty: int = 0
    reserved_cash_e4: int = 0
    covered_by_broker_obs: bool = False
    created_us: int = 0
    obs_us: int | None = None


class ReservationReadPort(Protocol):
    """Optional read-only port exposing active reservations with covered_by_broker_obs flags."""

    async def active_reservations(self, *, account_id: AccountId) -> tuple[ReservationSnapshot, ...]: ...


class UnallocatedReadPort(Protocol):
    """Optional read-only port exposing unallocated account positions/cash."""

    async def unallocated(self, *, account_id: AccountId) -> UnallocatedView: ...


class KnownDebtReadPort(Protocol):
    """Optional read-only port exposing expected/known credit debts for an account."""

    async def known_debts(self, *, account_id: AccountId) -> tuple[DebtView, ...]: ...


@dataclass(frozen=True, slots=True)
class MonitorConfig:
    execution_group: str
    accounts: tuple[AccountId, ...]
    expected_exec_owner: str | None = None
    expected_monitor_identity: str | None = None
    max_events_per_tick: int = 64
    account_view_max_age_ms: int = 3000
    max_scan_pages: int = 20
    external_counter_owners: frozenset[str] = frozenset({"manual", "external", "broker"})
    freeze_on_external_order: bool = False
    trading_day: TradingDay | None = None

    @property
    def exec_owner(self) -> str:
        return self.expected_exec_owner or f"qpx-{self.execution_group}"

    @property
    def monitor_identity(self) -> str:
        return self.expected_monitor_identity or f"qpm-{self.execution_group}"

    def __post_init__(self) -> None:
        if not self.execution_group:
            raise MonitorConfigError("execution_group must be non-empty")
        if self.max_events_per_tick < 1:
            raise MonitorConfigError("max_events_per_tick must be >= 1")
        if self.account_view_max_age_ms < 1:
            raise MonitorConfigError("account_view_max_age_ms must be >= 1")
        if self.max_scan_pages < 1:
            raise MonitorConfigError("max_scan_pages must be >= 1")


@dataclass(frozen=True, slots=True)
class AnomalyFinding:
    account_id: AccountId
    symbol: Symbol | None
    reason: FreezeReason
    evidence: Evidence
    ack: FreezeAck | None = None


@dataclass(frozen=True, slots=True)
class ReconcileResult:
    account_id: AccountId
    status: Literal["OK", "ANOMALY", "SKIPPED_STALE", "SKIPPED_INCOMPLETE", "ERROR"]
    verified_us: int | None
    findings: tuple[AnomalyFinding, ...] = ()
    detail: str = ""


@dataclass(frozen=True, slots=True)
class ReconHealthSample:
    session_live: bool
    observe_all: bool
    last_verify_us: int | None
    open_anomalies: int
    last_error: str | None


def _short_summary(text: str) -> str:
    cleaned = "".join(ch if 0x20 <= ord(ch) <= 0x7E else " " for ch in text).strip()
    if not cleaned:
        return "anomaly"
    return cleaned[:64].strip() or "anomaly"


def _make_evidence(kind: str, detail: dict[str, object], summary: str) -> Evidence:
    digest = sha256_hex(full_canonical_json(detail))
    return Evidence(
        kind=_short_summary(kind),
        digest_sha256=digest,
        summary=_short_summary(summary),
    )


class MonitorReconciler:
    """In-process read-only reconciler bound to an independent qpm session and seq_store.

    Implements MonitorSink (`on_fact`) with bounded per-tick draining and full exception isolation.
    Calls ONLY `ExecControlPort.freeze` on anomaly detection — never unfreezes or mutates Actor state.
    """

    def __init__(
        self,
        *,
        config: MonitorConfig,
        monitor_port: MonitorEventPort,
        ledger: LedgerReadPort,
        control: ExecControlPort,
        clock: Clock,
        seq_store: MonitorSeqStore | None = None,
        reservations: ReservationReadPort | None = None,
        unallocated: UnallocatedReadPort | None = None,
        known_debts: KnownDebtReadPort | None = None,
        alert_worker: BoundedAlertWorker | None = None,
    ) -> None:
        vis = monitor_port.visibility()
        if not vis.observe_all:
            raise MonitorConfigError("MonitorEventPort must have visibility().observe_all == True")
        if monitor_port.domain.identity == config.exec_owner:
            raise MonitorConfigError(
                f"qpm session must be independent from exec owner {config.exec_owner!r}"
            )
        if monitor_port.domain.identity != config.monitor_identity:
            raise MonitorConfigError(
                f"unexpected monitor identity {monitor_port.domain.identity!r}, expected {config.monitor_identity!r}"
            )

        self._cfg = config
        self._port = monitor_port
        self._ledger = ledger
        self._control = control
        self._clock = clock
        self._seq_store = seq_store or MonitorSeqStore(":memory:")
        self._owns_seq_store = seq_store is None
        self._reservations = reservations
        self._unallocated = unallocated
        self._known_debts = known_debts
        self._alert = alert_worker

        self._inbox: deque[BrokerFact] = deque()
        self._session_state: Literal["CONNECTING", "AUTHENTICATED", "LIVE", "CLOSED"] = "CLOSED"
        self._last_verify_us: int | None = None
        self._findings: list[AnomalyFinding] = []
        self._seen_freeze_keys: set[tuple[str, str | None, str, str]] = set()
        self._external_orders: dict[AccountId, list[OrderFact]] = {}
        self._error_count: int = 0
        self._last_error: str | None = None
        self._subscribed: bool = False

    @property
    def seq_store(self) -> MonitorSeqStore:
        return self._seq_store

    @property
    def session_state(self) -> Literal["CONNECTING", "AUTHENTICATED", "LIVE", "CLOSED"]:
        return self._session_state

    @property
    def last_verify_us(self) -> int | None:
        return self._last_verify_us

    @property
    def findings(self) -> tuple[AnomalyFinding, ...]:
        return tuple(self._findings)

    @property
    def error_count(self) -> int:
        return self._error_count

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def external_orders(self, account_id: AccountId) -> tuple[OrderFact, ...]:
        return tuple(self._external_orders.get(account_id, ()))

    async def start(self, *, start: Literal["STORED", "EARLIEST"] = "STORED") -> None:
        """Open independent qpm observe_all subscription across configured accounts."""
        await self._port.subscribe(self, self._cfg.accounts, start)
        self._subscribed = True
        if self._session_state == "CLOSED":
            self._session_state = "LIVE"

    async def close(self) -> None:
        self._subscribed = False
        self._session_state = "CLOSED"
        await self._port.close()
        if self._owns_seq_store:
            self._seq_store.close()

    # ------------------------------------------------------------------ MonitorSink (bounded & isolated)

    async def on_fact(self, fact: BrokerFact) -> None:
        """Enqueue a qpm BrokerFact and drain up to max_events_per_tick before yielding."""
        self._inbox.append(fact)
        await self.drain_tick()

    def enqueue_fact(self, fact: BrokerFact) -> None:
        """Synchronous queue insertion for batch/tick-paced event processing tests."""
        self._inbox.append(fact)

    async def drain_tick(self) -> int:
        """Consume at most max_events_per_tick facts with full exception isolation, then yield."""
        processed = 0
        while self._inbox and processed < self._cfg.max_events_per_tick:
            fact = self._inbox.popleft()
            processed += 1
            try:
                await self._process_fact(fact)
            except Exception as exc:
                self._error_count += 1
                self._last_error = str(exc)[:64]
                _LOGGER.exception("qp_monitor isolated exception processing %s", type(fact).__name__)
        if processed > 0:
            await asyncio.sleep(0)
        return processed

    async def drain_all(self) -> int:
        total = 0
        while self._inbox:
            total += await self.drain_tick()
        return total

    async def _process_fact(self, fact: BrokerFact) -> None:
        now = self._clock.now_us()
        if isinstance(fact, SessionFact):
            self._session_state = fact.state
            return
        if isinstance(fact, ReadinessFact):
            return
        if isinstance(fact, ReplayDoneFact):
            self._seq_store.record_replay_done(fact, updated_us=now)
            return
        if isinstance(fact, ResyncFact):
            self._seq_store.record_resync(fact.coord, fact.next_seq, updated_us=now)
            self._emit_alert(
                AlertSeverity.P1,
                "QPM_RESYNC",
                f"qpm resync on {fact.coord.account_id}",
                f"reason={fact.reason} next_seq={fact.next_seq}",
                account_id=fact.coord.account_id,
                fields={"reason": fact.reason, "next_seq": fact.next_seq},
            )
            return

        # OrderFact / TradeFact / CancelResultFact carry StreamCoord -> record in independent seq_store
        if fact.coord.seq > 0:
            self._seq_store.record_coord(fact.coord, updated_us=now)

        if isinstance(fact, OrderFact):
            await self._inspect_order_fact(fact)
        elif isinstance(fact, TradeFact):
            await self._inspect_trade_fact(fact)
        elif isinstance(fact, CancelResultFact):
            await self._inspect_cancel_fact(fact)

    async def _inspect_order_fact(self, fact: OrderFact) -> None:
        acc = fact.coord.account_id
        if fact.owner == self._cfg.exec_owner:
            return
        if isinstance(fact.order_key, OwnOrderKey):
            await self._freeze_unauthorized_owner(
                account_id=acc,
                symbol=fact.symbol,
                owner=fact.owner,
                ref=fact.cid or "unknown_cid",
                fact_kind="order",
            )
            return
        if isinstance(fact.order_key, ExtOrderKey):
            if fact.order_key.scope == "forced" or fact.owner == "broker":
                ev = _make_evidence(
                    "FORCED_LIQUIDATION",
                    {
                        "account_id": acc,
                        "symbol": fact.symbol,
                        "order_uid": fact.order_key.order_uid,
                        "owner": fact.owner,
                        "qty": fact.qty,
                    },
                    f"forced liquidation order {fact.order_key.order_uid} {fact.symbol or ''}",
                )
                await self._trigger_freeze(
                    FreezeScope(account_id=acc, symbol=fact.symbol),
                    FreezeReason.FORCED_LIQUIDATION,
                    ev,
                )
                return
            if fact.owner not in self._cfg.external_counter_owners:
                await self._freeze_unauthorized_owner(
                    account_id=acc,
                    symbol=fact.symbol,
                    owner=fact.owner,
                    ref=fact.order_key.order_uid,
                    fact_kind="order",
                )
                return
            self._external_orders.setdefault(acc, []).append(fact)
            if self._cfg.freeze_on_external_order:
                ev = _make_evidence(
                    "EXTERNAL_ORDER",
                    {
                        "account_id": acc,
                        "symbol": fact.symbol,
                        "order_uid": fact.order_key.order_uid,
                        "owner": fact.owner,
                        "qty": fact.qty,
                    },
                    f"external manual order {fact.order_key.order_uid} owner={fact.owner}",
                )
                await self._trigger_freeze(
                    FreezeScope(account_id=acc, symbol=fact.symbol),
                    FreezeReason.EXTERNAL_DIFF,
                    ev,
                )

    async def _inspect_trade_fact(self, fact: TradeFact) -> None:
        acc = fact.coord.account_id
        if fact.owner == self._cfg.exec_owner:
            return
        if isinstance(fact.order_key, ExtOrderKey) and (
            fact.order_key.scope == "forced" or fact.owner == "broker"
        ):
            ev = _make_evidence(
                "FORCED_LIQUIDATION",
                {
                    "account_id": acc,
                    "symbol": fact.symbol,
                    "trade_id": fact.trade_key.broker_trade_id,
                    "owner": fact.owner,
                    "qty": fact.qty,
                },
                f"forced liquidation trade {fact.symbol} qty={fact.qty}",
            )
            await self._trigger_freeze(
                FreezeScope(account_id=acc, symbol=fact.symbol),
                FreezeReason.FORCED_LIQUIDATION,
                ev,
            )
            return
        await self._freeze_unauthorized_owner(
            account_id=acc,
            symbol=fact.symbol,
            owner=fact.owner,
            ref=fact.trade_key.broker_trade_id,
            fact_kind="trade",
        )

    async def _inspect_cancel_fact(self, fact: CancelResultFact) -> None:
        if fact.owner == self._cfg.exec_owner:
            return
        await self._freeze_unauthorized_owner(
            account_id=fact.coord.account_id,
            symbol=None,
            owner=fact.owner,
            ref=fact.cancel_key or str(fact.cancel_uid),
            fact_kind="cancel",
        )

    async def _freeze_unauthorized_owner(
        self,
        *,
        account_id: AccountId,
        symbol: Symbol | None,
        owner: str,
        ref: str,
        fact_kind: str,
    ) -> AnomalyFinding:
        ev = _make_evidence(
            "UNAUTHORIZED_OWNER",
            {
                "account_id": account_id,
                "expected_owner": self._cfg.exec_owner,
                "actual_owner": owner,
                "fact_kind": fact_kind,
                "ref": ref,
                "symbol": symbol,
            },
            f"P0 unauthorized owner={owner} expected={self._cfg.exec_owner}",
        )
        # Account-wide P0 freeze on unauthorized northbound identity
        return await self._trigger_freeze(
            FreezeScope(account_id=account_id, symbol=None),
            FreezeReason.EXTERNAL_DIFF,
            ev,
        )

    # ------------------------------------------------------------------ Layer 2: Dual-Source Reconciliation

    async def reconcile_all(self, *, trading_day: TradingDay | None = None) -> tuple[ReconcileResult, ...]:
        results: list[ReconcileResult] = []
        for account_id in self._cfg.accounts:
            results.append(await self.reconcile_account(account_id, trading_day=trading_day))
        return tuple(results)

    async def reconcile_account(
        self,
        account_id: AccountId,
        *,
        trading_day: TradingDay | None = None,
    ) -> ReconcileResult:
        """Compare broker AccountView/trades against qp-exec LedgerReadPort with covered_by_broker_obs dedup."""
        try:
            return await self._reconcile_account_inner(account_id, trading_day=trading_day)
        except Exception as exc:
            self._error_count += 1
            self._last_error = str(exc)[:64]
            _LOGGER.exception("qp_monitor isolated exception reconciling %s", account_id)
            return ReconcileResult(
                account_id=account_id,
                status="ERROR",
                verified_us=None,
                detail=str(exc),
            )

    async def _reconcile_account_inner(
        self,
        account_id: AccountId,
        *,
        trading_day: TradingDay | None = None,
    ) -> ReconcileResult:
        view = await self._port.account_view(
            account_id=account_id,
            max_age_ms=self._cfg.account_view_max_age_ms,
        )
        book_ledger = await self._ledger.book_ledger(account_id=account_id)
        open_intents = await self._ledger.open_intents(account_id=account_id)
        unalloc_pos = await self._load_unallocated_positions(account_id)

        # Freshness & completeness precondition (doc/05 §3.1: never compare stale/incomplete snapshots)
        pos_obs = view.positions
        if pos_obs.freshness != "FRESH":
            return ReconcileResult(
                account_id=account_id,
                status="SKIPPED_STALE",
                verified_us=None,
                detail=f"positions freshness={pos_obs.freshness}",
            )
        if not pos_obs.complete or pos_obs.value is None:
            return ReconcileResult(
                account_id=account_id,
                status="SKIPPED_INCOMPLETE",
                verified_us=None,
                detail="positions observation incomplete or None",
            )

        findings: list[AnomalyFinding] = []
        day = trading_day or self._cfg.trading_day

        # 1) Hidden unlinked fills scan (FORCED_LIQUIDATION & EXTERNAL_DIFF via scan_trades)
        forced_symbols: set[Symbol] = set()
        if day is not None:
            trade_findings, forced_symbols = await self._scan_external_trades(account_id, day)
            findings.extend(trade_findings)

        # 2) Compute uncovered sell reservations (covered_by_broker_obs == 0 ONLY!)
        uncovered_sell = await self._compute_uncovered_sell_qty(
            account_id=account_id,
            open_intents=open_intents,
            obs_us=pos_obs.obs_us,
        )

        # 3) Aggregate expected book totals, unsettled fills, and in-flight buys
        book_total: dict[Symbol, int] = {}
        pending_sell_adj: dict[Symbol, int] = {}
        pending_buy_adj: dict[Symbol, int] = {}
        for row in book_ledger.position_rows:
            book_total[row.symbol] = book_total.get(row.symbol, 0) + row.total_qty
            if row.pending_fill_signed_qty < 0:
                pending_sell_adj[row.symbol] = pending_sell_adj.get(row.symbol, 0) + row.pending_fill_signed_qty
            elif row.pending_fill_signed_qty > 0:
                pending_buy_adj[row.symbol] = pending_buy_adj.get(row.symbol, 0) + row.pending_fill_signed_qty

        in_flight_buy: dict[Symbol, int] = dict(pending_buy_adj)
        for intent in open_intents:
            if intent.symbol is None or intent.side is not Side.BUY:
                continue
            rem = max(0, (intent.qty or 0) - intent.filled_qty)
            in_flight_buy[intent.symbol] = in_flight_buy.get(intent.symbol, 0) + rem

        phys_by_sym = {p.symbol: p for p in pos_obs.value}
        all_symbols = sorted(set(phys_by_sym) | set(book_total) | set(unalloc_pos) | set(uncovered_sell))

        for sym in all_symbols:
            phys = phys_by_sym.get(sym)
            phys_avail = phys.available_qty if phys is not None else 0
            phys_total = phys.total_qty if phys is not None else 0
            r_uncov = uncovered_sell.get(sym, 0)
            sum_book = book_total.get(sym, 0)
            unalloc_qty = unalloc_pos.get(sym, 0)
            expected_total_min = sum_book + unalloc_qty + pending_sell_adj.get(sym, 0)
            expected_total_max = sum_book + unalloc_qty + in_flight_buy.get(sym, 0)

            avail_encroached = phys_avail < r_uncov
            total_shortage = phys_total < expected_total_min

            if avail_encroached or total_shortage:
                # If shortage was caused by a broker forced liquidation already flagged, still flag encroachment
                # when uncovered sellable shares are broken.
                if total_shortage and not avail_encroached and sym in forced_symbols:
                    continue
                ev = _make_evidence(
                    "SELLABLE_ENCROACHED",
                    {
                        "account_id": account_id,
                        "symbol": sym,
                        "phys_available_qty": phys_avail,
                        "phys_total_qty": phys_total,
                        "uncovered_sell_qty": r_uncov,
                        "book_total_qty": sum_book,
                        "unalloc_total_qty": unalloc_qty,
                        "obs_us": pos_obs.obs_us,
                    },
                    f"encroached {sym} avail={phys_avail}<{r_uncov} tot={phys_total}<{expected_total_min}",
                )
                findings.append(
                    await self._trigger_freeze(
                        FreezeScope(account_id=account_id, symbol=sym),
                        FreezeReason.SELLABLE_ENCROACHED,
                        ev,
                    )
                )
            elif phys_total > expected_total_max:
                ev = _make_evidence(
                    "EXTERNAL_POSITION_DIFF",
                    {
                        "account_id": account_id,
                        "symbol": sym,
                        "phys_total_qty": phys_total,
                        "expected_max_qty": expected_total_max,
                        "obs_us": pos_obs.obs_us,
                    },
                    f"external diff {sym} phys={phys_total}>exp={expected_total_max}",
                )
                findings.append(
                    await self._trigger_freeze(
                        FreezeScope(account_id=account_id, symbol=sym),
                        FreezeReason.EXTERNAL_DIFF,
                        ev,
                    )
                )

        # 4) Unexplained credit debts check
        debt_findings = await self._check_unexplained_debts(account_id, view)
        findings.extend(debt_findings)

        now = self._clock.now_us()
        self._last_verify_us = now
        status: Literal["OK", "ANOMALY"] = "ANOMALY" if findings else "OK"
        return ReconcileResult(
            account_id=account_id,
            status=status,
            verified_us=now,
            findings=tuple(findings),
        )

    async def _compute_uncovered_sell_qty(
        self,
        *,
        account_id: AccountId,
        open_intents: Sequence[object],
        obs_us: int | None,
    ) -> dict[Symbol, int]:
        out: dict[Symbol, int] = {}
        if self._reservations is not None:
            snaps = await self._reservations.active_reservations(account_id=account_id)
            for r in snaps:
                if r.side is Side.SELL and not r.covered_by_broker_obs and r.reserved_sell_qty > 0:
                    out[r.symbol] = out.get(r.symbol, 0) + r.reserved_sell_qty
            return out

        # Fallback from LedgerReadPort.open_intents when no ReservationReadPort is supplied
        for intent in open_intents:
            sym = getattr(intent, "symbol", None)
            side = getattr(intent, "side", None)
            if not isinstance(sym, str) or side is not Side.SELL:
                continue
            qty = int(getattr(intent, "qty", 0) or 0)
            filled = int(getattr(intent, "filled_qty", 0) or 0)
            rem = max(0, qty - filled)
            if rem <= 0:
                continue
            dstate = getattr(intent, "dispatch_state", None)
            created_us = int(getattr(intent, "created_us", 0) or 0)
            covered = (
                obs_us is not None
                and created_us <= obs_us
                and dstate in (DispatchState.ACKED, DispatchState.TERMINAL)
            )
            if not covered:
                out[sym] = out.get(sym, 0) + rem
        return out

    async def _load_unallocated_positions(self, account_id: AccountId) -> dict[Symbol, int]:
        if self._unallocated is not None:
            view = await self._unallocated.unallocated(account_id=account_id)
            return {sym: qty for sym, qty in view.positions}
        # Automatically read from CtlReadPort.ledger_detail if the injected ledger provides it
        detail_fn = getattr(self._ledger, "ledger_detail", None)
        if callable(detail_fn):
            detail = await detail_fn()
            for u in getattr(detail, "unallocated", ()):
                if getattr(u, "account_id", None) == account_id:
                    return {sym: qty for sym, qty in getattr(u, "positions", ())}
        return {}

    async def _scan_external_trades(
        self,
        account_id: AccountId,
        trading_day: TradingDay,
    ) -> tuple[list[AnomalyFinding], set[Symbol]]:
        findings: list[AnomalyFinding] = []
        forced_symbols: set[Symbol] = set()
        offset = 0
        for _ in range(self._cfg.max_scan_pages):
            page = await self._port.scan_trades(
                account_id=account_id,
                trading_day=trading_day,
                page=PageReq(offset=offset, limit=500),
            )
            for trade in page.items:
                if trade.owner == self._cfg.exec_owner:
                    continue
                is_forced = trade.owner == "broker" or (
                    isinstance(trade.order_key, ExtOrderKey) and trade.order_key.scope == "forced"
                )
                if is_forced:
                    forced_symbols.add(trade.symbol)
                    ev = _make_evidence(
                        "FORCED_LIQUIDATION",
                        {
                            "account_id": account_id,
                            "symbol": trade.symbol,
                            "trade_id": trade.trade_key.broker_trade_id,
                            "owner": trade.owner,
                            "qty": trade.qty,
                            "amount_e4": trade.amount_e4,
                        },
                        f"forced liquidation fill {trade.symbol} qty={trade.qty}",
                    )
                    findings.append(
                        await self._trigger_freeze(
                            FreezeScope(account_id=account_id, symbol=trade.symbol),
                            FreezeReason.FORCED_LIQUIDATION,
                            ev,
                        )
                    )
                else:
                    kind = (
                        "EXTERNAL_FILL"
                        if trade.owner in self._cfg.external_counter_owners
                        else "UNAUTHORIZED_OWNER"
                    )
                    ev = _make_evidence(
                        kind,
                        {
                            "account_id": account_id,
                            "symbol": trade.symbol,
                            "trade_id": trade.trade_key.broker_trade_id,
                            "owner": trade.owner,
                            "qty": trade.qty,
                        },
                        f"{kind} {trade.symbol} owner={trade.owner} qty={trade.qty}",
                    )
                    findings.append(
                        await self._trigger_freeze(
                            FreezeScope(account_id=account_id, symbol=trade.symbol),
                            FreezeReason.EXTERNAL_DIFF,
                            ev,
                        )
                    )
            if page.next_offset is None:
                break
            offset = page.next_offset
        return findings, forced_symbols

    async def _check_unexplained_debts(self, account_id: AccountId, view: AccountView) -> list[AnomalyFinding]:
        debts_obs = view.debts
        if debts_obs.freshness != "FRESH" or not debts_obs.complete or debts_obs.value is None:
            return []
        known: tuple[DebtView, ...] = ()
        if self._known_debts is not None:
            known = await self._known_debts.known_debts(account_id=account_id)
        known_amt = sum(d.remaining_amount_e4 or 0 for d in known)
        known_qty = sum(d.remaining_qty or 0 for d in known)
        obs_amt = sum(d.remaining_amount_e4 or 0 for d in debts_obs.value)
        obs_qty = sum(d.remaining_qty or 0 for d in debts_obs.value)
        if obs_amt <= known_amt and obs_qty <= known_qty:
            return []
        ev = _make_evidence(
            "UNEXPLAINED_DEBT",
            {
                "account_id": account_id,
                "obs_remaining_amount_e4": obs_amt,
                "known_remaining_amount_e4": known_amt,
                "obs_remaining_qty": obs_qty,
                "known_remaining_qty": known_qty,
                "debt_count": len(debts_obs.value),
            },
            f"unexplained debt amt_e4={obs_amt}>{known_amt} qty={obs_qty}>{known_qty}",
        )
        finding = await self._trigger_freeze(
            FreezeScope(account_id=account_id, symbol=None),
            FreezeReason.UNEXPLAINED_DEBT,
            ev,
        )
        return [finding]

    async def _trigger_freeze(
        self,
        scope: FreezeScope,
        reason: FreezeReason,
        evidence: Evidence,
    ) -> AnomalyFinding:
        dedup_key = (scope.account_id, scope.symbol, reason.value, evidence.digest_sha256)
        if dedup_key in self._seen_freeze_keys:
            for prev in reversed(self._findings):
                if (
                    prev.account_id == scope.account_id
                    and prev.symbol == scope.symbol
                    and prev.reason == reason
                    and prev.evidence.digest_sha256 == evidence.digest_sha256
                ):
                    return prev
        ack = await self._control.freeze(scope, reason, evidence)
        finding = AnomalyFinding(
            account_id=scope.account_id,
            symbol=scope.symbol,
            reason=reason,
            evidence=evidence,
            ack=ack,
        )
        self._seen_freeze_keys.add(dedup_key)
        self._findings.append(finding)
        self._emit_alert(
            AlertSeverity.P0,
            f"FREEZE_{reason.value}",
            f"Account frozen: {scope.account_id} ({reason.value})",
            evidence.summary,
            account_id=scope.account_id,
            fields={
                "reason": reason.value,
                "symbol": scope.symbol,
                "evidence_kind": evidence.kind,
                "barrier_id": ack.barrier_id,
            },
        )
        return finding

    def _emit_alert(
        self,
        severity: AlertSeverity,
        kind: str,
        title: str,
        summary: str,
        *,
        account_id: AccountId | None = None,
        fields: dict[str, object] | None = None,
    ) -> None:
        if self._alert is None:
            return
        self._alert.emit(
            AlertEvent(
                severity=severity,
                kind=kind,
                title=title,
                summary=summary,
                ts_us=self._clock.now_us(),
                account_id=account_id,
                fields=fields or {},
            )
        )

    # ------------------------------------------------------------------ Health Views

    def health_sample(self) -> ReconHealthSample:
        vis = self._port.visibility()
        return ReconHealthSample(
            session_live=self._subscribed and self._session_state == "LIVE",
            observe_all=vis.observe_all,
            last_verify_us=self._last_verify_us,
            open_anomalies=len(self._findings),
            last_error=self._last_error,
        )

    def runtime_recon_view(self, *, max_verify_stale_us: int = 60_000_000) -> RuntimeReconView:
        now = self._clock.now_us()
        if not self._subscribed:
            state: Literal["DISABLED", "UNOBSERVED", "OK", "STALE"] = "UNOBSERVED"
        elif (
            self._session_state != "LIVE"
            or self._last_verify_us is None
            or (now - self._last_verify_us) > max_verify_stale_us
        ):
            state = "STALE"
        else:
            state = "OK"
        return RuntimeReconView(
            obs=ObsStatus(state=state, sampled_us=now),
            last_verify_us=self._last_verify_us,
            open_anomalies=len(self._findings),
        )
