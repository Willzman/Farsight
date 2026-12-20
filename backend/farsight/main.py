"""farsight-backend: runs the feed consumers, watchers and the HTTP API in one process."""
from __future__ import annotations

import argparse
import asyncio
import logging
import socket
from pathlib import Path

import uvicorn

from . import config as config_mod
from .alerts import Alerts
from .auth import Sessions
from .dbc import GameData
from .api import create_app
from .commands import Commands
from .clientdata import ClientData, DataChecks
from .headless import HeadlessClients
from .charsaves import CharSaves
from .spellaudit import SpellAudit
from .questgen import QuestGen
from .gaps import Gaps
from .botquest import BotQuests
from .questaudit import PhaseAudit, QuestAudit
from .devtools import DevTools
from .why import Why
from .phasewhy import PhaseWhy
from .runner import Runner
from .issues import Issues
from .combat import Combat
from .armory import Armory
from .appearance import Appearance
from .lookups import Lookups
from .feed import RealmFeed
from .logs import LogTailer
from .names import Names
from .store import Store
from .waiter import WaitHub
from .watch import Watcher

log = logging.getLogger("farsight")
IP_FREEBIND = getattr(socket, "IP_FREEBIND", 15)


class Farsight:
    def __init__(self, cfg: config_mod.Config):
        self.cfg = cfg
        self.store = Store(cfg.db_path)
        self.names = Names(cfg)
        self.hub = WaitHub()
        self.alerts = Alerts(self.store)
        self.feeds = {k: RealmFeed(r, self.store, self.names, self.hub, self.alerts) for k, r in cfg.realms.items()}
        self.watcher = Watcher(cfg, self.store, self.alerts, self.feeds)
        self.sessions = Sessions(cfg.admin_token)
        self.game = GameData(cfg.dbc_dir)
        for f in self.feeds.values():
            f.game = self.game
        self.lookups = Lookups(cfg.dbc_dir, str(Path(cfg.tiles_dir).parent / "icons"))
        self.armory = Armory(cfg, self.names, self.lookups, self.game)
        self.appearance = Appearance(cfg, self.names.query)
        self.commands = Commands(cfg, self.store)
        self.why = Why(cfg, self.names, self.lookups)
        self.phasewhy = PhaseWhy(cfg, self.why, self.lookups)
        self.devtools = DevTools(cfg, self.store, self.commands, self.armory)
        self.clientdata = ClientData(cfg.dbc_dir)
        self.datachecks = DataChecks(cfg, self.names, self.store, self.game, self.clientdata)
        self.headless = HeadlessClients(cfg, self.store, self.names)
        self.headless.clientdata = self.clientdata
        self.headless.commands = self.commands     # DEV: stop combat / kick when a test character's logout is refused
        self.charsaves = CharSaves(self)
        self.headless.charsaves = self.charsaves   # frees a slot when the test accounts are full
        self.audit = SpellAudit(self)
        self.datachecks.spell_data = lambda: self.audit.data    # one copy of the client spell data
        self.questgen = QuestGen(self)
        self.questaudit = QuestAudit(self)
        self.phaseaudit = PhaseAudit(self.questaudit)
        self.gaps = Gaps(self)
        self.botquests = BotQuests(self)
        self.runner = Runner(self)
        from .nightly import Nightly
        self.nightly = Nightly(self)
        self.issues = Issues(cfg, self.store, self.names)
        self.combat = Combat(cfg, self.store, self.names, self.lookups, self.feeds)
        self.runner.issues, self.runner.combat = self.issues, self.combat
        files = []
        for k, r in cfg.realms.items():
            if r.log_dir:
                files += [(k, "Server", f"{r.log_dir}/Server.log"), (k, "DBErrors", f"{r.log_dir}/DBErrors.log")]
        if cfg.auth_log_file:
            files.append(("auth", "Auth", cfg.auth_log_file))
        self.tailer = LogTailer(self.store, files)


