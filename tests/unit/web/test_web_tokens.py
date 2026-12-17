"""Design tokens: the authoritative two-theme colour table, real component pairings (WCAG) and Gateway isolation.

`packages/qp-web/frontend/src/styles/tokens.css` is the only place colours are defined. These tests parse it (no
Node needed) and check: both themes define the same variables, every value equals the locked table, every real
foreground/background pairing used by a component meets its contrast threshold, and the dark theme can never be
mistaken for the Gateway terminal (#0D1117).
"""

from __future__ import annotations

import colorsys
import math
import re
from pathlib import Path

import pytest

FRONTEND = Path(__file__).resolve().parents[3] / "packages" / "qp-web" / "frontend"
TOKENS = FRONTEND / "src" / "styles" / "tokens.css"
THEMES = ("warm-paper", "warm-charcoal")
GATEWAY_CANVAS = "#0D1117"

# The locked table (light, dark). Any change here must be a deliberate design decision.
LOCKED: dict[str, tuple[str, str]] = {
    "bg": ("#FAF9F5", "#25211C"),
    "surface": ("#FFFEF9", "#2D2924"),
    "surface-2": ("#F3EEE4", "#36312B"),
    "sunken": ("#ECE6DA", "#1F1C18"),
    "line": ("#D7CFC4", "#4A433B"),
    "ctl-border": ("#8C8175", "#8A7F72"),
    "fg": ("#202023", "#F3ECE2"),
    "fg-2": ("#574F48", "#CBBFB0"),
    "fg-3": ("#6B6259", "#AFA292"),
    "fg-disabled": ("#857B70", "#8C8276"),
    "brand": ("#A53B1D", "#F0A283"),
    "brand-hover": ("#8E3118", "#F7BEA5"),
    "on-brand": ("#FFF8EC", "#25211C"),
    "strip": ("#A53B1D", "#D9673F"),
    "seal": ("#A53B1D", "#E0714A"),
    "seal-fg": ("#FFF8EC", "#1B1814"),
    "focus": ("#A53B1D", "#F2C879"),
    "primary": ("#202023", "#F3ECE2"),
    "primary-hover": ("#3A3836", "#DDD3C5"),
    "on-primary": ("#FAF9F5", "#25211C"),
    "up": ("#C21F26", "#FF8A82"),
    "down": ("#04704F", "#4FD69C"),
    "ok": ("#17683B", "#8FE0AE"),
    "ok-bg": ("#E6F2E9", "#183A28"),
    "warn": ("#8A4B0B", "#F2C879"),
    "warn-bg": ("#FBF0D2", "#3D2F17"),
    "danger": ("#8F1D23", "#FFA8A2"),
    "danger-bg": ("#FBE7E5", "#45211F"),
    "on-danger": ("#FFF8EC", "#25211C"),
    "unknown": ("#6D3BA5", "#D1B6FF"),
    "unknown-bg": ("#EEE7FA", "#31263F"),
    "stale-fg": ("#5F5A54", "#C2B7A9"),
    "stale-bg": ("#ECE7DF", "#36312B"),
    "stale-border": ("#7A7268", "#8A7F72"),
    "hold-fg": ("#8F1D23", "#FFB4AE"),
    "hold-border": ("#B4232B", "#FF8A82"),
    "hold-a": ("#FFF8F5", "#45211F"),
    "hold-b": ("#F3D6D2", "#36201D"),
}
NON_HEX = {"scrim", "shadow"}

BASES = ("bg", "surface", "surface-2")
TEXT_ON_BASES = (
    "fg", "fg-2", "fg-3", "brand", "brand-hover", "up", "down",
    "ok", "warn", "danger", "unknown", "stale-fg", "hold-fg",
)
# (group, foreground, backgrounds, minimum ratio): every pairing a component actually renders.
PAIRS: list[tuple[str, str, tuple[str, ...], float]] = [
    *(("text/base", fg, BASES, 4.5) for fg in TEXT_ON_BASES),
    *(("text/input", fg, ("sunken",), 4.5) for fg in ("fg", "fg-2", "fg-3")),
    *(
        ("text/pair", fg, (bg,), 4.5)
        for fg, bg in (
            ("on-brand", "brand"), ("on-primary", "primary"), ("on-primary", "primary-hover"),
            ("on-danger", "danger"), ("seal-fg", "seal"), ("ok", "ok-bg"), ("warn", "warn-bg"),
            ("danger", "danger-bg"), ("unknown", "unknown-bg"), ("stale-fg", "stale-bg"), ("hold-fg", "hold-a"),
            ("hold-fg", "hold-b"), ("fg", "stale-bg"), ("up", "stale-bg"), ("down", "stale-bg"),
        )
    ),
    ("disabled", "fg-disabled", ("sunken", "surface", "surface-2"), 3.0),
    ("nontext/ctl-border", "ctl-border", ("bg", "surface", "surface-2", "sunken"), 3.0),
    ("nontext/focus-ring", "focus", ("bg", "surface", "surface-2", "sunken"), 3.0),
    ("nontext/button-edge", "primary", BASES, 3.0),
    ("nontext/button-edge", "danger", ("surface",), 3.0),
    ("nontext/strip", "strip", ("bg", "surface"), 3.0),
    ("nontext/seal", "seal", ("surface", "bg"), 3.0),
    ("nontext/nav-rail", "brand", ("surface-2",), 3.0),
    ("nontext/stale-border", "stale-border", ("stale-bg", "bg", "surface"), 3.0),
    ("nontext/hold-border", "hold-border", ("hold-a", "hold-b", "bg", "surface"), 3.0),
    *(("nontext/status-edge", s, (f"{s}-bg", "surface"), 3.0) for s in ("ok", "warn", "danger", "unknown")),
    ("nontext/tier-a-rail", "danger", ("surface",), 3.0),
]
EXPECTED_PAIR_COUNT = 186


