"""Contract tests verifying committed JSON Schemas and every golden vector file."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import msgspec

from qp_contracts.ctl.actions import ACTIONS
from qp_contracts.ctl.client import CtlClient
from qp_contracts.ctl.messages import CTL_MESSAGES
from qp_contracts.ctl.scope import format_scope_key, parse_scope_key
from qp_contracts.ctl.server import CtlServerConn, CtlServerIdentity
from qp_contracts.enums import (
    AccountType,
    BizGroup,
    ExecLifecycleState,
    InstrumentClass,
    PauseKind,
    PriceType,
)
from qp_contracts.ids import format_cancel_key, format_cid, is_valid, parse_client_key
from qp_contracts.lifecycle import ShutdownDrainCheck, decide_drain_commit, plan_cold_start
from qp_contracts.link.connection import LinkConnection
from qp_contracts.link.messages import MESSAGES as LINK_MESSAGES
from qp_contracts.money import MoneyError, to_e4
from qp_contracts.rules import (
    FeeComponent,
    FeeSchedule,
    PriceCheck,
    RuleError,
    at_us,
    bar_windows,
    check_buy_qty,
    check_limit_price,
    check_sell_qty,
    classify_symbol,
    fee_est_e4,
    fee_upper_bound_e4,
    limits_valid,
    resolve_biz,
    validate_price_fields,
    weight_to_shares,
    window_for_event_us,
)
from qp_contracts.wire.errors import WireError
from qp_contracts.wire.frame import FrameDecoder, decode_envelope, encode_frame

REPO_ROOT = Path(__file__).resolve().parents[3]
SCHEMAS_DIR = REPO_ROOT / "schemas"
GOLDEN_DIR = REPO_ROOT / "golden"


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def test_schemas_cover_all_protocol_and_action_types() -> None:
    link_schema = _load(SCHEMAS_DIR / "qp_link.schema.json")
    assert link_schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    for cls in LINK_MESSAGES.values():
        assert cls.__name__ in link_schema["types"]

    ctl_schema = _load(SCHEMAS_DIR / "qp_ctl.schema.json")
    for cls in CTL_MESSAGES.values():
        assert cls.__name__ in ctl_schema["types"]
    for spec in ACTIONS.values():
        assert spec.params_type.__name__ in ctl_schema["types"]
        assert spec.result_type.__name__ in ctl_schema["types"]

    cfg_schema = _load(SCHEMAS_DIR / "book_config.schema.json")
    assert {"BookConfig", "GenerationSpec", "PlatformConfigView"}.issubset(cfg_schema["types"])


def test_golden_money_and_rules_recompute_exact() -> None:
    m_data = _load(GOLDEN_DIR / "money/to_e4.json")
    for case in m_data["cases"]:
        raw = Decimal(case["input"]) if case["kind"] == "decimal" else case["input"]
        if "ok" in case:
            assert to_e4(raw) == case["ok"]
        else:
            try:
                to_e4(raw)
                raise AssertionError(f"expected MoneyError for {case}")
            except MoneyError as exc:
                assert exc.kind == case["err_kind"]

    for case in _load(GOLDEN_DIR / "rules/ids.json")["cases"]:
        assert is_valid(case["kind"], case["value"]) is case["valid"]

    for case in _load(GOLDEN_DIR / "rules/client_keys.json")["cases"]:
        if "cid" in case:
            assert format_cid(case["trading_day"], case["actor_no"], case["seq"]) == case["cid"]
            assert format_cancel_key(case["trading_day"], case["actor_no"], case["seq"]) == case["cancel_key"]
            assert list(parse_client_key(case["cid"])) == case["parsed_cid"]
            assert list(parse_client_key(case["cancel_key"])) == case["parsed_cancel"]

    for case in _load(GOLDEN_DIR / "rules/classify.json")["cases"]:
        assert classify_symbol(case["symbol"]).value == case["class"]

    lots = _load(GOLDEN_DIR / "rules/lots.json")
    for case in lots["buy_cases"]:
        err = check_buy_qty(InstrumentClass(case["inst_class"]), case["qty"])
        assert (err is None) == (case["err"] is None)
    for case in lots["sell_cases"]:
        err = check_sell_qty(InstrumentClass(case["inst_class"]), case["qty"], case["held_qty"])
        assert (err is None) == (case["err"] is None)

    for case in _load(GOLDEN_DIR / "rules/limits.json")["cases"]:
        assert limits_valid(case["down_e4"], case["up_e4"]) is case["limits_valid"]
        err = check_limit_price(case["px_e4"], case["tick_e4"], case["down_e4"], case["up_e4"])
        assert (err.code if err else None) == (case["err"]["code"] if case["err"] else None)

    for case in _load(GOLDEN_DIR / "rules/price_fields.json")["cases"]:
        ic = InstrumentClass(case["inst_class"])
        pt = PriceType(case["price_type"])
        res = validate_price_fields(
            PriceCheck(
                price_type=pt,
                exchange=case["exchange"],
                inst_class=ic,
                tick_e4=10 if ic is InstrumentClass.CB else 100,
                price_e4=100_000 if pt is PriceType.LIMIT else None,
                protect_price_e4=case["protect_price_e4"],
            )
        )
        if "ok" in case:
            assert not isinstance(res, RuleError) and list(res) == case["ok"]
        else:
            assert isinstance(res, RuleError) and res.code == case["err"]["code"]

    for case in _load(GOLDEN_DIR / "rules/biz.json")["cases"]:
        res_b = resolve_biz(AccountType(case["account_type"]), BizGroup(case["group"]))
        if "biz" in case:
            assert not isinstance(res_b, RuleError) and res_b.value == case["biz"]
        else:
            assert isinstance(res_b, RuleError)

    for case in _load(GOLDEN_DIR / "rules/weights.json")["weight_cases"]:
        assert weight_to_shares(case["weight_e8"], case["capital_e4"], case["ref_px_e4"]) == case["out"]

    sched = FeeSchedule(
        schedule_id="cn_a_std",
        components=(
            FeeComponent(name="COMMISSION", side="BOTH", rate_e8=25_000, min_e4=50_000),
            FeeComponent(name="STAMP_DUTY", side="SELL", rate_e8=50_000, min_e4=0),
            FeeComponent(name="TRANSFER_FEE", side="BOTH", rate_e8=1_000, min_e4=0),
        ),
    )
    for case in _load(GOLDEN_DIR / "rules/fees.json")["cases"]:
        ub = fee_upper_bound_e4(sched, case["side"], case["px_e4"], case["qty"], n_orders=case["n_orders"])
        assert ub == case["upper_bound_e4"]
        assert fee_est_e4(sched, case["side"], case["px_e4"], case["qty"]) == case["est_e4"]

    trig = _load(GOLDEN_DIR / "rules/triggers.json")
    for case in trig["at_us_cases"]:
        assert at_us(case["day"], case["hms"]) == case["us"]
    assert [list(pair) for pair in bar_windows(trig["day"], "5m")] == trig["windows_5m"]
    assert [list(pair) for pair in bar_windows(trig["day"], "60m")] == trig["windows_60m"]
    for case in trig["event_routing"]:
        got = window_for_event_us(trig["day"], case["period"], at_us(trig["day"], case["hms"]))
        assert (list(got) if got is not None else None) == case["win"]


def test_golden_link_frames_sessions_and_invalid_vectors() -> None:
    link_by_tag: dict[str, list[type[msgspec.Struct]]] = {}
    for (_, tag), cls in LINK_MESSAGES.items():
        link_by_tag.setdefault(tag, []).append(cls)

    for item in _load(GOLDEN_DIR / "link/frames.json")["frames"]:
        raw = bytes.fromhex(item["hex"])
        bodies = FrameDecoder().feed(raw)
        assert len(bodies) == 1
        env = decode_envelope(bodies[0])
        assert env.v == 1 and env.t == item["t"] and env.id == item["id"]
        decoded_ok = False
        for cls in link_by_tag[env.t]:
            try:
                payload = msgspec.msgpack.decode(env.p, type=cls)
                reencoded = encode_frame(env.t, payload, ts_us=env.ts_us, frame_id=env.id)  # type: ignore[arg-type]
                assert reencoded == raw
                decoded_ok = True
                break
            except (msgspec.DecodeError, msgspec.ValidationError):
                continue
        assert decoded_ok, f"failed to decode/roundtrip link frame {item['t']}"

    sess = _load(GOLDEN_DIR / "link/session_basic.json")
    srv = LinkConnection("server", now_us=1_760_000_000_000_000)
    hst = LinkConnection("host", now_us=1_760_000_000_000_000)
    for idx, step in enumerate(sess["steps"], start=1):
        raw = bytes.fromhex(step["hex"])
        ts = 1_760_000_000_000_000 + idx * 10
        if step["from"] == "server":
            if srv.state == "AWAIT_INIT":
                srv.state = "AWAIT_HELLO"
            elif srv.state == "HELLO_RECEIVED":
                srv.state = "OPEN"
            evs = hst.receive_data(raw, now_us=ts)
            if hst.state == "INIT_RECEIVED":
                hst.state = "AWAIT_WELCOME"
        else:
            evs = srv.receive_data(raw, now_us=ts)
        assert [type(e).__name__ for e in evs] == step["events"]
    assert srv.state == sess["final_server_state"]

    for case in _load(GOLDEN_DIR / "link/invalid.json")["cases"]:
        raw = bytes.fromhex(case["hex"])
        dec = FrameDecoder()
        got: str | None = None
        try:
            for b in dec.feed(raw):
                decode_envelope(b)
        except WireError as exc:
            got = exc.code.value
        assert got == case["wire_code"], f"case {case['name']}: got {got}, expected {case['wire_code']}"


def test_golden_ctl_and_lifecycle_vectors() -> None:
    for case in _load(GOLDEN_DIR / "ctl/scope_keys.json")["cases"]:
        if "ok" in case:
            sc = parse_scope_key(case["raw"])
            assert format_scope_key(sc) == case["ok"]["formatted"]
        else:
            try:
                parse_scope_key(case["raw"])
                raise AssertionError(f"expected ValueError for {case['raw']}")
            except ValueError:
                pass

    for case in _load(GOLDEN_DIR / "ctl/canonical_params.json")["cases"]:
        assert "MUST_NOT_APPEAR_IN_CANONICAL" not in case["canonical"]

    assert _load(GOLDEN_DIR / "ctl/actions.json")["count"] == len(ACTIONS)

    ctl_by_tag: dict[str, type[msgspec.Struct]] = {tag: cls for (_, tag), cls in CTL_MESSAGES.items()}
    for item in _load(GOLDEN_DIR / "ctl/frames.json")["frames"]:
        raw = bytes.fromhex(item["hex"])
        bodies = FrameDecoder().feed(raw)
        assert len(bodies) == 1
        env = decode_envelope(bodies[0])
        payload = msgspec.msgpack.decode(env.p, type=ctl_by_tag[env.t])
        assert encode_frame(env.t, payload, ts_us=env.ts_us, frame_id=env.id) == raw  # type: ignore[arg-type]

    hs = _load(GOLDEN_DIR / "ctl/handshake.json")
    ident = CtlServerIdentity(
        env="paper",
        execution_group="g1",
        db_id="0123456789abcdef0123456789abcdef",
        boot_seq=1,
        exec_boot_id="fedcba9876543210fedcba9876543210",
        lifecycle_state=ExecLifecycleState.RUNNING,
    )
    srv = CtlServerConn(ident)
    evs_h = srv.receive_data(bytes.fromhex(hs["ok_flow"]["hello_hex"]), now_us=1_760_000_000_000_001)
    assert [type(e).__name__ for e in evs_h] == hs["ok_flow"]["server_hello_events"]
    cli = CtlClient(
        client_name="qp-cli",
        expected_env="paper",
        expected_execution_group="g1",
        expected_db_id="0123456789abcdef0123456789abcdef",
    )
    cli.start(now_us=1_760_000_000_000_000)
    cli.data_to_send()
    evs_w = cli.receive_data(bytes.fromhex(hs["ok_flow"]["welcome_hex"]), now_us=1_760_000_000_000_003)
    assert [type(e).__name__ for e in evs_w] == hs["ok_flow"]["client_welcome_events"]

    for case in _load(GOLDEN_DIR / "lifecycle/drain_decisions.json")["cases"]:
        chk = msgspec.convert(case["input"], type=ShutdownDrainCheck)
        assert msgspec.structs.asdict(decide_drain_commit(chk)) == case["decision"]

    for case in _load(GOLDEN_DIR / "lifecycle/cold_start.json")["cases"]:
        plan = plan_cold_start(
            case["prev_state"],
            case["prev_clean"],
            frozenset(PauseKind(k) for k in case["active_global_kinds"]),
        )
        assert plan.case == case["case"]
        assert (plan.insert_global_pause.value if plan.insert_global_pause else None) == case["insert_global_pause"]
        assert plan.manual_hold_all_accounts is case["manual_hold_all_accounts"]
        assert plan.last_run_prev_exit == case["last_run_prev_exit"]
