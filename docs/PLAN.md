# Farsight: Plan

## Context

- **Server:** WoW Mists of Pandaria 5.4.8 (build 18414, confirmed in `Opcodes.cpp`) private server
  based on [Willzman/SkyFire_548](https://github.com/Willzman/SkyFire_548), a fork of
  ProjectSkyfire/SkyFire_548.
  - Branches (capitalised): `main` = mirror of upstream (never commit to it); `Development` = default
    branch, runs on the DEV realm, every fork PR targets it; `Stable` = runs on the STABLE realm and
    only changes when the owner merges `Development` into it. Work goes on its own branch
    (`port/...` in the fork, `feature/world-viewer` for Farsight), PR'd into `Development`; never
    merged by the agent. `feature/world-viewer` is based on `Development` (owner, 2026-12-12).
  - The fork has a `modules/` folder: every `modules/<name>/src` is compiled in and must define
    `Add<name_with_underscores>Scripts()`; `modules/<name>/conf/*.conf.dist` is installed to
    `<prefix>/etc/`. Current modules: mod-playerbots, mod-ahbot, mod-autobal-skyfire, mod-qol,
    mod-example. Keep core edits minimal; add ScriptMgr hooks only when a module needs them.
- **Host:** Lenovo ThinkCentre M720q (hostname `mopserverpc`), Ubuntu Server 24.04.5, 6 cores, 16 GB
  RAM (both worldservers together use ~7.7 GB), 232 GB disk with ~157 GB free (2026-12-12). LAN IP
  192.168.1.205. All Farsight server-side parts (module, backend, web UI, test runner, headless
  clients) run here, 24/7. Server layout and how-tos: `~/skyfire/SETUP_NOTES.md` on the host.
- **Network access:** the user's devices share a private **ZeroTier** network (`MoPServerLAN`,
  `272f5eae16ad027e`); the M720q is `10.147.19.198` on interface `ztre47hldi`. **ZeroNSd runs**
  since 2026-12-13 (unit `zeronsd-272f5eae16ad027e`, 10.147.19.198:53, `farsight.home.arpa` from
  `/etc/zeronsd/hosts`); nothing listens on :80 yet. UFW is active: a rule
  allowing 80/tcp from `10.147.19.0/24` will be needed. Farsight will be reached at
  `http://farsight.home.arpa`. Plain HTTP to start (ZeroTier encrypts traffic); HTTPS via a reverse
  proxy is optional later.
- **Windows PC:** holds the 5.4.8 client (played from `C:\WoW-5.4.8-18414-enUS`; a reference copy of
  the client is in the dev workspace). Used for client-data extraction, the real client +
  addon/launcher reporting, development, and viewing Farsight in a browser. The M720q already has the
  server extractor output in `~/skyfire/data` (dbc, db2, maps, vmaps, mmaps, cameras; 5.1 GB), so
  DBC/DB2 cross-checks can run there; minimap/worldmap tiles and icons are not extracted yet.
- **Realms** (at most ~4 real players):

  | | STABLE | DEV |
  |---|---|---|
  | Realm id / name | 1 `Stable` | 2 `Development` |
  | World port | 8085 | 8086 |
  | RA (127.0.0.1) | 3443 | 3444 |
  | SOAP (disabled on both) | 7878 | 7879 |
  | Databases | `world_stable`, `characters_stable` | `world_dev`, `characters_dev` |
  | Source / install | `~/skyfire/src-stable` / `~/skyfire/stable` | `~/skyfire/src-dev` / `~/skyfire/dev` |
  | systemd unit | `skyfire-world-stable` | `skyfire-world-dev` |
  | Logs | `~/skyfire/stable/logs` | `~/skyfire/dev/logs` |

  Shared `auth` DB and authserver (`skyfire-auth`, port 3724, classic SRP6 login; the Battle.net
  "Authnet" listener on 1119 is disabled), run from the Stable install. Both realms use
  `MapUpdate.Threads = 1` and `PlayerSaveInterval = 900000` (15 min; stats saved on logout only).
