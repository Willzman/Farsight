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
