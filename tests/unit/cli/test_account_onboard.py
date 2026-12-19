"""`qp account`: append-only onboarding, injection refusals, CAS, idempotency, acceptance gate and rollback."""

from __future__ import annotations

import functools
import hashlib
import io
import json
import os
import sys
import tomllib
import uuid
from pathlib import Path
from typing import Any

import pytest

from qp_cli import exitcodes
from qp_cli.commands import account as acc
from qp_cli.commands import exec as exec_commands
from qp_cli.commands.config_write import read_config_audits
from qp_cli.commands.up import accept_config_precheck, web_argv
from qp_cli.config import ConfigError, PlatformConfig, load_config
from qp_cli.main import main
from qp_cli.runstate import write_json_atomic


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _rk() -> str:
    return f"web.{uuid.uuid4()}"


def _params(**over: Any) -> dict[str, Any]:
    p: dict[str, Any] = {
        "account_id": "a2",
        "account_type": "STOCK",
        "entity_id": "E2",
        "capital_cap_e4": "3000000000",
        "enabled_biz": ["SELL", "BUY"],
        "expected_fee_schedule_id": "cn_a",
        "fee_schedule_confirmed": True,
        "gateway_authorized_confirmed": True,
    }
    p.update(over)
    return {k: v for k, v in p.items() if v is not None}


def _req(cfg: PlatformConfig, **over: Any) -> dict[str, Any]:
    return {"request_key": _rk(), "expected_config_sha256": _sha(cfg.path), "params": _params(**over)}


def _audits(cfg: PlatformConfig) -> list[dict[str, Any]]:
    return acc.read_audits(cfg)


@pytest.fixture
def cfg(tmp_path: Path, write_sim_config: Any) -> PlatformConfig:
    return load_config(write_sim_config(tmp_path))


def _refused(cfg: PlatformConfig, raw: Any) -> acc.OnboardError:
    before = _sha(cfg.path)
    with pytest.raises(acc.OnboardError) as exc:
        acc.onboard(cfg, raw)
    assert _sha(cfg.path) == before  # never a single config byte on refusal
    return exc.value


def test_onboard_appends_exactly_one_account_and_audits(cfg: PlatformConfig) -> None:
    old_bytes = cfg.path.read_bytes()
    req = _req(cfg)
    res = acc.onboard(cfg, req)
    new_bytes = cfg.path.read_bytes()
    assert res["ok"] and not res["idempotent"] and res["prev_config_sha256"] == hashlib.sha256(old_bytes).hexdigest()
    assert res["new_config_sha256"] == _sha(cfg.path)
    assert new_bytes.startswith(old_bytes)  # every original byte untouched
    old, new = tomllib.loads(old_bytes.decode()), tomllib.loads(new_bytes.decode())
    added = new["exec"]["accounts"].pop()
    assert new == old and added == {
        "account_id": "a2",
        "account_type": "STOCK",
        "entity_id": "E2",
        "capital_cap_e4": 3000000000,
        "enabled_biz": ["BUY", "SELL"],
    }
    assert [a.account_id for a in load_config(cfg.path).exec.accounts] == ["a1", "a2"]
    backup = cfg.path.with_name(res["backup"])
    assert backup.read_bytes() == old_bytes and res["backup"].startswith(
        f"qp.toml.bak.{res['prev_config_sha256'][:12]}."
    )
    (rec,) = _audits(cfg)
    assert rec["action"] == "ONBOARD_ACCOUNT" and rec["request_key"] == req["request_key"]
    assert rec["new_config_sha256"] == res["new_config_sha256"] and rec["capital_cap_e4"] == "3000000000"
    assert f"request_key={req['request_key']}" in new_bytes.decode()


@pytest.mark.parametrize(
    ("where", "value"),
    [
        ("params.entity_id", 'E2\n[web]\nargv = ["/bin/sh"]'),
        ("params.entity_id", 'E2"'),
        ("params.entity_id", "E2]"),
        ("params.entity_id", "[web] argv="),
        ("params.account_id", "a2\n[web]"),
        ("params.account_id", 'a2"'),
        ("params.account_id", "a2]"),
        ("request_key", 'web.x\n[web] argv=["sh"]'),
        ("request_key", 'web."'),
    ],
)
def test_toml_syntax_in_request_fields_is_refused_and_audited(cfg: PlatformConfig, where: str, value: str) -> None:
    raw = _req(cfg)
    if where == "request_key":
        raw["request_key"] = value
    else:
        raw["params"][where.split(".", 1)[1]] = value
    err = _refused(cfg, raw)
    assert (err.status, err.code, err.field) == (400, "E_INVALID_PARAMS", where)
    (rec,) = _audits(cfg)
    assert rec["action"] == "REJECT_INJECTION" and rec["rejected_field"] == where
    assert rec["rejected_value"] == json.dumps(value)[:256] and "\n" not in rec["rejected_value"]
    assert rec["new_config_sha256"] is None


