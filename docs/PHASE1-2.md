# Phases 1 and 2: findings and plan

Status: **draft** (2026-12-12). Decided by the owner on 2026-12-12: Q1 (base `Development`), Q2
(STABLE restarted, cause fixed), Q3 (boss hook: yes), Q4 (bot AI state: later), Q5 (defaults kept).
**Phase 1 implemented** (2026-12-12): fork PR [#623](https://github.com/Willzman/SkyFire_548/pull/623),
branch `feature/world-viewer`, running on the DEV realm. Measured cost about 0.01 ms per world tick
with 10 bots. **Phase 2 implemented** (2026-12-13): `backend/` (FastAPI + SQLite + CLI) runs on the host as
`farsight-backend` on :80 (127.0.0.1 + ZeroTier only); API and CLI in `docs/API.md`. Crash test on DEV:
alert with log lines and gdb backtrace about 20 s after the crash.

Source checked: the fork `Willzman/SkyFire_548`, `Development` at `ff3b5d8491` (`Stable` is at
`039071dc50`, 981 commits behind `Development`). Host facts are in `docs/PLAN.md` → Context.

## 1. Source findings (the "First task")

### SOAP and RA (remote console)

| | RA | SOAP |
|---|---|---|
| Code | `src/server/worldserver/RemoteAccess/RASocket.cpp`, `RARunnable.cpp` | `src/server/worldserver/SFSoap/SFSoap.cpp` (gSOAP) |
| Started from | `Master.cpp` (`raRunner`) | `Master.cpp` if `SOAP.Enabled` |
| Protocol | Telnet-style text: `Username:` / `Password:` prompts, then one command per line | HTTP + SOAP envelope, HTTP Basic auth |
| Who may use it | accounts with GM level ≥ `Ra.MinLevel` (3 on both realms) | accounts with level ≥ `SEC_ADMINISTRATOR` (3) |
| Config (both realms) | `Ra.Enable = 1`, `Ra.IP = 127.0.0.1`, port 3443 (STABLE) / 3444 (DEV) | `SOAP.Enabled = 0`, ports 7878 / 7879 |
| Execution | both build a `CliCommandHolder` and call `sWorld->QueueCliCommand()`; the command runs on the **world thread** in `World::ProcessCliCommands()` and the output comes back through a callback | same |

What we already use: `~/skyfire/ra.py <command>` logs in over RA as Claude's own GM account `CLAUDE`
(`RA_PORT=3443` for STABLE). Proposal for Phase 5's command layer: **use RA**, not SOAP. It is already
on, localhost-only, works for both realms and needs no worldserver config change. SOAP would mean
turning on a second listener and giving no gain. Commands are queued, so a slow command never blocks
the caller's thread inside the server.

### Map update threading, and where a snapshot is safe

`World::Update(diff)` (`src/server/game/World/World.cpp:2170`) runs on the world thread, in this order:
sessions (`UpdateSessions`) → `sMapMgr->Update(diff)` → battlegrounds, outdoor PvP, battlefields,
LFG → `ProcessQueryCallbacks` → game events → instance saves → `ProcessCliCommands` →
**`sScriptMgr->OnWorldUpdate(diff)`** (last).

`MapManager::Update` (`src/server/game/Maps/MapManager.cpp:295`) hands every map to the
`MapUpdater` thread pool (`MapUpdate.Threads`, 1 on both realms, so one worker thread is active), then
**`m_updater.wait()`** blocks until every map is done, then runs `DelayedUpdate` per map and
`sObjectAccessor->Update`.

So: **`WorldScript::OnUpdate` is a safe snapshot point.** It runs on the world thread after all map
updates have finished for this tick and before the next tick starts; no map worker touches any object
while it runs. From there the module can walk `ObjectAccessor::GetPlayers()` and, per player, read
nearby creatures from the player's map grid (cell visitor on the player's own map; maps are idle).
It must only **copy** plain values (ids, numbers, short strings) into its own structs and hand them to
the network thread; it must never keep pointers or touch game objects from another thread.

Event hooks (below) can run either on the world thread (packet handlers marked thread-unsafe, CLI) or
on the map worker thread (inside `Map::Update`: kills, loot, quest progress). Both never run at the
same time as `OnWorldUpdate`, but they can run while the network thread is reading. So events go
into a small mutex-protected ring buffer, and the network thread only ever reads module-owned copies.

