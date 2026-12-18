"""qp-web backend against a real qp-ctl/1 loopback server: capabilities, views/ETag/304, SSE, writes, preview, receipts,
offline semantics, platform start and deploy jobs."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import msgspec
import pytest

pytest.importorskip("starlette")

from tests.unit.web.webkit import (  # noqa: E402
    DB_ID,
    PORT,
    FakeExec,
    SseReader,
    asgi,
    gate_result,
    preview,
    running,
    until,
)

from qp_contracts.ctl.actions import (  # noqa: E402
    AuditReceiptView,
    OkResult,
    PauseParams,  # noqa: E402
    PauseResult,
)
from qp_contracts.ctl.canonical import ctl_params_digest  # noqa: E402
from qp_contracts.ctl.errors import CtlCode  # noqa: E402
from qp_contracts.ctl.messages import CtlErrDetail  # noqa: E402
from qp_contracts.model.ctl_views import AuditEntryView  # noqa: E402
from qp_web.meta import Expected  # noqa: E402
from qp_web.runtime import Timing, WebConfig  # noqa: E402
from qp_web.server import create_app  # noqa: E402

FAST = Timing(
    ping_interval_s=0.1,
    unresponsive_after_s=0.5,
    read_timeout_s=0.5,
    write_timeout_s=0.5,
    read_through_wait_s=0.5,
    lag_stale_s=0.5,
    reconnect_backoff_s=(0.05, 0.1),
    retry_backoff_s=(0.05, 0.1),
    sse_ping_s=0.3,
    tick_s=0.01,
    per_key_min_interval_s=0.01,
    fresh_push_min_interval_s=0.05,
    state_poll_s=0.05,
)
CTX = {"env": "sim", "execution_group": "g1", "db_id": DB_ID, "boot_seq": "7"}


def make_app(fake: FakeExec | None, **over: Any) -> Any:
    expected = Expected(env="sim", execution_group="g1", db_id=DB_ID)
    cfg = WebConfig(port=PORT, expected=expected, ctl_port=None if fake is None else fake.port, timing=FAST, **over)
    return create_app(port=PORT, expected=expected, config=cfg)


def run(coro: Any) -> Any:
    return asyncio.run(asyncio.wait_for(coro, 20))


async def live(app: Any) -> None:
    rt = app.state.runtime
    await until(lambda: rt.exec_link_state() == "live")


def write_body(params: dict[str, Any], scope: str = "GLOBAL", key: str = "web.k1") -> dict[str, Any]:
    return {"ctx": CTX, "request_key": key, "scope_key": scope, "params": params}


# ---------------------------------------------------------------- link, meta, capabilities


def test_meta_reports_live_identity_and_negotiated_capabilities() -> None:
    async def body() -> None:
        fake = FakeExec(capabilities=("scoped_writes", "err_detail"))
        await fake.start()
        app = make_app(fake)
        async with running(app):
            await live(app)
            meta = (await asgi(app, "GET", "/api/meta")).json()
            meta_exec = meta["exec"]
            assert meta_exec["state"] == "live" and meta_exec["observed_boot_seq"] == "7"
            assert meta_exec["connected"]["capabilities"] == ["err_detail", "scoped_writes"]
            assert meta_exec["connected"]["db_id"] == DB_ID
            assert meta_exec["start"] == {"allowed": False, "reason": "EXEC_LIVE"}
            assert isinstance(meta_exec["exec_fresh_us"], str)
            clients = {r.ctx for r in fake.requests if r.action == "watch"}
            assert clients == {None}
        await fake.stop()

    run(body())


def test_link_is_not_live_until_the_watch_is_answered() -> None:
    async def body() -> None:
        fake = FakeExec(watch_gate=asyncio.Event())
        await fake.start()
        app = make_app(fake)
        rt = app.state.runtime
        async with running(app):
            await until(lambda: any(r.action == "watch" for r in fake.requests))
            await asyncio.sleep(0.2)
            assert not rt.link.connected and rt.exec_link_state() != "live"
            assert fake.watch_gate is not None
            fake.watch_gate.set()
            await live(app)
            assert rt.link.connected
        await fake.stop()

    run(body())


def test_unresponsive_then_stale_when_pings_stop() -> None:
    async def body() -> None:
        fake = FakeExec()
        await fake.start()
        app = make_app(fake)
        rt = app.state.runtime
        async with running(app), SseReader(app) as sse:
            await live(app)
            await sse.wait_for(lambda e, d: e == "fresh")
            fake.answer_pings = False
            await until(lambda: rt.exec_link_state() == "unresponsive", timeout=3)
            await sse.wait_for(lambda e, d: e == "link" and d["state"] == "unresponsive")
            await sse.wait_for(lambda e, d: e == "stale" and d.get("all") is True)
            r = await asgi(app, "GET", "/api/views/account_gates")
            assert r.status in (200, 503)
            if r.status == 200:
                assert r.json()["meta"]["stale"] is True
        await fake.stop()

    run(body())


def test_identity_disagreement_between_connections_is_rejected() -> None:
    async def body() -> None:
        fake = FakeExec()
        await fake.start()
        app = make_app(fake)
        rt = app.state.runtime
        counter = {"n": 0}
        orig = fake.identity

        def flipping() -> Any:
            counter["n"] += 1
            ident = orig()
            if counter["n"] % 2 == 0:
                from dataclasses import replace

                return replace(ident, boot_seq=ident.boot_seq + 1)
            return ident

        fake.identity = flipping  # type: ignore[method-assign]
        async with running(app):
            await asyncio.sleep(0.4)
            assert rt.exec_link_state() != "live" and not rt.link.connected
        await fake.stop()

    run(body())


# ---------------------------------------------------------------- views, ETag, 304


def test_view_read_through_etag_and_304() -> None:
    async def body() -> None:
        fake = FakeExec()
        await fake.start()
        app = make_app(fake)
        async with running(app):
            await live(app)
            r1 = await asgi(app, "GET", "/api/views/account_gates")
            assert r1.status == 200
            doc = r1.json()
            assert doc["meta"]["stale"] is False and doc["meta"]["ver"] == "1"
            assert doc["data"]["items"][0]["unknown_cnt"] == "0" and doc["data"]["items"][0]["gate_open"] is True
            etag = r1.header("etag")
            assert r1.header("qp-stale") == "false" and r1.header("qp-cache-epoch") == doc["meta"]["cache_epoch"]
            r2 = await asgi(app, "GET", "/api/views/account_gates", headers=[("if-none-match", etag or "")])
            assert r2.status == 304 and r2.body == b"" and r2.header("qp-view-ver") == "1"
            await fake.stop()
            await until(lambda: app.state.runtime.exec_link_state() != "live")
            r3 = await asgi(app, "GET", "/api/views/account_gates", headers=[("if-none-match", etag or "")])
            assert r3.status == 200 and r3.header("etag") != etag
            assert r3.json()["meta"]["stale"] is True and r3.json()["meta"]["stale_reason"] == "EXEC_LINK"

    run(body())


@pytest.mark.parametrize(
    ("path", "status", "code"),
    [
        ("/api/views/nope", 404, "E_NOT_FOUND"),
        ("/api/views/book_ledger?account_id=acc_a&account_id=acc_b", 400, "E_BAD_KEY"),
        ("/api/views/audit_tail?limit=50", 400, "E_BAD_KEY"),
        ("/api/views/audit_tail?scope=BOOK:a:b", 400, "E_BAD_KEY"),
        ("/api/views/book_ledger?account_id=acc%5fa", 400, "E_BAD_KEY"),
    ],
)
def test_non_canonical_view_keys_rejected(path: str, status: int, code: str) -> None:
    async def body() -> None:
        app = make_app(None)
        r = await asgi(app, "GET", path)
        assert (r.status, r.json()["code"]) == (status, code)

    run(body())


def test_view_without_exec_is_unavailable_and_fresh_header_is_restricted() -> None:
    async def body() -> None:
        app = make_app(None)
        r = await asgi(app, "GET", "/api/views/account_gates")
        assert (r.status, r.json()["code"]) == (503, "E_EXEC_UNAVAILABLE")
        bad = await asgi(app, "GET", "/api/views/account_gates", headers=[("qp-read", "fresh")])
        assert (bad.status, bad.json()["code"]) == (400, "E_BAD_REQUEST")

    run(body())


# ---------------------------------------------------------------- SSE, subscriptions, invalidation


def test_sse_hello_subscription_and_upd_after_invalidation() -> None:
    async def body() -> None:
        fake = FakeExec()
        await fake.start()
        app = make_app(fake)
        async with running(app), SseReader(app) as sse:
            await live(app)
            _, hello = await sse.wait_for(lambda e, d: e == "hello" and d["boot_seq"] == "7")
            cid = hello["client_id"]
            for k in ("web_instance", "build_id", "cache_epoch"):
                assert isinstance(hello[k], str)
            bad = await asgi(app, "POST", "/api/subscriptions", body={"client_id": cid, "rev": "1", "keys": ["x"]})
            assert bad.json()["code"] == "E_BAD_KEY"
            ok = await asgi(
                app, "POST", "/api/subscriptions", body={"client_id": cid, "rev": "2", "keys": ["account_gates"]}
            )
            assert ok.json() == {"rev": "2", "keys_accepted": "1"}
            old = await asgi(app, "POST", "/api/subscriptions", body={"client_id": cid, "rev": "2", "keys": []})
            assert (old.status, old.json()["code"]) == (409, "E_SUB_REV")
            nobody = await asgi(app, "POST", "/api/subscriptions", body={"client_id": "x", "rev": "9", "keys": []})
            assert (nobody.status, nobody.json()["code"]) == (409, "E_NO_CLIENT")
            cursor = await asgi(
                app,
                "POST",
                "/api/subscriptions",
                body={"client_id": cid, "rev": "3", "keys": ["activity?before=5&kind=orders"]},
            )
            assert cursor.json()["code"] == "E_NOT_SUBSCRIBABLE"
            await sse.wait_for(lambda e, d: e == "upd" and d["key"] == "account_gates")
            fake.handlers["account_gates"] = lambda req: gate_result(n_unknown=2)
            await fake.emit("unknown_detected", ("acc_a",))
            _, upd = await sse.wait_for(lambda e, d: e == "upd" and d["key"] == "account_gates" and d["ver"] != "1")
            r = await asgi(app, "GET", "/api/views/account_gates")
            assert r.json()["data"]["items"][0]["unknown_cnt"] == "2" and r.json()["meta"]["ver"] == upd["ver"]
            too_many = [f"book_ledger?account_id=a{i}" for i in range(65)]
            lim = await asgi(app, "POST", "/api/subscriptions", body={"client_id": cid, "rev": "4", "keys": too_many})
            assert lim.json()["code"] == "E_SUB_LIMIT"
        await fake.stop()

    run(body())


def test_sse_capacity_and_named_ping() -> None:
    async def body() -> None:
        app = make_app(None)
        readers = [SseReader(app) for _ in range(4)]
        for r in readers:
            await r.__aenter__()
        await readers[0].wait_for(lambda e, d: e == "hello")
        await readers[3].wait_for(lambda e, d: e == "hello")
        async with SseReader(app) as fifth:
            await fifth.wait_for(lambda e, d: e == "capacity")
            assert fifth.status == 200 and fifth.first("capacity")["max_clients"] == "4"
            await asyncio.wait_for(fifth.task, 2)  # type: ignore[arg-type]
        _, ping = await readers[0].wait_for(lambda e, d: e == "ping", timeout=2)
        assert isinstance(ping["web_now_us"], str) and ping["exec_fresh_us"] is None
        for r in readers:
            await r.__aexit__()
        async with SseReader(app) as again:
            await again.wait_for(lambda e, d: e == "hello")

    run(body())


# ---------------------------------------------------------------- writes and capability gating


ROUTES = [
    "pause",
    "freeze",
    "withdraw",
    "shutdown",
    "shutdown-abort",
    "data-restart",
    "data-maint",
    "resume-manual",
    "strat-deploy",
    "strat-switch",
    "strat-start",
    "strat-stop",
    "strat-restart",
]


@pytest.mark.parametrize("route", ROUTES)
def test_every_write_route_needs_scoped_writes_and_never_forwards_without_it(route: str) -> None:
    async def body() -> None:
        fake = FakeExec(capabilities=("err_detail",))
        await fake.start()
        app = make_app(fake)
        async with running(app):
            await live(app)
            sample = SAMPLES[route]
            r = await asgi(app, "POST", f"/api/actions/{route}", body=write_body(sample[1], sample[0]))
            assert r.status == 503, r.json()
            assert r.json() == {
                "origin": "web",
                "forwarded": False,
                "code": "E_CAPABILITY",
                "capability": "scoped_writes",
                "advice": "CLI",
            }
            assert fake.writes() == []
        await fake.stop()

    run(body())


SAMPLES: dict[str, tuple[str, dict[str, Any]]] = {
    "pause": ("GLOBAL", {"reason": "manual"}),
    "freeze": ("ACCOUNT:acc_a", {"account_id": "acc_a", "reason": "OPERATOR"}),
    "withdraw": (
        "BOOK:alpha_1:main",
        {"strategy_id": "alpha_1", "book": "main", "generation": "2", "target_id": "9", "reason": "w"},
    ),
    "shutdown": ("GLOBAL", {"reason": "eod"}),
    "shutdown-abort": ("GLOBAL", {"shutdown_attempt": "1", "reason": "abort"}),
    "data-restart": ("GLOBAL", {"run_id": "7:2", "reason": "restart"}),
    "data-maint": (
        "GLOBAL",
        {
            "run_id": "7:2", "feed_instance": "inst-1", "op": "VERIFY", "source_id": "vendor_a", "symbol": "600000.SH",
            "period": "1d", "adjust_mode": "NONE", "start_day": "20261201", "end_day": "20261215", "reason": "check",
        },
    ),  # fmt: skip
    "resume-manual": ("GLOBAL", {"pause_id": "p-1", "pause_ver": "2", "reason": "resume"}),
    "strat-deploy": (
        "STRATEGY:alpha_1",
        {
            "strategy_id": "alpha_1",
            "spec": {
                "wheel_sha256": "a" * 64,
                "entry_point": "alpha",
                "env_id": "e" * 64,
                "params_hash": "a" * 64,
                "book_cfg_hash": "a" * 64,
            },
            "params_canonical": "{}",
            "book_config": {
                "book": "main",
                "capital_e4": "10000",
                "routes": [{"account_id": "acc_a", "share_e8": "100000000", "allocation_e4": "10000"}],
                "universe": {},
                "enabled_biz": ["BUY"],
                "exec_default": {"name": "default", "params": {"algo": "DirectLimit"}},
                "exec_allowed": {"default": {"algo": "DirectLimit"}},
                "max_gross_e4": "1",
                "max_name_e4": "1",
                "max_daily_buy_e4": "1",
                "max_orders_per_min": "1",
                "max_open_orders": "1",
                "max_cancels_per_min": "1",
                "max_signal_age_ms": "1",
                "max_ttl_ms": "1",
            },
        },
    ),
    "strat-switch": ("STRATEGY:alpha_1", {"strategy_id": "alpha_1", "target_generation": "2"}),
    "strat-start": ("STRATEGY:alpha_1", {"strategy_id": "alpha_1", "generation": "2", "expected_desired_ver": "4"}),
    "strat-stop": (
        "STRATEGY:alpha_1",
        {"strategy_id": "alpha_1", "generation": "2", "expected_desired_ver": "4", "run_id": "7:1"},
    ),
    "strat-restart": (
        "STRATEGY:alpha_1",
        {"strategy_id": "alpha_1", "generation": "2", "expected_desired_ver": "4", "run_id": "7:1"},
    ),
}


def test_pause_cancel_open_needs_its_own_capability() -> None:
    async def body() -> None:
        fake = FakeExec(capabilities=("scoped_writes",))
        await fake.start()
        app = make_app(fake)
        async with running(app):
            await live(app)
            r = await asgi(app, "POST", "/api/actions/pause", body=write_body({"reason": "r", "cancel_open": True}))
            assert (r.status, r.json()["capability"]) == (503, "pause_cancel_open")
            assert fake.writes() == []
            ok = await asgi(app, "POST", "/api/actions/pause", body=write_body({"reason": "r", "cancel_open": False}))
            assert ok.status == 200 and ok.json()["result"]["pause_ver"] == "1"
            fwd = fake.writes()
            assert len(fwd) == 1 and fwd[0].request_key == "web.k1" and fwd[0].ctx is not None
            assert fwd[0].ctx.boot_seq == 7 and fwd[0].scope_key == "GLOBAL"
        await fake.stop()

    run(body())


def test_resume_manual_injects_require_kind_and_rejects_browser_kind() -> None:
    async def body() -> None:
        fake = FakeExec()
        fake.handlers["resume"] = lambda req: PauseResult(pause_id="p-1", pause_ver=3, audit_id=5)
        await fake.start()
        app = make_app(fake)
        async with running(app):
            await live(app)
            lying = {"pause_id": "p-1", "pause_ver": "2", "reason": "r", "require_kind": "SHUTDOWN"}
            r = await asgi(app, "POST", "/api/actions/resume-manual", body=write_body(lying))
            assert (r.status, r.json()["code"]) == (400, "E_INVALID_PARAMS")
            ok = await asgi(app, "POST", "/api/actions/resume-manual", body=write_body(SAMPLES["resume-manual"][1]))
            assert ok.status == 200
            sent = fake.writes()[-1]
            assert sent.action == "resume" and sent.params.require_kind == "MANUAL"  # type: ignore[attr-defined]
        await fake.stop()

    run(body())


@pytest.mark.parametrize(
    ("route", "body_over", "code", "field"),
    [
        ("pause", {"scope_key": "SYMBOL:acc_a:600519.SH"}, "E_SCOPE", "scope_key"),
        ("strat-start", {"scope_key": "STRATEGY:beta_1"}, "E_SCOPE", "scope_key"),
        ("pause", {"request_key": "sys:7:x"}, "E_INVALID_PARAMS", "request_key"),
        ("pause", {"params": {"reason": "r", "extra": "1"}}, "E_INVALID_PARAMS", "params"),
        ("strat-start", {"params": {"strategy_id": "alpha_1", "generation": 2, "expected_desired_ver": "4"}},
         "E_INVALID_PARAMS", "$.generation"),
        ("freeze", {"scope_key": "ACCOUNT:acc_a", "params": {"account_id": "acc_a", "reason": "WATCHDOG"}},
         "E_INVALID_PARAMS", "params.reason"),
    ],
)  # fmt: skip
def test_write_validation_is_local_and_never_forwarded(
    route: str, body_over: dict[str, Any], code: str, field: str
) -> None:
    async def body() -> None:
        fake = FakeExec()
        await fake.start()
        app = make_app(fake)
        async with running(app):
            await live(app)
            sample = SAMPLES[route]
            b = {**write_body(sample[1], sample[0]), **body_over}
            r = await asgi(app, "POST", f"/api/actions/{route}", body=b)
            assert r.status == 400 and r.json()["code"] == code and r.json()["field"] == field
            missing = {k: v for k, v in write_body(sample[1], sample[0]).items() if k != "scope_key"}
            r2 = await asgi(app, "POST", f"/api/actions/{route}", body=missing)
            assert r2.json()["code"] == "E_INVALID_BODY"
            assert fake.writes() == []
        await fake.stop()

    run(body())


def test_exec_error_detail_and_delivery_unknown() -> None:
    async def body() -> None:
        fake = FakeExec()
        fake.handlers["strat_start"] = lambda req: (CtlCode.E_BUSY, CtlErrDetail(operation_id="op-7"))
        await fake.start()
        app = make_app(fake)
        async with running(app):
            await live(app)
            r = await asgi(app, "POST", "/api/actions/strat-start", body=write_body(*reversed(SAMPLES["strat-start"])))
            assert r.status == 409
            assert r.json() == {
                "origin": "exec",
                "status": "ERR",
                "code": "E_BUSY",
                "field": None,
                "detail": {"reason": None, "operation_id": "op-7"},
            }
            fake.drop_on_write = True
            r2 = await asgi(app, "POST", "/api/actions/pause", body=write_body({"reason": "r"}, key="web.k2"))
            assert r2.status == 502 and r2.json() == {"origin": "web", "forwarded": True, "code": "E_DELIVERY_UNKNOWN"}
        await fake.stop()

    run(body())


def test_cli_only_actions_have_no_route() -> None:
    async def body() -> None:
        app = make_app(None)
        for path in ("barrier-close", "unfreeze", "shutdown-verify", "resume", "barrier_close"):
            r = await asgi(app, "POST", f"/api/actions/{path}", body=write_body({}))
            assert r.status == 404, path

    run(body())


def test_write_routes_cover_exactly_the_web_allowed_writes() -> None:
    from qp_contracts.ctl.actions import ACTIONS
    from qp_web.api import WRITE_ROUTES
    from qp_web.views import VIEWS

    web_writes = {n for n, s in ACTIONS.items() if s.kind == "write" and s.web_allowed}
    assert len(WRITE_ROUTES) == 13
    assert {r.action for r in WRITE_ROUTES} == web_writes
    assert all(ACTIONS[v].kind == "read" for v in VIEWS)


# ---------------------------------------------------------------- resume preview & receipts


def test_resume_preview_fresh_read_bypasses_cache_and_checks_digest() -> None:
    async def body() -> None:
        fake = FakeExec()
        await fake.start()
        app = make_app(fake)
        async with running(app):
            await live(app)
            key = "/api/views/resume_preview?pause_id=p-1&pause_ver=2"
            first = (await asgi(app, "GET", key)).json()
            digest = first["data"]["evidence_digest"]
            fake.handlers["resume_preview"] = lambda req: preview(held="000001.SZ")
            cached = (await asgi(app, "GET", key)).json()
            assert cached["data"]["evidence_digest"] == digest
            n_before = sum(1 for r in fake.requests if r.action == "resume_preview")
            fresh = await asgi(app, "GET", key, headers=[("qp-read", "fresh")])
            assert fresh.status == 200 and fresh.json()["data"]["evidence_digest"] != digest
            assert sum(1 for r in fake.requests if r.action == "resume_preview") == n_before + 1
            chk = await asgi(
                app,
                "POST",
                "/api/actions/resume-preview",
                body={"pause_id": "p-1", "pause_ver": "2", "expect_digest": digest},
            )
            doc = chk.json()
            assert doc["digest_ok"] is True and doc["match"] is False
            same = await asgi(
                app,
                "POST",
                "/api/actions/resume-preview",
                body={"pause_id": "p-1", "pause_ver": "2", "expect_digest": doc["view"]["evidence_digest"]},
            )
            assert same.json()["match"] is True
        await fake.stop()

    run(body())


def test_resume_preview_and_receipt_capability_gates() -> None:
    async def body() -> None:
        fake = FakeExec(capabilities=("scoped_writes",))
        await fake.start()
        app = make_app(fake)
        async with running(app):
            await live(app)
            r = await asgi(app, "POST", "/api/actions/resume-preview", body={"pause_id": "p-1", "pause_ver": "2"})
            assert (r.status, r.json()["capability"]) == (503, "resume_preview")
            rm = await asgi(app, "POST", "/api/actions/resume-manual", body=write_body(SAMPLES["resume-manual"][1]))
            assert (rm.status, rm.json()["capability"]) == (503, "resume_preview")
            rc = await asgi(app, "GET", "/api/receipts/web.k1")
            assert (rc.status, rc.json()["code"], rc.json()["capability"]) == (501, "E_CAPABILITY", "audit_receipt")
            assert fake.writes() == []
        await fake.stop()

    run(body())


def _committed(key: str, digest: str, same_boot: bool = True) -> AuditReceiptView:
    entry = AuditEntryView(
        audit_id=5,
        request_key=key,
        action="pause",
        scope_key="GLOBAL",
        os_user="u",
        peer_pid=1,
        result_code="OK",
        ts_us=1,
    )
    return AuditReceiptView(
        request_key=key,
        state="COMMITTED",
        boot_seq=7,
        as_of_us=1,
        same_boot=same_boot,
        entry=entry,
        digest=digest,
        pause=PauseResult(pause_id="p-9", pause_ver=1, audit_id=5),
    )


@pytest.mark.parametrize("variant", ["COMMITTED", "KEY_REUSED", "PRIOR_BOOT", "NOT_FOUND"])
def test_audit_receipt_recovery_outcomes(variant: str) -> None:
    async def body() -> None:
        fake = FakeExec()
        _, d = ctl_params_digest("pause", "GLOBAL", PauseParams(reason="manual"))
        if variant == "COMMITTED":
            fake.handlers["audit_receipt"] = lambda req: _committed("web.k1", d)
        elif variant == "KEY_REUSED":
            fake.handlers["audit_receipt"] = lambda req: _committed("web.k1", "f" * 64)
        elif variant == "PRIOR_BOOT":
            fake.handlers["audit_receipt"] = lambda req: _committed("web.k1", d, same_boot=False)
        await fake.start()
        app = make_app(fake)
        async with running(app):
            await live(app)
            r = await asgi(
                app, "POST", "/api/actions/audit-receipt", body={"route": "pause", **write_body({"reason": "manual"})}
            )
            doc = r.json()
            assert doc["outcome"] == variant and doc["expected_digest"] == d
            assert fake.writes() == []
            plain = await asgi(app, "GET", "/api/receipts/web.k1")
            assert plain.json()["receipt"]["state"] in ("COMMITTED", "NOT_FOUND")
            sysk = await asgi(app, "GET", "/api/receipts/sys:7:x")
            assert sysk.status == 400
        await fake.stop()

    run(body())


# ---------------------------------------------------------------- offline semantics & platform start


def _status(tmp: Path, **over: Any) -> None:
    payload = {
        "env": "sim",
        "execution_group": "g1",
        "db_id": DB_ID,
        "boot_seq": 8,
        "pid": 999_999,
        "proc_create_us": 1,
        "lifecycle_state": "STOPPED_CLEAN",
        "status_ver": 3,
        "sampled_us": 1_000,
        **over,
    }
    (tmp / "run").mkdir(parents=True, exist_ok=True)
    (tmp / "run" / "exec.status.json").write_text(json.dumps(payload))


def test_offline_stopped_clean_and_platform_start(tmp_path: Path) -> None:
    async def body() -> None:
        _status(tmp_path)
        script = "import os, time; print(os.environ['QP_LAUNCH_KEY'], flush=True); time.sleep(3)"
        cmd = (sys.executable, "-c", script)
        app = make_app(None, qp_home=tmp_path, launch_command=cmd)
        rt = app.state.runtime
        async with running(app):
            await until(lambda: rt.link.attempted)
            meta = (await asgi(app, "GET", "/api/meta")).json()["exec"]
            assert meta["state"] == "stopped_clean" and meta["observed_boot_seq"] == "8"
            assert meta["start"] == {"allowed": True, "reason": None}
            assert meta["last_known"]["process_alive"] is False and meta["last_known"]["boot_seq"] == "8"
            stale = await asgi(
                app, "POST", "/api/platform/start", body={"launch_key": "web.l1", "observed_boot_seq": "7"}
            )
            assert (stale.status, stale.json()["code"]) == (409, "E_STALE_BOOT")
            ok = await asgi(app, "POST", "/api/platform/start", body={"launch_key": "web.l2", "observed_boot_seq": "8"})
            assert ok.status == 202
            # run/launch.json belongs to `qp up` ({"attempts": [...]}); qp-web never writes it. The launch key reaches
            # the launched command as QP_LAUNCH_KEY and its output lands in logs/qp-web-launch.log.
            assert not (tmp_path / "run" / "launch.json").exists()
            assert rt.launcher.spawned["launch_key"] == "web.l2" and isinstance(rt.launcher.spawned["pid"], int)
            log = tmp_path / "logs" / "qp-web-launch.log"
            await until(lambda: log.exists() and "web.l2" in log.read_text())
            again = await asgi(
                app, "POST", "/api/platform/start", body={"launch_key": "web.l3", "observed_boot_seq": "8"}
            )
            assert (again.status, again.json()["reason"]) == (409, "LAUNCH_IN_FLIGHT")
            launch = (await asgi(app, "GET", "/api/meta")).json()["launch"]
            assert launch["in_flight"] is True and launch["launch_key_tail"] == "web.l2"[-6:]
            assert launch["newer_than_status"] is True
            rt.launcher.proc.kill()
            rt.launcher.proc.wait()
            done = (await asgi(app, "GET", "/api/meta")).json()["launch"]
            assert done["in_flight"] is False and done["exit_code_known"] is True and done["exit_code"] is not None

    run(body())


@pytest.mark.parametrize(
    ("status_over", "state", "reason"),
    [
        ({"lifecycle_state": "RUNNING"}, "not_running", None),
        ({"env": "prod"}, "not_running", "IDENTITY_UNCERTAIN"),
        ({"db_id": "ef" * 16}, "not_running", "IDENTITY_UNCERTAIN"),
    ],
)
def test_offline_resolution_variants(
    tmp_path: Path, status_over: dict[str, Any], state: str, reason: str | None
) -> None:
    async def body() -> None:
        _status(tmp_path, **status_over)
        app = make_app(None, qp_home=tmp_path)
        rt = app.state.runtime
        async with running(app):
            await until(lambda: rt.link.attempted)
            meta = (await asgi(app, "GET", "/api/meta")).json()["exec"]
            assert (meta["state"], meta["start"]["reason"]) == (state, reason)
            if reason == "IDENTITY_UNCERTAIN":
                assert meta["observed_boot_seq"] is None and meta["start"]["allowed"] is False

    run(body())


def test_lost_when_status_process_is_alive(tmp_path: Path) -> None:
    import os

    from qp_web.offline import _linux_create_us

    if not Path("/proc/self").exists():
        pytest.skip("needs /proc")
    me = os.getpid()
    _status(tmp_path, pid=me, proc_create_us=_linux_create_us(me), lifecycle_state="RUNNING")

    async def body() -> None:
        app = make_app(None, qp_home=tmp_path)
        rt = app.state.runtime
        async with running(app):
            await until(lambda: rt.link.attempted)
            meta = (await asgi(app, "GET", "/api/meta")).json()["exec"]
            assert meta["state"] == "lost" and meta["start"] == {"allowed": False, "reason": "EXEC_LOST"}

    run(body())


def test_observed_boot_seq_takes_latest_matching_db() -> None:
    from qp_web.offline import Observed, StatusFile, resolve_exec

    obs = Observed(True, True, True, None, None, 7, DB_ID, False)
    st = StatusFile("sim", "g1", DB_ID, 8, None, None, None, "RUNNING", 1, 1)
    assert resolve_exec(obs, "sim", "g1", None, st)[1] == 8
    other = StatusFile("sim", "g1", "ef" * 16, 9, None, None, None, "RUNNING", 1, 1)
    assert resolve_exec(obs, "sim", "g1", None, other)[1] == 7


# ---------------------------------------------------------------- deploy jobs (persisted on disk)


# Stand-in for `qp deploy`: parses argv with the *real* qp_cli parser (a wrong flag exits 2) and mimics each
# subcommand's documented output: one JSON line on stdout; build-env owns <home>/jobs/<id>/ and refuses an existing one.
# job-status / cancel run the real `run_deploy` handler (they only need cfg.home). Every call is logged to calls.jsonl.
FAKE_DEPLOY = r"""
import json, os, sys, types
from pathlib import Path
from qp_cli.main import build_parser
a = build_parser().parse_args(sys.argv[1:])
assert a.cmd == "deploy", a
home = a.config.parent
with open(home / "calls.jsonl", "a") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\n")
if a.deploy_cmd in ("job-status", "cancel"):
    from qp_cli.commands.deploy import run_deploy
    sys.exit(run_deploy(types.SimpleNamespace(home=home), a))
