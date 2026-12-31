# Phase 8: test runner, sweeps, build compare, coverage, known issues, combat log

Admin only, **DEV realm only** (the `[devtools]` realm): `runner.py` and `combat.py` refuse any other
realm themselves, so every caller (CLI, API, web page, the nightly scheduler) gets the same answer.

## Owner decisions (2026-12-13)

| Question | Decision |
|---|---|
| Combat log: per-spell data needs the spell, which `OnDamage`/`OnHeal` don't have | Add one core hook, `UnitScript::OnCombatLog`, called by the combat log senders (fork PR) |
| Known issues on GitHub | The backend opens and updates them itself, with the feedback worker's issues token |
| Feedback upload API fold-in | Farsight reads its tables (read-only) and shows them beside known issues; the API and the launcher stay as they are |
| Overnight sweeps | Nightly, restoring a baseline DEV characters snapshot first |

## Scenarios

JSON files in `runner/scenarios/` (or `[runner] scenarios_dir`), or posted whole to the API.

```json
{"name": "quest-northshire-warrior",
 "description": "what it checks, one line",
 "tags": ["quest", "northshire", "smoke"],
 "covers": [{"kind": "quest", "id": 28766}, {"kind": "npc", "id": 197}],
 "nightly": true,
 "character": {"name": "Fsquest", "race": 1, "class": 1},
 "steps": [{"do": "gm", "command": "quest remove 28766"},
           {"do": "interact", "entry": 197, "approach": true},
           {"do": "quest", "action": "accept", "quest": 28766},
           {"do": "wait", "event": {"type": "quest_accept", "quest": 28766}, "timeout": 10}]}
```

- `character`: a name (an existing character of Farsight's own account, logged in), or an object
  for `testchar` (created through the game protocol on Farsight's account when it doesn't exist:
  `name`, `race`, `class`, `gender`, `level`, `gear` (item level), `spec`, `gold`). Leave it out for
  Farsight's GM character.
- `covers`: what a pass or fail says something about (`quest`, `spell`, `boss`, `dungeon`, `npc`,
  `item`, `zone`, `feature`), for the coverage map.
- `nightly: false` keeps a scenario out of sweeps.
- `github: false`: its failures stay in Farsight's known issues, no GitHub issue is opened (the `boss-*` scenarios:
  a failure needs a look first).

Steps (every step may have `expect` (`{key: value}` the step's result must have; a list means "one
of"), `continue: true` (go on after a failure) and `must_work: true` (a step that can't run is a fail,
not an error)):

