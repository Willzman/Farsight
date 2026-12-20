"""`farsight gaps`: re-measure the long-running SkyFire_548 gap issues in one command (DEV world DB, read-only).

Each gap gives its count, a split, the change since the last run (kept in the Farsight DB, table gap_runs) and,
on request, the ids:

- quests (fork #336): quests that aren't disabled (disables sourceType 1) with no starter (creature/gameobject
  queststarter, or an item's startquest) or no ender (creature/gameobject questender). Split by the 2026-11-29
  triage (plan repo data/g1_quest_triage_tc434_ac.tsv): complete only in pre-Cataclysm data (likely removed from
  the game: not counted, the removed-content rule), incomplete in TrinityCore 4.3.4 too, complete in no database,
  fixable from TC 4.3.4, and quests not in the triage (imported since).
- scripts (#333, #338): spawned creatures of rank >= 1 with no AIName and no ScriptName. Split by who scripts the
  same entry: LoA (world dump), TrinityCore SmartAI or C++ (TDB 4.4.2 and 3.3.5 dumps), or no core. The dumps are
  parsed once and cached in the Farsight DB (by file size and time). Instance scripts and per-spawn SmartAI aren't
  seen, so some of these are driven by a boss or instance script.
- loot (#337): spawned creatures of rank >= 1 whose lootid is 0 or has no creature_loot_template rows. Split by
  hostile-looking (no gossip, quest giver, trainer, vendor or flight master flag and not UNIT_FLAG_NON_ATTACKABLE)
  or not.
- sai (#331): the S4 refused SmartAI imports (plan repo data/s4c/refused*.tsv) re-checked: the entry is scripted
  here now, has no spawns, or is still open; refusals for a missing event, action or condition type are checked
  by name against the DEV source's SmartScriptMgr.h / ConditionMgr.h (TrinityCore's name for that number, from the
  matching TrinityCore branch): `name_here` when our header has that name (maybe under another number; the
  refusal may have been about its parameters, so check it), `missing` otherwise.

Paths can be changed in config.toml [gaps] (see config.example.toml).
"""
from __future__ import annotations

import json
import logging
import re
import time
from collections import Counter, defaultdict
from pathlib import Path

from .store import now_ms

log = logging.getLogger("farsight.gaps")

GAPS = ("quests", "scripts", "loot", "sai")
HOME = Path.home()
DEFAULTS = {
    "triage_tsv": str(HOME / "work/skyfire-port-plan/data/g1_quest_triage_tc434_ac.tsv"),
    "refused_tsv": [  # (file, TrinityCore branch whose numbering its reasons use)
        [str(HOME / "work/skyfire-port-plan/data/s4c/refused.tsv"), "cata_classic"],
        [str(HOME / "work/skyfire-port-plan/data/s4c/refused_335.tsv"), "3.3.5"],
    ],
    "script_sources": [  # (kind, label, SQL dump with creature_template)
        ["loa", "LoA", str(HOME / "reference/world_548_20240722/world_548_20240722.sql")],
        ["tc", "TC 4.4.2", str(HOME / "reference/TDB-TrinityCore/TDB_full_world_442.26081_2026_08_14.sql")],
        ["tc", "TC 3.3.5", str(HOME / "reference/TDB-TrinityCore/TDB_full_world_335.26091_2026_09_09.sql")],
    ],
    "tc_src": {
        "cata_classic": str(HOME / "reference/TrinityCore-git/.worktrees/cata_classic"),
        "3.3.5": str(HOME / "reference/TrinityCore-git/.worktrees/3.3.5"),
    },
    "weekly_days": 7,
}
TRIAGE = {  # triage verdict -> split key
    "complete only pre-Cata: likely obsolete": "removed_pre_cata",
    "incomplete in TC 4.3.4 too": "incomplete_tc434",
    "in none of them": "complete_in_none",
    "fixable from TC 4.3.4": "fixable_tc434",
}
NOT_COUNTED = {"removed_pre_cata"}   # the removed-content rule (2026-12-08)
RANKS = {0: "normal", 1: "elite", 2: "rare_elite", 3: "boss", 4: "rare", 5: "unknown_5"}  # CreatureEliteType
# UNIT_NPC_FLAG_GOSSIP, QUESTGIVER, TRAINER, VENDOR, FLIGHTMASTER (Unit.h); UNIT_FLAG_NON_ATTACKABLE
SERVICE_NPCFLAGS = 0x1 | 0x2 | 0x10 | 0x80 | 0x2000
UNIT_FLAG_NON_ATTACKABLE = 0x2
SMART_H = "src/server/game/AI/SmartScripts/SmartScriptMgr.h"
COND_H = "src/server/game/Conditions/ConditionMgr.h"
KEEP_RUNS = 100      # per gap
DIFF_LIST = 50       # ids listed as new / gone

