"""E2E: a mouse click on a tab never draws the keyboard focus ring; keyboard focus still does.

Radix focuses the trigger from its own mousedown handler; on a fresh page load Chromium matches that scripted focus
with :focus-visible, which used to draw a ring around the clicked label.
"""

from __future__ import annotations

from collections.abc import Callable

from playwright.sync_api import Browser, expect
from tests.web.e2e.conftest import wait_qp_ready
from tests.web.e2e.harness import HarnessServer

OUTLINE = "(el) => getComputedStyle(el).outlineStyle"


def test_clicked_tab_has_no_ring_but_keyboard_focus_does(
    start_harness: Callable[..., HarnessServer], e2e_browser: Browser
) -> None:
    srv = start_harness("healthy", freeze_clock=True)
    ctx = e2e_browser.new_context(viewport={"width": 1440, "height": 900})
    try:
        page = ctx.new_page()
        page.goto(f"{srv.base_url}/strategies/alpha_meanrev", wait_until="domcontentloaded")
        wait_qp_ready(page, expected_transport="stream")
        for name in ("targets", "versions", "targets"):
            tab = page.get_by_test_id(f"strategy-tab-{name}")
            tab.click()
            expect(tab).to_have_attribute("aria-selected", "true")
            expect(tab).to_be_focused()
            assert tab.evaluate(OUTLINE) == "none", name

        page.keyboard.press("ArrowRight")
        focused = page.get_by_test_id("strategy-tab-versions")
        expect(focused).to_have_attribute("aria-selected", "true")
        expect(focused).to_be_focused()
        assert focused.evaluate(OUTLINE) == "solid"
    finally:
        ctx.close()