def _blocks(css: str) -> dict[str, dict[str, str]]:
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    out: dict[str, dict[str, str]] = {}
    for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
        decls = dict(re.findall(r"--([a-z0-9-]+)\s*:\s*([^;]+);", body))
        out[sel.strip()] = {k: v.strip() for k, v in decls.items()}
    return out


BLOCKS = _blocks(TOKENS.read_text(encoding="utf-8"))
THEME_VARS = {t: BLOCKS[f':root[data-theme="{t}"]'] for t in THEMES}


def _rgb(hex_: str) -> tuple[int, int, int]:
    h = hex_.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _luminance(hex_: str) -> float:
    def channel(v: int) -> float:
        c = v / 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = _rgb(hex_)
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def contrast(a: str, b: str) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _pair_cases() -> list[tuple[str, str, str, str, float]]:
    return [(t, group, fg, bg, lim) for t in THEMES for group, fg, bgs, lim in PAIRS for bg in bgs]


def test_both_themes_define_the_same_variables() -> None:
    assert set(THEME_VARS["warm-paper"]) == set(THEME_VARS["warm-charcoal"]) == set(LOCKED) | NON_HEX


@pytest.mark.parametrize("theme", THEMES)
def test_locked_values(theme: str) -> None:
    idx = THEMES.index(theme)
    actual = {k: v.upper() for k, v in THEME_VARS[theme].items() if k not in NON_HEX}
    assert actual == {k: v[idx].upper() for k, v in LOCKED.items()}


def test_color_scheme_follows_the_theme() -> None:
    raw = TOKENS.read_text(encoding="utf-8")
    assert re.search(r':root\[data-theme="warm-charcoal"\]\s*\{\s*color-scheme:\s*dark;', raw)
    assert re.search(r':root\[data-theme="warm-paper"\]\s*\{\s*color-scheme:\s*light;', raw)


def test_pairing_table_covers_every_real_pairing() -> None:
    assert len(_pair_cases()) == EXPECTED_PAIR_COUNT


@pytest.mark.parametrize(("theme", "group", "fg", "bg", "minimum"), _pair_cases())
def test_component_pairing_contrast(theme: str, group: str, fg: str, bg: str, minimum: float) -> None:
    v = THEME_VARS[theme]
    ratio = contrast(v[fg], v[bg])
    assert ratio >= minimum, f"{theme} {group}: {fg} {v[fg]} on {bg} {v[bg]} = {ratio:.2f} < {minimum}"


@pytest.mark.parametrize(("token", "min_distance"), [("bg", 25), ("surface", 35), ("surface-2", 45), ("sunken", 20)])
def test_dark_surfaces_are_warm_and_far_from_the_gateway_canvas(token: str, min_distance: float) -> None:
    value = THEME_VARS["warm-charcoal"][token]
    r, _, b = _rgb(value)
    assert r - b >= 6, f"{token} {value} is not warm (R-B={r - b})"
    assert math.dist(_rgb(value), _rgb(GATEWAY_CANVAS)) >= min_distance


@pytest.mark.parametrize("token", ["bg", "surface", "surface-2"])
def test_dark_surface_hue_is_warm(token: str) -> None:
    r, g, b = (c / 255 for c in _rgb(THEME_VARS["warm-charcoal"][token]))
    hue = colorsys.rgb_to_hls(r, g, b)[0] * 360
    assert 20 <= hue <= 50


def test_no_theme_uses_the_gateway_canvas() -> None:
    for theme in THEMES:
        assert GATEWAY_CANVAS.lower() not in {v.lower() for v in THEME_VARS[theme].values()}


def test_shape_and_density_tokens() -> None:
    root = BLOCKS[":root"]
    assert (root["radius-ctl"], root["radius-card"], root["rail"], root["strip-width"]) == ("3px", "5px", "3px", "4px")
    assert root["row-h"] == "32px"
    assert BLOCKS[':root[data-density="compact"]']["row-h"] == "28px"


PAPER_EXT_KEYS = {
    "paper-surface", "paper-edge", "paper-gradient", "paper-shadow", "paper-radius", "table-pad-x", "page-gutter",
}


def _mix_white_97(hex_: str) -> str:
    r, g, b = _rgb(hex_)
    return f"#{round(r * 0.97 + 255 * 0.03):02X}{round(g * 0.97 + 255 * 0.03):02X}{round(b * 0.97 + 255 * 0.03):02X}"


def test_paper_extension_tokens_present() -> None:
    combined = BLOCKS[':root[data-theme="warm-paper"],\n:root[data-theme="warm-charcoal"]']
    assert set(combined) == PAPER_EXT_KEYS


@pytest.mark.parametrize("theme", THEMES)
@pytest.mark.parametrize("fg", TEXT_ON_BASES)
@pytest.mark.parametrize("stop", ("0%", "68%", "100%"))
def test_paper_gradient_three_stop_contrast(theme: str, fg: str, stop: str) -> None:
    v = THEME_VARS[theme]
    bg = _mix_white_97(v["surface"]) if stop == "0%" else v["surface"] if stop == "68%" else v["surface-2"]
    ratio = contrast(v[fg], bg)
    assert ratio >= 4.5, f"{theme} paper@{stop}: {fg} {v[fg]} on {bg} = {ratio:.2f} < 4.5"


