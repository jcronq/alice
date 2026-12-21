#!/usr/bin/env python3
"""Generate the home-screen (PWA) icons and favicon in ``frontend/``.

The mark is Alice's face: a lowercase "a" exactly as the HD44780 5x8 ROM
draws it on her 20x4 LCD, next to a dim block cursor caught mid-blink.
Unlit cells stay faintly visible (the ghost grid of a real LCD). Drawn
with Pillow at 4x and downsampled; no external assets. The PNGs are
committed — re-run only when the design changes:

    python3 apps/alice-console/scripts/make_icons.py
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

FRONTEND = Path(__file__).resolve().parents[1] / "frontend"
OUT = FRONTEND / "icons"

# style.css design tokens
BG = (0x0F, 0x11, 0x16)
ACCENT = (0x78, 0xD9, 0xC4)
GHOST = (0x16, 0x1B, 0x22)  # unlit LCD cell

# HD44780 A00 ROM glyph 0x61 ("a") and a full block cursor, 5x8 each.
GLYPH_A = ["00000", "00000", "01110", "00001", "01111", "10001", "01111", "00000"]
CURSOR = ["11111"] * 8
CURSOR_LEVEL = 0.32  # mid-blink: dim, not shouting
GAP = 1.2  # inter-character gap, in cell pitches

SS = 4  # supersampling factor


def _mix(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def render(size: int, scale: float) -> Image.Image:
    """``scale`` = fraction of the canvas width the two cells may use
    (maskable icons must keep it inside the central 80 % safe circle)."""
    n = size * SS
    img = Image.new("RGB", (n, n), BG)
    pitch = n * scale / (5 * 2 + GAP)
    x0 = (n - pitch * (10 + GAP)) / 2
    y0 = (n - pitch * 8) / 2
    r = pitch * 0.44

    d = ImageDraw.Draw(img)
    lit = []
    for ci, cell in enumerate((GLYPH_A, CURSOR)):
        cx0 = x0 + ci * pitch * (5 + GAP)
        for ry, row in enumerate(cell):
            for cx, ch in enumerate(row):
                px, py = cx0 + pitch * (cx + 0.5), y0 + pitch * (ry + 0.5)
                if ch == "1":
                    lit.append((px, py, 1.0 if ci == 0 else CURSOR_LEVEL))
                else:
                    d.rounded_rectangle((px - r, py - r, px + r, py + r),
                                        radius=r * 0.35, fill=GHOST)

    # Soft phosphor glow under the lit cells.
    glow = Image.new("L", (n, n), 0)
    gd = ImageDraw.Draw(glow)
    for px, py, lvl in lit:
        g = r * 1.5
        gd.rounded_rectangle((px - g, py - g, px + g, py + g), radius=r, fill=int(80 * lvl))
    glow = glow.filter(ImageFilter.GaussianBlur(pitch * 0.7))
    img = Image.composite(Image.new("RGB", (n, n), ACCENT), img, glow)

    d = ImageDraw.Draw(img)
    for px, py, lvl in lit:
        d.rounded_rectangle((px - r, py - r, px + r, py + r),
                            radius=r * 0.35, fill=_mix(GHOST, ACCENT, lvl))
    return img.resize((size, size), Image.LANCZOS)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    specs = {
        "icon-192.png": (192, 0.80),
        "icon-512.png": (512, 0.80),
        "apple-touch-icon.png": (180, 0.80),  # iOS rounds the corners itself
        "icon-maskable-512.png": (512, 0.62),  # inside the 80 % safe zone
    }
    for name, (size, scale) in specs.items():
        render(size, scale).save(OUT / name, optimize=True)
        print(OUT / name)
    # Browser-tab favicon: tighter crop so the glyph survives 16px.
    fav = render(256, 0.94)
    fav.save(FRONTEND / "favicon.ico", sizes=[(16, 16), (32, 32), (48, 48)])
    print(FRONTEND / "favicon.ico")


if __name__ == "__main__":
    main()
