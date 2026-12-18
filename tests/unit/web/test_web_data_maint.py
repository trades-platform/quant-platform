"""`POST /api/actions/data-maint` (rate-limited, capability-gated) and the read-only qp-data inspection reads it needs:
`GET /api/data/inspect/summary` (which source is bound) and `GET /api/data/inspect/maint/{op_id}` (per-day result)."""

from __future__ import annotations

import asyncio
from typing import Any

import msgspec
import pytest

pytest.importorskip("starlette", reason="qp-web[server] extra not installed")

from tests.unit.web.test_web_backend import CTX  # noqa: E402
from tests.unit.web.test_web_backend import make_app as exec_app  # noqa: E402
from tests.unit.web.test_web_data_bars import XQ, FakeFeed, answer, real_feed  # noqa: E402
from tests.unit.web.test_web_data_bars import make_app as make_data_app  # noqa: E402
from tests.unit.web.webkit import FakeExec, Reply, asgi, running, until  # noqa: E402

from qp_contracts.ctl.actions import AcceptedOpResult, DataMaintParams  # noqa: E402
from qp_contracts.model.data_inspect import (  # noqa: E402
    DataInspectSummary,
    DataMaintDayView,
    DataMaintResultView,
    DataScheduleView,
    HistoryStoreStatsView,
    LiveStoreStatsView,
    LoaderStatsView,
    tally_outcomes,
)

OP_ID = "dm-" + "a" * 24
PARAMS = {
    "run_id": "7:1",
    "feed_instance": "inst-real",
    "op": "VERIFY",
    "source_id": "vendor_a",
    "symbol": "600000.SH",
    "period": "5m",
    "adjust_mode": "NONE",
    "start_day": "20261201",
    "end_day": "20261215",
    "reason": "vendor-revision",
}


def run(coro: Any) -> Any:
    return asyncio.run(asyncio.wait_for(coro, 20))


def maint_body(key: str, **over: Any) -> dict[str, Any]:
    return {"ctx": CTX, "request_key": key, "scope_key": "GLOBAL", "params": {**PARAMS, **over}}


def accepting_exec(**kw: Any) -> FakeExec:
    fake = FakeExec(**kw)
    fake.handlers["data_maint"] = lambda req: AcceptedOpResult(operation_id=OP_ID, audit_id=9)
    return fake


# ---------------------------------------------------------------------------------------------- write route


def test_data_maint_is_forwarded_verbatim_and_answers_the_operation_id() -> None:
    async def body() -> None:
        fake = accepting_exec()
        await fake.start()
        app = exec_app(fake)
        async with running(app):
            await until(lambda: app.state.runtime.exec_link_state() == "live")
            r = await asgi(app, "POST", "/api/actions/data-maint", body=maint_body("web.m1"))
            assert r.status == 200, r.json()
            assert r.json()["result"] == {"status": "ACCEPTED", "operation_id": OP_ID, "audit_id": "9"}
            (fwd,) = fake.writes()
            assert fwd.action == "data_maint" and fwd.scope_key == "GLOBAL" and fwd.request_key == "web.m1"
            assert fwd.params == msgspec.convert(PARAMS, DataMaintParams)
        await fake.stop()

    run(body())


def test_data_maint_needs_the_data_maint_capability_and_is_not_forwarded_without_it() -> None:
    async def body() -> None:
        fake = accepting_exec(capabilities=("scoped_writes",))
        await fake.start()
        app = exec_app(fake)
        async with running(app):
            await until(lambda: app.state.runtime.exec_link_state() == "live")
            r = await asgi(app, "POST", "/api/actions/data-maint", body=maint_body("web.m1"))
            assert r.status == 503
            assert r.json() == {
                "origin": "web",
                "forwarded": False,
                "code": "E_CAPABILITY",
                "capability": "data_maint",
                "advice": "CLI",
            }
            assert fake.writes() == []
        await fake.stop()

    run(body())


def test_data_maint_is_limited_to_a_burst_of_two_and_the_third_is_refused_locally() -> None:
    async def body() -> None:
        fake = accepting_exec()
        await fake.start()
        app = exec_app(fake)
        async with running(app):
            await until(lambda: app.state.runtime.exec_link_state() == "live")
            # Invalid bodies never reach the bucket: 30 Feb is not a calendar day, the span limit is 31 days for 5m.
            for key, over in (("web.bad1", {"end_day": "20260230"}), ("web.bad2", {"start_day": "20261101"})):
                bad = await asgi(app, "POST", "/api/actions/data-maint", body=maint_body(key, **over))
                assert (bad.status, bad.json()["code"]) == (400, "E_INVALID_PARAMS"), key
            ok = [await asgi(app, "POST", "/api/actions/data-maint", body=maint_body(f"web.m{i}")) for i in (1, 2)]
            assert [r.status for r in ok] == [200, 200]
            third = await asgi(app, "POST", "/api/actions/data-maint", body=maint_body("web.m3"))
            assert third.status == 429
            assert third.json() == {"origin": "web", "forwarded": False, "code": "E_RATE"}
            retry = third.header("retry-after")
            assert retry is not None and 1 <= int(retry) <= 10
            assert [w.request_key for w in fake.writes()] == ["web.m1", "web.m2"]
            # Other write routes have no such bucket.
            for i in range(3):
                r = await asgi(app, "POST", "/api/actions/data-restart", body={
                    "ctx": CTX, "request_key": f"web.r{i}", "scope_key": "GLOBAL",
                    "params": {"run_id": "7:1", "reason": "restart"},
                })  # fmt: skip
                assert r.status == 200
        await fake.stop()

    run(body())


