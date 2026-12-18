"""Playwright E2E fixtures: Chromium discovery, 5 mandatory probes, readiness wait, and axe-core (§5.4)."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Browser, BrowserContext, Page, Playwright, Route, sync_playwright
from tests.web.e2e.harness import HarnessServer
from tests.web.e2e.screens_helper import STABLE_CONTEXT_KWARGS

REPO_ROOT = Path(__file__).resolve().parents[3]
AXE_JS_PATH = REPO_ROOT / "packages" / "qp-web" / "frontend" / "node_modules" / "axe-core" / "axe.min.js"


def find_cached_chromium() -> Path | None:
    cache = Path.home() / ".cache" / "ms-playwright"
    patterns = (
        "chromium-*/chrome-linux/chrome",
        "chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell",
    )
    for pat in patterns:
        candidates = sorted(cache.glob(pat))
        if candidates:
            return candidates[-1]
    return None


def launch_chromium(pw: Playwright) -> tuple[Browser, str]:
    """Launch headless Chromium, falling back to cached ms-playwright binary if needed."""
    try:
        return pw.chromium.launch(headless=True), "default-playwright-chromium"
    except Exception:
        cached = find_cached_chromium()
        if cached is None:
            pytest.skip("Playwright Chromium binary is not installed (run `playwright install chromium`)")
        return pw.chromium.launch(headless=True, executable_path=str(cached)), str(cached)


@dataclass
class ProbeRecorder:
    """5 mandatory E2E probes (§5.4): any non-zero count fails the test."""

    allowed_origin: str
    csp: list[str] = field(default_factory=list)
    pageerror: list[str] = field(default_factory=list)
    console_error: list[str] = field(default_factory=list)
    external_requests: list[str] = field(default_factory=list)
    bad_static: list[str] = field(default_factory=list)
    allowed_http_console_statuses: set[int] = field(default_factory=set)

    def allow_http_console_status(self, *statuses: int) -> None:
        """Allow Chromium's automatic HTTP-status console message in intentionally degraded scenarios."""
        self.allowed_http_console_statuses.update(statuses)

    def _is_expected_http_console(self, text: str) -> bool:
        if not self.allowed_http_console_statuses:
            return False
        return any(
            f"Failed to load resource: the server responded with a status of {code}" in text
            for code in self.allowed_http_console_statuses
        )

    def attach(self, page: Page) -> None:
        # Probe 1: securitypolicyviolation (init script injected via CDP, unaffected by page CSP)
        page.add_init_script(
            "window.__qpCspViolations = [];"
            "document.addEventListener('securitypolicyviolation', (e) => {"
            "  window.__qpCspViolations.push(e.violatedDirective + ':' + e.blockedURI);"
            "});"
        )
        # Probe 2: pageerror
        page.on("pageerror", lambda err: self.pageerror.append(str(err)))
        # Probe 3: console.error
        page.on(
            "console",
            lambda msg: (
                self.console_error.append(msg.text)
                if msg.type == "error" and not self._is_expected_http_console(msg.text)
                else None
            ),
        )

        # Probe 4: any request outside http://127.0.0.1:<port>/ (except file:// for L0 ref if allowed)
        def _route_all(route: Route) -> None:
            url = route.request.url
            if url.startswith(self.allowed_origin) or url.startswith("about:") or url.startswith("file://"):
                route.continue_()
            else:
                self.external_requests.append(url)
                route.abort("blockedbyclient")

        page.route("**/*", _route_all)

        # Probe 5: /static/** 404 or content-type: text/html (prevents public assets falling back to spa())
        def _on_response(resp: Any) -> None:
            url: str = getattr(resp, "url", "")
            status: int = getattr(resp, "status", 200)
            headers: dict[str, str] = getattr(resp, "headers", {})
            if "/static/" in url and not url.endswith("/static/index.html"):
                ctype = headers.get("content-type", "").lower()
                if status == 404 or "text/html" in ctype:
                    self.bad_static.append(f"{status} {ctype} {url}")

        page.on("response", _on_response)

    def collect_csp(self, page: Page) -> None:
        if page.is_closed():
            return
        with contextlib.suppress(Exception):
            vals: list[str] = page.evaluate("() => window.__qpCspViolations || []")
            self.csp.extend(vals)

    def assert_clean(self, page: Page) -> None:
        self.collect_csp(page)
        failures: dict[str, list[str]] = {}
        if self.csp:
            failures["securitypolicyviolation"] = list(self.csp)
        if self.pageerror:
            failures["pageerror"] = list(self.pageerror)
        if self.console_error:
            failures["console.error"] = list(self.console_error)
        if self.external_requests:
            failures["external_requests"] = list(self.external_requests)
        if self.bad_static:
            failures["bad_static"] = list(self.bad_static)
        assert not failures, f"Mandatory E2E probes failed: {failures}"


