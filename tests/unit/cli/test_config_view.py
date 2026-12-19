"""`[web].config_management`, the config fingerprints and the read-only `qp config schema|state` command."""

from __future__ import annotations

import builtins
import hashlib
import io
import json
import os
import pathlib
from pathlib import Path
from typing import Any

import pytest
from tests.unit.cli.conftest import LIVE_EDIT

from qp_cli.commands.up import web_argv
from qp_cli.config import ConfigError, load_config
from qp_cli.main import main


def _write(home: Path, write_sim_config: Any, *edits: tuple[str, str], extra: str = "") -> Path:
    path: Path = write_sim_config(home)
    text = path.read_text(encoding="utf-8")
    for old, new in edits:
        assert old in text, old
        text = text.replace(old, new, 1)
    path.write_text(text + extra, encoding="utf-8")
    return path


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> dict[str, Any]:
    capsys.readouterr()
    assert main(list(argv)) == 0
    doc: dict[str, Any] = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    return doc


def test_config_management_defaults_off_and_is_validated(tmp_path: Path, write_sim_config: Any) -> None:
    path = _write(tmp_path, write_sim_config)
    cfg = load_config(path)
    assert cfg.web.config_management == "off" and "--config-command" not in web_argv(cfg)
    for mode in ("terminal_accept", "web_accept"):
        cfg = load_config(_write(tmp_path, write_sim_config, ("[web]\n", f'[web]\nconfig_management = "{mode}"\n')))
        argv = web_argv(cfg)
        assert cfg.web.config_management == mode
        cmd = json.loads(argv[argv.index("--config-command") + 1])
        assert cmd[-4:] == ["qp_cli", "config", "--config", str(cfg.path)] and cmd[1] == "-I"
    with pytest.raises(ConfigError, match="web.config_management"):
        load_config(_write(tmp_path, write_sim_config, ("[web]\n", '[web]\nconfig_management = "on"\n')))


def test_fingerprints_follow_their_scope(tmp_path: Path, write_sim_config: Any) -> None:
    base = load_config(_write(tmp_path / "a", write_sim_config))
    assert base.base_sha256 == base.raw_sha256 == hashlib.sha256(base.path.read_bytes()).hexdigest()
    assert base.managed_sha256 == base.managed_exec_sha256 == "0" * 64
    assert base.data_config_sha256 is not None and len(base.exec_config_sha256) == 64

    data = load_config(_write(tmp_path / "a", write_sim_config, extra='\n[data]\nsymbols = ["600519.SH"]\n'))
    assert data.exec_config_sha256 == base.exec_config_sha256 and data.data_config_sha256 != base.data_config_sha256

    web = load_config(_write(tmp_path / "a", write_sim_config, ("[web]\n", "[web]\nport = 8781\n")))
    assert (web.exec_config_sha256, web.data_config_sha256) == (base.exec_config_sha256, base.data_config_sha256)
    assert web.raw_sha256 != base.raw_sha256

    cap = load_config(_write(tmp_path / "a", write_sim_config, ("5000000000", "6000000000")))
    assert cap.exec_config_sha256 != base.exec_config_sha256 and cap.data_config_sha256 == base.data_config_sha256

    enabled = load_config(_write(tmp_path / "a", write_sim_config, extra="\n[data]\nenabled = true\n"))
    assert enabled.exec_config_sha256 != base.exec_config_sha256

    managed = tmp_path / "a" / "qp.managed.toml"
    managed.write_bytes(b"schema_ver = 1\n")
    again = load_config(_write(tmp_path / "a", write_sim_config))
    assert again.managed_sha256 == hashlib.sha256(b"schema_ver = 1\n").hexdigest()
    assert again.managed_exec_sha256 == "0" * 64 and again.exec_config_sha256 == base.exec_config_sha256
    assert dict(again.managed_values) == {} and not any("qp.managed.toml" in w for w in again.warnings)