# ---------------------------------------------------------------------------------------------- inspection


async def inspect(app: Any, path: str, *, headers: list[tuple[str, str]] | None = None) -> Reply:
    return await asgi(app, "GET", f"/api/data/inspect/{path}", headers=XQ if headers is None else headers)


def test_summary_round_trip_against_a_real_feed_names_the_bound_source_in_decimal_strings() -> None:
    async def scenario() -> None:
        async with real_feed() as (server, addr, _):
            app, _ = make_data_app(addr)
            r = await inspect(app, "summary")
            assert r.status == 200, r.body
            assert r.header("cache-control") == "no-store"
            out = r.json()
            assert (out["origin"], out["feed_instance"], out["run_id"], out["request"]) == (
                "data",
                "inst-real",
                "7:1",
                {},
            )
            assert out["generation"] == {"day": "20261216", "rolls": "0"}
            assert isinstance(out["as_of_us"], str)
            s = out["body"]
            assert s["feed_instance"] == "inst-real" and s["bound_signal_source"] == "vendor_a"
            assert s["maint_ops"] == [] and s["maint_active"] is None and s["maint_recent"] == []
            assert isinstance(s["day_rolls"], str) and isinstance(s["history"]["max_rows"], str)
            missing = await inspect(app, f"maint/{OP_ID}")
            assert missing.status == 404
            assert missing.json()["origin"] == "data" and missing.json()["code"] == "E_NOT_FOUND"
            await asyncio.sleep(0.05)
            assert server._clients == []  # noqa: SLF001 - every inspector connection was closed

    asyncio.run(scenario())


def _builtins(view: msgspec.Struct) -> dict[str, Any]:
    """Plain JSON builtins (lists, not tuples), exactly as qp-data puts them on the wire."""
    out: dict[str, Any] = msgspec.json.decode(msgspec.json.encode(view))
    return out


def _result(op_id: str = OP_ID) -> dict[str, Any]:
    days = (
        DataMaintDayView(day="20261214", outcome="MATCH", cached_digest="0" * 16, upstream_digest="0" * 16, rows=48),
        DataMaintDayView(day="20261215", outcome="CONFLICT", cached_digest="1" * 16, upstream_digest="2" * 16, rows=48),
    )
    view = DataMaintResultView(
        op_id=op_id, op="VERIFY", state="SUCCEEDED", source_id="vendor_a", symbol="600000.SH", period="5m",
        adjust_mode="NONE", start_day="20261214", end_day="20261215", days=days, counts=tally_outcomes(days),
        summary="VERIFY d=2 m=1 c=1 u=0 x=0", started_us=2**62, finished_us=2**62 + 1,
    )  # fmt: skip
    return _builtins(view)


