"""Phase 6: client-data cross-checks and spawn reports. Read-only (SELECT-only MySQL user + the client
DBC/DB2 files the server's extractor already wrote to ~/skyfire/data).

- `ClientData`: id sets and a few records from the 5.4.8 client files (layouts from the fork's
  DBCfmt.h / DB2fmt.h).
- `DataChecks.run(realm)`: world DB references checked against the client data (display ids, spells,
  maps, factions, vehicles, area triggers, quest POIs, items) plus spawns whose template is missing.
  Each check returns a count and up to `SAMPLES` rows. Runs are kept in the store, so a run says what
  changed since the last one.
- `DataChecks.spell_bonus(realm)`: spell_bonus_data against the client's spell power, attack power and
  tooltip coefficients (spellbonus.py), grouped; the run keeps its non-agreeing rows as the `spell_bonus` check.
- `DataChecks.stacked(realm)`: duplicate spawns (same entry, same place, same phase and difficulty) and
  stacked spawns (different entries on the same spot).
- `DataChecks.density(realm, zone)`: spawn counts per grid cell of a zone, with unusually crowded cells
  flagged; `hotspots(realm)` does the same over every map.

Items: the server builds its item list from the client's Item.db2 + Item-sparse.db2 and then
item_template on top, and answers the client's item queries from that list. So an item reference is
valid when either has the id. An item_template row whose class/subclass/slot/display differs from the
client's Item.db2 is reported, because the client shows its own copy (it never asks the server about
items its files already have): the server sorts and checks it one way, the client shows it another.
"""
from __future__ import annotations

import json
import logging
import math
import statistics
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path

from .dbc import Dbc
from .lookups import Db2

log = logging.getLogger("farsight.clientdata")

SAMPLES = 200
MAP_LIMIT = 17066.666  # 32 * 533.33: anything further out is off the map grid
SEVERITY_ORDER = {"error": 0, "warn": 1, "info": 2}
# spell_bonus groups the run lists as findings (the rest is in `datacheck spell-bonus`)
SPELL_BONUS_PROBLEMS = ("differs", "zero_where_client_has_value", "no_client_source",
                        "class_spells_with_client_ap_but_no_row", "split_coefficient")


class ClientData:
    """Lazily loaded id sets from the client files."""

    def __init__(self, dbc_dir: str):
        self.dir = Path(dbc_dir).expanduser()
        self.db2_dir = self.dir.parent / "db2"
        self._lock = threading.Lock()
        self.loaded = False
        self.error: str | None = None

    def ensure(self) -> "ClientData":
        if not self.loaded:
            with self._lock:
                if not self.loaded:
                    try:
                        self._load()
                    except Exception as e:  # noqa: BLE001
                        self.error = str(e)
                        log.exception("loading client data failed")
                    self.loaded = True
        return self

    def _ids(self, name: str, col: int = 0) -> set[int]:
        p = self.dir / f"{name}.dbc"
        if not p.is_file():
            log.warning("missing %s", p)
            self.missing_files.append(p.name)
            return set()
        return {r[col] for r in Dbc(p).rows()}

    def _load(self) -> None:
        t0 = time.time()
        self.missing_files: list[str] = []
        self.creature_display = self._ids("CreatureDisplayInfo")
        self.go_display = self._ids("GameObjectDisplayInfo")
        self.item_display = self._ids("ItemDisplayInfo")
        self.spells = self._ids("Spell")
        self.maps = self._ids("Map")
        self.faction_templates = self._ids("FactionTemplate")
        self.vehicles = self._ids("Vehicle")
        self.phases = self._ids("Phase")
        self.titles = self._ids("CharTitles")
        self.skills = self._ids("SkillLine")
        self.families = self._ids("CreatureFamily")
        self.emotes = self._ids("Emotes")
        self.area_triggers: dict[int, dict] = {}
        p = self.dir / "AreaTrigger.dbc"  # nifffxxxfffffxxx: id, map, x, y, z, ..., radius, box l/w/h/o
        if p.is_file():
            for r in Dbc(p).rows():
                self.area_triggers[r[0]] = {"map": r[1], "x": Dbc.f(r[2]), "y": Dbc.f(r[3]), "z": Dbc.f(r[4]),
                                            "radius": Dbc.f(r[8])}
        self.wma: dict[int, dict] = {}
        p = self.dir / "WorldMapArea.dbc"  # id, map, area, name, left/right (world y), top/bottom (world x)
        if p.is_file():
            d = Dbc(p)
            for r in d.rows():
                self.wma[r[0]] = {"id": r[0], "map": r[1], "area": r[2], "name": d.string(r[3]),
                                  "y_left": Dbc.f(r[4]), "y_right": Dbc.f(r[5]),
                                  "x_top": Dbc.f(r[6]), "x_bottom": Dbc.f(r[7])}
        # items: Item.db2 = id, class, subclass, sound subclass, material, display, inventory type, sheath
        self.items: dict[int, tuple[int, int, int, int]] = {}
        self.items_sparse: set[int] = set()
        for name in ("Item", "Item-sparse"):
            p = self.db2_dir / f"{name}.db2"
            if not p.is_file():
                self.missing_files.append(p.name)
                continue
            d = Db2(p)
            if name == "Item":
                self.items = {r[0]: (r[1], r[2], r[5], r[6]) for r in d.rows()}
            else:
                self.items_sparse = {r[0] for r in d.rows()}
        log.info("client data: %d displays, %d spells, %d maps, %d area triggers, %d items (%.1fs)",
                 len(self.creature_display), len(self.spells), len(self.maps), len(self.area_triggers),
                 len(self.items), time.time() - t0)

    def summary(self) -> dict:
        self.ensure()
        return {"dir": str(self.dir), "db2_dir": str(self.db2_dir), "error": self.error,
                "missing_files": self.missing_files,
                "counts": {"creature_display": len(self.creature_display), "go_display": len(self.go_display),
                           "item_display": len(self.item_display), "spells": len(self.spells),
                           "maps": len(self.maps), "faction_templates": len(self.faction_templates),
                           "vehicles": len(self.vehicles), "phases": len(self.phases),
                           "area_triggers": len(self.area_triggers), "world_map_areas": len(self.wma),
                           "items": len(self.items), "items_sparse": len(self.items_sparse)}}


