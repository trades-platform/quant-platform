"""E2E Scenarios 4 & 8 (§4.6, §5.4): writes, UNKNOWN/ReceiptDock 1s/3s/10s, resume-manual, draining & cli-only."""

from __future__ import annotations

import json
import urllib.request
from collections.abc import Callable
from typing import Any

from playwright.sync_api import Page, expect
from tests.web.e2e.conftest import ProbeRecorder, run_axe_strict, wait_qp_ready
from tests.web.e2e.harness import HarnessServer

from qp_contracts.enums import ExecLifecycleState


def test_scenario4_subs_clipped_allows_narrow_tier_c_blocks_tier_ab(
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, ProbeRecorder, Any]],
) -> None:
    """Under E_SUB_LIMIT (subs-clipped), narrow Tier C pause/freeze stay enabled while Tier A/B are blocked (§4.6)."""
    srv = start_harness("subs-clipped", freeze_clock=True)
    page, probes, _ctx = open_probed_page(srv.base_url, viewport=(1280, 800))
    probes.allow_http_console_status(400)

    page.goto(f"{srv.base_url}/control", wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")

    # Select explicit account scope for Tier C narrow stop-loss writes
    scope_sel = page.locator('[data-testid="pause-write-bar"] select')
    scope_sel.wait_for(state="visible", timeout=5_000)
    scope_sel.select_option("acc_alpha")

    # Tier C narrow pause and freeze remain ENABLED even with clipped subscriptions
    assert page.locator('[data-testid="write-pause"] button').is_enabled()
    assert page.locator('[data-testid="write-freeze"] button').is_enabled()

    # Tier B global writes (shutdown, data-restart) are DISABLED
    assert page.locator('[data-testid="write-shutdown"] button').is_disabled()
    # Global pause (Tier B) is also DISABLED when switched back to GLOBAL
    scope_sel.select_option("GLOBAL")
    assert page.locator('[data-testid="write-pause"] button').is_disabled()

    # Tier A resume-manual: opening preview under subs-clipped clips resume_preview so confirm stays blocked
    resume_btn = page.locator('[data-testid="resume-p-manual-01"] button')
    if resume_btn.count() > 0 and resume_btn.is_enabled():
        resume_btn.click()
        dlg = page.locator('dialog[data-testid="resume-manual"][open]')
        dlg.wait_for(state="visible", timeout=5_000)
        dlg.locator("button.qp-chip-btn").first.click()
        dlg.locator('[data-testid="confirm-ack"]').check()
        assert dlg.locator('[data-testid="confirm-submit"]').is_disabled()
        page.keyboard.press("Escape")
        dlg.wait_for(state="detached", timeout=5_000)

    run_axe_strict(page)
    probes.assert_clean(page)


def test_scenario4_stale_allows_narrow_tier_c_blocks_tier_ab(
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, ProbeRecorder, Any]],
) -> None:
    """When link freshness goes STALE (>5s), narrow Tier C pause/freeze stay available while Tier A/B are disabled."""
    srv = start_harness("healthy", freeze_clock=True)
    clock_shim = (
        "window.__qpMonoOffset = 0;"
        "const _origNow = performance.now.bind(performance);"
        "performance.now = () => _origNow() + window.__qpMonoOffset;"
    )
    page, probes, _ctx = open_probed_page(srv.base_url, viewport=(1280, 800), init_script=clock_shim)

    page.goto(f"{srv.base_url}/control", wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")

    # Silence SSE fresh events and advance monotonic clock by 6.5s (> 5s exec freshness threshold, < 20s dead)
    srv.silence_sse()
    page.evaluate("() => { window.__qpMonoOffset += 6500; }")

    # Wait until the pauses section transitions into stale state
    page.wait_for_selector('[data-testid="pauses"][data-state="stale"]', timeout=5_000)

    scope_sel = page.locator('[data-testid="pause-write-bar"] select')
    scope_sel.select_option("acc_alpha")
    assert page.locator('[data-testid="write-pause"] button').is_enabled()
    assert page.locator('[data-testid="write-freeze"] button').is_enabled()

    # Tier B/A writes must be blocked while STALE
    assert page.locator('[data-testid="write-shutdown"] button').is_disabled()
    assert page.locator('[data-testid="write-data-restart"] button').is_disabled()
    assert page.locator('[data-testid="resume-p-manual-01"] button').is_disabled()

    probes.assert_clean(page)


def test_scenario4_unknown_receipt_auto_probes_reload_and_settlement(
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, ProbeRecorder, Any]],
) -> None:
    """502 UNKNOWN -> ReceiptDock auto-probes 1s/3s/10s, survives reload, blocks Tier B resend, settles COMMITTED."""
    srv = start_harness("unknown", freeze_clock=True)
    # Accelerate 1s/3s/10s receipt probe timers (preserve 1:3:10 cadence cleanly via 8x speedup) so CI runs fast
    timer_shim = (
        "window.__qpScheduledDelays = [];"
        "const _origST = window.setTimeout.bind(window);"
        "window.setTimeout = (fn, ms, ...rest) => {"
        "  if (ms === 1000 || ms === 3000 || ms === 10000) {"
        "    window.__qpScheduledDelays.push(ms);"
        "    return _origST(fn, Math.max(120, Math.round(ms / 15)), ...rest);"
        "  }"
        "  return _origST(fn, ms, ...rest);"
        "};"
    )
    page, probes, _ctx = open_probed_page(srv.base_url, viewport=(1280, 800), init_script=timer_shim)
    probes.allow_http_console_status(502, 503)

    page.goto(f"{srv.base_url}/control", wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")

    # 1. Trigger Tier B write (data-restart) under drop_on_write -> 502 E_DELIVERY_UNKNOWN
    page.locator('[data-testid="write-data-restart"]').click()
    dlg = page.locator('dialog[data-testid="confirm-data-restart"][open]')
    dlg.wait_for(state="visible", timeout=5_000)

    # Initial focus must be on Cancel and Enter must not confirm
    assert page.evaluate("() => document.activeElement?.textContent?.trim() ?? ''") == "取消"
    dlg.locator("button.qp-chip-btn").first.click()
    dlg.locator("input.qp-input").press("Enter")
    assert dlg.locator('[data-testid="confirm-result"]').count() == 0

    rk = dlg.locator('[data-testid="confirm-request-key"]').inner_text().strip()
    assert rk.startswith("web.")
    dlg.locator('[data-testid="confirm-submit"]').click()

    # Outcome panel displays UNKNOWN warning
    res = dlg.locator('[data-testid="confirm-result"]')
    res.wait_for(state="visible", timeout=10_000)
    assert res.get_attribute("data-outcome") == "UNKNOWN"
    assert "可能已送达/可能已生效" in res.inner_text()
    dlg.locator('[data-testid="confirm-done"]').click()
    dlg.wait_for(state="detached", timeout=5_000)

    # 2. ReceiptDock is expanded, marked data-unknown="true", and auto-probes 1s/3s/10s (3 attempts -> manual button)
    dock = page.locator('[data-testid="receipt-dock"][data-unknown="true"]')
    dock.wait_for(state="visible", timeout=5_000)
    row = dock.locator('[data-testid="receipt-row"][data-state="UNKNOWN"]').first
    assert "可能已送达/可能已生效" in row.inner_text()

    # Wait for all 3 auto probes (1s/3s/10s) to finish -> switches to manual "查回执" button
    manual_btn = dock.locator('[data-testid="receipt-check"]')
    manual_btn.wait_for(state="visible", timeout=10_000)
    delays: list[int] = page.evaluate("() => window.__qpScheduledDelays")
    assert [1000, 3000, 10000] == delays[:3], f"expected 1s/3s/10s probe schedule, got {delays}"
    assert "NOT_FOUND" in dock.locator('[data-testid="receipt-audit"]').first.inner_text()

    # Unresolved UNKNOWN blocks re-sending the same Tier B (action, scope_key)
    assert page.locator('[data-testid="write-data-restart"] button').is_disabled()
    # Tier C narrow freeze is NOT blocked by UNKNOWN receipts (§4.6)
    page.locator('[data-testid="pause-write-bar"] select').select_option("acc_alpha")
    assert page.locator('[data-testid="write-freeze"] button').is_enabled()

    run_axe_strict(page)

    # 3. Reload page -> UNKNOWN receipt survives in sessionStorage and still blocks re-submit
    page.reload(wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")
    dock_after = page.locator('[data-testid="receipt-dock"][data-unknown="true"]')
    dock_after.wait_for(state="visible", timeout=5_000)
    assert rk in dock_after.inner_text()
    assert page.locator('[data-testid="write-data-restart"] button').is_disabled()

    # 4. Flip FakeExec audit_receipt mode to COMMITTED and click manual "查回执" -> settles to EXECUTED & unblocks
    srv.set_receipt_mode("COMMITTED")
    dock_after.locator('[data-testid="receipt-check"]').click()
    # Once settled (unknown === 0), dock removes data-unknown and unblocks the Tier B button; expand dock to verify row
    expect(page.locator('[data-testid="write-data-restart"] button')).to_be_enabled(timeout=5_000)
    dock_settled = page.locator('[data-testid="receipt-dock"]')
    if dock_settled.locator('[data-testid="receipt-row"]').count() == 0:
        dock_settled.locator("button.qp-dock-bar").click()
    settled_row = dock_settled.locator('[data-testid="receipt-row"][data-state="EXECUTED"]').first
    settled_row.wait_for(state="visible", timeout=5_000)
    assert "COMMITTED" in settled_row.inner_text()

    probes.assert_clean(page)


def test_scenario4_resume_manual_double_lock_digest_mismatch_and_rereview(
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, ProbeRecorder, Any]],
) -> None:
    """resume-manual double lock: silent change fails 2nd lock; live SSE change forces re-review before execute."""
    srv = start_harness("resume-manual", freeze_clock=True)
    page, probes, _ctx = open_probed_page(srv.base_url, viewport=(1280, 800))

    page.goto(f"{srv.base_url}/control", wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")

    page.locator('[data-testid="resume-p-manual-01"]').click()
    dlg = page.locator('dialog[data-testid="resume-manual"][open]')
    dlg.wait_for(state="visible", timeout=5_000)

    # Tier A visual & keyboard discipline: 3px danger bar (data-tier=A), "开门", initial focus on Cancel
    assert dlg.get_attribute("data-tier") == "A"
    assert "开门" in dlg.inner_text()
    assert page.evaluate("() => document.activeElement?.textContent?.trim() ?? ''") == "取消"
    dlg.locator('[data-testid="resume-pinned-digest"]').wait_for(state="visible", timeout=5_000)
    initial_digest = dlg.locator('[data-testid="resume-pinned-digest"]').inner_text()
    run_axe_strict(page)

    # Case 1: Backend changes preview digest BEFORE confirm without SSE -> 2nd lock aborts without sending resume
    dlg.locator("button.qp-chip-btn").first.click()
    dlg.locator('[data-testid="confirm-ack"]').check()
    submit_btn = dlg.locator('[data-testid="confirm-submit"]')
    expect(submit_btn).to_be_enabled(timeout=5_000)
    srv.set_resume_digest_mismatch(True)
    submit_btn.click()

    lock_err = dlg.locator('[data-testid="confirm-lock-error"]')
    lock_err.wait_for(state="visible", timeout=5_000)
    assert "摘要" in lock_err.inner_text() or "变化" in lock_err.inner_text()
    assert srv.fake_exec is not None
    assert not any(r.action == "resume" for r in srv.fake_exec.requests), "resume must NOT be sent on digest mismatch"

    # Case 2: Live preview digest update triggers re-review banner and disables confirm until operator clicks re-review
    dlg.locator('[data-testid="resume-digest-changed"]').wait_for(state="visible", timeout=5_000)
    assert submit_btn.is_disabled()
    dlg.locator('[data-testid="resume-rereview"]').click()

    # Re-review resets acknowledgement and pins the new digest
    updated_digest = dlg.locator('[data-testid="resume-pinned-digest"]').inner_text()
    assert updated_digest != initial_digest
    assert not dlg.locator('[data-testid="confirm-ack"]').is_checked()

    # Complete re-reviewed confirmation -> 2nd lock matches -> resume-manual EXECUTED
    dlg.locator("button.qp-chip-btn").first.click()
    dlg.locator('[data-testid="confirm-ack"]').check()
    dlg.locator('[data-testid="confirm-submit"]').click()

    res = dlg.locator('[data-testid="confirm-result"]')
    res.wait_for(state="visible", timeout=5_000)
    assert res.get_attribute("data-outcome") == "EXECUTED"
    assert any(r.action == "resume" for r in srv.fake_exec.requests)

    probes.assert_clean(page)


def test_scenario8_draining_truth_table_ignores_tampered_welcome_lifecycle(
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, ProbeRecorder, Any]],
) -> None:
    """§4.6 & §5.4 #8: DRAINING allows ONLY freeze + shutdown-abort; welcome.lifecycle_state tamper has no effect."""
    # Case A: runtime_info.lifecycle.state == DRAINING, while tampered welcome claims RUNNING
    srv = start_harness(
        "draining",
        freeze_clock=True,
        welcome_lifecycle_state=ExecLifecycleState.RUNNING,
    )
    with urllib.request.urlopen(f"{srv.base_url}/api/meta", timeout=5) as resp:  # noqa: S310
        meta = json.loads(resp.read())
    assert meta["exec"]["connected"]["lifecycle_state"] == "RUNNING"

    page, probes, _ctx = open_probed_page(srv.base_url, viewport=(1280, 800))
    page.goto(f"{srv.base_url}/control", wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")

    # Select an account to evaluate narrow Tier C actions
    scope_sel = page.locator('[data-testid="pause-write-bar"] select')
    scope_sel.select_option("acc_alpha")

    # Allowed in DRAINING: freeze (Tier C) + shutdown-abort (Tier B)
    assert page.locator('[data-testid="write-freeze"] button').is_enabled()
    assert page.locator('[data-testid="write-shutdown-abort"] button').is_enabled()

    # Forbidden in DRAINING: narrow pause, global pause, shutdown, data-restart, resume-manual
    assert page.locator('[data-testid="write-pause"] button').is_disabled()
    scope_sel.select_option("GLOBAL")
    assert page.locator('[data-testid="write-pause"] button').is_disabled()
    assert page.locator('[data-testid="write-shutdown"] button').is_disabled()
    assert page.locator('[data-testid="write-data-restart"] button').is_disabled()
    assert page.locator('[data-testid="resume-p-manual-01"] button').is_disabled()

    run_axe_strict(page)
    probes.assert_clean(page)

    # Case B: Inverse tamper — runtime_info.lifecycle.state == RUNNING, while tampered welcome claims DRAINING
    srv_run = start_harness(
        "healthy",
        freeze_clock=True,
        welcome_lifecycle_state=ExecLifecycleState.DRAINING,
    )
    with urllib.request.urlopen(f"{srv_run.base_url}/api/meta", timeout=5) as resp:  # noqa: S310
        meta_run = json.loads(resp.read())
    assert meta_run["exec"]["connected"]["lifecycle_state"] == "DRAINING"

    page_run, probes_run, _ = open_probed_page(srv_run.base_url, viewport=(1280, 800))
    page_run.goto(f"{srv_run.base_url}/control", wait_until="domcontentloaded")
    wait_qp_ready(page_run, expected_transport="stream")

    assert page_run.locator('[data-testid="write-pause"] button').is_enabled()
    assert page_run.locator('[data-testid="write-shutdown"] button').is_enabled()
    assert page_run.locator('[data-testid="write-shutdown-abort"] button').is_disabled()
    probes_run.assert_clean(page_run)


def test_scenario4_cli_only_actions_have_zero_buttons_and_copy_notice(
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, ProbeRecorder, Any]],
) -> None:
    """SHUTDOWN pause and open barrier expose zero execute buttons; only CliCommandCard with placeholders."""
    srv = start_harness("cli-only", freeze_clock=True)
    page, probes, ctx = open_probed_page(srv.base_url, viewport=(1280, 800))
    ctx.grant_permissions(["clipboard-read", "clipboard-write"], origin=srv.base_url)

    page.goto(f"{srv.base_url}/control", wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")

    # SHUTDOWN pause has no web release button and shows CliCommandCard with copy-is-not-execute note
    assert page.locator('[data-testid="resume-p-shutdown-01"]').count() == 0
    card = page.locator('[data-testid="pause-cli"] [data-testid="cli-command-card"]').first
    card.wait_for(state="visible", timeout=5_000)
    assert "复制非执行" in card.inner_text()
    assert card.locator(".qp-cli-ph").count() >= 1
    assert "p-shutdown-01" in card.locator("code").inner_text()

    card.get_by_role("button", name="复制命令").click()
    notice = card.locator('[role="status"]')
    notice.wait_for(state="visible", timeout=5_000)
    assert "已复制" in notice.inner_text()

    run_axe_strict(page)

    # Account detail page shows CLI-only barrier-close card for open barrier #42 with zero execute button
    page.goto(f"{srv.base_url}/accounts/acc_alpha", wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")
    all_cards = page.locator('[data-testid="cli-command-card"]')
    all_cards.first.wait_for(state="visible", timeout=5_000)
    card_texts = all_cards.all_inner_texts()
    assert any(
        "barrier" in t and "42" in t and "复制非执行" in t for t in card_texts
    ), f"missing barrier #42 CLI card: {card_texts}"
    run_axe_strict(page)

    probes.assert_clean(page)
