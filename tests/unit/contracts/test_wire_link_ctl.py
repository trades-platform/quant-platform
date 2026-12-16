"""Unit tests for wire framing/prescan, qp-link/1 state machine + loopback, and qp-ctl/1."""

from __future__ import annotations

import asyncio
import struct

import msgspec
import pytest

from qp_contracts.ctl.actions import (
    ACTIONS,
    BarrierCloseParams,
    EmptyParams,
    InstanceCtx,
    PauseParams,
    WatchParams,
)
from qp_contracts.ctl.canonical import ctl_params_digest
from qp_contracts.ctl.client import (
    CtlClient,
    CtlClosed,
    CtlConnected,
    CtlEventReceived,
    CtlRejected,
    CtlRequestMeta,
    CtlResponseReceived,
)
from qp_contracts.ctl.errors import CtlCode
from qp_contracts.ctl.messages import CTL_PROTO_MINOR, CtlEvent, CtlHello
from qp_contracts.ctl.scope import format_scope_key, parse_scope_key
from qp_contracts.ctl.server import (
    CtlClientHello,
    CtlServerClosed,
    CtlServerConn,
    CtlServerIdentity,
    ValidatedCtlRequest,
)
from qp_contracts.enums import ExecLifecycleState, ExecState, HostState, TargetState
from qp_contracts.link.connection import (
    ConnectionClosed,
    Established,
    HeartbeatDue,
    HelloReceived,
    InitReceived,
    LinkConfig,
    LinkConnection,
    MessageReceived,
    PeerBye,
    Rejected,
    TargetUndecodable,
    UnknownMessageIgnored,
)
from qp_contracts.link.errors import LinkCode
from qp_contracts.link.lease import LeaseTable
from qp_contracts.link.loopback import shuttle
from qp_contracts.link.messages import (
    FeedChanged,
    FeedEndpoint,
    Hello,
    HostHeartbeat,
    Init,
    LinkLimits,
    ServerHeartbeat,
    Welcome,
    WelcomeBook,
)
from qp_contracts.model.ctl_views import EvidenceBlob
from qp_contracts.model.target import StrategyTarget, TargetAck, TargetLeg, TargetStatus
from qp_contracts.wire.errors import WireCode, WireError
from qp_contracts.wire.frame import MAX_FRAME_BYTES, FrameDecoder, decode_envelope, encode_frame
from qp_contracts.wire.prescan import MAX_DEPTH
from qp_contracts.wire.prescan import check as prescan_check

_SHA = "a" * 64
_DB_ID = "0123456789abcdef0123456789abcdef"
_BOOT_ID = "fedcba9876543210fedcba9876543210"


def _sample_init() -> Init:
    return Init(
        strategy_id="alpha_1",
        book="main",
        generation=1,
        run_id="1:1",
        entry_point="alpha_1",
        params_canonical="{}",
        params_hash=_SHA,
        spec_hash=_SHA,
        feed=FeedEndpoint(addr="127.0.0.1:19100", instance="data-1"),
    )


def _sample_hello() -> Hello:
    return Hello(
        strategy_id="alpha_1",
        book="main",
        run_id="1:1",
        generation=1,
        spec_hash=_SHA,
        host_ver="0.1.0.dev0",
    )


def _sample_welcome() -> Welcome:
    return Welcome(
        session_id="sess_1",
        conn_gen="cg_1",
        active_generation=1,
        book=WelcomeBook(book="main", last_target_id=0, book_ver=0),
        hb_interval_ms=1000,
        hb_timeout_ms=5000,
        limits=LinkLimits(),
        exec_state=ExecState.READY,
    )


def _open_pair() -> tuple[LinkConnection, LinkConnection]:
    srv = LinkConnection("server", now_us=0)
    hst = LinkConnection("host", now_us=0)
    srv.start_init(_sample_init(), now_us=10)
    evs = hst.receive_data(srv.data_to_send(), now_us=20)
    assert len(evs) == 1 and isinstance(evs[0], InitReceived)
    hst.send_hello(_sample_hello(), now_us=30)
    evs = srv.receive_data(hst.data_to_send(), now_us=40)
    assert len(evs) == 1 and isinstance(evs[0], HelloReceived)
    srv.accept(_sample_welcome(), now_us=50)
    evs = hst.receive_data(srv.data_to_send(), now_us=60)
    assert len(evs) == 1 and isinstance(evs[0], Established)
    assert srv.state == "OPEN" and hst.state == "OPEN"
    return srv, hst


