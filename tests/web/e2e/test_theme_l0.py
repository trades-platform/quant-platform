"""E2E Scenario 2 (§5.4, §3.5.1): dual theme isolation, no OS follow, no first-paint flash, L0 pixel distance."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from playwright.sync_api import Browser, Page
from tests.web.e2e.conftest import ProbeRecorder, wait_qp_ready
from tests.web.e2e.harness import HarnessServer
from tests.web.e2e.screens_helper import (
    L0_CANVAS_RGB,
    STABLE_CONTEXT_KWARGS,
    sample_png_rgb,
    verify_l0_isolation_pixels,
    wait_settled_for_screenshot,
)

L0_REF_HTML = Path(__file__).resolve().with_name("l0_reference.html")


def test_scenario2_theme_never_follows_os_dark_and_persists_before_first_paint(
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, ProbeRecorder, Any]],
) -> None:
    srv = start_harness("healthy", freeze_clock=True)
    # Emulate OS prefers-color-scheme: dark on first visit
    page, probes, _ctx = open_probed_page(srv.base_url, viewport=(1280, 800), color_scheme="dark")

    page.goto(f"{srv.base_url}/", wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")

    # First visit under OS dark MUST stay warm-paper (never follows prefers-color-scheme)
    assert page.locator("html").get_attribute("data-theme") == "warm-paper"

    # 4px top identification bar & QP square seal are present
    strip_w = page.evaluate("() => getComputedStyle(document.body).borderTopWidth")
    assert strip_w == "4px", f"expected 4px top strip, got {strip_w!r}"
    seal = page.locator(".qp-boot-seal").first
    assert seal.is_visible() and seal.inner_text().strip() == "QP"

    # Switch to warm-charcoal via TopBar toggle
    page.get_by_role("button", name="暖炭").click()
    assert page.locator("html").get_attribute("data-theme") == "warm-charcoal"
    assert page.evaluate("() => localStorage.getItem('qp.web.theme')") == "warm-charcoal"

    # Instrument early DOM observation before module execution on reload
    page.add_init_script(
        "window.__qpThemesSeen = [];"
        "const mo = new MutationObserver(() => {"
        "  window.__qpThemesSeen.push(document.documentElement.getAttribute('data-theme'));"
        "});"
        "document.addEventListener('readystatechange', () => {"
        "  if (document.documentElement) {"
        "    window.__qpThemesSeen.push(document.documentElement.getAttribute('data-theme'));"
        "  }"
        "});"
    )
    page.reload(wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")

    assert page.locator("html").get_attribute("data-theme") == "warm-charcoal"
    seen: list[str | None] = page.evaluate("() => window.__qpThemesSeen")
    # Every read after theme-init.js runs (readystatechange interactive/complete) is warm-charcoal (no warm-paper flash)
    non_null = [t for t in seen if t is not None]
    assert non_null and all(t == "warm-charcoal" for t in non_null), f"unexpected theme flash: {seen}"

    strip_w_dark = page.evaluate("() => getComputedStyle(document.body).borderTopWidth")
    assert strip_w_dark == "4px"
    assert page.locator(".qp-boot-seal").first.is_visible()
    probes.assert_clean(page)


def test_scenario2_l0_reference_pixel_isolation(
    tmp_path: Path,
    e2e_browser: Browser,
    start_harness: Callable[..., HarnessServer],
) -> None:
    """Verify §3.5.1 pixel warmth (R-B >= 6), L0 RGB distance >= 25, and 4px --strip color on both themes."""
    assert L0_REF_HTML.is_file(), "l0_reference.html must exist"

    # 1. Verify l0_reference.html itself renders exact #0D1117 canvas
    l0_ctx = e2e_browser.new_context(**{**STABLE_CONTEXT_KWARGS, "viewport": {"width": 960, "height": 1080}})
    try:
        l0_page = l0_ctx.new_page()
        l0_page.goto(L0_REF_HTML.as_uri(), wait_until="load")
        l0_png = tmp_path / "l0-ref.png"
        l0_page.screenshot(path=str(l0_png))
        assert sample_png_rgb(l0_png, 500, 300) == L0_CANVAS_RGB
    finally:
        l0_ctx.close()

    # 2. Verify both warm-paper and warm-charcoal screenshots satisfy §3.5.1 pixel rules
    srv = start_harness("healthy", freeze_clock=True)
    for theme in ("warm-paper", "warm-charcoal"):
        ctx = e2e_browser.new_context(**{**STABLE_CONTEXT_KWARGS, "viewport": {"width": 1920, "height": 1080}})
        probes = ProbeRecorder(allowed_origin=f"{srv.base_url}/")
        try:
            page = ctx.new_page()
            probes.attach(page)
            page.add_init_script(f"localStorage.setItem('qp.web.theme', '{theme}');")
            page.goto(f"{srv.base_url}/", wait_until="domcontentloaded")
            wait_settled_for_screenshot(page, expected_transport="stream")
            png = tmp_path / f"qp-{theme}.png"
            page.screenshot(path=str(png), full_page=False)
            metrics = verify_l0_isolation_pixels(png, theme, canvas_xy=(1880, 76), strip_xy=(100, 1))
            if theme == "warm-charcoal":
                assert metrics["warmth_rb"] >= 6
                assert metrics["l0_distance"] >= 25.0
            else:
                assert metrics["warmth_rb"] >= 4
                assert metrics["l0_distance"] >= 200.0
            probes.assert_clean(page)
        finally:
            ctx.close()
