# Phase 4: sign-in with game accounts, roles, Armory and Auction House

Status: **done** (2026-12-13). API and CLI in `docs/API.md`; page at `http://farsight.home.arpa/armory`.

## What was built

- **Sign-in with game accounts** (`auth.py`, `srp6.py`): the password is checked against
  `auth.account` `salt` + `verifier` with the core's SRP6 maths. The Python check was compared with the
  fork's own `SRP6::CalculateVerifier`, compiled on the server with a fixed salt, and gives the same
  bytes. Passwords are never stored or logged.
  - GM accounts (gmlevel > 0 on any realm) are **admin**; every other account is **player**.
  - Names starting with `RNDBOT` / `AHBOT` are refused (`[accounts] bot_prefixes`), and so are locked
    and banned accounts.
  - Rate limits: 10 failures in 5 minutes per IP and per account name.
  - Sessions: 7 days idle (sliding), 30 days at most.
  - The admin token still works for the agent/CLI, and in the login page under "Admin token".
- **Role enforcement in the backend:**
  - Players get the Armory endpoints for STABLE only; other realms answer 404.
  - Everything else (map, tiles, feed, players, events, wait, logs, alerts, status, render, spawns,
    stream) answers 403 to players.
  - Players never get account ids, other players' gold, or bot counts.
  - All of this was tested with a player session.
- **Armory** (`armory.py`, `api_armory.py`, `web/armory.*`):
  - Profile: gear with enchants, gems, reforges and transmog; item level; spec; talents and glyphs per
    spec group; professions; reputations; saved stats; guild; zone.
  - Achievements, including in-progress criteria (CriteriaTree walk). Statistics (counter
    achievements) were added on 2026-12-13: a Statistics tab and `/statistics`.
  - Collections: mounts, battle pets, titles.
  - Raid and dungeon lockouts, with bosses killed and left.
  - Activity feed: achievements and guild news; for admins on DEV, also loot, level-ups and boss
    kills from the feed.
  - Guild pages: roster with guild reputation, ranks, news, perks, guild achievements.
  - Calendar view; realm status.
  - Talent and glyph calculator with shareable links.
  - In-game style item tooltips that compare with a chosen character's equipped item in the same slot.
- **Auction House:**
  - Search by name, house (from the auctioneer's faction template), type, quality and level.
  - AH bot and bot sellers are marked.
  - Price history: sampled hourly; a row is written only when an item's count or price changed; kept
    30 days.
- **Icons:** `data/extract_icons.py` makes 56 px WebP icons from the client (11,967 icons, 16 MB, 23 s).
  Like the map tiles, they are never committed.
- **CLI:** `realms`, `chars`, `char` (with `--part`), `achievements`, `guild`, `ah`, `ah-history`,
  `items`, `calendar`, `talents`.

## Decisions taken (the owner said "do phase 4" without a separate plan)

- Names come from the client DBC/DB2 files already on the server (`~/skyfire/data/dbc`, `../db2`).
  Item data comes from the world DB `item_template`. Icons are extracted now rather than in Phase 6,
  because the pages are hard to read without them.
- Armory data is read from the characters DB, which is saved every 15 minutes and at logout. STABLE has
  no `mod-farsight` feed yet, so live values appear only for DEV characters (admins).
- Item tooltips show what `item_template` has. It has no armor or weapon damage values (in 5.4.8 those
  come from DBC tables), so tooltips leave them out.
- The calendar is view-only; RSVP is a Phase 7 remote feature.

## Findings

- **World DB bug:** `item_template` 85684 "Glyph of Black Ice" has subclass 10 (Monk) in `world_dev`
  and `world_stable`, but the client's `Item.db2` says 3 (Hunter), and its spell's class family is
  Hunter. The calculator takes each glyph's class from the spell family, so it shows the glyph under
  Hunter. It was the only mismatch among 456 glyph items.
- 69 icon names the client data refers to have no file in the 5.4.8 MPQs (for example
  `INV_Helm_Leather_RaidRogue_N_01`, a Siege of Orgrimmar helm). The page shows the question-mark icon.
- `BattlePetSpecies.db2` on the server is `WDB2`, not `WCH2`. The reader handles both.
