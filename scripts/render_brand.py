"""Render the brand images from one shared geometry.

Emblem: a clock dial of pointed ticks, longer at the quarters, a transparent
gap ring and a disc with a battery cut-out holding a lightning bolt, the same
layout as the Boreas Forecast snowflake and the Helios Forecast sun. Writes the
HA brand PNGs (4x supersampled, LANCZOS) and ``docs/logo.svg``, titled with the
manifest's name. Usage: ``python scripts/render_brand.py``.
"""

import json
import math
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
(MANIFEST,) = (ROOT / "custom_components").glob("*/manifest.json")
BRAND_DIR = MANIFEST.with_name("brand")
SVG_PATH = ROOT / "docs" / "logo.svg"
LIGHT, DARK = "#17876d", "#5fd0b1"
SIZE, SS, C = 512, 4, 256.0  # canvas, supersampling factor, centre
DISC_R, GAP_R = 115.0, 129.0
TICKS, R0, TIP = 12, 110.0, 0.9  # ticks start under the gap ring
QUARTER_R, QUARTER_W = 236.0, 34.0  # ticks at 12, 3, 6 and 9 o'clock
HOUR_R, HOUR_W = 198.0, 26.0  # the other ticks
BATTERY = (
    ((206, 186), (306, 186), (306, 336), (206, 336)),  # body
    ((234, 168), (278, 168), (278, 187), (234, 187)),  # terminal
)
BOLT = ((272, 200), (224, 272), (253, 272), (240, 322), (288, 248), (259, 248))

type Point = tuple[float, float]
type Shape = tuple[bool, float | list[Point]]  # (opaque?, circle radius | polygon)


def polar(r: float, angle: float) -> Point:
    """Return the canvas point at radius ``r`` and ``angle`` around the centre."""
    return C + r * math.cos(angle), C + r * math.sin(angle)


def bar(start: Point, angle: float, length: float, width: float) -> list[Point]:
    """Return a straight bar from ``start`` that ends in a pointed tip."""
    dx, dy = math.cos(angle), math.sin(angle)
    nx, ny = -dy * width / 2, dx * width / 2
    neck = length - width * TIP
    x, y = start
    return [
        (x + nx, y + ny),
        (x + dx * neck + nx, y + dy * neck + ny),
        (x + dx * length, y + dy * length),
        (x + dx * neck - nx, y + dy * neck - ny),
        (x - nx, y - ny),
    ]


def dial() -> list[list[Point]]:
    """Return the tick polygons of the clock dial."""
    parts = []
    for k in range(TICKS):
        angle = math.tau * k / TICKS - math.pi / 2  # first tick points straight up
        r, width = (QUARTER_R, QUARTER_W) if k % 3 == 0 else (HOUR_R, HOUR_W)
        parts.append(bar(polar(R0, angle), angle, r - R0, width))
    return parts


def points(polygon: tuple[tuple[int, int], ...]) -> list[Point]:
    """Return a polygon of integer canvas coordinates as points."""
    return [(float(x), float(y)) for x, y in polygon]


def emblem() -> list[Shape]:
    """Return the emblem as ordered mask layers (later layers paint over)."""
    return [
        *((True, p) for p in dial()),
        (False, GAP_R),
        (True, DISC_R),
        *((False, points(p)) for p in BATTERY),
        (True, points(BOLT)),
    ]


def render_mask(shapes: list[Shape]) -> Image.Image:
    """Rasterise the layers into a supersampled alpha mask."""
    mask = Image.new("L", (SIZE * SS, SIZE * SS), 0)
    draw = ImageDraw.Draw(mask)
    for opaque, shape in shapes:
        fill = 255 if opaque else 0
        if isinstance(shape, float):
            lo, hi = (C - shape) * SS, (C + shape) * SS - 1
            draw.ellipse((lo, lo, hi, hi), fill=fill)
        else:
            draw.polygon([(x * SS, y * SS) for x, y in shape], fill=fill)
    return mask


def to_svg(shapes: list[Shape], title: str) -> str:
    """Return an SVG with the same layers expressed as a luminance mask."""

    def num(v: float) -> str:
        return f"{round(v, 1):g}"

    body = []
    for opaque, shape in shapes:
        fill = "#fff" if opaque else "#000"
        if isinstance(shape, float):
            body.append(f'<circle cx="256" cy="256" r="{num(shape)}" fill="{fill}"/>')
        else:
            pts = " ".join(f"{num(x)},{num(y)}" for x, y in shape)
            body.append(f'<polygon points="{pts}" fill="{fill}"/>')
    inner = "\n      ".join(body)
    return f"""<?xml version="1.0" encoding="utf-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="512" height="512" viewBox="0 0 512 512">
  <title>{title}</title>
  <defs>
    <mask id="emblem" maskUnits="userSpaceOnUse" x="0" y="0" width="512" height="512">
      {inner}
    </mask>
  </defs>
  <rect width="512" height="512" fill="{LIGHT}" mask="url(#emblem)"/>
</svg>
"""


def main() -> None:
    shapes = emblem()
    master = render_mask(shapes)
    BRAND_DIR.mkdir(parents=True, exist_ok=True)
    for prefix, colour in (("", LIGHT), ("dark_", DARK)):
        for size, suffix in ((256, ""), (512, "@2x")):
            image = Image.new("RGBA", (size, size), colour)
            image.putalpha(master.resize((size, size), Image.Resampling.LANCZOS))
            for kind in ("icon", "logo"):
                image.save(BRAND_DIR / f"{prefix}{kind}{suffix}.png", optimize=True)
    title = json.loads(MANIFEST.read_text(encoding="utf-8"))["name"]
    SVG_PATH.parent.mkdir(parents=True, exist_ok=True)
    SVG_PATH.write_text(to_svg(shapes, title), encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
