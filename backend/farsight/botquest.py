"""Playerbots quest tests (Farsight issue #17): queue `.playerbots test quest` over RA and wait for its row in
`playerbots_test_results` (the characters DB; mod-playerbots, mod-tester-playerbots#4).

- `bot`: a bot by name (a test bot or a random bot).
- `race`: a test bot of that race (`.playerbots testbot add <faction> <level> <race>`): an existing one that is
  online or can log in, else a new one, removed again after the test (so nightlies on the Sweeps realm,
  whose characters come from a snapshot, don't pile up test bot accounts).
- `prep`: `.playerbots test quest <id> <bot> prep`: rewards the earlier quests of the chain and teleports the bot
  to the starter (test bots only). With `race` it is on by default.

PASS -> pass, FAIL -> fail, SKIPPED -> skipped (the runner reports it as an error: the quest wasn't exercised).
Blocking; call in a thread.
"""
from __future__ import annotations

import re
import time

ALLIANCE = {"human", "dwarf", "nightelf", "gnome", "draenei", "worgen"}
HORDE = {"orc", "undead", "forsaken", "tauren", "troll", "goblin", "bloodelf"}
RACES = {1: "human", 2: "orc", 3: "dwarf", 4: "nightelf", 5: "undead", 6: "tauren", 7: "gnome", 8: "troll",
         9: "goblin", 10: "bloodelf", 11: "draenei", 22: "worgen", 24: "pandaren", 25: "pandaren", 26: "pandaren"}
OUTCOME = {"PASS": "pass", "FAIL": "fail", "SKIPPED": "skipped"}
CLASSES = {"warrior": 1, "paladin": 2, "hunter": 3, "rogue": 4, "priest": 5, "deathknight": 6, "shaman": 7,
           "mage": 8, "warlock": 9, "monk": 10, "druid": 11}


class BotQuestError(Exception):
    pass


