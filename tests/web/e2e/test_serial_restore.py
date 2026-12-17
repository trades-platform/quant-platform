"""E2E Scenario 8 (last-run serial restore): stops on 2nd failure with exact summary and never says '恢复成功'."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from playwright.sync_api import Page
from tests.web.e2e.conftest import ProbeRecorder, run_axe_strict, wait_qp_ready
from tests.web.e2e.harness import HarnessServer


def test_scenario8_last_run_serial_restore_stops_on_second_failure(
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, ProbeRecorder, Any]],
) -> None:
    srv = start_harness("last-run", freeze_clock=True)
    page, probes, _ctx = open_probed_page(srv.base_url, viewport=(1280, 800))
    # 2nd strat_start returns 409 E_BUSY from FakeExec
    probes.allow_http_console_status(409)

    page.goto(f"{srv.base_url}/strategies", wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")

    panel = page.locator('[data-testid="last-run"]')
    panel.wait_for(state="visible", timeout=5_000)
    assert "boot 104 → 105" in panel.inner_text()
    for sid in ("alpha_meanrev", "csi500_rot", "etf_spread"):
        assert sid in panel.inner_text()

    # Open Tier A serial-restore confirmation modal
    page.locator('[data-testid="btn-serial-restore"]').click()
    dlg = page.locator('dialog[data-testid="serial-restore-confirm"][open]')
    dlg.wait_for(state="visible", timeout=5_000)
    assert dlg.get_attribute("data-tier") == "A"
    assert page.evaluate("() => document.activeElement?.textContent?.trim() ?? ''") == "取消"
    assert dlg.locator('[data-testid="serial-restore-list"] tbody tr').count() == 3
    run_axe_strict(page)

    # Acknowledge risk and trigger serial restore
    dlg.locator('[data-testid="confirm-ack"]').check()
    dlg.locator('[data-testid="confirm-submit"]').click()
    dlg.wait_for(state="detached", timeout=5_000)

    # Wait for failed summary state after 1st succeeds and 2nd returns E_BUSY
    summary = page.locator('[data-testid="restore-summary"][data-tone="failed"]')
    summary.wait_for(state="visible", timeout=10_000)
    assert summary.inner_text().strip() == "已完成 1/3 · 第 2 项失败 · 尚未发送 1 项"

    # Must NEVER claim "恢复成功" anywhere on the page
    body_text = page.locator("body").inner_text()
    assert "恢复成功" not in body_text

    # Verify per-row states and that the 3rd strategy was NEVER dispatched to FakeExec
    progress_rows = page.locator('[data-testid="restore-progress"] tbody tr')
    assert progress_rows.count() == 3
    assert progress_rows.nth(0).get_attribute("data-state") == "SUCCEEDED"
    assert progress_rows.nth(1).get_attribute("data-state") == "FAILED"
    assert progress_rows.nth(2).get_attribute("data-state") == "SKIPPED"
    assert srv.state.last_run_starts == ["alpha_meanrev", "csi500_rot"]

    run_axe_strict(page)
    probes.assert_clean(page)