def _ok(key: str, value: dict[str, Any], resp: str) -> Any:
    def script(t: str, p: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        payload = {"req_id": p["req_id"], "status": "OK", "as_of_us": 5, "generation": {"day": None, "rolls": 0}}
        return [(resp, {**payload, key: value})]

    return script


def test_maint_result_is_validated_echoed_and_leaves_big_integers_as_strings() -> None:
    async def scenario() -> None:
        async with FakeFeed(_ok("result", _result(), "maint_result_resp")) as feed:
            app, _ = make_data_app(feed.addr)
            r = await inspect(app, f"maint/{OP_ID}")
            assert r.status == 200, r.body
            out = r.json()
            assert out["request"] == {"op_id": OP_ID} and out["generation"] == {"day": None, "rolls": "0"}
            res = out["body"]
            assert res["started_us"] == str(2**62) and res["counts"]["conflict"] == "1"
            assert [d["outcome"] for d in res["days"]] == ["MATCH", "CONFLICT"]
            assert feed.requests == [
                ("maint_result_req", {"op_id": OP_ID, "req_id": 1, "feed_instance": "inst-fake", "visible_seq": None})
            ]
        async with FakeFeed(_ok("result", _result("dm-" + "b" * 24), "maint_result_resp")) as feed:
            app, _ = make_data_app(feed.addr)
            r = await inspect(app, f"maint/{OP_ID}")
            assert (r.status, r.json()["code"]) == (502, "E_DATA_PROTOCOL")
        bad_counts = {**_result(), "counts": {"match": 2}}
        async with FakeFeed(_ok("result", bad_counts, "maint_result_resp")) as feed:
            app, _ = make_data_app(feed.addr)
            r = await inspect(app, f"maint/{OP_ID}")
            assert (r.status, r.json()["code"]) == (502, "E_DATA_PROTOCOL")

    asyncio.run(scenario())


def _summary(feed_instance: str) -> dict[str, Any]:
    view = DataInspectSummary(
        feed_instance=feed_instance, run_id="7:1", as_of_us=1, day_rolls=0, epoch_seq=0, current_seq=0, t_cut_us=0,
        allowed_lateness_us=0, bound_signal_source="vendor_a",
        history=HistoryStoreStatsView(
            rows=0, max_rows=1, digests=0, max_digests=1, series=0, evicted_only_series=0, blocks=0, max_read_rows=1,
            staging_blocks=0, prefix_series=0, guard_verified=0, guard_provisional=0, guard_failures=0, promoted=0,
            stage_rejected=0,
        ),
        live=LiveStoreStatsView(series=0, rows=0, gaps=0, max_bars_per_series=1),
        loader=LoaderStatsView(concurrency=1, inflight=0, upstream_calls=0),
        schedule=DataScheduleView(
            history_warm_days=0, post_close_delay_us=0, pre_open_ready_hms="09:00:00", front_warm_series=0
        ),
    )  # fmt: skip
    return _builtins(view)


def test_a_summary_from_another_instance_than_the_welcome_is_a_protocol_error() -> None:
    async def scenario() -> None:
        async with FakeFeed(_ok("summary", _summary("inst-fake"), "inspect_summary_resp")) as feed:
            app, _ = make_data_app(feed.addr)
            assert (await inspect(app, "summary")).status == 200
        async with FakeFeed(_ok("summary", _summary("inst-other"), "inspect_summary_resp")) as feed:
            app, _ = make_data_app(feed.addr)
            r = await inspect(app, "summary")
            assert (r.status, r.json()["code"]) == (502, "E_DATA_PROTOCOL")

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("code", "status", "out_code"),
    [
        ("E_UNKNOWN_MSG", 501, "E_DATA_INSPECT_UNSUPPORTED"),
        ("E_NOT_FOUND", 404, "E_NOT_FOUND"),
        ("E_INSTANCE_MISMATCH", 503, "E_INSTANCE_MISMATCH"),
        ("E_SOMETHING_NEW", 502, "E_DATA_PROTOCOL"),
    ],
)
def test_qp_data_refusals_are_mapped(code: str, status: int, out_code: str) -> None:
    async def scenario() -> None:
        refusal = ("maint_result_resp", {"req_id": 1, "status": "ERR", "code": code, "detail": "no"})
        async with FakeFeed(answer(refusal)) as feed:
            app, _ = make_data_app(feed.addr)
            r = await inspect(app, f"maint/{OP_ID}")
            assert (r.status, r.json()["code"]) == (status, out_code)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("path", "headers", "status", "code"),
    [
        ("maint/dm-123", None, 400, "E_INVALID_PARAMS"),
        (f"maint/{OP_ID}?x=1", None, 400, "E_INVALID_PARAMS"),
        ("summary?symbol=600000.SH", None, 400, "E_INVALID_PARAMS"),
        ("summary", [], 403, "E_MISSING_HEADER"),
    ],
)
def test_requests_are_refused_before_any_connection(
    path: str, headers: list[tuple[str, str]] | None, status: int, code: str
) -> None:
    async def scenario() -> None:
        async with FakeFeed(_ok("summary", _summary("inst-fake"), "inspect_summary_resp")) as feed:
            app, _ = make_data_app(feed.addr)
            r = await inspect(app, path, headers=headers)
            assert (r.status, r.json()["code"]) == (status, code)
            assert feed.hellos == []

    asyncio.run(scenario())


def test_inspect_bucket_allows_a_burst_of_eight_then_503() -> None:
    async def scenario() -> None:
        async with FakeFeed(_ok("summary", _summary("inst-fake"), "inspect_summary_resp")) as feed:
            app, _ = make_data_app(feed.addr)
            statuses = [(await inspect(app, "summary")).status for _ in range(8)]
            r = await inspect(app, "summary")
            assert statuses == [200] * 8
            assert (r.status, r.json()["code"], r.header("retry-after")) == (503, "E_VIEW_PENDING", "1")
            assert len(feed.hellos) == 8

    asyncio.run(scenario())
