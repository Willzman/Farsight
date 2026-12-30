# Farsight API

Every endpoint and CLI command, with an example response. Filled in as the phases land.

## Internal: the `mod-farsight` feed (Phase 1)

Served by the worldserver module on `127.0.0.1` only (DEV 8095, STABLE 8096), for the Farsight
backend on the same host. Not reachable over ZeroTier. Every request needs
`Authorization: Bearer <token>` (`Farsight.Token` in the realm's `etc/farsight.conf`); GET only.

| Path | Returns |
|---|---|
| `/v1/health` | module state, throttle level, cost metrics, snapshot age, event range, clients |
| `/v1/snapshot` | latest snapshot: players/bots and creatures near them |
| `/v1/events?since=<seq>&limit=<n>` | events after a sequence number |
| `/v1/stream` | WebSocket: latest snapshot, then every snapshot and event live |

Full field list and event types: `modules/mod-farsight/README.md` in the SkyFire fork
(`feature/world-viewer`).

Example `/v1/health`:

```json
{"v":1,"kind":"health","realm":2,"rev":"d12ab3d7b8b1","branch":"feature/world-viewer","t":1765603200000,
 "uptime":120,"active":true,"disabled_reason":null,"level":0,"interval_ms":1000,"radius":60.0,
 "max_creatures":300,"budget_ms_per_tick":1.000,
 "cost":{"window_ticks":200,"avg_ms_per_tick":0.0400,"hooks_ms_per_tick":0.0010,"collect_ms_per_snapshot":0.780,"max_tick_ms":1.100},
 "snapshot":{"seq":118,"age_ms":420,"players":10,"creatures":143,"creatures_truncated":false},
 "events":{"first_seq":1,"last_seq":57,"buffered":57,"capacity":10000,"spell_casts":false},
 "clients":1,"streams":1}
```

Example event:

```json
{"v":1,"kind":"event","seq":42,"t":1765603211523,"realm":2,"type":"kill","guid":17,"name":"Wicodar",
 "creature":301778,"spawn":118245,"entry":59114,"map":870,"instance":0}
```

## Backend API and CLI (Phase 2)

Served by `farsight-backend` on port 80 of `127.0.0.1`, the ZeroTier IP and the home LAN IP (192.168.1.205)
(`http://farsight.home.arpa` over ZeroTier, `http://farsight.local` or `http://192.168.1.205` on the LAN). Phase 2 has one role: **admin**, with the token in
`~/farsight-secrets/admin.token` on the server (`Authorization: Bearer <token>`; wrong or missing →
401). Logins and the player role come in Phase 4. Every realm-scoped response carries
`realm`, `data_age_s` (seconds since the last snapshot) and `stale` (feed down or data older than 5 s).
Realms: `dev`, `stable` (no feed until STABLE runs mod-farsight). Errors are `{"error": ..., "status": n}`.

The CLI `farsight` (in the venv: `~/farsight/venv/bin/farsight`, or `python -m farsight.cli`, standard
library only) prints compact JSON; `--pretty` indents. Settings: `FARSIGHT_URL` (default
`http://127.0.0.1`), `FARSIGHT_TOKEN` or `FARSIGHT_TOKEN_FILE` (default `~/farsight-secrets/admin.token`).
Exit codes: 0 ok, 1 wait timed out, 2 error. Durations: `30s`, `5m`, `2h`, `1d`.

| CLI | API | What |
|---|---|---|
| `farsight status` | `GET /api/status` | realms (unit state, feed, module rev/cost, online counts), authserver, open alerts, MySQL, disk, row counts |
| `farsight players <realm> [--bots\|--no-bots]` | `GET /api/{realm}/players?bots=0\|1` | who is online (summary) |
| `farsight player <realm> <name> [--events N]` | `GET /api/{realm}/players/{name}` | live state with quest titles + recent events; offline: last saved state from the characters DB |
| `farsight trail <realm> <name> [--since 1h]` | `GET /api/{realm}/trail/{name}?minutes=` | movement points (moved > 1 yd, or every 10 s) |
| `farsight events <realm> [--type a,b] [--char X] [--since 10m] [--after ID] [--limit N]` | `GET /api/{realm}/events?type=&char=&minutes=&since=&limit=` | stored events (newest N, or all after id `since`) |
| `farsight wait <realm> ...` | `GET /api/{realm}/wait?...&timeout=` | block until an event or a state condition (max 10 min) |
| `farsight logs [--realm dev\|stable\|auth] [--since 10m] [--level error] [--source Server] [--grep txt]` | `GET /api/logs?realm=&minutes=&level=&source=&q=&since=&limit=` | server log lines |
| `farsight alerts [--all] [--ack ID]` | `GET /api/alerts?all=1`, `POST /api/alerts/{id}/ack` | open alerts / history / acknowledge |
| | `GET /api/{realm}/snapshot` | the raw latest module snapshot |
| | `GET /api/health` | `{"ok":true,...}` (used by `deploy/update.sh`) |

### Events

Module events (see the feed section above), enriched with names from the world DB:
`creature_name` (kill, killed_by_creature), `quest_title` (quest_*), `item_name` (loot,
quest_reward_item), `status_name` (quest_status: complete, incomplete, failed, ...), `state_name`
(encounter: in_progress, done, fail, ...). Each stored event gets an `id` (Farsight's own, stable
across worldserver restarts; use it as `--after`). Events the backend adds (`"source":"backend"`):

| Type | When |
|---|---|
| `realm_up` | the feed sees a new worldserver start (`rev`, `branch`) |
| `server_exit` | the worldserver unit's main process exited (`code`, `status`, `signal`, `exit`: shutdown, restart, crash, error_exit, killed) |
| `crash` | an exit that was a crash or an error exit (also raises a `crash` alert) |
| `feed_gap` | events were lost while the backend was disconnected longer than the module's buffer |

### Wait

Event mode: `type` (one or more, comma-separated) plus any field filters (`char`, `quest`, `entry`,
`map`, `status`, ...; CLI `--where field=value`). With `since=<id>` (`--after`) events already stored
after that id count too, so nothing is missed between two calls. State mode: `char` plus conditions
checked on every snapshot: `hp_below`, `hp_above` (percent), `dead`, `alive`, `map` (`--on-map`), `zone`,
`area`, `level_at_least`, `in_combat`, `near=x,y,r` or `x,y,z,r`, `online`, `offline`, `power_above`, `power_below` (percent of
max mana/energy/rage).

```
$ farsight wait dev --event quest_status --char Keluri --where quest=30274 --where status=1 --timeout 5m
$ farsight wait dev --event kill --timeout 60
{"realm":"dev","data_age_s":1.0,"stale":false,"matched":true,"event":{"seq":1105,"t":1797145741981,"realm":2,
 "type":"kill","guid":44,"name":"Womijemo","creature":8169647,"spawn":8169647,"entry":58415,"map":870,
 "instance":0,"creature_name":"Mountain Yak","id":1106},"waited_s":5.2}
$ farsight wait dev --char Keluri --hp-below 1 --timeout 3          # exit code 1
{"realm":"dev","data_age_s":1.1,"stale":false,"matched":false,"timeout":true,"last_state":{...},"last_event_id":1190,"waited_s":3.0}
$ farsight wait dev --event realm_up --after 1203 --timeout 8m       # after a restart
```

### Examples

`farsight players dev` (shortened):

```json
{"realm":"dev","data_age_s":0.7,"stale":false,"count":10,"players":[{"name":"Womijemo","guid":44,"level":90,
 "race":"Tauren","class":"Druid","bot":true,"tester_bot":false,"gm":false,"map":870,"zone":5841,"area":6087,
 "pos":[2899.3,1985.3,640.1],"hp_pct":93.1,"life":"alive","combat":false}]}
```

`farsight player dev Keluri` → `player` has every snapshot field plus `race`/`class` names, `hp_pct`,
`online` and `quests: [{"id":30274,"status":"incomplete","title":"The Arcanic Oubliette"}, ...]`, and
`recent_events`. Offline: `{"guid","account","name","race","class","gender","level","map","zone","x","y","z","online":false,"logout_time"}`.

`farsight trail dev Keluri --since 5m`:

```json
{"realm":"dev","data_age_s":0.8,"stale":false,"name":"Keluri","minutes":5.0,"count":7,
 "fields":["t","map","zone","x","y","z","hp_pct","life"],
 "points":[[1797145698933,870,6134,-1828.0,927.0,40.0,83.8,"alive"]]}
```

`farsight logs --realm dev --since 30m --limit 1`:

```json
{"count":1,"last_id":61,"logs":[{"id":61,"realm":"dev","source":"Server","t":1797145741453,"level":"info",
 "line":"MMAP loaded name:Pandaria, id:870, x:35, y:31 (mmap rep.: x:35, y:31)"}]}
```

Log lines have no timestamps in the files, so `t` is when Farsight read them. Levels: `db_error`
(everything in DBErrors.log), `error`, `warning`, `info` (keyword heuristic).

`farsight alerts` (a crash; `--ack 1` acknowledges it):

```json
{"count":1,"alerts":[{"id":1,"t":1797146196785,"realm":"dev","kind":"crash","severity":"critical",
 "message":"dev worldserver crash (dumped SEGV)","details":{"unit":"skyfire-world-dev","code":"dumped",
 "status":11,"signal":"SEGV","exit":"crash","exit_t":1797146190240,"last_log_lines":["..."],
 "backtrace":"Program terminated with signal SIGSEGV, Segmentation fault.\n#0 ..."},
 "last_t":1797146196785,"count":1,"resolved_t":null,"acked_t":null}]}
```

Alert kinds: `realm_down` (a worldserver or the authserver not active for 60 s; resolves itself),
`crash` (with the last 40 log lines and a gdb backtrace from the core dump), `module_disabled`,
`module_throttled`, `module_unreachable` (worldserver up 4 min but no feed), `feed_gap`, `disk_low`
(above 85 %). A repeat of an open alert only bumps its `count`/`last_t`.

## Web map and its API (Phase 3)

Pages: `/login` (admin token → 30-day session cookie, HttpOnly, SameSite=Strict; changing the admin
token signs everyone out), `/map` (live map), `/logout` (POST). Every page, `/static/*` and `/tiles/*`
need the session; every `/api/*` route takes the session cookie or the bearer token. Ten wrong tokens
from one address in 5 minutes block that address for the rest of the 5 minutes.

Deep links: `/map?realm=dev&char=Keluri` (follow a character) or `/map?realm=dev&map=870&x=-1828&y=927&zoom=6`.

| CLI | API | What |
|---|---|---|
| `farsight maps` | `GET /api/maps` | maps with tiles and/or world-map pictures: `tiles` (bounds, zoom levels), `worldmap` (zone and dungeon-floor pictures with world bounds and `url`), `zones` |
| `farsight render <realm> --char X [--radius 150] [--size 768] [--trail 10m] [--out file.png]` | `GET /api/{realm}/render?char=&radius=&size=&trail_minutes=` (or `map=&x=&y=`) | PNG of the map around a character or point: tiles, players/bots (class colours, names), creatures near them, the character's trail, a scale bar |
| `farsight spawns <realm> --map 870` | `GET /api/{realm}/spawns?map=` | creature spawns of a map from the world DB: `fields` `[guid, entry, x, y, z, name]` |
| | `GET /tiles/{map}/{z}/{x}_{y}.webp` | map tiles (204 where there is none) |
| | `GET /tiles/worldmap/{zone_<id> or floor_<id>_<floor>}.webp` | world-map pictures (1002 x 668) |
| | `WS /api/{realm}/stream?map=<id>` | live feed for the page: a `snapshot` message (players with names, creatures as rows of `creature_fields`), then `event` messages, a `ping` every 15 s; send `{"map": id}` to switch map |

Players in `/api/{realm}/players`, `/players/{name}` and the stream now carry `map_name`,
`zone_name`, `area_name` (from the client DBCs the server already has).

Bots (players with a mod-playerbots AI) carry `ai` in `/players/{name}` and the stream (since
2026-12-13; the fork's `port/farsight-bot-state`): the last step of the bot's AI tick, its role, the
combat (`co`) and non-combat (`nc`) strategies that are on, its quest/grind/stay/resting/follow flags,
its travel point (`[map, x, y, z]` or null) and how long it has stood still:

```json
"ai":{"step":"combat","role":"damage","ticks":132,"still_s":0,
      "co":["grind","dps","dps assist","threat","wait for attack","offheal","aoe","boost","avoid aoe"],
      "nc":["food","loot","quests","grind"],"quests":true,"grind":true,"stay":false,"resting":false,
      "follow":false,"travel":null}
```

`farsight spawns dev --map 870` (shortened):

```json
{"realm":"dev","data_age_s":0.4,"stale":false,"map":870,"count":39946,"fields":["guid","entry","x","y","z","name"],
 "spawns":[[8161873,59114,1254.2,-1201.6,438.9,"Shado-Pan Trainee"]]}
```

Stream snapshot message (shortened):

```json
{"kind":"snapshot","realm":"dev","data_age_s":0.1,"stale":false,"t":1797146896000,"seq":5120,"map":870,
 "players":[{"name":"Keluri","level":90,"race":"Gnome","class":"Rogue","bot":true,"map":870,"zone":6134,
   "zone_name":"Krasarang Wilds","pos":[-1828.0,927.0,40.0],"hp_pct":99.6,"life":"alive","combat":false,
   "o":1.57,"target":null,"spell":0,"power_pct":100.0}],
 "creature_fields":["guid","entry","name","x","y","z","hp_pct","alive","combat","target"],
 "creatures":[[9785389,55593,"Sha-Infested Yaungol",2499.6,120.1,474.5,0,false,false,null]]}
```

### Map tiles

Made by `data/extract_maps.py` from your own client (never committed), into `~/farsight/var/tiles`:
`<map id>/<z>/<x>_<y>.webp` plus `manifest.json`. Zoom 6 is the client minimap at full size, one
256 px tile per ADT (533.33 yd), tile `(x, y)` = client `World\Minimaps\<map dir>\map<x>_<y>.blp`.
Plus `worldmap/` (zone and dungeon-floor pictures, bounds in `manifest.json`).
World position → pixel at zoom z: `px = (32 - Y/533.33)·4·2^z`, `py = (32 - X/533.33)·4·2^z`.

## Sign-in, roles, Armory and Auction House (Phase 4)

### Sign-in and roles

The site icon is the only thing served without a login: `GET /site-icon/{name}` for `farsight.svg`,
`favicon.ico`, `favicon-32.png`, `apple-touch-icon.png`, `icon-192.png`, `icon-512.png` and
`manifest.webmanifest`, plus `/favicon.ico` and `/apple-touch-icon.png` for browsers that ask at the
root. Any other name is a 404. The PNG/ICO files are drawn by `web/icons/make_icons.py`.

`POST /login` (form) takes either `username` + `password` (a game account) or `token` (the admin
token). The password is checked against `auth.account` `salt` + `verifier` (SRP6, same maths as the
core's `SRP6::CalculateVerifier`; checked against it) and never stored or logged. Failures all look the
same; the audit log records the reason (`no_account`, `bad_password`, `bot_account`, `locked`, `banned`,
`throttled`). Ten failures in 5 minutes per IP, or per account name, block further tries for a while.

| Role | Who | Sees |
|---|---|---|
| `admin` | GM account (`account_access.gmlevel` > 0 on any realm) or the admin token | everything, both realms |
| `player` | any other game account; names starting with `[accounts] bot_prefixes` (`RNDBOT`, `AHBOT`) are refused | the Armory pages and APIs below for the **STABLE realm only** |

Player requests for any other realm answer **404** `unknown realm` (they can't learn what's there).
Admin-only endpoints (map, tiles, feed, players, events, wait, logs, alerts, status, render, spawns,
the stream) answer **403** `admins only` to players. Players never see bot counts, other players'
gold, or account ids. Game-account sessions last 7 days idle (sliding), 30 days at most.

`GET /api/me`:

```json
{"role":"player","account":57,"realms":["stable"],"can_see_map":false,
 "characters":{"stable":[{"guid":5,"name":"Tess","level":90,"race":"Pandaren","class":"Monk","class_id":10,
   "race_id":24,"faction":"neutral","online":false,"guild":null,"bot":false,"account":57}]},"session_expires":1797782000}
```

### Armory

Every answer starts with `{"realm":"stable","source":"db","t":<ms>}`: it comes from the characters DB,
which the core saves every 15 minutes and at logout (stats only at logout). Names come from the
client DBC/DB2 files on the server (`lookups.py`), items from the world DB.

| CLI | API | What |
|---|---|---|
| `farsight realms` | `GET /api/realms` | realm status: up/down, uptime, players online (admins: also bots and feed state) |
| `farsight chars <realm> <prefix>` | `GET /api/{realm}/characters?q=` | character search (2+ letters) |
| `farsight char <realm> <name>` | `GET /api/{realm}/character/{name}` | profile: title, guild, zone, item level, spec, gear (enchant, gems, reforge, transmog), talents and glyphs per spec group, professions, reputations, saved stats; `money` only for admins and the owner |
| `farsight char <realm> <name> --part statistics` | `GET /api/{realm}/character/{name}/statistics` | statistics (counter achievements) grouped by category, from the criteria counters the server keeps. Per-day averages are shown as totals (`shown_as:"total"`): there is no creation date. Example: `{"name":"Humin","count":28,"categories":[{"category":"Character / Wealth","statistics":[{"id":326,"name":"Gold from quest rewards","value":400,"date":1795996772}]}]}` |
| `farsight achievements <realm> <name> [--incomplete]` | `GET /api/{realm}/character/{name}/achievements?incomplete=1` | earned (with dates and points) and, with `incomplete`, achievements with progress: each criteria `counter` / `needed` |
| `farsight char <realm> <name> --part collections` | `GET .../collections` | mounts (spells with the mounted aura), battle pets (account-wide), titles |
| `farsight char <realm> <name> --part progression` | `GET .../progression` | current lockouts: bosses killed / left per instance and difficulty |
| `farsight char <realm> <name> --part activity` | `GET .../activity?limit=50` | achievements, guild news about the character, and (admins, DEV) epic+ loot, level-ups and boss kills from the feed |
| `farsight guild <realm> "<name>"` | `GET /api/{realm}/guild/{name}`, `GET /api/{realm}/guilds?q=` | level, leader, MOTD, ranks, roster (with guild reputation, last seen), news, perks, guild achievements |
| `farsight items <realm> 2589,6948` | `GET /api/{realm}/items?ids=` | tooltip data: quality, item level, slot, stats, spells, sockets, set, bonding, icon |
| `farsight calendar <realm>` | `GET /api/{realm}/calendar` | events from a week ago on, with invites; players see only events they created or are invited to |
| `farsight talents [class]` | `GET /api/talents`, `GET /api/talents/{class}` | talent calculator data: specs, the 18 talents (tier, column, spell, text), major/minor glyphs, each with `specs`: the spec ids it does something for (a glyph named after, or whose text names, a spell only those specs have; client `SpecializationSpells`), `null` when it is for every spec. The calculator dims glyphs outside the chosen spec |
| | `GET /icons/{name}.webp` | 56 px icons made by `data/extract_icons.py` |

`farsight char dev Keluri` (shortened):

```json
{"realm":"dev","source":"db","t":1797177300000,"character":{"guid":39,"name":"Keluri","level":90,"race":"Gnome",
 "class":"Rogue","class_id":4,"faction":"alliance","online":true,"bot":true,"title":null,
 "guild":{"id":2,"name":"Storm Order","rank":"Initiate"},"zone":{"id":5841,"name":"Kun-Lai Summit"},
 "map":{"id":870,"name":"Pandaria"},"item_level":488.6,"achievement_points":580,"money":87694095,
 "spec":{"id":259,"name":"Assassination","icon":"ability_rogue_eviscerate"},
 "gear":[{"slot":"head","slot_id":0,"item":{"id":105636,"name":"Kor'kron Elite Skullmask","quality":"epic","item_level":572,
   "slot":"Head","stats":[{"type":3,"name":"Agility","value":2243,"primary":true}],"sockets":["Meta","Yellow"],
   "icon":"inv_helm_leather_raidrogue_n_01"},"enchant":null,"gems":[],"reforge":null,"transmog":null}],
 "talent_groups":[{"index":0,"active":true,
   "talents":[{"tier":0,"column":2,"id":108209,"name":"Shadow Focus","icon":"rogue_shadowfocus"}],
   "glyphs":[{"id":714,"spell":63249,"type":"major","name":"Glyph of Vendetta"}]}],
 "professions":[{"id":182,"name":"Herbalism","value":600,"max":600,"kind":"primary"}],
 "reputations":[{"id":69,"name":"Darnassus","parent":"Alliance","standing":14193,"rank":"Honored","value":5193,"max":12000,"at_war":false}],
 "stats":null,"titles_known":0,"honorable_kills":9}}
```

### Auction House

| CLI | API | What |
|---|---|---|
| `farsight ah <realm> [text] [--faction horde] [--quality 3] [--class 4] [--subclass 7] [--min-level] [--max-level] [--item] [--sort unit] [--desc] [--usable-by-class 4 --usable-level 90] [--limit 50]` | `GET /api/{realm}/ah?q=&house=&quality=&item_class=&subclass=&min_level=&max_level=&item=&sort=&dir=asc\|desc&usable_class=&usable_level=&limit=&offset=` | current auctions (cached 60 s) with item, house (from the auctioneer's faction), bid, buyout, seller, `ahbot` / `bot_seller` flags; `houses` counts per house. `sort`: `rarity`, `name`, `level` (required), `ilvl`, `time`, `seller`, `bid`, `buyout`, `unit` (buyout per item, default), `count`; ties by name then unit price; auctions without a buyout stay last. `usable_class` keeps what that class can use (weapon/armor proficiency from the client's `SkillRaceClassInfo.dbc`, the item's allowed classes) at `usable_level` or lower |
| `farsight ah <realm> [text] --compare <realm>/<name> [--spec 259] [--weights "Agility:1,Hit:0.7"] [--upgrades-only] [--sort upgrade]` | `GET /api/{realm}/ah?...&compare=<realm>/<name>&spec=&weights=&upgrades_only=1&sort=upgrade` | Pawn-style upgrade scores (see below): each auction gets `pawn` (`null` when it isn't gear that character can use), the answer gets `pawn` with the weights used and the equipped scores |
| | `GET /api/{realm}/items/pawn?ids=&compare=&spec=&weights=` | the same scores for any items |
| `farsight pawn` | `GET /api/pawn` | default weights per spec id, and the spec used for each class when none is set |
| | `GET /api/item-classes` | item categories and subcategories (client `ItemClass` / `ItemSubClass`) for the AH filters |
| `farsight ah-history <realm> <item> [--days 14]` | `GET /api/{realm}/ah/history/{item}?days=` | price history: `[t, house, listed, min_buyout, median_buyout]` per unit, sampled hourly (a row only when something changed), kept 30 days |

`farsight ah stable linen --faction horde --limit 1`:

```json
{"realm":"stable","source":"db","t":1797177455887,"cache_s":60,"total":46,"offset":0,
 "auctions":[{"id":44737,"house":"horde","item":2589,"name":"Linen Cloth","quality":"common","quality_id":1,"item_level":5,
   "required_level":0,"class":7,"subclass":5,"icon":"inv_fabric_linen_01","count":1,"bid":553,"has_bid":false,
   "buyout":624,"expires":1797195893,"seller":"Snipe","ahbot":true,"bot_seller":true}],
 "houses":{"alliance":14981,"horde":14991,"neutral":14985}}
```

**Pawn-style scores.** Score = sum of stat × weight, plus each socket (not meta) as the best plain
gem for the weights (160 primary or 320 other stat). Both sides are base items: enchants, reforges and
worn gems are left out. Weights: the compared character's active spec (or `spec`), Farsight's own
rough MoP 5.4 values with the primary stat at 1.0 and hit/expertise valued as below the cap; `weights`
replaces them. Rings, trinkets and one-handers are scored against the weaker of the two equipped; a
two-hander against main hand + off hand; bows, guns and crossbows only for hunters, melee weapons
not for hunters.

```json
"pawn":{"score":1376.4,"equipped":732.8,"diff":643.6,"upgrade_pct":87.8,"against":["main_hand"]}
```

The page is `/armory` (hash routes: `#/char/<realm>/<name>/<tab>`, `#/guild/<realm>/<name>`,
`#/ah?...`, `#/calendar`, `#/talents/<class>?s=<spec>&t=<6 digits, 0 = none, 1-3 = column>&g=<glyph ids>`,
`#/realms`). Item tooltips compare with a chosen character's equipped item in that slot.

## Commands, "why" explainer and dev tools (Phase 5, admin only)

Players get **403** on all of these. The checks live in the backend (`commands.py`, `devtools.py`),
so the CLI, the `/console` page and any other caller get the same answers.

### Commands

Commands go to the worldserver's remote console (RA, 127.0.0.1 only) as Farsight's own GM account
`FARSIGHT` (`[commands] ra_credentials_file`, made by `deploy/create_ra_account.py`). **DEV:** any GM or playerbot command. **STABLE:** only the allowlist,
each entry with its own argument check (below). Line breaks (chained commands) are refused everywhere.
Every command, including refused ones, is written to the audit log with who ran it and the output.

| STABLE allowlist | Arguments allowed |
|---|---|
| `announce <message>`, `notify <message>` | 1-200 characters |
| `server info` | none |
| `kick <character> [reason]` | a character name; reason up to 100 characters |
| `unstuck <character> [inn\|graveyard]` | `inn` (hearthstone location, default) or `graveyard`; never `startzone` |
| `server restart <seconds>` | 300-86400, and `confirm: true` |
| `server restart cancel`, `server shutdown cancel` | none |

| CLI | API | What |
|---|---|---|
| `farsight cmd --realm dev ".server info"` | `POST /api/{realm}/command` `{"command": "...", "confirm": false}` | run one command; `--realm` is required |
| `farsight cmd-allowed stable` | `GET /api/{realm}/commands/allowed` | what may run there |
| `farsight cmd-log [--realm dev] [--limit 50]` | `GET /api/commands/log?realm=&limit=&since=` | the command audit log |
| | `GET /api/audit?action=login,command,snapshot_restore&limit=` | the whole audit log |

```json
{"realm":"stable","t":1797179584420,"command":"additem 6948","ok":false,"refused":true,
 "error":"not on the STABLE allowlist; allowed: announce, notify, server info, kick, unstuck, server restart, server restart cancel, server shutdown cancel","ms":0}
{"realm":"stable","t":1797179584614,"command":"server restart 600","ok":false,"needs_confirm":true,"message":"'server restart' needs confirm=true"}
{"realm":"dev","t":1797179583111,"command":"server info","ok":true,"output":"...revision: a6ded2a292fb ...\nOnline players: 10 (max: 10)\n...","ms":1098}
```

### "Why" explainer (read-only, both realms)

| CLI | API | What |
|---|---|---|
| `farsight why quest 30039 --realm dev --char Keluri` | `GET /api/{realm}/why/quest/{id}?char=` | runs the core's `CanTakeQuest` checks in its order (disabled, status, exclusive group, level, class, race, skill, reputation, previous quests incl. other quests' `NextQuestId`, chain, daily/weekly, quest-accept conditions) and checks the quest data (givers and enders exist, are spawned and have the questgiver flag) |
| `farsight why npc 53566 --realm dev` | `GET /api/{realm}/why/npc/{entry}` | AI (SmartAI rows / C++ script), flags, spawns, SmartAI events and actions, loot, vendor, gossip, quests, conditions, and data problems (e.g. SmartAI rows that never run) |
| `farsight why spawn 80054 --realm dev` | `GET /api/{realm}/why/spawn/{guid}` | the same for one spawn, plus its waypoint path |
| `farsight why visible 28647 --char NAME --realm dev [--guid G] [--live]` | `GET /api/{realm}/why/visible/{entry}?char=&guid=&live=` | which spawns of the creature the character can see (`WorldObject::IsPhased`), each spawn's phases (phaseId or PhaseXPhaseGroup) and distance, the character's phases by source (`phase_area` rows and their conditions, saved phase auras, `spell_area` phase auras with `fits` and `why_not`), `verdict`. `live` (DEV, Farsight's characters; waits for a running test): `.save` and `.gps` as the character for its real phases and area, `actual` vs `expected` |

```json
{"realm":"dev","quest":{"id":30039,"title":"Much to Learn","min_level":0,"required_races":["Pandaren"],"required_classes":["Monk"],
  "prev_quests":[],"exclusive_group":29404,"next_in_chain":30027},
 "givers":[{"kind":"creature","id":53566,"name":"Master Shang Xi","questgiver_flag":true,
   "spawns":[{"guid":80054,"map":860,"phase":594,"x":1462.0,"y":3465.6,"z":181.6}]}],
 "enders":[...],"conditions":[],"data_problems":[],
 "character":{"name":"Keluri","level":90,"race":"Gnome","class":"Rogue","quest_status":"none"},
 "checks":[{"check":"status","ok":true,"detail":"not in log, not rewarded"},
           {"check":"class","ok":false,"detail":"Rogue; allowed: Monk"},{"check":"race","ok":false,"detail":"Gnome; allowed: Pandaren"}],
 "verdict":"can't take it: class (Rogue; allowed: Monk); race (Gnome; allowed: Pandaren)"}
```

Condition types that need the running game (auras, world states, nearby creatures) come back as
`ok: null` ("unknown") rather than a guess.

### Dev tools (DEV realm only)

| CLI | API | What |
|---|---|---|
| `farsight dev snapshot list` | `GET /api/dev/snapshots` | saved snapshots of the DEV characters DB |
| `farsight dev snapshot save before-quest-test --note "..."` | `POST /api/dev/snapshots` `{"name", "note"}` | `mysqldump` of the DEV characters DB to `var/snapshots/<name>.sql.gz` |
| `farsight dev snapshot restore <name> --confirm` | `POST /api/dev/snapshots/{name}/restore` `{"confirm": true}` | saves the current state (`auto-<time>`, last 3 kept), stops the DEV worldserver, restores, starts it |
| `farsight dev snapshot delete <name>` | `DELETE /api/dev/snapshots/{name}` | |
| `farsight testchar <name> [--race 1 --class 4 [--gender 0]] [--level 90] [--gear 463] [--spec 259] [--gold 1000] [--mail]` | `POST /api/dev/testchar` `{name, race, class, gender, level, ilvl, spec, gold, in_game}` | with `race` and `class`: creates the character on the first of Farsight's GM accounts with a free slot (FARSIGHT, then each of `[client] extra_gm_credentials_files`) through the headless client, then in game levels it (`.levelup`), adds the gear set (`.additem`, 6 at a time for bag space), puts each piece in its slot (CMSG_SWAP_INV_ITEM), adds gold and saves. A character already on one of Farsight's GM accounts gets the same in-game path (on the account that owns it); other accounts' characters get level, gear by mail and gold from the console (or with `--mail`) |
| `farsight gearset --class 4 --race 7 --spec 259 --ilvl 463` | `GET /api/{realm}/gearset?class_id=&race=&spec=&level=&ilvl=` | the gear set `testchar` would send: best Pawn score per slot for the spec, at or below the item level (no PvP gear, nothing with requirements, faction-correct, right armor type and weapons for the spec) |
| `farsight game-events dev` | `GET /api/{realm}/game-events` | game events (holidays) and which are active |
| `farsight game-event start 1` | `POST /api/dev/game-events/{id}/start\|stop` | `.event start/stop` |
| `farsight revive <name>` | `POST /api/dev/revive/{name}` | `.revive` |
| `farsight reset cooldowns <name>` | `POST /api/dev/reset/cooldowns/{name}` | `.cooldown` on the character, run by Farsight's GM character in game (the headless client selects the target). The target must be online, except Farsight's own characters, which are logged in for it |
| `farsight reset lockouts <name> [--map 33] [--difficulty 1]` | `POST /api/dev/reset/lockouts/{name}?map=&difficulty=` | `.instance unbind all` (or one map, optionally one difficulty) on the character, same rules |
| `farsight reset respawn --map 0 --x X --y Y --z Z` | `POST /api/dev/reset/respawn?map=&x=&y=&z=` | Farsight's GM character goes to the point (`.go xyz`) and runs `.respawn` (dead creatures in its grid activation range) |

`farsight testchar Fsrogue --race 1 --class 4 --level 90 --gear 463` (trimmed):
```json
{"realm":"dev","path":"in_game","created":true,"character":"Fsrogue","session":1,
 "equipped":{"character":"Fsrogue","errors":[],"equipped_slots":{"0":81241,"1":81180,"…":0},
             "gear_items":16,"missing":[]},
 "gear":{"…":"the gear set, as /gearset gives it"},"gm_output":["You give 1000000 copper to [Fsrogue]."]}
```
`farsight reset cooldowns Farsighteye`:
```json
{"realm":"dev","t":1797189036024,"character":"Farsighteye","session":1,"as":"Farsighteye","command":"cooldown","output":["All spell cooldowns removed for [Farsighteye]."]}
```
`farsight reset respawn --map 0 --x -9460 --y 62 --z 56.5`:
```json
{"realm":"dev","at":{"map":0,"x":-9460.0,"y":62.0,"z":56.5},"as":"Farsighteye","note":"creatures within the GM character's grid activation range respawned","session":1,"command":"respawn","output":[]}
```

Restore refuses any database but the dev realm's own characters DB (not another realm's, not a world
DB, not `auth`), and refuses a dump whose header names another database. It's the only place
Farsight writes to a game database.

```json
{"realm":"dev","name":"phase5-test","database":"characters_dev","created":1797179594,"by":"admin:token",
 "note":"first test","auto":false,"characters":24,"seconds":0.6,"size":450856}
```

The `/console` page (admins only; players are sent to `/armory`) has the command box (allowlist chips
on STABLE, confirmation for restarts), the why explainer, the dev tools and the command log.

## Client data: cross-checks, duplicate spawns, density (Phase 6, admin only)

Read-only. The world DB (SELECT-only user) is compared with the client's own files, which the server's
extractor already wrote to `~/skyfire/data/dbc` and `db2`. Players get **403**.

| CLI | API | What |
|---|---|---|
| `farsight clientdata` | `GET /api/clientdata` | which client files were loaded, with row counts |
| `farsight datacheck --realm dev --run` | `POST /api/{realm}/datacheck/run?samples=20` | run every check now (~12 s); the run is kept (last 20 per realm) with the changes since the previous one |
| `farsight datacheck --realm dev` | `GET /api/{realm}/datacheck?samples=20` | the last run |
| `farsight datacheck --realm dev --check item_differs` | `GET /api/{realm}/datacheck?check=<id>` | one check with up to 200 sample rows (live rows first) and, where useful, the most common `patterns` |
| `farsight datacheck --realm dev --history` | `GET /api/{realm}/datacheck/history` | totals of earlier runs |
| `farsight datacheck spell-bonus --realm dev [--group differs] [--spell 774]` | `GET /api/{realm}/datacheck/spell-bonus?group=&spell=` | `spell_bonus_data` against the client's spell power, attack power and tooltip coefficients, grouped (live, ~1 s once the client data is loaded) |
| `farsight stacked --realm dev [--kind gameobject] [--map 0]` | `GET /api/{realm}/spawns/stacked?kind=&map=&radius=1&stack_radius=0.3&limit=` | duplicates: same entry within `radius` yd (3D), same phase and phase group, overlapping difficulty mask; stacked: different entries within `stack_radius` |
| `farsight density "Elwynn Forest" --realm dev [--cell 50]` | `GET /api/{realm}/density?zone=<name or area id>\|map=<id>&cell=50&kind=&grid=all\|flagged\|none` | spawns per grid cell; `normal` leaves out invisible triggers (`flags_extra` 128), holiday (game event) and pool spawns; cells with normal ≥ max(20, 4 × median) are `flagged` |
| `farsight density --hotspots --realm dev` | `GET /api/{realm}/density/hotspots?kind=&cell=50&min_count=40&limit=` | the most crowded cells on every map, by normal spawns |

Checks (`id`: what): `creature_display`, `creature_no_model`, `creature_faction`, `creature_spell`,
`creature_vehicle`, `creature_family`, `addon_aura`, `addon_mount`, `addon_emote`, `go_display`,
`go_faction`, `spawn_no_template`, `spawn_map`, `spawn_off_grid`, `spawn_phase`, `spawn_model`,
`item_display`, `item_differs`, `item_server_only`, `item_missing`, `equip_not_in_client`,
`quest_spell`, `quest_reference`, `quest_objective`, `quest_poi`, `quest_poi_no_quest`,
`quest_poi_wrong_map`, `quest_poi_outside`, `quest_poi_no_points`, `areatrigger`,
`areatrigger_target`, `spell_table`, `spell_bonus`. Each has a severity (`error`, `warn`, `info`), the table it reads,
a plain-words `why` (what goes wrong in game) and, where the check knows it, a `live` count: rows that
matter now (the creature or object is spawned, the quest can be started).

Items: the server builds its items from the client's Item.db2 + Item-sparse.db2 and then `item_template`
on top, so a reference is valid if either has the id. `item_differs` lists `item_template` rows that
disagree with the client: the client shows its own copy, so the item looks, sorts or equips differently
in game from what the server enforces.

```json
{"realm":"dev","world_db":"world_dev","t":1797180770512,"by":"admin:token","seconds":11.8,
 "totals":{"error":423,"warn":1534,"info":126},"totals_live":{"error":72,"warn":1394,"info":126},
 "changes":{"since":1797180658224,"by_check":{"item_missing":-20817}},
 "checks":[{"id":"quest_poi","title":"Quest POI on a map or world map area the client doesn't have","severity":"error",
   "table":"quest_poi.mapid/WorldMapAreaId","why":"the quest shows no area on the map","count":204,"live":43,
   "samples":[{"quest":495,"poi":0,"map":0,"wma":15,"title":"The Crown of Will","live":true}]},
  {"id":"item_differs","severity":"warn","count":1282,
   "patterns":[{"what":"InventoryType: server 21, client 13","count":592}],
   "samples":[{"entry":789,"name":"Stout Battlehammer","differs":{"InventoryType":{"server":21,"client":13}}}]}]}
```

```json
{"realm":"dev","kind":"creature","map":null,"radius":1.0,"stack_radius":0.3,"spawns_checked":326694,
 "duplicates":{"groups":2814,"real_groups":2566,"extra_spawns":5271,"pool_or_event_groups":113,"trigger_groups":135,
   "list":[{"map":0,"zone":"Twilight Highlands","x":-2742.4,"y":-4703.3,"z":120.5,"phase":0,"count":16,
     "all_pooled_or_event":false,"all_triggers":false,
     "spawns":[{"guid":307341,"entry":44233,"name":"Slaughtered Dragonmaw Warrior","spawn_mask":1,"pooled":false,"event":false,"trigger":false}]}]},
 "stacked":{"groups":2656,"list":[...]}}
```

**spell-bonus** (`spellbonus.py`): every `spell_bonus_data` row and every class spell against the client.
The client's values: spell power = `SpellEffect.dbc` bonus coefficient per effect; attack power = `Spell.dbc`
field 8 (the core never loads it, so attack power comes only from `ap_bonus` / `ap_dot_bonus` > 0 or a script);
tooltip factors = the numbers multiplied with `$AP` / `$RAP` / `$SP*` in the description, aura text and
`SpellDescriptionVariables` of the spell, of what it includes (`$@spelldesc`), of the spell that names it
(`$148135m1+$<dmgMult>*$ap*1.21`) or triggers it, else of a same-named spell of its class. In the core
`direct_bonus` / `dot_bonus` 0 = no spell power and -1 (or no row) = the client's; spell power is ignored on
physical-only spells. Groups (an entry can be in more than one):

| Group | What |
|---|---|
| `agree` | every value the row sets matches the client; `client.matched` says where from (`effect`, `field 8`, `tooltip (<spell>)`); tooltip lists left out to keep it short |
| `differs` | a value the row sets is not the client's (`note` has both) |
| `no_client_source` | a value the client has nowhere; "never read" in the note when the spell has no non-weapon damage or heal effect of that kind |
| `zero_where_client_has_value` | 0 where the client has a coefficient (LoA's "use the client"), or no attack power although field 8 has one |
| `class_spells_with_client_ap_but_no_row` | class spells with field 8 > 0, a non-weapon damage or heal effect and no row; notes: passive, aura 403 copy (never cast), same-named spell with a row |
| `split_coefficient` | the first damage/heal effect of a kind has 0 and a later one has the coefficient (Rejuvenation), with no row to carry it: the core takes the ticking effect's 0 |

The data check run keeps the non-agreeing entries as the `spell_bonus` check (`group` per sample, counts in
`patterns`).

```json
{"realm":"dev","world_db":"world_dev","rows":232,"not_in_client":[],
 "counts":{"agree":210,"differs":3,"no_client_source":18,"zero_where_client_has_value":1,
           "class_spells_with_client_ap_but_no_row":21,"split_coefficient":2},
 "groups":{"differs":[{"spell":150017,"name":"Rake","class":"Druid",
   "row":{"direct_bonus":-1.0,"dot_bonus":-1.0,"ap_bonus":0.0833,"ap_dot_bonus":0.0833,"comment":"Force of Nature (Feral) - Rake"},
   "client":{"physical":true,"direct":[0.0],"periodic":[0.0],"ap":0.1},
   "note":"ap_bonus 0.0833: client field 8 0.1; ap_dot_bonus 0.0833: client field 8 0.1","scripts":["spell_dru_force_of_nature_rake"]}],
  "no_client_source":[{"spell":57755,"name":"Heroic Throw","class":"Warrior",
   "row":{"direct_bonus":-1.0,"dot_bonus":-1.0,"ap_bonus":0.5,"ap_dot_bonus":-1.0,"comment":"Warrior - Heroic Throw"},
   "client":{"physical":true,"weapon":true},
   "note":"ap_bonus 0.5: field 8 is 0 and no $AP/$RAP factor in the tooltips; never read (no direct non-weapon damage or heal effect)",
   "scripts":["spell_warr_glyph_of_gag_order"]}],
  "agree":[{"spell":148135,"name":"Chi Burst","class":"Monk",
   "row":{"direct_bonus":-1.0,"dot_bonus":-1.0,"ap_bonus":1.21,"ap_dot_bonus":-1.0,"comment":"Monk - Chi Burst (damage)"},
   "client":{"direct":[0.0],"matched":{"ap_bonus":"tooltip (123986)"}},"note":""}]}}
```

The console's **Data checks** tab shows all of this; the live map's **Spawn problems** layer draws
flagged cells (red) and duplicate spawns (orange) for the map on screen.

## Headless client sessions (Phase 7, admin only, DEV only)

Game sessions run by the backend through `farsight_client`. They log in as Farsight's service account (no
password is ever sent through the API), on the `[devtools]` realm only. Other realms get 409.
At most 3 sessions, one per account; closed after 30 min idle / 4 h. Every step is audited.

| Endpoint | CLI | What |
|---|---|---|
| `GET /api/client/sessions` | `farsight client list` | open sessions |
| `POST /api/{realm}/client/sessions` | `farsight client open [--realm dev]` | log in to the character list |
| `GET /api/client/sessions/{id}/characters` | `farsight client chars ID` | character list (from `SMSG_ENUM_CHARACTERS_RESULT`) |
| `POST /api/client/sessions/{id}/characters` `{name, race, class_id, gender}` | `farsight client create ID NAME --race R --class C` | create a character through the game |
| `POST /api/client/sessions/{id}/enter` `{name}` | `farsight client enter ID NAME` | enter the world |
| `POST /api/client/sessions/{id}/chat` `{channel, text, to}` | `farsight client say ID TEXT [--channel guild] [--to NAME]` | say, yell, guild, officer, party, whisper |
| `GET /api/client/sessions/{id}/events?since=&kind=&limit=` | `farsight client events ID [--kind chat]` | chat received, login, disconnects, parse errors |
| `GET /api/client/sessions/{id}/packets` | `farsight client packets ID` | server packet counts, unknown opcodes, and `id_checks`: the spell, item and map ids seen in incoming packets (known spells, learned spells, cast failures, item pushes, AH notifications, login and far teleports), with any the client's own files don't have (`not_in_client`; items in `item_template` only are marked `server_only`) |
| `POST /api/client/sessions/{id}/logout` | `farsight client logout ID` | back to the character list |
| `DELETE /api/client/sessions/{id}` | `farsight client close ID` | log out and disconnect |

`farsight client packets 1` (trimmed), after `testchar Fswarlock --race 1 --class 9 --level 90 --gear 463`:
```json
{"id":1,"counts":{"SMSG_UPDATE_OBJECT":412,"…":0},"unknown_opcodes":{},
 "id_checks":{"spell":{"seen":164,"not_in_client":[]},"item":{"seen":15,"not_in_client":[]},
              "map":{"seen":2,"not_in_client":[]},
              "note":"creature and quest ids are not checked: the 5.4.8 client has no file for them (it asks the server)"}}
```
New events: `item_push` (`item`, `count`, `in_bags`, `received`, `created`), `learned_spell` (`spells`),
`equip_error` (`result`, `item_guid`), `teleported` (`map`, `x`, `y`, `z`, `far`).

`farsight client open`:
```json
{"id":1,"realm":2,"actor":"admin:token","state":"char_select","account":"FARSIGHT","character":null,"position":null,"error":null,"uptime_s":0,"last_packet_s":0.0,"packets":6,"unknown_opcodes":0,"idle_s":0}
```
`farsight client chars 1`:
```json
{"id":1,"characters":[{"guid":57,"full_guid":57,"name":"Farsighteye","level":1,"race":1,"class":1,"gender":0,"map":0,"zone":6170,"x":-8914.57,"y":-133.91,"z":80.54,"in_guild":false,"first_login":false,"flags":0}]}
```
`farsight client enter 1 Farsighteye`:
```json
{"name":"Farsighteye","map":0,"x":-8914.57,"y":-133.91,"z":80.54,"o":5.138}
```
`farsight client events 1 --kind chat` (one event):
```json
{"id":1,"state":"in_world","events":[{"t":1797181751210,"kind":"chat","type":"say","text":"hello from the Farsight API","sender_guid":57,"sender_full_guid":57,"lang":0,"sender":"Farsighteye"}]}
```
`farsight client open --realm stable`:
```json
{"error":"headless client sessions run on the dev realm only; 'stable' refused","status":409}
```
`farsight client close 1`:
```json
{"id":1,"closed":true,"reason":"closed by request","logout":{"logged_out":true}}
```
Event kinds: `connected`, `char_create`, `entered_world`, `chat`, `chat_sent`, `logged_out`, `disconnected`, `parse_error`.

### Move, interact, cast (Phase 7a, testing sessions only)

For DEV testing with Farsight's own character (sessions opened without `account`). Remote sessions,
and players' sessions, get 409: characters are never moved for remote features.

| Endpoint | CLI | What |
|---|---|---|
| `POST /api/client/sessions/{id}/move` `{x, y, z, path}` | `farsight client move ID -- X Y Z [--straight]` | run to the point along the server's navmesh path (mod-farsight `/v1/path`, the server's own `PathGenerator`): around buildings, along the ground. Answer: end position, `yards`, `seconds`, `points`, `path` (`normal`, `incomplete`, …) and `reached`. No path on the navmesh: 409 (`path:false` / `--straight` runs a straight line, the old behaviour). At most about 300 yards a call. Put `--` before negative coordinates |
| `POST /api/client/sessions/{id}/interact` `{spawn \| entry, approach}` | `farsight client interact ID --spawn S \| --entry E [--approach]` | target an NPC (spawn id, or the nearest spawn of an entry on the character's map, from the world DB) and talk to it. `approach` runs to 3 yards first. The answer is the gossip menu (options and quests) or what opened instead (`questgiver_quest_details`, `list_inventory`, `trainer_list`, …) |
| `POST /api/client/sessions/{id}/gossip` `{index, menu, code}` | `farsight client gossip ID INDEX [--menu M] [--code TEXT]` | pick an option of the NPC talked to last |
| `GET /api/client/sessions/{id}/bags` | `farsight client bags ID` | the character's bags and equipment, live (mod-farsight `GET /v1/player`): `{bag, slot, item, count}`; bag 255 is the backpack (slots 23-38) and equipment (0-18), bags are slots 19-22 |
| `POST /api/client/sessions/{id}/equip` `{slot, bag, to, item}` | `farsight client equip ID [SLOT] [--bag 255] [--to 15] [--item ENTRY]` | `item`: find that item in the bags first (live). Equip an item from the bags: autoequip (the server picks the slot), or with `to` swap a backpack item (slots 23-38) into that equipment slot (0-18). `ok:false, error` with the server's reason (`not_equippable`, `cant_equip_level_i`, …; names from Item.h) |
| `POST /api/client/sessions/{id}/charter/{buy\|offer\|status\|turn-in}` `{name}` | `farsight client charter ID buy GUILD \| offer PLAYER \| status \| turn-in` | guild charter: buy at the registrar talked to last (`interact`), ask a player or bot to sign, who signed, hand it in |
| `POST /api/client/sessions/{id}/battleground/{join\|accept\|leave-queue\|leave}` `{type}` | `farsight client bg ID join TYPE \| accept \| leave-queue \| leave` | battleground queue, as a real player: join by type id (1 AV, 2 WSG, 3 AB, 7 EotS, 9 SotA, 32 random), take the invitation, leave |
| `POST /api/client/sessions/{id}/cast` `{spell, target_spawn \| target_self \| target_guid, wait}` | `farsight client cast ID SPELL [--target-spawn S \| --self] [--wait SEC]` | cast a spell and wait (default 6 s, 0.5–30) for the server's answer, matched by the cast counter: `ok:true, result:"cast"` from SMSG_SPELL_GO with `ms` (cast time included), `hits` and `misses` (`[{guid, type}]`: `miss`, `dodge`, `parry`, `immune`, `evade`, …), plus `cast_as` when the server cast another spell id; `ok:false` with the server's reason (`bad_targets`, `not_ready`, `out_of_range`, `caster_aurastate`, …; names from SharedDefines.h); `ok:false, result:"no_answer"` when nothing came back in time |
| `GET /api/client/sessions/{id}/spells` | `farsight client spells ID` | the spells the character knows (from SMSG_SEND_KNOWN_SPELLS and later SMSG_LEARNED_SPELL), with names |

`farsight client interact 1 --entry 197 --approach` (Marshal McBride, Northshire):
```json
{"spawn":168289,"entry":197,"spawn_pos":{"x":-8913.07,"y":-137.406,"z":80.9012},"distance":3.8,"opened":"questgiver_quest_details"}
```
`farsight client move -- 1 -8865 -170 82` (around the Northshire Abbey corner):
```json
{"x":-8865.21,"y":-169.89,"z":80.35,"o":0.015,"yards":78.4,"seconds":11.2,"points":20,"path":["normal"],"reached":true}
```
`farsight client move 1 -8900 -120 81.8 --straight` (before the path query):
```json
{"x":-8900.0,"y":-120.0,"z":81.8,"o":0.764,"yards":20.1,"seconds":2.9}
```
`farsight client cast 1 78` (Heroic Strike, no target), then `farsight client cast 1 59752` twice (Every Man for Himself):
```json
{"spell":78,"ok":false,"result":"bad_targets"}
{"spell":59752,"ok":true,"result":"cast","ms":103,"hits":1,"misses":[]}
{"spell":59752,"ok":false,"result":"not_ready"}
```
`farsight client cast 1 44614 --target-spawn 30882` (Frostfire Bolt at a level 93 dummy, missed):
```json
{"spell":44614,"ok":true,"result":"cast","ms":2643,"hits":0,"misses":[{"guid":17379524733074176162,"type":"miss"}]}
```
`farsight client spells 1`:
```json
{"count":64,"spells":[{"id":585,"name":"Smite"},{"id":589,"name":"Shadow Word: Pain"},{"id":2061,"name":"Flash Heal"}]}
```
Session events add `moved`, `cast_failed` (`spell`, `result`, `cast_count`) and `spell_go` (own casts: `spell`, `cast_count`, `hits`, `misses`).

### Remote sessions, mail and Auction House (Phase 7c, admin only, DEV test player accounts)

`POST /api/{realm}/client/sessions` with `{"account": "FSTEST1"}` (`farsight client open --account FSTEST1`)
opens a **remote session**:
- only on the DEV realm;
- only for an account in `[remote] dev_test_accounts`, never FARSIGHT, GM or bot accounts;
- the password comes from the server's `test-<ACCOUNT>.cnf` and never goes through the API;
- the client proves the realm's mod-farsight-remote secret at login, so the server lets it use the
  Auction House and auction mail from anywhere.

If one of the account's characters is in game, the call is refused (409, the login would kick it) unless
`"kick": true` / `--kick`.

| Endpoint | CLI | What |
|---|---|---|
| `GET /api/client/sessions/{id}/mail?mailbox=` | `farsight client mail ID [--mailbox SPAWN]` | mail list. Remote sessions need no mailbox; others give the mailbox spawn the character stands at |
| `POST /api/client/sessions/{id}/mail/take` `{mail, money \| item_guid, mailbox}` | `farsight client mail-take ID --mail M --money N` / `--item-guid G` | take the gold or an item. Remotely: auction house mail only (the server refuses the rest) |
| `POST /api/client/sessions/{id}/ah/search` `{search, page, quality, item_class, subclass, inv_type, level_min, level_max, usable, exact}` | `farsight client ah-search ID [TEXT] [--page N]` | one page (50) of the faction's auction house; at most one search per 2 s |
| `POST /api/client/sessions/{id}/ah/bid` `{auction, price, confirm}` | `farsight client ah-buyout ID --auction A [--confirm T]`, `farsight client ah-bid ID --auction A --price P [--confirm T]` | spend gold, in two steps: the first call returns the price and a `confirm` token (2 minutes, that auction and price only); the second, with the token, bids. At most 10 bids per 10 minutes; audited as `remote_ah_buyout` / `remote_ah_bid` |

| `POST /api/client/sessions/{id}/ah/sell` `{item_guid, count, bid, buyout, hours, confirm}` | `farsight client ah-sell ID --item-guid G --count N --bid B [--buyout P] [--hours 12\|24\|48] [--confirm T]` | post one stack from the bags. Same confirm step (posting costs a deposit); audited as `remote_ah_sell` |

`farsight client ah-search 1 linen`:
```json
{"page":0,"count":1,"total":1,"search_delay_ms":300,"auctions":[{"id":1,"item":2589,"count":5,"owner_guid":60,"start_bid":10,"bid":0,"min_outbid":0,"buyout":100,"time_left_s":43131,"has_bidder":false}]}
```
`farsight client ah-buyout 1 --auction 1`, then with `--confirm SO9gTCP4YErFVdLJ`:
```json
{"confirm_needed":true,"confirm":"SO9gTCP4YErFVdLJ","auction":1,"item":2589,"count":5,"price":100,"kind":"buyout","note":"repeat with confirm=<token> within 2 minutes to spend this gold"}
{"auction":1,"item":2589,"price":100,"kind":"buyout","ok":true,"result":"ok","action":"bid"}
```
`farsight client mail 1` (remote, no mailbox) after the buyout, first mail:
```json
{"id":22,"type":"auction","sender":6,"subject":"2589:0:1:1:5","body":"              3c:100:100:0:0","money":0,"cod":0,"items":[{"item_guid":90133,"item":2589,"count":5,"slot":0}],"expires_days":30.0,"read":false,"template":0}
```
`farsight client mail-take 1 --mail 22 --item-guid 90133`:
```json
{"ok":true,"mail":22,"result":"ok","action":"item_taken","item_guid":90133}
```

`farsight client mail 1 --mailbox 48359` (at the Razor Hill mailbox):
```json
{"total":1,"count":1,"mails":[{"id":17,"type":"normal","sender":0,"subject":"Farsight test gold","body":"For testing.","money":1000000,"cod":0,"items":[],"expires_days":30.0,"read":false,"template":0}]}
```
`farsight client mail-take 1 --mail 17 --money 1000000 --mailbox 48359`:
```json
{"ok":true,"mail":17,"result":"ok","action":"money_taken"}
```

Also for admin remote sessions:

| Endpoint | CLI | What |
|---|---|---|
| `POST /api/remote/{id}/guild`, `GET /api/remote/{id}/calendar`, `POST /api/remote/{id}/calendar/rsvp` (the player endpoints below; with the admin token they reach admin sessions only) | `farsight client guild ID "text" [--officer]`, `farsight client calendar ID`, `farsight client rsvp ID --invite N --status accepted` | guild chat, calendar invites and RSVP for a DEV test account session |

The admin `/api/client/sessions/{id}/...` routes reach only admin sessions (service account, DEV test
accounts). A **player's** session is theirs alone: admins see it in `GET /api/client/sessions` and may
close it (`DELETE`), nothing else (404).

Session events (`GET .../events`) also report, for any session:

| kind | when | fields |
|---|---|---|
| `ah_won` | you won an auction (bought out, or the auction ended on your bid) | `auction`, `item` |
| `ah_outbid` | someone outbid you | `auction`, `item` |
| `ah_sold` | your auction sold | `auction`, `item`, `price`, `mail_delay_s` |
| `new_mail` | new mail reached the mailbox | – |
| `chat` | a chat message | `type` (`guild`, `officer`, `say`, `whisper`, `system`, …), `text`, `sender` (name, looked up if the packet has none), `sender_guid` |

```json
{"t":1797184694565,"kind":"ah_sold","auction":2,"item":2589,"price":50,"mail_delay_s":3600}
{"t":1797184694565,"kind":"ah_won","auction":2,"item":2589}
```

## Remote features for players (Phase 7c)

A signed-in player uses the Auction House, auction mail, guild chat and calendar RSVP on **their own
account**, from the Armory's **Remote** page or these endpoints. The character is not moved.
- **Who:** player accounts only. GM, bot and service accounts get 409.
- **Where:** players use the Stable realm, once `mod-farsight-remote` is on there. The DEV test accounts may
  also use DEV, for testing. Any other realm is 404.
- **Password:** the game password is sent once in the login call, used for that login and dropped. It is
  never stored or logged.
- **Kicking:** logging in kicks the account out of the game. The call refuses while a character is online,
  unless `kick` is true.
- **Limits:** one session per account; logged out after 15 minutes unused and after 4 hours; 5 logins per
  15 minutes; 10 bids or buyouts per 10 minutes; 10 guild messages a minute.
- **Gold:** spending it (bid, buyout, posting deposit) takes two calls: the first returns a confirm
  token, the second spends.
- **Audit:** every action is audited as `player:<account id>`.

| Endpoint | What |
|---|---|
| `GET /api/{realm}/remote` | is it on for this realm, your open session (if any), the kick warning |
| `POST /api/{realm}/remote/login` `{password, character, kick}` | log in and enter the world with that character (yours only) |
| `GET /api/{realm}/me/notifications?days=14` | auction house mail of all your characters (works without a session) + live AH events of your session |
| `GET /api/remote/{id}?since=MS` | session status and events (reading does not count as use) |
| `POST /api/remote/{id}/logout` | log out and close |
| `POST /api/remote/{id}/ah/search` `{search, page, item_class, quality, usable}` | Auction House search, 50 a page |
| `POST /api/remote/{id}/ah/bid` `{auction, price?, confirm?}` | bid, or buyout when `price` is left out |
| `GET /api/remote/{id}/bags` | backpack and bag items (as last saved), to pick one to sell |
| `POST /api/remote/{id}/ah/sell` `{item_guid, count, bid, buyout, hours, confirm?}` | post an auction |
| `GET /api/remote/{id}/mail` | your mail |
| `POST /api/remote/{id}/mail/take` `{mail, money \| item_guid}` | take gold or an item from **auction house** mail |
| `POST /api/remote/{id}/guild` `{text, officer}` | guild (or officer) chat; incoming chat arrives as `chat` events |
| `GET /api/remote/{id}/calendar` | your character's calendar invites |
| `POST /api/remote/{id}/calendar/rsvp` `{invite, status}` | `accepted`, `declined`, `tentative`, `signed_up` or `not_signed_up`. The invite must be your character's |

`GET /api/dev/remote` (signed in as FSTEST2):
```json
{"realm":"dev","t":1797184460635,"enabled":true,"session":null,"warning":"Logging in here logs your account out of the game if you are playing."}
```
`POST /api/dev/remote/login` `{"password":"…","character":"Fstesttwo"}`:
```json
{"id":1,"realm":2,"actor":"player:65","remote":true,"player":true,"state":"in_world","account":"FSTEST2","character":"Fstesttwo","position":{"map":1,"x":326.81,"y":-4706.65,"z":15.37,"o":4.164},"error":null,"uptime_s":0,"last_packet_s":0.0,"packets":89,"unknown_opcodes":0,"world":{"name":"Fstesttwo","map":1,"x":326.81,"y":-4706.65,"z":15.37,"o":4.164}}
```
`GET /api/remote/1/calendar`, then `POST /api/remote/1/calendar/rsvp` `{"invite":1,"status":"accepted"}`:
```json
{"character":"Fstesttwo","invites":[{"invite":1,"event":1,"status":"invited","title":"Farsight RSVP test","description":"test event","type":4,"eventtime":1797300000,"creator":"Fstestthree","locked":false}]}
{"title":"Farsight RSVP test","ok":true,"event":1,"invite":1,"status":"accepted"}
```
`GET /api/dev/me/notifications`:
```json
{"realm":"dev","t":1797184487000,"auction_mail":[{"mail":22,"character":"Fstesttwo","kind":"won","item":2589,"count":5,"auction":1,"money":0,"has_item":false,"t":1797183434000,"arrived":true,"read":false}],"live":[{"t":1797184487192,"kind":"new_mail"}]}
```
`kind` in `auction_mail`: `outbid`, `won`, `sold`, `expired`, `cancelled`, `cancelled_to_bidder`, `sale_pending`.

## Test runner, sweeps, compare, coverage, known issues (Phase 8, admin only, DEV only)

Design and the scenario format: `docs/PHASE8.md`. Every runner/combat endpoint refuses any realm but
the `[devtools]` one with 403. Answers carry `t` (ms).

| Endpoint | CLI | What |
|---|---|---|
| `GET /api/tests/scenarios` | `farsight test scenarios` | saved scenarios (`runner/scenarios/*.json`): name, description, tags, covers, step count, nightly; a file that doesn't parse shows its `error` |
| `GET /api/tests/scenarios/{name}` | `farsight test scenario NAME` | one scenario with its steps |
| `POST /api/dev/tests/run?wait=` `{scenario: NAME}` or a whole scenario | `farsight test run NAME\|FILE.json [--wait]` | start a run (one at a time; queued behind a running one). Without `wait`: `{run, status:"queued"}`; with it, the finished run (as `show`). The CLI exits 1 unless it passed |
| `GET /api/tests/runs?scenario=&status=&sweep=&build=&limit=` | `farsight test runs [...]` | recent runs, newest first, and `current` (the running one and its step) |
| `GET /api/tests/runs/{id}` | `farsight test show ID` | one run: build (`rev`, `branch`), status, `failed_step`, `error`, `signature`, known `issue`, every step (`ok`, `ms`, `result`, `error`), the realm's error log lines during the run (`logs`), `combat` summary, `covers` |
| `POST /api/dev/tests/sweep` `{baseline, tags, scenarios, confirm, on_dev}` | `farsight test sweep [--baseline S \| --no-restore] [--tag T] [--scenario NAME ...] [--from-nightly SWEEP] [--on-dev] [--confirm]` | run every nightly scenario now (on the sweep realm when there is one), after restoring the baseline snapshot (on DEV needs `confirm`; `baseline:null` runs without a restore). `scenarios` / `--scenario` sweeps only those (nightly or generated); `--from-nightly 46` takes the tests nightly 46's report lists as changed. At the end each failed test runs once more on its own; a pass marks the failed run `flaky` (`[runner] sweep_rerun_failed`, `sweep_rerun_max`; summary `flaky`) |
| `POST /api/dev/tests/sweeps/{id}/resume` | `farsight test sweep-resume ID` | carry on an interrupted sweep: tests it already finished on the current build are skipped (a sweep stopped by a Farsight restart resumes by itself, `[runner] sweep_resume`) |
| `GET /api/tests/sweeps` | `farsight test sweeps` | the nightly schedule and recent sweeps (`summary`: results by status, `notes`) |
| `GET /api/tests/nightly` / `GET /api/tests/nightly/{id\|latest}` | `farsight test nightly --list` / `farsight test nightly [ID]` | nightly regression reports: only what changed since the previous runs (tests that now fail or pass; per audited spell changed verdicts, flags, ratios moved by 0.1+, cost/duration/tick/cooldown checks). A test that passed before and now stops in its setup (`setup: ...`, e.g. a character restore) is `kind: test_error`, not `regressed`; one that failed and then passed its rerun in the same sweep is `kind: flaky` (with `failed_run` and its `error`); `counts` sums the kinds. See `TOOLKIT2.md`, "Nightly regression" |
| `GET /api/tests/sweeps/{id}` | `farsight test sweep-show ID` | one sweep, its runs, and `compare` with the previous sweep when that one ran on another build |
| `GET /api/tests/builds` | `farsight test builds` | builds with results: runs, pass, fail, error |
| `GET /api/tests/compare?a=&b=` | `farsight test compare A B` | latest result per scenario on each build: `changed` (`fixed`, `regressed`, `changed`), `unchanged`, `only_a`/`only_b`, and `commits` between them (`git log A..B` in `[runner] src_dir`) |
| `GET /api/tests/coverage?kind=` | `farsight test coverage [--kind quest]` | per kind (`quest`, `spell`, `boss`, `dungeon`, `npc`, `item`, `zone`, `feature`): every covered id with its last result, build, when and run count |
| `GET /api/tests/issues?status=open\|resolved\|ignored\|all` | `farsight test issues [--status all]` | known issues (failures grouped by signature) and `github` settings (repo, token set or not; never the token) |
| `GET /api/tests/issues/{id}`, `POST` `{status}` | `farsight test issue ID [--status ignored]` | one known issue and its last 20 runs; set it `open`, `resolved` or `ignored` |
| `GET /api/feedback?days=&limit=` | `farsight feedback [--days 30]` | player feedback, read-only: launcher `bug_reports` (each with its `screenshots`: id, file_name, size, taken_at, image_url), `crash_groups` (each with its last 5 `crashes`: id, file_name, crashed_at, has_dump), `lua_error_groups`, with their GitHub issue numbers |
| `GET /api/feedback/screenshots/{id}` | `farsight feedback screenshot ID OUT.jpg` | one report screenshot (the image itself); 404 when it is gone or outside `feedback_files_dir` |
| `GET /api/feedback/crashes/{id}` | `farsight feedback crash ID` | one crash log as text (first 200 KB) in `text`, with `title`, `build`, `crashed_at`, `size`, `truncated` |
| `POST /api/dev/combat/start` `{characters, max_seconds}` | `farsight combat start NAME... [--max-seconds 900]` | capture the combat log of up to 20 characters (mod-farsight, `Farsight.CombatLog.Enable = 1`); 409 while a test runs |
| `GET /api/dev/combat` / `POST /api/dev/combat/stop` | `farsight combat show` / `farsight combat stop` | the capture so far / stop it: per character DPS, HPS, damage taken, crit %, misses, deaths, spells (by amount, with share), kills with time to kill |

`farsight test run smoke-login --wait` (long outputs cut at "…"):
```json
{"t":1797197173540,"realm":"dev","id":1,"scenario":"smoke-login","sweep":null,"actor":"admin:token","t_start":1797197168619,"t_end":1797197173503,"status":"pass","rev":"3336b0a84258","branch":"port/farsight-path","failed_step":null,"error":null,"signature":null,"issue":null,"steps":[{"i":0,"do":"sleep","ok":true,"result":{},"ms":2000},{"i":1,"do":"check","ok":true,"result":{"player":"ok"},"ms":0},{"i":2,"do":"cmd","ok":true,"result":{"ok":true,"output":"Open Source Emulation https://www.projectskyfire.org\nwww.github.com/ProjectSkyfire/SkyFire_548\nrevision: 3336b0a84258 2026-12-13 13:36:26 -0600 (port/farsight-path branch)\n…"},"ms":1091},{"i":3,"do":"gm","ok":true,"result":{"output":["You are outdoors","Map: 0 (Eastern Kingdoms) Zone: 6170 (Northshire) Area: 9 (Northshire Valley) Phase: 1","X: -8914.570312 Y: -133.899994 Z: 80.540001 Orientation: 2.927000","…"]},"ms":1501}],"logs":[],"combat":null,"covers":[],"seconds":4.9}
```
A failing step (`farsight test show 3`, before the scenario knew the quest is auto-accepted):
```json
{"i":4,"do":"quest","ok":false,"error":"quest 28766 accept: quest_invalid (reason 13)","result":{"quest":28766,"ok":false,"result":"quest_invalid","code":13,"reason":"already_on"},"ms":42}
```
`farsight test issues --status all` (shortened):
```json
{"t":1797197369844,"github":{"repo":null,"token":false,"label":"farsight-test","min_failures":2},"issues":[{"id":2,"signature":"quest-northshire-warrior|4|quest|quest # accept: quest_invalid (reason #)","scenario":"quest-northshire-warrior","title":"[test] quest-northshire-warrior: step 4 (quest) quest 28766 accept: quest_invalid (reason 13)","count":1,"first_rev":"3336b0a84258","last_rev":"3336b0a84258","last_run":3,"status":"resolved","resolved_rev":"3336b0a84258","github":null,"github_error":null}]}
```
`farsight test coverage`:
```json
{"t":1797197369987,"kinds":{"npc":{"count":1,"passing":1,"items":[{"kind":"npc","ref":197,"runs":4,"last_t":1797197365215,"last_status":"pass","last_rev":"3336b0a84258","passes":1}]},"quest":{"count":2,"passing":2,"items":[{"kind":"quest","ref":28766,"runs":4,"last_t":1797197365215,"last_status":"pass","last_rev":"3336b0a84258","passes":1},{"kind":"quest","ref":28774,"runs":4,"last_t":1797197365215,"last_status":"pass","last_rev":"3336b0a84258","passes":1}]}}}
```
`farsight test builds`:
```json
{"t":1797197370131,"builds":[{"rev":"3336b0a84258","branch":"port/farsight-path","first_t":1797197168619,"last_t":1797197346338,"runs":5,"pass":2,"fail":2,"error":1}]}
```

Headless client, quests (Phase 8): `POST /api/client/sessions/{id}/quest/accept|complete` `{quest, reward}`,
`farsight client quest ID accept|complete QUEST [--reward ITEM]`, at the NPC talked to last.
`accept` answers `{quest, ok:true, result:"sent"}` (the server only answers failures) or
`ok:false, result:"quest_invalid", code, reason` (QuestFailedReason: `already_on`, `low_level`, …).
`complete` walks request items → offer reward → choose reward:
```json
{"quest":28766,"ok":true,"result":"rewarded","steps":["offer_reward","quest_complete"]}
```
`interact` now also opens hand-in windows (`questgiver_request_items`, `questgiver_offer_reward`,
`questgiver_quest_list`). Auto-accept quests (flag 0x80000) are accepted by the server when their
details open: check for the `quest_accept` event instead of accepting.

Headless client, facing (Phase 8): `POST /api/client/sessions/{id}/face` `{spawn}` or `{o}`,
`farsight client face ID --spawn S | --o RADIANS`: turn toward a creature spawn or to an orientation.
`cast` with a target spawn turns to it first (the server refuses casts at targets behind you with
`unit_not_infront`).

`farsight test compare fc3c38b88339 c9b3832f09aa`:
```json
{"t":1797200452855,"a":"fc3c38b88339","b":"c9b3832f09aa","changed":[{"scenario":"combat-kill-worg","kind":"fixed","a":"fail","b":"pass","run_a":10,"run_b":24}],"unchanged":1,"only_a":[],"only_b":["combat-shaman-heal","quest-northshire-warrior","smoke-login"],"commits":["c9b3832f09 mod-farsight: combat log capture for test characters"]}
```
`farsight test nightly` (shortened):

```json
{"sweep":12,"t":1797300000000,"runs":121,"quest_tests":94,"audits":[31,32],"changed":true,
 "scenarios_changed":[{"scenario":"qgen-54","was":"pass","now":"fail","kind":"regressed","run":980,"previous_run":702}],
 "audits_changed":[{"audit":31,"character":"Fsrogue","spec":"Combat","previous":24,"status":"done",
   "spells":[{"spell":1943,"name":"Rupture","ratio_periodic":[1.47,1.21]}]}]}
```

`farsight test sweeps` (a sweep with a restore first, shortened):
```json
{"t":1797200452968,"schedule":{"time":"02:40","baseline":"sweep-baseline","tags":[]},"sweeps":[{"id":3,"realm":"dev","actor":"admin:token","t_start":1797199580377,"t_end":1797199784280,"status":"done","rev":"c9b3832f09aa","summary":{"fail":1,"pass":4},"notes":["restored sweep-baseline in 12.5 s","realm is back"]}]}
```
`farsight test sweep` with a baseline set and no `--confirm`:
```json
{"t":1797199580262,"needs_confirm":true,"message":"the sweep restores DEV snapshot 'sweep-baseline' first (every DEV character is replaced and the DEV realm restarts); pass confirm=true, or baseline=null"}
```

### Combat capture

`farsight combat start Fswarlock`:
```json
{"on":true,"capturing":["Fswarlock"],"max_seconds":900,"started":1797199488991}
```
`farsight combat stop` (warlock at a training dummy: Corruption, three Shadow Bolts and the pet):
```json
{"running":false,"started":1797199488991,"stopped":1797199513413,"seconds":24.4,"characters":[{"guid":66,"name":"Fswarlock","damage_done":109809,"healing_done":0,"overheal":0,"damage_taken":0,"healing_taken":0,"hits":23,"crits":1,"misses":1,"misses_taken":{},"pet_damage":15112,"active_s":22.7,"deaths":0,"dps":4837.4,"hps":0.0,"dtps":0.0,"crit_pct":4.3,"spells":[{"spell":686,"name":"Shadow Bolt","pet":false,"kind":"damage","count":3,"hits":3,"crits":0,"misses":{},"amount":69695,"over":0,"absorb":0,"max":23294,"periodic":0,"crit_pct":0.0,"share_pct":63.5},{"spell":146739,"name":"Corruption","pet":false,"kind":"damage","count":9,"hits":9,"crits":0,"misses":{},"amount":25002,"over":0,"absorb":0,"max":2778,"periodic":9,"crit_pct":0.0,"share_pct":22.8},{"spell":0,"name":"Auto Attack (main hand)","pet":true,"kind":"damage","count":12,"hits":11,"crits":1,"misses":{"dodge":1},"amount":15112,"over":0,"absorb":0,"max":2790,"periodic":0,"crit_pct":9.1,"share_pct":13.8}]}],"kills":[],"targets_hit":1,"dropped_rows":0,"note":"dps/hps use each character's active time (first to last combat log line it caused)"}
```
A kill (one Shadow Bolt on a worg; `over` is the overkill):
```json
{"kills":[{"by":"Fswarlock","by_pet":false,"entry":49871,"creature":168253,"player":false,"time_to_kill_s":0.0,"damage":23267}],"targets_hit":1}
```
`409` while a test runs; `403` from the module when `Farsight.CombatLog.Enable = 0`.

`farsight feedback crash 4` (log cut at "…"):
```json
{"t":1797208897600,"id":4,"group_id":4,"file_name":"2026-12-11 19.40.01 Crash - 5972.txt","crashed_at":1797039601,"title":"ERROR #132 ACCESS_VIOLATION read of memory in Wow-64.exe+A3CB","build":"5.4.8.18414 X64","size":62766,"truncated":false,"text":"=====…"}
```

## Testing toolkit 2: saves, auras, spell audit, quest generator, groups, PR runs (admin only, DEV only)

Design and the new scenario steps: `docs/TOOLKIT2.md`.

| Endpoint | CLI | What |
|---|---|---|
| `GET /api/dev/charsaves?name=` | `farsight charsave list [NAME]` | saved states of Farsight's own test characters (`pdump` files in `data_dir/charsaves/`) |
| `POST /api/dev/charsaves/{name}` `{label, note}` | `farsight charsave save NAME LABEL [--note]` | save the character as it is now (it is logged out first; `label`: `a-z0-9_-`, up to 48) |
| `POST /api/dev/charsaves/{name}/{label}/restore` | `farsight charsave restore NAME LABEL` | put it back exactly as saved, same guid and account (`character erase` + `pdump load`); 409 while a test runs. Needs PR #644 on the realm |
| `DELETE /api/dev/charsaves/{name}/{label}` | `farsight charsave delete NAME LABEL` | delete a save |
| `GET /api/client/sessions/{id}/auras?spawn=` | `farsight client auras ID [--spawn N]` | auras the session has seen (SMSG_AURA_UPDATE): its own (default), on a creature spawn, or `spawn=0` for the units it has aura data for |
| `POST /api/dev/audit` `{character, spells, casts, spec}` | `farsight audit run CHAR [--spell ID]... [--casts 3] [--spec Fire]` | spell audit: cast the character's damage and heal spells at the Stormwind dummy and compare each hit or tick, the cost, the cooldown, the aura duration and the ticks with the client data (see `TOOLKIT2.md`); `spec` (tab 0-3, spec id or name) sets that specialization first; runs in the background like a test |
| `GET /api/dev/audits` / `GET /api/dev/audits/{id}?flagged=` | `farsight audit list` / `farsight audit show ID [--flagged]` | audits, and one audit with each spell's expected range, observed values, ratio, cooldown check and `verdict` (`ok`, `low`, `high`, `no_effect`, `no_data`, `cast_failed`, `cooldown`, `not_testable`, `scripted`, `cost`, `duration`, `ticks`), and `cost_check`, `duration_check`, `tick_check`, `cooldown_check.end`. `mods` lists the character's passives, talents, glyphs and auras that change the spell's cooldown, cost or duration (spell modifiers and haste cooldown auras, matched by class mask); the expected values follow them (`cooldown_client_ms`, `duration_client_ms`, `cost_check.client_data` keep the raw client values). A cooldown that ends early is only fine with a haste cooldown aura (`cooldown_haste`); a hasted DoT/HoT duration is checked for its tick count rounded to the nearest tick (`duration_check.ticks`, `rounded_down`); damage a spell triggers each tick is compared under `ratio["triggered <id>"]`; damage to the caster itself isn't compared. **Procs:** `procs` lists the class's proc auras on the character (talents, passives, glyphs, buffs) from the client's SpellAuraOptions (`chance`, `flags`, `icd_ms`, `rppm`) with the world DB's `spell_proc_event` row under `server` (it overrides flags, crit-only `proc_ex`, school mask, chance, PPM, cooldown); per proc the `chances` the audited hits gave it (hit kind in its proc flags, class mask, crits only when the server wants crits), how often what it triggers was `fired` (an aura the character applied or a combat-log line), `by_spell`, and a `verdict`: `fired`, `missing` (flagged: never fired although that had under 1% likelihood, `p_none`, and its class mask (client or server) names the spells that set it off; without one the core may limit it in code, so it is only `not_seen` with a note), `not_seen`, `no_chance`, `ppm` (procs per minute, not compared) or `not_observable` (energize/dummy triggers); each spell's own `procs` has its share; `summary.procs` counts them `auto_attack` (2026-12-17; full audits of a character with a weapon): 45 s of auto attack on the dummy (melee next to it, hunters Auto Shot from range) with the combat log on: `swings`, its combat lines, and `procs` like a spell; the proc report counts white hits as chances for procs on auto attacks (proc flags 0x4/0x400000 melee, 0x40 ranged; never for procs with a class mask) |
| `GET /api/dev/questgen/{quest}?save=` | `farsight questgen quest ID [--save]` | a generated test scenario for one quest; `save` stores it as `qgen-<id>` (in `data_dir/scenarios/`, never in git) |
| `POST /api/dev/questgen/zone/{zone}?limit=` | `farsight questgen zone ZONE` | generate and save one for every quest of a zone (`quest_template.ZoneOrSort`); quests not in the game (deprecated, nobody ends them) are listed in `not_in_game`, not counted |
| `GET /api/dev/questaudit?zone=&quest=&verdict=` | `farsight questaudit [--zone Z] [--quest Q] [--verdict V]` | static quest audit, every quest in the game in a few seconds (2026-12-18): for each kill, talk, item and gameobject objective, what could give it (`sources`: spawns, other creatures' KillCredit, SmartAI credit/summon/add item, spells that credit, summon or create it (client SpellEffect), loot tables, vendors, quests that hand it out, the number in the fork's scripts); `findings` lists the objectives with `verdict` `no_source` (nothing at all) or `unkillable` (only spawns that can't die, e.g. training dummies). A listed source isn't proof it works: the quest tests check that |
| `GET /api/dev/questaudit/phases?zone=&quest=&verdict=` | `farsight questaudit --phases [--zone Z] [--quest Q]` | phase audit (2026-12-18): `phase_unreachable` (every spawn of a quest's giver, ender or kill/talk target is in phases nothing gives a player: no phase_area row, no spell_area or otherwise used spell with a phase aura, no SmartAI phase action, no Phase.dbc id in the fork's scripts; summoned targets skipped) and `hidden_by_quest_phase` (the quest's own spell_area row on a whole zone gives a phase without 169 while it is in the log, and its ender or target has only phaseless spawns in that zone: Where Kings Walk 13188 before #774). Subarea rows aren't checked (spawns can't be placed in subareas here) |
| `GET /api/dev/gaps?only=&ids=&save=` | `farsight gaps [--only quests scripts loot sai] [--ids] [--no-save]` | re-measure the SkyFire_548 gap issues on the DEV world DB in about a second (2026-12-20, Farsight #16). Each gap has `total`, `split` (counts), `since_last` (change since the previous stored run: `total`, changed `split` keys, `new`/`gone` id counts and the first 50 ids; `null` on the first run) and, with `ids=true`, `ids` per split key. **quests** (#336): not disabled, no starter (creature/gameobject queststarter or an item's `startquest`) or no ender; `no_starter`, `no_ender`; split by the 2026-11-29 triage (plan repo `data/g1_quest_triage_tc434_ac.tsv`): `removed_pre_cata` (complete only in pre-Cataclysm data: not counted, see `not_counted` and `counted`), `incomplete_tc434`, `complete_in_none`, `fixable_tc434`, `added_since_triage`. **scripts** (#333, #338): spawned rank >= 1 with no `AIName`/`ScriptName`; `by_rank`; split `loa`, `tc_smartai`, `tc_cpp`, `no_core` by the same entry in the LoA world dump and the TDB 4.4.2 / 3.3.5 dumps (parsed once, cached in the Farsight DB), `elsewhere` lists those with each source's AI/script name. Instance scripts and per-spawn SmartAI aren't seen. **loot** (#337): spawned rank >= 1 whose `lootid` is 0 or has no `creature_loot_template` rows; split `hostile_looking` (no gossip, quest giver, trainer, vendor or flight master npcflag, not `UNIT_FLAG_NON_ATTACKABLE`) / `service_or_unattackable`. **sai** (#331): entries of the S4 refused lists (`data/s4c/refused*.tsv`): `scripted_now`, `not_spawned`, `still_refused`, `core_type_now_named` (refused only for an event/action/condition type whose TrinityCore name is now in the DEV source's `SmartScriptMgr.h`/`ConditionMgr.h`: check its parameters); `core_types` per TrinityCore branch and number (`name_here` with our number, or `missing`), `reasons` by pattern. Paths: `[gaps]` in config.toml. Run once a week by the nightly (`gaps` in its report) |
| `GET /api/dev/gaps/history?gap=&limit=20` | `farsight gaps --history [--only G] [--limit N]` | earlier stored runs, newest first: `gap`, `total`, `counted`, `split`, `rev` (the DEV source commit) |
| `POST /api/dev/questgen/zones?zones=Z1,Z2&limit=` | `farsight questgen zones Z1 Z2 ...` | regenerate several zones in the background (returns at once); its progress is saved after every quest, so a backend restart (a deploy) carries on where it stopped. One job at a time |
| `GET /api/dev/questgen-job?full=` | `farsight questgen job [--full]` | the background regeneration: `status` (`running`, `done`, `error`), `zones`, `done_zones`, the `zone` in progress, `counts` per zone (`generated`, `skipped`, `not_in_game`), `notes`; `full` gives every quest's result instead of counts |
| `GET /api/dev/units/{name}?entry=&radius=50&objects=` | `farsight units NAME [--entry N] [--radius R] [--objects]` | live creatures around an online DEV character (mod-farsight `/v1/units`, needs PR #647): in-map guid, entry, spawn, alive, hp, in combat, boss; works in instances. `objects=true`: the game objects instead (`objects`: guid, entry, spawn, name, type, `spawned` false = hidden, state, loot id) |
| `POST /api/dev/tests/build-check` | `farsight test build-check` | test the DEV build now: scenarios tagged `smoke` plus every scenario whose `prs` names an open fork PR in the build. Also starts by itself a few minutes after the DEV build changes (`[runner] build_check`) |
| `GET /api/{realm}/bots/tests?quest=&since=&limit=50` | `farsight bots results [--quest Q] [--since ID] [--limit N]` | playerbots quest test results, newest first (`playerbots_test_results` in the realm's characters DB, mod-playerbots): `id`, `quest`, `outcome` (PASS, FAIL, SKIPPED), `bot`, `step` reached, `objectives` counts, `message` (the prep note in `[...]`), `seconds`, `queued`, `ended` |
| `GET /api/{realm}/bots/testbots` | `farsight bots testbots` | test bots (accounts `RNDBOTTEST*`): name, guid, race, class, level, online |
| `POST /api/{realm}/bots/test` `{quests, bot, race, class, prep, keep, level, timeout}` | `farsight bots test Q [Q...] [--bot B \| --race R [--class C]] [--level L] [--prep/--no-prep] [--keep] [--timeout S] [--no-wait]` | run playerbots quest tests in the background, one after another (like the `bot_quest` runner step); refused on Stable. The CLI waits and exits 1 on a FAIL, 2 on anything else that isn't a PASS |
| `GET /api/bots/test/{job}` | (used by `farsight bots test`) | a bot test job: `status`, `results` per quest, `progress` |
| `GET /api/tests/prs/{number}` | `farsight test pr N` | the latest result of each scenario of a fork PR, counting only runs on builds that contain the PR's head commit |

`farsight gaps` (shortened; the second run of the day, so `since_last` is all zeros):
```json
{"realm":"dev","t":1797804717785,"rev":"ddb5ced6b7","seconds":1.1,"gaps":{"quests":{"total":6206,"no_starter":6053,"no_ender":4784,"not_counted":["removed_pre_cata"],"triage_rows":5755,"counted":3307,"split":{"added_since_triage":1221,"complete_in_none":845,"fixable_tc434":1,"incomplete_tc434":1240,"removed_pre_cata":2899},"since_last":{"run_t":1797804686586,"rev":"ddb5ced6b7","total":0,"split":{},"new":0,"gone":0,"new_ids":[],"gone_ids":[]}},"scripts":{"total":2356,"by_rank":{"elite":2175,"rare":27,"rare_elite":5,"boss":71,"unknown_5":17,"rank_6":61},"elsewhere":[{"entry":3694,"name":"Sentinel Selarin","rank":"elite","level":20,"spawns":1,"where":"tc_smartai","scripts":{"TC 3.3.5":"SmartAI"}},"…"],"sources":{"LoA":14327,"TC 4.4.2":13095,"TC 3.3.5":11407},"split":{"loa":26,"no_core":2290,"tc_cpp":15,"tc_smartai":25},"since_last":{"…":"…"}},"loot":{"total":4332,"lootid_0":4332,"lootid_without_rows":0,"split":{"hostile_looking":2615,"service_or_unattackable":1717},"since_last":{"…":"…"}},"sai":{"total":190,"refused_rows":266,"core_types":{"3.3.5 action 113":{"status":"missing","tc_name":"SMART_ACTION_START_CLOSEST_WAYPOINT","number_here_is":"SMART_ACTION_SET_HEALTH","entries":[23383]},"cata_classic action 97":{"status":"name_here","tc_name":"SMART_ACTION_JUMP_TO_POS","here":97,"entries":[26608,34867]},"…":"…"},"reasons":{"spell N not in N.N.N":64,"action N":51,"target N: creature guid not matched":39,"…":"…"},"header":"/home/william/skyfire/src-dev/src/server/game/AI/SmartScripts/SmartScriptMgr.h","split":{"core_type_now_named":2,"not_spawned":63,"scripted_now":45,"still_refused":80},"since_last":{"…":"…"}}}}
```
The nightly report gets, once a week, `"gaps":{"line":"gaps: quests 3307, scripts 2356, loot 4332, sai 190","counts":{"quests":{"total":6206,"split":{…},"change":null},…}}` (`farsight test nightly --list` shows the line).

`farsight charsave list`:
```json
{"realm":"dev","t":1797212005081,"saves":[{"name":"Fsquest","label":"clean","guid":67,"account":66,"username":"FARSIGHT2","level":3,"race":1,"class":1,"map":0,"pos":[-8910.5,-136.0,80.6],"t":1797210153751,"actor":"admin:token","note":"level 3 baseline","size":23032}]}
```
`farsight charsave restore Fsquest clean`:
```json
{"realm":"dev","t":1797211562700,"restored":true,"name":"Fsquest","label":"clean","guid":67,"level":3,"map":0,"pos":[-8910.5,-136.0,80.6],"seconds":2.4}
```
`farsight client auras 1` (`mine`: cast by this character; `left_ms` for timed auras):
```json
{"id":1,"character":"Fsquest","auras":[{"flags":3,"caster_level":3,"spell":2457,"stacks":0,"effect_mask":1,"amounts":[],"slot":0,"caster":67,"mine":true,"name":"Battle Stance"}]}
```
`farsight client auras 1 --spawn 0` (cut at "…"):
```json
{"id":1,"units":[{"unit":17379605169221833047,"self":false,"spawn":168279,"entry":49874,"auras":1},"…"]}
```
`farsight units Fsquest --entry 261 --radius 200`:
```json
{"realm":"dev","t":1797213130392,"character":"Fsquest","map":0,"instance":0,"units":[{"guid":17379392083009375135,"entry":261,"spawn":166815,"name":"Guard Thomas","pos":[-9610.23,-1032.05,41.31],"dist":0.0,"alive":true,"hp_pct":100.0,"in_combat":false,"boss":false}]}
```
`farsight test build-check`:
```json
{"t":1797210582356,"realm":"dev","sweep":5,"rev":"c9b3cf411556","branch":"port/pdump-fixes","prs":[{"number":635,"title":"mod-farsight: combat log capture for test characters (OnCombatLog hook)","branch":"port/farsight-combatlog","head":"2b549d3953"},{"number":644,"title":"Character dumps: same-guid restore works, keeps quest progress and transmog","branch":"port/pdump-fixes","head":"c9b3cf4115"}],"scenarios":["aura-self-buff","charsave-roundtrip","class-deathknight","…","smoke-login"]}
```
`farsight test pr 644`:
```json
{"t":1797212006075,"pr":644,"head":"c9b3cf4115","scenarios":[{"scenario":"charsave-roundtrip","description":"A saved test character comes back exactly as saved: …","run":157,"status":"pass","rev":"c9b3cf411556","branch":"port/pdump-fixes","t":1797210587421,"error":null}],"note":"results only from builds that contain the PR's head commit"}
```
`farsight questgen zone 12` (shortened):
```json
{"realm":"dev","t":1797211896294,"zone":12,"generated":[{"quest":2158,"scenario":"qgen-2158","assisted":0},{"quest":54,"scenario":"qgen-54","assisted":3},"…"],"skipped":[{"quest":37,"title":"Find the Lost Guards","error":"quest 37 has no spawned creature to hand it in to (enders: none)"}],"not_in_game":[7,15,21],"note":"not_in_game: deprecated, or no creature or object ends it (removed before 5.4.8)"}
```
A generated scenario (`farsight questgen quest 28766`, steps cut at "…"):
```json
{"realm":"dev","scenario":{"name":"qgen-28766","description":"Generated quest test: Beating Them Back! (28766): accept at 197, objectives, hand in at 197.","tags":["quest","generated","zone-12"],"covers":[{"kind":"quest","id":28766},{"kind":"npc","id":197}],"nightly":false,"generated":{"quest":28766,"title":"Beating Them Back!","zone":12,"assisted":[]},"character":{"name":"Fsquest","race":1,"class":1,"level":1},"steps":[{"do":"gm","command":"quest remove 28766"},{"do":"gm","command":"quest remove 28774"},{"do":"gm","command":"save"},{"do":"gm","command":"go xyz -8913.1 -137.4 81.4 0","wait":3},{"do":"interact","entry":197,"approach":true},{"do":"quest","action":"accept","quest":28766,"allow_fail":true},"…",{"do":"gm","command":"respawn","wait":1.5},{"do":"gm","command":"die","target_spawn":168312,"wait":1},"…",{"do":"check","quest":{"id":28766,"status":"rewarded"}}]}}
```

## 3D character viewer (Phase 9)

Design: `docs/PHASE9.md`. The models and textures come from the PC's client, converted by
`data/extract_models.py` (never committed) into `[paths] models_dir` (default `var/models`).

| Endpoint | CLI | Who | What |
|---|---|---|---|
| `GET /api/{realm}/character/{name}/model` | `farsight model REALM NAME` | anyone who may see the character (players: STABLE only) | the recipe: body `model`, its fixed textures (`files`), the body texture `layout` and its `body` layers (skin, face, facial hair, underwear, then each item's texture regions), `textures` for hair (6), cape (2) and fur (8), the shown `geosets`, `items` (helm, shoulders, weapons, shield) with their `attach` point, `missing` files not converted yet and `ready` |
| `GET /api/models/file/{path}` | | signed in | one converted file (`.json` model, `.bin` buffers, `.png` texture), only from `models_dir` |
| `GET /api/models/needed` | `farsight models-needed` | admin | every file all characters need that is not converted (and not known to be absent from the client); `extract_models.py --server` uses it |

`farsight model dev Fswarrior` (cut at "…"):
```json
{"realm":"dev","source":"db","character":"Fswarrior","race":1,"gender":0,"model":"/api/models/file/character/human/male/humanmale.m2.json","files":{},"layout":{"w":512,"h":512,"sections":{"0":[0,0,256,128],"…":[]}},"body":[{"region":null,"file":"/api/models/file/character/human/male/humanmaleskin00_00.blp.png"},{"region":5,"file":"/api/models/file/item/texturecomponents/leguppertexture/plate_dungeonplate_c_07_pant_lu_u.blp.png"},"…"],"textures":{"2":"/api/models/file/item/objectcomponents/cape/….blp.png"},"geosets":[0,101,201,301,404,505,701,1104,1301,1502],"items":[{"slot":0,"attach":11,"model":"/api/models/file/item/objectcomponents/head/….m2.json","texture":"…","files":{}},"…"],"missing":[],"ready":true}
```
`farsight models-needed` when everything is converted:
```json
{"t":1797208850277,"characters":45,"skipped":0,"needed":[]}
```
