"""Render the brand images from one shared geometry.

Emblem: a clock face at 10:10 with a charging battery in its lower half, cut out
of a solid disc inside a transparent gap ring and a rim, the same layout as the
Boreas Forecast snowflake and the Helios Forecast sun. Writes the HA brand PNGs
(4x supersampled, LANCZOS) and ``docs/logo.svg``, titled with the manifest's
name. Usage: ``python scripts/render_brand.py``.
"""

import json
import math
from pathlib import Path
from xml.sax.saxutils import escape

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
(MANIFEST,) = (ROOT / "custom_components").glob("*/manifest.json")
BRAND_DIR = MANIFEST.with_name("brand")
SVG_PATH = ROOT / "docs" / "logo.svg"
LIGHT, DARK = "#17876d", "#5fd0b1"
SIZE, SS, C = 512, 4, 256.0  # canvas, supersampling factor, centre
RIM_R, GAP_R, FACE_R = 240.0, 216.0, 196.0
TICK_R = 180.0  # outer end of the ticks
QUARTER_TICK, HOUR_TICK = (34.0, 18.0), (18.0, 12.0)  # (length, width)
HANDS = ((305.0, 88.0, 24.0), (60.0, 128.0, 18.0))  # (degrees, length, width) at 10:10
HUB_R, PIN_R = 22.0, 8.0
BATTERY = (
    ((194, 306), (308, 306), (308, 366), (194, 366)),  # body
    ((307, 323), (318, 323), (318, 349), (307, 349)),  # terminal
)
BOLT = ((260, 313), (216, 339), (245, 339), (237, 359), (286, 331), (255, 331))

type Point = tuple[float, float]
type Circle = tuple[Point, float]  # (centre, radius)
type Shape = tuple[bool, Circle | list[Point]]  # (opaque?, circle | polygon)


def polar(r: float, degrees: float) -> Point:
    """Return the point at radius ``r``, clockwise from 12 o'clock by ``degrees``."""
    angle = math.radians(degrees - 90)
    return C + r * math.cos(angle), C + r * math.sin(angle)


def bar(degrees: float, r0: float, r1: float, width: float) -> list[Point]:
    """Return a straight bar pointing at ``degrees`` from radius ``r0`` to ``r1``."""
    ox, oy = (v - C for v in polar(width / 2, degrees + 90))
    (x0, y0), (x1, y1) = polar(r0, degrees), polar(r1, degrees)
    return [
        (x0 + ox, y0 + oy),
        (x1 + ox, y1 + oy),
        (x1 - ox, y1 - oy),
        (x0 - ox, y0 - oy),
    ]


def dial() -> list[list[Point]]:
    """Return the tick polygons, longer at 12, 3, 6 and 9 o'clock."""
    parts = []
    for hour in range(12):
        length, width = QUARTER_TICK if hour % 3 == 0 else HOUR_TICK
        parts.append(bar(hour * 30, TICK_R - length, TICK_R, width))
    return parts


def hands() -> list[Circle | list[Point]]:
    """Return the hour and minute hands, each a bar with a round tip."""
    parts: list[Circle | list[Point]] = []
    for degrees, length, width in HANDS:
        parts += [bar(degrees, 0, length, width), (polar(length, degrees), width / 2)]
    return parts


def centred(r: float) -> Circle:
    """Return a circle of radius ``r`` around the centre."""
    return (C, C), r


def points(polygon: tuple[tuple[int, int], ...]) -> list[Point]:
    """Return a polygon of integer canvas coordinates as points."""
    return [(float(x), float(y)) for x, y in polygon]


def emblem() -> list[Shape]:
    """Return the emblem as ordered mask layers (later layers paint over)."""
    return [
        (True, centred(RIM_R)),
        (False, centred(GAP_R)),
        (True, centred(FACE_R)),
        *((False, p) for p in dial()),
        *((False, p) for p in hands()),
        (False, centred(HUB_R)),
        (True, centred(PIN_R)),
        *((False, points(p)) for p in BATTERY),
        (True, points(BOLT)),
    ]


def render_mask(shapes: list[Shape]) -> Image.Image:
    """Rasterise the layers into a supersampled alpha mask."""
    mask = Image.new("L", (SIZE * SS, SIZE * SS), 0)
    draw = ImageDraw.Draw(mask)
    for opaque, shape in shapes:
        fill = 255 if opaque else 0
        if isinstance(shape, list):
            draw.polygon([(x * SS, y * SS) for x, y in shape], fill=fill)
        else:
            (x, y), r = shape
            box = ((x - r) * SS, (y - r) * SS, (x + r) * SS - 1, (y + r) * SS - 1)
            draw.ellipse(box, fill=fill)
    return mask


def to_svg(shapes: list[Shape], title: str) -> str:
    """Return an SVG with the same layers expressed as a luminance mask."""

    def num(v: float) -> str:
        return f"{round(v, 1):g}"

    body = []
    for opaque, shape in shapes:
        fill = "#fff" if opaque else "#000"
        if isinstance(shape, list):
            pts = " ".join(f"{num(x)},{num(y)}" for x, y in shape)
            body.append(f'<polygon points="{pts}" fill="{fill}"/>')
        else:
            (x, y), r = shape
            body.append(
                f'<circle cx="{num(x)}" cy="{num(y)}" r="{num(r)}" fill="{fill}"/>'
            )
    inner = "\n      ".join(body)
    return f"""<?xml version="1.0" encoding="utf-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="512" height="512" viewBox="0 0 512 512">
  <title>{escape(title)}</title>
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
    for size, suffix in ((256, ""), (512, "@2x")):
        alpha = master.resize((size, size), Image.Resampling.LANCZOS)
        for prefix, colour in (("", LIGHT), ("dark_", DARK)):
            image = Image.new("RGBA", (size, size), colour)
            image.putalpha(alpha)
            for kind in ("icon", "logo"):
                image.save(BRAND_DIR / f"{prefix}{kind}{suffix}.png", optimize=True)
    title = json.loads(MANIFEST.read_text(encoding="utf-8"))["name"]
    SVG_PATH.parent.mkdir(parents=True, exist_ok=True)
    SVG_PATH.write_text(to_svg(shapes, title), encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
