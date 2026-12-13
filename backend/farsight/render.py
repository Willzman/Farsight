"""Server-side map pictures for the agent: tiles + players/bots + creatures + a trail, as PNG.

Tile scheme (shared with the web page and data/extract_maps.py): for a map, zoom 6 is the client's
minimap at native size, one 256 px tile per ADT (533.33 yd); tile (x, y) at zoom 6 is the client's
`map<x>_<y>` (x grows east = smaller world Y, y grows south = smaller world X). Each zoom below halves
the scale. World -> pixel at zoom z:  px = (32 - Y/533.33) * 4 * 2^z,  py = (32 - X/533.33) * 4 * 2^z.
"""
from __future__ import annotations

import io
import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ADT = 533.3333333
NATIVE_ZOOM = 6
TILE = 256

CLASS_COLORS = {"Warrior": "#C79C6E", "Paladin": "#F58CBA", "Hunter": "#ABD473", "Rogue": "#FFF569",
                "Priest": "#FFFFFF", "Death Knight": "#C41F3B", "Shaman": "#0070DE", "Mage": "#69CCF0",
                "Warlock": "#9482C9", "Monk": "#00FF96", "Druid": "#FF7D0A"}


def world_to_px(x: float, y: float, z: int) -> tuple[float, float]:
    s = 4 * 2 ** z
    return (32 - y / ADT) * s, (32 - x / ADT) * s


def render(tiles_dir: Path, map_id: int, cx: float, cy: float, radius: float, size: int,
           players: list[dict], creatures: list[list], trail: list[list] | None = None,
           highlight: str | None = None, title: str = "", floors: list[dict] | None = None,
           prefer_floor: bool = False) -> bytes:
    radius = max(10.0, min(radius, 20000.0))
    size = max(128, min(size, 2048))
    want_ppy = size / (2 * radius)                      # pixels per yard wanted
    native_ppy = TILE / ADT                             # at zoom 6
    floor_mode = bool(floors) and (prefer_floor or not (tiles_dir / str(map_id)).is_dir())
    z = max(0, min(9 if floor_mode else NATIVE_ZOOM, math.ceil(NATIVE_ZOOM + math.log2(want_ppy / native_ppy))))
    ppy = native_ppy * 2 ** (z - NATIVE_ZOOM)
    pcx, pcy = world_to_px(cx, cy, z)
    half = radius * ppy
    x0, y0, x1, y1 = pcx - half, pcy - half, pcx + half, pcy + half
    w = max(1, int(round(x1 - x0)))
    canvas = Image.new("RGB", (w, w), (24, 26, 30))
    mdir = tiles_dir / str(map_id) / str(z)
    for tx in range(int(x0 // TILE), int(x1 // TILE) + 1):
        for ty in range(int(y0 // TILE), int(y1 // TILE) + 1):
            f = mdir / f"{tx}_{ty}.webp"
            if f.is_file():
                with Image.open(f) as im:
                    canvas.paste(im.convert("RGB"), (int(round(tx * TILE - x0)), int(round(ty * TILE - y0))))
    if floor_mode:
        # dungeon/raid without terrain tiles: draw the floor picture whose bounds hold the point
        fl = next((f for f in floors if f["x_bottom"] <= cx <= f["x_top"] and f["y_right"] <= cy <= f["y_left"]),
                  floors[0])
        pic = tiles_dir / "worldmap" / fl["file"]
        if pic.is_file():
            fx0, fy0 = world_to_px(fl["x_top"], fl["y_left"], z)
            fx1, fy1 = world_to_px(fl["x_bottom"], fl["y_right"], z)
            with Image.open(pic) as im:
                fw, fh = max(1, int(round(fx1 - fx0))), max(1, int(round(fy1 - fy0)))
                if fw * fh < 6e7:
                    canvas.paste(im.convert("RGB").resize((fw, fh), Image.LANCZOS),
                                 (int(round(fx0 - x0)), int(round(fy0 - y0))))
    img = canvas.resize((size, size), Image.LANCZOS) if w != size else canvas
    k = size / w
    d = ImageDraw.Draw(img, "RGBA")
    font = ImageFont.load_default(size=13)

    def to_img(x, y):
        px, py = world_to_px(x, y, z)
        return (px - x0) * k, (py - y0) * k

    if trail and len(trail) > 1:
        pts = [to_img(p[3], p[4]) for p in trail]
        d.line(pts, fill=(255, 210, 60, 220), width=3)
    for c in creatures:
        px, py = to_img(c[3], c[4])
        if not (0 <= px < size and 0 <= py < size):
            continue
        col = (120, 120, 120, 200) if not c[7] else (255, 70, 60, 255) if c[8] else (255, 160, 60, 230)
        d.ellipse([px - 3, py - 3, px + 3, py + 3], fill=col, outline=(0, 0, 0, 200))
    for p in players:
        px, py = to_img(p["pos"][0], p["pos"][1])
        if not (0 <= px < size and 0 <= py < size):
            continue
        col = CLASS_COLORS.get(p.get("class"), "#FFFFFF")
        r = 7 if p["name"].lower() == (highlight or "").lower() else 5
        outline = "#FF3030" if p.get("combat") else "#000000"
        d.ellipse([px - r, py - r, px + r, py + r], fill=col, outline=outline, width=2)
        label = p["name"] + ("" if p.get("life") == "alive" else " (dead)")
        d.text((px + r + 3, py - 7), label, fill="#FFFFFF", font=font, stroke_width=2, stroke_fill="#000000")
    # scale bar and caption
    bar_yd = 10 ** math.floor(math.log10(radius))
    bar_px = bar_yd * ppy * k
    d.line([(12, size - 16), (12 + bar_px, size - 16)], fill="#FFFFFF", width=3)
    d.text((16 + bar_px, size - 24), f"{bar_yd:g} yd", fill="#FFFFFF", font=font, stroke_width=2, stroke_fill="#000")
    if title:
        d.text((10, 8), title, fill="#FFFFFF", font=font, stroke_width=2, stroke_fill="#000000")
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()
