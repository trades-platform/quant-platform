"""Capture §5.3.2 deterministic screenshot baselines into tests/web/e2e/screens/ using Playwright + screens_helper."""

from __future__ import annotations

import contextlib
import sys
from collections.abc import Iterator
from pathlib import Path

from playwright.sync_api import Browser, BrowserContext, Page, sync_playwright
from tests.web.e2e.conftest import ProbeRecorder, launch_chromium
from tests.web.e2e.fixtures import VALID_BOOK_CONFIG_JSON
from tests.web.e2e.harness import HarnessServer
from tests.web.e2e.screens_helper import (
    STABLE_CONTEXT_KWARGS,
    verify_l0_isolation_pixels,
    wait_settled_for_screenshot,
)

SCREENS_DIR = Path(__file__).resolve().with_name("screens")


@contextlib.contextmanager
def _probed_page(
    browser: Browser,
    base_url: str,
    *,
    theme: str = "warm-paper",
    viewport: tuple[int, int] = (1280, 800),
    allow_http: tuple[int, ...] = (),
    grant_clipboard: bool = False,
) -> Iterator[tuple[Page, ProbeRecorder, BrowserContext]]:
    kwargs = dict(STABLE_CONTEXT_KWARGS)
    kwargs["viewport"] = {"width": viewport[0], "height": viewport[1]}
    ctx = browser.new_context(**kwargs)
    if grant_clipboard:
        ctx.grant_permissions(["clipboard-read", "clipboard-write"], origin=base_url)
    page = ctx.new_page()
    probes = ProbeRecorder(allowed_origin=f"{base_url}/")
    if allow_http:
        probes.allow_http_console_status(*allow_http)
    probes.attach(page)
    page.add_init_script(f"localStorage.setItem('qp.web.theme', '{theme}');")
    try:
        yield page, probes, ctx
        probes.assert_clean(page)
    finally:
        ctx.close()


def _snap(
    page: Page,
    name: str,
    *,
    full_page: bool = True,
    expected_transport: str | None = "stream",
    wait_settled: bool = True,
) -> Path:
    if wait_settled:
        wait_settled_for_screenshot(page, expected_transport=expected_transport)
    else:
        page.wait_for_selector('html[data-qp-ready="1"]', timeout=10_000)
        if expected_transport is not None:
            page.wait_for_selector(f'html[data-qp-transport="{expected_transport}"]', timeout=10_000)
        page.mouse.move(0, 0)
        page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    dst = SCREENS_DIR / name
    dst.parent.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(dst), full_page=full_page)
    return dst


