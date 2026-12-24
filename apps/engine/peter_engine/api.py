"""Local HTTP API and UI host. Binds to this machine only."""

from __future__ import annotations

import json
import math
import shutil
import tempfile
import threading
from pathlib import Path, PurePosixPath
from typing import Any

import duckdb
from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import agent, build, export, places, query, web
from .store import Workspace, now

LOCAL = {"localhost", "127.0.0.1", "[::1]", "testserver"}


class Path_(BaseModel):
    path: str


class Page(BaseModel):
    url: str
    pages: int = 1


class Place(BaseModel):
    name: str
    kind: str = ""
    spec: dict[str, Any] = {}
    secret: str = ""  # used for one sync and not kept


class Decision(BaseModel):
    kind: str
    key: str
    value: Any
    note: str = ""


class Sql(BaseModel):
    sql: str


class Saved(BaseModel):
    name: str
    sql: str


class Wanted(BaseModel):
    columns: list[str]


class PageReq(BaseModel):
    offset: int = 0
    limit: int = 100
    sort: str | None = None
    desc: bool = False
    filters: list[dict] = []


class FileRef(BaseModel):
    id: int


class Setting(BaseModel):
    name: str
    value: int


class Assign(BaseModel):
    review: str
    who: str = ""
    note: str = ""


class Chat(BaseModel):
    messages: list[dict]


class Pg(BaseModel):
    dsn: str
    schema_name: str = "peter"


BUILDING = threading.Lock()  # a build uses every core, so workspaces that share a server take turns


class Job:
    """One build at a time; the previous database stays readable throughout."""

    def __init__(self, ws: Workspace):
        self.ws, self.lock = ws, threading.Lock()
        self.state: dict[str, Any] = {"running": False, "step": "", "error": None}

    def start(self) -> bool:
        with self.lock:
            if self.state["running"]:
                return False
            self.state = {"running": True, "step": "Starting", "error": None}
        threading.Thread(target=self._run, daemon=True).start()
        return True

    def _run(self) -> None:
        err = None
        try:
            self.state.update(step="Waiting for another build to finish")
            with BUILDING:
                build.update(self.ws, lambda s: self.state.update(step=s))
        except Exception as e:  # shown to the user
            err = f"{type(e).__name__}: {e}"
        self.state = {"running": False, "step": "", "error": err}


