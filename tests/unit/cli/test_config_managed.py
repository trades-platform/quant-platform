"""qp.managed.toml overlay (layered load) and the audited `qp config stage|apply|discard|revert|rollback` writes."""

from __future__ import annotations

import builtins
import io
import json
import os
import pathlib
import uuid
from pathlib import Path
from typing import Any

import pytest
from tests.unit.cli.conftest import LIVE_EDIT

from qp_cli.commands import config_write as cw
from qp_cli.commands.account import pending_acceptance
from qp_cli.commands.exec import build_exec_runtime_config
from qp_cli.config import ConfigError, load_config, load_config_layers
from qp_cli.main import main

TICKFLOW = '\n[data]\nsource = "tickflow"\nsymbols = ["600519.SH"]\n[data.tickflow]\ntoken = "secret://data/t"\n'
MANAGED_OK = b'schema_ver = 1\n[data]\nsymbols = ["000001.SZ"]\nallowed_lateness_ms = 5000\n'


def _cfg(home: Path, write_sim_config: Any, extra: str = TICKFLOW, *, edits: tuple[tuple[str, str], ...] = ()) -> Path:
    path: Path = write_sim_config(home)
    text = path.read_text(encoding="utf-8")
    for old, new in edits:
        assert old in text, old
        text = text.replace(old, new, 1)
    path.write_text(text + extra, encoding="utf-8")
    return path


def _rk() -> str:
    return f"web.{uuid.uuid4()}"


def _cli(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, path: Path, *argv: str, stdin: Any = None
) -> tuple[int, dict[str, Any]]:
    capsys.readouterr()
    if stdin is not None:
        monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(json.dumps(stdin).encode("utf-8"))))
        argv = (*argv, "--request", "-")
    rc = main(["config", *argv[:1], "--config", str(path), *argv[1:]])
    out = capsys.readouterr().out.strip().splitlines()
    return rc, json.loads(out[-1]) if out else {}


def _expected(path: Path) -> dict[str, str]:
    layers = load_config_layers(path)
    return {"base_sha256": layers.base_cfg.base_sha256, "managed_sha256": layers.base_cfg.managed_sha256}


def _stage(path: Path, changes: list[dict[str, Any]], rk: str | None = None) -> dict[str, Any]:
    req = {"request_key": rk or _rk(), "expected": _expected(path), "changes": changes}
    return cw.stage(load_config_layers(path), req)


def _apply(path: Path, rk: str | None = None) -> dict[str, Any]:
    req = {"request_key": rk or _rk(), "expected": _expected(path), "scope": "data"}
    return cw.apply(load_config_layers(path), req)


def _refused(fn: Any, *args: Any) -> cw.ConfigWriteError:
    with pytest.raises(cw.ConfigWriteError) as info:
        fn(*args)
    return info.value


# ---------------------------------------------------------------------------------------------- overlay load


def test_overlay_merges_whitelisted_data_keys_without_touching_the_exec_fingerprint(
    tmp_path: Path, write_sim_config: Any
) -> None:
    path = _cfg(tmp_path, write_sim_config)
    base = load_config(path)
    (tmp_path / "qp.managed.toml").write_bytes(
        MANAGED_OK + b"[data.tickflow]\nfinal_lag_ms = 0\n[data.qmt]\nmax_symbols_per_call = 9\n"
    )
    cfg = load_config(path)
    assert cfg.data.symbols == ("000001.SZ",) and cfg.data.allowed_lateness_ms == 5000
    assert cfg.data.tickflow_final_lag_ms == 0
    # data.qmt.* while data.source != "qmt": kept, reported inactive, never an error
    assert cfg.managed_inactive == ("data.qmt.max_symbols_per_call",) and cfg.data.qmt is None
    assert cfg.raw_sha256 == base.raw_sha256 and cfg.exec_config_sha256 == base.exec_config_sha256
    assert cfg.data_config_sha256 != base.data_config_sha256 and cfg.managed_sha256 != base.managed_sha256
    assert cfg.managed_exec_sha256 == "0" * 64
    # qp-exec reports the exec-scope fingerprint, so a data-only change never looks like a pending exec restart
    assert build_exec_runtime_config(cfg, None).config_sha256 == cfg.exec_config_sha256 == base.exec_config_sha256