async def ah_sampler(fs: "Farsight") -> None:
    """Loads the Armory lookups in the background, then samples Auction House prices per realm."""
    import time
    await asyncio.to_thread(fs.lookups.ensure)
    every = max(5, fs.cfg.ah_stats_minutes) * 60
    last_vals: dict[str, dict] = {}
    while True:
        for key in fs.cfg.realms:
            if time.time() - (fs.store.get_meta(f"ah_sample_{key}", 0) or 0) < every - 30:
                continue  # sampled recently (e.g. before a restart)
            try:
                rows = await asyncio.to_thread(fs.armory.ah_stats_now, key)
                prev = last_vals.setdefault(key, fs.store.ah_last_values(key))
                # a row only where something changed since the last sample of that item/house
                changed = [r for r in rows if prev.get((r[0], r[1])) != r[2:]]
                for r in rows:
                    prev[(r[0], r[1])] = r[2:]
                if changed:
                    fs.store.add_ah_stats(key, changed)
                fs.store.set_meta(f"ah_sample_{key}", time.time())
            except Exception as e:  # noqa: BLE001
                log.warning("AH stats for %s failed: %s", key, e)
        await asyncio.sleep(60)


def make_sockets(binds: list[str], port: int) -> list[socket.socket]:
    socks = []
    for addr in binds:
        fam = socket.AF_INET6 if ":" in addr else socket.AF_INET
        s = socket.socket(fam, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if fam == socket.AF_INET:
            # lets us bind the ZeroTier IP even if zerotier-one brings the interface up after us
            s.setsockopt(socket.IPPROTO_IP, IP_FREEBIND, 1)
        s.bind((addr, port))
        s.listen(128)
        s.setblocking(False)
        socks.append(s)
    return socks


async def amain(cfg: config_mod.Config) -> None:
    fs = Farsight(cfg)
    app = create_app(fs)
    tasks = [asyncio.create_task(f.run(), name=f"feed-{k}") for k, f in fs.feeds.items()]
    tasks += [asyncio.create_task(c) for c in fs.watcher.tasks()]
    tasks.append(asyncio.create_task(fs.tailer.run(), name="logs"))
    tasks.append(asyncio.create_task(ah_sampler(fs), name="ah-stats"))
    tasks.append(asyncio.create_task(fs.runner.scheduler(), name="sweeps"))
    tasks.append(asyncio.create_task(fs.runner.build_watch(), name="build-checks"))
    tasks.append(asyncio.create_task(fs.runner.resume_interrupted(), name="sweep-resume"))
    tasks.append(asyncio.create_task(fs.questgen.resume_job(), name="questgen-resume"))
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False, lifespan="off",
                                           proxy_headers=False, server_header=False, timeout_keep_alive=30))
    log.info("listening on %s port %d", ", ".join(cfg.bind), cfg.port)
    try:
        await server.serve(sockets=make_sockets(cfg.bind, cfg.port))
    finally:
        await fs.headless.shutdown()
        for t in tasks:
            t.cancel()


def dump_sql(config_path: str, dest: str) -> None:
    """Consistent SQL dump (restore: zcat FILE | sqlite3 farsight.db). Reads only; safe while running."""
    import gzip
    import os
    import sqlite3
    import tomllib
    with open(config_path, "rb") as f:
        data_dir = tomllib.load(f).get("server", {}).get("data_dir", "~/farsight/var")
    src = os.path.join(os.path.expanduser(data_dir), "farsight.db")
    con = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    tmp = dest + ".part"
    with gzip.open(tmp, "wt", encoding="utf-8") as out:
        con.execute("BEGIN")
        for line in con.iterdump():
            out.write(line + "\n")
        con.execute("COMMIT")
    con.close()
    os.replace(tmp, dest)


def main() -> None:
    ap = argparse.ArgumentParser(prog="farsight-backend")
    ap.add_argument("--config", default=None)
    ap.add_argument("--dump-sql", metavar="FILE.sql.gz",
                    help="write a gzipped SQL dump of Farsight's database (for backup.sh) and exit")
    args = ap.parse_args()
    if args.dump_sql:
        dump_sql(config_mod.DEFAULT_CONFIG if args.config is None else args.config, args.dump_sql)
        return
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    cfg = config_mod.load(args.config)
    asyncio.run(amain(cfg))


if __name__ == "__main__":
    main()
