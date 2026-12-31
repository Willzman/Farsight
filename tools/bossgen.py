"""Write one `boss` scenario per spawned boss of an instance (docs/PHASE8.md, step `boss`).

    python tools/bossgen.py 959 960 961 ... [--heroic | --difficulty=N] [--force]      (map ids; reads the world DB through ~/.my.cnf)

A boss is a spawned creature whose ScriptName starts with "boss_". Existing files are left alone (they may
have been tuned by hand: `allow`, `loot`, `encounter`) unless --force. The scenarios are `nightly: false`: a fight takes
one to two minutes. Run them with `farsight test run boss-<map>-<name>`.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "runner" / "scenarios"
SKIP = {23682, 40788, 49045}       # Headless Horseman: only during Hallow's End; Mindbender Ghur'sha: Erunak's test finishes him; Augh: after Lockmaw's death
# what a boss needs before or besides the plain fight (step options of `boss`)
EXTRA = {
    58633: {"finish": [58664]},             # Instructor Chillheart: her phylactery holds her soul
    59153: {"clear": [59193]},              # Rattlegore: not attackable while a Boneweaver lives
    62205: {"radius": 250},                 # Wing Leader Ner'onok flies to the far end of the bridge
    56541: {"loot": False, "allow": ["survived"]},      # Master Snowdrift and Taran Zhu yield: their loot is in a chest
    56884: {"loot": False, "allow": ["survived"]},
    62442: {"before_wait": 45, "allow": ["survived"]},      # Tsulong flies down first; he, Lei Shi and Immerseus are
    62837: {"observe": 15, "phase_wait": 5},    # Shek'zeer charms a lone tank after 5 Eyes of the Empress: a wipe
    60999: {"observe": 15, "phase_wait": 4},    # Sha of Fear sends players off the terrace (~30 s): a lone one leaves nobody
    62983: {"allow": ["survived"]}, 71543: {"allow": ["survived"], "chest_wait": 30,
        "split": [71604, 71603], "heal": [71604]},    # Immerseus splits into puddles until his corruption is gone
        # freed, not killed
    71889: {"allow": ["no_casts"]},         # the Spoils: the crates' guards fight
    68065: {"allow": ["no_casts"]},         # Megaera: her heads cast, not her body
    61243: {"loot": False},                # Gekkan: his loot is in the Ancient Mogu Treasure
    # Erunak is freed at 50%, then Mindbender Ghur'sha fights
    40825: {"phases": [70, 48], "phase_wait": 25, "finish": [40788], "kill_tries": 0, "allow": ["evaded", "survived"], "loot": False},
    43612: {"phases": [70, 49, 20], "phase_wait": 40, "adds": [43927]},      # Barim: the Harbinger of Darkness fights in between
    54432: {"phases": [70, 45, 20, 6], "allow": ["survived"]},      # Murozond gives up below 8%
    # councils: each lies at 1 health until all are down, one of them has the loot
    69131: {"finish": [69132, 69134, 69078, 69131]}, 69132: {"finish": [69131, 69134, 69078, 69132]},
    69134: {"finish": [69131, 69132, 69078, 69134]}, 69078: {"finish": [69131, 69132, 69134, 69078]},
    68905: {"finish": [68904, 68905]}, 68904: {"finish": [68905, 68904]},
    56637: {"clear": [56862, 56927, 57097, 59684], "clear_wait": 15, "radius": 200},   # Ook-Ook comes after 40 dead hozen
}
# encounter number of a boss that only fights once every earlier one of its raid is done
AFTER = {60009: 1, 60143: 2, 60984: 3, 60701: 3, 60708: 3, 60709: 3, 60710: 3, 60410: 4, 60399: 5, 60400: 5,     # Mogu'shan Vaults
         62543: 1, 62164: 2, 62397: 3, 62511: 4, 62837: 5,      # Heart of Fear
         62442: 1, 62983: 2, 60999: 3}                                  # Terrace of Endless Spring
AFTER |= {53494: 4, 52571: 5, 52409: 6,      # Firelands: Baleroc, Staghelm, Ragnaros
          55312: 1, 55308: 1, 55689: 3}          # Dragon Soul: Yor'sahj, Zon'ozz, Hagara
# where the fight takes place, for a boss that leaves its spawn first: he lands on his platform, 260 yards away
MOVES = {62442: "-1017.8 -3035 13.5"}                                  # Tsulong
# loot in a chest instead of on the corpse: (normal and raid finder, heroic)
CHEST = {60410: (214383, 214384),                                                       # Elegon
         62442: (215356, 215357), 62983: (213076, 213075),                              # Tsulong, Lei Shi
         68065: (218805, 218806), 69473: (218997, 218997),                              # Megaera, Ra-den
         71543: (232092, 233028), 71734: (232164, 233029), 71889: (232166, 233030)}     # Immerseus, Sha of Pride, Spoils
HEROIC = "--heroic" in sys.argv             # boss-<map>-<name>-heroic: difficulty 2, level 90
RAIDS = {669, 671, 720, 754, 757, 967, 996, 1008, 1009, 1098, 1136}       # 3 / 4: 10 / 25 normal, 5 / 6: heroic, 7: raid finder
CATACLYSM = {568, 643, 644, 645, 657, 669, 670, 671, 720, 754, 757, 967, 725, 755, 859, 938, 939, 940}      # heroic at level 85
SUFFIX = {1: "", 2: "-heroic", 3: "", 4: "-25", 5: "-10h", 6: "-25h", 7: "-lfr", 8: "-challenge"}
DIFF = next((int(a.split("=")[1]) for a in sys.argv if a.startswith("--difficulty=")), 2 if HEROIC else 0)


def rows(sql: str, db: str) -> list[list[str]]:
    r = subprocess.run(["mysql", "-N", "-B", db, "-e", sql], capture_output=True, text=True, check=True)
    return [line.split("\t") for line in r.stdout.splitlines()]


def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    maps = [int(a) for a in args]
    if not maps:
        sys.exit(__doc__)
    done = 0
    for m, entry, name, x, y, z, loot, level, mask in rows(
            "SELECT c.map, ct.entry, ct.name, MIN(c.position_x), MIN(c.position_y), MIN(c.position_z), MIN(ct.lootid), MIN(ct.maxlevel), "
            "BIT_OR(c.spawnMask) "
            "FROM creature c JOIN creature_template ct ON ct.entry = c.id WHERE c.map IN (%s) AND c.spawnMask <> 0 "
            "AND ct.ScriptName LIKE 'boss\\_%%' GROUP BY c.map, ct.entry, ct.name HAVING COUNT(*) = 1 "
            "ORDER BY c.map, ct.entry" % ",".join(map(str, maps)), "world_dev"):
        if int(entry) in SKIP:
            continue
        raid = int(m) in RAIDS
        diff = DIFF or (3 if raid else 1)
        if not int(mask) >> diff & 1:       # not there on this difficulty (Ra-den: heroic only)
            continue
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower().replace("'", "")).strip("-")
        f = OUT / f"boss-{m}-{slug}{SUFFIX[diff]}.json"
        if f.exists() and "--force" not in sys.argv:
            continue
        boss = {"do": "boss", "entry": int(entry), "observe": 30, "phases": [70, 45, 20], "phase_wait": 12,
                "max_items": 5, **EXTRA.get(int(entry), {})}
        if raid:
            boss.setdefault("radius", 200)  # they fly and change platforms (Zor'lok)
            boss["force"] = True            # raid bosses wait for their trash; the trash is not what is tested
        if int(entry) in AFTER:
            boss["before"] = [f"instance setbossstate {i} 3" for i in range(AFTER[int(entry)])]
        if int(entry) in MOVES:
            boss.setdefault("before", []).append(f"go xyz {MOVES[int(entry)]} {m}")
        if raid:
            boss["max_items"] = 10          # 25 players: 6 items, a few tokens and a quest or legendary piece
        if diff != 1:
            boss["min_level"] = 85 if int(m) in CATACLYSM else 90
        if int(entry) in CHEST:
            boss["chest"] = CHEST[int(entry)][diff in (5, 6)]
        elif int(loot) == 0:
            boss["loot"] = False
        # a level 90 kills a level 31 boss with its first swing: a bare character two levels above it instead
        low = int(level) < 85 and diff == 1
        char = {"name": "Fsbosslow", "race": 1, "class": 1, "level": int(level) + 2} if low else "Fswarrior"
        who = "Fsbosslow" if low else "Fswarrior"
        home = {"do": "gm", "command": "go xyz -8716.6 366.5 101.0 0", "wait": 4}
        f.write_text(json.dumps({
            "name": f.stem,
            "description": f"{name} ({entry}, map {m}) alone in god mode: pulled, watched, brought down in stages and "
                           "killed; it casts, the instance records the fight, the corpse has loot.",
            "tags": ["boss", "raid" if raid else "dungeon", f"map-{m}"],
            "covers": [{"kind": "boss", "id": int(entry)}, {"kind": "dungeon", "id": int(m)}],
            "nightly": False,
            "github": False,
            "character": char,
            "steps": [
                {"do": "group", "action": "leave"}, home,
                {"do": "gm", "command": "revive", "target": who},
                {"do": "gm", "command": "gm off"}, {"do": "gm", "command": "cheat god on"},
                {"do": "gm", "command": "instance unbind all", "target": who},
                {"do": "difficulty", "value": diff},
                *([{"do": "gm", "command": "gm on"}] if raid else []),      # a raid lets a lone player in only as GM
                {"do": "gm", "command": f"go xyz {float(x) + 3:.1f} {float(y):.1f} {float(z) + 0.5:.1f} {m}", "wait": 6},
                {"do": "wait", "state": {"map": int(m)}, "timeout": 20},
                {**boss, "continue": True}, home,
                {"do": "gm", "command": "cheat god off"}],
        }, indent=2) + "\n")
        done += 1
        print(f.stem)
    print(f"{done} written")


if __name__ == "__main__":
    main()