- **Bots:** the fork's `modules/mod-playerbots` (the owner's module, also `Willzman/mod-tester-playerbots`;
  behaviour references AzerothCore mod-playerbots and LoA-Pandaria-Playerbots). On DEV: enabled, 10
  random bots. On STABLE: disabled. Bot accounts are recognised **only by username prefix** (no flag
  column): `RNDBOT…` (random bots) and `RNDBOTTEST…` (tester bots), set by
  `Playerbots.RandomBots.AccountPrefix`. The AH bot (`mod-ahbot`) uses account `AHBOT`.
- **Auction House and bots:** mod-playerbots has **no auction house code at all**, so bots can't use
  the AH. Separately, `mod-ahbot` (seller + buyer) is **on for STABLE** and off on DEV; it is a
  realm feature, not a tester bot, but its account must be treated as a bot account (no sign-in, no
  remote features).
- **Client:** full 5.4.8 client (MPQ archives) on a Windows PC, plus a custom launcher:
  [Willzman/MoP-5.4.8-Launcher](https://github.com/Willzman/MoP-5.4.8-Launcher).
- **Already on the host:** nightly backup at 04:30 (`~/skyfire/backup.sh`: auth, characters_*,
  world_*; 7 days local + copy to the NAS, kept 30 days); a feedback upload API on 0.0.0.0:8443
  (`skyfire-feedback-api`, firewalled to LAN + ZeroTier) with a GitHub-issue worker. There is **no
  auto-updater** yet: realms are rebuilt by hand. Python 3.12.3 is installed; `python3-venv` is not.
  MySQL 8 on 127.0.0.1:3306; the `skyfire` user has ALL on the game DBs and there is no SELECT-only
  user yet.
- **Primary user is an AI agent** (Claude) doing most in-game testing. Everything must be usable as
  compact, documented JSON (HTTP API + a CLI that prints JSON), not just as a web page. The web UI is
  for the human to watch along.

## Goal

One tool that lets an agent **see** the world live, **do** things in it, and **check** results:

1. Live world viewer (positions, HP, targets, quest state, bot AI state, events).
   Plus an Armory (character profiles, gear, achievements, guilds) and an Auction House browser.
2. Command API (GM commands + playerbot commands), **DEV realm only**.
3. Client-data cross-check (server DB vs client DBC/DB2).
4. Headless test client that speaks the real 5.4.8 protocol and validates what the server sends
   against client data.
5. Test runner + reports (scripted scenarios, overnight sweeps).

## Architecture

Propose changes if you find better options, but explain why.

### Server side: `mod-farsight`

In the SkyFire fork, branch `feature/world-viewer`, folder `modules/mod-farsight`. Phase 1 design
and source findings: `docs/PHASE1-2.md`.

- Snapshot of all players/bots (and creatures near players) at ~1 Hz, taken safely relative to the
  map update threads. **Check how SkyFire's MapUpdater threading works first.**
- Event feed: deaths, kills, quest accept/complete/fail, dungeon enter/leave, boss encounter state,
  loot, errors.
- Served over a small HTTP + WebSocket endpoint. **Localhost-only bind, token auth, read-only.**
  Only the Farsight backend on the same machine talks to it.
- Config in `modules/mod-farsight/conf/farsight.conf.dist`, installed as `<prefix>/etc/farsight.conf`
  (how the fork's module CMake works): enable flag, bind address, port, token, snapshot rate,
  creature radius, performance budget.

### Server side: `mod-farsight-remote` (later, with the remote features)

A **separate** small module in the same fork (`modules/mod-farsight-remote`), so `mod-farsight`
stays purely read-only. Its only job: let Farsight's remote sessions use the Auction House (and the
AH mail it produces) **from wherever the character is**, the way Blizzard's Remote Auction House did.

- **Characters are never moved or teleported** for any remote feature. They log back in exactly where
  they were.
- Skips only the "must be next to an auctioneer" (and, for AH collecting, "next to a mailbox")
  interaction checks, and only for AH opcodes (and AH mail) from sessions flagged as Farsight remote
  sessions. All other rules still apply: gold, bids/buyouts, faction house, deposits, mail delivery.
- Remote sessions are flagged securely (e.g. a session marker only the headless client on localhost
  can set, checked server-side); a normal game client can never get the bypass.
- Enabled per realm in `<prefix>/etc/farsight_remote.conf`: STABLE for players, DEV for admin testing.
- Pick the auction house by the character's faction (Alliance/Horde), as the real Remote AH did.
- Guild chat and calendar RSVP don't need proximity, so they need nothing from this module.

### This repo

- **Backend** (Python + FastAPI unless there's a strong reason otherwise): consumes the module feed,
  stores short position history (trails) and event history, and exposes the API. Binds to localhost
  and/or the ZeroTier interface only (configurable), never 0.0.0.0. Runs as a systemd service.
- **Command layer:** wraps SkyFire SOAP/remote console + playerbot commands. Admin only. Everything
  is allowed on DEV; on STABLE only a small **allowlist** of safe commands runs (see Command API),
  and everything else is refused by the command layer itself.
- **Web UI:** 2D zone maps using minimap/worldmap tiles extracted from the client; entity dots, click
  for details, trails, density heatmap, event log.
- **Client-data tools:** extract DBC/DB2 + map tiles from the client (reuse SkyFire's extractors where
  possible); cross-check world DB references (display IDs, spells, items, maps, area triggers, quest
  POIs); detect stacked/duplicate spawns and abnormal spawn density.
- **Headless client** (later phase): login (SRP6 + header encryption), character select, enter world,
  move, interact, cast. Mirror packet layouts/opcodes from the SkyFire source. Validate incoming
  packets (sizes, ordering, IDs that must exist in client data).
- **CLI** (`farsight`), JSON output by default, e.g.:
  - `farsight status`
  - `farsight players`
  - `farsight trail <name> --minutes 30`
  - `farsight events --since 5m`
  - `farsight cmd --realm <dev|stable> "<gm command>"`
  - `farsight density <zone>`

## Ports

Two realms means two worldservers, so each loads its own copy of `mod-farsight` on its own port.

| What | Bind | Port |
|---|---|---|
| Farsight web UI / API (what the user opens) | ZeroTier interface IP | **80** → `http://farsight.home.arpa` |
| `mod-farsight` in the DEV worldserver | 127.0.0.1 | **8095** |
| `mod-farsight` in the STABLE worldserver | 127.0.0.1 | **8096** |

Ports already in use on the M720q (checked 2026-12-12): SSH 22, authserver 3724, STABLE world 8085,
DEV world 8086, RA 3443 (STABLE) / 3444 (DEV) on 127.0.0.1, SOAP 7878 / 7879 (configured but
disabled), feedback API 8443, MySQL 3306 / 33060, ZeroTier 9993, systemd-resolved 53 on
127.0.0.53/54. **80, 8095 and 8096 are free.** Binding :80 as a normal user needs
`AmbientCapabilities=CAP_NET_BIND_SERVICE` in the systemd unit (or a reverse proxy).

Before using these ports, run `sudo ss -tlnp` on the M720q and confirm they're free. If any is taken,
pick another and update this table. All ports are set in config, never hard-coded. The backend tags all
data by realm (`dev` / `stable`) and treats the stable feed as view-only.

## Networking setup (part of Phase 2)

- Install and configure **ZeroNSd** on the M720q (needs a ZeroTier Central API token, kept out of git)
  so `farsight.home.arpa` resolves for every network member. Document the steps in the README.
- Make sure the M720q's ZeroTier member name gives the hostname `farsight` (or add the record
  ZeroNSd needs).
- Verify from the Windows PC: `http://farsight.home.arpa` loads, and the port is NOT reachable from
  the LAN IP or anything outside ZeroTier.

## Access & roles

Two layers: the site is only reachable over the private ZeroTier network, and **every page needs a
login** (except the login page itself). Users sign in with their normal **game account**, verified
against the auth DB; what they see depends on their role.

| Role | Signs in with | Realms | Can see / do |
|---|---|---|---|
| **Admin** | a GM account (GM level > 0), or the admin token for the agent/CLI | DEV + STABLE | Everything: live map, bot details, test runner and reports, client-data reports, Armory/AH for both realms, GM/playerbot commands on DEV. Remote features on **DEV only**, for testing them (see Remote features). |
| **Player** | their own real (non-GM, non-bot) game account | **STABLE only** | Armory, Auction House, guild pages and news, calendar, realm status, all for the STABLE realm only. Remote features for their own characters. |
| **Not signed in** | none | none | Login page only. |

- **Players never see DEV realm data**: no DEV characters, auctions, guilds, map, bots or status.
  Enforce this in the backend (every player-facing query is scoped to STABLE), not just in the UI.
- Players also never see the live map, bot internals, test reports, or other players' private data
  (gold, mail, chat).
- Bot accounts cannot sign in. There is no bot flag in `auth.account`: refuse usernames starting with
  the configured playerbots prefix (`RNDBOT`, which also covers `RNDBOTTEST`) and the AH bot account
  (`AHBOT`); keep both in Farsight config. GM level comes from `auth.account_access` (`gmlevel`,
  `RealmID` -1 = all realms).
- Passwords are checked against `auth.account.salt` + `verifier` (SRP6), read with the SELECT-only user.
- The admin token is for the agent/CLI only; keep it in config, out of git.
- Sessions: secure cookies, idle timeout, login rate limiting. Never store game passwords; verify
  against the auth DB. For remote features, the password is held in memory for that session only.

## Armory + Auction House

View-only pages (and matching API/CLI), like the official Armory. Admins see both realms; players see
the STABLE realm only (see Access & roles).

**Armory / character profiles**
- Character search; profile with race/class/level, spec + talents + glyphs, equipped gear with item
  level, professions, reputations, guild, played time, last seen / online status.
- Achievements: earned (with dates), points, and in-progress criteria.
- Guild pages: roster, ranks, guild achievements.
- Bots included and marked as bots.
- **Activity feed** per character: recent achievements, loot (epic+), boss kills, level-ups.
- **Raid & dungeon progression:** bosses killed per instance/difficulty, current lockouts.
- **Collections:** mounts, companion pets, battle pets (with levels/quality), titles.
- **Item tooltips** styled like the in-game ones, with stat comparison against the character's
  equipped item in that slot.
- **Talent & glyph calculator** (MoP talents per class/spec), shareable as a link.

**Guild (view)**
- **Guild news feed:** achievements, boss kills, epic loot, level-ups by members.
- **Guild level, perks and guild reputation** for each member.

**Calendar & realm (view)**
- **In-game calendar:** events, invites and RSVP status (view here; RSVP is a remote feature below).
- **Realm status:** online/offline, uptime, players online. Admins: both realms, real players vs bots.
  Players: STABLE only.

**Auction House**
- Browse/search current auctions per faction house (Alliance / Horde / neutral): item, stack, bid,
  buyout, time left, seller. Filters by item class, level, quality, name.
- Simple stats per item over time (count listed, min/median buyout), if history is cheap to keep.

**Data sources (check in the SkyFire source / DB schema first)**
- Read from the characters DB using a dedicated **read-only MySQL user** (SELECT only), for
  characters, items, achievements, reputations, guilds, auctions.
- For online players, prefer live data from `mod-farsight` where the DB may lag behind saves:
  characters are saved every 15 min (`PlayerSaveInterval = 900000`) and on logout, stats only on
  logout. Auctions are written to the DB in a transaction as soon as they are added, bought or
  removed (`AuctionHouseMgr`).
- Item/achievement/spell names and icons from the world DB and extracted client data (DB2/DBC, icon
  BLPs converted to PNG; gitignored). Until client data is extracted (Phase 6), show IDs and fill in
  names/icons once it exists.
- Cache heavy queries; never put load on the worldserver's DB connections.

**CLI examples**: `farsight char <name>`, `farsight achievements <name> [--incomplete]`,
`farsight guild <name>`, `farsight ah search "<item>" [--faction horde]`.

**Testing use**: spot wrong quest rewards or gear and achievement criteria that never complete.

**Tester bots never use the Auction House.** Checked 2026-12-12: the fork's mod-playerbots has no AH
code at all, so there is nothing to switch off; if AH behaviour is ever ported, it must stay off on
DEV. Farsight's test runner never places bids, buyouts or listings. The AH bot (`mod-ahbot`, seller and
buyer) is on for STABLE and off on DEV; its listings show in the AH browser as normal auctions
(mark the `AHBOT` seller).

