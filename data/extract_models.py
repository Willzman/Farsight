"""Phase 9: convert the character and item models/textures the 3D viewer needs, from your own 5.4.8 client.

Never commit the output (it is extracted client data). Only what the realms' characters wear is
converted: the server lists it (`farsight models-needed`), this converts it and copies it to the
server's [server] models_dir, and repeats while converted models name more textures.

    python -I data/extract_models.py --client "C:/Claude - WoW/WoW-5.4.8-18414-enUS" --server william@192.168.1.205

On the server itself (it has a copy of the client since 2026-12-16):

    ~/farsight/venv/bin/python -I data/extract_models.py --client ~/reference/WoW-5.4.8-18414-enUS --server local

Or offline: --needed needed.json (the JSON of `farsight models-needed`) and --out DIR, then copy DIR yourself.
Models become <path>.json + <path>.bin (see m2.py), textures <path>.png; files the client does not have
are listed in absent-<time>.txt so they are not asked for again. Needs Pillow and StormLib (see mpq.py).
"""
from __future__ import annotations

import argparse
import io
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
import m2  # noqa: E402
import mpq  # noqa: E402

REMOTE_CLI = "~/farsight/venv/bin/farsight"
REMOTE_DIR = "~/farsight/var/models"


def norm(path: str) -> str:
    p = path.replace("\\", "/").lower().strip("/")
    return p[:-4] + ".m2" if p.endswith((".mdx", ".mdl")) else p


def blp_image(raw: bytes) -> Image.Image:
    """BLP2 -> RGBA. Palettized BLPs are decoded here: Pillow drops their 8-bit alpha (all zero)."""
    import struct
    magic, _typ, comp, adepth, _atype, _mips, w, h = struct.unpack_from("<4sIBBBBII", raw, 0)
    if magic != b"BLP2" or comp != 1:
        return Image.open(io.BytesIO(raw)).convert("RGBA")
    off = struct.unpack_from("<I", raw, 20)[0]
    pal = struct.unpack_from("<256I", raw, 148)
    n = w * h
    idx = raw[off:off + n]
    a = raw[off + n:]
    rgba = bytearray(n * 4)
    for i in range(n):
        c = pal[idx[i]]
        rgba[4 * i] = (c >> 16) & 0xFF
        rgba[4 * i + 1] = (c >> 8) & 0xFF
        rgba[4 * i + 2] = c & 0xFF
        if adepth == 8:
            al = a[i]
        elif adepth == 4:
            al = ((a[i >> 1] >> (4 * (i & 1))) & 0xF) * 17
        elif adepth == 1:
            al = 255 if (a[i >> 3] >> (i & 7)) & 1 else 0
        else:
            al = 255
        rgba[4 * i + 3] = al
    return Image.frombytes("RGBA", (w, h), bytes(rgba))


def convert_one(client: mpq.Client, path: str, out: Path) -> str:
    """'ok', 'absent' or 'error: ...'"""
    key = norm(path)
    if key.endswith(".m2"):
        raw = client.read(path.replace("/", "\\"))
        if raw is None:
            return "absent"
        base = path.replace("/", "\\")[:-3]
        skin = client.read(base + "00.skin")
        if skin is None:
            return "error: no 00.skin"
        meta, bin_ = m2.convert(raw, skin, lambda sid, var: client.read(f"{base}{sid:04d}-{var:02d}.anim"))
        m2.write(meta, bin_, out / key)
        return "ok"
    if key.endswith(".blp"):
        raw = client.read(path.replace("/", "\\"))
        if raw is None:
            return "absent"
        img = blp_image(raw)
        dst = out / (key + ".png")
        dst.parent.mkdir(parents=True, exist_ok=True)
        img.save(dst, optimize=True)
        return "ok"
    return "error: unknown file type"


def ssh(server: str, cmd: str, data: bytes | None = None) -> bytes:
    """Run cmd on the server; --server local runs it here (when this runs on the server itself)."""
    argv = ["bash", "-c", cmd] if server == "local" else ["ssh", server, cmd]
    r = subprocess.run(argv, input=data, capture_output=True, timeout=600)
    if r.returncode:
        raise SystemExit(f"ssh {cmd!r} failed: {r.stderr.decode(errors='replace')[:400]}")
    return r.stdout


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--client", required=True, help="the 5.4.8 client folder (with Data/)")
    ap.add_argument("--server", help="user@host: ask it what is needed and copy the result there (ssh keys); "
                                     "'local' when running on the server itself")
    ap.add_argument("--needed", help="instead of --server: a JSON file from `farsight models-needed`")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent / "out" / "models"))
    ap.add_argument("--stormlib")
    ap.add_argument("--rounds", type=int, default=4)
    a = ap.parse_args()
    if not a.server and not a.needed:
        raise SystemExit("give --server or --needed")
    client = mpq.Client(a.client, stormlib=a.stormlib)
    out = Path(a.out)
    total = {"ok": 0, "absent": 0, "error": 0}
    for rnd in range(1, a.rounds + 1):
        if a.server:
            needed = json.loads(ssh(a.server, f"{REMOTE_CLI} models-needed"))["needed"]
        else:
            needed = json.loads(Path(a.needed).read_text(encoding="utf-8"))["needed"]
        if not needed:
            print(f"round {rnd}: nothing needed")
            break
        if out.exists():
            shutil.rmtree(out)
        out.mkdir(parents=True)
        absent, t0 = [], time.time()
        for p in needed:
            try:
                res = convert_one(client, p, out)
            except Exception as e:  # noqa: BLE001 - one bad file must not stop the rest
                res = f"error: {e}"
            if res == "absent":
                absent.append(norm(p))
            if res.startswith("error"):
                print(f"  {p}: {res}")
                total["error"] += 1
                absent.append(norm(p))       # not asked for again; delete its line from absent*.txt to retry
            else:
                total[res] += 1
        if absent:
            (out / f"absent-{int(time.time())}-{rnd}.txt").write_text("\n".join(absent) + "\n", encoding="utf-8")
        print(f"round {rnd}: {len(needed)} needed, {len(needed) - len(absent)} converted, {len(absent)} absent/failed "
              f"in {time.time() - t0:.1f} s")
        if not a.server:
            print(f"copy {out} to the server's models_dir")
            break
        buf = io.BytesIO()
        import tarfile
        with tarfile.open(fileobj=buf, mode="w") as tf:
            for f in out.rglob("*"):
                if f.is_file():
                    tf.add(f, arcname=str(f.relative_to(out)).replace("\\", "/"))
        ssh(a.server, f"mkdir -p {REMOTE_DIR} && tar -C {REMOTE_DIR} -xf -", buf.getvalue())
        print(f"  uploaded {len(buf.getvalue()) // 1024} KB")
    client.close()
    print(json.dumps(total))


if __name__ == "__main__":
    main()
