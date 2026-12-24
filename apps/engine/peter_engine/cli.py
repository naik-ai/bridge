"""peter add|place|sync|build|serve|export|postgres"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import build, export, places
from .store import Workspace

UI = Path(__file__).resolve().parents[2] / "studio" / "dist"


def main() -> None:
    ap = argparse.ArgumentParser(prog="peter")
    ap.add_argument("-w", "--workspace", default="./peter-workspace")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("add", help="add files or folders").add_argument("paths", nargs="+")
    sub.add_parser("build", help="read new files and rebuild the database")
    sub.add_parser("serve", help="open the app").add_argument("--port", type=int, default=8765)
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
    a = ap.parse_args()
    if a.cmd == "serve":
        import uvicorn

        from .api import create

        print(f"Open http://localhost:{a.port}")
        uvicorn.run(create(a.workspace, UI), host="127.0.0.1", port=a.port, log_level="warning")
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