def _capture_l0_and_states(browser: Browser) -> list[Path]:
    out: list[Path] = []

    # S-L0 + S-STATES(healthy) + S-TOUCH(healthy)
    with HarnessServer("healthy", freeze_clock=True) as srv:
        for theme in ("warm-paper", "warm-charcoal"):
            with _probed_page(browser, srv.base_url, theme=theme, viewport=(1920, 1080)) as (page, _, _):
                page.goto(f"{srv.base_url}/", wait_until="domcontentloaded")
                png = _snap(page, f"s-l0-{theme}-1920x1080.png", full_page=False)
                verify_l0_isolation_pixels(png, theme, canvas_xy=(1880, 76), strip_xy=(100, 1))
                out.append(png)

        with _probed_page(browser, srv.base_url, theme="warm-paper", viewport=(1280, 800)) as (page, _, _):
            page.goto(f"{srv.base_url}/", wait_until="domcontentloaded")
            out.append(_snap(page, "s-states-healthy-paper-1280x800.png"))

        with _probed_page(browser, srv.base_url, theme="warm-paper", viewport=(375, 812)) as (page, _, _):
            page.goto(f"{srv.base_url}/", wait_until="domcontentloaded")
            out.append(_snap(page, "s-touch-healthy-paper-375x812.png"))
            page.locator(".qp-drawer-btn").click()
            page.locator('dialog[data-testid="nav-drawer"][open]').wait_for(state="visible", timeout=5_000)
            out.append(_snap(page, "s-touch-drawer-paper-375x812.png", full_page=False))

        with _probed_page(browser, srv.base_url, theme="warm-paper", viewport=(768, 1024)) as (page, _, _):
            page.goto(f"{srv.base_url}/", wait_until="domcontentloaded")
            out.append(_snap(page, "s-touch-healthy-paper-768x1024.png"))

    # S-STATES(stale, hold-stale, offline-*, stopped-clean, capacity, subs-clipped, draining) + S-W5d
    for scenario, fname, allow, transport, settled, themes in (
        ("stale", "s-states-stale", (503,), "stream", False, ("warm-paper",)),
        ("hold-stale", "s-states-hold-stale", (503,), "stream", False, ("warm-paper", "warm-charcoal")),
        ("offline-not-running", "s-states-offline-not-running", (503,), None, False, ("warm-paper",)),
        ("offline-lost", "s-states-offline-lost", (503,), None, False, ("warm-paper",)),
        ("stopped-clean", "s-states-stopped-clean", (503,), None, False, ("warm-paper",)),
        ("capacity", "s-states-capacity", (), "capacity", False, ("warm-paper",)),
        ("subs-clipped", "s-states-subs-clipped", (400,), "stream", True, ("warm-paper",)),
        ("draining", "s-states-draining", (), "stream", True, ("warm-paper",)),
    ):
        with HarnessServer(scenario, freeze_clock=True) as srv:
            for theme in themes:
                tag = "paper" if theme == "warm-paper" else "charcoal"
                with _probed_page(browser, srv.base_url, theme=theme, allow_http=allow) as (page, _, _):
                    page.goto(f"{srv.base_url}/", wait_until="domcontentloaded")
                    if scenario == "hold-stale":
                        page.locator('[data-testid="manual-hold-banner"]').wait_for(state="visible", timeout=10_000)
                    out.append(
                        _snap(
                            page,
                            f"{fname}-{tag}-1280x800.png",
                            expected_transport=transport,
                            wait_settled=settled,
                        )
                    )
            if scenario == "draining":
                # S-W5d: /control under DRAINING
                with _probed_page(browser, srv.base_url, theme="warm-paper") as (page, _, _):
                    page.goto(f"{srv.base_url}/control", wait_until="domcontentloaded")
                    wait_settled_for_screenshot(page, expected_transport="stream")
                    page.locator('[data-testid="pause-write-bar"] select').select_option("acc_alpha")
                    out.append(_snap(page, "s-w5d-draining-control-paper-1280x800.png"))

    return out


