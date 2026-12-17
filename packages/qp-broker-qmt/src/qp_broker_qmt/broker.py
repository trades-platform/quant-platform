"""QmtBrokerPort — trading identity (`qpx-<execution_group>`) adapter implementing BrokerPort."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal, Protocol

import msgspec
from qmt_gateway.domain import enums as gw_enums
from qmt_gateway.domain import models as gw_models
from qmt_gateway.domain import nb_wire as w
from qmt_gateway.errors import GatewayError
from qmt_gateway.sdk.client import GatewayClient
from qmt_gateway.sdk.types import ClientHandlers, ClientState, NbEvent

from qp_broker_qmt._sdk_shim import AuthenticatedSession, SdkShim
from qp_broker_qmt.config import QmtBrokerConfig
from qp_broker_qmt.mapping import (
    build_account_view,
    classify_trade_error,
    map_account_status,
    map_cancel_result,
    map_nb_event,
    map_order_snapshot,
    map_place_result,
    map_trade_report,
    to_cancel_order_params,
    to_place_order_params,
    to_qp_resync_reason,
)
from qp_contracts.enums import InstrumentClass
from qp_contracts.ids import AccountId, ClientKey, TradingDay, format_session_gen
from qp_contracts.model.account import AccountView, LookupScope, OrderLookup, OrderPage, PageReq, StreamPage, TradePage
from qp_contracts.model.caps import BrokerCaps
from qp_contracts.model.common import ExecDomain, SessionToken, StreamCoord
from qp_contracts.model.facts import BrokerFact, ReplayDoneFact, ResyncFact, SessionFact
from qp_contracts.model.order import (
    CancelOutcome,
    CancelRequest,
    NotSent,
    OrderRequest,
    PlaceOutcome,
)
from qp_contracts.ports.broker import BrokerEventSink, BrokerPort

_LOOKUP_PAGE_LIMIT = 1000
_MAX_LOOKUP_PAGES = 100
_MAX_READ_EVENTS_LIMIT = 500


class ClientFactory(Protocol):
    def __call__(
        self,
        *,
        accounts: Sequence[str],
        initial_replay: Literal["live", "earliest"],
        handlers: ClientHandlers,
    ) -> Any: ...


def _decode_event_payload(
    event_type: str,
    raw: msgspec.Raw,
) -> gw_models.AckPayload | gw_models.OrderSnapshot | gw_models.TradeReport:
    target: type[gw_models.AckPayload] | type[gw_models.OrderSnapshot] | type[gw_models.TradeReport]
    if event_type == "ack":
        target = gw_models.AckPayload
    elif event_type == "order_update":
        target = gw_models.OrderSnapshot
    elif event_type == "trade":
        target = gw_models.TradeReport
    else:
        raise ValueError(f"unsupported read_events record type: {event_type!r}")

    data = bytes(raw)
    if data.lstrip().startswith(b"{"):
        try:
            return msgspec.json.decode(data, type=target)
        except msgspec.DecodeError:
            return msgspec.msgpack.decode(data, type=target)
    try:
        return msgspec.msgpack.decode(data, type=target)
    except msgspec.DecodeError:
        return msgspec.json.decode(data, type=target)


def _validate_segments(segments: Mapping[str, int]) -> dict[str, int]:
    out: dict[str, int] = {}
    for acc, seg in segments.items():
        if not acc:
            raise ValueError(f"segment account_id must be a non-empty str, got {acc!r}")
        if type(seg) is not int or seg < 0:
            raise ValueError(f"segment for {acc!r} must be a non-negative int, got {seg!r}")
        out[acc] = seg
    return out


class QmtBrokerPort:
    """Trading BrokerPort adapter bound to a single `qpx-<execution_group>` GatewayClient."""

    def __init__(
        self,
        cfg: QmtBrokerConfig,
        *,
        client_factory: ClientFactory | None = None,
        now_us: Callable[[], int] | None = None,
        initial_segments: Mapping[str, int] | None = None,
    ) -> None:
        self._cfg = cfg
        self.domain: ExecDomain = cfg.domain
        self._client_factory = client_factory
        self._now_us: Callable[[], int] = now_us if now_us is not None else (lambda: time.time_ns() // 1_000)

        self._client: Any | None = None
        self._shim: SdkShim | None = None
        self._sink: BrokerEventSink | None = None
        self._accounts: tuple[str, ...] = ()
        self._initial_segments: dict[str, int] = (
            _validate_segments(initial_segments) if initial_segments is not None else {}
        )
        self._segments: dict[str, int] = {}
        self._replay_start_cursors: dict[str, int] = {}
        self._fact_q: deque[BrokerFact] = deque()
        self._drain_lock = asyncio.Lock()
        self._drain_task: asyncio.Task[None] | None = None

    def seed_segments(self, segments: Mapping[str, int]) -> None:
        """Seed per-account starting segments from persisted stream_watermarks before open()."""
        if self._client is not None:
            raise RuntimeError("cannot seed segments while QmtBrokerPort is open")
        self._initial_segments.update(_validate_segments(segments))

    @property
    def config(self) -> QmtBrokerConfig:
        return self._cfg

    def session_metadata(self) -> AuthenticatedSession | None:
        """Current authenticated session metadata (populated on REPLAYING before any replay event)."""
        return self._shim.active_session if self._shim is not None else None

    def caps(self, account_id: AccountId) -> BrokerCaps:
        del account_id
        shim = self._shim
        return BrokerCaps(
            biz=self._cfg.enabled_biz,
            price_types=self._cfg.enabled_price_types,
            markets=frozenset({"SH", "SZ"}),
            instrument_classes=frozenset(InstrumentClass),
            repay_amount_unit_e4=self._cfg.repay_amount_unit_e4,
            lookup_by_cid="NATIVE",
            stream_replay=True,
            snapshot_watermark=True,
            debts_observed_at=True,
            empty_list_watermark=True,
            session_bound_send=shim.session_bound_send if shim is not None else "UNVERIFIED",
            auth_metadata_before_replay=shim.auth_metadata_before_replay if shim is not None else "UNVERIFIED",
            external_order_visibility="PARTIAL",
            orders_per_min=self._cfg.orders_per_min,
            cancels_per_min=self._cfg.cancels_per_min,
            cancel_propagation_ms=self._cfg.cancel_propagation_ms,
            cancel_all_idempotent=False,
        )

    async def open(
        self,
        sink: BrokerEventSink,
        accounts: Sequence[AccountId],
        start: Literal["STORED", "EARLIEST"],
    ) -> None:
        if self._client is not None:
            raise RuntimeError("QmtBrokerPort is already open")
        self._sink = sink
        self._accounts = tuple(accounts)
        self._segments = {acc: self._initial_segments.get(acc, 0) for acc in self._accounts}
        self._replay_start_cursors = {}
        self._fact_q.clear()

        initial_replay: Literal["live", "earliest"] = "live" if start == "STORED" else "earliest"
        handlers = ClientHandlers(
            on_event=self._on_event,
            on_resync=self._on_resync,
            on_account_status=self._on_account_status,
            on_connection_state=self._on_connection_state,
        )

        if self._client_factory is not None:
            client = self._client_factory(
                accounts=self._accounts,
                initial_replay=initial_replay,
                handlers=handlers,
            )
        else:
            client = GatewayClient(
                self._cfg.url,
                self._cfg.identity,
                self._cfg.secret,
                accounts=self._accounts,
                initial_replay=initial_replay,
                handlers=handlers,
                **self._cfg.client_kwargs(),
            )

        self._client = client
        self._shim = SdkShim(
            client,
            domain=self.domain,
            boot_seq=self._cfg.boot_seq,
            enqueue_front=self._enqueue_session_fact,
        )
        await client.start()
        await self._drain_facts()

    # ------------------------------------------------------------------ stream callbacks & FIFO delivery

    def _enqueue_session_fact(self, fact: SessionFact) -> None:
        self._fact_q.append(fact)
        self._schedule_drain()

    def _on_connection_state(self, state: ClientState, detail: str | None) -> None:
        shim = self._shim
        if shim is None:
            return
        if state is ClientState.REPLAYING:
            cursors = self._read_client_cursors()
            self._replay_start_cursors = dict(cursors)
            shim.on_connection_state(state, detail)
            return

        if state is ClientState.LIVE:
            sess = shim.active_session
            if sess is not None and shim.usable_gen() is not None:
                cursors = self._read_client_cursors()
                for acc in self._accounts:
                    cursor_seq = cursors.get(acc, 0)
                    start_seq = min(self._replay_start_cursors.get(acc, cursor_seq), cursor_seq)
                    seg = self._segments.get(acc, 0)
                    self._fact_q.append(
                        ReplayDoneFact(
                            coord=StreamCoord(
                                domain=self.domain,
                                session_gen=sess.session_gen,
                                account_id=acc,
                                epoch=sess.epoch,
                                segment=seg,
                                seq=cursor_seq,
                            ),
                            account_id=acc,
                            start_cursor_seq=start_seq,
                            cursor_seq=cursor_seq,
                        )
                    )
            shim.on_connection_state(state, detail)
            return

        shim.on_connection_state(state, detail)

    async def _on_event(self, ev: NbEvent) -> None:
        session_gen, epoch = self._active_session_coords()
        seg = self._segments.get(ev.acc, 0)
        fact = map_nb_event(
            ev,
            domain=self.domain,
            session_gen=session_gen,
            epoch=epoch,
            segment=seg,
        )
        self._fact_q.append(fact)
        await self._drain_facts()

    async def _on_resync(self, account_id: str, next_seq: int, reason: str) -> None:
        session_gen, epoch = self._active_session_coords()
        # Advance to the new segment before emitting ResyncFact (at seq=max(next_seq-1, 0)) so the
        # marker never collides with earlier-segment inbox keys or upcoming events at next_seq, and
        # never advances the prior segment's verified_seq before on_resync opens the new watermark row.
        new_seg = self._segments.get(account_id, 0) + 1
        self._segments[account_id] = new_seg
        self._replay_start_cursors[account_id] = max(0, next_seq - 1)
        fact = ResyncFact(
            coord=StreamCoord(
                domain=self.domain,
                session_gen=session_gen,
                account_id=account_id,
                epoch=epoch,
                segment=new_seg,
                seq=max(next_seq - 1, 0),
            ),
            next_seq=next_seq,
            reason=to_qp_resync_reason(reason),
        )
        self._fact_q.append(fact)
        await self._drain_facts()

    async def _on_account_status(self, status: w.AccountStatusDTO) -> None:
        self._fact_q.append(map_account_status(status, domain=self.domain))
        await self._drain_facts()

    def _schedule_drain(self) -> None:
        if self._sink is None:
            return
        if self._drain_task is not None and not self._drain_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._drain_task = loop.create_task(self._drain_facts())

    async def _drain_facts(self) -> None:
        sink = self._sink
        if sink is None:
            return
        async with self._drain_lock:
            while self._fact_q and self._sink is not None:
                fact = self._fact_q.popleft()
                await self._sink.on_fact(fact)

    def _read_client_cursors(self) -> dict[str, int]:
        raw = getattr(self._client, "cursors", None)
        if isinstance(raw, dict):
            return {k: v for k, v in raw.items() if isinstance(k, str) and type(v) is int and v >= 0}
        return {}

    def _active_session_coords(self) -> tuple[str, str | None]:
        sess = self._shim.active_session if self._shim is not None else None
        if sess is not None:
            return sess.session_gen, sess.epoch
        return format_session_gen(self._cfg.boot_seq, 1), None

    def _query_coord(self, account_id: str, *, seq: int = 0) -> StreamCoord:
        session_gen, epoch = self._active_session_coords()
        return StreamCoord(
            domain=self.domain,
            session_gen=session_gen,
            account_id=account_id,
            epoch=epoch,
            segment=self._segments.get(account_id, 0),
            seq=seq,
        )

    def _rpc_coord(self, account_id: str, *, seq: int, session: SessionToken) -> StreamCoord:
        sess = self._shim.active_session if self._shim is not None else None
        epoch = sess.epoch if sess is not None else None
        return StreamCoord(
            domain=self.domain,
            session_gen=session.session_gen,
            account_id=account_id,
            epoch=epoch,
            segment=self._segments.get(account_id, 0),
            seq=seq,
        )

    def _require_client(self) -> Any:
        if self._client is None:
            raise RuntimeError("QmtBrokerPort is not open")
        return self._client

    # ------------------------------------------------------------------ session-bound trade RPCs (G-SDK-2)

    def current_session(self, *, require_live: bool = True) -> SessionToken | None:
        if self._shim is None:
            return None
        return self._shim.current_session(require_live=require_live)

    async def place(self, req: OrderRequest, *, session: SessionToken) -> PlaceOutcome:
        shim = self._shim
        if shim is None:
            return NotSent(source="adapter", phase="PRE_SEND", code="E_SESSION_MISMATCH", retryable=False)
        try:
            params = to_place_order_params(req)
        except (GatewayError, ValueError):
            return NotSent(source="adapter", phase="PRE_SEND", code="E_INVALID_PARAM", retryable=False)
        try:
            res = await shim.call_on(
                session=session,
                require_live=True,
                method="place_order",
                params=params,
                extra={"client_order_id": req.cid},
            )
        except GatewayError as exc:
            return classify_trade_error(exc)
        if isinstance(res, NotSent):
            return res
        dto: w.PlaceOrderResultDTO = res
        return map_place_result(dto, coord=self._rpc_coord(req.account_id, seq=dto.ack_seq or 0, session=session))

    async def cancel(self, req: CancelRequest, *, session: SessionToken) -> CancelOutcome:
        shim = self._shim
        if shim is None:
            return NotSent(source="adapter", phase="PRE_SEND", code="E_SESSION_MISMATCH", retryable=False)
        try:
            params = to_cancel_order_params(req)
        except (GatewayError, ValueError):
            return NotSent(source="adapter", phase="PRE_SEND", code="E_INVALID_PARAM", retryable=False)
        try:
            res = await shim.call_on(
                session=session,
                require_live=False,
                method="cancel_order",
                params=params,
                extra={"client_cancel_id": req.cancel_key},
            )
        except GatewayError as exc:
            return classify_trade_error(exc)
        if isinstance(res, NotSent):
            return res
        dto: w.CancelOrderResultDTO = res
        return map_cancel_result(
            dto,
            cancel_key=req.cancel_key,
            coord=self._rpc_coord(req.account_id, seq=dto.ack_seq or 0, session=session),
        )

    # ------------------------------------------------------------------ read / scan / lookup RPCs

    async def lookup_order(
        self,
        *,
        account_id: AccountId,
        cid: ClientKey,
        trading_days: Sequence[TradingDay],
    ) -> OrderLookup:
        client = self._require_client()
        pages = 0
        truncated = False
        days_tuple = tuple(trading_days)
        for day in days_tuple:
            offset = 0
            day_pages = 0
            while True:
                res: w.QueryOrdersResultDTO = await client.query_orders(
                    account_id=account_id,
                    strategy_id=self._cfg.identity,
                    trading_day=day,
                    limit=_LOOKUP_PAGE_LIMIT,
                    offset=offset,
                )
                pages += 1
                day_pages += 1
                for order in res.orders:
                    if order.client_order_id == cid:
                        return OrderLookup(
                            status="FOUND",
                            order=map_order_snapshot(order, coord=self._query_coord(account_id)),
                            scope=LookupScope(
                                trading_days=days_tuple,
                                owner=self._cfg.identity,
                                pages=pages,
                                truncated=truncated,
                                obs_us=self._now_us(),
                            ),
                        )
                if len(res.orders) < _LOOKUP_PAGE_LIMIT:
                    break
                if day_pages >= _MAX_LOOKUP_PAGES:
                    truncated = True
                    break
                offset += len(res.orders)

        return OrderLookup(
            status="NOT_FOUND_IN_SCOPE",
            order=None,
            scope=LookupScope(
                trading_days=days_tuple,
                owner=self._cfg.identity,
                pages=pages,
                truncated=truncated,
                obs_us=self._now_us(),
            ),
        )

    async def scan_orders(
        self,
        *,
        account_id: AccountId,
        trading_day: TradingDay,
        page: PageReq,
    ) -> OrderPage:
        client = self._require_client()
        # Full account scan (strategy_id=None) required for drain/resync verification.
        res: w.QueryOrdersResultDTO = await client.query_orders(
            account_id=account_id,
            strategy_id=None,
            trading_day=trading_day,
            limit=page.limit,
            offset=page.offset,
        )
        coord = self._query_coord(account_id)
        items = tuple(map_order_snapshot(order, coord=coord) for order in res.orders)
        truncated = len(res.orders) == page.limit
        next_offset = page.offset + len(res.orders) if truncated else None
        return OrderPage(items=items, next_offset=next_offset, truncated=truncated, obs_us=self._now_us())

    async def scan_trades(
        self,
        *,
        account_id: AccountId,
        trading_day: TradingDay,
        page: PageReq,
    ) -> TradePage:
        client = self._require_client()
        res: w.QueryTradesResultDTO = await client.query_trades(
            account_id=account_id,
            strategy_id=None,
            trading_day=trading_day,
            limit=page.limit,
            offset=page.offset,
        )
        coord = self._query_coord(account_id)
        items = tuple(map_trade_report(tr, coord=coord) for tr in res.trades)
        truncated = len(res.trades) == page.limit
        next_offset = page.offset + len(res.trades) if truncated else None
        return TradePage(items=items, next_offset=next_offset, truncated=truncated, obs_us=self._now_us())

    async def read_stream(
        self,
        *,
        account_id: AccountId,
        after_seq: int,
        limit: int,
    ) -> StreamPage:
        client = self._require_client()
        clamped = max(1, min(limit, _MAX_READ_EVENTS_LIMIT))
        res: w.ReadEventsResultDTO = await client.read_events(
            account_id=account_id,
            after_seq=after_seq,
            limit=clamped,
            owner=None,
        )
        session_gen, epoch = self._active_session_coords()
        seg = self._segments.get(account_id, 0)
        facts: list[BrokerFact] = []
        for rec in res.events:
            payload = _decode_event_payload(rec.type, rec.payload)
            ev = NbEvent(
                acc=rec.account_id,
                seq=rec.seq,
                pseq=rec.pseq,
                type=rec.type,
                ts_us=rec.ts_us,
                payload=payload,
                own=rec.own,
            )
            facts.append(
                map_nb_event(
                    ev,
                    domain=self.domain,
                    session_gen=session_gen,
                    epoch=epoch,
                    segment=seg,
                )
            )
        next_seq = res.events[-1].seq if res.events else None
        truncated = len(res.events) == clamped
        return StreamPage(facts=tuple(facts), next_seq=next_seq, truncated=truncated)

    async def account_view(
        self,
        *,
        account_id: AccountId,
        max_age_ms: int,
    ) -> AccountView:
        client = self._require_client()
        asset_dto: w.GetAssetResultDTO = await client.get_asset(account_id=account_id, max_age_ms=max_age_ms)
        positions_dto: w.GetPositionsResultDTO = await client.get_positions(
            account_id=account_id, max_age_ms=max_age_ms
        )
        if asset_dto.account_type is gw_enums.AccountType.CREDIT:
            debts_dto: w.GetDebtsResultDTO | None = await client.get_debts(
                account_id=account_id, max_age_ms=max_age_ms
            )
        else:
            debts_dto = None
        return build_account_view(
            account_id=account_id,
            asset_dto=asset_dto,
            positions_dto=positions_dto,
            debts_dto=debts_dto,
            fetched_us=self._now_us(),
        )

    async def close(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            await client.close()
        if self._drain_task is not None and not self._drain_task.done():
            await self._drain_task
        await self._drain_facts()
        self._drain_task = None
        self._shim = None
        self._sink = None


def _check_broker_port_conformance(port: QmtBrokerPort) -> BrokerPort:
    return port


__all__ = ["ClientFactory", "QmtBrokerPort"]