@pytest.mark.parametrize(
    ("managed", "key"),
    [
        (b'schema_ver = 1\n[exec]\nidentity = "qpx-evil"\n', "exec.identity"),
        (b'schema_ver = 1\n[data]\nsource = "qmt"\n', "data.source"),
        (b'schema_ver = 1\n[[exec.accounts]]\naccount_id = "a9"\n', "exec.accounts"),
        (b'schema_ver = 1\n[[sim.instruments]]\nsymbol = "600000.SH"\n', "sim.instruments"),
        (b'schema_ver = 1\n[data.tickflow]\nbase_url = "https://x"\n', "data.tickflow.base_url"),
        (b"schema_ver = 1\n[data]\nallowed_lateness_ms = 10001\n", "data.allowed_lateness_ms"),
        (b"schema_ver = 2\n", "schema_ver"),
    ],
)
def test_overlay_refuses_non_whitelisted_keys_with_a_revert_hint(
    tmp_path: Path, write_sim_config: Any, managed: bytes, key: str
) -> None:
    path = _cfg(tmp_path, write_sim_config)
    (tmp_path / "qp.managed.toml").write_bytes(managed)
    with pytest.raises(ConfigError, match=f"qp config revert {key}"):
        load_config(path)
    layers = load_config_layers(path)
    assert layers.merged_cfg is None and [i.key for i in layers.managed_errors] == [key]


def test_overlay_is_conditional_on_source_and_env(tmp_path: Path, write_sim_config: Any) -> None:
    sim = _cfg(tmp_path / "sim", write_sim_config, extra="")
    (tmp_path / "sim" / "qp.managed.toml").write_bytes(b"schema_ver = 1\n[data.tickflow]\nfinal_lag_ms = 5\n")
    assert load_config(sim).managed_inactive == ("data.tickflow.final_lag_ms",)
    live = _cfg(tmp_path / "live", write_sim_config, extra="", edits=(('env = "sim"', 'env = "live"'), LIVE_EDIT))
    (tmp_path / "live" / "qp.managed.toml").write_bytes(b'schema_ver = 1\n[sim]\nstart = "10:00:00"\n')
    assert load_config(live).managed_inactive == ("sim.start",)


# ---------------------------------------------------------------------------------------------- stage / apply


def test_stage_apply_discard_audit_and_seq(tmp_path: Path, write_sim_config: Any) -> None:
    path = _cfg(tmp_path, write_sim_config)
    before = load_config(path)
    staged = _stage(
        path,
        [
            {"key": "data.symbols", "value": ["000001.SZ", "600519.SH", "000001.SZ"]},
            {"key": "data.allowed_lateness_ms", "value": "7000"},
        ],
    )
    assert staged["ok"] and staged["seq"] == 1
    assert staged["changes"][0] == {"key": "data.symbols", "before": ["600519.SH"], "after": ["000001.SZ", "600519.SH"]}
    # stage + crash: nothing reads the pending file, a restarted qp-data still loads the old config
    after_stage = load_config(path)
    assert after_stage.data_config_sha256 == before.data_config_sha256 and not (tmp_path / "qp.managed.toml").exists()
    # a second stage while one is pending is refused
    assert _refused(_stage, path, [{"key": "data.allowed_lateness_ms", "value": "1"}]).code == "E_STAGE_PENDING"

    applied = _apply(path)
    cfg = load_config(path)
    assert applied["data_config_sha256"] == cfg.data_config_sha256 == staged["preview"]["data_config_sha256"]
    assert applied["exec_config_sha256"] == before.exec_config_sha256 and applied["restart_hint"] == "data_disabled"
    assert cfg.data.symbols == ("000001.SZ", "600519.SH") and cfg.data.allowed_lateness_ms == 7000
    assert not cw.pending_path(cfg.run_dir).exists()
    assert _refused(_apply, path).code == "E_NO_PENDING"

    _stage(path, [{"key": "data.tickflow.final_lag_ms", "value": "0"}])
    audit_file = cw.audit_path(cfg.run_dir)
    head = audit_file.read_bytes()
    pending = cw.read_pending(cfg.run_dir)
    assert pending is not None
    out = cw.discard(
        load_config_layers(path), {"request_key": _rk(), "expected": {"stage_audit_id": pending["audit_id"]}}
    )
    assert out["ok"] and load_config(path).data.tickflow_final_lag_ms == 60_000
    # append-only: earlier lines stay byte-identical; seq is strictly increasing and mirrored in run/config.seq
    assert audit_file.read_bytes().startswith(head)
    seqs = [r["seq"] for r in cw.read_config_audits(cfg.run_dir)]
    assert seqs == sorted(seqs) == list(range(1, len(seqs) + 1))
    assert (cfg.run_dir / "config.seq").read_text().strip() == str(seqs[-1])


