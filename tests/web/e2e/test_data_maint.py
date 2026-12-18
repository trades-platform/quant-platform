"""E2E: manual data maintenance from the bound source's page (real qp-data DataFeed for the inspection summary,
the harness qp-exec for the data_maint write), in both themes."""

from __future__ import annotations

import json
import re
import time
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import msgspec
import pytest
from playwright.sync_api import Page
from tests.web.e2e.conftest import ProbeRecorder, run_axe_strict, wait_qp_ready
from tests.web.e2e.harness import HarnessServer
from tests.web.e2e.test_modules_data_bars import SYM, FeedThread

BOUND = "tickflow"  # the SIGNAL source FeedThread registers as active


@pytest.fixture
def feed() -> Iterator[FeedThread]:
    f = FeedThread().start()
    try:
        yield f
    finally:
        f.stop()


def _runtime_data(base: str) -> dict[str, Any]:
    with urllib.request.urlopen(f"{base}/api/views/runtime_info", timeout=5) as resp:  # noqa: S310 - loopback
        data: dict[str, Any] = json.loads(resp.read())["data"]["data"]
        return data


def _serve_feed(srv: HarnessServer, feed: FeedThread) -> None:
    srv.state.feed_addr = feed.addr
    srv.state.feed_instance = "qpd-e2e"
    srv.state.maint_ops = ("PREFETCH", "VERIFY")
    srv.push_upd("runtime_info")
    deadline = time.monotonic() + 5
    while _runtime_data(srv.base_url).get("feed_instance") != "qpd-e2e":
        assert time.monotonic() < deadline, "runtime_info never picked up the DataFeed instance"
        time.sleep(0.05)


def test_manual_verify_on_the_bound_source_dual_theme(
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, ProbeRecorder, Any]],
    feed: FeedThread,
    tmp_path: Path,
) -> None:
    srv = start_harness("healthy", freeze_clock=True)
    _serve_feed(srv, feed)

    for n, theme in enumerate(("warm-paper", "warm-charcoal"), start=1):
        page, probes, _ctx = open_probed_page(
            srv.base_url,
            viewport=(1440, 1000),
            init_script=f"localStorage.setItem('qp.web.theme', '{theme}');",
        )
        # A source that is not the bound SIGNAL source: the whole area is disabled.
        page.goto(f"{srv.base_url}/modules/data/sources/qpd_ref?tab=ops", wait_until="domcontentloaded")
        wait_qp_ready(page, expected_transport="stream")
        block = page.get_by_test_id("data-maint-area-block")
        block.wait_for(state="visible", timeout=5_000)
        assert block.inner_text() == f"只能维护当前绑定的 SIGNAL 源（当前绑定：{BOUND}）"
        assert page.get_by_test_id("data-maint-form").get_by_label("标的").is_disabled()
        run_axe_strict(page)

        page.goto(f"{srv.base_url}/modules/data/sources/{BOUND}?tab=ops", wait_until="domcontentloaded")
        wait_qp_ready(page, expected_transport="stream")
        page.wait_for_selector('[data-testid="data-maint-panel"][data-area="enabled"]', timeout=5_000)
        form = page.get_by_test_id("data-maint-form")
        form.get_by_label("标的").fill(SYM)
        form.get_by_label("周期").select_option("1d")
        form.get_by_label("起始日").fill("2026-12-01")
        form.get_by_label(re.compile("截止日")).fill("2026-12-15")
        page.wait_for_selector(
            '[data-testid="write-data-maint"][data-write-gate="enabled"]', state="attached", timeout=5_000
        )
        page.get_by_test_id("data-maint-panel").screenshot(path=str(tmp_path / f"data-maint-panel-{theme}.png"))
        page.get_by_test_id("write-data-maint").get_by_role("button").click()

        dialog = page.get_by_test_id("confirm-data-maint")
        dialog.wait_for(state="visible", timeout=5_000)
        assert "不发 GAP / SOURCE_CHANGED / feed_changed" in dialog.get_by_test_id("data-maint-impact").inner_text()
        assert dialog.locator('[data-pin="feed_instance"]').inner_text() == "qpd-e2e"
        dialog.screenshot(path=str(tmp_path / f"data-maint-confirm-{theme}.png"))
        run_axe_strict(page)
        dialog.get_by_label(re.compile("原因")).fill("cache-check")
        page.get_by_test_id("confirm-submit").click()
        page.wait_for_selector('[data-testid="confirm-result"][data-outcome="EXECUTED"]', timeout=5_000)
        page.get_by_test_id("confirm-done").click()

        assert len(srv.state.data_maint_writes) == n
        sent = srv.state.data_maint_writes[-1]
        assert (sent.op, sent.source_id, sent.symbol, sent.period, sent.adjust_mode, sent.reason) == (
            ("VERIFY", BOUND, SYM, "1d", "NONE", "cache-check")
        )
        assert (sent.start_day, sent.end_day, sent.feed_instance) == ("20261201", "20261215", "qpd-e2e")
        op_id = f"dm-{n:024x}"
        assert op_id in page.get_by_test_id("data-maint-accepted").inner_text()
        # While it is in flight the single slot refuses a second one, before anything is sent.
        why = page.get_by_test_id("write-data-maint-why")
        why.wait_for(state="visible", timeout=5_000)
        assert f"已有进行中的维护 {op_id}" in why.inner_text()

        # qp-data never ran this operation, so it cannot be attributed to a source; /modules/data lists it.
        page.goto(f"{srv.base_url}/modules/data", wait_until="domcontentloaded")
        wait_qp_ready(page, expected_transport="stream")
        page.wait_for_selector(f'[data-testid="maint-detail-{op_id}"]', timeout=5_000)
        # The inspection summary of the real DataFeed fills the instance, capability, cache and schedule panels.
        for panel in ("data-clock", "data-source-caps", "cache-overview", "schedule"):
            page.wait_for_selector(f'[data-testid="{panel}"][data-state="ready"]', timeout=5_000)
        assert "20261216" in page.get_by_test_id("data-clock").inner_text()
        assert "绑定 SIGNAL" in page.get_by_test_id("data-source-caps").inner_text()
        cache = page.get_by_test_id("cache-overview")
        cache.scroll_into_view_if_needed()
        cache.screenshot(path=str(tmp_path / f"data-cache-overview-{theme}.png"))
        log = page.get_by_test_id("maint-log")
        log.scroll_into_view_if_needed()
        log.screenshot(path=str(tmp_path / f"data-maint-log-{theme}.png"))
        run_axe_strict(page)
        probes.assert_clean(page)
        # One console at a time: qp-web keeps a single inspector connection (a second reader would get 503).
        page.close()

        # qp-exec finishes it (the next theme starts a fresh one).
        ops = srv.state.operations_by_id
        ops[op_id] = msgspec.structs.replace(ops[op_id], state="SUCCEEDED", phase="DATA_RUNNING", reason="VERIFY d=15")
        srv.push_upd("operations")
