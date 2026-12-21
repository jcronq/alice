#!/usr/bin/env python3
"""Generate the home-screen (PWA) icons in ``frontend/icons/``.

The mark is the header's brand: the glowing accent status dot over the
lowercase "alice" wordmark, on the console's dark ``--bg``. Drawn with
Pillow at 4x and downsampled; no external assets. The PNGs are committed —
re-run only when the design changes:

    python3 apps/alice-console/scripts/make_icons.py

Needs DejaVu Sans Bold (``fonts-dejavu-core``) for the wordmark.
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

OUT = Path(__file__).resolve().parents[1] / "frontend" / "icons"
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

# style.css design tokens
BG = (0x0F, 0x11, 0x16)
BG_ELEV = (0x16, 0x1A, 0x22)
ACCENT = (0x78, 0xD9, 0xC4)
TEXT = (0xE6, 0xE9, 0xEF)

SS = 4  # supersampling factor


def render(size: int, scale: float) -> Image.Image:
    """``scale`` = fraction of the canvas the mark may use (maskable icons
    must keep it inside the central 80 % safe circle)."""
    n = size * SS
    img = Image.new("RGB", (n, n), BG)

    # Soft accent wash, like the login page's radial gradient.
    wash = Image.new("L", (n, n), 0)
    ImageDraw.Draw(wash).ellipse((-n * 0.2, -n * 0.3, n * 0.9, n * 0.7), fill=40)
    wash = wash.filter(ImageFilter.GaussianBlur(n * 0.18))
    img = Image.composite(Image.new("RGB", (n, n), BG_ELEV), img, wash)

    cx = n / 2
    mark = n * scale
    r = mark * 0.14  # dot radius
    cy_dot = n / 2 - mark * 0.1

    # Glow: blurred accent disc composited under the dot.
    glow = Image.new("L", (n, n), 0)
    gr = r * 1.6
    ImageDraw.Draw(glow).ellipse((cx - gr, cy_dot - gr, cx + gr, cy_dot + gr), fill=150)
    glow = glow.filter(ImageFilter.GaussianBlur(r * 0.9))
    img = Image.composite(Image.new("RGB", (n, n), ACCENT), img, glow)

    d = ImageDraw.Draw(img)
    d.ellipse((cx - r, cy_dot - r, cx + r, cy_dot + r), fill=ACCENT)

    font = ImageFont.truetype(FONT, int(mark * 0.22))
    word = "alice"
    box = d.textbbox((0, 0), word, font=font)
    tw, th = box[2] - box[0], box[3] - box[1]
    ty = cy_dot + r + mark * 0.12
    d.text((cx - tw / 2 - box[0], ty - box[1]), word, font=font, fill=TEXT)

    return img.resize((size, size), Image.LANCZOS)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    specs = {
        "icon-192.png": (192, 0.78),
        "icon-512.png": (512, 0.78),
        "apple-touch-icon.png": (180, 0.78),  # iOS rounds the corners itself
        "icon-maskable-512.png": (512, 0.6),  # inside the 80 % safe zone
    }
    for name, (size, scale) in specs.items():
        render(size, scale).save(OUT / name, optimize=True)
        print(OUT / name)


if __name__ == "__main__":
    main()
