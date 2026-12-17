#!/usr/bin/env python3
"""Generate NovaFetch app icons (.ico + PNG set) from the app artwork.

The artwork matches ``novafetch.ui.main_window.make_app_icon`` exactly:
accent (#0067c0) rounded square, white download arrow. It is drawn
here with Pillow (supersampled 4x, then downscaled) so packaging does
not need a display or Qt.

Outputs (packaging/icons/):
    novafetch.ico          multi-size Windows icon (16..256)
    novafetch-<size>.png   16/24/32/48/64/128/256/512 PNGs (Linux/docs)

Usage: python scripts/make_icon.py [--out DIR]
Requires Pillow (build-time only; not a runtime dependency).
"""

from __future__ import annotations

import argparse
from pathlib import Path

from PIL import Image, ImageDraw

ACCENT = (0, 103, 192, 255)  # #0067c0, same as make_app_icon
WHITE = (255, 255, 255, 255)
SIZES = (16, 24, 32, 48, 64, 128, 256)
PNG_SIZES = (*SIZES, 512)
SUPERSAMPLE = 4


def draw_icon(size: int) -> Image.Image:
    """One icon at ``size`` px, supersampled for clean edges."""
    big = size * SUPERSAMPLE
    img = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    margin = big * 0.06
    draw.rounded_rectangle(
        [margin, margin, big - margin, big - margin],
        radius=big * 0.22,
        fill=ACCENT,
    )
    cx = big / 2
    shaft_w = big * 0.13
    draw.rectangle(
        [cx - shaft_w / 2, big * 0.24, cx + shaft_w / 2, big * 0.54],
        fill=WHITE,
    )
    draw.polygon(
        [
            (cx - big * 0.24, big * 0.52),
            (cx + big * 0.24, big * 0.52),
            (cx, big * 0.78),
        ],
        fill=WHITE,
    )
    return img.resize((size, size), Image.LANCZOS)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out",
        type=Path,
        default=Path(__file__).resolve().parent.parent
        / "packaging"
        / "icons",
        help="Output directory (default: packaging/icons)",
    )
    args = parser.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)

    master = draw_icon(512)
    for size in PNG_SIZES:
        path = args.out / f"novafetch-{size}.png"
        draw_icon(size).save(path)
        print(f"wrote {path}")
    ico_path = args.out / "novafetch.ico"
    master.save(
        ico_path,
        format="ICO",
        sizes=[(s, s) for s in SIZES],
    )
    print(f"wrote {ico_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
