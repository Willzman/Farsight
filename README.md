# Farsight

**A headless client and live world viewer for a Mists of Pandaria 5.4.8 private server.**

Farsight lets you — and, more importantly, an AI agent — **see** the game world live, **do** things in it, and **check** the results, without sitting in the game client. It's built so that most in-game testing (quests, spells, dungeons, spawns, bots) can be run and reviewed from a web page, a CLI, or a JSON API.

> Status: **early planning.** Nothing is implemented yet. See [`docs/PLAN.md`](docs/PLAN.md) for the roadmap.

---

## What it does

| Part | What it gives you |
|---|---|
| **Live world viewer** | Every player and bot on a 2D zone map, updating about once a second: position, HP, target, quest state, bot AI state. Click for details, see movement trails, spawn-density heatmaps, and a live event log. |
| **Armory + Auction House** | Character profiles like the official Armory (gear, talents, professions, reputations, guild), achievements, activity feeds, raid progression, collections (mounts, pets, battle pets, titles), in-game-style tooltips, a talent calculator, guild pages and news, the in-game calendar, realm status, and a searchable Auction House for each faction. View-only; players see the stable realm, admins see both. A 3D character viewer comes last. |
| **Remote features** | Like the old Armory app: real players sign in with their game account to use the Auction House (buy, and later sell and collect), chat with their guild, RSVP to calendar events, and get outbid/sold notifications. Stable realm only; not available to GM or bot accounts. |
| **Command API + GM console** | Admins run GM commands and playerbot commands (teleport, add items, start/complete quests, send bots into dungeons) from the API, CLI, or a GM console page on the website. Anything goes on dev; on stable only a short list of safe commands (announce, server info, kick, unstuck, scheduled restart). Every command is logged. |
| **Client-data checks** | Compares the server's world database against the real 5.4.8 client data to find broken references: missing display IDs, spells, items, area triggers, quest POIs, plus stacked or duplicate spawns and overcrowded areas. |
| **Headless client** | A graphics-free client that logs in over the real 5.4.8 protocol, plays a character, and checks every packet the server sends against client data, catching bugs a real client would trip on. |
| **Testing toolkit** | Wait-for-event API, one-command dev snapshot/restore, test characters on demand, searchable server logs and crash backtraces, a "why can't this character take this quest?" explainer, dev time controls, build-by-build regression compare, a coverage map with known issues, and combat log capture with DPS/HPS summaries. |
| **Test runner** | Scripted scenarios ("take this character through the Jade Forest quest chain") and overnight sweeps that write reports. |

It's designed **JSON-first**: everything visible in the web UI is also available as compact, documented JSON through the API and CLI, so an agent can use it as well as a person can.

## How it fits together

```
 ┌──────────────────────────── server (Linux) ────────────────────────────┐
 │  worldserver  ──  mod-farsight  (snapshot + event feed, read-only)     │
 │       │                 │  HTTP / WebSocket, localhost, token auth     │
 │   SOAP / RA             │                                              │
 └───────┼─────────────────┼──────────────────────────────────────────────┘
         │                 │
 ┌───────┴─────────────────┴──────── Farsight (this repo) ───────────────┐
 │  backend   – trails, event history, command layer (dev realm only)    │
 │  web UI    – 2D zone maps, dots, trails, heatmaps, event log          │
 │  CLI       – `farsight players`, `farsight events --since 5m`, ...    │
 │  data      – client DBC/DB2 + map tile extraction, cross-checks       │
 │  client    – headless 5.4.8 test client                               │
 │  runner    – scripted tests + reports                                 │
 └───────────────────────────────────────────────────────────────────────┘
```

- **`mod-farsight`** lives in the server fork (`modules/mod-farsight`) and only reads world state; it never changes anything.
- **`mod-farsight-remote`** (later) is a separate small module that lets the remote Auction House work from wherever a character is, so characters are **never teleported**.
- **Everything else** lives in this repo.

## CLI

Available now (Phase 2; full reference with example output in [`docs/API.md`](docs/API.md)):

```bash
farsight status                                   # realms, feeds, module cost, alerts, disk
farsight players dev [--bots|--no-bots]           # everyone online with position, level, state
farsight player dev Keluri                        # one character: state, quests, recent events
farsight trail dev Keluri --since 30m             # where a character has been
farsight events dev --type kill,quest_status --since 5m
farsight wait dev --event quest_status --char Keluri --where quest=30274 --timeout 5m
farsight wait dev --char Keluri --hp-below 30 --timeout 2m
farsight logs --realm dev --level error --since 10m
farsight alerts [--all] [--ack ID]
```

Planned: `density`, `char` (Armory), `ah search`, `cmd` (GM commands; stable: safe allowlist only).

## Safety rules

