"""End-to-end integration tests driving qp_exec + qp_monitor + qp_data over real GatewayClient and a loopback Gateway.

Uses genuine QmtBrokerPort, QmtMarketDataSource, and QmtMonitorEventPort instances talking over TCP loopback
with the real qmt-gateway northbound v1 wire protocol (uint32_be framing, HMAC-SHA256 challenge/hello/hello_ack,
msgpack/json envelopes, and on-disk SeqStore).
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import msgspec
import pytest
from qmt_gateway import constants as gw_const
from qmt_gateway.domain import enums as gw_enums
from qmt_gateway.domain import models as gw_models
from qmt_gateway.domain import nb_wire as w
from qmt_gateway.protocol import nb_auth
from qmt_gateway.protocol.codec import CODEC_JSON, CODEC_MSGPACK, decode_envelope, encode_envelope
from qmt_gateway.protocol.envelope import ErrorBody
from qmt_gateway.transport.framing import FrameDecoder, encode_frame

from qp_broker_qmt import (
    QmtBrokerConfig,
    QmtBrokerPort,
    QmtDataConfig,
    QmtMarketDataSource,
    QmtMonitorConfig,
    QmtMonitorEventPort,
)
from qp_broker_qmt.monitor import MonitorPrivilegeError
from qp_contracts.enums import AccountType, FreezeReason, InstrumentClass, OrderBiz, OrderState, PriceType
from qp_contracts.model.account import PageReq
from qp_contracts.model.market import HistoryRequest
from qp_contracts.model.order import NotSent, OrderRequest
from qp_contracts.model.target import (
    BookConfig,
    DirectLimitParams,
    ExecProfile,
    ProfileBounds,
    RouteEntry,
    StrategyTarget,
    TargetLeg,
    UniverseConfig,
)
from qp_contracts.money import E4, E8
from qp_contracts.rules import FeeComponent, FeeSchedule, at_us
from qp_data.service.router import SourceRouter
from qp_data.sources.base import DataSourceError
from qp_exec.actor import AccountActor, AccountTargetBatch, AccountTargetLeg, ActorConfig, ActorDeps
from qp_exec.app import (
    AccountSpec,
    ExecControlAdapter,
    ExecRuntime,
    ExecRuntimeConfig,
    LedgerReadAdapter,
    RuntimePorts,
    TimingConfig,
)
from qp_exec.journal import (
    ExecDomain,
    Journal,
    JournalIdentity,
    WriteRequest,
    barriers,
    initialize_database,
    orders,
    pauses,
    strategies,
    streams,
)
from qp_exec.ledger import get_book_cash, get_book_position, init_book_cash
from qp_exec.ref import RefCache
from qp_exec.reserve import AccountCashSnapshot
from qp_exec.router import AccountRouter, LedgerView, RefView, RouteOptions
from qp_monitor import MonitorConfig, MonitorReconciler

DAY = "20260401"
ANCHOR_DAY = "20260520"
ACC = "acc_s1"
SYM = "600519.SH"
GW_ID = "gw-int-1"
EPOCH_1 = "db-" + "1" * 32
EPOCH_2 = "db-" + "2" * 32
TEST_KEY = "synthetic-int-val-01"
CN_TZ = timezone(timedelta(hours=8))

FEE = FeeSchedule(
    schedule_id="cn_a",
    components=(FeeComponent(name="COMMISSION", side="BOTH", rate_e8=25_000, min_e4=5 * E4),),
)


class _ConstClock:
    def __init__(self, now_us: int) -> None:
        self._now = now_us

    def now_us(self) -> int:
        return self._now


def _wall_us() -> int:
    return time.time_ns() // 1_000


async def _wait_until(pred: Callable[[], Any], what: str, *, timeout: float = 10.0) -> Any:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        val = pred()
        if isinstance(val, Awaitable):
            val = await val
        if val:
            return val
        if loop.time() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.02)


def _weekdays(start: date, end: date) -> list[str]:
    out: list[str] = []
    cur = start
    while cur <= end:
        if cur.weekday() < 5:
            out.append(cur.strftime("%Y%m%d"))
        cur += timedelta(days=1)
    return out


# ---------------------------------------------------------------------------
# Loopback TCP Fake Gateway implementing qmt-gateway northbound v1 wire protocol
# ---------------------------------------------------------------------------


@dataclass
class _LoggedEvent:
    seq: int
    event_type: str
    own: str | None
    payload: gw_models.OrderSnapshot | gw_models.TradeReport | gw_models.AckPayload
    ts_us: int


@dataclass
class _ClientConn:
    strategy_id: str
    codec: str
    accounts: tuple[str, ...]
    observe_all: bool
    writer: asyncio.StreamWriter
    subscribed_symbols: set[str] = field(default_factory=set)
    owner_last_sent: dict[str, int] = field(default_factory=dict)
    live: bool = False
    closed: bool = False

    def send_frame(self, payload: bytes) -> None:
        if self.closed or self.writer.is_closing():
            return
        self.writer.write(encode_frame(payload))


class _FakeGatewayServer:
    """In-process loopback TCP fake Gateway speaking the real qmt-gateway northbound v1 protocol."""

    def __init__(self, *, gateway_id: str = GW_ID, seq_epoch: str = EPOCH_1) -> None:
        self.gateway_id = gateway_id
        self.seq_epoch = seq_epoch
        self.secrets: dict[str, str] = {
            "qpx-g1": TEST_KEY,
            "qpd-g1": TEST_KEY,
            "qpm-g1": TEST_KEY,
            "qpd-data-g1": TEST_KEY,
        }
        # duplicate_session="reject": a hello for an identity that still holds a session gets E_DUPLICATE_SESSION.
        self.reject_duplicate: bool = False
        # Identities whose connections are closed right after their hello (a session that cannot come back).
        self.refused: set[str] = set()
        self.rejected_hellos: int = 0
        self.observe_all: dict[str, bool] = {
            "qpx-g1": False,
            "qpd-g1": False,
            "qpm-g1": True,
        }
        self.can_trade: dict[str, bool] = {
            "qpx-g1": True,
            "qpd-g1": False,
            "qpm-g1": False,
        }
        self.cash_e4: dict[str, int] = {ACC: 500_000 * E4}
        self.positions: dict[str, dict[str, int]] = {ACC: {}}
        self.events: dict[str, list[_LoggedEvent]] = {ACC: []}
        self.orders: dict[int, gw_models.OrderSnapshot] = {}
        self.orders_by_cid: dict[tuple[str, str], int] = {}
        self.trades: list[gw_models.TradeReport] = []
        self.calendar_days: list[str] = _weekdays(date(2026, 3, 1), date(2026, 6, 30))

        self.auto_fill: bool = True
        self.next_place_error: tuple[str, str] | None = None
        self.next_broker_order_id: str | None = None
        self.place_rpc_count: int = 0
        self.cancel_rpc_count: int = 0
        self.cancel_order_calls: list[w.CancelOrderParams] = []
        self.market_data_calls: list[w.GetMarketDataParams] = []
        self.query_orders_calls: list[w.QueryOrdersParams] = []
        self.query_trades_calls: list[w.QueryTradesParams] = []
        self.trading_dates_calls: list[w.GetTradingDatesParams] = []

        self._order_uid = 100
        self._cancel_uid = 1000
        self._trade_uid = 5000
        self._session_seq = 0
        self._state_ver = 1
        self._conns: list[_ClientConn] = []
        self._server: asyncio.Server | None = None
        self.port: int = 0

    @property
    def url(self) -> str:
        return f"tcp://127.0.0.1:{self.port}"

    async def start(self, port: int = 0) -> None:
        self._server = await asyncio.start_server(self._handle_client, "127.0.0.1", port)
        sock = self._server.sockets[0]
        self.port = int(sock.getsockname()[1])

    async def stop(self) -> None:
        for conn in list(self._conns):
            await self._close_conn(conn)
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _close_conn(self, conn: _ClientConn) -> None:
        conn.closed = True
        conn.live = False
        if not conn.writer.is_closing():
            conn.writer.close()
            with contextlib.suppress(Exception):
                await conn.writer.wait_closed()

    async def drop_sessions(self, *, strategy_id: str | None = None) -> None:
        targets = [c for c in list(self._conns) if strategy_id is None or c.strategy_id == strategy_id]
        for conn in targets:
            await self._close_conn(conn)

    async def rotate_epoch(self, new_epoch: str) -> None:
        """Simulate Gateway DB epoch reset: clear event logs (next_seq=1) and drop existing connections."""
        self.seq_epoch = new_epoch
        for acc in list(self.events):
            self.events[acc] = []
        await self.drop_sessions()

    def active_conns(self, strategy_id: str) -> list[_ClientConn]:
        return [c for c in self._conns if c.strategy_id == strategy_id and not c.closed and c.live]

    def _owner_head(self, acc: str, strategy_id: str) -> int:
        return max((e.seq for e in self.events[acc] if e.own == strategy_id), default=0)

    def _send_event_to_conn(self, conn: _ClientConn, acc: str, ev: _LoggedEvent) -> None:
        if not conn.observe_all and ev.own != conn.strategy_id:
            return
        if conn.observe_all:
            pseq = ev.seq - 1
        else:
            pseq = conn.owner_last_sent.get(acc, 0)
        conn.owner_last_sent[acc] = ev.seq
        frame = encode_envelope(
            t=ev.event_type,
            ts_us=ev.ts_us,
            codec=conn.codec,
            acc=acc,
            seq=ev.seq,
            pseq=pseq,
            own=ev.own,
            p=ev.payload,
        )
        conn.send_frame(frame)

    def append_event(
        self,
        acc: str,
        *,
        event_type: str,
        own: str | None,
        payload: gw_models.OrderSnapshot | gw_models.TradeReport | gw_models.AckPayload,
    ) -> _LoggedEvent:
        log = self.events.setdefault(acc, [])
        ev = _LoggedEvent(
            seq=len(log) + 1,
            event_type=event_type,
            own=own,
            payload=payload,
            ts_us=_wall_us(),
        )
        log.append(ev)
        for conn in list(self._conns):
            if not conn.closed and conn.live and acc in conn.accounts:
                self._send_event_to_conn(conn, acc, ev)
        return ev

    def push_quote(self, snap: gw_models.QuoteSnapshot) -> None:
        for conn in list(self._conns):
            if not conn.closed and conn.live and snap.symbol in conn.subscribed_symbols:
                frame = encode_envelope(t=gw_const.MSG_QUOTE, ts_us=snap.recv_us, codec=conn.codec, p=snap)
                conn.send_frame(frame)

    # ------------------------------------------------------------------ connection lifecycle

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        decoder = FrameDecoder(gw_const.DEFAULT_MAX_FRAME_BYTES)
        pending: list[bytes] = []
        conn: _ClientConn | None = None
        try:
            # 1) Send challenge (strict JSON)
            srv_nonce = nb_auth.new_nonce()
            ch = w.Challenge(
                proto=gw_const.NB_PROTO,
                gateway_id=self.gateway_id,
                server_nonce=nb_auth.b64url_encode(srv_nonce),
                codecs=[CODEC_MSGPACK, CODEC_JSON],
                cb_type="none",
                auth=["hmac-sha256"],
            )
            ch_frame = encode_envelope(t=gw_const.MSG_CHALLENGE, ts_us=_wall_us(), codec=CODEC_JSON, p=ch)
            writer.write(encode_frame(ch_frame))
            await writer.drain()

            # 2) Read hello
            hello_raw = await self._read_one_frame(reader, decoder, pending)
            if hello_raw is None:
                return
            env, _codec = decode_envelope(hello_raw, strict_inbound=True)
            assert env.t == gw_const.MSG_HELLO and isinstance(env.p, msgspec.Raw)
            hello = msgspec.json.decode(env.p, type=w.Hello)
            if hello.strategy_id in self.refused:
                return
            if self.reject_duplicate and any(c.strategy_id == hello.strategy_id and not c.closed for c in self._conns):
                self.rejected_hellos += 1
                fail = {"v": 1, "t": gw_const.MSG_AUTH_FAIL, "ts_us": _wall_us(), "e": {"code": "E_DUPLICATE_SESSION"}}
                writer.write(encode_frame(msgspec.json.encode(fail)))
                await writer.drain()
                return

            secret = self.secrets[hello.strategy_id]
            key = nb_auth.derive_key(secret)
            params = nb_auth.params_string(
                accounts=hello.accounts,
                last_seq_map=hello.last_seq_map,
                seq_epoch=hello.seq_epoch,
                codecs=hello.codecs,
                channel_mode=hello.channel_mode,
                max_frame_bytes=hello.max_frame_bytes,
            )
            t_c = nb_auth.client_transcript(
                proto=ch.proto,
                gateway_id=ch.gateway_id,
                server_nonce=srv_nonce,
                server_codecs=ch.codecs,
                auth=ch.auth,
                cb_type=ch.cb_type,
                cb_data=b"",
                client_nonce=nb_auth.b64url_decode_32(hello.client_nonce),
                strategy_id=hello.strategy_id,
                client_instance_id=hello.client_instance_id,
                params=params,
            )
            assert nb_auth.verify_client_proof(key, [t_c], nb_auth.b64url_decode_32(hello.proof)) == 0

            self._session_seq += 1
            session_id = f"sess-{self._session_seq}"
            neg_codec = CODEC_MSGPACK if CODEC_MSGPACK in hello.codecs else CODEC_JSON
            accounts = list(hello.accounts or [ACC])
            obs_all = self.observe_all.get(hello.strategy_id, False)
            can_tr = self.can_trade.get(hello.strategy_id, False)
            hb_int = 5000
            hb_to = 30000
            max_fb = gw_const.DEFAULT_MAX_FRAME_BYTES
            t_s = nb_auth.server_transcript(
                t_c=t_c,
                session_id=session_id,
                codec=neg_codec,
                gateway_id=self.gateway_id,
                seq_epoch=self.seq_epoch,
                accounts=accounts,
                can_trade=can_tr,
                observe_all=obs_all,
                hb_interval_ms=hb_int,
                hb_timeout_ms=hb_to,
                max_frame_bytes=max_fb,
            )
            ack = w.HelloAck(
                session_id=session_id,
                codec=neg_codec,
                gateway_id=self.gateway_id,
                seq_epoch=self.seq_epoch,
                accounts=accounts,
                can_trade=can_tr,
                observe_all=obs_all,
                hb_interval_ms=hb_int,
                hb_timeout_ms=hb_to,
                max_frame_bytes=max_fb,
                server_us=_wall_us(),
                server_proof=nb_auth.b64url_encode(nb_auth.server_proof(key, t_s)),
            )
            writer.write(
                encode_frame(encode_envelope(t=gw_const.MSG_HELLO_ACK, ts_us=_wall_us(), codec=CODEC_JSON, p=ack))
            )

            conn = _ClientConn(
                strategy_id=hello.strategy_id,
                codec=neg_codec,
                accounts=tuple(accounts),
                observe_all=obs_all,
                writer=writer,
            )
            self._conns.append(conn)

            # 3) Replay per account + account_status + replay_done
            lsm = hello.last_seq_map or {}
            client_epoch = hello.seq_epoch or ""
            for acc in accounts:
                self.events.setdefault(acc, [])
                req_seq = lsm.get(acc, -1)
                head = len(self.events[acc])
                epoch_changed = (req_seq > 0 and client_epoch != self.seq_epoch) or req_seq == -2
                if epoch_changed:
                    next_seq = 1
                    conn.send_frame(
                        encode_envelope(
                            t=gw_const.MSG_RESYNC,
                            ts_us=_wall_us(),
                            codec=neg_codec,
                            acc=acc,
                            seq=next_seq,
                        )
                    )
                    conn.owner_last_sent[acc] = 0
                    for ev in self.events[acc]:
                        self._send_event_to_conn(conn, acc, ev)
                elif req_seq == -1:
                    conn.owner_last_sent[acc] = self._owner_head(acc, hello.strategy_id)
                else:
                    # Replay events strictly after req_seq
                    prev_own = max(
                        (e.seq for e in self.events[acc] if e.seq <= req_seq and e.own == hello.strategy_id),
                        default=0,
                    )
                    conn.owner_last_sent[acc] = prev_own
                    for ev in self.events[acc]:
                        if ev.seq > req_seq:
                            self._send_event_to_conn(conn, acc, ev)

                conn.send_frame(
                    encode_envelope(
                        t=gw_const.MSG_ACCOUNT_STATUS,
                        ts_us=_wall_us(),
                        codec=neg_codec,
                        p=w.AccountStatusDTO(
                            account_id=acc,
                            account_type=gw_enums.AccountType.STOCK,
                            readiness=gw_enums.AccountReadiness.READY,
                            state_ver=self._state_ver,
                            ts_us=_wall_us(),
                        ),
                    )
                )
                own_head = self._owner_head(acc, hello.strategy_id)
                conn.send_frame(
                    encode_envelope(
                        t=gw_const.MSG_REPLAY_DONE,
                        ts_us=_wall_us(),
                        codec=neg_codec,
                        acc=acc,
                        seq=head,
                        p=w.ReplayDoneP(owner_head=own_head),
                    )
                )
            conn.live = True
            await writer.drain()

            # 4) Main RPC / heartbeat loop
            while not conn.closed:
                raw = await self._read_one_frame(reader, decoder, pending)
                if raw is None:
                    break
                req_env, _ = decode_envelope(raw, strict_inbound=True)
                if req_env.t == gw_const.MSG_HB:
                    continue
                if req_env.t == gw_const.MSG_RPC_REQ and req_env.id is not None and req_env.m is not None:
                    self._handle_rpc(conn, req_env.id, req_env.m, req_env.p)
                    await writer.drain()
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            if conn is not None:
                conn.closed = True
                conn.live = False
                if conn in self._conns:
                    self._conns.remove(conn)
            if not writer.is_closing():
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()

    async def _read_one_frame(
        self,
        reader: asyncio.StreamReader,
        decoder: FrameDecoder,
        pending: list[bytes],
    ) -> bytes | None:
        if pending:
            return pending.pop(0)
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                return None
            frames = decoder.feed(chunk)
            if frames:
                if len(frames) > 1:
                    pending.extend(frames[1:])
                return frames[0]

    def _decode_params(self, conn: _ClientConn, raw: Any, typ: type[Any]) -> Any:
        assert isinstance(raw, msgspec.Raw)
        if conn.codec == CODEC_MSGPACK:
            return msgspec.msgpack.decode(raw, type=typ)
        return msgspec.json.decode(raw, type=typ)

    def _send_rpc_ok(self, conn: _ClientConn, rid: int, payload: Any) -> None:
        frame = encode_envelope(t=gw_const.MSG_RPC_RESP, ts_us=_wall_us(), codec=conn.codec, id=rid, p=payload)
        conn.send_frame(frame)

    def _send_rpc_err(self, conn: _ClientConn, rid: int, code: str, msg: str) -> None:
        frame = encode_envelope(
            t=gw_const.MSG_RPC_RESP,
            ts_us=_wall_us(),
            codec=conn.codec,
            id=rid,
            e=ErrorBody(code=code, msg=msg),
        )
        conn.send_frame(frame)

    def _handle_rpc(self, conn: _ClientConn, rid: int, method: str, raw_p: Any) -> None:
        if method == "place_order":
            self.place_rpc_count += 1
            params: w.PlaceOrderParams = self._decode_params(conn, raw_p, w.PlaceOrderParams)
            if self.next_place_error is not None:
                code, msg = self.next_place_error
                self.next_place_error = None
                self._send_rpc_err(conn, rid, code, msg)
                return
            self._handle_place_order(conn, rid, params)
            return

        if method == "cancel_order":
            self.cancel_rpc_count += 1
            cparams: w.CancelOrderParams = self._decode_params(conn, raw_p, w.CancelOrderParams)
            self.cancel_order_calls.append(cparams)
            self._handle_cancel_order(conn, rid, cparams)
            return

        if method == "query_orders":
            qop: w.QueryOrdersParams = self._decode_params(conn, raw_p, w.QueryOrdersParams)
            self.query_orders_calls.append(qop)
            rows = [
                o
                for o in self.orders.values()
                if (qop.account_id is None or o.account_id == qop.account_id)
                and (qop.strategy_id is None or o.strategy_id == qop.strategy_id)
            ]
            rows.sort(key=lambda o: o.order_uid)
            sliced = rows[qop.offset : qop.offset + qop.limit]
            self._send_rpc_ok(conn, rid, w.QueryOrdersResultDTO(orders=sliced))
            return

        if method == "query_trades":
            qtp: w.QueryTradesParams = self._decode_params(conn, raw_p, w.QueryTradesParams)
            self.query_trades_calls.append(qtp)
            trows = [
                t
                for t in self.trades
                if (qtp.account_id is None or t.account_id == qtp.account_id)
                and (qtp.strategy_id is None or t.strategy_id == qtp.strategy_id)
            ]
            sliced_t = trows[qtp.offset : qtp.offset + qtp.limit]
            self._send_rpc_ok(conn, rid, w.QueryTradesResultDTO(trades=sliced_t))
            return

        if method == "read_events":
            rep: w.ReadEventsParams = self._decode_params(conn, raw_p, w.ReadEventsParams)
            recs: list[w.EventRecordDTO] = []
            for ev in self.events.get(rep.account_id, []):
                if ev.seq > rep.after_seq:
                    recs.append(
                        w.EventRecordDTO(
                            account_id=rep.account_id,
                            seq=ev.seq,
                            pseq=max(ev.seq - 1, 0),
                            own=ev.own,
                            type=ev.event_type,  # type: ignore[arg-type]
                            ts_us=ev.ts_us,
                            payload=msgspec.Raw(msgspec.json.encode(ev.payload)),
                        )
                    )
            self._send_rpc_ok(conn, rid, w.ReadEventsResultDTO(events=recs[: rep.limit]))
            return

        if method == "get_asset":
            gap: w.GetAssetParams = self._decode_params(conn, raw_p, w.GetAssetParams)
            cash = self.cash_e4.get(gap.account_id, 0)
            self._send_rpc_ok(
                conn,
                rid,
                w.GetAssetResultDTO(
                    account_type=gw_enums.AccountType.STOCK,
                    stock=gw_models.StockAsset(
                        account_id=gap.account_id,
                        account_type="STOCK",
                        total_asset_e4=cash,
                        available_cash_e4=cash,
                        frozen_cash_e4=0,
                        market_value_e4=0,
                        obs_us=_wall_us(),
                    ),
                ),
            )
            return

        if method == "get_positions":
            gpp: w.GetPositionsParams = self._decode_params(conn, raw_p, w.GetPositionsParams)
            pos_list = [
                gw_models.Position(
                    account_id=gpp.account_id,
                    symbol=sym,
                    total_qty=qty,
                    available_qty=qty,
                    yesterday_qty=qty,
                    today_qty=0,
                    cost_price_e4=100_000,
                    obs_us=_wall_us(),
                )
                for sym, qty in sorted(self.positions.get(gpp.account_id, {}).items())
                if qty > 0
            ]
            self._send_rpc_ok(conn, rid, w.GetPositionsResultDTO(positions=pos_list))
            return

        if method == "get_debts":
            self._send_rpc_ok(conn, rid, w.GetDebtsResultDTO(debts=[]))
            return

        if method == "get_trading_dates":
            tdp: w.GetTradingDatesParams = self._decode_params(conn, raw_p, w.GetTradingDatesParams)
            self.trading_dates_calls.append(tdp)
            days = [d for d in self.calendar_days if tdp.start_date <= d <= tdp.end_date]
            self._send_rpc_ok(conn, rid, w.GetTradingDatesResultDTO(dates=days))
            return

        if method == "get_instrument_detail":
            idp: w.GetInstrumentDetailParams = self._decode_params(conn, raw_p, w.GetInstrumentDetailParams)
            self._send_rpc_ok(
                conn,
                rid,
                w.GetInstrumentDetailResultDTO(
                    detail=w.NbInstrumentDetail(
                        symbol=idp.symbol,
                        exchange="SH",
                        name="TEST",
                        instrument_class="MAIN",
                        price_tick_e4=100,
                        up_limit_e4=110_000,
                        down_limit_e4=90_000,
                        suspended=False,
                    )
                ),
            )
            return

        if method == "subscribe_quotes":
            sqp: w.SubscribeQuotesParams = self._decode_params(conn, raw_p, w.SubscribeQuotesParams)
            newly = [s for s in sqp.symbols if s not in conn.subscribed_symbols]
            conn.subscribed_symbols.update(sqp.symbols)
            self._send_rpc_ok(
                conn,
                rid,
                w.SubscribeQuotesResultDTO(subscribed=list(sqp.symbols), newly_subscribed=newly, failed={}),
            )
            return

        if method == "unsubscribe_quotes":
            uqp: w.UnsubscribeQuotesParams = self._decode_params(conn, raw_p, w.UnsubscribeQuotesParams)
            for s in uqp.symbols:
                conn.subscribed_symbols.discard(s)
            self._send_rpc_ok(conn, rid, w.UnsubscribeQuotesResultDTO(unsubscribed=list(uqp.symbols)))
            return

        if method == "get_snapshot":
            snp: w.GetSnapshotParams = self._decode_params(conn, raw_p, w.GetSnapshotParams)
            now_us = _wall_us()
            entries = {
                sym: w.SnapshotEntryDTO(
                    q=gw_models.QuoteSnapshot(
                        symbol=sym,
                        level="LEVEL_1",
                        exch_ts_ms=now_us // 1000,
                        recv_us=now_us,
                        last_e4=100_000,
                        bid_px_e4=[100_000],
                        bid_vol=[1000],
                        ask_px_e4=[100_100],
                        ask_vol=[1000],
                        stale=False,
                    ),
                    age_ms=10,
                    stale=False,
                )
                for sym in snp.symbols
            }
            self._send_rpc_ok(conn, rid, w.GetSnapshotResultDTO(entries=entries))
            return

        if method == "get_market_data":
            mdp: w.GetMarketDataParams = self._decode_params(conn, raw_p, w.GetMarketDataParams)
            self.market_data_calls.append(mdp)
            self._handle_get_market_data(conn, rid, mdp)
            return

        self._send_rpc_err(conn, rid, gw_const.E_METHOD_NOT_FOUND, f"unknown method {method}")

    def _handle_place_order(self, conn: _ClientConn, rid: int, params: w.PlaceOrderParams) -> None:
        key = (params.account_id, params.client_order_id)
        if key in self.orders_by_cid:
            existing = self.orders[self.orders_by_cid[key]]
            self._send_rpc_ok(conn, rid, w.PlaceOrderResultDTO(order=existing, ack_seq=None, duplicate=True))
            return

        self._order_uid += 1
        uid = self._order_uid
        broker_oid = self.next_broker_order_id if self.next_broker_order_id is not None else f"{1_082_356 + uid}"
        self.next_broker_order_id = None
        now_us = _wall_us()
        qty = params.qty or 0
        px = params.price_e4 or 100_000
        side = gw_enums.Side.BUY if params.biz is gw_enums.OrderBiz.BUY else gw_enums.Side.SELL
        risk_cls = gw_enums.RiskClass.OPEN_LONG if side is gw_enums.Side.BUY else gw_enums.RiskClass.CLOSE_LONG
        accepted = gw_models.OrderSnapshot(
            order_uid=uid,
            version=1,
            strategy_id=conn.strategy_id,
            client_order_id=params.client_order_id,
            account_id=params.account_id,
            account_type=gw_enums.AccountType.STOCK,
            symbol=params.symbol or SYM,
            exchange="SH",
            biz=params.biz,
            risk_class=risk_cls,
            side=side,
            price_type=params.price_type,
            price_e4=px,
            qty=qty,
            state=gw_enums.OrderState.ACCEPTED,
            state_source=gw_enums.StateSource.BROKER,
            cancel_state=gw_enums.CancelState.NONE,
            filled_qty=0,
            filled_amount_e4=0,
            broker_tag=f"TAG{uid:08d}",
            broker_order_id=broker_oid,
            created_us=now_us,
            updated_us=now_us,
        )
        self.orders[uid] = accepted
        self.orders_by_cid[key] = uid
        ev_acc = self.append_event(params.account_id, event_type="order_update", own=conn.strategy_id, payload=accepted)
        self._send_rpc_ok(conn, rid, w.PlaceOrderResultDTO(order=accepted, ack_seq=ev_acc.seq, duplicate=False))

        if self.auto_fill:
            self._trade_uid += 1
            amt = px * qty
            tr = gw_models.TradeReport(
                trade_uid=self._trade_uid,
                order_uid=uid,
                strategy_id=conn.strategy_id,
                client_order_id=params.client_order_id,
                account_id=params.account_id,
                symbol=accepted.symbol,
                exchange="SH",
                trading_day=DAY,
                side=side,
                biz=params.biz,
                price_e4=px,
                qty=qty,
                amount_e4=amt,
                commission_e4=5 * E4,
                broker_trade_id=f"BT-{self._trade_uid}",
                broker_order_id=broker_oid,
                source="BROKER",
                recv_us=_wall_us(),
            )
            self.trades.append(tr)
            filled = msgspec.structs.replace(
                accepted,
                version=2,
                state=gw_enums.OrderState.FILLED,
                filled_qty=qty,
                filled_amount_e4=amt,
                avg_price_e4=px,
                updated_us=_wall_us(),
            )
            self.orders[uid] = filled
            if side is gw_enums.Side.BUY:
                self.cash_e4[params.account_id] = self.cash_e4.get(params.account_id, 0) - amt - 5 * E4
                pos = self.positions.setdefault(params.account_id, {})
                pos[accepted.symbol] = pos.get(accepted.symbol, 0) + qty
            else:
                self.cash_e4[params.account_id] = self.cash_e4.get(params.account_id, 0) + amt - 5 * E4
                pos = self.positions.setdefault(params.account_id, {})
                pos[accepted.symbol] = max(0, pos.get(accepted.symbol, 0) - qty)
            self.append_event(params.account_id, event_type="trade", own=conn.strategy_id, payload=tr)
            self.append_event(params.account_id, event_type="order_update", own=conn.strategy_id, payload=filled)

    def _handle_cancel_order(self, conn: _ClientConn, rid: int, params: w.CancelOrderParams) -> None:
        uid = params.order_uid
        if uid is None and params.client_order_id is not None:
            uid = self.orders_by_cid.get((params.account_id, params.client_order_id))
        if uid is None or uid not in self.orders:
            self._send_rpc_err(conn, rid, gw_const.E_ORDER_NOT_FOUND, "order not found")
            return
        self._cancel_uid += 1
        orig = self.orders[uid]
        canceled = msgspec.structs.replace(
            orig,
            version=orig.version + 1,
            state=gw_enums.OrderState.CANCELLED,
            state_source=gw_enums.StateSource.BROKER,
            cancel_state=gw_enums.CancelState.DONE,
            updated_us=_wall_us(),
        )
        self.orders[uid] = canceled
        ev = self.append_event(params.account_id, event_type="order_update", own=conn.strategy_id, payload=canceled)
        self._send_rpc_ok(
            conn,
            rid,
            w.CancelOrderResultDTO(
                cancel_uid=self._cancel_uid,
                order=canceled,
                cancel_state=gw_enums.CancelState.DONE,
                ack_seq=ev.seq,
            ),
        )

    def _handle_get_market_data(self, conn: _ClientConn, rid: int, params: w.GetMarketDataParams) -> None:
        lo_day = params.start_time[:8]
        hi_day = params.end_time[:8]
        days = [d for d in self.calendar_days if lo_day <= d <= hi_day]
        # Scale prices slightly for front_ratio so the test can distinguish adjusted vs unadjusted rows.
        adj_factor = 0.9 if params.dividend_type == "front_ratio" else 1.0
        tables: dict[str, w.NbMarketTable] = {}
        cols = ["time", "open", "high", "low", "close", "volume", "amount"]
        for sym in params.symbols:
            rows: list[list[Any]] = []
            idx: list[int] = []
            for d_str in days:
                yr, mo, dy = int(d_str[:4]), int(d_str[4:6]), int(d_str[6:8])
                if params.period == "1d":
                    ts_ms = int(datetime(yr, mo, dy, 0, 0, 0, tzinfo=CN_TZ).timestamp() * 1000)
                    px = round(10.0 * adj_factor, 4)
                    idx.append(ts_ms)
                    rows.append([ts_ms, px, px + 0.5, px - 0.5, px + 0.2, 1000, px * 1000])
                elif params.period == "1m":
                    # Emit canonical end-stamped minute bar 09:31 (window 09:30..09:31) for each day.
                    ts_ms = int(datetime(yr, mo, dy, 9, 31, 0, tzinfo=CN_TZ).timestamp() * 1000)
                    px = round(10.0 * adj_factor, 4)
                    idx.append(ts_ms)
                    rows.append([ts_ms, px, px + 0.1, px - 0.1, px + 0.05, 500, px * 500])
            tables[sym] = w.NbMarketTable(columns=cols, index=idx, rows=rows)
        self._send_rpc_ok(conn, rid, w.NbMarketData(data=tables))


# ---------------------------------------------------------------------------
# Helpers for qp_exec test setup
# ---------------------------------------------------------------------------


def _seed_strategy_and_book(j: Journal, account_id: str, cap_e4: int = 500_000 * E4) -> None:
    with j.transaction() as uow:
        orders.register_actor(uow, account_id)
        streams.init_domain(uow, account_id, observe_all=False, epoch=EPOCH_1)
        strategies.ensure_strategy(uow, "s1")
        ph = strategies.put_blob(uow, "PARAMS", "{}")
        bh = strategies.put_blob(
            uow,
            "BOOK_CONFIG",
            f'{{"book":"main","routes":[{{"account_id":"{account_id}","allocation_e4":{cap_e4}}}]}}',
        )
        strategies.register_generation(uow, "s1", strategies.GenerationSpec("ep", "a" * 64, "e" * 64, ph, bh), None)
        strategies.activate_generation(uow, strategies.ActivationRequest("s1", 1, None, None, {account_id: cap_e4}))
        init_book_cash(uow, account_id, "s1", "main", cap_e4)


def _book_cfg(cap_e4: int = 500_000 * E4) -> BookConfig:
    return BookConfig(
        book="main",
        capital_e4=cap_e4,
        routes=(RouteEntry(account_id=ACC, share_e8=E8, allocation_e4=cap_e4),),
        universe=UniverseConfig(),
        enabled_biz=(OrderBiz.BUY, OrderBiz.SELL),
        exec_default=ExecProfile(name="dl", params=DirectLimitParams(price_anchor="LIMIT")),
        exec_allowed={"dl": ProfileBounds(algo="DirectLimit")},
        max_gross_e4=cap_e4,
        max_name_e4=cap_e4,
        max_daily_buy_e4=cap_e4,
        max_orders_per_min=60,
        max_open_orders=20,
        max_cancels_per_min=60,
        max_signal_age_ms=30_000,
        max_ttl_ms=120_000,
    )


def _make_runtime_cfg(tmp_path: Path) -> ExecRuntimeConfig:
    return ExecRuntimeConfig(
        env="live",
        execution_group="g1",
        db_path=tmp_path / "exec.db",
        run_dir=tmp_path / "run",
        domain=ExecDomain("qmt", GW_ID, "qpx-g1"),
        trading_day=DAY,
        fee_schedule=FEE,
        accounts=(AccountSpec(ACC, AccountType.STOCK, "E1", 500_000 * E4, (OrderBiz.BUY, OrderBiz.SELL)),),
        ctl_port=0,
        refuse_outer_job=False,
        timing=TimingConfig(pump_tick_ms=20, drain_poll_ms=20, cash_refresh_ms=5000, status_sample_ms=50),
    )


async def _sync_cash(port: QmtBrokerPort, actor: AccountActor) -> None:
    av = await port.account_view(account_id=ACC, max_age_ms=5000)
    asset = av.asset.value
    assert asset is not None
    actor.update_cash_snapshot(
        AccountCashSnapshot(
            account_type=asset.account_type,
            cash_e4=asset.cash_e4,
            frozen_cash_e4=asset.frozen_cash_e4,
            collateral_buy_available_e4=asset.collateral_buy_available_e4,
            obs_us=av.asset.obs_us,
            fetched_us=av.asset.fetched_us,
            freshness=av.asset.freshness,
            complete=av.asset.complete,
        )
    )


# ---------------------------------------------------------------------------
# 1. qp_exec + QmtBrokerPort + QmtMarketDataSource: place / fill / cancel / UNKNOWN / G-SDK-2
# ---------------------------------------------------------------------------


def test_qpx_exec_place_fill_cancel_unknown_and_gsdk2(tmp_path: Path) -> None:
    async def run() -> None:
        gw = _FakeGatewayServer()
        await gw.start()
        now_us = at_us(DAY, "09:35:00")
        j: Journal | None = None
        port: QmtBrokerPort | None = None
        qpd: QmtMarketDataSource | None = None
        try:
            qpd = QmtMarketDataSource(
                QmtDataConfig(url=gw.url, identity="qpd-g1", secret=TEST_KEY, gateway_id=GW_ID, accounts=(ACC,)),
                now_us=lambda: at_us(ANCHOR_DAY, "15:00:00"),
            )
            ref = RefCache(qpd)
            await ref.ensure_instruments([SYM])
            await ref.subscribe([SYM])
            await _wait_until(lambda: gw.active_conns("qpd-g1"), "qpd live")

            db = tmp_path / "exec.db"
            ident = JournalIdentity(ExecDomain("qmt", GW_ID, "qpx-g1"))
            initialize_database(db, ident, DAY)
            j = Journal.open(db, ident, clock=lambda: now_us)
            _seed_strategy_and_book(j, ACC)

            port = QmtBrokerPort(
                QmtBrokerConfig(
                    url=gw.url,
                    identity="qpx-g1",
                    secret=TEST_KEY,
                    gateway_id=GW_ID,
                    seq_store_path=str(tmp_path / "qpx.seq.json"),
                    boot_seq=j.boot_seq,
                    seq_flush_interval_ms=20,
                )
            )
            actor = AccountActor(
                ActorConfig(ACC, AccountType.STOCK, "E1", DAY, FEE),
                ActorDeps(j, port, ref, lambda: now_us, lambda sid: "cg:s1" if sid == "s1" else None),
            )
            await port.open(actor, [ACC], "EARLIEST")
            await _wait_until(lambda: actor.state == "READY", "actor READY after real Gateway handshake")

            caps = port.caps(ACC)
            assert caps.session_bound_send == "VERIFIED"
            assert caps.auth_metadata_before_replay == "VERIFIED"

            # Push live quote from Fake Gateway -> QmtMarketDataSource -> RefCache
            gw.push_quote(
                gw_models.QuoteSnapshot(
                    symbol=SYM,
                    level="LEVEL_1",
                    exch_ts_ms=now_us // 1000,
                    recv_us=now_us,
                    last_e4=100_000,
                    bid_px_e4=[100_000],
                    bid_vol=[1000],
                    ask_px_e4=[100_100],
                    ask_vol=[1000],
                    stale=False,
                )
            )
            await _wait_until(lambda: ref.get_quote(SYM)[0] is not None, "live quote in RefCache")
            q0 = ref.get_quote(SYM)[0]
            meta = ref.get_meta(SYM)
            assert q0 is not None and meta is not None

            await _sync_cash(port, actor)
            book = _book_cfg()

            # --- (a) Place + Fill via AccountRouter -> AccountActor -> QmtBrokerPort -> GatewayClient
            t1 = StrategyTarget(
                strategy_id="s1",
                book="main",
                generation=1,
                target_id=1,
                mode="FULL",
                legs=(TargetLeg(symbol=SYM, qty=200, limit_px_e4=100_000),),
                asof_us=now_us,
                ttl_ms=60_000,
            )
            routed = AccountRouter.route(
                t1,
                LedgerView(
                    account_caps={ACC: port.caps(ACC)},
                    account_gate_open={ACC: True},
                    expected_conn_gen="cg:s1",
                    active_generation=1,
                ),
                RefView(metas={SYM: meta}, quotes={SYM: q0}, healthy=True, ref_gen=ref.ref_gen),
                book,
                RouteOptions(now_us=now_us, conn_gen="cg:s1", abs_deadline_us=now_us + 60_000_000),
            )
            assert routed.accepted and len(routed.routed_legs) == 1
            res1 = await actor.submit_target_batch(
                AccountTargetBatch(
                    strategy_id="s1",
                    book_id="main",
                    generation=1,
                    target_id=1,
                    conn_gen="cg:s1",
                    asof_us=now_us,
                    ttl_ms=60_000,
                    abs_deadline_us=now_us + 60_000_000,
                    allocation_e4=500_000 * E4,
                    profile=book.exec_default,
                    legs=(AccountTargetLeg(SYM, 200, limit_px_e4=100_000),),
                )
            )
            assert res1.status == "FAST_PATH_SENT"
            await _wait_until(
                lambda: get_book_position(j.conn, ACC, "s1", "main", SYM).total_qty == 200,
                "fill applied to qp_exec book ledger",
            )
            assert get_book_cash(j.conn, ACC, "s1", "main").settled_cash_e4 < 500_000 * E4
            wm_after_fill = streams.get_watermark(j.conn, j.domain, ACC)
            assert wm_after_fill is not None and wm_after_fill.verified_seq >= 3

            # --- (b) Place resting order with zero-padded numeric exchange sysid ("0012345" != gateway uid 102)
            #         + Cancel via supersede -> P1 CancelScheduler -> cancel_order RPC by native client_order_id
            gw.auto_fill = False
            gw.next_broker_order_id = "0012345"
            res2 = await actor.submit_target_batch(
                AccountTargetBatch(
                    strategy_id="s1",
                    book_id="main",
                    generation=1,
                    target_id=2,
                    conn_gen="cg:s1",
                    asof_us=now_us,
                    ttl_ms=60_000,
                    abs_deadline_us=now_us + 60_000_000,
                    allocation_e4=500_000 * E4,
                    profile=book.exec_default,
                    legs=(AccountTargetLeg(SYM, 400, limit_px_e4=100_000),),
                )
            )
            assert res2.status == "FAST_PATH_SENT" and len(res2.local_order_ids) == 1
            oid_resting = res2.local_order_ids[0]
            resting_row = orders.get_outbound(j.conn, oid_resting)
            assert resting_row is not None and resting_row.gateway_order_uid == "0012345"
            # Supersede target triggers P1 cleanup enqueue
            sup = await actor.submit_target_batch(
                AccountTargetBatch(
                    strategy_id="s1",
                    book_id="main",
                    generation=1,
                    target_id=3,
                    conn_gen="cg:s1",
                    asof_us=now_us,
                    ttl_ms=60_000,
                    abs_deadline_us=now_us + 60_000_000,
                    allocation_e4=500_000 * E4,
                    profile=book.exec_default,
                    legs=(AccountTargetLeg(SYM, 200, limit_px_e4=100_000),),
                )
            )
            assert sup.status == "SUPERSEDING"
            cancel_res = await actor.process_next_cancel()
            assert cancel_res is not None and cancel_res.startswith("ACK:")
            assert gw.cancel_rpc_count == 1
            assert gw.cancel_order_calls[-1].order_uid is None
            assert gw.cancel_order_calls[-1].client_order_id == res2.cids[0]
            await _wait_until(
                lambda: (row := orders.get_outbound(j.conn, oid_resting)) is not None and row.is_closed == 1,
                "canceled order closed in journal",
            )
            row_canceled = orders.get_outbound(j.conn, oid_resting)
            assert row_canceled is not None and row_canceled.gateway_state == OrderState.CANCELLED.value

            # --- (c) G-SDK-2: cross-generation stale SessionToken rejected synchronously before any wire RPC
            stale_tok = port.current_session(require_live=True)
            assert stale_tok is not None
            prev_place_count = gw.place_rpc_count
            await gw.drop_sessions(strategy_id="qpx-g1")
            await _wait_until(
                lambda: (cur := port.current_session(require_live=True)) is not None
                and cur.conn_instance != stale_tok.conn_instance,
                "qpx reconnect to new generation",
            )
            await _wait_until(lambda: actor.state == "READY", "actor READY after same-epoch reconnect")

            stale_out = await port.place(
                OrderRequest(
                    cid="20260401:1:999999",
                    account_id=ACC,
                    biz=OrderBiz.BUY,
                    symbol=SYM,
                    qty=100,
                    price_type=PriceType.LIMIT,
                    price_e4=100_000,
                ),
                session=stale_tok,
            )
            assert isinstance(stale_out, NotSent) and stale_out.code == "E_SESSION_MISMATCH"
            assert gw.place_rpc_count == prev_place_count

            # --- (d) UNKNOWN outcome (E_AGENT_OFFLINE) -> MANUAL_HOLD barrier + FROZEN + reserve/lock retained
            # Push a fresh quote to keep RefCache healthy after reconnect
            gw.push_quote(
                gw_models.QuoteSnapshot(
                    symbol=SYM,
                    level="LEVEL_1",
                    exch_ts_ms=now_us // 1000,
                    recv_us=now_us,
                    last_e4=100_000,
                    bid_px_e4=[100_000],
                    bid_vol=[1000],
                    ask_px_e4=[100_100],
                    ask_vol=[1000],
                    stale=False,
                )
            )
            await _wait_until(lambda: ref.healthy, "RefCache healthy after reconnect")
            gw.next_place_error = (gw_const.E_AGENT_OFFLINE, "agent offline in flight")
            unk = await actor.submit_target_batch(
                AccountTargetBatch(
                    strategy_id="s1",
                    book_id="main",
                    generation=1,
                    target_id=4,
                    conn_gen="cg:s1",
                    asof_us=now_us,
                    ttl_ms=60_000,
                    abs_deadline_us=now_us + 60_000_000,
                    allocation_e4=500_000 * E4,
                    profile=book.exec_default,
                    legs=(AccountTargetLeg(SYM, 300, limit_px_e4=100_000),),
                )
            )
            assert unk.status == "UNKNOWN"
            assert actor.state == "FROZEN"
            assert not orders.account_gate(j.conn, ACC).open
            open_b = barriers.open_barriers(j.conn, ACC)
            assert any(b.reason == "unknown_order" and b.state == "MANUAL_HOLD" for b in open_b)
            # Reservation and direction lock MUST remain held
            lock_cnt = j.conn.execute(
                "SELECT COUNT(*) FROM symbol_direction_locks WHERE symbol = ?", (SYM,)
            ).fetchone()
            assert lock_cnt == (1,)
        finally:
            if port is not None:
                await port.close()
            if qpd is not None:
                await qpd.close()
            if j is not None:
                j.close()
            await gw.stop()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 2. Disconnect + SERVER_RESYNC + qp-exec restart segment alignment
# ---------------------------------------------------------------------------


def test_qpx_disconnect_server_resync_and_exec_restart_segment_alignment(tmp_path: Path) -> None:
    async def run() -> None:
        gw = _FakeGatewayServer(seq_epoch=EPOCH_1)
        await gw.start()
        now_us = at_us(DAY, "09:40:00")
        seq_file = tmp_path / "qpx.seq.json"
        rt_cfg = _make_runtime_cfg(tmp_path)
        initialize_database(rt_cfg.db_path, JournalIdentity(rt_cfg.domain), DAY)

        qpd1 = QmtMarketDataSource(
            QmtDataConfig(url=gw.url, identity="qpd-g1", secret=TEST_KEY, gateway_id=GW_ID, accounts=(ACC,)),
            now_us=lambda: at_us(ANCHOR_DAY, "15:00:00"),
        )
        qpd2 = QmtMarketDataSource(
            QmtDataConfig(url=gw.url, identity="qpd-g1", secret=TEST_KEY, gateway_id=GW_ID, accounts=(ACC,)),
            now_us=lambda: at_us(ANCHOR_DAY, "15:00:00"),
        )
        rt1: ExecRuntime | None = None
        rt2: ExecRuntime | None = None
        j_fail: Journal | None = None
        unseeded_port: QmtBrokerPort | None = None
        try:
            # --- Run 1: boot_seq=1, initial events on segment 0
            def make_broker(boot_seq: int) -> QmtBrokerPort:
                return QmtBrokerPort(
                    QmtBrokerConfig(
                        url=gw.url,
                        identity="qpx-g1",
                        secret=TEST_KEY,
                        gateway_id=GW_ID,
                        seq_store_path=str(seq_file),
                        boot_seq=boot_seq,
                        seq_flush_interval_ms=20,
                    )
                )

            rt1 = ExecRuntime(
                rt_cfg,
                RuntimePorts(reference=qpd1, broker_factory=make_broker, broker_start="EARLIEST"),
                clock=lambda: now_us,
            )
            await rt1.start()
            actor1 = rt1.c.hosts[ACC].actor
            await _wait_until(lambda: actor1.state == "READY", "Run 1 actor READY")

            # Push two events on epoch 1 (segment 0, seq=1..2)
            def _own_snap(uid: int, ver: int, state: gw_enums.OrderState) -> gw_models.OrderSnapshot:
                return gw_models.OrderSnapshot(
                    order_uid=uid,
                    version=ver,
                    strategy_id="qpx-g1",
                    client_order_id=f"20260401:1:{uid:06d}",
                    account_id=ACC,
                    account_type=gw_enums.AccountType.STOCK,
                    symbol=SYM,
                    exchange="SH",
                    biz=gw_enums.OrderBiz.BUY,
                    risk_class=gw_enums.RiskClass.OPEN_LONG,
                    side=gw_enums.Side.BUY,
                    price_type=gw_enums.PriceType.LIMIT,
                    price_e4=100_000,
                    qty=100,
                    state=state,
                    state_source=gw_enums.StateSource.BROKER,
                    cancel_state=gw_enums.CancelState.NONE,
                    filled_qty=100 if state is gw_enums.OrderState.FILLED else 0,
                    filled_amount_e4=10_000_000 if state is gw_enums.OrderState.FILLED else 0,
                    broker_tag=f"TAG{uid:08d}",
                    broker_order_id=f"BRK-{uid}",
                    created_us=now_us,
                    updated_us=now_us,
                )

            gw.append_event(
                ACC, event_type="order_update", own="qpx-g1", payload=_own_snap(1, 1, gw_enums.OrderState.ACCEPTED)
            )
            gw.append_event(
                ACC, event_type="order_update", own="qpx-g1", payload=_own_snap(1, 2, gw_enums.OrderState.FILLED)
            )
            await _wait_until(
                lambda: (wm := streams.get_watermark(rt1.journal.conn, rt1.journal.domain, ACC)) is not None
                and wm.verified_seq == 2,
                "segment 0 verified_seq == 2",
            )
            await _wait_until(lambda: seq_file.exists(), "seq_store written before resync")

            # --- Disconnect + Reconnect with SERVER_RESYNC (epoch reset EPOCH_1 -> EPOCH_2, next_seq=1)
            await gw.rotate_epoch(EPOCH_2)
            await _wait_until(
                lambda: (wm := streams.get_watermark(rt1.journal.conn, rt1.journal.domain, ACC)) is not None
                and wm.segment == 1,
                "SERVER_RESYNC opened segment 1 watermark",
            )
            wm_resync = streams.get_watermark(rt1.journal.conn, rt1.journal.domain, ACC)
            assert wm_resync is not None
            assert (wm_resync.segment, wm_resync.epoch, wm_resync.resync_next_seq, wm_resync.verified_seq) == (
                1,
                EPOCH_2,
                1,
                0,
            )
            resync_barriers = [
                b for b in barriers.open_barriers(rt1.journal.conn, ACC) if b.reason == "SERVER_RESYNC"
            ]
            assert len(resync_barriers) == 1
            resync_b = resync_barriers[0]
            assert resync_b.state == "MANUAL_HOLD" and resync_b.segment == 1
            assert not orders.account_gate(rt1.journal.conn, ACC).open

            # Wait for LIVE session on EPOCH_2 so operator can close the SERVER_RESYNC barrier
            await _wait_until(
                lambda: rt1.broker.current_session(require_live=True) is not None
                and actor1.readiness.value == "READY",
                "LIVE session + READY after SERVER_RESYNC",
            )
            sess1 = rt1.broker.current_session(require_live=True)
            assert sess1 is not None
            live_view = barriers.LiveView(
                session_gen=sess1.session_gen,
                conn_instance=sess1.conn_instance,
                readiness="READY",
                gate_state_ver=1,
            )
            baseline = barriers.capture_baseline(rt1.journal.conn, resync_b.barrier_id, live_view)
            with rt1.journal.transaction() as uow:
                close_out = barriers.barrier_close(
                    uow,
                    barriers.ManualCloseRequest(
                        barrier_id=resync_b.barrier_id,
                        expected_state_ver=resync_b.state_ver,
                        baseline=baseline,
                        live=live_view,
                        evidence=barriers.ManualEvidence(
                            baseline_id="mb-resync-1",
                            t_e=now_us,
                            p_e=0,
                            evidence_sha256="a" * 64,
                            evidence_ref="resync-check.json",
                            operator="op",
                        ),
                    ),
                )
            assert close_out.verified and orders.account_gate(rt1.journal.conn, ACC).open

            # Process two events on segment 1 (EPOCH_2, seq=1..2)
            gw.append_event(
                ACC, event_type="order_update", own="qpx-g1", payload=_own_snap(2, 1, gw_enums.OrderState.ACCEPTED)
            )
            gw.append_event(
                ACC, event_type="order_update", own="qpx-g1", payload=_own_snap(2, 2, gw_enums.OrderState.FILLED)
            )
            await _wait_until(
                lambda: (wm := streams.get_watermark(rt1.journal.conn, rt1.journal.domain, ACC)) is not None
                and wm.segment == 1
                and wm.verified_seq == 2,
                "segment 1 verified_seq == 2",
            )

            # Cleanly shut down Run 1 (drains via scan_orders/scan_trades, closes broker & flushes seq_store)
            rt1.journal.shutdown(WriteRequest("sd-run1", "shutdown", "GLOBAL", {"reason": "eod"}))
            rt1._start_drain(rt1.shutdown_attempt())
            await asyncio.wait_for(rt1.wait_stopped(), timeout=10.0)
            rt1 = None
            await qpd1.close()

            # Append seq=3 while qp-exec is offline
            gw.append_event(
                ACC, event_type="order_update", own="qpx-g1", payload=_own_snap(3, 1, gw_enums.OrderState.FILLED)
            )

            # --- Run 2: qp-exec restarts (boot_seq=2) on SAME exec.db + SAME seq_store.json
            rt2 = ExecRuntime(
                rt_cfg,
                RuntimePorts(reference=qpd2, broker_factory=make_broker, broker_start="STORED"),
                clock=lambda: now_us,
            )
            await rt2.start()
            assert rt2.journal.boot_seq == 2
            actor2 = rt2.c.hosts[ACC].actor
            await _wait_until(
                lambda: rt2.broker.current_session(require_live=True) is not None
                and (wm := streams.get_watermark(rt2.journal.conn, rt2.journal.domain, ACC)) is not None
                and wm.verified_seq == 3,
                "Run 2 replay completed and watermark advanced to 3 on segment 1",
            )

            # Verify zero spurious reconnect_gap barriers and trusted_origin == 1 on segment 1
            assert barriers.open_barriers(rt2.journal.conn, ACC) == []
            mark_rows = rt2.journal.conn.execute(
                "SELECT segment, broker_session_gen, trusted_origin, start_cursor_seq, cursor_seq"
                " FROM replay_done_marks WHERE broker_session_gen LIKE '2:%'"
            ).fetchall()
            assert mark_rows == [(1, "2:1", 1, 2, 3)]
            wm_run2 = streams.get_watermark(rt2.journal.conn, rt2.journal.domain, ACC)
            assert wm_run2 is not None and wm_run2.segment == 1 and wm_run2.verified_seq == 3

            # Release the persisted SHUTDOWN pause from Run 1 -> gate opens & actor enters READY
            sd_pauses = [p for p in pauses.list_active(rt2.journal.conn) if p.kind == "SHUTDOWN"]
            assert len(sd_pauses) == 1
            rt2.journal.resume(
                WriteRequest("res-sd-1", "resume", "GLOBAL", {"reason": "restart"}),
                sd_pauses[0].pause_id,
                sd_pauses[0].pause_ver,
                "SHUTDOWN",
            )
            assert orders.account_gate(rt2.journal.conn, ACC).open

            # Live event seq=4 after restart continues advancing segment 1 watermark and refreshes READY
            gw.append_event(
                ACC, event_type="order_update", own="qpx-g1", payload=_own_snap(4, 1, gw_enums.OrderState.FILLED)
            )
            await _wait_until(
                lambda: (wm := streams.get_watermark(rt2.journal.conn, rt2.journal.domain, ACC)) is not None
                and wm.verified_seq == 4
                and actor2.state == "READY",
                "post-restart live event advances segment 1 watermark to 4 and actor READY",
            )

            rt2.journal.shutdown(WriteRequest("sd-run2", "shutdown", "GLOBAL", {"reason": "eod"}))
            rt2._start_drain(rt2.shutdown_attempt())
            await asyncio.wait_for(rt2.wait_stopped(), timeout=10.0)
            rt2 = None
            await qpd2.close()

            # --- Fail-closed verification: unseeded QmtBrokerPort (segment=0) against DB at segment=1
            # MUST still trip predicate 2 (MANUAL_HOLD reconnect_gap) rather than silently advancing.
            j_fail = Journal.open(rt_cfg.db_path, JournalIdentity(rt_cfg.domain), clock=lambda: now_us)
            unseeded_port = QmtBrokerPort(
                QmtBrokerConfig(
                    url=gw.url,
                    identity="qpx-g1",
                    secret=TEST_KEY,
                    gateway_id=GW_ID,
                    seq_store_path=str(seq_file),
                    boot_seq=j_fail.boot_seq,
                    seq_flush_interval_ms=20,
                )
            )
            qpd3 = QmtMarketDataSource(
                QmtDataConfig(url=gw.url, identity="qpd-g1", secret=TEST_KEY, gateway_id=GW_ID, accounts=(ACC,)),
                now_us=lambda: at_us(ANCHOR_DAY, "15:00:00"),
            )
            try:
                actor_fail = AccountActor(
                    ActorConfig(ACC, AccountType.STOCK, "E1", DAY, FEE),
                    ActorDeps(j_fail, unseeded_port, RefCache(qpd3), lambda: now_us, lambda _s: None),
                )
                await unseeded_port.open(actor_fail, [ACC], "STORED")
                await _wait_until(
                    lambda: any(b.reason == "reconnect_gap" for b in barriers.open_barriers(j_fail.conn, ACC)),
                    "unseeded port fails closed with reconnect_gap MANUAL_HOLD",
                )
                assert not orders.account_gate(j_fail.conn, ACC).open
                untrusted = j_fail.conn.execute(
                    "SELECT segment, trusted_origin FROM replay_done_marks WHERE broker_session_gen LIKE ?",
                    (f"{j_fail.boot_seq}:%",),
                ).fetchall()
                assert untrusted == [(0, 0)]
            finally:
                await qpd3.close()
        finally:
            if unseeded_port is not None:
                await unseeded_port.close()
            if j_fail is not None:
                j_fail.close()
            if rt1 is not None:
                await rt1.close()
            if rt2 is not None:
                await rt2.close()
            await qpd1.close()
            await qpd2.close()
            await gw.stop()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 3. qp_data (SourceRouter) + QmtMarketDataSource: chunked history, FRONT_RATIO, live quote reconnect
# ---------------------------------------------------------------------------


def test_qpd_data_router_chunked_history_adjust_and_quote_reconnect() -> None:
    async def run() -> None:
        gw = _FakeGatewayServer()
        await gw.start()
        now_us = at_us(ANCHOR_DAY, "15:00:00")
        qpd = QmtMarketDataSource(
            QmtDataConfig(
                url=gw.url,
                identity="qpd-g1",
                secret=TEST_KEY,
                gateway_id=GW_ID,
                accounts=(ACC,),
                supported_adjust_modes=frozenset({"NONE", "FRONT_RATIO"}),
            ),
            now_us=lambda: now_us,
        )
        try:
            cal = await qpd.calendar(market="CN_A")
            assert gw.trading_dates_calls[-1].market == "SH"
            assert DAY in cal.days and ANCHOR_DAY in cal.days

            router = SourceRouter(calendar=cal, clock=_ConstClock(now_us))
            reg = router.register_source(qpd, is_external=False, role="SIGNAL", make_active=True)

            # (a) HeavyGateGuard on SourceRouter enforces 31-day cap for 1m, while QmtMarketDataSource chunks
            #     ranges > 31 calendar days into multiple <= 31-day Gateway RPCs (14-digit times, fill_data=False).
            req_1m_45d = HistoryRequest(
                symbols=(SYM,),
                period="1m",
                start_us=at_us("20260401", "09:30:00"),
                end_us=at_us("20260515", "15:00:00"),
                adjust_mode="NONE",
            )
            with pytest.raises(DataSourceError, match="E_HEAVY_LIMIT"):
                await router.history(req_1m_45d, require_single_source=True)
            assert gw.market_data_calls == []

            batch_1m_chunked = await qpd.history(req_1m_45d)
            assert len(gw.market_data_calls) == 2
            for call in gw.market_data_calls:
                assert call.period == "1m"
                assert call.fill_data is False
                assert call.count == -1
                assert call.dividend_type == "none"
                assert len(call.start_time) == 14 and len(call.end_time) == 14
            assert batch_1m_chunked.adjust_mode == "NONE" and batch_1m_chunked.anchor_day is None
            starts = batch_1m_chunked.columns["bar_start_us"]
            assert len(starts) > 20 and list(starts) == sorted(starts)
            assert all(f == 1 for f in batch_1m_chunked.columns["final"])

            # Within HeavyGate's 31-day cap, SourceRouter serves 1m history cleanly.
            gw.market_data_calls.clear()
            req_1m_ok = HistoryRequest(
                symbols=(SYM,),
                period="1m",
                start_us=at_us("20260401", "09:30:00"),
                end_us=at_us("20260420", "15:00:00"),
                adjust_mode="NONE",
            )
            batch_1m_routed = await router.history(req_1m_ok, require_single_source=True)
            assert len(gw.market_data_calls) == 1
            assert len(batch_1m_routed.columns["bar_start_us"]) > 10

            # (b) 1d history with FRONT_RATIO -> 8-digit dates, dividend_type='front_ratio', anchor_day echoed
            gw.market_data_calls.clear()
            req_1d = HistoryRequest(
                symbols=(SYM,),
                period="1d",
                start_us=at_us("20260401", "09:30:00"),
                end_us=at_us("20260410", "15:00:00"),
                adjust_mode="FRONT_RATIO",
            )
            batch_1d = await router.history(req_1d, require_single_source=True)
            assert len(gw.market_data_calls) == 1
            c_1d = gw.market_data_calls[0]
            assert c_1d.period == "1d" and c_1d.dividend_type == "front_ratio" and c_1d.fill_data is False
            assert len(c_1d.start_time) == 8 and len(c_1d.end_time) == 8
            assert batch_1d.adjust_mode == "FRONT_RATIO" and batch_1d.anchor_day == ANCHOR_DAY
            # Front-adjusted price (9.0 -> 90_000) differs from unadjusted (10.0 -> 100_000)
            assert batch_1d.columns["open_e4"][0] == 90_000

            # (c) Instrument + Snapshot + Live quote push across disconnect/reconnect bumps src_gen
            meta = await qpd.instrument(symbol=SYM)
            assert meta.symbol == SYM and meta.inst_class is InstrumentClass.MAIN
            snaps = await qpd.snapshot(symbols=[SYM])
            assert len(snaps) == 1 and snaps[0].last_e4 == 100_000

            await router.subscribe_signal_quotes([SYM])
            await _wait_until(lambda: qpd.src_gen >= 1, "qpd initial LIVE src_gen")
            gen_before = qpd.src_gen

            q1_us = at_us(ANCHOR_DAY, "09:31:00")
            gw.push_quote(
                gw_models.QuoteSnapshot(
                    symbol=SYM,
                    level="LEVEL_1",
                    exch_ts_ms=q1_us // 1000,
                    recv_us=q1_us,
                    last_e4=100_500,
                    bid_px_e4=[100_500],
                    bid_vol=[1000],
                    ask_px_e4=[100_600],
                    ask_vol=[1000],
                    stale=False,
                )
            )
            await _wait_until(lambda: reg.last_recv_us == q1_us, "initial live quote ingested by SourceRouter")

            await gw.drop_sessions(strategy_id="qpd-g1")
            await _wait_until(lambda: qpd.src_gen > gen_before, "qpd reconnect bumped src_gen")
            await _wait_until(
                lambda: any(SYM in c.subscribed_symbols for c in gw.active_conns("qpd-g1")),
                "qpd re-subscribed symbol after reconnect",
            )
            q2_us = at_us(ANCHOR_DAY, "09:32:00")
            gw.push_quote(
                gw_models.QuoteSnapshot(
                    symbol=SYM,
                    level="LEVEL_1",
                    exch_ts_ms=q2_us // 1000,
                    recv_us=q2_us,
                    last_e4=100_800,
                    bid_px_e4=[100_800],
                    bid_vol=[1000],
                    ask_px_e4=[100_900],
                    ask_vol=[1000],
                    stale=False,
                )
            )
            await _wait_until(lambda: reg.last_recv_us == q2_us, "post-reconnect quote ingested by SourceRouter")
            assert reg.src_gen == qpd.src_gen and reg.reconnects >= 1
        finally:
            await qpd.close()
            await gw.stop()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 4. qp_monitor (MonitorReconciler) + QmtMonitorEventPort: observe_all privilege & unauthorized-owner capture
# ---------------------------------------------------------------------------


def test_qpm_monitor_observe_all_privilege_and_unauthorized_owner_capture(tmp_path: Path) -> None:
    async def run() -> None:
        gw = _FakeGatewayServer()
        await gw.start()
        now_us = at_us(DAY, "10:00:00")

        # (a) Server denies observe_all -> QmtMonitorEventPort.subscribe() fails closed with MonitorPrivilegeError
        gw.observe_all["qpm-g1"] = False
        denied_port = QmtMonitorEventPort(
            QmtMonitorConfig(
                url=gw.url,
                identity="qpm-g1",
                secret=TEST_KEY,
                gateway_id=GW_ID,
                exec_identity="qpx-g1",
                connect_timeout_ms=3000,
                handshake_timeout_ms=3000,
            )
        )
        seen_denied: list[Any] = []

        class _Sink:
            async def on_fact(self, fact: Any) -> None:
                seen_denied.append(fact)

        try:
            with pytest.raises(MonitorPrivilegeError):
                await denied_port.subscribe(_Sink(), [ACC], "EARLIEST")
            assert seen_denied == []
        finally:
            await denied_port.close()

        # (b) Server grants observe_all -> MonitorReconciler + ExecRuntime captures unauthorized owner & freezes gate
        gw.observe_all["qpm-g1"] = True
        rt_cfg = _make_runtime_cfg(tmp_path)
        initialize_database(rt_cfg.db_path, JournalIdentity(rt_cfg.domain), DAY)
        qpd = QmtMarketDataSource(
            QmtDataConfig(url=gw.url, identity="qpd-g1", secret=TEST_KEY, gateway_id=GW_ID, accounts=(ACC,)),
            now_us=lambda: at_us(ANCHOR_DAY, "15:00:00"),
        )
        rt = ExecRuntime(
            rt_cfg,
            RuntimePorts(
                reference=qpd,
                broker_factory=lambda boot_seq: QmtBrokerPort(
                    QmtBrokerConfig(
                        url=gw.url,
                        identity="qpx-g1",
                        secret=TEST_KEY,
                        gateway_id=GW_ID,
                        seq_store_path=str(tmp_path / "qpx.seq.json"),
                        boot_seq=boot_seq,
                    )
                ),
                broker_start="EARLIEST",
            ),
            clock=lambda: now_us,
        )
        qpm_port = QmtMonitorEventPort(
            QmtMonitorConfig(
                url=gw.url,
                identity="qpm-g1",
                secret=TEST_KEY,
                gateway_id=GW_ID,
                exec_identity="qpx-g1",
                seq_store_path=str(tmp_path / "qpm.seq.json"),
                exec_seq_store_path=str(tmp_path / "qpx.seq.json"),
                seq_flush_interval_ms=20,
            )
        )
        recon: MonitorReconciler | None = None
        try:
            await rt.start()
            await _wait_until(lambda: rt.c.hosts[ACC].actor.state == "READY", "exec runtime READY")
            assert orders.account_gate(rt.journal.conn, ACC).open

            recon = MonitorReconciler(
                config=MonitorConfig(
                    execution_group="g1",
                    accounts=(ACC,),
                    expected_exec_owner="qpx-g1",
                    expected_monitor_identity="qpm-g1",
                    trading_day=DAY,
                ),
                monitor_port=qpm_port,
                ledger=LedgerReadAdapter(rt),
                control=ExecControlAdapter(rt),
                clock=_ConstClock(now_us),
            )
            await recon.start(start="EARLIEST")
            await _wait_until(lambda: recon.session_state == "LIVE", "qpm reconciler LIVE")

            # Inject an order from an unauthorized strategy ("rogue-strat"): qpx-g1 never sees it, qpm-g1 MUST!
            rogue_order = gw_models.OrderSnapshot(
                order_uid=9001,
                version=1,
                strategy_id="rogue-strat",
                client_order_id="rogue-cid-1",
                account_id=ACC,
                account_type=gw_enums.AccountType.STOCK,
                symbol=SYM,
                exchange="SH",
                biz=gw_enums.OrderBiz.BUY,
                risk_class=gw_enums.RiskClass.OPEN_LONG,
                side=gw_enums.Side.BUY,
                price_type=gw_enums.PriceType.LIMIT,
                price_e4=100_000,
                qty=100,
                state=gw_enums.OrderState.ACCEPTED,
                state_source=gw_enums.StateSource.BROKER,
                cancel_state=gw_enums.CancelState.NONE,
                filled_qty=0,
                filled_amount_e4=0,
                broker_tag="TAG00009001",
                broker_order_id="BRK-9001",
                created_us=now_us,
                updated_us=now_us,
            )
            gw.orders[9001] = rogue_order
            gw.append_event(ACC, event_type="order_update", own="rogue-strat", payload=rogue_order)

            await _wait_until(
                lambda: any(
                    f.reason is FreezeReason.EXTERNAL_DIFF and f.evidence.kind == "UNAUTHORIZED_OWNER"
                    for f in recon.findings
                ),
                "qpm captured UNAUTHORIZED_OWNER",
            )
            # MonitorReconciler called ExecControlAdapter.freeze -> ExecRuntime froze account gate with MANUAL_HOLD
            assert not orders.account_gate(rt.journal.conn, ACC).open
            assert any(
                b.reason == "monitor_freeze" and b.state == "MANUAL_HOLD"
                for b in barriers.open_barriers(rt.journal.conn, ACC)
            )

            # Full-account scans (strategy_id=None) observe all owners (rogue + manual) and trades
            manual_order = msgspec.structs.replace(
                rogue_order,
                order_uid=9002,
                strategy_id="manual",
                client_order_id="manual-1",
                broker_order_id="BRK-9002",
            )
            gw.orders[9002] = manual_order
            gw.query_orders_calls.clear()
            gw.query_trades_calls.clear()
            scan = await qpm_port.scan_orders(account_id=ACC, trading_day=DAY, page=PageReq())
            assert len(scan.items) == 2 and gw.query_orders_calls[-1].strategy_id is None
            recon_res = await recon.reconcile_account(ACC)
            assert recon_res.status == "OK" and any(c.strategy_id is None for c in gw.query_trades_calls)

            # (c) Reconnect after privilege revocation (observe_all -> False) fails closed and stops port
            gw.observe_all["qpm-g1"] = False
            await gw.drop_sessions(strategy_id="qpm-g1")
            err = await asyncio.wait_for(qpm_port.wait_failed(), timeout=10.0)
            assert isinstance(err, MonitorPrivilegeError)
            assert recon.session_state == "CLOSED"
        finally:
            if recon is not None:
                await recon.close()
            else:
                await qpm_port.close()
            await rt.close()
            await qpd.close()
            await gw.stop()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 5. qp-data `[data] source = "qmt"`: SIGNAL session `qpd-data-g1` off the startup path
# ---------------------------------------------------------------------------


class _DataSecrets:
    def resolve(self, ref: str) -> Any:
        from qp_cli.secrets import SecretValue

        assert ref == "secret://data/qmt_signal_secret"
        return SecretValue(TEST_KEY)


def _qmt_data_cfg(tmp_path: Path, url: str) -> Any:
    from qp_cli.config import load_config, today_exchange_day

    today = today_exchange_day()
    path = tmp_path / "qp.toml"
    path.write_text(
        f"""
