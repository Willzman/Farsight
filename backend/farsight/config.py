"""Loads config.toml. Secrets are read from the files it names, never stored in it."""
from __future__ import annotations

import ipaddress
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

# STABLE commands that may be enabled; each has its own argument check in commands.py.
DEFAULT_STABLE_ALLOWLIST = ["announce", "notify", "server info", "kick", "unstuck", "server restart",
                            "server restart cancel", "server shutdown cancel"]
DEFAULT_CONFIG = os.environ.get("FARSIGHT_CONFIG", str(Path.home() / "farsight" / "config.toml"))


def read_secret(path: str) -> str:
    if not path:
        return ""
    p = Path(path).expanduser()
    if not p.is_file():
        return ""
    return p.read_text(encoding="utf-8").strip()


@dataclass
class RealmConfig:
    key: str
    id: int
    name: str
    feed_url: str
    feed_token: str
    unit: str
    log_dir: str
    binary: str
    characters_db: str
    world_db: str
    ra_port: int = 0  # worldserver remote console (RA) on 127.0.0.1; 0 = no commands on this realm


@dataclass
class Config:
    bind: list[str]
    port: int
    data_dir: Path
    admin_token: str
    mysql_user: str
    mysql_password: str
    mysql_socket: str
    auth_db: str
    realms: dict[str, RealmConfig]
    auth_unit: str
    auth_log_file: str
    retention: dict = field(default_factory=dict)
    dbc_dir: str = ""
    tiles_dir: str = ""
    web_dir: str = ""
    bot_prefixes: list[str] = field(default_factory=lambda: ["RNDBOT", "AHBOT"])
    ah_stats_minutes: int = 60
    # Phase 5: commands (RA) and dev tools
    service_accounts: list[str] = field(default_factory=list)  # e.g. the RA account: never a website login
    ra_credentials_file: str = ""   # user=/password= lines of a GM account allowed on RA (Ra.MinLevel)
    stable_allowlist: list[str] = field(default_factory=list)
    command_timeout: float = 30
    devtools_realm: str = "dev"     # the only realm snapshot/restore and test characters may touch
    mysql_admin_defaults: str = ""  # mysql option file for snapshot dump/restore (write access needed)
    snapshots_dir: str = ""
    snapshot_keep_auto: int = 3
    # Phase 7: headless client (connects to the local authserver/worldserver)
    client_auth_host: str = "127.0.0.1"
    client_auth_port: int = 3724
    client_world_host: str = "127.0.0.1"
    client_gm_character: str = "Farsighteye"
    # Phase 7c: remote features. DEV test player accounts (admin/agent testing only) and the
    # mod-farsight-remote secret per realm.
    remote_dev_accounts: list[str] = field(default_factory=list)
    remote_credentials_dir: str = ""
    remote_secret_files: dict = field(default_factory=dict)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "farsight.db"


def _check_bind(addr: str) -> None:
    ip = ipaddress.ip_address(addr)
    if ip.is_unspecified:
        raise ValueError(f"refusing to bind {addr}: list localhost and the ZeroTier IP explicitly")
    if not (ip.is_loopback or ip.is_private):
        raise ValueError(f"refusing to bind public address {addr}")


def _service_accounts(raw: dict, cmd: dict) -> list[str]:
    """[accounts] service_accounts, plus the RA account's own name (from its credentials file)."""
    out = [s.upper() for s in raw.get("accounts", {}).get("service_accounts", [])]
    f = cmd.get("ra_credentials_file")
    if f and Path(f).expanduser().is_file():
        for line in Path(f).expanduser().read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("user="):
                out.append(line.split("=", 1)[1].strip().upper())
    return sorted(set(out))


