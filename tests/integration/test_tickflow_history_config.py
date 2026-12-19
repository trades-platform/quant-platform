"""`[data.tickflow]` history end to end: qp.toml -> `qp data` source registration -> TCP client reads.

The TickFlow adapter is built exactly as `qp data run` builds it and talks to a loopback kline server over HTTP.
"""

from __future__ import annotations

import asyncio
import http.server
import json
import threading
import urllib.parse
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from qp_cli.commands.data import _register_sources
from qp_cli.config import load_config
from qp_contracts.ids import Symbol
from qp_contracts.model.market import BarBatch, HistoryRequest, Quote, TradingCalendar
from qp_contracts.rules import at_us, bar_windows
from qp_data.client import TcpDataClient
from qp_data.client.errors import DataClientError
from qp_data.service import DataFeedServer, SourceRouter

# Days well in the past so the adapter (wall clock) always treats P as finalised.
P = "20260408"
D = "20260409"
SYM: Symbol = "510880.SH"
CAL = TradingCalendar(market="CN_A", days=("20260407", P, D, "20260410"))
CLOSES = {"forward": ["3.1", "3.2", "3.3", "3.4"], "none": ["3.2", "3.3", "3.4", "3.5"]}

QP_TOML = """
[platform]
env = "sim"
execution_group = "g1"
home = "."
trading_day = "{day}"

[exec]
db = "data/exec.db"
broker_id = "sim"
gateway_id = "gw1"
identity = "qpx-g1"
monitor_identity = "qpm-g1"
ctl_port = 0

[[exec.accounts]]
account_id = "a1"
account_type = "STOCK"
entity_id = "E1"
capital_cap_e4 = 5000000000

[data]
source = "tickflow"
calendar = {calendar}
symbols = ["{sym}"]

[data.tickflow]
base_url = "{base_url}"
token = "secret://data/tickflow_token"
{extra}
"""


