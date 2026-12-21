# Testing toolkit 2

Six additions (2026-12-13), all admin only and DEV only, built so the agent can test fixes without the owner
in game. Endpoints and CLI: `docs/API.md`, "Testing toolkit 2". Scenario format: `docs/PHASE8.md`; the new
steps and checks are below.

## 1. Character saves

A saved state of one of Farsight's own test characters, restored exactly: same guid, same account, every
table the server's `pdump` covers (bags, quests and their objective counts, reputation, spells, talents,
achievements, currencies, transmog). Saving logs the character out; restoring logs it out, erases it and
loads the dump back, through the worldserver's own GM commands (`pdump write`, `character erase`,
`pdump load`), so Farsight writes nothing to the game databases itself. Only characters on Farsight's GM
accounts; everyone else's are refused.

Needs fork PR #644 on the realm (same-guid loads, the missing quest/research/transmog tables, the per-realm
character limit, and `character erase` cleaning every table).

Scenario use:
- `"character": {"name": "Fsquest", "restore": "clean"}`: start every run from the save.
- Steps `{"do": "save", "label": "x"}` and `{"do": "restore", "label": "x"}` (optional `name`).

## 2. Auras

The headless client parses SMSG_AURA_UPDATE (5.4.8 layout) and keeps the auras of every unit it sees:
spell, caster, stacks, duration left, amounts. `aura_applied` / `aura_removed` events are raised for the
character's own auras and the ones it casts.

Checks: `{"do": "check", "aura": {...}}` and `{"do": "wait", "aura": {...}, "timeout": 3}` with:
- `on`: `self` (default), `target` (the creature the last `cast` step hit), or `spawn` with `entry`/`range`;
- `spell`;
- `present` (default true), `mine`, `stacks`, `stacks_at_least`, `left_at_least_s`.

`aura-self-buff` shows how to use it. `dummy-dot-aura` is the regression test for #640: the training
dummy drops a DoT in the same moment it lands.

## 3. Spell audit

`farsight audit run Fsmage` casts each damage and heal spell the character knows (its own class, not
passives) at the Stormwind training dummy. Each cast gets its own combat log capture. For every direct
or periodic effect, it compares the non-crit value per hit or tick with the client data, at the
character's level and saved stats:

- base: `gtSpellScaling[class][level] x SpellEffectScaling` coefficient, with its variance (scaled
  spells), or base points + points per level + dice;
- plus `EffectBonusMultiplier x` spell power (magic) or attack power (physical; `SpellCategories`
  damage class);
- the formulas follow the server's `SpellEffectInfo::CalcValue`, which follows the client data.

Talents, mastery, spec passives and buffs add to that, so a ratio of 1.0–1.6 is normal. A ratio
below 0.8 or above 2.0 is flagged, and so is a cast that fails or does nothing. Physical and weapon
effects are reported but not flagged (the dummy's armor and weapon damage aren't modelled).

Cooldown check: when the client data gives a cooldown of 2 s or more, an immediate second cast must be
refused.

Casts use `.cheat power` and `.cheat casttime` (turned off afterwards).

Spell power is `character_stats.spellPower` (gear only: SkyFire saves `GetBaseSpellPowerBonus()`) plus
intellect − 10 for classes with mana, as `Unit::SpellBaseDamageBonusDone` does. Only the spell's own
combat-log lines are compared, and only clean ones (all ticks without crits, or one non-crit direct hit);
a spell with nothing clean to compare is `no_data`. Casts wait out the global cooldown. Checked on
2026-12-13: the level 90 mage's Cone of Cold, Fire Blast and Frostfire Bolt hit exactly the client-data
value (ratio 1.00), Ice Lance 1.20.

