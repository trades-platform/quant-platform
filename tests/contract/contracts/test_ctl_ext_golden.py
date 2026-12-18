"""Replay the qp-ctl extension golden vectors (scope matrix, capability handshakes, resume_preview digests)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import msgspec

from qp_contracts.ctl.actions import ACTIONS, check_scope, expected_scope_key
from qp_contracts.ctl.canonical import resume_preview_digest
from qp_contracts.ctl.client import CtlClient, CtlClosed
from qp_contracts.ctl.messages import CTL_CAPABILITIES, CTL_PROTO_MINOR, CtlHello, CtlResp
from qp_contracts.ctl.scope import parse_scope_key
from qp_contracts.ctl.server import CtlServerConn, CtlServerIdentity
from qp_contracts.enums import ExecLifecycleState
from qp_contracts.model.ctl_views import ResumePreviewView
from qp_contracts.wire.frame import FrameDecoder, decode_envelope

GOLDEN = Path(__file__).resolve().parents[3] / "golden" / "ctl"
DB_ID = "0123456789abcdef0123456789abcdef"


def _load(name: str) -> Any:
    return json.loads((GOLDEN / name).read_text(encoding="utf-8"))


def _decode_frame(hex_frame: str, cls: type[Any]) -> Any:
    body = FrameDecoder().feed(bytes.fromhex(hex_frame))[0]
    return msgspec.msgpack.decode(decode_envelope(body).p, type=cls)


def test_actions_golden_lists_scope_columns() -> None:
    actions = _load("actions.json")
    assert actions["count"] == len(ACTIONS) == 42
    for row in actions["actions"]:
        spec = ACTIONS[row["name"]]
        assert row["scope_kinds"] == sorted(spec.scope_kinds)
        assert row["scope_source"] == spec.scope_source


def test_write_scope_matrix_replays() -> None:
    rows = _load("write_scopes.json")["writes"]
    assert {r["action"] for r in rows} == {n for n, s in ACTIONS.items() if s.kind == "write"}
    for row in rows:
        spec = ACTIONS[row["action"]]
        params = msgspec.convert(row["params"], spec.params_type)
        assert expected_scope_key(row["action"], params) == row["expected_scope_key"]
        accepted = [c["scope_key"] for c in row["cases"] if c["accepted"]]
        assert accepted, row["action"]
        for case in row["cases"]:
            assert check_scope(spec, parse_scope_key(case["scope_key"]), params) is case["accepted"], case


def test_capability_handshakes_replay() -> None:
    golden = _load("capabilities.json")
    assert golden["proto_minor"] == CTL_PROTO_MINOR == golden["proto_minor_absent"]
    assert golden["capabilities"] == list(CTL_CAPABILITIES)
    for name in ("both_new", "old_client_new_server", "new_client_old_server"):
        flow = golden["flows"][name]
        srv = CtlServerConn(
            CtlServerIdentity(
                env="paper",
                execution_group="g1",
                db_id=DB_ID,
                boot_seq=1,
                exec_boot_id="fedcba9876543210fedcba9876543210",
                lifecycle_state=ExecLifecycleState.RUNNING,
                capabilities=tuple(flow["server_capabilities"]),
            )
        )
        srv.receive_data(bytes.fromhex(flow["hello_hex"]), now_us=1_760_000_000_000_001)
        assert srv.data_to_send(now_us=1_760_000_000_000_002).hex() == flow["welcome_hex"], name
        assert sorted(srv.capabilities) == flow["server_negotiated"] == flow["negotiated"]
        cli = CtlClient(
            client_name="qp-web",
            expected_env="paper",
            expected_execution_group="g1",
            expected_db_id=DB_ID,
            capabilities=tuple(flow["client_capabilities"]),
        )
        cli.start(now_us=1_760_000_000_000_000)
        assert cli.data_to_send().hex() == flow["hello_hex"]
        cli.receive_data(bytes.fromhex(flow["welcome_hex"]), now_us=1_760_000_000_000_003)
        assert sorted(cli.capabilities) == flow["negotiated"] and cli.state == flow["client_state"]

    for name in ("superset_welcome", "welcome_minor_2"):
        flow = golden["flows"][name]
        cli = CtlClient(
            client_name="qp-web",
            expected_env="paper",
            expected_execution_group="g1",
            capabilities=tuple(flow["offered"]),
        )
        cli.start(now_us=1)
        cli.data_to_send()
        events = cli.receive_data(bytes.fromhex(flow["welcome_hex"]), now_us=2)
        closed = [e for e in events if isinstance(e, CtlClosed)]
        assert cli.state == flow["client_state"] == "CLOSED"
        assert closed and closed[0].code.value == flow["close_code"]

    legacy = _decode_frame(golden["legacy_hello_hex"], CtlHello)
    assert legacy.proto_minor == 1 and legacy.capabilities == ()
    assert _decode_frame(golden["minor_2_hello_hex"], CtlHello).proto_minor == 2
    err = _decode_frame(golden["err_detail_resp_hex"], CtlResp)
    assert err.status == "ERR" and err.detail is not None and err.detail.operation_id == "op-7"


def test_resume_preview_digests_replay() -> None:
    cases = {c["name"]: c for c in _load("resume_preview.json")["cases"]}
    for case in cases.values():
        view = msgspec.convert(case["view"], ResumePreviewView)
        assert resume_preview_digest(view) == case["evidence_digest"] == view.evidence_digest
    digest = {name: c["evidence_digest"] for name, c in cases.items()}
    assert digest["base"] == digest["later_as_of"]
    assert len({digest["base"], digest["hold_moved_to_other_leg"], digest["hold_state_ver_bumped"]}) == 3