class Check:
    def __init__(self, cid: str, title: str, severity: str, table: str, why: str):
        self.id, self.title, self.severity, self.table, self.why = cid, title, severity, table, why
        self.count = 0
        self.live: int | None = None  # rows that matter in game now (spawned / quest can be started)
        self._live: list[dict] = []
        self._other: list[dict] = []
        self.patterns: Counter | None = None

    def add(self, live: bool | None = None, **row) -> None:
        """live=None: the check has no notion of live; else live rows are counted and listed first."""
        self.count += 1
        if live is not None:
            self.live = (self.live or 0) + (1 if live else 0)
            row["live"] = bool(live)
        target = self._live if live else self._other
        if len(target) < SAMPLES:
            target.append(row)

    def pattern(self, key) -> None:
        if self.patterns is None:
            self.patterns = Counter()
        self.patterns[key] += 1

    def out(self, samples: bool = True) -> dict:
        d = {"id": self.id, "title": self.title, "severity": self.severity, "table": self.table,
             "why": self.why, "count": self.count}
        if self.live is not None:
            d["live"] = self.live
        if self.patterns:
            d["patterns"] = [{"what": k, "count": n} for k, n in self.patterns.most_common(25)]
        if samples:
            d["samples"] = (self._live + self._other)[:SAMPLES]
        return d


def _spell_list(s) -> list[int]:
    out = []
    for part in str(s or "").replace(",", " ").split():
        try:
            out.append(int(part))
        except ValueError:
            pass
    return out


