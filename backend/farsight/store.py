"""Farsight's own SQLite database (WAL). Only the asyncio loop thread writes to it."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  realm TEXT NOT NULL, seq INTEGER, boot INTEGER, t INTEGER NOT NULL,
  type TEXT NOT NULL, guid INTEGER, name TEXT, data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS events_realm_id ON events(realm, id);
CREATE INDEX IF NOT EXISTS events_realm_type ON events(realm, type, id);
CREATE INDEX IF NOT EXISTS events_realm_name ON events(realm, name, id);
CREATE INDEX IF NOT EXISTS events_t ON events(t);
CREATE TABLE IF NOT EXISTS trails (
  realm TEXT NOT NULL, guid INTEGER NOT NULL, name TEXT, t INTEGER NOT NULL,
  map INTEGER, zone INTEGER, x REAL, y REAL, z REAL, hp REAL, life TEXT);
CREATE INDEX IF NOT EXISTS trails_name_t ON trails(realm, name, t);
CREATE INDEX IF NOT EXISTS trails_t ON trails(t);
CREATE TABLE IF NOT EXISTS logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  realm TEXT NOT NULL, source TEXT NOT NULL, t INTEGER NOT NULL, level TEXT NOT NULL, line TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS logs_realm_id ON logs(realm, id);
CREATE INDEX IF NOT EXISTS logs_t ON logs(t);
CREATE TABLE IF NOT EXISTS alerts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  t INTEGER NOT NULL, realm TEXT, kind TEXT NOT NULL, severity TEXT NOT NULL,
  message TEXT NOT NULL, details TEXT, last_t INTEGER NOT NULL, count INTEGER NOT NULL DEFAULT 1,
  resolved_t INTEGER, acked_t INTEGER);
CREATE INDEX IF NOT EXISTS alerts_open ON alerts(kind, realm, resolved_t);
CREATE TABLE IF NOT EXISTS ah_stats (
  realm TEXT NOT NULL, t INTEGER NOT NULL, item INTEGER NOT NULL, house TEXT NOT NULL,
  listed INTEGER NOT NULL, min_buyout INTEGER, median_buyout INTEGER);
CREATE INDEX IF NOT EXISTS ah_stats_item ON ah_stats(realm, item, t);
CREATE INDEX IF NOT EXISTS ah_stats_t ON ah_stats(t);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  t INTEGER NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, details TEXT);
CREATE TABLE IF NOT EXISTS test_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  realm TEXT NOT NULL, scenario TEXT NOT NULL, sweep INTEGER, actor TEXT NOT NULL,
  t_start INTEGER NOT NULL, t_end INTEGER, status TEXT NOT NULL,
  rev TEXT, branch TEXT, failed_step INTEGER, error TEXT, signature TEXT, issue INTEGER,
  steps TEXT, logs TEXT, combat TEXT, covers TEXT);
CREATE INDEX IF NOT EXISTS test_runs_scenario ON test_runs(scenario, id);
CREATE INDEX IF NOT EXISTS test_runs_rev ON test_runs(rev, scenario);
CREATE INDEX IF NOT EXISTS test_runs_sweep ON test_runs(sweep);
CREATE TABLE IF NOT EXISTS test_coverage (
  run INTEGER NOT NULL, kind TEXT NOT NULL, ref INTEGER NOT NULL, t INTEGER NOT NULL,
  rev TEXT, status TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS test_coverage_ref ON test_coverage(kind, ref, t);
CREATE TABLE IF NOT EXISTS known_issues (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  signature TEXT NOT NULL UNIQUE, scenario TEXT NOT NULL, title TEXT NOT NULL,
  first_t INTEGER NOT NULL, last_t INTEGER NOT NULL, count INTEGER NOT NULL DEFAULT 1,
  first_rev TEXT, last_rev TEXT, last_run INTEGER, status TEXT NOT NULL DEFAULT 'open',
  resolved_t INTEGER, resolved_rev TEXT, github INTEGER, github_error TEXT);
CREATE TABLE IF NOT EXISTS sweeps (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  realm TEXT NOT NULL, actor TEXT NOT NULL, t_start INTEGER NOT NULL, t_end INTEGER,
  status TEXT NOT NULL, rev TEXT, summary TEXT, notes TEXT);
"""