[platform]
env = "live"
execution_group = "g1"
home = "."
trading_day = "{today}"
[exec]
broker_id = "qmt"
gateway_id = "{GW_ID}"
identity = "qpx-g1"
monitor_identity = "qpm-g1"
broker_factory = "tests.fake:broker"
reference_factory = "tests.fake:reference"
monitor_factory = "tests.fake:monitor"
[[exec.accounts]]
account_id = "{ACC}"
entity_id = "E1"
capital_cap_e4 = 5000000000
[data]
enabled = true
source = "qmt"
symbols = ["{SYM}"]
calendar = ["{today}"]
[data.qmt]
url = "{url}"
secret = "secret://data/qmt_signal_secret"
accounts = ["{ACC}"]
""",
        encoding="utf-8",
    )
    return load_config(path)


def _live_snap() -> gw_models.QuoteSnapshot:
    now = _wall_us()
    return gw_models.QuoteSnapshot(
        symbol=SYM,
        level="LEVEL_1",
        exch_ts_ms=now // 1000,
        recv_us=now,
        last_e4=105_000,
        pre_close_e4=104_000,
        bid_px_e4=[104_900],
        bid_vol=[100],
        ask_px_e4=[105_000],
        ask_vol=[100],
        stale=False,
    )


class _DataProc:
    """One in-process `qp data run` with its stdio channel decoded into DataHealth."""

    def __init__(self, cfg: Any) -> None:
        from qp_cli.commands.data import run_data
        from qp_cli.commands.exec import DataHealth, make_data_channel

        self.stop = asyncio.Event()
        self.health = DataHealth()
        self.ready: list[Any] = []
        self._pipe = asyncio.StreamReader()
        loop = asyncio.get_running_loop()
        self._channel = loop.create_task(make_data_channel(self.health)(self._pipe, None, self.ready.append))
        self.task = loop.create_task(
            run_data(cfg, resolver=_DataSecrets(), write_fn=self._pipe.feed_data, stop=self.stop, tick_s=0.05)
        )

    def status(self) -> str | None:
        view = self.health.runtime_data()
        return view.sources[0].status if view is not None and view.sources else None

    async def finish(self) -> int:
        self.stop.set()
        rc = await asyncio.wait_for(self.task, 20)
        self._pipe.feed_eof()
        await asyncio.wait_for(self._channel, 5)
        return int(rc)


async def _push_until_ok(gw: _FakeGatewayServer, proc: _DataProc, *, timeout: float = 20.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while proc.status() != "OK":
        assert loop.time() < deadline, f"qp-data never turned OK (status {proc.status()})"
        gw.push_quote(_live_snap())
        await asyncio.sleep(0.1)


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_qp_data_qmt_gateway_down_at_boot_reports_ready_stale_then_live(tmp_path: Path) -> None:
    port = _free_port()
    cfg = _qmt_data_cfg(tmp_path, f"tcp://127.0.0.1:{port}")

    async def run() -> None:
        errors: list[dict[str, Any]] = []
        asyncio.get_running_loop().set_exception_handler(lambda _loop, ctx: errors.append(ctx))
        gw = _FakeGatewayServer()
        proc = _DataProc(cfg)
        try:
            await _wait_until(lambda: proc.ready, "ready while the gateway is down")
            await _wait_until(lambda: proc.status() == "STALE", "STALE health frame", timeout=5)
            await asyncio.sleep(0.5)
            assert not proc.task.done()
            await gw.start(port=port)
            await _wait_until(
                lambda: any(SYM in c.subscribed_symbols for c in gw.active_conns("qpd-data-g1")),
                "SIGNAL subscription after the gateway came up",
                timeout=25,
            )
            (conn,) = gw.active_conns("qpd-data-g1")
            assert conn.accounts == (ACC,) and not conn.observe_all
            await _push_until_ok(gw, proc)
            view = proc.health.runtime_data()
            assert view is not None and [(s.source_id, s.role) for s in view.sources] == [("qmt_qpd", "SIGNAL")]
            assert await proc.finish() == 0
        finally:
            if not proc.task.done():
                proc.stop.set()
                await asyncio.gather(proc.task, return_exceptions=True)
            await gw.stop()
        assert errors == []

    asyncio.run(run())


def test_qp_data_qmt_restart_race_retries_until_old_session_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from qmt_gateway.sdk import backoff as sdk_backoff

    monkeypatch.setattr(sdk_backoff, "AUTH_DELAY_S", 0.2)
    monkeypatch.setattr(sdk_backoff, "AUTH_JITTER_S", 0.05)

    async def run() -> None:
        errors: list[dict[str, Any]] = []
        asyncio.get_running_loop().set_exception_handler(lambda _loop, ctx: errors.append(ctx))
        gw = _FakeGatewayServer()
        await gw.start()
        gw.reject_duplicate = True
        cfg = _qmt_data_cfg(tmp_path, gw.url)
        old = _DataProc(cfg)
        new: _DataProc | None = None
        try:
            await _wait_until(
                lambda: any(SYM in c.subscribed_symbols for c in gw.active_conns("qpd-data-g1")), "old subscribed"
            )
            await _push_until_ok(gw, old)
            # data_restart before the old session is released: the new process is refused but keeps running.
            new = _DataProc(cfg)
            await _wait_until(lambda: new is not None and new.ready, "new process ready")
            await _wait_until(lambda: gw.rejected_hellos >= 2, "duplicate session refusals")
            assert new.status() in (None, "STALE") and not new.task.done()
            assert await old.finish() == 0
            await _wait_until(
                lambda: any(SYM in c.subscribed_symbols for c in gw.active_conns("qpd-data-g1")),
                "new process subscribed after the old session was released",
                timeout=25,
            )
            await _push_until_ok(gw, new)
            assert not new.task.done()
            assert await new.finish() == 0
        finally:
            for proc in (old, new):
                if proc is not None and not proc.task.done():
                    proc.stop.set()
                    await asyncio.gather(proc.task, return_exceptions=True)
            await gw.stop()
        assert errors == []

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 6. Live qp-exec assembled by `build_ports`: the qpm monitor fails closed
# ---------------------------------------------------------------------------


class _ExecSecrets:
    def resolve(self, ref: str) -> Any:
        from qp_cli.secrets import SecretValue

        assert ref.startswith("secret://exec/"), ref
        return SecretValue(TEST_KEY)


def _live_exec_cfg(tmp_path: Path, url: str) -> Any:
    from qp_cli.config import load_config

    path = tmp_path / "qp.toml"
    path.write_text(
        f"""
