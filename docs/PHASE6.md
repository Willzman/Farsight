# Phase 6: client data, cross-checks and spawn reports

Status: **done** (2026-12-13). API and CLI in `docs/API.md`.

## Extraction

Nothing new to extract. Map tiles (`data/extract_maps.py`, Phase 3) and icons
(`data/extract_icons.py`, Phase 4) come from the client on the PC. The DBC/DB2 files come from the
server's own SkyFire extractor in `~/skyfire/data` (393 DBC, 62 DB2), as the plan suggested. They are
read at runtime and never committed.

## What was built

- `backend/farsight/clientdata.py`:
  - `ClientData`: id sets and a few records from the 5.4.8 files. Layouts come from the fork's
    `DBCfmt.h` / `DB2fmt.h` / `DB2Structure.h` and were checked against the files themselves.
  - `DataChecks.run`: 32 checks of world DB references against the client data. Each check has a
    severity, the table it reads, what goes wrong in game, up to 200 sample rows, and a live count
    where it applies.
    - Live means the row matters in game now: the creature or object is spawned, or the quest has a
      spawned starter or a starting item.
    - Runs are stored in SQLite (`datacheck_runs`, last 20 per realm), and each run lists the changes
      since the last one, so a fix PR can be checked with one command.
  - `stacked`: duplicate spawns and stacked spawns, found with a 1-yard grid.
    - Duplicates: same entry within 1 yd (3D), same phase and phase group, and a shared difficulty
      bit, so 10- and 25-player copies don't count.
    - Stacked: different entries within 0.3 yd.
    - Pool, holiday and trigger spawns are marked and sorted last.
  - `density` / `hotspots`: spawns per grid cell, flagged against the zone median.
    - Counted without invisible triggers, holiday spawns and pool spawns (only one spawn of a pool is
      up at a time).
- Web:
  - a **Data checks** tab on the console;
  - a **Spawn problems** layer on the live map: crowded cells in red, duplicates in orange.
- Fixed in passing: the live map failed to load from any URL with `zoom` in it ("Set map center and
  zoom first"), because the URL was saved before the map had a view.

## First results on DEV (2026-12-13)

**Overall:** 423 errors (72 live), 1,534 warnings, 126 info.

**Cross-checks worth acting on:**
- **Item slots, filed as B85, fork issue #625.** 692 one-hand weapons are main-hand or off-hand only
  in `item_template`, while the client says One-Hand. The server overrides the client data with
  `item_template`, so dual wielders can't off-hand them. Also 373 old relics are still relics on the
  server.
- **Quest POIs:**
  - 204 use world map areas the client doesn't have, 43 of them on quests that can be started.
  - 232 lie entirely outside their zone's map, 99 of them startable.
- **Quest objectives:** 4 point at items that exist nowhere (Chef's Challenge quests, none of them
  startable).
- **Gameobject displays:** 180 gameobject templates use display ids the client doesn't have. Only 3 are
  spawned, and those are spell focuses, which are invisible on purpose.

**Spawns (creatures):**
- 2,566 real duplicate groups, 5,271 extra spawns in total.
  - The biggest are in Twilight Highlands, for example 16 "Slaughtered Dragonmaw Warrior" on one spot.
- Hotspots: the Molten Front has 3,781 "Ember Pool Pulse Pre-Load" (53388) spawns.
  - They aren't flagged as triggers, and up to 187 of them share one spot.
  - LoA and the pandaria core have the same rows; TrinityCore has none on that map.
  - It's a lead, not a filed bug: they have no AI, so the cost is mostly memory and visibility updates.

**False positives removed while building it:**
- Loot rows with negative item ids are currencies.
- NPC weapons only need the client's Item.db2.
- Phase ids above 3401 are the fork's own server-side phases, so they're info only.
