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

Served by `farsight-backend` on port 80 of `127.0.0.1` and the ZeroTier IP only
(`http://farsight.home.arpa`). Phase 2 has one role: **admin**, with the token in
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
`area`, `level_at_least`, `in_combat`, `near=x,y,r` or `x,y,z,r`, `online`, `offline`.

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
| `farsight achievements <realm> <name> [--incomplete]` | `GET /api/{realm}/character/{name}/achievements?incomplete=1` | earned (with dates and points) and, with `incomplete`, achievements with progress: each criteria `counter` / `needed` |
| `farsight char <realm> <name> --part collections` | `GET .../collections` | mounts (spells with the mounted aura), battle pets (account-wide), titles |
| `farsight char <realm> <name> --part progression` | `GET .../progression` | current lockouts: bosses killed / left per instance and difficulty |
| `farsight char <realm> <name> --part activity` | `GET .../activity?limit=50` | achievements, guild news about the character, and (admins, DEV) epic+ loot, level-ups and boss kills from the feed |
| `farsight guild <realm> "<name>"` | `GET /api/{realm}/guild/{name}`, `GET /api/{realm}/guilds?q=` | level, leader, MOTD, ranks, roster (with guild reputation, last seen), news, perks, guild achievements |
| `farsight items <realm> 2589,6948` | `GET /api/{realm}/items?ids=` | tooltip data: quality, item level, slot, stats, spells, sockets, set, bonding, icon |
| `farsight calendar <realm>` | `GET /api/{realm}/calendar` | events from a week ago on, with invites; players see only events they created or are invited to |
| `farsight talents [class]` | `GET /api/talents`, `GET /api/talents/{class}` | talent calculator data: specs, the 18 talents (tier, column, spell, text), major/minor glyphs |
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
