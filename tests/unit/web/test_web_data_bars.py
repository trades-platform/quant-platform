"""`GET /api/data/bars`: the read-only cached-bar view over one short DataFeed connection per query."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest

pytest.importorskip("starlette", reason="qp-web[server] extra not installed")

from webkit import DB_ID, PORT, Reply, asgi, until  # noqa: E402

from qp_contracts.ids import Symbol, TradingDay  # noqa: E402
from qp_contracts.model.caps import DataCaps  # noqa: E402
from qp_contracts.model.market import (  # noqa: E402
    Bar,
    BarBatch,
    DividendFactor,
    DownloadJob,
    DownloadRequest,
    HistoryRequest,
    InstrumentMeta,
    Quote,
    TickBatch,
    TradingCalendar,
)
from qp_contracts.rules import at_us  # noqa: E402
from qp_data.client import TcpDataClient  # noqa: E402
from qp_data.client.protocol import (  # noqa: E402
    DataFrameDecoder,
    bar_batch_to_dict,
    decode_data_body,
    encode_data_frame,
)
from qp_data.service import DataFeedServer, SourceRouter  # noqa: E402
from qp_data.store import build_bar_batch  # noqa: E402
from qp_web import datafeed  # noqa: E402
from qp_web.api import DATA_ERROR_MAP  # noqa: E402
from qp_web.meta import Expected  # noqa: E402
from qp_web.runtime import DataTarget, WebRuntime  # noqa: E402
from qp_web.server import create_app  # noqa: E402

DAY: TradingDay = "20261216"
PREV: TradingDay = "20261215"
SYM: Symbol = "600000.SH"
XQ = [("x-qp-web", "1")]
BIG = 2**62 + 12345  # far beyond 2**53: the browser must receive it as an exact decimal string


class FakeClock:
    def __init__(self, now_us: int) -> None:
        self.t = now_us

    def now_us(self) -> int:
        return self.t


class _NoopSub:
    def close(self) -> None:
        pass


class StubSource:
    """SIGNAL source; when `stable` its history is served (or held on `gate` to stall the server)."""

    def __init__(self, *, stable: bool = False, gate: asyncio.Event | None = None) -> None:
        self.stable = stable
        self.gate = gate

    def caps(self) -> DataCaps:
        return DataCaps(
            source_id="vendor_a",
            roles=frozenset({"SIGNAL"}),
            heavy_gate=False,
            max_symbols_per_call=500,
            native_bar_periods=frozenset({"5m"}),
            stable_final_history=self.stable,
        )

    async def history(self, req: HistoryRequest) -> BarBatch | TickBatch:
        if self.gate is not None:
            await self.gate.wait()
        return build_bar_batch(req.symbols[0], req.period, ())

    async def subscribe_quotes(self, symbols: Sequence[Symbol], on_quote: Callable[[Quote], Awaitable[None]]) -> Any:
        return _NoopSub()

    async def dividend_factors(self, **_: Any) -> tuple[DividendFactor, ...]:
        return ()

    async def calendar(self, *, market: str) -> TradingCalendar:
        raise NotImplementedError

    async def instrument(self, *, symbol: Symbol) -> InstrumentMeta:
        raise NotImplementedError

    async def snapshot(self, *, symbols: Sequence[Symbol]) -> tuple[Quote, ...]:
        raise NotImplementedError

    async def download_history(self, req: DownloadRequest) -> DownloadJob:
        raise NotImplementedError

    async def download_status(self, *, job_id: str) -> DownloadJob:
        raise NotImplementedError

    async def close(self) -> None:
        pass


def _quote(hms: str, px_e4: int, vol: int) -> Quote:
    ms = at_us(DAY, hms) // 1000
    return Quote(
        symbol=SYM, exch_ts_ms=ms, recv_us=ms * 1000, last_e4=px_e4, volume=vol, amount_e4=vol * px_e4,
        source="vendor_a", src_gen=1,
    )  # fmt: skip


@contextlib.asynccontextmanager
async def real_feed(*, days: tuple[str, ...] = (DAY, "20261217"), source: StubSource | None = None) -> Any:
    """A real qp-data DataFeedServer holding one sealed 5m bar of DAY."""
    clock = FakeClock(at_us(DAY, "09:29:00"))
    router = SourceRouter(
        calendar=TradingCalendar(market="CN_A", days=days), clock=clock, allowed_lateness_us=3_000_000
    )
    router.register_source(source or StubSource(), is_external=True, make_active=True)
    server = DataFeedServer(router=router, clock=clock, feed_instance="inst-real", run_id="7:1")
    addr = await server.start(host="127.0.0.1", port=0)
    await server.ingest_quote(_quote("09:31:00", 100_000, 200))
    clock.t = at_us(DAY, "09:35:03")
    await server.seal_due_deadline(clock.t)
    try:
        yield server, addr, clock
    finally:
        await server.stop()


def make_app(addr: str | None) -> tuple[Any, WebRuntime]:
    app = create_app(port=PORT, expected=Expected(env="sim", execution_group="g1", db_id=DB_ID))
    rt: WebRuntime = app.state.runtime
    if addr is not None:
        rt.data_target = lambda: DataTarget(feed_addr=addr, run_id="7:1")  # type: ignore[method-assign]
    return app, rt


async def get(app: Any, query: str, *, headers: list[tuple[str, str]] | None = None, method: str = "GET") -> Reply:
    return await asgi(app, method, f"/api/data/bars?{query}", headers=XQ if headers is None else headers)


def _bar(i: int, *, px: int = 100_000, vol: int = 10, amount: int = 1_000_000) -> Bar:
    start = at_us(DAY, "09:30:00") + i * 300_000_000
    return Bar(
        symbol=SYM, period="5m", bar_start_us=start, bar_end_us=start + 300_000_000, open_e4=px, high_e4=px,
        low_e4=px, close_e4=px, volume=vol, amount_e4=amount, source="vendor_a", src_gen=1, derivation="NATIVE",
    )  # fmt: skip


def ok_batch(*, adjust_mode: str = "NONE", anchor_day: str | None = None, bars: Sequence[Bar] = ()) -> dict[str, Any]:
    batch = build_bar_batch(SYM, "5m", bars or (_bar(0),))
    out = bar_batch_to_dict(batch)
    out.update(adjust_mode=adjust_mode, anchor_day=anchor_day)
    return out


WELCOME = {"feed_instance": "inst-fake", "base_feed_seq": 0, "delivered_upto": 0}
Script = Callable[[str, dict[str, Any]], list[tuple[str, dict[str, Any]]]]


@dataclass
class FakeFeed:
    """Scripted DataFeed peer speaking the frame format of `qp_data.client.protocol`."""

    script: Script
    first: tuple[str, dict[str, Any]] = (
        "welcome",
        {"feed_instance": "inst-fake", "base_feed_seq": 0, "delivered_upto": 0},
    )
    hold: asyncio.Event | None = None
    hellos: list[dict[str, Any]] = field(default_factory=list)
    requests: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    eofs: list[float] = field(default_factory=list)
    addr: str = ""
    _server: asyncio.Server | None = None

    async def __aenter__(self) -> FakeFeed:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.addr = f"127.0.0.1:{self._server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *exc: object) -> None:
        assert self._server is not None
        self._server.close()
        await self._server.wait_closed()

    async def _frames(self, reader: asyncio.StreamReader, dec: DataFrameDecoder) -> Any:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                return None
            frames = dec.feed(chunk)
            if frames:
                return decode_data_body(frames[0])

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        dec = DataFrameDecoder()
        try:
            hello = await self._frames(reader, dec)
            self.hellos.append(hello.p)
            writer.write(encode_data_frame(self.first[0], self.first[1], ts_us=1))
            await writer.drain()
            if self.first[0] == "welcome":
                req = await self._frames(reader, dec)
                if req is not None:
                    self.requests.append((req.t, req.p))
                    if self.hold is not None:
                        await self.hold.wait()
                    frames = self.script(req.t, req.p)
                    if not frames:  # hang up without answering, like a qp-data that just exited
                        self.eofs.append(time.monotonic())
                        return
                    for t, p in frames:
                        writer.write(encode_data_frame(t, p, ts_us=1))
                    await writer.drain()
            while await reader.read(65536):
                pass
            self.eofs.append(time.monotonic())
        except (ConnectionError, OSError):
            self.eofs.append(time.monotonic())
        finally:
            writer.close()


def answer(*frames: tuple[str, dict[str, Any]]) -> Script:
    return lambda t, p: list(frames)


def ok(t: str = "bars_resp", **batch_kw: Any) -> Script:
    def run(req_t: str, p: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        if req_t == "history_req":
            return [("history_resp", {"req_id": p["req_id"], "status": "OK", "bar_batch": ok_batch(**batch_kw)})]
        return [(t, {"req_id": p["req_id"], "status": "OK", "batch": ok_batch(**batch_kw)})]

    return run


def err(code: str, detail: Any = "upstream said no") -> Script:
    return answer(("bars_resp", {"req_id": 1, "status": "ERR", "code": code, "detail": detail}))


def run(coro: Awaitable[Any]) -> Any:
    return asyncio.run(coro)  # type: ignore[arg-type]


BARS_Q = f"symbol={SYM}&period=5m&count=5"


# ------------------------------------------------------------------------------------------------ wire contract


def test_frame_codec_is_byte_equivalent_to_the_qp_data_protocol() -> None:
    payloads = [
        ("hello", {"client_id": "qp-web-inspector", "proto_minor": 1, "expected_instance": None}),
        ("bars_req", {"req_id": 1, "feed_instance": "i", "visible_seq": None, "symbol": SYM, "count": 3, "x": "中"}),
        ("heartbeat", {"feed_instance": "i", "delivered_upto": 2**63 - 1, "server_us": -5, "nested": [[{"a": True}]]}),
    ]
    for t, p in payloads:
        mine = datafeed.encode_frame(t, p, ts_us=123)
        assert mine == encode_data_frame(t, p, ts_us=123)
        env = datafeed.decode_body(mine[4:])
        ref = decode_data_body(mine[4:])
        assert (env.t, env.ts_us, env.p) == (ref.t, ref.ts_us, ref.p)
    for bad in (b'{"v":1,"t":"x","ts_us":1,"p":{"a":1.5}}', b'{"v":1,"t":"x","ts_us":1,"p":{},"p":{}}',
                b'{"v":1,"t":"x\\u0001","ts_us":1,"p":{}}', b'{"v":2,"t":"x","ts_us":1,"p":{}}', b"\xff"):  # fmt: skip
        with pytest.raises(datafeed.DataFeedError) as exc:
            datafeed.decode_body(bad)
        assert exc.value.code == "E_DATA_PROTOCOL"
        with pytest.raises(Exception):  # noqa: B017 - qp_data raises its own WireError
            decode_data_body(bad)


def test_hello_and_requests_match_the_qp_data_client_field_for_field() -> None:
    async def scenario() -> None:
        async with FakeFeed(ok()) as ref, FakeFeed(ok()) as web:
            client = TcpDataClient(client_id="qp-web-inspector", now_us_fn=lambda: 1)
            await client.connect(ref.addr)
            await client.fetch_bars(feed_instance="inst-fake", visible_seq=None, symbol=SYM, period="5m", count=5)
            await client.close()
            await datafeed.query_once(
                web.addr,
                "bars_req",
                {"symbol": SYM, "period": "5m", "count": 5, "require_single_source": False, "adjust_mode": "NONE"},
            )
            assert web.hellos == ref.hellos
            assert web.requests == ref.requests

    run(scenario())


# ------------------------------------------------------------------------------------------------ real qp-data


def test_bars_end_to_end_under_half_a_second_and_no_lingering_inspector() -> None:
    async def scenario() -> None:
        async with real_feed() as (server, addr, _):
            app, _ = make_app(addr)
            t0 = time.monotonic()
            r = await get(app, BARS_Q)
            elapsed = time.monotonic() - t0
            assert r.status == 200, r.body
            assert elapsed < 0.5
            assert r.header("cache-control") == "no-store"
            body = r.json()
            assert body["origin"] == "data" and body["feed_instance"] == "inst-real" and body["run_id"] == "7:1"
            assert body["request"] == {
                "mode": "bars",
                "symbol": SYM,
                "period": "5m",
                "adjust_mode": "NONE",
                "count": "5",
            }
            batch = body["batch"]
            assert batch["adjust_mode"] == "NONE" and batch["anchor_day"] is None
            assert [row["close_e4"] for row in batch["rows"]] == ["100000"]
            assert batch["rows"][0]["final"] is True and batch["rows"][0]["source"] == "vendor_a"
            assert batch["segments"] == [
                {"start_idx": "0", "end_idx": "1", "source": "vendor_a", "derivation": "AGGREGATED"}
            ]
            await asyncio.sleep(0.05)
            assert server._clients == []  # noqa: SLF001 - the server dropped the closed inspector connection
            assert server._next_sub_n == 0  # noqa: SLF001 - no sub_windows_req was ever sent

    run(scenario())


def test_cross_day_read_without_stable_history_maps_to_422_unprovable() -> None:
    async def scenario() -> None:
        async with real_feed(days=(PREV, DAY, "20261217")) as (_, addr, _):
            app, _ = make_app(addr)
            r = await get(app, f"symbol={SYM}&period=5m&count=50")
            assert r.status == 422
            assert r.json()["origin"] == "data" and r.json()["code"] == "E_HISTORY_UNPROVABLE"
            assert "stable_final_history" in r.json()["detail"]

    run(scenario())


def test_stalled_inspector_is_closed_within_2s_while_other_clients_keep_their_feed() -> None:
    tick = 0.2

    async def scenario() -> None:
        gate = asyncio.Event()
        async with real_feed(days=(PREV, DAY, "20261217"), source=StubSource(stable=True, gate=gate)) as (
            server,
            addr,
            clock,
        ):
            reader, writer = await asyncio.open_connection(*addr.split(":"))
            hello = {"client_id": "strat", "proto_minor": 1, "expected_instance": None}
            writer.write(encode_data_frame("hello", hello, ts_us=1))
            await writer.drain()
            dec = DataFrameDecoder()
            while not dec.feed(await reader.read(65536)):
                pass
            sub = {"req_id": 1, "group_id": "g", "symbols": [SYM], "periods": ["5m"]}
            writer.write(encode_data_frame("sub_windows_req", sub, ts_us=1))
            await writer.drain()
            seen: list[tuple[float, str]] = []

            async def strategy() -> None:
                while chunk := await reader.read(65536):
                    seen.extend((time.monotonic(), decode_data_body(b).t) for b in dec.feed(chunk))

            async def ticker() -> None:
                while True:
                    await server.send_heartbeats()
                    await asyncio.sleep(tick)

            tasks = [asyncio.create_task(strategy()), asyncio.create_task(ticker())]
            app, _ = make_app(addr)
            span = f"start_us={at_us(PREV, '09:30:00')}&end_us={at_us(DAY, '10:00:00')}"
            hist = f"mode=history&symbol={SYM}&period=5m&{span}"
            query = asyncio.create_task(get(app, hist))
            await asyncio.sleep(0.5)
            await server.ingest_quote(_quote("09:36:00", 101_000, 300))
            clock.t = at_us(DAY, "09:40:03")
            await server.seal_due_deadline(clock.t)  # a window closes while the inspector is stalled
            t0 = time.monotonic() - 0.5
            r = await query
            closed_after = time.monotonic() - t0
            assert r.status == 503 and r.json()["code"] == "E_DATA_UNAVAILABLE"
            assert closed_after < 2.0 + datafeed.CLOSE_WAIT_S + 0.3
            await asyncio.sleep(tick * 2)
            gate.set()
            await asyncio.sleep(0.1)
            await server.send_heartbeats()
            await asyncio.sleep(0.1)
            assert all(c.client_id != "qp-web-inspector" for c in server._clients)  # noqa: SLF001
            beats = [ts for ts, t in seen if t == "heartbeat"]
            assert len(beats) >= 5 and max(b - a for a, b in zip(beats, beats[1:], strict=False)) <= tick + 2.0
            assert [t for _, t in seen].count("window_close") >= 1, sorted({t for _, t in seen})
            for task in tasks:
                task.cancel()
            writer.close()

    run(scenario())


# ------------------------------------------------------------------------------------------------ scripted feed


def test_heartbeats_before_the_answer_are_skipped_and_the_client_closes_first() -> None:
    hb = ("heartbeat", {"feed_instance": "inst-fake", "delivered_upto": 0, "server_us": 1})

    async def scenario() -> None:
        def script(t: str, p: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
            return [hb, hb, *ok()(t, p)]

        async with FakeFeed(script) as feed:
            app, _ = make_app(feed.addr)
            t0 = time.monotonic()
            r = await get(app, BARS_Q)
            assert r.status == 200 and time.monotonic() - t0 < 0.5
            await until(lambda: len(feed.eofs) == 1)  # we hung up; the fake (like qp-data) never does
            ((t, p),) = feed.requests
            assert (
                t == "bars_req" and p["req_id"] == 1 and p["visible_seq"] is None and p["feed_instance"] == "inst-fake"
            )
            assert feed.hellos[0]["client_id"] == "qp-web-inspector" and feed.hellos[0]["expected_instance"] is None

    run(scenario())


@pytest.mark.parametrize(
    ("first", "script", "status", "code"),
    [
        (("reject", {"code": "E_INSTANCE_MISMATCH", "reason": "x"}), ok(), 503, "E_DATA_UNAVAILABLE"),
        (("heartbeat", {"feed_instance": "i"}), ok(), 502, "E_DATA_PROTOCOL"),
        (
            ("welcome", {"feed_instance": "inst-fake"}),
            answer(("bars_resp", {"req_id": 2, "status": "OK"})),
            502,
            "E_DATA_PROTOCOL",
        ),
        (
            ("welcome", {"feed_instance": "inst-fake"}),
            answer(("history_resp", {"req_id": 1, "status": "OK"})),
            502,
            "E_DATA_PROTOCOL",
        ),
        (
            ("welcome", {"feed_instance": "inst-fake"}),
            answer(("bars_resp", {"req_id": True, "status": "OK"})),
            502,
            "E_DATA_PROTOCOL",
        ),
        (("welcome", {"feed_instance": "inst-fake"}), answer(), 503, "E_DATA_UNAVAILABLE"),
    ],
    ids=["reject", "not-welcome", "req-id-mismatch", "wrong-type", "bool-req-id", "closed-before-answer"],
)
def test_handshake_and_framing_failures(first: Any, script: Script, status: int, code: str) -> None:
    async def scenario() -> None:
        async with FakeFeed(script, first=first) as feed:
            app, _ = make_app(feed.addr)
            t0 = time.monotonic()
            r = await get(app, BARS_Q)
            assert time.monotonic() - t0 < 0.5
            assert (r.status, r.json()["code"], r.json()["origin"]) == (status, code, "web")

    run(scenario())


def test_silent_feed_times_out_in_2s_and_the_connection_is_closed() -> None:
    async def scenario() -> None:
        hold = asyncio.Event()
        async with FakeFeed(ok(), hold=hold) as feed:
            app, _ = make_app(feed.addr)
            t0 = time.monotonic()
            r = await get(app, BARS_Q)
            elapsed = time.monotonic() - t0
            assert r.status == 503 and r.json()["code"] == "E_DATA_UNAVAILABLE"
            assert 1.9 < elapsed < 2.0 + datafeed.CLOSE_WAIT_S + 0.3
            hold.set()
            await until(lambda: len(feed.eofs) == 1)

    run(scenario())


def test_second_concurrent_query_is_refused_with_view_pending() -> None:
    async def scenario() -> None:
        hold = asyncio.Event()
        async with FakeFeed(ok(), hold=hold) as feed:
            app, rt = make_app(feed.addr)
            first = asyncio.create_task(get(app, BARS_Q))
            while not feed.requests:
                await asyncio.sleep(0.01)
            assert rt.inspector.busy
            r2 = await get(app, BARS_Q)
            assert (r2.status, r2.json()["code"], r2.header("retry-after")) == (503, "E_VIEW_PENDING", "1")
            hold.set()
            assert (await first).status == 200
            assert len(feed.hellos) == 1

    run(scenario())


def test_data_query_bucket_allows_a_burst_of_four_then_503() -> None:
    async def scenario() -> None:
        async with FakeFeed(ok()) as feed:
            app, _ = make_app(feed.addr)
            statuses = [(await get(app, BARS_Q)).status for _ in range(4)]
            r = await get(app, BARS_Q)
            assert statuses == [200] * 4
            assert (r.status, r.json()["code"], r.header("retry-after")) == (503, "E_VIEW_PENDING", "1")
            assert len(feed.hellos) == 4

    run(scenario())


@pytest.mark.parametrize(
    ("code", "status", "retry_after"),
    [(code, st, ra) for code, (st, ra) in DATA_ERROR_MAP.items()],
)
def test_every_mapped_qp_data_code(code: str, status: int, retry_after: int | None) -> None:
    async def scenario() -> None:
        async with FakeFeed(err(code, f"why {code}")) as feed:
            app, _ = make_app(feed.addr)
            r = await get(app, BARS_Q)
            assert r.status == status
            assert r.json() == {"origin": "data", "code": code, "detail": f"why {code}"}
            assert r.header("retry-after") == (None if retry_after is None else str(retry_after))

    run(scenario())


def test_mapping_table_is_the_fixed_one() -> None:
    assert {c: v[0] for c, v in DATA_ERROR_MAP.items()} == {
        "E_ADJUST_UNSUPPORTED": 422, "E_HISTORY_UNPROVABLE": 422, "E_UNSUPPORTED": 422, "E_ADJUST_RANGE": 422,
        "E_BAD_REQUEST": 400, "E_HISTORY_CONFLICT": 409, "E_CALENDAR": 503, "E_HISTORY_UNAVAILABLE": 503,
        "E_CAPACITY": 503, "E_HEAVY_LIMIT": 503, "E_NO_SOURCE": 503, "E_UPSTREAM_IO": 503, "E_UPSTREAM_HTTP": 503,
        "E_INSTANCE_MISMATCH": 503, "E_SNAPSHOT_EXPIRED": 503, "E_SNAPSHOT_AHEAD": 503,
    }  # fmt: skip


@pytest.mark.parametrize(
    ("script", "query"),
    [
        (err("E_SOMETHING_NEW"), BARS_Q),
        (answer(("bars_resp", {"req_id": 1, "status": "MAYBE"})), BARS_Q),
        (ok(adjust_mode="FRONT_RATIO", anchor_day=DAY), BARS_Q),  # echo does not match NONE
        (ok(), BARS_Q + "&adjust_mode=FRONT_RATIO"),  # NONE batch answering FRONT_RATIO
        (ok(adjust_mode="FRONT_RATIO"), BARS_Q + "&adjust_mode=FRONT_RATIO"),  # FRONT_RATIO without anchor_day
        (ok(adjust_mode="FRONT_RATIO", anchor_day="2026-12-16"), BARS_Q + "&adjust_mode=FRONT_RATIO"),
        (answer(("bars_resp", {"req_id": 1, "status": "OK", "batch": {"symbol": SYM}})), BARS_Q),
        (answer(("bars_resp", {"req_id": 1, "status": "OK", "batch": None})), BARS_Q),
        (ok(), "symbol=600001.SH&period=5m&count=5"),  # symbol echo differs
        (
            answer(("history_resp", {"req_id": 1, "status": "OK", "bar_batch": None, "tick_batch": {"symbol": SYM}})),
            f"mode=history&symbol={SYM}&period=5m&start_us=1&end_us=2",
        ),
    ],
    ids=[
        "unknown-code",
        "bad-status",
        "echo-front",
        "echo-none",
        "front-no-anchor",
        "anchor-format",
        "bad-batch",
        "no-batch",
        "symbol-echo",
        "tick-batch",
    ],  # fmt: skip
)
def test_response_self_check_rejects_with_502(script: Script, query: str) -> None:
    async def scenario() -> None:
        async with FakeFeed(script) as feed:
            app, _ = make_app(feed.addr)
            r = await get(app, query)
            assert (r.status, r.json()["code"], r.json()["origin"]) == (502, "E_DATA_PROTOCOL", "web")
            assert "rows" not in r.body.decode()

    run(scenario())


def test_front_ratio_history_and_big_integers_leave_as_decimal_strings() -> None:
    bars = (_bar(0, px=BIG, vol=BIG, amount=BIG), _bar(1))

    async def scenario() -> None:
        async with FakeFeed(ok(adjust_mode="FRONT_RATIO", anchor_day=DAY, bars=bars)) as feed:
            app, _ = make_app(feed.addr)
            q = f"mode=history&symbol={SYM}&period=5m&adjust_mode=FRONT_RATIO&start_us=1&end_us=2678400000001"
            r = await get(app, q)
            assert r.status == 200, r.body
            body = json.loads(r.body)
            batch = body["batch"]
            assert batch["adjust_mode"] == "FRONT_RATIO" and batch["anchor_day"] == DAY
            assert batch["rows"][0]["close_e4"] == str(BIG) and batch["rows"][0]["volume"] == str(BIG)
            assert f'"close_e4":"{BIG}"' in r.body.decode()
            assert all(
                isinstance(v, str) for row in batch["rows"] for k, v in row.items() if k.endswith(("_us", "_e4"))
            )
            assert body["request"]["start_us"] == "1" and body["request"]["end_us"] == "2678400000001"
            ((t, p),) = feed.requests
            assert t == "history_req"
            assert p["request"] == {
                "symbols": [SYM], "period": "5m", "start_us": 1, "end_us": 2678400000001, "adjust_mode": "FRONT_RATIO"
            }  # fmt: skip

    run(scenario())


# ------------------------------------------------------------------------------------------------ web-side gates


def test_missing_or_wrong_x_qp_web_header_is_403_and_never_connects() -> None:
    async def scenario() -> None:
        async with FakeFeed(ok()) as feed:
            app, _ = make_app(feed.addr)
            for headers in ([], [("x-qp-web", "0")], [("x-qp-web", "1"), ("x-qp-web", "1")]):
                r = await get(app, BARS_Q, headers=headers)
                assert (r.status, r.json()["code"]) == (403, "E_MISSING_HEADER")
            assert (await get(app, BARS_Q, method="HEAD")).status == 200
            r = await asgi(app, "POST", f"/api/data/bars?{BARS_Q}", body={})
            assert r.status == 404
            assert len(feed.hellos) == 1  # only the HEAD went through

    run(scenario())


@pytest.mark.parametrize(
    ("query", "status", "code", "field_"),
    [
        ("period=5m&symbol=600000.sh", 400, "E_INVALID_PARAMS", "symbol"),
        (f"symbol={SYM}&period=tick", 400, "E_INVALID_PARAMS", "period"),
        (f"symbol={SYM}&period=5m&adjust_mode=FRONT", 422, "E_ADJUST_UNSUPPORTED", "adjust_mode"),
        (f"symbol={SYM}&period=5m&adjust_mode=BACK_RATIO", 422, "E_ADJUST_UNSUPPORTED", "adjust_mode"),
        (f"symbol={SYM}&period=5m&adjust_mode=front_ratio", 400, "E_INVALID_PARAMS", "adjust_mode"),
        (f"symbol={SYM}&period=5m&count=0", 400, "E_INVALID_PARAMS", "count"),
        (f"symbol={SYM}&period=5m&count=501", 400, "E_INVALID_PARAMS", "count"),
        (f"symbol={SYM}&period=5m&count=07", 400, "E_INVALID_PARAMS", "count"),
        (f"symbol={SYM}&period=5m&visible_seq=3", 400, "E_INVALID_PARAMS", "visible_seq"),
        (f"symbol={SYM}&symbol={SYM}&period=5m", 400, "E_INVALID_PARAMS", "symbol"),
        (f"symbol={SYM}&period=5m&mode=windows", 400, "E_INVALID_PARAMS", "mode"),
        (f"mode=history&symbol={SYM}&period=5m&end_us=5", 400, "E_INVALID_PARAMS", "start_us"),
        (f"mode=history&symbol={SYM}&period=5m&start_us=5&end_us=5", 400, "E_INVALID_PARAMS", "end_us"),
        (f"mode=history&symbol={SYM}&period=5m&start_us=-1&end_us=5", 400, "E_INVALID_PARAMS", "start_us"),
        (f"mode=history&symbol={SYM}&period=5m&start_us=0&end_us=2678400000001", 400, "E_INVALID_PARAMS", "end_us"),
        (f"mode=history&symbol={SYM}&period=5m&start_us=0&end_us=9&count=3", 400, "E_INVALID_PARAMS", "count"),
    ],
)
def test_query_whitelist_is_enforced_before_any_connection(query: str, status: int, code: str, field_: str) -> None:
    async def scenario() -> None:
        async with FakeFeed(ok()) as feed:
            app, _ = make_app(feed.addr)
            r = await get(app, query)
            assert r.json() == {"origin": "web", "forwarded": False, "code": code, "field": field_}
            assert r.status == status
            assert feed.hellos == []

    run(scenario())


def test_unreachable_data_plane_is_503_data_unavailable() -> None:
    async def scenario() -> None:
        app, rt = make_app(None)
        r = await get(app, BARS_Q)  # no qp-exec link at all
        assert (r.status, r.json()["code"]) == (503, "E_DATA_UNAVAILABLE")

        rt.link.is_live = lambda: True  # type: ignore[method-assign]
        entry = rt.cache.entries["runtime_info"]
        for data in (
            {"proc_state": "STARTING", "feed_addr": "127.0.0.1:1", "run_id": None},
            {"proc_state": "LIVE", "feed_addr": None, "run_id": None},
        ):
            entry.data = json.dumps({"data": data}).encode()
            r = await get(app, BARS_Q)
            assert (r.status, r.json()["code"]) == (503, "E_DATA_UNAVAILABLE")

        for addr in ("tcp://127.0.0.1:19100", "10.0.0.1:9000", "127.0.0.1:1"):  # not loopback / refused
            entry.data = json.dumps({"data": {"proc_state": "LIVE", "feed_addr": addr, "run_id": "1:1"}}).encode()
            rt.data_bucket.tokens = rt.data_bucket.burst
            r = await get(app, BARS_Q)
            assert (r.status, r.json()["code"]) == (503, "E_DATA_UNAVAILABLE")

    run(scenario())
