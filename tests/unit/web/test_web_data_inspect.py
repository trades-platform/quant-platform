"""`GET /api/data/inspect/{series, blocks, rows}`: read-only cache inventory and cached rows over the inspector
channel (whitelisted query strings, strict DTO checks, decimal-string integers, never a read-through)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

pytest.importorskip("starlette", reason="qp-web[server] extra not installed")

from tests.unit.web.test_web_data_bars import DAY, PREV, SYM, XQ, FakeFeed, answer, get, ok_batch, real_feed  # noqa: E402
from tests.unit.web.test_web_data_bars import make_app as make_data_app  # noqa: E402
from tests.unit.web.test_web_data_maint import _no_ints  # noqa: E402
from tests.unit.web.webkit import Reply, asgi  # noqa: E402

from qp_web.api import parse_inspect_query  # noqa: E402

SERIES = f"source_id=vendor_a&symbol={SYM}&period=5m"


async def inspect(app: Any, path: str, *, headers: list[tuple[str, str]] | None = None) -> Reply:
    return await asgi(app, "GET", f"/api/data/inspect/{path}", headers=XQ if headers is None else headers)


def test_inventory_blocks_and_rows_against_a_real_feed_never_read_through() -> None:
    async def scenario() -> None:
        async with real_feed(days=(PREV, DAY, "20261217")) as (server, addr, _):
            app, _ = make_data_app(addr)
            # A read-through for 50 bars loads (and caches) yesterday's history block of the series.
            assert (await get(app, f"symbol={SYM}&period=5m&count=50")).status == 200
            calls = server._router.history_service.loader.upstream_calls  # noqa: SLF001

            r = await inspect(app, "series?tier=HISTORY&source_id=vendor_a")
            assert r.status == 200, r.body
            out = r.json()
            assert out["request"] == {"tier": "HISTORY", "source_id": "vendor_a"}
            page = out["body"]
            assert page["tier"] == "HISTORY" and page["total_matched"] == "1" and page["next_cursor"] is None
            (row,) = page["items"]
            assert (row["source_id"], row["symbol"], row["period"], row["adjust_mode"]) == (
                "vendor_a",
                SYM,
                "5m",
                "NONE",
            )
            assert (row["cached_days"], row["evicted_days"], row["lru_rank"], row["guard"]) == ("1", "0", "0", None)
            _no_ints(out)

            r = await inspect(app, f"blocks?{SERIES}")
            assert r.status == 200, r.body
            (block,) = r.json()["body"]["items"]
            assert (block["day"], block["state"], block["rows"]) == (PREV, "CACHED", "0")
            assert len(block["digest_hex"]) == 16

            r = await inspect(app, f"rows?tier=HISTORY&{SERIES}&start_day={PREV}&end_day={PREV}")
            assert r.status == 200, r.body
            view = r.json()["body"]
            assert [(d["day"], d["state"]) for d in view["days"]] == [(PREV, "CACHED")]
            assert view["batch"]["rows"] == [] and view["publish_seqs"] is None

            r = await inspect(app, f"rows?tier=LIVE&symbol={SYM}&period=5m")
            assert r.status == 200, r.body
            live = r.json()["body"]
            assert [row["close_e4"] for row in live["batch"]["rows"]] == ["100000"]
            assert len(live["publish_seqs"]) == 1 and isinstance(live["publish_seqs"][0], str)
            _no_ints(r.json())

            r = await inspect(app, "series?tier=LIVE&symbol_prefix=600&period=5m")
            assert [(i["symbol"], i["period"], i["rows"]) for i in r.json()["body"]["items"]] == [(SYM, "5m", "1")]

            missing = await inspect(app, "blocks?source_id=vendor_a&symbol=000001.SZ&period=5m")
            assert (missing.status, missing.json()["code"]) == (404, "E_NOT_FOUND")
            # Inspection never loaded anything from upstream.
            assert server._router.history_service.loader.upstream_calls == calls  # noqa: SLF001

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("kind", "query", "field"),
    [
        ("series", "", "tier"),
        ("series", "tier=BOGUS", "tier"),
        ("series", "tier=HISTORY&limit=201", "limit"),
        ("series", "tier=HISTORY&limit=0", "limit"),
        ("series", "tier=HISTORY&symbol=600000&symbol_prefix=600", "symbol"),
        ("series", f"tier=HISTORY&symbol={SYM}&symbol_prefix=600", "symbol_prefix"),
        ("series", "tier=LIVE&source_id=vendor_a", "source_id"),
        ("series", "tier=PREFIX&adjust_mode=NONE", "adjust_mode"),
        ("series", "tier=HISTORY&period=tick", "period"),
        ("series", "tier=HISTORY&tier=LIVE", "tier"),
        ("series", "tier=HISTORY&extra=1", "extra"),
        ("blocks", "source_id=vendor_a&symbol=600000.SH", "period"),
        ("blocks", f"{SERIES}&limit=401", "limit"),
        ("blocks", f"{SERIES}&after=20260230", "after"),
        ("rows", f"tier=HISTORY&{SERIES}&start_day={PREV}", "end_day"),
        ("rows", f"tier=HISTORY&{SERIES}&start_day=20261214&end_day={PREV}", "end_day"),
        ("rows", f"tier=HISTORY&{SERIES}&start_day={DAY}&end_day={PREV}", "end_day"),
        (
            "rows",
            f"tier=HISTORY&source_id=vendor_a&symbol={SYM}&period=1d&start_day=20251214&end_day={PREV}",
            "end_day",
        ),
        ("rows", f"tier=STAGING&{SERIES}&start_day=20260230&end_day=20260230", "end_day"),
        ("rows", f"tier=LIVE&symbol={SYM}&period=5m&source_id=vendor_a", "source_id"),
        ("rows", f"tier=PREFIX&symbol={SYM}&period=5m", "source_id"),
    ],
)
def test_query_whitelist_is_enforced_before_any_connection(kind: str, query: str, field: str) -> None:
    async def scenario() -> None:
        async with FakeFeed(answer()) as feed:
            app, _ = make_data_app(feed.addr)
            r = await inspect(app, f"{kind}?{query}")
            assert (r.status, r.json()["code"], r.json().get("field")) == (400, "E_INVALID_PARAMS", field)
            assert feed.hellos == []

    asyncio.run(scenario())


def test_a_366_day_daily_range_is_accepted_and_limits_go_out_as_integers() -> None:
    payload, echo = parse_inspect_query(
        "rows", f"tier=HISTORY&source_id=vendor_a&symbol={SYM}&period=1d&start_day=20251216&end_day={PREV}"
    )
    assert payload["end_day"] == PREV and echo["tier"] == "HISTORY"
    payload, echo = parse_inspect_query("series", "tier=HISTORY&limit=200&after=vendor_a|600000.SH|5m|NONE")
    assert payload["limit"] == 200 and echo["limit"] == "200"
    payload, _ = parse_inspect_query("blocks", f"{SERIES}&limit=400&after={PREV}")
    assert payload["limit"] == 400


def _ok(resp: str, key: str, value: dict[str, Any]) -> Any:
    def script(t: str, p: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        return [
            (
                resp,
                {
                    "req_id": p["req_id"],
                    "status": "OK",
                    "as_of_us": 1,
                    "generation": {"day": DAY, "rolls": 0},
                    key: value,
                },
            )
        ]

    return script


def _live_rows(symbol: str = SYM, seqs: int = 1) -> dict[str, Any]:
    return {
        "tier": "LIVE", "source_id": None, "symbol": symbol, "period": "5m", "adjust_mode": "NONE", "start_day": None,
        "end_day": None, "days": [], "cut_us": None, "batch": ok_batch(), "publish_seqs": [2**62] * seqs,
    }  # fmt: skip


def test_answers_are_checked_against_what_was_asked() -> None:
    async def scenario() -> None:
        async with FakeFeed(_ok("inspect_rows_resp", "rows", _live_rows())) as feed:
            app, _ = make_data_app(feed.addr)
            r = await inspect(app, f"rows?tier=LIVE&symbol={SYM}&period=5m")
            assert r.status == 200, r.body
            assert r.json()["body"]["publish_seqs"] == [str(2**62)]
            assert feed.requests[0] == (
                "inspect_rows_req",
                {
                    "tier": "LIVE",
                    "symbol": SYM,
                    "period": "5m",
                    "req_id": 1,
                    "feed_instance": "inst-fake",
                    "visible_seq": None,
                },
            )
        for bad in (_live_rows(symbol="000001.SZ"), _live_rows(seqs=2)):
            async with FakeFeed(_ok("inspect_rows_resp", "rows", bad)) as feed:
                app, _ = make_data_app(feed.addr)
                r = await inspect(app, f"rows?tier=LIVE&symbol={SYM}&period=5m")
                assert (r.status, r.json()["code"]) == (502, "E_DATA_PROTOCOL")
        wrong_tier = {"tier": "LIVE", "items": [], "next_cursor": None, "total_matched": 0}
        async with FakeFeed(_ok("inspect_series_resp", "page", wrong_tier)) as feed:
            app, _ = make_data_app(feed.addr)
            r = await inspect(app, "series?tier=HISTORY")
            assert (r.status, r.json()["code"]) == (502, "E_DATA_PROTOCOL")

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("code", "status", "out_code", "retry"),
    [
        ("E_BAD_REQUEST", 400, "E_BAD_REQUEST", None),
        ("E_NOT_FOUND", 404, "E_NOT_FOUND", None),
        ("E_INSTANCE_MISMATCH", 503, "E_INSTANCE_MISMATCH", "1"),
        ("E_CAPACITY", 503, "E_CAPACITY", "5"),
        ("E_CALENDAR", 503, "E_CALENDAR", None),
        ("E_UNKNOWN_MSG", 501, "E_DATA_INSPECT_UNSUPPORTED", None),
    ],
)
def test_qp_data_refusals_are_mapped(code: str, status: int, out_code: str, retry: str | None) -> None:
    async def scenario() -> None:
        async with FakeFeed(
            answer(("inspect_blocks_resp", {"req_id": 1, "status": "ERR", "code": code, "detail": "no"}))
        ) as feed:
            app, _ = make_data_app(feed.addr)
            r = await inspect(app, f"blocks?{SERIES}")
            assert (r.status, r.json()["code"], r.header("retry-after")) == (status, out_code, retry)

    asyncio.run(scenario())


def test_missing_header_is_403_and_never_connects() -> None:
    async def scenario() -> None:
        async with FakeFeed(answer()) as feed:
            app, _ = make_data_app(feed.addr)
            for path in ("series?tier=HISTORY", f"blocks?{SERIES}", f"rows?tier=LIVE&symbol={SYM}&period=5m"):
                r = await inspect(app, path, headers=[])
                assert (r.status, r.json()["code"]) == (403, "E_MISSING_HEADER")
            assert feed.hellos == []

    asyncio.run(scenario())