## Command API & GM console (admin only)

**DEV realm:** any GM command and any playerbot command.

**STABLE realm: allowlist only.** Anything not on this list is refused by the backend:
- Server announcements / notifications to all players (e.g. `.announce`, `.notify`).
- Server info: uptime, online count, version (e.g. `.server info`).
- Kick a character (`.kick`).
- Unstick a character (send to its hearthstone/graveyard). SkyFire has `.unstuck <name> [inn|graveyard|startzone]`
  (default `inn` = hearth location); allow only `inn` and `graveyard`. This is a GM teleport chosen
  by an admin, the one deliberate exception to "characters are never teleported" (which is about
  remote features).
- Scheduled restart with an in-game warning, plus cancelling it (e.g. `.server restart <seconds>`,
  `.server shutdown cancel`). Minimum delay (e.g. 5 minutes), and always a confirmation step.
- Match on the command name **and** validate the arguments; reject chained/multiple commands.
- Item/gold/level/spawn/delete/ban/account/DB-reload commands etc. are never allowed on STABLE.
- Keep the allowlist in config, but changes to it require an admin and are logged.

**Everywhere:**
- Every command is logged: who (admin or agent token), realm, command, output, time.
- CLI: `farsight cmd --realm dev ".tele Halfhill"`, `farsight cmd --realm stable ".announce ..."`.
  `--realm` is required, with no default.

