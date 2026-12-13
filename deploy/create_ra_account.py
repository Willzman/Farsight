#!/usr/bin/env python3
"""Create Farsight's own GM account for the remote console (RA) and its credentials file.

    python3 deploy/create_ra_account.py [--name FARSIGHT] [--email farsight@farsight.home.arpa] [--admin-cnf ~/skyfire/ra-claude.cnf]
                                        [--out ~/farsight-secrets/ra.cnf] [--port 3444]

- Generates a random password here and writes it only to --out (chmod 600). It is never printed,
  never put on a command line (so it isn't in `ps`), and the worldserver's RA "Received command"
  lines are info level, below the realms' Logger.root level (errors only), so they reach no log file.
- Logs in to RA with an existing admin account (--admin-cnf, user=/password= lines) to run
  `account create` and `account set gmlevel <name> 3 -1`. RA requires the level on all realms (-1)
  and at least Ra.MinLevel (3).
- Then logs in as the new account and runs `server info` to prove it works.
Point Farsight at it with `[commands] ra_credentials_file = "<--out>"` and restart the backend.
"""
import argparse
import os
import secrets
import socket
import string
import sys
from pathlib import Path

PROMPT = b"TC> "
ALPHABET = string.ascii_letters + string.digits  # account passwords: at most 16 characters in SkyFire


def read_cnf(path: Path) -> dict:
    out = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def ra(port: int, user: str, password: str, commands: list[str]) -> list[str]:
    with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
        s.settimeout(60)
        buf = bytearray()

        def until(*tokens):
            nonlocal buf
            while True:
                for t in tokens:
                    i = buf.find(t)
                    if i >= 0:
                        out, buf = bytes(buf[:i]), buf[i + len(t):]
                        return out.decode(errors="replace"), t
                data = s.recv(65536)
                if not data:
                    raise SystemExit("RA closed the connection")
                buf += data

        until(b"Username: ")
        s.sendall(user.encode() + b"\r\n")
        until(b"Password: ")
        s.sendall(password.encode() + b"\r\n")
        _, tok = until(PROMPT, b"Authentication failed")
        if tok != PROMPT:
            raise SystemExit(f"RA login failed for {user}")
        outs = []
        for c in commands:
            s.sendall(c.encode() + b"\r\n")
            outs.append(until(PROMPT)[0].replace("\r\n", "\n").strip())
        s.sendall(b"quit\r\n")
        return outs


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--name", default="FARSIGHT")
    ap.add_argument("--admin-cnf", default="~/skyfire/ra-claude.cnf")
    ap.add_argument("--out", default="~/farsight-secrets/ra.cnf")
    ap.add_argument("--port", type=int, default=3444)
    ap.add_argument("--email", default="farsight@farsight.home.arpa", help="this fork's account create needs one")
    ap.add_argument("--player", action="store_true",
                    help="a normal player test account (gmlevel 0, for testing remote features on DEV); "
                         "the login is checked with the headless client instead of RA")
    a = ap.parse_args()
    name = a.name.upper()
    if not name.isalnum() or len(name) > 16:
        raise SystemExit("account name: letters and digits, up to 16")
    out = Path(a.out).expanduser()
    if out.exists():
        raise SystemExit(f"{out} exists; remove it first if you mean to replace the account's password")
    admin = read_cnf(Path(a.admin_cnf).expanduser())
    password = "".join(secrets.choice(ALPHABET) for _ in range(16))
    res = ra(a.port, admin["user"], admin["password"], [f"account create {a.email} {name} {password}"])
    print(f"account create {name}: {res[0].replace(password, '***')}")
    if "created" not in res[0].lower():
        raise SystemExit("account not created; nothing written")
    if not a.player:
        res = ra(a.port, admin["user"], admin["password"], [f"account set gmlevel {name} 3 -1"])
        print(f"account set gmlevel {name} 3 -1: {res[0]}")
    out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    what = "DEV test player account" if a.player else "Farsight's GM account for RA"
    with os.fdopen(fd, "w") as f:
        f.write(f"# {what} (created by deploy/create_ra_account.py)\nuser={name}\npassword={password}\n")
    if a.player:
        import asyncio
        from farsight_client import login
        _k, realms = asyncio.run(login("127.0.0.1", 3724, name, password))
        print(f"login as {name} works: {len(realms)} realms listed")
        print(f"credentials written to {out} (mode 600)")
        return
    res = ra(a.port, name, password, ["server info"])
    first = res[0].splitlines()[2] if len(res[0].splitlines()) > 2 else res[0][:80]
    print(f"login as {name} works: {first}")
    print(f"credentials written to {out} (mode 600)")


if __name__ == "__main__":
    sys.exit(main())
