"""Convert a 5.4.8 M2 model (version 272, "MD20") and its .skin into Farsight's viewer format.

Written from the public format notes on wowdev.wiki (M2, .skin), not from any other tool's code.

Output (never committed: it is client data):
  <name>.json  {"version", "vertices", "indices", "batches", "textures", "attachments", "bounds"}
  <name>.bin   positions f32[3n], normals f32[3n], uvs f32[2n], indices u16[m] (offsets in the JSON)

The mesh is posed in the first frame of the Stand animation (id 0) when the model has one, so a
character stands as it does in game instead of in its bind pose. Attachments (helm, shoulders,
hands, ...) are 4x4 matrices in the same posed model space.
"""
from __future__ import annotations

import json
import math
import struct
from typing import Callable

ATTACHMENT_NAMES = {0: "shield", 1: "hand_right", 2: "hand_left", 5: "shoulder_right", 6: "shoulder_left", 11: "helm",
                    26: "sheath_main", 27: "sheath_off", 28: "sheath_shield", 32: "sheath_hip_main", 33: "sheath_hip_off"}


class M2Error(ValueError):
    pass


def _arr(d: bytes, off: int) -> tuple[int, int]:
    return struct.unpack_from("<II", d, off)


# ------------------------------------------------------------------ small 4x4 math (column vectors, row-major lists)
def _ident():
    return [1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0]


def _mul(a, b):
    return [sum(a[r * 4 + k] * b[k * 4 + c] for k in range(4)) for r in range(4) for c in range(4)]


def _trans(x, y, z):
    m = _ident()
    m[3], m[7], m[11] = x, y, z
    return m


def _scale(x, y, z):
    m = _ident()
    m[0], m[5], m[10] = x, y, z
    return m


def _quat(x, y, z, w):
    n = math.sqrt(x * x + y * y + z * z + w * w) or 1.0
    x, y, z, w = x / n, y / n, z / n, w / n
    return [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w), 0,
            2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w), 0,
            2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y), 0,
            0, 0, 0, 1.0]


def _apply(m, x, y, z, w=1.0):
    return (m[0] * x + m[1] * y + m[2] * z + m[3] * w,
            m[4] * x + m[5] * y + m[6] * z + m[7] * w,
            m[8] * x + m[9] * y + m[10] * z + m[11] * w)


def _cq(v: int) -> float:  # M2CompQuat component
    return (v + 32768) / 32767.0 if v < 0 else (v - 32767) / 32767.0


