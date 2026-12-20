"""spell_bonus_data against the 5.4.8 client's coefficients (Farsight issue #12). Read-only.

What the client has for a spell:
  - spell power: SpellEffect.dbc's per-effect bonus coefficient (since C3 the core reads it when a row is
    missing or -1);
  - attack power: Spell.dbc field 8 (Judgment 0.328, Execute 2.55, Thunder Clap 0.45). The core never loads it:
    an attack power share comes only from a row's ap_bonus / ap_dot_bonus > 0 (or a script);
  - tooltip factors: `$AP` / `$RAP` / `$SPH` multipliers in the description, aura text and
    SpellDescriptionVariables (`${$m1+0.142*$AP}`, `$damage=${($47541m1+0.514*$AP)*3.5}`), of the spell itself,
    of the spells that trigger it, that name it (`$148135m1+...*$ap*1.21`) or that it includes (`$@spelldesc`).

Core semantics (UnitCombatBonus.cpp): direct/dot 0 = no spell power, -1 (or no row) = the client's effect
coefficient; ap_bonus / ap_dot_bonus are only used when > 0. Rows copied from LoA use 0 for "use the client".

Groups:
  agree                    every value the row sets matches the client (effect coefficient, field 8 or a tooltip)
  differs                  a value the row sets is not the client's
  no_client_source         an attack power (or spell power) value the client has nowhere; `read: false` when the
                           core never reads it (no matching non-weapon damage or heal effect)
  zero_where_client_has_value  0 where the client has a coefficient (LoA's "use the client")
  class_spells_with_client_ap_but_no_row  class spells with field 8 > 0 and a damage or heal effect, no row
  split_coefficient        the client keeps the coefficient on an effect that carries no base value while the
                           effect that deals the damage or heal has 0 (Rejuvenation), and no row supplies it
"""
from __future__ import annotations

import re
import time
from collections import defaultdict

from .lookups import Lookups
from .names import CLASSES

SCHOOL_DAMAGE, HEALTH_LEECH, HEAL, HEAL_MECHANICAL, APPLY_AURA = 2, 9, 10, 75, 6
DIRECT_EFFECTS = {SCHOOL_DAMAGE, HEALTH_LEECH, HEAL, HEAL_MECHANICAL}
DIRECT_AURAS = {15, 43}          # SPELL_AURA_DAMAGE_SHIELD, _PROC_TRIGGER_DAMAGE (GetSpellBonusMultiplier)
PERIODIC_AURAS = {3, 8, 53}      # PERIODIC_DAMAGE, PERIODIC_HEAL, PERIODIC_LEECH
AURA_EFFECTS = {6, 27, 35, 65, 119, 128, 129, 143, 174}  # apply aura, persistent area aura, area auras
WEAPON_EFFECTS = {17, 31, 58, 121}
OVERRIDE_SPELL_VISUAL = 403      # aura: borrows another spell's look; the server still casts the original

AP_TOKEN = re.compile(r"\$(R?AP|r?ap)(?![A-Za-z0-9=_])")
SP_TOKEN = re.compile(r"\$(SP[A-Z]{0,2}|sp[a-z]{0,2})(?![A-Za-z0-9=_])")
SPELL_REF = re.compile(r"\$(\d+)([a-zA-Z])(\d?)")
INCLUDE = re.compile(r"\$@spell(?:desc|aura|tooltip)(\d+)")
TERM_TOKEN = re.compile(r"\$\d+[a-zA-Z]+\d*|\$<\w+>|\$[a-zA-Z]+\d*|\d*\.\d+|\d+|[*/]")
GROUPS = ("agree", "differs", "no_client_source", "zero_where_client_has_value",
          "class_spells_with_client_ap_but_no_row", "split_coefficient")


def same(a: float, b: float) -> bool:
    return abs(a - b) <= max(0.0015, 0.01 * abs(b))


def r4(v: float) -> float:
    return round(float(v), 4)


