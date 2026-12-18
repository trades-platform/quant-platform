"""qp-web Tier 2-D config writes (`POST /api/config/{stage,apply,discard,revert,rollback}`), driving the real
`qp config` CLI: 501/405/body checks, ctx gate, no data_restart from apply, and no false exec `pending_restart`."""

from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path
from typing import Any

import msgspec
import pytest

pytest.importorskip("starlette")

from tests.unit.web.webkit import DB_ID, PORT, FakeExec, asgi, running, until  # noqa: E402
from tests.web.e2e.fixtures import HarnessState, build_fake_exec  # noqa: E402

from qp_cli.config import load_config  # noqa: E402
from qp_contracts.enums import AccountType, OrderBiz  # noqa: E402
from qp_contracts.model.ctl_views import AccountStaticView, PlatformConfigView, RuntimeInfoView  # noqa: E402
from qp_web.api import CONFIG_WRITE_BODIES  # noqa: E402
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
CTX = {"env": "sim", "execution_group": "g1", "db_id": DB_ID, "boot_seq": "7"}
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

[data]
source = "tickflow"
symbols = ["600519.SH"]
[data.tickflow]
token = "secret://data/t"

[web]
config_management = "terminal_accept"
"""


def run(coro: Any) -> Any:
    return asyncio.run(asyncio.wait_for(coro, 90))


def _home(tmp_path: Path) -> tuple[Path, tuple[str, ...]]:
    path = tmp_path / "qp.toml"
    path.write_text(QP_TOML)
    return path, (sys.executable, "-I", "-m", "qp_cli", "config", "--config", str(path))


def _app(tmp_path: Path, fake: FakeExec | None, cmd: tuple[str, ...] | None) -> Any:
    expected = Expected(env="sim", execution_group="g1", db_id=DB_ID)
    cfg = WebConfig(
        port=PORT,
        expected=expected,
        qp_home=tmp_path,
        ctl_port=None if fake is None else fake.port,
        timing=FAST,
        config_command=cmd,
    )
    return create_app(port=PORT, expected=expected, config=cfg)


def _expected(path: Path) -> dict[str, str]:
    cfg = load_config(path)
    return {"base_sha256": cfg.base_sha256, "managed_sha256": cfg.managed_sha256}


def _req(ctx: Any, **body: Any) -> dict[str, Any]:
    return {"ctx": ctx, "request_key": f"web.{uuid.uuid4()}", **body}


def _fake(exec_sha: str, data_sha: str | None) -> FakeExec:
    fake = FakeExec()
    info = build_fake_exec(HarnessState()).handlers["runtime_info"]

    def runtime_info(req: Any) -> Any:
        view = info(req)
        assert isinstance(view, RuntimeInfoView)
        return msgspec.structs.replace(view, data=msgspec.structs.replace(view.data, config_sha256=data_sha))

    fake.handlers["runtime_info"] = runtime_info
    fake.handlers["platform_config"] = lambda _req: PlatformConfigView(
        config_sha256=exec_sha,
        accounts=(
            AccountStaticView(
                account_id="a1",
                account_type=AccountType.STOCK,
                entity_id="E1",
                enabled_biz=(OrderBiz.BUY, OrderBiz.SELL),
                capital_cap_e4=5_000_000_000,
            ),
        ),
        enabled_algos=("DirectLimit",),
        max_legs=64,
        max_strategies=16,
    )
    return fake


def test_config_writes_are_501_until_configured_post_only_and_strict_about_bodies(tmp_path: Path) -> None:
    async def body() -> None:
        path, cmd = _home(tmp_path)
        bare = _app(tmp_path, None, None)
        for op in CONFIG_WRITE_BODIES:
            got = await asgi(bare, "POST", f"/api/config/{op}", body=_req(None, expected=_expected(path)))
            assert (got.status, got.json()["code"]) == (501, "E_CONFIG_UNCONFIGURED")
        app = _app(tmp_path, None, cmd)
        assert (await asgi(app, "PUT", "/api/config/stage", body=b"{}")).status == 405
        good = _req(None, expected=_expected(path), changes=[{"key": "data.allowed_lateness_ms", "value": "1"}])
        extra = await asgi(app, "POST", "/api/config/stage", body={**good, "scope": "data"})
        assert (extra.status, extra.json()["code"]) == (400, "E_INVALID_BODY")
        cli_key = await asgi(app, "POST", "/api/config/stage", body={**good, "request_key": f"cli.{uuid.uuid4()}"})
        assert (cli_key.status, cli_key.json()["field"]) == (400, "request_key")
        bare_post = await asgi(app, "POST", "/api/config/stage", body=good, host="evil:1")
        assert bare_post.status in (400, 403, 421)
        assert not (tmp_path / "run" / "config.pending.json").exists()

    run(body())


def test_offline_stage_apply_revert_rollback_need_null_ctx(tmp_path: Path) -> None:
    async def body() -> None:
        path, cmd = _home(tmp_path)
        app = _app(tmp_path, None, cmd)
        rt = app.state.runtime
        async with running(app):
            await until(lambda: rt.link.attempted)
            change = [{"key": "data.symbols", "value": ["000001.SZ", "600519.SH"]}]
            stale = await asgi(
                app, "POST", "/api/config/stage", body=_req(CTX, expected=_expected(path), changes=change)
            )
            assert (stale.status, stale.json()["code"]) == (409, "E_STALE_CTX")
            forbidden = await asgi(
                app,
                "POST",
                "/api/config/stage",
                body=_req(None, expected=_expected(path), changes=[{"key": "web.port", "value": "1"}]),
            )
            assert (forbidden.status, forbidden.json()["code"]) == (400, "E_CONFIG_KEY_FORBIDDEN")
            staged = await asgi(
                app, "POST", "/api/config/stage", body=_req(None, expected=_expected(path), changes=change)
            )
            assert staged.status == 200 and staged.json()["result"]["seq"] == "2"
            again = await asgi(
                app, "POST", "/api/config/stage", body=_req(None, expected=_expected(path), changes=change)
            )
            assert (again.status, again.json()["code"]) == (409, "E_STAGE_PENDING")
            applied = await asgi(
                app, "POST", "/api/config/apply", body=_req(None, expected=_expected(path), scope="data")
            )
            res = applied.json()["result"]
            assert applied.status == 200 and res["restart_hint"] == "data_disabled"
            assert res["data_config_sha256"] == load_config(path).data_config_sha256
            assert load_config(path).data.symbols == ("000001.SZ", "600519.SH")

            state = (await asgi(app, "GET", "/api/config/state")).json()["result"]
            keys = {k["key"]: k for k in state["keys"]}
            sym = keys["data.symbols"]
            assert sym["managed_value"] == ["000001.SZ", "600519.SH"] and sym["base_value"] == ["600519.SH"]
            assert sym["web_writable"] is True and keys["data.qmt.max_symbols_per_call"]["web_writable"] is False
            assert state["rollback"]["action"] == "APPLY" and state["pending"] is None

            reverted = await asgi(
                app, "POST", "/api/config/revert", body=_req(None, expected=_expected(path), key="data.symbols")
            )
            assert reverted.status == 200 and load_config(path).data.symbols == ("600519.SH",)
            rolled = await asgi(
                app, "POST", "/api/config/rollback", body=_req(None, expected=_expected(path), scope="data")
            )
            assert rolled.status == 200 and load_config(path).data.symbols == ("000001.SZ", "600519.SH")

    run(body())


def test_live_apply_never_restarts_qp_data_and_never_flags_an_exec_restart(tmp_path: Path) -> None:
    async def body() -> None:
        path, cmd = _home(tmp_path)
        before = load_config(path)
        assert before.data_config_sha256 is not None
        fake = _fake(before.exec_config_sha256, before.data_config_sha256)
        await fake.start()
        app = _app(tmp_path, fake, cmd)
        rt = app.state.runtime
        async with running(app):
            await until(lambda: rt.exec_link_state() == "live")
            run0 = (await asgi(app, "GET", "/api/config/state")).json()["result"]["running"]
            assert run0["pending_restart"] is False and run0["data_pending_restart"] is False
            await until(lambda: rt.running_data_config_sha256() == before.data_config_sha256)

            change = [{"key": "data.allowed_lateness_ms", "value": "5000"}]
            null_ctx = await asgi(
                app, "POST", "/api/config/stage", body=_req(None, expected=_expected(path), changes=change)
            )
            assert (null_ctx.status, null_ctx.json()["code"]) == (409, "E_STALE_CTX")
            staged = await asgi(
                app, "POST", "/api/config/stage", body=_req(CTX, expected=_expected(path), changes=change)
            )
            assert staged.status == 200
            stage_id = staged.json()["result"]["audit_id"]
            wrong = await asgi(
                app, "POST", "/api/config/discard", body=_req(CTX, expected={"stage_audit_id": "cfg.1.0000abcd"})
            )
            assert (wrong.status, wrong.json()["code"]) == (409, "E_CONFLICT")
            rk = f"web.{uuid.uuid4()}"
            apply_body = {"ctx": CTX, "request_key": rk, "expected": _expected(path), "scope": "data"}
            applied = await asgi(app, "POST", "/api/config/apply", body=apply_body)
            res = applied.json()["result"]
            assert applied.status == 200 and res["restart_hint"] == "data_disabled"
            replay = await asgi(app, "POST", "/api/config/apply", body=apply_body)
            assert replay.status == 200 and replay.json()["result"]["idempotent"] is True
            after = load_config(path)
            assert after.exec_config_sha256 == before.exec_config_sha256
            assert res["data_config_sha256"] == after.data_config_sha256 != before.data_config_sha256
            assert stage_id != res["audit_id"]

            run1 = (await asgi(app, "GET", "/api/config/state")).json()["result"]["running"]
            # 2-D change: qp-data must be restarted (separate step); qp-exec does not need a restart (C1)
            assert run1["pending_restart"] is False and run1["data_pending_restart"] is True
            assert not [r for r in fake.writes() if r.action == "data_restart"]
        await fake.stop()

    run(body())