**GM console page (web, admin only)**
- Realm selector (DEV / STABLE); a command box that shows the commands allowed for the selected realm,
  with autocomplete; output shown below; recent history from the audit log.
- Shortcuts for common actions (announce, kick, unstuck, scheduled restart, bot orders).
- A confirmation step for every STABLE command, with the STABLE realm clearly highlighted.
- Works on a phone.

## Operations & health

1. **Performance budget for `mod-farsight`** (Phase 1): measure the time it adds per world tick and
   expose it as a metric. If it goes over a configurable budget (e.g. 1–2 ms per tick on average), it
   lowers the snapshot rate automatically, and switches itself off if that isn't enough, logging why.
   Same for combat log capture. It must never cause server lag, including with bots running.
2. **Data retention limits** (Phase 2): configurable retention per data type, e.g. trails 7 days,
   events 30 days, logs 14 days, combat logs 3 days, test results/audit log kept longer. Daily cleanup
   job, plus a disk-usage warning (and admin alert) above a threshold. Check the M720q's free space.
3. **Stale-data indicator** (Phase 2/3): every API response includes the age of its data and a
   `stale: true` flag when a realm's feed has stopped (worldserver restarting, module off). The web UI
   shows it clearly (greyed-out map, banner) instead of frozen dots that look live.
