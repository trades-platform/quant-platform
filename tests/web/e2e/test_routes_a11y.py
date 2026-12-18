"""E2E Scenario 1 (§5.4): 8-route tour + overlays -> 5 probes 0, axe-core 0 serious/critical."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from playwright.sync_api import Page
from tests.web.e2e.conftest import run_axe_strict, wait_qp_ready
from tests.web.e2e.harness import HarnessServer

ROUTES: tuple[tuple[str, str], ...] = (
    ("/", "运行总览"),
    ("/strategies", "策略列表"),
    ("/strategies/new", "新建策略向导"),
    ("/strategies/alpha_meanrev", "alpha_meanrev"),
    ("/strategies/@new", "new"),
    ("/strategies/alpha_meanrev/deploy", "登记新代次"),
    ("/orders", "订单与队列"),
    ("/accounts", "账户与交易门"),
    ("/accounts/acc_alpha", "acc_alpha"),
    ("/modules", "内部模块"),
    ("/modules/data", "qp-data 内部"),
    ("/modules/data/sources/tickflow_cn", "tickflow_cn"),
    ("/control", "运维控制"),
)
SUMMARY_PANELS: dict[str, str] = {"/modules/data": "data-clock", "/modules/data/sources/tickflow_cn": "source-caps"}


def test_scenario1_eight_route_tour_and_axe(
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, Any, Any]],
) -> None:
    srv = start_harness("healthy", freeze_clock=True)
    page, probes, _ctx = open_probed_page(srv.base_url, viewport=(1440, 900))

    # Load root and verify readiness + zero axe serious/critical violations on every route group
    page.goto(f"{srv.base_url}/", wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")

    for path, expected_heading in ROUTES:
        # This harness serves no DataFeed: the qp-data inspection summary on /modules/data* answers 503
        # E_DATA_UNAVAILABLE by design (the page shows why); only there is that HTTP console message expected.
        summary_panel = SUMMARY_PANELS.get(path)
        if summary_panel is not None:
            probes.allow_http_console_status(503)
        if path != "/":
            page.goto(f"{srv.base_url}{path}", wait_until="domcontentloaded")
            wait_qp_ready(page, settled=False)
        if summary_panel is not None:
            page.wait_for_selector(f'[data-testid="{summary_panel}"][data-state="error"]', timeout=5_000)
            assert "E_DATA_UNAVAILABLE" in page.get_by_test_id(summary_panel).inner_text()
        h1_text = page.locator("h1").first.inner_text()
        if path == "/strategies/@new":
            main_text = page.locator("main").inner_text()
            assert "新建策略向导" not in h1_text, "/strategies/@new must route to strategy detail, not wizard"
            assert "new" in main_text, f"{path}: expected strategy id 'new' in main content"
        else:
            assert expected_heading in h1_text, f"{path}: expected {expected_heading!r} in h1 {h1_text!r}"
        run_axe_strict(page)
        probes.allowed_http_console_statuses.discard(503)

    # Return to / and exercise native <dialog> overlay (TierAResumeDialog) + Esc close + focus return
    page.goto(f"{srv.base_url}/", wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")

    trigger = page.locator('[data-testid="btn-open-resume-preview"]')
    trigger.wait_for(state="visible", timeout=5_000)
    trigger.click()

    dialog = page.locator("dialog.qp-dialog[open]")
    dialog.wait_for(state="visible", timeout=5_000)
    run_axe_strict(page)

    # Tier A initial focus must be on Cancel, never on Confirm; Esc closes modal cleanly
    active_text = page.evaluate("() => document.activeElement?.textContent?.trim() ?? ''")
    assert active_text == "取消", f"Tier A dialog must focus Cancel initially, got {active_text!r}"
    page.keyboard.press("Escape")
    dialog.wait_for(state="detached", timeout=5_000)

    # Exercise any Popover / Menu / Tooltip / NativeSelect present on page
    for sel in ('[popovertarget]', '[aria-haspopup="menu"]', "select"):
        loc = page.locator(sel)
        if loc.count() > 0 and loc.first.is_visible():
            loc.first.focus()

    # Exercise narrow-viewport native <dialog> NavDrawer (<768px)
    page.set_viewport_size({"width": 640, "height": 800})
    drawer_btn = page.locator("button.qp-drawer-btn")
    drawer_btn.wait_for(state="visible", timeout=5_000)
    drawer_btn.click()
    drawer = page.locator('dialog[data-testid="nav-drawer"][open]')
    drawer.wait_for(state="visible", timeout=5_000)
    run_axe_strict(page)
    page.keyboard.press("Escape")
    drawer.wait_for(state="detached", timeout=5_000)

    probes.assert_clean(page)


def test_scenario1_overview_1280_axe_scrollable_region(
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, Any, Any]],
) -> None:
    srv = start_harness("healthy", freeze_clock=True)
    page, probes, _ctx = open_probed_page(srv.base_url, viewport=(1280, 800))
    page.goto(f"{srv.base_url}/", wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")
    run_axe_strict(page)
    probes.assert_clean(page)


def test_resume_dialog_wide_table_stays_keyboard_scrollable(
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, Any, Any]],
) -> None:
    """Wider fonts can make the resume impact table overflow: the scroll region must stay keyboard-reachable."""
    srv = start_harness("healthy", freeze_clock=True)
    page, probes, _ctx = open_probed_page(srv.base_url, viewport=(1440, 900))
    page.goto(f"{srv.base_url}/", wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")
    page.locator('[data-testid="btn-open-resume-preview"]').click()
    page.locator("dialog[open] .qp-table").first.wait_for(state="visible", timeout=5_000)
    widened = page.evaluate(
        "() => [...document.querySelectorAll('dialog[open] .qp-table')].map((t) => {"
        " t.style.minWidth = '3000px'; return t.parentElement.scrollWidth > t.parentElement.clientWidth; })"
    )
    assert widened and all(widened)
    run_axe_strict(page)
    assert page.evaluate("() => document.activeElement?.textContent?.trim() ?? ''") == "取消"
    probes.assert_clean(page)