Bonus: the fork already has runtime metrics (`src/server/game/Diagnostics/RuntimeMetrics.h`, fed
from `World::Update`, `MapManager::Update`, `MapUpdater`, `WorldSession`), which the module can read
for the tick time it reports next to its own cost.

### ScriptMgr hooks for the planned events

All in `src/server/game/Scripting/ScriptMgr.h`. "Fired" = the core actually calls the dispatcher.

| Event | Hook | Fired? | Notes |
|---|---|---|---|
| Login / logout | `PlayerScript::OnLogin` / `OnLogout` | yes | |
| Kill (player kills creature) | `PlayerScript::OnCreatureKill` | yes | only when the killer is a `Player` (bots are players). Pet/guardian kills are not reported |
| PvP kill | `PlayerScript::OnPVPKill` | yes | |
| Player killed by creature | `PlayerScript::OnPlayerKilledByCreature` | yes | |
| Player death, any cause (fall, drowning, ...) | none | — | detected from the snapshot (alive → dead); good enough at 1 Hz |
| Level up | `PlayerScript::OnLevelChanged` | yes | |
| Quest accepted | `PlayerScript::OnQuestAdd` | yes (`OnPlayerQuestAdd`) | |
| Quest complete / failed / abandoned | `PlayerScript::OnQuestStatusChange` | yes (5 call sites) | statuses NONE, COMPLETE, INCOMPLETE, FAILED |
| Quest turned in | `PlayerScript::OnQuestReward` | yes | |
| Loot (items) | `PlayerScript::OnLootItem`, `OnQuestRewardItem` | yes | money loot has no hook; not needed |
| Zone / area change | `PlayerScript::OnUpdateZone` | yes | |
| Dungeon enter / leave | `PlayerScript::OnMapChanged` | yes (from `ScriptMgr::OnPlayerEnterMap`) | "leave" = entering another map; `Map::RemovePlayerFromMap` only reaches map-specific scripts |
| Instance bind | `PlayerScript::OnBindToInstance` | yes | |
| **Boss encounter state** (in progress / done / fail) | none | — | **needs one new hook** in `InstanceScript::SetBossState` (`src/server/game/Instances/InstanceScript.cpp:183`) |
| Spell cast | `PlayerScript::OnSpellCast` | yes | high volume; off by default (combat log is Phase 8) |
| Damage / heal | `UnitScript::OnDamage` / `OnHeal` | yes | Phase 8 combat log only |
| Chat | `PlayerScript::OnChat` (5 overloads) | yes | not in the feed (privacy); maybe guild chat for Phase 7 |
| Auctions | `AuctionHouseScript::OnAuctionAdd/Remove/Successful/Expire` | yes | for Phase 7 notifications |
| Server shutdown / restart | `WorldScript::OnShutdownInitiate` / `OnShutdownCancel` / `OnShutdown` | yes | feed `server_restarting` so the backend marks data stale, not "crashed" |
| Errors | none | — | the backend tails `Server.log` / `DBErrors.log` (Phase 2); not the module's job |

So Phase 1 needs **one small core edit**: a boss-encounter hook. Proposed: a `WorldScript` method
`OnEncounterStateChange(InstanceMap* map, uint32 bossId, EncounterState oldState, EncounterState newState)`
(WorldScript is already global, so no new script class), dispatched from `SetBossState` after the
state really changes (not during load, `TO_BE_DECIDED`). About 15 lines over 3 files.

### Opcodes and packet structures

- Opcode numbers: `src/server/game/Server/Protocol/Opcodes.h` (enum, about 1050 CMSG/SMSG names,
  `MAX_OPCODE 0x1FFF`, compressed flag `0x8000`). Handler table: `Opcodes.cpp`
  (`DEFINE_OPCODE_HANDLER(CMSG_..., 0x02FB, status, processing, handler)`, commented "5.4.8 18414").
- There is **no `Packets/` folder** of typed packet classes (unlike later TrinityCore). Packet layouts
  are written inline in the handlers (`src/server/game/Handlers/*Handler.cpp`) and in the
  `Build...Packet` methods of entities, using `WorldPacket` with MoP's bit-packed, byte-shuffled GUIDs
  (`WriteBit`, `WriteGuidMask`, `WriteGuidBytes`). The headless client (Phase 7) mirrors them from
  there, packet by packet.
