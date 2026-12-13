"""Make the web map's tiles from your own 5.4.8 client: minimap tiles -> WebP zoom pyramid.

Never commit the output (it is extracted client data). Run on the PC with the client, then copy to
the server, e.g.:

    python -I data/extract_maps.py --client "C:/WoW-5.4.8-18414-enUS" --out data/out/tiles
    tar -C data/out -cf - tiles | ssh william@192.168.1.205 "tar -C ~/farsight/var -xf -"

Tile scheme (see backend/farsight/render.py): zoom 6 = client minimap at native size, tile (x, y) =
client file World\\Minimaps\\<map dir>\\map<x>_<y>.blp; zoom z-1 merges 2x2 tiles of zoom z.
Needs Pillow and StormLib (see mpq.py).
"""
from __future__ import annotations

import argparse
import io
import json
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mpq  # noqa: E402

NATIVE = 6
TILE = 256


def read_map_dbc(client: mpq.Client) -> list[tuple[int, str, str]]:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
    from farsight.dbc import Dbc  # noqa: E402
    raw = client.read("DBFilesClient\\Map.dbc")
    if not raw:
        raise SystemExit("Map.dbc not found in the client")
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "Map.dbc"
        p.write_bytes(raw)
        d = Dbc(p)
        return [(r[0], d.string(r[1]), d.string(r[5])) for r in d.rows()]


def save(img: Image.Image, path: Path, quality: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, "WEBP", quality=quality, method=4)


def build_pyramid(mdir: Path, quality: int, pool: ThreadPoolExecutor) -> dict[int, int]:
    counts = {}
    have = {tuple(map(int, f.stem.split("_"))) for f in (mdir / str(NATIVE)).glob("*.webp")}
    counts[NATIVE] = len(have)
    for z in range(NATIVE - 1, -1, -1):
        parents = {(x // 2, y // 2) for x, y in have}

        def make(px_py, z=z):
            px, py = px_py
            out = Image.new("RGB", (TILE * 2, TILE * 2), (24, 26, 30))
            for dx in (0, 1):
                for dy in (0, 1):
                    f = mdir / str(z + 1) / f"{px * 2 + dx}_{py * 2 + dy}.webp"
                    if f.is_file():
                        with Image.open(f) as im:
                            out.paste(im.convert("RGB"), (dx * TILE, dy * TILE))
            save(out.resize((TILE, TILE), Image.LANCZOS), mdir / str(z) / f"{px}_{py}.webp", quality)

        list(pool.map(make, sorted(parents)))
        have = parents
        counts[z] = len(have)
    return counts


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--client", required=True, help="client folder (the one with Data\\)")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent / "out" / "tiles"))
    ap.add_argument("--maps", help="comma-separated map ids (default: every map with minimap tiles)")
    ap.add_argument("--quality", type=int, default=80)
    ap.add_argument("--stormlib", help="path to StormLib.dll (or set STORMLIB_DLL)")
    ap.add_argument("--threads", type=int, default=8)
    a = ap.parse_args()

    out = Path(a.out)
    client = mpq.Client(a.client, stormlib=a.stormlib)
    maps = read_map_dbc(client)
    only = {int(m) for m in a.maps.split(",")} if a.maps else None
    man_path = out / "manifest.json"
    manifest = json.loads(man_path.read_text()) if man_path.is_file() else {"maps": {}}
    manifest.update({"build": client.build, "generated": time.strftime("%Y-%m-%dT%H:%M:%S"),
                     "tile_size": TILE, "native_zoom": NATIVE})
    t0 = time.time()
    with ThreadPoolExecutor(a.threads) as pool:
        for mid, mdir_name, name in maps:
            if only and mid not in only:
                continue
            files = [(x, y) for x in range(64) for y in range(64)
                     if client.has(f"World\\Minimaps\\{mdir_name}\\map{x}_{y}.blp")]
            if not files:
                continue
            mdir = out / str(mid)
            blobs = [((x, y), client.read(f"World\\Minimaps\\{mdir_name}\\map{x}_{y}.blp")) for x, y in files]

            def encode(item, mdir=mdir):
                (x, y), raw = item
                if not raw:
                    return None
                with Image.open(io.BytesIO(raw)) as im:
                    img = im.convert("RGB")
                    if img.size != (TILE, TILE):
                        img = img.resize((TILE, TILE), Image.LANCZOS)
                save(img, mdir / str(NATIVE) / f"{x}_{y}.webp", a.quality)
                return x, y

            done = [r for r in pool.map(encode, blobs) if r]
            counts = build_pyramid(mdir, a.quality, pool)
            xs, ys = [d[0] for d in done], [d[1] for d in done]
            manifest["maps"][str(mid)] = {"dir": mdir_name, "name": name, "count": len(done),
                                          "x_min": min(xs), "x_max": max(xs), "y_min": min(ys), "y_max": max(ys),
                                          "zooms": counts}
            print(json.dumps({"map": mid, "dir": mdir_name, "tiles": len(done), "s": round(time.time() - t0)}),
                  flush=True)
    client.close()
    out.mkdir(parents=True, exist_ok=True)
    man_path.write_text(json.dumps(manifest, indent=1))
    size = sum(f.stat().st_size for f in out.rglob("*.webp"))
    print(json.dumps({"maps": len(manifest["maps"]), "mb": round(size / 2**20, 1), "s": round(time.time() - t0)}))


if __name__ == "__main__":
    main()