def wait_qp_ready(
    page: Page,
    *,
    settled: bool = True,
    expected_transport: str | None = None,
    timeout_ms: int = 10_000,
) -> None:
    """Wait for qp-web DOM readiness markers (NEVER uses networkidle because SSE stays open)."""
    page.wait_for_selector('html[data-qp-ready="1"]', timeout=timeout_ms)
    if expected_transport is not None:
        page.wait_for_selector(f'html[data-qp-transport="{expected_transport}"]', timeout=timeout_ms)
    if settled:
        page.wait_for_selector('html[data-qp-settled="1"]', timeout=timeout_ms)


def run_axe_strict(page: Page) -> list[dict[str, Any]]:
    """Inject local axe-core via CDP evaluate and assert 0 serious/critical violations (§5.4)."""
    assert AXE_JS_PATH.is_file(), f"axe-core not found at {AXE_JS_PATH} (run npm ci in packages/qp-web/frontend)"
    axe_src = AXE_JS_PATH.read_text(encoding="utf-8")
    page.evaluate(axe_src)
    result: dict[str, Any] = page.evaluate("() => window.axe.run(document)")
    violations: list[dict[str, Any]] = result.get("violations", [])
    bad = [v for v in violations if v.get("impact") in {"serious", "critical"}]
    assert not bad, f"axe-core reported {len(bad)} serious/critical violations: " + "; ".join(
        f"{v.get('id')}({v.get('impact')}): {v.get('help')}" for v in bad
    )
    return violations


@pytest.fixture(scope="session")
def e2e_browser() -> Iterator[Browser]:
    with sync_playwright() as pw:
        browser, _binary = launch_chromium(pw)
        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture
def start_harness() -> Iterator[Callable[..., HarnessServer]]:
    """Factory fixture starting an isolated HarnessServer on an ephemeral loopback port."""
    started: list[HarnessServer] = []

    def _start(
        scenario: str = "healthy",
        *,
        freeze_clock: bool = False,
        start_blocked: bool = False,
        welcome_lifecycle_state: Any = None,
        account_onboarding: bool = False,
    ) -> HarnessServer:
        srv = HarnessServer(
            scenario,
            freeze_clock=freeze_clock,
            start_blocked=start_blocked,
            welcome_lifecycle_state=welcome_lifecycle_state,
            account_onboarding=account_onboarding,
        )
        srv.start()
        started.append(srv)
        return srv

    try:
        yield _start
    finally:
        for srv in reversed(started):
            srv.stop()


@pytest.fixture
def open_probed_page(
    e2e_browser: Browser,
) -> Iterator[Callable[..., tuple[Page, ProbeRecorder, BrowserContext]]]:
    """Open a Playwright page with all 5 mandatory probes attached and auto-verified on teardown."""
    opened: list[tuple[Page, ProbeRecorder, BrowserContext]] = []

    def _open(
        base_url: str,
        *,
        viewport: tuple[int, int] = (1280, 800),
        color_scheme: str = "light",
        init_script: str | None = None,
    ) -> tuple[Page, ProbeRecorder, BrowserContext]:
        kwargs = dict(STABLE_CONTEXT_KWARGS)
        kwargs["viewport"] = {"width": viewport[0], "height": viewport[1]}
        kwargs["color_scheme"] = color_scheme
        ctx = e2e_browser.new_context(**kwargs)
        page = ctx.new_page()
        probes = ProbeRecorder(allowed_origin=f"{base_url}/")
        probes.attach(page)
        if init_script:
            page.add_init_script(init_script)
        opened.append((page, probes, ctx))
        return page, probes, ctx

    try:
        yield _open
    finally:
        errors: list[AssertionError] = []
        for page, probes, ctx in reversed(opened):
            try:
                probes.assert_clean(page)
            except AssertionError as exc:
                errors.append(exc)
            finally:
                ctx.close()
        if errors:
            raise errors[0]