class SpellTexts:
    """Spell.dbc name, description (3), aura text (4) and SpellDescriptionVariables (7)."""

    def __init__(self, dbc_dir):
        from pathlib import Path

        from .dbc import Dbc
        d = Path(dbc_dir).expanduser()
        v = Dbc(d / "SpellDescriptionVariables.dbc")
        variables = {r[0]: v.string(r[1]) for r in v.rows()}
        s = Dbc(d / "Spell.dbc")
        self.text: dict[int, tuple[str, str, str]] = {}
        for r in s.rows():
            t = (s.string(r[3]), s.string(r[4]), variables.get(r[7], ""))
            if any(t):
                self.text[r[0]] = t

    def full(self, sid: int, depth: int = 2) -> list[tuple[int, str]]:
        """(spell the text belongs to, text): its own texts plus what `$@spelldesc<N>` includes."""
        out = [(sid, t) for t in self.text.get(sid, ()) if t]
        if depth:
            for _, t in list(out):
                for inc in INCLUDE.findall(t):
                    if int(inc) != sid:
                        out += self.full(int(inc), depth - 1)
        return out


# ---------------------------------------------------------------------------------------- tooltip formulas
def _group(text: str, i: int) -> tuple[int, int]:
    """Innermost (...) or {...} around position i: (start after the opener, end at the closer)."""
    depth, j = 0, i - 1
    while j >= 0:
        c = text[j]
        if c in ")}]":
            depth += 1
        elif c in "({[":
            if depth == 0:
                break
            depth -= 1
        j -= 1
    start = j + 1
    depth, k = 0, i
    while k < len(text):
        c = text[k]
        if c in "({[":
            depth += 1
        elif c in ")}]":
            if depth == 0:
                break
            depth -= 1
        k += 1
    return start, k


def _terms(expr: str) -> list[tuple[int, int]]:
    """Spans of the top-level + / - terms of expr."""
    out, depth, start = [], 0, 0
    for k, c in enumerate(expr):
        if c in "({[":
            depth += 1
        elif c in ")}]":
            depth -= 1
        elif c in "+-" and depth == 0 and k > start and expr[k - 1] not in "*/(":
            out.append((start, k))
            start = k + 1
    out.append((start, len(expr)))
    return out


def _product(term: str, values) -> tuple[float, list[str]]:
    """Product of the numbers in a term (`/n` divides); `$mN` / `$<id>mN` resolve to base points, other
    variables count as 1 and are listed."""
    f, div, other = 1.0, False, []
    for tok in TERM_TOKEN.findall(term):
        if tok in "*/":
            div = tok == "/"
            continue
        if AP_TOKEN.fullmatch(tok) or SP_TOKEN.fullmatch(tok):
            div = False
            continue
        if tok[0] == "$":
            m = re.fullmatch(r"\$(\d*)([mM])(\d)", tok)
            v = values(int(m.group(1)) if m.group(1) else None, int(m.group(3))) if m else None
            if v is None:
                other.append(tok)
                v = 1.0
        else:
            v = float(tok)
        if v:
            f = f / v if div else f * v
        div = False
    return f, other


def formula_factors(owner: int, text: str, values) -> list[dict]:
    """Each $AP / $RAP / $SP* token in text: its factor (the numbers multiplied with it in its term), the total
    (times the numbers the whole group is multiplied by, e.g. `*3.5`), the spells its group names (`$148135m1`)."""
    out = []
    for tok_re, power in ((AP_TOKEN, "ap"), (SP_TOKEN, "sp")):
        for m in tok_re.finditer(text):
            gs, ge = _group(text, m.start())
            grp = text[gs:ge]
            pos = m.start() - gs
            term = next(grp[a:b] for a, b in _terms(grp) if a <= pos <= b)
            factor, other = _product(term, lambda s, n: values(s or owner, n))
            refs = {int(x[0]) for x in SPELL_REF.findall(grp) if int(x[0]) != owner}
            # what the group itself is multiplied by inside the enclosing expression
            total = factor
            if gs > 0 and text[gs - 1] == "(":
                os_, oe = _group(text, gs - 1)
                outer = text[os_:oe]
                p = gs - 1 - os_
                for a, b in _terms(outer):
                    if a <= p <= b:
                        rest = outer[a:p] + outer[p + len(grp) + 2:b]
                        mult, _ = _product(rest, lambda s, n: values(s or owner, n))
                        total = factor * mult
                        if not refs:
                            refs = {int(x[0]) for x in SPELL_REF.findall(outer) if int(x[0]) != owner}
                        break
            snippet = text[max(0, gs - 2):min(len(text), ge + 1)].strip()
            out.append({"power": power, "token": m.group(0), "factor": r4(factor), "total": r4(total),
                        "refs": sorted(refs), "vars": other, "formula": snippet[:160]})
    return out


