"""qp-web Tier 1 settings (`/api/web/settings`) and the read-only config overview (`/api/config/schema|state`)."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("starlette")

from tests.unit.web.webkit import DB_ID, PORT, FakeExec, asgi, running, until  # noqa: E402

from qp_contracts.enums import AccountType, OrderBiz  # noqa: E402
from qp_contracts.model.ctl_views import AccountStaticView, PlatformConfigView  # noqa: E402
from qp_web.meta import Expected  # noqa: E402
from qp_web.runtime import Timing, WebConfig  # noqa: E402
from qp_web.server import create_app  # noqa: E402

FAST = Timing(
    ping_interval_s=0.1,
    unresponsive_after_s=2.0,
    read_timeout_s=2.0,
    write_timeout_s=2.0,
    read_through_wait_s=2.0,
    reconnect_backoff_s=(0.05, 0.1),
    retry_backoff_s=(0.05, 0.1),
    tick_s=0.01,
    state_poll_s=0.05,
)
QP_TOML = """
[platform]
env = "sim"
execution_group = "g1"
home = "."
trading_day = "20260401"

[exec]
db = "data/exec.db"
broker_id = "sim"
gateway_id = "gw1"
identity = "qpx-g1"
monitor_identity = "qpm-g1"

[[exec.accounts]]
account_id = "a1"
account_type = "STOCK"
entity_id = "E1"
capital_cap_e4 = 5000000000

[exec.fees]
schedule_id = "cn_a"

[sim]
calendar = ["20260401"]

