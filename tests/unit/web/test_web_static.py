"""Static assets: vendor pinning, zero data: URIs, Pico icon overrides, CSP-safe HTML/JS, single vendor entry."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[3] / "packages" / "qp-web" / "src" / "qp_web" / "static"
VENDOR = STATIC / "vendor"
PINNED = {
    "preact-htm.standalone.module.js": "72284e8e9079c87817145df1110f74e8a2aa040b2fc384922e18dfcb46fc1fd7",
    "pico.min.css": "fbc9a63fc9fc9f72d12fd7fc9806e11fa9f77ae4f9cad146b27003a1119ba3db",
}
DATA_URI = re.compile(r"data:\s*[a-z]+/[a-z0-9.+-]+\s*[;,]", re.I)
PICO_ICONS = {"checkbox", "minus", "chevron", "date", "time", "search", "close", "loading", "valid", "invalid"}


def own_files(*suffixes: str) -> list[Path]:
    return sorted(p for p in STATIC.rglob("*") if p.is_file() and VENDOR not in p.parents and p.suffix in suffixes)


def js_files() -> list[Path]:
    return own_files(".js")


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------- vendor


def test_vendor_files_match_pinned_sha256() -> None:
    for name, digest in PINNED.items():
        assert sha(VENDOR / name) == digest, name


def test_vendor_dir_contains_only_manifest_entries() -> None:
    manifest = json.loads((VENDOR / "MANIFEST.json").read_text(encoding="utf-8"))
    listed = {f["file"] for f in manifest["files"]}
    present = {p.name for p in VENDOR.iterdir() if p.is_file() and p.name != "MANIFEST.json"}
    assert listed == present == set(PINNED)


def test_manifest_records_url_version_license_and_hash() -> None:
    manifest = json.loads((VENDOR / "MANIFEST.json").read_text(encoding="utf-8"))
    for entry in manifest["files"]:
        path = VENDOR / entry["file"]
        assert entry["sha256"] == sha(path) == PINNED[entry["file"]]
        assert entry["bytes"] == path.stat().st_size
        assert entry["url"].startswith("https://unpkg.com/")
        assert entry["version"] in entry["url"]
        assert entry["licenses"]
        for lic in entry["licenses"]:
            assert lic["name"] in {"MIT", "Apache-2.0"}
            assert (VENDOR / lic["file"]).read_text(encoding="utf-8").strip()


def test_vendor_js_has_no_imports_or_eval() -> None:
    text = (VENDOR / "preact-htm.standalone.module.js").read_text(encoding="utf-8")
    assert not re.search(r"\bimport\s*[\(\"'{*]|\bimport\s+\w", text)
    assert "eval(" not in text and "new Function" not in text


# ---------------------------------------------------------------- data: URIs and Pico icon overrides


@pytest.mark.parametrize("path", own_files(".css", ".html", ".js", ".svg", ".json"), ids=lambda p: p.name)
def test_no_data_uri_in_own_static_files(path: Path) -> None:
    assert not DATA_URI.search(path.read_text(encoding="utf-8"))


def _pico_data_icon_vars() -> set[str]:
    css = (VENDOR / "pico.min.css").read_text(encoding="utf-8")
    names = set(re.findall(r"--pico-icon-([a-z-]+):\s*url\(\s*[\"']?data:", css))
    assert css.count("data:") == 14
    return names


def _bridge_icon_overrides() -> dict[str, str]:
    css = (STATIC / "styles" / "pico-bridge.css").read_text(encoding="utf-8")
    block = re.search(r"html:root\[data-theme\]\s*\{(.*?)\}", css, re.S)
    assert block is not None
    return dict(re.findall(r"--pico-icon-([a-z-]+):\s*url\(\"([^\"]+)\"\)", block.group(1)))


def test_every_pico_data_icon_is_overridden_with_same_origin_svg() -> None:
    vendor_names = _pico_data_icon_vars()
    assert vendor_names == PICO_ICONS
    overrides = _bridge_icon_overrides()
    assert set(overrides) == vendor_names
    for name, url in overrides.items():
        assert url == f"/static/icons/pico-{name}.svg"
        svg = (STATIC / "icons" / f"pico-{name}.svg").read_text(encoding="utf-8")
        assert svg.startswith("<svg ") and "<script" not in svg and "href" not in svg


def test_bridge_selector_beats_pico_specificity() -> None:
    css = (STATIC / "styles" / "pico-bridge.css").read_text(encoding="utf-8")
    selectors = re.findall(r"^([^\s{/*][^{]*)\{", css, re.M)
    assert [s.strip() for s in selectors] == ["html:root[data-theme]"]


# ---------------------------------------------------------------- HTML shell


def test_index_html_is_csp_clean() -> None:
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert re.search(r'<html lang="zh-CN" data-theme="warm-minimal"', html)
    assert '<meta name="color-scheme" content="light">' in html
    scripts = re.findall(r"<script\b([^>]*)>(.*?)</script>", html, re.S)
    assert scripts == [(' type="module" src="/static/js/main.js"', "")]
    assert "<style" not in html and " style=" not in html
    assert not re.search(r"\son[a-z]+=", html)
    assert html.count("data-theme") == 1
    for ref in re.findall(r'(?:href|src)="([^"]+)"', html):
        assert ref.startswith("/static/"), ref


def test_stylesheet_order() -> None:
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    sheets = re.findall(r'<link rel="stylesheet" href="([^"]+)">', html)
    assert sheets == [
        "/static/vendor/pico.min.css",
        "/static/styles/tokens.css",
        "/static/styles/themes.css",
        "/static/styles/pico-bridge.css",
        "/static/styles/components.css",
    ]


URL_RE = re.compile(r"(?:https?:)?//[A-Za-z0-9.-]+\.[a-z]{2,}")


@pytest.mark.parametrize("path", own_files(".css", ".html", ".js", ".json"), ids=lambda p: p.name)
def test_no_external_urls(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert not URL_RE.search(text), URL_RE.search(text)


SVG_FORBIDDEN = (r"<style", r"<foreignObject", r"\bon[a-z]+\s*=", r"href", r"url\(", r"@import", r"<!ENTITY", r"<image")


@pytest.mark.parametrize("path", own_files(".svg"), ids=lambda p: p.name)
def test_svg_only_namespace_url(path: Path) -> None:
    text = path.read_text(encoding="utf-8").replace('xmlns="http://www.w3.org/2000/svg"', "")
    assert "http" not in text and "<script" not in text
    for pattern in SVG_FORBIDDEN:
        assert not re.search(pattern, text, re.IGNORECASE), pattern


# ---------------------------------------------------------------- JS module hygiene

IMPORT_RE = re.compile(r"""(?:^|\n)\s*(?:import|export)\b[^;'"]*?from\s*['"]([^'"]+)['"]""")


@pytest.mark.parametrize("path", js_files(), ids=lambda p: p.relative_to(STATIC).as_posix())
def test_js_specifiers_are_relative(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    for spec in IMPORT_RE.findall(text):
        assert spec.startswith(("./", "../")), spec
        target = (path.parent / spec).resolve()
        assert target.is_file(), spec
        assert STATIC in target.parents


def test_vendor_bundle_referenced_only_by_preact_shim() -> None:
    users = [p.relative_to(STATIC).as_posix() for p in js_files() if "preact-htm.standalone" in p.read_text("utf-8")]
    assert users == ["js/lib/preact.js"]


@pytest.mark.parametrize("path", js_files(), ids=lambda p: p.relative_to(STATIC).as_posix())
def test_js_forbidden_constructs(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    for pattern in (
        r"\bimport\s*\(",
        r"innerHTML",
        r"dangerouslySetInnerHTML",
        r"\beval\s*\(",
        r"new\s+Function\b",
        r"importmap",
        r"style=\$\{['\"`]",
        r"document\.write",
        r"document\.cookie",
    ):
        assert not re.search(pattern, text), pattern


@pytest.mark.parametrize("path", js_files(), ids=lambda p: p.relative_to(STATIC).as_posix())
def test_numeric_conversions_confined_to_pure_lib(path: Path) -> None:
    rel = path.relative_to(STATIC).as_posix()
    hits = re.findall(
        r"\b(?:Number|BigInt|parseInt|parseFloat)\s*\(|\bNumber\.parse(?:Int|Float)\b", path.read_text("utf-8")
    )
    if rel in NUMERIC_LIB:
        return
    assert hits == [], rel


# Pure formatter / clock / parser modules: the only places a wire integer may become a Number or BigInt.
NUMERIC_LIB = frozenset(f"js/lib/{n}.js" for n in ("decimal", "time", "sse", "jsonl", "restore"))


@pytest.mark.parametrize("path", js_files(), ids=lambda p: p.relative_to(STATIC).as_posix())
def test_data_theme_written_only_on_html_root(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    rel = path.relative_to(STATIC).as_posix()
    if rel == "js/lib/theme.js":
        assert "root?.setAttribute('data-theme'" in text
        return
    assert "data-theme" not in text


def test_data_uri_pattern_detects_real_uris() -> None:
    assert DATA_URI.search('url("data:image/svg+xml,%3Csvg")')
    assert DATA_URI.search("data:text/html;base64,AAAA")
    assert not DATA_URI.search("{ data: undefined }")


@pytest.mark.parametrize("name", ["components.css", "pico-bridge.css"])
def test_components_consume_tokens_only(name: str) -> None:
    text = (STATIC / "styles" / name).read_text(encoding="utf-8")
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", text)


def test_no_dark_scheme_hook_in_own_css() -> None:
    for path in own_files(".css"):
        assert "prefers-color-scheme" not in path.read_text(encoding="utf-8"), path.name


def test_mime_table_covers_every_servable_file() -> None:
    from qp_web.assets import MIME_TYPES, load_assets

    suffixes = {p.suffix for p in STATIC.rglob("*") if p.is_file()}
    assert suffixes <= set(MIME_TYPES)
    table = load_assets()
    files = {p.relative_to(STATIC).as_posix() for p in STATIC.rglob("*") if p.is_file()}
    assert set(table.assets) == files
    assert load_assets().build_id == table.build_id