# ------------------------------------------------------------------ model
class M2:
    def __init__(self, data: bytes, anim_loader: Callable[[int, int], bytes | None] | None = None):
        if data[:4] != b"MD20":
            raise M2Error("not an MD20 M2 (Legion+ chunked models are not 5.4.8)")
        self.d = data
        self.version = struct.unpack_from("<I", data, 4)[0]
        if not 264 <= self.version <= 274:
            raise M2Error(f"M2 version {self.version}: only Cata/MoP (264-274) is handled")
        self.anim_loader = anim_loader
        d = data
        self.global_flags = struct.unpack_from("<I", d, 16)[0]
        n, o = _arr(d, 60)
        self.vertices = [struct.unpack_from("<3f4B4B3f2f2f", d, o + i * 48) for i in range(n)]
        n, o = _arr(d, 80)
        self.textures = []
        for i in range(n):
            ttype, flags, ln, lo = struct.unpack_from("<IIII", d, o + i * 16)
            name = d[lo:lo + ln].split(b"\0", 1)[0].decode("latin-1") if ln else ""
            self.textures.append({"type": ttype, "flags": flags, "file": name})
        n, o = _arr(d, 112)
        self.materials = [struct.unpack_from("<HH", d, o + i * 4) for i in range(n)]
        n, o = _arr(d, 128)
        self.texture_lookup = list(struct.unpack_from(f"<{n}H", d, o)) if n else []
        n, o = _arr(d, 28)
        self.sequences = []
        for i in range(n):
            sid, var, dur = struct.unpack_from("<HHI", d, o + i * 64)
            flags = struct.unpack_from("<I", d, o + i * 64 + 12)[0]
            self.sequences.append((sid, var, dur, flags))
        n, o = _arr(d, 44)
        self.bones = []
        for i in range(n):
            b = o + i * 88
            key, flags, parent, submesh = struct.unpack_from("<iIhH", d, b)
            self.bones.append({"parent": parent, "flags": flags, "t": b + 16, "r": b + 36, "s": b + 56,
                               "pivot": struct.unpack_from("<3f", d, b + 76)})
        n, o = _arr(d, 240)
        self.attachments = [(struct.unpack_from("<IH", d, o + i * 40)[0], struct.unpack_from("<IH", d, o + i * 40)[1],
                             struct.unpack_from("<3f", d, o + i * 40 + 8)) for i in range(n)]
        self._anim_cache: dict[int, bytes | None] = {}

    # one value of a bone track at the first key of sequence `si` (or None: no animation for it)
    def _track_first(self, toff: int, si: int, fmt: str, size: int):
        d = self.d
        _interp, gseq = struct.unpack_from("<Hh", d, toff)
        tn, to = _arr(d, toff + 4)
        vn, vo = _arr(d, toff + 12)
        idx = 0 if gseq >= 0 else si
        if idx >= vn:
            return None
        cnt, off = _arr(d, vo + idx * 8)
        if not cnt:
            return None
        src = d
        if gseq < 0 and si < len(self.sequences) and not self.sequences[si][3] & 0x20:
            src = self._anim(si)       # this sequence's keys live in its .anim file
            if src is None:
                return None
        if off + size > len(src):
            return None
        return struct.unpack_from(fmt, src, off)

    def _anim(self, si: int) -> bytes | None:
        if si not in self._anim_cache:
            sid, var = self.sequences[si][0], self.sequences[si][1]
            self._anim_cache[si] = self.anim_loader(sid, var) if self.anim_loader else None
        return self._anim_cache[si]

    def bone_matrices(self) -> list[list[float]]:
        si = next((i for i, s in enumerate(self.sequences) if s[0] == 0 and s[1] == 0), None)
        mats: list[list[float] | None] = [None] * len(self.bones)

        def calc(i):
            if mats[i] is not None:
                return mats[i]
            b = self.bones[i]
            m = _ident()
            if si is not None:
                px, py, pz = b["pivot"]
                t = self._track_first(b["t"], si, "<3f", 12)
                r = self._track_first(b["r"], si, "<4h", 8)
                s = self._track_first(b["s"], si, "<3f", 12)
                local = _trans(px, py, pz)
                if t:
                    local = _mul(local, _trans(*t))
                if r:
                    qx, qy, qz, qw = (_cq(v) for v in r)
                    local = _mul(local, _quat(qx, qy, qz, qw))   # as stored (checked: the conjugate crosses legs)
                if s:
                    local = _mul(local, _scale(*s))
                m = _mul(local, _trans(-px, -py, -pz))
            p = b["parent"]
            if 0 <= p < len(self.bones) and p != i:
                m = _mul(calc(p), m)
            mats[i] = m
            return m

        for i in range(len(self.bones)):
            calc(i)
        return mats  # type: ignore[return-value]


class Skin:
    def __init__(self, data: bytes):
        if data[:4] != b"SKIN":
            raise M2Error("not a .skin file")
        d = data
        n, o = _arr(d, 4)
        self.vertices = list(struct.unpack_from(f"<{n}H", d, o)) if n else []
        n, o = _arr(d, 12)
        self.indices = list(struct.unpack_from(f"<{n}H", d, o)) if n else []
        n, o = _arr(d, 28)
        self.submeshes = []
        for i in range(n):
            sid, level, vstart, vcount, istart, icount = struct.unpack_from("<6H", d, o + i * 48)
            self.submeshes.append({"id": sid, "start": istart + (level << 16), "count": icount})
        n, o = _arr(d, 36)
        self.batches = [struct.unpack_from("<BbHHHhHHHHHHH", d, o + i * 24) for i in range(n)]


