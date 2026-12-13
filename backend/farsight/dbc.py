"""Reads the client DBC files the server already has extracted (~/skyfire/data/dbc) for names:
maps, zones/areas and world map zone bounds. Record layouts from the fork's DBCfmt.h (5.4.8).
Nothing here is committed: the files are read at runtime from the server's data folder.
"""
from __future__ import annotations

import logging
import struct
from pathlib import Path

log = logging.getLogger("farsight.dbc")


class Dbc:
    def __init__(self, path: Path):
        data = path.read_bytes()
        magic, n, fields, size, strsize = struct.unpack_from("<4s4I", data)
        if magic != b"WDBC":
            raise ValueError(f"{path.name}: not a WDBC file")
        self.n, self.fields, self.size = n, fields, size
        self._rec = data[20:20 + n * size]
        self._str = data[20 + n * size:20 + n * size + strsize]

    def rows(self):
        fmt = "<%dI" % self.fields
        for i in range(self.n):
            yield struct.unpack_from(fmt, self._rec, i * self.size)

    def string(self, off: int) -> str:
        if off <= 0 or off >= len(self._str):
            return ""
        end = self._str.find(b"\0", off)
        return self._str[off:end].decode("utf-8", "replace")

    @staticmethod
    def f(v: int) -> float:
        return struct.unpack("<f", struct.pack("<I", v))[0]


class GameData:
    """Map / zone / area names and world-map zone bounds."""

    MAP_TYPES = {0: "world", 1: "dungeon", 2: "raid", 3: "battleground", 4: "arena", 5: "scenario"}

    def __init__(self, dbc_dir: str):
        self.maps: dict[int, dict] = {}
        self.areas: dict[int, dict] = {}
        self.zone_bounds: dict[int, dict] = {}
        d = Path(dbc_dir).expanduser()
        if not d.is_dir():
            log.warning("no dbc folder at %s: names are unavailable", d)
            return
        try:
            m = Dbc(d / "Map.dbc")  # nxixxsixxxxiffxixxi
            for r in m.rows():
                self.maps[r[0]] = {"id": r[0], "dir": m.string(r[1]), "type": self.MAP_TYPES.get(r[2], r[2]),
                                   "name": m.string(r[5]), "expansion": r[15]}
            a = Dbc(d / "AreaTable.dbc")  # iiinixxxxxxxisiiiiifxxxxxxxxxx
            for r in a.rows():
                self.areas[r[0]] = {"id": r[0], "map": r[1], "parent": r[2], "name": a.string(r[13])}
            w = Dbc(d / "WorldMapArea.dbc")  # xidxffffixxxxx
            for r in w.rows():
                if r[2] and r[2] not in self.zone_bounds:
                    # loc left/right are world Y (west = larger Y), top/bottom are world X
                    self.zone_bounds[r[2]] = {"zone": r[2], "map": r[1], "dir": w.string(r[3]),
                                              "y_left": Dbc.f(r[4]), "y_right": Dbc.f(r[5]),
                                              "x_top": Dbc.f(r[6]), "x_bottom": Dbc.f(r[7])}
            log.info("game data: %d maps, %d areas, %d zone bounds", len(self.maps), len(self.areas),
                     len(self.zone_bounds))
        except Exception as e:  # noqa: BLE001
            log.warning("reading DBCs failed: %s", e)

    def map_name(self, mid) -> str | None:
        m = self.maps.get(mid)
        return m["name"] if m else None

    def area_name(self, aid) -> str | None:
        a = self.areas.get(aid)
        return a["name"] if a else None

    def zones(self, map_id: int | None = None) -> list[dict]:
        out = []
        for zid, b in self.zone_bounds.items():
            if map_id is not None and b["map"] != map_id:
                continue
            out.append({**b, "name": self.area_name(zid)})
        return sorted(out, key=lambda z: (z["map"], z["name"] or ""))