4. **Backups of Farsight's own data** (Phase 2): history DB, audit log (commands, remote purchases),
   known issues, test results. Added to the server's existing nightly backup (`~/skyfire/backup.sh`,
   04:30, 7 days local + NAS copy).
5. **Updating Farsight itself** (Phase 2): `mod-farsight` / `mod-farsight-remote` build and deploy with
   the server (by hand today; there is no auto-updater on the host yet). The Farsight backend gets its
   own update script (git pull, install, restart the systemd service, health check, roll back to the
   previous commit on failure), which a future server auto-updater can call.
6. **Admin alerts** (Phase 2): realm down, worldserver crash, `mod-farsight` disabled for performance,
   disk space low, or a test sweep failing badly raises an alert inside Farsight: an alerts list in
   the API/CLI (`farsight alerts`), a banner on admin pages, and an optional browser notification.
   Rate-limited so one problem doesn't spam. No external services (Discord etc.) for now.

## Testing toolkit (admin only; DEV unless stated)

Things that make agent-driven testing fast, repeatable and easy to debug.

1. **Wait-for-event API** (Phase 2): block until a condition is met or a timeout passes, instead of
   polling. E.g. `farsight wait --event quest_complete --char Bot-3 --quest 29548 --timeout 5m`, or
   conditions on state (HP below X, entered map Y, position within Z yards). Returns the matching event
   or a timeout result with the last known state. Works on both realms (read-only).