def test_wire_prescan_and_decoder_boundaries() -> None:
    prescan_check(b"\x91" * MAX_DEPTH + b"\x00")
    with pytest.raises(WireError) as exc:
        prescan_check(b"\x91" * (MAX_DEPTH + 1) + b"\x00")
    assert exc.value.code is WireCode.E_BAD_FRAME

    bad_payloads = [
        b"\xca\x3f\x80\x00\x00",
        b"\xcb\x3f\xf0\x00\x00\x00\x00\x00\x00",
        b"\xc4\x01\x00",
        b"\xd4\x01\x00",
        b"\xc1",
        b"\x81\x01\x02",
        b"\x82\xa1a\x01\xa1a\x02",
        b"\xa2\xff\xfe",
        b"\xa2a\x00",
        b"\xcf\x80\x00\x00\x00\x00\x00\x00\x00",
        b"\x01\x02",
        b"\xa3ab",
    ]
    for raw in bad_payloads:
        with pytest.raises(WireError) as exc:
            prescan_check(raw)
        assert exc.value.code is WireCode.E_BAD_FRAME

    with pytest.raises(WireError) as exc:
        decode_envelope(msgspec.msgpack.encode({"v": 2, "t": "hb", "ts_us": 1, "p": {}}))
    assert exc.value.code is WireCode.E_PROTOCOL
    with pytest.raises(WireError) as exc:
        decode_envelope(msgspec.msgpack.encode({"t": "hb", "ts_us": 1, "p": {}}))
    assert exc.value.code is WireCode.E_BAD_FRAME

    frame = encode_frame("hb", ServerHeartbeat(server_us=1, exec_state=ExecState.READY, active_generation=1), ts_us=1)
    dec = FrameDecoder()
    collected: list[bytes] = []
    for i in range(len(frame)):
        collected.extend(dec.feed(frame[i : i + 1]))
    assert len(collected) == 1
    assert decode_envelope(collected[0]).t == "hb"

    with pytest.raises(WireError) as exc:
        FrameDecoder().feed(struct.pack(">I", 0))
    assert exc.value.code is WireCode.E_BAD_FRAME
    with pytest.raises(WireError) as exc:
        FrameDecoder().feed(struct.pack(">I", MAX_FRAME_BYTES + 1))
    assert exc.value.code is WireCode.E_FRAME_TOO_LARGE