SCHEMA = """
CREATE TABLE IF NOT EXISTS gap_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, t INTEGER NOT NULL, gap TEXT NOT NULL, total INTEGER NOT NULL,
  counted INTEGER NOT NULL, split TEXT NOT NULL, ids TEXT NOT NULL, rev TEXT);
CREATE INDEX IF NOT EXISTS gap_runs_gap ON gap_runs(gap, id);
CREATE TABLE IF NOT EXISTS gap_refcache (
  path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime REAL NOT NULL, t INTEGER NOT NULL, data TEXT NOT NULL);
"""

_TOK = re.compile(rb"""'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"|[^,()'"\s]+|[(),]""")


def _unquote(tok: bytes) -> str:
    if tok[:1] in (b"'", b'"'):
        return re.sub(rb"\\(.)", rb"\1", tok[1:-1]).decode("utf-8", "replace")
    return tok.decode("ascii", "replace")


def dump_scripted(path: str, table: str = "creature_template") -> dict[int, list[str]]:
    """entry -> [AIName, ScriptName] for every row of `table` in a mysqldump/TDB file that has either."""
    cols: list[str] = []
    out: dict[int, list[str]] = {}
    create = f"CREATE TABLE `{table}`".encode()
    insert = f"`{table}` VALUES".encode()
    stmt: list[bytes] = []
    state = 0    # 0 scanning, 1 in CREATE TABLE, 2 in INSERT
    with open(path, "rb") as f:
        for line in f:
            if state == 0:
                if line.startswith(create):
                    state, cols = 1, []
                elif line.startswith(b"INSERT") and insert in line:
                    state, stmt = 2, [line.split(insert, 1)[1]]
                    if line.rstrip().endswith(b";"):
                        state = 0
                        _rows(b"".join(stmt), cols, out)
                continue
            if state == 1:
                m = re.match(rb"\s+`(\w+)`", line)
                if m:
                    cols.append(m.group(1).decode())
                elif line.startswith(b")"):
                    state = 0
                continue
            stmt.append(line)
            if line.rstrip().endswith(b";"):
                state = 0
                _rows(b"".join(stmt), cols, out)
    return out


def _rows(text: bytes, cols: list[str], out: dict) -> None:
    try:
        ie, ia, isn = cols.index("entry"), cols.index("AIName"), cols.index("ScriptName")
    except ValueError:
        return
    row: list[bytes] | None = None
    for m in _TOK.finditer(text):
        t = m.group()
        if t == b"(":
            row = []
        elif t == b")":
            if row is not None and len(row) > max(ie, ia, isn):
                ai, sn = _unquote(row[ia]), _unquote(row[isn])
                if (ai and ai != "NULL") or (sn and sn != "NULL"):
                    out[int(row[ie])] = [ai if ai != "NULL" else "", sn if sn != "NULL" else ""]
            row = None
        elif t == b",":
            continue
        elif row is not None:
            row.append(t)


