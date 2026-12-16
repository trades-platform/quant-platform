"""Theme Registry and WCAG-locked semantic tokens (ARCH-FINAL §6.4), plus Gateway dark-theme isolation."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

STYLES = Path(__file__).resolve().parents[3] / "packages" / "qp-web" / "src" / "qp_web" / "static" / "styles"
THEME_JS = STYLES.parent / "js" / "lib" / "theme.js"

APPEARANCE = {
    "--bg", "--panel", "--panel-hd", "--line", "--line-strong", "--fg", "--fg2", "--strip-bg",
    "--topbar-bg", "--topbar-fg", "--topbar-line", "--nav-active-bg", "--nav-active-fg", "--nav-active-bar",
    "--brand-bg", "--brand-fg",
}  # fmt: skip
GATEWAY_BG = "#0d1117"


def _blocks(css: str) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for selector, body in re.findall(r"([^{}]+)\{([^}]*)\}", re.sub(r"/\*.*?\*/", "", css, flags=re.S)):
        decls = dict(re.findall(r"(--[a-z0-9-]+)\s*:\s*([^;]+);", body))
        for sel in selector.split(","):
            out.setdefault(sel.strip(), {}).update({k: v.strip() for k, v in decls.items()})
    return out


LOCKED = _blocks((STYLES / "tokens.css").read_text(encoding="utf-8"))[":root"]
THEME_BLOCKS = _blocks((STYLES / "themes.css").read_text(encoding="utf-8"))
THEMES = {
    m.group(1): THEME_BLOCKS[m.group(0)]
    for sel in THEME_BLOCKS
    if (m := re.fullmatch(r'html:root\[data-theme="([a-z-]+)"\]', sel))
}


def lum(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    assert len(h) == 6, hex_color
    chans = [int(h[i : i + 2], 16) / 255 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in chans]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast(a: str, b: str) -> float:
    la, lb = sorted((lum(a), lum(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def tok(theme: dict[str, str], name: str) -> str:
    value = theme.get(name, LOCKED.get(name))
    assert value is not None and value.startswith("#"), name
    return value


def test_locked_values() -> None:
    assert LOCKED["--warn"] == "#92400e"
    assert LOCKED["--down"] == "#047857"
    assert LOCKED["--up"] == "#dc2626"


def test_registry_ids_match_css_presets() -> None:
    js_ids = re.findall(r"id: '([a-z-]+)'", THEME_JS.read_text(encoding="utf-8"))
    assert js_ids == ["warm-minimal", "warm-charcoal", "porcelain-slate", "warm-oat-gold"]
    assert set(THEMES) == set(js_ids)
    assert "dark" not in js_ids and "light" not in js_ids
    assert "DEFAULT_THEME = 'warm-minimal'" in THEME_JS.read_text(encoding="utf-8")


def test_presets_define_exactly_the_appearance_layer() -> None:
    for name, theme in THEMES.items():
        assert set(theme) == APPEARANCE, name
    assert not set(LOCKED) & APPEARANCE
    assert THEME_BLOCKS[":root"] == THEMES["warm-minimal"]


@pytest.mark.parametrize("theme_id", ["warm-minimal", "warm-charcoal", "porcelain-slate", "warm-oat-gold"])
def test_gateway_isolation_light_canvas(theme_id: str) -> None:
    theme = THEMES[theme_id]
    for name in ("--bg", "--panel", "--panel-hd"):
        assert lum(theme[name]) > 0.7, (theme_id, name)
        assert contrast(theme[name], GATEWAY_BG) > 14, (theme_id, name)


TEXT_PAIRS = [
    ("--fg", "--bg"), ("--fg", "--panel"), ("--fg", "--panel-hd"),
    ("--fg2", "--bg"), ("--fg2", "--panel"), ("--fg2", "--panel-hd"),
    ("--topbar-fg", "--topbar-bg"), ("--nav-active-fg", "--nav-active-bg"), ("--brand-fg", "--brand-bg"),
    ("--stale-fg", "--panel-hd"), ("--stale-fg", "--panel"),
    ("--warn", "--bg"), ("--warn", "--panel"), ("--warn", "--panel-hd"),
    ("--down", "--bg"), ("--down", "--panel"),
    ("--up", "--panel"),
    ("--danger", "--panel"), ("--ok", "--panel"), ("--unknown", "--panel"), ("--focus", "--panel"),
]  # fmt: skip

BADGE_PAIRS = [
    ("--ok", "--ok-bg"), ("--warn", "--warn-bg"), ("--danger", "--danger-bg"), ("--unknown", "--unknown-bg"),
    ("--unknown-ink", "--unknown"), ("--danger-ink", "--danger"),
    ("--hold-fg", "--hold-bg-a"), ("--hold-fg", "--hold-bg-b"),
    ("--stale-fg", "--stale-bg"), ("--disabled-fg", "--disabled-bg"), ("--unobserved-fg", "--unobserved-bg"),
    ("--warn", "--ok-bg"), ("--warn", "--danger-bg"), ("--warn", "--unknown-bg"),
]  # fmt: skip


@pytest.mark.parametrize("theme_id", ["warm-minimal", "warm-charcoal", "porcelain-slate", "warm-oat-gold"])
@pytest.mark.parametrize(("fg", "bg"), TEXT_PAIRS + BADGE_PAIRS)
def test_text_contrast_at_least_4_5(theme_id: str, fg: str, bg: str) -> None:
    theme = THEMES[theme_id]
    ratio = contrast(tok(theme, fg), tok(theme, bg))
    assert ratio >= 4.5, f"{theme_id}: {fg} on {bg} = {ratio:.3f}"


def test_up_fails_off_panel_so_usage_stays_restricted() -> None:
    # Guards the rule "--up as text only on --panel": if someone relaxes it, this documents why it is wrong.
    assert contrast(LOCKED["--up"], THEMES["warm-minimal"]["--bg"]) < 4.5
    assert contrast("#059669", "#ffffff") < 4.5
    assert contrast("#b45309", "#fef08a") < 4.5


def test_direction_colours_are_neutralised_on_header_backgrounds() -> None:
    # --down on warm-oat-gold --panel-hd is 4.498:1 and --up fails on every --panel-hd, so card headers and
    # table heads must render direction numbers in --fg (direction is still carried by glyph/label).
    assert contrast(LOCKED["--down"], THEMES["warm-oat-gold"]["--panel-hd"]) < 4.5
    css = (STYLES / "components.css").read_text(encoding="utf-8")
    rule = re.search(r"\.qp-card > header \.num\.up,[^{]*\{([^}]*)\}", css)
    assert rule is not None and "color: var(--fg)" in rule.group(1)
    for sel in (".qp-card > header .num.down", ".qp-grid thead .num.up", ".qp-grid thead .num.down"):
        assert sel in css


def test_status_colours_are_distinct_hues() -> None:
    swatches = [LOCKED[n] for n in ("--ok", "--warn", "--danger", "--unknown", "--stale-fg", "--hold-fg")]
    assert len(set(swatches)) == len(swatches)