def test_link_hi_lo_coalescing_fencing_timeouts_and_error_handling() -> None:
    srv, hst = _open_pair()

    srv.send(ServerHeartbeat(server_us=100, exec_state=ExecState.READY, active_generation=1), now_us=100)
    srv.send(ServerHeartbeat(server_us=200, exec_state=ExecState.READY, active_generation=1), now_us=200)
    srv.send(TargetStatus(target_id=1, state=TargetState.WORKING, state_ver=1, blocked=(), legs=()), now_us=210)
    srv.send(TargetStatus(target_id=1, state=TargetState.DONE, state_ver=2, blocked=(), legs=()), now_us=220)
    srv.send(FeedChanged(addr="127.0.0.1:19101", instance="data-2"), now_us=230)
    assert srv.hi_queue_depth == 1 and srv.lo_coalesced_depth == 2

    evs = hst.receive_data(srv.data_to_send(), now_us=240)
    assert [type(e) for e in evs] == [MessageReceived, MessageReceived, MessageReceived]
    assert isinstance(evs[0], MessageReceived) and evs[0].t == "feed_changed"
    assert isinstance(evs[1], MessageReceived) and isinstance(evs[1].payload, ServerHeartbeat)
    assert evs[1].payload.server_us == 200
    assert isinstance(evs[2], MessageReceived) and isinstance(evs[2].payload, TargetStatus)
    assert evs[2].payload.state is TargetState.DONE

    unk = encode_frame(
        "future_ext", ServerHeartbeat(server_us=1, exec_state=ExecState.READY, active_generation=1), ts_us=250
    )
    assert hst.receive_data(unk, now_us=250) == [UnknownMessageIgnored("future_ext")]
    assert hst.state == "OPEN"

    bad_target_body = msgspec.msgpack.encode({"v": 1, "t": "target", "id": 1, "ts_us": 260, "p": {"bad": 1}})
    bad_target_frame = struct.pack(">I", len(bad_target_body)) + bad_target_body
    evs_bt = srv.receive_data(bad_target_frame, now_us=260)
    assert len(evs_bt) == 1 and isinstance(evs_bt[0], TargetUndecodable)
    assert srv.state == "OPEN"

    assert any(isinstance(e, HeartbeatDue) for e in hst.tick(now_us=1_500_000))
    to_evs = hst.tick(now_us=6_000_000)
    assert any(isinstance(e, ConnectionClosed) and e.code is LinkCode.E_HB_TIMEOUT for e in to_evs)
    assert hst.state == "CLOSED"

    srv2 = LinkConnection("server", now_us=0, config=LinkConfig(max_hi_pending=1))
    hst2 = LinkConnection("host", now_us=0)
    srv2.start_init(_sample_init(), now_us=1)
    hst2.receive_data(srv2.data_to_send(), now_us=2)
    hst2.send_hello(_sample_hello(), now_us=3)
    srv2.receive_data(hst2.data_to_send(), now_us=4)
    srv2.accept(_sample_welcome(), now_us=5)
    hst2.receive_data(srv2.data_to_send(), now_us=6)
    ack = TargetAck(target_id=1, status="ACCEPTED", payload_sha256=_SHA, book_ver=1)
    assert srv2.send(ack, now_us=7) == []
    bp_evs = srv2.send(ack, now_us=8)
    assert any(isinstance(e, ConnectionClosed) and e.code is LinkCode.E_BACKPRESSURE for e in bp_evs)

    srv3 = LinkConnection("server", now_us=0)
    hst3 = LinkConnection("host", now_us=0)
    srv3.start_init(_sample_init(), now_us=1)
    hst3.receive_data(srv3.data_to_send(), now_us=2)
    hst3.send_hello(_sample_hello(), now_us=3)
    srv3.receive_data(hst3.data_to_send(), now_us=4)
    srv3.reject(LinkCode.E_FENCED, now_us=5, field="generation")
    rej_evs = hst3.receive_data(srv3.data_to_send(), now_us=6)
    assert isinstance(rej_evs[0], Rejected) and hst3.state == "CLOSED"

    srv4, hst4 = _open_pair()
    hst4.close(LinkCode.E_NORMAL, "bye", now_us=100)
    bye_evs = srv4.receive_data(hst4.data_to_send(), now_us=110)
    assert isinstance(bye_evs[0], PeerBye) and srv4.state == "CLOSED"