def test_schema_lists_every_section_with_tiers_locks_and_annotations(
    tmp_path: Path, write_sim_config: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path, write_sim_config)
    doc = _run(capsys, "config", "--config", str(path), "schema", "--json")
    assert doc["schema_ver"] == 1
    headers = [s["header"] for s in doc["sections"]]
    assert headers == [
        "[platform]",
        "[exec]",
        "[exec.fees]",
        "[exec.alerts]",
        "[exec.reference]",
        "[exec.broker]",
        "[exec.monitor]",
        "[[exec.accounts]]",
        "[sim]",
        "[sim.market]",
        "[[sim.instruments]]",
        "[data]",
        "[data.tickflow]",
        "[data.qmt]",
        "[data.qmt.tls]",
        "[data.qmt.zmq]",
        "[web]",
        "[deploy]",
    ]
    keys = {k["key"]: k for s in doc["sections"] for k in s["keys"]}
    assert {k["tier"] for k in keys.values()} == {"2-D", "2-X", "3"}
    for name in ("exec.max_strategies", "exec.accounts.*.enabled_biz"):
        assert keys[name]["not_enforced_by_exec"] is True and keys[name]["tier"] == "3"
        assert keys[name]["lock"]["code"] == "NOT_ENFORCED"
    assert sum(k["not_enforced_by_exec"] for k in keys.values()) == 2
    # every Tier 2 key is web-writable (2-D via qp-data restart, 2-X via the accept gate); Tier 3 never
    for k in keys.values():
        assert k["web_writable"] is (k["tier"] != "3") and k["cli_command"]
        assert (k["lock"] is not None) == (k["tier"] == "3")
    assert len(doc["managed_keys"]) == sum(k["tier"] != "3" for k in keys.values()) == 20
    assert "qp config stage" in keys["data.symbols"]["cli_command"]
    assert "--accept-config" in keys["exec.accounts.*.capital_cap_e4"]["cli_command"]
    assert keys["web.config_management"]["lock"]["code"] == "WEB_PRIVILEGE"
    assert keys["data.symbols"]["tier"] == "2-D" and keys["data.enabled"]["scope"] == "exec"
    assert keys["exec.accounts.*.capital_cap_e4"]["tier"] == "2-X"
    assert keys["data.tickflow.token"]["secret_ref"] is True
    assert "qp secrets set" in keys["data.tickflow.token"]["cli_command"]
    assert "qp up --web-only" in keys["web.port"]["cli_command"]


def test_state_reports_values_fingerprints_and_inactive_keys(
    tmp_path: Path, write_sim_config: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(
        tmp_path,
        write_sim_config,
        ('env = "sim"', 'env = "live"'),
        LIVE_EDIT,
        extra=(
            '\n[exec.alerts]\nwebhook_url = "https://u:p@hooks.example.com/x?token=abc"\n'
            '\n[data]\nsource = "tickflow"\n[data.tickflow]\ntoken = "secret://data/tickflow_token"\n'
        ),
    )
    cfg = load_config(path)
    doc = _run(capsys, "config", "--config", str(path), "state", "--json")
    assert (doc["env"], doc["data_source"], doc["config_management"]) == ("live", "tickflow", "off")
    assert doc["base_sha256"] == doc["raw_sha256"] == cfg.raw_sha256
    assert doc["exec_config_sha256"] == cfg.exec_config_sha256
    assert doc["data_config_sha256"] == cfg.data_config_sha256
    assert doc["managed_sha256"] == doc["managed_exec_sha256"] == "0" * 64
    keys = {k["key"]: k for k in doc["keys"]}
    cap = keys["exec.accounts.a1.capital_cap_e4"]
    assert (cap["base_value"], cap["effective_value"], cap["managed_value"]) == (5000000000, 5000000000, None)
    assert cap["tier"] == "2-X" and cap["explicit"] is True and cap["inactive"] is False
    assert keys["exec.accounts.a1.enabled_biz"]["explicit"] is False
    assert all(k["managed_value"] is None and k["base_value"] == k["effective_value"] for k in doc["keys"])
    # live: [sim] stays visible but inactive and locked
    assert keys["sim.calendar"]["inactive"] is True and keys["sim.calendar"]["tier"] == "3"
    assert keys["sim.instruments.600519.SH.tick_e4"]["tier"] == "3"
    assert keys["platform.trading_day"]["tier"] == "3"
    assert keys["data.qmt.max_symbols_per_call"]["inactive"] is True
    assert keys["data.tickflow.final_lag_ms"]["inactive"] is False
    assert keys["data.tickflow.token"]["effective_value"] == "secret://data/tickflow_token"
    hook = keys["exec.alerts.webhook_url"]
    assert hook["redacted"] is True and hook["effective_value"] == "https://hooks.example.com/…"
    assert "token=abc" not in json.dumps(doc) and "u:p@" not in json.dumps(doc)

    sim = _run(capsys, "config", "--config", str(_write(tmp_path / "s", write_sim_config)), "state", "--json")
    skeys = {k["key"]: k for k in sim["keys"]}
    assert skeys["sim.calendar"]["tier"] == "2-X" and skeys["sim.calendar"]["inactive"] is False
    assert skeys["platform.trading_day"]["tier"] == "2-X"
    assert skeys["data.tickflow.final_lag_ms"]["inactive"] is True


def test_qp_config_never_touches_secrets_toml(
    tmp_path: Path, write_sim_config: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write(
        tmp_path, write_sim_config, extra='\n[data]\nsource = "tickflow"\n[data.tickflow]\ntoken = "secret://data/t"\n'
    )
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
    with pytest.raises(AssertionError):
        (tmp_path / "secrets.toml").stat()
    touched.clear()
    for sub in ("state", "schema"):
        doc = _run(capsys, "config", "--config", str(path), sub, "--json")
        assert doc["schema_ver"] == 1
    assert touched == []
    assert "plain" not in capsys.readouterr().out