The server prefers the world DB's `spell_bonus_data` coefficient (spell power and attack power) to the
client's when it has a row, so each effect is also compared with that value; a hit that matches only it
gets a `note` (that is how #649 was found: Rejuvenation ticks match the DB's 0.376, not the client's
0.392). Heals are also compared as a percent of max health (Gift of the Naaru). Other verdicts:
`not_testable` (the cast needs something the dummy test can't give: a target below 20%, another
friendly target, combo points; noted, not flagged) and `scripted` (a mismatch on a spell with a server
script, `spell_script_names`; check the script). Druids shift into cat or bear form for form spells; mana
is refilled on `no_power` (`.cheat power` skips taking the cost, but `Spell::CheckPower` still checks it).
First full run (2026-12-13): no flags left on mage, priest, warlock, shaman, druid, paladin and monk.

DEV needs `PlayerSave.Stats.MinLevel = 1` and `PlayerSave.Stats.SaveOnlyOnLogout = 0` (set on
2026-12-13), so that `character_stats` has the character's spell power and attack power after `.save`.

### Additions (2026-12-14)

- **Specs.** `farsight audit run Fsrogue --spec Combat` (tab 0-3, spec id or name): `.reset talents`, then
  the spec is chosen as a player does (CMSG_SET_PRIMARY_TALENT_TREE) and the server teaches its spells.
  The test characters had no spec, so earlier audits only covered baseline class spells. Spells the spec
  replaces (Assassination casts Envenom for Eviscerate) are `not_testable` with `replaced: the server cast
  N instead`; the replacement is audited on its own.
- **Resources.** `.fstest power all` / `.fstest combo 5` (fork PR #664, mod-farsight-remote, DEV only:
  `FarsightRemote.TestCommands.Enable = 1`) fill energy, rage, focus, runic power, chi and holy power and
  give finishers 5 combo points on the dummy. Druid form spells shift into cat or bear form (leaving the
  current form first, as the client does) and check the form's aura is there; rogue openers cast Stealth
  first (Stealth is a form on this core: `only_shapeshift`); spells that need standing behind the target
  move there. Auto-repeat spells (Auto Shot) are skipped.
- **Weapon and physical attacks** get an expected value: the weapon's damage from its item level and
  quality (`ItemDamage*` DBCs, as `ObjectMgr`'s `FillItemDamageFields`), plus attack power / 14 x weapon
  speed (the normalized speed with a normalized effect), with fixed bonuses and percent effects in effect
  order as `Spell::EffectWeaponDmg`; off-hand attacks (Shiv) use the off-hand weapon at half damage; ranged
  spells use the ranged attack power; physical spells lose the dummy's armor (10419: 18.4% at level 90,
  `Unit::CalcArmorReducedDamage`); finishers add the per-combo-point value for 5 points. The DB's
  `spell_bonus_data` attack power coefficient is compared for physical spells too. Band: 0.5-2.5 (the saved
  attack power has no buffs or multipliers).
- **Cooldown end.** For cooldowns up to 30 s: a cast 1.5 s before the expected cooldown ends must be
  refused and one 0.5 s after it must go (the server keeps cooldowns in whole seconds). If the first probe
  already goes, it started a new cooldown, so the record says when it was over (`ended_by_s`) instead.
- **Cost.** `.cheat power off`, full power, cast, `.fstest power show` at once: the drop against
  `SpellPower` (flat + per level + percent of the maximum). Paying more than the client data (beyond
  regeneration: 6 energy or focus, 2% of a mana cost) is flagged `cost`; paying less is a note (passives,
  refunds, power gains).
