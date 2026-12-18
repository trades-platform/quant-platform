"""Tier 2-X overrides in qp.managed.toml, the unified accept gate and the boot-refusal record."""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

import pytest

from qp_cli import exitcodes
from qp_cli.bootrefusal import BOOT_REFUSAL_FILE, BOOT_REFUSAL_LAST_FILE, archive_boot_refusal, write_boot_refusal
from qp_cli.commands import config_accept as ca
from qp_cli.commands import config_write as cw
from qp_cli.commands.account import onboard
from qp_cli.commands.up import accept_config_precheck, request_exec_start, web_argv
from qp_cli.config import ConfigError, load_config, load_config_layers
from qp_cli.main import main
from qp_cli.procs import process_create_us

SECOND_ACCOUNT = '\n[[exec.accounts]]\naccount_id = "a0"\nentity_id = "E0"\ncapital_cap_e4 = 100\n'


def _cfg(home: Path, write_sim_config: Any, extra: str = "", *, mode: str | None = None) -> Path:
    path: Path = write_sim_config(home)
    text = path.read_text(encoding="utf-8") + extra
    if mode is not None:
        text = text.replace("[web]\n", f'[web]\nconfig_management = "{mode}"\n', 1)
    path.write_text(text, encoding="utf-8")
    return path


def _rk() -> str:
    return f"web.{uuid.uuid4()}"


def _expected(path: Path) -> dict[str, str]:
    base = load_config_layers(path).base_cfg
    return {"base_sha256": base.base_sha256, "managed_sha256": base.managed_sha256}


def _write(path: Path, changes: list[dict[str, Any]], scope: str = "exec") -> dict[str, Any]:
    cw.stage(load_config_layers(path), {"request_key": _rk(), "expected": _expected(path), "changes": changes})
    req = {"request_key": _rk(), "expected": _expected(path), "scope": scope}
    return cw.apply(load_config_layers(path), req)


def _accept_req(path: Path, **over: Any) -> dict[str, Any]:
    req = ca.terminal_request(load_config_layers(path), manual=False)
    req["request_key"] = _rk()
    req.update(over)
    return req


def _refused(fn: Any, *args: Any, **kw: Any) -> cw.ConfigWriteError:
    with pytest.raises(cw.ConfigWriteError) as info:
        fn(*args, **kw)
    return info.value


CAP = "exec.account_overrides.a1.capital_cap_e4"


# ---------------------------------------------------------------------------------------------- 2-X overlay


def test_keyed_overrides_follow_the_index_key_and_orphans_stay_inactive(tmp_path: Path, write_sim_config: Any) -> None:
    # a0 is listed after a1 in qp.toml: the override lands on a1 regardless of array order
    path = _cfg(tmp_path, write_sim_config, SECOND_ACCOUNT)
    (tmp_path / "qp.managed.toml").write_bytes(
        b'schema_ver = 1\n[exec]\nenabled_algos = ["DirectLimit", "TWAP"]\n'
        b"[exec.account_overrides.a1]\ncapital_cap_e4 = 7000000000\n"
        b"[exec.account_overrides.gone]\ncapital_cap_e4 = 1\n"
        b'[sim.instrument_overrides."600519.SH"]\nlot = 200\nsuspended = true\n'
        b'[platform]\ntrading_day = "20260402"\n'
    )
    cfg = load_config(path)
    caps = {a.account_id: a.capital_cap_e4 for a in cfg.exec.accounts}
    assert caps == {"a1": 7_000_000_000, "a0": 100} and cfg.exec.enabled_algos == ("DirectLimit", "TWAP")
    inst = cfg.sim.instruments[0] if cfg.sim else None
    assert inst is not None and (inst.lot, inst.suspended) == (200, True) and cfg.trading_day == "20260402"
    assert cfg.managed_inactive == ("exec.account_overrides.gone.capital_cap_e4",)
    assert cfg.managed_exec_sha256 != "0" * 64
    # a non-whitelisted field of an account override is still refused
    (tmp_path / "qp.managed.toml").write_bytes(b'schema_ver = 1\n[exec.account_overrides.a1]\nentity_id = "X"\n')
    with pytest.raises(ConfigError, match="qp config revert exec.account_overrides.a1.entity_id"):
        load_config(path)