2. **Dev snapshot / restore** (Phase 5): save the DEV characters DB and restore it with one command
   (`farsight dev snapshot save <name>`, `farsight dev snapshot restore <name>`). Restoring stops the
   DEV worldserver, restores, and starts it again. **DEV only**: the command must refuse any other
   database. This is the only place Farsight writes to a game DB, and only as a whole-DB restore.
3. **Test characters on demand** (Phase 5): `farsight testchar --class monk --spec windwalker
   --level 90 --gear 463 [--account <test-account>]` creates a ready-to-test character on a DEV test
   account, using the headless client + GM commands (no direct DB writes). Templates in config.
4. **Server logs and crashes** (Phase 2): worldserver/authserver logs, DB error logs and crash
   backtraces, searchable via API/CLI (`farsight logs --since 10m --level error`), and automatically
   attached to the test run that was active when they appeared. Both realms, view-only.
5. **"Why" explainer** (Phase 5): `farsight why quest <quest> --char <name>` evaluates prerequisites,
   level, faction/race/class, previous quests, conditions, and whether starter/ender NPCs exist and are
   spawned, then gives the actual reason. `farsight why npc <guid|entry>` shows its script/AI,
   SmartAI rows, waypoints, loot, vendor list, gossip and spawn info. Read-only, both realms.
6. **Time controls** (Phase 5, DEV only): reset cooldowns, instance lockouts and respawns for test
   characters/zones, and start/stop game events (holidays) via the server's event commands rather than
   changing the system clock.
7. **Build tracking + regression compare** (Phase 8): tag every test result with the realm's running
   build (git commit/branch). `farsight compare <build-a> <build-b>` lists tests that changed
   pass/fail, with the commits in between.
8. **Coverage map + known issues** (Phase 8): track which quests, dungeons/bosses and spells were
   tested, when, on which build, and the result; show it as a dashboard. Failures are grouped into
   **known issues** so the same bug isn't reported twice; optionally open/update GitHub issues on the
   SkyFire fork (fits the planned bug-report system).
9. **Combat log capture** (Phase 8): when a test enables it, `mod-farsight` streams damage/heal/
   aura events for the test's characters and their targets (DEV only, off by default because of
   volume). Per-test summaries: DPS/HPS, damage taken, time to kill, deaths. Used for spell testing
   and tuning autobalance for 3–4 player groups.

## Remote features (STABLE realm, real players only)

The one exception to "STABLE is view-only": real players can do a few things from the website, like
Blizzard's old Armory app. All of them go through the headless client (Phase 7).

**Shared rules for every remote feature**
- **Who (STABLE):** only real player accounts. Refuse **GM accounts** (any GM level in the auth DB's
  account access table) and **bot accounts** (playerbot / random-bot accounts; find how mod-playerbots
  marks them). Check this on the server side on every request, not just in the UI.
