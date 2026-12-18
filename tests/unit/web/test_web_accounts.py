"""qp-web account onboarding routes, driving the real `qp account` CLI: 501 when unconfigured, ctx/lifecycle gates,
tool refusals mapped to HTTP, and live/disk config sha comparison."""

from __future__ import annotations

import asyncio
import hashlib
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("starlette")

from tests.unit.web.webkit import DB_ID, PORT, FakeExec, asgi, running, until  # noqa: E402
from tests.web.e2e.fixtures import HarnessState, build_fake_exec  # noqa: E402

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
CTX = {"env": "sim", "execution_group": "g1", "db_id": DB_ID, "boot_seq": "7"}
LIVE_SHA = "a1" * 32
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
"""


def _home(tmp_path: Path) -> tuple[Path, tuple[str, ...]]:
    path = tmp_path / "qp.toml"
    path.write_text(QP_TOML)
    return path, (sys.executable, "-m", "qp_cli", "account", "--config", str(path))


def _app(tmp_path: Path, fake: FakeExec | None, cmd: tuple[str, ...] | None) -> Any:
    expected = Expected(env="sim", execution_group="g1", db_id=DB_ID)
    cfg = WebConfig(
        port=PORT,
        expected=expected,
        qp_home=tmp_path,
        ctl_port=None if fake is None else fake.port,
        timing=FAST,
        account_command=cmd,
    )
    return create_app(port=PORT, expected=expected, config=cfg)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _body(path: Path, ctx: Any, **over: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "account_id": "a2",
        "account_type": "STOCK",
        "entity_id": "E2",
        "capital_cap_e4": "3000000000",
        "enabled_biz": ["BUY", "SELL"],
        "expected_fee_schedule_id": "cn_a",
        "fee_schedule_confirmed": True,
        "gateway_authorized_confirmed": True,
        **over,
    }
    return {"ctx": ctx, "request_key": f"web.{uuid.uuid4()}", "expected_config_sha256": _sha(path), "params": params}


def _fake(scenario: str = "healthy") -> FakeExec:
    fake = FakeExec()
    fake.handlers["runtime_info"] = build_fake_exec(HarnessState(scenario=scenario)).handlers["runtime_info"]
    fake.handlers["platform_config"] = lambda _req: PlatformConfigView(
        config_sha256=LIVE_SHA,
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


def run(coro: Any) -> Any:
    return asyncio.run(asyncio.wait_for(coro, 60))


def test_routes_answer_501_until_the_account_command_is_configured(tmp_path: Path) -> None:
    async def body() -> None:
        path, _ = _home(tmp_path)
        app = _app(tmp_path, None, None)
        assert (await asgi(app, "GET", "/api/meta")).json()["web"]["account_onboarding"] is False
        assert (await asgi(_app(tmp_path, None, ("qp",)), "GET", "/api/meta")).json()["web"][
            "account_onboarding"
        ] is True
        got = await asgi(app, "GET", "/api/accounts/onboard-state")
        assert (got.status, got.json()["code"]) == (501, "E_ACCOUNT_ONBOARD_UNCONFIGURED")
        post = await asgi(app, "POST", "/api/accounts/onboard", body=_body(path, None))
        assert (post.status, post.json()["code"]) == (501, "E_ACCOUNT_ONBOARD_UNCONFIGURED")

    run(body())


def test_offline_onboarding_needs_null_ctx_and_maps_cli_refusals(tmp_path: Path) -> None:
    async def body() -> None:
        path, cmd = _home(tmp_path)
        app = _app(tmp_path, None, cmd)
        rt = app.state.runtime
        async with running(app):
            await until(lambda: rt.link.attempted)
            state = (await asgi(app, "GET", "/api/accounts/onboard-state")).json()["result"]
            assert state["exec_state"] == "not_running" and state["disk_config_sha256"] == _sha(path)
            assert state["live_config_sha256"] is None and state["pending_restart"] is False
            assert state["gateway_discovery"]["state"] == "UNOBSERVED" and state["accept_pending"] is None
            assert state["gateway_identities"] == ["qpx-g1", "qpm-g1", "qpd-g1"]
            assert state["disk_accounts"][0]["capital_cap_e4"] == "5000000000"

            before = _sha(path)
            extra = await asgi(app, "POST", "/api/accounts/onboard", body={**_body(path, None), "scope_key": "GLOBAL"})
            assert (extra.status, extra.json()["code"]) == (400, "E_INVALID_BODY")
            stale = await asgi(app, "POST", "/api/accounts/onboard", body=_body(path, CTX))
            assert (stale.status, stale.json()["code"]) == (409, "E_STALE_CTX")
            inj = await asgi(app, "POST", "/api/accounts/onboard", body=_body(path, None, entity_id="E2\n[web]"))
            assert (inj.status, inj.json()["code"], inj.json()["field"]) == (
                400,
                "E_INVALID_PARAMS",
                "params.entity_id",
            )
            assert inj.json()["origin"] == "tool" and _sha(path) == before

            ok = await asgi(app, "POST", "/api/accounts/onboard", body=_body(path, None))
            res = ok.json()["result"]
            assert ok.status == 200 and res["ok"] is True and res["new_config_sha256"] == _sha(path) != before
            cas = await asgi(
                app, "POST", "/api/accounts/onboard", body={**_body(path, None), "expected_config_sha256": before}
            )
            assert (cas.status, cas.json()["code"]) == (409, "E_CONFLICT")
            state = (await asgi(app, "GET", "/api/accounts/onboard-state")).json()["result"]
            assert state["accept_pending"]["sha256"] == _sha(path)
            assert [r["action"] for r in state["recent_audits"]] == ["REJECT_INJECTION", "ONBOARD_ACCOUNT"]

    run(body())


def test_live_onboarding_checks_ctx_reports_pending_restart_and_locks_while_draining(tmp_path: Path) -> None:
    async def body() -> None:
        path, cmd = _home(tmp_path)
        fake = _fake()
        await fake.start()
        app = _app(tmp_path, fake, cmd)
        rt = app.state.runtime
        async with running(app):
            await until(lambda: rt.exec_link_state() == "live")
            state = (await asgi(app, "GET", "/api/accounts/onboard-state")).json()["result"]
            assert state["live_config_sha256"] == LIVE_SHA and state["pending_restart"] is True
            assert state["live_accounts"][0]["capital_cap_e4"] == "5000000000"
            null_ctx = await asgi(app, "POST", "/api/accounts/onboard", body=_body(path, None))
            assert (null_ctx.status, null_ctx.json()["code"]) == (409, "E_STALE_CTX")
            other = await asgi(app, "POST", "/api/accounts/onboard", body=_body(path, {**CTX, "boot_seq": "6"}))
            assert (other.status, other.json()["code"]) == (409, "E_STALE_CTX")
            ok = await asgi(app, "POST", "/api/accounts/onboard", body=_body(path, CTX))
            assert ok.status == 200 and ok.json()["result"]["account_id"] == "a2"
        await fake.stop()

        draining = _fake("draining")
        await draining.start()
        app = _app(tmp_path, draining, cmd)
        rt = app.state.runtime
        async with running(app):
            await until(lambda: rt.exec_link_state() == "live")
            before = _sha(path)
            locked = await asgi(app, "POST", "/api/accounts/onboard", body=_body(path, CTX, account_id="a3"))
            assert (locked.status, locked.json()["code"]) == (409, "E_LIFECYCLE_LOCKED") and _sha(path) == before
        await draining.stop()

    run(body())
