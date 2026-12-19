"""Live qp-exec assembly: `[exec.broker]` / `[exec.monitor]`, the built-in QMT broker and two-phase monitor factories,
load-time fail-closed checks, `[exec]` secret references and `build_ports` failures mapped to BOOT_REFUSED."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from qp_broker_qmt import QmtBrokerPort, QmtMonitorEventPort
from qp_cli import exitcodes
from qp_cli.bootrefusal import BOOT_REFUSAL_FILE
from qp_cli.commands.exec import build_ports, exec_secrets, run_exec
from qp_cli.config import ConfigError, PlatformConfig, config_tree, load_config
from qp_cli.factories import qmt
from qp_cli.secrets import SecretError, SectionedSecrets, put_secret

LIVE = """
[platform]
env = "live"
execution_group = "g1"
home = "."
trading_day = "20260401"

[exec]
db = "data/exec.db"
broker_id = "qmt"
gateway_id = "gw1"
identity = "qpx-g1"
monitor_identity = "qpm-g1"
broker_factory = "{broker}"
reference_factory = "{reference}"
monitor_factory = "{monitor}"

[[exec.accounts]]
account_id = "a1"
entity_id = "E1"
capital_cap_e4 = 5000000000

[exec.fees]
schedule_id = "cn_a"

[exec.reference]
url = "tcp://127.0.0.1:9100"
secret = "secret://exec/ref"