[platform]
env = "live"
execution_group = "g1"
home = "."
trading_day = "{DAY}"
[exec]
db = "data/exec.db"
broker_id = "qmt"
gateway_id = "{GW_ID}"
identity = "qpx-g1"
monitor_identity = "qpm-g1"
broker_factory = "qp_cli.factories.qmt:broker"
reference_factory = "qp_cli.factories.qmt:reference"
monitor_factory = "qp_cli.factories.qmt:monitor"
refuse_outer_job = false
[[exec.accounts]]
account_id = "{ACC}"
entity_id = "E1"
capital_cap_e4 = 5000000000
[exec.fees]
schedule_id = "cn_a"
[exec.reference]
identity = "qpd-g1"
url = "{url}"
secret = "secret://exec/qpd"
[exec.broker]
url = "{url}"
secret = "secret://exec/qpx"
[exec.monitor]
secret = "secret://exec/qpm"
""",
        encoding="utf-8",
    )
    return load_config(path)


async def _start_live_exec(cfg: Any, clock: Callable[[], int]) -> ExecRuntime:
    """`qp exec run`'s assembly (config -> build_ports -> ExecRuntime) with faster loops and a test clock."""
    import dataclasses

    from qp_cli.commands.exec import build_exec_runtime_config, build_ports, init_db

    assert init_db(cfg) == 0
    secrets = _ExecSecrets()
    base = build_exec_runtime_config(cfg, secrets)
    runtime_cfg = dataclasses.replace(
        base,
        timing=dataclasses.replace(
            base.timing, pump_tick_ms=20, drain_poll_ms=20, status_sample_ms=50, recon_interval_ms=50
        ),
    )
    ports, _clock, _drivers, _health = build_ports(cfg, secrets, {}, with_data=False)
    assert ports.monitor_factory is not None  # live mode always wires the monitor
    rt = ExecRuntime(runtime_cfg, ports, clock=clock)
    rt.monitor_start_backoff_s = (0.1,)
    await rt.start()
    return rt


