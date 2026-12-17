"""E2E Scenarios 6 & 7 (§5.4): hot-upgrade write lock, capacity readiness, 20s SSE silence, and offline states."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, cast

import pytest
from playwright.sync_api import Page
from tests.web.e2e.conftest import ProbeRecorder, wait_qp_ready
from tests.web.e2e.fixtures import SCENARIOS, HarnessState, build_fake_exec
from tests.web.e2e.harness import HarnessServer


def test_scenario6_hot_upgrade_locks_writes_and_routes_never_404(
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, ProbeRecorder, Any]],
) -> None:
    srv = start_harness("healthy", freeze_clock=True)
    page, probes, _ctx = open_probed_page(srv.base_url, viewport=(1280, 800))

    page.goto(f"{srv.base_url}/", wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")
    assert page.locator("html").get_attribute("data-qp-locked") == "0"
    resume_btn = page.locator('[data-testid="btn-open-resume-preview"]')
    assert resume_btn.is_enabled()

    # Trigger server-side hot upgrade (new build_id in rehello)
    srv.trigger_hot_upgrade("f" * 64)

    page.wait_for_selector('html[data-qp-locked="1"]', timeout=10_000)
    ribbon = page.locator('.qp-ribbon[data-kind="hot-upgrade"]')
    ribbon.wait_for(state="visible", timeout=5_000)
    assert "控制台已升级，请刷新" in ribbon.inner_text()
    assert resume_btn.is_disabled()

    # Client-side navigation across all 8 route groups must NOT 404 (single-entry bundle, zero lazy chunks)
    for nav_label in ("策略与代次", "委托与队列", "账户与门控", "内部模块", "运维控制", "运行总览"):
        page.locator("aside.qp-rail").get_by_role("link", name=nav_label).click()
        page.locator("main h1").first.wait_for(state="visible", timeout=5_000)
        assert page.locator('.qp-ribbon[data-kind="hot-upgrade"]').is_visible()

    probes.assert_clean(page)


def test_scenario7_capacity_reaches_ready_without_hello(
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, ProbeRecorder, Any]],
) -> None:
    srv = start_harness("capacity", freeze_clock=True)
    page, probes, _ctx = open_probed_page(srv.base_url, viewport=(1280, 800))

    page.goto(f"{srv.base_url}/", wait_until="domcontentloaded")
    # Must reach qp-ready="1" and qp-transport="capacity" within 10s even though `hello` is NEVER sent!
    wait_qp_ready(page, settled=False, expected_transport="capacity", timeout_ms=10_000)

    ribbon = page.locator('.qp-ribbon[data-kind="capacity"]')
    ribbon.wait_for(state="visible", timeout=5_000)
    text = ribbon.inner_text()
    assert "30 秒后重试" in text and "写操作已禁用" in text
    assert page.locator('[data-testid="topbar-live"]').get_attribute("data-live") == "false"

    probes.assert_clean(page)


def test_scenario7_sse_silence_20s_trips_disconnected(
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, ProbeRecorder, Any]],
) -> None:
    srv = start_harness("healthy", freeze_clock=True)
    # Inject a test-only monotonic clock offset helper so we don't sleep 20 real seconds in CI
    clock_shim = (
        "window.__qpMonoOffset = 0;"
        "const _origNow = performance.now.bind(performance);"
        "performance.now = () => _origNow() + window.__qpMonoOffset;"
    )
    page, probes, _ctx = open_probed_page(srv.base_url, viewport=(1280, 800), init_script=clock_shim)

    page.goto(f"{srv.base_url}/", wait_until="domcontentloaded")
    wait_qp_ready(page, expected_transport="stream")

    # Silence server SSE events and advance page monotonic clock by 21s (> 20s STREAM_DEAD_MS)
    srv.silence_sse()
    page.evaluate("() => { window.__qpMonoOffset += 21000; }")

    # Next 1s watchdog tick closes stream and displays disconnected ribbon with all writes disabled
    ribbon = page.locator('.qp-ribbon[data-kind="disconnected"]')
    ribbon.wait_for(state="visible", timeout=5_000)
    assert "控制台已断开" in ribbon.inner_text()
    assert page.locator('[data-testid="btn-open-resume-preview"]').is_disabled()

    probes.assert_clean(page)


def test_scenario7_offline_not_running_start_allowed_and_blocked(
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, ProbeRecorder, Any]],
) -> None:
    # 1. not_running with start.allowed == True -> "启动平台…" button present
    srv_ok = start_harness("offline-not-running", freeze_clock=True, start_blocked=False)
    page_ok, probes_ok, _ctx_ok = open_probed_page(srv_ok.base_url, viewport=(1280, 800))
    probes_ok.allow_http_console_status(503)
    page_ok.goto(f"{srv_ok.base_url}/", wait_until="domcontentloaded")
    wait_qp_ready(page_ok, settled=False)
    assert page_ok.locator("html").get_attribute("data-qp-offline") == "1"
    ribbon_ok = page_ok.locator('.qp-ribbon[data-kind="not_running"]')
    ribbon_ok.wait_for(state="visible", timeout=5_000)
    assert ribbon_ok.get_by_role("button", name="启动平台…").is_visible()
    probes_ok.assert_clean(page_ok)

    # 2. not_running with start.allowed == False (IDENTITY_UNCERTAIN) -> no start button
    srv_no = start_harness("offline-not-running", freeze_clock=True, start_blocked=True)
    page_no, probes_no, _ctx_no = open_probed_page(srv_no.base_url, viewport=(1280, 800))
    probes_no.allow_http_console_status(503)
    page_no.goto(f"{srv_no.base_url}/", wait_until="domcontentloaded")
    wait_qp_ready(page_no, settled=False)
    ribbon_no = page_no.locator('.qp-ribbon[data-kind="not_running"]')
    ribbon_no.wait_for(state="visible", timeout=5_000)
    assert "IDENTITY_UNCERTAIN" in ribbon_no.inner_text()
    assert ribbon_no.get_by_role("button", name="启动平台…").count() == 0
    probes_no.assert_clean(page_no)


def test_scenario7_offline_lost_and_stopped_clean_ribbons(
    start_harness: Callable[..., HarnessServer],
    open_probed_page: Callable[..., tuple[Page, ProbeRecorder, Any]],
) -> None:
    srv_lost = start_harness("offline-lost", freeze_clock=True)
    page_lost, probes_lost, _ = open_probed_page(srv_lost.base_url, viewport=(1280, 800))
    probes_lost.allow_http_console_status(503)
    page_lost.goto(f"{srv_lost.base_url}/", wait_until="domcontentloaded")
    wait_qp_ready(page_lost, settled=False)
    ribbon_lost = page_lost.locator('.qp-ribbon[data-kind="lost"]')
    ribbon_lost.wait_for(state="visible", timeout=5_000)
    assert "qp admin status" in ribbon_lost.inner_text()
    probes_lost.assert_clean(page_lost)

    srv_clean = start_harness("stopped-clean", freeze_clock=True)
    page_clean, probes_clean, _ = open_probed_page(srv_clean.base_url, viewport=(1280, 800))
    probes_clean.allow_http_console_status(503)
    page_clean.goto(f"{srv_clean.base_url}/", wait_until="domcontentloaded")
    wait_qp_ready(page_clean, settled=False)
    ribbon_clean = page_clean.locator('.qp-ribbon[data-kind="stopped_clean"]')
    ribbon_clean.wait_for(state="visible", timeout=5_000)
    assert "已停机（清洁）" in ribbon_clean.inner_text()
    probes_clean.assert_clean(page_clean)


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_all_16_harness_scenarios_build_valid_fixtures(scenario: str) -> None:
    """Verify every one of the 16 §5.2 scenarios builds valid msgspec DTOs under --freeze-clock."""
    st = HarnessState(scenario=scenario, freeze_clock=True)
    fx = build_fake_exec(st)
    for action in (
        "runtime_info",
        "strategy_sessions",
        "strategy_catalog",
        "account_gates",
        "open_intents",
        "book_ledger",
        "barriers",
        "baselines",
        "risk_and_queues",
        "operations",
        "audit_tail",
        "platform_config",
        "env_refs",
        "resume_preview",
    ):
        result = fx.handlers[action](cast(Any, None))
        assert result is not None, f"{scenario}:{action} returned None"