def test_exec_scope_stage_apply_and_refusals(tmp_path: Path, write_sim_config: Any) -> None:
    path = _cfg(tmp_path, write_sim_config)
    before = load_config(path)
    out = _write(path, [{"key": CAP, "value": "6000000000"}, {"key": "data.enabled", "value": True}])
    after = load_config(path)
    assert out["restart_hint"] == "exec_accept_restart" and out["scope"] == "exec"
    assert after.exec.accounts[0].capital_cap_e4 == 6_000_000_000 and after.data.enabled is True
    assert after.exec_config_sha256 != before.exec_config_sha256
    layers = load_config_layers(path)
    mixed = {
        "request_key": _rk(),
        "expected": _expected(path),
        "changes": [{"key": CAP, "value": "1"}, {"key": "data.allowed_lateness_ms", "value": "1"}],
    }
    assert _refused(cw.stage, layers, mixed).code == "E_SCOPE_MIXED"
    orphan = {
        "request_key": _rk(),
        "expected": _expected(path),
        "changes": [{"key": "exec.account_overrides.zz.capital_cap_e4", "value": "1"}],
    }
    assert _refused(cw.stage, layers, orphan).code == "E_CONFIG_KEY_INACTIVE"
    bad = {"request_key": _rk(), "expected": _expected(path), "changes": [{"key": CAP, "value": "0"}]}
    assert _refused(cw.stage, layers, bad).code == "E_INVALID_PARAMS"


# ---------------------------------------------------------------------------------------------- accept gate