def _live_gateway() -> _FakeGatewayServer:
    gw = _FakeGatewayServer()
    # The reference session anchors on the wall-clock day: make the fake calendar cover it.
    gw.calendar_days = _weekdays(date(2026, 3, 1), date.today() + timedelta(days=60))
    return gw


def _recon_state(rt: ExecRuntime) -> str:
    from qp_exec.app.observe import _recon_view

    return str(_recon_view(rt, rt.clock()).obs.state)


@pytest.fixture
def fast_qpm(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shorter qpm session timeouts for the built-in monitor factory (production wiring otherwise unchanged).

    Defaults: an unreachable qpm session fails `subscribe` only after connect + handshake timeouts (10 s + 10 s), and
    with a dead session each reconcile RPC waits `query_timeout_ms` (15 s) before the watchdog tick that follows it.
    """
    import dataclasses

    from qp_cli.factories import qmt as qmt_factories

    real_monitor_config = qmt_factories.monitor_config

    def fast_monitor_config(*args: Any, **kw: Any) -> QmtMonitorConfig:
        return dataclasses.replace(
            real_monitor_config(*args, **kw), connect_timeout_ms=300, handshake_timeout_ms=300, query_timeout_ms=1000
        )

    monkeypatch.setattr(qmt_factories, "monitor_config", fast_monitor_config)


@pytest.mark.usefixtures("fast_qpm")
@pytest.mark.parametrize("failure", ["unreachable", "observe_all_denied"])
def test_live_monitor_that_cannot_start_fails_closed_until_it_starts(tmp_path: Path, failure: str) -> None:
    from qp_exec.app.alerts import Health

    async def run() -> None:
        gw = _live_gateway()
        await gw.start()
        if failure == "unreachable":
            gw.refused.add("qpm-g1")
        else:
            gw.observe_all["qpm-g1"] = False
        now_us = at_us(DAY, "10:00:00")
        rt = await _start_live_exec(_live_exec_cfg(tmp_path, gw.url), lambda: now_us)
        try:
            await _wait_until(lambda: rt.c.hosts[ACC].actor.state == "READY", "exec runtime READY")
            # Configured but not running: never healthy, recon STALE (never DISABLED, never OK), retried.
            assert rt.monitor is None and _recon_state(rt) == "STALE"
            await _wait_until(lambda: rt.health() == Health(False, "monitor not started"), "unhealthy: monitor down")
            await _wait_until(lambda: rt.monitor_errors >= 2, "monitor start retried", timeout=15)
            assert rt.monitor is None
            assert not rt.health().ok and _recon_state(rt) == "STALE"
            assert not gw.active_conns("qpm-g1")

            # The qpm session becomes possible: the retry starts the monitor and recon leaves STALE/UNOBSERVED.
            gw.refused.clear()
            gw.observe_all["qpm-g1"] = True
            await _wait_until(lambda: rt.monitor is not None, "monitor started by a retry", timeout=15)
            await _wait_until(lambda: _recon_state(rt) == "OK", "recon verified OK", timeout=15)
            await _wait_until(lambda: rt.health().ok, "healthy once the monitor verified", timeout=15)
            assert orders.account_gate(rt.journal.conn, ACC).open
        finally:
            await rt.close()
            await gw.stop()

    asyncio.run(run())


@pytest.mark.usefixtures("fast_qpm")
def test_killing_the_live_qpm_session_stops_reconciliation_and_freezes_every_account(tmp_path: Path) -> None:
    from qp_exec.app.alerts import Health

    async def run() -> None:
        gw = _live_gateway()
        await gw.start()
        now = [at_us(DAY, "10:00:00")]
        rt = await _start_live_exec(_live_exec_cfg(tmp_path, gw.url), lambda: now[0])
        try:
            await _wait_until(lambda: rt.c.hosts[ACC].actor.state == "READY", "exec runtime READY")
            await _wait_until(lambda: rt.monitor is not None, "monitor started")
            await _wait_until(lambda: _recon_state(rt) == "OK", "recon verified OK", timeout=15)
            await _wait_until(lambda: rt.health().ok, "healthy with a live qpm session", timeout=15)
            assert orders.account_gate(rt.journal.conn, ACC).open

            # Kill the qpm session for good (the gateway drops it and refuses every reconnect).
            gw.refused.add("qpm-g1")
            await gw.drop_sessions(strategy_id="qpm-g1")
            await _wait_until(
                lambda: not orders.account_gate(rt.journal.conn, ACC).open, "watchdog froze the account", timeout=15
            )
            assert _recon_state(rt) == "STALE"
            gate = orders.account_gate(rt.journal.conn, ACC)
            assert any("monitor_freeze" in r for r in gate.reasons), gate
            health = rt.health()
            assert not health.ok and health.reason is not None and "qpm_session_not_live" in health.reason
            assert health != Health(False, "monitor not started")  # the monitor is running, its session is dead

            # No reconciliation happens any more: the last verification stays where it was while time moves on.
            assert rt.monitor is not None
            verified = rt.monitor.recon_view().last_verify_us
            now[0] += 120_000_000
            await asyncio.sleep(0.5)
            view = rt.monitor.recon_view()
            assert view.last_verify_us == verified and view.obs.state == "STALE"
            assert not orders.account_gate(rt.journal.conn, ACC).open
            assert not gw.active_conns("qpm-g1") and gw.active_conns("qpx-g1")
        finally:
            await rt.close()
            await gw.stop()

    asyncio.run(run())
