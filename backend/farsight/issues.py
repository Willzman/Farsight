"""Phase 8: known issues (test failures grouped by signature), their GitHub issues, and a read-only view
of the player feedback system (launcher bug reports, crash groups, Lua error groups in the auth DB).

GitHub: the backend opens one issue per known issue once it has failed `issues_min_failures` times,
comments when it fails on a new build, closes it when the scenario passes again and reopens it if the
failure comes back. The repository is public, so issues carry only the scenario, the step, the error
text, the builds and counts: never server log lines, account names or anything else from the run.
The token is the feedback worker's issues_token (or [issues] token_file); it is read when needed and
never logged or returned.
"""
from __future__ import annotations

import asyncio
import configparser
import json
import logging
import re
import time
from pathlib import Path

import httpx

from .store import now_ms

log = logging.getLogger("farsight.issues")
API = "https://api.github.com"
MD = re.compile(r"([\\`*_{}\[\]()#+\-.!|<>@~])")


def md(text: str) -> str:
    """Escape markdown, and break @mentions and #refs (the issue is public)."""
    return MD.sub(r"\\\1", str(text or ""))[:1500]


class Issues:
    def __init__(self, cfg, store, names):
        self.cfg, self.store, self.names = cfg, store, names

    # ------------------------------------------------------------------ token
    def _token(self) -> str | None:
        if self.cfg.issues_token_file:
            try:
                return Path(self.cfg.issues_token_file).read_text().strip() or None
            except OSError:
                return None
        if self.cfg.feedback_conf:
            cp = configparser.ConfigParser(interpolation=None)
            try:
                cp.read(self.cfg.feedback_conf)
                return cp.get("github", "issues_token", fallback="").strip() or None
            except (OSError, configparser.Error):
                return None
        return None

    def github_status(self) -> dict:
        return {"repo": self.cfg.issues_repo or None, "token": bool(self._token()) if self.cfg.issues_repo else False,
                "label": self.cfg.issues_label, "min_failures": self.cfg.issues_min_failures}

    async def _gh(self, method: str, path: str, body: dict | None = None) -> dict:
        token = self._token()
        if not (self.cfg.issues_repo and token):
            raise RuntimeError("GitHub is not set up ([issues] repo and token)")
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.request(method, f"{API}/repos/{self.cfg.issues_repo}{path}", json=body, headers={
                "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "farsight"})
        if r.status_code >= 300:
            raise RuntimeError(f"GitHub {method} {path}: {r.status_code} {r.text[:200]}")
        return r.json() if r.content else {}

    # ------------------------------------------------------------------ known issues
    def list(self, status: str | None = "open") -> list[dict]:
        sql, args = "SELECT * FROM known_issues", []
        if status:
            sql += " WHERE status=?"
            args.append(status)
        return self.store.q(sql + " ORDER BY last_t DESC", args)

    def get(self, iid: int) -> dict:
        rows = self.store.q("SELECT * FROM known_issues WHERE id=?", (iid,))
        if not rows:
            raise LookupError(f"no known issue {iid}")
        r = rows[0]
        r["runs"] = self.store.q("SELECT id, t_start, status, rev, error FROM test_runs WHERE signature=? "
                                 "ORDER BY id DESC LIMIT 20", (r["signature"],))
        return r

    async def after_run(self, run: dict, sc: dict) -> None:
        """Group a finished run: failures into known issues, passes resolve the scenario's open ones."""
        t, rev = now_ms(), run.get("rev")
        if run["status"] == "pass":
            for ki in self.store.q("SELECT * FROM known_issues WHERE scenario=? AND status='open'", (run["scenario"],)):
                self.store.exec("UPDATE known_issues SET status='resolved', resolved_t=?, resolved_rev=? WHERE id=?",
                                (t, rev, ki["id"]))
                if ki["github"]:
                    await self._try(ki["id"], self._close(ki, rev, run["id"]))
            return
        sig = run.get("signature")
        if not sig:
            return
        step = (run["steps"][run["failed_step"]] if run.get("failed_step") is not None
                and run["failed_step"] < len(run["steps"]) else None)
        title = f"[test] {run['scenario']}: " + (f"step {run['failed_step']} ({step['do']}) " if step else "") + \
                (run.get("error") or run["status"])[:120]
        rows = self.store.q("SELECT * FROM known_issues WHERE signature=?", (sig,))
        if rows and rows[0]["status"] == "ignored":
            # Ignored stays ignored (a duplicate or a known non-bug): count it, but don't reopen or comment.
            self.store.exec("UPDATE known_issues SET last_t=?, count=count+1, last_rev=?, last_run=? WHERE id=?",
                            (t, rev, run["id"], rows[0]["id"]))
            self.store.exec("UPDATE test_runs SET issue=? WHERE id=?", (rows[0]["id"], run["id"]))
            return
        if rows:
            ki = rows[0]
            new_build = rev and rev != ki["last_rev"]
            reopened = ki["status"] != "open"
            self.store.exec("UPDATE known_issues SET last_t=?, count=count+1, last_rev=?, last_run=?, status='open', "
                            "resolved_t=NULL, resolved_rev=NULL WHERE id=?", (t, rev, run["id"], ki["id"]))
            iid = ki["id"]
        else:
            iid = self.store.exec("INSERT INTO known_issues(signature,scenario,title,first_t,last_t,first_rev,last_rev,"
                                  "last_run) VALUES(?,?,?,?,?,?,?,?)",
                                  (sig, run["scenario"], title, t, t, rev, rev, run["id"]))
            new_build, reopened = False, False
        self.store.exec("UPDATE test_runs SET issue=? WHERE id=?", (iid, run["id"]))
        ki = self.store.q("SELECT * FROM known_issues WHERE id=?", (iid,))[0]
        if not self.cfg.issues_repo or sc.get("github") is False:     # filed by hand once the cause is known
            return
        if not ki["github"] and ki["count"] >= self.cfg.issues_min_failures:
            await self._try(iid, self._open(ki, run, sc))
            ki = self.store.q("SELECT * FROM known_issues WHERE id=?", (iid,))[0]
            if ki["github"]:
                await self._supersede(ki, run)
        elif ki["github"] and (reopened or new_build):
            await self._try(iid, self._update(ki, run, reopened))

    async def _try(self, iid: int, coro) -> None:
        try:
            await coro
            self.store.exec("UPDATE known_issues SET github_error=NULL WHERE id=?", (iid,))
        except Exception as e:  # noqa: BLE001
            log.warning("GitHub for known issue %s: %s", iid, e)
            self.store.exec("UPDATE known_issues SET github_error=? WHERE id=?", (str(e)[:300], iid))

    def _body(self, ki: dict, run: dict, sc: dict) -> str:
        step = (run["steps"][run["failed_step"]] if run.get("failed_step") is not None
                and run["failed_step"] < len(run["steps"]) else None)
        lines = [
            "Found by a Farsight test scenario on the Development realm.", "",
            "| | |", "|---|---|",
            f"| Scenario | `{run['scenario']}` |",
            f"| What it checks | {md(sc.get('description', ''))} |",
            f"| Failing step | {run['failed_step']} ({step['do'] if step else '-'}) |" if step else "| Failing step | setup |",
            f"| Result | {run['status']} |",
            f"| Error | {md(run.get('error') or '')} |",
            f"| First seen | build `{ki['first_rev'] or '?'}` |",
            f"| Last seen | build `{run.get('rev') or '?'}` (branch {md(run.get('branch') or '?')}) |",
            f"| Failures so far | {ki['count']} |",
        ]
        cov = ", ".join(f"{c['kind']} {c['id']}" for c in sc.get("covers", []))
        if cov:
            lines.append(f"| Covers | {cov} |")
        lines += ["", f"Re-run with `farsight test run {run['scenario']}`; details with `farsight test show {run['id']}` "
                      "(Farsight admins).", "",
                  "_This issue is opened and kept up to date by Farsight: it is closed when the scenario passes._",
                  f"<!-- farsight-signature: {md(ki['signature'])} -->"]
        return "\n".join(lines)

    async def _open(self, ki: dict, run: dict, sc: dict) -> None:
        res = await self._gh("POST", "/issues", {"title": ki["title"][:200], "body": self._body(ki, run, sc),
                                                  "labels": [self.cfg.issues_label]})
        self.store.exec("UPDATE known_issues SET github=? WHERE id=?", (res["number"], ki["id"]))
        self.store.audit("farsight", "issue_open", {"known_issue": ki["id"], "github": res["number"]})

    async def _update(self, ki: dict, run: dict, reopened: bool) -> None:
        if reopened:
            await self._gh("PATCH", f"/issues/{ki['github']}", {"state": "open"})
        await self._gh("POST", f"/issues/{ki['github']}/comments", {"body":
            ("Failing again" if reopened else "Still failing") + f" on build `{run.get('rev') or '?'}` "
            f"(run {run['id']}, {ki['count']} failures so far): {md(run.get('error') or run['status'])}"})

    async def _supersede(self, ki: dict, run: dict) -> None:
        """The scenario now fails somewhere else often enough to get its own GitHub issue: the scenario's other
        open known issues (an earlier step that a fix got past, or the same error at a renumbered step) are
        replaced by this one. Resolve them and close their GitHub issues pointing here. If an old failure comes
        back, after_run reopens it as usual."""
        for old in self.store.q("SELECT * FROM known_issues WHERE scenario=? AND status='open' AND id<>?",
                                (ki["scenario"], ki["id"])):
            self.store.exec("UPDATE known_issues SET status='resolved', resolved_t=?, resolved_rev=? WHERE id=?",
                            (now_ms(), run.get("rev"), old["id"]))
            self.store.audit("farsight", "issue_superseded", {"known_issue": old["id"], "by": ki["id"]})
            if old["github"]:
                await self._try(old["id"], self._close_superseded(old, ki, run))

    async def _close_superseded(self, old: dict, new: dict, run: dict) -> None:
        await self._gh("POST", f"/issues/{old['github']}/comments", {"body":
            f"Superseded: on build `{run.get('rev') or '?'}` (run {run['id']}) `{run['scenario']}` no longer stops "
            f"here and now fails as tracked in #{new['github']}; closing. Reopened if this failure comes back."})
        await self._gh("PATCH", f"/issues/{old['github']}", {"state": "closed", "state_reason": "not_planned"})

    async def _close(self, ki: dict, rev: str | None, rid: int) -> None:
        await self._gh("POST", f"/issues/{ki['github']}/comments",
                       {"body": f"The scenario passes on build `{rev or '?'}` (run {rid}); closing."})
        await self._gh("PATCH", f"/issues/{ki['github']}", {"state": "closed", "state_reason": "completed"})

    async def set_status(self, actor: str, iid: int, status: str) -> dict:
        if status not in ("open", "ignored", "resolved"):
            raise ValueError("status: open, ignored or resolved")
        ki = self.get(iid)
        self.store.exec("UPDATE known_issues SET status=? WHERE id=?", (status, iid))
        self.store.audit(actor, "known_issue_status", {"id": iid, "status": status})
        return {**ki, "status": status}

    # ------------------------------------------------------------------ player feedback (read-only)
    def feedback(self, days: int = 30, limit: int = 50) -> dict:
        db = self.cfg.auth_db
        q = self.names.query
        cutoff = int(time.time()) - int(days) * 86400   # the feedback tables keep Unix seconds
        reports = q(db, "SELECT id, realm_id, character_name, created_at, category, LEFT(description, 300) AS description, "
                        "map_id, zone_id, level, class, race, core_revision, status, github_issue FROM bug_reports "
                        "WHERE created_at >= %s ORDER BY id DESC LIMIT %s", (cutoff, limit))
        crashes = q(db, "SELECT id, title, build, first_seen, last_seen, occurrences, accounts, github_issue "
                        "FROM feedback_crash_group ORDER BY last_seen DESC LIMIT %s", (limit,))
        lua = q(db, "SELECT id, kind, LEFT(message, 300) AS message, file, line, build, first_seen, last_seen, "
                    "occurrences, accounts, github_issue FROM feedback_lua_error_group "
                    "WHERE last_seen >= %s ORDER BY occurrences DESC LIMIT %s", (cutoff, limit))
        realm_keys = {r.id: k for k, r in self.cfg.realms.items()}
        for r in reports:
            r["realm"] = realm_keys.get(r.pop("realm_id"))
            r["screenshots"] = []
        if reports:
            ids = [r["id"] for r in reports]
            by = {r["id"]: r for r in reports}
            for a in q(db, "SELECT id, report_id, file_name, size, taken_at, image_url FROM bug_report_attachment "
                           "WHERE report_id IN (" + ",".join(["%s"] * len(ids)) + ") ORDER BY id", tuple(ids)):
                by[a.pop("report_id")]["screenshots"].append(a)
        for g in crashes:
            g["crashes"] = q(db, "SELECT id, file_name, crashed_at, dump_path IS NOT NULL AS has_dump FROM feedback_crash "
                                 "WHERE group_id = %s ORDER BY crashed_at DESC LIMIT 5", (g["id"],))
        return {"days": days, "bug_reports": reports, "crash_groups": crashes, "lua_error_groups": lua}

    def _feedback_file(self, path: str) -> Path:
        """A stored feedback file, only from inside the feedback files folder."""
        root = Path(self.cfg.feedback_files_dir).resolve()
        p = Path(path).resolve()
        if root not in p.parents or not p.is_file():
            raise LookupError("file not found")
        return p

    def screenshot(self, aid: int) -> Path:
        rows = self.names.query(self.cfg.auth_db, "SELECT stored_path FROM bug_report_attachment WHERE id = %s", (aid,))
        if not rows:
            raise LookupError(f"no screenshot {aid}")
        return self._feedback_file(rows[0]["stored_path"])

    def crash_log(self, cid: int, max_bytes: int = 200_000) -> dict:
        rows = self.names.query(self.cfg.auth_db, "SELECT c.id, c.group_id, c.file_name, c.crashed_at, g.title, g.build "
                                "FROM feedback_crash c JOIN feedback_crash_group g ON g.id = c.group_id WHERE c.id = %s", (cid,))
        if not rows:
            raise LookupError(f"no crash {cid}")
        path = self.names.query(self.cfg.auth_db, "SELECT log_path FROM feedback_crash WHERE id = %s", (cid,))[0]["log_path"]
        data = self._feedback_file(path).read_bytes()
        return {**rows[0], "size": len(data), "truncated": len(data) > max_bytes,
                "text": data[:max_bytes].decode("utf-8", "replace")}