def test_link_lease_and_loopback() -> None:
    leases = LeaseTable(_BOOT_ID)
    cg1 = leases.acquire("alpha_1")
    assert cg1 == f"{_BOOT_ID}:1"
    assert leases.acquire("alpha_1") is LinkCode.E_LEASE_HELD
    assert leases.holder("alpha_1") == cg1
    assert leases.is_holder("alpha_1", cg1)
    assert not leases.release("alpha_1", "wrong")
    assert leases.release("alpha_1", cg1)
    assert leases.holder("alpha_1") is None
    cg2 = leases.acquire("alpha_1")
    assert cg2 == f"{_BOOT_ID}:2"
    with pytest.raises(ValueError, match="32 lowercase hex"):
        LeaseTable("short")

    srv = LinkConnection("server", now_us=0)
    hst = LinkConnection("host", now_us=0)
    srv.start_init(_sample_init(), now_us=1)
    _, ev_h = shuttle(srv, hst, now_us=2)
    assert isinstance(ev_h[0], InitReceived)
    hst.send_hello(_sample_hello(), now_us=3)
    ev_s, _ = shuttle(srv, hst, now_us=4)
    assert isinstance(ev_s[0], HelloReceived)
    srv.accept(_sample_welcome(), now_us=5)
    _, ev_h2 = shuttle(srv, hst, now_us=6)
    assert isinstance(ev_h2[0], Established)
    t = StrategyTarget(
        strategy_id="alpha_1",
        book="main",
        generation=1,
        target_id=1,
        mode="FULL",
        legs=(TargetLeg(symbol="600519.SH", qty=100),),
        asof_us=7,
        ttl_ms=5000,
    )
    hst.send(t, now_us=7, frame_id=1)
    hst.send(HostHeartbeat(state=HostState.READY, loop_lag_ms=0, data_lag_ms=0), now_us=8)
    ev_s2, _ = shuttle(srv, hst, now_us=9)
    assert isinstance(ev_s2[0], MessageReceived) and ev_s2[0].payload == t
    assert isinstance(ev_s2[1], MessageReceived) and ev_s2[1].t == "hb"

    # Also exercise asyncio stream.pump over loopback TCP
    async def _run_stream_pump() -> None:
        from qp_contracts.link.stream import pump

        s_conn = LinkConnection("server", now_us=0)
        h_conn = LinkConnection("host", now_us=0)
        s_events: list[object] = []
        h_events: list[object] = []

        async def _on_s(ev: object) -> None:
            s_events.append(ev)
            if isinstance(ev, HelloReceived):
                s_conn.accept(_sample_welcome(), now_us=20)
            elif isinstance(ev, MessageReceived) and ev.t == "hb":
                s_conn.close(LinkCode.E_NORMAL, "done", now_us=40)

        async def _on_h(ev: object) -> None:
            h_events.append(ev)
            if isinstance(ev, InitReceived):
                h_conn.send_hello(_sample_hello(), now_us=10)
            elif isinstance(ev, Established):
                h_conn.send(HostHeartbeat(state=HostState.READY, loop_lag_ms=0, data_lag_ms=0), now_us=30)

        srv_done = asyncio.Event()

        async def _handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            try:
                s_conn.start_init(_sample_init(), now_us=5)
                await pump(s_conn, (r, w), clock=lambda: 50, on_event=_on_s, tick_s=0.05)
            finally:
                w.close()
                await w.wait_closed()
                srv_done.set()

        tcp_srv = await asyncio.start_server(_handle, "127.0.0.1", 0)
        port = tcp_srv.sockets[0].getsockname()[1]
        async with tcp_srv:
            cr, cw = await asyncio.open_connection("127.0.0.1", port)
            try:
                await pump(h_conn, (cr, cw), clock=lambda: 50, on_event=_on_h, tick_s=0.05)
            finally:
                cw.close()
                await cw.wait_closed()
            await asyncio.wait_for(srv_done.wait(), timeout=5.0)
        assert any(isinstance(e, Established) for e in h_events)
        assert any(isinstance(e, PeerBye) for e in h_events)

    asyncio.run(_run_stream_pump())