if a.deploy_cmd == "list":
    print(json.dumps([{"wheel": "alpha-1.0-py3-none-any.whl", "sha256": "ab" * 32, "usable": True}]))
elif a.deploy_cmd == "gc":
    print(json.dumps({"refs_known": False, "envs": [{"env_id": "e1", "bytes": 12, "refs": [], "state": "SEALED"}]}))
elif a.deploy_cmd == "check-params":
    raw = a.params_file.read_bytes()
    if b"bad" in raw:
        print(json.dumps({"ok": False, "errors": ["params: bad"], "warnings": []}))
        sys.exit(5)
    print(json.dumps({"ok": True, "errors": [], "warnings": [], "params_hash": "c" * 64, "echo": raw.decode()}))
elif a.deploy_cmd == "build-env":
    if a.wheel == "missing.whl":
        sys.stderr.write("wheel missing.whl not found in wheelhouse\n")
        sys.exit(1)
    d = home / "jobs" / a.job_id
    d.mkdir(parents=True, exist_ok=False)
    st = {"job_id": a.job_id, "kind": "build-env", "state": "SUCCEEDED", "pid": os.getpid(), "started_us": 5}
    (d / "state.json").write_text(json.dumps(st))
    print(json.dumps({"env_id": "e1", "job_id": a.job_id, "path": str(d), "reused": False}))