- Session/socket: `src/server/game/Server/WorldSocket.cpp`, `WorldSession.cpp`; header encryption:
  `src/server/shared/Cryptography/Authentication/AuthCrypt.cpp` (ARC4); login: classic SRP6
  (`SRP6.cpp`, `src/server/authserver/Server/AuthSocket.cpp`) on port 3724. The Battle.net "Authnet"
  path exists in the fork but is disabled.
- `src/tools/packet_log_server` exists (a small control-file tool) and the core has `PacketLog`; worth
  checking in Phase 7 for capturing real-client sessions to compare against.

### Build environment

The fork bundles **Boost 1.91** on the host (`~/skyfire/deps/boost`, the version CMake requires), and
it includes **Boost.Beast** (HTTP + WebSocket over Asio) and **Boost.JSON**. The core already uses
Asio. So `mod-farsight` needs **no new dependency**.

## 2. Phase 1: `mod-farsight` (server module)

Branch `feature/world-viewer` in the fork, from `Development`, PR into `Development` (Q1), folder
`modules/mod-farsight`.

**Files**
```
modules/mod-farsight/
  src/farsight_loader.cpp     Addmod_farsightScripts(): registers the scripts
  src/FarsightWorld.cpp       WorldScript: config load, OnUpdate snapshot, shutdown events, encounter hook
  src/FarsightPlayer.cpp      PlayerScript: event hooks -> ring buffer
  src/Snapshot.h/.cpp         plain structs + collector (world thread only)
  src/EventBuffer.h/.cpp      mutex-protected ring buffer with a global sequence number
  src/HttpServer.h/.cpp       Beast HTTP + WebSocket on its own thread/io_context
  src/Budget.h/.cpp           cost measurement, throttle, self-disable
  conf/farsight.conf.dist
  README.md
```

**Snapshot** (every `Farsight.SnapshotIntervalMs`, default 1000, taken in `OnUpdate`):
- realm id, build revision (`GitRevision`), server time, uptime, tick number, world tick time.
- Per online player (bots included, flagged by account-name prefix): guid, name, account id, bot /
  tester-bot flag, race, class, level, gender, map / zone / area / instance id, x y z o, HP / max,
  power type / value / max, alive / dead / ghost, in combat, target guid, group id, current spell id,
  in-vehicle / on-taxi flags, quest log (quest id + status, 25 slots, cheap).
- Creatures within `Farsight.CreatureRadius` (default 60 yd) of any player, deduplicated, capped at
  `Farsight.MaxCreatures` (default 300): guid, entry, x y z, HP %, alive, in combat, target guid.
- Bot AI state (strategies, last AI step, role, flags, travel point) was added on 2026-12-13 (Q4: later): a read-only `PlayerbotAI::GetStatusView()` in mod-playerbots, read by mod-farsight on the world thread (fork PR, `port/farsight-bot-state`).

**Events**: the hooks in the table above, each with a sequence number, time, realm, type and small
payload (ids, not names; the backend resolves names from the DB). Ring buffer of
`Farsight.EventBufferSize` (default 10 000) so the backend can catch up after a short disconnect.