def clean(v: Any) -> Any:
    if isinstance(v, float) and not math.isfinite(v):
        return str(v)
    if isinstance(v, dict):
        return {k: clean(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [clean(x) for x in v]
    if v is None or isinstance(v, (str, bool, float)):
        return v
    if isinstance(v, int):
        return v if abs(v) < 2**53 else str(v)  # JavaScript would round it
    return str(v)


def create(root: str | Path, ui: Path | None = None, shared: bool = False) -> FastAPI:
    """The application for one workspace. With `shared`, the caller has already checked who is asking."""
    ws, app = Workspace(root), FastAPI(title="Peter engine")
    job = app.state.job = Job(ws)
    author = lambda req: req.scope.get("peter_user", "user")
    ok = lambda v: JSONResponse(clean(v))

    @app.middleware("http")
    async def local_only(req: Request, call_next):
        # Stops other websites from reaching this server through the browser.
        if shared:
            return await call_next(req)
        host = (req.headers.get("host") or "").rsplit(":", 1)[0]
        origin = req.headers.get("origin")
        if host not in LOCAL or (origin and origin.split("//")[-1].rsplit(":", 1)[0] not in LOCAL):
            return JSONResponse({"detail": "Local access only"}, 403)
        return await call_next(req)

    @app.exception_handler(query.NoBuild)
    async def nobuild(_: Request, e: query.NoBuild):
        return JSONResponse({"detail": str(e)}, 409)

    @app.exception_handler(KeyError)
    async def missing(_: Request, e: KeyError):
        return JSONResponse({"detail": f"Not found: {e}"}, 404)

    @app.exception_handler(ValueError)
    async def bad(_: Request, e: ValueError):
        return JSONResponse({"detail": str(e)}, 422)

    @app.exception_handler(duckdb.Error)
    async def bad_sql(_: Request, e: duckdb.Error):
        return JSONResponse({"detail": str(e)}, 422)

    @app.get("/api/account")
    def account():
        return ok({"shared": False, "me": None, "orgs": []})

    @app.get("/api/state")
    def state():
        doing = job.state  # looked at first: a build that ends after this line shows as running with its result
        b = ws.latest_build()
        pending = ws.rows("SELECT count(*) AS n FROM sources WHERE status='pending'")[0]["n"]
        stale = b and ws.rows(
            "SELECT 1 FROM decisions WHERE status IN ('active','revoked','superseded') "
            "AND max(created_at, coalesce(closed_at,'')) > ? LIMIT 1",
            b["created_at"],
        )
        return ok(
            {
                "workspace": "" if shared else str(ws.root),
                "keep_builds": ws.setting("keep_builds"),
                "job": doing,
                "summary": b and b["summary"],
                "pending": pending,
                "built_at": b and b["created_at"],
                "stale": bool(stale) or pending > 0 or bool(ws.rows("SELECT 1 FROM settings WHERE name='purge'")),
                "agent": agent.about(),
            }
        )

    @app.post("/api/add")
    def add(p: Path_):
        try:
            return ok(ws.add_path(p.path))
        except FileNotFoundError:
            raise HTTPException(404, f"No such file or folder: {p.path}") from None

    @app.post("/api/add/web")
    def add_web(p: Page):
        return ok(web.add(ws, p.url, max(1, p.pages)))

    @app.get("/api/places")
    def list_places():
        return ok(places.listing(ws))

    @app.post("/api/places")
    def add_place(p: Place):
        return ok(places.add(ws, p.name, p.kind, p.spec))

    @app.post("/api/places/sync")
    def sync_place(p: Place):
        return ok(places.sync(ws, p.name, p.secret))

    @app.post("/api/places/forget")
    def forget_place(p: Place):
        places.forget(ws, p.name)
        return ok({"ok": True})

    @app.post("/api/upload")
    def upload(files: list[UploadFile]):
        with tempfile.TemporaryDirectory(dir=ws.root / "tmp") as d:
            base = Path(d) / "upload"
            for f in files:
                rel = [
                    x
                    for x in PurePosixPath((f.filename or "file").replace("\\", "/")).parts
                    if x not in ("..", "/", ".")
                ]
                dest = base.joinpath(*rel)
                if not dest.resolve().is_relative_to(base.resolve()):
                    raise HTTPException(422, "Bad file name")
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("wb") as out:
                    shutil.copyfileobj(f.file, out)
            # Workspace.add_path skips files under the workspace, so stage outside it.
            with tempfile.TemporaryDirectory() as t:
                stage = Path(t) / "upload"
                shutil.move(base, stage)
                return ok(ws.add_path(stage))

    @app.post("/api/files/delete")
    def delete_file(f: FileRef, req: Request):
        if job.state["running"]:
            raise HTTPException(409, "A build is running. Wait for it to finish.")
        return ok({"deleted": ws.delete(f.id, author(req))})

    @app.post("/api/settings")
    def set_setting(s: Setting):
        ws.set_setting(s.name, s.value)
        return ok({"ok": True})

    @app.get("/api/assignments")
    def assignments():
        return ok(ws.rows("SELECT * FROM assignments"))

    @app.post("/api/assignments")
    def assign(a: Assign, req: Request):
        ws.assign(a.review, a.who, a.note, author(req))
        return ok({"ok": True})

    @app.post("/api/build")
    def start_build():
        return ok({"started": job.start()})

    @app.get("/api/changes")
    def changes():
        b = ws.latest_build()
        found = ws.rows("SELECT since, report FROM changes WHERE build=?", Path(b["path"]).name) if b else []
        return ok({"since": found[0]["since"]} | json.loads(found[0]["report"]) if found else None)

    @app.get("/api/graph")
    def graph():
        return ok(query.graph(ws))

    @app.post("/api/tables/{table}")
    def rows(table: str, p: PageReq):
        con = query.connect(ws)
        try:
            return ok(query.page(con, table, p.offset, p.limit, p.sort, p.desc, p.filters))
        finally:
            con.close()

    @app.get("/api/trace/{table}/{row_id}")
    def trace(table: str, row_id: str):
        con = query.connect(ws)
        try:
            return ok(query.trace(ws, con, table, row_id))
        finally:
            con.close()

    @app.get("/api/evidence/{table}/{row_id}")
    def evidence(table: str, row_id: str):
        con = query.connect(ws)
        try:
            return Response(query.evidence(ws, con, table, row_id), media_type="image/png")
        finally:
            con.close()

    @app.get("/api/org-candidates")
    def org_candidates(outcome: str = "possible", search: str = "", offset: int = 0, limit: int = 50):
        return ok(query.org_candidates(ws, outcome, search, max(offset, 0), max(limit, 1)))

    @app.get("/api/reviews")
    def reviews():
        return ok(query.reviews(ws))

    @app.get("/api/decisions")
    def decisions():
        return ok(ws.rows("SELECT * FROM decisions ORDER BY id DESC"))

    @app.post("/api/decisions")
    def decide(d: Decision, req: Request):
        return ok({"id": ws.decide(d.kind, d.key, d.value, author=author(req), note=d.note)})

    @app.post("/api/decisions/{decision_id}/{action}")
    def resolve(decision_id: int, action: str):
        ws.resolve(decision_id, action)
        return ok({"ok": True})

    @app.post("/api/sql")
    def sql(s: Sql):
        return ok(query.run_sql(ws, s.sql))

    @app.get("/api/queries")
    def queries():
        return ok(ws.rows("SELECT name, sql FROM queries ORDER BY name"))

    @app.post("/api/queries")
    def save_query(s: Saved):
        if not s.name.strip():
            raise ValueError("Give the query a name")
        with ws.db() as c:
            c.execute("INSERT OR REPLACE INTO queries VALUES(?,?,?)", (s.name.strip(), s.sql, now()))
        return ok({"ok": True})

    @app.post("/api/queries/delete")
    def delete_query(s: Saved):
        with ws.db() as c:
            c.execute("DELETE FROM queries WHERE name=?", (s.name,))
        return ok({"ok": True})

    @app.post("/api/outputs/suggest")
    def suggest(w: Wanted):
        return ok(query.suggest_output(ws, w.columns))

    @app.get("/api/export/{fmt}")
    def download(fmt: str):
        p = export.export(ws, fmt)
        return FileResponse(p, filename=p.name)

    @app.post("/api/export/postgres")
    def postgres(p: Pg):
        import psycopg

        try:
            return ok(export.to_postgres(ws, p.dsn, p.schema_name))
        except psycopg.Error as e:
            raise HTTPException(422, f"PostgreSQL: {e}") from None

    @app.post("/api/chat")
    def chat(c: Chat):
        def events():
            for e in agent.chat(ws, c.messages):
                yield json.dumps(clean(e), ensure_ascii=False) + "\n"

        return StreamingResponse(events(), media_type="application/x-ndjson")

    if ui and ui.is_dir():
        app.mount("/", StaticFiles(directory=ui, html=True), name="ui")
    return app
