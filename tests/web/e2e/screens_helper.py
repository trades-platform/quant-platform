"""Screenshot stabilization, same-frame cropping, and L0 RGB isolation helpers (§3.5.1, §5.3.1)."""

from __future__ import annotations

import math
import struct
import zlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from playwright.sync_api import Page

L0_CANVAS_RGB: tuple[int, int, int] = (0x0D, 0x11, 0x17)
STRIP_RGB_BY_THEME: dict[str, tuple[int, int, int]] = {
    "warm-paper": (0xA5, 0x3B, 0x1D),
    "warm-charcoal": (0xD9, 0x67, 0x3F),
}

STABLE_CONTEXT_KWARGS: dict[str, Any] = {
    "device_scale_factor": 1,
    "locale": "zh-CN",
    "timezone_id": "Asia/Shanghai",
    "reduced_motion": "reduce",
    "color_scheme": "light",
}


def wait_settled_for_screenshot(
    page: Page,
    *,
    expected_transport: str | None = None,
    view_states: Mapping[str, str] | None = None,
    timeout_ms: int = 10_000,
) -> None:
    """Enforce §5.3.1 pre-screenshot stability rules (never uses networkidle)."""
    page.wait_for_selector('html[data-qp-ready="1"]', timeout=timeout_ms)
    if expected_transport is not None:
        page.wait_for_selector(f'html[data-qp-transport="{expected_transport}"]', timeout=timeout_ms)
    if view_states:
        for view_key, state in view_states.items():
            page.wait_for_function(
                """([k, expected]) => {
                    const el = document.querySelector(`[data-view-key="${CSS.escape(k)}"]`);
                    return el !== null && el.getAttribute('data-state') === expected;
                }""",
                arg=[view_key, state],
                timeout=timeout_ms,
            )
    page.wait_for_selector('html[data-qp-settled="1"]', timeout=timeout_ms)
    page.wait_for_function(
        "() => document.getAnimations().every(a => a.playState !== 'running')",
        timeout=timeout_ms,
    )
    page.mouse.move(0, 0)
    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def decode_png_rgb(png_bytes: bytes) -> tuple[int, int, bytes]:
    """Minimal stdlib PNG decoder (8-bit RGB/RGBA, non-interlaced) returning (width, height, rgb_bytes)."""
    if png_bytes[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG file")
    pos = 8
    width = height = bit_depth = color_type = 0
    idat = bytearray()
    while pos < len(png_bytes):
        length = struct.unpack(">I", png_bytes[pos : pos + 4])[0]
        ctype = png_bytes[pos + 4 : pos + 8]
        chunk = png_bytes[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            width, height, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(">IIBBBBB", chunk)
            if bit_depth != 8 or color_type not in (2, 6) or interlace != 0:
                raise ValueError(f"unsupported PNG format: depth={bit_depth} type={color_type} interlace={interlace}")
        elif ctype == b"IDAT":
            idat.extend(chunk)
        elif ctype == b"IEND":
            break

    bpp = 4 if color_type == 6 else 3
    stride = width * bpp
    raw = zlib.decompress(bytes(idat))
    out = bytearray(width * height * 3)
    prev_row = bytearray(stride)
    cur_row = bytearray(stride)

    src = 0
    dst = 0
    for _y in range(height):
        filt = raw[src]
        src += 1
        row_data = raw[src : src + stride]
        src += stride
        for i in range(stride):
            x_val = row_data[i]
            a = cur_row[i - bpp] if i >= bpp else 0
            b = prev_row[i]
            c = prev_row[i - bpp] if i >= bpp else 0
            if filt == 0:
                val = x_val
            elif filt == 1:
                val = (x_val + a) & 0xFF
            elif filt == 2:
                val = (x_val + b) & 0xFF
            elif filt == 3:
                val = (x_val + ((a + b) >> 1)) & 0xFF
            elif filt == 4:
                val = (x_val + _paeth(a, b, c)) & 0xFF
            else:
                raise ValueError(f"unsupported PNG filter {filt}")
            cur_row[i] = val
        for x in range(width):
            base = x * bpp
            out[dst] = cur_row[base]
            out[dst + 1] = cur_row[base + 1]
            out[dst + 2] = cur_row[base + 2]
            dst += 3
        prev_row, cur_row = cur_row, prev_row
    return width, height, bytes(out)


def sample_png_rgb(png_path: Path, x: int, y: int) -> tuple[int, int, int]:
    """Sample a single (R, G, B) pixel from a PNG without requiring external Pillow."""
    w, h, rgb = decode_png_rgb(png_path.read_bytes())
    if not (0 <= x < w and 0 <= y < h):
        raise ValueError(f"pixel ({x}, {y}) out of bounds ({w}x{h})")
    idx = (y * w + x) * 3
    return rgb[idx], rgb[idx + 1], rgb[idx + 2]


def rgb_distance(a: tuple[int, int, int], b: tuple[int, int, int]) -> float:
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2)


def verify_l0_isolation_pixels(
    png_path: Path,
    theme: str,
    *,
    canvas_xy: tuple[int, int] = (240, 76),
    strip_xy: tuple[int, int] = (40, 1),
) -> dict[str, Any]:
    """Verify §3.5.1 L0 visual isolation directly from a rendered screenshot PNG."""
    canvas_rgb = sample_png_rgb(png_path, *canvas_xy)
    strip_rgb = sample_png_rgb(png_path, *strip_xy)
    warmth = canvas_rgb[0] - canvas_rgb[2]
    dist = rgb_distance(canvas_rgb, L0_CANVAS_RGB)
    expected_strip = STRIP_RGB_BY_THEME[theme]
    strip_dist = rgb_distance(strip_rgb, expected_strip)
    min_warmth = 6 if theme == "warm-charcoal" else 4
    min_dist = 25.0 if theme == "warm-charcoal" else 200.0
    assert warmth >= min_warmth, f"{theme} canvas {canvas_rgb} fails warmth R-B={warmth} < {min_warmth}"
    assert dist >= min_dist, f"{theme} canvas {canvas_rgb} too close to L0 #0D1117 (dist={dist:.2f} < {min_dist})"
    assert strip_dist <= 3.0, f"{theme} 4px strip {strip_rgb} != expected {expected_strip} (dist={strip_dist:.2f})"
    return {
        "canvas_rgb": canvas_rgb,
        "strip_rgb": strip_rgb,
        "warmth_rb": warmth,
        "l0_distance": round(dist, 2),
    }


def capture_raw_and_crops(
    page: Page,
    raw_path: Path,
    crops: Mapping[Path, tuple[int, int, int, int]] | None = None,
    *,
    full_page: bool = True,
) -> Path:
    """Capture ONE raw PNG and derive all local crops from that exact frame (§5.3 step 2)."""
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(raw_path), full_page=full_page)
    if crops:
        try:
            from PIL import Image  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError("Pillow is required for PIL crop generation (install pillow)") from exc
        with Image.open(raw_path) as img:
            for dst, box in crops.items():
                dst.parent.mkdir(parents=True, exist_ok=True)
                img.crop(box).save(dst)
    return raw_path