def load(path: str | None = None) -> Config:
    path = path or DEFAULT_CONFIG
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    srv = raw.get("server", {})
    bind = list(srv.get("bind", ["127.0.0.1"]))
    for b in bind:
        _check_bind(b)
    my = raw.get("mysql", {})
    realms = {}
    for key, r in raw.get("realms", {}).items():
        realms[key] = RealmConfig(
            key=key,
            id=int(r["id"]),
            name=r.get("name", key),
            feed_url=r.get("feed_url", "").rstrip("/"),
            feed_token=read_secret(r.get("feed_token_file", "")),
            unit=r.get("unit", ""),
            log_dir=r.get("log_dir", ""),
            binary=r.get("binary", ""),
            characters_db=r.get("characters_db", ""),
            world_db=r.get("world_db", ""),
            ra_port=int(r.get("ra_port", 0)),
        )
    ret = {"trails_days": 7, "events_days": 30, "logs_days": 14, "alerts_days": 365,
           "audit_days": 365, "ah_stats_days": 30, "disk_warn_percent": 85}
    ret.update(raw.get("retention", {}))
    auth = raw.get("auth", {})
    cmd = raw.get("commands", {})
    dev = raw.get("devtools", {})
    token = read_secret(srv.get("admin_token_file", ""))
    if len(token) < 32:
        raise ValueError("admin token missing or shorter than 32 characters")
    return Config(
        bind=bind,
        port=int(srv.get("port", 80)),
        data_dir=Path(srv.get("data_dir", str(Path.home() / "farsight" / "var"))).expanduser(),
        admin_token=token,
        mysql_user=my.get("user", "farsight_ro"),
        mysql_password=read_secret(my.get("password_file", "")),
        mysql_socket=my.get("unix_socket", "/var/run/mysqld/mysqld.sock"),
        auth_db=my.get("auth_db", "auth"),
        realms=realms,
        auth_unit=auth.get("unit", ""),
        auth_log_file=auth.get("log_file", ""),
        retention=ret,
        dbc_dir=srv.get("dbc_dir", str(Path.home() / "skyfire" / "data" / "dbc")),
        tiles_dir=srv.get("tiles_dir", str(Path(srv.get("data_dir", str(Path.home() / "farsight" / "var"))).expanduser() / "tiles")),
        web_dir=srv.get("web_dir", str(Path.home() / "farsight" / "web")),
        bot_prefixes=list(raw.get("accounts", {}).get("bot_prefixes", ["RNDBOT", "AHBOT"])),
        ah_stats_minutes=int(raw.get("armory", {}).get("ah_stats_minutes", 60)),
        ra_credentials_file=str(Path(cmd.get("ra_credentials_file", "")).expanduser()) if cmd.get("ra_credentials_file") else "",
        stable_allowlist=list(cmd.get("stable_allowlist", DEFAULT_STABLE_ALLOWLIST)),
        service_accounts=_service_accounts(raw, cmd),
        command_timeout=float(cmd.get("timeout_seconds", 30)),
        devtools_realm=dev.get("realm", "dev"),
        mysql_admin_defaults=str(Path(dev.get("mysql_defaults_file", "")).expanduser()) if dev.get("mysql_defaults_file") else "",
        snapshots_dir=str(Path(dev.get("snapshots_dir", str(Path(srv.get("data_dir", str(Path.home() / "farsight" / "var"))).expanduser() / "snapshots"))).expanduser()),
        snapshot_keep_auto=int(dev.get("keep_auto_snapshots", 3)),
        client_auth_host=raw.get("client", {}).get("auth_host", "127.0.0.1"),
        client_auth_port=int(raw.get("client", {}).get("auth_port", 3724)),
        client_world_host=raw.get("client", {}).get("world_host", "127.0.0.1"),
        client_gm_character=raw.get("client", {}).get("gm_character", "Farsighteye"),
        remote_dev_accounts=[a.upper() for a in raw.get("remote", {}).get("dev_test_accounts", [])],
        remote_credentials_dir=str(Path(raw.get("remote", {}).get("credentials_dir", "~/farsight-secrets")).expanduser()),
        remote_secret_files={k: str(Path(v).expanduser()) for k, v in raw.get("remote", {}).get("secret_files", {}).items()},
    )
