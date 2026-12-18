"""DEV-only tools (Phase 5): characters-DB snapshots, test characters, game events.

Snapshot restore is the one place Farsight writes to a game database, and only as a whole-database
restore of the DEV characters DB with the DEV worldserver stopped (and, for the sweep realm, a
copy of DEV's world DB and a DEV snapshot into the sweep realm's own two DBs, with it stopped). Every guard is here, not in the
caller: the realm must be the configured dev realm, the database must be that realm's characters DB
and no other realm's or the auth DB, and the dump must say it came from that same database.

Test characters are prepared with GM commands only (level, gear by mail, gold), never DB writes.
Creating new characters needs the headless client (Phase 7).
"""
from __future__ import annotations

import gzip
import json
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from . import pawn

SNAP_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
MAX_MAIL_ITEMS = 12


class DevError(Exception):
    pass


class DevTools:
    def __init__(self, cfg, store, commands, armory):
        self.cfg, self.store, self.cmd, self.armory = cfg, store, commands, armory
        self.dir = Path(cfg.snapshots_dir)
        self.lock = threading.Lock()

    # ------------------------------------------------------------------ guards
    def dev_realm(self, realm: str):
        if realm != self.cfg.devtools_realm or realm not in self.cfg.realms:
            raise DevError(f"only the {self.cfg.devtools_realm} realm; {realm!r} refused")
        return self.cfg.realms[realm]

    def target_db(self) -> str:
        r = self.dev_realm(self.cfg.devtools_realm)
        db = r.characters_db
        others = {self.cfg.auth_db} | {x.world_db for x in self.cfg.realms.values()} | {
            x.characters_db for k, x in self.cfg.realms.items() if k != r.key}
        if not db or db in others or not re.fullmatch(r"[A-Za-z0-9_]+", db):
            raise DevError(f"refusing database {db!r}: not the dev realm's own characters DB")
        return db

    def _mysql_args(self) -> list[str]:
        f = self.cfg.mysql_admin_defaults
        if not f or not Path(f).is_file():
            raise DevError("no mysql option file for snapshots ([devtools] mysql_defaults_file)")
        return [f"--defaults-file={f}"]

    # ------------------------------------------------------------------ snapshots
    def snapshots(self) -> list[dict]:
        out = []
        for p in sorted(self.dir.glob("*.json")):
            try:
                meta = json.loads(p.read_text())
            except ValueError:
                continue
            dump = p.with_suffix(".sql.gz")
            if dump.is_file():
                out.append({**meta, "size": dump.stat().st_size})
        return sorted(out, key=lambda m: m["created"], reverse=True)

    def save(self, actor: str, name: str, note: str = "", auto: bool = False) -> dict:
        if not SNAP_RE.match(name):
            raise DevError("snapshot names: lowercase letters, digits, - and _, up to 40")
        db = self.target_db()
        self.dir.mkdir(parents=True, exist_ok=True)
        dump = self.dir / f"{name}.sql.gz"
        if dump.exists() and not auto:
            raise DevError(f"snapshot {name!r} exists; delete it first or pick another name")
        t0 = time.time()
        tmp = dump.with_suffix(".tmp")
        with self.lock:
            p = subprocess.Popen(["mysqldump", *self._mysql_args(), "--single-transaction", "--skip-lock-tables",
                                  "--no-tablespaces", "--routines", "--triggers", db],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            with gzip.open(tmp, "wb", compresslevel=5) as gz:
                shutil.copyfileobj(p.stdout, gz, 1 << 20)
            err = p.stderr.read().decode(errors="replace").strip()
            if p.wait() != 0:
                tmp.unlink(missing_ok=True)
                raise DevError(f"mysqldump failed: {err[:500]}")
            tmp.replace(dump)
        counts = self.armory.q(db, "SELECT COUNT(*) AS n FROM characters")[0]["n"]
        meta = {"name": name, "realm": self.cfg.devtools_realm, "database": db, "created": int(time.time()),
                "by": actor, "note": note[:200], "auto": auto, "characters": counts,
                "seconds": round(time.time() - t0, 1)}
        dump.with_suffix("").with_suffix(".json").write_text(json.dumps(meta))
        self.store.audit(actor, "snapshot_save", meta)
        if auto:
            autos = [s for s in self.snapshots() if s.get("auto")]
            for old in autos[self.cfg.snapshot_keep_auto:]:
                self._delete_files(old["name"])
        return {**meta, "size": dump.stat().st_size}

    def _delete_files(self, name):
        for suf in (".sql.gz", ".json"):
            (self.dir / f"{name}{suf}").unlink(missing_ok=True)

    def delete(self, actor: str, name: str) -> dict:
        if not SNAP_RE.match(name) or not (self.dir / f"{name}.sql.gz").is_file():
            raise DevError(f"no snapshot {name!r}")
        self._delete_files(name)
        self.store.audit(actor, "snapshot_delete", {"name": name})
        return {"deleted": name}

    def _check_dump(self, dump: Path, db: str) -> None:
        with gzip.open(dump, "rt", errors="replace") as f:
            head = "".join(f.readline() for _ in range(8))
        m = re.search(r"Database: (\S+)", head)
        if not m or m.group(1) != db:
            raise DevError(f"dump is of database {m.group(1) if m else '?'!r}, not {db!r}; refusing")
        with gzip.open(dump, "rt", errors="replace") as f:
            for line in f:
                if line.startswith(("CREATE DATABASE", "USE ")):
                    raise DevError("dump switches database; refusing")

    def _systemctl(self, *args) -> subprocess.CompletedProcess:
        return subprocess.run(["systemctl", "--no-ask-password", *args], capture_output=True, text=True, timeout=180)

    # ------------------------------------------------------------------ sweep realm
    def sweep_target(self, realm: str):
        """The sweep realm's config, after the same guards as DEV: its own two DBs, no other realm's or auth."""
        if not realm or realm != self.cfg.sweep_realm or realm == self.cfg.devtools_realm or realm not in self.cfg.realms:
            raise DevError(f"{realm!r} is not the sweep realm ([runner] sweep_realm)")
        r = self.cfg.realms[realm]
        others = {self.cfg.auth_db} | {x.world_db for k, x in self.cfg.realms.items() if k != realm} | {
            x.characters_db for k, x in self.cfg.realms.items() if k != realm}
        for db in (r.world_db, r.characters_db):
            if not db or db in others or not re.fullmatch(r"[A-Za-z0-9_]+", db):
                raise DevError(f"refusing database {db!r}: not the sweep realm's own")
        if not r.unit:
            raise DevError(f"sweep realm {realm!r} has no unit")
        return r

    @staticmethod
    def mem_available_mb() -> int:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
        return 0

    def unit_active(self, unit: str) -> bool:
        return self._systemctl("is-active", unit).stdout.strip() == "active"

    def _copy_db(self, src: str, dst: str) -> None:
        """mysqldump src | mysql dst (consistent: --single-transaction; tables are dropped and made again)."""
        dump = subprocess.Popen(["mysqldump", *self._mysql_args(), "--single-transaction", "--skip-lock-tables",
                                 "--no-tablespaces", "--routines", "--triggers", src],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        load = subprocess.run(["mysql", *self._mysql_args(), dst], stdin=dump.stdout, capture_output=True,
                              timeout=1800)
        dump.stdout.close()
        derr = dump.stderr.read().decode(errors="replace").strip()
        if dump.wait(timeout=60) != 0 or load.returncode != 0:
            raise DevError(f"copying {src} to {dst} failed: {(derr or load.stderr.decode(errors='replace'))[:500]}")

    def prepare_sweep_realm(self, actor: str, realm: str, baseline: str | None, refresh_world: bool) -> dict:
        """Stop the sweep realm, give it DEV's world DB (if refresh_world) and the baseline snapshot of DEV's
        characters (or a copy of DEV's characters DB now), then start it. DEV itself is only read."""
        r = self.sweep_target(realm)
        dev = self.dev_realm(self.cfg.devtools_realm)
        steps, t0 = [], time.time()
        dump = None
        if baseline:
            dump = self.dir / f"{baseline}.sql.gz"
            if not SNAP_RE.match(baseline) or not dump.is_file():
                raise DevError(f"no snapshot {baseline!r}")
            self._check_dump(dump, dev.characters_db)
        with self.lock:
            st = self._systemctl("stop", r.unit)
            if st.returncode != 0:
                raise DevError(f"couldn't stop {r.unit}: {st.stderr.strip()[:300]}")
            steps.append(f"stopped {r.unit}")
            if refresh_world:
                self._copy_db(dev.world_db, r.world_db)
                steps.append(f"copied {dev.world_db} to {r.world_db}")
            if dump:
                p = subprocess.Popen(["mysql", *self._mysql_args(), r.characters_db], stdin=subprocess.PIPE,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                try:
                    with gzip.open(dump, "rb") as gz:
                        shutil.copyfileobj(gz, p.stdin, 1 << 20)
                    p.stdin.close()
                except BrokenPipeError:
                    pass
                err = p.stderr.read().decode(errors="replace")
                if p.wait(timeout=1800) != 0:
                    raise DevError(f"mysql restore failed: {err[:500]}")
                steps.append(f"restored {r.characters_db} from {baseline}")
            else:
                self._copy_db(dev.characters_db, r.characters_db)
                steps.append(f"copied {dev.characters_db} to {r.characters_db}")
            n = self.sweep_realm_ids(realm)
            steps.append(f"moved {n} characters to realm {r.id}")
            st = self._systemctl("start", r.unit)
            if st.returncode != 0:
                raise DevError(f"couldn't start {r.unit}: {st.stderr.strip()[:300]}")
            steps.append(f"started {r.unit}")
        res = {"realm": realm, "steps": steps, "seconds": round(time.time() - t0, 1)}
        self.store.audit(actor, "sweep_realm_prepare", res)
        return res

    def sweep_realm_ids(self, realm: str) -> int:
        """The core lists characters by characters.realm = the realm's id, and DEV's copies (and pdump loads of
        DEV saves) carry DEV's: move them to the sweep realm's id. The sweep realm's own characters DB only."""
        r = self.sweep_target(realm)
        p = subprocess.run(["mysql", *self._mysql_args(), "-N", r.characters_db, "-e",
                            f"UPDATE characters SET realm = {int(r.id)} WHERE realm <> {int(r.id)}; SELECT ROW_COUNT()"],
                           capture_output=True, text=True, timeout=300)
        if p.returncode != 0:
            raise DevError(f"setting characters.realm on {r.characters_db} failed: {p.stderr[:300]}")
        return int((p.stdout.strip().splitlines() or ["0"])[-1])

    def start_sweep_realm(self, realm: str) -> None:
        r = self.sweep_target(realm)
        st = self._systemctl("start", r.unit)
        if st.returncode != 0:
            raise DevError(f"couldn't start {r.unit}: {st.stderr.strip()[:300]}")

    def stop_sweep_realm(self, realm: str) -> None:
        r = self.sweep_target(realm)
        st = self._systemctl("stop", r.unit)
        if st.returncode != 0:
            raise DevError(f"couldn't stop {r.unit}: {st.stderr.strip()[:300]}")

    def restore(self, actor: str, name: str, confirm: bool = False) -> dict:
        r = self.dev_realm(self.cfg.devtools_realm)
        db = self.target_db()
        dump = self.dir / f"{name}.sql.gz"
        if not SNAP_RE.match(name) or not dump.is_file():
            raise DevError(f"no snapshot {name!r}")
        self._check_dump(dump, db)
        if not confirm:
            return {"needs_confirm": True, "message": f"restoring {name!r} replaces every character on "
                    f"{r.key} ({db}) and restarts {r.unit}; pass confirm=true"}
        steps = []
        t0 = time.time()
        backup = self.save(actor, time.strftime("auto-%Y%m%d-%H%M%S"), f"before restoring {name}", auto=True)
        steps.append(f"saved current state as {backup['name']}")
        with self.lock:
            st = self._systemctl("stop", r.unit)
            if st.returncode != 0:
                raise DevError(f"couldn't stop {r.unit}: {st.stderr.strip()[:300]} (Farsight needs permission to "
                               f"stop/start this one unit; see README, dev snapshots)")
            steps.append(f"stopped {r.unit}")
            try:
                # stream the decompressed dump in (passing the gzip file as stdin would hand mysql the raw bytes)
                p = subprocess.Popen(["mysql", *self._mysql_args(), db], stdin=subprocess.PIPE,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                try:
                    with gzip.open(dump, "rb") as gz:
                        shutil.copyfileobj(gz, p.stdin, 1 << 20)
                    p.stdin.close()
                except BrokenPipeError:
                    pass
                err = p.stderr.read().decode(errors="replace")
                if p.wait(timeout=1800) != 0:
                    raise DevError(f"mysql restore failed: {err[:500]}")
                steps.append(f"restored {db} from {name}")
            finally:
                st = self._systemctl("start", r.unit)
                steps.append(f"started {r.unit}" if st.returncode == 0 else f"START FAILED: {st.stderr.strip()[:300]}")
        res = {"restored": name, "database": db, "steps": steps, "seconds": round(time.time() - t0, 1)}
        self.store.audit(actor, "snapshot_restore", res)
        return res

    # ------------------------------------------------------------------ test characters
    def gear_set(self, realm: str, class_id: int, race_id: int, spec_id: int | None, level: int, ilvl: int) -> dict:
        """Best item per slot (Pawn score for the spec) at or below `ilvl`, from item_template."""
        lk = self.armory.lk.ensure()
        sid, w = pawn.weights_for(spec_id, class_id)
        style = WEAPON_STYLE.get(sid, ("2h", {10}))
        armor = best_armor(class_id, level)
        race_bit, class_bit = 1 << (race_id - 1), 1 << (class_id - 1)
        team = lk.races.get(race_id, {}).get("team")
        r = self.cfg.realms[realm]

        def pick(invtypes, cls, subclasses, n=1, lo=None):
            lo = lo if lo is not None else ilvl - 20
            rows = self.armory.q(r.world_db, f"""
                SELECT * FROM item_template WHERE InventoryType IN ({','.join(map(str, invtypes))})
                  AND class = %s {'AND subclass IN (' + ','.join(map(str, subclasses)) + ')' if subclasses else ''}
                  AND Quality IN (3, 4) AND ItemLevel BETWEEN %s AND %s AND RequiredLevel <= %s
                  AND (AllowableClass <= 0 OR (AllowableClass & %s)) AND (AllowableRace <= 0 OR (AllowableRace & %s))
                  AND RequiredSkill = 0 AND requiredspell = 0 AND RequiredReputationFaction = 0
                  AND name NOT LIKE 'Monster -%%' AND name NOT LIKE '%%TEST%%' AND name NOT LIKE '[PH]%%'
                  AND name NOT LIKE 'Deprecated%%' AND name NOT LIKE '%%OLD%%'""",
                (cls, lo, ilvl, level, class_bit, race_bit))
            views = []
            for row in rows:
                fx = row.get("FlagsExtra") or 0
                if (fx & 1 and team == "alliance") or (fx & 2 and team == "horde"):
                    continue
                v = self.armory._item_view(row, lk)
                if any(s["type"] in (35, 57) for s in v["stats"]):  # PvP gear
                    continue
                if not pawn.primary_ok(v, w):  # e.g. an Intellect dagger for a rogue
                    continue
                views.append((pawn.score(v, w), v["item_level"], v))
            views.sort(key=lambda x: (x[0], x[1]), reverse=True)
            picked, seen = [], set()
            for _, _, v in views:
                if v["id"] in seen:
                    continue
                seen.add(v["id"])
                picked.append(v)
                if len(picked) == n:
                    break
            if len(picked) < n and lo > ilvl - 60:
                return pick(invtypes, cls, subclasses, n, lo - 20)
            return picked

        slots = {}
        for slot, inv in (("head", [1]), ("shoulder", [3]), ("chest", [5, 20]), ("waist", [6]), ("legs", [7]),
                          ("feet", [8]), ("wrist", [9]), ("hands", [10])):
            slots[slot] = pick(inv, 4, [armor])
        slots["neck"] = pick([2], 4, [0])
        slots["back"] = pick([16], 4, [1])
        rings = pick([11], 4, [0], 2)
        trinkets = pick([12], 4, [0], 2)
        for i, it in enumerate(rings):
            slots[f"finger{i + 1}"] = [it]
        for i, it in enumerate(trinkets):
            slots[f"trinket{i + 1}"] = [it]
        kind, subs = style
        if kind == "2h":
            slots["main_hand"] = pick([17], 2, sorted(subs))
        elif kind == "2h2":
            two = pick([17], 2, sorted(subs), 2)
            slots["main_hand"], slots["off_hand"] = two[:1], two[1:2]
        elif kind == "ranged":
            slots["main_hand"] = pick([15, 26], 2, sorted(subs))
        elif kind == "dw":
            two = pick([13, 21], 2, sorted(subs), 1) + pick([13, 22], 2, sorted(subs), 2)
            mh = two[:1]
            oh = [x for x in two[1:] if not mh or x["id"] != mh[0]["id"]][:1]
            slots["main_hand"], slots["off_hand"] = mh, oh
        elif kind == "shield":
            slots["main_hand"] = pick([13, 21], 2, sorted(subs))
            slots["off_hand"] = pick([14], 4, [6])
        items = {s: (v[0] if v else None) for s, v in slots.items()}
        return {"spec": sid, "weights": w, "armor_subclass": armor, "weapon_style": kind,
                "items": {s: ({"id": v["id"], "name": v["name"], "item_level": v["item_level"],
                               "score": pawn.score(v, w)} if v else None) for s, v in items.items()},
                "missing": sorted(s for s, v in items.items() if not v)}

    def testchar(self, actor: str, realm: str, name: str, level: int | None, ilvl: int | None,
                 spec: int | None, gold: int) -> dict:
        r = self.dev_realm(realm)
        rows = self.armory.q(r.characters_db, "SELECT guid, name, account, race, class, level, online FROM characters "
                             "WHERE name = %s", (name,))
        if not rows:
            raise DevError(f"no character {name} on {realm} (creating characters needs the headless client, Phase 7)")
        c = rows[0]
        acct = self.armory.account_names([c["account"]]).get(c["account"], "")
        if acct.upper().startswith("AHBOT"):
            raise DevError("refusing the AH bot's characters")
        steps, gear = [], None
        lvl = level or c["level"]
        if level and level != c["level"]:
            steps.append(self.cmd.run(actor, realm, f"character level {c['name']} {level}", source="testchar"))
        if ilvl:
            gear = self.gear_set(realm, c["class"], c["race"], spec, lvl, ilvl)
            ids = [v["id"] for v in gear["items"].values() if v]
            for i in range(0, len(ids), MAX_MAIL_ITEMS):
                chunk = " ".join(map(str, ids[i:i + MAX_MAIL_ITEMS]))
                steps.append(self.cmd.run(actor, realm, f'send items {c["name"]} "Farsight test gear" '
                                          f'"Item level {ilvl} set for testing." {chunk}', source="testchar"))
        if gold:
            steps.append(self.cmd.run(actor, realm, f'send money {c["name"]} "Farsight test gold" "For testing." '
                                      f'{int(gold) * 10000}', source="testchar"))
        ok = all(s.get("ok") for s in steps)
        return {"character": c["name"], "realm": realm, "account": acct, "level": lvl, "ok": ok,
                "gear": gear, "steps": [{"command": s["command"], "ok": s["ok"], "output": s.get("output"),
                                         "error": s.get("error")} for s in steps],
                "note": "gear and gold arrive by in-game mail; equip them in game (or with the headless client later)"}

    # ------------------------------------------------------------------ game events
    def events(self, realm: str) -> dict:
        r = self.cfg.realms[realm]
        rows = self.armory.q(r.world_db, "SELECT eventEntry, description, start_time, end_time, occurence, length, holiday, "
                             "world_event FROM game_event ORDER BY eventEntry")
        active = set()
        res = self.cmd.run("farsight", realm, "event activelist", source="events") if realm in self.cmd.clients else None
        if res and res.get("ok"):
            active = {int(m) for m in re.findall(r"\|Hgameevent:(\d+)\|", res["output"])} or {
                int(m) for m in re.findall(r"^\s*(\d+)\s*-", res["output"], re.M)}
        return {"realm": realm, "active_known": bool(res and res.get("ok")),
                "events": [{"id": x["eventEntry"], "name": x["description"], "active": x["eventEntry"] in active,
                            "holiday": x["holiday"] or None, "start": str(x["start_time"]), "end": str(x["end_time"]),
                            "every_min": x["occurence"], "length_min": x["length"], "world_event": x["world_event"]}
                           for x in rows]}


def best_armor(class_id: int, level: int) -> int:
    """Armor subclass a class wants: 1 cloth, 2 leather, 3 mail, 4 plate (mail/plate from level 40)."""
    if class_id in (5, 8, 9):
        return 1
    if class_id in (4, 10, 11):
        return 2
    if class_id in (3, 7):
        return 3 if level >= 40 else 2
    return 4 if level >= 40 else 3   # warrior, paladin, death knight


# spec -> (weapon style, weapon subclasses). Subclasses: 0 1H axe, 1 2H axe, 2 bow, 3 gun, 4 1H mace,
# 5 2H mace, 6 polearm, 7 1H sword, 8 2H sword, 10 staff, 13 fist, 15 dagger, 18 crossbow
_2H_STR = {1, 5, 6, 8}
WEAPON_STYLE = {
    71: ("2h", _2H_STR), 72: ("2h2", _2H_STR), 73: ("shield", {0, 4, 7}),
    65: ("shield", {4, 7}), 66: ("shield", {0, 4, 7}), 70: ("2h", _2H_STR),
    253: ("ranged", {2, 3, 18}), 254: ("ranged", {2, 3, 18}), 255: ("ranged", {2, 3, 18}),
    259: ("dw", {15}), 260: ("dw", {0, 4, 7, 13}), 261: ("dw", {15}),
    256: ("2h", {10}), 257: ("2h", {10}), 258: ("2h", {10}),
    250: ("2h", _2H_STR), 251: ("2h", _2H_STR), 252: ("2h", _2H_STR),
    262: ("shield", {4, 15}), 263: ("dw", {0, 4, 13}), 264: ("shield", {4, 15}),
    62: ("2h", {10}), 63: ("2h", {10}), 64: ("2h", {10}),
    265: ("2h", {10}), 266: ("2h", {10}), 267: ("2h", {10}),
    268: ("2h", {6, 10}), 269: ("dw", {0, 4, 7, 13}), 270: ("2h", {10}),
    102: ("2h", {10}), 103: ("2h", {6, 10}), 104: ("2h", {6, 10}), 105: ("2h", {10}),
}