- **Aura duration** from the aura events (the server's duration when it applies the aura) against
  `SpellDuration`; more than 1.5 s off is flagged `duration`. Combo-point spells are reported only.
- **Ticks.** The last cast of a periodic spell (duration up to 25 s) waits out its whole duration; fewer
  than three quarters of the client-data tick count is flagged `ticks` (a dropped DoT).
- **Talents, glyphs and passives (2026-12-16).** The expected cooldown, cost and duration follow the spell
  modifiers (`SPELL_AURA_ADD_FLAT/PCT_MODIFIER`, ops duration/cooldown/cost) of the character's known passive
  spells (talents, spec and class passives) and the auras on it (glyphs, buffs), matched by spell family and
  class mask as `AuraEffect::IsAffectingSpell`; each spell lists them in `mods`. Examples: Shamanism takes
  Chain Lightning's cooldown to 0, Spiritual Insight takes a second off the shocks, the warlock "Hotfix
  Passive" doubles Fel Flame's cost. Spells under a haste cooldown aura (416 Sanctity of Battle, Fighting
  Style; 347) may end their cooldown early (`cooldown_haste`). "Up to" costs (Ferocious Bite +25 energy,
  Light of Dawn / Word of Glory / Eternal Flame up to 3 holy power) are allowed (`cost_check.up_to`).