| `do` | Fields | What |
|---|---|---|
| `enter` | `character` | log in as another character of Farsight's account |
| `testchar` | as `character` above | create/prepare a test character and switch to it |
| `gm` | `command`, `target` (character), `wait`, `expect_output`, `refuse_output` | a GM command typed in game by the test character (`.` added). Without `wait` it returns as soon as the server has run the command (2026-12-18: a played-time request sent after it is answered only after the command, so its output is in; quest tests run about twice as fast); commands whose effect comes later (`.go`, `.tele`, `.save`, `.respawn`, `.npc`, `.gobject`, `.summon` ...) keep a fixed 1.5 s, and `wait` always waits that long |
| `cmd` | `command`, `expect_output`, `refuse_output` | a console command over RA (DEV) |
| `move` | `x`, `y`, `z`, `straight` | run there along the navmesh |
| `interact` | `spawn` or `entry`, `approach` | talk to an NPC (by `entry` also one that a script summoned) |
| `spellclick` | `spawn` or `entry`, `approach` (default true), `wait` (2 s) | spell click an NPC (a launcher, a vehicle to board), as a right click on it |
| `areatrigger` | `id`, `enter` (default true), `wait` (1 s) | report a client area trigger (AreaTrigger.dbc), as the client does on walking in; stand in it first |
| `use_item` | `item` (entry), target `spawn` or `entry` (nearest live one) or `self`, `cast_wait` (8 s), `wait` (2 s), `allow_fail` | use an item from the backpack or a bag (CMSG_USE_ITEM, after a `.save` to find its slot): fails unless the server answers with the cast (`spell_go`); the result has `result` (`cast` or the cast/equip error) |
| `use_object` | `entry` or `spawn` (nearest live game object within `radius`, 60), `spell` (cast this opening spell on it: 6478 quest objects and chests, 2575 veins), `take`, `loot` (true/false: a loot window must / must not come), `approach`, `cast_wait`, `wait`, `allow_fail` | click a game object (CMSG_GAME_OBJ_REPORT_USE) or open it with a spell, read its loot window, take the items |
| `follow` | `entry` (the NPC), `quest` (or `until` {id, status}, default complete), `timeout` (600 s), `dist` (6 yd), `defend` (true), `lead` {x, y, z}, `lost_timeout` (20 s) | escorts and scripted events: each 1.5 s put the character back next to the NPC when further than `dist` (GM teleport), and with `defend` kill (`.die`) creatures hostile to the character (FactionTemplate.dbc, as `IsHostileTo`) that are in combat within 20 yd of it, until the quest status matches. With `lead` (a follower NPC: FollowerAI) the character instead walks to that point in 40 yd legs (navmesh path), waiting for the NPC to keep within 15 yd. Fails when the NPC is gone for `lost_timeout` |
| `vehicle` | `action`: `wait` (`timeout` 15 s), `drive` (`x`, `y`, `z`, `speed` 7), `cast` (`slot` 1-8 or `spell`, `spawn` target, `cast_wait`, `allow_fail`), `exit` | vehicles the character controls (after a `spellclick` or a script; SMSG_CLIENT_CONTROL_UPDATE tells the client): wait until it controls one; drive it (the vehicle's own movement packets, straight legs of up to 250 yd); cast its action bar spell (creature_template spell1-8 of the vehicle); leave it (CMSG_REQUEST_VEHICLE_EXIT). Example: `runner/scenarios/vehicle-12680.json` (Grand Theft Palomino: click a Havenshire Stallion, drive it 200 yd to Salanar, cast its slot 1 Deliver Stolen Horse; passes on DEV 2026-12-17). A vehicle spell's `spell_go` names the vehicle as the caster, so `cast` may say `no_answer` when it worked: check the result (quest, aura) after |
| `gossip` | `index`, `menu`, `code` | pick a gossip option |
| `quest` | `action` (`accept`/`complete`), `quest`, `reward` (item id), `entry` + `offer_wait` (s) | accept or hand in at the NPC talked to last; fails unless `ok` (or give `expect`). With `entry` and `offer_wait`, a scripted NPC that offers or takes the quest itself (a private copy: Doc Zapnozzle 36608) is retried at every live creature of that entry until the quest is in the log (accept) or has left it (complete) |
| `hurt` | `entry`, `pct` (15), `radius` (60), `max_hits` (4), `wait` (2 s) | duels and sparring partners that give the credit from a health event, not on death: auto attack the nearest live one (so the character is its victim), then read its exact health (`.npc info`) and `.damage` it to a few percent under `pct` in one hit (up to `max_hits` 4 tries); fails if the hit killed it (a kill is not the health event), passes when it is under `pct` % or gone (despawned after giving the credit); `quest` (questgen sets it when the credit is the quest's only objective) is not used yet. Faster variants (a single engage, stepping into melee range, rounds until the quest credit) were tried on 2026-12-18 and never got Master Li Fei's health event: he evades and regenerates between blows, and only this slower engage-hit-engage pattern gets it (about 35-50 s) |
| `boss` | `entry`, `observe` (30 s), `phases` ([70, 45, 20] % health), `phase_wait` (12 s), `loot` (true), `encounter` (true), `allow` (problem codes) | a boss fight, alone in god mode: pull it with an auto attack, count the spells it and its adds cast, bring its health down in stages, kill it, then check that the instance recorded the fight as started and done and open the corpse (nothing is taken). Lists every problem, not only the first: `evaded`, `survived`, `no_casts`, `no_start`, `no_done`, `no_loot`, `loot_flood` (more than `max_items`, 8, on the corpse). `clear`: entries to kill before the pull (Rattlegore's Boneweavers), then `clear_wait` 8 s; `finish`: entries to kill when it won't die (Chillheart's phylactery). The result has the casts per stage (`entry:spell`), what the boss said and the loot. It says nothing about difficulty or mechanics that need a group. `tools/bossgen.py MAP...` writes a scenario per spawned boss (`boss-<map>-<name>`, not nightly) |
| `difficulty` | `value` (1 normal, 2 heroic, 8 challenge; raids 3-7, 14) | choose the dungeon or raid difficulty, outside the instance (`tools/bossgen.py MAP... --heroic` writes heroic boss scenarios) |
| `cast` | `spell`, `target_spawn` or `target_entry` (+ `range`, default 40; `summoned`: true for a creature a script summoned), `self` | cast (turning to the target first); `target_entry` picks the nearest living creature of that entry from the live feed, since creatures roam away from their spawn point; `wait` (default 6 s) for the server's answer; fails on a cast error or no answer unless `expect` is given; the step result has the server's `hits` and `misses` |
| `equip` | `slot`, `bag`, `to`, or `item` (entry, its bag and slot looked up live) | equip an item |
| `offline` | `gm` (a console command or a list; `{char}` is the test character's name), `wait` (1 s), `allow_fail` | log the test character out, wait until the DB says it is offline, run the console (RA) commands on it, log back in (#15): bugs that only show after an offline change, e.g. `runner/scenarios/plate-at-login.json` (`character level {char} 45`, then `knows: [750]` Plate Mail) |
| `wait_chat` | `entry` or `sender`, `contains`, `to_me`, `timeout` (60 s) | an NPC chat line since the test began (#14): `entry` from the sender's guid, `to_me` = addressed to the test character (receiver guid, or its name in the text). Example: `runner/scenarios/chat-edna-greeting.json` |
| `bot_quest` | `quest`, `bot` or `race` (+ `class`), `level`, `prep` (default on with `race`), `timeout` (1800 s), `keep` | a playerbot plays the quest for real (#17): queues `.playerbots test quest <id> [bot] [prep]` over RA and waits for its row in the characters DB's `playerbots_test_results` (mod-playerbots, mod-tester-playerbots#4). `race` reuses a test bot of that race (and class) or makes one with `.playerbots testbot add` and removes it afterwards unless `keep`; `level` raises it first; `prep` rewards the earlier quests of the chain and teleports it to the giver. PASS passes, FAIL fails (with the step reached and the objective counts), SKIPPED (e.g. script-only credit) is an error; on timeout the test is stopped. Examples: `runner/scenarios/bot-quest-13560.json`, `-14071`, `-14204` (SkyFire_548#273) |
| `wait` | `event: {type, ...filters}` or `state: {...}`, `char`, `mine`, `timeout` | the wait API (Phase 2) inside a test; fails on timeout |
| `check` | `player: {state conditions}`, `quest: {id, status}`, `item: {id, at_least}`, `equipped: {slot, item}` (item 0 = empty), `event: {type, ...}`, `knows: [spell ids]`, `combat: {damage_done_at_least, healing_done_at_least, dps_at_least, kills_at_least, spells: [ids with at least one hit], periodic_at_least: {spell: ticks}, deaths}` | assert on the live feed (quests in the log), the character's live state from mod-farsight `GET /v1/player` (quests rewarded, bags and equipment; fork PR #833), or, without it, the characters DB after a console `saveall` (polled), or the run's events. A quest that was already rewarded when the test began and not handed in by it fails as "rewarded before the test", unless the check has `quest: {..., before: true}` |
| `sleep` | `seconds` | wait (at most 300) |
| `combatlog` | `on` (default true), `characters` | start/stop the combat log capture for the test character (+ others) |

A run is `pass`, `fail` (an expectation was not met) or `error` (a step couldn't run, the realm went
down, or its build changed during the run). One run at a time (they share Farsight's GM session).

### Class tests

`class-<class>.json` (all 10: warrior, paladin, hunter, rogue, priest, deathknight, shaman, mage, monk, druid) run each class's
level 90 test character (no spec) at the Stormwind level 85 training dummy (spawn 30886): check the
basic spells are known, cast them, and check every one hit in the combat log. Notes:
- Judgment needs a seal (client data: caster aura state 5), so the paladin casts Seal of Truth first.
- The death knight learns Death Gate first: without it `.go` can't take a DK out of Acherus.
- The rogue waits for energy between Sinister Strikes; mana classes wait for over 50% mana.
- No DoT ticks are required: dummies drop DoTs when nothing else hits them (fork issue #640);
  `dummy-dot-ticks` checks exactly that and fails until it is fixed.
- The warrior Charges from 14 yd, then gets rage from `.modify rage 100` (Charge's rage is below Heroic Strike's cost).
- Fswarrior and Fsdruid are on the second GM test account, FARSIGHT2: FARSIGHT is at the realm's 11-character cap. Farsight's client
  picks the account that owns each character (`[client] extra_gm_credentials_files`).

## What a run records

`test_runs` in Farsight's SQLite: scenario, sweep, actor, start/end, status, **build** (`rev` and
`branch` from mod-farsight's `/v1/health`), failing step, error, signature, every step's result and
time, the realm's error log lines during the run (Phase 2 log tailer: "attached to the active test
run"), the combat summary and what it covers. `test_coverage` has one row per covered item per run.

## Build compare

`farsight test compare A B` takes the latest result of every scenario on each build (revision
prefixes), lists the ones whose result changed (`fixed`, `regressed`, `changed`) and the commits
between the builds (`git log A..B` in `[runner] src_dir`, fetched once if a revision is missing).

## Known issues

A failing run's signature is `scenario|step|do|error` with numbers replaced by `#`, so the same bug
on another day or build lands in the same known issue. A pass resolves the scenario's open known
issues. `ignored` hides one.

GitHub (`[issues] repo`, on: `Willzman/SkyFire_548`, label `farsight-test`): an issue is opened once a
signature has failed `min_failures` times (2), commented on when it fails on a new build, closed
when the scenario passes and reopened if it fails again. The repository is public, so the issue has
only the scenario, its description, the step, the error, builds and counts: never log lines,
accounts or anything else from the run. The token is the feedback worker's `issues_token` (read from
its config when needed, never logged or returned), or `[issues] token_file`.

## Sweeps

`farsight test sweep --confirm` (or the nightly scheduler at `[runner] sweep_time`, server local time,
02:40 by default so it is done before the 04:30 backup): closes Farsight's client sessions on DEV,
restores the `[runner] sweep_baseline` DEV snapshot (the restore saves the current state first and
restarts the DEV worldserver), waits for the realm, then runs every nightly scenario (or those with
`[runner] sweep_tags`). A sweep with failures raises a `test_sweep` alert. `farsight test sweep-show
ID` lists its runs and compares it with the previous sweep on another build. With no baseline
snapshot the nightly sweep runs without a restore and raises an alert saying so.

**Reruns** (`[runner] sweep_rerun_failed = true`, `sweep_rerun_max = 60`; 2026-12-20, #18): after the last
test, each test that failed or errored (realm trouble aside) runs once more on its own. A pass marks the failed
run `flaky` (column `test_runs.flaky`): the failure came from test order or timing, not from the build. The
sweep summary counts them as `flaky`, the nightly report lists them as `kind: flaky`. Known issues see both runs
(the pass resolves the issue, a second failure counts towards filing it).

**Resume** (`[runner] sweep_resume = true`, the default; 2026-12-17): a sweep saves its plan (the
scenario list, baseline, and whether DEV is to be put back). When the Farsight backend restarts during a
sweep (a deploy), it carries on at the next start: it waits for the realm, skips the tests the sweep already
finished on the current DEV build, runs the rest, then puts DEV back as planned. A nightly sweep keeps its
time budget from its first start. `farsight test sweep-resume ID` does the same by hand for an interrupted
sweep. Sweeps from before the change have no plan and can't resume.

**Realm restarts and new builds mid-sweep** (2026-12-18): a test that errors because the realm was down
or restarting (connection refused, RA closed, the realm went down or its build changed during the run, the
backend restarted) is not a result: the sweep waits for the realm (up to 15 min) and runs it again (twice at
most), the note says so, and such errors never become known issues or count as finished on resume. When the
DEV build changes during a sweep, the tests it already finished on the old build are queued again at the end.
The sweep's `summary` is kept up to date after every test: each scenario's latest result by status, `tests`
(scenarios with a result) and `runs` (every run, reruns included).

**Put back afterwards** (`[runner] sweep_put_back = true`, the default): before restoring the
baseline the sweep saves DEV as snapshot `sweep-before`, and after the tests it restores that, so
whatever players and bots did on DEV that day survives (a second worldserver restart). If putting it
back fails the sweep raises an error alert naming the snapshot to restore by hand. Checked
2026-12-13: a mail sent after the baseline was taken and every test character's position and money
were identical before and after a sweep.

The baseline only has to get the **test characters** right (Farsight's account: levelled, geared,
their scenario setup); everyone else is put back anyway. Each scenario also resets its own state
(teleport, `cooldown`, `combatstop`, `quest remove`). Refresh it when test characters are added or
changed: `farsight dev snapshot delete sweep-baseline`, then
`farsight dev snapshot save sweep-baseline --note "nightly sweep baseline"`.

Keep scenarios independent of each other's order: a warlock kill once left the next Corruption cast
silently dropped (fork issue #637), so the kill test uses the shaman.

## Combat log capture

Core: `UnitScript::OnCombatLog(source, target, CombatLogEntry)` (`ScriptMgr.h`), called once per
combat log line clients see: `SendSpellNonMeleeDamageLog`, `SendPeriodicAuraLog` (periodic damage and
heals), `SendAttackStateUpdate` (melee/ranged auto attacks, with misses, dodges, parries),
`SendSpellMiss`, and `HealBySpell` after `SendHealSpellLog`.

mod-farsight: `Farsight.CombatLog.Enable = 1` (DEV only; off by default) enables
`GET /v1/combat/start?guids=...&max_seconds=`, `/v1/combat`, `/v1/combat/stop`. While a capture runs
it aggregates, for up to 20 characters and their pets/totems/guardians, per direction (done/taken),
kind (damage/heal/miss), spell and miss type: count, hits, crits, periodic ticks, amount, overkill or
overheal, absorb, resist, block, biggest hit; plus each character's first/last line and every target
it damaged (first/last hit, damage). It stops itself after `max_seconds`. No game state changes.

Backend (`combat.py`): DPS/HPS over each character's active time, damage taken per second, crit %,
spells sorted by amount with their share, misses by type, deaths from the feed, and kills with
time to kill per creature (first hit by a tracked character to the killing blow, a line with
overkill, so pet and totem kills count too; the feed's `kill` event covers anything the capture missed).

Writing combat scenarios: start with `gm combatstop` and a few seconds' sleep after logging in (a
warlock's pet is still being summoned for a moment, and casts sent then were dropped without an
error), and for a caster that needs mana, `wait` with `state: {in_combat: false, power_above: 90}`.
DoTs often tick under another spell id (Corruption 172 ticks as 146739).

## Player feedback (read-only)

`farsight feedback` / `GET /api/feedback`: the launcher's bug reports, crash groups and Lua error
groups (auth DB tables of the fork's `tools/feedback`), read with Farsight's SELECT-only user, with
their GitHub issue numbers. The upload API and its GitHub worker stay as they are.

## Screenshots and crash logs (done 2026-12-13)

The in-game add-on and the launcher already send Lua errors, screenshots and crash logs to the
feedback system; the owner kept its upload API and launcher as they are. Farsight now shows them:
the Tests page's feedback tab has each report's screenshots as thumbnails and a button per crash that
opens its log; `farsight feedback screenshot ID OUT` and `farsight feedback crash ID` do the same from
the CLI. Files are only served from `feedback_files_dir` (default `~/skyfire/feedback/files`).
