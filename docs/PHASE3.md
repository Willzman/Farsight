# Phase 3 plan: web UI with 2D zone maps

Status: **implemented** (2026-12-13). All six questions answered yes (2026-12-13). Built and running at
`http://farsight.home.arpa/map`; API in `docs/API.md`.

What came out of it:
- The server has no client MPQs (only `Wow.exe` in `~/wowre`), so tiles are made on the PC.
- Minimap tiles: 7,932 tiles over 138 maps, plus 404 world-map pictures (173 zones, 231 dungeon/raid
  floors): 142 MB on the server, about 5.5 minutes to extract. Client data build 18273 (newest
  `wow-update-base`).
- StormLib's `SFileFindFirstFile` over a patched archive is extremely slow, so the extractor checks
  the known file names (`map<x>_<y>.blp` for 64 x 64, `<Dir>1..12.blp`, `<Dir><floor>_1..12.blp`).
- Dungeon/raid/scenario maps that have floor art show the floor over the terrain (their terrain tiles
  show only the outside). `DungeonMap.dbc` fields: id, map, floor, Y min, X min, Y max, X max, parent
  area, flags. Checked: Mogu'shan Vaults spawns land on the right rooms of floor 1.
- Positions checked against the terrain (bots on the island they fight on, spawns on buildings).

## 1. Goal

A live map in the browser at `http://farsight.home.arpa`, for **admins only** (players never see the
live map; see Access & roles in `docs/PLAN.md`):

- the game world drawn from the client's own map art, zoomable, on PC and iPhone;
- every player and bot as a dot, plus creatures near them, moving once a second;
- click a dot for details (HP, target, spell, quests, recent events);
- trails (where a character has been), spawn density heatmap, live event log;
- a clear "stale" state (greyed map + banner) when a realm's feed stops, and the open alerts.

Everything the page shows comes from the API, so the agent keeps using JSON/CLI; the page is a view
on top. A few API additions make the map useful to the agent too (section 4).

## 2. Map images

Two kinds of map art exist in the 5.4.8 client, and they cover different things:

| | Minimap tiles | World map art |
|---|---|---|
| Where | `World\Minimaps\<map>\map<x>_<y>.blp` (one 256 px image per 533.33-yard ADT tile; exact path to confirm, see step 1) | `Interface\WorldMap\<zone>\<zone><n>.blp` (12 pieces per zone, 1002 x 668 px) and dungeon floors (`DungeonMap.dbc`) |
| Covers | every map built from terrain tiles: continents, outdoor instances, battlegrounds | one picture per zone, and per floor of most dungeons and raids |
| Detail | high: can zoom in to see single trees and buildings | low: the in-game world map |
| Coordinates | world X/Y straight onto the tile grid; no per-zone maths | needs `WorldMapArea.dbc` bounds per zone, `DungeonMap.dbc` per floor |

**Proposal: both, as two steps of this phase.** Minimap tiles first, as the base layer for every
terrain map: one seamless, zoomable map per continent, positions drawn straight from world X/Y.
Then world-map art for what minimap tiles can't show: dungeon and raid interiors (WMO-only maps
have no terrain tiles), and a zone overview layer that looks like the in-game map. (Q1)

**Extraction** (new `data/extract_maps.py`, run on the Windows PC where the client is):

- reads the MPQs in the right patch order with **StormLib** (MIT; the launcher repo already has
  `tools/build-stormlib.ps1`), decodes BLP with **Pillow** (supports BLP2 / DXT);
- writes WebP tiles in a zoom pyramid (native 256 px tiles at the deepest zoom, each level above
  merges 4 tiles into one, so a whole continent loads as a handful of images), plus a
  `manifest.json` (maps, tile ranges, zoom levels, client build);
- uploads to the server with `scp` into `~/farsight/var/tiles/` (gitignored, never committed;
  re-runnable). Rough size: a few hundred MB for every map (confirmed in step 1).
- Names (map, zone, area, dungeon floors) come from the DBCs the server already has extracted
  (`~/skyfire/data/dbc`, 393 files), so the backend reads those itself; only the images need the
  client.

This pulls a small piece of Phase 6 (client data) forward; Phase 6 reuses the same MPQ reader.

## 3. Web page

**Stack: plain JavaScript + Leaflet**, no build step and no Node on the server (Q4). Leaflet
(BSD-2) and Leaflet.heat (MIT) are vendored into `web/vendor/` with their licences. Served by the
backend from `web/` (static files) and `/tiles/` (from `var/tiles`), both behind the sign-in.

Layout (one page, `/map`, works on a phone: panels become bottom sheets):

- **Top bar**: realm switch (DEV / STABLE), map picker (continents, then zones from
  `WorldMapArea`/`AreaTable` names; jumping to a zone zooms to its bounds), "follow" a character,
  feed status and data age, alerts count (red when a critical alert is open).