def test_stage_refusals_and_idempotency(tmp_path: Path, write_sim_config: Any) -> None:
    path = _cfg(tmp_path, write_sim_config)
    run_dir = load_config(path).run_dir
    err = _refused(_stage, path, [{"key": "exec.identity", "value": "qpx-evil"}])
    assert (err.status, err.code) == (400, "E_CONFIG_KEY_FORBIDDEN")
    assert cw.read_config_audits(run_dir)[-1]["action"] == "REJECT_FORBIDDEN"
    assert _refused(_stage, path, [{"key": "data.qmt.max_symbols_per_call", "value": "9"}]).code == (
        "E_CONFIG_KEY_INACTIVE"
    )
    for value in ("10001", "-1", 5, "05"):
        bad = _refused(_stage, path, [{"key": "data.allowed_lateness_ms", "value": value}])
        assert (bad.code, bad.field) == ("E_INVALID_PARAMS", "changes[0].value")
    assert _refused(_stage, path, [{"key": "data.symbols", "value": ["600519.SS"]}]).code == "E_INVALID_PARAMS"
    many = [f"{i:06d}.SZ" for i in range(501)]
    assert _refused(_stage, path, [{"key": "data.symbols", "value": many}]).code == "E_INVALID_PARAMS"
    assert _refused(_stage, path, [{"key": "data.allowed_lateness_ms", "value": "3000"}]).code == "E_NO_CHANGE"
    stale = {"request_key": _rk(), "expected": {**_expected(path), "base_sha256": "1" * 64}, "changes": []}
    stale["changes"] = [{"key": "data.allowed_lateness_ms", "value": "1"}]
    assert _refused(cw.stage, load_config_layers(path), stale).code == "E_CONFLICT"

    rk = _rk()
    first = _stage(path, [{"key": "data.allowed_lateness_ms", "value": "1"}], rk)
    again = _stage(path, [{"key": "data.allowed_lateness_ms", "value": "1"}], rk)
    assert again["idempotent"] and again["audit_id"] == first["audit_id"]
    reused = _refused(_stage, path, [{"key": "data.allowed_lateness_ms", "value": "2"}], rk)
    assert (reused.code, reused.field) == ("E_CONFLICT", "request_key")


def test_apply_is_crash_safe(tmp_path: Path, write_sim_config: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _cfg(tmp_path, write_sim_config)
    _stage(path, [{"key": "data.allowed_lateness_ms", "value": "1"}])
    _apply(path)
    old = load_config(path)
    _stage(path, [{"key": "data.allowed_lateness_ms", "value": "2"}])
    real_replace = os.replace

    def crash(src: Any, dst: Any) -> None:
        if str(dst).endswith("qp.managed.toml"):
            raise OSError("power loss")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", crash)
    with pytest.raises(OSError):
        _apply(path)
    monkeypatch.setattr(os, "replace", real_replace)
    # the old overlay is intact (no temp file left behind) and still loads; the pending change is still there
    assert load_config(path).data.allowed_lateness_ms == 1 and load_config(path).managed_sha256 == old.managed_sha256
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith(".qp.managed")) == []
    applied = _apply(path)
    assert load_config(path).data.allowed_lateness_ms == 2 and applied["ok"]


# ---------------------------------------------------------------------------------------------- repair (V5)


