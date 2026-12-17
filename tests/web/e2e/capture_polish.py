"""Capture the 6 high-fidelity overview polish screenshots with strict CSP/error/network probes."""

from __future__ import annotations

import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import Browser, Page, Playwright, sync_playwright

REPO = Path(__file__).resolve().parents[3]
OUT = REPO / "packages" / "qp-web" / "frontend" / "test-results" / "screens" / "polish"


def _wait_health(port: int, scenario: str, timeout_s: float = 15.0) -> None:
    import json

    deadline = time.monotonic() + timeout_s
    url = f"http://127.0.0.1:{port}/api/meta"
    wanted = {"not_running", "unresponsive"} if scenario == "hold-stale" else {"live"}
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as resp:  # noqa: S310
                if resp.status == 200:
                    doc = json.loads(resp.read())
                    if doc.get("exec", {}).get("state") in wanted:
                        return
        except OSError:
            pass
        time.sleep(0.15)
    raise RuntimeError(f"harness on port {port} did not reach state={wanted}")


def _attach_probes(page: Page, port: int) -> dict[str, list[str]]:
    hits: dict[str, list[str]] = {"csp": [], "pageerror": [], "console": [], "external": [], "bad_static": []}
    page.add_init_script(
        "window.__qpCsp = []; document.addEventListener('securitypolicyviolation', "
        "(e) => window.__qpCsp.push(e.violatedDirective + ':' + e.blockedURI));"
    )
    page.on("pageerror", lambda err: hits["pageerror"].append(str(err)))
    page.on("console", lambda msg: hits["console"].append(msg.text) if msg.type == "error" else None)

    def _on_response(resp: object) -> None:
        url = getattr(resp, "url", "")
        status = getattr(resp, "status", 200)
        headers = getattr(resp, "headers", {})
        if not url.startswith(f"http://127.0.0.1:{port}/"):
            hits["external"].append(url)
        if "/static/" in url and (status == 404 or "text/html" in headers.get("content-type", "")):
            hits["bad_static"].append(f"{status} {url}")

    page.on("response", _on_response)
    return hits


def _launch_chromium(p: Playwright) -> Browser:
    chromium = p.chromium
    try:
        return chromium.launch(headless=True)
    except Exception:
        cache = Path.home() / ".cache" / "ms-playwright"
        candidates = sorted(cache.glob("chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell"))
        if not candidates:
            raise
        return chromium.launch(headless=True, executable_path=str(candidates[-1]))


def _capture_set(port: int, scenario: str, tasks: list[tuple[str, str, bool, tuple[int, int]]]) -> None:
    proc = subprocess.Popen(  # noqa: S603
        [sys.executable, "-m", "tests.web.e2e.harness", "--port", str(port), "--scenario", scenario],
        cwd=REPO,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        _wait_health(port, scenario)
        with sync_playwright() as p:
            browser = _launch_chromium(p)
            for fname, theme, open_resume, (w, h) in tasks:
                ctx = browser.new_context(
                    viewport={"width": w, "height": h},
                    device_scale_factor=1,
                    locale="zh-CN",
                    timezone_id="Asia/Shanghai",
                    reduced_motion="reduce",
                    color_scheme="light",
                )
                page = ctx.new_page()
                probes = _attach_probes(page, port)
                page.add_init_script(f"localStorage.setItem('qp.web.theme', '{theme}');")
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_selector('html[data-qp-ready="1"]', timeout=10_000)
                page.wait_for_selector('html[data-qp-settled="1"]', timeout=10_000)
                if scenario == "hold-stale":
                    page.wait_for_selector('[data-testid="manual-hold-banner"]', timeout=10_000)
                if open_resume:
                    page.click('[data-testid="btn-open-resume-preview"]')
                    page.wait_for_selector('dialog.qp-dialog[open]', timeout=5_000)
                    page.wait_for_timeout(450)
                page.mouse.move(0, 0)
                page.wait_for_timeout(150)
                csp = page.evaluate("() => window.__qpCsp")
                probes["csp"].extend(csp)
                out_path = OUT / fname
                page.screenshot(path=str(out_path), full_page=not open_resume)
                ctx.close()
                for kind, vals in probes.items():
                    if vals:
                        raise AssertionError(f"{fname} failed probe {kind}: {vals}")
            browser.close()
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    _capture_set(
        28790,
        "healthy",
        [
            ("01-overview-warm-paper.png", "warm-paper", False, (1440, 900)),
            ("02-overview-warm-charcoal.png", "warm-charcoal", False, (1440, 900)),
            ("05-tier-a-resume-warm-paper.png", "warm-paper", True, (1440, 900)),
            ("06-tier-a-resume-warm-charcoal.png", "warm-charcoal", True, (1440, 900)),
            ("07-overview-paper-1280x800.png", "warm-paper", False, (1280, 800)),
        ],
    )
    _capture_set(
        28791,
        "hold-stale",
        [
            ("03-overview-hold-stale-paper.png", "warm-paper", False, (1440, 900)),
            ("04-overview-hold-stale-charcoal.png", "warm-charcoal", False, (1440, 900)),
        ],
    )
    sys.stdout.write(f"CAPTURED 7 PNGs OK -> {OUT}\n")


if __name__ == "__main__":
    main()