class DataChecks:
    def __init__(self, cfg, names, store, game, client: ClientData):
        self.cfg, self.names, self.store, self.game, self.cd = cfg, names, store, game, client
        self._run_lock = threading.Lock()
        self._spawn_cache: dict[tuple, tuple[float, list]] = {}
        self.spell_data = None     # callable -> spellaudit.SpellData; main sets it to share the audit's copy
        self._bonus = None
        self._bonus_lock = threading.Lock()
        self.store.db.execute("CREATE TABLE IF NOT EXISTS datacheck_runs (id INTEGER PRIMARY KEY, realm TEXT, "
                              "t INTEGER, actor TEXT, report TEXT)")

    def q(self, db, sql, args=()):
        return self.names.query(db, sql, args)

    def _world(self, realm: str) -> str:
        return self.cfg.realms[realm].world_db

    # ------------------------------------------------------------------ cross-checks
    def run(self, realm: str, actor: str = "") -> dict:
        if not self._run_lock.acquire(blocking=False):
            raise RuntimeError("a data check is already running")
        try:
            return self._run(realm, actor)
        finally:
            self._run_lock.release()

    def _run(self, realm: str, actor: str) -> dict:
        cd = self.cd.ensure()
        if cd.error:
            raise RuntimeError(f"client data unavailable: {cd.error}")
        w = self._world(realm)
        t0 = time.time()
        checks: list[Check] = []

        def new(*a) -> Check:
            c = Check(*a)
            checks.append(c)
            return c

        # creatures --------------------------------------------------------------
        ct = self.q(w, "SELECT entry, name, modelid1, modelid2, modelid3, modelid4, faction_A, faction_H, "
                       "spell1, spell2, spell3, spell4, spell5, spell6, spell7, spell8, VehicleId, family "
                       "FROM creature_template")
        templates = {r["entry"]: r["name"] for r in ct}
        spawned_c = {r["id"] for r in self.q(w, "SELECT DISTINCT id FROM creature")}
        spawned_go = {r["id"] for r in self.q(w, "SELECT DISTINCT id FROM gameobject")}
        startable = {r["quest"] for r in self.q(w, "SELECT s.quest FROM creature_queststarter s "
                                                   "JOIN (SELECT DISTINCT id FROM creature) c ON c.id = s.id "
                                                   "UNION SELECT s.quest FROM gameobject_queststarter s "
                                                   "JOIN (SELECT DISTINCT id FROM gameobject) g ON g.id = s.id "
                                                   "UNION SELECT startquest FROM item_template WHERE startquest > 0")}
        c_disp = new("creature_display", "Creature template uses a display id the client doesn't have", "error",
                     "creature_template.modelid1-4", "the creature is invisible or shows as a cube in game")
        c_nomodel = new("creature_no_model", "Creature template has no display id at all", "error",
                        "creature_template.modelid1-4", "the server refuses to spawn it")
        c_fac = new("creature_faction", "Creature faction isn't a client FactionTemplate", "error",
                    "creature_template.faction_A/H", "the client can't tell whether it's hostile")
        c_spell = new("creature_spell", "Creature template spell isn't in the client's Spell.dbc", "warn",
                      "creature_template.spell1-8", "the server skips it; pet/vehicle action bars show a blank")
        c_veh = new("creature_vehicle", "VehicleId isn't in the client's Vehicle.dbc", "error",
                    "creature_template.VehicleId", "boarding fails or the client crashes")
        c_fam = new("creature_family", "Creature family isn't in CreatureFamily.dbc", "warn",
                    "creature_template.family", "pet talents/abilities for that family don't work")
        for r in ct:
            models = [r[f"modelid{i}"] for i in range(1, 5) if r[f"modelid{i}"]]
            if not models:
                c_nomodel.add(r["entry"] in spawned_c, entry=r["entry"], name=r["name"])
            for m in models:
                if m not in cd.creature_display:
                    c_disp.add(r["entry"] in spawned_c, entry=r["entry"], name=r["name"], display=m)
            for f in ("faction_A", "faction_H"):
                if r[f] and r[f] not in cd.faction_templates:
                    c_fac.add(r["entry"] in spawned_c, entry=r["entry"], name=r["name"], field=f, faction=r[f])
            for i in range(1, 9):
                s = r[f"spell{i}"]
                if s and s not in cd.spells:
                    c_spell.add(r["entry"] in spawned_c, entry=r["entry"], name=r["name"], field=f"spell{i}", spell=s)
            if r["VehicleId"] and r["VehicleId"] not in cd.vehicles:
                c_veh.add(r["entry"] in spawned_c, entry=r["entry"], name=r["name"], vehicle=r["VehicleId"])
            if r["family"] and r["family"] not in cd.families:
                c_fam.add(r["entry"] in spawned_c, entry=r["entry"], name=r["name"], family=r["family"])

        c_addon = new("addon_aura", "Creature addon aura isn't in the client's Spell.dbc", "warn",
                      "creature_template_addon/creature_addon.auras", "the aura is skipped at spawn")
        c_mount = new("addon_mount", "Creature addon mount display isn't in CreatureDisplayInfo.dbc", "error",
                      "creature_template_addon/creature_addon.mount", "the mount is invisible")
        c_emote = new("addon_emote", "Creature addon emote isn't in Emotes.dbc", "warn",
                      "creature_template_addon/creature_addon.emote", "the creature stands still instead")
        for table, key in (("creature_template_addon", "entry"), ("creature_addon", "guid")):
            for r in self.q(w, f"SELECT {key} AS k, mount, emote, auras FROM {table} "
                               "WHERE mount <> 0 OR emote <> 0 OR (auras IS NOT NULL AND auras <> '')"):
                for s in _spell_list(r["auras"]):
                    if s not in cd.spells:
                        c_addon.add(table=table, **{key: r["k"]}, spell=s)
                if r["mount"] and r["mount"] not in cd.creature_display:
                    c_mount.add(table=table, **{key: r["k"]}, display=r["mount"])
                if r["emote"] and r["emote"] not in cd.emotes:
                    c_emote.add(table=table, **{key: r["k"]}, emote=r["emote"])

        # gameobjects ------------------------------------------------------------
        gt = self.q(w, "SELECT entry, name, type, displayId, faction FROM gameobject_template")
        go_templates = {r["entry"]: r["name"] for r in gt}
        c_godisp = new("go_display", "Gameobject display id isn't in GameObjectDisplayInfo.dbc", "error",
                       "gameobject_template.displayId",
                       "the object is invisible; for traps, spell focuses and aura generators that's often on purpose")
        c_gofac = new("go_faction", "Gameobject faction isn't a client FactionTemplate", "warn",
                      "gameobject_template.faction", "")
        for r in gt:
            if r["displayId"] and r["displayId"] not in cd.go_display:
                c_godisp.add(r["entry"] in spawned_go, entry=r["entry"], name=r["name"], type=r["type"],
                             display=r["displayId"], invisible_type=r["type"] in (6, 8, 30))
            if r["faction"] and r["faction"] not in cd.faction_templates:
                c_gofac.add(r["entry"] in spawned_go, entry=r["entry"], name=r["name"], faction=r["faction"])

        # spawns -----------------------------------------------------------------
        c_orphan = new("spawn_no_template", "Spawn whose template doesn't exist", "error",
                       "creature/gameobject.id", "the server skips the spawn at startup")
        c_map = new("spawn_map", "Spawn on a map the client doesn't have", "error", "creature/gameobject.map",
                    "nobody can ever see it")
        c_off = new("spawn_off_grid", "Spawn outside the map grid (|x| or |y| > 17066)", "error",
                    "creature/gameobject.position_x/y", "")
        c_phase = new("spawn_phase", "Spawn phaseId isn't in the client's Phase.dbc (server-only phase)", "info",
                      "creature/gameobject.phaseId",
                      "fine for who sees it (the server decides), but the client can't use it for terrain swaps")
        c_cmodel = new("spawn_model", "Spawn overrides the display with one the client doesn't have", "error",
                       "creature.modelid", "")
        for kind, tmpl in (("creature", templates), ("gameobject", go_templates)):
            extra = ", modelid" if kind == "creature" else ""
            for r in self.q(w, f"SELECT guid, id, map, phaseId, position_x AS x, position_y AS y{extra} FROM {kind}"):
                if r["id"] not in tmpl:
                    c_orphan.add(kind=kind, guid=r["guid"], entry=r["id"], map=r["map"])
                if r["map"] not in cd.maps:
                    c_map.add(kind=kind, guid=r["guid"], entry=r["id"], map=r["map"])
                if abs(r["x"]) > MAP_LIMIT or abs(r["y"]) > MAP_LIMIT:
                    c_off.add(kind=kind, guid=r["guid"], entry=r["id"], map=r["map"], x=r["x"], y=r["y"])
                if r["phaseId"] and r["phaseId"] not in cd.phases:
                    c_phase.add(kind=kind, guid=r["guid"], entry=r["id"], phase=r["phaseId"])
                if kind == "creature" and r["modelid"] and r["modelid"] not in cd.creature_display:
                    c_cmodel.add(guid=r["guid"], entry=r["id"], display=r["modelid"])

        # items --------------------------------------------------------------------
        it = self.q(w, "SELECT entry, name, class, subclass, displayid, InventoryType FROM item_template")
        db_items = {r["entry"]: r for r in it}
        client_items = set(cd.items) & cd.items_sparse
        all_items = client_items | set(db_items)
        c_idisp = new("item_display", "Item display id isn't in ItemDisplayInfo.dbc", "error",
                      "item_template.displayid", "the item shows a red '?' icon and no model")
        c_idiff = new("item_differs", "item_template disagrees with the client's Item.db2", "warn",
                      "item_template.class/subclass/InventoryType/displayid",
                      "the client shows its own copy, so in game the item looks, sorts or equips differently "
                      "from what the server thinks")
        c_ionly = new("item_server_only", "Item only on the server (not in the client's files)", "info",
                      "item_template", "fine: the client asks the server for it the first time it sees it")
        for r in it:
            e = r["entry"]
            if r["displayid"] and r["displayid"] not in cd.item_display:
                c_idisp.add(entry=e, name=r["name"], display=r["displayid"])
            ci = cd.items.get(e)
            if ci is None:
                c_ionly.add(entry=e, name=r["name"])
                continue
            diff = {}
            for i, f in enumerate(("class", "subclass", "displayid", "InventoryType")):
                if r[f] != ci[i]:
                    diff[f] = {"server": r[f], "client": ci[i]}
            if diff:
                c_idiff.add(entry=e, name=r["name"], differs=diff)
                for f, v in diff.items():
                    c_idiff.pattern(f"{f}: server {v['server']}, client {v['client']}")

        c_iref = new("item_missing", "Reference to an item that exists nowhere", "error",
                     "loot / npc_vendor / creature_equip_template / quest_template",
                     "the loot, vendor slot, weapon or reward is silently dropped")
        for table in ("creature_loot_template", "gameobject_loot_template", "item_loot_template",
                      "reference_loot_template", "pickpocketing_loot_template", "skinning_loot_template",
                      "disenchant_loot_template", "fishing_loot_template", "prospecting_loot_template",
                      "milling_loot_template", "spell_loot_template", "mail_loot_template"):
            try:
                rows = self.q(w, f"SELECT entry, item FROM {table} WHERE mincountOrRef >= 0 AND item >= 0")  # < 0: currency
            except Exception:  # noqa: BLE001  (table missing in this world DB)
                continue
            for r in rows:
                if r["item"] not in all_items:
                    c_iref.add(table=table, entry=r["entry"], item=r["item"])
        for r in self.q(w, "SELECT entry, item, type FROM npc_vendor WHERE item > 0"):
            if r["type"] in (0, 1) and r["item"] not in all_items:  # type 2 = currency
                c_iref.add(table="npc_vendor", entry=r["entry"], item=r["item"])
        c_equip = new("equip_not_in_client", "NPC weapon not in the client's Item.db2", "warn",
                      "creature_equip_template.itemEntry1-3",
                      "the client draws NPC weapons from its own Item.db2, so the NPC shows empty-handed")
        for r in self.q(w, "SELECT entry, id, itemEntry1, itemEntry2, itemEntry3 FROM creature_equip_template"):
            for i in (1, 2, 3):
                v = r[f"itemEntry{i}"]
                if not v:
                    continue
                # NPC weapons only need the client's Item.db2 (display), not a full item
                if v not in cd.items and v not in db_items:
                    c_iref.add(table="creature_equip_template", entry=r["entry"], item=v)
                elif v not in cd.items:
                    c_equip.add(r["entry"] in spawned_c, entry=r["entry"], id=r["id"], item=v)

        # quests -------------------------------------------------------------------
        qcols = ["RewardItemId1", "RewardItemId2", "RewardItemId3", "RewardItemId4"] + \
                [f"RewardChoiceItemId{i}" for i in range(1, 7)] + \
                ["SourceItemId"] + [f"RequiredSourceItemId{i}" for i in range(1, 5)]
        qt = self.q(w, "SELECT Id, Title, RewardSpell, RewardSpellCast, SourceSpellId, RewardTitleId, RewardSkillId, "
                       "RequiredSkillId, PointMapId, " + ", ".join(qcols) + " FROM quest_template")
        quests = {r["Id"]: r["Title"] for r in qt}
        c_qspell = new("quest_spell", "Quest spell isn't in the client's Spell.dbc", "error",
                       "quest_template.RewardSpell/RewardSpellCast/SourceSpellId", "the reward or start spell never happens")
        c_qref = new("quest_reference", "Quest title/skill/map isn't in the client data", "warn",
                     "quest_template.RewardTitleId/RewardSkillId/RequiredSkillId/PointMapId", "")
        for r in qt:
            for f in ("RewardSpell", "RewardSpellCast", "SourceSpellId"):
                if r[f] and r[f] > 0 and r[f] not in cd.spells:
                    c_qspell.add(r["Id"] in startable, quest=r["Id"], title=r["Title"], field=f, spell=r[f])
            for f, s in (("RewardTitleId", cd.titles), ("RewardSkillId", cd.skills),
                         ("RequiredSkillId", cd.skills), ("PointMapId", cd.maps)):
                if r[f] and r[f] not in s:
                    c_qref.add(r["Id"] in startable, quest=r["Id"], title=r["Title"], field=f, value=r[f])
            for f in qcols:
                if r[f] and r[f] not in all_items:
                    c_iref.add(table="quest_template", entry=r["Id"], field=f, item=r[f])
        c_qobj = new("quest_objective", "Quest objective points at something that doesn't exist", "error",
                     "quest_objective.objectId", "the objective can never be completed")
        for r in self.q(w, "SELECT questId, id, type, objectId FROM quest_objective"):
            t, o = r["type"], r["objectId"]
            bad = ((t in (0, 3) and o not in templates) or (t == 1 and o not in all_items)
                   or (t == 2 and o not in go_templates) or (t == 5 and o not in cd.spells))
            if bad:
                c_qobj.add(r["questId"] in startable, quest=r["questId"], objective=r["id"], type=t, object=o,
                           title=quests.get(r["questId"]))

        # quest POIs -----------------------------------------------------------------
        c_poi = new("quest_poi", "Quest POI on a map or world map area the client doesn't have", "error",
                    "quest_poi.mapid/WorldMapAreaId", "the quest shows no area on the map")
        c_poiq = new("quest_poi_no_quest", "Quest POI for a quest that doesn't exist", "info", "quest_poi.questId", "")
        c_poimap = new("quest_poi_wrong_map", "Quest POI's world map area belongs to another map", "warn",
                       "quest_poi.mapid/WorldMapAreaId", "the area is drawn on the wrong map or not at all")
        c_poiout = new("quest_poi_outside", "Quest POI points lie outside its world map area", "warn",
                       "quest_poi_points", "the blob is drawn off the zone map, or not at all")
        c_poinone = new("quest_poi_no_points", "Quest POI without points", "warn", "quest_poi_points",
                        "no area is drawn")
        pts = defaultdict(list)
        for r in self.q(w, "SELECT questId, id, x, y FROM quest_poi_points"):
            pts[(r["questId"], r["id"])].append((r["x"], r["y"]))
        for r in self.q(w, "SELECT questId, id, mapid, WorldMapAreaId FROM quest_poi"):
            key = (r["questId"], r["id"])
            if r["questId"] not in quests:
                c_poiq.add(quest=r["questId"], poi=r["id"])
            if r["mapid"] not in cd.maps or (r["WorldMapAreaId"] and r["WorldMapAreaId"] not in cd.wma):
                c_poi.add(r["questId"] in startable, quest=r["questId"], poi=r["id"], map=r["mapid"],
                          wma=r["WorldMapAreaId"], title=quests.get(r["questId"]))
                continue
            wa = cd.wma.get(r["WorldMapAreaId"])
            if wa and wa["map"] != r["mapid"]:
                c_poimap.add(r["questId"] in startable, quest=r["questId"], poi=r["id"], map=r["mapid"], wma=r["WorldMapAreaId"],
                             wma_map=wa["map"], wma_name=wa["name"])
            p = pts.get(key)
            if not p:
                c_poinone.add(r["questId"] in startable, quest=r["questId"], poi=r["id"], title=quests.get(r["questId"]))
            elif wa and wa["x_top"] != wa["x_bottom"]:
                xlo, xhi = sorted((wa["x_top"], wa["x_bottom"]))
                ylo, yhi = sorted((wa["y_left"], wa["y_right"]))
                pad = 0.1 * max(xhi - xlo, yhi - ylo)
                out = [pt for pt in p if not (xlo - pad <= pt[0] <= xhi + pad and ylo - pad <= pt[1] <= yhi + pad)]
                if len(out) == len(p):
                    c_poiout.add(r["questId"] in startable, quest=r["questId"], poi=r["id"], title=quests.get(r["questId"]),
                                 wma=r["WorldMapAreaId"], wma_name=wa["name"], first_point=p[0])

        # area triggers -------------------------------------------------------------
        c_at = new("areatrigger", "Area trigger id isn't in the client's AreaTrigger.dbc", "error",
                   "areatrigger_teleport/areatrigger_scripts/areatrigger_involvedrelation",
                   "the client never sends it, so it never fires")
        c_attgt = new("areatrigger_target", "Teleport target map isn't in Map.dbc or is off the grid", "error",
                      "areatrigger_teleport.target_map", "")
        for r in self.q(w, "SELECT id, name, target_map, target_position_x AS x, target_position_y AS y "
                           "FROM areatrigger_teleport"):
            if r["id"] not in cd.area_triggers:
                c_at.add(table="areatrigger_teleport", id=r["id"], name=r["name"])
            if r["target_map"] not in cd.maps or abs(r["x"]) > MAP_LIMIT or abs(r["y"]) > MAP_LIMIT:
                c_attgt.add(id=r["id"], name=r["name"], map=r["target_map"], x=r["x"], y=r["y"])
        for table, col in (("areatrigger_scripts", "entry"), ("areatrigger_involvedrelation", "id")):
            for r in self.q(w, f"SELECT {col} AS id FROM {table}"):
                if r["id"] not in cd.area_triggers:
                    c_at.add(table=table, id=r["id"])

        # spells in server tables ------------------------------------------------------
        c_sp = new("spell_table", "Spell table row for a spell the client doesn't have", "warn",
                   "spell_* / npc_trainer / smart_scripts", "the row does nothing (or the server skips it)")
        for table, col in (("spell_area", "spell"), ("spell_linked_spell", "spell_trigger"),
                           ("spell_linked_spell", "spell_effect"), ("spell_bonus_data", "entry"),
                           ("spell_proc", "spellId"), ("spell_proc_event", "entry"),
                           ("spell_script_names", "spell_id")):
            try:
                rows = self.q(w, f"SELECT DISTINCT {col} AS s FROM {table}")
            except Exception:  # noqa: BLE001
                continue
            for r in rows:
                s = abs(r["s"] or 0)
                if s and s not in cd.spells:
                    c_sp.add(table=table, column=col, spell=r["s"])
        for r in self.q(w, "SELECT entry, spell FROM npc_trainer WHERE spell > 0"):
            if r["spell"] not in cd.spells:
                c_sp.add(table="npc_trainer", entry=r["entry"], spell=r["spell"])
        for r in self.q(w, "SELECT entryorguid, source_type, id, action_type, action_param1 FROM smart_scripts "
                           "WHERE action_type IN (11, 28, 75, 85, 86) AND action_param1 > 0"):
            if r["action_param1"] not in cd.spells:
                c_sp.add(table="smart_scripts", entryorguid=r["entryorguid"], source_type=r["source_type"],
                         id=r["id"], action=r["action_type"], spell=r["action_param1"])

        # spell_bonus_data vs the client's coefficients (the full grouped report: spell_bonus())
        c_sb = new("spell_bonus", "spell_bonus_data value that isn't the client's coefficient", "warn",
                   "spell_bonus_data", "the spell gets more or less spell/attack power than in 5.4.8 (or none)")
        try:
            sb = self.spell_bonus(realm)
            for g in SPELL_BONUS_PROBLEMS:
                for e in sb["groups"][g]:
                    c_sb.add(group=g, **e)
                    c_sb.pattern(g)
        except Exception as e:  # noqa: BLE001
            log.exception("spell_bonus check failed")
            c_sb.add(error=str(e)[:200])

        report = {"realm": realm, "world_db": w, "t": int(time.time() * 1000), "by": actor,
                  "seconds": round(time.time() - t0, 1), "client": self.cd.summary()["counts"],
                  "checks": [c.out() for c in sorted(checks, key=lambda c: (SEVERITY_ORDER[c.severity],
                                                                             -(c.live if c.live is not None else c.count),
                                                                             -c.count))]}
        report["totals"] = {s: sum(c["count"] for c in report["checks"] if c["severity"] == s)
                            for s in ("error", "warn", "info")}
        # rows that matter in game now: live where the check knows it, else every row
        report["totals_live"] = {s: sum(c.get("live", c["count"]) for c in report["checks"] if c["severity"] == s)
                                 for s in ("error", "warn", "info")}
        prev = self.last(realm)
        if prev:
            before = {c["id"]: c["count"] for c in prev["checks"]}
            report["changes"] = {"since": prev["t"], "by_check": {c["id"]: c["count"] - before.get(c["id"], 0)
                                                                  for c in report["checks"]
                                                                  if c["count"] != before.get(c["id"], 0)}}
        self.store.db.execute("INSERT INTO datacheck_runs(realm,t,actor,report) VALUES(?,?,?,?)",
                              (realm, report["t"], actor, json.dumps(report)))
        self.store.db.execute("DELETE FROM datacheck_runs WHERE realm=? AND id NOT IN "
                              "(SELECT id FROM datacheck_runs WHERE realm=? ORDER BY id DESC LIMIT 20)", (realm, realm))
        return report

    # ------------------------------------------------------------------ spell_bonus_data
    def _bonus_check(self):
        with self._bonus_lock:
            if self._bonus is None:
                from .spellaudit import SpellData
                from .spellbonus import SpellBonusCheck, SpellTexts
                sd = self.spell_data() if self.spell_data else SpellData(str(self.cd.dir))
                self._bonus = SpellBonusCheck(sd, SpellTexts(str(self.cd.dir)))
            return self._bonus

    def spell_bonus(self, realm: str, group: str | None = None, spell: int | None = None) -> dict:
        """spell_bonus_data against the client (spellbonus.py): groups agree, differs, no_client_source,
        zero_where_client_has_value, class_spells_with_client_ap_but_no_row, split_coefficient."""
        from .spellbonus import GROUPS, load_rows
        if group and group not in GROUPS:
            raise LookupError(f"no group {group!r}: {', '.join(GROUPS)}")
        w = self._world(realm)
        rep = self._bonus_check().report(*load_rows(self.q, w), spell=spell)
        out = {"realm": realm, "world_db": w, "t": int(time.time() * 1000), **rep}
        if group:
            out["groups"] = {group: rep["groups"][group]}
        return out

    def last(self, realm: str) -> dict | None:
        row = self.store.db.execute("SELECT report FROM datacheck_runs WHERE realm=? ORDER BY id DESC LIMIT 1",
                                    (realm,)).fetchone()
        return json.loads(row["report"]) if row else None

    def history(self, realm: str) -> list[dict]:
        out = []
        for row in self.store.db.execute("SELECT report FROM datacheck_runs WHERE realm=? ORDER BY id DESC", (realm,)):
            r = json.loads(row["report"])
            out.append({"t": r["t"], "by": r.get("by"), "seconds": r["seconds"], "totals": r["totals"]})
        return out

    # ------------------------------------------------------------------ spawns
    def _spawns(self, realm: str, kind: str) -> list[dict]:
        key = (realm, kind)
        hit = self._spawn_cache.get(key)
        if hit and time.time() - hit[0] < 300:
            return hit[1]
        w = self._world(realm)
        tmpl = "creature_template" if kind == "creature" else "gameobject_template"
        pool = "pool_creature" if kind == "creature" else "pool_gameobject"
        ev = "game_event_creature" if kind == "creature" else "game_event_gameobject"
        trig = "(t.flags_extra & 128) <> 0" if kind == "creature" else "0"  # CREATURE_FLAG_EXTRA_TRIGGER
        rows = self.q(w, f"SELECT s.guid, s.id, s.map, s.spawnMask, s.phaseId, s.phaseGroup, s.position_x AS x, "
                         f"s.position_y AS y, s.position_z AS z, t.name, (p.guid IS NOT NULL) AS pooled, "
                         f"COALESCE({trig}, 0) AS `trigger`, "
                         f"(e.guid IS NOT NULL) AS event FROM {kind} s LEFT JOIN {tmpl} t ON t.entry = s.id "
                         f"LEFT JOIN (SELECT DISTINCT guid FROM {pool}) p ON p.guid = s.guid "
                         f"LEFT JOIN (SELECT DISTINCT guid FROM {ev}) e ON e.guid = s.guid")
        self._spawn_cache[key] = (time.time(), rows)
        return rows

    def stacked(self, realm: str, kind: str = "creature", map_id: int | None = None,
                radius: float = 1.0, stack_radius: float = 0.3, limit: int = 500) -> dict:
        """Duplicates: same entry within `radius` yd (3D), same phase/phase group, overlapping difficulty
        mask. Stacked: different entries within `stack_radius`. Pool and event spawns are marked: one of
        a pool's spawns is up at a time, so their duplicates are usually fine."""
        rows = [r for r in self._spawns(realm, kind) if map_id is None or r["map"] == map_id]
        grid = defaultdict(list)
        for r in rows:
            grid[(r["map"], r["phaseId"], r["phaseGroup"], math.floor(r["x"]), math.floor(r["y"]))].append(r)
        dup_pairs, stack_pairs = [], []
        r2, s2 = radius * radius, stack_radius * stack_radius
        for (m, ph, pg, gx, gy), cell in grid.items():
            near = []
            for dx in (0, 1):
                for dy in (-1, 0, 1):
                    if dx == 0 and dy < 0:
                        continue
                    other = grid.get((m, ph, pg, gx + dx, gy + dy))
                    if other:
                        near.append((dx == 0 and dy == 0, other))
            for same, other in near:
                for i, a in enumerate(cell):
                    for b in (other[i + 1:] if same else other):
                        if not (a["spawnMask"] & b["spawnMask"]) and a["spawnMask"] and b["spawnMask"]:
                            continue
                        d = (a["x"] - b["x"]) ** 2 + (a["y"] - b["y"]) ** 2 + (a["z"] - b["z"]) ** 2
                        if a["id"] == b["id"] and d <= r2:
                            dup_pairs.append((a, b, d))
                        elif a["id"] != b["id"] and d <= s2:
                            stack_pairs.append((a, b, d))

        def groups(pairs):
            parent = {}

            def find(g):
                while parent.setdefault(g, g) != g:
                    parent[g] = parent[parent[g]]
                    g = parent[g]
                return g
            by_guid = {}
            for a, b, _ in pairs:
                by_guid[a["guid"]], by_guid[b["guid"]] = a, b
                parent[find(a["guid"])] = find(b["guid"])
            out = defaultdict(list)
            for g in by_guid:
                out[find(g)].append(by_guid[g])
            res = []
            for members in out.values():
                members.sort(key=lambda r: r["guid"])
                a = members[0]
                res.append({"map": a["map"], "zone": self._zone_name(a["map"], a["x"], a["y"]),
                            "x": round(a["x"], 1), "y": round(a["y"], 1), "z": round(a["z"], 1),
                            "phase": a["phaseId"], "count": len(members),
                            "all_pooled_or_event": all(m["pooled"] or m["event"] for m in members),
                            "all_triggers": all(m["trigger"] for m in members),
                            "spawns": [{"guid": m["guid"], "entry": m["id"], "name": m["name"],
                                        "spawn_mask": m["spawnMask"], "pooled": bool(m["pooled"]),
                                        "event": bool(m["event"]), "trigger": bool(m["trigger"])}
                                       for m in members]})
            res.sort(key=lambda g: (g["all_pooled_or_event"], g["all_triggers"], -g["count"], g["map"]))
            return res
        dups, stacks = groups(dup_pairs), groups(stack_pairs)
        real = [g for g in dups if not g["all_pooled_or_event"] and not g["all_triggers"]]
        extra = sum(g["count"] - 1 for g in real)
        return {"realm": realm, "kind": kind, "map": map_id, "radius": radius, "stack_radius": stack_radius,
                "spawns_checked": len(rows),
                "duplicates": {"groups": len(dups), "real_groups": len(real), "extra_spawns": extra,
                               "pool_or_event_groups": sum(1 for g in dups if g["all_pooled_or_event"]),
                               "trigger_groups": sum(1 for g in dups if g["all_triggers"] and not g["all_pooled_or_event"]),
                               "list": dups[:limit]},
                "stacked": {"groups": len(stacks), "list": stacks[:limit]}}

    # ------------------------------------------------------------------ density
    def _zone_name(self, map_id: int, x: float, y: float) -> str | None:
        best, area = None, None
        for b in self.game.zone_bounds.values():
            if b["map"] != map_id:
                continue
            xlo, xhi = sorted((b["x_top"], b["x_bottom"]))
            ylo, yhi = sorted((b["y_left"], b["y_right"]))
            if xlo <= x <= xhi and ylo <= y <= yhi:
                a = (xhi - xlo) * (yhi - ylo)
                if area is None or a < area:
                    best, area = b, a
        if best:
            return self.game.area_name(best["zone"])
        return self.game.map_name(map_id)

    def find_zone(self, zone: str) -> dict:
        zs = self.game.zones()
        if str(zone).isdigit():
            z = [b for b in zs if b["zone"] == int(zone)]
        else:
            low = zone.strip().lower()
            z = [b for b in zs if (b["name"] or "").lower() == low] or \
                [b for b in zs if low in (b["name"] or "").lower()]
        if not z:
            raise LookupError(f"no zone matches {zone!r}")
        return z[0]

    def density(self, realm: str, zone: str | int | None = None, map_id: int | None = None,
                cell: float = 50.0, kind: str = "creature", factor: float = 4.0, min_flag: int = 20,
                top: int = 30, grid: str = "all") -> dict:
        """Spawns per `cell`-yard square. `normal` leaves out invisible triggers, holiday (game event)
        spawns and pool members (one of a pool is up at a time). Flagged: normal >= max(min_flag, factor x
        the median normal count of the non-empty cells). For a zone, only its world-map rectangle."""
        cell = max(10.0, min(float(cell), 1000.0))
        z = None
        if zone is not None:
            z = self.find_zone(str(zone))
            map_id = z["map"]
        if map_id is None:
            raise LookupError("give a zone or a map")
        rows = [r for r in self._spawns(realm, kind) if r["map"] == map_id]
        if z:
            xlo, xhi = sorted((z["x_top"], z["x_bottom"]))
            ylo, yhi = sorted((z["y_left"], z["y_right"]))
            rows = [r for r in rows if xlo <= r["x"] <= xhi and ylo <= r["y"] <= yhi]
        cells = defaultdict(list)
        for r in rows:
            cells[(math.floor(r["x"] / cell), math.floor(r["y"] / cell))].append(r)
        def normal(ms):
            return sum(1 for m in ms if not (m["trigger"] or m["event"] or m["pooled"]))
        counts = [normal(v) for v in cells.values() if normal(v)]
        med = statistics.median(counts) if counts else 0
        threshold = max(min_flag, math.ceil(factor * med))
        out = []
        for (cx, cy), members in cells.items():
            ents = Counter((m["id"], m["name"]) for m in members)
            n = normal(members)
            out.append({"x": round((cx + 0.5) * cell, 1), "y": round((cy + 0.5) * cell, 1), "count": len(members),
                        "normal": n, "triggers": sum(1 for m in members if m["trigger"]),
                        "event": sum(1 for m in members if m["event"]), "pooled": sum(1 for m in members if m["pooled"]),
                        "flagged": n >= threshold,
                        "top": [{"entry": e, "name": n, "count": c} for (e, n), c in ents.most_common(3)]})
        out.sort(key=lambda c: (-c["normal"], -c["count"]))
        return {"realm": realm, "kind": kind, "map": map_id, "map_name": self.game.map_name(map_id),
                "zone": ({"id": z["zone"], "name": z["name"]} if z else None), "cell": cell,
                "spawns": len(rows), "cells": len(out), "median": med, "threshold": threshold,
                "flagged": sum(1 for c in out if c["flagged"]), "top": out[:top],
                "grid_fields": ["x", "y", "count", "normal", "flagged"],
                "grid": [] if grid == "none" else [[c["x"], c["y"], c["count"], c["normal"], int(c["flagged"])]
                                                   for c in out if grid == "all" or c["flagged"]]}

    def hotspots(self, realm: str, kind: str = "creature", cell: float = 50.0, min_count: int = 40,
                 limit: int = 100) -> dict:
        """The most crowded cells on every map, by normal spawns (no triggers, holiday or pool spawns).
        Dungeons are included: packs there are normal, so the map type is listed."""
        cells = defaultdict(list)
        rows = self._spawns(realm, kind)
        for r in rows:
            cells[(r["map"], math.floor(r["x"] / cell), math.floor(r["y"] / cell))].append(r)
        out = []
        for (m, cx, cy), members in cells.items():
            n = sum(1 for mm in members if not (mm["trigger"] or mm["event"] or mm["pooled"]))
            if n < min_count:
                continue
            x, y = (cx + 0.5) * cell, (cy + 0.5) * cell
            ents = Counter((mm["id"], mm["name"]) for mm in members)
            mp = self.game.maps.get(m) or {}
            out.append({"map": m, "map_type": mp.get("type"), "zone": self._zone_name(m, x, y),
                        "x": round(x, 1), "y": round(y, 1), "count": len(members), "normal": n,
                        "top": [{"entry": e, "name": nm, "count": c} for (e, nm), c in ents.most_common(3)]})
        out.sort(key=lambda c: -c["normal"])
        return {"realm": realm, "kind": kind, "cell": cell, "min_count": min_count, "spawns": len(rows),
                "hotspots": len(out), "list": out[:limit]}