- **Map** (Leaflet `CRS.Simple` with world coordinates mapped onto the tile grid):
  - players: real players and GMs, bots, tester bots in different shapes; class colour; name label
    from a zoom level on; dead/ghost greyed; in combat outlined red;
  - creatures near players (from the snapshot): small dots, red if in combat, hollow if dead;
  - trails: toggled per character, time range 5 min to 24 h, coloured by age;
  - spawn layer (toggle): heatmap of creature spawns from the world DB (`creature` table, read with
    `farsight_ro`), and the single spawn points with entry/name once zoomed in. Useful to spot empty
    or overcrowded areas before Phase 6's proper density reports;
  - target lines (player → target) toggle.
- **Details panel** (click a dot): player: level, race/class, HP/power, target, current spell, zone
  and area names, quest log with titles and status, last 20 events, links "show trail" and "copy CLI
  command". Creature: entry, name, HP %, target, in combat, spawn id.
- **Event log** panel: live events (kills, deaths, quests, loot, encounters, restarts, crashes) with
  type/character filters; clicking an event pans to where it happened (from the character's trail at
  that time).
- **Stale state**: when `stale` is true the map greys out, dots freeze with their age shown, and a
  banner says why (feed down, worldserver restarting, module off). STABLE shows "no feed yet" until
  it runs mod-farsight.
- **Deep links**: `/map?realm=dev&char=Keluri` or `/map?realm=dev&map=870&x=..&y=..&zoom=..`, so the
  agent can hand the owner a link to exactly what it is looking at.

**Sign-in for this phase** (Q3): game-account logins and roles are Phase 4. Until then, `/login`
takes the **admin token** once and sets a signed, HttpOnly session cookie (30 days, `SameSite=Strict`);
every page, tile and API call checks it (the CLI keeps using the bearer token). Phase 4 then adds
game-account sign-in on the same session mechanism. Since everything in Phase 3 is admin-only, no
player-facing data is exposed meanwhile.

## 4. Backend additions

- **Names from DBC**: read `Map.dbc`, `AreaTable.dbc`, `WorldMapArea.dbc`, `DungeonMap.dbc` from the
  server's dbc folder at start (record formats from the fork's `DBCfmt.h`). API responses gain
  `map_name`, `zone_name`, `area_name`, which helps the CLI too (`farsight players` shows
  "Valley of the Four Winds" instead of 5805).
- **`GET /api/maps`**: maps with tiles (bounds, zoom levels), zones with their bounds, dungeon floors.
- **`WS /api/{realm}/stream`**: pushes each snapshot (players + creatures) and each stored event,
  with an optional map filter so a phone on one continent only gets that continent. One upstream
  feed per realm already exists; this fans it out.
- **`GET /api/{realm}/spawns?map=&bbox=`**: creature (and gameobject) spawns in a box from the world
  DB, capped, cached per map.
- **Session login** (`/login`, `/logout`) and the static/tiles routes, all behind the session or the
  bearer token.
- **For the agent** (Q5): `GET /api/{realm}/render?char=Keluri&radius=150` (CLI `farsight render`)
  returns a PNG of the map around a character or a point, with dots, labels and its trail, drawn
  server-side with Pillow from the same tiles. Lets the agent *look* at a spot without a browser.

## 5. Steps and "done when"

1. **Extraction**: confirm the minimap paths and patch order in the 5.4.8 MPQs; build
   `data/extract_maps.py` (+ README steps); extract all maps; upload; check size and that tiles line
   up with known world coordinates (e.g. a bot's position in the Valley of the Four Winds lands on the
   right farm).
2. **Backend**: DBC names, `/api/maps`, stream WebSocket, spawns, sign-in session, static/tiles routes,
   render endpoint. Documented in `docs/API.md` with examples.
3. **Page**: map, dots, details, trails, event log, stale state, deep links; then the spawn layer.
4. **World-map art**: zone overview layer and dungeon/raid floors (characters inside instances drawn
   on the floor map, using `DungeonMap.dbc` bounds and `WorldMapTransforms` where needed).
5. **Checks** (from this PC with the built-in browser and from the iPhone): page needs sign-in;
   tiles and API refuse requests without a session; dots match `farsight players`; a bot moving on
   the map matches its trail; restarting the DEV worldserver greys the map and recovers; the page
   stays smooth with 10 bots + 300 creatures; works on the iPhone over ZeroTier.

**Done when** the owner can open `http://farsight.home.arpa` on PC and phone, sign in, watch the DEV
bots move on the real map, click one to see its state and quests, show its trail and see events
arrive live; and the agent can get the same picture from `farsight render`.

No changes to `mod-farsight` or the server core are needed for this phase.

## 6. Open questions

1. **Map images**: minimap tiles as the base layer, then world-map art for dungeon interiors and a
   zone overview (both in this phase). OK, or only one of them?
2. **Which maps to extract**: all of them (a few hundred MB on the server), or only the continents
   (Eastern Kingdoms, Kalimdor, Outland, Northrend, Pandaria, the Maelstrom zones) to start?
3. **Interim sign-in**: admin-token sign-in page with a 30-day session cookie until Phase 4 brings
   game-account logins. OK?
4. **Front-end**: plain JavaScript + Leaflet with no build step (simple to run and update), rather
   than a React/Vite app. OK?
5. **`farsight render`** (PNG of the map for the agent): in this phase, or later?
6. **Extraction on the PC**: the client is on this PC, so tiles are made here and copied to the server
   with `scp` (the MPQs themselves never leave the PC). OK?