def enum_values(path: Path, enum: str, prefix: str) -> dict[int, str]:
    """number -> name of the `PREFIX_NAME = N` lines of `enum <enum> { ... }` in a C++ header ({} if missing)."""
    try:
        text = path.read_text(errors="ignore")
    except OSError:
        return {}
    m = re.search(rf"^enum\s+{enum}\b[^{{]*\{{(.*?)^\}};", text, re.S | re.M)
    out: dict[int, str] = {}
    for name, num in re.findall(rf"\b({prefix}\w+)\s*=\s*(\d+)", m.group(1) if m else ""):
        out.setdefault(int(num), name)
    return out


def _types(root: Path) -> dict[str, dict[int, str]]:
    return {"event": enum_values(root / SMART_H, "SMART_EVENT", "SMART_EVENT_"),
            "action": enum_values(root / SMART_H, "SMART_ACTION", "SMART_ACTION_"),
            "condition type": enum_values(root / COND_H, "ConditionTypes", "CONDITION_")}


class Gaps:
    def __init__(self, fs):
        self.fs = fs
        self.cfg = fs.cfg
        self.store = fs.store
        self.opt = {**DEFAULTS, **(getattr(self.cfg, "gaps", None) or {})}
        self.store.db.executescript(SCHEMA)

    def _q(self, sql: str, args: tuple = ()) -> list[dict]:
        return self.fs.names.query(self.cfg.realms[self.cfg.devtools_realm].world_db, sql, args)

    def _ids(self, sql: str) -> set[int]:
        return {int(v) for r in self._q(sql) for v in r.values() if v}

    # ------------------------------------------------------------------ the gaps
    def quests(self) -> dict:
        disabled = self._ids("SELECT entry FROM disables WHERE sourceType = 1")
        starters = self._ids("SELECT DISTINCT quest FROM creature_queststarter") | \
            self._ids("SELECT DISTINCT quest FROM gameobject_queststarter") | \
            self._ids("SELECT DISTINCT startquest FROM item_template WHERE startquest <> 0")
        enders = self._ids("SELECT DISTINCT quest FROM creature_questender") | \
            self._ids("SELECT DISTINCT quest FROM gameobject_questender")
        allq = self._ids("SELECT Id FROM quest_template") - disabled
        no_start, no_end = allq - starters, allq - enders
        gap = no_start | no_end
        triage = self._triage()
        split: dict[str, list[int]] = defaultdict(list)
        for q in sorted(gap):
            split[triage.get(q, "added_since_triage")].append(q)
        return {"total": len(gap), "no_starter": len(no_start), "no_ender": len(no_end),
                "not_counted": sorted(NOT_COUNTED), "split": dict(split), "triage_rows": len(triage)}

    def _triage(self) -> dict[int, str]:
        out = {}
        p = Path(self.opt["triage_tsv"]).expanduser()
        if not p.is_file():
            return out
        for line in p.read_text(encoding="utf-8-sig").splitlines()[1:]:
            f = line.split("\t")
            if len(f) >= 7 and f[0].isdigit():
                out[int(f[0])] = TRIAGE.get(f[6].strip(), "other_verdict")
        return out

    def _spawned_rank(self) -> tuple[dict[int, dict], dict[int, int]]:
        """Templates of rank >= 1 that have spawns, and spawn counts."""
        spawns = {int(r["id"]): int(r["n"]) for r in self._q("SELECT id, COUNT(*) n FROM creature GROUP BY id")}
        tpl = {int(r["entry"]): r for r in self._q(
            "SELECT entry, name, npc_rank, AIName, ScriptName, lootid, npcflag, unit_flags, minlevel, maxlevel "
            "FROM creature_template WHERE npc_rank >= 1") if int(r["entry"]) in spawns}
        return tpl, spawns

    def scripts(self, tpl: dict, spawns: dict) -> dict:
        bare = {e: r for e, r in tpl.items() if not (r["AIName"] or "").strip() and not (r["ScriptName"] or "").strip()}
        refs = self._refs()
        split: dict[str, list[int]] = defaultdict(list)
        elsewhere = []
        for e in sorted(bare):
            found = {label: v for (kind, label), d in refs.items() if (v := d.get(e))}
            kinds = {kind for (kind, label), d in refs.items() if e in d}
            if "loa" in kinds:
                key = "loa"
            elif any(v[0] == "SmartAI" for (k, lb), d in refs.items() if k == "tc" and (v := d.get(e))):
                key = "tc_smartai"
            elif any(v[1] for (k, lb), d in refs.items() if k == "tc" and (v := d.get(e))):
                key = "tc_cpp"
            elif "tc" in kinds:
                key = "tc_other_ai"
            else:
                key = "no_core"
            split[key].append(e)
            if key != "no_core":
                r = bare[e]
                elsewhere.append({"entry": e, "name": r["name"], "rank": RANKS.get(int(r["npc_rank"]), f"rank_{r['npc_rank']}"),
                                  "level": int(r["maxlevel"]), "spawns": spawns.get(e, 0), "where": key,
                                  "scripts": {lb: "/".join(x for x in v if x) for lb, v in found.items()}})
        by_rank = Counter(RANKS.get(int(r["npc_rank"]), f"rank_{r['npc_rank']}") for r in bare.values())
        missing = [lb for (k, lb), d in refs.items() if not d]
        return {"total": len(bare), "by_rank": dict(by_rank), "split": dict(split), "elsewhere": elsewhere,
                "sources": {lb: len(d) for (k, lb), d in refs.items()},
                **({"sources_missing": missing} if missing else {})}

    def _refs(self) -> dict[tuple[str, str], dict[int, list[str]]]:
        out = {}
        for kind, label, path in self.opt["script_sources"]:
            p = Path(path).expanduser()
            out[(kind, label)] = self._cached_dump(p) if p.is_file() else {}
        return out

    def _cached_dump(self, p: Path) -> dict[int, list[str]]:
        st = p.stat()
        row = self.store.q("SELECT size, mtime, data FROM gap_refcache WHERE path = ?", (str(p),))
        if row and row[0]["size"] == st.st_size and abs(row[0]["mtime"] - st.st_mtime) < 1:
            return {int(k): v for k, v in json.loads(row[0]["data"]).items()}
        t0 = time.monotonic()
        data = dump_scripted(str(p))
        log.info("gaps: parsed %s (%d scripted) in %.1f s", p.name, len(data), time.monotonic() - t0)
        self.store.exec("INSERT INTO gap_refcache(path, size, mtime, t, data) VALUES(?,?,?,?,?) ON CONFLICT(path) "
                        "DO UPDATE SET size=excluded.size, mtime=excluded.mtime, t=excluded.t, data=excluded.data",
                        (str(p), st.st_size, st.st_mtime, now_ms(), json.dumps(data)))
        return data

    def loot(self, tpl: dict) -> dict:
        has_loot = self._ids("SELECT DISTINCT entry FROM creature_loot_template")
        split: dict[str, list[int]] = defaultdict(list)
        no_id = 0
        for e in sorted(tpl):
            r = tpl[e]
            lid = int(r["lootid"] or 0)
            if lid and lid in has_loot:
                continue
            no_id += not lid
            hostile = not (int(r["npcflag"]) & SERVICE_NPCFLAGS) and not (int(r["unit_flags"]) & UNIT_FLAG_NON_ATTACKABLE)
            split["hostile_looking" if hostile else "service_or_unattackable"].append(e)
        total = sum(len(v) for v in split.values())
        return {"total": total, "lootid_0": no_id, "lootid_without_rows": total - no_id, "split": dict(split)}

    def sai(self, tpl_scripted: set[int], spawned: set[int]) -> dict:
        src = Path(self.cfg.runner_src_dir or "")
        ours = _types(src)
        our_names = {k: set(v.values()) for k, v in ours.items()}
        tc: dict[str, dict] = {}
        for branch, path in self.opt["tc_src"].items():
            tc[branch] = _types(Path(path).expanduser())
        split: dict[str, list] = defaultdict(list)
        states: dict[int, set] = defaultdict(set)
        reasons: Counter = Counter()
        types: dict[str, dict] = {}
        rows = 0
        for path, branch in self.opt["refused_tsv"]:
            p = Path(path).expanduser()
            if not p.is_file():
                continue
            for line in p.read_text(encoding="utf-8-sig").splitlines()[1:]:
                f = line.split("\t")
                if len(f) < 3 or not f[1].strip().lstrip("-").isdigit():
                    continue
                rows += 1
                entry, reason = int(f[1]), f[2].strip()
                reasons[re.sub(r"\d+", "N", reason)] += 1
                m = re.fullmatch(r"(event|action|condition type) (\d+)", reason)
                core = None
                if m:
                    kind, num = m.group(1), int(m.group(2))
                    name = tc.get(branch, {}).get(kind, {}).get(num)
                    key = f"{branch} {kind} {num}"
                    if name and name in our_names[kind]:
                        num_here = next(n for n, v in ours[kind].items() if v == name)
                        core = {"status": "name_here", "tc_name": name, "here": num_here}
                    elif name:
                        core = {"status": "missing", "tc_name": name,
                                **({"number_here_is": ours[kind][num]} if num in ours[kind] else {})}
                    else:
                        core = {"status": "unknown_tc_number"}
                    t = types.setdefault(key, {**core, "entries": []})
                    if entry not in t["entries"]:
                        t["entries"].append(entry)
                if entry in tpl_scripted:
                    state = "scripted_now"
                elif entry not in spawned:
                    state = "not_spawned"
                elif core and core["status"] == "name_here":
                    state = "core_type_now_named"
                else:
                    state = "still_refused"
                states[entry].add(state)
        for entry, st in states.items():   # one state per entry: any row still refused keeps it refused
            split[next(x for x in ("scripted_now", "not_spawned", "still_refused", "core_type_now_named") if x in st)
                  ].append(entry)
        split = {k: sorted(v) for k, v in split.items()}
        return {"total": sum(len(v) for v in split.values()), "refused_rows": rows, "split": split,
                "core_types": dict(sorted(types.items())),
                "reasons": dict(reasons.most_common()),
                "header": str(src / SMART_H)}

    # ------------------------------------------------------------------ run + history
    def run(self, only: list[str] | None = None, ids: bool = False, save: bool = True) -> dict:
        only = [g for g in (only or GAPS) if g in GAPS]
        t0 = time.monotonic()
        res: dict[str, dict] = {}
        tpl, spawns = ({}, {}) if not ({"scripts", "loot"} & set(only)) else self._spawned_rank()
        for g in only:
            if g == "quests":
                res[g] = self.quests()
            elif g == "scripts":
                res[g] = self.scripts(tpl, spawns)
            elif g == "loot":
                res[g] = self.loot(tpl)
            elif g == "sai":
                scripted = self._ids("SELECT entry FROM creature_template WHERE AIName <> '' OR ScriptName <> ''") | \
                    self._ids("SELECT DISTINCT entryorguid FROM smart_scripts WHERE source_type = 0 AND entryorguid > 0")
                spawned = set(spawns) or self._ids("SELECT DISTINCT id FROM creature")
                res[g] = self.sai(scripted, spawned)
        rev = self._rev()
        out = {"rev": rev, "seconds": round(time.monotonic() - t0, 1), "gaps": {}}
        for g, r in res.items():
            split = r.pop("split")
            counted = sum(len(v) for k, v in split.items() if k not in NOT_COUNTED) if g == "quests" else r["total"]
            all_ids = sorted({i for v in split.values() for i in v})
            prev = self._last(g)
            entry = {**r, **({"counted": counted} if g == "quests" else {}),
                     "split": {k: len(v) for k, v in sorted(split.items())}}
            if prev:
                pids = set(json.loads(prev["ids"]))
                psplit = json.loads(prev["split"])
                new, gone = sorted(set(all_ids) - pids), sorted(pids - set(all_ids))
                entry["since_last"] = {
                    "run_t": prev["t"], "rev": prev["rev"], "total": r["total"] - prev["total"],
                    "split": {k: len(split.get(k, [])) - psplit.get(k, 0) for k in sorted(set(split) | set(psplit))
                              if len(split.get(k, [])) != psplit.get(k, 0)},
                    "new": len(new), "gone": len(gone), "new_ids": new[:DIFF_LIST], "gone_ids": gone[:DIFF_LIST]}
            else:
                entry["since_last"] = None
            if ids:
                entry["ids"] = {k: v for k, v in sorted(split.items())}
            out["gaps"][g] = entry
            if save:
                self.store.exec("INSERT INTO gap_runs(t, gap, total, counted, split, ids, rev) VALUES(?,?,?,?,?,?,?)",
                                (now_ms(), g, r["total"], counted, json.dumps({k: len(v) for k, v in split.items()}),
                                 json.dumps(all_ids), rev))
                self.store.exec("DELETE FROM gap_runs WHERE gap = ? AND id NOT IN "
                                "(SELECT id FROM gap_runs WHERE gap = ? ORDER BY id DESC LIMIT ?)", (g, g, KEEP_RUNS))
        return out

    def _last(self, gap: str) -> dict | None:
        r = self.store.q("SELECT t, total, split, ids, rev FROM gap_runs WHERE gap = ? ORDER BY id DESC LIMIT 1", (gap,))
        return r[0] if r else None

    def _rev(self) -> str | None:
        """The DEV source's commit (runner src_dir), short."""
        try:
            git = Path(self.cfg.runner_src_dir or "", ".git")
            ref = (git / "HEAD").read_text().strip()
            if ref.startswith("ref: "):
                rp = git / ref[5:]
                if rp.is_file():
                    ref = rp.read_text().strip()
                else:
                    packed = (git / "packed-refs").read_text() if (git / "packed-refs").is_file() else ""
                    m = re.search(rf"^(\w+) {re.escape(ref[5:])}$", packed, re.M)
                    ref = m.group(1) if m else ref[5:]
            return ref[:10] or None
        except OSError:
            return None

    def history(self, gap: str | None = None, limit: int = 20) -> list[dict]:
        rows = self.store.q("SELECT id, t, gap, total, counted, split, rev FROM gap_runs "
                            + ("WHERE gap = ? " if gap else "") + "ORDER BY id DESC LIMIT ?",
                            ((gap, limit) if gap else (limit,)))
        for r in rows:
            r["split"] = json.loads(r["split"])
        return rows

    def weekly(self) -> dict | None:
        """For the nightly report: a run once every weekly_days days (None on the other nights). One line of
        counts per gap with the change since the previous run."""
        last = self.store.q("SELECT MAX(t) t FROM gap_runs")
        if last and last[0]["t"] and now_ms() - last[0]["t"] < float(self.opt["weekly_days"]) * 86400_000 - 3600_000:
            return None
        res = self.run()
        line = []
        for g, r in res["gaps"].items():
            d = (r.get("since_last") or {}).get("total")
            n = r.get("counted", r["total"])
            line.append(f"{g} {n}" + (f" ({d:+d})" if d else ""))
        return {"line": "gaps: " + ", ".join(line),
                "counts": {g: {"total": r["total"], "split": r["split"],
                               "change": (r.get("since_last") or {}).get("total")} for g, r in res["gaps"].items()}}
