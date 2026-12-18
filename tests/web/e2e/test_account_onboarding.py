"""E2E: /accounts 「托管接入与审批」 against real qp-web + the real `qp account` CLI (Tier-A dialog, qp.toml append,
restart / rollback guidance)."""

from __future__ import annotations

import tomllib
from collections.abc import Callable
from typing import Any

from playwright.sync_api import Page, expect
from tests.web.e2e.conftest import ProbeRecorder, run_axe_strict, wait_qp_ready
from tests.web.e2e.harness import HarnessServer


def test_account_onboarding_tier_a_writes_qp_toml_and_shows_restart_guidance(
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, ProbeRecorder, Any]],
) -> None:
    srv = start_harness("healthy", account_onboarding=True)
    page, probes, _ctx = open_probed_page(srv.base_url, viewport=(1280, 900))
    page.goto(f"{srv.base_url}/accounts", wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")

    section = page.locator('[data-testid="account-onboarding"]')
    expect(section.locator('[data-testid="onboard-discovery"]')).to_contain_text("UNOBSERVED")
    manual = section.locator('[data-testid="onboard-manual"]')
    expect(manual).to_be_enabled(timeout=10_000)
    manual.click()

    dlg = page.locator('dialog[data-testid="onboard-dialog"][open]')
    dlg.wait_for(state="visible", timeout=5_000)
    assert dlg.get_attribute("data-tier") == "A"
    expect(dlg.locator('[data-testid="onboard-cancel"]')).to_be_focused()
    expect(dlg.locator('[data-testid="onboard-submit"]')).to_be_disabled()
    expect(dlg).to_contain_text("qpd-FIXTURE")
    run_axe_strict(page)

    dlg.locator('[data-testid="onboard-account-id"]').fill("acc_new")
    dlg.get_by_label("STOCK", exact=True).check()
    dlg.locator('[data-testid="onboard-entity-id"]').fill("ent_cn_2")
    dlg.get_by_label("资本上限", exact=False).fill("250000")
    dlg.get_by_label("BUY", exact=True).check()
    dlg.get_by_label("SELL", exact=True).check()
    dlg.locator('[data-testid="onboard-fee-ack"]').check()
    dlg.locator('[data-testid="onboard-gateway-ack"]').check()
    dlg.locator('[data-testid="onboard-typed"]').fill("acc_new")
    dlg.locator('[data-testid="onboard-submit"]').click()
    expect(dlg.locator('[data-testid="onboard-result"]')).to_have_attribute("data-outcome", "WRITTEN", timeout=15_000)

    doc = tomllib.loads((srv.qp_home / "qp.toml").read_text(encoding="utf-8"))
    assert doc["exec"]["accounts"][-1] == {
        "account_id": "acc_new",
        "account_type": "STOCK",
        "entity_id": "ent_cn_2",
        "capital_cap_e4": 2_500_000_000,
        "enabled_biz": ["BUY", "SELL"],
    }

    dlg.locator('[data-testid="onboard-done"]').click()
    banner = section.locator('[data-testid="onboard-restart-banner"]')
    expect(banner).to_contain_text("qp.toml 已写入新账户 acc_new", timeout=10_000)
    expect(banner).to_contain_text("qp down && qp up --accept-config")
    expect(banner).to_contain_text("qp account rollback --to ")
    run_axe_strict(page)
    probes.assert_clean(page)


def test_accounts_page_without_onboarding_tool_shows_how_to_enable_it(
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, ProbeRecorder, Any]],
) -> None:
    srv = start_harness("healthy")
    page, probes, _ctx = open_probed_page(srv.base_url)
    page.goto(f"{srv.base_url}/accounts", wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")
    note = page.locator('[data-testid="onboard-unavailable"]')
    expect(note).to_contain_text("[web].account_onboarding = true")
    assert page.locator('[data-testid="onboard-manual"]').count() == 0
    probes.assert_clean(page)