**Endpoint** (`127.0.0.1`, port 8095 DEV / 8096 STABLE; every request needs
`Authorization: Bearer <token>`, wrong or missing → 401; only GET; refuses to start if the bind address
isn't a loopback address):
- `GET /v1/health` – enabled, rate, cost metrics, budget state, buffer sequence range.
- `GET /v1/snapshot` – latest snapshot (JSON).
- `GET /v1/events?since=<seq>&limit=<n>` – events after a sequence number.
- `GET /v1/stream` (WebSocket) – pushes every snapshot and every event as they happen; a client
  sends nothing but pings.

**Performance budget**: time the collector and every hook with `steady_clock`; keep an average over
the last N ticks. Over `Farsight.BudgetMsPerTick` (default 1.0 ms average): double the snapshot
interval (1 s → 2 s → 5 s), shrink the creature radius; if still over at the slowest step, switch
itself off, log why at ERROR, and report `disabled_reason` in `/v1/health` (the HTTP server stays up
so the backend can see it). It recovers only on `.reload config` or restart. JSON serialisation happens on
the network thread, not the world thread.

**Config** (`<prefix>/etc/farsight.conf`, not in git; `.dist` template committed):
`Farsight.Enable`, `Farsight.BindIP`, `Farsight.Port`, `Farsight.Token`, `Farsight.SnapshotIntervalMs`,
`Farsight.CreatureRadius`, `Farsight.MaxCreatures`, `Farsight.EventBufferSize`,
`Farsight.BudgetMsPerTick`, `Farsight.SpellCastEvents` (default 0), `Farsight.BotAccountPrefixes`
(default `RNDBOT,AHBOT`).

**Done when**: builds in the fork on the host (GCC 14); on the DEV realm with 10 bots, `curl` with
the token returns a snapshot and live events, without the token returns 401, the port is only on
127.0.0.1 (`ss -tlnp`), and the measured cost stays well under budget (target < 0.3 ms average). Test
steps go into `skyfire_port_plan/TESTING.md` as for every fork PR. No `REALM_NEWS.md` line (players
don't notice it).

## 3. Phase 2: backend + CLI (this repo)

- **Stack**: Python 3.12 (on the host) in a venv, FastAPI + uvicorn, `websockets`/`httpx` for the
  module feed, **SQLite** (WAL mode) for Farsight's own data. One process, systemd unit
  `farsight-backend` running as `william`, with `AmbientCapabilities=CAP_NET_BIND_SERVICE` to bind :80
  on the ZeroTier IP (10.147.19.198) and 127.0.0.1 only. Config `~/farsight/config.toml` (gitignored;
  `config.example.toml` committed) holds the module tokens, admin token and DB credentials.
- **Feed consumer**: one WebSocket client per realm, reconnect with backoff, catch up with
  `/v1/events?since=` after a gap. A realm is `stale` after 5 s without a snapshot.
- **Storage**: trails (a point when an entity moved > 1 yd or every 10 s, players/bots only), events,
  alerts, audit log, log lines. Rough size: ~20 entities → well under 1 GB for 7 days of trails.
- **API** (admin token only in Phase 2; login and roles are Phase 4): `/api/status`,
  `/api/{realm}/players`, `/api/{realm}/players/{name}`, `/api/{realm}/trail/{name}?minutes=`,
  `/api/{realm}/events?since=&type=`, `/api/{realm}/wait` (long-poll), `/api/logs?realm=&since=&level=&q=`,
  `/api/alerts`. Every response carries `realm`, `data_age_s` and `stale`.
- **CLI** `farsight` (same package, talks to the API with the admin token): `status`, `players`,
  `player <name>`, `trail`, `events`, `wait`, `logs`, `alerts`. JSON by default, `--pretty`.
  Documented in `docs/API.md` with example output.
- **Wait-for-event**: in-memory matchers fed by the live stream (event type + filters such as char,
  quest, map; or state conditions: HP below X, on map Y, within Z yards of a point). Server-side
  timeout cap (10 min); returns the match or `{"timeout": true, "last_state": ...}`.
- **Logs and crashes**: tail `~/skyfire/{dev,stable}/logs/{Server,DBErrors,Auth}.log` (handle
  rotation), plus `journalctl -u skyfire-world-*` for exit codes; a worldserver exit that isn't a
  shutdown/restart becomes a `crash` alert with the last log lines. Core dumps: units have
  `LimitCORE=infinity`; check `kernel.core_pattern` and add `gdb` backtraces if cores are kept (Q11).
- **Retention**: daily job; defaults trails 7 d, events 30 d, logs 14 d, audit/test results 365 d;
  disk warning above 85 % use.
- **Backups**: `sqlite3 .backup` of Farsight's DB into `~/skyfire/backups/`, called from the existing
  `backup.sh` (so it also reaches the NAS).
- **Updating**: `deploy/update.sh` (git pull, install into the venv, restart, health check, roll back
  to the previous commit if the check fails).
- **Alerts**: realm down, crash, module disabled for performance, disk low; rate-limited; shown by
  `farsight alerts` (web banner comes with Phase 3).
- **Networking**: install ZeroNSd on the host for `farsight.home.arpa`, UFW rule
  `allow in on ztre47hldi to any port 80 proto tcp`, verify from the Windows PC that the name loads and
  that 192.168.1.205:80 does not answer.
- **DB access**: a SELECT-only MySQL user (`farsight_ro`) on `auth`, `characters_*`, `world_*`,
  needed in Phase 2 only to resolve names (character, creature, quest) for events.

## 4. Open questions

1. **Decided (2026-12-12): `Development`.** Base branch for `feature/world-viewer`. You asked for it to come from `stable`. In the fork the
   branch is `Stable`, and it is **981 commits behind `Development`**. The DEV realm (where Phase 1 is
   tested, since STABLE is view-only) runs `Development`; building a `Stable`-based branch there would
   roll the DEV realm back by 981 commits while testing. The workspace rules also send every fork PR
   into `Development`. Recommendation: branch from `Development`, PR into `Development`; it reaches
   STABLE with your next Development → Stable merge. Since the module is a new folder plus one small
   hook, it would merge cleanly into either branch. Which do you want?
2. **Done (2026-12-12).** Cause: unattended-upgrades upgraded `mysql-server`, which stopped MySQL
   and, through `Requires=mysql.service`, every SkyFire unit; nothing started them again. Fixed with a
   MySQL drop-in that `Wants=` the SkyFire units (see `~/skyfire/SETUP_NOTES.md`). Original question:
   the STABLE worldserver was down. It stopped on 2026-12-08 at 06:24 (exit code 2, the
   `server restart` code), and systemd did not restart it (0 restarts, unit "failed"). Do you want me to
   start it (`sudo systemctl start skyfire-world-stable`) and look into why it didn't come back?
3. **Decided (2026-12-12): yes.** One core hook for boss encounters (`OnEncounterStateChange`, from `InstanceScript::SetBossState`).
   OK to add it in the same PR?
4. **Decided (2026-12-12): later.** Bot AI state in the snapshot needs mod-playerbots to expose a small read-only accessor (active
   strategies, current action, master). That is a mod-playerbots change, so it goes to both repos
   (fork PR + mod-tester-playerbots). Do it in Phase 1, or leave it for later (Phase 5 with the bot
   commands)?
5. **Decided (2026-12-12): kept.** Defaults: creature radius 60 yd, max 300 creatures, 1 Hz, budget 1 ms/tick average. Fine?
6. **Decided (2026-12-13): SQLite.** SQLite for Farsight's own data (instead of a `farsight` MySQL database). It keeps Farsight
   entirely apart from the game DB server and is easy to back up. OK?
7. **Decided (2026-12-13): ZeroTier Central; the owner puts the API token in `/etc/zeronsd/token` (root-only) themselves.** ZeroNSd needs a ZeroTier Central API token, which only you can create (I never handle
   credentials). Is `MoPServerLAN` managed on ZeroTier Central (my.zerotier.com) rather than a
   self-hosted controller? If it is, please create a token and put it in a file on the host (e.g.
   `/etc/zeronsd/token`, root-only), and turn on "Allow DNS" in the ZeroTier client on the PC and phone.
8. **Decided (2026-12-13): bind directly with `CAP_NET_BIND_SERVICE`.** Port 80: bind uvicorn directly with `CAP_NET_BIND_SERVICE` (simplest, recommended) or put a
   reverse proxy (Caddy/nginx) in front now?
9. **Decided (2026-12-13): yes, create `farsight_ro`.** SELECT-only MySQL user: creating `farsight_ro` needs MySQL root (`sudo mysql`), since the
   `skyfire` user can't create users. OK to create it in Phase 2?
10. **Decided (2026-12-13): `~/farsight`.** Where Farsight lives on the host: `~/farsight` (clone + venv + config + data), next to
    `~/skyfire`. OK?
11. **Decided (2026-12-13): yes (gdb + size-capped core dumps).** Crash backtraces: OK to install `gdb` on the host and keep core dumps for the worldservers
    (in a size-capped folder) so Farsight can attach backtraces to crash alerts?
12. **Decided (2026-12-13): keep it separate; revisit in Phase 8.** The existing **feedback upload API** (`:8443`, bug reports from the launcher/addon) overlaps with
    Phase 8's launcher reporting. Keep it separate, or fold it into Farsight later?