- **Haste and ticks.** A DoT/HoT with `SPELL_ATTR5_HASTE_AFFECT_DURATION` that lasts other than its client
  duration is checked as n hasted ticks: fine when n is the base duration over the hasted period rounded to
  the nearest tick (5.4.8), flagged when it is rounded down (SkyFire_548#709).
- Damage a spell does to its caster (Hellfire) isn't compared; what it triggers each tick (Hellfire Effect)
  is, under `ratio["triggered <id>"]`. The cooldown-end probe puts combo points back before each probe.
- Not done yet: proc checks (Farsight issue #7 stays open for them).
- **Live stats (2026-12-20).** Attack power, spell power (per school; healing power for heals), crit and
  haste come from mod-farsight `GET /v1/player` (fork PR #833), with buffs and multipliers; the saved
  `character_stats` row is the fallback (`stats.note` says which).
- **Target setup (#10, 2026-12-20).** When the first cast says what the target lacks, the audit gives it
  and casts again (fork PR #833, mod-farsight-remote, DEV):
  - `target_aurastate`: Swiftmend and Conflagrate cast their partner spell first (Rejuvenation, Immolate;
    `PREP_SPELL`); the "target below 20%/35%" spells (Execute, Hammer of Wrath, Kill Shot) get the dummy
    at 15% before every cast (`.fstest health 15`: the dummy's 2 HP maximum is raised to 1,000,000; it goes
    back to full 5 s after its last hit).
  - `bad_targets` heals (Binding Heal): a friendly dummy (`.fstest dummy friend`, under PvP rules like a pet so it can be healed; overhealing counts; despawns after
    3 min, a new one after 150 s), cast at by guid.
  - Area spells (an effect with a radius: Frost Nova, Thunder Clap) hit both Stormwind dummies: each hit of
    a multi-target line without crits counts as one hit, and with one crit the others do (the crit is the
    line's max; Frost Nova shatters). They were `no_data` before. Checked 2026-12-20: Execute 1.00, Thunder
    Clap 1.67, Hammer of Wrath 0.73, Swiftmend 1.24 (all checks pass), Binding Heal 1.03, Frost Nova 1.00.
  - Each record lists what was done in `target_setup`. Ground-targeted spells (Rain of Fire, Blizzard) are
    still not cast (no ground target yet).

Results 2026-12-14 (DEV, `port/training-dummy-dots`): hunter Marksmanship: Arcane Shot 0.96, Aimed Shot
1.05, Steady Shot 1.02, Scatter Shot 1.19, Chimera Shot 1.67 (in the band, but higher than the other shots;
nothing in its script changes damage); rogue Assassination: Garrote 1.22 and Fan of Knives 1.04 (both with
the DB's AP coefficient), Shiv 1.37, Ambush 1.39, Throw 0.99, Rupture and Envenom `scripted`. The audit
found fork #640 again in a new form: Rupture's aura was removed the moment it landed; fixed by fork PR #665
(training dummies don't evade while players' auras are on them), after which `dummy-dot-ticks` passes.
Hunter BM and SV, rogue Combat and Subtlety, druid Feral and Guardian: no flags.

Mage rerun with all checks (#2, 2026-12-14): Fire 13 spells and Frost 8, no flags, direct hits 0.99-1.00
of the client data (Ice Lance 1.20, its Frost bonus); Arcane 9 spells, no flags, every direct hit a flat
1.24 (Mastery: Mana Adept on a full mana bar), Arcane Blast 1.85 (charges stacking over the three casts).
No mage spell matches only the DB's `spell_bonus_data` coefficient, so nothing new for fork #649. All
cooldown-end probes pass; aura durations within 0.3 s. Flamestrike counts 10 ticks against 4 and Pyroblast 8
against 6 (overlapping casts; only too few is flagged). The first Arcane run flagged Arcane Blast's cost
(27193 against 5001): Arcane Charges from the earlier casts; the audit now removes the auras a spell's own
casts left on the character before each cast and before the cost check.

## Nightly regression

The scheduled sweep (`[runner] sweep_time`, 02:40) does more than the nightly scenarios:
- reruns the generated quest tests whose latest run passed (`nightly_quests`, at most `nightly_quests_max`);
- audits each character in `nightly_audits`, one of its class's specs a night in turn;
- adds no more work after `nightly_max_minutes` (240), so the sweep (and its restore of DEV) is over before
  the morning;
- waits for a DEV realm that is down (a build or restart) up to `nightly_wait_minutes` (120), then skips the
  night with an alert; waits for a running test or audit to finish.

Then it writes a report with only what changed: tests that now fail or pass against their previous run, and
per audited spell a changed verdict or flag, a ratio that moved by 0.1 or more, or a changed cost, duration,
tick or cooldown-end check, against the previous full audit of the same character and spec. Reports are in
`data_dir/nightly/<sweep>.json`; anything changed raises an alert. Read with `farsight test nightly [ID]`
(`--list` for all).

## 4. Quest test generator

`farsight questgen quest ID --save` or `farsight questgen zone ZONE` builds a scenario per quest from
the world DB and saves it as `qgen-<id>` in `data_dir/scenarios/`. Generated scenarios are listed and run
like the others, but are not nightly. Each scenario:

1. **Character.** Fsquest for quests a human warrior can do; otherwise an existing `Fq…` test character
   whose race and class fit, or a new one (`Fq<race><class>`, created on first use). Every run restores
   its baseline save `qbase` first (made from the `clean` save, or from the new character, the first
   time): bags filled by earlier rewards made item-giving quests fail. Then levelled to the quest's
   minimum level, revived, `.cheat god on` (respawned creatures attack a low-level character), and death
   knights learn Death Gate to leave Acherus.
2. **Clean state.** `.quest remove` on the quest and the quests that follow it, then `.save`.
3. **Earlier quests.** Found recursively, deepest first: `PrevQuestId` (> 0 rewarded, < 0 active) and
   quests whose `NextQuestId` is this one (the class or race version the character can take), given by
   GM. Quests that start from an item get the item and are accepted from it (`quest` step `item`), as
   `.quest add` refuses them.
4. **Accept.** Teleport next to a spawn of the quest giver, talk, accept. Auto-accept quests are fine.
5. **Objectives.**
   - Kill objectives: teleport to real spawns, `.respawn`, `.die`. The character gets the kill credit
     as from a normal kill. This needs `Die.Command.Mode = 0` (set on DEV on 2026-12-13); with 1,
     `.die` gives no credit or loot. Kills are capped at 12.
   - Item objectives: `.additem`.
   - Kill objectives on spell click NPCs (rescued, not killed): `spellclick` each spawn.
   - Event quests with no objectives (2026-12-17):
     - a SmartAI credit on a spell click: go there, `spellclick` it;
     - the quest's own item with a spell (`SourceItemId`): go to the creature the item spell's conditions
       name, else the nearest spell focus object it needs, else the quest's objective POI, and `use_item`;
     - an escort (the giver walks a path: SmartAI waypoints on accept, or a C++ script on npc_escortAI): `follow`
       it, killing hostile attackers;
     - a follower (FollowerAI, e.g. Mist 938): `follow` with `lead` at the quest ender, walking there with it;
     - another scripted event at the giver (C++ script or SmartAI on accept): `follow` it (stay by it, fight
       off what attacks it) until the script completes the quest;
     - else give it 20 s to complete by itself, then `.quest complete` (listed as assisted: nothing found that
       drives the event, e.g. a chance-on-hit quest weapon in 12720).
   - Kill objectives that aren't kills (2026-12-17): a creature friendly to every player (Shu 55212) or a
     credit marker is scripted credit, completed by GM; when the giver has a script, it first gets 240 s to give
     the credits itself (the balloon ride of 29791). A creature whose own SmartAI gives the credit at a health
     threshold (event 2 + action 33: the Master Li Fei duel 54734) is brought under it with `hurt`. Spawn rows
     with `spawnMask` 0 (disabled, never spawned) are never used as targets.
   - Scripted givers and enders (`ScriptName` set) get `offer_wait` on accept and hand-in: a private copy that
     plays a scene and pushes the quest window (Doc Zapnozzle, 14239) is found and used.
   - Anything else: `.quest complete`.
6. **Hand in.** Teleport to the quest ender, hand in, and check the quest is rewarded.

Everything done by GM help is listed in `generated.assisted`. A test with nothing assisted proves the
whole quest. One with assisted parts proves accept, turn-in and rewards.

Before talking to an NPC the test waits for the map, stops combat and `.respawn`s nearby creatures; an
NPC that doesn't answer gets one retry at its live position (NPCs that walk around), then another spawn of the
same NPC elsewhere on the map (phased copies), and the error then says what the NPC is doing (dead, in combat,
gone). When none is in sight, the error adds the character's phases right then (`.gps`) and `why visible`'s
verdict per spawn (2026-12-17), so phase bugs show in the failure itself.

**Why can't it see the NPC?** `farsight why visible ENTRY --char NAME --realm dev [--live]`: each spawn's
phases against the character's, with where each of the character's phases comes from (`phase_area` rows and
conditions, phase auras, `spell_area` rules and why each one fits or not). `--live` reads the real phases with
`.gps` (it waits for a running test).

Vehicles are not generated yet: the `vehicle` step (wait, drive, cast slot, exit) is there for hand-written
scenarios.

Phases: when a quest's giver or ender is only in phases that its own chain doesn't turn on (`spell_area`
auras that give a phase), the generator also gives the earlier quest whose `spell_area` row turns one on
(listed under assisted, e.g. 14466 for the Gilneas Stormglen quests). If no row can, the note says so; that is
usually a data bug (Gilneas 182/184, fork #668). Regenerating a zone keeps a scenario's hand-added `prs`.

First full run of Elwynn Forest (zone 12, 2026-12-13): 93 of 94 pass. Left: 14079 "Learn to Ride in
Elwynn Forest" (accepting from the Riding Training Pamphlet is refused without a reason; to check).
Test characters live on three GM accounts, FARSIGHT, FARSIGHT2 and FARSIGHT3 (11 characters each; the
extra ones are listed in `[client] extra_gm_credentials_files`). When all of them are full, a new test character or a restore
erases the quest-test character (`Fq...`) played longest ago that has a save with its current guid; its
next run restores it from that save (audit action `charsave_evict`). Sweep 12 (2026-12-14) lost 28 runs
to full accounts before this.

`zone` leaves out quests that are not in the 5.4.8 game (deprecated, test or placeholder titles, or nobody ends them) and lists them
in `not_in_game`. They are not counted as gaps.

The fork's playerbots module has its own quest tester (`.playerbots test quest`): a bot plays the quest
for real, with pathing and combat. Farsight's generated tests are deterministic and quick, and show the
exact failing step.

Since 2026-12-20 (#17, mod-tester-playerbots#4) Farsight drives it: the runner step `bot_quest` and
`farsight bots test 14071 --race goblin` queue a test, wait for its row in the characters DB's
`playerbots_test_results` and report PASS/FAIL/SKIPPED with the step reached and the objective counts.
A test bot of a chosen race can be prepared partway through a chain (`prep`: earlier quests rewarded,
level raised, teleported to the giver). A bot the step makes is removed afterwards. The scenarios
`bot-quest-13560`, `-14071`, `-14098` and `-14204` are nightly. `farsight bots results` lists past results; they
are kept across restarts.

## 5. Groups and dungeons with playerbots

The headless client sends party invites (CMSG_GROUP_INVITE) and can leave its group. Playerbots accept
any invite. Group state comes from the live feed (each player's group id): SkyFire keeps groups in memory
only.

Step `{"do": "group", ...}`:
- `"action": "bots", "names": [...]`: log each in with `.playerbots add`, invite it, wait until it is in
  the group;
- `"action": "invite", "name": ...`;
- `"action": "leave"` (a no-op outside a group);
- `"action": "remove_bots", "names": [...]`.

Check `{"group": {"in_group", "size", "size_at_least", "members", "map"}}`: `map` means every member is
on that map.

Inside instances, creatures get new guids (not their `creature` table guid). The gm step's
`"target_entry": N` therefore selects the nearest live creature with that entry through mod-farsight's
`/v1/units` (fork PR, `port/farsight-units`). `target_spawn` stays for the open world.

World events such as `encounter` have no character: use `"event": {"type": "encounter", "map": 960,
"state": 3, "char": "*"}`.

`group-bots` and `dungeon-jade-serpent` (party with two bots enters Temple of the Jade Serpent, Wise
Mari dies, the encounter is recorded) show both.

## 6. PR test runs

A scenario names the fork PRs it tests: `"prs": [644]`.

When the DEV realm comes up on a new build (and has run `[runner] build_check_settle_s`), Farsight runs a
**build check**: the `smoke` scenarios, plus every scenario of every open PR whose head commit is in the
build. It is recorded as a sweep with the PRs in its notes. `farsight test build-check` runs one now.

`farsight test pr 644` gives the latest result of each of the PR's scenarios, counting only runs on builds
that contain the PR's head commit.

In `skyfire_port_plan/TESTING.md`, a checkbox can name its scenarios: `- [ ] Restored character is as
saved (farsight: charsave-roundtrip)`.

`python tools/tick_testing.py --testing ".../TESTING.md"` (on the PC, over SSH) ticks each such line in a
`## … PR #N` section whose scenarios all passed on a build with the PR, and adds the run and build.
Failing ones are listed, not ticked. Lines without a marker stay for the owner.

First real use (#3, 2026-12-14): after `dungeon-jade-serpent`, `dummy-dot-ticks` and `dummy-dot-aura` ran on
09ad2b98d0, it ticked exactly the three marked lines (#644 charsave-roundtrip, #647 dungeon-jade-serpent,
#665 dummy-dot-ticks) and left every unmarked box alone. Before those runs it listed #665 as `never_run`:
the earlier passes were on 768e318104, and the PR's head had since become the merge commit 09ad2b98d0, so
they rightly didn't count.

## Other runner changes

- The gm step can select a creature: `target_spawn` (open world), `target_entry` (nearest live, any map),
  or `on_target` (the last one cast at).
- `check quest` accepts a list of statuses: `"status": ["incomplete", "complete"]`.
- `quest` steps take `allow_fail` (auto-accept quests answer the accept with `already_on`), and `item`
  (accept a quest from the item in the bags that starts it).
- `character` with `restore` and `"baseline": true`: the save is made the first time (from the `clean`
  save if there is one), then restored before every run; `level` is applied after the restore.
- gm steps that name a creature (`target_spawn`, `target_entry`) fail when it isn't there or is dead,
  instead of the server falling back to the test character (`.die` killed it).
- `check combat`: a spell that only missed (dodge, parry, resist) still counts as in the combat log,
  unless `hits_required`.