else:
    sys.exit(2)
"""


def _fake_deploy(home: Path) -> tuple[str, ...]:
    return (sys.executable, "-c", FAKE_DEPLOY, "deploy", "--config", str(home / "qp.toml"))


def _tool_calls(home: Path, sub: str) -> list[list[str]]:
    lines = (home / "calls.jsonl").read_text().splitlines()
    return [c for c in map(json.loads, lines) if sub in c]


def _wait_detached() -> None:
    from qp_web.runtime import _DETACHED

    for proc in list(_DETACHED.values()):
        proc.wait(10)


def test_every_deploy_argv_parses_with_the_real_qp_cli() -> None:
    from qp_cli.main import build_parser
    from qp_web.runtime import DEPLOY_TOOLS, build_env_argv, job_argv, tool_argv

    pf = Path("/srv/qp/run/web/check-params-1.json")
    built: dict[str, tuple[list[str], str, dict[str, Any]]] = {
        "catalog": (tool_argv("catalog"), "list", {}),
        "envs": (tool_argv("envs"), "gc", {"list": True}),
        "check-params": (
            tool_argv("check-params", env_id="e" * 64, entry_point="alpha", params_file=pf),
            "check-params",
            {"env_id": "e" * 64, "entry_point": "alpha", "params_file": pf},
        ),
        "build-env": (
            build_env_argv({"wheel": "alpha-1.0+l1-py3-none-any.whl"}, "1700-ab12"),
            "build-env",
            {"wheel": "alpha-1.0+l1-py3-none-any.whl", "job_id": "1700-ab12", "mode": None, "host_wheel": []},
        ),
        "build-env-offline": (
            build_env_argv({"wheel": "a.whl", "mode": "offline"}, "1700-ab12"),
            "build-env",
            {"mode": "offline"},
        ),
        "job-status": (job_argv("job-status", "1700-ab12"), "job-status", {"job_id": "1700-ab12"}),
        "cancel": (job_argv("cancel", "1700-ab12"), "cancel", {"job_id": "1700-ab12"}),
    }
    assert set(DEPLOY_TOOLS) <= set(built)
    parser = build_parser()
    for argv, handler, fields in built.values():
        for prefix in ([], ["--config", "/srv/qp/qp.toml"]):
            ns = parser.parse_args(["deploy", *prefix, *argv])
            assert (ns.cmd, ns.deploy_cmd) == ("deploy", handler), argv
            assert {k: getattr(ns, k) for k in fields} == fields, argv
    with pytest.raises(KeyError):
        tool_argv("describe")
    for bad in ({"wheel": "../x.whl"}, {"wheel": "-x.whl"}, {"wheel": "x.tar.gz"}, {"wheel": "x.whl", "mode": "y"}):
        with pytest.raises(ValueError):
            build_env_argv(bad, "1700-ab12")
    with pytest.raises(ValueError):
        tool_argv("check-params", env_id="--help", entry_point="alpha", params_file=pf)
    for bad_id in ("-x", "_x", "a/b", ""):
        with pytest.raises(ValueError):
            job_argv("cancel", bad_id)
    with pytest.raises(KeyError):
        job_argv("gc", "1700-ab12")


def test_deploy_jobs_follow_the_tool_owned_job_dir(tmp_path: Path) -> None:
    async def body() -> None:
        app = make_app(None, qp_home=tmp_path, deploy_command=_fake_deploy(tmp_path))
        r = await asgi(app, "POST", "/api/deploy/jobs", body={"kind": "build-env", "request": {"wheel": "x.whl"}})
        assert r.status == 202 and r.json()["job"]["state"] == "PENDING", r.json()
        job_id = r.json()["job"]["job_id"]
        _wait_detached()
        got = (await asgi(app, "GET", f"/api/deploy/jobs/{job_id}")).json()["job"]
        assert got["state"] == "SUCCEEDED" and isinstance(got["created_us"], str)
        state_file = tmp_path / "jobs" / job_id / "state.json"
        st = json.loads(state_file.read_text())
        st.update({"state": "RUNNING", "pid": 999_999, "proc_create_us": 1})
        state_file.write_text(json.dumps(st))
        got = (await asgi(app, "GET", f"/api/deploy/jobs/{job_id}")).json()["job"]
        assert got["state"] == "ABANDONED" and got["pid"] == "999999"
        assert got["cancel_requested"] is False and got["created_us"]
        assert _tool_calls(tmp_path, "job-status")[-1][-3:] == ["job-status", "--job-id", job_id]
        assert (await asgi(app, "POST", f"/api/deploy/jobs/{job_id}/cancel", body={})).status == 202
        assert _tool_calls(tmp_path, "cancel") == [
            ["deploy", "--config", str(tmp_path / "qp.toml"), "cancel", "--job-id", job_id]
        ]
        assert (tmp_path / "jobs" / job_id / "cancel").exists()  # written by the tool's request_cancel
        assert (await asgi(app, "GET", f"/api/deploy/jobs/{job_id}")).json()["job"]["cancel_requested"] is True

        # The tool fails before recording the job (unknown wheel): the launch record turns FAILED with its stderr.
        r = await asgi(app, "POST", "/api/deploy/jobs", body={"kind": "build-env", "request": {"wheel": "missing.whl"}})
        failed_id = r.json()["job"]["job_id"]
        _wait_detached()
        changed = {j["job_id"]: j["state"] for j in app.state.runtime.jobs.poll_changes()}
        assert changed.get(failed_id) == "FAILED"
        got = (await asgi(app, "GET", f"/api/deploy/jobs/{failed_id}")).json()["job"]
        assert got["state"] == "FAILED" and "not found" in got["log_tail"]
        assert not (tmp_path / "jobs" / failed_id).exists()
        listing = (await asgi(app, "GET", "/api/deploy/jobs")).json()["jobs"]
        assert sorted(j["job_id"] for j in listing) == sorted([job_id, failed_id])
        # The tool reports the job unknown (cancel_requested false, exit FAILED): not cancelled.
        assert (await asgi(app, "POST", f"/api/deploy/jobs/{failed_id}/cancel", body={})).status == 404
        assert len(_tool_calls(tmp_path, "cancel")) == 2
        assert (await asgi(app, "GET", "/api/deploy/jobs/1700-nope")).status == 404

        bad = await asgi(app, "POST", "/api/deploy/jobs", body={"kind": "build-env", "request": {"wheel": "../x.whl"}})
        assert (bad.status, bad.json()["code"], bad.json()["field"]) == (400, "E_INVALID_PARAMS", "wheel")
        assert (await asgi(app, "GET", "/api/deploy/jobs/..%2F")).status == 404
        unconf = make_app(None, qp_home=tmp_path)
        r2 = await asgi(unconf, "POST", "/api/deploy/jobs", body={"kind": "build-env", "request": {}})
        assert (r2.status, r2.json()["code"]) == (501, "E_DEPLOY_UNCONFIGURED")
        tool_r = await asgi(unconf, "GET", "/api/deploy/catalog")
        assert tool_r.json()["code"] == "E_DEPLOY_UNCONFIGURED"
        r3 = await asgi(unconf, "POST", f"/api/deploy/jobs/{job_id}/cancel", body={})
        assert (r3.status, r3.json()["code"]) == (501, "E_DEPLOY_UNCONFIGURED")

    run(body())


_OFFLINE_DEPLOY_TOML = """
[platform]
env = "sim"
execution_group = "g1"
trading_day = "20260401"
[exec]
gateway_id = "gw1"
identity = "qpx-g1"
[[exec.accounts]]
account_id = "a1"
entity_id = "E1"
capital_cap_e4 = 5000000000
[deploy]
mode = "offline"
"""


def test_deploy_mode_lock_reaches_the_web_job_verbatim(tmp_path: Path) -> None:
    (tmp_path / "qp.toml").write_text(_OFFLINE_DEPLOY_TOML, encoding="utf-8")
    real_qp = (sys.executable, "-m", "qp_cli", "deploy", "--config", str(tmp_path / "qp.toml"))

    async def body() -> None:
        app = make_app(None, qp_home=tmp_path, deploy_command=real_qp)
        req = {"kind": "build-env", "request": {"wheel": "x.whl", "mode": "online"}}
        r = await asgi(app, "POST", "/api/deploy/jobs", body=req)
        assert r.status == 202, r.json()
        job_id = r.json()["job"]["job_id"]
        _wait_detached()
        got = (await asgi(app, "GET", f"/api/deploy/jobs/{job_id}")).json()["job"]
        assert got["state"] == "FAILED" and got["error"].startswith("E_DEPLOY_MODE_LOCKED: "), got

    run(body())


def test_deploy_tools_run_real_subcommands_and_parse_their_output(tmp_path: Path) -> None:
    async def body() -> None:
        app = make_app(None, qp_home=tmp_path, deploy_command=_fake_deploy(tmp_path))
        cat = await asgi(app, "GET", "/api/deploy/catalog")
        assert cat.status == 200 and cat.json()["result"][0]["wheel"] == "alpha-1.0-py3-none-any.whl", cat.json()
        envs = (await asgi(app, "GET", "/api/deploy/envs")).json()
        assert envs["result"]["envs"][0]["bytes"] == "12"
        assert (await asgi(app, "GET", "/api/deploy/describe")).status == 404
        assert (await asgi(app, "POST", "/api/deploy/catalog", body={})).status == 405
        req = {"env_id": "e1", "wheel_sha256": "ab" * 32, "entry_point": "alpha", "params_text": '{"n": 1}'}
        ok = (await asgi(app, "POST", "/api/deploy/check-params", body=req)).json()
        assert ok["result"]["params_hash"] == "c" * 64 and ok["result"]["echo"] == '{"n": 1}', ok
        refused = await asgi(app, "POST", "/api/deploy/check-params", body={**req, "params_text": '"bad"'})
        assert refused.status == 200 and refused.json()["result"]["ok"] is False
        bad = await asgi(app, "POST", "/api/deploy/check-params", body={**req, "env_id": "-x"})
        assert (bad.status, bad.json()["field"]) == (400, "env_id")
        assert list((tmp_path / "run" / "web").iterdir()) == []

    run(body())


def test_ok_result_is_decimal_strings() -> None:
    from qp_web.intcodec import to_wire

    assert to_wire(OkResult()) == {"ok": True}


# ---------------------------------------------------------------- tagged unions in inbound params


def _deploy_with_twap(duration: Any) -> dict[str, Any]:
    params: dict[str, Any] = json.loads(json.dumps(SAMPLES["strat-deploy"][1]))
    params["book_config"]["exec_default"]["params"] = {"algo": "TwapFixed", "duration_ms": duration, "num_slices": "4"}
    return params


def test_tagged_union_algo_params_take_decimal_strings_and_reject_json_numbers() -> None:
    from qp_contracts.ctl.actions import StratDeployParams
    from qp_contracts.model.target import TwapFixedParams
    from qp_web.intcodec import IntCodecError, from_wire

    ok = from_wire(_deploy_with_twap("60000"), StratDeployParams)
    assert ok.book_config.exec_default.params == TwapFixedParams(duration_ms=60000, num_slices=4)
    with pytest.raises(IntCodecError) as err:
        from_wire(_deploy_with_twap(60000), StratDeployParams)
    assert err.value.path == "$.book_config.exec_default.params.duration_ms"

    async def body() -> None:
        fake = FakeExec()
        await fake.start()
        app = make_app(fake)
        async with running(app):
            await live(app)
            good = await asgi(
                app,
                "POST",
                "/api/actions/strat-deploy",
                body=write_body(_deploy_with_twap("60000"), "STRATEGY:alpha_1"),
            )
            assert good.json().get("origin") == "exec", good.json()
            bad = await asgi(
                app, "POST", "/api/actions/strat-deploy", body=write_body(_deploy_with_twap(60000), "STRATEGY:alpha_1")
            )
            assert (bad.status, bad.json()["code"]) == (400, "E_INVALID_PARAMS")
            spec = {
                k: v for k, v in _deploy_with_twap("60000").items() if k not in ("note", "expected_latest_generation")
            }
            v_ok = await asgi(app, "POST", "/api/validate/strategy-spec", body=spec)
            assert v_ok.json().get("origin") == "exec", v_ok.json()
            spec_bad = {k: v for k, v in _deploy_with_twap(60000).items() if k != "note"}
            v_bad = await asgi(app, "POST", "/api/validate/strategy-spec", body=spec_bad)
            assert (v_bad.status, v_bad.json()["code"]) == (400, "E_INVALID_PARAMS")
        await fake.stop()

    run(body())


# ---------------------------------------------------------------- cache / link state machine


def _barriers(req: Any) -> Any:
    from qp_contracts.model.ctl_views import BarriersView

    return BarriersView(barriers=(), watermarks=(), replay_marks=())


def _reads(fake: FakeExec, action: str) -> int:
    return sum(1 for r in fake.requests if r.action == action)


async def _subscribe(app: Any, sse: SseReader, keys: list[str]) -> None:
    _, hello = await sse.wait_for(lambda e, d: e == "hello")
    r = await asgi(app, "POST", "/api/subscriptions", body={"client_id": hello["client_id"], "rev": "1", "keys": keys})
    assert r.status == 200, r.json()


def test_subscribed_event_views_are_reread_after_unresponsive_recovers() -> None:
    async def body() -> None:
        fake = FakeExec(handlers={"barriers": _barriers})
        await fake.start()
        app = make_app(fake)
        rt = app.state.runtime
        async with running(app), SseReader(app) as sse:
            await live(app)
            await _subscribe(app, sse, ["barriers"])
            await until(lambda: "barriers" in rt.cache.entries and rt.cache.entries["barriers"].ver is not None)
            before = _reads(fake, "barriers")
            fake.answer_pings = False
            await until(lambda: rt.exec_link_state() == "unresponsive", timeout=3)
            entry = rt.cache.entries["barriers"]
            await until(lambda: entry.stale and entry.dirty)
            fake.answer_pings = True
            await live(app)
            await until(lambda: not rt.cache.entries["barriers"].stale, timeout=3)
            assert _reads(fake, "barriers") > before
        await fake.stop()

    run(body())


def test_unsubscribed_timer_view_expires_after_timer_s() -> None:
    from qp_contracts.model.ctl_views import DataSubscribersPage

    async def body() -> None:
        fake = FakeExec(handlers={"data_subscribers": lambda req: DataSubscribersPage(items=())})
        await fake.start()
        app = make_app(fake)
        rt = app.state.runtime
        async with running(app):
            await live(app)
            first = await asgi(app, "GET", "/api/views/data_subscribers")
            assert first.status == 200 and first.json()["meta"]["stale"] is False
            assert _reads(fake, "data_subscribers") == 1
            rt.cache.entries["data_subscribers"].last_ok -= 10.0
            again = await asgi(app, "GET", "/api/views/data_subscribers")
            assert again.status == 200 and again.json()["meta"]["stale"] is False
            assert _reads(fake, "data_subscribers") == 2
            fake.handlers["data_subscribers"] = lambda req: (CtlCode.E_INTERNAL, None)
            rt.cache.entries["data_subscribers"].last_ok -= 10.0
            old = await asgi(app, "GET", "/api/views/data_subscribers")
            assert old.status == 200 and old.json()["meta"]["stale"] is True
        await fake.stop()

    run(body())


def test_watch_error_keeps_link_down_and_retries() -> None:
    async def body() -> None:
        fake = FakeExec(handlers={"watch": lambda req: (CtlCode.E_INTERNAL, None)})
        await fake.start()
        app = make_app(fake)
        rt = app.state.runtime
        async with running(app):
            await until(lambda: _reads(fake, "watch") >= 2, timeout=3)
            assert rt.exec_link_state() != "live"
            assert rt.link.read is None
        await fake.stop()

    run(body())


def test_boot_seq_mismatch_drops_link_and_topic_gap_bumps_cache_epoch() -> None:
    async def body() -> None:
        fake = FakeExec(topic_vers={"gate_changed": 4})
        await fake.start()
        app = make_app(fake)
        rt = app.state.runtime
        async with running(app), SseReader(app) as sse:
            await live(app)
            e0 = rt.cache.epoch
            await fake.emit("gate_changed", ("acc_a",))
            await until(lambda: _reads(fake, "watch") == 1 and rt.cache.epoch == e0)
            await fake.emit("gate_changed", ("acc_a",), topic_ver=9)
            await until(lambda: rt.cache.epoch == e0 + 1)
            await sse.wait_for(lambda e, d: e == "hello" and d["cache_epoch"] == str(e0 + 1))
            await fake.emit("gate_changed", ("acc_a",), boot_seq=99)
            await sse.wait_for(lambda e, d: e == "link" and d["state"] != "live")
            await until(lambda: _reads(fake, "watch") == 2 and rt.exec_link_state() == "live", timeout=3)
            assert rt.cache.epoch == e0 + 2
        await fake.stop()

    run(body())


def test_stale_events_coalesce_in_one_queue_slot() -> None:
    from qp_web.sse import SseClient, SseHub

    hub = SseHub(hello=lambda cid: {}, ping=dict, on_disconnect=lambda cid: None, queue_max=256)
    client = SseClient(client_id="c", queue_max=256)
    hub.clients["c"] = client
    for i in range(300):
        hub.stale([f"k{i}"])
    assert not client.overflowed and len(client.pending) == 1
    assert len(client.pending["stale"][1]["keys"]) == 300
    hub.stale(None)
    assert client.drain() == [("stale", {"all": True})]


# ---------------------------------------------------------------- read gates, bad results, ordering

SECURITY = {"content-security-policy", "x-content-type-options", "referrer-policy"}
LONG_AUDIT = "/api/views/audit_tail?scope=STRATEGY%3A" + "s" * 56


def test_undecodable_exec_results_are_502_with_security_headers() -> None:
    async def body() -> None:
        fake = FakeExec(handlers={"resume_preview": lambda req: OkResult(), "audit_receipt": lambda req: OkResult()})
        await fake.start()
        app = make_app(fake)
        async with running(app):
            await live(app)
            chk = await asgi(app, "POST", "/api/actions/resume-preview", body={"pause_id": "p-1", "pause_ver": "2"})
            assert (chk.status, chk.json()["code"]) == (502, "E_EXEC_BAD_RESULT")
            assert SECURITY <= {k for k, _ in chk.headers}
            rec = await asgi(app, "GET", "/api/receipts/web.k1")
            assert (rec.status, rec.json()["code"]) == (502, "E_EXEC_BAD_RESULT")
        await fake.stop()

    run(body())


def test_unhandled_exception_still_carries_security_headers() -> None:
    from qp_web.guards import GuardMiddleware

    async def boom(scope: Any, receive: Any, send: Any) -> None:
        raise RuntimeError("bug")

    async def body() -> None:
        r = await asgi(GuardMiddleware(boom, port=PORT), "GET", "/api/views/x")
        assert r.status == 500 and r.json() == {"origin": "web", "code": "E_INTERNAL"}
        assert SECURITY <= {k for k, _ in r.headers}

    run(body())


def test_view_reads_need_their_capability_and_are_not_forwarded() -> None:
    async def body() -> None:
        caps = tuple(c for c in CTL_CAPABILITIES if c not in ("long_scope", "resume_preview"))
        fake = FakeExec(capabilities=caps)
        await fake.start()
        app = make_app(fake)
        async with running(app):
            await live(app)
            for path, hdrs, cap in (
                (LONG_AUDIT, [], "long_scope"),
                ("/api/views/resume_preview?pause_id=p-1&pause_ver=2", [], "resume_preview"),
                ("/api/views/resume_preview?pause_id=p-1&pause_ver=2", [("qp-read", "fresh")], "resume_preview"),
            ):
                r = await asgi(app, "GET", path, headers=hdrs)
                assert (r.status, r.json()["code"], r.json()["capability"]) == (503, "E_CAPABILITY", cap), path
            assert _reads(fake, "audit_tail") == 0 and _reads(fake, "resume_preview") == 0
        await fake.stop()
        full = FakeExec(handlers={"audit_tail": lambda req: AuditTailPage(items=())})
        await full.start()
        app = make_app(full)
        async with running(app):
            await live(app)
            assert (await asgi(app, "GET", LONG_AUDIT)).status == 200
        await full.stop()

    from qp_contracts.ctl.messages import CTL_CAPABILITIES
    from qp_contracts.model.ctl_views import AuditTailPage

    run(body())


def test_offline_preview_check_is_unavailable_not_capability() -> None:
    async def body() -> None:
        app = make_app(None)
        async with running(app):
            r = await asgi(app, "POST", "/api/actions/resume-preview", body={"pause_id": "p-1", "pause_ver": "2"})
            assert (r.status, r.json()["code"]) == (503, "E_EXEC_UNAVAILABLE")

    run(body())


def test_preview_with_wrong_producer_digest_is_never_accepted() -> None:
    async def body() -> None:
        bad = msgspec.structs.replace(preview(), evidence_digest="1" * 64)
        fake = FakeExec(handlers={"resume_preview": lambda req: bad})
        await fake.start()
        app = make_app(fake)
        async with running(app):
            await live(app)
            chk = await asgi(app, "POST", "/api/actions/resume-preview", body={"pause_id": "p-1", "pause_ver": "2"})
            assert (chk.status, chk.json()["code"]) == (502, "E_DIGEST_MISMATCH")
            key = "/api/views/resume_preview?pause_id=p-1&pause_ver=2"
            fresh = await asgi(app, "GET", key, headers=[("qp-read", "fresh")])
            assert (fresh.status, fresh.json()["code"]) == (502, "E_DIGEST_MISMATCH")
            cached = await asgi(app, "GET", key)
            assert cached.status == 503
        await fake.stop()

    run(body())


def test_older_read_answer_cannot_overwrite_a_newer_fresh_read() -> None:
    from qp_contracts.ctl.messages import CtlResp
    from qp_web.ctlconn import CtlAnswer
    from qp_web.views import parse_full_key

    def answer(view: Any) -> Any:
        return CtlAnswer(CtlResp(req_id=1, status="OK", result=msgspec.Raw(msgspec.msgpack.encode(view))), None)

    app = make_app(None)
    cache = app.state.runtime.cache
    e = cache.entry(parse_full_key("resume_preview?pause_id=p-1&pause_ver=2"))
    old_seq = cache._begin(e)
    new_seq = cache._begin(e)
    newer = preview(held="000001.SZ")
    assert cache._commit(e, answer(newer), cache.epoch, new_seq) is not None
    ver = e.ver
    assert cache._commit(e, answer(preview()), cache.epoch, old_seq) is None
    assert e.ver == ver and json.loads(e.data)["evidence_digest"] == newer.evidence_digest
