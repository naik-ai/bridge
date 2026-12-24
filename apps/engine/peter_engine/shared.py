"""One engine for many people: checks who is asking, then hands the request to the right workspace.

Every workspace has its own folder, its own database and its own learned decisions. Nothing in one can reach another:
the address names the workspace, and it is looked up against the person's rights on every single request.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import accounts, api
from .accounts import Accounts, Denied, SignIn

COOKIE = "peter_session"
# What each request needs. The first pattern that fits decides, and anything not listed needs an admin.
RULES: list[tuple[str, str, str]] = [
    ("GET", r"/api/export/.*", "export"),
    ("GET", r"/api/.*", "viewer"),
    ("POST", r"/api/(tables/.*|sql|outputs/suggest)", "viewer"),
    ("POST", r"/api/(queries|queries/delete|decisions|decisions/.*|chat|assignments)", "reviewer"),
    ("POST", r"/api/(add/web|upload|build|places/sync)", "editor"),
]
NOT_SHARED = "On a shared server, upload the files or connect a drive, bucket, mailbox or database instead"
WORDS = {
    "/api/decisions": "answered a question",
    "/api/upload": "added files",
    "/api/add/web": "added a web page",
    "/api/build": "started a build",
    "/api/files/delete": "deleted a file",
    "/api/settings": "changed what is kept",
    "/api/places": "connected a source",
    "/api/places/sync": "read a source",
    "/api/places/forget": "disconnected a source",
    "/api/export/postgres": "sent the database to PostgreSQL",
    "/api/assignments": "assigned a question",
    "/api/chat": "asked the assistant",
}


def needed(method: str, path: str) -> str:
    for m, pattern, role in RULES:
        if m == method and re.fullmatch(pattern, path):
            return role
    return "admin"


class Entry(BaseModel):
    email: str
    password: str


class Join(BaseModel):
    token: str
    password: str = ""
    name: str = ""


class Secret(BaseModel):
    old: str
    new: str


class Invite(BaseModel):
    email: str
    role: str = "viewer"


class Change(BaseModel):
    user: str = ""
    role: str | None = None
    open: bool | None = None
    name: str = ""


def create(home: str | Path, ui: Path | None = None) -> FastAPI:
    acc, app = Accounts(home), FastAPI(title="Peter shared engine", docs_url=None, redoc_url=None, openapi_url=None)
    spaces: dict[str, FastAPI] = {}
    ok = lambda v: JSONResponse(v)

    def who(req: Request) -> dict:
        return acc.me(req.cookies.get(COOKIE))

    def signed(req: Request, token: str, body: Any) -> Response:
        r = JSONResponse(body)
        https = req.url.scheme == "https"
        r.set_cookie(COOKIE, token, max_age=accounts.SESSION, httponly=True, samesite="lax", secure=https, path="/")
        return r

    @app.middleware("http")
    async def same_site(req: Request, call_next):
        """Another website cannot act through a signed-in browser."""
        origin = req.headers.get("origin")
        if req.method not in ("GET", "HEAD") and origin and origin.split("//")[-1] != req.headers.get("host"):
            return JSONResponse({"detail": "This request came from another site"}, 403)
        r = await call_next(req)
        r.headers["x-frame-options"] = "DENY"
        r.headers["x-content-type-options"] = "nosniff"
        r.headers["referrer-policy"] = "same-origin"
        if "/api/" in req.url.path:
            r.headers["cache-control"] = "no-store"
        return r

    for kind, code in ((SignIn, 401), (Denied, 403), (ValueError, 422)):

        @app.exception_handler(kind)
        async def said(_: Request, e: Exception, code: int = code):
            return JSONResponse({"detail": str(e)}, code)

    @app.exception_handler(KeyError)
    async def missing(_: Request, e: KeyError):
        return JSONResponse({"detail": "Not found, or not open to you"}, 404)

    @app.get("/api/account")
    def account(req: Request):
        try:
            return ok(acc.overview(who(req)))
        except SignIn:
            return ok({"shared": True, "me": None, "orgs": []})

    @app.post("/api/account/sign-in")
    def sign_in(req: Request, e: Entry):
        return signed(req, acc.sign_in(e.email, e.password), {"ok": True})

    @app.post("/api/account/sign-out")
    def sign_out(req: Request):
        acc.sign_out(req.cookies.get(COOKIE) or "")
        r = JSONResponse({"ok": True})
        r.delete_cookie(COOKIE, path="/")
        return r

    @app.post("/api/account/password")
    def password(req: Request, s: Secret):
        return signed(req, acc.change_password(who(req), s.old, s.new), {"ok": True})

    @app.post("/api/account/invitation")
    def invitation(j: Join):
        i = acc.invitation(j.token)
        return ok({"organisation": i["name"], "email": i["email"], "role": i["role"], "known": bool(i["known"])})

    @app.post("/api/account/join")
    def join(req: Request, j: Join):
        return signed(req, acc.accept(j.token, j.password, j.name), {"ok": True})

    @app.get("/api/orgs/{org}/people")
    def people(req: Request, org: str):
        return ok(acc.people(who(req), org))

    @app.get("/api/orgs/{org}/history")
    def history(req: Request, org: str, offset: int = 0):
        return ok(acc.history(who(req), org, offset))

    @app.post("/api/orgs/{org}/invites")
    def invite(req: Request, org: str, i: Invite):
        return ok({"token": acc.invite(who(req), org, i.email, i.role)})

    @app.post("/api/orgs/{org}/invites/withdraw")
    def withdraw(req: Request, org: str, i: Invite):
        acc.withdraw(who(req), org, i.email)
        return ok({"ok": True})

    @app.post("/api/orgs/{org}/members")
    def member(req: Request, org: str, c: Change):
        acc.set_role(who(req), org, c.user, c.role)
        return ok({"ok": True})

    @app.post("/api/orgs/{org}/exports")
    def exports(req: Request, org: str, c: Change):
        acc.set_export(who(req), org, c.role or "")
        return ok({"ok": True})

    @app.post("/api/orgs/{org}/workspaces")
    def new_workspace(req: Request, org: str, c: Change):
        return ok({"id": acc.create_workspace(who(req), org, c.name, c.open is not False)})

    @app.post("/api/workspaces/{wid}")
    def set_workspace(req: Request, wid: str, c: Change):
        acc.set_workspace(who(req), wid, c.open, c.user or None, c.role)
        return ok({"ok": True})

    @app.post("/api/workspaces/{wid}/delete")
    def delete_workspace(req: Request, wid: str, c: Change):
        me = who(req)
        inner = spaces.get(wid)
        if inner and inner.state.job.state["running"]:
            raise HTTPException(409, "A build is running. Wait for it to finish.")
        acc.delete_workspace(me, wid, c.name)
        spaces.pop(wid, None)
        return ok({"ok": True})

    def allow(req: Request, wid: str, path: str) -> tuple[dict, str, dict]:
        me = who(req)
        role, w = acc.workspace_role(me, wid)
        need = needed(req.method, path)
        if need == "export":
            need = acc.one("SELECT export_role FROM orgs WHERE id=?", w["org"])["export_role"]
        if accounts.rank(role) < accounts.rank(need):
            raise Denied(f"Your role here is {role}. This needs {need} or above.")
        if req.method != "GET" or path.startswith("/api/export/"):
            what = WORDS.get(path) or ("exported the data" if "/export/" in path else None)
            if re.fullmatch(r"/api/decisions/\d+/\w+", path):
                what = f"{path.rsplit('/', 1)[1]} decision {path.split('/')[3]}"
            if what:
                acc.log(
                    me["email"],
                    what,
                    w["org"],
                    wid,
                    **({"format": path.rsplit("/", 1)[1]} if "/export/" in path else {}),
                )
        return me, role, w

    class Inside:
        """/w/<workspace>/api/... for people who may, answered by that workspace's own application."""

        async def __call__(self, scope, receive, send):
            from starlette.concurrency import run_in_threadpool

            req = Request(scope, receive)
            at = scope["path"].removeprefix(scope.get("root_path", ""))
            wid, _, rest = at.lstrip("/").partition("/")
            path = "/" + rest
            answer = None
            try:
                me, role, _ = await run_in_threadpool(allow, req, wid, path)
                if path == "/api/add":
                    raise Denied(NOT_SHARED)
                if path == "/api/places" and req.method == "POST":
                    body = await req.body()
                    if json.loads(body or b"{}").get("kind") == "folder":
                        raise Denied(NOT_SHARED)
                    receive = _again(body)
                if wid not in spaces:
                    spaces[wid] = api.create(acc.folder(wid), shared=True)
            except SignIn as e:
                answer = JSONResponse({"detail": str(e)}, 401)
            except Denied as e:
                answer = JSONResponse({"detail": str(e)}, 403)
            except KeyError:
                answer = JSONResponse({"detail": "Not found, or not open to you"}, 404)
            except ValueError:
                answer = JSONResponse({"detail": "The request could not be read"}, 422)
            if answer:
                return await answer(scope, receive, send)
            inner = scope | {"path": path, "raw_path": path.encode(), "root_path": "", "peter_user": me["email"]}
            await spaces[wid](inner | {"app": spaces[wid]}, receive, send)

    app.mount("/w", Inside())
    if ui and ui.is_dir():
        app.mount("/", StaticFiles(directory=ui, html=True), name="ui")
    return app


def _again(body: bytes):
    async def receive() -> dict:
        return {"type": "http.request", "body": body, "more_body": False}

    return receive