class BotQuests:
    def __init__(self, fs):
        import threading
        self.fs = fs
        self.cfg = fs.cfg
        self._lock = threading.Lock()
        self._jobs: dict[int, dict] = {}
        self._next = 0

    # ------------------------------------------------------------------ helpers
    def _ra(self, actor: str, realm: str, command: str) -> str:
        res = self.fs.commands.run(actor, realm, command, True, "test")
        if res.get("error"):
            raise BotQuestError(f"{command}: {res['error']}")
        return str(res.get("output") or "")

    def _chars(self, realm: str) -> str:
        return self.cfg.realms[realm].characters_db

    def _q(self, db: str, sql: str, args: tuple = ()) -> list[dict]:
        return self.fs.names.query(db, sql, args)

    def last_id(self, realm: str) -> int:
        try:
            r = self._q(self._chars(realm), "SELECT COALESCE(MAX(id), 0) m FROM playerbots_test_results")
        except Exception as e:  # noqa: BLE001
            raise BotQuestError(f"no playerbots_test_results on {realm} (mod-playerbots with "
                                f"mod-tester-playerbots#4 needed): {e}") from e
        return int(r[0]["m"])

    def results(self, realm: str, since_id: int = 0, quest: int | None = None, limit: int = 50) -> list[dict]:
        sql = ("SELECT id, quest, outcome, bot, step, objectives, message, seconds, queued, ended "
               "FROM playerbots_test_results WHERE id > %s")
        args: list = [since_id]
        if quest:
            sql += " AND quest = %s"
            args.append(quest)
        sql += " ORDER BY id DESC LIMIT %s"
        args.append(max(1, min(limit, 500)))
        rows = self._q(self._chars(realm), sql, tuple(args))
        for r in rows:
            r["status"] = OUTCOME.get(r["outcome"], "skipped")
        return rows

    def test_bots(self, realm: str) -> list[dict]:
        """Test bots (accounts with the test prefix) on the realm: name, race, level, online."""
        rows = self._q(self._chars(realm),
                       "SELECT c.guid, c.name, c.race, c.class, c.level, c.online, a.username FROM characters c "
                       "JOIN " + self.cfg.auth_db + ".account a ON a.id = c.account "
                       "WHERE a.username LIKE 'RNDBOTTEST%%' AND c.deleteDate IS NULL ORDER BY c.guid")
        for r in rows:
            r["race_name"] = RACES.get(int(r["race"]), str(r["race"]))
        return rows

    def _wait_online(self, realm: str, guid: int, timeout: float = 60) -> str:
        t_end = time.time() + timeout
        while time.time() < t_end:
            r = self._q(self._chars(realm), "SELECT name, online FROM characters WHERE guid = %s", (guid,))
            if r and int(r[0]["online"]):
                return str(r[0]["name"])
            time.sleep(2)
        raise BotQuestError(f"test bot {guid} did not come online in {int(timeout)} s")

    def _quest_level(self, quest: int) -> int:
        w = self.cfg.realms[self.cfg.devtools_realm].world_db
        r = self._q(w, "SELECT MinLevel FROM quest_template WHERE Id = %s", (quest,))
        if not r:
            raise BotQuestError(f"no quest {quest}")
        return max(1, int(r[0]["MinLevel"] or 1))

    def bot_for_race(self, actor: str, realm: str, race: str, level: int, cls: str | None = None) -> tuple[str, bool]:
        """(name, created): an online test bot of that race, one that logs in, or a new one."""
        race = race.lower()
        if race == "forsaken":
            race = "undead"
        want_cls = CLASSES.get((cls or "").lower())
        for b in self.test_bots(realm):
            if b["race_name"] != race or (want_cls and int(b["class"]) != want_cls):
                continue
            if int(b["online"]):
                return str(b["name"]), False
            out = self._ra(actor, realm, f"playerbots testbot login {b['name']}")
            if "logging in" in out:
                return self._wait_online(realm, int(b["guid"])), False
        faction = "alliance" if race in ALLIANCE else "horde" if race in HORDE else None
        if not faction:
            raise BotQuestError(f"race {race!r}: one of {', '.join(sorted(ALLIANCE | HORDE))}"
                                " (pandaren: name a bot instead)")
        out = self._ra(actor, realm, f"playerbots testbot add {faction} {level} {race}" + (f" {cls}" if cls else ""))
        m = re.search(r"GUID (\d+)", out)
        if not m:
            raise BotQuestError(f"testbot add: {out.strip()[:300]}")
        return self._wait_online(realm, int(m.group(1))), True

    # ------------------------------------------------------------------ one test
    def run(self, actor: str, realm: str, quest: int, bot: str | None = None, race: str | None = None,
            cls: str | None = None, prep: bool | None = None, timeout: float = 1800, keep: bool = False,
            level: int | None = None, progress=None) -> dict:
        """Queue one bot quest test and wait for its result row."""
        t0 = time.time()
        created = False
        if race and not bot:
            bot, created = self.bot_for_race(actor, realm, race, max(level or 0, self._quest_level(quest)), cls)
        elif bot:
            # a test bot only logs in when told (after a restart they are all offline)
            for b in self.test_bots(realm):
                if str(b["name"]).lower() == bot.lower() and not int(b["online"]):
                    self._ra(actor, realm, f"playerbots testbot login {b['name']}")
                    bot = self._wait_online(realm, int(b["guid"]))
        if prep is None:
            prep = bool(race)
        if level and bot:
            # a quest the bot can play at its level but not survive (Gilneas' worgen packs at level 5, which players
            # fight with the guards): a few levels more (prep only raises it to the quest's minimum)
            for b in self.test_bots(realm):
                if str(b["name"]).lower() == bot.lower() and int(b["level"]) < int(level):
                    self._ra(actor, realm, f"character level {b['name']} {int(level)}")
        since = self.last_id(realm)
        cmd = f"playerbots test quest {quest}" + (f" {bot}" if bot else "") + (" prep" if prep and bot else "")
        out = self._ra(actor, realm, cmd)
        if "Queued quest" not in out:
            raise BotQuestError(f"{cmd}: {out.strip()[:300]}")
        if progress:
            progress({"queued": cmd, "bot": bot})
        row = None
        try:
            while time.time() - t0 < timeout:
                rows = self.results(realm, since, quest, 1)
                if rows:
                    row = rows[0]
                    break
                time.sleep(5)
            if row is None:
                # give up on it in the server too, or it runs on
                self._ra(actor, realm, "playerbots test stop")
        finally:
            if created and not keep and bot:
                try:
                    self._ra(actor, realm, f"playerbots testbot remove {bot}")
                except BotQuestError:
                    pass
        out = {"quest": quest, "realm": realm, "bot": bot, "created_bot": created, "prep": bool(prep),
               "command": cmd, "seconds": round(time.time() - t0)}
        if row is None:
            return {**out, "status": "timeout", "message": f"no result in {int(timeout)} s (the test was stopped)"}
        return {**out, **row}

    # ------------------------------------------------------------------ jobs (API / CLI)
    def start(self, actor: str, realm: str, quests: list[int], **opts) -> dict:
        """Run the quests one after another in a background thread; GET the job for its progress."""
        import threading
        if self.fs.commands.stable_realm(realm):
            raise BotQuestError("bot quest tests change characters: DEV or the Sweeps realm only")
        if not quests:
            raise BotQuestError("no quests")
        self.last_id(realm)     # the table must exist
        with self._lock:
            self._next += 1
            jid = self._next
            job = {"id": jid, "realm": realm, "actor": actor, "quests": quests, "opts": opts,
                   "t_start": int(time.time() * 1000), "status": "running", "results": [], "current": None}
            self._jobs[jid] = job
            for old in sorted(self._jobs)[:-20]:
                self._jobs.pop(old, None)

        def work():
            try:
                for q in quests:
                    job["current"] = q
                    try:
                        job["results"].append(self.run(actor, realm, int(q), **opts))
                    except BotQuestError as e:
                        job["results"].append({"quest": q, "status": "error", "message": str(e)})
                job["status"] = "done"
            except Exception as e:  # noqa: BLE001
                job["status"], job["error"] = "error", f"{type(e).__name__}: {e}"
            finally:
                job["current"] = None
                job["t_end"] = int(time.time() * 1000)

        threading.Thread(target=work, name=f"botquest-{jid}", daemon=True).start()
        return self.job(jid)

    def job(self, jid: int) -> dict:
        j = self._jobs.get(jid)
        if not j:
            raise LookupError(f"no bot test job {jid}")
        counts: dict = {}
        for r in j["results"]:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        return {**{k: v for k, v in j.items() if k != "opts"}, "options": j["opts"], "counts": counts}
