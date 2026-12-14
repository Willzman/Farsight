# Render the Farsight icon (same design as farsight.svg) with Pillow: PNG sizes + favicon.ico.
# Usage: .venv/Scripts/python web/icons/make_icons.py web/icons
import sys
from PIL import Image, ImageDraw
out = sys.argv[1]
S = 1024; k = S / 64
def lerp(a, b, t): return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))
def hexc(h): return tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))
img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
# background: radial gradient in a rounded square
bg = Image.new("RGBA", (S, S))
px = bg.load()
c0, c1 = hexc("#26303d"), hexc("#101318")
for y in range(S):
    for x in range(S):
        d = (((x - S * .5) ** 2 + (y - S * .4) ** 2) ** .5) / (S * .7)
        px[x, y] = lerp(c0, c1, min(d, 1)) + (255,)
mask = Image.new("L", (S, S), 0)
ImageDraw.Draw(mask).rounded_rectangle([0, 0, S - 1, S - 1], radius=14 * k, fill=255)
img.paste(bg, (0, 0), mask)
d = ImageDraw.Draw(img)
# almond eye: two quadratic curves (5,32)-(32,6)-(59,32) and back via (32,58)
def quad(p0, p1, p2, n=80):
    return [((1 - t) ** 2 * p0[0] + 2 * (1 - t) * t * p1[0] + t * t * p2[0],
             (1 - t) ** 2 * p0[1] + 2 * (1 - t) * t * p1[1] + t * t * p2[1]) for t in (i / n for i in range(n + 1))]
eye = quad((5, 32), (32, 6), (59, 32)) + quad((59, 32), (32, 58), (5, 32))[1:]
eye = [(x * k, y * k) for x, y in eye]
gold = Image.new("RGBA", (S, S)); gp = gold.load()
g0, g1 = hexc("#ffe08a"), hexc("#c8902a")
for y in range(S):
    col = lerp(g0, g1, y / S) + (255,)
    for x in range(S): gp[x, y] = col
def almond(x0, x1, top, bot):
    pts = quad((x0, 32), (32, top), (x1, 32)) + quad((x1, 32), (32, bot), (x0, 32))[1:]
    m = Image.new("L", (S, S), 0); ImageDraw.Draw(m).polygon([(x * k, y * k) for x, y in pts], fill=255); return m
img.paste(gold, (0, 0), almond(2, 62, 1, 63))
img.paste(Image.new("RGBA", (S, S), hexc("#0c1014") + (255,)), (0, 0), almond(9, 55, 12, 52))
# iris: radial gradient circle
ir = Image.new("RGBA", (S, S)); ip = ir.load()
cx, cy, R = 32 * k, 32 * k, 13 * k
stops = [(0, hexc("#7ff0e0")), (.55, hexc("#1fa9a0")), (1, hexc("#0b4f55"))]
fx, fy = cx - R + 2 * R * .45, cy - R + 2 * R * .40
for y in range(int(cy - R), int(cy + R) + 1):
    for x in range(int(cx - R), int(cx + R) + 1):
        t = min((((x - fx) ** 2 + (y - fy) ** 2) ** .5) / (R * 1.2), 1)
        c = stops[0][1] if t <= 0 else lerp(stops[0][1], stops[1][1], t / .55) if t < .55 else lerp(stops[1][1], stops[2][1], (t - .55) / .45)
        ip[x, y] = c + (255,)
im = Image.new("L", (S, S), 0)
ImageDraw.Draw(im).ellipse([cx - R, cy - R, cx + R, cy + R], fill=255)
img.paste(ir, (0, 0), im)
star = [(32, 23), (34.2, 29.8), (41, 32), (34.2, 34.2), (32, 41), (29.8, 34.2), (23, 32), (29.8, 29.8)]
d.polygon([(x * k, y * k) for x, y in star], fill=hexc("#0a1a1d") + (255,))
gl = Image.new("RGBA", (S, S), (0, 0, 0, 0))
ImageDraw.Draw(gl).ellipse([(27.5 - 2.6) * k, (27 - 2.6) * k, (27.5 + 2.6) * k, (27 + 2.6) * k], fill=(255, 255, 255, 217))
img = Image.alpha_composite(img, gl)
for n, s in (("favicon-32.png", 32), ("apple-touch-icon.png", 180), ("icon-192.png", 192), ("icon-512.png", 512)):
    img.resize((s, s), Image.LANCZOS).save(f"{out}/{n}", optimize=True)
img.resize((256, 256), Image.LANCZOS).save(f"{out}/favicon.ico", sizes=[(16, 16), (32, 32), (48, 48)])
print("ok")
