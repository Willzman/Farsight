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
- **Test characters**: `testchar` prepares an existing DEV character with GM commands only: level
  (`.character level`), a gear set by mail (`.send items`) and gold (`.send money`).
  - The gear set is the best Pawn score per slot for the spec at or below the item level.
  - It uses the right armor type and weapons for the spec, and skips PvP gear, items with
    requirements, wrong-faction items and items whose main stat the spec doesn't use.
- **Time controls**: game events (list, start, stop) and revive.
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

- **Creating test characters** needs the headless client (Phase 7): a character can only be created
  through the game protocol, and Farsight never writes to game DBs. `testchar` prepares existing
  characters until then.
- **Resetting cooldowns, instance lockouts and respawns**: the core's `.cooldown`, `.instance unbind`
  and `.respawn` need a player or creature selected in game, so the console can't run them. Options:
  a small DEV-only module with console versions of the three commands, or running them through the
  headless client in Phase 7.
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