- The **stable realm is view-only.** All commands and tests run on the **dev realm** only. The one exception is the remote features (Auction House, guild chat, calendar RSVP) used by real players (never GM or bot accounts), which goes through the normal game protocol, not database writes.
- Tester bots never use the Auction House.
- The viewer and server module are **read-only**; they never write to the game databases (DB reads use a SELECT-only MySQL user).
- `mod-farsight` binds to **localhost only**. The Farsight web UI/API is reachable only over a **private ZeroTier network**, at `http://farsight.home.arpa`, and requires a **token**. Nothing is exposed to the public internet.
- **No client game files or extracted data are committed** to this repo. You extract them yourself from your own client.

## Requirements

- A SkyFire_548-based server (5.4.8) with `mod-farsight` built in
- Python 3.11+ for the backend and CLI; `python3-venv`; `gdb` + `systemd-coredump` for crash backtraces (optional)
- A 5.4.8 client (build 18414) to extract map tiles and DBC/DB2 data from

## Access

Farsight runs on the server PC and is reached over ZeroTier:

- The server PC, your PC and phone are members of a private ZeroTier network (only your own devices).
- **ZeroNSd** (ZeroTier's DNS server) runs on the server PC and gives members names under `home.arpa`, so Farsight is at `http://farsight.home.arpa`.
- Plain HTTP is fine to start: ZeroTier already encrypts the traffic. HTTPS can be added later with a reverse proxy.

### Setting up the name (done on our server 2026-12-13)

1. Install ZeroNSd on the server from its GitHub release (`zeronsd-ubuntu22_0.5.2_amd64.deb` works on Ubuntu 24.04).
2. Create a ZeroTier Central API token and save it as root-only `/etc/zeronsd/token` (never in git).
3. Add the name: `echo "<server ZeroTier IP> farsight" | sudo tee /etc/zeronsd/hosts`.
4. `sudo zeronsd supervise -t /etc/zeronsd/token -d home.arpa -f /etc/zeronsd/hosts <network id>`, then
   `sudo systemctl daemon-reload && sudo systemctl enable --now zeronsd-<network id>`.
5. Firewall: allow port 53 only on the ZeroTier interface, e.g.
   `sudo ufw allow in on <zt interface> from <zt subnet> to any port 53`.
6. On every device, turn on **Allow DNS** in the ZeroTier app. Check with `nslookup farsight.home.arpa <server ZeroTier IP>`.

## Built to stay healthy

- `mod-farsight` has a performance budget and throttles or switches itself off rather than lag the server.
- Retention limits and disk warnings keep history from filling the drive.
- Stale data is flagged clearly, so the map never shows frozen dots that look live.
- Farsight's own data (audit log, history, test results) is backed up nightly, and Farsight updates with the server's auto-updater.
- Admin alerts show on the website and CLI: realm down, crashes, low disk, failing test sweeps.

## Who sees what

Every page needs a login with your game account.

- **Admins** (GM accounts): everything, on both realms: live map, bots, tests, commands on dev. Admins can also try the remote features on the dev realm (with test accounts) to test them before players use them on stable.
- **Players** (normal accounts): the Armory, Auction House, guild, calendar and remote features, for the **stable realm only**.
- **Bot accounts** can't sign in.

## Setup

On the server (our layout: everything under `~/farsight`, secrets in `~/farsight-secrets`):

1. **Module**: build the server with `modules/mod-farsight` (SkyFire fork), copy
   `etc/farsight.conf.dist` to `etc/farsight.conf`, set `Farsight.Enable = 1` and a token
   (`openssl rand -hex 32 > ~/farsight-secrets/dev.token`, mode 600), restart the worldserver.
2. **Backend**:
   ```bash
   git clone https://github.com/Willzman/Farsight.git ~/farsight && cd ~/farsight
   python3 -m venv venv && venv/bin/pip install ./backend
   mkdir -p var && cp config.example.toml config.toml && chmod 600 config.toml   # then edit
   (umask 077; openssl rand -hex 32 > ~/farsight-secrets/admin.token)
   ```
3. **Read-only MySQL user** (password in `~/farsight-secrets/mysql_ro.password`, mode 600):
   `CREATE USER 'farsight_ro'@'localhost' IDENTIFIED BY '...'` and
   `GRANT SELECT ON <db>.*` for `auth`, `characters_*` and `world_*`. Nothing else.
4. **Service**: `sudo cp deploy/farsight-backend.service /etc/systemd/system/ && sudo systemctl
   daemon-reload && sudo systemctl enable --now farsight-backend` (binds :80 with
   `CAP_NET_BIND_SERVICE`, on the addresses in `config.toml` only).
5. **Firewall**: `sudo ufw allow in on <zt interface> from <zt subnet> to any port 80 proto tcp`.
6. **Crash backtraces** (optional): `sudo apt install gdb systemd-coredump`, and cap core storage in
   `/etc/systemd/coredump.conf.d/` (`MaxUse=`, `ExternalSizeMax=`). Worldserver units need `LimitCORE=infinity`.
7. **Map tiles** (web map and `farsight render`), made on the PC with the client, never committed:
   ```bash
   python -m venv .venv && .venv/Scripts/pip install pillow
   # StormLib.dll (MIT; build it with the launcher repo's tools/build-stormlib.ps1, or set STORMLIB_DLL)
   .venv/Scripts/python -I data/extract_maps.py --client "C:/WoW-5.4.8-18414-enUS" --out data/out/tiles
   tar -C data/out -cf - tiles | ssh william@192.168.1.205 "tar -C ~/farsight/var -xf -"
   ```
   Map, zone and area names come from the DBCs the server already has (`~/skyfire/data/dbc`).
8. **Icons** for the Armory (items, spells, achievements), also made on the PC, never committed:

   ```
   .venv/Scripts/python -I data/extract_icons.py --client "C:/WoW-5.4.8-18414-enUS" --out data/out/icons
   tar -C data/out -cf - icons | ssh william@192.168.1.205 "tar -C ~/farsight/var -xf -"
   ```

9. **3D models** for the Armory character viewer (Phase 9), also made on the PC, never committed.
   The script asks the server which models and textures its characters need, converts them from the
   client (M2 + skin to JSON/binary, BLP to PNG) and uploads them; run it again after new gear shows up:

   ```
   .venv/Scripts/python -I data/extract_models.py --client "C:/WoW-5.4.8-18414-enUS" --server william@192.168.1.205
   ```

   **On the server instead (since 2026-12-16):** the server has its own copy of the client in
   `~/reference/WoW-5.4.8-18414-enUS` and StormLib built as `~/opt/stormlib/libstorm.so`
   (`cmake -DBUILD_SHARED_LIBS=ON -DSTORM_USE_BUNDLED_LIBRARIES=ON`; `mpq.py` finds it there), so steps 7-9
   can run there with the backend's venv, writing straight into `~/farsight/var`:

   ```bash
   cd ~/work/Farsight      # a work clone; ~/farsight is the deployed copy
   ~/farsight/venv/bin/python -I data/extract_maps.py   --client ~/reference/WoW-5.4.8-18414-enUS --out ~/farsight/var/tiles
   ~/farsight/venv/bin/python -I data/extract_icons.py  --client ~/reference/WoW-5.4.8-18414-enUS --out ~/farsight/var/icons
   ~/farsight/venv/bin/python -I data/extract_models.py --client ~/reference/WoW-5.4.8-18414-enUS --server local
   ```

10. **Commands and dev tools** (Phase 5): in `config.toml`, set `ra_port` per realm, `[commands]
   ra_credentials_file` (a file with `user=` and `password=` lines of a GM account whose level reaches
   `Ra.MinLevel`, chmod 600) and `[devtools] mysql_defaults_file` (a mysql option file that can dump and
   restore the DEV characters DB). For snapshot **restore**, the service must be allowed to stop and
   start the DEV worldserver unit (installed on the server 2026-12-13). Install this polkit rule as
   `/etc/polkit-1/rules.d/50-farsight-dev-world.rules` (it allows only that unit, only start/stop/restart,
   only for `william`):

   ```js
   polkit.addRule(function (action, subject) {
       if (action.id == "org.freedesktop.systemd1.manage-units" &&
           action.lookup("unit") == "skyfire-world-dev.service" &&
           ["start", "stop", "restart"].indexOf(action.lookup("verb")) >= 0 &&
           subject.user == "william") {
           return polkit.Result.YES;
       }
   });
   ```

11. **Backups**: add `~/farsight/venv/bin/farsight-backend --dump-sql "$D/farsight_$ts.sql.gz"` to the
   nightly backup script (restore: `zcat FILE | sqlite3 farsight.db`).

Updating: `~/farsight/deploy/update.sh` (pull, install, restart, health check, rolls back to the
previous commit if the check fails).


## Roadmap

1. `mod-farsight` server module: snapshot + event feed
2. Backend + CLI: trails and event history
3. Web UI: 2D zone maps
4. Armory + Auction House browser, guild news, progression, collections, calendar, realm status
5. Command API + GM console page (everything on dev, safe allowlist on stable), including playerbot commands
6. Client-data extraction + cross-checks + spawn reports
7. Headless client, then remote features (stable, real players only): AH, notifications, guild chat, calendar RSVP
8. Test runner + reports; in-game addon and launcher reporting
9. 3D character viewer

All nine phases are done (2026-12-13).

Details in [`docs/PLAN.md`](docs/PLAN.md).

## Related

- Server fork: [Willzman/SkyFire_548](https://github.com/Willzman/SkyFire_548)
- Launcher: [Willzman/MoP-5.4.8-Launcher](https://github.com/Willzman/MoP-5.4.8-Launcher)

## License

GPL-3.0. See [LICENSE](LICENSE).

World of Warcraft and Mists of Pandaria are trademarks of Blizzard Entertainment. This project is not affiliated with or endorsed by Blizzard, and ships no Blizzard game files.