[web]
config_management = "terminal_accept"
"""
SETTINGS = {
    "gateway_url": "https://gw.example:8443/work",
    "bars_default_count": "200",
    "bars_default_period": "15m",
    "bars_default_adjust": "FRONT_RATIO",
    "explorer_symbols": ["600519.SH", "000001.SZ", "600519.SH"],
}


def run(coro: Any) -> Any:
    return asyncio.run(asyncio.wait_for(coro, 60))


def _app(
    home: Path | None, *, cmd: tuple[str, ...] | None = None, fake: FakeExec | None = None, gw: str | None = None
) -> Any:
    expected = Expected(env="sim", execution_group="g1", db_id=DB_ID)
    cfg = WebConfig(
        port=PORT,
        expected=expected,
        qp_home=home,
        ctl_port=None if fake is None else fake.port,
        timing=FAST,
        config_command=cmd,
        gateway_url=gw,
    )
    return create_app(port=PORT, expected=expected, config=cfg)


def _config_cmd(tmp_path: Path) -> tuple[str, ...]:
    path = tmp_path / "qp.toml"
    path.write_text(QP_TOML)
    return (sys.executable, "-I", "-m", "qp_cli", "config", "--config", str(path))


def test_settings_answer_501_without_qp_home() -> None:
    async def body() -> None:
        app = _app(None)
        got = await asgi(app, "GET", "/api/web/settings")
        assert (got.status, got.json()["code"]) == (501, "E_SETTINGS_UNCONFIGURED")
        post = await asgi(app, "POST", "/api/web/settings", body={"expected_etag": "x", "settings": SETTINGS})
        assert (post.status, post.json()["code"]) == (501, "E_SETTINGS_UNCONFIGURED")

    run(body())


def test_settings_cas_write_audit_and_meta_gateway_override(tmp_path: Path) -> None:
    async def body() -> None:
        app = _app(tmp_path, gw="http://127.0.0.1:8799/")
        first = (await asgi(app, "GET", "/api/web/settings")).json()
        assert first["settings"]["gateway_url"] is None and first["settings"]["explorer_symbols"] == []
        assert first["fallback"]["gateway_url"] == "http://127.0.0.1:8799/"
        assert (await asgi(app, "GET", "/api/meta")).json()["web"]["gateway_url"] == "http://127.0.0.1:8799/"

        put = await asgi(app, "PUT", "/api/web/settings", body=b"{}")
        assert put.status == 405
        bare = await asgi(
            app, "POST", "/api/web/settings", body={"expected_etag": first["etag"], "settings": SETTINGS}, host="evil:1"
        )
        assert bare.status == 421

        ok = await asgi(app, "POST", "/api/web/settings", body={"expected_etag": first["etag"], "settings": SETTINGS})
        got = ok.json()
        assert ok.status == 200 and got["etag"] != first["etag"]
        assert got["settings"]["explorer_symbols"] == ["600519.SH", "000001.SZ"]
        assert got["settings"]["bars_default_count"] == "200" and got["updated_us"] is not None
        on_disk = json.loads((tmp_path / "web" / "settings.json").read_text())
        assert on_disk["settings"]["bars_default_count"] == 200
        audit = [json.loads(x) for x in (tmp_path / "web" / "settings_audit.jsonl").read_text().splitlines()]
        assert len(audit) == 1 and audit[0]["action"] == "WEB_SETTINGS_SET"
        assert audit[0]["prev_etag"] == first["etag"] and audit[0]["new_etag"] == got["etag"]
        assert set(audit[0]["changes"]) == set(SETTINGS)
        assert (await asgi(app, "GET", "/api/meta")).json()["web"]["gateway_url"] == SETTINGS["gateway_url"]

        stale = await asgi(
            app, "POST", "/api/web/settings", body={"expected_etag": first["etag"], "settings": SETTINGS}
        )
        assert (stale.status, stale.json()["code"], stale.json()["etag"]) == (409, "E_CONFLICT", got["etag"])
        assert len((tmp_path / "web" / "settings_audit.jsonl").read_text().splitlines()) == 1

        cleared = {**SETTINGS, "gateway_url": None, "bars_default_count": None, "explorer_symbols": []}
        back = await asgi(app, "POST", "/api/web/settings", body={"expected_etag": got["etag"], "settings": cleared})
        assert back.status == 200
        assert (await asgi(app, "GET", "/api/meta")).json()["web"]["gateway_url"] == "http://127.0.0.1:8799/"

    run(body())


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("gateway_url", "javascript:alert(1)"),
        ("gateway_url", "ftp://gw.example/"),
        ("gateway_url", "http://user:pw@gw.example/"),
        ("gateway_url", "http:///nohost"),
        ("gateway_url", "http://gw.example/\x07"),
        ("gateway_url", "http://gw.example/a b"),
        ("gateway_url", "http://gw.example:99999/"),
        ("gateway_url", "http://gw.example/" + "a" * 512),
        ("bars_default_count", "0"),
        ("bars_default_count", "501"),
        ("bars_default_count", "01"),
        ("bars_default_count", True),
        ("bars_default_period", "2m"),
        ("bars_default_adjust", "BACK"),
        ("explorer_symbols", ["600519.sh"]),
        ("explorer_symbols", "600519.SH"),
        ("explorer_symbols", [f"{600000 + i}.SH" for i in range(51)]),
    ],
)
def test_settings_validation_rejects_bad_values(tmp_path: Path, field: str, value: Any) -> None:
    async def body() -> None:
        app = _app(tmp_path)
        etag = (await asgi(app, "GET", "/api/web/settings")).json()["etag"]
        bad = await asgi(
            app, "POST", "/api/web/settings", body={"expected_etag": etag, "settings": {**SETTINGS, field: value}}
        )
        assert bad.status == 400 and bad.json()["code"] == "E_INVALID_PARAMS"
        assert bad.json()["field"].startswith(f"settings.{field}")
        assert not (tmp_path / "web" / "settings.json").exists()

    run(body())


def test_settings_body_shape_is_strict(tmp_path: Path) -> None:
    async def body() -> None:
        app = _app(tmp_path)
        etag = (await asgi(app, "GET", "/api/web/settings")).json()["etag"]
        extra = await asgi(app, "POST", "/api/web/settings", body={"expected_etag": etag, "settings": SETTINGS, "x": 1})
        assert (extra.status, extra.json()["code"]) == (400, "E_INVALID_BODY")
        partial = {k: v for k, v in SETTINGS.items() if k != "gateway_url"}
        miss = await asgi(app, "POST", "/api/web/settings", body={"expected_etag": etag, "settings": partial})
        assert (miss.status, miss.json()["field"]) == (400, "settings")
        hint = await asgi(
            app,
            "POST",
            "/api/web/settings",
            body={"expected_etag": etag, "settings": {**SETTINGS, "ui_refresh_hint_ms": "1"}},
        )
        assert hint.status == 400

    run(body())


def test_config_overview_degrades_cleanly_when_unconfigured(tmp_path: Path) -> None:
    async def body() -> None:
        app = _app(tmp_path)
        rt = app.state.runtime
        async with running(app):
            await until(lambda: rt.link.attempted)
            assert (await asgi(app, "GET", "/api/meta")).json()["web"]["config_overview"] is False
            schema = await asgi(app, "GET", "/api/config/schema")
            assert schema.status == 200 and schema.json()["configured"] is False and schema.json()["schema"] is None
            state = await asgi(app, "GET", "/api/config/state")
            got = state.json()
            assert state.status == 200 and got["configured"] is False and got["code"] == "E_CONFIG_UNCONFIGURED"
            assert got["degraded"]["env"] == "sim" and got["degraded"]["platform_config"] is None
            assert got["degraded"]["exec_state"] == "not_running"

    run(body())


def test_config_overview_runs_qp_config_lazily_and_adds_running_values(tmp_path: Path) -> None:
    async def body() -> None:
        fake = FakeExec()
        fake.handlers["platform_config"] = lambda _req: PlatformConfigView(
            config_sha256="a1" * 32,
            accounts=(
                AccountStaticView(
                    account_id="a1",
                    account_type=AccountType.STOCK,
                    entity_id="E1",
                    enabled_biz=(OrderBiz.BUY, OrderBiz.SELL),
                    capital_cap_e4=4_000_000_000,
                ),
            ),
            enabled_algos=("DirectLimit",),
            max_legs=64,
            max_strategies=16,
        )
        await fake.start()
        app = _app(tmp_path, cmd=_config_cmd(tmp_path), fake=fake)
        rt = app.state.runtime
        assert rt.config_schema is None
        async with running(app):
            assert rt.config_schema is None  # never loaded during lifespan
            await until(lambda: rt.exec_link_state() == "live")
            assert (await asgi(app, "GET", "/api/meta")).json()["web"]["config_overview"] is True
            schema = (await asgi(app, "GET", "/api/config/schema")).json()
            assert schema["configured"] is True and schema["schema"]["schema_ver"] == "1"
            assert rt.config_schema is not None
            got = (await asgi(app, "GET", "/api/config/state")).json()
            result = got["result"]
            assert got["configured"] is True and result["config_management"] == "terminal_accept"
            keys = {k["key"]: k for k in result["keys"]}
            cap = keys["exec.accounts.a1.capital_cap_e4"]
            assert (cap["effective_value"], cap["running_value"], cap["managed_value"]) == (
                "5000000000",
                "4000000000",
                None,
            )
            assert keys["exec.max_strategies"]["running_value"] == "16"
            assert keys["data.symbols"]["running_value"] is None
            running_info = result["running"]
            assert running_info["exec_state"] == "live" and running_info["config_sha256"] == "a1" * 32
            assert running_info["pending_restart"] is True
        await fake.stop()

    run(body())
