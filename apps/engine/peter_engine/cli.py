"""peter add|place|sync|build|serve|share|organisation|export|postgres|backup|restore"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import backup, build, export, places
from .store import Workspace

UI = Path(__file__).resolve().parents[2] / "studio" / "dist"


def main() -> None:
    ap = argparse.ArgumentParser(prog="peter")
    ap.add_argument("-w", "--workspace", default="./peter-workspace")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("add", help="add files or folders").add_argument("paths", nargs="+")
    sub.add_parser("build", help="read new files and rebuild the database")
    sub.add_parser("serve", help="open the app").add_argument("--port", type=int, default=8765)
    sh = sub.add_parser("share", help="run one engine for many people, with accounts")
    sh.add_argument("home", help="folder that holds the accounts and every workspace")
    sh.add_argument("--host", default="127.0.0.1", help="put a web server with HTTPS in front before opening this up")
    sh.add_argument("--port", type=int, default=8765)
    og = sub.add_parser("organisation", help="add an organisation to a shared engine and print its owner's invitation")
    og.add_argument("home")
    og.add_argument("name")
    og.add_argument("owner", help="email address of its first owner")
    sub.add_parser("export").add_argument("format", choices=export.FORMATS)
    pl = sub.add_parser("place", help="remember a folder, database, bucket, drive or mailbox to read again and again")
    pl.add_argument("name")
    pl.add_argument("kind", choices=places.KINDS)
    pl.add_argument("setting", nargs="*", help="such as path=/data/exports or url=postgresql://me@host/sales")
    sy = sub.add_parser("sync", help="copy what is new or changed from the remembered places, then rebuild")
    sy.add_argument("names", nargs="*")
    pg = sub.add_parser("postgres", help="load into a new PostgreSQL schema")
    pg.add_argument("dsn")
    pg.add_argument("--schema", default="peter")
    bk = sub.add_parser("backup", help="copy a workspace or a shared engine's folder into one zip file")
    bk.add_argument("home")
    bk.add_argument("to")
    rs = sub.add_parser("restore", help="unpack such a copy into a new folder")
    rs.add_argument("copy")
    rs.add_argument("home")
    a = ap.parse_args()
    if a.cmd == "backup":
        print(f"{backup.save(a.home, a.to)} files copied to {a.to}")
        return
    if a.cmd == "restore":
        print(f"{backup.restore(a.copy, a.home)} files restored to {a.home}")
        return
    if a.cmd == "serve":
        import uvicorn

        from .api import create

        print(f"Open http://localhost:{a.port}")
        uvicorn.run(create(a.workspace, UI), host="127.0.0.1", port=a.port, log_level="warning")
        return
    if a.cmd == "share":
        import uvicorn

        from .shared import create as create_shared

        print(f"Open http://{a.host}:{a.port}")
        uvicorn.run(create_shared(a.home, UI), host=a.host, port=a.port, log_level="warning")
        return
    if a.cmd == "organisation":
        from .accounts import Accounts

        token = Accounts(a.home).create_org(a.name, a.owner)
        print(f"Send this to {a.owner}, valid for 7 days. Put the server's address in front:\n/#join={token}")
        return
    ws = Workspace(a.workspace)
    if a.cmd == "add":
        for p in a.paths:
            print(p, json.dumps(ws.add_path(p)))
    elif a.cmd == "build":
        print(json.dumps(build.update(ws, print), indent=2))
    elif a.cmd == "place":
        places.add(ws, a.name, a.kind, dict(s.partition("=")[::2] for s in a.setting))
        print(f"Saved. Read it with: peter sync {a.name!r}")
    elif a.cmd == "sync":
        for name in a.names or [p["name"] for p in places.listing(ws)]:
            print(name, json.dumps(places.sync(ws, name, progress=print)))
        print(json.dumps(build.update(ws, print), indent=2))
    elif a.cmd == "export":
        print(export.export(ws, a.format))
    elif a.cmd == "postgres":
        print(json.dumps(export.to_postgres(ws, a.dsn, a.schema), indent=2))


if __name__ == "__main__":
    main()