# ---------------------------------------------------------------------------------------- the check
class SpellBonusCheck:
    """Built once from the client data (SpellData from spellaudit + SpellTexts); `report(rows, scripts)` per run."""

    def __init__(self, sd, texts: SpellTexts):
        t0 = time.time()
        self.sd, self.texts = sd, texts
        fam_class = Lookups.FAMILY_CLASS
        self.class_of = {sid: fam_class.get(sd.class_opt.get(sp["class_opt"], (0,))[0])
                         for sid, sp in sd.spell.items()}
        # spells another spell's effect triggers, and the reverse
        self.parents: dict[int, set[int]] = defaultdict(set)
        self.visual_copy: dict[int, list[int]] = defaultdict(list)   # copy -> spells it overrides (aura 403)
        for sid, es in sd.effects.items():
            for e in es:
                if e["trigger"] and e["trigger"] != sid:
                    self.parents[e["trigger"]].add(sid)
                if e["aura"] == OVERRIDE_SPELL_VISUAL and e.get("misc_b"):
                    if e["misc"] not in self.visual_copy[e["misc_b"]]:
                        self.visual_copy[e["misc_b"]].append(e["misc"])
        # tooltip factors, by the spell they belong to
        self.tooltip: dict[int, list[dict]] = defaultdict(list)
        for owner, parts in texts.text.items():
            for text in parts:
                if not text or not (AP_TOKEN.search(text) or SP_TOKEN.search(text)):
                    continue
                for f in formula_factors(owner, text, self._value):
                    targets = f["refs"] or [owner]
                    for t in targets:
                        self.tooltip[t].append(dict(f, source=owner))
        self.seconds = round(time.time() - t0, 1)

    def _value(self, sid: int, n: int) -> float | None:
        """$mN of a spell: effect N's base points (or the scaled value's coefficient when it scales)."""
        for e in self.sd.effects.get(sid, []):
            if e["index"] == n - 1:
                return float(e["bp"]) if e["bp"] else None
        return None

    # -------------------------------------------------------------------- client side of one spell
    def candidates(self, sid: int, power: str) -> list[dict]:
        """Tooltip factors for a spell: its own (and what it includes), then those of the spells that trigger
        it, then those of a same-named spell of the same class. Each formula once."""
        seen, out = set(), []
        for f in self._candidates(sid, power):
            key = (f["source"], f["formula"], f["factor"], f["total"])
            if key not in seen:
                seen.add(key)
                out.append(f)
        return out

    def _candidates(self, sid: int, power: str) -> list[dict]:
        def pick(lst, via=None):
            return [dict(f, via=via) if via else f for f in lst if f["power"] == power]

        own = pick(self.tooltip.get(sid, []))
        # what its text includes ($@spelldesc<N>): the factors of the formulas about it (or about no other spell)
        # first; all of them when that is all there is (Mist Wave shows Chi Wave's tooltip)
        inc = [dict(f, source=src, via="spelldesc") for src, text in self.texts.full(sid) if src != sid
               for f in formula_factors(src, text, self._value) if f["power"] == power]
        own += [f for f in inc if not f["refs"] or sid in f["refs"]]
        if own:
            return own
        if inc:
            return inc
        out = []
        for p in sorted(self.parents.get(sid, ())):
            out += [f for f in pick(self.tooltip.get(p, []), "triggered by") if not f["refs"] or sid in f["refs"]]
        if out:
            return out
        name, cls = self.sd.spell[sid]["name"], self.class_of.get(sid)
        if cls:
            for other in self._by_name().get(name, ()):
                if other != sid and self.class_of.get(other) == cls:
                    out += [f for f in pick(self.tooltip.get(other, []), "same name") if not f["refs"]]
        return out

    def _by_name(self) -> dict[str, list[int]]:
        if not hasattr(self, "_names"):
            self._names = defaultdict(list)
            for sid in self.tooltip:
                sp = self.sd.spell.get(sid)
                if sp:
                    self._names[sp["name"]].append(sid)
        return self._names

    def effects(self, sid: int) -> dict:
        """The spell's effects by what the core does with them."""
        direct, periodic, weapon, other = [], [], [], []
        for e in sorted(self.sd.effects.get(sid, []), key=lambda e: e["index"]):
            es = self.sd.eff_scaling.get(e["id"])
            base = bool((es and es[0]) or abs(e["bp"]) > 1 or e["die"] > 1)
            d = {"effect": e["index"], "coef": r4(e["coef"]), "base": base, "target": e["target_a"]}
            if e["effect"] in DIRECT_EFFECTS or (e["effect"] in AURA_EFFECTS and e["aura"] in DIRECT_AURAS):
                direct.append(d)
            elif e["effect"] in AURA_EFFECTS and e["aura"] in PERIODIC_AURAS:
                periodic.append(d)
            elif e["effect"] in WEAPON_EFFECTS:
                weapon.append(d)
            elif e["coef"]:
                other.append(d)
        return {"direct": direct, "periodic": periodic, "weapon": weapon, "other": other}

    def physical(self, sid: int) -> bool:
        """Physical school only: spell power doesn't apply (SpellBaseDamageBonusDone is 0 for it)."""
        return self.sd.school.get(self.sd.spell[sid]["misc"], 0) == 1

    def client(self, sid: int, eff: dict) -> dict:
        out = {"physical": True} if self.physical(sid) else {}
        for kind in ("direct", "periodic"):
            if eff[kind]:
                out[kind] = sorted({x["coef"] for x in eff[kind]})
        ap = self.sd.spell[sid]["ap_coef"]
        if ap > 0:
            out["ap"] = r4(ap)
        if eff["weapon"]:
            out["weapon"] = True
        sp_split = self.split(eff)
        if sp_split:
            out["split"] = sp_split
        return out

    @staticmethod
    def split(eff: dict) -> dict:
        """{kind: {coef, on_effect, base_on}} when the first damage or heal effect of a kind has 0 and a later
        one of the same kind has the coefficient (Rejuvenation: heals tick from effect 0 with 0, 0.392 is on
        effect 2). Without a row the core takes the ticking effect's 0."""
        out = {}
        for kind in ("direct", "periodic"):
            lst = eff[kind]
            if len(lst) > 1 and lst[0]["base"] and not lst[0]["coef"]:
                has = next((x for x in lst[1:] if x["coef"]), None)
                if has:
                    out[kind] = {"coef": has["coef"], "on_effect": has["effect"], "base_on": lst[0]["effect"],
                                 "target": has["target"]}
        return out

    @staticmethod
    def _brief(f: dict) -> dict:
        d = {"factor": f["factor"], "from": f["source"], "formula": f["formula"]}
        if f["total"] != f["factor"]:
            d["total"] = f["total"]
        if f.get("via"):
            d["via"] = f["via"]
        return d

    # -------------------------------------------------------------------- one row
    def check_row(self, r: dict) -> tuple[list[str], dict]:
        sid = int(r["entry"])
        eff = self.effects(sid)
        cl = self.client(sid, eff)
        notes, groups = [], set()
        spl = {} if self.physical(sid) else self.split(eff)
        ap_tips = self.candidates(sid, "ap")
        sp_tips = None
        src = {}

        for col, kind in (("direct_bonus", "direct"), ("dot_bonus", "periodic")):
            v = float(r[col])
            if self.physical(sid) and v <= 0:
                continue     # physical: no spell power either way
            coefs = [x["coef"] for x in eff[kind]]
            client_val = max(coefs) if coefs else 0.0
            if kind in spl:
                client_val = spl[kind]["coef"]
            if v < 0:
                if kind in spl:
                    groups.add("split_coefficient")
                    notes.append(f"{col} -1: the core takes effect {spl[kind]['base_on']}'s 0, the client keeps "
                                 f"{spl[kind]['coef']} on effect {spl[kind]['on_effect']}")
                continue
            if v == 0:
                if client_val > 0:
                    groups.add("zero_where_client_has_value")
                    notes.append(f"{col} 0 = no spell power; client {client_val}")
                continue
            if not eff[kind]:
                if kind == "direct" and eff["other"] and any(same(v, x["coef"]) for x in eff["other"]):
                    src[col] = "effect"
                    continue
                sp_tips = sp_tips if sp_tips is not None else self.candidates(sid, "sp")
                hit = next((f for f in sp_tips if same(v, f["factor"]) or same(v, f["total"])), None)
                if hit:
                    src[col] = "tooltip"
                    continue
                groups.add("no_client_source")
                notes.append(f"{col} {r4(v)}: no {kind} damage or heal effect, never read")
                continue
            if any(same(v, c) for c in coefs) or (kind in spl and same(v, spl[kind]["coef"])):
                src[col] = "effect" + (f" (split: client keeps it on effect {spl[kind]['on_effect']})"
                                       if kind in spl else "")
                continue
            if client_val == 0:
                sp_tips = sp_tips if sp_tips is not None else self.candidates(sid, "sp")
                hit = next((f for f in sp_tips if same(v, f["factor"]) or same(v, f["total"])), None)
                if hit:
                    src[col] = "tooltip"
                    continue
                if sp_tips:
                    groups.add("differs")
                    notes.append(f"{col} {r4(v)}: effect coefficient 0, tooltip "
                                 f"{sorted({f['factor'] for f in sp_tips})}")
                else:
                    groups.add("no_client_source")
                    notes.append(f"{col} {r4(v)}: client coefficient 0 and no spell power factor in the tooltips")
                continue
            groups.add("differs")
            notes.append(f"{col} {r4(v)}: client {client_val}")

        ap_field = cl.get("ap", 0.0)
        readable = {"direct": bool(eff["direct"]), "periodic": bool(eff["periodic"])}
        ap_vals = {"ap_bonus": float(r["ap_bonus"]), "ap_dot_bonus": float(r["ap_dot_bonus"])}
        for col, kind in (("ap_bonus", "direct"), ("ap_dot_bonus", "periodic")):
            v = ap_vals[col]
            if v <= 0:
                continue
            unread = "" if readable[kind] else f"; never read (no {kind} non-weapon damage or heal effect)"
            if ap_field and same(v, ap_field):
                src[col] = "field 8"
            elif hit := next((f for f in ap_tips if same(v, f["factor"]) or same(v, f["total"])), None):
                src[col] = "tooltip" + (f" ({hit['via']} {hit['source']})" if hit.get("via") else
                                        f" ({hit['source']})" if hit["source"] != sid else "")
            elif ap_field or ap_tips:
                groups.add("differs")
                notes.append(f"{col} {r4(v)}: client" + (f" field 8 {ap_field}" if ap_field else "")
                             + (f" tooltip {sorted({f['factor'] for f in ap_tips})}" if ap_tips else "") + unread)
                continue
            else:
                groups.add("no_client_source")
                notes.append(f"{col} {r4(v)}: field 8 is 0 and no $AP/$RAP factor in the tooltips" + unread)
                continue
            if unread:
                notes.append(f"{col}{unread}")
        if ap_field and max(ap_vals.values()) <= 0 and (readable["direct"] or readable["periodic"]):
            groups.add("zero_where_client_has_value")
            notes.append(f"no attack power in the row (ap <= 0 is none; the core ignores field 8 {ap_field})")
        elif not ap_field and ap_tips and max(ap_vals.values()) <= 0:
            notes.append(f"no attack power in the row; tooltip {sorted({f['factor'] for f in ap_tips})[:4]}"
                         + " (a script may add it)")

        row = {k: r4(r[k]) for k in ("direct_bonus", "dot_bonus", "ap_bonus", "ap_dot_bonus")}
        if r.get("comments"):
            row["comment"] = r["comments"][:80]
        if ap_tips:
            cl["ap_tooltip"] = [self._brief(f) for f in ap_tips[:3]]
        if sp_tips:
            cl["sp_tooltip"] = [self._brief(f) for f in sp_tips[:3]]
        if src:
            cl["matched"] = src
        return sorted(groups) or ["agree"], {"row": row, "client": cl, "note": "; ".join(notes)}

    # -------------------------------------------------------------------- whole table
    def report(self, rows: list[dict], scripts: dict[int, list[str]], spell: int | None = None) -> dict:
        t0 = time.time()
        groups: dict[str, list[dict]] = {g: [] for g in GROUPS}
        have = set()
        unknown = []
        self._row_names = defaultdict(list)
        for r in rows:
            sp = self.sd.spell.get(int(r["entry"]))
            if sp:
                self._row_names[sp["name"]].append(int(r["entry"]))
        for r in rows:
            sid = int(r["entry"])
            have.add(sid)
            if sid not in self.sd.spell:
                unknown.append(sid)
                continue
            if spell and sid != spell:
                continue
            gs, body = self.check_row(r)
            if gs == ["agree"]:      # compact: where it matched is enough
                body["client"] = {k: v for k, v in body["client"].items() if k not in ("ap_tooltip", "sp_tooltip")}
            entry = self._entry(sid, scripts, body)
            for g in gs:
                groups[g].append(entry)
        # class spells with a client attack power coefficient and no row at all
        for sid, sp in sorted(self.sd.spell.items()):
            if sid in have or sp["ap_coef"] <= 0 or not self.class_of.get(sid) or (spell and sid != spell):
                continue
            eff = self.effects(sid)
            if not (eff["direct"] or eff["periodic"]):
                continue     # weapon damage (the weapon brings the attack power) or nothing to add it to
            notes = ["no attack power on the server (the core ignores field 8)"]
            if self.sd.passive(sid):
                notes.append("passive")
            named = [o for o in self._row_names.get(sp["name"], ()) if self.class_of.get(o) == self.class_of[sid]]
            if named:
                notes.append(f"same-named spell with a row: {named[:3]}")
            if sid in self.visual_copy:
                notes.append(f"aura 403 copy of {self.visual_copy[sid]} (never cast: the server casts the original)")
            groups["class_spells_with_client_ap_but_no_row"].append(
                self._entry(sid, scripts, {"row": None, "client": self.client(sid, eff), "note": "; ".join(notes)}))
        # split coefficients with no row to carry them
        for sid in sorted(self.sd.spell):
            if sid in have or not self.class_of.get(sid) or (spell and sid != spell):
                continue
            eff = self.effects(sid)
            spl = self.split(eff)
            if spl:
                groups["split_coefficient"].append(self._entry(sid, scripts, {
                    "row": None, "client": self.client(sid, eff),
                    "note": "; ".join(f"{k}: the core takes effect {v['base_on']}'s 0, the client keeps {v['coef']} on "
                                      f"effect {v['on_effect']}" + (" (no target: tooltip only?)" if not v["target"] else "")
                                      for k, v in spl.items())
                                     + ("; passive" if self.sd.passive(sid) else "")}))
        return {"rows": len(rows), "not_in_client": unknown, "counts": {g: len(v) for g, v in groups.items()},
                "groups": groups, "seconds": round(time.time() - t0, 1)}

    def _entry(self, sid: int, scripts, body: dict) -> dict:
        cls = self.class_of.get(sid)
        e = {"spell": sid, "name": self.sd.spell[sid]["name"], "class": CLASSES.get(cls) if cls else None, **body}
        if scripts.get(sid):
            e["scripts"] = scripts[sid]
        return e


