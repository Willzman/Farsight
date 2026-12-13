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

_Not implemented yet. See `docs/PHASE1-2.md`._
