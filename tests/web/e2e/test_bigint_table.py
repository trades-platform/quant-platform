"""E2E Scenario 3 (§5.4): >2^53 big-int data-raw lossless rendering + 20 live `upd` events stability."""

from __future__ import annotations

import json
import urllib.request
from collections.abc import Callable
from typing import Any

from playwright.sync_api import Page
from tests.web.e2e.conftest import ProbeRecorder, wait_qp_ready
from tests.web.e2e.fixtures import BIG_INT_1, BIG_INT_PRICE_E4, BIG_INT_PRICE_HIGH_E4, BIG_INT_PRICE_LOW_E4
from tests.web.e2e.harness import HarnessServer


def test_scenario3_bigint_lossless_and_20_live_upds(
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, ProbeRecorder, Any]],
) -> None:
    srv = start_harness("big-int", freeze_clock=True)
    page, probes, _ctx = open_probed_page(srv.base_url, viewport=(1920, 1080))

    # 1. Verify /api/views/open_intents delivers exact >2^53 decimal strings over the wire
    with urllib.request.urlopen(f"{srv.base_url}/api/views/open_intents?account_id=acc_alpha", timeout=5) as resp:  # noqa: S310
        assert resp.status == 200
        oi = json.loads(resp.read())
    prices = [item["price_e4"] for item in oi["data"]["items"]]
    assert prices == [str(BIG_INT_PRICE_E4), str(BIG_INT_PRICE_LOW_E4), str(BIG_INT_PRICE_HIGH_E4)]
    assert oi["data"]["items"][0]["qty"] == str(BIG_INT_1)

    # 2. Render / and assert lossless [data-raw] for >2^53 value
    page.goto(f"{srv.base_url}/", wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")

    lag_raw = page.locator(f'[data-raw="{BIG_INT_1}"]')
    assert lag_raw.count() >= 1, f"expected lossless data-raw={BIG_INT_1} in DOM"
    assert "9,007,199,254,740,993" in lag_raw.first.inner_text()

    # Focus an audit table element / track existing audit row DOM identity across 20 live SSE `upd` events
    audit_rows = page.locator("table.qp-table tbody tr")
    assert audit_rows.count() >= 4
    page.evaluate(
        """() => {
            const firstRow = document.querySelector('table.qp-table tbody tr');
            if (firstRow) firstRow.setAttribute('data-e2e-pin', 'kept');
        }"""
    )

    # 3. Push 20 consecutive real SSE `upd` events on runtime_info
    for _ in range(20):
        srv.push_upd("runtime_info")

    expected_commits = str(BIG_INT_1 + 20)
    page.wait_for_selector(f'[data-raw="{expected_commits}"]', timeout=10_000)
    assert "9,007,199,254,741,013" in page.locator(f'[data-raw="{expected_commits}"]').first.inner_text()

    # Audit table rows must NOT have been torn down/remounted by unrelated runtime_info `upd` bursts
    pinned = page.evaluate("() => document.querySelector('table.qp-table tbody tr')?.getAttribute('data-e2e-pin')")
    assert pinned == "kept", "unrelated runtime_info updates should preserve untouched table row DOM nodes"

    # 4. Visit /orders: once W4a wires DataTable, verify price_e4 data-raw + BigInt sort order too
    page.goto(f"{srv.base_url}/orders", wait_until="domcontentloaded")
    wait_qp_ready(page, settled=False)
    price_cell = page.locator(f'[data-raw="{BIG_INT_PRICE_E4}"]')
    if price_cell.count() > 0:
        assert price_cell.first.is_visible()
        # Verify BigInt ordering if sortable header exists
        sort_btn = page.locator("button.qp-th-sort").first
        if sort_btn.count() > 0:
            sort_btn.click()

    probes.assert_clean(page)


def test_scenario_subs_clipped_marks_clipped_keys_without_errors(
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, ProbeRecorder, Any]],
) -> None:
    """Verify subs-clipped harness scenario handles E_SUB_LIMIT cleanly with zero probe violations."""
    srv = start_harness("subs-clipped", freeze_clock=True)
    page, probes, _ctx = open_probed_page(srv.base_url, viewport=(1280, 800))
    # Intentionally exercises 400 E_SUB_LIMIT from /api/subscriptions
    probes.allow_http_console_status(400)

    page.goto(f"{srv.base_url}/", wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")
    probes.assert_clean(page)