def _capture_w5_and_touch_unknown(browser: Browser) -> list[Path]:
    out: list[Path] = []

    # S-W5a + S-TOUCH(unknown@768x1024)
    with HarnessServer("unknown", freeze_clock=True) as srv:
        for theme, vp, fname in (
            ("warm-paper", (1280, 800), "s-w5a-unknown-dock-paper-1280x800.png"),
            ("warm-charcoal", (1280, 800), "s-w5a-unknown-dock-charcoal-1280x800.png"),
            ("warm-paper", (375, 812), "s-w5a-unknown-dock-paper-375x812.png"),
            ("warm-paper", (768, 1024), "s-touch-unknown-paper-768x1024.png"),
        ):
            with _probed_page(browser, srv.base_url, theme=theme, viewport=vp, allow_http=(502,)) as (page, _, _):
                page.goto(f"{srv.base_url}/control", wait_until="domcontentloaded")
                wait_settled_for_screenshot(page, expected_transport="stream")
                page.locator('[data-testid="pause-write-bar"] select').select_option("acc_alpha")
                page.locator('[data-testid="write-freeze"] button').click()
                dlg = page.locator('dialog[data-testid="confirm-freeze"][open]')
                dlg.wait_for(state="visible", timeout=5_000)
                dlg.locator('[data-testid="confirm-submit"]').click()
                dlg.locator('[data-testid="confirm-result"]').wait_for(state="visible", timeout=10_000)
                dlg.locator('[data-testid="confirm-done"]').click()
                dlg.wait_for(state="detached", timeout=5_000)
                page.locator('[data-testid="receipt-dock"][data-unknown="true"]').wait_for(
                    state="visible", timeout=5_000
                )
                out.append(_snap(page, fname, full_page=False))

    # S-W5b: resume-manual confirmable (P & C) + digest mismatch (P)
    with HarnessServer("resume-manual", freeze_clock=True) as srv:
        for theme in ("warm-paper", "warm-charcoal"):
            tag = "paper" if theme == "warm-paper" else "charcoal"
            srv.set_resume_digest_mismatch(False)
            with _probed_page(browser, srv.base_url, theme=theme) as (page, _, _):
                page.goto(f"{srv.base_url}/control", wait_until="domcontentloaded")
                wait_settled_for_screenshot(page, expected_transport="stream")
                page.locator('[data-testid="resume-p-manual-01"] button').click()
                dlg = page.locator('dialog[data-testid="resume-manual"][open]')
                dlg.wait_for(state="visible", timeout=5_000)
                dlg.locator('[data-testid="resume-pinned-digest"]').wait_for(state="visible", timeout=5_000)
                out.append(_snap(page, f"s-w5b-resume-ok-{tag}-1280x800.png", full_page=False))
                if theme == "warm-paper":
                    srv.set_resume_digest_mismatch(True)
                    dlg.locator("button.qp-chip-btn").first.click()
                    dlg.locator('[data-testid="confirm-ack"]').check()
                    dlg.locator('[data-testid="confirm-submit"]').click()
                    dlg.locator('[data-testid="resume-digest-changed"]').wait_for(state="visible", timeout=5_000)
                    out.append(_snap(page, "s-w5b-resume-mismatch-paper-1280x800.png", full_page=False))

    # S-W5c: cli-only SHUTDOWN CliCommandCard + copy notice
    with HarnessServer("cli-only", freeze_clock=True) as srv:
        for theme in ("warm-paper", "warm-charcoal"):
            tag = "paper" if theme == "warm-paper" else "charcoal"
            with _probed_page(browser, srv.base_url, theme=theme, grant_clipboard=True) as (page, _, _):
                page.goto(f"{srv.base_url}/control", wait_until="domcontentloaded")
                wait_settled_for_screenshot(page, expected_transport="stream")
                card = page.locator('[data-testid="pause-cli"] [data-testid="cli-command-card"]').first
                card.wait_for(state="visible", timeout=5_000)
                card.get_by_role("button", name="复制命令").click()
                card.locator('[role="status"]').wait_for(state="visible", timeout=5_000)
                out.append(_snap(page, f"s-w5c-cli-only-{tag}-1280x800.png", full_page=False))

    return out


def _capture_w6_and_bigint(browser: Browser) -> list[Path]:
    out: list[Path] = []

    # S-W6: last-run confirm dialog + 2nd-item-failed summary (P/C 1280x800 & P 1920x1080)
    for theme, vp, snap_confirm, fname in (
        ("warm-paper", (1280, 800), True, "s-w6-last-run-failed-paper-1280x800.png"),
        ("warm-charcoal", (1280, 800), False, "s-w6-last-run-failed-charcoal-1280x800.png"),
        ("warm-paper", (1920, 1080), False, "s-w6-last-run-failed-paper-1920x1080.png"),
    ):
        with HarnessServer("last-run", freeze_clock=True) as srv:
            with _probed_page(browser, srv.base_url, theme=theme, viewport=vp, allow_http=(409,)) as (page, _, _):
                page.goto(f"{srv.base_url}/strategies", wait_until="domcontentloaded")
                wait_settled_for_screenshot(page, expected_transport="stream")
                page.locator('[data-testid="btn-serial-restore"]').click()
                dlg = page.locator('dialog[data-testid="serial-restore-confirm"][open]')
                dlg.wait_for(state="visible", timeout=5_000)
                if snap_confirm:
                    out.append(_snap(page, "s-w6-last-run-confirm-paper-1280x800.png", full_page=False))
                dlg.locator('[data-testid="confirm-ack"]').check()
                dlg.locator('[data-testid="confirm-submit"]').click()
                dlg.wait_for(state="detached", timeout=5_000)
                page.locator('[data-testid="restore-summary"][data-tone="failed"]').wait_for(
                    state="visible", timeout=10_000
                )
                out.append(_snap(page, fname))

    # S-BIGINT: /orders at 1920x1080
    with HarnessServer("big-int", freeze_clock=True) as srv:
        with _probed_page(browser, srv.base_url, theme="warm-paper", viewport=(1920, 1080)) as (page, _, _):
            page.goto(f"{srv.base_url}/orders", wait_until="domcontentloaded")
            out.append(_snap(page, "s-bigint-orders-paper-1920x1080.png"))

    return out