- **Who (DEV, admin testing):** dedicated **test player accounts** on DEV (normal, non-GM, non-bot
  accounts created for testing, listed in config). Using player-level test accounts means the
  real player code path is what gets tested. Playerbot accounts are still never used, and tester bots
  still never use the Auction House; DEV auctions for testing are listed from the test accounts.
- **Where:** players use them on STABLE only. Admins (and the agent, via the admin token) can use
  them on **DEV only**, to test them before players rely on them on STABLE. Admins never use remote
  features on STABLE through the admin role; on STABLE they must sign in with a normal player account
  like everyone else.
- **How:** the headless client logs in as the player's character over the real game protocol and sends
  the same packets the real client sends, so the server applies all its normal rules. **No direct DB
  writes.** `mod-farsight` stays read-only; the AH proximity bypass lives in `mod-farsight-remote`.
- **No teleporting, ever:** the character stays where it was. Never use GM teleports or move the
  character to an auctioneer or mailbox for a remote feature.
- **Login:** each player signs into the website with their own game account, verified against the auth
  DB. A player can only act for, and see private data (gold, mail, chat) of, their own characters. The
  password is only held in memory for the session, never written to disk or logs.
- **Side effects:** logging in remotely kicks that account if it's already in game; warn before doing
  it. Never log in remotely without the player starting the action.
- **Guardrails:** confirmation step for anything that spends gold, rate limits, and an audit log of
  every remote action (who, character, action, details, result).
- **Access:** other real players must be members of the private ZeroTier network to reach the site.
  Website accounts are separate from the admin token used by the agent/CLI.

**Admin/agent testing of remote features (DEV)**
- API/CLI for each remote feature, so the agent can test them end to end, e.g.
  `farsight remote ah buyout --realm dev --account <test-account> --auction <id>`,
  `farsight remote guildchat send --realm dev ...`, `farsight remote calendar rsvp --realm dev ...`.
- The test runner gets scenarios for each remote feature (buy, outbid notification, sell, collect,
  guild chat round-trip, RSVP), run on DEV before any remote feature is enabled for players on STABLE.
- Requests from the admin role or token that target STABLE are refused for every remote action.