def test_a_hand_written_tier3_key_never_bricks_the_repair_commands(
    tmp_path: Path, write_sim_config: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _cfg(tmp_path, write_sim_config)
    _stage(path, [{"key": "data.allowed_lateness_ms", "value": "1"}])
    _apply(path)
    managed = tmp_path / "qp.managed.toml"
    managed.write_bytes(managed.read_bytes() + b'[exec]\nidentity = "qpx-evil"\n')
    with pytest.raises(ConfigError, match="qp config revert exec.identity"):
        load_config(path)
    assert main(["data", "run", "--config", str(path)]) == 72  # BOOT_REFUSED: shows as rc=72 on /modules
    assert main(["down", "--web-only", "--config", str(path)]) == 0
    calls: list[Path] = []
    monkeypatch.setattr("qp_cli.commands.up.ensure_web", lambda cfg, *, required: calls.append(cfg.path) or 0)
    assert main(["up", "--web-only", "--config", str(path)]) == 0 and calls == [path.resolve()]

    rc, state = _cli(capsys, monkeypatch, path, "state", "--json")
    assert rc == 0 and state["merged"] is False
    assert [(e["key"], e["code"], e["revertable"]) for e in state["managed_errors"]] == [
        ("exec.identity", "E_MANAGED_FORBIDDEN", True)
    ]
    # stage is refused until the overlay is repaired
    assert _refused(_stage, path, [{"key": "data.allowed_lateness_ms", "value": "2"}]).code == "E_MANAGED_INVALID"
    rc, out = _cli(
        capsys,
        monkeypatch,
        path,
        "revert",
        stdin={"request_key": _rk(), "expected": _expected(path), "key": "exec.identity"},
    )
    assert rc == 0 and out["ok"] and out["managed_errors"] == []
    cfg = load_config(path)
    assert cfg.exec.identity == "qpx-g1" and cfg.data.allowed_lateness_ms == 1


def test_rollback_restores_the_pre_apply_backup_even_from_broken_toml(
    tmp_path: Path, write_sim_config: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _cfg(tmp_path, write_sim_config)
    _stage(path, [{"key": "data.allowed_lateness_ms", "value": "1"}])
    _apply(path)
    first = (tmp_path / "qp.managed.toml").read_bytes()
    _stage(path, [{"key": "data.symbols", "value": ["000001.SZ"]}])
    _apply(path)
    (tmp_path / "qp.managed.toml").write_bytes(b"not [ toml")
    rc, state = _cli(capsys, monkeypatch, path, "state", "--json")
    assert rc == 0 and state["managed_errors"][0]["code"] == "E_MANAGED_TOML" and state["rollback"]["action"] == "APPLY"
    rc, out = _cli(capsys, monkeypatch, path, "revert", "data.symbols")
    assert rc == 5 and out["code"] == "E_MANAGED_UNPARSEABLE"
    rc, out = _cli(capsys, monkeypatch, path, "rollback", "--scope", "data")
    assert rc == 0 and out["ok"]
    assert (tmp_path / "qp.managed.toml").read_bytes() == first and load_config(path).data.symbols == ("600519.SH",)
    rc, out = _cli(capsys, monkeypatch, path, "rollback", "--scope", "data")
    assert rc == 0 and not (tmp_path / "qp.managed.toml").exists()
    assert load_config(path).data.allowed_lateness_ms == 3000
    rc, out = _cli(capsys, monkeypatch, path, "rollback", "--scope", "data")
    assert (rc, out["code"]) == (5, "E_NOTHING_TO_ROLLBACK")


def test_a_data_change_never_launders_an_unaccepted_account_onboarding(tmp_path: Path, write_sim_config: Any) -> None:
    from qp_cli.commands.account import onboard

    path = _cfg(tmp_path, write_sim_config)
    cfg = load_config(path)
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
    onboarded = load_config(path)
    assert pending_acceptance(onboarded)
    _stage(path, [{"key": "data.allowed_lateness_ms", "value": "1"}])
    _apply(path)
    after = load_config(path)
    assert pending_acceptance(after) and after.exec_config_sha256 == onboarded.exec_config_sha256
    assert main(["exec", "run", "--config", str(path)]) == 72


def test_config_writes_never_touch_secrets_toml(
    tmp_path: Path, write_sim_config: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _cfg(tmp_path, write_sim_config)
    (tmp_path / "secrets.toml").write_text('[data]\nt = "plain"\n', encoding="utf-8")
    touched: list[str] = []

    def guard(name: Any) -> None:
        if isinstance(name, str | os.PathLike) and "secrets.toml" in str(os.fspath(name)):
            touched.append(str(name))
            raise AssertionError(f"secrets.toml touched: {name}")

    real_open, real_io_open, real_stat = builtins.open, io.open, os.stat

    def g_open(file: Any, *a: Any, **kw: Any) -> Any:
        guard(file)
        return real_open(file, *a, **kw)

    def g_io_open(file: Any, *a: Any, **kw: Any) -> Any:
        guard(file)
        return real_io_open(file, *a, **kw)

    def g_stat(p: Any, *a: Any, **kw: Any) -> Any:
        guard(p)
        return real_stat(p, *a, **kw)

    monkeypatch.setattr(builtins, "open", g_open)
    monkeypatch.setattr(io, "open", g_io_open)
    monkeypatch.setattr(os, "stat", g_stat)
    for meth in ("read_bytes", "read_text", "open", "stat", "exists", "is_file"):
        real = getattr(pathlib.Path, meth)

        def wrapped(self: Path, *a: Any, _real: Any = real, **kw: Any) -> Any:
            guard(self)
            return _real(self, *a, **kw)

        monkeypatch.setattr(pathlib.Path, meth, wrapped)
    rc, staged = _cli(capsys, monkeypatch, path, "stage", "--set", "data.symbols=000001.SZ,600000.SH")
    assert rc == 0 and staged["ok"]
    for argv in (("apply", "--scope", "data"), ("revert", "data.symbols"), ("rollback", "--scope", "data")):
        rc, out = _cli(capsys, monkeypatch, path, *argv)
        assert rc == 0 and out["ok"], out
    rc, out = _cli(capsys, monkeypatch, path, "state", "--json")
    assert rc == 0 and touched == []


# ---------------------------------------------------------------------------------------------- review regressions


def test_rollback_that_removes_the_overlay_records_the_all_zero_fingerprint(
    tmp_path: Path, write_sim_config: Any
) -> None:
    path = _cfg(tmp_path, write_sim_config)
    _stage(path, [{"key": "data.allowed_lateness_ms", "value": "1"}])
    applied = _apply(path)
    req = {"request_key": _rk(), "expected": _expected(path), "scope": "data"}
    rolled = cw.rollback(load_config_layers(path), req)
    zero = "0" * 64
    assert not (tmp_path / "qp.managed.toml").exists() and load_config(path).managed_sha256 == zero
    assert rolled["managed_sha256"] == zero != applied["managed_sha256"]
    assert rolled["new"]["managed_sha256"] == zero and rolled["prev"]["managed_sha256"] == applied["managed_sha256"]
    assert cw.read_config_audits(load_config(path).run_dir)[-1]["new"]["managed_sha256"] == zero
    replay = cw.rollback(load_config_layers(path), req)
    assert replay["idempotent"] is True and replay["applied"] is True


def test_revert_schema_ver_repairs_an_overlay_that_omits_it(tmp_path: Path, write_sim_config: Any) -> None:
    path = _cfg(tmp_path, write_sim_config)
    (tmp_path / "qp.managed.toml").write_bytes(b"[data]\nallowed_lateness_ms = 5000\n")
    layers = load_config_layers(path)
    assert [(i.key, i.code) for i in layers.managed_errors] == [("schema_ver", "E_MANAGED_SCHEMA_VER")]
    out = cw.revert(layers, {"request_key": _rk(), "expected": _expected(path), "key": "schema_ver"})
    assert out["ok"] and out["managed_errors"] == []
    cfg = load_config(path)
    assert cfg.data.allowed_lateness_ms == 5000
    # a valid schema_ver is not an override: nothing to revert
    again = _refused(
        cw.revert, load_config_layers(path), {"request_key": _rk(), "expected": _expected(path), "key": "schema_ver"}
    )
    assert again.code == "E_NOT_OVERRIDDEN"


def test_rollback_scope_data_never_undoes_an_exec_scope_write(tmp_path: Path, write_sim_config: Any) -> None:
    path = _cfg(tmp_path, write_sim_config, edits=(('env = "sim"', 'env = "live"'), LIVE_EDIT))
    managed = tmp_path / "qp.managed.toml"
    managed.write_bytes(b'schema_ver = 1\n[sim]\nstart = "10:00:00"\n')
    assert load_config(path).managed_inactive == ("sim.start",)
    out = cw.revert(load_config_layers(path), {"request_key": _rk(), "expected": _expected(path), "key": "sim.start"})
    assert out["scope"] == "exec"
    req = {"request_key": _rk(), "expected": _expected(path), "scope": "data"}
    assert _refused(cw.rollback, load_config_layers(path), req).code == "E_NOTHING_TO_ROLLBACK"
    assert b"[sim]" not in managed.read_bytes()
    assert cw.read_config_audits(load_config(path).run_dir)[-1]["action"] == "REVERT"
