"""E2E Scenario 5 (§5.4): 8-step wizard /strategies/new, build-env reload re-attach, validate re-ask, 3 txs, /deploy."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from playwright.sync_api import Page
from tests.web.e2e.conftest import ProbeRecorder, run_axe_strict, wait_qp_ready
from tests.web.e2e.fixtures import CANONICAL_BOOK_SHA256, VALID_BOOK_CONFIG_JSON
from tests.web.e2e.harness import HarnessServer


def test_scenario5_eight_step_wizard_full_flow_and_reload_recovery(
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, ProbeRecorder, Any]],
) -> None:
    srv = start_harness("wizard", freeze_clock=True)
    srv.set_deploy_build_mode("hold_running")
    page, probes, _ctx = open_probed_page(srv.base_url, viewport=(1280, 800))

    # --- Step ①: Package & Strategy ID ---
    page.goto(f"{srv.base_url}/strategies/new", wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")

    page.locator('[data-testid="input-strategy-id"]').fill("beta_trend")
    page.locator('[data-testid="select-wheel"]').select_option("alpha_meanrev-1.2.0-py3-none-any.whl")
    assert page.locator('[data-testid="wheel-sha"]').inner_text().strip() == "e1" * 32
    assert page.locator('[data-testid="select-entry"]').input_value() == "alpha_meanrev:run"
    run_axe_strict(page)

    page.locator('[data-testid="wizard-next"]').click()

    # --- Step ②: build-env job in-flight -> reload -> draft recovery banner & re-attach ---
    page.locator('[data-testid="step-panel-2"]').wait_for(state="visible", timeout=5_000)
    page.locator('[data-testid="btn-build-env"]').click()
    build_job = page.locator('[data-testid="build-job"]')
    build_job.wait_for(state="visible", timeout=10_000)
    page.wait_for_selector('[data-testid="build-job"] [data-job-state="RUNNING"]', timeout=10_000)

    # Reload mid-build: draft restores with banner (NEVER auto-submits) and re-attaches to the running build job
    page.reload(wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")

    restored_banner = page.locator('[data-testid="draft-restored-banner"]')
    restored_banner.wait_for(state="visible", timeout=5_000)
    assert "草稿恢复" in restored_banner.inner_text()
    assert "不会自动发送任何写请求" in restored_banner.inner_text()
    page.locator('[data-testid="btn-keep-draft"]').click()
    restored_banner.wait_for(state="detached", timeout=5_000)

    # Re-attached job is still visible on Step ②; release it to SUCCEEDED and confirm env_id fills in
    page.locator('[data-testid="build-job"] [data-job-state="RUNNING"]').wait_for(state="visible", timeout=5_000)
    srv.release_deploy_build("succeed")
    page.wait_for_selector('[data-testid="build-job"] [data-job-state="SUCCEEDED"]', timeout=10_000)
    page.wait_for_function(
        "expected => document.querySelector('[data-testid=\"current-env\"]')?.textContent?.trim() === expected",
        arg="f1" * 32,
        timeout=10_000,
    )

    page.locator('[data-testid="wizard-next"]').click()

    # --- Step ③: Params & read-only TriggerPlanPanel ---
    page.locator('[data-testid="step-panel-3"]').wait_for(state="visible", timeout=5_000)
    page.locator('[data-testid="editor-params"] textarea').fill('{"lookback": 30, "threshold": 1.8}')
    page.locator('[data-testid="btn-check-params"]').click()
    page.wait_for_selector('[data-testid="check-result"][data-ok="true"][data-current="true"]', timeout=10_000)

    plan = page.locator('[data-testid="trigger-plan"]')
    assert "open_rebal" in plan.inner_text()
    assert "bar_5m" in plan.inner_text()
    assert "今日已过的定点触发不补发" in plan.inner_text()
    run_axe_strict(page)

    page.locator('[data-testid="wizard-next"]').click()

    # --- Step ④: BookConfig ---
    page.locator('[data-testid="step-panel-4"]').wait_for(state="visible", timeout=5_000)
    page.locator('[data-testid="editor-book"] textarea').fill(VALID_BOOK_CONFIG_JSON)
    assert "100000000" in page.locator('[data-testid="share-sum"]').inner_text()
    page.locator('[data-testid="wizard-next"]').click()

    # --- Step ⑤: Validation error first, then canonical book_cfg_hash re-ask -> valid ---
    page.locator('[data-testid="step-panel-5"]').wait_for(state="visible", timeout=5_000)
    srv.set_validate_mode("error")
    page.locator('[data-testid="btn-validate"]').click()
    page.wait_for_selector('[data-testid="validate-result"][data-valid="false"]', timeout=5_000)
    assert "share_e8" in page.locator('[data-testid="validate-errors"]').inner_text()
    assert page.locator('[data-testid="wizard-next"]').is_disabled()

    # Edit bookText (invalidating prior validation & clearing bookCfgHashHint) and switch to hash_reask:
    # first call sends 0000... -> returns spec.book_cfg_hash mismatch + canonical sha -> frontend re-asks once!
    page.locator('[data-testid="wizard-prev"]').click()
    page.locator('[data-testid="step-panel-4"]').wait_for(state="visible", timeout=5_000)
    page.locator('[data-testid="editor-book"] textarea').fill(VALID_BOOK_CONFIG_JSON + "\n")
    page.locator('[data-testid="wizard-next"]').click()
    page.locator('[data-testid="step-panel-5"]').wait_for(state="visible", timeout=5_000)

    srv.state.validate_calls.clear()
    srv.set_validate_mode("hash_reask")
    page.locator('[data-testid="btn-validate"]').click()
    page.wait_for_selector('[data-testid="validate-result"][data-valid="true"][data-current="true"]', timeout=5_000)
    assert len(srv.state.validate_calls) == 2, f"expected 2 validate calls (re-ask), got {srv.state.validate_calls}"
    assert srv.state.validate_calls[0] == "0" * 64
    assert srv.state.validate_calls[1] == CANONICAL_BOOK_SHA256

    page.locator('[data-testid="wizard-next"]').click()

    # --- Step ⑥: Independent ConfirmWrite #1 (strat-deploy, Tier B) ---
    page.locator('[data-testid="step-panel-6"]').wait_for(state="visible", timeout=5_000)
    page.locator('[data-testid="btn-open-deploy"]').click()
    dlg6 = page.locator('dialog[data-testid="confirm-deploy"][open]')
    dlg6.wait_for(state="visible", timeout=5_000)
    assert page.evaluate("() => document.activeElement?.textContent?.trim() ?? ''") == "取消"
    dlg6.locator("input.qp-input").fill("initial-register")
    dlg6.locator('[data-testid="confirm-submit"]').click()

    res6 = dlg6.locator('[data-testid="confirm-result"]')
    res6.wait_for(state="visible", timeout=5_000)
    assert res6.get_attribute("data-outcome") == "EXECUTED"
    dlg6.locator('[data-testid="confirm-done"]').click()
    dlg6.wait_for(state="detached", timeout=5_000)

    # After ⑥ EXECUTED: permanently read-only (cannot re-submit) and ①–⑤ frozen
    assert page.locator('[data-testid="tx-state-deploy"]').get_attribute("data-state") == "EXECUTED"
    assert page.locator('[data-testid="btn-open-deploy"]').is_disabled()
    assert "永久只读" in page.locator('[data-testid="wizard-footer"]').inner_text()

    # Reload after ⑥ EXECUTED: still cannot re-submit ⑥
    page.reload(wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")
    page.locator('[data-testid="draft-restored-banner"]').wait_for(state="visible", timeout=5_000)
    page.locator('[data-testid="btn-keep-draft"]').click()
    assert page.locator('[data-testid="tx-state-deploy"]').get_attribute("data-state") == "EXECUTED"
    assert page.locator('[data-testid="btn-open-deploy"]').is_disabled()

    # --- Step ⑦: Independent ConfirmWrite #2 (strat-switch, Tier A) ---
    page.locator('[data-testid="wizard-next"]').wait_for(state="visible", timeout=5_000)
    page.wait_for_function(
        "() => !document.querySelector('[data-testid=\"wizard-next\"]')?.disabled",
        timeout=10_000,
    )
    page.locator('[data-testid="wizard-next"]').click()
    page.locator('[data-testid="step-panel-7"]').wait_for(state="visible", timeout=5_000)

    page.locator('[data-testid="btn-open-switch"]').click()
    dlg7 = page.locator('dialog[data-testid="confirm-switch"][open]')
    dlg7.wait_for(state="visible", timeout=5_000)
    assert dlg7.get_attribute("data-tier") == "A"
    assert page.evaluate("() => document.activeElement?.textContent?.trim() ?? ''") == "取消"
    dlg7.locator('[data-testid="confirm-ack"]').check()
    dlg7.locator('[data-testid="confirm-submit"]').click()

    res7 = dlg7.locator('[data-testid="confirm-result"]')
    res7.wait_for(state="visible", timeout=5_000)
    assert res7.get_attribute("data-outcome") == "EXECUTED"
    dlg7.locator('[data-testid="confirm-done"]').click()
    dlg7.wait_for(state="detached", timeout=5_000)
    assert page.locator('[data-testid="btn-open-switch"]').is_disabled()

    # --- Step ⑧: Independent ConfirmWrite #3 (strat-start, Tier A) + passed trigger warning ---
    page.wait_for_function(
        "() => !document.querySelector('[data-testid=\"wizard-next\"]')?.disabled",
        timeout=10_000,
    )
    page.locator('[data-testid="wizard-next"]').click()
    page.locator('[data-testid="step-panel-8"]').wait_for(state="visible", timeout=5_000)

    warn = page.locator('[data-testid="passed-trigger-warning"]')
    warn.wait_for(state="visible", timeout=5_000)
    assert "今日已过定点触发不补" in warn.inner_text()

    page.locator('[data-testid="btn-open-start"]').click()
    dlg8 = page.locator('dialog[data-testid="confirm-start"][open]')
    dlg8.wait_for(state="visible", timeout=5_000)
    assert dlg8.get_attribute("data-tier") == "A"
    dlg8.locator('[data-testid="confirm-ack"]').check()
    dlg8.locator('[data-testid="confirm-submit"]').click()

    res8 = dlg8.locator('[data-testid="confirm-result"]')
    res8.wait_for(state="visible", timeout=5_000)
    assert res8.get_attribute("data-outcome") == "EXECUTED"
    dlg8.locator('[data-testid="confirm-done"]').click()
    dlg8.wait_for(state="detached", timeout=5_000)
    assert page.locator('[data-testid="btn-open-start"]').is_disabled()

    run_axe_strict(page)
    probes.assert_clean(page)


def test_scenario5_deploy_new_generation_prefill_and_diff(
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, ProbeRecorder, Any]],
) -> None:
    """/strategies/:id/deploy locks strategy_id, pre-fills base generation, and displays JsonDiff on step ⑤."""
    srv = start_harness("wizard", freeze_clock=True)
    page, probes, _ctx = open_probed_page(srv.base_url, viewport=(1280, 800))

    page.goto(f"{srv.base_url}/strategies/alpha_meanrev/deploy", wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")

    assert page.locator('[data-testid="locked-strategy-id"]').inner_text().strip() == "alpha_meanrev"
    page.wait_for_function(
        "expected => document.querySelector('[data-testid=\"wheel-sha\"]')?.textContent?.trim() === expected",
        arg="e1" * 32,
        timeout=10_000,
    )

    # Advance through ② -> ③ (modify param so diff is visible) -> ④ -> ⑤ (inspect diff & validate)
    page.locator('[data-testid="wizard-next"]').click()
    page.locator('[data-testid="step-panel-2"]').wait_for(state="visible", timeout=5_000)
    assert page.locator('[data-testid="current-env"]').inner_text().strip() == "f1" * 32

    page.locator('[data-testid="wizard-next"]').click()
    page.locator('[data-testid="step-panel-3"]').wait_for(state="visible", timeout=5_000)
    page.locator('[data-testid="editor-params"] textarea').fill('{"lookback": 25, "threshold": 1.5}')
    page.locator('[data-testid="btn-check-params"]').click()
    page.wait_for_selector('[data-testid="check-result"][data-ok="true"][data-current="true"]', timeout=10_000)

    page.locator('[data-testid="wizard-next"]').click()
    page.locator('[data-testid="step-panel-4"]').wait_for(state="visible", timeout=5_000)
    page.locator('[data-testid="wizard-next"]').click()

    page.locator('[data-testid="step-panel-5"]').wait_for(state="visible", timeout=5_000)
    diff = page.locator('[data-testid="deploy-diff"]')
    diff.wait_for(state="visible", timeout=5_000)
    assert "与基准代次 #4" in diff.inner_text()
    assert page.locator('[data-testid="deploy-diff-params"]').is_visible()
    assert page.locator('[data-testid="deploy-diff-book"]').is_visible()

    page.locator('[data-testid="btn-validate"]').click()
    page.wait_for_selector('[data-testid="validate-result"][data-valid="true"][data-current="true"]', timeout=5_000)

    run_axe_strict(page)
    probes.assert_clean(page)