[exec.broker]
url = "tcp://127.0.0.1:9000"
secret = "secret://exec/qpx"
channel_mode = "split"
{broker_extra}
[exec.monitor]
secret = "secret://exec/qpm"
{monitor_extra}
"""
BUILTIN = {
    "broker": "qp_cli.factories.qmt:broker",
    "reference": "qp_cli.factories.qmt:reference",
    "monitor": "qp_cli.factories.qmt:monitor",
}


def _write(home: Path, *, broker_extra: str = "", monitor_extra: str = "", **over: str) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    path = home / "qp.toml"
    path.write_text(LIVE.format(broker_extra=broker_extra, monitor_extra=monitor_extra, **{**BUILTIN, **over}))
    return path


def _secrets(home: Path) -> SectionedSecrets:
    for name, value in (("ref", "s-ref"), ("qpx", "s-qpx"), ("qpm", "s-qpm")):
        put_secret(home / "secrets.toml", "exec", name, value)
    return SectionedSecrets(home / "secrets.toml", sections={"exec"})


# ---------------------------------------------------------------------------------------------- config


def test_monitor_session_defaults_url_from_broker_but_never_the_secret(tmp_path: Path) -> None:
    cfg = load_config(_write(tmp_path))
    broker, monitor = cfg.exec.broker, cfg.exec.monitor
    assert broker is not None and monitor is not None
    assert monitor.url == broker.url == "tcp://127.0.0.1:9000"
    assert (broker.secret, monitor.secret) == ("secret://exec/qpx", "secret://exec/qpm")
    assert broker.seq_store == (tmp_path / "data" / "qpx.seq.json").resolve()
    assert monitor.seq_store == (tmp_path / "data" / "qpm.seq.json").resolve()
    assert broker.channel_mode == "split" and monitor.channel_mode == "multiplexed"
    tree = config_tree(cfg)["exec"]
    assert tree["monitor_factory"] == BUILTIN["monitor"] and tree["monitor"]["secret"] == "secret://exec/qpm"  # noqa: S105
    # the sessions are exec scope: a change re-fingerprints the config qp-exec runs (accept gate, pending_restart)
    other = load_config(_write(tmp_path / "o", monitor_extra='seq_store = "data/other.seq.json"'))
    assert other.exec_config_sha256 != cfg.exec_config_sha256
    custom = load_config(_write(tmp_path / "c", monitor_extra='url = "tcp://127.0.0.1:9001"'))
    assert custom.exec.monitor is not None and custom.exec.monitor.url == "tcp://127.0.0.1:9001"


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        ({"monitor": ""}, "monitor_factory"),
        ({"monitor_extra": 'seq_store = "data/qpx.seq.json"'}, "exec.monitor.seq_store must differ"),
        ({"broker_extra": 'seq_store = "data/exec.db"'}, "exec.db must differ"),
        ({"broker_extra": 'secret = "secret://data/qpx"'}, r"secret://exec/<name> reference"),
    ],
)
def test_live_config_fails_closed(tmp_path: Path, edit: dict[str, str], message: str) -> None:
    path = _write(tmp_path, **edit)
    text = path.read_text()
    if edit.get("monitor") == "":
        text = text.replace('monitor_factory = ""\n', "")
    if "secret://data/qpx" in text:  # the edit appended a second `secret` line: keep only the bad one
        text = text.replace('secret = "secret://exec/qpx"\n', "")
    path.write_text(text)
    with pytest.raises(ConfigError, match=message):
        load_config(path)


def test_live_config_requires_builtin_factory_keys_and_the_monitor_prefix(tmp_path: Path) -> None:
    path = _write(tmp_path)
    no_monitor_secret = path.read_text().replace('secret = "secret://exec/qpm"\n', "")
    path.write_text(no_monitor_secret)
    with pytest.raises(ConfigError, match=r"\[exec.monitor\].secret \(never inherited"):
        load_config(path)
    path = _write(tmp_path / "u")
    path.write_text(path.read_text().replace('url = "tcp://127.0.0.1:9000"\n', ""))
    with pytest.raises(ConfigError, match=r"qmt:broker needs \[exec.broker\].url"):
        load_config(path)
    path = _write(tmp_path / "p")
    path.write_text(path.read_text().replace('monitor_identity = "qpm-g1"', 'monitor_identity = "qpx-mon"'))
    with pytest.raises(ConfigError, match="monitor_identity must be 'qpm-"):
        load_config(path)


@pytest.mark.parametrize(
    ("extra", "key"),
    [
        ("", "exec.broker.secret"),
        ('[exec.monitor.zmq]\nclient_secret_key = "secret://exec/zk"\n', "exec.monitor.zmq.client_secret_key"),
    ],
)
def test_exec_secrets_refuses_any_exec_ref_without_a_secrets_file(tmp_path: Path, extra: str, key: str) -> None:
    cfg = load_config(_write(tmp_path, monitor_extra=extra))
    with pytest.raises(FileNotFoundError, match=key):
        exec_secrets(cfg)
    ref_only = dataclasses.replace(
        cfg,
        exec=dataclasses.replace(cfg.exec, broker=None, monitor=None),
    )
    with pytest.raises(FileNotFoundError, match="exec.reference.secret"):
        exec_secrets(ref_only)


# ---------------------------------------------------------------------------------------------- factories


def test_broker_factory_maps_the_exec_session(tmp_path: Path) -> None:
    cfg = load_config(_write(tmp_path))
    resolver = _secrets(tmp_path)
    bc = qmt.broker_config(cfg, resolver, 7)
    assert (bc.url, bc.identity, bc.secret, bc.gateway_id, bc.broker_id) == (
        "tcp://127.0.0.1:9000",
        "qpx-g1",
        "s-qpx",
        "gw1",
        "qmt",
    )
    assert bc.seq_store_path == str((tmp_path / "data" / "qpx.seq.json").resolve()) and bc.boot_seq == 7
    assert bc.channel_mode == "split"
    assert isinstance(qmt.broker(cfg, resolver, 3), QmtBrokerPort)


def _with_monitor(cfg: PlatformConfig, **over: Any) -> PlatformConfig:
    ex = cfg.exec
    assert ex.monitor is not None
    fields = {k: v for k, v in over.items() if k in ("monitor_identity",)}
    sess = {k: v for k, v in over.items() if k not in fields}
    return dataclasses.replace(
        cfg, exec=dataclasses.replace(ex, monitor=dataclasses.replace(ex.monitor, **sess), **fields)
    )


def test_monitor_factory_is_two_phase(tmp_path: Path) -> None:
    cfg = load_config(_write(tmp_path))
    resolver = _secrets(tmp_path)
    make = qmt.monitor(cfg, resolver)
    port = make(7)
    assert isinstance(port, QmtMonitorEventPort)
    mc = port._cfg  # noqa: SLF001 - the validated config travels into the port
    assert (mc.identity, mc.secret, mc.exec_identity, mc.boot_seq) == ("qpm-g1", "s-qpm", "qpx-g1", 7)
    assert mc.seq_store_path == str((tmp_path / "data" / "qpm.seq.json").resolve())
    assert make(9)._cfg.boot_seq == 9  # noqa: SLF001

    broker = cfg.exec.broker
    assert broker is not None
    for bad, message in (
        (_with_monitor(cfg, monitor_identity="qpz-g1"), r"\[exec.monitor\]: identity must be 'qpm-"),
        (_with_monitor(cfg, monitor_identity="qpx-g1"), "must differ from exec_identity"),
        (_with_monitor(cfg, seq_store=broker.seq_store), "independent from exec_seq_store_path"),
        (_with_monitor(cfg, secret=None), r"needs \[exec.monitor\].secret"),
    ):
        with pytest.raises(ValueError, match=message):
            qmt.monitor(bad, resolver)  # eager phase: refused before any port is built
    with pytest.raises(ValueError, match="secrets resolver"):
        qmt.monitor(cfg, None)
    # secrets are resolved from section [exec] only
    with pytest.raises(SecretError):
        qmt.monitor(_with_monitor(cfg, secret="secret://exec/absent"), resolver)  # noqa: S106


# ---------------------------------------------------------------------------------------------- build_ports / run_exec


@pytest.fixture
def fake_factories(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    mod = types.ModuleType("qp_test_live_factories")
    mod.reference = lambda cfg, resolver: object()  # type: ignore[attr-defined]
    mod.broker = lambda cfg, resolver, boot: object()  # type: ignore[attr-defined]

    def monitor(cfg: Any, resolver: Any) -> Any:
        raise ValueError("[exec.monitor]: identity must be 'qpm-<execution_group>'")

    mod.monitor = monitor  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, mod.__name__, mod)
    return mod


def test_live_build_ports_wires_the_monitor_eagerly(
    tmp_path: Path, fake_factories: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[int] = []
    fake_factories.monitor = lambda cfg, resolver: lambda boot: made.append(boot) or object()  # type: ignore[attr-defined]
    path = _write(
        tmp_path,
        broker="qp_test_live_factories:broker",
        reference="qp_test_live_factories:reference",
        monitor="qp_test_live_factories:monitor",
    )
    wired: list[tuple[Any, Any, Any]] = []
    monkeypatch.setattr("qp_cli.monitoring.MonitorWiring", lambda rt, port, opts: wired.append((rt, port, opts)))
    ports, clock, drivers, _ = build_ports(load_config(path), None, {})
    assert ports.monitor_factory is not None and clock is None and drivers == []
    rt = types.SimpleNamespace(journal=types.SimpleNamespace(boot_seq=11))
    ports.monitor_factory(rt)  # type: ignore[arg-type]
    assert made == [11]  # the port is built from the journal's boot_seq, per boot
    opts = wired[0][2]
    assert (opts.exec_owner, opts.monitor_identity, opts.start) == ("qpx-g1", "qpm-g1", "STORED")


@pytest.mark.parametrize("monitor", ["qp_test_live_factories:monitor", "qp_test_no_such_module:monitor"])
def test_build_ports_failure_is_a_boot_refusal(
    tmp_path: Path, fake_factories: types.ModuleType, capsys: pytest.CaptureFixture[str], monitor: str
) -> None:
    path = _write(
        tmp_path,
        broker="qp_test_live_factories:broker",
        reference="qp_test_live_factories:reference",
        monitor=monitor,
    )
    cfg = load_config(path)
    assert asyncio.run(run_exec(cfg, resolver=None)) == exitcodes.BOOT_REFUSED
    rec = json.loads((cfg.run_dir / BOOT_REFUSAL_FILE).read_text())
    assert rec["code"] == "E_PORTS" and "ValueError" in rec["reason"]
    err = capsys.readouterr().err
    assert "boot refused: ports" in err and "Traceback" not in err
    assert not cfg.exec.db.exists()  # refused before exec.db is touched
