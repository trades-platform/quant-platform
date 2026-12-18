"""qp-ctl/1 backward-compatible contract extensions: capabilities, proto_minor, ts_us, error detail, scope types and
rules, new optional view fields, resume_preview and audit_receipt."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import msgspec
import pytest

from qp_contracts.ctl.actions import (
    ACTIONS,
    RECEIPT_FIELD_BY_ACTION,
    RECEIPT_RESULT_FIELDS,
    AcceptedOpResult,
    AccountOptParams,
    AuditReceiptParams,
    AuditReceiptView,
    AuditTailParams,
    EmptyParams,
    FreezeParams,
    InstanceCtx,
    OkResult,
    OpenIntentsResult,
    PauseParams,
    PauseResult,
    ResumePreviewParams,
    StratStartParams,
    WithdrawParams,
    check_scope,
    expected_scope_key,
    is_external_request_key,
)
from qp_contracts.ctl.canonical import ctl_params_digest, resume_preview_digest, with_resume_preview_digest
from qp_contracts.ctl.client import CtlClient, CtlClosed, CtlConnected, CtlRequestMeta, CtlResponseReceived
from qp_contracts.ctl.errors import CtlCode
from qp_contracts.ctl.messages import (
    CTL_CAPABILITIES,
    CTL_PROTO_MINOR,
    CTL_PROTO_MINOR_ABSENT,
    CtlErrDetail,
    CtlHello,
    CtlLimits,
    CtlReject,
    CtlResp,
    CtlWelcome,
    negotiate_capabilities,
)
from qp_contracts.ctl.scope import parse_scope_key
from qp_contracts.ctl.server import CtlServerClosed, CtlServerConn, CtlServerIdentity, ValidatedCtlRequest
from qp_contracts.enums import (
    BarrierState,
    ExecLifecycleState,
    ExecState,
    FreezeReason,
    PauseKind,
    Readiness,
    TargetState,
)
from qp_contracts.ids import SCOPE_KEY_STR_PATTERN, SHORT_STR_PATTERN
from qp_contracts.model.common import ExecDomain
from qp_contracts.model.ctl_views import (
    PREVIEW_TARGET_ONLY_BLOCKERS,
    AuditEntryView,
    BarrierRowView,
    CurrentTargetRef,
    LongOperationView,
    PauseRowView,
    PreviewAccount,
    PreviewBarrierRef,
    PreviewLeg,
    PreviewPath,
    PreviewPause,
    PreviewStrategy,
    PreviewTarget,
    ReplayMarkRowView,
    ResumePreviewView,
    StrategyCatalogItem,
    StrategyProcessView,
    StrategySessionView,
    WatermarkRowView,
)
from qp_contracts.wire.frame import FrameDecoder, decode_envelope, encode_frame

REPO = Path(__file__).resolve().parents[3]
DB_ID = "0123456789abcdef0123456789abcdef"
BOOT_ID = "fedcba9876543210fedcba9876543210"
ENC = msgspec.msgpack.Encoder()


def identity(caps: tuple[str, ...] = (), boot_seq: int = 3) -> CtlServerIdentity:
    return CtlServerIdentity(
        env="paper",
        execution_group="g1",
        db_id=DB_ID,
        boot_seq=boot_seq,
        exec_boot_id=BOOT_ID,
        lifecycle_state=ExecLifecycleState.RUNNING,
        capabilities=caps,
    )


def connect(client_caps: tuple[str, ...] = (), server_caps: tuple[str, ...] = ()) -> tuple[CtlClient, CtlServerConn]:
    cli = CtlClient(
        client_name="qp-web",
        expected_env="paper",
        expected_execution_group="g1",
        expected_db_id=DB_ID,
        capabilities=client_caps,
    )
    srv = CtlServerConn(identity(server_caps))
    cli.start(now_us=10)
    srv.receive_data(cli.data_to_send(), now_us=11)
    events = cli.receive_data(srv.data_to_send(now_us=12), now_us=13)
    assert isinstance(events[0], CtlConnected)
    return cli, srv


def welcome_frame(**overrides: Any) -> bytes:
    fields: dict[str, Any] = {
        "env": "paper",
        "execution_group": "g1",
        "db_id": DB_ID,
        "boot_seq": 3,
        "exec_boot_id": BOOT_ID,
        "lifecycle_state": ExecLifecycleState.RUNNING,
        "limits": CtlLimits(),
        "server_us": 1,
    }
    fields.update(overrides)
    return encode_frame("welcome", CtlWelcome(**fields), ts_us=1)


def payload_keys(frame: bytes) -> set[str]:
    body = FrameDecoder().feed(frame)[0]
    decoded = msgspec.msgpack.decode(decode_envelope(body).p)
    assert isinstance(decoded, dict)
    return set(decoded)


CTX = InstanceCtx(env="paper", execution_group="g1", db_id=DB_ID, boot_seq=3)


# ---------------------------------------------------------------- K-1 proto_minor and capability tokens


def test_proto_minor_absent_is_a_fixed_literal() -> None:
    assert CTL_PROTO_MINOR == 1 and CTL_PROTO_MINOR_ABSENT == 1
    for cls in (CtlHello, CtlWelcome):
        field = next(f for f in msgspec.structs.fields(cls) if f.name == "proto_minor")
        assert field.default == CTL_PROTO_MINOR_ABSENT
    text = (REPO / "packages/qp-contracts/src/qp_contracts/ctl/messages.py").read_text(encoding="utf-8")
    assert "proto_minor: NonNegI64 = CTL_PROTO_MINOR_ABSENT" in text
    assert "proto_minor: NonNegI64 = CTL_PROTO_MINOR\n" not in text


def test_missing_proto_minor_decodes_as_one_and_non_default_goes_on_the_wire() -> None:
    legacy = msgspec.msgpack.encode({"client": "c", "expected_env": "e", "expected_execution_group": "g"})
    assert msgspec.msgpack.decode(legacy, type=CtlHello).proto_minor == 1
    hello2 = CtlHello(client="c", proto_minor=2, expected_env="e", expected_execution_group="g")
    assert "proto_minor" in msgspec.msgpack.decode(ENC.encode(hello2))
    hello1 = CtlHello(client="c", proto_minor=CTL_PROTO_MINOR, expected_env="e", expected_execution_group="g")
    assert set(msgspec.msgpack.decode(ENC.encode(hello1))) == {"client", "expected_env", "expected_execution_group"}


def test_capability_registry_is_sorted_and_bounded() -> None:
    assert list(CTL_CAPABILITIES) == sorted(set(CTL_CAPABILITIES))
    assert len(CTL_CAPABILITIES) == 10
    assert all(re.fullmatch(SHORT_STR_PATTERN, c) for c in CTL_CAPABILITIES)
    with pytest.raises(msgspec.ValidationError):
        msgspec.msgpack.decode(
            msgspec.msgpack.encode(
                {"client": "c", "expected_env": "e", "expected_execution_group": "g", "capabilities": ["x"] * 65}
            ),
            type=CtlHello,
        )


def test_negotiation_is_a_sorted_set_intersection_ignoring_unknown_and_duplicates() -> None:
    offered = ("switch_cas", "scoped_writes", "scoped_writes", "made_up")
    assert negotiate_capabilities(offered, ("scoped_writes", "audit_receipt", "switch_cas")) == (
        "scoped_writes",
        "switch_cas",
    )
    assert negotiate_capabilities((), CTL_CAPABILITIES) == ()


def test_empty_capabilities_keep_handshake_bytes_unchanged() -> None:
    cli, srv = connect()
    assert cli.capabilities == frozenset() and srv.capabilities == frozenset()
    hello = encode_frame(
        "hello", CtlHello(client="c", expected_env="e", expected_execution_group="g", capabilities=()), ts_us=1
    )
    assert "capabilities" not in payload_keys(hello)
    assert "capabilities" not in payload_keys(welcome_frame())


# ---------------------------------------------------------------- K-2 client/server negotiation and ts_us


def test_mixed_version_negotiation() -> None:
    cli, srv = connect(CTL_CAPABILITIES, ("err_detail", "scoped_writes"))
    assert cli.capabilities == srv.capabilities == frozenset({"err_detail", "scoped_writes"})
    old_cli, new_srv = connect((), CTL_CAPABILITIES)
    assert old_cli.capabilities == new_srv.capabilities == frozenset()
    new_cli, old_srv = connect(CTL_CAPABILITIES, ())
    assert new_cli.capabilities == old_srv.capabilities == frozenset()


def test_reconnect_may_negotiate_fewer_capabilities() -> None:
    first, _ = connect(CTL_CAPABILITIES, CTL_CAPABILITIES)
    second, _ = connect(CTL_CAPABILITIES, ("scoped_writes",))
    assert first.capabilities == frozenset(CTL_CAPABILITIES)
    assert second.capabilities == frozenset({"scoped_writes"})


def _client_receive(welcome: bytes, offered: tuple[str, ...]) -> tuple[CtlClient, list[Any]]:
    cli = CtlClient(client_name="qp-web", expected_env="paper", expected_execution_group="g1", capabilities=offered)
    cli.start(now_us=1)
    cli.data_to_send()
    return cli, cli.receive_data(welcome, now_us=2)


def test_client_closes_on_capability_superset() -> None:
    cli, events = _client_receive(welcome_frame(capabilities=("err_detail", "scoped_writes")), ("err_detail",))
    assert cli.state == "CLOSED" and cli.capabilities == frozenset()
    assert isinstance(events[-1], CtlClosed) and events[-1].code is CtlCode.E_PROTOCOL


def test_client_rejects_welcome_with_other_proto_minor() -> None:
    cli, events = _client_receive(welcome_frame(proto_minor=2), ())
    assert cli.state == "CLOSED"
    assert isinstance(events[-1], CtlClosed) and events[-1].code is CtlCode.E_MISMATCH
    assert b"proto_minor" in cli.data_to_send()


def test_server_rejects_hello_with_other_proto_minor() -> None:
    srv = CtlServerConn(identity())
    hello = CtlHello(client="c", proto_minor=2, expected_env="paper", expected_execution_group="g1")
    events = srv.receive_data(encode_frame("hello", hello, ts_us=1), now_us=2)
    assert isinstance(events[0], CtlServerClosed) and events[0].code is CtlCode.E_MISMATCH
    body = FrameDecoder().feed(srv.data_to_send())[0]
    assert msgspec.msgpack.decode(decode_envelope(body).p, type=CtlReject).code is CtlCode.E_MISMATCH


def test_unknown_declared_capabilities_are_programming_errors() -> None:
    with pytest.raises(ValueError, match="unknown qp-ctl capabilities"):
        identity(("scoped_writes", "teleport"))
    with pytest.raises(ValueError, match="unknown qp-ctl capabilities"):
        CtlClient(client_name="c", expected_env="e", expected_execution_group="g", capabilities=("teleport",))


def test_response_event_carries_envelope_ts_us() -> None:
    cli, srv = connect()
    rid = cli.request("ping", EmptyParams(), now_us=20)
    srv.receive_data(cli.data_to_send(), now_us=21)
    srv.send_result(rid, OkResult(), now_us=1_765_000_000_123_456)
    events = cli.receive_data(srv.data_to_send(), now_us=23)
    assert isinstance(events[0], CtlResponseReceived) and events[0].ts_us == 1_765_000_000_123_456
    assert CtlResponseReceived(events[0].resp).ts_us is None


# ---------------------------------------------------------------- K-3 error detail


def test_error_detail_roundtrip_and_ok_forbids_detail() -> None:
    cli, srv = connect(("err_detail",), ("err_detail",))
    rid = cli.request("ping", EmptyParams(), now_us=20)
    srv.receive_data(cli.data_to_send(), now_us=21)
    srv.send_error(rid, CtlCode.E_BUSY, now_us=22, detail=CtlErrDetail(operation_id="op-7"))
    resp = cli.receive_data(srv.data_to_send(), now_us=23)[0]
    assert isinstance(resp, CtlResponseReceived)
    assert resp.resp.code is CtlCode.E_BUSY and resp.resp.detail == CtlErrDetail(operation_id="op-7")
    with pytest.raises(ValueError, match="only allowed on ERR"):
        CtlResp(req_id=1, status="OK", detail=CtlErrDetail(reason="X"))
    legacy = msgspec.msgpack.encode({"req_id": 1, "status": "ERR", "code": "E_CONFLICT"})
    assert msgspec.msgpack.decode(legacy, type=CtlResp).detail is None


# ---------------------------------------------------------------- K-4 ScopeKeyStr

BOOK_MAX = "BOOK:" + "S" + "a" * 63 + ":" + "b" * 16


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("A B", True),
        (BOOK_MAX, True),
        ("x" * 96, True),
        ("x" * 97, False),
        (" GLOBAL", False),
        ("GLOBAL ", False),
        ("范围", False),
        ("", False),
    ],
)
def test_scope_key_str_shape(value: str, ok: bool) -> None:
    assert (re.fullmatch(SCOPE_KEY_STR_PATTERN, value) is not None) is ok
    assert len(BOOK_MAX) == 86 and parse_scope_key(BOOK_MAX).kind == "BOOK"


def test_scope_key_str_is_a_superset_of_short_str() -> None:
    for sample in ("GLOBAL", "a" * 64, "ACCOUNT:acct_1", "x y"):
        assert re.fullmatch(SHORT_STR_PATTERN, sample) and re.fullmatch(SCOPE_KEY_STR_PATTERN, sample)


def test_long_scope_decodes_in_views_and_audit_tail_params() -> None:
    row = {
        "pause_id": "p1",
        "scope_type": "BOOK",
        "scope_key": BOOK_MAX,
        "kind": "MANUAL",
        "pause_ver": 1,
        "state": "ACTIVE",
        "reason": "r",
        "created_us": 1,
    }
    assert msgspec.convert(row, PauseRowView).scope_key == BOOK_MAX
    assert msgspec.convert({"scope": BOOK_MAX}, AuditTailParams).scope == BOOK_MAX
    entry = {
        "audit_id": 1,
        "request_key": "web.1",
        "action": "pause",
        "scope_key": BOOK_MAX,
        "os_user": "u",
        "peer_pid": 1,
        "result_code": "OK",
        "ts_us": 1,
    }
    assert msgspec.convert(entry, AuditEntryView).scope_key == BOOK_MAX
    op = {
        "operation_id": "op",
        "request_key": "web.1",
        "action": "strat_stop",
        "scope_key": BOOK_MAX,
        "boot_seq": 1,
        "phase": "FENCE",
        "state": "RUNNING",
        "created_us": 1,
        "updated_us": 1,
    }
    assert msgspec.convert(op, LongOperationView).scope_key == BOOK_MAX
    with pytest.raises(msgspec.ValidationError):
        msgspec.convert({"scope": "x" * 97}, AuditTailParams)


# ---------------------------------------------------------------- K-5 action -> scope table

SCOPE_TABLE = {
    "pause": ({"GLOBAL", "ACCOUNT", "STRATEGY", "BOOK"}, "CHOSEN"),
    "freeze": ({"ACCOUNT", "SYMBOL"}, "PARAMS"),
    "resume": ({"GLOBAL", "ACCOUNT", "STRATEGY", "BOOK"}, "DB"),
    "shutdown_verify": ({"GLOBAL", "ACCOUNT", "STRATEGY", "BOOK"}, "DB"),
    "barrier_close": ({"ACCOUNT"}, "DB"),
    "unfreeze": ({"SYMBOL"}, "DB"),
    "strat_deploy": ({"STRATEGY"}, "PARAMS"),
    "strat_switch": ({"STRATEGY"}, "PARAMS"),
    "strat_start": ({"STRATEGY"}, "PARAMS"),
    "strat_stop": ({"STRATEGY"}, "PARAMS"),
    "strat_restart": ({"STRATEGY"}, "PARAMS"),
    "withdraw": ({"BOOK"}, "PARAMS"),
    "data_restart": ({"GLOBAL"}, "FIXED_GLOBAL"),
    "data_maint": ({"GLOBAL"}, "FIXED_GLOBAL"),
    "shutdown": ({"GLOBAL"}, "FIXED_GLOBAL"),
    "shutdown_abort": ({"GLOBAL"}, "FIXED_GLOBAL"),
}


def test_every_write_matches_the_scope_table() -> None:
    writes = {name: spec for name, spec in ACTIONS.items() if spec.kind == "write"}
    assert set(writes) == set(SCOPE_TABLE)
    for name, spec in writes.items():
        assert (set(spec.scope_kinds), spec.scope_source) == SCOPE_TABLE[name], name
    for name, spec in ACTIONS.items():
        if spec.kind != "write":
            assert (spec.scope_kinds, spec.scope_source) == (frozenset({"GLOBAL"}), "FIXED_GLOBAL"), name


def test_expected_scope_key_and_check_scope() -> None:
    acct = FreezeParams(account_id="acct_1", reason=FreezeReason.OPERATOR)
    sym = FreezeParams(account_id="acct_1", symbol="600519.SH", reason=FreezeReason.OPERATOR)
    wd = WithdrawParams(strategy_id="alpha_1", book="main", generation=1, target_id=2, reason="w")
    start = StratStartParams(strategy_id="alpha_1", generation=1, expected_desired_ver=1)
    assert expected_scope_key("freeze", acct) == "ACCOUNT:acct_1"
    assert expected_scope_key("freeze", sym) == "SYMBOL:acct_1:600519.SH"
    assert expected_scope_key("withdraw", wd) == "BOOK:alpha_1:main"
    assert expected_scope_key("strat_start", start) == "STRATEGY:alpha_1"
    assert expected_scope_key("pause", PauseParams(reason="r")) is None
    assert expected_scope_key("shutdown", PauseParams(reason="r")) == "GLOBAL"
    with pytest.raises(ValueError, match="unknown action"):
        expected_scope_key("nope", acct)
    pause = ACTIONS["pause"]
    assert check_scope(pause, parse_scope_key("BOOK:alpha_1:main"), PauseParams(reason="r"))
    assert not check_scope(pause, parse_scope_key("SYMBOL:acct_1:600519.SH"), PauseParams(reason="r"))
    assert not check_scope(ACTIONS["freeze"], parse_scope_key("ACCOUNT:acct_1"), sym)
    assert check_scope(ACTIONS["barrier_close"], parse_scope_key("ACCOUNT:acct_1"), EmptyParams())
    assert not check_scope(ACTIONS["unfreeze"], parse_scope_key("ACCOUNT:acct_1"), EmptyParams())


def _send(cli: CtlClient, srv: CtlServerConn, action: str, params: msgspec.Struct, meta: CtlRequestMeta) -> Any:
    cli.request(action, params, now_us=30, meta=meta)
    events = srv.receive_data(cli.data_to_send(), now_us=31)
    if events:
        return events[0]
    resp = cli.receive_data(srv.data_to_send(now_us=32), now_us=33)[0]
    assert isinstance(resp, CtlResponseReceived)
    return resp.resp


def test_server_enforces_scope_at_the_envelope() -> None:
    cli, srv = connect()
    start = StratStartParams(strategy_id="alpha_1", generation=1, expected_desired_ver=1)
    ok = _send(cli, srv, "strat_start", start, CtlRequestMeta("STRATEGY:alpha_1", CTX, "web.a"))
    assert isinstance(ok, ValidatedCtlRequest) and ok.scope_key == "STRATEGY:alpha_1"
    for scope in ("GLOBAL", "STRATEGY:beta_1"):
        bad = _send(cli, srv, "strat_start", start, CtlRequestMeta(scope, CTX, "web.b"))
        assert isinstance(bad, CtlResp) and (bad.code, bad.field) == (CtlCode.E_SCOPE, "scope_key")
    sym_pause = _send(
        cli, srv, "pause", PauseParams(reason="r"), CtlRequestMeta("SYMBOL:acct_1:600519.SH", CTX, "web.c")
    )
    assert isinstance(sym_pause, CtlResp) and sym_pause.code is CtlCode.E_SCOPE
    read = _send(cli, srv, "account_gates", AccountOptParams(), CtlRequestMeta("ACCOUNT:acct_1"))
    assert isinstance(read, CtlResp) and read.code is CtlCode.E_SCOPE


def test_digest_still_covers_scope_and_is_unchanged_for_existing_writes() -> None:
    _, a = ctl_params_digest("pause", "GLOBAL", PauseParams(reason="manual pause"))
    _, b = ctl_params_digest("pause", "ACCOUNT:acct_1", PauseParams(reason="manual pause"))
    assert a != b
    golden = msgspec.json.decode((REPO / "golden/ctl/canonical_params.json").read_bytes())
    pause_case = next(c for c in golden["cases"] if c["action"] == "pause")
    assert pause_case["digest"] == a


# ---------------------------------------------------------------- reserved system request keys


def test_system_request_keys_are_rejected_from_external_callers() -> None:
    assert not is_external_request_key("sys:1:x") and is_external_request_key("web.1")
    cli, srv = connect()
    with pytest.raises(ValueError, match="reserved system prefix"):
        cli.request("pause", PauseParams(reason="r"), now_us=1, meta=CtlRequestMeta("GLOBAL", CTX, "sys:3:pause"))
    raw_req = msgspec.msgpack.encode(
        {
            "req_id": 9,
            "action": "pause",
            "ctx": msgspec.to_builtins(CTX),
            "request_key": "sys:3:pause",
            "params": msgspec.Raw(ENC.encode(PauseParams(reason="r"))),
        }
    )
    srv.receive_data(encode_frame("req", msgspec.Raw(raw_req), ts_us=1), now_us=2)
    resp = cli.receive_data(srv.data_to_send(), now_us=3)[0]
    assert isinstance(resp, CtlResponseReceived)
    assert (resp.resp.code, resp.resp.field) == (CtlCode.E_INVALID_PARAMS, "request_key")
    receipt = _send(cli, srv, "audit_receipt", AuditReceiptParams(request_key="sys:3:x"), CtlRequestMeta())
    assert isinstance(receipt, CtlResp) and (receipt.code, receipt.field) == (CtlCode.E_INVALID_PARAMS, "request_key")


# ---------------------------------------------------------------- K-6/K-7/K-9/K-10/K-13 optional fields


def _roundtrip_without_defaults(obj: msgspec.Struct, new_fields: set[str]) -> None:
    raw = msgspec.msgpack.decode(ENC.encode(obj))
    assert isinstance(raw, dict) and not (set(raw) & new_fields)
    assert msgspec.msgpack.decode(ENC.encode(obj), type=type(obj)) == obj


def test_new_optional_fields_stay_off_the_wire_when_unset() -> None:
    cat = StrategyCatalogItem(strategy_id="alpha_1", desired_state="STOPPED", desired_ver=1, cleared=True)
    assert cat.book_ver is None
    _roundtrip_without_defaults(cat, {"book_ver"})
    assert msgspec.msgpack.decode(ENC.encode(msgspec.structs.replace(cat, book_ver=0)))["book_ver"] == 0

    sess = StrategySessionView(strategy_id="alpha_1", process=StrategyProcessView(proc_state="ABSENT"))
    assert (sess.current_targets, sess.loop_lag_ms, sess.data_lag_ms) == ((), None, None)
    _roundtrip_without_defaults(sess, {"current_targets", "loop_lag_ms", "data_lag_ms"})
    ref = CurrentTargetRef(book="main", generation=2, target_id=9, state=TargetState.WORKING, state_ver=3)
    with_target = msgspec.structs.replace(sess, current_targets=(ref,), loop_lag_ms=4, data_lag_ms=0)
    assert msgspec.msgpack.decode(ENC.encode(with_target), type=StrategySessionView) == with_target

    intents = OpenIntentsResult(items=())
    assert (intents.truncated, intents.total) == (None, None)
    _roundtrip_without_defaults(intents, {"truncated", "total"})


def test_barrier_domain_and_segment() -> None:
    legacy = {
        "barrier_id": 1,
        "account_id": "acct_1",
        "scope_level": "ACCOUNT",
        "reason": "manual",
        "state": "MANUAL_HOLD",
        "state_ver": 1,
        "created_us": 1,
        "updated_us": 1,
    }
    old = msgspec.convert(legacy, BarrierRowView)
    assert old.domain is None and old.segment is None
    assert msgspec.msgpack.encode(old) == ENC.encode(msgspec.convert(legacy, BarrierRowView))
    _roundtrip_without_defaults(old, {"domain", "segment"})
    dom = ExecDomain(broker_id="qmt", gateway_id="gw1", identity="id1")
    seg0 = msgspec.structs.replace(old, domain=dom, segment=0)
    assert msgspec.msgpack.decode(ENC.encode(seg0))["segment"] == 0
    seg1 = msgspec.structs.replace(seg0, segment=1)
    assert (seg0.domain, seg0.account_id, seg0.segment) != (seg1.domain, seg1.account_id, seg1.segment)

    wm = WatermarkRowView(
        account_id="acct_1", segment=0, last_applied_seq=1, replay_head_seq=1, verified_seq=1, verified_by="x"
    )
    assert wm.observe_all is None and wm.domain is None
    _roundtrip_without_defaults(wm, {"observe_all", "domain"})
    rm = ReplayMarkRowView(
        account_id="acct_1",
        segment=0,
        broker_session_gen="1:1",
        start_cursor_seq=0,
        cursor_seq=0,
        trusted_origin=True,
        recorded_us=1,
    )
    assert rm.domain is None
    _roundtrip_without_defaults(rm, {"domain"})


# ---------------------------------------------------------------- K-8 BarrierState vs DDL


def test_barrier_state_matches_exec_v1_check_constraint() -> None:
    ddl = (REPO / "packages/qp-exec/src/qp_exec/journal/exec_v1.sql").read_text(encoding="utf-8")
    table = ddl[ddl.index("CREATE TABLE resync_barriers") :]
    m = re.search(r"state\s+TEXT\s+NOT NULL CHECK \(state IN \(\s*([^)]*)\)", table)
    assert m is not None
    ddl_states = re.findall(r"'([A-Z_0-9]+)'", m.group(1))
    assert ddl_states == [s.value for s in BarrierState]
    assert BarrierRowView.__annotations__["state"] == "ShortStr"


# ---------------------------------------------------------------- K-11 resume_preview


def _leg(symbol: str, held: tuple[int, int] | None = None) -> PreviewLeg:
    if held is None:
        return PreviewLeg(symbol=symbol)
    return PreviewLeg(symbol=symbol, barrier_id=held[0], barrier_state_ver=held[1])


def _path(legs: tuple[PreviewLeg, ...], blockers: tuple[Any, ...] = (), **kw: Any) -> PreviewPath:
    new_blockers = tuple(b for b in blockers if b not in PREVIEW_TARGET_ONLY_BLOCKERS)
    return PreviewPath(
        strategy_id="alpha_1",
        book="main",
        account_id="acct_1",
        blockers=blockers,
        new_target_blockers=new_blockers,
        legs=legs,
        legs_total=len(legs),
        may_trade=blockers == (),
        open_for_new=new_blockers == (),
        **kw,
    )


def _view(
    paths: tuple[PreviewPath, ...], *, as_of_us: int = 1, symbol_barriers: tuple[PreviewBarrierRef, ...] = ()
) -> ResumePreviewView:
    view = ResumePreviewView(
        pause=PreviewPause(pause_id="p-1", kind=PauseKind.MANUAL, scope_key="GLOBAL", pause_ver=2),
        lifecycle_state=ExecLifecycleState.RUNNING,
        exec_state=ExecState.READY,
        as_of_us=as_of_us,
        complete=True,
        accounts=(
            PreviewAccount(
                account_id="acct_1", readiness=Readiness.READY, unknown_cnt=0, symbol_barriers=symbol_barriers
            ),
        ),
        strategies=(
            PreviewStrategy(
                strategy_id="alpha_1",
                active_generation=2,
                desired_state="RUNNING",
                proc_state="LIVE",
                lease_live=True,
                target=PreviewTarget(book="main", generation=2, target_id=9, state=TargetState.WORKING, state_ver=4),
            ),
        ),
        paths=paths,
        last_gate=any(p.may_trade or p.open_for_new for p in paths),
        evidence_digest="0" * 64,
    )
    return with_resume_preview_digest(view)


def test_preview_digest_ignores_as_of_and_itself() -> None:
    a = _view((_path((_leg("000001.SZ", (11, 1)), _leg("600519.SH"))),), as_of_us=1)
    b = _view((_path((_leg("000001.SZ", (11, 1)), _leg("600519.SH"))),), as_of_us=999)
    assert a.evidence_digest == b.evidence_digest == resume_preview_digest(a)
    assert resume_preview_digest(msgspec.structs.replace(a, evidence_digest="f" * 64)) == a.evidence_digest


def test_preview_digest_tracks_per_leg_barrier_identity() -> None:
    on_a = _view((_path((_leg("000001.SZ", (11, 1)), _leg("600519.SH")), partial=("SOME_LEGS_SYMBOL_HELD",)),))
    on_b = _view((_path((_leg("000001.SZ"), _leg("600519.SH", (11, 1))), partial=("SOME_LEGS_SYMBOL_HELD",)),))
    bumped = _view((_path((_leg("000001.SZ", (11, 2)), _leg("600519.SH")), partial=("SOME_LEGS_SYMBOL_HELD",)),))
    assert len({on_a.evidence_digest, on_b.evidence_digest, bumped.evidence_digest}) == 3
    held = PreviewBarrierRef(barrier_id=11, state_ver=1, state="MANUAL_HOLD", symbol="000001.SZ")
    with_acct = _view(on_a.paths, symbol_barriers=(held,))
    assert with_acct.evidence_digest != on_a.evidence_digest
    blocked = _view((_path(on_a.paths[0].legs, ("OTHER_PAUSE",)),))
    assert blocked.evidence_digest != on_a.evidence_digest and blocked.last_gate is False


def test_all_legs_held_blocks_current_target_but_not_new_targets() -> None:
    p = _path((_leg("000001.SZ", (11, 1)),), ("ALL_LEGS_SYMBOL_HELD",))
    assert (p.may_trade, p.open_for_new, p.new_target_blockers) == (False, True, ())
    assert _view((p,)).last_gate is True


_OK_PATH: dict[str, Any] = {"may_trade": True, "blockers": (), "new_target_blockers": (), "open_for_new": True}


@pytest.mark.parametrize(
    "bad",
    [
        {**_OK_PATH, "blockers": ("OTHER_PAUSE",), "new_target_blockers": ("OTHER_PAUSE",), "open_for_new": False},
        {
            "may_trade": False,
            "blockers": ("TARGET_EXPIRED",),
            "new_target_blockers": ("TARGET_EXPIRED",),
            "open_for_new": False,
        },
        {**_OK_PATH, "open_for_new": False},
        {**_OK_PATH, "legs_total": 0, "legs": (PreviewLeg(symbol="000001.SZ"),)},
        {**_OK_PATH, "legs": (PreviewLeg(symbol="600519.SH"), PreviewLeg(symbol="000001.SZ")), "legs_total": 2},
    ],
)
def test_preview_path_invariants(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        PreviewPath(strategy_id="alpha_1", book="main", account_id="acct_1", **bad)


def test_preview_view_invariants() -> None:
    good = _view((_path((_leg("000001.SZ"),)),))
    with pytest.raises(ValueError, match="last_gate"):
        msgspec.structs.replace(good, last_gate=False)
    with pytest.raises(ValueError, match="incomplete_reason"):
        msgspec.structs.replace(good, complete=False)
    with pytest.raises(ValueError, match="MANUAL"):
        msgspec.structs.replace(good, pause=msgspec.structs.replace(good.pause, kind=PauseKind.SHUTDOWN))
    partial = msgspec.structs.replace(good.paths[0], legs_total=5)
    with pytest.raises(ValueError, match="complete preview lists every leg"):
        msgspec.structs.replace(good, paths=(partial,))
    truncated = msgspec.structs.replace(good, paths=(partial,), complete=False, incomplete_reason="LEGS_OVER_LIMIT")
    assert truncated.complete is False
    with pytest.raises(ValueError, match="set together"):
        PreviewLeg(symbol="000001.SZ", barrier_id=1)


def test_preview_view_decodes_with_validation() -> None:
    good = _view((_path((_leg("000001.SZ"),)),))
    raw = msgspec.to_builtins(good)
    assert msgspec.convert(raw, ResumePreviewView) == good
    raw["last_gate"] = False
    with pytest.raises(msgspec.ValidationError):
        msgspec.convert(raw, ResumePreviewView)


def test_preview_registered_as_read_only_actions() -> None:
    for name, params in (("resume_preview", ResumePreviewParams), ("audit_receipt", AuditReceiptParams)):
        spec = ACTIONS[name]
        assert (spec.kind, spec.idempotency, spec.long_op, spec.web_allowed) == ("read", "none", False, True)
        assert spec.params_type is params
    assert len(ACTIONS) == 42


# ---------------------------------------------------------------- K-12 audit_receipt


def _entry(action: str, key: str = "web.1") -> AuditEntryView:
    return AuditEntryView(
        audit_id=5,
        request_key=key,
        action=action,
        scope_key="GLOBAL",
        os_user="u",
        peer_pid=1,
        result_code="OK",
        ts_us=1,
    )


def test_receipt_not_found_encodes_four_keys() -> None:
    r = AuditReceiptView(request_key="web.1", state="NOT_FOUND", boot_seq=3, as_of_us=7)
    assert set(msgspec.msgpack.decode(ENC.encode(r))) == {"request_key", "state", "boot_seq", "as_of_us"}
    with pytest.raises(ValueError, match="NOT_FOUND"):
        AuditReceiptView(request_key="web.1", state="NOT_FOUND", boot_seq=3, as_of_us=7, ok=OkResult())


def test_receipt_committed_requires_exactly_one_matching_result() -> None:
    base: dict[str, Any] = {
        "request_key": "web.1",
        "state": "COMMITTED",
        "boot_seq": 3,
        "as_of_us": 7,
        "same_boot": True,
        "entry": _entry("pause"),
        "digest": "c" * 64,
    }
    ok = AuditReceiptView(**base, pause=PauseResult(pause_id="p1", pause_ver=1, audit_id=5))
    assert msgspec.msgpack.decode(ENC.encode(ok), type=AuditReceiptView) == ok
    with pytest.raises(ValueError, match="exactly one"):
        AuditReceiptView(**base)
    with pytest.raises(ValueError, match="exactly one"):
        AuditReceiptView(**base, pause=PauseResult(pause_id="p1", pause_ver=1, audit_id=5), ok=OkResult())
    with pytest.raises(ValueError, match="projects into"):
        AuditReceiptView(**base, ok=OkResult())
    with pytest.raises(ValueError, match="requires same_boot"):
        AuditReceiptView(**{**base, "digest": None}, pause=PauseResult(pause_id="p1", pause_ver=1, audit_id=5))
    with pytest.raises(ValueError, match="entry.request_key"):
        AuditReceiptView(
            **{**base, "entry": _entry("pause", "web.2")}, pause=PauseResult(pause_id="p", pause_ver=1, audit_id=5)
        )
    started = AuditReceiptView(
        **{**base, "entry": _entry("strat_start")}, accepted=AcceptedOpResult(operation_id="op-1", audit_id=5)
    )
    assert started.accepted is not None


def test_receipt_projection_covers_every_write() -> None:
    writes = {name for name, spec in ACTIONS.items() if spec.kind == "write"}
    assert set(RECEIPT_FIELD_BY_ACTION) == writes
    assert set(RECEIPT_FIELD_BY_ACTION.values()) == set(RECEIPT_RESULT_FIELDS)


def test_runtime_data_view_config_sha256_is_optional_and_omitted_when_unset() -> None:
    from qp_contracts.model.ctl_views import ObsStatus, RuntimeDataView

    base = RuntimeDataView(obs=ObsStatus(state="OK", sampled_us=1), proc_state="LIVE")
    legacy = msgspec.msgpack.encode(base)
    assert "config_sha256" not in msgspec.msgpack.decode(legacy)  # unset: same bytes as before the field existed
    assert msgspec.msgpack.decode(legacy, type=RuntimeDataView).config_sha256 is None
    sha = "cd" * 32
    wire = msgspec.msgpack.encode(msgspec.structs.replace(base, config_sha256=sha))
    assert msgspec.msgpack.decode(wire, type=RuntimeDataView).config_sha256 == sha
    bad = msgspec.msgpack.encode({**msgspec.msgpack.decode(legacy), "config_sha256": "CD" * 32})
    with pytest.raises(msgspec.ValidationError):
        msgspec.msgpack.decode(bad, type=RuntimeDataView)