def now_ms() -> int:
    return int(time.time() * 1000)


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript(SCHEMA)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(sweeps)")}
        if "plan" not in cols:   # added 2026-12-17: what a sweep runs, so it can resume after a backend restart
            self.db.execute("ALTER TABLE sweeps ADD COLUMN plan TEXT")
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(test_runs)")}
        if "flaky" not in cols:  # added 2026-12-20: a failure whose rerun in the same sweep passed (#18)
            self.db.execute("ALTER TABLE test_runs ADD COLUMN flaky INTEGER")

    # --- meta ---
    def get_meta(self, key: str, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_meta(self, key: str, value) -> None:
        self.db.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, json.dumps(value)))

    # --- events ---
    def add_event(self, realm: str, ev: dict, boot: int | None = None) -> dict:
        cur = self.db.execute(
            "INSERT INTO events(realm,seq,boot,t,type,guid,name,data) VALUES(?,?,?,?,?,?,?,?)",
            (realm, ev.get("seq"), boot, int(ev.get("t") or now_ms()), ev["type"],
             ev.get("guid"), ev.get("name"), json.dumps(ev, separators=(",", ":"))))
        ev["id"] = cur.lastrowid
        return ev

    def events(self, realm: str, since: int = 0, types: list[str] | None = None, name: str | None = None,
               limit: int = 200, since_t: int | None = None) -> list[dict]:
        q = "SELECT id, data FROM events WHERE realm=? AND id>?"
        args: list = [realm, since]
        if types:
            q += " AND type IN (%s)" % ",".join("?" * len(types))
            args += types
        if name:
            q += " AND name=? COLLATE NOCASE"
            args.append(name)
        if since_t:
            q += " AND t>=?"
            args.append(since_t)
        if since:
            q += " ORDER BY id ASC LIMIT ?"
            args.append(limit)
            rows = self.db.execute(q, args).fetchall()
        else:  # newest N, returned oldest first
            q += " ORDER BY id DESC LIMIT ?"
            args.append(limit)
            rows = list(reversed(self.db.execute(q, args).fetchall()))
        out = []
        for r in rows:
            d = json.loads(r["data"])
            d["id"] = r["id"]
            out.append(d)
        return out

    def last_event_id(self) -> int:
        row = self.db.execute("SELECT MAX(id) FROM events").fetchone()
        return row[0] or 0

    # --- trails ---
    def add_trail_points(self, rows: list[tuple]) -> None:
        if rows:
            self.db.executemany("INSERT INTO trails(realm,guid,name,t,map,zone,x,y,z,hp,life) VALUES(?,?,?,?,?,?,?,?,?,?,?)", rows)

    def trail(self, realm: str, name: str, since_t: int, limit: int = 5000) -> list[dict]:
        rows = self.db.execute(
            "SELECT t,map,zone,x,y,z,hp,life FROM trails WHERE realm=? AND name=? COLLATE NOCASE AND t>=? ORDER BY t LIMIT ?",
            (realm, name, since_t, limit)).fetchall()
        return [dict(r) for r in rows]

    # --- logs ---
    def add_logs(self, rows: list[tuple]) -> None:
        if rows:
            self.db.executemany("INSERT INTO logs(realm,source,t,level,line) VALUES(?,?,?,?,?)", rows)

    def logs(self, realm: str | None, since_t: int | None, since_id: int, levels: list[str] | None,
             source: str | None, q: str | None, limit: int) -> list[dict]:
        sql = "SELECT id,realm,source,t,level,line FROM logs WHERE id>?"
        args: list = [since_id]
        if realm:
            sql += " AND realm=?"
            args.append(realm)
        if since_t:
            sql += " AND t>=?"
            args.append(since_t)
        if levels:
            sql += " AND level IN (%s)" % ",".join("?" * len(levels))
            args += levels
        if source:
            sql += " AND source=?"
            args.append(source)
        if q:
            sql += " AND line LIKE ? ESCAPE '\\'"
            args.append("%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
        if since_id:
            sql += " ORDER BY id ASC LIMIT ?"
            args.append(limit)
            rows = self.db.execute(sql, args).fetchall()
        else:
            sql += " ORDER BY id DESC LIMIT ?"
            args.append(limit)
            rows = list(reversed(self.db.execute(sql, args).fetchall()))
        return [dict(r) for r in rows]

    def last_log_lines(self, realm: str, source: str, before_t: int, n: int) -> list[str]:
        rows = self.db.execute("SELECT line FROM logs WHERE realm=? AND source=? AND t<=? ORDER BY id DESC LIMIT ?",
                               (realm, source, before_t, n)).fetchall()
        return [r[0] for r in reversed(rows)]

    # --- alerts ---
    def open_alert(self, kind: str, realm: str | None):
        return self.db.execute("SELECT * FROM alerts WHERE kind=? AND realm IS ? AND resolved_t IS NULL ORDER BY id DESC LIMIT 1",
                               (kind, realm)).fetchone()

    def last_alert(self, kind: str, realm: str | None):
        return self.db.execute("SELECT * FROM alerts WHERE kind=? AND realm IS ? ORDER BY id DESC LIMIT 1",
                               (kind, realm)).fetchone()

    def insert_alert(self, kind, realm, severity, message, details) -> int:
        t = now_ms()
        cur = self.db.execute(
            "INSERT INTO alerts(t,realm,kind,severity,message,details,last_t) VALUES(?,?,?,?,?,?,?)",
            (t, realm, kind, severity, message, json.dumps(details or {}), t))
        return cur.lastrowid

    def bump_alert(self, alert_id: int, message: str, details) -> None:
        self.db.execute("UPDATE alerts SET last_t=?, count=count+1, message=?, details=? WHERE id=?",
                        (now_ms(), message, json.dumps(details or {}), alert_id))

    def resolve_alert(self, alert_id: int) -> None:
        self.db.execute("UPDATE alerts SET resolved_t=? WHERE id=? AND resolved_t IS NULL", (now_ms(), alert_id))

    def ack_alert(self, alert_id: int) -> bool:
        cur = self.db.execute("UPDATE alerts SET acked_t=? WHERE id=? AND acked_t IS NULL", (now_ms(), alert_id))
        return cur.rowcount > 0

    def alerts(self, include_closed: bool, limit: int) -> list[dict]:
        sql = "SELECT * FROM alerts"
        if not include_closed:
            sql += " WHERE resolved_t IS NULL AND acked_t IS NULL"
        sql += " ORDER BY id DESC LIMIT ?"
        out = []
        for r in self.db.execute(sql, (limit,)).fetchall():
            d = dict(r)
            d["details"] = json.loads(d["details"] or "{}")
            out.append(d)
        return out

    # --- audit ---
    def audit(self, actor: str, action: str, details=None) -> None:
        self.db.execute("INSERT INTO audit(t,actor,action,details) VALUES(?,?,?,?)",
                        (now_ms(), actor, action, json.dumps(details or {})))

    def audit_log(self, actions: list[str] | None = None, since_t: int = 0, limit: int = 100,
                  realm: str | None = None) -> list[dict]:
        sql, args = "SELECT id, t, actor, action, details FROM audit WHERE t >= ?", [since_t]
        if actions:
            sql += f" AND action IN ({','.join('?' * len(actions))})"
            args += actions
        if realm:
            sql += " AND json_extract(details, '$.realm') = ?"
            args.append(realm)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(max(1, min(limit, 1000)))
        return [{"id": r["id"], "t": r["t"], "actor": r["actor"], "action": r["action"],
                 "details": json.loads(r["details"] or "{}")} for r in self.db.execute(sql, args)]

    # --- Auction House history ---
    def add_ah_stats(self, realm: str, rows: list[tuple]) -> None:
        t = now_ms()
        self.db.execute("BEGIN")
        self.db.executemany("INSERT INTO ah_stats(realm,t,item,house,listed,min_buyout,median_buyout) "
                            "VALUES(?,?,?,?,?,?,?)", [(realm, t, *r) for r in rows])
        self.db.execute("COMMIT")

    def ah_last_values(self, realm: str) -> dict[tuple, tuple]:
        rows = self.db.execute(
            "SELECT item, house, listed, min_buyout, median_buyout FROM ah_stats s WHERE realm=? AND t = "
            "(SELECT MAX(t) FROM ah_stats WHERE realm=s.realm AND item=s.item AND house=s.house)", (realm,))
        return {(r[0], r[1]): (r[2], r[3], r[4]) for r in rows}

    def ah_history(self, realm: str, item: int, since_t: int) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT t, house, listed, min_buyout, median_buyout FROM ah_stats WHERE realm=? AND item=? AND t>=? "
            "ORDER BY t", (realm, item, since_t))]

    # --- maintenance ---
    def prune(self, retention: dict) -> dict:
        day = 86400 * 1000
        t = now_ms()
        out = {}
        for table, key, col in (("trails", "trails_days", "t"), ("events", "events_days", "t"),
                                ("logs", "logs_days", "t"), ("audit", "audit_days", "t"),
                                ("ah_stats", "ah_stats_days", "t")):
            cur = self.db.execute(f"DELETE FROM {table} WHERE {col} < ?", (t - int(retention[key]) * day,))
            out[table] = cur.rowcount
        cur = self.db.execute("DELETE FROM alerts WHERE resolved_t IS NOT NULL AND t < ?",
                              (t - int(retention["alerts_days"]) * day,))
        out["alerts"] = cur.rowcount
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.db.execute("PRAGMA optimize")
        return out

    def backup(self, dest: Path) -> None:
        dst = sqlite3.connect(str(dest))
        with dst:
            self.db.backup(dst)
        dst.close()

    # --- test runner (Phase 8) ---
    def q(self, sql: str, args=()) -> list[dict]:
        return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def exec(self, sql: str, args=()) -> int:
        return self.db.execute(sql, args).lastrowid

    def counts(self) -> dict:
        return {t: self.db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("events", "trails", "logs", "alerts", "audit", "ah_stats")}
