"""`farsight` CLI: talks to the backend API with the admin token. Standard library only, so it runs
anywhere Python 3.11+ is (also without installing the package: `python -m farsight.cli`).

Prints compact JSON; --pretty for humans. Exit code 0 on success, 1 on a wait timeout, 2 on errors.

Settings: FARSIGHT_URL (default http://127.0.0.1), FARSIGHT_TOKEN, or FARSIGHT_TOKEN_FILE
(default ~/farsight-secrets/admin.token).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def parse_duration(s: str) -> float:
    """'90' / '90s' / '5m' / '2h' / '1d' -> seconds."""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd]?)", s.strip())
    if not m:
        raise argparse.ArgumentTypeError(f"bad duration {s!r} (use 30s, 5m, 2h, 1d)")
    return float(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def token() -> str:
    t = os.environ.get("FARSIGHT_TOKEN")
    if t:
        return t.strip()
    p = Path(os.environ.get("FARSIGHT_TOKEN_FILE", "~/farsight-secrets/admin.token")).expanduser()
    try:
        return p.read_text().strip()
    except OSError:
        die(f"no token: set FARSIGHT_TOKEN or FARSIGHT_TOKEN_FILE (tried {p})")


def die(msg: str):
    print(json.dumps({"error": msg}), file=sys.stderr)
    sys.exit(2)


def q(s: str) -> str:
    return urllib.parse.quote(s, safe="")


def call(path: str, params: dict | None = None, method: str = "GET", timeout: float = 30, raw: bool = False,
         body: dict | None = None):
    base = os.environ.get("FARSIGHT_URL", "http://127.0.0.1").rstrip("/")
    qs = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None})
    url = base + path + ("?" + qs if qs else "")
    headers = {"Authorization": f"Bearer {token()}"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read()
            return data if raw else json.loads(data)
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read())
        except ValueError:
            body = {"error": e.reason}
        body.setdefault("status", e.code)
        print(json.dumps(body), file=sys.stderr)
        sys.exit(2)
    except (urllib.error.URLError, TimeoutError) as e:
        die(f"cannot reach {base}: {e}")


def main(argv=None) -> None:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--pretty", action="store_true", default=argparse.SUPPRESS, help="indented output")
    ap = argparse.ArgumentParser(prog="farsight", description="Farsight CLI (JSON output)", parents=[common])
    sub = ap.add_subparsers(dest="cmd", required=True)
    _add = sub.add_parser
    sub.add_parser = lambda *a, **k: _add(*a, parents=[common], **k)

    sub.add_parser("status", help="realms, feeds, module cost, alerts, disk")

    p = sub.add_parser("players", help="who is online")
    p.add_argument("realm")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--bots", action="store_true", help="bots only")
    g.add_argument("--no-bots", action="store_true", help="real players only")

    p = sub.add_parser("player", help="one character: live state, quests, recent events (or last saved state)")
    p.add_argument("realm")
    p.add_argument("name")
    p.add_argument("--events", type=int, default=20)

    p = sub.add_parser("trail", help="movement trail")
    p.add_argument("realm")
    p.add_argument("name")
    p.add_argument("--since", type=parse_duration, default=3600, help="how far back (default 1h)")

    p = sub.add_parser("events", help="stored events")
    p.add_argument("realm")
    p.add_argument("--type", help="comma-separated event types")
    p.add_argument("--char")
    p.add_argument("--since", type=parse_duration, help="how far back, e.g. 10m")
    p.add_argument("--after", type=int, default=0, help="only events with id > this")
    p.add_argument("--limit", type=int, default=200)

    p = sub.add_parser("wait", help="block until an event or a state condition (exit 1 on timeout)")
    p.add_argument("realm")
    p.add_argument("--event", dest="type", help="event type(s), e.g. quest_status or kill,loot")
    p.add_argument("--char")
    p.add_argument("--timeout", type=parse_duration, default=60, help="max 10m")
    p.add_argument("--after", type=int, help="also match stored events with id > this")
    p.add_argument("--hp-below", type=float)
    p.add_argument("--hp-above", type=float)
    p.add_argument("--dead", action="store_true")
    p.add_argument("--alive", action="store_true")
    p.add_argument("--on-map", dest="map", type=int)
    p.add_argument("--zone", type=int)
    p.add_argument("--level-at-least", type=int)
    p.add_argument("--near", help="x,y,r or x,y,z,r")
    p.add_argument("--online", action="store_true")
    p.add_argument("--offline", action="store_true")
    p.add_argument("--where", action="append", default=[], metavar="FIELD=VALUE",
                   help="extra event filter, e.g. --where quest=29548 --where status=1")

    p = sub.add_parser("logs", help="server logs (both realms + auth)")
    p.add_argument("--realm", help="dev, stable or auth")
    p.add_argument("--since", type=parse_duration, help="e.g. 10m")
    p.add_argument("--after", type=int, default=0)
    p.add_argument("--level", help="error,warning,info,db_error")
    p.add_argument("--source", help="Server, DBErrors or Auth")
    p.add_argument("--grep", dest="q", help="substring")
    p.add_argument("--limit", type=int, default=200)

    sub.add_parser("maps", help="maps with tiles, their zones and bounds")

    p = sub.add_parser("spawns", help="creature spawns of a map (world DB)")
    p.add_argument("realm")
    p.add_argument("--map", type=int, required=True)

    p = sub.add_parser("render", help="PNG of the map around a character or point")
    p.add_argument("realm")
    p.add_argument("--char")
    p.add_argument("--map", type=int)
    p.add_argument("--x", type=float)
    p.add_argument("--y", type=float)
    p.add_argument("--radius", type=float, default=150, help="yards (default 150)")
    p.add_argument("--size", type=int, default=768, help="pixels (default 768)")
    p.add_argument("--trail", type=parse_duration, default=600, help="trail length (default 10m)")
    p.add_argument("--out", default="farsight-map.png")

    # --- Armory (Phase 4) ---
    p = sub.add_parser("char", help="Armory profile: gear, spec, talents, glyphs, professions, reputations")
    p.add_argument("realm")
    p.add_argument("name")
    p.add_argument("--part", choices=["profile", "achievements", "statistics", "collections", "progression", "activity"],
                   default="profile")
    p.add_argument("--incomplete", action="store_true", help="with --part achievements: in-progress criteria too")
    p = sub.add_parser("achievements", help="earned achievements (and in-progress ones with --incomplete)")
    p.add_argument("realm")
    p.add_argument("name")
    p.add_argument("--incomplete", action="store_true")
    p = sub.add_parser("chars", help="search characters by name prefix")
    p.add_argument("realm")
    p.add_argument("query")
    p = sub.add_parser("guild", help="guild roster, ranks, news, perks, achievements")
    p.add_argument("realm")
    p.add_argument("name")
    p = sub.add_parser("ah", help="search the Auction House")
    p.add_argument("realm")
    p.add_argument("query", nargs="?", default="")
    p.add_argument("--faction", "--house", dest="house", choices=["alliance", "horde", "neutral"])
    p.add_argument("--quality", type=int, help="minimum quality, 0 poor .. 5 legendary")
    p.add_argument("--class", dest="item_class", type=int, help="item class id (2 weapon, 4 armor, 7 trade goods...)")
    p.add_argument("--min-level", type=int)
    p.add_argument("--max-level", type=int)
    p.add_argument("--item", type=int)
    p.add_argument("--subclass", type=int)
    p.add_argument("--sort", choices=["rarity", "name", "level", "ilvl", "time", "seller", "bid", "buyout", "unit",
                                      "count", "upgrade"], default="unit", help="default: buyout per item")
    p.add_argument("--desc", action="store_true", help="reverse the sort")
    p.add_argument("--usable-by-class", type=int, help="only what this class id can use")
    p.add_argument("--usable-level", type=int, help="with --usable-by-class: required level at most this")
    p.add_argument("--compare", help="<realm>/<character>: score items as upgrades for them (Pawn-style)")
    p.add_argument("--spec", type=int, help="with --compare: weights of this spec id instead of their active spec")
    p.add_argument("--weights", help='with --compare: own weights, e.g. "Agility:1,Hit:0.7,Crit:0.4"')
    p.add_argument("--upgrades-only", action="store_true", help="with --compare: only upgrades")

    sub.add_parser("pawn", help="default Pawn-style stat weights per spec")
    p.add_argument("--limit", type=int, default=50)
    p = sub.add_parser("ah-history", help="price history of one item (sampled every 30 min)")
    p.add_argument("realm")
    p.add_argument("item", type=int)
    p.add_argument("--days", type=float, default=14)
    p = sub.add_parser("items", help="item details (tooltip data) by id")
    p.add_argument("realm")
    p.add_argument("ids", help="comma-separated item ids")
    p = sub.add_parser("calendar", help="calendar events with invites")
    p.add_argument("realm")
    sub.add_parser("realms", help="realm status: online, uptime, players (and bots)")
    p = sub.add_parser("talents", help="talent calculator data: classes, or one class's specs/talents/glyphs")
    p.add_argument("class_id", nargs="?", type=int)

    # ---- Phase 5 (admin): commands, why, dev tools ----
    p = sub.add_parser("cmd", help="run a GM/playerbot command: any on DEV, allowlist on STABLE")
    p.add_argument("--realm", required=True, help="dev or stable (required, no default)")
    p.add_argument("command", nargs="+", help='e.g. ".server info" (quote it)')
    p.add_argument("--confirm", action="store_true", help="for commands that need it (STABLE restart)")
    p = sub.add_parser("cmd-allowed", help="commands allowed on a realm")
    p.add_argument("realm")
    p = sub.add_parser("cmd-log", help="command audit log")
    p.add_argument("--realm")
    p.add_argument("--limit", type=int, default=50)
    p = sub.add_parser("why", help="why can't a character take a quest; what drives an NPC")
    p.add_argument("what", choices=["quest", "npc", "spawn", "visible"])
    p.add_argument("id", type=int, help="quest id, creature entry, or creature spawn guid (visible: entry)")
    p.add_argument("--realm", required=True)
    p.add_argument("--char", help="with quest: check this character; with visible: required")
    p.add_argument("--guid", type=int, help="visible: one spawn instead of every spawn of the entry")
    p.add_argument("--live", action="store_true", help="visible: real phases and area from .gps as the character "
                   "(DEV, Farsight's own characters; waits for a running test)")
    p = sub.add_parser("dev", help="DEV tools: dev snapshot list|save|restore|delete")
    p.add_argument("tool", choices=["snapshot"])
    p.add_argument("action", choices=["list", "save", "restore", "delete"])
    p.add_argument("name", nargs="?")
    p.add_argument("--note", default="")
    p.add_argument("--confirm", action="store_true", help="restore: really replace the DEV characters DB")
    p = sub.add_parser("charsave", help="saved states of one test character (DEV, Farsight's own characters): "
                       "charsave list [NAME] | save NAME LABEL | restore NAME LABEL | delete NAME LABEL")
    p.add_argument("action", choices=["list", "save", "restore", "delete"])
    p.add_argument("name", nargs="?")
    p.add_argument("label", nargs="?")
    p.add_argument("--note", default="")
    p = sub.add_parser("units", help="live creatures around an online DEV character (alive, hp, in combat, "
                       "in-map guid; works in instances)")
    p.add_argument("name")
    p.add_argument("--entry", type=int)
    p.add_argument("--radius", type=float, default=50)
    p.add_argument("--objects", action="store_true", help="game objects (chests, doors) instead of creatures")
    p = sub.add_parser("questgen", help="generate quest test scenarios from the world DB (DEV): questgen quest ID "
                       "[--save] | questgen zone ZONE (saves qgen-<id> for each quest; run with farsight test run) | "
                       "questgen zones ZONE [ZONE ...] (in the background, survives a Farsight restart) | "
                       "questgen job [--full] (its progress)")
    p.add_argument("what", choices=["quest", "zone", "zones", "job"])
    p.add_argument("id", type=int, nargs="*")
    p.add_argument("--full", action="store_true")
    p.add_argument("--save", action="store_true")
    p.add_argument("--limit", type=int, default=1000)
    p = sub.add_parser("questaudit", help="static quest audit (DEV world DB, client spells, the fork's scripts): "
                       "objectives nothing can complete (no_source) or only unkillable spawns give (unkillable); "
                       "questaudit [--zone Z] [--quest Q] [--verdict V]; --phases: quest NPCs a player can't "
                       "see because of phases (phase_unreachable, hidden_by_quest_phase)")
    p.add_argument("--phases", action="store_true")
    p.add_argument("--zone", type=int)
    p.add_argument("--quest", type=int)
    p.add_argument("--verdict", choices=["no_source", "unkillable", "phase_unreachable", "hidden_by_quest_phase"])
    p = sub.add_parser("gaps", help="re-measure the SkyFire_548 gap issues on the DEV world DB: quests (#336), "
                       "scripts (#333/#338), loot (#337), sai (#331); counts, split, change since the last run; "
                       "gaps [--only G ...] [--ids] [--no-save] | gaps --history [--only G]")
    p.add_argument("--only", nargs="+", choices=["quests", "scripts", "loot", "sai"])
    p.add_argument("--ids", action="store_true", help="list the ids of each split")
    p.add_argument("--no-save", action="store_true", help="don't store this run (the next one compares with the last stored)")
    p.add_argument("--history", action="store_true", help="earlier runs' counts")
    p.add_argument("--limit", type=int, default=20)
    p = sub.add_parser("bots", help="playerbots quest tests (#17): bots test QUEST [QUEST ...] [--race R | --bot NAME] "
                       "[--prep] (waits; exit 1 on a fail, 2 on skipped/error) | bots results [--quest Q] [--since ID] | "
                       "bots testbots")
    p.add_argument("action", choices=["test", "results", "testbots"])
    p.add_argument("quests", nargs="*", type=int)
    p.add_argument("--realm", default="dev")
    p.add_argument("--race", help="a test bot of this race (an existing one, else a new one removed afterwards); "
                   "implies --prep")
    p.add_argument("--bot", help="a bot by name")
    p.add_argument("--class", dest="cls", help="with --race: the new bot's class")
    p.add_argument("--prep", action="store_true", default=None,
                   help="reward the chain's earlier quests and teleport to the starter first (test bots)")
    p.add_argument("--no-prep", dest="prep", action="store_false")
    p.add_argument("--keep", action="store_true", help="keep a test bot created for the test")
    p.add_argument("--level", type=int, help="at least this level (a new test bot is made at it; a test bot below "
                   "it is levelled up)")
    p.add_argument("--timeout", type=float, default=1800, help="seconds per quest")
    p.add_argument("--no-wait", action="store_true", help="return the job at once")
    p.add_argument("--quest", type=int)
    p.add_argument("--since", type=int, default=0)
    p.add_argument("--limit", type=int, default=20)
    p = sub.add_parser("audit", help="spell audit (DEV): cast a test character's damage/heal spells at the dummy "
                       "and compare with the client data: audit run CHAR[:SPEC] [CHAR[:SPEC] ...] [--spell ID ...] | "
                       "list | show ID [--flagged] | wait ID [ID ...]. Several characters queue one audit each; "
                       "audits run one at a time")
    p.add_argument("action", choices=["run", "list", "show", "wait"])
    p.add_argument("what", nargs="*", help="characters, each Name or Name:Spec (run), or audit ids (show, wait)")
    p.add_argument("--spell", type=int, action="append")
    p.add_argument("--casts", type=int, default=3)
    p.add_argument("--spec", help="run: set this spec first (tab 0-3, spec id or name, e.g. Fire)")
    p.add_argument("--flagged", action="store_true", help="show: only flagged spells")
    p = sub.add_parser("testchar", help="create or prepare a DEV character: level, gear set, gold "
                       "(Farsight's own characters in game and equipped; others by mail)")
    p.add_argument("name")
    p.add_argument("--race", type=int, help="create the character (with --class) on Farsight's own account")
    p.add_argument("--class", dest="class_id", type=int)
    p.add_argument("--gender", type=int, default=0)
    p.add_argument("--mail", action="store_true", help="send the gear by mail even for Farsight's own characters")
    p.add_argument("--level", type=int)
    p.add_argument("--gear", type=int, help="item level of the gear set to mail")
    p.add_argument("--spec", type=int, help="spec id for the gear's stat weights (default: active spec)")
    p.add_argument("--gold", type=int, default=0)
    p = sub.add_parser("gearset", help="preview the gear set testchar would send")
    p.add_argument("--realm", default="dev")
    p.add_argument("--class", dest="class_id", type=int, required=True)
    p.add_argument("--race", type=int, required=True)
    p.add_argument("--spec", type=int)
    p.add_argument("--level", type=int, default=90)
    p.add_argument("--ilvl", type=int, default=463)
    p = sub.add_parser("game-events", help="game events (holidays) and which are active")
    p.add_argument("realm")
    p = sub.add_parser("game-event", help="start or stop a game event on DEV")
    p.add_argument("action", choices=["start", "stop"])
    p.add_argument("id", type=int)
    p = sub.add_parser("reset", help="DEV: reset cooldowns or instance lockouts of a character, or respawn "
                       "creatures around a point (through Farsight's GM character in game)")
    p.add_argument("what", choices=["cooldowns", "lockouts", "respawn"])
    p.add_argument("name", nargs="?")
    p.add_argument("--map", type=int)
    p.add_argument("--difficulty", type=int)
    p.add_argument("--x", type=float)
    p.add_argument("--y", type=float)
    p.add_argument("--z", type=float)
    p = sub.add_parser("test", help="Phase 8 test runner (DEV only): scenarios, runs, sweeps, compare, coverage, issues")
    tsub = p.add_subparsers(dest="action", required=True)
    t = tsub.add_parser("scenarios", help="list saved scenarios (runner/scenarios/*.json)")
    t = tsub.add_parser("scenario", help="one saved scenario, all its steps")
    t.add_argument("name")
    t = tsub.add_parser("run", help="run a saved scenario by name, or a scenario JSON file")
    t.add_argument("scenario", help="scenario name, or path to a .json file")
    t.add_argument("--wait", action="store_true", help="wait for the result (else returns the run id)")
    t = tsub.add_parser("runs", help="recent runs")
    t.add_argument("--scenario")
    t.add_argument("--status", choices=["queued", "running", "pass", "fail", "error"])
    t.add_argument("--sweep", type=int)
    t.add_argument("--build", help="revision (prefix)")
    t.add_argument("--limit", type=int, default=50)
    t = tsub.add_parser("show", help="one run: steps, results, log lines, combat summary")
    t.add_argument("run", type=int)
    t = tsub.add_parser("sweep", help="run every nightly scenario now, on the sweep realm when there is one "
                        "(restores the baseline snapshot first)")
    t.add_argument("--baseline", help="DEV snapshot to restore first (default: [runner] sweep_baseline)")
    t.add_argument("--no-restore", action="store_true", help="run on the DEV characters as they are "
                   "(sweep realm: a copy of them)")
    t.add_argument("--on-dev", action="store_true", help="run on DEV even when there is a sweep realm")
    t.add_argument("--tag", action="append", help="only scenarios with this tag (repeatable)")
    t.add_argument("--scenario", action="append", help="only these scenarios, nightly or generated (repeatable)")
    t.add_argument("--from-nightly", type=int, metavar="SWEEP", help="only the tests that nightly sweep SWEEP's "
                   "report lists as changed")
    t.add_argument("--confirm", action="store_true", help="needed when a snapshot is restored on DEV")
    t = tsub.add_parser("sweep-resume", help="carry on an interrupted sweep (tests finished on this build are skipped; "
                        "sweeps stopped by a Farsight restart resume by themselves)")
    t.add_argument("sweep", type=int)
    t = tsub.add_parser("build-check", help="test the current DEV build now: smoke scenarios + scenarios of the open "
                        "PRs in it (also automatic a few minutes after the DEV build changes)")
    t = tsub.add_parser("pr", help="latest result of each scenario of a fork PR (scenario field prs)")
    t.add_argument("number", type=int)
    t = tsub.add_parser("sweeps", help="recent sweeps and the nightly schedule")
    t.add_argument("--limit", type=int, default=20)
    t = tsub.add_parser("nightly", help="nightly regression report: only what changed since the previous runs "
                        "(latest, or one sweep id); --list for all")
    t.add_argument("sweep", nargs="?")
    t.add_argument("--list", action="store_true")
    t = tsub.add_parser("sweep-show", help="one sweep: its runs, and what changed since the previous build's sweep")
    t.add_argument("sweep", type=int)
    t = tsub.add_parser("builds", help="builds that have test results, with pass/fail counts")
    t = tsub.add_parser("compare", help="tests whose result changed between two builds, and the commits between")
    t.add_argument("a", help="older build (revision prefix)")
    t.add_argument("b", help="newer build (revision prefix)")
    t = tsub.add_parser("coverage", help="what the scenarios cover (quests, spells, bosses, ...) and its last result")
    t.add_argument("--kind")
    t = tsub.add_parser("issues", help="known issues (failures grouped by signature) and their GitHub issues")
    t.add_argument("--status", default="open", choices=["open", "resolved", "ignored", "all"])
    t = tsub.add_parser("issue", help="one known issue with its runs; --status to change it")
    t.add_argument("id", type=int)
    t.add_argument("--status", choices=["open", "resolved", "ignored"])
    p = sub.add_parser("combat", help="DEV: capture the combat log of characters (DPS/HPS, per spell)")
    p.add_argument("action", choices=["start", "show", "stop"])
    p.add_argument("characters", nargs="*")
    p.add_argument("--max-seconds", type=int)
    p = sub.add_parser("feedback", help="player feedback: launcher bug reports (with screenshots), crash and Lua error groups (read-only); "
                                         "`feedback crash ID` prints a crash log, `feedback screenshot ID OUT` saves a screenshot")
    p.add_argument("what", nargs="?", choices=["crash", "screenshot"])
    p.add_argument("id", nargs="?", type=int)
    p.add_argument("out", nargs="?", help="screenshot: file to write")
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--limit", type=int, default=50)
    p = sub.add_parser("model", help="3D viewer recipe of a character: body model, textures, geosets, items (Phase 9)")
    p.add_argument("realm")
    p.add_argument("name")
    sub.add_parser("models-needed", help="client files the 3D viewer still needs converted (data/extract_models.py)")
    p = sub.add_parser("revive", help="revive a DEV character")
    p.add_argument("name")

    p = sub.add_parser("datacheck", help="world DB vs client data cross-checks (last run, or --run); "
                                         "`datacheck spell-bonus`: spell_bonus_data vs the client's coefficients")
    p.add_argument("what", nargs="?", choices=["spell-bonus"], help="spell-bonus: the grouped spell_bonus_data report")
    p.add_argument("--realm", required=True)
    p.add_argument("--group", help="spell-bonus: one group, e.g. differs")
    p.add_argument("--spell", type=int, help="spell-bonus: one spell")
    p.add_argument("--run", action="store_true", help="run the checks now (takes ~30 s)")
    p.add_argument("--check", help="one check with all its samples, e.g. item_differs")
    p.add_argument("--samples", type=int, default=5)
    p.add_argument("--history", action="store_true")
    p = sub.add_parser("clientdata", help="which client files were loaded")
    p = sub.add_parser("client", help="headless game client sessions (DEV only, Farsight's service account)")
    csub = p.add_subparsers(dest="action", required=True)
    c = csub.add_parser("list", help="open sessions")
    c = csub.add_parser("open", help="log in (authserver + worldserver) to the character list")
    c.add_argument("--realm", default="dev")
    c.add_argument("--account", help="a DEV test player account: a remote session (Auction House)")
    c.add_argument("--kick", action="store_true", help="log in although the account is in game (kicks it)")
    c = csub.add_parser("chars", help="character list of a session")
    c.add_argument("session", type=int)
    c = csub.add_parser("create", help="create a character through the game protocol")
    c.add_argument("session", type=int)
    c.add_argument("name")
    c.add_argument("--race", type=int, required=True)
    c.add_argument("--class", dest="class_id", type=int, required=True)
    c.add_argument("--gender", type=int, default=0)
    c = csub.add_parser("enter", help="enter the world with a character")
    c.add_argument("session", type=int)
    c.add_argument("name")
    c = csub.add_parser("say", help="send chat: say, yell, guild, officer, party, instance (battleground, dungeon finder) or whisper (--to)")
    c.add_argument("session", type=int)
    c.add_argument("text")
    c.add_argument("--channel", default="say")
    c.add_argument("--to")
    c = csub.add_parser("events", help="what the session saw (chat, login, disconnects)")
    c.add_argument("session", type=int)
    c.add_argument("--since", type=int, default=0, help="ms timestamp")
    c.add_argument("--kind")
    c.add_argument("--limit", type=int, default=100)
    c = csub.add_parser("spells", help="spells the character knows (ids and names)")
    c.add_argument("session", type=int)
    c = csub.add_parser("auras", help="buffs/debuffs on the character, a creature (--spawn N) or every unit seen (--spawn 0)")
    c.add_argument("session", type=int)
    c.add_argument("--spawn", type=int)
    c = csub.add_parser("packets", help="server packet counts, unknown opcodes")
    c.add_argument("session", type=int)
    c = csub.add_parser("logout", help="log out to the character list")
    c.add_argument("session", type=int)
    c = csub.add_parser("close", help="log out and disconnect")
    c.add_argument("session", type=int)
    c = csub.add_parser("mail", help="mail list (remote sessions, or --mailbox SPAWN the character stands at)")
    c.add_argument("session", type=int)
    c.add_argument("--mailbox", type=int)
    c = csub.add_parser("mail-take", help="take money (--money N) or an item (--item-guid G) from a mail")
    c.add_argument("session", type=int)
    c.add_argument("--mail", type=int, required=True)
    c.add_argument("--money", type=int)
    c.add_argument("--item-guid", type=int)
    c.add_argument("--mailbox", type=int)
    c = csub.add_parser("move", help="run to x y z along the server's navmesh path (testing sessions); "
                        "--straight for a straight line")
    c.add_argument("--straight", action="store_true")
    c.add_argument("session", type=int)
    c.add_argument("x", type=float)
    c.add_argument("y", type=float)
    c.add_argument("z", type=float)
    c = csub.add_parser("interact", help="talk to an NPC (gossip) by spawn id or nearest of an entry")
    c.add_argument("session", type=int)
    c.add_argument("--spawn", type=int)
    c.add_argument("--entry", type=int)
    c.add_argument("--approach", action="store_true", help="run to within 3 yards first")
    c = csub.add_parser("face", help="turn to an NPC spawn, or to an orientation in radians")
    c.add_argument("session", type=int)
    c.add_argument("--spawn", type=int)
    c.add_argument("--o", type=float)
    c = csub.add_parser("quest", help="accept or hand in a quest at the NPC last talked to (interact first)")
    c.add_argument("session", type=int)
    c.add_argument("what", choices=["accept", "complete"])
    c.add_argument("quest", type=int)
    c.add_argument("--reward", type=int, default=0, help="item id of the chosen reward")
    c = csub.add_parser("gossip", help="pick a gossip option of the NPC last talked to")
    c.add_argument("session", type=int)
    c.add_argument("index", type=int)
    c.add_argument("--menu", type=int)
    c.add_argument("--code", default="")
    c = csub.add_parser("charter", help="guild charter: buy NAME (at the registrar last talked to), offer PLAYER, "
                        "status, turn-in")
    c.add_argument("session", type=int)
    c.add_argument("what", choices=["buy", "offer", "status", "turn-in"])
    c.add_argument("name", nargs="?", default="")
    c = csub.add_parser("bg", help="battleground queue: join TYPE (id, 32 = random), accept, leave-queue, leave")
    c.add_argument("session", type=int)
    c.add_argument("what", choices=["join", "accept", "leave-queue", "leave"])
    c.add_argument("type", type=int, nargs="?", default=0)
    c = csub.add_parser("cast", help="cast a spell (on an NPC spawn, on yourself, or with no target)")
    c.add_argument("session", type=int)
    c.add_argument("spell", type=int)
    c.add_argument("--target-spawn", type=int)
    c.add_argument("--target-guid", type=int, help="a unit by its full guid (e.g. from .fstest dummy)")
    c.add_argument("--self", dest="target_self", action="store_true")
    c.add_argument("--wait", type=float, default=6.0, help="seconds to wait for the server's answer (longer casts)")
    c = csub.add_parser("equip", help="equip an item from the bags (backpack = bag 255, slots 23-38), or by "
                        "--item id; --to puts it in that equipment slot")
    c.add_argument("session", type=int)
    c.add_argument("slot", type=int, nargs="?", default=0)
    c.add_argument("--bag", type=int, default=255)
    c.add_argument("--item", type=int, help="item id: equip it from wherever it is in the bags")
    c.add_argument("--to", type=int)
    c = csub.add_parser("bags", help="the character's equipment and bags, live (bag 255 = backpack, 19-22 = bags)")
    c.add_argument("session", type=int)
    c = csub.add_parser("guild", help="guild chat from a remote session (--officer for officer chat)")
    c.add_argument("session", type=int)
    c.add_argument("text")
    c.add_argument("--officer", action="store_true")
    c = csub.add_parser("calendar", help="calendar invites of the session's character")
    c.add_argument("session", type=int)
    c = csub.add_parser("rsvp", help="answer a calendar invite")
    c.add_argument("session", type=int)
    c.add_argument("--invite", type=int, required=True)
    c.add_argument("--status", required=True,
                   choices=["accepted", "declined", "tentative", "signed_up", "not_signed_up"])
    c = csub.add_parser("ah-search", help="Auction House search, one page of 50 (remote sessions)")
    c.add_argument("session", type=int)
    c.add_argument("search", nargs="?", default="")
    c.add_argument("--page", type=int, default=0)
    c.add_argument("--quality", type=int)
    c.add_argument("--item-class", type=int)
    c = csub.add_parser("ah-buyout", help="buy out an auction: first call shows the price and a confirm token")
    c.add_argument("session", type=int)
    c.add_argument("--auction", type=int, required=True)
    c.add_argument("--confirm")
    c = csub.add_parser("ah-sell", help="post one stack from the bags: first call shows it and a confirm token")
    c.add_argument("session", type=int)
    c.add_argument("--item-guid", type=int, required=True)
    c.add_argument("--count", type=int, default=1)
    c.add_argument("--bid", type=int, required=True, help="copper")
    c.add_argument("--buyout", type=int, default=0, help="copper")
    c.add_argument("--hours", type=int, default=12, choices=[12, 24, 48])
    c.add_argument("--confirm")
    c = csub.add_parser("ah-bid", help="bid on an auction: first call shows the price and a confirm token")
    c.add_argument("session", type=int)
    c.add_argument("--auction", type=int, required=True)
    c.add_argument("--price", type=int, required=True, help="copper")
    c.add_argument("--confirm")
    p = sub.add_parser("stacked", help="duplicate and stacked spawns")
    p.add_argument("--realm", required=True)
    p.add_argument("--kind", default="creature", choices=["creature", "gameobject"])
    p.add_argument("--map", type=int)
    p.add_argument("--radius", type=float, default=1.0, help="duplicate: same entry within this many yards")
    p.add_argument("--stack-radius", type=float, default=0.3, help="stacked: different entries this close")
    p.add_argument("--limit", type=int, default=50)
    p = sub.add_parser("density", help="spawns per grid cell in a zone (name or area id), or --hotspots")
    p.add_argument("zone", nargs="?")
    p.add_argument("--realm", required=True)
    p.add_argument("--map", type=int)
    p.add_argument("--cell", type=float, default=50.0)
    p.add_argument("--kind", default="creature", choices=["creature", "gameobject"])
    p.add_argument("--hotspots", action="store_true", help="most crowded cells on every map")
    p.add_argument("--min-count", type=int, default=40)
    p.add_argument("--top", type=int, default=20)
    p.add_argument("--grid", action="store_true", help="include every cell (for plotting)")

    p = sub.add_parser("alerts", help="open alerts (--all for history)")
    p.add_argument("--all", action="store_true")
    p.add_argument("--ack", type=int, metavar="ID", help="acknowledge an alert")

    a = ap.parse_args(argv)
    a.pretty = getattr(a, "pretty", False)
    code = 0
    if a.cmd == "status":
        out = call("/api/status")
    elif a.cmd == "players":
        out = call(f"/api/{a.realm}/players", {"bots": 1 if a.bots else 0 if a.no_bots else None})
    elif a.cmd == "player":
        out = call(f"/api/{a.realm}/players/{urllib.parse.quote(a.name)}", {"events": a.events})
    elif a.cmd == "trail":
        out = call(f"/api/{a.realm}/trail/{urllib.parse.quote(a.name)}", {"minutes": a.since / 60})
    elif a.cmd == "events":
        out = call(f"/api/{a.realm}/events", {"type": a.type, "char": a.char, "since": a.after,
                                              "minutes": a.since / 60 if a.since else None, "limit": a.limit})
    elif a.cmd == "wait":
        params = {"type": a.type, "char": a.char, "timeout": a.timeout, "since": a.after,
                  "hp_below": a.hp_below, "hp_above": a.hp_above, "map": a.map, "zone": a.zone,
                  "level_at_least": a.level_at_least, "near": a.near}
        for flag in ("dead", "alive", "online", "offline"):
            if getattr(a, flag):
                params[flag] = 1
        for w in a.where:
            k, _, v = w.partition("=")
            if not k or not _:
                die(f"bad --where {w!r}, use FIELD=VALUE")
            params[k] = v
        out = call(f"/api/{a.realm}/wait", params, timeout=a.timeout + 30)
        code = 0 if out.get("matched") else 1
    elif a.cmd == "logs":
        out = call("/api/logs", {"realm": a.realm, "minutes": a.since / 60 if a.since else None, "since": a.after,
                                 "level": a.level, "source": a.source, "q": a.q, "limit": a.limit})
    elif a.cmd == "maps":
        out = call("/api/maps")
    elif a.cmd == "spawns":
        out = call(f"/api/{a.realm}/spawns", {"map": a.map})
    elif a.cmd == "render":
        png = call(f"/api/{a.realm}/render", {"char": a.char, "map": a.map, "x": a.x, "y": a.y, "radius": a.radius,
                                              "size": a.size, "trail_minutes": a.trail / 60}, raw=True, timeout=60)
        Path(a.out).write_bytes(png)
        out = {"file": str(Path(a.out).resolve()), "bytes": len(png)}
    elif a.cmd == "char":
        if a.part == "profile":
            out = call(f"/api/{a.realm}/character/{q(a.name)}")
        else:
            out = call(f"/api/{a.realm}/character/{q(a.name)}/{a.part}",
                       {"incomplete": 1} if a.incomplete else None)
    elif a.cmd == "achievements":
        out = call(f"/api/{a.realm}/character/{q(a.name)}/achievements", {"incomplete": 1 if a.incomplete else 0})
    elif a.cmd == "chars":
        out = call(f"/api/{a.realm}/characters", {"q": a.query})
    elif a.cmd == "guild":
        out = call(f"/api/{a.realm}/guild/{q(a.name)}")
    elif a.cmd == "ah":
        out = call(f"/api/{a.realm}/ah", {"q": a.query, "house": a.house, "quality": a.quality,
                                          "item_class": a.item_class, "min_level": a.min_level,
                                          "max_level": a.max_level, "item": a.item, "sort": a.sort,
                                          "dir": "desc" if a.desc else "asc", "subclass": a.subclass,
                                          "usable_class": a.usable_by_class, "usable_level": a.usable_level,
                                          "compare": a.compare, "spec": a.spec, "weights": a.weights,
                                          "upgrades_only": 1 if a.upgrades_only else None,
                                          "limit": a.limit})
    elif a.cmd == "ah-history":
        out = call(f"/api/{a.realm}/ah/history/{a.item}", {"days": a.days})
    elif a.cmd == "items":
        out = call(f"/api/{a.realm}/items", {"ids": a.ids})
    elif a.cmd == "calendar":
        out = call(f"/api/{a.realm}/calendar")
    elif a.cmd == "realms":
        out = call("/api/realms")
    elif a.cmd == "pawn":
        out = call("/api/pawn")
    elif a.cmd == "talents":
        out = call(f"/api/talents/{a.class_id}" if a.class_id else "/api/talents")
    elif a.cmd == "cmd":
        out = call(f"/api/{a.realm}/command", method="POST", timeout=90,
                   body={"command": " ".join(a.command), "confirm": a.confirm})
        code = 0 if out.get("ok") or out.get("needs_confirm") else 2
    elif a.cmd == "cmd-allowed":
        out = call(f"/api/{a.realm}/commands/allowed")
    elif a.cmd == "cmd-log":
        out = call("/api/commands/log", {"realm": a.realm, "limit": a.limit})
    elif a.cmd == "why":
        if a.what == "visible":
            if not a.char:
                die("why visible needs --char")
            out = call(f"/api/{a.realm}/why/visible/{a.id}", {"char": a.char, "guid": a.guid,
                       "live": "true" if a.live else None}, timeout=400)
        else:
            out = call(f"/api/{a.realm}/why/{a.what}/{a.id}", {"char": a.char})
    elif a.cmd == "dev":
        base = "/api/dev/snapshots"
        if a.action == "list":
            out = call(base)
        elif not a.name:
            die("needs a snapshot name")
        elif a.action == "save":
            out = call(base, method="POST", body={"name": a.name, "note": a.note}, timeout=600)
        elif a.action == "restore":
            out = call(f"{base}/{q(a.name)}/restore", method="POST", body={"confirm": a.confirm}, timeout=1800)
        else:
            out = call(f"{base}/{q(a.name)}", method="DELETE")
    elif a.cmd == "charsave":
        if a.action == "list":
            out = call("/api/dev/charsaves", {"name": a.name})
        elif not (a.name and a.label):
            die("needs NAME and LABEL")
        elif a.action == "save":
            out = call(f"/api/dev/charsaves/{q(a.name)}", method="POST", body={"label": a.label, "note": a.note}, timeout=120)
        elif a.action == "restore":
            out = call(f"/api/dev/charsaves/{q(a.name)}/{q(a.label)}/restore", method="POST", timeout=120)
        else:
            out = call(f"/api/dev/charsaves/{q(a.name)}/{q(a.label)}", method="DELETE")
    elif a.cmd == "units":
        out = call(f"/api/dev/units/{q(a.name)}", {"entry": a.entry, "radius": a.radius,
                                                  "objects": "true" if a.objects else None})
    elif a.cmd == "questgen":
        if a.what == "job":
            out = call("/api/dev/questgen-job", {"full": "true" if a.full else None})
        elif not a.id:
            sys.exit(f"questgen {a.what}: give the id(s)")
        elif a.what == "quest":
            out = call(f"/api/dev/questgen/{a.id[0]}", {"save": "true" if a.save else None})
        elif a.what == "zones":
            out = call("/api/dev/questgen/zones", {"zones": ",".join(map(str, a.id)), "limit": a.limit}, method="POST")
        else:
            out = call(f"/api/dev/questgen/zone/{a.id[0]}", {"limit": a.limit}, method="POST", timeout=3600)  # big zones take minutes
    elif a.cmd == "questaudit":
        out = call("/api/dev/questaudit" + ("/phases" if a.phases else ""),
                   {"zone": a.zone, "quest": a.quest, "verdict": a.verdict}, timeout=300)
    elif a.cmd == "gaps":
        if a.history:
            out = call("/api/dev/gaps/history", {"gap": a.only[0] if a.only else None, "limit": a.limit})
        else:
            out = call("/api/dev/gaps", {"only": ",".join(a.only) if a.only else None, "ids": "true" if a.ids else None,
                                         "save": "false" if a.no_save else None}, timeout=300)
    elif a.cmd == "bots":
        if a.action == "results":
            out = call(f"/api/{a.realm}/bots/tests", {"since_id": a.since or None, "quest": a.quest, "limit": a.limit})
        elif a.action == "testbots":
            out = call(f"/api/{a.realm}/bots/testbots")
        else:
            if not a.quests:
                die("bots test needs quest ids")
            body = {"quests": a.quests, "bot": a.bot, "race": a.race, "class": a.cls, "prep": a.prep,
                    "keep": a.keep or None, "timeout": a.timeout, "level": a.level}
            job = call(f"/api/{a.realm}/bots/test", method="POST", body=body, timeout=120)["job"]
            if not a.no_wait:
                while job.get("status") == "running":
                    time.sleep(10)
                    job = call(f"/api/bots/test/{job['id']}", timeout=60)["job"]
            out = job
            st = [r.get("status") for r in job.get("results", [])]
            code = 1 if "fail" in st else 2 if any(x not in ("pass",) for x in st) or job.get("status") == "error" else 0
    elif a.cmd == "audit":
        if a.action == "list":
            out = call("/api/dev/audits")
        elif not a.what:
            die("needs a character (run) or an audit id (show)")
        elif a.action == "run":
            queued = []
            for w in a.what:
                name, _, spec = w.partition(":")
                queued.append(call("/api/dev/audit", method="POST", body={
                    "character": name, "spells": a.spell, "casts": a.casts, "spec": spec or a.spec}))
            out = queued[0] if len(queued) == 1 else {"queued": queued}
        elif a.action == "wait":
            # block until every audit has finished; exit 1 when one errored or was interrupted
            final = {}
            for x in a.what:
                while True:
                    r = call(f"/api/dev/audits/{int(x)}", timeout=60)
                    if r.get("status") not in ("queued", "running"):
                        final[int(x)] = {k: r.get(k) for k in ("id", "character", "spec", "status", "error", "summary")}
                        break
                    time.sleep(15)
            out = {"audits": list(final.values())}
            code = 1 if any(v["status"] != "done" for v in final.values()) else 0
        else:
            out = call(f"/api/dev/audits/{int(a.what[0])}", {"flagged": "true" if a.flagged else None}, timeout=60)
    elif a.cmd == "testchar":
        out = call("/api/dev/testchar", method="POST",
                   body={"name": a.name, "level": a.level, "ilvl": a.gear, "spec": a.spec, "gold": a.gold,
                         "race": a.race, "class": a.class_id, "gender": a.gender, "in_game": not a.mail}, timeout=300)
        code = 0 if out.get("ok") or out.get("path") == "in_game" else 2
    elif a.cmd == "gearset":
        out = call(f"/api/{a.realm}/gearset", {"class_id": a.class_id, "race": a.race, "spec": a.spec,
                                               "level": a.level, "ilvl": a.ilvl}, timeout=120)
    elif a.cmd == "game-events":
        out = call(f"/api/{a.realm}/game-events")
    elif a.cmd == "game-event":
        out = call(f"/api/dev/game-events/{a.id}/{a.action}", method="POST")
    elif a.cmd == "reset":
        if a.what == "respawn":
            if None in (a.map, a.x, a.y, a.z):
                sys.exit("respawn needs --map --x --y --z")
            out = call("/api/dev/reset/respawn", {"map": a.map, "x": a.x, "y": a.y, "z": a.z}, method="POST", timeout=120)
        else:
            if not a.name:
                sys.exit(f"reset {a.what} needs a character name")
            out = call(f"/api/dev/reset/{a.what}/{urllib.parse.quote(a.name)}",
                       {"map": a.map, "difficulty": a.difficulty} if a.what == "lockouts" else None,
                       method="POST", timeout=120)
    elif a.cmd == "test":
        if a.action == "scenarios":
            out = call("/api/tests/scenarios")
        elif a.action == "scenario":
            out = call(f"/api/tests/scenarios/{q(a.name)}")
        elif a.action == "run":
            if a.scenario.endswith(".json") or os.path.sep in a.scenario or "/" in a.scenario:
                try:
                    with open(a.scenario, encoding="utf-8") as f:
                        b = json.load(f)
                except (OSError, ValueError) as e:
                    die(f"cannot read {a.scenario}: {e}")
            else:
                b = {"scenario": a.scenario}
            out = call("/api/dev/tests/run", {"wait": int(a.wait)}, method="POST", body=b, timeout=1800 if a.wait else 30)
            if a.wait and out.get("status") != "pass":
                code = 1
        elif a.action == "runs":
            out = call("/api/tests/runs", {"scenario": a.scenario, "status": a.status, "sweep": a.sweep,
                                           "build": a.build, "limit": a.limit})
        elif a.action == "show":
            out = call(f"/api/tests/runs/{a.run}")
        elif a.action == "sweep":
            b = {"confirm": a.confirm, "tags": a.tag, "on_dev": a.on_dev}
            names = list(a.scenario or [])
            if a.from_nightly:
                rep = call(f"/api/tests/nightly/{a.from_nightly}", timeout=60)
                names += [c["scenario"] for c in (rep.get("data", rep) or {}).get("scenarios_changed", [])]
            if names:
                b["scenarios"] = names
            if a.no_restore:
                b["baseline"] = None
            elif a.baseline:
                b["baseline"] = a.baseline
            out = call("/api/dev/tests/sweep", method="POST", body=b, timeout=120)
        elif a.action == "sweep-resume":
            out = call(f"/api/dev/tests/sweeps/{a.sweep}/resume", method="POST", timeout=60)
        elif a.action == "nightly":
            out = call("/api/tests/nightly") if a.list else call(f"/api/tests/nightly/{a.sweep or 'latest'}", timeout=60)
        elif a.action == "sweeps":
            out = call("/api/tests/sweeps", {"limit": a.limit})
        elif a.action == "build-check":
            out = call("/api/dev/tests/build-check", method="POST", timeout=180)
        elif a.action == "pr":
            out = call(f"/api/tests/prs/{a.number}")
        elif a.action == "sweep-show":
            out = call(f"/api/tests/sweeps/{a.sweep}", timeout=60)
        elif a.action == "builds":
            out = call("/api/tests/builds")
        elif a.action == "compare":
            out = call("/api/tests/compare", {"a": a.a, "b": a.b}, timeout=120)
        elif a.action == "coverage":
            out = call("/api/tests/coverage", {"kind": a.kind})
        elif a.action == "issues":
            out = call("/api/tests/issues", {"status": a.status})
        elif a.action == "issue":
            out = (call(f"/api/tests/issues/{a.id}", method="POST", body={"status": a.status}) if a.status
                   else call(f"/api/tests/issues/{a.id}"))
    elif a.cmd == "combat":
        if a.action == "start":
            if not a.characters:
                sys.exit("combat start needs one or more character names")
            out = call("/api/dev/combat/start", method="POST",
                       body={"characters": a.characters, "max_seconds": a.max_seconds})
        elif a.action == "stop":
            out = call("/api/dev/combat/stop", method="POST")
        else:
            out = call("/api/dev/combat")
    elif a.cmd == "feedback":
        if a.what and a.id is None:
            raise SystemExit(f"feedback {a.what} needs an id")
        if a.what == "crash":
            out = call(f"/api/feedback/crashes/{a.id}")
        elif a.what == "screenshot":
            if not a.out:
                raise SystemExit("feedback screenshot ID OUT: give a file to write")
            data = call(f"/api/feedback/screenshots/{a.id}", raw=True)
            Path(a.out).write_bytes(data)
            out = {"screenshot": a.id, "written": a.out, "bytes": len(data)}
        else:
            out = call("/api/feedback", {"days": a.days, "limit": a.limit})
    elif a.cmd == "model":
        out = call(f"/api/{q(a.realm)}/character/{q(a.name)}/model")
    elif a.cmd == "models-needed":
        out = call("/api/models/needed", timeout=120)
    elif a.cmd == "revive":
        out = call(f"/api/dev/revive/{q(a.name)}", method="POST")
    elif a.cmd == "datacheck":
        base = f"/api/{a.realm}/datacheck"
        if a.what == "spell-bonus":
            out = call(f"{base}/spell-bonus", {"group": a.group, "spell": a.spell}, timeout=120)
        elif a.history:
            out = call(f"{base}/history")
        elif a.run:
            out = call(f"{base}/run", {"samples": a.samples}, method="POST", timeout=900)
        else:
            out = call(base, {"check": a.check, "samples": a.samples})
    elif a.cmd == "client":
        b = f"/api/client/sessions/{getattr(a, 'session', 0)}"
        if a.action == "list":
            out = call("/api/client/sessions")
        elif a.action == "open":
            out = call(f"/api/{a.realm}/client/sessions", method="POST", timeout=60,
                       body={"account": a.account, "kick": a.kick})
        elif a.action == "move":
            out = call(f"/api/client/sessions/{a.session}/move", method="POST", body={"x": a.x, "y": a.y, "z": a.z,
                                                                                         "path": not a.straight})
        elif a.action == "interact":
            out = call(f"/api/client/sessions/{a.session}/interact", method="POST",
                       body={"spawn": a.spawn, "entry": a.entry, "approach": a.approach})
        elif a.action == "face":
            out = call(f"/api/client/sessions/{a.session}/face", method="POST", body={"spawn": a.spawn, "o": a.o})
        elif a.action == "quest":
            out = call(f"/api/client/sessions/{a.session}/quest/{a.what}", method="POST",
                       body={"quest": a.quest, "reward": a.reward})
        elif a.action == "gossip":
            out = call(f"/api/client/sessions/{a.session}/gossip", method="POST",
                       body={"index": a.index, "menu": a.menu, "code": a.code})
        elif a.action == "charter":
            out = call(f"/api/client/sessions/{a.session}/charter/{a.what}", method="POST", body={"name": a.name})
        elif a.action == "bg":
            out = call(f"/api/client/sessions/{a.session}/battleground/{a.what}", method="POST", body={"type": a.type})
        elif a.action == "cast":
            out = call(f"/api/client/sessions/{a.session}/cast", method="POST",
                       body={"spell": a.spell, "target_spawn": a.target_spawn, "target_self": a.target_self,
                             "target_guid": a.target_guid, "wait": a.wait})
        elif a.action == "equip":
            out = call(f"/api/client/sessions/{a.session}/equip", method="POST",
                       body={"slot": a.slot, "bag": a.bag, "to": a.to, "item": a.item})
        elif a.action == "bags":
            out = call(f"/api/client/sessions/{a.session}/bags")
        elif a.action == "guild":
            out = call(f"/api/remote/{a.session}/guild", method="POST", body={"text": a.text, "officer": a.officer})
        elif a.action == "calendar":
            out = call(f"/api/remote/{a.session}/calendar")
        elif a.action == "rsvp":
            out = call(f"/api/remote/{a.session}/calendar/rsvp", method="POST",
                       body={"invite": a.invite, "status": a.status})
        elif a.action == "mail":
            out = call(f"{b}/mail", {"mailbox": a.mailbox})
        elif a.action == "mail-take":
            out = call(f"{b}/mail/take", method="POST", body={"mail": a.mail, "money": a.money,
                                                              "item_guid": a.item_guid, "mailbox": a.mailbox})
        elif a.action == "ah-search":
            out = call(f"{b}/ah/search", method="POST", body={"search": a.search, "page": a.page,
                                                              "quality": a.quality, "item_class": a.item_class})
        elif a.action == "ah-sell":
            out = call(f"{b}/ah/sell", method="POST", body={"item_guid": a.item_guid, "count": a.count, "bid": a.bid,
                                                            "buyout": a.buyout, "hours": a.hours, "confirm": a.confirm})
        elif a.action in ("ah-buyout", "ah-bid"):
            out = call(f"{b}/ah/bid", method="POST", body={"auction": a.auction, "confirm": a.confirm,
                                                           "price": getattr(a, "price", None)})
        elif a.action == "chars":
            out = call(f"{b}/characters")
        elif a.action == "create":
            out = call(f"{b}/characters", method="POST", body={"name": a.name, "race": a.race,
                                                               "class_id": a.class_id, "gender": a.gender})
        elif a.action == "enter":
            out = call(f"{b}/enter", method="POST", body={"name": a.name}, timeout=60)
        elif a.action == "say":
            out = call(f"{b}/chat", method="POST", body={"channel": a.channel, "text": a.text, "to": a.to})
        elif a.action == "events":
            out = call(f"{b}/events", {"since": a.since, "kind": a.kind, "limit": a.limit})
        elif a.action == "spells":
            out = call(f"{b}/spells")
        elif a.action == "packets":
            out = call(f"{b}/packets")
        elif a.action == "auras":
            out = call(f"{b}/auras", {"spawn": a.spawn})
        elif a.action == "logout":
            out = call(f"{b}/logout", method="POST", timeout=60)
        else:
            out = call(b, method="DELETE", timeout=60)
    elif a.cmd == "clientdata":
        out = call("/api/clientdata", timeout=120)
    elif a.cmd == "stacked":
        out = call(f"/api/{a.realm}/spawns/stacked", {"kind": a.kind, "map": a.map, "radius": a.radius,
                                                      "stack_radius": a.stack_radius, "limit": a.limit}, timeout=300)
    elif a.cmd == "density":
        if a.hotspots:
            out = call(f"/api/{a.realm}/density/hotspots", {"kind": a.kind, "cell": a.cell,
                                                            "min_count": a.min_count, "limit": a.top}, timeout=300)
        else:
            if not a.zone and a.map is None:
                die("give a zone (name or area id) or --map")
            out = call(f"/api/{a.realm}/density", {"zone": a.zone, "map": a.map, "cell": a.cell, "kind": a.kind,
                                                   "top": a.top}, timeout=300)
            if not a.grid:
                out.pop("grid", None)
    elif a.cmd == "alerts":
        out = call(f"/api/alerts/{a.ack}/ack", method="POST") if a.ack else call("/api/alerts", {"all": int(a.all)})
    print(json.dumps(out, indent=2 if a.pretty else None, separators=None if a.pretty else (",", ":"),
                     ensure_ascii=False))
    sys.exit(code)


if __name__ == "__main__":
    main()