def test_ctl_scope_canonical_handshake_ctx_and_topic_coalescing() -> None:
    for sk in ["GLOBAL", "ACCOUNT:acct_1", "SYMBOL:acct_1:600519.SH", "STRATEGY:alpha_1", "BOOK:alpha_1:main"]:
        assert format_scope_key(parse_scope_key(sk)) == sk
    for bad in ["", "ACCOUNT:bad:extra", "SYMBOL:acct_1:430047.BJ", "FOO:bar"]:
        with pytest.raises(ValueError, match="invalid scope_key"):
            parse_scope_key(bad)

    marker = "RAW_STATEMENT_BYTES_NEVER_PERSIST_IN_CANONICAL"
    ev = EvidenceBlob(media_type="application/json", content=marker, captured_us=100, source_ref="broker")
    canon, digest = ctl_params_digest(
        "barrier_close",
        "ACCOUNT:acct_1",
        BarrierCloseParams(barrier_id=1, barrier_state_ver=1, evidence=ev, reason="checked"),
    )
    assert marker.encode() not in canon
    assert b"content_sha256" in canon and len(digest) == 64

    for cli_only in ("shutdown_verify", "barrier_close", "unfreeze"):
        assert ACTIONS[cli_only].web_allowed is False
    assert ACTIONS["pause"].web_allowed is True and ACTIONS["pause"].kind == "write"

    ident = CtlServerIdentity(
        env="paper",
        execution_group="g1",
        db_id=_DB_ID,
        boot_seq=3,
        exec_boot_id=_BOOT_ID,
        lifecycle_state=ExecLifecycleState.RUNNING,
    )
    srv_bad = CtlServerConn(ident)
    bad_hello = encode_frame(
        "hello",
        CtlHello(client="c", proto_minor=CTL_PROTO_MINOR + 1, expected_env="paper", expected_execution_group="g1"),
        ts_us=1,
    )
    ev_sb = srv_bad.receive_data(bad_hello, now_us=2)
    assert isinstance(ev_sb[0], CtlServerClosed) and ev_sb[0].code is CtlCode.E_MISMATCH
    cli_bad = CtlClient(client_name="c", expected_env="paper", expected_execution_group="g1")
    cli_bad.start(now_us=1)
    cli_bad.data_to_send()
    ev_cb = cli_bad.receive_data(srv_bad.data_to_send(now_us=3), now_us=4)
    assert isinstance(ev_cb[0], CtlRejected) and ev_cb[0].reject.code is CtlCode.E_MISMATCH

    cli = CtlClient(client_name="qp-web", expected_env="paper", expected_execution_group="g1", expected_db_id=_DB_ID)
    srv = CtlServerConn(ident)
    cli.start(now_us=10)
    assert isinstance(srv.receive_data(cli.data_to_send(), now_us=11)[0], CtlClientHello)
    assert isinstance(cli.receive_data(srv.data_to_send(now_us=12), now_us=13)[0], CtlConnected)

    stale_ctx = InstanceCtx(env="paper", execution_group="g1", db_id=_DB_ID, boot_seq=2)
    rid_stale = cli.request(
        "pause",
        PauseParams(reason="stale"),
        now_us=20,
        meta=CtlRequestMeta(scope_key="GLOBAL", ctx=stale_ctx, request_key="rk-1"),
    )
    assert srv.receive_data(cli.data_to_send(), now_us=21) == []
    resp_evs = cli.receive_data(srv.data_to_send(now_us=22), now_us=23)
    assert isinstance(resp_evs[0], CtlResponseReceived)
    assert resp_evs[0].resp.req_id == rid_stale and resp_evs[0].resp.code is CtlCode.E_STALE_CONTEXT

    good_ctx = InstanceCtx(env="paper", execution_group="g1", db_id=_DB_ID, boot_seq=3)
    rid_ok = cli.request(
        "pause",
        PauseParams(reason="ok"),
        now_us=30,
        meta=CtlRequestMeta(scope_key="GLOBAL", ctx=good_ctx, request_key="rk-2"),
    )
    val_evs = srv.receive_data(cli.data_to_send(), now_us=31)
    assert len(val_evs) == 1 and isinstance(val_evs[0], ValidatedCtlRequest)
    assert val_evs[0].req_id == rid_ok and val_evs[0].request_key == "rk-2"
    srv.send_result(rid_ok, EmptyParams(), now_us=32)

    cli.request("watch", WatchParams(topics=("strategy_changed",)), now_us=33)
    srv.receive_data(cli.data_to_send(), now_us=34)
    srv.queue_event(CtlEvent(sub_id=1, topic="strategy_changed", boot_seq=3, topic_ver=1, ts_us=35, keys=("a",)))
    srv.queue_event(CtlEvent(sub_id=1, topic="strategy_changed", boot_seq=3, topic_ver=2, ts_us=36, keys=("b", "a")))
    evs_c = cli.receive_data(srv.data_to_send(now_us=37), now_us=38)
    ev_only = [e for e in evs_c if isinstance(e, CtlEventReceived)]
    assert len(ev_only) == 1
    assert ev_only[0].event.topic_ver == 2 and set(ev_only[0].event.keys) == {"a", "b"}

    cli.close(CtlCode.E_NORMAL, "bye", now_us=40)
    assert isinstance(srv.receive_data(cli.data_to_send(), now_us=41)[0], CtlServerClosed)
    assert isinstance(CtlClosed(CtlCode.E_NORMAL, "ok"), CtlClosed)
