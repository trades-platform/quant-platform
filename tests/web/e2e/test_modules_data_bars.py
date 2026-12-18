"""E2E: the read-only cached-bar view on /modules/data (its home; /modules only links to it) against a real qp-data
DataFeed server, in both themes."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Page
from tests.web.e2e.conftest import ProbeRecorder, run_axe_strict, wait_qp_ready
from tests.web.e2e.harness import HarnessServer

from qp_contracts.model.caps import DataCaps
from qp_contracts.model.market import BarBatch, HistoryRequest, Quote, TickBatch, TradingCalendar
from qp_contracts.rules import at_us
from qp_data.service import DataFeedServer, SourceRouter
from qp_data.store import build_bar_batch

PREV, DAY, NEXT = "20261215", "20261216", "20261217"
SYM = "600519.SH"
BIG_PX = 2**53 + 1  # 9,007,199,254,740,993: only exact if it never becomes a JS number


class _Sub:
    def close(self) -> None:
        pass


class _Source:
    """SIGNAL source with native 5m bars and an empty upstream history."""

    def caps(self) -> DataCaps:
        return DataCaps(
            source_id="tickflow",
            roles=frozenset({"SIGNAL"}),
            heavy_gate=False,
            max_symbols_per_call=500,
            native_bar_periods=frozenset({"5m"}),
        )

    async def history(self, req: HistoryRequest) -> BarBatch | TickBatch:
        return build_bar_batch(req.symbols[0], req.period, ())

    async def subscribe_quotes(self, symbols: Sequence[str], on_quote: Callable[[Quote], Awaitable[None]]) -> _Sub:
        return _Sub()

    async def close(self) -> None:
        pass


class _Clock:
    def __init__(self, t: int) -> None:
        self.t = t

    def now_us(self) -> int:
        return self.t


class FeedThread:
    """A real DataFeedServer on its own loop/thread holding one sealed 5m bar priced above 2**53."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.addr = ""
        self.server: DataFeedServer | None = None
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="qp-e2e-datafeed")

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._start())
        self._ready.set()
        self.loop.run_forever()

    async def _start(self) -> None:
        clock = _Clock(at_us(DAY, "09:29:00"))
        cal = TradingCalendar(market="CN_A", days=(PREV, DAY, NEXT))
        router = SourceRouter(calendar=cal, clock=clock, allowed_lateness_us=3_000_000)
        router.register_source(_Source(), is_external=True, make_active=True)  # type: ignore[arg-type]
        self.server = DataFeedServer(router=router, clock=clock, feed_instance="qpd-e2e", run_id="105:10")
        self.addr = await self.server.start(host="127.0.0.1", port=0)
        ms = at_us(DAY, "09:31:00") // 1000
        quote = Quote(
            symbol=SYM, exch_ts_ms=ms, recv_us=ms * 1000, last_e4=BIG_PX, volume=1, amount_e4=BIG_PX,
            source="tickflow", src_gen=1,
        )  # fmt: skip
        await self.server.ingest_quote(quote)
        clock.t = at_us(DAY, "09:35:03")
        await self.server.seal_due_deadline(clock.t)

    def start(self) -> FeedThread:
        self._thread.start()
        assert self._ready.wait(5)
        return self

    def client_ids(self) -> list[str]:
        assert self.server is not None
        server = self.server

        async def ids() -> list[str]:
            return [c.client_id for c in server._clients]  # noqa: SLF001

        return asyncio.run_coroutine_threadsafe(ids(), self.loop).result(5)

    def stop(self) -> None:
        if self.server is not None:
            asyncio.run_coroutine_threadsafe(self.server.stop(), self.loop).result(5)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(5)
        self.loop.close()


@pytest.fixture
def feed() -> Iterator[FeedThread]:
    f = FeedThread().start()
    try:
        yield f
    finally:
        f.stop()


def _runtime_feed_addr(base: str) -> str | None:
    with urllib.request.urlopen(f"{base}/api/views/runtime_info", timeout=5) as resp:  # noqa: S310 - loopback
        return json.loads(resp.read())["data"]["data"]["feed_addr"]


def _query(page: Page, count: str) -> None:
    form = page.get_by_test_id("data-bars-form")
    form.get_by_label("标的").fill(SYM)
    form.get_by_label("条数（1–500）").fill(count)
    page.get_by_test_id("data-bars-submit").click()


def test_modules_cached_bar_view_dual_theme(
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, ProbeRecorder, Any]],
    feed: FeedThread,
    tmp_path: Path,
) -> None:
    srv = start_harness("healthy", freeze_clock=True)
    srv.state.feed_addr = feed.addr
    srv.push_upd("runtime_info")
    deadline = time.monotonic() + 5
    while _runtime_feed_addr(srv.base_url) != feed.addr:
        assert time.monotonic() < deadline, "runtime_info never picked up the feed address"
        time.sleep(0.05)

    # The route refuses requests without X-QP-Web, so a cross-site page cannot drive it.
    req = urllib.request.Request(f"{srv.base_url}/api/data/bars?symbol={SYM}&period=5m&count=1")  # noqa: S310
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=5)  # noqa: S310 - loopback
    assert exc.value.code == 403 and json.loads(exc.value.read())["code"] == "E_MISSING_HEADER"

    for theme in ("warm-paper", "warm-charcoal"):
        page, probes, _ctx = open_probed_page(
            srv.base_url,
            viewport=(1440, 1000),
            init_script=f"localStorage.setItem('qp.web.theme', '{theme}');",
        )
        page.goto(f"{srv.base_url}/modules", wait_until="domcontentloaded")
        wait_qp_ready(page, expected_transport="stream")
        assert page.get_by_test_id("data-bar-explorer").count() == 0
        page.get_by_test_id("link-data-explorer").click()
        page.wait_for_url(f"{srv.base_url}/modules/data")
        wait_qp_ready(page, expected_transport="stream", settled=False)
        assert page.locator("html").get_attribute("data-theme") == theme
        result = page.get_by_test_id("data-bars-result")
        assert result.get_attribute("data-phase") == "idle"

        _query(page, "1")
        page.wait_for_selector('[data-testid="data-bars-result"][data-phase="ok"]', timeout=5_000)
        cell = result.locator(f'[data-raw="{BIG_PX}"]')
        assert cell.count() >= 4  # open/high/low/close
        assert "900,719,925,474.0993" in cell.first.inner_text()  # exact e4 scaling of 2**53 + 1
        meta = page.get_by_test_id("data-bars-meta")
        assert meta.locator('[data-key="adjust_mode"] code').inner_text() == "NONE"
        assert meta.locator('[data-key="feed_instance"] code').inner_text() == "qpd-e2e"
        assert meta.locator('[data-key="行数"] code').inner_text() == "1"
        section = page.get_by_test_id("data-bar-explorer")
        section.scroll_into_view_if_needed()
        section.screenshot(path=str(tmp_path / f"data-bars-{theme}.png"))
        assert (tmp_path / f"data-bars-{theme}.png").stat().st_size > 5_000
        run_axe_strict(page)

        # Reaches before today: served from the (empty) upstream history plus today's sealed bar.
        with page.expect_response(lambda r: "/api/data/bars" in r.url and "count=50" in r.url) as reply:
            _query(page, "50")
        assert reply.value.status == 200
        page.wait_for_selector('[data-testid="data-bars-result"][data-phase="ok"]', timeout=5_000)
        assert meta.locator('[data-key="行数"] code').inner_text() == "1"
        run_axe_strict(page)
        probes.assert_clean(page)

    time.sleep(0.1)
    assert "qp-web-inspector" not in feed.client_ids()
