"""Is a creature hostile to a player? FactionTemplateEntry::IsHostileTo with the client's FactionTemplate.dbc
(ID, faction, flags, our mask, friend mask, hostile mask, enemies[4], friends[4]) and ChrRaces.dbc (r[2]: the
race's faction template). Reputation (at war) is not looked at. Used by the escort step to defend the NPC."""
from __future__ import annotations

import threading
from pathlib import Path

from .dbc import Dbc


class Hostility:
    def __init__(self, dbc_dir: str):
        self.dir = Path(dbc_dir).expanduser()
        self._lock = threading.Lock()
        self.ft: dict[int, tuple] | None = None
        self.race_ft: dict[int, int] = {}
        self.fac: dict[int, tuple] = {}

    def ensure(self) -> "Hostility":
        with self._lock:
            if self.ft is None:
                self.race_ft = {r[0]: r[2] for r in Dbc(self.dir / "ChrRaces.dbc").rows()}
                self.ft = {r[0]: r for r in Dbc(self.dir / "FactionTemplate.dbc").rows()}
                self.fac = {r[0]: r for r in Dbc(self.dir / "Faction.dbc").rows()}
        return self

    def hostile(self, a_ft: int, b_ft: int) -> bool:
        """Is faction template a hostile to b (as the core's IsHostileTo)?"""
        self.ensure()
        a, b = self.ft.get(a_ft), self.ft.get(b_ft)
        if not a or not b or a[0] == b[0]:
            return False
        if b[1]:
            if b[1] in a[6:10]:
                return True
            if b[1] in a[10:14]:
                return False
        return bool(a[5] & b[3])

    def friendly(self, a_ft: int, b_ft: int) -> bool:
        """Is faction template a friendly to b (as the core's IsFriendlyTo)?"""
        self.ensure()
        a, b = self.ft.get(a_ft), self.ft.get(b_ft)
        if not a or not b:
            return False
        if a[0] == b[0]:
            return True
        if b[1]:
            if b[1] in a[6:10]:
                return False
            if b[1] in a[10:14]:
                return True
        return bool(a[4] & b[3])

    def friendly_to_all(self, creature_ft: int) -> bool:
        """Friendly to both Alliance (Human) and Horde (Orc) players: a creature no player can attack."""
        self.ensure()
        return all(self.friendly(creature_ft, self.race_ft.get(r, 0)) for r in (1, 2))

    def creature_vs_race(self, creature_ft: int, race: int) -> bool:
        self.ensure()
        p = self.race_ft.get(race, 0)
        return self.hostile(creature_ft, p) or self.hostile(p, creature_ft)

    def hated_reputation(self, creature_ft: int, race: int, cls: int) -> int:
        """The reputation faction of a creature that starts out hating this player (Hostile or worse, under -3000),
        or 0. Such an NPC attacks instead of talking: "Pretty Boy" Duncan 2545 of the Bloodsail Buccaneers.
        Faction.dbc: id, reputation index, race masks[4], class masks[4], base values[4]."""
        self.ensure()
        t = self.ft.get(creature_ft)
        f = self.fac.get(t[1]) if t else None
        if not f or f[1] == 0xFFFFFFFF or f[1] < 0:
            return 0
        for i in range(4):
            races, classes, base = f[2 + i], f[6 + i], f[10 + i]
            if (races & (1 << (race - 1)) or (not races and classes)) and (not classes or classes & (1 << (cls - 1))):
                base = base - (1 << 32) if base >= 1 << 31 else base
                return f[0] if base < -3000 else 0
        return 0
