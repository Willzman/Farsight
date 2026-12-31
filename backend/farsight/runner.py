"""Phase 8: test runner, results, build compare, coverage and known issues.

A scenario is a JSON file in the scenarios folder (`runner/scenarios/*.json` in this repo) or a body
posted to the API:

    {"name": "northshire-mcbride", "description": "...", "tags": ["quest", "northshire"],
     "covers": [{"kind": "quest", "id": 783}],
     "character": "Farsighteye",                    # or {"name", "race", "class", "level", "gear", "gold"}
     "steps": [{"do": "gm", "command": "go xyz -8914 -133 80.5 0"},
               {"do": "interact", "entry": 197, "approach": true, "expect": {"opened": "questgiver_quest_details"}},
               {"do": "quest", "action": "accept", "quest": 783},
               {"do": "check", "quest": {"id": 783, "status": "incomplete"}}]}

Runs are DEV only (enforced here) and one at a time: they share Farsight's own GM character session.
Every run records the realm's build (revision and branch from mod-farsight), each step's result, the
realm's error/fatal log lines during the run and whether the realm went down. Failures are grouped by
signature into known issues (see issues.py for GitHub).
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from pathlib import Path

from .headless import ClientError
from .names import QUEST_STATUS
from .store import now_ms
from .waiter import STATE_KEYS, Waiter, event_matches, state_matches

SWEEP_BEFORE = "sweep-before"   # DEV as it was before the last sweep (put back after it)
log = logging.getLogger("farsight.runner")

NAME_RX = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
STEP_TYPES = ("enter", "testchar", "gm", "cmd", "move", "face", "interact", "spellclick", "areatrigger", "use_item", "use_object", "follow", "vehicle",
              "gossip",
              "quest", "cast", "equip", "hurt",
              "wait", "check", "sleep", "combatlog", "save", "restore", "group", "offline", "wait_chat",
              "bot_quest", "boss", "difficulty")
MAX_STEPS = 500    # generated quest tests of long chains give each earlier quest by GM (3 steps each)
COVER_KINDS = ("quest", "spell", "boss", "dungeon", "npc", "item", "zone", "feature")


class StepFail(Exception):
    """An expectation was not met: the test failed."""

    def __init__(self, msg: str, result=None):
        super().__init__(msg)
        self.result = result


class StepError(Exception):
    """The step could not run (setup, connection, bad scenario): the test errored."""


def validate(sc: dict) -> dict:
    if not isinstance(sc, dict):
        raise ValueError("scenario must be an object")
    name = str(sc.get("name", "")).strip().lower()
    if not NAME_RX.match(name):
        raise ValueError("name: lowercase letters, digits, - and _ (up to 64)")
    steps = sc.get("steps")
    if not isinstance(steps, list) or not steps or len(steps) > MAX_STEPS:
        raise ValueError(f"steps: a list of 1-{MAX_STEPS} steps")
    for i, st in enumerate(steps):
        if not isinstance(st, dict) or st.get("do") not in STEP_TYPES:
            raise ValueError(f"step {i}: 'do' must be one of {', '.join(STEP_TYPES)}")
    covers = []
    for c in sc.get("covers", []) or []:
        if not isinstance(c, dict) or c.get("kind") not in COVER_KINDS or not str(c.get("id", "")).isdigit():
            raise ValueError(f"covers: objects {{kind: {'|'.join(COVER_KINDS)}, id: number}}")
        covers.append({"kind": c["kind"], "id": int(c["id"])})
    prs = sc.get("prs", []) or []
    if not isinstance(prs, list) or not all(str(p).isdigit() for p in prs):
        raise ValueError("prs: a list of fork PR numbers this scenario tests")
    return {**sc, "name": name, "covers": covers, "tags": [str(t) for t in sc.get("tags", []) or []],
            "prs": [int(p) for p in prs]}


def _expect(result: dict, expect: dict | None) -> None:
    if not expect:
        return
    for k, want in expect.items():
        got = result.get(k)
        if isinstance(want, list) and not isinstance(got, list):
            ok = got in want
        else:
            ok = got == want
        if not ok:
            raise StepFail(f"expected {k}={json.dumps(want)}, got {json.dumps(got)}")


def signature(scenario: str, step: int | None, do: str | None, error: str) -> str:
    norm = re.sub(r"\d+(\.\d+)?", "#", error or "")[:160]
    return f"{scenario}|{step}|{do}|{norm}"


# GM commands whose effect comes after the command returns (teleports, database saves, spawns): a gm step
# without its own wait keeps the old fixed 1.5 s for them; others return as soon as the server has run them
GM_SLOW = {"go", "tele", "teleport", "recall", "appear", "summon", "save", "saveall", "respawn", "npc", "gobject",
           "instance", "server", "reload", "pdump", "character"}

# Errors that come from the realm being down or restarting, not from the test: the sweep waits for the realm
# and runs the test again, and they never become known issues.
REALM_TROUBLE = ("connection refused", "connect call failed", "ra closed the connection", "world connect failed",
                 "the realm went down during the run", "the realm's build changed during the run",
                 "interrupted: the farsight backend restarted", "realm is not live", "not logged in: realm")


def realm_trouble(run: dict) -> str | None:
    """The realm-trouble reason of a run that errored because the realm was down or restarting, else None."""
    if run.get("status") != "error":
        return None
    err = (run.get("error") or "").lower()
    return next((t for t in REALM_TROUBLE if t in err), None)


class Runner:
    def __init__(self, fs):
        self.fs = fs
        self.cfg = fs.cfg
        self.store = fs.store
        self.lock = asyncio.Lock()
        self.current: dict | None = None
        self.issues = None  # set by main: issues.Issues
        self.combat = None  # set by main: combat log collector
        self._close_interrupted()

    def _close_interrupted(self) -> None:
        """Runs and sweeps still 'running' from before a backend restart can't finish: close them."""
        t = now_ms()
        try:
            self.store.exec("UPDATE test_runs SET status = 'error', t_end = ?, error = 'interrupted: the Farsight "
                            "backend restarted during the run' WHERE status IN ('running', 'queued')", (t,))
            for sw in self.store.q("SELECT id, plan FROM sweeps WHERE status IN ('running', 'resuming')"):
                if sw.get("plan") and self.cfg.sweep_resume:
                    # resumed by resume_interrupted() once the event loop runs
                    self.store.exec("UPDATE sweeps SET status = 'resuming' WHERE id = ?", (sw["id"],))
                    continue
                rows = self.store.q("SELECT status, COUNT(*) n FROM test_runs WHERE sweep = ? GROUP BY status", (sw["id"],))
                self.store.exec("UPDATE sweeps SET status = 'interrupted', t_end = ?, summary = ? WHERE id = ?",
                                (t, json.dumps({r["status"]: r["n"] for r in rows}), sw["id"]))
        except Exception:  # noqa: BLE001
            log.exception("closing interrupted runs")

    # ------------------------------------------------------------------ scenarios
    @property
    def folder(self) -> Path:
        return Path(self.cfg.runner_scenarios_dir)

    def _files(self) -> list[Path]:
        """Saved scenarios: the repo's folder, then generated ones in the data folder (quest generator)."""
        gen = Path(self.cfg.data_dir) / "scenarios"
        return sorted(self.folder.glob("*.json")) + (sorted(gen.glob("*.json")) if gen.is_dir() else [])

    def scenarios(self) -> list[dict]:
        out = []
        for p in self._files():
            try:
                sc = validate(json.loads(p.read_text(encoding="utf-8")))
                out.append({"name": sc["name"], "file": p.name, "description": sc.get("description", ""),
                            "tags": sc["tags"], "covers": sc["covers"], "prs": sc["prs"], "steps": len(sc["steps"]),
                            "nightly": sc.get("nightly", True), **({"generated": True} if sc.get("generated") else {})})
            except (ValueError, OSError) as e:
                out.append({"file": p.name, "error": str(e)})
        return out

    def scenario(self, name: str) -> dict:
        for p in self._files():
            try:
                sc = json.loads(p.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                continue
            if str(sc.get("name", "")).lower() == name.lower():
                return validate(sc)
        raise LookupError(f"no scenario {name!r} in {self.folder}")

    # ------------------------------------------------------------------ runs
    def _build(self, realm: str) -> tuple[str | None, str | None]:
        f = self.fs.feeds.get(realm)
        h = (f.health or {}) if f else {}
        return h.get("rev"), h.get("branch")

    def _dev(self, realm: str) -> None:
        if not self.cfg.test_realm(realm):
            raise PermissionError(f"tests run on the test realms only ({self.cfg.devtools_realm}, sweep realm)")

    async def start(self, actor: str, realm: str, sc: dict, sweep: int | None = None, wait: bool = False) -> dict:
        self._dev(realm)
        sc = validate(sc)
        rev, branch = self._build(realm)
        rid = self.store.exec("INSERT INTO test_runs(realm,scenario,sweep,actor,t_start,status,rev,branch,covers) "
                              "VALUES(?,?,?,?,?,?,?,?,?)",
                              (realm, sc["name"], sweep, actor, now_ms(), "queued", rev, branch, json.dumps(sc["covers"])))
        task = asyncio.create_task(self._run(rid, actor, realm, sc), name=f"test-{rid}")
        if wait:
            await task
            return self.run(rid)
        return {"run": rid, "status": "queued", "scenario": sc["name"]}

    async def _run(self, rid: int, actor: str, realm: str, sc: dict) -> None:
        async with self.lock:
            t0 = now_ms()
            self.store.exec("UPDATE test_runs SET status='running', t_start=? WHERE id=?", (t0, rid))
            ev0 = self.store.last_event_id()
            ctx = {"realm": realm, "actor": f"test:{actor}", "rid": rid, "sid": None, "char": None, "ev0": ev0}
            self.current = {"run": rid, "scenario": sc["name"], "step": None, "t_start": t0}
            steps, status, failed, error = [], "pass", None, None
            try:
                await self._setup(ctx, sc)
                for i, st in enumerate(sc["steps"]):
                    self.current["step"] = i
                    s0 = time.monotonic()
                    rec = {"i": i, "do": st["do"]}
                    res = None
                    try:
                        res = await self._step(ctx, st)
                        _expect(res, st.get("expect"))
                        rec.update(ok=True, result=res)
                    except StepFail as e:
                        rec.update(ok=False, error=str(e), result=res if res is not None else e.result)
                        status, failed, error = "fail", i, str(e)
                    except (StepError, ClientError, LookupError, PermissionError, ValueError) as e:
                        rec.update(ok=False, error=str(e))
                        status, failed, error = ("fail" if st.get("must_work") else "error"), i, str(e)
                    except Exception as e:  # noqa: BLE001
                        log.exception("test %s step %s", rid, i)
                        rec.update(ok=False, error=f"{type(e).__name__}: {e}")
                        status, failed, error = "error", i, rec["error"]
                    rec["ms"] = int((time.monotonic() - s0) * 1000)
                    steps.append(rec)
                    if failed is not None and not st.get("continue"):
                        break
            except (StepError, ClientError, LookupError, PermissionError, ValueError) as e:
                status, error = "error", f"setup: {e}"
            except Exception as e:  # noqa: BLE001
                log.exception("test %s setup", rid)
                status, error = "error", f"setup: {type(e).__name__}: {e}"
            finally:
                if self.combat and ctx.get("combat"):
                    try:
                        ctx["combat_summary"] = await self.combat.stop(realm)
                    except Exception as e:  # noqa: BLE001
                        ctx["combat_summary"] = {"error": str(e)}
            if status != "pass" and ctx.get("sid") is not None:
                # a packet handler that raised leaves the client's view incomplete: say so (a Farsight bug)
                try:
                    pe = getattr(self.fs.headless._get(ctx["sid"])["world"], "parse_errors", {})
                except Exception:  # noqa: BLE001
                    pe = {}
                if pe:
                    error = (error or "") + "; Farsight client parse errors: " + ", ".join(
                        f"{k} x{n} ({e})" for k, (n, e) in list(pe.items())[:3])
            t1 = now_ms()
            # what the realm said meanwhile: error/fatal log lines, and whether it went down
            logs = [f"{r['source']}: {r['line']}"[:400] for r in
                    self.store.logs(realm, t0, 0, ["error"], None, None, 50)]
            downs = self.store.events(realm, since=ev0, types=["crash", "server_exit"], limit=10)
            if downs and status == "pass":
                status, error = "error", "the realm went down during the run"
            rev2, _ = self._build(realm)
            rev = self.store.q("SELECT rev FROM test_runs WHERE id=?", (rid,))[0]["rev"]
            if rev2 and rev and rev2 != rev:
                status, error = "error", f"the realm's build changed during the run ({rev} -> {rev2})"
            combat = ctx.get("combat_summary")
            sig = signature(sc["name"], failed, steps[failed]["do"] if failed is not None and failed < len(steps) else None,
                            error or "") if status != "pass" else None
            self.store.exec("UPDATE test_runs SET t_end=?, status=?, failed_step=?, error=?, signature=?, steps=?, "
                            "logs=?, combat=? WHERE id=?",
                            (t1, status, failed, error, sig, json.dumps(steps), json.dumps(logs),
                             json.dumps(combat) if combat else None, rid))
            for c in sc["covers"]:
                self.store.exec("INSERT INTO test_coverage(run,kind,ref,t,rev,status) VALUES(?,?,?,?,?,?)",
                                (rid, c["kind"], c["id"], t1, rev, status))
            self.current = None
            if self.issues and not realm_trouble({"status": status, "error": error}):
                try:
                    await self.issues.after_run(self.run(rid), sc)
                except Exception:  # noqa: BLE001
                    log.exception("known issues after run %s", rid)

    def run(self, rid: int) -> dict:
        rows = self.store.q("SELECT * FROM test_runs WHERE id=?", (rid,))
        if not rows:
            raise LookupError(f"no run {rid}")
        r = rows[0]
        for k in ("steps", "logs", "combat", "covers"):
            r[k] = json.loads(r[k]) if r.get(k) else ([] if k != "combat" else None)
        r["seconds"] = round((r["t_end"] - r["t_start"]) / 1000, 1) if r.get("t_end") else None
        return r

    def runs(self, scenario: str | None = None, status: str | None = None, sweep: int | None = None,
             rev: str | None = None, limit: int = 50) -> list[dict]:
        sql, args = ("SELECT id,realm,scenario,sweep,actor,t_start,t_end,status,rev,branch,failed_step,error,issue "
                     "FROM test_runs WHERE 1=1"), []
        for col, v in (("scenario", scenario), ("status", status), ("sweep", sweep)):
            if v is not None:
                sql += f" AND {col}=?"
                args.append(v)
        if rev:
            sql += " AND rev LIKE ?"
            args.append(rev + "%")
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(max(1, min(limit, 500)))
        return self.store.q(sql, args)

    # ------------------------------------------------------------------ steps
    async def _setup(self, ctx: dict, sc: dict) -> None:
        ch = sc.get("character")
        hc = self.fs.headless
        if isinstance(ch, dict) and ch.get("restore"):
            # start from a saved state of the character (charsaves): exactly as saved, every run.
            # "baseline": true makes the save the first time (a new character, before anything happens to it)
            name, label = str(ch["name"]).capitalize(), str(ch["restore"])
            labels = {x["label"] for x in self.fs.charsaves.list(name)}
            if ch.get("baseline") and label not in labels:
                if "clean" in labels:     # an existing character's hand-made clean save is the better start
                    await self._step(ctx, {"do": "restore", "name": name, "label": "clean"})
                else:
                    await self._step(ctx, {"do": "testchar",
                                           **{k: v for k, v in ch.items() if k not in ("restore", "baseline")}})
                await self._step(ctx, {"do": "save", "name": name, "label": label})
            await self._step(ctx, {"do": "restore", "name": name, "label": label})
            if ch.get("level"):     # then the level the test wants (the save keeps its own)
                await self._step(ctx, {"do": "testchar", "name": name, "level": ch["level"]})
            sid, s = await hc._gm_session(ctx["realm"], ctx["actor"], name)
            ctx["sid"], ctx["char"] = sid, s["world"].character.name
        elif isinstance(ch, dict):
            await self._step(ctx, {"do": "testchar", **ch})
        elif ch:
            sid, s = await hc._gm_session(ctx["realm"], ctx["actor"], str(ch))
            ctx["sid"], ctx["char"] = sid, s["world"].character.name
        else:
            sid, s = await hc._gm_session(ctx["realm"], ctx["actor"])
            ctx["sid"], ctx["char"] = sid, s["world"].character.name
        try:
            ctx.setdefault("chat0", {})[ctx["sid"]] = self._world(ctx).event_count()
        except Exception:  # noqa: BLE001
            pass
        # quests the test expects to see rewarded that already are (a shared character, an older save): a check
        # then only passes on a turn-in made in this run (#19)
        want = {int(st["quest"]["id"]) for st in sc.get("steps", []) if isinstance(st, dict) and st.get("do") == "check"
                and isinstance(st.get("quest"), dict) and "rewarded" in (st["quest"].get("status") if isinstance(
                    st["quest"].get("status"), list) else [st["quest"].get("status")])}
        if want and ctx.get("char"):
            rows = await asyncio.to_thread(
                self.fs.armory.q, self.cfg.realms[ctx["realm"]].characters_db,
                "SELECT r.quest FROM character_queststatus_rewarded r JOIN characters c ON c.guid = r.guid "
                "WHERE c.name = %s AND r.quest IN (" + ",".join(["%s"] * len(want)) + ")", (ctx["char"], *sorted(want)))
            ctx["rewarded_at_start"] = {int(r["quest"]) for r in rows}

    def group_of(self, realm: str, character: str) -> dict:
        """A character's party from the live feed (each player's group id; SkyFire keeps groups in memory only)."""
        f = self.fs.feeds[realm]
        p = f.players_by_name.get(character.lower())
        gid = (p or {}).get("group") or 0
        if not gid:
            return {"in_group": False, "members": []}
        mem = [q for q in f.players_by_name.values() if q.get("group") == gid]
        return {"in_group": True, "group": gid,
                "members": sorted(({"name": q.get("name"), "level": q.get("level"), "class": q.get("class"),
                                    "map": q.get("map")} for q in mem), key=lambda m: str(m["name"]))}

    async def _phase_hint(self, ctx: dict, realm: str, st: dict) -> str:
        """When an NPC can't be found: the character's live phases (.gps now, mid-test) against the NPC's spawns
        (farsight why visible), in one line for the step's error."""
        from .phasewhy import parse_gps
        try:
            w = self._world(ctx)
            from farsight_client import actions as _a
            _a.set_selection(w, w.character.guid)   # .gps reports the selected unit: the character itself
            lv = parse_gps(await _a.gm(w, "gps", 1.5))
            res = await asyncio.to_thread(self.fs.phasewhy.visible, realm, ctx["char"],
                                          None if st.get("spawn") else int(st["entry"]),
                                          int(st["spawn"]) if st.get("spawn") else None, lv)
        except Exception as e:  # noqa: BLE001
            return f"; phase check failed: {e}"
        if "error" in res:
            return f"; phase check: {res['error']}"
        ph = res["character_phases"]["actual"]
        sp = [x for x in res["spawns"] if x["map"] == res["where"]["map"]][:3]
        wh, cp = res["where"], w.position
        pos = ""
        if "x" in wh:
            pos = f"; server position {wh['x']:.1f} {wh['y']:.1f} {wh['z']:.1f}"
            off = math.dist((wh["x"], wh["y"], wh["z"]), (cp["x"], cp["y"], cp["z"]))
            if off > 5:
                pos += (f" but the client thinks {cp['x']:.1f} {cp['y']:.1f} {cp['z']:.1f} ({off:.0f} yd apart: "
                        "a teleport that didn't take, or the character is moved by a vehicle, taxi or script)")
            if getattr(w, "mover", None):
                pos += f"; the character controls another unit ({w.mover:#x}: a vehicle or possession)"
        parts = [f"spawn {x['guid']} phases {x['phases'] or 'none'} at {x['distance']} yd: "
                 + ("visible" if x["visible"] else x["reason"]) for x in sp]
        src = sorted({x["from"] for x in res["sources"] if x.get("applies")})[:4]
        # phase auras on the character right now (a vehicle ride, a quest aura, a script's leftover)
        try:
            pd = self.fs.phasewhy.data.ensure()
            for a in self.fs.headless.unit_auras(ctx["sid"], None):
                for kind, v in pd.auras.get(int(a["spell"]), []):
                    src.append(f"aura {a['spell']} {self.fs.phasewhy._spell_name(int(a['spell']))} ({kind} {v})")
        except Exception:  # noqa: BLE001
            pass
        if ph and not src:
            src.append("no area row or aura: set by a script (SmartAI action 44, SetPhased) or a GM command")
        return (f"{pos}; phases now {ph or 'none'} (area {res['where'].get('area')}"
                + (f"; from {', '.join(src)}" if src else "") + "); " + ("; ".join(parts) or "no spawn on this map"))

    async def _interact_other_copy(self, ctx: dict, actor: str, realm: str, entry: int) -> dict | None:
        """The NPC isn't here for this character: often one copy per phase stands on different spots (Nodd
        Codejack on the airship in phase 1740, and in Paw'don Village for everyone after The Mission). Go to the
        other spawns of the entry on this map, nearest first, and talk to the first one the character sees."""
        hc = self.fs.headless
        w = self._world(ctx)
        p = w.position
        here = await hc.units(realm, w.character.guid, entry, 60)
        if [x for x in here.get("units", []) if x["alive"]]:
            return None          # it is here (busy, out of reach): another copy isn't the answer
        rows = await asyncio.to_thread(
            self.fs.names.query, self.cfg.realms[realm].world_db,
            "SELECT guid, position_x x, position_y y, position_z z FROM creature WHERE id = %s AND map = %s "
            "ORDER BY POW(position_x - %s, 2) + POW(position_y - %s, 2) LIMIT 6", (entry, p["map"], p["x"], p["y"]))
        for r in rows:
            if (r["x"] - p["x"]) ** 2 + (r["y"] - p["y"]) ** 2 < 30 ** 2:
                continue         # the copy that was tried
            await hc.gm(realm, actor, f"go xyz {r['x']:.1f} {r['y']:.1f} {r['z'] + 0.5:.1f} {p['map']}", 0,
                        ctx["char"], 3)
            u = await hc.units(realm, w.character.guid, entry, 30)
            if not [x for x in u.get("units", []) if x["alive"]]:
                continue
            try:
                res = await hc.interact(ctx["sid"], actor, None, entry, True)
            except ClientError:
                continue
            return {**res, "other_copy": r["guid"]}
        return None

    async def _group(self, ctx: dict, st: dict) -> dict:
        """Groups with playerbots. action: bots {names, timeout} (log each in as a bot with .playerbots add,
        invite it, wait until it is in the group) | invite {name} | leave | remove_bots {names}."""
        hc, realm, actor = self.fs.headless, ctx["realm"], ctx["actor"]
        action = str(st.get("action", "bots"))
        db = self.cfg.realms[realm].characters_db
        timeout = float(st.get("timeout", 30))

        def online(n: str) -> bool:
            r = self.fs.names.query(db, "SELECT online FROM characters WHERE name = %s AND deleteDate IS NULL",
                                    (n.capitalize(),))
            return bool(r and r[0]["online"])

        async def until(fn, what: str):
            t0 = time.monotonic()
            while time.monotonic() - t0 < timeout:
                if await asyncio.to_thread(fn):
                    return round(time.monotonic() - t0, 1)
                await asyncio.sleep(0.5)
            raise StepFail(f"timed out after {timeout:.0f} s: {what}")

        def in_group(n: str) -> bool:
            g = self.group_of(realm, ctx["char"])
            return n.lower() in [m["name"].lower() for m in g["members"]]

        if action == "invite":
            name = str(st["name"])
            await hc.party(ctx["sid"], actor, "invite", name)
            return {"invited": name, "waited_s": await until(lambda: in_group(name), f"{name} joins the group")}
        if action == "leave":
            if not await asyncio.to_thread(lambda: self.group_of(realm, ctx["char"])["in_group"]):
                return {"left": False, "note": "not in a group"}
            await hc.party(ctx["sid"], actor, "leave")
            await until(lambda: not self.group_of(realm, ctx["char"])["in_group"], f"{ctx['char']} leaves the group")
            return {"left": True}
        names = [str(n).capitalize() for n in st.get("names", [])]
        if not names:
            raise StepError("group bots/remove_bots needs names")
        out = {}
        for n in names:
            if action == "remove_bots":
                res = await asyncio.to_thread(self.fs.commands.run, actor, realm, f"playerbots remove {n}", True, "test")
                out[n] = {"removed": bool(res.get("ok"))}
                continue
            if action != "bots":
                raise StepError(f"unknown group action {action!r}")
            if not await asyncio.to_thread(online, n):
                res = await asyncio.to_thread(self.fs.commands.run, actor, realm, f"playerbots add {n}", True, "test")
                if not res.get("ok"):
                    raise StepFail(f"playerbots add {n}: {res.get('error') or res.get('output')}", res)
                await until(lambda: online(n), f"bot {n} logs in")
            await hc.party(ctx["sid"], actor, "invite", n)
            out[n] = {"joined_s": await until(lambda: in_group(n), f"bot {n} joins the group")}
        return out

    def _world(self, ctx: dict):
        s = self.fs.headless.sessions.get(ctx["sid"])
        if not s or s["world"].state != "in_world":
            raise StepError("the test character's session is not in the world")
        return s["world"]

    async def _step(self, ctx: dict, st: dict) -> dict:
        hc, realm, actor = self.fs.headless, ctx["realm"], ctx["actor"]
        do = st["do"]
        if do == "enter":
            sid, s = await hc._gm_session(realm, actor, str(st["character"]))
            ctx["sid"], ctx["char"] = sid, s["world"].character.name
            return {"character": ctx["char"], **{k: s["world"].position.get(k) for k in ("map", "x", "y", "z")}}
        if do == "testchar":
            name = str(st["name"]).capitalize()
            rows = await asyncio.to_thread(self.fs.armory.q, self.cfg.realms[realm].characters_db,
                                           "SELECT race, class, level FROM characters WHERE name=%s AND deleteDate IS NULL",
                                           (name,))
            race, cls = (None, None) if rows else (st.get("race"), st.get("class"))
            if not rows and not (race and cls):
                raise StepError(f"{name} doesn't exist; give race and class to create it")
            r_, c_ = (rows[0]["race"], rows[0]["class"]) if rows else (race, cls)
            items = []
            if st.get("gear"):
                gear = await asyncio.to_thread(self.fs.devtools.gear_set, realm, c_, r_, st.get("spec"),
                                               st.get("level") or (rows[0]["level"] if rows else 1), int(st["gear"]))
                items = [v["id"] for v in gear["items"].values() if v]
            res = await hc.create_and_equip(realm, actor, name, race, cls, int(st.get("gender", 0)), st.get("level"),
                                            items, int(st.get("gold", 0)))
            sid, s = await hc._gm_session(realm, actor, name)
            ctx["sid"], ctx["char"] = sid, name
            eq = res.get("equipped") or {}
            return {"character": name, "created": res.get("created"), "missing": eq.get("missing", []),
                    "errors": eq.get("errors", [])}
        if do in ("save", "restore"):
            from .charsaves import SaveError
            name = str(st.get("name") or ctx["char"] or "")
            if not name:
                raise StepError(f"{do} needs name (or a character entered first)")
            try:
                if do == "save":
                    res = await self.fs.charsaves.save(actor, realm, name, str(st["label"]), "test step")
                else:
                    res = await self.fs.charsaves.restore(actor, realm, name, str(st["label"]))
            except SaveError as e:
                raise StepError(str(e)) from e
            if ctx.get("char") and name.lower() == ctx["char"].lower() and st.get("reenter", True):
                sid, s = await hc._gm_session(realm, actor, name)
                ctx["sid"], ctx["char"] = sid, s["world"].character.name
            return res
        if do == "gm":
            target = 0
            if st.get("target"):
                target, own = await hc._target(realm, actor, str(st["target"]))
            elif st.get("target_entry"):
                # the nearest live creature with this entry (works inside instances, where the in-map
                # guid is not the DB spawn guid)
                w = self._world(ctx)
                u = await hc.units(realm, w.character.guid, int(st["target_entry"]), float(st.get("radius", 80)))
                alive = [x for x in u.get("units", []) if x["alive"]] or u.get("units", [])
                if str(st["command"]).split()[0] in ("die", "damage"):
                    # a creature that NPCs brought under half health gives a player no kill credit
                    # (Creature::IsDamageEnoughForLootingAndReward): kill one out of combat or still healthy
                    alive.sort(key=lambda x: (not x["alive"], float(x.get("hp_pct", 100)) < 50,
                                              bool(x.get("in_combat")), float(x.get("dist", 0))))
                if not alive or (not alive[0]["alive"] and str(st["command"]).split()[0] in ("die", "damage")):
                    hint = "" if alive else await self._phase_hint(ctx, realm, {"entry": int(st["target_entry"])})
                    raise StepFail(f"no live creature {st['target_entry']} within {st.get('radius', 80)} yards{hint}")
                target = int(alive[0]["guid"])
                ctx["target_unit"] = alive[0]
            elif st.get("target_spawn") or (st.get("on_target") and ctx.get("target_spawn")):
                # select a creature spawn (or the last one cast at) for commands like .list auras, .die
                spawn = int(st.get("target_spawn") or ctx["target_spawn"])
                target, info = await asyncio.to_thread(hc._npc, realm, self._world(ctx), spawn, None)
                # the creature must really be there: with a selection that isn't, the server's commands
                # fall back to the GM's own character (.die would kill the test character)
                try:
                    u = await hc.units(realm, self._world(ctx).character.guid, int(info["entry"]), 200)
                    live = [x for x in u.get("units", []) if x["spawn"] == spawn]
                except ClientError:
                    live = None      # an older mod-farsight without /v1/units: trust the spawn guid
                if live is not None:
                    if not live:
                        raise StepFail(f"creature spawn {spawn} (entry {info['entry']}) is not there (despawned or "
                                       f"out of range)")
                    if not live[0]["alive"] and str(st["command"]).split()[0] in ("die", "damage"):
                        raise StepFail(f"creature spawn {spawn} (entry {info['entry']}) is already dead")
                    target = int(live[0]["guid"])
            # no wait given: return once the server has run it (most commands act at once; .go and
            # .respawn steps give their own wait for what happens after)
            cmd0 = str(st["command"]).lstrip(".").split()[0].lower() if str(st["command"]).strip() else ""
            wait = float(st["wait"]) if st.get("wait") is not None else (1.5 if cmd0 in GM_SLOW else None)
            res = await hc.gm(realm, actor, str(st["command"]), target, ctx["char"], wait)
            out = {"output": res["output"]}
            if st.get("expect_output") and not any(st["expect_output"].lower() in o.lower() for o in res["output"]):
                raise StepFail(f"no GM output containing {st['expect_output']!r}: {res['output'][:5]}")
            if st.get("refuse_output") and any(st["refuse_output"].lower() in o.lower() for o in res["output"]):
                raise StepFail(f"GM output contains {st['refuse_output']!r}")
            return out
        if do == "bot_quest":
            # {"do": "bot_quest", "quest": 14204, "race": "worgen" | "bot": "Name", "prep": true, "timeout": 1800}:
            # a playerbots quest test (#17): `.playerbots test quest` over RA, then its row in
            # playerbots_test_results. PASS passes, FAIL fails, SKIPPED (not exercised) is an error.
            q = int(st["quest"])
            from .botquest import BotQuestError
            try:
                res = await asyncio.to_thread(self.fs.botquests.run, actor, realm, q, st.get("bot"), st.get("race"),
                                              st.get("class"), st.get("prep"), float(st.get("timeout", 1800)),
                                              bool(st.get("keep")), st.get("level"))
            except BotQuestError as e:
                raise StepError(f"bot quest {q}: {e}") from e
            detail = f"{res.get('step') or ''}: {res.get('message') or ''}".strip(": ")
            if res.get("objectives"):
                detail += f" {{{res['objectives']}}}"
            if res["status"] == "pass":
                return res
            if res["status"] == "fail":
                raise StepFail(f"bot quest {q} ({res.get('bot')}): {detail}")
            raise StepError(f"bot quest {q} {res['status']} ({res.get('bot')}): {detail}")
        if do == "offline":
            # {"do": "offline", "gm": "character level {char} 45"}: log the test character out, run console (RA)
            # commands on it while it is offline, log it back in (#15; bugs that only show after offline changes)
            name = ctx["char"]
            sid = ctx["sid"]
            await hc.logout(sid, actor)
            for _ in range(60):
                r = await asyncio.to_thread(self.fs.names.query, self.cfg.realms[realm].characters_db,
                                            "SELECT online FROM characters WHERE name = %s", (name,))
                if r and not r[0]["online"]:
                    break
                await asyncio.sleep(0.5)
            else:
                raise StepError(f"{name} did not go offline")
            cmds = st.get("gm") or st.get("cmds") or []
            outs = []
            for c in ([cmds] if isinstance(cmds, str) else cmds):
                res = await asyncio.to_thread(self.fs.commands.run, actor, realm,
                                              str(c).lstrip(".").replace("{char}", name), True, "test")
                outs.append({k: res.get(k) for k in ("ok", "output", "error") if k in res})
                if res.get("error") and not st.get("allow_fail"):
                    raise StepFail(f"offline command {c!r}: {res.get('error')}")
            await asyncio.sleep(float(st.get("wait", 1)))
            await hc.enter(sid, actor, name)
            return {"commands": outs, "relogged": True}
        if do == "wait_chat":
            # {"do": "wait_chat", "entry": 1286 | "sender": "Edna Mullby", "contains": "Greetings", "to_me": true,
            #  "timeout": 90}: an NPC chat line during the run; to_me: addressed to the test character (#14)
            w = self._world(ctx)
            me = w.character.guid & 0xFFFFFFFF
            n0 = ctx.get("chat0", {}).get(ctx["sid"], 0)     # lines since the test began on this session
            t_end = time.monotonic() + float(st.get("timeout", 60))
            seen = []
            while True:
                for e in w.events_since(n0):
                    if e.kind != "chat":
                        continue
                    d = e.data
                    ent = (int(d.get("sender_full_guid", 0)) >> 32) & 0xFFFFF
                    if st.get("entry") and ent != int(st["entry"]):
                        continue
                    if st.get("sender") and str(d.get("sender", "")).lower() != str(st["sender"]).lower():
                        continue
                    seen.append(d)
                    if st.get("contains") and str(st["contains"]).lower() not in str(d.get("text", "")).lower():
                        continue
                    if st.get("to_me"):
                        rg = int(d.get("receiver_guid") or 0)
                        named = w.character.name.lower() in str(d.get("text", "")).lower()
                        if rg != me and not named:
                            raise StepFail(f"chat line from {d.get('sender')} not addressed to {w.character.name} "
                                           f"(receiver_guid {rg}): {str(d.get('text'))[:120]!r}")
                    return {"line": {k: d.get(k) for k in ("type", "sender", "text", "receiver", "receiver_guid")}}
                if time.monotonic() >= t_end:
                    raise StepFail(f"no matching chat line in {st.get('timeout', 60)} s"
                                   + (f"; lines from that sender: {[x.get('text') for x in seen][:3]}" if seen else ""))
                await asyncio.sleep(0.5)
        if do == "cmd":
            res = await asyncio.to_thread(self.fs.commands.run, actor, realm, str(st["command"]), True, "test")
            if st.get("expect_output") and st["expect_output"].lower() not in json.dumps(res).lower():
                raise StepFail(f"console output has no {st['expect_output']!r}")
            return {k: res.get(k) for k in ("ok", "output", "error") if k in res}
        if do == "group":
            return await self._group(ctx, st)
        if do == "move":
            return await hc.move(ctx["sid"], actor, float(st["x"]), float(st["y"]), float(st["z"]),
                                 not st.get("straight", False))
        if do == "face":
            return await hc.face(ctx["sid"], actor, st.get("spawn"), st.get("o"))
        if do == "interact":
            try:
                try:
                    return await hc.interact(ctx["sid"], actor, st.get("spawn"), st.get("entry"), bool(st.get("approach")))
                except ClientError as e0:
                    if "no answer" not in str(e0):
                        raise
                    if st.get("answer") is False:   # the click starts a script (a ride, a scene) and opens no window
                        return {"clicked": True}
                    # right after a teleport the server may not answer yet, or the NPC walks around (the step
                    # goes to its spawn point): go to where it is now, then one more try, noted in the result
                    try:
                        w = self._world(ctx)
                        u = await hc.units(realm, w.character.guid, int(st["entry"]) if st.get("entry") else None, 60)
                        live = [x for x in u.get("units", []) if x["alive"]
                                and (not st.get("spawn") or x["spawn"] == int(st["spawn"]))]
                        if live and live[0]["dist"] > 2:
                            x, y, z = live[0]["pos"]
                            await hc.gm(realm, actor, f"go xyz {x:.1f} {y:.1f} {z + 0.5:.1f} {w.position['map']}",
                                        0, ctx["char"], 1.5)
                    except Exception:  # noqa: BLE001
                        pass
                    await asyncio.sleep(1)
                    try:
                        res = await hc.interact(ctx["sid"], actor, st.get("spawn"), st.get("entry"), False)
                        return {**res, "retried": True}
                    except ClientError:
                        if st.get("spawn") or not st.get("entry"):
                            raise
                        res = await self._interact_other_copy(ctx, actor, realm, int(st["entry"]))
                        if res is None:
                            raise
                        return res
            except ClientError as e:
                # say why the NPC didn't answer: its live state (dead, fighting, gone) from mod-farsight
                info = ""
                try:
                    w = self._world(ctx)
                    u = await hc.units(realm, w.character.guid, int(st["entry"]) if st.get("entry") else None, 30)
                    near = [x for x in u.get("units", []) if not st.get("spawn") or x["spawn"] == int(st["spawn"])][:3]
                    info = "; NPC now: " + (", ".join(
                        f"{x['name']} {'alive' if x['alive'] else 'DEAD'} hp {x['hp_pct']}%"
                        + (" IN COMBAT" if x["in_combat"] else "") + f" {x['dist']} yd" for x in near)
                        or "none within 30 yards")
                    if not near and st.get("entry"):
                        # wandered off: further away, maybe pulled into a fight (Orithos 28647 at Death's Breach)
                        far = [x for x in (await hc.units(realm, w.character.guid, int(st["entry"]), 150)).get(
                            "units", []) if not st.get("spawn") or x["spawn"] == int(st["spawn"])][:2]
                        if far:
                            info += "; further away: " + ", ".join(
                                f"{x['name']} {'alive' if x['alive'] else 'DEAD'} hp {x['hp_pct']}%"
                                + (" IN COMBAT" if x["in_combat"] else "") + f" {x['dist']} yd at "
                                f"{x['pos'][0]:.0f} {x['pos'][1]:.0f}" for x in far)
                    if not near and "further away" not in info:
                        info += await self._phase_hint(ctx, realm, st)
                except Exception:  # noqa: BLE001
                    pass
                raise StepError(f"{e}{info}") from e
        if do == "spellclick":
            res = await hc.spell_click(ctx["sid"], actor, st.get("spawn"), st.get("entry"), st.get("approach", True))
            await asyncio.sleep(float(st.get("wait", 2)))
            return res
        if do == "areatrigger":     # walking into a client area trigger (id): stand in it first
            res = await hc.area_trigger(ctx["sid"], actor, int(st["id"]), st.get("enter", True))
            await asyncio.sleep(float(st.get("wait", 1)))
            return res
        if do == "use_object":
            # a game object: click it, or open it with `spell` (chests, veins, quest objects); `loot`: true asserts
            # that a loot window came, false that none did; `take` takes the items
            res = await hc.use_object(ctx["sid"], actor, st.get("spawn"), st.get("entry"), st.get("spell"),
                                      bool(st.get("take")), st.get("approach", True), float(st.get("cast_wait", 8)),
                                      float(st.get("radius", 60)))
            if not res["ok"] and not st.get("expect") and not st.get("allow_fail"):
                raise StepFail(f"object {st.get('entry') or st.get('spawn')}: {res['result']}", res)
            if "loot" in st and bool(st["loot"]) != bool(res.get("loot")):
                raise StepFail(f"object {res['name']}: {'a' if res.get('loot') else 'no'} loot window", res)
            await asyncio.sleep(float(st.get("wait", 2)))
            return res
        if do == "use_item":
            res = await hc.use_item(ctx["sid"], actor, int(st["item"]), st.get("spawn"), st.get("entry"),
                                    bool(st.get("self")), float(st.get("cast_wait", 8)))
            if not res.get("ok") and not st.get("expect") and not st.get("allow_fail"):
                raise StepFail(f"using item {st['item']} ({res.get('name')}): {res.get('result')}", res)
            await asyncio.sleep(float(st.get("wait", 2)))
            return res
        if do == "gossip":
            return await hc.gossip(ctx["sid"], actor, int(st["index"]), st.get("menu"), str(st.get("code", "")))
        if do == "quest" and st.get("item"):
            # a quest started from an item: accept it with the item's guid as the quest giver (the server
            # allows items there); the item is found in the character's bags after a .save
            await hc.gm(realm, actor, "save", 0, ctx["char"], 1)
            # the copy in the backpack or a bag (an owner match alone can find one in the mail or bank, or a
            # stale row, which the server ignores without a word)
            w = self._world(ctx)
            pos = await hc.item_pos_wait(realm, w.character.guid & 0xFFFFFFFF, int(st["item"]))
            if not pos:
                raise StepFail(f"item {st['item']} is not in {ctx['char']}'s bags")
            res = await hc.quest_from_item(ctx["sid"], actor, int(pos["item_low"]), int(st["quest"]))
            if not res.get("ok") and not st.get("allow_fail"):
                raise StepFail(f"quest {st['quest']} from item: {res.get('result')}"
                               + (f" ({res['reason']})" if res.get("reason") else ""), res)
            return res
        if do == "quest":
            res = await hc.quest(ctx["sid"], actor, str(st.get("action", "accept")), int(st["quest"]),
                                 int(st.get("reward", 0)))
            if st.get("offer_wait") and st.get("entry"):
                res = await self._offer_wait(ctx, actor, st, res)
            if res.get("result") == "rewarded":
                ctx.setdefault("turned_in", set()).add(int(st["quest"]))
            if not res.get("ok") and not st.get("expect") and not st.get("allow_fail"):
                raise StepFail(f"quest {st['quest']} {st.get('action', 'accept')}: {res.get('result')}"
                               + (f" (reason {res['code']})" if res.get("code") is not None else ""), res)
            return res
        if do == "cast":
            spawn = st.get("target_spawn")
            tguid = None
            if st.get("target_entry") and st.get("summoned"):
                # a creature a script summoned: the live feed leaves those out, the units query has them
                w = self._world(ctx)
                near = sorted((x for x in (await hc.units(realm, w.character.guid, int(st["target_entry"]),
                                                          float(st.get("range", 40)))).get("units", []) if x["alive"]),
                              key=lambda x: x["dist"])
                if not near:
                    raise StepFail(f"no summoned creature {st['target_entry']} within {st.get('range', 40)} yards")
                tguid, p = int(near[0]["guid"]), w.position
                await hc.face(ctx["sid"], actor, None, math.atan2(near[0]["pos"][1] - p["y"],
                                                                  near[0]["pos"][0] - p["x"]))
            for attempt in range(2):
                if st.get("target_entry") and not tguid:
                    # creatures roam: face where the live feed last saw it (retry once if it moved behind us)
                    if attempt:
                        await asyncio.sleep(1.2)
                    c = self._nearest_live(ctx, int(st["target_entry"]), float(st.get("range", 40)))
                    spawn = c["spawn"]
                    p = self._world(ctx).position
                    await hc.face(ctx["sid"], actor, None, math.atan2(c["pos"][1] - p["y"], c["pos"][0] - p["x"]))
                res = await hc.cast(ctx["sid"], actor, int(st["spell"]), spawn, bool(st.get("self")),
                                    face=not st.get("target_entry"), wait=float(st.get("wait", 6)),
                                    target_guid=tguid)
                if not (st.get("target_entry") and res.get("result") == "unit_not_infront"):
                    break
            if st.get("target_entry"):
                res["target_spawn"] = spawn
            if spawn:
                ctx["target_spawn"] = spawn          # "target" in later aura checks
            if not res.get("ok") and not st.get("expect"):
                raise StepFail(f"cast {st['spell']}: {res.get('result')}")
            return res
        if do == "equip":
            return await hc.equip(ctx["sid"], actor, int(st.get("bag", 255)), int(st.get("slot", 0)), st.get("to"),
                                  int(st["item"]) if st.get("item") else None)
        if do == "sleep":
            await asyncio.sleep(max(0.0, min(float(st.get("seconds", 1)), 300)))
            return {}
        if do == "follow":
            return await self._follow(ctx, actor, st)
        if do == "vehicle":
            return await self._vehicle(ctx, actor, st)
        if do == "boss":
            return await self._boss(ctx, actor, st)
        if do == "difficulty":
            from farsight_client import actions as _a
            w, value = self._world(ctx), int(st["value"])
            await _a.set_difficulty(w, value)
            await asyncio.sleep(float(st.get("wait", 1)))
            return {"difficulty": value}
        if do == "hurt":
            return await self._hurt(ctx, actor, st)
        if do == "wait":
            try:
                return await self._wait(ctx, st)
            except StepFail as e:
                if not st.get("allow_fail"):
                    raise
                return {"ok": False, "result": "timeout", "error": str(e)}
        if do == "check":
            return await self._check(ctx, st)
        if do == "combatlog":
            if not self.combat:
                raise StepError("combat log capture is not available")
            if st.get("on", True):
                w = self._world(ctx)
                extra = [str(x) for x in st.get("characters", [])]
                ctx["combat"] = await self.combat.start(realm, [w.character.name, *extra], ctx["rid"])
                return {"on": True, **ctx["combat"]}
            summary = await self.combat.stop(realm)
            ctx["combat"], ctx["combat_summary"] = None, summary
            return summary
        raise StepError(f"unknown step {do!r}")

    def _aura(self, ctx: dict, a: dict) -> dict:
        """One aura check on the headless client's view (SMSG_AURA_UPDATE):
        {"on": "self"|"target"|spawn id, "entry": N (nearest live one instead of on), "spell": id,
         "present": true, "mine": bool, "stacks_at_least": n, "stacks": n, "left_at_least_s": s}"""
        on = a.get("on", "self")
        if a.get("entry"):
            spawn = self._nearest_live(ctx, int(a["entry"]), float(a.get("range", 60)))["spawn"]
        elif on == "self":
            spawn = None
        elif on == "target":
            spawn = ctx.get("target_spawn")
            if not spawn:
                raise StepError("aura on target: cast at a creature first (or give on: <spawn id>)")
        else:
            spawn = int(on)
        self._world(ctx)
        lst = self.fs.headless.unit_auras(ctx["sid"], spawn)
        spell = int(a["spell"])
        hits = [x for x in lst if x["spell"] == spell and (a.get("mine") is None or x["mine"] == bool(a["mine"]))]
        want = a.get("present", True)
        where = "on " + ("the character" if spawn is None else f"spawn {spawn}")
        seen = sorted({x["spell"] for x in lst})
        if not want:
            if hits:
                raise StepFail(f"aura {spell} is still {where}", {"auras": seen})
            return {"spell": spell, "present": False}
        if not hits:
            raise StepFail(f"no aura {spell} {where} (seen: {seen[:20]})", {"auras": seen})
        x = max(hits, key=lambda h: (h.get("stacks", 0), h.get("left_ms", 0)))
        got = {"spell": spell, "stacks": x.get("stacks"), "left_s": round(x["left_ms"] / 1000, 1) if "left_ms" in x else None,
               "max_s": round(x["max_ms"] / 1000, 1) if "max_ms" in x else None, "mine": x["mine"],
               "amounts": x.get("amounts", [])}
        if "stacks" in a and x.get("stacks") != int(a["stacks"]):
            raise StepFail(f"aura {spell} has {x.get('stacks')} stacks, expected {a['stacks']}", got)
        if "stacks_at_least" in a and (x.get("stacks") or 0) < int(a["stacks_at_least"]):
            raise StepFail(f"aura {spell} has {x.get('stacks')} stacks, expected at least {a['stacks_at_least']}", got)
        if "left_at_least_s" in a and (got["left_s"] is None or got["left_s"] < float(a["left_at_least_s"])):
            raise StepFail(f"aura {spell} has {got['left_s']} s left, expected at least {a['left_at_least_s']}", got)
        return got

    async def _hurt(self, ctx: dict, actor: str, st: dict) -> dict:
        """Bring a creature below `pct` % health while it fights the character: duels and sparring partners give
        the credit from a health event (SmartAI event 2 at 20 %: Master Li Fei 54734), not on death. Attacks it
        (so the character is its victim), then .damage in steps sized from how far the last one moved it."""
        hc, realm = self.fs.headless, ctx["realm"]
        entry, pct = int(st["entry"]), float(st.get("pct", 15))
        w = self._world(ctx)

        async def live(guid=None):
            u = (await hc.units(realm, w.character.guid, entry, float(st.get("radius", 60)))).get("units", [])
            u = [x for x in u if x["alive"] and (guid is None or int(x["guid"]) == guid)]
            return min(u, key=lambda x: x.get("dist", 0)) if u else None

        x = await live()
        if not x:
            raise StepFail(f"no live creature {entry} within {st.get('radius', 60)} yards")
        guid = int(x["guid"])
        # one swing makes the character its victim; then stop, or the character's own hits overshoot the
        # threshold and kill it (a kill is not the health event; 29421 got a plain kill credit that way)
        async def engage():
            """Health events only run in combat (SmartScript: SMART_EVENT_HEALT_PCT needs IsInCombat), and a GM
            .damage doesn't start combat: swing until it is in combat, then stop (the character's own hits would
            overshoot the threshold; it keeps fighting the character)."""
            nonlocal x
            try:
                await hc.attack(ctx["sid"], actor, None, entry)
            except ClientError:
                return False
            for _ in range(12):
                await asyncio.sleep(0.5)
                x = await live(guid) or x
                if x.get("in_combat"):
                    break
            try:
                await hc.attack(ctx["sid"], actor, stop=True)
            except ClientError:
                pass
            return bool(x.get("in_combat"))

        await engage()
        hits, hp = [], float(x["hp_pct"])
        for _ in range(int(st.get("max_hits", 4))):
            if hp <= pct:
                break
            x = await live(guid) or x
            if not x.get("in_combat"):
                await engage()
            # exact health from .npc info ("Health (base): B. (max): M. (current): C."): one hit that lands a few
            # percent under the threshold (ratios from earlier hits mislead: it regenerates, evades, heals)
            info = await hc.gm(realm, actor, "npc info", guid, ctx["char"], 0.6)
            m = next((re.search(r"\(max\):\s*(\d+).*\(current\):\s*(\d+)", o) for o in info["output"]
                      if "(max)" in o), None)
            if not m:
                raise StepFail(f"no health in .npc info for creature {entry}", {"output": info["output"][:8]})
            mx, cur = int(m.group(1)), int(m.group(2))
            amt = max(1, cur - int(mx * max(pct - 3, 1) / 100))
            await hc.gm(realm, actor, f"damage {amt}", guid, ctx["char"], 0.5)
            # the GM command goes through the client's chat: read until the health moved and settled
            x, last = None, None
            for _ in range(10):
                x = await live(guid)
                if not x:
                    break
                v = float(x["hp_pct"])
                if v != hp and v == last:
                    break
                last = v
                await asyncio.sleep(0.4)
            if not x:      # gone: it despawns once it gives the credit, or the hit killed it
                u = (await hc.units(realm, w.character.guid, entry, float(st.get("radius", 60)))).get("units", [])
                dead = any(int(d["guid"]) == guid and not d["alive"] for d in u)
                hits.append({"max": mx, "current": cur, "damage": amt, "hp_pct": 0 if dead else None})
                if dead:
                    raise StepFail(f"creature {entry} died before its {pct:.0f} % health event (a kill, not the "
                                   "event)", {"entry": entry, "hits": hits})
                hp = 0
                break
            hp = float(x["hp_pct"])
            hits.append({"max": mx, "current": cur, "damage": amt, "hp_pct": hp, "in_combat": x.get("in_combat")})
        if hp <= pct and x and not x.get("in_combat"):
            await engage()      # under the threshold but out of combat: the health event waits for combat
        res = {"entry": entry, "pct": pct, "hits": hits, "hp_pct": hp}
        if hp > pct:
            raise StepFail(f"creature {entry} still at {hp:.0f} % health after {len(hits)} hits", res)
        await asyncio.sleep(float(st.get("wait", 2)))
        return res

    async def _boss(self, ctx: dict, actor: str, st: dict) -> dict:
        """A real boss fight, alone in god mode: walk up to the live boss (`entry`), pull it with an auto attack,
        watch what it casts for `observe` s, bring its health down through `phases` (percent) with `phase_wait` s at
        each, kill it, then look at the encounter state and the corpse. Every problem found is listed, not only the
        first: the step fails when there is one. `allow` names problems that are right for this boss (codes: no_casts,
        no_start, no_done, no_loot, loot_flood, low_level, evaded, survived, player_died); `loot` false: nothing to loot; `encounter` false: the
        instance keeps no state; `chest`: the loot is in this game object (entry), not on the corpse; `before`: GM commands before the pull; `force`: make it attackable without its trash event; `on_boss`: GM commands on it before the pull (its faction, an aura to lift); `clear`: entries to kill before the pull; `ready`: seconds its own event may take until it can be attacked (at least `ready_min`), with the `clear` waves killed as they come and `rivals` once they fight (the kings who come before it); `adds`: entries killed as they come during the fight, the boss may be out of sight until then; `finish`: entries to kill when it won't die; `split`: adds it splits into over and over, killed before it until the fight is recorded as done, `heal`: those of them to heal instead;
        `min_level`: the lowest right level on this difficulty."""
        hc, realm = self.fs.headless, ctx["realm"]
        entry, w = int(st["entry"]), self._world(ctx)
        radius = float(st.get("radius", 80))
        map_id = w.position["map"]
        ev0 = ctx["ev0"]        # from the start of the run: a boss may attack on sight, before this step
        chat0 = w.event_count
        casts0 = dict(w.unit_casts)
        problems: dict[str, str] = {}
        cleared: dict[str, int] = {}

        async def live(guid=None):
            u = (await hc.units(realm, w.character.guid, entry, radius)).get("units", [])
            u = [x for x in u if guid is None or int(x["guid"]) == guid]
            return next((x for x in u if x["alive"]), u[0] if u else None)

        def casts() -> dict:
            return {k: n - casts0.get(k, 0) for k, n in w.unit_casts.items() if n > casts0.get(k, 0)}

        def states() -> list[int]:
            return [int(e.get("state", -1)) for e in self.store.events(realm, since=ev0, types=["encounter"], limit=200)
                    if int(e.get("map", -1)) == map_id]

        async def gm(cmd: str, target: int = 0, wait: float | None = None):
            return (await hc.gm(realm, actor, cmd, target, ctx["char"], wait))["output"]

        async def pull(x) -> bool:
            for _ in range(int(st.get("pull_tries", 3))):
                px, py, pz = x["pos"]
                await gm(f"go xyz {px + 2:.1f} {py:.1f} {pz + 0.5:.1f} {map_id}", 0, 1.5)
                try:
                    await hc.attack(ctx["sid"], actor, None, entry, approach=True)
                except ClientError as e:
                    problems["pull"] = str(e)
                for _ in range(10):
                    await asyncio.sleep(0.5)
                    x = await live(int(x["guid"])) or x
                    if x["in_combat"]:
                        problems.pop("pull", None)
                        return True
            return False

        async def slay(entries, once: set | None = None, fighting: bool = False) -> dict:
            """Kill every live creature of these entries around, one after the other. `once`: those already struck,
            left alone after (they yield instead of dying)."""
            n: dict[str, int] = {}
            for e in entries:
                for _ in range(40):
                    u = (await hc.units(realm, w.character.guid, int(e), radius)).get("units", [])
                    t = next((c for c in u if c["alive"] and (once is None or c["guid"] not in once)
                              and (c["in_combat"] or not fighting)), None)
                    if not t:
                        break
                    if once is not None:
                        once.add(t["guid"])
                    await gm("die", int(t["guid"]), 0.7)
                    n[str(e)] = n.get(str(e), 0) + 1
            return n

        for cmd in st.get("before", []):    # GM commands first: earlier bosses done (`instance setbossstate`)
            await gm(cmd)
        if st.get("before"):
            await asyncio.sleep(float(st.get("before_wait", 5)))
            # the states those commands set are not this fight's
            ev0 = max([ev0, *(int(e.get("id", 0)) for e in self.store.events(realm, since=ev0, types=["encounter"], limit=200))])
        if st.get("clear"):         # the boss waits for these to die (Rattlegore's Boneweavers)
            await gm("cheat god on")
            cleared = await slay(st["clear"])
            await asyncio.sleep(float(st.get("clear_wait", 8)))
        if st.get("ready"):         # its event runs first: kill the waves (`clear`) until it can be attacked
            t0, struck = time.monotonic(), set()
            while time.monotonic() - t0 < float(st["ready"]):
                x = await live()
                if x and x["alive"]:
                    if x["in_combat"]:
                        break
                    m = re.search(r"Unit Flags:\s*(\d+)", " ".join(await gm("npc info", int(x["guid"]), 0.6)))
                    if m and not int(m.group(1)) & 0x02000102 and time.monotonic() - t0 >= float(st.get("ready_min", 0)):
                        break
                killed = {**await slay(st.get("clear", []), struck), **await slay(st.get("rivals", []), struck, True)}
                for k, n in killed.items():
                    cleared[k] = cleared.get(k, 0) + n
                await asyncio.sleep(1)
        x = await live()
        if not x or not x["alive"]:
            raise StepFail(f"boss {entry} is not there alive within {radius:.0f} yards"
                           + (" (dead)" if x else await self._phase_hint(ctx, realm, st)))
        guid, name = int(x["guid"]), x["name"]
        await gm("gm off")
        await gm("cheat god on")
        p = self.fs.feeds[realm].players_by_name.get(ctx["char"].lower()) or {}
        if p.get("life") not in (None, "alive"):
            raise StepError(f"{ctx['char']} is {p.get('life')}: it can't fight")
        timeline = []
        out = {"entry": entry, "name": name, "timeline": timeline}
        if cleared:
            out["cleared"] = cleared
        # its level and health on this difficulty (a heroic boss with its normal level: no stats for the difficulty)
        info = " ".join(await gm("npc info", guid, 0.6))
        lv, hp = re.search(r"Level:\s*(\d+)", info), re.search(r"\(max\):\s*(\d+)", info)
        out["level"], out["max_health"] = int(lv.group(1)) if lv else None, int(hp.group(1)) if hp else None
        if st.get("min_level") and (out["level"] or 0) < int(st["min_level"]):
            problems["low_level"] = f"level {out['level']}, expected at least {st['min_level']}"
        try:
            if st.get("force"):         # skip the trash event that makes it attackable: lift the flags that forbid it
                m = re.search(r"Unit Flags:\s*(\d+)", info)
                if m:       # not attackable 0x2, immune to players 0x100, pacified 0x20000 (Immerseus never fights back), not selectable 0x2000000
                    out["forced_flags"] = int(m.group(1))
                    await gm(f"debug setvalue 61 {int(m.group(1)) & ~0x02020102}", guid, 0.5)
            for cmd in st.get("on_boss", []):       # GM commands with the boss selected
                await gm(cmd, guid, 0.5)
            if not await pull(x):
                out["npc_info"] = (await gm("npc info", guid, 0.6))[:12]      # its flags say why
                raise StepFail(f"{name} ({entry}) can't be pulled: never in combat after "
                               f"{st.get('pull_tries', 3)} attacks ({', '.join(hc.attack_events(ctx['sid'])) or 'no swing error'}"
                               + (f"; {problems['pull']}" if "pull" in problems else "") + ")", out)
            gone, last_hp = False, x["hp_pct"]
            stages = [(None, float(st.get("observe", 30)))] + [
                (float(p), float(st.get("phase_wait", 12))) for p in st.get("phases", [70, 45, 20])]
            for pct, secs in stages:
                if pct is not None:
                    o = await gm("npc info", guid, 0.6)
                    m = next((re.search(r"\(max\):\s*(\d+).*\(current\):\s*(\d+)", l) for l in o if "(max)" in l), None)
                    if m:
                        amt = int(m.group(2)) - int(int(m.group(1)) * pct / 100)
                        if amt > 0:
                            await gm(f"damage {amt}", guid, 0.5)
                before = casts()
                t0 = time.monotonic()
                idle = 0
                while time.monotonic() - t0 < secs:
                    await asyncio.sleep(1)
                    x = await live(guid)
                    me = self.fs.feeds[realm].players_by_name.get(ctx["char"].lower()) or {}
                    if me.get("life") not in (None, "alive") and "player_died" not in problems:
                        # god mode does not stop an instant kill or a fall: the boss then resets or despawns
                        problems["player_died"] = f"{ctx['char']} is {me['life']} at {x['hp_pct'] if x else 0}% boss health"
                    if st.get("adds"):      # they fall as they come; the boss may be out of sight until then (Barim's Repentance)
                        for e, k in (await slay(st["adds"])).items():
                            out.setdefault("adds", {})[e] = out.get("adds", {}).get(e, 0) + k
                        if not x:
                            continue
                    if not x or not x["alive"]:
                        gone = True
                        if 3 not in states():
                            out["gone_at"] = {"boss": bool(x), "player": me.get("life"),
                                              "seconds": round(time.monotonic() - t0, 1), "last_hp_pct": last_hp}
                        break
                    last_hp = x["hp_pct"]
                    # out of combat for 3 s on end: it evaded (a moment out of combat between phases is normal)
                    idle = 0 if x["in_combat"] else idle + 1
                    if idle == 3:
                        problems["evaded"] = f"left combat at {x['hp_pct']}% health"
                        await pull(x)
                new = {k: n - before.get(k, 0) for k, n in casts().items() if n > before.get(k, 0)}
                timeline.append({"at_pct": pct if pct is not None else 100, "hp_pct": x["hp_pct"] if x else None,
                                 "in_combat": bool(x and x["in_combat"]),
                                 "casts": {f"{e}:{s}": n for (e, s), n in sorted(new.items())}})
                if gone:
                    break
            st_fight = states()
            if 1 not in st_fight and st.get("encounter", True):
                problems["no_start"] = f"the instance never recorded the fight as started (states {st_fight})"
            if not gone:
                for _ in range(int(st.get("kill_tries", 3))):
                    await gm("die", guid, 1.5)
                    x = await live(guid)
                    if not x or not x["alive"]:
                        break
                else:
                    if st.get("finish"):    # it only dies with these (Chillheart's phylactery)
                        out["finished"] = await slay(st["finish"])
                    if st.get("split"):     # it splits into these again and again (Immerseus): they go first, then it
                        n, t0, full, healed = {}, time.monotonic(), {}, set()
                        while 3 not in states() and time.monotonic() - t0 < float(st.get("split_wait", 600)):
                            for e in [*st["split"], entry]:
                                u = (await hc.units(realm, w.character.guid, int(e), radius)).get("units", [])
                                t = next((c for c in u if c["alive"] and c["guid"] not in healed), None)
                                if t:
                                    if e in st.get("heal", []):     # these count when healed to full, not when killed
                                        if e not in full:
                                            m = re.search(r"\(max\):\s*(\d+)", " ".join(await gm("npc info", int(t["guid"]), 0.5)))
                                            if not m:
                                                raise StepFail(f"no health in npc info of {e}", out)
                                            full[e] = int(m.group(1))
                                        await gm(f"debug setvalue 33 {full[e]}", int(t["guid"]), 0.2)      # its health field
                                        healed.add(t["guid"])
                                    else:
                                        await gm("die", int(t["guid"]), 0.2)
                                    n[str(e)] = n.get(str(e), 0) + 1
                                    break
                            else:
                                await asyncio.sleep(1)
                        out["finished"], out["split_s"] = n, round(time.monotonic() - t0, 1)
                    # a scripted end (Wise Mari kneels, talks, and dies ~11 s later; others turn friendly)
                    t0 = time.monotonic()
                    while x and x["alive"] and time.monotonic() - t0 < float(st.get("death_wait", 30)):
                        await asyncio.sleep(1)
                        x = await live(guid)
                    out["scripted_end_s"] = round(time.monotonic() - t0, 1)
                    if x and x["alive"]:
                        problems["survived"] = f"alive at {x['hp_pct']}% after {st.get('kill_tries', 3)} kills"
            await asyncio.sleep(float(st.get("after", 6)))
            st_all = states()
            out["states"] = st_all
            if st.get("encounter", True) and 3 not in st_all:
                problems["no_done"] = f"the encounter was not recorded as done (states {st_all})"
            x = await live(guid)
            out["corpse"] = bool(x)
            if st.get("chest"):
                from farsight_client import actions as _a
                got, seen = None, None
                for _ in range(int(st.get("chest_wait", 20))):      # some appear only after the closing words
                    ob = (await hc.units(realm, w.character.guid, int(st["chest"]), 200, objects=True)).get("objects")
                    if ob is None:
                        raise StepFail("this worldserver's mod-farsight can't list game objects", out)
                    seen = next((o for o in ob if o["spawned"]), ob[0] if ob else None)
                    if seen and seen["spawned"]:
                        break
                    await asyncio.sleep(1)
                if seen and seen["spawned"]:
                    px, py, pz = seen["pos"]
                    if (self.fs.feeds[realm].players_by_name.get(ctx["char"].lower()) or {}).get("life") not in (None, "alive"):
                        await gm("revive", w.character.guid, 2)
                    await gm(f"go xyz {px:.1f} {py:.1f} {pz + 0.5:.1f} {map_id}", 0, 1.5)
                    got = await _a.loot(w, int(seen["guid"]))
                    now = (await hc.units(realm, w.character.guid, int(st["chest"]), 200, objects=True)).get("objects") or []
                    seen["dist_opened"] = next((o["dist"] for o in now if o["guid"] == seen["guid"]), None)
                    p = self.fs.feeds[realm].players_by_name.get(ctx["char"].lower()) or {}
                    seen["player"] = {k: p.get(k) for k in ("life", "pos", "map")}
                out["chest"] = seen
                out["loot"] = {k: got[k] for k in ("items", "gold", "currencies")} if got else None
                if not got or not got["items"]:
                    problems["no_loot"] = (f"no chest {st['chest']} within 200 yards" if not seen
                                           else f"the chest {st['chest']} stayed hidden" if not seen["spawned"]
                                           else "the chest did not open" + ("" if (self.fs.feeds[realm].players_by_name.get(
                                               ctx["char"].lower()) or {}).get("life") in (None, "alive") else f" ({ctx['char']} is dead)")
                                           if not got else "the chest is empty")
                elif not seen["name"]:
                    problems["no_name"] = f"the chest {st['chest']} has no name"
            elif st.get("loot", True):
                got = None
                if x and not x["alive"]:
                    from farsight_client import actions as _a
                    # 2nd and 3rd try beside it: a flying boss may still have been falling, or its corpse lies on the way out (Ji-Kun)
                    for off in (0, 7, 12):
                        if (self.fs.feeds[realm].players_by_name.get(ctx["char"].lower()) or {}).get("life") not in (None, "alive"):
                            await gm("revive", w.character.guid, 2)
                        px, py, pz = x["pos"]
                        await gm(f"go xyz {px + off:.1f} {py:.1f} {pz + 0.5:.1f} {map_id}", 0, 1.5)
                        got = await _a.loot(w, guid)
                        x = await live(guid) or x
                        out["corpse_at"] = {"pos": x["pos"], "dist": x["dist"], "beside": off, "player": (self.fs.feeds[realm].players_by_name.get(
                            ctx["char"].lower()) or {}).get("life")}
                        if got:
                            break
                out["loot"] = {k: got[k] for k in ("items", "gold", "currencies")} if got else None
                if not got or not got["items"]:
                    problems["no_loot"] = ("no corpse to loot" if not x else "the corpse has no loot window" if not got
                                           else "the corpse has no items")
                elif len(got["items"]) > int(st.get("max_items", 8)):
                    problems["loot_flood"] = f"{len(got['items'])} items on the corpse (at most {st.get('max_items', 8)})"
        finally:
            # god mode stays on: adds still attack, and a dead character's next attacks are ignored in silence.
            # The scenario turns it off once it is out (tools/bossgen.py)
            try:
                await gm("combatstop")
            except Exception:  # noqa: BLE001
                pass
            all_casts = casts()
            out["casts"] = [{"entry": e, "spell": s, "count": n} for (e, s), n in sorted(all_casts.items())]
            lines = [e.data for e in w.events_since(chat0) if e.kind == "chat"]
            out["said"] = [str(d.get("text", ""))[:120] for d in lines
                           if (int(d.get("sender_full_guid", 0)) >> 32) & 0xFFFFF == entry][:12]
        own = sorted({s for (e, s) in all_casts if e == entry})
        out["own_spells"] = own
        if not own:
            problems["no_casts"] = "it cast nothing in the whole fight"
        bad = {k: v for k, v in problems.items() if k not in st.get("allow", [])}
        out["problems"] = problems
        if bad:
            raise StepFail(f"{name} ({entry}): " + "; ".join(f"{k}: {v}" for k, v in bad.items()), out)
        return out

    def _quest_state(self, ctx: dict, qid: int) -> int | None:
        p = self.fs.feeds[ctx["realm"]].players_by_name.get(ctx["char"].lower())
        for qq in (p or {}).get("quests", []):
            if qq[0] == qid:
                return qq[1]
        return None

    async def _offer_wait(self, ctx: dict, actor: str, st: dict, res: dict) -> dict:
        """A scripted quest giver that offers the quest itself after a scene (Doc Zapnozzle 36608: the static spawn
        is an invisible spawner, a private copy revives the player and pushes the quest window): until the quest is
        in the log (accept) or has left it (complete), keep trying at every live creature of the NPC's entry near
        the character, private copies included, for up to `offer_wait` seconds."""
        hc, qid = self.fs.headless, int(st["quest"])
        act = str(st.get("action", "accept"))
        # accepted: the quest is in the log; handed in: it has left the log
        done = (lambda: self._quest_state(ctx, qid) is not None) if act == "accept" else \
               (lambda: self._quest_state(ctx, qid) is None)
        await asyncio.sleep(1.5)
        if done():
            return res
        w = self._world(ctx)
        sess = hc._acting(ctx["sid"])
        t0, tries = time.monotonic(), 0
        while time.monotonic() - t0 < min(float(st["offer_wait"]), 600):
            u = await hc.units(ctx["realm"], w.character.guid, int(st["entry"]), 40)
            for x in [x for x in u.get("units", []) if x["alive"]]:
                sess["npc"] = int(x["guid"])
                tries += 1
                try:
                    res = await hc.quest(ctx["sid"], actor, act, qid, int(st.get("reward", 0)))
                except ClientError:
                    continue
                await asyncio.sleep(1.5)
                if done():
                    return {**res, "offer_wait_s": round(time.monotonic() - t0, 1), "tries": tries}
            await asyncio.sleep(3)
        return {**res, "offer_wait_s": round(time.monotonic() - t0, 1), "tries": tries, "ok": False,
                "result": "never_offered"}

    def _nearest_live(self, ctx: dict, entry: int, max_dist: float) -> dict:
        """The nearest living creature of an entry around the test character, from the live feed."""
        f = self.fs.feeds[ctx["realm"]]
        w = self._world(ctx)
        p = w.position
        best, bd = None, max_dist
        for c in (f.snapshot or {}).get("creatures", []):
            if c.get("entry") != entry or not c.get("alive") or c.get("map") != p.get("map") or not c.get("spawn"):
                continue
            d = math.dist(c["pos"][:3], (p["x"], p["y"], p["z"]))
            if d <= bd:
                best, bd = c, d
        if not best:
            raise StepFail(f"no living creature {entry} within {max_dist:.0f} yards in the live feed")
        return best

    async def _vehicle(self, ctx: dict, actor: str, st: dict) -> dict:
        """Vehicle steps (after boarding with spellclick or a script): action "wait" (until the character controls
        a vehicle, `timeout`), "drive" to x, y, z, "cast" the spell on action bar `slot` 1-8 (creature_template
        spell1-8 of the vehicle) at a target spawn/entry or none, "exit"."""
        hc = self.fs.headless
        act = st.get("action", "wait")
        if act == "wait":
            t0 = time.monotonic()
            while time.monotonic() - t0 < float(st.get("timeout", 15)):
                v = await hc.vehicle_info(ctx["sid"])
                if v.get("vehicle"):
                    return v
                await asyncio.sleep(0.5)
            raise StepFail(f"no vehicle within {float(st.get('timeout', 15)):.0f} s (the character controls none)")
        if act == "drive":
            return await hc.drive(ctx["sid"], actor, float(st["x"]), float(st["y"]), float(st["z"]),
                                  float(st.get("speed", 7.0)))
        if act == "exit":
            return await hc.vehicle_exit(ctx["sid"], actor)
        if act == "cast":
            v = await hc.vehicle_info(ctx["sid"])
            if not v.get("vehicle"):
                raise StepFail("vehicle cast: the character controls no vehicle")
            slot = int(st.get("slot", 1))
            spell = int(st.get("spell") or (v.get("spells") or [0] * 8)[slot - 1])
            if not spell:
                raise StepFail(f"vehicle {v.get('entry')} has no spell in slot {slot}")
            res = await hc.cast(ctx["sid"], actor, spell, st.get("spawn"), False, face=False,
                                wait=float(st.get("cast_wait", 4)))
            if not res.get("ok") and not st.get("allow_fail"):
                raise StepFail(f"vehicle spell {spell} (slot {slot}): {res.get('result')}", res)
            return {**res, "vehicle": v.get("entry"), "slot": slot}
        raise StepError(f"vehicle: unknown action {act!r}")

    async def _follow(self, ctx: dict, actor: str, st: dict) -> dict:
        """Escort: stay with a moving NPC (entry) until the quest reaches a status (`until`, default complete) or
        `timeout` (default 600 s). Each tick the character is put back next to the NPC when it is further than
        `dist` yards (GM teleport, as a player keeping up), and with `defend` (default true) creatures hostile to
        the character that are in combat within 20 yards of the NPC are killed (.die), as a player would fight
        off the ambushes. Fails when the NPC is gone (dead, despawned) before the quest is done."""
        hc, realm = self.fs.headless, ctx["realm"]
        entry = int(st["entry"])
        until = st.get("until") or {"id": int(st["quest"]), "status": "complete"}
        timeout = max(10.0, min(float(st.get("timeout", 600)), 1800))
        dist = float(st.get("dist", 6))
        defend = st.get("defend", True)
        if not hasattr(self, "_hostility"):
            from .hostility import Hostility
            self._hostility = Hostility(self.cfg.dbc_dir)
        w = self._world(ctx)
        race = w.character.race if hasattr(w.character, "race") else None
        if race is None:
            rows = await asyncio.to_thread(self.fs.names.query, self.cfg.realms[realm].characters_db,
                                           "SELECT race FROM characters WHERE name = %s", (ctx["char"],))
            race = int(rows[0]["race"]) if rows else 1
        factions: dict[int, int] = {}
        t0 = time.monotonic()
        stats = {"ticks": 0, "teleports": 0, "killed": [], "lost_s": 0.0}
        lead = st.get("lead")   # a follower quest: the NPC follows the character, who walks to `lead` {x, y, z}
        if lead:
            stats["walked"] = 0.0
        escort_guid, lost_since = None, None
        while True:
            try:
                res = (await self._check(ctx, {"quest": until}))["quest"]
                return {"matched": True, "seconds": round(time.monotonic() - t0, 1), "quest": res, **stats}
            except StepFail as e:
                last = e
            if time.monotonic() - t0 >= timeout:
                try:   # what is around the NPC now, for the failure report
                    w = self._world(ctx)
                    u = (await hc.units(realm, w.character.guid, None, 100)).get("units", [])
                    e = next((x for x in u if x["entry"] == entry), None)
                    if e:
                        stats["around_npc"] = [
                            {"entry": x["entry"], "name": x["name"], "alive": x["alive"], "in_combat": x["in_combat"],
                             "yd": round(math.dist(x["pos"][:2], e["pos"][:2]), 1)}
                            for x in u if x is not e and math.dist(x["pos"][:2], e["pos"][:2]) <= 60][:15]
                    else:
                        stats["around_npc"] = "the NPC is not in sight"
                except Exception:  # noqa: BLE001
                    pass
                raise StepFail(f"escort: after {timeout:.0f} s: {last}", stats)
            stats["ticks"] += 1
            w = self._world(ctx)
            u = (await hc.units(realm, w.character.guid, None, 100)).get("units", [])
            esc = [x for x in u if x["entry"] == entry and x["alive"]]
            if escort_guid:
                esc = [x for x in esc if int(x["guid"]) == escort_guid] or esc
            if not esc:
                lost_since = lost_since or time.monotonic()
                if time.monotonic() - lost_since > float(st.get("lost_timeout", 20)):
                    raise StepFail(f"escort: NPC {entry} is gone (dead, despawned or out of phase) for "
                                   f"{time.monotonic() - lost_since:.0f} s; {last}", stats)
                await asyncio.sleep(1.5)
                continue
            if lost_since:
                stats["lost_s"] += time.monotonic() - lost_since
                lost_since = None
            e = esc[0]
            escort_guid = int(e["guid"])
            x, y, z = e["pos"]
            if lead:
                # walk on (navmesh path, up to 40 yards a leg) while the follower keeps up; wait for it otherwise
                p = w.position
                left = math.dist((p["x"], p["y"], p["z"]), (lead["x"], lead["y"], lead["z"]))
                if e["dist"] <= 15 and left > 3:
                    f = min(1.0, 40.0 / left)
                    tx, ty, tz = (p["x"] + (lead["x"] - p["x"]) * f, p["y"] + (lead["y"] - p["y"]) * f,
                                  p["z"] + (lead["z"] - p["z"]) * f)
                    try:
                        r = await hc.move(ctx["sid"], actor, tx, ty, tz if f >= 1.0 else p["z"], True)
                    except ClientError:
                        r = await hc.move(ctx["sid"], actor, tx, ty, tz, False)
                    stats["walked"] = round(stats["walked"] + r.get("yards", 0), 1)
            elif e["dist"] > dist:
                await hc.gm(realm, actor, f"go xyz {x - 2:.1f} {y:.1f} {z + 0.5:.1f} {w.position['map']}", 0,
                            ctx["char"], 0.5)
                stats["teleports"] += 1
            if defend:
                for m in u:
                    if not m["alive"] or m["entry"] == entry:
                        continue
                    near_npc = ((m["pos"][0] - x) ** 2 + (m["pos"][1] - y) ** 2) ** 0.5
                    # attackers in combat within 20 yards, or any hostile within 10 (summoned waves that the
                    # server doesn't flag in combat yet)
                    if near_npc > 20 or (not m["in_combat"] and near_npc > 10):
                        continue
                    if m["entry"] not in factions:
                        rows = await asyncio.to_thread(self.fs.names.query, self.cfg.realms[realm].world_db,
                                                       "SELECT faction_A, faction_H FROM creature_template WHERE entry = %s",
                                                       (m["entry"],))
                        factions[m["entry"]] = int(rows[0]["faction_A"]) if rows else 0
                    if factions[m["entry"]] and self._hostility.creature_vs_race(factions[m["entry"]], race):
                        await hc.gm(realm, actor, "die", int(m["guid"]), ctx["char"], 0.3)
                        stats["killed"].append(m["entry"])
                    else:
                        seen = stats.setdefault("not_hostile", {})
                        seen[str(m["entry"])] = {"faction": factions[m["entry"]], "in_combat": m["in_combat"],
                                                 "yd": round(near_npc, 1)}
            await asyncio.sleep(1.5)

    async def _wait(self, ctx: dict, st: dict) -> dict:
        realm = ctx["realm"]
        f = self.fs.feeds[realm]
        timeout = max(0.0, min(float(st.get("timeout", 30)), 600))
        if "aura" in st or "quest" in st:
            # poll until the aura (or the quest status, e.g. a scripted event completing it) is there
            t0 = time.monotonic()
            last = None
            while True:
                try:
                    if "quest" in st:
                        res = (await self._check(ctx, {"quest": st["quest"]}))["quest"]
                        return {"matched": True, "waited_s": round(time.monotonic() - t0, 1), "quest": res}
                    res = self._aura(ctx, st["aura"])
                    return {"matched": True, "waited_s": round(time.monotonic() - t0, 1), "aura": res}
                except StepFail as e:
                    last = e
                if time.monotonic() - t0 >= timeout:
                    raise StepFail(f"after {timeout:.0f} s: {last}", getattr(last, "result", None))
                await asyncio.sleep(0.25)
        if "state" in st:
            cond = {k: v for k, v in st["state"].items() if k in STATE_KEYS}
            char = st.get("char") or ctx["char"]
            p = f.players_by_name.get(char.lower())
            if state_matches(p, cond):
                return {"matched": True, "waited_s": 0}
            w = Waiter(realm, "state", cond, char=char)
        else:
            flt = dict(st.get("event") or {})
            if "type" not in flt:
                raise StepError("wait needs event: {type: ...} or state: {...}")
            flt.setdefault("char", ctx["char"]) if st.get("mine", True) else None
            w = Waiter(realm, "event", flt)
        t0 = time.monotonic()
        self.fs.hub.add(w)
        try:
            res = await asyncio.wait_for(w.future, timeout)
        except asyncio.TimeoutError:
            raise StepFail(f"nothing matched within {timeout:.0f} s") from None
        finally:
            self.fs.hub.remove(w)
        out = {"matched": True, "waited_s": round(time.monotonic() - t0, 1)}
        if "event" in res:
            out["event"] = {k: v for k, v in res["event"].items() if k not in ("realm",)}
        return out

    async def _check(self, ctx: dict, st: dict) -> dict:
        realm = ctx["realm"]
        char = st.get("char") or ctx["char"]
        f = self.fs.feeds[realm]
        p = f.players_by_name.get(char.lower())
        out = {}
        if "player" in st:
            cond = {k: v for k, v in st["player"].items() if k in STATE_KEYS}
            if not state_matches(p, cond):
                raise StepFail(f"{char} does not match {cond} (feed: level {p and p.get('level')}, "
                               f"life {p and p.get('life')}, map {p and p.get('map')})")
            out["player"] = "ok"
        if "aura" in st:
            out["aura"] = self._aura(ctx, st["aura"])
        if "knows" in st:
            w = self._world(ctx)
            known = getattr(w, "known_spells", set())
            missing = [int(i) for i in st["knows"] if int(i) not in known]
            if missing:
                raise StepFail(f"{ctx['char']} doesn't know spell(s) {missing} ({len(known)} known)")
            out["knows"] = "ok"
        if "quest" in st:
            q = st["quest"]
            qid, want = int(q["id"]), q.get("status", "incomplete")
            wants = [str(x) for x in want] if isinstance(want, list) else [str(want)]
            status = "none"
            for attempt in range(4):
                # the live feed refreshes every ~1-2 s: a quest accepted a moment ago may not be in it yet
                p = f.players_by_name.get(char.lower())
                status = "none"
                for qq in (p or {}).get("quests", []):
                    if qq[0] == qid:
                        status = QUEST_STATUS.get(qq[1], str(qq[1]))
                if status in wants or "rewarded" in wants or attempt == 3:
                    break
                await asyncio.sleep(1)
            live = None
            if status == "none" and p and p.get("guid"):
                # mod-farsight /v1/player knows the live reward state: no save, no DB delay
                live = await self.fs.headless.player_info(realm, int(p["guid"]), [qid])
                if live is not None:
                    lq = next((x for x in live.get("quests", []) if int(x["id"]) == qid), None)
                    status = "rewarded" if lq and lq.get("rewarded") else "none"
            for attempt in range(40 if status == "none" and live is None else 0):
                # rewarded quests leave the live feed and reach the DB only when the character is saved:
                # without a save the check read an older row (or none, on a freshly restored character).
                # A character's own .save is skipped within 20 s of its last save, so save from the console
                if attempt == 1 and "rewarded" in wants:
                    await asyncio.to_thread(self.fs.commands.run, ctx["actor"], realm, "saveall", True, "test")
                if attempt:
                    await asyncio.sleep(0.5)
                rows = await asyncio.to_thread(
                    self.fs.armory.q, self.cfg.realms[realm].characters_db,
                    "SELECT 1 FROM character_queststatus_rewarded r JOIN characters c ON c.guid = r.guid "
                    "WHERE c.name = %s AND r.quest = %s", (char, qid))
                status = "rewarded" if rows else "none"
                if rows or "rewarded" not in wants:
                    break
            if status == "rewarded" and not q.get("before") and qid in ctx.get("rewarded_at_start", set()) \
                    and qid not in ctx.get("turned_in", set()):
                # the row was there before the test began (#19): this run didn't turn the quest in
                # ("before": true when that is what the check is about, as in charsave-roundtrip)
                status = "rewarded before the test"
            out["quest"] = {"id": qid, "status": status}
            if status not in wants:
                raise StepFail(f"quest {qid} is {status}, expected {' or '.join(wants)}")
        if "group" in st:
            want = st["group"]
            g = self.group_of(realm, char)
            names = [m["name"].lower() for m in g["members"]]
            out["group"] = g
            if "in_group" in want and bool(want["in_group"]) != g["in_group"]:
                raise StepFail(f"{char} is {'' if g['in_group'] else 'not '}in a group")
            if "size" in want and len(names) != int(want["size"]):
                raise StepFail(f"group has {len(names)} members, expected {want['size']}: {names}")
            if "size_at_least" in want and len(names) < int(want["size_at_least"]):
                raise StepFail(f"group has {len(names)} members, expected at least {want['size_at_least']}")
            if "map" in want:
                away = [m["name"] for m in g["members"] if m.get("map") != int(want["map"])]
                if away:
                    raise StepFail(f"not on map {want['map']}: {away}")
            missing = [n for n in want.get("members", []) if n.lower() not in names]
            if missing:
                raise StepFail(f"not in the group: {missing} (members: {names})")
        if "item" in st:
            it = st["item"]
            want_n = int(it.get("at_least", 1))
            n = 0
            pl = f.players_by_name.get(char.lower())
            live = await self.fs.headless.player_info(realm, int(pl["guid"])) if pl and pl.get("guid") else None
            if live is not None:
                n = sum(int(b["count"]) for b in live.get("bags", []) + live.get("equipment", [])
                        if int(b["item"]) == int(it["id"]))
            for attempt in range(0 if live is not None else 40):
                # bags are read as last saved: save from the console (a character's own .save is skipped
                # within 20 s of its last save), then give the save a moment to reach the DB
                if attempt == 1:
                    await asyncio.to_thread(self.fs.commands.run, ctx["actor"], realm, "saveall", True, "test")
                if attempt:
                    await asyncio.sleep(0.5)
                rows = await asyncio.to_thread(
                    self.fs.armory.q, self.cfg.realms[realm].characters_db,
                    "SELECT COALESCE(SUM(ii.count),0) AS n FROM character_inventory ci JOIN item_instance ii ON ii.guid = ci.item "
                    "JOIN characters c ON c.guid = ci.guid WHERE c.name = %s AND ii.itemEntry = %s", (char, int(it["id"])))
                n = int(rows[0]["n"]) if rows else 0
                if n >= want_n:
                    break
            out["item"] = {"id": int(it["id"]), "count": n, "note": "live (bags and equipment)" if live is not None
                           else "as last saved"}
            if n < int(it.get("at_least", 1)):
                raise StepFail(f"{char} has {n} of item {it['id']} ({out['item']['note']}), expected at least {it.get('at_least', 1)}")
        if "equipped" in st:
            # {"slot": 16, "item": 90527}: live from mod-farsight /v1/player (#13); item 0 = the slot is empty
            eq = st["equipped"]
            pl = f.players_by_name.get(char.lower())
            live = await self.fs.headless.player_info(realm, int(pl["guid"])) if pl and pl.get("guid") else None
            if live is None:
                raise StepError("check equipped needs the character online and mod-farsight's /v1/player")
            have = next((int(x["item"]) for x in live.get("equipment", []) if int(x["slot"]) == int(eq["slot"])), 0)
            out["equipped"] = {"slot": int(eq["slot"]), "item": have}
            if have != int(eq.get("item", 0)):
                raise StepFail(f"{char}'s equipment slot {eq['slot']} has item {have or 'none'}, expected {eq.get('item', 0) or 'none'}")
        if "event" in st:
            flt = dict(st["event"])
            flt.setdefault("char", char)
            if flt.get("char") == "*":      # world events (encounter, boss) have no character
                flt.pop("char")
            since = ctx.get("ev0", 0)
            evs = [e for e in self.store.events(realm, since=since, limit=5000) if event_matches(e, flt)]
            out["events"] = len(evs)
            if not evs:
                raise StepFail(f"no event matching {flt} during the run")
        if "combat" in st:
            c = st["combat"]
            summ = ctx.get("combat_summary")
            if not summ or not summ.get("characters"):
                raise StepError("check combat needs a stopped combat log capture (combatlog on, then off) first")
            who = next((a for a in summ["characters"] if a["name"].lower() == char.lower()), summ["characters"][0])
            got = {"damage_done": who["damage_done"], "healing_done": who["healing_done"], "dps": who["dps"],
                   "kills": sum(1 for k in summ.get("kills", []) if k.get("by") == who["name"]),
                   "spells": sorted({sp["spell"] for sp in who["spells"] if sp["hits"]}), "deaths": who["deaths"],
                   "missed": sorted({sp["spell"] for sp in who["spells"] if sp["misses"] and not sp["hits"]})}
            out["combat"] = got
            for k in ("damage_done", "healing_done", "dps"):
                if f"{k}_at_least" in c and (got[k] or 0) < float(c[f"{k}_at_least"]):
                    raise StepFail(f"{who['name']} {k} {got[k]}, expected at least {c[f'{k}_at_least']}")
            # a dodged/parried/resisted cast still went off and is in the combat log: it counts,
            # unless the check asks for hits ("hits_required": true)
            seen = set(got["spells"]) | (set() if c.get("hits_required") else set(got["missed"]))
            missing = [x for x in c.get("spells", []) if int(x) not in seen]
            if missing:
                raise StepFail(f"no hits in the combat log from spell(s) {missing}; seen {got['spells']}"
                               + (f", missed only {got['missed']}" if got["missed"] else ""))
            for sp_id, n in (c.get("periodic_at_least") or {}).items():
                ticks = sum(sp["periodic"] for sp in who["spells"] if sp["spell"] == int(sp_id))
                got.setdefault("periodic", {})[str(sp_id)] = ticks
                if ticks < int(n):
                    raise StepFail(f"spell {sp_id} ticked {ticks} times, expected at least {n}")
            if "kills_at_least" in c and got["kills"] < int(c["kills_at_least"]):
                raise StepFail(f"{who['name']} killed {got['kills']}, expected at least {c['kills_at_least']}")
            if "deaths" in c and got["deaths"] != int(c["deaths"]):
                raise StepFail(f"{who['name']} died {got['deaths']} times, expected {c['deaths']}")
        if not out:
            raise StepError("check needs player, knows, aura, quest, item, event or combat")
        return out

    # ------------------------------------------------------------------ build compare and coverage
    def latest_by_scenario(self, rev: str) -> dict[str, dict]:
        rows = self.store.q("SELECT scenario, status, id, rev, t_start FROM test_runs WHERE rev LIKE ? "
                            "AND status IN ('pass','fail','error') ORDER BY id", (rev + "%",))
        return {r["scenario"]: r for r in rows}

    def builds(self, limit: int = 30) -> list[dict]:
        return self.store.q(
            "SELECT rev, branch, MIN(t_start) AS first_t, MAX(t_start) AS last_t, COUNT(*) AS runs, "
            "SUM(status='pass') AS pass, SUM(status='fail') AS fail, SUM(status='error') AS error "
            "FROM test_runs WHERE rev IS NOT NULL GROUP BY rev ORDER BY last_t DESC LIMIT ?", (limit,))

    def compare(self, a: str, b: str) -> dict:
        A, B = self.latest_by_scenario(a), self.latest_by_scenario(b)
        if not A or not B:
            raise LookupError(f"no runs on build {a if not A else b!r}")
        ra, rb = next(iter(A.values()))["rev"], next(iter(B.values()))["rev"]
        changed, same, only_a, only_b = [], 0, [], []
        for name in sorted(set(A) | set(B)):
            if name not in B:
                only_a.append(name)
            elif name not in A:
                only_b.append(name)
            elif A[name]["status"] != B[name]["status"]:
                kind = ("fixed" if B[name]["status"] == "pass" else
                        "regressed" if A[name]["status"] == "pass" else "changed")
                changed.append({"scenario": name, "kind": kind, "a": A[name]["status"], "b": B[name]["status"],
                                "run_a": A[name]["id"], "run_b": B[name]["id"]})
            else:
                same += 1
        return {"a": ra, "b": rb, "changed": changed, "unchanged": same, "only_a": only_a, "only_b": only_b,
                "commits": self._commits(ra, rb)}

    def _commits(self, a: str, b: str) -> list[str] | dict:
        import subprocess
        src = self.cfg.runner_src_dir
        if not src:
            return {"error": "runner.src_dir not set"}
        try:
            p = subprocess.run(["git", "-C", src, "log", "--oneline", "--no-decorate", "-n", "200", f"{a}..{b}"],
                               capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired) as e:
            return {"error": str(e)}
        if p.returncode != 0:
            subprocess.run(["git", "-C", src, "fetch", "-q", "origin"], capture_output=True, timeout=60)
            p = subprocess.run(["git", "-C", src, "log", "--oneline", "--no-decorate", "-n", "200", f"{a}..{b}"],
                               capture_output=True, text=True, timeout=20)
            if p.returncode != 0:
                return {"error": p.stderr.strip()[:300]}
        return p.stdout.strip().splitlines()

    def coverage(self, kind: str | None = None) -> dict:
        sql = ("SELECT kind, ref, COUNT(*) AS runs, MAX(t) AS last_t, "
               "(SELECT c2.status FROM test_coverage c2 WHERE c2.kind=c.kind AND c2.ref=c.ref ORDER BY c2.t DESC LIMIT 1) AS last_status, "
               "(SELECT c2.rev FROM test_coverage c2 WHERE c2.kind=c.kind AND c2.ref=c.ref ORDER BY c2.t DESC LIMIT 1) AS last_rev, "
               "SUM(status='pass') AS passes FROM test_coverage c")
        args = []
        if kind:
            sql += " WHERE kind=?"
            args.append(kind)
        sql += " GROUP BY kind, ref ORDER BY kind, ref"
        rows = self.store.q(sql, args)
        by: dict[str, list] = {}
        for r in rows:
            by.setdefault(r["kind"], []).append(r)
        return {"kinds": {k: {"count": len(v), "passing": sum(1 for r in v if r["last_status"] == "pass"),
                              "items": v} for k, v in by.items()}}

    # ------------------------------------------------------------------ sweeps
    def sweep_scenarios(self, tags: list[str] | None = None) -> list[dict]:
        """The nightly scenarios (with one of tags, if given). Tags asked for explicitly also take generated
        scenarios, which are not nightly: --tag zone-12 runs every generated quest test of Elwynn Forest."""
        explicit = bool(tags)
        tags = tags if tags is not None else self.cfg.sweep_tags
        out = []
        for meta in self.scenarios():
            if "error" in meta or not (meta.get("nightly", True) or (explicit and meta.get("generated"))):
                continue
            if tags and not set(tags) & set(meta["tags"]):
                continue
            out.append(self.scenario(meta["name"]))
        return out

    async def sweep(self, actor: str, realm: str, baseline: str | None = None, tags: list[str] | None = None,
                    scheduled: bool = False, names: list[str] | None = None) -> dict:
        """Restore the baseline DEV snapshot (if any), wait for the realm, then run the scenarios one by one.
        On the sweep realm ([runner] sweep_realm), the baseline goes into its own characters DB instead, with a
        fresh copy of DEV's world DB, and DEV is left alone."""
        self._dev(realm)
        pre_notes: list[str] = []
        if realm == self.cfg.sweep_realm and realm != self.cfg.devtools_realm:
            free = self.fs.devtools.mem_available_mb()
            if free < self.cfg.sweep_min_free_mb and not self.fs.devtools.unit_active(self.cfg.realms[realm].unit):
                pre_notes.append(f"only {free} MB of RAM free (sweep realm needs {self.cfg.sweep_min_free_mb}): "
                                 f"swept on {self.cfg.devtools_realm} instead")
                realm = self.cfg.devtools_realm
        if names:
            # a hand-picked list (e.g. the tests a nightly report changed), nightly or generated
            known = set(self._names())
            missing = [n for n in names if n not in known]
            if missing:
                raise LookupError(f"no such scenario(s): {missing[:10]}")
            scenarios = [self.scenario(n) for n in dict.fromkeys(names)]
        else:
            scenarios = self.sweep_scenarios(tags)
        if not scenarios:
            raise LookupError("no scenarios to sweep")
        if self.lock.locked() and not scheduled:
            raise RuntimeError("a test is running; try again when it's done")
        plan = {"scenarios": [s["name"] for s in scenarios], "baseline": baseline or None, "tags": tags,
                "picked": bool(names)}
        sid = self.store.exec("INSERT INTO sweeps(realm,actor,t_start,status,plan,notes) VALUES(?,?,?,?,?,?)",
                              (realm, actor, now_ms(), "running", json.dumps(plan), json.dumps(pre_notes)))
        asyncio.create_task(self._sweep(sid, actor, realm, baseline, scenarios, pre_notes), name=f"sweep-{sid}")
        return {"sweep": sid, "realm": realm, "scenarios": [s["name"] for s in scenarios],
                "baseline": baseline or None, "notes": pre_notes}

    def _plan_set(self, sid: int, **kv) -> None:
        rows = self.store.q("SELECT plan FROM sweeps WHERE id=?", (sid,))
        if rows and rows[0].get("plan"):
            plan = json.loads(rows[0]["plan"])
            plan.update(kv)
            self.store.exec("UPDATE sweeps SET plan=? WHERE id=?", (json.dumps(plan), sid))

    async def sweep_run(self, sid: int, actor: str, realm: str, sc: dict, notes: list[str]) -> dict:
        """Run one test of sweep sid. When it errors because the realm was down or restarting (a deploy, a
        rebuild), wait for the realm and run it again (twice at most). Updates the sweep's live summary."""
        run = await self.start(f"sweep:{actor}", realm, sc, sweep=sid, wait=True)
        for _ in range(2):
            why = realm_trouble(run)
            if not why:
                break
            notes.append(f"{sc['name']}: {why}; waited for the realm and ran it again")
            self.store.exec("UPDATE sweeps SET notes=? WHERE id=?", (json.dumps(notes), sid))
            if not await self._realm_live(realm) and not await self._wait_realm(realm, 900):
                raise RuntimeError("the DEV realm was not up within 15 minutes")
            run = await self.start(f"sweep:{actor}", realm, sc, sweep=sid, wait=True)
        self.store.exec("UPDATE sweeps SET summary=? WHERE id=?", (json.dumps(self.sweep_summary(sid)), sid))
        return run

    async def _rerun_failed(self, sid: int, actor: str, realm: str, by_name: dict, notes: list[str]) -> None:
        """Run each test that failed in sweep sid once more, after all the others (#18). A pass marks the
        failed run flaky: it came from test order or timing, not from the build."""
        if not self.cfg.sweep_rerun_failed:
            return
        last: dict = {}
        for r in self.store.q("SELECT id, scenario, status, error FROM test_runs WHERE sweep=? "
                              "AND status IN ('pass','fail','error') ORDER BY id", (sid,)):
            last[r["scenario"]] = r
        failed = [r for r in last.values() if r["status"] != "pass" and r["scenario"] in by_name
                  and not realm_trouble(r)][: self.cfg.sweep_rerun_max]
        if not failed:
            return
        notes.append(f"{len(failed)} failed tests run once more, on their own")
        self.store.exec("UPDATE sweeps SET notes=? WHERE id=?", (json.dumps(notes), sid))
        flaky = []
        for r in failed:
            run = await self.sweep_run(sid, actor, realm, by_name[r["scenario"]], notes)
            if run.get("status") == "pass":
                self.store.exec("UPDATE test_runs SET flaky=1 WHERE sweep=? AND scenario=? AND id<? "
                                "AND status IN ('fail','error')", (sid, r["scenario"], run["id"]))
                flaky.append(r["scenario"])
        notes.append(f"reruns: {len(flaky)} of {len(failed)} passed (flaky)" + (f": {flaky[:20]}" if flaky else ""))
        self.store.exec("UPDATE sweeps SET notes=? WHERE id=?", (json.dumps(notes), sid))

    def sweep_summary(self, sid: int) -> dict:
        """Each scenario's latest finished run in sweep sid, by status (a rerun replaces the earlier result),
        plus 'tests' (how many have a result) and 'runs' (every run, reruns included)."""
        rows = self.store.q("SELECT scenario, status FROM test_runs WHERE sweep=? AND status IN ('pass','fail','error') "
                            "ORDER BY id", (sid,))
        last = {r["scenario"]: r["status"] for r in rows}
        out: dict = {}
        for st in last.values():
            out[st] = out.get(st, 0) + 1
        out["tests"], out["runs"] = len(last), len(rows)
        n = self.store.q("SELECT COUNT(DISTINCT scenario) AS n FROM test_runs WHERE sweep=? AND flaky=1", (sid,))
        if n and n[0]["n"]:
            out["flaky"] = n[0]["n"]
        return out

    def sweep_finished(self, sid: int, rev: str | None) -> set[str]:
        """Scenarios this sweep already finished on build rev (runs the realm being down spoiled don't count)."""
        return {r["scenario"] for r in self.store.q(
            "SELECT scenario, status, error FROM test_runs WHERE sweep=? AND rev IS ? AND status IN ('pass','fail','error')",
            (sid, rev)) if not realm_trouble(r)}

    async def resume_interrupted(self) -> None:
        """At startup: carry on the sweeps a backend restart (e.g. a deploy) stopped, from the first unfinished test."""
        await asyncio.sleep(5)
        for sw in self.store.q("SELECT * FROM sweeps WHERE status = 'resuming' ORDER BY id"):
            try:
                await self.resume(sw["id"], auto=True)
            except Exception as e:  # noqa: BLE001
                log.exception("resume sweep %s", sw["id"])
                self.store.exec("UPDATE sweeps SET status='interrupted', t_end=?, notes=? WHERE id=?",
                                (now_ms(), json.dumps(self._notes(sw) + [f"resume failed: {e}"]), sw["id"]))

    @staticmethod
    def _notes(sw: dict) -> list[str]:
        try:
            return json.loads(sw.get("notes") or "[]")
        except ValueError:
            return []

    async def resume(self, sid: int, auto: bool = False) -> dict:
        """Carry on sweep sid (interrupted, or resuming after a restart) with the tests it hasn't finished."""
        rows = self.store.q("SELECT * FROM sweeps WHERE id=?", (sid,))
        if not rows:
            raise LookupError(f"no sweep {sid}")
        sw = rows[0]
        if sw["status"] not in ("interrupted", "resuming", "error"):
            raise ValueError(f"sweep {sid} is {sw['status']}; only an interrupted sweep can be resumed")
        if not sw.get("plan"):
            raise ValueError(f"sweep {sid} has no saved plan (started before sweeps could resume)")
        if any(t.get_name() == f"sweep-{sid}" for t in asyncio.all_tasks()):
            raise RuntimeError(f"sweep {sid} is already running")
        plan = json.loads(sw["plan"])
        realm = sw["realm"]
        self._dev(realm)
        names = set(self._names())
        scenarios = [self.scenario(n) for n in plan["scenarios"] if n in names]
        notes = self._notes(sw)
        gone = len(plan["scenarios"]) - len(scenarios)
        notes.append(("resumed after a Farsight restart" if auto else "resumed by hand")
                     + (f" ({gone} scenarios no longer exist)" if gone else ""))
        self.store.exec("UPDATE sweeps SET status='running', t_end=NULL, notes=? WHERE id=?", (json.dumps(notes), sid))
        asyncio.create_task(self._sweep(sid, sw["actor"], realm, plan.get("baseline"), scenarios, notes,
                                        resume=plan), name=f"sweep-{sid}")
        return {"sweep": sid, "scenarios": len(scenarios)}

    def _names(self) -> list[str]:
        return [m["name"] for m in self.scenarios() if "error" not in m]

    async def _sweep(self, sid: int, actor: str, realm: str, baseline: str | None, scenarios: list[dict],
                     notes0: list[str] | None = None, resume: dict | None = None) -> None:
        notes = list(notes0 or [])
        put_back = (resume or {}).get("put_back")
        done: dict = {"quests": [], "audits": []}
        own = realm == self.cfg.sweep_realm and realm != self.cfg.devtools_realm
        try:
            if own:
                dv = self.fs.devtools
                if resume:
                    if not await asyncio.to_thread(dv.unit_active, self.cfg.realms[realm].unit):
                        await asyncio.to_thread(dv.start_sweep_realm, realm)
                        notes.append("started the sweep realm again")
                else:
                    await self.fs.headless.shutdown_realm_sessions(realm)
                    res = await asyncio.to_thread(dv.prepare_sweep_realm, f"sweep:{actor}", realm, baseline,
                                                  self.cfg.sweep_refresh_world)
                    notes.append("; ".join(res["steps"]) + f" ({res['seconds']} s)")
                self.store.exec("UPDATE sweeps SET notes=? WHERE id=?", (json.dumps(notes), sid))
                if not await self._wait_realm(realm, 900):
                    raise RuntimeError(f"the sweep realm ({realm}) did not come up within 15 minutes")
                notes.append("sweep realm is up")
            elif resume:
                # the realm may be restarting (a deploy often comes with a DEV restart): wait for it
                if not await self._realm_live(realm) and not await self._wait_realm(realm, 900):
                    raise RuntimeError("the DEV realm was not up within 15 minutes of the resume")
            elif baseline:
                await self.fs.headless.shutdown_realm_sessions(realm)
                if self.cfg.sweep_put_back:
                    # keep the realm's own state (players' and bots' progress) to put back after the tests
                    dv = self.fs.devtools
                    if any(s["name"] == SWEEP_BEFORE for s in dv.snapshots()):
                        dv.delete(f"sweep:{actor}", SWEEP_BEFORE)
                    await asyncio.to_thread(dv.save, f"sweep:{actor}", SWEEP_BEFORE,
                                            f"DEV before sweep {sid}; put back after it")
                    put_back = SWEEP_BEFORE
                    self._plan_set(sid, put_back=put_back)
                    notes.append(f"saved DEV as {SWEEP_BEFORE}")
                res = await asyncio.to_thread(self.fs.devtools.restore, f"sweep:{actor}", baseline, True)
                notes.append(f"restored {baseline} in {res['seconds']} s")
                if not await self._wait_realm(realm, 600):
                    raise RuntimeError("the DEV realm did not come back within 10 minutes of the restore")
                notes.append("realm is back")
            rev, _ = self._build(realm)
            t0 = time.monotonic()
            if resume:
                old_rev = self.store.q("SELECT rev FROM sweeps WHERE id=?", (sid,))[0]["rev"]
                if old_rev and old_rev != rev:
                    notes.append(f"the DEV build changed ({old_rev} -> {rev}): tests finished on {old_rev} run again")
                t_start = self.store.q("SELECT t_start FROM sweeps WHERE id=?", (sid,))[0]["t_start"]
                t0 -= max(0.0, (now_ms() - t_start) / 1000)   # the nightly time budget counts from the first start
                skip = self.sweep_finished(sid, rev)
                if skip:
                    notes.append(f"{len([s for s in scenarios if s['name'] in skip])} tests already done, skipped")
                scenarios = [s for s in scenarios if s["name"] not in skip]
                self.store.exec("UPDATE sweeps SET notes=? WHERE id=?", (json.dumps(notes), sid))
            self.store.exec("UPDATE sweeps SET rev=? WHERE id=?", (rev, sid))
            queue = list(scenarios)
            by_name = {s["name"]: s for s in scenarios}
            while queue:
                sc = queue.pop(0)
                await self.sweep_run(sid, actor, realm, sc, notes)
                rev2, _ = self._build(realm)
                if rev2 and rev and rev2 != rev:
                    # a new DEV build mid-sweep: the tests already finished on the old one run again on it
                    again = [n for n in by_name if n in self.sweep_finished(sid, rev) and n != sc["name"]
                             and all(q["name"] != n for q in queue)]
                    notes.append(f"the DEV build changed ({rev} -> {rev2}): {len(again)} finished tests run again")
                    queue += [by_name[n] for n in again]
                    rev = rev2
                    self.store.exec("UPDATE sweeps SET rev=?, notes=? WHERE id=?", (rev, json.dumps(notes), sid))
            await self._rerun_failed(sid, actor, realm, by_name, notes)
            if actor == "nightly":
                done = await self.fs.nightly.extra(sid, actor, realm, t0, notes)
            status = "done"
        except Exception as e:  # noqa: BLE001
            log.exception("sweep %s", sid)
            notes.append(f"stopped: {e}")
            status = "error"
        if put_back:
            try:
                await self.fs.headless.shutdown_realm_sessions(realm)
                res = await asyncio.to_thread(self.fs.devtools.restore, f"sweep:{actor}", put_back, True)
                notes.append(f"put DEV back ({put_back}) in {res['seconds']} s")
                if not await self._wait_realm(realm, 600):
                    notes.append("the DEV realm did not come back within 10 minutes of putting it back")
                    status = "error"
            except Exception as e:  # noqa: BLE001
                log.exception("sweep %s put back", sid)
                notes.append(f"PUT BACK FAILED: {e}; DEV is still on the baseline, restore {put_back} by hand")
                status = "error"
        if own:
            try:
                # log Farsight's accounts out of the sweep realm: the same accounts test on DEV next
                await self.fs.headless.shutdown_realm_sessions(realm)
                if self.cfg.realms[realm].on_demand:
                    await asyncio.to_thread(self.fs.devtools.stop_sweep_realm, realm)
                    notes.append("stopped the sweep realm")
            except Exception as e:  # noqa: BLE001
                log.exception("sweep %s end", sid)
                notes.append(f"couldn't close the sweep realm's sessions or stop it: {e}")
        summary = self.sweep_summary(sid)
        if actor == "nightly":
            try:
                rep = self.fs.nightly.report(sid, done)
                notes.append(f"nightly report: {len(rep['scenarios_changed'])} tests and "
                             f"{sum(len(x['spells']) for x in rep['audits_changed'])} audited spells changed")
                if rep["changed"]:
                    self.fs.alerts.raise_("nightly", realm, "warning",
                                          f"nightly {sid}: {len(rep['scenarios_changed'])} tests and "
                                          f"{sum(len(x['spells']) for x in rep['audits_changed'])} audited spells changed "
                                          f"(farsight test nightly {sid})", {"sweep": sid})
            except Exception as e:  # noqa: BLE001
                log.exception("nightly report %s", sid)
                notes.append(f"nightly report failed: {e}")
        self.store.exec("UPDATE sweeps SET t_end=?, status=?, summary=?, notes=? WHERE id=?",
                        (now_ms(), status, json.dumps(summary), json.dumps(notes), sid))
        if status == "error" and put_back and any("PUT BACK FAILED" in n for n in notes):
            self.fs.alerts.raise_("test_sweep", realm, "error",
                                  f"sweep {sid}: couldn't put DEV back; restore snapshot {put_back}", {"sweep": sid})
        elif summary.get("fail") or summary.get("error"):
            self.fs.alerts.raise_("test_sweep", realm, "warning",
                                  f"sweep {sid}: {summary.get('fail', 0)} failed, {summary.get('error', 0)} errored "
                                  f"of {summary.get('tests', 0)}", {"sweep": sid})

    async def _realm_live(self, realm: str) -> bool:
        f = self.fs.feeds[realm]
        h = await f.fetch_health()
        return bool(h and h.get("active") and f.status == "live")

    async def _wait_realm(self, realm: str, timeout: float) -> bool:
        f = self.fs.feeds[realm]
        t0 = time.monotonic()
        await asyncio.sleep(20)
        while time.monotonic() - t0 < timeout:
            h = await f.fetch_health()
            if h and h.get("active") and f.status == "live":
                await asyncio.sleep(15)   # let the world finish loading grids / bots log in
                return True
            await asyncio.sleep(10)
        return False

    def sweeps(self, limit: int = 20) -> list[dict]:
        rows = self.store.q("SELECT * FROM sweeps ORDER BY id DESC LIMIT ?", (max(1, min(limit, 200)),))
        return [self.sweeps_row(r) for r in rows]

    def sweep_report(self, sid: int) -> dict:
        rows = self.store.q("SELECT * FROM sweeps WHERE id=?", (sid,))
        if not rows:
            raise LookupError(f"no sweep {sid}")
        sw = self.sweeps_row(rows[0])
        runs = self.runs(sweep=sid, limit=500)
        prev = self.store.q("SELECT id, rev FROM sweeps WHERE id<? AND status='done' AND rev IS NOT NULL "
                            "ORDER BY id DESC LIMIT 1", (sid,))
        sw["runs"] = runs
        if prev and sw.get("rev") and prev[0]["rev"] != sw["rev"]:
            try:
                sw["compare"] = self.compare(prev[0]["rev"], sw["rev"])
            except LookupError:
                pass
        return sw

    @staticmethod
    def sweeps_row(r: dict) -> dict:
        for k in ("summary", "notes"):
            if isinstance(r.get(k), str):
                r[k] = json.loads(r[k])
        plan = r.pop("plan", None)
        if plan:
            plan = json.loads(plan)
            r["planned"] = len(plan.get("scenarios", []))
            r["tags"] = plan.get("tags")
        return r

    # ------------------------------------------------------------------ build checks (PR test runs)
    def _git(self, *args: str, timeout: float = 60):
        import subprocess
        return subprocess.run(["git", "-C", self.cfg.runner_src_dir, *args], capture_output=True, text=True,
                              timeout=timeout)

    async def prs_in_build(self, rev: str) -> list[dict]:
        """Open fork PRs whose head commit is in this build (the branch's own PR and the ones it is stacked on)."""
        if not self.issues:
            return []
        try:
            pulls = await self.issues._gh("GET", "/pulls?state=open&per_page=100")
        except Exception as e:  # noqa: BLE001
            log.warning("build check: PR list: %s", e)
            return []
        await asyncio.to_thread(self._git, "fetch", "-q", "origin", timeout=120)
        out = []
        for p in pulls if isinstance(pulls, list) else []:
            sha = (p.get("head") or {}).get("sha")
            if not sha:
                continue
            r = await asyncio.to_thread(self._git, "merge-base", "--is-ancestor", sha, rev)
            if r.returncode == 0:
                out.append({"number": p["number"], "title": p.get("title", ""), "branch": p["head"].get("ref"),
                            "head": sha[:10]})
        return sorted(out, key=lambda x: x["number"])

    def pr_scenarios(self, numbers: list[int]) -> list[dict]:
        out = []
        for meta in self.scenarios():
            if "error" not in meta and set(meta.get("prs", [])) & set(numbers):
                out.append(self.scenario(meta["name"]))
        return out

    async def build_check(self, actor: str, realm: str) -> dict:
        """Test the DEV realm's current build: the smoke scenarios plus every scenario of a PR in the build.
        No snapshot restore (the realm keeps its state). Recorded as a sweep (notes say which PRs)."""
        self._dev(realm)
        rev, branch = self._build(realm)
        if not rev:
            raise RuntimeError("the DEV realm's build is unknown (feed down?)")
        prs = await self.prs_in_build(rev)
        chosen = {s["name"]: s for s in self.sweep_scenarios(self.cfg.build_check_tags)}
        for s in self.pr_scenarios([p["number"] for p in prs]):
            chosen.setdefault(s["name"], s)
        if not chosen:
            raise LookupError("no smoke or PR scenarios to run")
        sid = self.store.exec("INSERT INTO sweeps(realm,actor,t_start,status,rev) VALUES(?,?,?,?,?)",
                              (realm, actor, now_ms(), "running", rev))
        notes = [f"build check: {branch} @ {rev}",
                 "PRs in this build: " + (", ".join(f"#{p['number']}" for p in prs) or "none open")]
        asyncio.create_task(self._sweep(sid, actor, realm, None, list(chosen.values()), notes), name=f"build-{sid}")
        return {"sweep": sid, "rev": rev, "branch": branch, "prs": prs, "scenarios": sorted(chosen)}

    async def pr_report(self, number: int) -> dict:
        """The latest result of each scenario of a PR on a build that contains the PR's head commit."""
        head = None
        if self.issues:
            try:
                head = ((await self.issues._gh("GET", f"/pulls/{number}")).get("head") or {}).get("sha")
            except Exception as e:  # noqa: BLE001
                log.warning("PR %s: %s", number, e)
        if head:
            await asyncio.to_thread(self._git, "fetch", "-q", "origin", timeout=120)
        contains: dict[str, bool] = {}

        async def has(rev: str) -> bool:
            if rev not in contains:
                r = await asyncio.to_thread(self._git, "merge-base", "--is-ancestor", head, rev)
                contains[rev] = r.returncode == 0
            return contains[rev]
        rows = []
        for sc in self.pr_scenarios([number]):
            runs = self.store.q("SELECT id, status, rev, branch, t_start, error FROM test_runs WHERE scenario=? "
                                "AND status IN ('pass','fail','error') AND rev IS NOT NULL ORDER BY id DESC LIMIT 30",
                                (sc["name"],))
            r = None
            for x in runs:
                if head and await has(x["rev"]):
                    r = x
                    break
            rows.append({"scenario": sc["name"], "description": sc.get("description", ""),
                         **({"run": r["id"], "status": r["status"], "rev": r["rev"], "branch": r["branch"],
                             "t": r["t_start"], "error": r["error"]} if r else
                            {"status": "never_run" if head else "pr_unknown"})})
        return {"pr": number, "head": head[:10] if head else None, "scenarios": rows,
                "note": "results only from builds that contain the PR's head commit"}

    async def build_watch(self) -> None:
        """Start a build check when the DEV realm comes up on a new build (once it has run a while)."""
        seen: tuple[str, float] | None = None
        while True:
            await asyncio.sleep(60)
            if not self.cfg.build_check:
                continue
            realm = self.cfg.devtools_realm
            f = self.fs.feeds.get(realm)
            rev, _branch = self._build(realm)
            if not rev or not f or f.status != "live":
                continue
            last = self.store.get_meta("build_check_rev", "")
            if not last:
                self.store.set_meta("build_check_rev", rev)   # first start: this build counts as checked
                continue
            if rev == last:
                seen = None
                continue
            if not seen or seen[0] != rev:
                seen = (rev, time.monotonic())
                continue
            if time.monotonic() - seen[1] < self.cfg.build_check_settle_s or self.lock.locked():
                continue
            self.store.set_meta("build_check_rev", rev)
            try:
                res = await self.build_check("build-check", realm)
                log.info("build check %s started for %s", res["sweep"], rev)
            except Exception as e:  # noqa: BLE001
                log.warning("build check for %s: %s", rev, e)

    async def scheduler(self) -> None:
        """Nightly sweep at [runner] sweep_time (server local time), at most once per day."""
        while True:
            await asyncio.sleep(30)
            if not self.cfg.sweep_time:
                continue
            try:
                hh, mm = (int(x) for x in self.cfg.sweep_time.split(":"))
            except ValueError:
                continue
            lt = time.localtime()
            today = time.strftime("%Y-%m-%d", lt)
            if (lt.tm_hour, lt.tm_min) < (hh, mm) or (lt.tm_hour, lt.tm_min) > (hh, mm + 30 if mm < 30 else 59):
                continue
            if self.store.get_meta("sweep_last_day", "") == today:
                continue
            self.store.set_meta("sweep_last_day", today)
            realm = self.cfg.devtools_realm   # wait for DEV: the sweep realm runs DEV's build
            baseline = self.cfg.sweep_baseline or None
            if baseline and not any(s["name"] == baseline for s in self.fs.devtools.snapshots()):
                self.fs.alerts.raise_("test_sweep", realm, "warning",
                                      f"nightly sweep: no baseline snapshot {baseline!r}; ran without a restore", {})
                baseline = None
            # a build or restart in progress: wait for the realm (up to nightly_wait_minutes), else skip tonight
            t_wait = time.monotonic()
            while not await self._realm_live(realm) and time.monotonic() - t_wait < self.cfg.nightly_wait_minutes * 60:
                await asyncio.sleep(300)
            if not await self._realm_live(realm):
                self.fs.alerts.raise_("test_sweep", realm, "warning", "nightly sweep skipped: the DEV realm was down "
                                      f"for {self.cfg.nightly_wait_minutes} minutes (build or restart?)", {})
                continue
            # a test, audit or another sweep is running: let it finish (a sweep only holds the lock during
            # each run, and the nightly restore would stop the worldserver in the middle of it)
            while self.lock.locked() or self.store.q("SELECT id FROM sweeps WHERE status = 'running' LIMIT 1"):
                await asyncio.sleep(60)
            try:
                await self.sweep("nightly", self.cfg.sweep_realm if self.cfg.test_realm(self.cfg.sweep_realm) else realm,
                                 baseline, None, scheduled=True)
            except Exception as e:  # noqa: BLE001
                log.warning("nightly sweep: %s", e)
