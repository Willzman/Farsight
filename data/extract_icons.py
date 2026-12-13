"""Make the Armory's icons from your own 5.4.8 client: Interface\\Icons\\*.blp -> 56 px WebP.

Never commit the output (it is extracted client data). Run on the PC with the client, then copy:

    python -I data/extract_icons.py --client "C:/WoW-5.4.8-18414-enUS" --out data/out/icons
    tar -C data/out -cf - icons | ssh william@192.168.1.205 "tar -C ~/farsight/var -xf -"

The icon names come from the client's own SpellIcon.dbc, ItemDisplayInfo.dbc and CurrencyTypes.dbc,
so only icons the game uses are made. File names are the lower-case icon names, which is how the
backend (lookups.py) refers to them.
"""
from __future__ import annotations

import argparse
import io
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mpq  # noqa: E402
from extract_maps import read_dbc  # noqa: E402

SIZE = 56


def icon_names(client: mpq.Client) -> set[str]:
    names: set[str] = set()
    d = read_dbc(client, "SpellIcon")
    names |= {d.string(r[1]).rsplit("\\", 1)[-1] for r in d.rows()}
    d = read_dbc(client, "ItemDisplayInfo")
    names |= {d.string(r[5]) for r in d.rows() if r[5]}
    d = read_dbc(client, "CurrencyTypes")
    names |= {d.string(r[3]) for r in d.rows() if r[3]}
    names.add("INV_Misc_QuestionMark")
    return {n for n in names if n and "/" not in n and "\\" not in n}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--client", required=True)
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent / "out" / "icons"))
    ap.add_argument("--locale", default="enUS")
    ap.add_argument("--stormlib", default=None)
    ap.add_argument("--quality", type=int, default=85)
    a = ap.parse_args()
    t0 = time.time()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    client = mpq.Client(a.client, a.locale, a.stormlib)
    names = sorted(icon_names(client))
    print(json.dumps({"icon_names": len(names)}), flush=True)
    raws = []
    for n in names:  # StormLib reads one at a time; decoding runs in parallel
        raw = client.read(f"Interface\\Icons\\{n}.blp")
        if raw:
            raws.append((n, raw))
    client.close()

    def conv(item):
        n, raw = item
        try:
            with Image.open(io.BytesIO(raw)) as im:
                im.convert("RGBA").resize((SIZE, SIZE), Image.LANCZOS).save(
                    out / f"{n.lower()}.webp", "WEBP", quality=a.quality, method=4)
            return 1
        except Exception:  # noqa: BLE001
            return 0

    with ThreadPoolExecutor(8) as pool:
        ok = sum(pool.map(conv, raws))
    mb = sum(f.stat().st_size for f in out.glob("*.webp")) / 1e6
    print(json.dumps({"icons": ok, "missing": len(names) - len(raws), "mb": round(mb, 1),
                      "s": round(time.time() - t0)}), flush=True)


if __name__ == "__main__":
    main()
