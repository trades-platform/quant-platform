"""qp-data end to end: TickFlow klines -> loader -> history layer -> unified read path -> TCP client."""

from __future__ import annotations

import asyncio
import http.server
import json
import threading
from collections.abc import Iterator, Mapping
from typing import Any

import pytest

from qp_contracts.ids import Symbol
from qp_contracts.model.market import BarBatch, HistoryRequest, Quote, TradingCalendar
from qp_contracts.rules import at_us, bar_windows
from qp_data.client import TcpDataClient
from qp_data.service import DataFeedServer, SourceRouter
from qp_data.sources import TickFlowConfig, TickFlowSource

P = "20261215"
D = "20261216"
SYM: Symbol = "510880.SH"
CAL = TradingCalendar(market="CN_A", days=("20261214", P, D, "20261217"))
P_FORWARD = {"60m": ["3.1", "3.2", "3.3", "3.4"]}
P_NONE = {"60m": ["3.2", "3.3", "3.4", "3.5"]}


class FakeClock:
    def __init__(self, now_us: int) -> None:
        self.t = now_us

    def now_us(self) -> int:
        return self.t


def _klines(period: str, closes: list[str], day: str) -> dict[str, Any]:
    starts = [s // 1000 for s, _ in bar_windows(day, period)][: len(closes)]
    return {
        "data": {
            "timestamp": starts,
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": [1000] * len(closes),
            "amount": ["3300.0"] * len(closes),
        }
    }


class KlineTransport:
    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []

    async def get_json(self, path: str, params: Mapping[str, str]) -> dict[str, Any]:
        assert path == "v1/klines"
        self.calls.append(dict(params))
        table = P_FORWARD if params["adjust"] == "forward" else P_NONE
        return _klines(params["period"], table.get(params["period"], []), P)


def test_tcp_front_ratio_reads_stitch_history_and_live_day_on_d_basis() -> None:
    clock = FakeClock(at_us(D, "09:00:00"))
    transport = KlineTransport()
    source = TickFlowSource(
        TickFlowConfig(source_id="tickflow", stable_final_history=True), transport=transport, now_us_fn=clock.now_us
    )
    router = SourceRouter(calendar=CAL, clock=clock)
    router.register_source(source, make_active=True)
    server = DataFeedServer(router=router, clock=clock, feed_instance="inst-stitch")
    client = TcpDataClient(client_id="strat_stitch", now_us_fn=clock.now_us)

    def quote(hms: str, px: int, vol: int) -> Quote:
        ms = at_us(D, hms) // 1000
        return Quote(
            symbol=SYM,
            exch_ts_ms=ms,
            recv_us=ms * 1000,
            last_e4=px,
            volume=vol,
            amount_e4=vol * px,
            prev_close_e4=34_000,  # equals the FRONT_RATIO close of P: the anchor is D
            source="tickflow",
            src_gen=1,
        )

    async def scenario() -> None:
        addr = await server.start(host="127.0.0.1", port=0)
        await client.connect(addr, expected_instance="inst-stitch")
        try:
            await router.subscribe_signal_quotes([SYM])
            await server.ingest_quote(quote("09:30:10", 33_500, 100))
            await server.ingest_quote(quote("10:10:00", 33_800, 400))
            clock.t = at_us(D, "10:30:03")
            await server.seal_due_deadline(clock.t)
            await server.send_heartbeats()
            await asyncio.sleep(0.05)

            snap = client.snapshot()
            fr = await snap.bars(
                symbol=SYM, period="60m", count=5, adjust_mode="FRONT_RATIO", require_single_source=True
            )
            none = await snap.bars(symbol=SYM, period="60m", count=5)
            assert fr.adjust_mode == "FRONT_RATIO" and fr.anchor_day == D
            assert none.adjust_mode == "NONE" and none.anchor_day is None
            assert fr.columns["close_e4"] == (31_000, 32_000, 33_000, 34_000, 33_800)
            assert none.columns["close_e4"] == (32_000, 33_000, 34_000, 35_000, 33_800)
            assert fr.columns["bar_start_us"] == none.columns["bar_start_us"]
            assert {c["adjust"] for c in transport.calls} == {"forward", "none"}

            hist = await snap.history(
                HistoryRequest(
                    symbols=(SYM,),
                    period="120m",
                    start_us=at_us(P, "09:30:00"),
                    end_us=at_us(D, "15:00:00"),
                    adjust_mode="FRONT_RATIO",
                )
            )
            assert isinstance(hist, BarBatch) and hist.anchor_day == D
            assert hist.columns["close_e4"][:2] == (32_000, 34_000)
            assert all(c["period"] != "120m" for c in transport.calls)
        finally:
            await client.close()
            await server.stop()

    asyncio.run(scenario())


class _Handler(http.server.BaseHTTPRequestHandler):
    seen: list[tuple[str, str | None]] = []

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        _Handler.seen.append((self.path, self.headers.get("x-api-key")))
        body = json.dumps(
            {
                "data": {
                    "timestamp": [at_us(P, "09:30:00") // 1000],
                    "open": [3.43],
                    "high": [3.4567],
                    "low": [3.41],
                    "close": [3.43],
                    "volume": [1200],
                    "amount": [4116.0],
                }
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - http.server API
        return None


@pytest.fixture
def kline_server() -> Iterator[str]:
    httpd = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_stdlib_transport_sends_api_key_and_converts_json_floats_exactly(kline_server: str) -> None:
    _Handler.seen.clear()
    source = TickFlowSource(
        TickFlowConfig(base_url=kline_server), token_provider=lambda: "k-test", now_us_fn=lambda: at_us(D, "09:00:00")
    )

    async def scenario() -> BarBatch:
        out = await source.history(
            HistoryRequest(symbols=(SYM,), period="5m", start_us=at_us(P, "00:00:00"), end_us=at_us(D, "00:00:00"))
        )
        assert isinstance(out, BarBatch)
        return out

    batch = asyncio.run(scenario())
    assert batch.columns["high_e4"] == (34_567,) and batch.columns["amount_e4"] == (41_160_000,)
    path, key = _Handler.seen[0]
    assert key == "k-test" and path.startswith("/v1/klines?")
    assert "adjust=none" in path and f"start_time={at_us(P, '00:00:00') // 1000}" in path
