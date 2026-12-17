"""Built static output and frontend sources: manifest freshness, output shape, CSP-safe HTML and source fences.

The browser console is built by Vite from `packages/qp-web/frontend/` into `qp_web/static/` and committed. These
checks need no Node: `build-manifest.json` records the lockfile and source digests the output was built from, so a
source or dependency change without a rebuild fails here on every OS.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
FRONTEND = REPO / "packages" / "qp-web" / "frontend"
STATIC = REPO / "packages" / "qp-web" / "src" / "qp_web" / "static"
MANIFEST_NAME = "build-manifest.json"
MANIFEST = json.loads((STATIC / MANIFEST_NAME).read_text(encoding="utf-8"))

# Must match scripts/check-dist.mjs.
SOURCE_ROOTS = ("index.html", "public", "src", "package.json", "vite.config.ts", "eslint.config.js")
LOCKFILE_DENYLIST = (
    "react-remove-scroll", "react-remove-scroll-bar", "react-style-singleton", "use-sidecar", "sonner", "vaul",
    "input-otp", "cmdk", "radix-ui", "@radix-ui/react-dialog", "@radix-ui/react-alert-dialog",
    "@radix-ui/react-popover", "@radix-ui/react-select", "@radix-ui/react-dropdown-menu", "@radix-ui/react-menu",
    "@radix-ui/react-context-menu", "@radix-ui/react-menubar", "@radix-ui/react-navigation-menu",
    "@radix-ui/react-scroll-area", "lightweight-charts", "lightweight-charts-react-components", "tw-animate-css",
    "vite-plugin-singlefile", "framer-motion", "motion", "gsap", "lenis", "@studio-freight/lenis",
)
DATA_URI = re.compile(r"data:\s*[a-z]+/[a-z0-9.+-]+\s*[;,]", re.I)
KIB = 1024


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def static_keys() -> list[str]:
    return sorted(p.relative_to(STATIC).as_posix() for p in STATIC.rglob("*") if p.is_file())


def source_files() -> list[str]:
    roots = [*SOURCE_ROOTS, *(p.name for p in FRONTEND.glob("tsconfig*.json"))]
    out: set[str] = set()
    for root in roots:
        path = FRONTEND / root
        files = [p for p in path.rglob("*") if p.is_file()] if path.is_dir() else [path]
        out.update(p.relative_to(FRONTEND).as_posix() for p in files)
    return sorted(f for f in out if not re.search(r"\.test\.tsx?$", f))


def own_sources(*suffixes: str) -> list[Path]:
    return sorted(
        p for p in (FRONTEND / "src").rglob("*") if p.is_file() and p.suffix in suffixes and ".test." not in p.name
    )


# ---------------------------------------------------------------- manifest (stale-build detection)


def test_manifest_lockfile_digest_is_current() -> None:
    assert MANIFEST["lockfile_sha256"] == sha256((FRONTEND / "package-lock.json").read_bytes()), (
        "package-lock.json changed without a rebuild: run `npm run build` in packages/qp-web/frontend and commit"
    )


def test_manifest_source_digest_is_current() -> None:
    lines = "".join(f"{rel}\0{sha256((FRONTEND / rel).read_bytes())}\n" for rel in source_files())
    assert MANIFEST["source_sha256"] == sha256(lines.encode("utf-8")), (
        "frontend sources changed without a rebuild: run `npm run build` in packages/qp-web/frontend and commit"
    )


def test_manifest_lists_every_built_file_with_its_digest() -> None:
    files = MANIFEST["files"]
    assert sorted(files) == [k for k in static_keys() if k != MANIFEST_NAME]
    for key, entry in files.items():
        body = (STATIC / key).read_bytes()
        assert entry == {"bytes": len(body), "sha256": sha256(body)}, key


# ---------------------------------------------------------------- output shape


def test_output_is_exactly_the_expected_file_set() -> None:
    keys = static_keys()
    js = [k for k in keys if re.fullmatch(r"assets/index-[A-Za-z0-9_-]+\.js", k)]
    css = [k for k in keys if re.fullmatch(r"assets/index-[A-Za-z0-9_-]+\.css", k)]
    assert len(js) == 1 and len(css) == 1
    expected = {"index.html", "theme-init.js", "favicon.svg", "THIRD-PARTY-LICENSES.md", MANIFEST_NAME, *js, *css}
    assert set(keys) == expected


def test_file_sizes_stay_far_below_the_text_scan_limit() -> None:
    for key in static_keys():
        size = (STATIC / key).stat().st_size
        assert size < KIB * KIB, key
        if key.startswith("assets/") and key.endswith(".js"):
            assert size <= 900 * KIB
        if key.endswith(".css"):
            assert size <= 200 * KIB


def test_mime_table_covers_every_built_file() -> None:
    from qp_web.assets import MIME_TYPES, load_assets

    assert {Path(k).suffix for k in static_keys()} <= set(MIME_TYPES)
    assert sorted(load_assets().assets) == static_keys()


def test_index_html_is_csp_clean_and_references_only_built_files() -> None:
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    scripts = re.findall(r"<script\b([^>]*)>(.*?)</script>", html, re.S)
    assert [body.strip() for _, body in scripts] == ["", ""]
    assert scripts[0][0] == ' src="/static/theme-init.js"'
    assert re.fullmatch(r' type="module" crossorigin src="/static/assets/index-[A-Za-z0-9_-]+\.js"', scripts[1][0])
    assert "<style" not in html and " style=" not in html
    assert not re.search(r"\son[a-z]+=", html)
    assert '<html lang="zh-CN" data-theme="warm-paper" data-density="standard">' in html
    refs = re.findall(r'(?:href|src)="([^"]+)"', html)
    assert "/static/favicon.svg" in refs
    for ref in refs:
        assert ref.startswith("/static/"), ref
        assert (STATIC / ref.removeprefix("/static/")).is_file(), ref


@pytest.mark.parametrize("key", [k for k in static_keys() if k.endswith((".js", ".css", ".html", ".svg"))])
def test_no_data_uri_in_built_files(key: str) -> None:
    assert not DATA_URI.search((STATIC / key).read_text(encoding="utf-8"))


@pytest.mark.parametrize("key", [k for k in static_keys() if k.endswith((".css", ".html"))])
def test_no_external_url_outside_comments(key: str) -> None:
    text = (STATIC / key).read_text(encoding="utf-8")
    live = re.sub(r"<!--.*?-->", "", re.sub(r"/\*.*?\*/", "", text, flags=re.S), flags=re.S)
    assert not re.search(r"https?://", live, re.I)


def test_favicon_is_an_inert_svg() -> None:
    svg = (STATIC / "favicon.svg").read_text(encoding="utf-8").replace('xmlns="http://www.w3.org/2000/svg"', "")
    for pattern in (r"<script", r"<style", r"<foreignObject", r"\bon[a-z]+\s*=", r"href", r"url\(", r"http"):
        assert not re.search(pattern, svg, re.I), pattern


def test_theme_init_is_an_es5_classic_script_that_ignores_the_os_theme() -> None:
    text = (FRONTEND / "public" / "theme-init.js").read_text(encoding="utf-8")
    assert (STATIC / "theme-init.js").read_text(encoding="utf-8") == text
    for pattern in (r"\bimport\b", r"\bexport\b", r"\blet\b", r"\bconst\b", r"=>", "matchMedia", "prefers-color"):
        assert not re.search(pattern, text), pattern
    assert set(re.findall(r"getItem\('([^']+)'\)", text)) == {"qp.web.theme", "qp.web.density"}


# ---------------------------------------------------------------- dependency and source fences


def test_lockfile_has_no_denied_packages() -> None:
    lock = json.loads((FRONTEND / "package-lock.json").read_text(encoding="utf-8"))
    names = {re.sub(r"^.*node_modules/", "", key) for key in lock["packages"] if key}
    assert sorted(names & set(LOCKFILE_DENYLIST)) == []


def test_dependencies_use_exact_versions() -> None:
    pkg = json.loads((FRONTEND / "package.json").read_text(encoding="utf-8"))
    specs = {**pkg["dependencies"], **pkg["devDependencies"]}
    assert all(re.fullmatch(r"\d+\.\d+\.\d+", v) for v in specs.values()), "dependencies must be exact versions"


SOURCE_FORBIDDEN = (
    r"dangerouslySetInnerHTML", r"\binnerHTML\b", r"\bouterHTML\b", r"insertAdjacentHTML", r"\beval\s*\(",
    r"new\s+Function\b", r"document\.cookie", r"document\.write", r"\bimport\s*\(", r"<style\b",
    r"prefers-color-scheme", r"matchMedia",
)


@pytest.mark.parametrize("path", own_sources(".ts", ".tsx", ".css"), ids=lambda p: p.relative_to(FRONTEND).as_posix())
def test_source_csp_fence(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    for pattern in SOURCE_FORBIDDEN:
        assert not re.search(pattern, text), pattern
    assert not DATA_URI.search(text)


@pytest.mark.parametrize("path", own_sources(".ts", ".tsx", ".css"), ids=lambda p: p.relative_to(FRONTEND).as_posix())
def test_colours_are_defined_only_in_tokens_css(path: Path) -> None:
    if path.name == "tokens.css":
        return
    text = re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf-8"), flags=re.S)
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", text)
    assert not re.search(r"\b(?:rgb|hsl|oklch)a?\(", text)


@pytest.mark.parametrize("path", own_sources(".ts", ".tsx"), ids=lambda p: p.relative_to(FRONTEND).as_posix())
def test_data_theme_written_only_by_the_theme_modules(path: Path) -> None:
    if path.relative_to(FRONTEND).as_posix() == "src/lib/theme.ts":
        return
    assert "data-theme" not in path.read_text(encoding="utf-8")