def convert(m2_data: bytes, skin_data: bytes, anim_loader=None) -> tuple[dict, bytes]:
    m = M2(m2_data, anim_loader)
    sk = Skin(skin_data)
    mats = m.bone_matrices() if m.bones else []
    pos, nrm, uvs = [], [], []
    lo, hi = [1e9] * 3, [-1e9] * 3
    for gi in sk.vertices:
        v = m.vertices[gi]
        x, y, z = v[0:3]
        wts, bis = v[3:7], v[7:11]
        nx, ny, nz = v[11:14]
        if mats and sum(wts):
            px = py = pz = qx = qy = qz = 0.0
            for w, bi in zip(wts, bis):
                if not w or bi >= len(mats):
                    continue
                f = w / 255.0
                a = _apply(mats[bi], x, y, z)
                b = _apply(mats[bi], nx, ny, nz, 0.0)
                px, py, pz = px + a[0] * f, py + a[1] * f, pz + a[2] * f
                qx, qy, qz = qx + b[0] * f, qy + b[1] * f, qz + b[2] * f
            x, y, z, nx, ny, nz = px, py, pz, qx, qy, qz
        ln = math.sqrt(nx * nx + ny * ny + nz * nz) or 1.0
        pos += [x, y, z]
        nrm += [nx / ln, ny / ln, nz / ln]
        uvs += [v[14], v[15]]
        for k, c in enumerate((x, y, z)):
            lo[k], hi[k] = min(lo[k], c), max(hi[k], c)
    batches = []
    for b in sk.batches:
        flags, prio, _shader, sec, _geo, _color, mat, layer, tcount, tcombo = b[:10]
        if sec >= len(sk.submeshes):
            continue
        smesh = sk.submeshes[sec]
        tex = m.texture_lookup[tcombo] if tcombo < len(m.texture_lookup) else None
        mflags, blend = m.materials[mat] if mat < len(m.materials) else (0, 0)
        batches.append({"submesh": smesh["id"], "start": smesh["start"], "count": smesh["count"],
                        "texture": tex, "blend": blend, "material_flags": mflags, "priority": prio, "layer": layer})
    atts = {}
    for aid, bone, (ax, ay, az) in m.attachments:
        bm = mats[bone] if mats and bone < len(mats) else _ident()
        atts[str(aid)] = [round(v, 5) for v in _mul(bm, _trans(ax, ay, az))]
    n = len(sk.vertices)
    bin_ = struct.pack(f"<{3 * n}f", *pos) + struct.pack(f"<{3 * n}f", *nrm) + struct.pack(f"<{2 * n}f", *uvs)
    ioff = len(bin_)
    bin_ += struct.pack(f"<{len(sk.indices)}H", *sk.indices)
    if len(bin_) % 4:
        bin_ += b"\0" * (4 - len(bin_) % 4)
    meta = {"version": 1, "m2_version": m.version, "vertices": n, "indices": len(sk.indices),
            "offsets": {"positions": 0, "normals": 12 * n, "uvs": 24 * n, "indices": ioff},
            "batches": batches, "textures": m.textures, "attachments": atts,
            "bounds": [lo, hi] if n else [[0, 0, 0], [0, 0, 0]],
            "posed": bool(mats)}
    return meta, bin_


def write(meta: dict, bin_: bytes, out_base) -> None:
    from pathlib import Path
    out_base = Path(out_base)
    out_base.parent.mkdir(parents=True, exist_ok=True)
    Path(str(out_base) + ".json").write_text(json.dumps(meta, separators=(",", ":")), encoding="utf-8")
    Path(str(out_base) + ".bin").write_bytes(bin_)
