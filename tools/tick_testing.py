"""Tick TESTING.md checkboxes that Farsight's tests have covered.

A checkbox line names its scenarios like this:

    - [ ] Restoring a saved character brings it back as saved (farsight: charsave-roundtrip)

For each section whose heading names a PR ("## ... PR #644, PR open"), this asks the server for that
PR's latest scenario results (`farsight test pr 644`) and ticks a line when every scenario it names
passed on a build that contains the PR, adding which run and build. Lines with a failing scenario are
listed, not ticked; lines without a marker are left for the owner.

    python tools/tick_testing.py --testing "C:/Claude - WoW/skyfire_port_plan/TESTING.md" [--pr 644] [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys

HEAD_RX = re.compile(r"^## .*\bPR #(\d+)\b")
MARK_RX = re.compile(r"\(farsight: ([a-z0-9_, -]+)\)")


def pr_report(ssh: str, number: int) -> dict:
    p = subprocess.run(["ssh", ssh, f"~/farsight/venv/bin/farsight test pr {number}"], capture_output=True,
                       text=True, timeout=60)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip() or p.stdout.strip())
    return json.loads(p.stdout)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--testing", required=True)
    ap.add_argument("--ssh", default="william@192.168.1.205")
    ap.add_argument("--pr", type=int, action="append", help="only these PR sections (repeatable)")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    lines = open(a.testing, encoding="utf-8").read().split("\n")
    pr, reports, out = None, {}, {"ticked": [], "failing": [], "not_run": []}
    for i, line in enumerate(lines):
        m = HEAD_RX.match(line)
        if m:
            pr = int(m.group(1))
            continue
        if line.startswith("## "):
            pr = None
        if pr is None or (a.pr and pr not in a.pr) or not line.lstrip().startswith("- [ ]"):
            continue
        mk = MARK_RX.search(line)
        if not mk:
            continue
        if pr not in reports:
            reports[pr] = {r["scenario"]: r for r in pr_report(a.ssh, pr)["scenarios"]}
        names = [n.strip() for n in mk.group(1).split(",") if n.strip()]
        res = [reports[pr].get(n, {"scenario": n, "status": "not_a_pr_scenario"}) for n in names]
        entry = {"pr": pr, "line": i + 1, "scenarios": {r["scenario"]: r["status"] for r in res}}
        if all(r["status"] == "pass" for r in res):
            runs = ", ".join(f"{r['scenario']} run {r['run']}" for r in res)
            revs = sorted({(r.get("rev") or "?")[:10] for r in res})
            lines[i] = line.replace("- [ ]", "- [x]", 1) + f" (Farsight: passed, {runs} on {', '.join(revs)})"
            out["ticked"].append(entry)
        elif any(r["status"] in ("fail", "error") for r in res):
            entry["errors"] = {r["scenario"]: r.get("error") for r in res if r["status"] in ("fail", "error")}
            out["failing"].append(entry)
        else:
            out["not_run"].append(entry)
    if out["ticked"] and not a.dry_run:
        open(a.testing, "w", encoding="utf-8", newline="\n").write("\n".join(lines))
    json.dump(out, sys.stdout)
    print()


if __name__ == "__main__":
    main()
