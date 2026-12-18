"""E2E: the source page's cache tabs against a real qp-data DataFeed (Live(D) rows with publish_seq; a history series
created by one read-through, its day blocks and its cached rows; the empty staging tab), in both themes."""

from __future__ import annotations

import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Page
from tests.web.e2e.conftest import ProbeRecorder, run_axe_strict, wait_qp_ready
from tests.web.e2e.harness import HarnessServer
from tests.web.e2e.test_data_maint import BOUND, _serve_feed
from tests.web.e2e.test_modules_data_bars import PREV, SYM, FeedThread


@pytest.fixture
def feed() -> Iterator[FeedThread]:
    f = FeedThread().start()
    try:
        yield f
    finally:
        f.stop()


def _read_through(base: str) -> None:
    """One cached-bar query reaching before today loads (and caches) yesterday's history block."""
    req = urllib.request.Request(  # noqa: S310 - loopback
        f"{base}/api/data/bars?symbol={SYM}&period=5m&count=50", headers={"X-QP-Web": "1"}
    )
    with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310 - loopback
        assert resp.status == 200


def test_cache_tabs_against_a_real_feed_dual_theme(
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, ProbeRecorder, Any]],
    feed: FeedThread,
    tmp_path: Path,
) -> None:
    srv = start_harness("healthy", freeze_clock=True)
    _serve_feed(srv, feed)
    _read_through(srv.base_url)
    upstream = feed.server._router.history_service.loader.upstream_calls  # type: ignore[union-attr]  # noqa: SLF001

    for theme in ("warm-paper", "warm-charcoal"):
        page, probes, _ctx = open_probed_page(
            srv.base_url,
            viewport=(1440, 1000),
            init_script=f"localStorage.setItem('qp.web.theme', '{theme}');",
        )
        page.goto(f"{srv.base_url}/modules/data/sources/{BOUND}?tab=live", wait_until="domcontentloaded")
        wait_qp_ready(page, expected_transport="stream")
        page.wait_for_selector('[data-testid="live-series"][data-state="ready"]', timeout=5_000)
        page.get_by_test_id(f"live-open-{SYM}-5m").click()
        page.wait_for_selector('[data-testid="cached-rows"][data-state="ready"]', timeout=5_000)
        rows = page.get_by_test_id("cached-rows")
        assert "publish_seq" in rows.inner_text()
        assert "9,007,199,254,740,993" in rows.inner_text() or "900,719,925,474.0993" in rows.inner_text()
        run_axe_strict(page)

        page.goto(f"{srv.base_url}/modules/data/sources/{BOUND}?tab=history", wait_until="domcontentloaded")
        wait_qp_ready(page, expected_transport="stream")
        page.wait_for_selector('[data-testid="history-series"][data-state="ready"]', timeout=5_000)
        page.get_by_test_id(f"history-open-{SYM}-5m-NONE").click()
        page.wait_for_selector('[data-testid="series-panel"][data-state="ready"]', timeout=5_000)
        page.get_by_test_id(f"block-rows-{PREV}").click()
        page.wait_for_selector('[data-testid="cached-rows"][data-state="ready"]', timeout=5_000)
        assert "CACHED" in page.get_by_test_id("cached-rows").inner_text()
        page.get_by_test_id("series-panel").screenshot(path=str(tmp_path / f"series-panel-{theme}.png"))
        run_axe_strict(page)

        # Reload the deep link: the same series and day reopen without any click.
        page.reload(wait_until="domcontentloaded")
        wait_qp_ready(page, expected_transport="stream")
        page.wait_for_selector('[data-testid="cached-rows"][data-state="ready"]', timeout=5_000)

        page.goto(f"{srv.base_url}/modules/data/sources/{BOUND}?tab=staging", wait_until="domcontentloaded")
        wait_qp_ready(page, expected_transport="stream")
        page.wait_for_selector('[data-testid="staging-blocks"][data-state="empty"]', timeout=5_000)
        page.wait_for_selector('[data-testid="prefix-series"][data-state="empty"]', timeout=5_000)
        run_axe_strict(page)
        probes.assert_clean(page)
        page.close()

    # Inspection never read through to the upstream source.
    assert feed.server._router.history_service.loader.upstream_calls == upstream  # type: ignore[union-attr]  # noqa: SLF001