**Remote Auction House**
- **Buy first:** bid and buyout. Optional per-purchase gold cap. Purchases arrive by in-game mail.
- **Later:** create listings (from the character's bags), cancel own auctions, and collect AH mail
  (gold from sales, won items, expired auctions) into the character's inventory.

**Guild chat**
- Read and send guild (and officer, if the rank allows) chat from the website, with the player shown
  online in game while connected. Keep the session open only while the chat page is open; time out
  when idle.

**Calendar**
- RSVP to in-game calendar events (accept / tentative / decline).

**Notifications**
- Outbid, auction won, auction sold, auction expired; optionally guild events and calendar invites.
- Delivered on the website (notification list) and as optional browser notifications. No Discord or
  other external services for now.
- Sourced from the event feed / DB, so they work without the player being logged in remotely.

## Phases

Do them in order; each must be useful on its own.

1. **Server module:** snapshot + event feed + JSON/WebSocket endpoint, with its performance budget.
   Compiles in the fork.
2. **Backend + CLI** reading it; trails and event history; wait-for-event API; server logs/crashes;
   retention, stale-data flag, backups, self-updating, admin alerts.
3. **Web UI:** 2D zone map with extracted map tiles. Plan: `docs/PHASE3.md`. **Done 2026-12-13.**
4. **Login + roles**, then **Armory + Auction House** (view-only; players see STABLE only), incl. guild news, progression, collections,
   tooltips, talent calculator, calendar view and realm status: see the section above. **Done 2026-12-13** (`docs/PHASE4.md`).
5. **Command API + GM console page** (admin only): everything on DEV, safe allowlist on STABLE,
   including playerbot commands. Plus dev snapshot/restore, test characters, the "why" explainer and
   time controls. **Done 2026-12-13** (`docs/PHASE5.md`). Character creation and the cooldown/lockout/respawn resets
   were added the same day through the headless client.
6. **Client data:** extraction + cross-checks + spawn-density / stacked-spawn reports. **Done 2026-12-13** (`docs/PHASE6.md`).
7. **Headless client**, then **`mod-farsight-remote`** and **remote features** (stable, real players only), in this order: AH buying,
   notifications, guild chat, calendar RSVP, then AH selling/collecting. **Done on DEV 2026-12-13** (`docs/PHASE7.md`): headless client
   (login, characters, world, chat, mail, move, interact, cast); `mod-farsight-remote` is fork PR #626; remote AH buy/sell,
   AH mail, notifications, guild chat and calendar RSVP for players (Remote page) and the DEV test accounts. On Stable since
   2026-12-13 (fork #629): feed on 127.0.0.1:8096 and remote features on for players.
   Gaps filled 2026-12-13: packet ids checked against client data, path-following moves (fork #633),
   bots' AI state in the feed (fork #632, Phase 1 Q4), achievement statistics (Phase 4). The feedback
   upload API fold-in waits for Phase 8 (owner).
8. **Test runner + reports**, with build tracking/regression compare, coverage map + known issues,
   and combat log capture. **Done 2026-12-13** (`docs/PHASE8.md`): JSON scenarios in `runner/scenarios`
   run on DEV with build tags, logs and crashes; compare, coverage, known issues filed in the fork's
   Issues by the server; nightly 02:40 sweep after restoring snapshot `sweep-baseline`; feedback tables
   read-only; combat capture through the `OnCombatLog` hook (fork PR #635). The in-game add-on and launcher reports (Lua errors,
   screenshots, crash logs) already reach the feedback tables; since 2026-12-13 Farsight shows the
   screenshots and crash logs too (Tests page, `farsight feedback screenshot|crash`).
9. **3D character viewer:** characters rendered in their actual gear from client models/textures
   (extracted locally, never committed), on the profile page. **Done 2026-12-13** (`docs/PHASE9.md`):
   M2/skin/BLP converted on the PC by `data/extract_models.py`, a recipe per character from the
   DBCs and its gear (transmog included), and a WebGL viewer on the Armory profile.
10. **Testing toolkit 2** (owner approved, 2026-12-13; `docs/TOOLKIT2.md`): test character save/restore,
   aura checks, spell audit against the client data, quest tests generated from the world DB, parties
   and dungeons with playerbots, and build checks that run each open fork PR's scenarios and tick
   `TESTING.md` lines (`tools/tick_testing.py`). Fork PRs #644 (pdump) and #647 (`/v1/units`).

## Rules

- Never touch the STABLE realm except read-only viewing, with one exception: the remote features
  (AH, guild chat, calendar RSVP) used by real (non-GM, non-bot) players, through the headless client.
  Admins/the agent may use remote features on DEV only, with test player accounts, for testing. Never write to game DBs from the viewer; DB reads use a
  SELECT-only MySQL user.
- Don't commit client game files or extracted data (see `.gitignore`).
- Keep docs current: `README.md` (setup), `docs/ARCHITECTURE.md`, `docs/API.md` (every endpoint and
  CLI command with example JSON output), and `CLAUDE.md`.

## First task

Before writing code, read the SkyFire_548 source (the fork) to confirm:

- how SOAP / remote access work and how they're configured,
- how map update threading works (where a snapshot can be taken safely),
- which ScriptMgr hooks exist for the events above, and which would need adding,
- where opcodes and packet structures live.

Then write a short plan for Phases 1 and 2 with open questions. After approval, implement Phase 1 on
`feature/world-viewer` in the fork.

**Status (2026-12-12): done.** Findings and the Phase 1–2 plan with open questions are in
`docs/PHASE1-2.md`, waiting for the owner's approval.
