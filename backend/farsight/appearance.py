"""Phase 9: what a character looks like, as a recipe for the web 3D viewer.

From the characters DB (race, gender, skin, face, hair, facial hair, equipped items) and the client DBCs
the server already has (ItemDisplayInfo, CharSections, ChrRaces, CharComponentTextureSections/Layouts,
CharHairGeosets, CharacterFacialHairStyles, HelmetGeosetVisData), it works out:
  - the body model, the geosets to show (hair style, beard, gloves, boots, sleeves, robe, cape, ...),
  - the body texture layers (skin, underwear, face, facial hair, scalp, then each item's texture
    components) with the rectangle of the body texture each goes into,
  - hair, fur and cape textures, and the item models to attach (helm, shoulders, weapons, shield).

Model and texture files are converted from the client by data/extract_models.py on the PC that has the
client, into [server] models_dir (never committed). A file that is not there yet is listed in
`needed()`; a file the client does not have is listed in absent*.txt there and never asked for again.
Read-only: nothing here writes to a game database.
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path

from .dbc import Dbc

log = logging.getLogger("farsight.appearance")

RACE_CODE = {1: "Hu", 2: "Or", 3: "Dw", 4: "Ni", 5: "Sc", 6: "Ta", 7: "Gn", 8: "Tr", 9: "Go", 10: "Be", 11: "Dr",
             22: "Wo", 24: "Pa", 25: "Pa", 26: "Pa"}
# ItemDisplayInfo texture fields 15..22 -> body texture region (CharComponentTextureSections section id) + folder
REGIONS = [(0, "ArmUpperTexture"), (1, "ArmLowerTexture"), (2, "HandTexture"), (3, "TorsoUpperTexture"),
           (4, "TorsoLowerTexture"), (5, "LegUpperTexture"), (6, "LegLowerTexture"), (7, "FootTexture")]
FACE_UPPER, FACE_LOWER = 9, 10
# equipment slot -> drawing order of its texture components (later ones cover earlier ones)
TEXTURE_ORDER = [3, 6, 7, 4, 8, 5, 18, 9]   # shirt, legs, feet, chest, wrists, waist, tabard, hands
SLOT_NAMES = {0: "head", 2: "shoulder", 3: "shirt", 4: "chest", 5: "waist", 6: "legs", 7: "feet", 8: "wrist",
              9: "hands", 14: "back", 15: "main_hand", 16: "off_hand", 17: "ranged", 18: "tabard"}
# attachments (M2 attachment ids)
ATT_SHIELD, ATT_HAND_R, ATT_HAND_L, ATT_SHOULDER_R, ATT_SHOULDER_L, ATT_HELM = 0, 1, 2, 5, 6, 11


def norm(path: str) -> str:
    """Client path -> the key used for converted files ('item/objectcomponents/head/x.m2')."""
    p = path.replace("\\", "/").lower().strip("/")
    if p.endswith(".mdx") or p.endswith(".mdl"):
        p = p[:-4] + ".m2"
    return p


class Appearance:
    def __init__(self, cfg, query):
        self.cfg = cfg
        self.query = query            # query(db, sql, args) -> list[dict]
        self.models_dir = Path(cfg.models_dir)
        self._lock = threading.Lock()
        self._loaded = False
        self._absent: set[str] = set()
        self._absent_mtime = 0.0

    # ------------------------------------------------------------------ DBCs (loaded once, on first use)
    def _load(self):
        with self._lock:
            if self._loaded:
                return
            d = Path(self.cfg.dbc_dir)
            idi = Dbc(d / "ItemDisplayInfo.dbc")
            s = idi.string
            self.idi = {}
            for r in idi.rows():
                self.idi[r[0]] = {"model": [s(r[1]), s(r[2])], "tex": [s(r[3]), s(r[4])], "geo": [r[7], r[8], r[9]],
                                  "helm_vis": [r[13], r[14]], "parts": [s(r[15 + i]) for i in range(8)]}
            cs = Dbc(d / "CharSections.dbc")
            self.sections = {}
            for r in cs.rows():
                key = (r[1], r[2], r[3], r[8], r[9])
                prev = self.sections.get(key)
                if prev is None or (prev["flags"] & 0x4 and not r[7] & 0x4):   # prefer rows that are not DK-only
                    self.sections[key] = {"flags": r[7], "tex": [cs.string(r[4 + i]) for i in range(3)]}
            races = Dbc(d / "ChrRaces.dbc")
            self.races = {r[0]: {"folder": races.string(r[11]), "layout": r[24]} for r in races.rows()}
            lay = Dbc(d / "CharComponentTextureLayouts.dbc")
            self.layouts = {r[0]: {"w": r[1], "h": r[2], "sections": {}} for r in lay.rows()}
            for r in Dbc(d / "CharComponentTextureSections.dbc").rows():
                if r[1] in self.layouts and r[5] and r[6]:
                    self.layouts[r[1]]["sections"][r[2]] = [r[3], r[4], r[5], r[6]]
            self.hair = {(r[1], r[2], r[3]): {"geoset": r[5], "scalp": r[6]} for r in Dbc(d / "CharHairGeosets.dbc").rows()}
            self.facial = {(r[1], r[2], r[3]): [r[4], r[5], r[6]] for r in Dbc(d / "CharacterFacialHairStyles.dbc").rows()}
            self.helm_vis = {r[0]: list(r[1:8]) for r in Dbc(d / "HelmetGeosetVisData.dbc").rows()}
            self._loaded = True

    # ------------------------------------------------------------------ converted files
    def _absent_set(self) -> set[str]:
        files = list(self.models_dir.glob("absent*.txt")) if self.models_dir.is_dir() else []
        m = max((f.stat().st_mtime for f in files), default=0.0)
        if m != self._absent_mtime:
            out = set()
            for f in files:
                out.update(x.strip() for x in f.read_text(encoding="utf-8").splitlines() if x.strip())
            self._absent, self._absent_mtime = out, m
        return self._absent

    def _have(self, path: str) -> bool:
        n = norm(path)
        return (self.models_dir / (n + (".json" if n.endswith(".m2") else ".png"))).is_file()

    def _fixed_textures(self, model_path: str, need: list[str]) -> dict[str, str]:
        """{texture index: url} for the textures a converted model names itself (type 0)."""
        import json
        f = self.models_dir / (norm(model_path) + ".json")
        try:
            meta = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        out = {}
        for i, t in enumerate(meta.get("textures", [])):
            if t.get("type") == 0 and t.get("file"):
                p = self._pick([t["file"]], need)
                if p:
                    out[str(i)] = self.url(p)
        return out

    def url(self, path: str) -> str:
        n = norm(path)
        return "/api/models/file/" + n + (".json" if n.endswith(".m2") else ".png")

    def _pick(self, candidates: list[str], need: list[str]) -> str | None:
        """The first candidate that has been converted; the rest (not known absent) go to `need`."""
        absent = self._absent_set()
        for c in candidates:
            if self._have(c):
                return c
        for c in candidates:
            if norm(c) not in absent:
                need.append(c)
                return None
        return None

    # ------------------------------------------------------------------ recipe
    def recipe(self, race: int, gender: int, skin: int, face: int, hair_style: int, hair_color: int, facial: int,
               class_id: int, gear: dict[int, dict]) -> dict:
        """gear: {equipment slot: {"display": id, "inv": InventoryType, "item": entry}}"""
        self._load()
        need: list[str] = []
        rinfo = self.races.get(race)
        if not rinfo or race not in RACE_CODE:
            raise LookupError(f"race {race} has no character model")
        folder, sex = rinfo["folder"], "Female" if gender else "Male"
        g = "F" if gender else "M"
        model = f"Character\\{folder}\\{sex}\\{folder}{sex}.m2"
        layout = self.layouts.get(rinfo["layout"]) or self.layouts[1]
        sec = lambda base, var, color: self.sections.get((race, gender, base, var, color))  # noqa: E731
        layers: list[dict] = []
        out_tex: dict[str, str | None] = {}

        def layer(file: str, region: int | None):
            if not file:
                return
            got = self._pick([file], need)
            if got:
                layers.append({"region": region, "file": self.url(got)})

        sk = sec(0, 0, skin) or sec(0, 0, 0)
        if sk:
            layer(sk["tex"][0], None)
            if sk["tex"][1]:
                p = self._pick([sk["tex"][1]], need)
                out_tex["8"] = self.url(p) if p else None
        uw = sec(4, 0, skin) or sec(4, 0, 0)
        if uw:
            layer(uw["tex"][0], 5)
            layer(uw["tex"][1], 3)
        fc = sec(1, face, skin) or sec(1, 0, skin)
        if fc:
            layer(fc["tex"][0], FACE_LOWER)
            layer(fc["tex"][1], FACE_UPPER)
        fh = sec(2, facial, hair_color)
        if fh:
            layer(fh["tex"][0], FACE_LOWER)
            layer(fh["tex"][1], FACE_UPPER)
        hr = sec(3, hair_style, hair_color) or sec(3, 0, hair_color)
        if hr:
            if hr["tex"][0]:
                p = self._pick([hr["tex"][0]], need)
                out_tex["6"] = self.url(p) if p else None
            layer(hr["tex"][1], FACE_LOWER)
            layer(hr["tex"][2], FACE_UPPER)

        # geosets: one per group; 0 (body) always
        geo: dict[int, int] = {0: 0, 4: 401, 5: 501, 7: 702, 13: 1301, 1: 101, 2: 201, 3: 301}
        hg = self.hair.get((race, gender, hair_style))
        hair_geoset = hg["geoset"] if hg else 1
        fs = self.facial.get((race, gender, facial))
        if fs:
            for i, grp in enumerate((1, 3, 2)):
                if fs[i]:
                    geo[grp] = grp * 100 + fs[i]
        if class_id == 6:
            geo[17] = 1703          # death knight eye glow

        items: list[dict] = []
        hide: set[int] = set()
        for slot in [0, 2, 3, 4, 5, 6, 7, 8, 9, 14, 15, 16, 17, 18]:
            it = gear.get(slot)
            if not it:
                continue
            d = self.idi.get(it["display"])
            if not d:
                continue
            gg = d["geo"]
            if slot == 0:
                if d["model"][0]:
                    base = d["model"][0].rsplit(".", 1)[0]
                    m = self._pick([f"Item\\ObjectComponents\\Head\\{base}_{RACE_CODE[race]}{g}.m2"], need)
                    t = self._pick([f"Item\\ObjectComponents\\Head\\{d['tex'][0]}.blp"], need) if d["tex"][0] else None
                    if m:
                        items.append({"slot": "head", "attach": ATT_HELM, "model": self.url(m), "texture": self.url(t) if t else None,
                                      "files": self._fixed_textures(m, need)})
                vis = self.helm_vis.get(d["helm_vis"][gender])
                if vis:
                    bit = 1 << (race - 1) if race <= 32 else 0
                    for grp, mask in zip((0, 1, 2, 3, 7, 17), vis):
                        if mask & bit:
                            hide.add(grp)
            elif slot == 2:
                for i, att in ((0, ATT_SHOULDER_L), (1, ATT_SHOULDER_R)):
                    if d["model"][i]:
                        m = self._pick([f"Item\\ObjectComponents\\Shoulder\\{d['model'][i].rsplit('.', 1)[0]}.m2"], need)
                        t = self._pick([f"Item\\ObjectComponents\\Shoulder\\{d['tex'][i]}.blp"], need) if d["tex"][i] else None
                        if m:
                            items.append({"slot": "shoulder", "attach": att, "model": self.url(m), "texture": self.url(t) if t else None,
                                          "files": self._fixed_textures(m, need)})
            elif slot in (3, 4):
                if gg[0]:
                    geo[8] = 801 + gg[0]
                if slot == 4 and gg[1]:
                    geo[10] = 1001 + gg[1]
                if slot == 4 and gg[2]:
                    geo[13] = 1301 + gg[2]
            elif slot == 5 and gg[0]:
                geo[18] = 1801 + gg[0]
            elif slot == 6:
                if gg[0]:
                    geo[11] = 1101 + gg[0]
                if gg[1]:
                    geo[9] = 901 + gg[1]
                if gg[2] and geo.get(13, 1301) == 1301:
                    geo[13] = 1301 + gg[2]
            elif slot == 7:
                geo[5] = 501 + gg[0]
            elif slot == 9:
                geo[4] = 401 + gg[0]
            elif slot == 14:
                geo[15] = 1501 + gg[0]
                if d["tex"][0]:
                    t = self._pick([f"Item\\ObjectComponents\\Cape\\{d['tex'][0]}.blp"], need)
                    out_tex["2"] = self.url(t) if t else None
            elif slot == 18:
                geo[12] = 1201 + (gg[0] or 1)
            elif slot in (15, 16, 17) and d["model"][0]:
                shield = it["inv"] == 14
                folder_ = "Shield" if shield else "Weapon"
                att = ATT_HAND_R if slot == 15 else (ATT_SHIELD if shield else ATT_HAND_L)
                if slot == 17 and (16 in gear or it["inv"] not in (15, 26)):
                    continue
                m = self._pick([f"Item\\ObjectComponents\\{folder_}\\{d['model'][0].rsplit('.', 1)[0]}.m2"], need)
                t = self._pick([f"Item\\ObjectComponents\\{folder_}\\{d['tex'][0]}.blp"], need) if d["tex"][0] else None
                if m:
                    items.append({"slot": SLOT_NAMES[slot], "attach": att, "model": self.url(m), "texture": self.url(t) if t else None,
                                  "files": self._fixed_textures(m, need)})
        for slot in TEXTURE_ORDER:
            it = gear.get(slot)
            d = self.idi.get(it["display"]) if it else None
            if not d:
                continue
            for i, (region, folder_) in enumerate(REGIONS):
                name = d["parts"][i]
                if name:
                    base = f"Item\\TextureComponents\\{folder_}\\{name}"
                    p = self._pick([f"{base}_{g}.blp", f"{base}_U.blp"], need)
                    if p:
                        layers.append({"region": region, "file": self.url(p)})
        if 0 in hide:
            hair_geoset = 0
        for grp in hide:
            if grp in (1, 2, 3):
                geo[grp] = grp * 100 + 1
            elif grp == 7:
                geo[7] = 701
            elif grp == 17:
                geo.pop(17, None)
        geosets = sorted(set(geo.values()) | ({hair_geoset} if hair_geoset else set()))
        m = self._pick([model], need)
        files = self._fixed_textures(m, need) if m else {}
        return {"race": race, "gender": gender, "model": self.url(m) if m else None, "files": files,
                "layout": {"w": layout["w"], "h": layout["h"], "sections": layout["sections"]},
                "body": layers, "textures": out_tex, "geosets": geosets, "items": items,
                "missing": sorted(set(need)), "ready": not need}

    # ------------------------------------------------------------------ from the characters DB
    def gear_of(self, realm_cfg, guid: int) -> dict[int, dict]:
        rows = self.query(realm_cfg.characters_db,
                          "SELECT ci.slot, ii.itemEntry, t.transmogrifyId AS transmog FROM character_inventory ci "
                          "JOIN item_instance ii ON ii.guid = ci.item LEFT JOIN item_instance_transmog t ON t.itemGuid = ii.guid "
                          "WHERE ci.guid = %s AND ci.bag = 0 AND ci.slot < 19", (guid,))
        if not rows:
            return {}
        entries = sorted({r["itemEntry"] for r in rows} | {r["transmog"] for r in rows if r.get("transmog")})
        info = {r["entry"]: r for r in self.query(realm_cfg.world_db,
                "SELECT entry, displayid, InventoryType FROM item_template WHERE entry IN (" + ",".join(["%s"] * len(entries)) + ")",
                tuple(entries))}
        out = {}
        for r in rows:
            i = info.get(r["itemEntry"])
            look = info.get(r.get("transmog") or 0) or i       # transmogrified: the other item's look
            if i:
                out[r["slot"]] = {"display": look["displayid"], "inv": i["InventoryType"], "item": r["itemEntry"]}
        return out

    def for_character(self, realm_cfg, name: str) -> dict:
        rows = self.query(realm_cfg.characters_db,
                          "SELECT guid, name, race, gender, class, playerBytes, playerBytes2 FROM characters "
                          "WHERE name = %s AND deleteDate IS NULL", (name,))
        if not rows:
            raise LookupError(f"no character {name!r}")
        c = rows[0]
        b1, b2 = int(c["playerBytes"]), int(c["playerBytes2"])
        rec = self.recipe(c["race"], c["gender"], b1 & 0xFF, (b1 >> 8) & 0xFF, (b1 >> 16) & 0xFF, (b1 >> 24) & 0xFF,
                          b2 & 0xFF, c["class"], self.gear_of(realm_cfg, c["guid"]))
        return {"character": c["name"], **rec}

    def needed(self, realms: dict) -> dict:
        """Client files not converted yet for any character of these realms (for data/extract_models.py)."""
        need, chars, errors = set(), 0, 0
        for key, r in realms.items():
            for c in self.query(r.characters_db, "SELECT name FROM characters WHERE deleteDate IS NULL", ()):
                try:
                    rec = self.for_character(r, c["name"])
                except (LookupError, KeyError):
                    errors += 1
                    continue
                chars += 1
                need.update(rec["missing"])
        return {"characters": chars, "skipped": errors, "needed": sorted(need)}
