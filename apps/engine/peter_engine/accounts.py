"""People, organisations, workspaces and who may do what, for one engine shared by many people.

Used by `peter share`. On one person's own computer none of this runs. Passwords are stored as scrypt hashes, and
sessions and invitations as SHA-256 of a random token, so a copy of this file lets nobody in.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import shutil
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .store import now

ROLES = ("viewer", "reviewer", "editor", "admin", "owner")  # each may do everything the ones before it may
SESSION = 7 * 86400
INVITE = 7 * 86400
TRIES, LOCKED = 5, 15 * 60  # wrong passwords before an address has to wait, and for how long
SCHEMA = """
CREATE TABLE IF NOT EXISTS orgs(id TEXT PRIMARY KEY, name TEXT NOT NULL, export_role TEXT NOT NULL DEFAULT 'editor',
  created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
  password TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS members(org TEXT NOT NULL, user TEXT NOT NULL, role TEXT NOT NULL, PRIMARY KEY(org, user));
CREATE TABLE IF NOT EXISTS workspaces(id TEXT PRIMARY KEY, org TEXT NOT NULL, name TEXT NOT NULL,
  open INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, UNIQUE(org, name));
CREATE TABLE IF NOT EXISTS grants(workspace TEXT NOT NULL, user TEXT NOT NULL, role TEXT NOT NULL,
  PRIMARY KEY(workspace, user));
CREATE TABLE IF NOT EXISTS invites(token TEXT PRIMARY KEY, org TEXT NOT NULL, email TEXT NOT NULL, role TEXT NOT NULL,
  by TEXT NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user TEXT NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS tries(email TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, at TEXT NOT NULL, org TEXT, workspace TEXT, who TEXT NOT NULL,
  what TEXT NOT NULL, detail TEXT NOT NULL);
"""


class Denied(Exception):
    """Signed in, but not allowed."""


class SignIn(Exception):
    """Not signed in."""


def rank(role: str | None) -> int:
    return ROLES.index(role) if role in ROLES else -1


def _role(role: str) -> str:
    if role not in ROLES:
        raise ValueError(f"The role must be one of: {', '.join(ROLES)}")
    return role


def _email(email: str) -> str:
    email = email.strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+", email) or len(email) > 254:
        raise ValueError("Enter an email address")
    return email


def _name(name: str) -> str:
    name = " ".join(name.split())
    if not 1 <= len(name) <= 100:
        raise ValueError("Enter a name of up to 100 characters")
    return name


def _hash(password: str, salt: bytes) -> str:
    return salt.hex() + ":" + hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=5, maxmem=2**26).hex()


def _fit(password: str) -> str:
    if len(password) < 12:
        raise ValueError("Choose a password of at least 12 characters")
    if len(password) > 1000:
        raise ValueError("The password is too long")
    return password


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


NOBODY = _hash(secrets.token_hex(), b"0" * 16)  # compared for unknown addresses, so they take as long as known ones


class Accounts:
    def __init__(self, home: str | Path):
        self.home = Path(home).resolve()
        (self.home / "workspaces").mkdir(parents=True, exist_ok=True)
        with self.db() as c:
            c.executescript(SCHEMA)
        (self.home / "accounts.sqlite").chmod(0o600)

    @contextmanager
    def db(self) -> Iterator[sqlite3.Connection]:
        c = sqlite3.connect(self.home / "accounts.sqlite", timeout=30)
        c.row_factory = sqlite3.Row
        try:
            with c:
                yield c
        finally:
            c.close()

    def rows(self, sql: str, *args: Any) -> list[dict]:
        with self.db() as c:
            return [dict(r) for r in c.execute(sql, args)]

    def one(self, sql: str, *args: Any) -> dict | None:
        found = self.rows(sql, *args)
        return found[0] if found else None

    def log(self, who: str, what: str, org: str | None = None, workspace: str | None = None, **detail: Any) -> None:
        with self.db() as c:
            c.execute(
                "INSERT INTO audit(at,org,workspace,who,what,detail) VALUES(?,?,?,?,?,?)",
                (now(), org, workspace, who, what, json.dumps(detail)),
            )

    # ---- organisations and people --------------------------------------------
    def create_org(self, name: str, owner: str) -> str:
        """A new organisation and the invitation token for its owner. Only the person running the server can do this."""
        org = secrets.token_hex(8)
        with self.db() as c:
            c.execute("INSERT INTO orgs(id,name,created_at) VALUES(?,?,?)", (org, _name(name), now()))
        self.log("server", "created the organisation", org, name=name)
        return self._invite(org, owner, "owner", "server")

    def _invite(self, org: str, email: str, role: str, by: str) -> str:
        token = secrets.token_urlsafe(32)
        email = _email(email)
        with self.db() as c:
            c.execute("DELETE FROM invites WHERE org=? AND email=?", (org, email))
            c.execute(
                "INSERT INTO invites VALUES(?,?,?,?,?,?)", (_digest(token), org, email, role, by, time.time() + INVITE)
            )
        self.log(by, "invited", org, email=email, role=role)
        return token

    def invite(self, me: dict, org: str, email: str, role: str) -> str:
        mine = self.need(me, org, "admin")
        if rank(_role(role)) > rank(mine):
            raise Denied("You cannot give a role higher than your own")
        if self.one(
            "SELECT 1 FROM members m JOIN users u ON u.id=m.user WHERE m.org=? AND u.email=?", org, _email(email)
        ):
            raise ValueError("That person is already a member")
        return self._invite(org, email, role, me["email"])

    def invitation(self, token: str) -> dict:
        i = self.one(
            "SELECT i.org, i.email, i.role, o.name, EXISTS(SELECT 1 FROM users u WHERE u.email=i.email) AS known "
            "FROM invites i JOIN orgs o ON o.id=i.org WHERE i.token=? AND i.expires>?",
            _digest(token),
            time.time(),
        )
        if not i:
            raise ValueError("This invitation has been used, withdrawn or has expired. Ask for a new one.")
        return i

    def accept(self, token: str, password: str, name: str = "") -> str:
        """Join with an invitation: with the password already in use, or a new one for a new person. Signs in."""
        i = self.invitation(token)
        if i["known"]:
            session = self.sign_in(i["email"], password)
            user = self.one("SELECT id FROM users WHERE email=?", i["email"])["id"]
        else:
            user, session = secrets.token_hex(8), None
            made = (user, i["email"], _name(name), _hash(_fit(password), secrets.token_bytes(16)), now())
        with self.db() as c:
            if not c.execute("DELETE FROM invites WHERE token=?", (_digest(token),)).rowcount:
                raise ValueError("This invitation has been used. Ask for a new one.")
            if session is None:
                c.execute("INSERT INTO users VALUES(?,?,?,?,?)", made)
            c.execute("INSERT OR REPLACE INTO members VALUES(?,?,?)", (i["org"], user, i["role"]))
        self.log(i["email"], "joined", i["org"], role=i["role"])
        return session or self._session(user)

    def set_role(self, me: dict, org: str, user: str, role: str | None) -> None:
        """Change a member's role, or remove them with None. An organisation always keeps an owner."""
        mine = self.need(me, org, "admin")
        theirs = self.role(user, org)
        if theirs is None:
            raise KeyError(user)
        if rank(theirs) > rank(mine) or (role and rank(_role(role)) > rank(mine)):
            raise Denied("You cannot change someone above your own role, or raise anyone above it")
        with self.db() as c:
            if role is None:
                c.execute("DELETE FROM members WHERE org=? AND user=?", (org, user))
                c.execute(
                    "DELETE FROM grants WHERE user=? AND workspace IN (SELECT id FROM workspaces WHERE org=?)",
                    (user, org),
                )
            else:
                c.execute("UPDATE members SET role=? WHERE org=? AND user=?", (role, org, user))
            if not c.execute("SELECT 1 FROM members WHERE org=? AND role='owner'", (org,)).fetchone():
                raise ValueError("An organisation needs an owner. Make someone else an owner first.")
        who = self.one("SELECT email FROM users WHERE id=?", user)["email"]
        self.log(me["email"], "changed a role" if role else "removed a member", org, email=who, role=role)

    def withdraw(self, me: dict, org: str, email: str) -> None:
        self.need(me, org, "admin")
        with self.db() as c:
            c.execute("DELETE FROM invites WHERE org=? AND email=?", (org, _email(email)))
        self.log(me["email"], "withdrew an invitation", org, email=email)

    def set_export(self, me: dict, org: str, role: str) -> None:
        self.need(me, org, "admin")
        with self.db() as c:
            c.execute("UPDATE orgs SET export_role=? WHERE id=?", (_role(role), org))
        self.log(me["email"], "changed who may export", org, role=role)

    # ---- signing in ----------------------------------------------------------
    def _session(self, user: str) -> str:
        token = secrets.token_urlsafe(32)
        with self.db() as c:
            c.execute("DELETE FROM sessions WHERE expires<?", (time.time(),))
            c.execute("INSERT INTO sessions VALUES(?,?,?)", (_digest(token), user, time.time() + SESSION))
        return token

    def sign_in(self, email: str, password: str) -> str:
        email = email.strip().lower()[:254]
        with self.db() as c:  # counted before checking, so guesses made at the same moment all count
            c.execute("DELETE FROM tries WHERE at<?", (time.time() - LOCKED,))
            c.execute("INSERT INTO tries VALUES(?,?)", (email, time.time()))
            n = c.execute("SELECT count(*) FROM tries WHERE email=?", (email,)).fetchone()[0]
        if n > TRIES:
            raise SignIn("Too many attempts. Wait 15 minutes and try again.")
        u = self.one("SELECT id, password FROM users WHERE email=?", email)
        kept = u["password"] if u else NOBODY
        if not hmac.compare_digest(_hash(password[:1000], bytes.fromhex(kept.split(":")[0])), kept) or not u:
            raise SignIn("The email address or password is not right")
        with self.db() as c:
            c.execute("DELETE FROM tries WHERE email=?", (email,))
        self.log(email, "signed in")
        return self._session(u["id"])

    def sign_out(self, token: str) -> None:
        with self.db() as c:
            c.execute("DELETE FROM sessions WHERE token=?", (_digest(token),))

    def change_password(self, me: dict, old: str, new: str) -> str:
        """Every other device is signed out."""
        self.sign_in(me["email"], old)
        with self.db() as c:
            c.execute("UPDATE users SET password=? WHERE id=?", (_hash(_fit(new), secrets.token_bytes(16)), me["id"]))
            c.execute("DELETE FROM sessions WHERE user=?", (me["id"],))
        self.log(me["email"], "changed their password")
        return self._session(me["id"])

    def me(self, token: str | None) -> dict:
        u = token and self.one(
            "SELECT u.id, u.email, u.name FROM sessions s JOIN users u ON u.id=s.user WHERE s.token=? AND s.expires>?",
            _digest(token),
            time.time(),
        )
        if not u:
            raise SignIn("Sign in to continue")
        return u

    # ---- who may do what -----------------------------------------------------
    def role(self, user: str, org: str) -> str | None:
        m = self.one("SELECT role FROM members WHERE org=? AND user=?", org, user)
        return m and m["role"]

    def need(self, me: dict, org: str, role: str) -> str:
        mine = self.role(me["id"], org)
        if mine is None:
            raise KeyError(org)  # the same answer as for an organisation that does not exist
        if rank(mine) < rank(role):
            raise Denied(f"Only someone who is {'an' if role[0] in 'aeo' else 'a'} {role} or above can do this")
        return mine

    def workspace_role(self, me: dict, workspace: str) -> tuple[str, dict]:
        """Admins reach every workspace of their organisation. Others need the workspace to be open, or a place in it."""
        w = self.one("SELECT * FROM workspaces WHERE id=?", workspace)
        mine = w and self.role(me["id"], w["org"])
        if not mine:
            raise KeyError(workspace)
        if rank(mine) >= rank("admin"):
            return mine, w
        g = self.one("SELECT role FROM grants WHERE workspace=? AND user=?", workspace, me["id"])
        if not g and not w["open"]:
            raise KeyError(workspace)
        return (g["role"] if g else mine), w

    def create_workspace(self, me: dict, org: str, name: str, open_: bool) -> str:
        self.need(me, org, "editor")
        wid = secrets.token_hex(8)
        try:
            with self.db() as c:
                c.execute("INSERT INTO workspaces VALUES(?,?,?,?,?)", (wid, org, _name(name), int(open_), now()))
                if not open_ and rank(self.role(me["id"], org)) < rank("admin"):
                    c.execute("INSERT INTO grants VALUES(?,?,?)", (wid, me["id"], "editor"))
        except sqlite3.IntegrityError:
            raise ValueError("There is already a workspace with that name") from None
        self.log(me["email"], "created a workspace", org, wid, name=name, open=open_)
        return wid

    def set_workspace(self, me: dict, workspace: str, open_: bool | None, user: str | None, role: str | None) -> None:
        _, w = self.workspace_role(me, workspace)
        self.need(me, w["org"], "admin")
        with self.db() as c:
            if open_ is not None:
                c.execute("UPDATE workspaces SET open=? WHERE id=?", (int(open_), workspace))
            if user:
                if self.role(user, w["org"]) is None:
                    raise KeyError(user)
                c.execute("DELETE FROM grants WHERE workspace=? AND user=?", (workspace, user))
                if role:
                    if rank(_role(role)) > rank("editor"):
                        raise ValueError("Inside one workspace a person can be a viewer, reviewer or editor")
                    c.execute("INSERT INTO grants VALUES(?,?,?)", (workspace, user, role))
        self.log(me["email"], "changed who can open a workspace", w["org"], workspace, open=open_, user=user, role=role)

    def delete_workspace(self, me: dict, workspace: str, name: str) -> None:
        _, w = self.workspace_role(me, workspace)
        self.need(me, w["org"], "admin")
        if name != w["name"]:
            raise ValueError("Type the workspace's name to delete it")
        with self.db() as c:
            c.execute("DELETE FROM workspaces WHERE id=?", (workspace,))
            c.execute("DELETE FROM grants WHERE workspace=?", (workspace,))
        shutil.rmtree(self.folder(workspace), ignore_errors=True)
        self.log(me["email"], "deleted a workspace and everything in it", w["org"], workspace, name=name)

    def folder(self, workspace: str) -> Path:
        return self.home / "workspaces" / workspace

    def overview(self, me: dict) -> dict:
        orgs = []
        for o in self.rows(
            "SELECT o.id, o.name, o.export_role, m.role FROM members m JOIN orgs o ON o.id=m.org WHERE m.user=? ORDER BY o.name",
            me["id"],
        ):
            spaces = []
            for w in self.rows("SELECT id, name, open FROM workspaces WHERE org=? ORDER BY name", o["id"]):
                try:
                    spaces.append(w | {"role": self.workspace_role(me, w["id"])[0]})
                except KeyError:
                    continue
            orgs.append(o | {"workspaces": spaces})
        return {"shared": True, "me": me, "orgs": orgs}

    def people(self, me: dict, org: str) -> dict:
        self.need(me, org, "viewer")
        members = self.rows(
            "SELECT u.id, u.email, u.name, m.role FROM members m JOIN users u ON u.id=m.user WHERE m.org=? ORDER BY u.name",
            org,
        )
        if rank(self.role(me["id"], org)) < rank("admin"):
            return {"members": members, "invites": [], "grants": []}
        return {
            "members": members,
            "invites": self.rows(
                "SELECT email, role, expires FROM invites WHERE org=? AND expires>? ORDER BY email", org, time.time()
            ),
            "grants": self.rows("SELECT g.* FROM grants g JOIN workspaces w ON w.id=g.workspace WHERE w.org=?", org),
        }

    def history(self, me: dict, org: str, offset: int = 0, limit: int = 100) -> list[dict]:
        self.need(me, org, "admin")
        return self.rows(
            "SELECT a.at, a.who, a.what, a.detail, w.name AS workspace FROM audit a LEFT JOIN workspaces w ON "
            "w.id=a.workspace WHERE a.org=? ORDER BY a.id DESC LIMIT ? OFFSET ?",
            org,
            min(max(limit, 1), 500),
            max(offset, 0),
        )