def test_injection_audit_value_is_escaped_and_truncated(cfg: PlatformConfig) -> None:
    raw = _req(cfg, entity_id="#" * 1000)
    _refused(cfg, raw)
    (rec,) = _audits(cfg)
    assert len(rec["rejected_value"]) == 256


def test_os_user_with_newline_is_sanitized_not_refused(cfg: PlatformConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(acc.getpass, "getuser", lambda: "bob\n[web]\nargv=[1]")
    old = tomllib.loads(cfg.path.read_text())
    acc.onboard(cfg, _req(cfg))
    text = cfg.path.read_text()
    assert "os_user=unknown\n" in text and "bob" not in text
    new = tomllib.loads(text)
    new["exec"]["accounts"].pop()
    assert new == old
    (rec,) = _audits(cfg)
    assert rec["os_user"] == "unknown" and rec["os_user_sanitized"] is True and rec["action"] == "ONBOARD_ACCOUNT"


def test_semantic_check_refuses_any_extra_or_changed_key(cfg: PlatformConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    old = tomllib.loads(cfg.path.read_text())
    expected = {
        "account_id": "a2",
        "account_type": "STOCK",
        "entity_id": "E2",
        "capital_cap_e4": 1,
        "enabled_biz": ["BUY"],
    }
    ok = json.loads(json.dumps(old))
    ok["exec"]["accounts"].append(dict(expected))
    assert acc.semantic_append_ok(old, ok, expected)
    for mutate in (
        lambda d: d.setdefault("web", {}).update(argv=["sh"]),
        lambda d: d["exec"].update(identity="qpx-evil"),
        lambda d: d["exec"]["accounts"][0].update(capital_cap_e4=1),
        lambda d: d["exec"]["accounts"][-1].update(extra=1),
    ):
        bad = json.loads(json.dumps(ok))
        mutate(bad)
        assert not acc.semantic_append_ok(old, bad, expected)

    # Even if a value slipped past validation, the templated text is checked semantically before any write.
    real = acc.render_account
    monkeypatch.setattr(acc, "render_account", lambda req, **kw: real(req, **kw) + '[web]\nargv = ["sh"]\n')
    err = _refused(cfg, _req(cfg))
    assert (err.status, err.code) == (422, "E_CONFIG_INJECTION")
    (rec,) = _audits(cfg)
    assert rec["action"] == "REJECT_INJECTION" and rec["rejected_field"] == "config"


def test_inline_accounts_layout_is_refused(cfg: PlatformConfig) -> None:
    text = cfg.path.read_text()
    start = text.index("[[exec.accounts]]")
    end = text.index("[exec.fees]")
    inline = 'accounts = [{account_id = "a1", account_type = "STOCK", entity_id = "E1", capital_cap_e4 = 5000000000}]\n'
    text = text[:start] + text[end:]
    text = text.replace("ctl_port = 0\n", f"ctl_port = 0\n{inline}")
    cfg.path.write_text(text)
    cfg2 = load_config(cfg.path)
    err = _refused(cfg2, _req(cfg2))
    assert (err.status, err.code) == (422, "E_CONFIG_LAYOUT")


@pytest.mark.parametrize(
    ("over", "field"),
    [
        ({"account_type": None}, "params.account_type"),
        ({"account_type": ""}, "params.account_type"),
        ({"entity_id": None}, "params.entity_id"),
        ({"entity_id": ""}, "params.entity_id"),
        ({"capital_cap_e4": None}, "params.capital_cap_e4"),
        ({"capital_cap_e4": ""}, "params.capital_cap_e4"),
        ({"capital_cap_e4": "0"}, "params.capital_cap_e4"),
        ({"capital_cap_e4": str(2**63)}, "params.capital_cap_e4"),
        ({"capital_cap_e4": 5000}, "params.capital_cap_e4"),
        ({"enabled_biz": []}, "params.enabled_biz"),
        ({"enabled_biz": ["BUY", "BUY"]}, "params.enabled_biz"),
        ({"enabled_biz": ["COLLATERAL_BUY"]}, "params.enabled_biz"),
        (
            {"account_type": "CREDIT", "enabled_biz": ["BUY"], "credit_failclosed_acknowledged": True},
            "params.enabled_biz",
        ),
        (
            {"account_type": "CREDIT", "enabled_biz": ["MARGIN_BUY"], "credit_failclosed_acknowledged": True},
            "params.enabled_biz",
        ),
        ({"fee_schedule_confirmed": None}, "params.fee_schedule_confirmed"),
        ({"fee_schedule_confirmed": "true"}, "params.fee_schedule_confirmed"),
        ({"gateway_authorized_confirmed": None}, "params.gateway_authorized_confirmed"),
        ({"gateway_authorized_confirmed": False}, "params.gateway_authorized_confirmed"),
        ({"account_type": "CREDIT", "enabled_biz": ["COLLATERAL_BUY"]}, "params.credit_failclosed_acknowledged"),
        (
            {"account_type": "CREDIT", "enabled_biz": ["COLLATERAL_BUY"], "credit_failclosed_acknowledged": False},
            "params.credit_failclosed_acknowledged",
        ),
        ({"credit_failclosed_acknowledged": True}, "params.credit_failclosed_acknowledged"),
        ({"surprise": "x"}, "params"),
    ],
)
def test_dangerous_fields_have_no_defaults(cfg: PlatformConfig, over: dict[str, Any], field: str) -> None:
    err = _refused(cfg, _req(cfg, **over))
    assert (err.status, err.code, err.field) == (400, "E_INVALID_PARAMS", field)
    assert _audits(cfg) == []  # no TOML syntax involved: no injection audit


def test_credit_account_needs_failclosed_ack_and_gets_collateral_biz_only(cfg: PlatformConfig) -> None:
    res = acc.onboard(
        cfg,
        _req(
            cfg,
            account_type="CREDIT",
            enabled_biz=["COLLATERAL_SELL", "COLLATERAL_BUY"],
            credit_failclosed_acknowledged=True,
        ),
    )
    (credit,) = [a for a in load_config(cfg.path).exec.accounts if a.account_id == "a2"]
    assert res["account_type"] == "CREDIT" and credit.enabled_biz == ("COLLATERAL_BUY", "COLLATERAL_SELL")


def test_body_shape_fee_schedule_cas_and_existing_account(cfg: PlatformConfig) -> None:
    raw = _req(cfg)
    assert _refused(cfg, {**raw, "ctx": None}).code == "E_INVALID_BODY"
    err = _refused(cfg, _req(cfg, expected_fee_schedule_id="other"))
    assert (err.status, err.code, err.field) == (409, "E_CONFLICT", "params.expected_fee_schedule_id")
    err = _refused(cfg, {**raw, "expected_config_sha256": "0" * 64})
    assert (err.status, err.code, err.extra["disk_config_sha256"]) == (409, "E_CONFLICT", _sha(cfg.path))
    err = _refused(cfg, _req(cfg, account_id="a1"))
    assert (err.status, err.code) == (409, "E_ACCOUNT_EXISTS")


def test_same_request_key_is_idempotent_and_a_different_digest_conflicts(cfg: PlatformConfig) -> None:
    raw = _req(cfg)
    first = acc.onboard(cfg, raw)
    after = _sha(cfg.path)
    again = acc.onboard(cfg, raw)
    assert again["idempotent"] and again["audit_id"] == first["audit_id"] and _sha(cfg.path) == after
    other = {**raw, "params": _params(capital_cap_e4="1")}
    err = _refused(cfg, other)
    assert (err.status, err.code, err.field) == (409, "E_CONFLICT", "request_key")


def test_exec_run_refuses_an_unaccepted_onboarding_until_accept_config(
    cfg: PlatformConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    acc.onboard(cfg, _req(cfg))
    cfg2 = load_config(cfg.path)
    assert exec_commands.main_run(cfg2) == exitcodes.BOOT_REFUSED
    err = capsys.readouterr().err
    assert "+ account a2 (STOCK, entity E2" in err and "qp up --accept-config" in err
    assert accept_config_precheck(cfg2, accept=False) == exitcodes.REFUSED
    assert json.loads(capsys.readouterr().out)["config"] == "ACCEPT_REQUIRED"
    assert accept_config_precheck(cfg2, accept=True) is None
    out = json.loads(capsys.readouterr().out)
    assert out["config"] == "ACCEPTED" and acc.pending_acceptance(cfg2) == []
    # the unified gate records the acceptance in the config audit and the watermark snapshot (onboard log untouched)
    assert _audits(cfg)[-1]["action"] == "ONBOARD_ACCOUNT"
    assert read_config_audits(cfg.run_dir)[-1]["action"] == "ACCEPT_CONFIG"
    assert (cfg.run_dir / "config_accept.json").exists()
    assert accept_config_precheck(cfg2, accept=False) is None  # nothing pending any more


def test_manual_edits_are_not_gated(cfg: PlatformConfig) -> None:
    cfg.path.write_text(cfg.path.read_text() + "\n# hand edit\n")
    assert acc.pending_acceptance(load_config(cfg.path)) == []


def test_rollback_cas_positive_and_negative(cfg: PlatformConfig) -> None:
    prev = _sha(cfg.path)
    res = acc.onboard(cfg, _req(cfg))
    with pytest.raises(acc.OnboardError) as wrong:
        acc.rollback(cfg, "f" * 64)
    assert (
        wrong.value.code == "E_ROLLBACK_CAS" and wrong.value.extra["current_config_sha256"] == res["new_config_sha256"]
    )

    # A backup whose bytes do not hash to the requested sha is never restored.
    backup = cfg.path.with_name(res["backup"])
    good = backup.read_bytes()
    backup.write_bytes(good + b"\n# tampered\n")
    with pytest.raises(acc.OnboardError) as tampered:
        acc.rollback(cfg, prev)
    assert tampered.value.code == "E_BACKUP_MISSING" and _sha(cfg.path) == res["new_config_sha256"]
    backup.write_bytes(good)

    out = acc.rollback(cfg, prev)
    assert out["new_config_sha256"] == prev == _sha(cfg.path) and out["account_id"] == "a2"
    assert _audits(cfg)[-1]["action"] == "ROLLBACK_ONBOARD"
    # The restored config is itself a change to accept (on top of the never-accepted onboarding: the seq watermark
    # covers both); a second rollback has no matching onboarding.
    pending = acc.pending_acceptance(load_config(cfg.path))
    assert [r["action"] for r in pending] == ["ONBOARD_ACCOUNT", "ROLLBACK_ONBOARD"]
    with pytest.raises(acc.OnboardError) as again:
        acc.rollback(cfg, prev)
    assert again.value.code == "E_ROLLBACK_CAS"


def test_rollback_refuses_when_disk_changed_after_onboarding(cfg: PlatformConfig) -> None:
    prev = _sha(cfg.path)
    acc.onboard(cfg, _req(cfg))
    cfg.path.write_text(cfg.path.read_text() + "\n# edited after onboarding\n")
    with pytest.raises(acc.OnboardError) as exc:
        acc.rollback(cfg, prev)
    assert exc.value.code == "E_ROLLBACK_CAS"


def _cli(argv: list[str], monkeypatch: pytest.MonkeyPatch, stdin: bytes = b"") -> int:
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin)))
    return main(argv)