class _Handler(http.server.BaseHTTPRequestHandler):
    calls: list[dict[str, str]] = []
    quote_polls: list[dict[str, str]] = []

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        url = urllib.parse.urlsplit(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        if url.path == "/v1/quotes":
            # The subscribed source polls quotes on its own; an empty answer keeps the bars below deterministic.
            _Handler.quote_polls.append(q)
            body = json.dumps({"data": []}).encode()
        else:
            _Handler.calls.append(q)
            closes = CLOSES[q["adjust"]] if q["period"] == "60m" else []
            starts = [s // 1000 for s, _ in bar_windows(P, q["period"])][: len(closes)]
            body = json.dumps(
                {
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
    _Handler.calls.clear()
    _Handler.quote_polls.clear()
    httpd = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()


class _Token:
    def reveal(self) -> str:
        return "k-test"


class _Resolver:
    def resolve(self, ref: str) -> _Token:
        return _Token()


class FakeClock:
    def __init__(self, now_us: int) -> None:
        self.t = now_us

    def now_us(self) -> int:
        return self.t


def _quote(hms: str, px: int, vol: int) -> Quote:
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


def _code(exc: BaseException) -> str | None:
    return getattr(exc, "code", None)


async def _read_all(snap: Any) -> dict[str, Any]:
    """Run each read independently and collect either the batch or the error code."""
    hist = {"start_us": at_us(P, "09:30:00"), "end_us": at_us(D, "15:00:00")}
    reads = {
        "bars_none": snap.bars(symbol=SYM, period="60m", count=5),
        "bars_front": snap.bars(symbol=SYM, period="60m", count=5, adjust_mode="FRONT_RATIO"),
        "hist_none": snap.history(HistoryRequest(symbols=(SYM,), period="60m", **hist)),
        "hist_front": snap.history(HistoryRequest(symbols=(SYM,), period="120m", adjust_mode="FRONT_RATIO", **hist)),
    }
    out: dict[str, Any] = {}
    for name, aw in reads.items():
        try:
            out[name] = await aw
        except DataClientError as exc:
            out[name] = _code(exc)
    return out


def _run(tmp_path: Path, base_url: str, extra: str) -> tuple[dict[str, Any], SourceRouter]:
    path = tmp_path / "qp.toml"
    path.write_text(
        QP_TOML.format(day=D, calendar=json.dumps(list(CAL.days)), sym=SYM, base_url=base_url, extra=extra),
        encoding="utf-8",
    )
    cfg = load_config(path)
    clock = FakeClock(at_us(D, "09:00:00"))
    router = SourceRouter(calendar=CAL, clock=clock)
    assert _register_sources(cfg, router, _Resolver())  # type: ignore[arg-type]
    server = DataFeedServer(router=router, clock=clock, feed_instance="inst-tf-cfg")
    client = TcpDataClient(client_id="strat_tf_cfg", now_us_fn=clock.now_us)

    async def scenario() -> dict[str, Any]:
        addr = await server.start(host="127.0.0.1", port=0)
        await client.connect(addr, expected_instance="inst-tf-cfg")
        try:
            await router.subscribe_signal_quotes([SYM])
            await server.ingest_quote(_quote("09:30:10", 33_500, 100))
            await server.ingest_quote(_quote("10:10:00", 33_800, 400))
            clock.t = at_us(D, "10:30:03")
            await server.seal_due_deadline(clock.t)
            await server.send_heartbeats()
            await asyncio.sleep(0.05)
            return await _read_all(client.snapshot())
        finally:
            await client.close()
            await server.stop()
            await router.close()

    return asyncio.run(scenario()), router


def test_default_config_serves_cross_day_bars_and_history(tmp_path: Path, kline_server: str) -> None:
    out, router = _run(tmp_path, kline_server, "")
    none, fr = out["bars_none"], out["bars_front"]
    assert isinstance(none, BarBatch) and none.adjust_mode == "NONE" and none.anchor_day is None
    assert none.columns["close_e4"] == (32_000, 33_000, 34_000, 35_000, 33_800)
    # FRONT_RATIO opens together with NONE when adjust_modes is not narrowed.
    assert isinstance(fr, BarBatch) and fr.adjust_mode == "FRONT_RATIO" and fr.anchor_day == D
    assert fr.columns["close_e4"] == (31_000, 32_000, 33_000, 34_000, 33_800)
    hist_none, hist_front = out["hist_none"], out["hist_front"]
    assert isinstance(hist_none, BarBatch) and hist_none.columns["close_e4"][:4] == (32_000, 33_000, 34_000, 35_000)
    assert isinstance(hist_front, BarBatch) and hist_front.anchor_day == D
    assert hist_front.columns["close_e4"][:2] == (32_000, 34_000)
    assert {c["adjust"] for c in _Handler.calls} == {"none", "forward"}
    # Subscribing started the background quote poll for the configured symbols (stopped by router.close()).
    assert _Handler.quote_polls and _Handler.quote_polls[0] == {"symbols": SYM}
    assert router.get_registration("tickflow").role == "SIGNAL"
    src = router.signal_source()
    assert src is not None and src[1].caps().roles == frozenset({"SIGNAL"})


def test_adjust_modes_none_only_rejects_front_ratio(tmp_path: Path, kline_server: str) -> None:
    out, _ = _run(tmp_path, kline_server, 'adjust_modes = ["NONE"]')
    assert isinstance(out["bars_none"], BarBatch) and isinstance(out["hist_none"], BarBatch)
    assert out["bars_front"] == "E_ADJUST_UNSUPPORTED" and out["hist_front"] == "E_ADJUST_UNSUPPORTED"
    assert {c["adjust"] for c in _Handler.calls} == {"none"}


def test_leftover_retired_key_does_not_close_history(tmp_path: Path, kline_server: str) -> None:
    out, _ = _run(tmp_path, kline_server, "stable_final_history = false")
    assert all(isinstance(out[name], BarBatch) for name in ("bars_none", "bars_front", "hist_none", "hist_front"))


def test_qp_data_run_polls_quotes_for_the_configured_symbols_and_stops_cleanly(
    tmp_path: Path, kline_server: str
) -> None:
    from qp_cli import exitcodes
    from qp_cli.commands.data import run_data
    from qp_data.service.stdio_health import ReadyFrame, StdioFrameDecoder

    path = tmp_path / "qp.toml"
    path.write_text(
        QP_TOML.format(day=D, calendar=json.dumps(list(CAL.days)), sym=SYM, base_url=kline_server, extra=""),
        encoding="utf-8",
    )
    cfg = load_config(path)
    out = bytearray()

    async def main() -> tuple[int, set[asyncio.Task[Any]]]:
        stop = asyncio.Event()
        task = asyncio.ensure_future(run_data(cfg, resolver=_Resolver(), write_fn=out.extend, stop=stop, tick_s=0.05))  # type: ignore[arg-type]
        for _ in range(200):
            if _Handler.quote_polls:
                break
            await asyncio.sleep(0.02)
        stop.set()
        rc = await asyncio.wait_for(task, 10)
        return rc, {t for t in asyncio.all_tasks() if t is not asyncio.current_task()}

    rc, leftover = asyncio.run(main())
    assert rc == exitcodes.OK and leftover == set()
    assert any(isinstance(f, ReadyFrame) for f in StdioFrameDecoder().feed(bytes(out)))
    assert _Handler.quote_polls and _Handler.quote_polls[0] == {"symbols": SYM}