def load_rows(query, world_db: str) -> tuple[list[dict], dict[int, list[str]]]:
    rows = query(world_db, "SELECT entry, direct_bonus, dot_bonus, ap_bonus, ap_dot_bonus, comments "
                           "FROM spell_bonus_data ORDER BY entry")
    scripts: dict[int, list[str]] = defaultdict(list)
    for r in query(world_db, "SELECT spell_id, ScriptName FROM spell_script_names"):
        scripts[abs(int(r["spell_id"]))].append(r["ScriptName"])
    return rows, scripts


if __name__ == "__main__":       # ad-hoc run from backend/: python -m farsight.spellbonus [world_db] [group|all] [spell]
    import json
    import os
    import sys

    import pymysql

    from .spellaudit import SpellData

    db = sys.argv[1] if len(sys.argv) > 1 else "world_dev"
    dbc = os.path.expanduser("~/skyfire/data/dbc")

    def q(world, sql, args=()):
        conn = pymysql.connect(read_default_file=os.path.expanduser("~/.my.cnf"), database=world)
        try:
            with conn.cursor(pymysql.cursors.DictCursor) as cur:
                cur.execute(sql, args)
                return list(cur.fetchall())
        finally:
            conn.close()

    chk = SpellBonusCheck(SpellData(dbc), SpellTexts(dbc))
    rep = chk.report(*load_rows(q, db), spell=int(sys.argv[3]) if len(sys.argv) > 3 else None)
    if len(sys.argv) > 2 and sys.argv[2] != "all":
        rep = {"counts": rep["counts"], sys.argv[2]: rep["groups"][sys.argv[2]]}
    json.dump(rep, sys.stdout, indent=1)
    print()