def _capture_w7(browser: Browser) -> list[Path]:
    out: list[Path] = []

    # Failed build-env shot on Step ②
    with HarnessServer("wizard", freeze_clock=True) as srv:
        srv.set_deploy_build_mode("fail")
        with _probed_page(browser, srv.base_url, theme="warm-paper") as (page, _, _):
            page.goto(f"{srv.base_url}/strategies/new", wait_until="domcontentloaded")
            wait_settled_for_screenshot(page, expected_transport="stream")
            page.locator('[data-testid="input-strategy-id"]').fill("beta_fail")
            page.locator('[data-testid="select-wheel"]').select_option("alpha_meanrev-1.2.0-py3-none-any.whl")
            page.locator('[data-testid="wizard-next"]').click()
            page.locator('[data-testid="btn-build-env"]').click()
            page.locator('[data-testid="build-failed"]').wait_for(state="visible", timeout=10_000)
            out.append(_snap(page, "s-w7-step2-build-failed-paper-1280x800.png"))

    # Full 8-step walkthrough for warm-paper + key steps ③⑥⑧ for warm-charcoal
    for theme in ("warm-paper", "warm-charcoal"):
        tag = "paper" if theme == "warm-paper" else "charcoal"
        with HarnessServer("wizard", freeze_clock=True) as srv:
            if theme == "warm-paper":
                srv.set_deploy_build_mode("hold_running")
            with _probed_page(browser, srv.base_url, theme=theme) as (page, _, _):
                page.goto(f"{srv.base_url}/strategies/new", wait_until="domcontentloaded")
                wait_settled_for_screenshot(page, expected_transport="stream")
                page.locator('[data-testid="input-strategy-id"]').fill("beta_trend")
                page.locator('[data-testid="select-wheel"]').select_option("alpha_meanrev-1.2.0-py3-none-any.whl")
                page.locator('[data-testid="wizard-next"]').click()

                if theme == "warm-paper":
                    page.locator('[data-testid="btn-build-env"]').click()
                    page.locator('[data-testid="build-job"] [data-job-state="RUNNING"]').wait_for(
                        state="visible", timeout=10_000
                    )
                    out.append(_snap(page, "s-w7-step2-build-running-paper-1280x800.png"))
                    # Reload -> capture draft recovery banner
                    page.reload(wait_until="domcontentloaded")
                    page.locator('[data-testid="draft-restored-banner"]').wait_for(state="visible", timeout=10_000)
                    out.append(_snap(page, "s-w7-draft-restored-paper-1280x800.png"))
                    page.locator('[data-testid="btn-keep-draft"]').click()
                    srv.release_deploy_build("succeed")
                    page.locator('[data-testid="build-job"] [data-job-state="SUCCEEDED"]').wait_for(
                        state="visible", timeout=10_000
                    )
                else:
                    page.locator('[data-testid="select-env"]').select_option("f1" * 32)
                    page.locator('[data-testid="btn-use-env"]').click()

                # Step ③: check-params + TriggerPlanPanel
                page.locator('[data-testid="wizard-next"]').click()
                page.locator('[data-testid="editor-params"] textarea').fill('{"lookback": 30, "threshold": 1.8}')
                page.locator('[data-testid="btn-check-params"]').click()
                page.locator('[data-testid="check-result"][data-ok="true"][data-current="true"]').wait_for(
                    state="visible", timeout=10_000
                )
                out.append(_snap(page, f"s-w7-step3-trigger-plan-{tag}-1280x800.png"))

                # Step ④: BookConfig
                page.locator('[data-testid="wizard-next"]').click()
                page.locator('[data-testid="editor-book"] textarea').fill(VALID_BOOK_CONFIG_JSON)
                page.locator('[data-testid="wizard-next"]').click()

                # Step ⑤: validate error (paper) then valid
                if theme == "warm-paper":
                    srv.set_validate_mode("error")
                    page.locator('[data-testid="btn-validate"]').click()
                    page.locator('[data-testid="validate-result"][data-valid="false"]').wait_for(
                        state="visible", timeout=5_000
                    )
                    out.append(_snap(page, "s-w7-step5-validate-error-paper-1280x800.png"))
                srv.set_validate_mode("ok")
                page.locator('[data-testid="btn-validate"]').click()
                page.locator('[data-testid="validate-result"][data-valid="true"][data-current="true"]').wait_for(
                    state="visible", timeout=5_000
                )

                # Step ⑥: deploy ConfirmWrite
                page.locator('[data-testid="wizard-next"]').click()
                page.locator('[data-testid="btn-open-deploy"]').click()
                dlg6 = page.locator('dialog[data-testid="confirm-deploy"][open]')
                dlg6.wait_for(state="visible", timeout=5_000)
                out.append(_snap(page, f"s-w7-step6-deploy-confirm-{tag}-1280x800.png", full_page=False))
                dlg6.locator("input.qp-input").fill("baseline-register")
                dlg6.locator('[data-testid="confirm-submit"]').click()
                dlg6.locator('[data-testid="confirm-result"]').wait_for(state="visible", timeout=5_000)
                dlg6.locator('[data-testid="confirm-done"]').click()
                dlg6.wait_for(state="detached", timeout=5_000)

                # Step ⑦: switch ConfirmWrite
                page.wait_for_function(
                    "() => !document.querySelector('[data-testid=\"wizard-next\"]')?.disabled", timeout=10_000
                )
                page.locator('[data-testid="wizard-next"]').click()
                page.locator('[data-testid="btn-open-switch"]').click()
                dlg7 = page.locator('dialog[data-testid="confirm-switch"][open]')
                dlg7.wait_for(state="visible", timeout=5_000)
                if theme == "warm-paper":
                    out.append(_snap(page, "s-w7-step7-switch-confirm-paper-1280x800.png", full_page=False))
                dlg7.locator('[data-testid="confirm-ack"]').check()
                dlg7.locator('[data-testid="confirm-submit"]').click()
                dlg7.locator('[data-testid="confirm-result"]').wait_for(state="visible", timeout=5_000)
                dlg7.locator('[data-testid="confirm-done"]').click()
                dlg7.wait_for(state="detached", timeout=5_000)

                # Step ⑧: start ConfirmWrite + passed trigger warning
                page.wait_for_function(
                    "() => !document.querySelector('[data-testid=\"wizard-next\"]')?.disabled", timeout=10_000
                )
                page.locator('[data-testid="wizard-next"]').click()
                page.locator('[data-testid="passed-trigger-warning"]').wait_for(state="visible", timeout=5_000)
                page.locator('[data-testid="btn-open-start"]').click()
                dlg8 = page.locator('dialog[data-testid="confirm-start"][open]')
                dlg8.wait_for(state="visible", timeout=5_000)
                out.append(_snap(page, f"s-w7-step8-start-confirm-{tag}-1280x800.png", full_page=False))

    return out


def main() -> int:
    SCREENS_DIR.mkdir(parents=True, exist_ok=True)
    captured: list[Path] = []
    with sync_playwright() as pw:
        browser, _bin = launch_chromium(pw)
        try:
            captured.extend(_capture_l0_and_states(browser))
            captured.extend(_capture_w5_and_touch_unknown(browser))
            captured.extend(_capture_w6_and_bigint(browser))
            captured.extend(_capture_w7(browser))
        finally:
            browser.close()
    sys.stdout.write(f"CAPTURED {len(captured)} baseline PNGs -> {SCREENS_DIR}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
