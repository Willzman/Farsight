"""Nightly regression (DEV): the extra work the scheduled sweep does after its scenarios, and the report of what
changed since the previous runs.

After the nightly scenarios, the scheduled sweep
  - reruns the generated quest tests (questgen) whose latest run passed, up to [runner] nightly_quests_max;
  - runs a spell audit for each character in [runner] nightly_audits, one spec a night in turn (all of a class's
    specs every few nights, and the sweep stays a few hours long, so it is over before the morning);
  - stops adding work after [runner] nightly_max_minutes.
Then it writes a report with only the differences: scenarios and quest tests that now fail or now pass, and per
audited spell a verdict that changed, a flag that is new or gone, a ratio that moved by 0.1 or more, or a cost,
duration, tick or cooldown check that changed. It is kept in data_dir/nightly/<sweep>.json and raised as an alert
when anything changed. Once a week ([gaps] weekly_days) it also re-measures the gap issues (gaps.py) and adds
the counts as `gaps` (with a one-line `gaps` in the report list).
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path

from .store import now_ms

log = logging.getLogger("farsight.nightly")

RATIO_MOVE = 0.1


class Nightly:
    def __init__(self, fs):
        self.fs = fs
        self.cfg = fs.cfg
        self.store = fs.store
        self.dir = Path(self.cfg.data_dir) / "nightly"

    # ------------------------------------------------------------------ the extra work
    def passing_quests(self) -> list[str]:
        """Generated quest scenarios whose latest run passed."""
        rn = self.fs.runner
        gen = {m["name"] for m in rn.scenarios() if m.get("generated") and "error" not in m}
        if not gen:
            return []
        from .runner import realm_trouble
        # latest real result per scenario: a run spoiled by the realm being down (or a backend restart) says
        # nothing about the test, so the one before it counts
        last: dict = {}
        for r in self.store.q("SELECT scenario, status, error FROM test_runs WHERE status IN ('pass','fail','error') "
                              "ORDER BY id"):
            if r["scenario"] in gen and not realm_trouble(r):
                last[r["scenario"]] = r["status"]
        return sorted(n for n, st in last.items() if st == "pass")

    def tonight_specs(self, realm: str) -> list[tuple[str, str | None]]:
        """(character, spec) for tonight: each audit character's class specs in turn, by day."""
        out = []
        day = int(time.time() // 86400)
        for name in self.cfg.nightly_audits:
            rows = self.fs.names.query(self.cfg.realms[realm].characters_db,
                                       "SELECT class FROM characters WHERE name = %s AND deleteDate IS NULL", (name,))
            if not rows:
                continue
            specs = sorted((s for s in self.fs.lookups.specs.values() if s["class"] == rows[0]["class"] and not s["pet"]),
                           key=lambda s: s["order"])
            out.append((name, specs[day % len(specs)]["name"] if specs else None))
        return out

    async def extra(self, sid: int, actor: str, realm: str, t0: float, notes: list[str]) -> dict:
        """Run the quest tests and audits of a nightly sweep. Returns what ran: {"quests": [...], "audits": [ids]}."""
        rn = self.fs.runner
        budget = self.cfg.nightly_max_minutes * 60
        done = {"quests": [], "audits": []}
        if self.cfg.nightly_quests:
            names = self.passing_quests()[: self.cfg.nightly_quests_max]
            rev, _ = rn._build(realm)
            already = rn.sweep_finished(sid, rev)   # a resumed nightly doesn't repeat them
            done["quests"] += [n for n in names if n in already]
            for name in [n for n in names if n not in already]:
                if time.monotonic() - t0 > budget:
                    notes.append(f"time budget reached after {len(done['quests'])} of {len(names)} quest tests")
                    break
                try:
                    await rn.sweep_run(sid, actor, realm, rn.scenario(name), notes)
                    done["quests"].append(name)
                except Exception as e:  # noqa: BLE001
                    notes.append(f"quest test {name}: {e}")
        for char, spec in await asyncio.to_thread(self.tonight_specs, realm):
            if time.monotonic() - t0 > budget:
                notes.append(f"time budget reached before the audit of {char}")
                break
            try:
                a = await self.fs.audit.start(f"sweep:{actor}", realm, char, spec=spec, wait=True)
                a["sweep"] = sid
                self.fs.audit._write(a)
                done["audits"].append(a["id"])
            except Exception as e:  # noqa: BLE001
                notes.append(f"audit {char} {spec}: {e}")
        try:   # once a week: re-measure the gap issues (farsight gaps), a line in the report
            done["gaps"] = await asyncio.to_thread(self.fs.gaps.weekly)
        except Exception as e:  # noqa: BLE001
            notes.append(f"gaps: {e}")
        notes.append(f"nightly: {len(done['quests'])} quest tests, audits {done['audits']}")
        return done

    # ------------------------------------------------------------------ the report
    def report(self, sid: int, done: dict) -> dict:
        """What changed: this sweep's runs against each scenario's previous finished run, and each audit against
        the previous finished audit of the same character and spec."""
        all_runs = self.store.q("SELECT id, scenario, status, error, flaky FROM test_runs WHERE sweep = ? "
                                "AND status IN ('pass','fail','error') ORDER BY id", (sid,))
        last: dict = {}
        for r in all_runs:          # a rerun in the same sweep replaces the earlier result
            last[r["scenario"]] = r
        runs = list(last.values())
        flaky_names = {r["scenario"] for r in all_runs if r.get("flaky")}
        scen = []
        for r in runs:
            prev = self.store.q("SELECT id, status FROM test_runs WHERE scenario = ? AND (sweep IS NOT ? OR sweep IS NULL) "
                                "AND id < ? AND status IN ('pass','fail','error') ORDER BY id DESC LIMIT 1",
                                (r["scenario"], sid, r["id"]))
            if r["scenario"] in flaky_names and r["status"] == "pass":
                # failed in the sweep, passed when run again on its own: test order or timing (#18)
                first = next(x for x in all_runs if x["scenario"] == r["scenario"] and x.get("flaky"))
                scen.append({"scenario": r["scenario"], "was": prev[0]["status"] if prev else None, "now": "pass",
                             "kind": "flaky", "run": r["id"], "failed_run": first["id"],
                             "error": str(first["error"] or "")[:160]})
            elif prev and prev[0]["status"] != r["status"]:
                kind = "fixed" if r["status"] == "pass" else "regressed" if prev[0]["status"] == "pass" else "changed"
                if kind == "regressed" and r["status"] == "error" and str(r["error"] or "").startswith("setup:"):
                    # the test couldn't be set up (character restore, accounts): Farsight's problem, not the game's
                    kind = "test_error"
                scen.append({"scenario": r["scenario"], "was": prev[0]["status"], "now": r["status"], "kind": kind,
                             "run": r["id"], "previous_run": prev[0]["id"]}
                            | ({"error": str(r["error"])[:160]} if r["status"] != "pass" else {}))
            elif not prev and r["status"] != "pass":
                scen.append({"scenario": r["scenario"], "was": None, "now": r["status"], "kind": "new_failure",
                             "run": r["id"]})
        audits = [self._audit_diff(aid) for aid in done.get("audits", [])]
        audits = [x for x in audits if x and x["spells"]]
        rep = {"sweep": sid, "t": now_ms(), "runs": len(runs), "quest_tests": len(done.get("quests", [])),
               "audits": done.get("audits", []),
               "counts": {k: sum(1 for x in scen if x["kind"] == k) for k in
                          ("fixed", "regressed", "test_error", "changed", "new_failure", "flaky")},
               "scenarios_changed": scen, "audits_changed": audits,
               **({"gaps": done["gaps"]} if done.get("gaps") else {}),
               "changed": bool(scen or audits)}
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / f"{sid}.json").write_text(json.dumps(rep), encoding="utf-8")
        return rep

    def _audit_diff(self, aid: int) -> dict | None:
        au = self.fs.audit
        try:
            a = au.get(aid)
        except LookupError:
            return None
        spec = (a.get("spec") or {}).get("name")
        prev = None
        for p in sorted(au.dir.glob("*.json"), key=lambda p: -int(p.stem)):
            if int(p.stem) >= aid:
                continue
            try:
                b = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if (b.get("character") == a["character"] and (b.get("spec") or {}).get("name") == spec
                    and b.get("status") == "done" and not b.get("spells_only")):
                prev = b
                break
        out = {"audit": aid, "character": a["character"], "spec": spec, "previous": prev["id"] if prev else None,
               "status": a.get("status"), "spells": []}
        if a.get("status") != "done":
            out["spells"].append({"error": a.get("error")})
            return out
        if not prev:
            out["spells"] = [{"spell": s["spell"], "name": s["name"], "flag": s["flag"], "new": True}
                             for s in a["spells"] if s.get("flag")]
            return out
        old = {s["spell"]: s for s in prev["spells"]}
        for s in a["spells"]:
            o = old.pop(s["spell"], None)
            ch = self._spell_diff(o, s)
            if ch:
                out["spells"].append({"spell": s["spell"], "name": s["name"], **ch})
        for o in old.values():
            out["spells"].append({"spell": o["spell"], "name": o["name"], "gone": True})
        return out

    @staticmethod
    def _spell_diff(o: dict | None, s: dict) -> dict:
        if o is None:
            return {"new": True, "verdict": s.get("verdict"), "flag": s.get("flag")}
        ch = {}
        if o.get("verdict") != s.get("verdict"):
            ch["verdict"] = [o.get("verdict"), s.get("verdict")]
        if o.get("flag") != s.get("flag"):
            ch["flag"] = [o.get("flag"), s.get("flag")]
        for kind in sorted(set(o.get("ratio") or {}) | set(s.get("ratio") or {})):
            a, b = (o.get("ratio") or {}).get(kind), (s.get("ratio") or {}).get(kind)
            if a and b and abs(a["ratio"] - b["ratio"]) >= RATIO_MOVE:
                ch[f"ratio_{kind}"] = [a["ratio"], b["ratio"]]
        for key in ("cost_check", "duration_check", "tick_check"):
            a, b = (o.get(key) or {}).get("ok"), (s.get(key) or {}).get("ok")
            if a is not None and b is not None and a != b:
                ch[key] = [o[key], s[key]]
        a, b = ((o.get("cooldown_check") or {}).get("end") or {}).get("ok"), ((s.get("cooldown_check") or {}).get("end") or {}).get("ok")
        if a is not None and b is not None and a != b:
            ch["cooldown_end"] = [a, b]
        return ch

    def get(self, sid: int | None = None) -> dict:
        if sid is None:
            files = sorted(self.dir.glob("*.json"), key=lambda p: -int(p.stem)) if self.dir.is_dir() else []
            if not files:
                raise LookupError("no nightly report yet")
            return json.loads(files[0].read_text(encoding="utf-8"))
        p = self.dir / f"{sid}.json"
        if not p.is_file():
            raise LookupError(f"no nightly report for sweep {sid}")
        return json.loads(p.read_text(encoding="utf-8"))

    def list(self, limit: int = 30) -> list[dict]:
        if not self.dir.is_dir():
            return []
        out = []
        for p in sorted(self.dir.glob("*.json"), key=lambda p: -int(p.stem))[:limit]:
            try:
                r = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            out.append({"sweep": r["sweep"], "t": r["t"], "changed": r["changed"], "runs": r["runs"],
                        "scenarios_changed": len(r["scenarios_changed"]),
                        "audit_spells_changed": sum(len(x["spells"]) for x in r["audits_changed"])}
                       | ({"gaps": r["gaps"]["line"]} if r.get("gaps") else {}))
        return out
