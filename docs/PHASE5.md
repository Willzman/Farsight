# Phase 5: command API, GM console, the "why" explainer and dev tools

Status: **done** (2026-12-13). API and
CLI are in `docs/API.md`; the page is `http://farsight.home.arpa/console`. Admins only.

## What was built

- **Command layer** (`commands.py`) runs over the worldserver's remote console (RA, 127.0.0.1:3444
  DEV / 3443 STABLE), as `docs/PHASE1-2.md` proposed, not SOAP.
  - DEV: any command.
  - STABLE: only the allowlist, each entry with its own argument check. Restarts need at least 300 s
    and a confirmation; `unstuck` allows only inn and graveyard; chained commands are refused.
  - Every command, refused or not, goes to the audit log with who ran it, the output and the time.
  - The allowlist is in config but can only switch entries off: an unknown name is ignored and
    logged, because each command needs code to check its arguments.
- **"Why" explainer** (`why.py`), read-only on both realms:
  - Quests: the checks of the core's `Player::CanTakeQuest` in its order, using the same data
    (prevQuests also built from other quests' `NextQuestId`, exclusive groups, chains, conditions with
    ElseGroup logic).
  - Quest data: whether givers and enders exist, are spawned and have the questgiver flag.
  - NPCs: AI, SmartAI events and actions, spawns, waypoints, loot, vendor, gossip, quests and
    conditions, plus common data mistakes (SmartAI rows with no `AIName`, a vendor flag without
    items, quests without the questgiver flag, no spawns).
- **DEV snapshots** (`devtools.py`): `mysqldump` of `characters_dev` into `var/snapshots`.
  - Restore saves the current state first, stops the DEV worldserver, restores and starts it.
  - Guards: only the dev realm's own characters DB, never another realm's, a world DB or `auth`.
    A dump whose header names another database is refused.
- **Test characters**: `testchar` creates a character on Farsight's own account through the headless
  client (since 2026-12-13), then levels, gears (each piece in its slot) and funds it in game with GM
  commands. Characters on other accounts get level (`.character level`), the gear set by mail
  (`.send items`) and gold (`.send money`) from the console.
  - The gear set is the best Pawn score per slot for the spec at or below the item level.
  - It uses the right armor type and weapons for the spec, and skips PvP gear, items with
    requirements, wrong-faction items and items whose main stat the spec doesn't use.
- **Time controls**: game events (list, start, stop), revive, and (since 2026-12-13) resetting
  cooldowns, instance lockouts and respawns: Farsight's GM character runs `.cooldown`,
  `.instance unbind` and `.respawn` in game through the headless client, which gives the commands
  the selection they need.
- **Console page**: a command box (allowlist chips on STABLE), the why explainer, the dev tools and
  the command log.

## Snapshot restore: permission and test

The Farsight service runs with only the "bind port 80" capability, so it can't use sudo. With the
owner's OK, a polkit rule (README step 9, installed as
`/etc/polkit-1/rules.d/50-farsight-dev-world.rules`) lets the user `william` start, stop and restart
`skyfire-world-dev.service` and nothing else; other actions, such as `kill`, are still refused.

Tested on 2026-12-13 with only bots online:
1. Saved a snapshot.
2. Sent a marker mail with `.send mail` (one row in `characters_dev.mail`).
3. Restored: Farsight saved the current state, stopped the worldserver, restored and started it
   again, in 14 s.
4. The marker row was gone, the realm came back on the same revision, the feed was live and no alert
   was raised.

The first try failed safely: `mysql` was given the compressed bytes. It stopped at the first
statement, the worldserver was started again, and nothing changed. This was fixed by streaming the
decompressed dump.

## Not done, and why

Nothing left: character creation and the three resets were done through the headless client on
2026-12-13. Tested on DEV: `.cooldown` reset Every Man for Himself (cast, `not_ready`, reset, cast
again); `.instance unbind all`; `.respawn` at three points, including a far teleport to Kalimdor;
new characters for monk, paladin, death knight, rogue and shaman (the last two with all 16 pieces
in place, after fixing the equip step).
## RA account

Commands run as Farsight's own GM account `FARSIGHT` (GM level 3 on all realms, which RA requires),
created 2026-12-13 with `deploy/create_ra_account.py`:
- The script generates the password on the server and writes it only to
  `~/farsight-secrets/ra.cnf` (chmod 600). It never appears on screen, on a command line or in a log:
  RA's "Received command" lines are info level, below the realms' `Logger.root` level.
- It uses a placeholder email, `farsight@farsight.home.arpa`.
- The account can't sign in to the website (audit reason `service_account`).
- The server's logs now tell Farsight's commands apart from manual console work, and changing the
  `CLAUDE` account's password no longer affects Farsight.
