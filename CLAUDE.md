# Farsight: notes for Claude

Farsight is a headless client + live world viewer for a WoW Mists of Pandaria 5.4.8 private server
(SkyFire_548 fork). Its main user is an AI agent doing in-game testing, so **JSON-first**: every
feature must be usable through the API/CLI, with the web UI as a view on top.

**Priority (owner, 2026-12-13): Farsight is first of all the agent's testing tool on the DEV realm.** The
player-facing Stable side (Armory, talent calculator, 3D viewer) is kept working but gets no new features
unless the owner asks; new work goes to testing (runner, scenarios, generators, audits, PR test runs).

**Read `docs/PLAN.md` first.** It has the full context, architecture, phases and the first task.

## Repos

- This repo: `Willzman/Farsight`, which holds the backend, CLI, web UI, client-data tools, headless client, and test runner.
- Server fork: `Willzman/SkyFire_548`. The server module `mod-farsight` lives there in
  `modules/mod-farsight`, on branch `feature/world-viewer`. Fork branches: `main` (upstream mirror,
  never commit), `Development` (DEV realm, default, where fork PRs go), `Stable` (STABLE realm, only
  updated when the owner merges Development into it). Work goes on its own branch and a PR; never
  merge it yourself. `feature/world-viewer` is based on `Development` and PR'd into `Development` (owner, 2026-12-12).
- Ideally clone both side by side so the SkyFire source can be read while working here.

## Hard rules

- **STABLE realm = view-only.** Commands, bots and tests run on the DEV realm only. Only exception:
  the remote features (Auction House, guild chat, calendar RSVP) used by real players on their own
  accounts, never GM or bot accounts, via the headless client (see `docs/PLAN.md`). Admins and the agent
  may use remote features on DEV only, with dedicated test player accounts, to test them first. Tester bots never use the Auction House. GM commands on STABLE: only the
  small allowlist in `docs/PLAN.md` (announce, info, kick, unstuck, scheduled restart). The command
  layer must enforce all of this itself, not rely on the caller.
- **Every page needs a login** (game account). Roles: **admin** (GM account or agent token) sees both
  realms and everything; **player** (real, non-GM, non-bot account) sees the **STABLE realm only** and
  never the live map, bots, tests or DEV data. Enforce in the backend. See Access & roles in PLAN.md.
- `mod-farsight` and the viewer are **read-only**: no writes to game databases. The only server-side
  exception is `mod-farsight-remote`, which lets flagged Farsight remote sessions use the AH (and AH
  mail) without standing at an auctioneer/mailbox. **Characters are never teleported or moved** for
  remote features.
- Second exception: `farsight dev snapshot restore` may restore the **DEV** characters DB as a
  whole (DEV worldserver stopped first). It must refuse any other database. See Testing toolkit. Read the
  characters/world DBs with a dedicated SELECT-only MySQL user.
- Network: `mod-farsight` binds to **localhost only**. The Farsight backend/web UI binds to localhost
  and/or the **ZeroTier interface only**, never all interfaces or the public internet. Access is over
  the private ZeroTier network at `http://farsight.home.arpa` (names via ZeroNSd). Token auth always.
- Ports: see the Ports table in `docs/PLAN.md` (web on ZeroTier :80, module 127.0.0.1:8095 dev /
  :8096 stable). Check `sudo ss -tlnp` before using any port; all ports are configurable.
- No secrets in git; use config files that are gitignored, with `*.example` templates committed.
- **Never commit Blizzard client files or anything extracted from them** (MPQ, DBC/DB2, BLP, map tiles,
  models). Extraction is a local step documented in the README.
- Keep core SkyFire edits minimal; prefer module code and add ScriptMgr hooks only when needed.

## Conventions

- Backend/CLI: Python 3.11+ (FastAPI), unless a phase plan agreed otherwise.
- CLI prints JSON by default (`--pretty` for humans). Keep output compact: an agent reads it.
- Document every endpoint and CLI command in `docs/API.md` with an example response.
- Work phase by phase (see `docs/PLAN.md`); each phase should be usable on its own.
- Ask before big architecture changes; propose them with reasons.

## Layout

On the server: `~/farsight` is the clone (+ `venv/`, `var/farsight.db`, `config.toml`, all
gitignored); secrets in `~/farsight-secrets/`. Deploy with `~/farsight/deploy/update.sh`.


```
farsight/
  backend/      Python package `farsight` (pyproject): FastAPI service (feed consumer, history, logs,
                crash watcher, alerts, wait API) and the `farsight` CLI (farsight/cli.py, stdlib only)
  deploy/       systemd unit, update.sh
  web/          viewer UI
  data/         client-data extraction (extract_maps.py tiles, extract_icons.py icons) + cross-checks (output gitignored)
  client/       headless 5.4.8 client
  runner/       test scenarios + reports
  docs/         PLAN.md, ARCHITECTURE.md, API.md
```
