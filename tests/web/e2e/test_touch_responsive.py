"""E2E S-TOUCH (§5.3.2): touch targets >= 44x44 CSS px & zero horizontal overflow at 375x812 and 768x1024."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from playwright.sync_api import Page
from tests.web.e2e.conftest import ProbeRecorder, run_axe_strict, wait_qp_ready
from tests.web.e2e.harness import HarnessServer

TOUCH_VIEWPORTS: tuple[tuple[int, int], ...] = ((375, 812), (768, 1024))


def _assert_zero_horizontal_overflow(page: Page, label: str) -> None:
    dims: dict[str, int] = page.evaluate(
        "() => ({ scrollW: document.documentElement.scrollWidth, clientW: document.documentElement.clientWidth })"
    )
    assert dims["scrollW"] <= dims["clientW"], (
        f"{label}: horizontal page overflow scrollWidth={dims['scrollW']} > clientWidth={dims['clientW']}"
    )


def _assert_touch_targets_ge_44(page: Page, selectors: tuple[str, ...], label: str) -> None:
    too_small: list[str] = []
    checked = 0
    for sel in selectors:
        loc = page.locator(sel)
        for i in range(loc.count()):
            el = loc.nth(i)
            if not el.is_visible():
                continue
            box = el.bounding_box()
            if box is None:
                continue
            checked += 1
            if box["width"] < 43.5 or box["height"] < 43.5:
                txt = (el.inner_text() or el.get_attribute("aria-label") or sel).strip().replace("\n", " ")[:40]
                too_small.append(f"{sel}[{i}] ({txt!r}): {box['width']:.1f}x{box['height']:.1f}")
    assert checked > 0, f"{label}: no visible interactive targets matched {selectors}"
    assert not too_small, f"{label}: touch targets smaller than 44x44 CSS px: {'; '.join(too_small)}"


@pytest.mark.parametrize("viewport", TOUCH_VIEWPORTS, ids=["375x812", "768x1024"])
def test_touch_targets_and_no_horizontal_overflow_healthy(
    viewport: tuple[int, int],
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, ProbeRecorder, Any]],
) -> None:
    srv = start_harness("healthy", freeze_clock=True)
    page, probes, _ctx = open_probed_page(srv.base_url, viewport=viewport)
    label = f"healthy@{viewport[0]}x{viewport[1]}"

    # 1. Overview route
    page.goto(f"{srv.base_url}/", wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")
    _assert_zero_horizontal_overflow(page, f"{label}:/")
    _assert_touch_targets_ge_44(
        page,
        (".qp-drawer-btn", ".qp-theme-btn", ".qp-nav-item", ".qp-btn"),
        f"{label}:/",
    )
    run_axe_strict(page)

    # At 375px width, open the navigation drawer and check every drawer link >= 44x44
    if viewport[0] < 768:
        page.locator(".qp-drawer-btn").click()
        drawer = page.locator('dialog[data-testid="nav-drawer"][open]')
        drawer.wait_for(state="visible", timeout=5_000)
        _assert_touch_targets_ge_44(
            page,
            ('dialog[data-testid="nav-drawer"] .qp-nav-item', ".qp-dialog-x"),
            f"{label}:drawer",
        )
        page.keyboard.press("Escape")
        drawer.wait_for(state="detached", timeout=5_000)

    # 2. Control route + ConfirmWrite dialog buttons
    page.goto(f"{srv.base_url}/control", wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")
    _assert_zero_horizontal_overflow(page, f"{label}:/control")
    _assert_touch_targets_ge_44(page, (".qp-btn", ".qp-select select"), f"{label}:/control")

    page.locator('[data-testid="write-data-restart"]').click()
    dlg = page.locator('dialog[data-testid="confirm-data-restart"][open]')
    dlg.wait_for(state="visible", timeout=5_000)
    _assert_zero_horizontal_overflow(page, f"{label}:confirm-dialog")
    _assert_touch_targets_ge_44(
        page,
        ('[data-testid="confirm-cancel"]', '[data-testid="confirm-submit"]', ".qp-dialog-x"),
        f"{label}:confirm-dialog",
    )
    page.keyboard.press("Escape")
    dlg.wait_for(state="detached", timeout=5_000)

    probes.assert_clean(page)


@pytest.mark.parametrize("viewport", TOUCH_VIEWPORTS, ids=["375x812", "768x1024"])
def test_touch_targets_and_no_overflow_unknown_receipt_dock(
    viewport: tuple[int, int],
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, ProbeRecorder, Any]],
) -> None:
    srv = start_harness("unknown", freeze_clock=True)
    page, probes, _ctx = open_probed_page(srv.base_url, viewport=viewport)
    probes.allow_http_console_status(502)
    label = f"unknown@{viewport[0]}x{viewport[1]}"

    page.goto(f"{srv.base_url}/control", wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")

    page.locator('[data-testid="pause-write-bar"] select').select_option("acc_alpha")
    page.locator('[data-testid="write-freeze"]').click()
    dlg = page.locator('dialog[data-testid="confirm-freeze"][open]')
    dlg.wait_for(state="visible", timeout=5_000)
    dlg.locator('[data-testid="confirm-submit"]').click()
    dlg.locator('[data-testid="confirm-result"]').wait_for(state="visible", timeout=10_000)
    dlg.locator('[data-testid="confirm-done"]').click()
    dlg.wait_for(state="detached", timeout=5_000)

    dock = page.locator('[data-testid="receipt-dock"][data-unknown="true"]')
    dock.wait_for(state="visible", timeout=5_000)
    _assert_zero_horizontal_overflow(page, f"{label}:dock")
    _assert_touch_targets_ge_44(page, (".qp-dock-bar",), f"{label}:dock")
    run_axe_strict(page)

    probes.assert_clean(page)