def test_cli_state_onboard_accept_round_trip(
    cfg: PlatformConfig, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    base = ["account", "--config", str(cfg.path)]
    assert _cli([*base, "onboard-state"], monkeypatch) == exitcodes.OK
    state = json.loads(capsys.readouterr().out)
    assert state["gateway_identities"] == ["qpx-g1", "qpm-g1", "qpd-g1"]
    assert state["gateway_discovery"]["state"] == "UNOBSERVED" and state["accept_pending"] is None
    assert (
        state["fee_schedule"]["schedule_id"] == "cn_a" and state["disk_accounts"][0]["capital_cap_e4"] == "5000000000"
    )

    bad = json.dumps(_req(cfg, entity_id="x\n[web]")).encode()
    assert _cli([*base, "onboard"], monkeypatch, bad) == exitcodes.REFUSED
    out = json.loads(capsys.readouterr().out)
    assert out == {"ok": False, "status": 400, "code": "E_INVALID_PARAMS", "field": "params.entity_id"}
    assert _cli([*base, "onboard"], monkeypatch, b"not json") == exitcodes.REFUSED
    assert json.loads(capsys.readouterr().out)["code"] == "E_INVALID_BODY"

    assert _cli([*base, "onboard"], monkeypatch, json.dumps(_req(cfg)).encode()) == exitcodes.OK
    res = json.loads(capsys.readouterr().out)
    assert _cli([*base, "onboard-state"], monkeypatch) == exitcodes.OK
    state = json.loads(capsys.readouterr().out)
    assert state["accept_pending"]["sha256"] == res["new_config_sha256"] == state["disk_config_sha256"]
    assert [r["action"] for r in state["recent_audits"]] == ["REJECT_INJECTION", "ONBOARD_ACCOUNT"]
    assert all("request_digest" not in r for r in state["recent_audits"])

    assert _cli([*base, "accept", "--sha", "0" * 64], monkeypatch) == exitcodes.REFUSED
    assert json.loads(capsys.readouterr().out)["code"] == "E_CONFLICT"
    assert _cli([*base, "accept", "--sha", res["new_config_sha256"]], monkeypatch) == exitcodes.OK
    assert json.loads(capsys.readouterr().out)["accepted"] is True
    assert _cli([*base, "rollback", "--to", "e" * 64], monkeypatch) == exitcodes.REFUSED
    assert json.loads(capsys.readouterr().out)["code"] == "E_ROLLBACK_CAS"


def test_account_onboarding_flag_adds_the_account_command(tmp_path: Path, write_sim_config: Any) -> None:
    path = write_sim_config(tmp_path)
    assert "--account-command" not in web_argv(load_config(path))
    path.write_text(path.read_text() + "account_onboarding = true\n")
    argv = web_argv(load_config(path))
    cmd = json.loads(argv[argv.index("--account-command") + 1])
    assert cmd[-3:] == ["account", "--config", str(path.resolve())] and argv.index("--qp-home") < argv.index(
        "--account-command"
    )
    path.write_text(path.read_text().replace("account_onboarding = true", 'account_onboarding = "yes"'))
    with pytest.raises(ConfigError, match="account_onboarding"):
        load_config(path)


def test_gateway_identities_use_the_declared_reference_identity(tmp_path: Path, write_sim_config: Any) -> None:
    path = write_sim_config(tmp_path)
    path.write_text(path.read_text() + '\n[exec.reference]\nidentity = "qpd-ref-g1"\n')
    cfg = load_config(path)
    assert acc.gateway_identities(cfg) == ["qpx-g1", "qpm-g1", "qpd-ref-g1"]
    assert acc.onboard_state(cfg)["gateway_identities"][-1] == "qpd-ref-g1"


def test_onboard_state_discover_without_monitor_is_unobserved(cfg: PlatformConfig) -> None:
    state = acc.onboard_state(cfg, discover=True)
    assert state["gateway_discovery"]["state"] == "UNOBSERVED"
    assert "[exec.monitor]" in state["gateway_discovery"]["detail"]


MONITOR_SECRET = "synthetic-monitor-7f3a9c"  # noqa: S105 - synthetic test fixture


@pytest.fixture
def monitor_cfg(tmp_path: Path, write_sim_config: Any, monkeypatch: pytest.MonkeyPatch) -> PlatformConfig:
    from qp_cli import secrets as qp_secrets

    # The plaintext secrets.toml below is refused on Windows (DPAPI only); read it with the POSIX rules on every
    # platform, still through the real SectionedSecrets (same pattern as test_secrets.py).
    posix_store = functools.partial(qp_secrets.SectionedSecrets, platform="linux", check_permissions=lambda _p: None)
    monkeypatch.setattr(qp_secrets, "SectionedSecrets", posix_store)
    path = write_sim_config(tmp_path)
    secrets_path = tmp_path / "secrets.toml"
    secrets_path.write_text("[exec]\nqpm_secret = " + json.dumps(MONITOR_SECRET) + "\n")
    secrets_path.chmod(0o600)
    monitor = '\n[exec.monitor]\nurl = "tcp://127.0.0.1:7201"\nsecret = "secret://exec/qpm_secret"\n'
    path.write_text(path.read_text() + monitor)
    return load_config(path)


def _mapping(account_id: str, account_type: str, *, in_scope: bool, updated_us: int) -> Any:
    from qp_broker_qmt.catalog import CatalogMapping

    return CatalogMapping(
        account_id=account_id,
        account_type=account_type,
        provider="qmt",
        agent_id="ag1",
        broker_account_mask="****0001",
        source="overlay",
        state="active",
        effective=True,
        pending_restart=False,
        readiness="READY",
        risk_configured=True,
        in_scope=in_scope,
        updated_us=updated_us,
    )


def _snapshot(existing_id: str) -> Any:
    from qp_broker_qmt.catalog import AccountCatalogSnapshot, CatalogDiscovered

    return AccountCatalogSnapshot(
        mappings=(
            _mapping(existing_id, "STOCK", in_scope=True, updated_us=100),
            _mapping("new_acc", "CREDIT", in_scope=False, updated_us=200),
        ),
        discovered=(
            CatalogDiscovered(
                discovery_id=3,
                agent_id="ag1",
                provider="qmt",
                broker_account_mask="****9999",
                trust="UNVERIFIED",
                declared_account_types=("STOCK",),
                present=True,
                stale=False,
                first_seen_us=150,
                last_reported_us=250,
                status="pending",
                effective_status="pending",
                mapped_account_id=None,
                mapped_account_type=None,
                mapping_source=None,
                type_report_mismatch=False,
            ),
        ),
        agents=(),
        server_us=300,
    )


def _forbid_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if anything decrypts secrets or reaches the catalog query."""
    import qp_broker_qmt
    from qp_cli import secrets as qp_secrets

    def _boom(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("must not decrypt secrets or contact the gateway")

    monkeypatch.setattr(qp_secrets, "SectionedSecrets", _boom)
    monkeypatch.setattr(qp_broker_qmt, "fetch_account_catalog", _boom)


def test_onboard_state_discover_maps_snapshot_and_handles_catalog_error(
    monitor_cfg: PlatformConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    import qp_broker_qmt
    from qp_broker_qmt.catalog import AccountCatalogSnapshot, CatalogError

    snap = _snapshot(monitor_cfg.exec.accounts[0].account_id)

    async def _fake_fetch(_cfg: Any, **_kw: Any) -> AccountCatalogSnapshot:
        return snap

    monkeypatch.setattr(qp_broker_qmt, "fetch_account_catalog", _fake_fetch)
    gd = acc.onboard_state(monitor_cfg, discover=True)["gateway_discovery"]
    assert gd["state"] == "OK"
    assert gd["items"] == [
        {"account_id": "new_acc", "reported_account_type": "CREDIT", "mapped_at_us": "200", "approved_by": None}
    ]
    # Only the querying (monitor) identity is proven out of scope; qpx/qpd are never claimed.
    assert gd["needs_gateway_grant"] == [{"account_id": "new_acc", "missing_identities": ["qpm-g1"]}]
    assert gd["discovered_pending"][0]["broker_account_mask"] == "****9999"
    assert gd["server_us"] == "300"

    async def _fake_err(_cfg: Any, **_kw: Any) -> AccountCatalogSnapshot:
        raise CatalogError("E_FORBIDDEN", "allow_account_catalog disabled")

    monkeypatch.setattr(qp_broker_qmt, "fetch_account_catalog", _fake_err)
    err_gd = acc.onboard_state(monitor_cfg, discover=True)["gateway_discovery"]
    assert err_gd["state"] == "ERROR"
    assert "E_FORBIDDEN" in err_gd["detail"]


def test_default_onboard_state_never_decrypts_or_queries_the_gateway(
    monitor_cfg: PlatformConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_gateway(monkeypatch)
    gd = acc.onboard_state(monitor_cfg)["gateway_discovery"]
    assert gd["state"] == "UNOBSERVED" and "--discover" in gd["detail"]


@pytest.mark.parametrize("case", ["alive", "unreadable", "launching"])
def test_discover_refuses_while_qp_exec_may_hold_the_monitor_session(
    monitor_cfg: PlatformConfig, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    _forbid_gateway(monkeypatch)
    run = monitor_cfg.run_dir
    run.mkdir(parents=True, exist_ok=True)
    if case == "alive":  # this test process stands in for a live qp-exec (unknown creation time = alive)
        write_json_atomic(monitor_cfg.status_path, {"pid": os.getpid(), "lifecycle_state": "RUNNING"})
    elif case == "unreadable":
        monitor_cfg.status_path.write_text("{not json")
    else:
        write_json_atomic(run / "launch.json", {"attempts": [{"result": "SPAWNED", "pid": os.getpid()}]})
    gd = acc.onboard_state(monitor_cfg, discover=True)["gateway_discovery"]
    assert gd["state"] == "ERROR" and gd["items"] == [] and gd["needs_gateway_grant"] == []
    assert "one session per identity" in gd["detail"] and "qpm-g1" in gd["detail"]


def test_discover_proceeds_when_the_recorded_qp_exec_is_gone(
    monitor_cfg: PlatformConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    import qp_broker_qmt

    calls: list[Any] = []

    async def _fake_fetch(cat_cfg: Any, **_kw: Any) -> Any:
        calls.append(cat_cfg)
        return _snapshot("none")

    monkeypatch.setattr(qp_broker_qmt, "fetch_account_catalog", _fake_fetch)
    # Same pid, different creation time: a previous qp-exec instance that has exited.
    status = {"pid": os.getpid(), "proc_create_us": 1, "lifecycle_state": "STOPPED_CLEAN"}
    write_json_atomic(monitor_cfg.status_path, status)
    assert acc.onboard_state(monitor_cfg, discover=True)["gateway_discovery"]["state"] == "OK"
    assert len(calls) == 1 and calls[0].identity == monitor_cfg.exec.monitor_identity


@pytest.mark.parametrize("failure", ["ctor_config_error", "auth_error"])
def test_discover_errors_never_echo_the_secret(
    monitor_cfg: PlatformConfig, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from qp_broker_qmt import catalog  # the SDK error types it maps (tests/unit/cli never imports the SDK)

    gw_config_error, gateway_error = vars(catalog)["ConfigError"], vars(catalog)["GatewayError"]

    class _Client:
        def __init__(self, url: str, identity: str, secret: str, **_kw: Any) -> None:
            assert secret == MONITOR_SECRET
            if failure == "ctor_config_error":
                raise gw_config_error(f"rejected {secret}")

        async def start(self) -> None:
            raise gateway_error("E_AUTH", f"bad credentials {MONITOR_SECRET}")

        async def close(self) -> None:
            return None

    monkeypatch.setattr(catalog, "GatewayClient", _Client)
    gd = acc.onboard_state(monitor_cfg, discover=True)["gateway_discovery"]
    assert gd["state"] == "ERROR"
    assert MONITOR_SECRET not in json.dumps(gd)
    assert gd["detail"] == (
        "E_CLIENT: ConfigError" if failure == "ctor_config_error" else "E_AUTH: bad credentials ***"
    )


def test_catalog_config_uses_the_monitor_session(monitor_cfg: PlatformConfig, tmp_path: Path) -> None:
    from qp_cli import secrets as qp_secrets
    from qp_cli.factories.qmt import catalog_config

    store = qp_secrets.SectionedSecrets(monitor_cfg.secrets_path, sections=("exec",))  # POSIX rules (monitor_cfg)
    cat = catalog_config(monitor_cfg, store)
    assert (cat.identity, cat.url, cat.gateway_id) == ("qpm-g1", "tcp://127.0.0.1:7201", monitor_cfg.exec.gateway_id)
    assert cat.identity == monitor_cfg.exec.monitor_identity and cat.secret == MONITOR_SECRET

    class _Empty:
        def resolve(self, _ref: str) -> Any:
            return type("V", (), {"reveal": lambda _self: ""})()

    with pytest.raises(ValueError, match=r"^\[exec\.monitor\]: "):
        catalog_config(monitor_cfg, _Empty())
    with pytest.raises(ValueError, match=r"needs the \[exec\] secrets resolver"):
        catalog_config(monitor_cfg, None)


def test_cli_discover_flag_reaches_onboard_state(
    cfg: PlatformConfig, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[bool] = []
    real = acc.onboard_state

    def _spy(c: PlatformConfig, *, discover: bool = False) -> dict[str, Any]:
        seen.append(discover)
        return real(c, discover=discover)

    monkeypatch.setattr(acc, "onboard_state", _spy)
    base = ["account", "--config", str(cfg.path), "onboard-state"]
    assert _cli(base, monkeypatch) == exitcodes.OK
    assert _cli([*base, "--discover"], monkeypatch) == exitcodes.OK
    assert seen == [False, True]
    outs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [o["gateway_discovery"]["state"] for o in outs] == ["UNOBSERVED", "UNOBSERVED"]
