#!/usr/bin/env python3
"""Generate Rotel brand images (icon/logo) as SVG then PNG.

Usage examples:
  python tools/generate_brand.py
  python tools/generate_brand.py --theme silver --out-dir ../ha-rotel-card/brand
  python tools/generate_brand.py --format both
"""

from __future__ import annotations

import argparse
from io import BytesIO
from pathlib import Path

try:
    from PIL import Image

    _HAS_PIL = True
except Exception:
    _HAS_PIL = False

import cairosvg

REPO_ROOT = Path(__file__).resolve().parent.parent

THEMES = {
    "gold": {"primary": "#A5854E", "secondary": "#666666"},
    "silver": {"primary": "#B8BDC4", "secondary": "#7A8088"},
}


def _lighten(hexcolor: str, factor: float = 0.35) -> str:
    h = hexcolor.lstrip("#")
    r, g, b = (int(h[i : i + 2], 16) for i in (0, 2, 4))
    r = min(255, int(r + (255 - r) * factor))
    g = min(255, int(g + (255 - g) * factor))
    b = min(255, int(b + (255 - b) * factor))
    return f"#{r:02X}{g:02X}{b:02X}"


def logo_width(subtitle: str) -> int:
    """Measure the real content bbox to set an exact canvas width."""
    draft_w = 1024
    draft = logo_svg("#000000", "#000000", subtitle, draft_w)
    png = cairosvg.svg2png(bytestring=draft.encode(), output_width=draft_w, output_height=256)
    if _HAS_PIL:
        img = Image.open(BytesIO(png))
        bbox = img.getbbox()
        if bbox is not None:
            left, _top, right, _bottom = bbox
            return max(256, right + left)
    # Fallback with a tighter coefficient.
    text_x = 266
    right_pad = 24
    subtitle_w = len(subtitle) * 33 * 0.50
    needed = text_x + max(5 * 77 * 0.50, subtitle_w) + right_pad
    return max(512, int(needed))


def icon_svg(primary: str) -> str:
    return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256" width="256" height="256">
  <rect x="14" y="58" width="228" height="140" rx="18" fill="none" stroke="{primary}" stroke-width="11"/>
  <circle cx="58" cy="100" r="13" fill="none" stroke="{primary}" stroke-width="9"/>
  <circle cx="58" cy="156" r="13" fill="none" stroke="{primary}" stroke-width="9"/>
  <circle cx="148" cy="128" r="38" fill="none" stroke="{primary}" stroke-width="11"/>
  <line x1="148" y1="128" x2="148" y2="101" stroke="{primary}" stroke-width="11" stroke-linecap="round"/>
</svg>'''


def logo_svg(
    primary: str, secondary: str, subtitle: str = "Amplifier Control", width: int = 512
) -> str:
    return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} 256" width="{width}" height="256">
  <rect x="14" y="58" width="228" height="140" rx="18" fill="none" stroke="{primary}" stroke-width="11"/>
  <circle cx="58" cy="100" r="13" fill="none" stroke="{primary}" stroke-width="9"/>
  <circle cx="58" cy="156" r="13" fill="none" stroke="{primary}" stroke-width="9"/>
  <circle cx="148" cy="128" r="38" fill="none" stroke="{primary}" stroke-width="11"/>
  <line x1="148" y1="128" x2="148" y2="101" stroke="{primary}" stroke-width="11" stroke-linecap="round"/>
  <text x="266" y="118" font-family="DejaVu Sans, sans-serif" font-size="77" font-weight="bold" fill="{primary}">Rotel</text>
  <text x="266" y="198" font-family="DejaVu Sans, sans-serif" font-size="33" fill="{secondary}">{subtitle}</text>
</svg>'''


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--theme", choices=["gold", "silver"], default="gold")
    parser.add_argument("--subtitle", default="Amplifier Control")
    parser.add_argument("--out-dir", default="custom_components/rotel_control/brand")
    parser.add_argument("--format", choices=["png", "svg", "both"], default="png")
    args = parser.parse_args()

    theme = THEMES[args.theme]
    primary = theme["primary"]
    secondary = theme["secondary"]
    out_dir = (
        (REPO_ROOT / args.out_dir).resolve()
        if not Path(args.out_dir).is_absolute()
        else Path(args.out_dir)
    )
    out_dir.mkdir(parents=True, exist_ok=True)

    variants = [("", primary, secondary)]
    # dark variant (lighter) for HA dark theme
    variants.append(("dark_", _lighten(primary), _lighten(secondary)))

    for prefix, p, s in variants:
        # icon
        isvg = icon_svg(p)
        w = logo_width(args.subtitle)
        lsvg = logo_svg(p, s, args.subtitle, w)
        if args.format in ("svg", "both"):
            (out_dir / f"{prefix}icon.svg").write_text(isvg)
            (out_dir / f"{prefix}logo.svg").write_text(lsvg)
        if args.format in ("png", "both"):
            cairosvg.svg2png(
                bytestring=isvg.encode(),
                write_to=str(out_dir / f"{prefix}icon.png"),
                output_width=256,
                output_height=256,
            )
            cairosvg.svg2png(
                bytestring=isvg.encode(),
                write_to=str(out_dir / f"{prefix}icon@2x.png"),
                output_width=512,
                output_height=512,
            )
            cairosvg.svg2png(
                bytestring=lsvg.encode(),
                write_to=str(out_dir / f"{prefix}logo.png"),
                output_width=w,
                output_height=256,
            )
            cairosvg.svg2png(
                bytestring=lsvg.encode(),
                write_to=str(out_dir / f"{prefix}logo@2x.png"),
                output_width=w * 2,
                output_height=512,
            )
        print(f"generated {prefix or 'light'} set in {out_dir}")


if __name__ == "__main__":
    main()
