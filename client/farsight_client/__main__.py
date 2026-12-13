"""Manual test: python -m farsight_client --creds FILE [--realm 2] [--char NAME] [--create NAME --race R --class C]
[--say TEXT] [--stay SECONDS]. FILE has user= and password= lines (never pass a password on the command line)."""
import argparse
import asyncio
import json
import sys

from . import login, WorldSession


def read_creds(path):
    d = {}
    for line in open(path, encoding="utf-8"):
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            d[k.strip()] = v.strip()
    return d["user"], d["password"]


async def run(a):
    user, pw = read_creds(a.creds)
    K, realms = await login(a.auth_host, a.auth_port, user, pw)
    del pw
    realm = next((r for r in realms if r.id == a.realm), None)
    out = {"realms": [{"id": r.id, "name": r.name, "address": r.address, "characters": r.characters} for r in realms]}
    if not realm:
        out["error"] = f"realm {a.realm} not in the realm list"
        return out
    port = int(realm.address.rsplit(":", 1)[1])
    s = WorldSession(a.world_host, port, user, K, realm.id)
    try:
        out["connect"] = await s.connect()
        if a.create:
            out["create"] = await s.create_character(a.create, a.race, a.class_id, a.gender)
        chars = await s.enum_characters()
        out["characters"] = [c.out() for c in chars]
        if a.char:
            c = next((c for c in chars if c.name.lower() == a.char.lower()), None)
            if not c:
                out["error"] = f"no character {a.char}"
                return out
            out["world"] = await s.enter_world(c)
            if a.say:
                await s.chat("say", a.say)
            await asyncio.sleep(a.stay)
            out["logout"] = await s.logout()
        out["status"] = s.status()
        out["events"] = [e.out() for e in s.events]
        out["packets"] = s.counts
    finally:
        await s.close()
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--creds", required=True)
    ap.add_argument("--auth-host", default="127.0.0.1")
    ap.add_argument("--auth-port", type=int, default=3724)
    ap.add_argument("--world-host", default="127.0.0.1")
    ap.add_argument("--realm", type=int, default=2)
    ap.add_argument("--char")
    ap.add_argument("--create")
    ap.add_argument("--race", type=int, default=1)
    ap.add_argument("--class", dest="class_id", type=int, default=1)
    ap.add_argument("--gender", type=int, default=0)
    ap.add_argument("--say")
    ap.add_argument("--stay", type=float, default=5)
    a = ap.parse_args()
    try:
        out = asyncio.run(run(a))
    except Exception as e:  # noqa: BLE001
        out = {"error": f"{type(e).__name__}: {e}"}
    print(json.dumps(out, indent=1, default=str))
    sys.exit(1 if out.get("error") else 0)


if __name__ == "__main__":
    main()