def test_gate_refuses_unaccepted_exec_changes_until_accepted(
    tmp_path: Path, write_sim_config: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _cfg(tmp_path, write_sim_config)
    # a data-only change never needs acceptance (and never launders an exec one)
    _write(path, [{"key": "data.allowed_lateness_ms", "value": "1"}], "data")
    assert ca.gate_state(load_config(path)).code is None
    _write(path, [{"key": CAP, "value": "6000000000"}])
    run_dir = load_config(path).run_dir
    monkeypatch.setenv("QP_LAUNCH_KEY", "web.launch-1")
    assert main(["exec", "run", "--config", str(path)]) == exitcodes.BOOT_REFUSED
    refusal = json.loads((run_dir / BOOT_REFUSAL_FILE).read_text())
    assert refusal["code"] == ca.E_UNACCEPTED and refusal["launch_key"] == "web.launch-1"
    assert refusal["details"][0]["changes"][0]["key"] == CAP
    _write(path, [{"key": "data.allowed_lateness_ms", "value": "2"}], "data")
    assert ca.gate_state(load_config(path)).code == ca.E_UNACCEPTED

    heads = {f: (run_dir / f).read_bytes() for f in (cw.CONFIG_AUDIT_FILE,)}
    stale = _accept_req(path, expected={**_accept_req(path)["expected"], "upto_seq": "1"})
    assert _refused(ca.accept, load_config_layers(path), stale, origin="terminal").code == "E_CONFLICT"
    res = ca.accept(load_config_layers(path), _accept_req(path), origin="terminal")
    assert res["kind"] == "CHANGES" and ca.gate_state(load_config(path)).code is None
    snap = ca.read_snapshot(run_dir)
    assert snap is not None and snap["accepted_upto_seq"] == res["accepted_upto_seq"] and snap["origin"] == "terminal"
    for f, head in heads.items():
        assert (run_dir / f).read_bytes().startswith(head)  # append-only
    assert _refused(ca.accept, load_config_layers(path), _accept_req(path), origin="terminal").code == (
        "E_NOTHING_TO_ACCEPT"
    )


def test_hand_edits_of_the_overlay_need_a_manual_accept_but_qp_toml_edits_do_not(
    tmp_path: Path, write_sim_config: Any
) -> None:
    path = _cfg(tmp_path, write_sim_config)
    _write(path, [{"key": CAP, "value": "6000000000"}])
    ca.accept(load_config_layers(path), _accept_req(path), origin="terminal")
    run_dir = load_config(path).run_dir

    # hand edit of qp.toml (e.g. fees): trusted, passes with zero writes
    path.write_text(path.read_text().replace("rate_e8 = 25000", "rate_e8 = 30000"))
    listing = {p.name: p.stat().st_mtime_ns for p in run_dir.iterdir()}
    assert ca.gate_state(load_config(path)).code is None
    assert {p.name: p.stat().st_mtime_ns for p in run_dir.iterdir()} == listing

    managed = tmp_path / "qp.managed.toml"
    managed.write_bytes(managed.read_bytes().replace(b"6000000000", b"9000000000"))
    assert ca.gate_state(load_config(path)).code == ca.E_MANAGED_EDITED
    assert main(["exec", "run", "--config", str(path)]) == exitcodes.BOOT_REFUSED
    req = _accept_req(path)
    assert _refused(ca.accept, load_config_layers(path), req, origin="terminal").code == "E_MANUAL_REQUIRED"
    out = ca.accept(load_config_layers(path), {**req, "request_key": _rk(), "manual": True}, origin="terminal")
    assert out["kind"] == "MANUAL_EDIT" and ca.gate_state(load_config(path)).code is None


def test_legacy_onboarding_records_without_seq_stay_gated_until_a_snapshot_exists(
    tmp_path: Path, write_sim_config: Any
) -> None:
    path = _cfg(tmp_path, write_sim_config)
    cfg = load_config(path)
    cfg.run_dir.mkdir(parents=True, exist_ok=True)
    legacy = {
        "audit_id": "aud.1.aaaa",
        "action": "ONBOARD_ACCOUNT",
        "new_config_sha256": cfg.raw_sha256,
        "account_id": "a1",
    }
    log = cfg.run_dir / "onboard_audit.jsonl"
    log.write_text(json.dumps(legacy) + "\n")
    raw = log.read_bytes()
    state = ca.gate_state(cfg)
    assert state.code == ca.E_UNACCEPTED and [r["audit_id"] for r in state.legacy] == ["aud.1.aaaa"]
    ca.accept(load_config_layers(path), _accept_req(path), origin="terminal")
    assert ca.gate_state(load_config(path)).code is None and log.read_bytes() == raw  # history never rewritten


def test_web_acceptance_preconditions(tmp_path: Path, write_sim_config: Any) -> None:
    path = _cfg(tmp_path, write_sim_config, mode="terminal_accept")
    _write(path, [{"key": CAP, "value": "6000000000"}])
    assert _refused(ca.accept, load_config_layers(path), _accept_req(path), origin="web").code == (
        "E_ACCEPT_TERMINAL_ONLY"
    )
    path.write_text(path.read_text().replace('"terminal_accept"', '"web_accept"'))
    cfg = load_config(path)
    me = os.getpid()
    status = {"pid": me, "proc_create_us": process_create_us(me), "lifecycle_state": "RUNNING", "status_ver": 1}
    cfg.status_path.write_text(json.dumps(status))
    assert _refused(ca.accept, load_config_layers(path), _accept_req(path), origin="web").code == "E_EXEC_RUNNING"
    cfg.status_path.write_text(json.dumps({**status, "pid": 1, "lifecycle_state": "STOPPED_CLEAN"}))
    assert _refused(ca.accept, load_config_layers(path), _accept_req(path), origin="web").code == "E_CONFIRM_TEXT"
    text = f"ACCEPT {cfg.exec_config_sha256[:8]}"
    out = ca.accept(load_config_layers(path), _accept_req(path, confirm_text=text), origin="web")
    assert out["origin"] == "web" and ca.read_snapshot(cfg.run_dir)["origin"] == "web"

    # an onboarding is web-acceptable only with [web].account_onboarding and the gateway confirmation
    onboard(
        cfg,
        {
            "request_key": _rk(),
            "expected_config_sha256": cfg.raw_sha256,
            "params": {
                "account_id": "a2",
                "account_type": "STOCK",
                "entity_id": "E2",
                "capital_cap_e4": "100",
                "enabled_biz": ["BUY"],
                "expected_fee_schedule_id": "cn_a",
                "fee_schedule_confirmed": True,
                "gateway_authorized_confirmed": True,
            },
        },
    )
    text = f"ACCEPT {load_config(path).exec_config_sha256[:8]}"
    req = _accept_req(path, confirm_text=text)
    assert _refused(ca.accept, load_config_layers(path), req, origin="web").code == "E_ACCEPT_TERMINAL_ONLY"
    path.write_text(path.read_text().replace("[web]\n", "[web]\naccount_onboarding = true\n", 1))
    req = _accept_req(path, confirm_text=f"ACCEPT {load_config(path).exec_config_sha256[:8]}")
    err = _refused(ca.accept, load_config_layers(path), req, origin="web")
    assert (err.code, err.field) == ("E_INVALID_PARAMS", "gateway_authorized_confirmed")
    req = {**req, "request_key": _rk(), "gateway_authorized_confirmed": True}
    assert ca.accept(load_config_layers(path), req, origin="web")["kind"] == "CHANGES"


def test_up_precheck_accepts_with_accept_config(tmp_path: Path, write_sim_config: Any) -> None:
    path = _cfg(tmp_path, write_sim_config)
    _write(path, [{"key": CAP, "value": "6000000000"}])
    cfg = load_config(path)
    assert accept_config_precheck(cfg, accept=False) == exitcodes.REFUSED
    assert json.loads((cfg.run_dir / BOOT_REFUSAL_FILE).read_text())["code"] == ca.E_UNACCEPTED
    assert accept_config_precheck(cfg, accept=True) is None
    assert accept_config_precheck(load_config(path), accept=False) is None


# ---------------------------------------------------------------------------------------------- launch chain


def test_web_accept_delegates_start_to_qp_up_and_passes_the_launch_key(
    tmp_path: Path, write_sim_config: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = load_config(_cfg(tmp_path, write_sim_config, mode="web_accept"))
    argv = web_argv(cfg)
    exec_cmd = json.loads(argv[argv.index("--exec-command") + 1])
    assert exec_cmd[3:] == ["qp_cli", "up", "--no-web", "--wait", "0", "--config", str(cfg.path)]
    assert "--accept-config" not in exec_cmd and argv[argv.index("--config-management") + 1] == "web_accept"
    assert "--exec-command" not in web_argv(load_config(_cfg(tmp_path / "t", write_sim_config, mode="terminal_accept")))

    seen: dict[str, Any] = {}

    class _Proc:
        def poll(self) -> int:
            return 0

    class _Launched:
        pid, create_us, proc = 4242, 1, _Proc()

        def release(self) -> None:
            pass

    def fake_spawn(cmd: list[str], *, log_path: Path, cwd: Path, env: dict[str, str]) -> _Launched:
        seen.update(cmd=cmd, env=env, log=log_path)
        return _Launched()

    monkeypatch.setattr("qp_cli.commands.up.spawn_detached", fake_spawn)
    monkeypatch.setenv("QP_LAUNCH_KEY", "web.k-1")
    cfg.run_dir.mkdir(parents=True, exist_ok=True)
    request_exec_start(cfg, wait_s=0)
    assert seen["env"]["QP_LAUNCH_KEY"] == "web.k-1" and seen["log"].name == "qp-exec.log"
    attempts = json.loads((cfg.run_dir / "launch.json").read_text())["attempts"]
    assert attempts[-1]["launch_key"] == "web.k-1"


def test_boot_refusal_is_archived_once_qp_exec_runs(tmp_path: Path, write_sim_config: Any) -> None:
    cfg = load_config(_cfg(tmp_path, write_sim_config))
    write_boot_refusal(cfg, "E_CAPITAL_CAP_BELOW_ALLOCATION", "too low", [{"account_id": "a1", "total": 7}])
    rec = json.loads((cfg.run_dir / BOOT_REFUSAL_FILE).read_text())
    assert (
        rec["details"] == [{"account_id": "a1", "total": "7"}] and rec["exec_config_sha256"] == cfg.exec_config_sha256
    )
    archive_boot_refusal(cfg.run_dir)
    assert not (cfg.run_dir / BOOT_REFUSAL_FILE).exists() and (cfg.run_dir / BOOT_REFUSAL_LAST_FILE).exists()


def test_a_broken_overlay_is_recorded_as_a_boot_refusal(tmp_path: Path, write_sim_config: Any) -> None:
    path = _cfg(tmp_path, write_sim_config)
    (tmp_path / "qp.managed.toml").write_bytes(b'schema_ver = 1\n[exec]\nidentity = "qpx-evil"\n')
    assert main(["exec", "run", "--config", str(path)]) == exitcodes.BOOT_REFUSED
    run_dir = load_config_layers(path).base_cfg.run_dir
    rec = json.loads((run_dir / BOOT_REFUSAL_FILE).read_text())
    assert rec["code"] == "E_CONFIG_INVALID" and "qp config revert exec.identity" in rec["reason"]
