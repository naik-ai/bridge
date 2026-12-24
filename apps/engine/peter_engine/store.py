"""Workspace: immutable raw files, parsed grids and an append-only decision log.

A build is a pure function of (raw files, active decisions), so revoking a decision and
rebuilding is a complete rollback.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import re
import shutil
import sqlite3
import tarfile
import zipfile
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources(
  id INTEGER PRIMARY KEY, path TEXT NOT NULL, sha TEXT, size INTEGER, ext TEXT,
  status TEXT NOT NULL, reason TEXT, added_at TEXT NOT NULL, UNIQUE(path, sha));
CREATE TABLE IF NOT EXISTS grids(
  id TEXT PRIMARY KEY, sha TEXT NOT NULL, idx INTEGER NOT NULL, sheet TEXT, kind TEXT,
  parent TEXT, nrows INTEGER, ncols INTEGER, meta TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS decisions(
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
  status TEXT NOT NULL, author TEXT NOT NULL, note TEXT, created_at TEXT NOT NULL, closed_at TEXT);
CREATE TABLE IF NOT EXISTS profiles(part TEXT PRIMARY KEY, sig TEXT NOT NULL, counts TEXT NOT NULL, stats TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pages(
  source INTEGER PRIMARY KEY, url TEXT NOT NULL, fetched_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS origins(source INTEGER PRIMARY KEY, origin TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS origins_at ON origins(origin);
CREATE TABLE IF NOT EXISTS places(
  name TEXT PRIMARY KEY, kind TEXT NOT NULL, spec TEXT NOT NULL, added_at TEXT NOT NULL,
  synced_at TEXT, report TEXT, stamps TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS reads(source INTEGER PRIMARY KEY, recipe TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS members(archive TEXT NOT NULL, source INTEGER NOT NULL, PRIMARY KEY(archive, source));
CREATE TABLE IF NOT EXISTS queries(name TEXT PRIMARY KEY, sql TEXT NOT NULL, saved_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS changes(build TEXT PRIMARY KEY, since TEXT NOT NULL, report TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS assignments(
  review TEXT PRIMARY KEY, who TEXT NOT NULL, note TEXT NOT NULL, by TEXT NOT NULL, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings(name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS builds(
  id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, file TEXT NOT NULL, summary TEXT NOT NULL);
"""
DECISION_KINDS = {
    "map_column",
    "merge_families",
    "date_order",
    "org_match",
    "org_split",
    "org_policy",
    "same_role",
    "overlap",
    "output",
    "by_period",
    "extract",
}
MAX_ARCHIVE_DEPTH = 4
MAX_ARCHIVE_BYTES = 20 * 1024**3
MAX_ARCHIVE_RATIO = 200
MAIL = ("eml", "msg", "mbox")
OPENED = ("gz", "tgz", "tar", "zip", *MAIL)
SETTINGS = {"keep_builds": 10}
SKIP_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini"}


def junk(path: PurePosixPath) -> bool:
    """Bookkeeping left by a computer's own file browser. ._name holds only macOS icons and tags for the file name."""
    return path.name in SKIP_NAMES or path.name.startswith("._") or "__MACOSX" in path.parts


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _glob(s: str) -> str:
    return "".join(f"[{c}]" if c in "*?[" else c for c in s)


def _output(name: str, spec: Any) -> tuple[str, dict]:
    from .semantics import slug

    try:
        names = [slug(c) for c in spec["columns"]]
        sources = {str(t): {slug(c): str(v) for c, v in m.items() if v} for t, m in dict(spec["sources"]).items()}
    except (KeyError, TypeError, AttributeError) as e:
        raise ValueError("An output needs a list of columns and the sources for them") from e
    if not name.strip() or not names or not sources:
        raise ValueError("An output needs a name, at least one column and at least one source table")
    if len(set(names)) != len(names):
        raise ValueError("Two output columns have the same name")
    return slug(name), {"columns": names, "sources": sources}


def readable(name: str) -> str:
    """Names of files are bytes, and old ones are not always UTF-8. Those bytes are then read as Western European."""
    return re.sub("[\udc80-\udcff]", lambda m: bytes([ord(m[0]) - 0xDC00]).decode("cp1252", "replace"), name)


class Workspace:
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        for d in ("raw", "grids", "builds", "exports", "tmp"):
            (self.root / d).mkdir(parents=True, exist_ok=True)
        with self.db() as c:
            c.executescript(SCHEMA)

    @contextmanager
    def db(self) -> Iterator[sqlite3.Connection]:
        c = sqlite3.connect(self.root / "catalog.sqlite", timeout=30)
        c.row_factory = sqlite3.Row
        try:
            with c:
                yield c
        finally:
            c.close()

    def rows(self, sql: str, *args: Any) -> list[dict]:
        with self.db() as c:
            return [dict(r) for r in c.execute(sql, args)]

    # ---- files -------------------------------------------------------------
    def blob(self, sha: str) -> Path:
        return self.root / "raw" / sha[:2] / sha

    def add_path(self, path: str | Path) -> dict[str, int]:
        """Register a file or folder. Every file gets a row, including ones we cannot read."""
        path = Path(path).expanduser().resolve()
        if not path.exists():
            raise FileNotFoundError(path)
        counts = {"new": 0, "duplicate": 0, "already_known": 0, "failed": 0, "updated": 0}
        files = [path] if path.is_file() else sorted(p for p in path.rglob("*") if p.is_file())
        for f in files:
            if junk(PurePosixPath(f.name)) or f.is_relative_to(self.root):
                continue
            name = f.name if path.is_file() else f"{path.name}/{f.relative_to(path).as_posix()}"
            self.put(f, name, str(f), counts)
        return counts

    def put(self, f: Path, name: str, origin: str, counts: dict[str, int]) -> int | None:
        """Add a file that came from a known place. A newer version of the same place takes over from the older one,
        which stays on disk with its history. Returns the id of the file's own entry."""
        name, origin = readable(name), readable(origin)
        touched: list[tuple[str, str | None]] = []
        self._touched = touched
        self._add(f, name, counts, 0)
        with self.db() as c:
            own = None
            live = set()
            for path, sha in touched:
                row = c.execute("SELECT id, status FROM sources WHERE path=? AND sha IS ?", (path, sha)).fetchone()
                own = own or row["id"]
                live.add(row["id"])
                c.execute("INSERT OR REPLACE INTO origins VALUES(?,?)", (row["id"], origin + path[len(name) :]))
                if row["status"] == "replaced":  # an earlier version is back
                    c.execute("UPDATE sources SET status='pending', reason=NULL WHERE id=?", (row["id"],))
            old = c.execute(
                "SELECT s.id, s.sha FROM origins o JOIN sources s ON s.id=o.source "
                "WHERE (o.origin=? OR substr(o.origin, 1, ?)=?) AND s.status NOT IN ('replaced','deleted')",
                (origin, len(origin) + 1, origin + "!"),
            ).fetchall()
            for r in old:
                if r["id"] in live:
                    continue
                c.execute(
                    "UPDATE sources SET status='replaced', reason=? WHERE id=?",
                    (f"A newer version was added on {now()[:10]}", r["id"]),
                )
                counts["updated"] = counts.get("updated", 0) + 1
                # A copy that was set aside because of this file now stands for itself.
                c.execute(
                    "UPDATE sources SET status='pending', reason=NULL WHERE id=(SELECT id FROM sources WHERE sha=? "
                    "AND status='duplicate' AND NOT EXISTS (SELECT 1 FROM sources WHERE sha=? "
                    "AND status NOT IN ('duplicate','replaced','deleted')) ORDER BY id LIMIT 1)",
                    (r["sha"], r["sha"]),
                )
        return own

    def add_page(self, url: str, data: bytes, ext: str) -> dict[str, int]:
        """Store a snapshot of a web address. A newer snapshot replaces the older one, which stays on disk."""
        u = urlsplit(url)
        path = unquote(u.path).strip("/") or "index"
        name = f"web/{u.netloc}/{path}" + (f"?{u.query}" if u.query else "")
        if not name.lower().endswith(f".{ext}"):
            name += f".{ext}"
        counts = {"new": 0, "duplicate": 0, "already_known": 0, "failed": 0}
        tmp = self.root / "tmp" / hashlib.sha256(url.encode()).hexdigest()
        try:
            tmp.write_bytes(data)
            own = self.put(tmp, name, url, counts)
        finally:
            tmp.unlink(missing_ok=True)
        with self.db() as c:
            c.execute("INSERT OR REPLACE INTO pages VALUES(?,?,?)", (own, url, now()))
        return counts

    def page_html(self, page: str) -> tuple[str, str]:
        """(html, address) of a saved page, by web address or file path."""
        from .readers import detect_encoding

        r = self.rows(
            "SELECT s.sha, coalesce(p.url, s.path) AS label FROM sources s LEFT JOIN pages p ON p.source=s.id "
            "WHERE (p.url=? OR s.path=?) AND s.ext IN ('html','htm') AND s.status NOT IN ('replaced','deleted') ORDER BY s.id DESC LIMIT 1",
            page,
            page,
        )
        if not r:
            raise KeyError(page)
        f = self.blob(r[0]["sha"])
        return f.read_text(encoding=detect_encoding(f), errors="replace"), r[0]["label"]

    def _record(self, path: str, sha: str | None, size: int, ext: str, status: str, reason: str | None) -> None:
        with self.db() as c:
            c.execute(
                "INSERT INTO sources(path,sha,size,ext,status,reason,added_at) VALUES(?,?,?,?,?,?,?)",
                (path, sha, size, ext, status, reason, now()),
            )

    def _add(self, f: Path, name: str, counts: dict[str, int], depth: int) -> None:
        ext = PurePosixPath(name).suffix.lower().lstrip(".")
        try:
            sha, size = sha256(f), f.stat().st_size
        except OSError as e:
            self._record(name, None, 0, ext, "failed", f"Could not read file: {e}")
            counts["failed"] += 1
            return
        self._touched.append((name, sha))
        with self.db() as c:  # a file that was deleted and is added again starts afresh
            c.execute("DELETE FROM sources WHERE path=? AND sha=? AND status='deleted'", (name, sha))
        if self.rows("SELECT 1 FROM sources WHERE path=? AND sha=?", name, sha):
            counts["already_known"] += 1
            if ext in OPENED:  # what is inside is known too
                self._touched += [
                    (r["path"], r["sha"])
                    for r in self.rows(
                        "SELECT s.path, s.sha FROM members m JOIN sources s ON s.id=m.source WHERE m.archive=?", sha
                    )
                    if r["path"].startswith(name + "!")
                ]
            return
        twin = self.rows(
            "SELECT path FROM sources WHERE sha=? AND status NOT IN ('duplicate','replaced','deleted') LIMIT 1", sha
        )
        dest = self.blob(sha)
        if not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(".part")
            shutil.copyfile(f, tmp)
            tmp.replace(dest)
        if twin:
            self._record(name, sha, size, ext, "duplicate", f"Identical to {twin[0]['path']}")
            counts["duplicate"] += 1
            return
        if ext in OPENED:
            self._record(name, sha, size, ext, "archive", None)
            at = len(self._touched)
            open_ = self._unzip if ext == "zip" else self._unpost if ext in MAIL else self._untar
            open_(dest, name, counts, depth + 1)
            with self.db() as c:
                for path, inner in self._touched[at:]:
                    c.execute(
                        "INSERT OR IGNORE INTO members SELECT ?, id FROM sources WHERE path=? AND sha IS ?",
                        (sha, path, inner),
                    )
            return
        self._record(name, sha, size, ext, "pending", None)
        counts["new"] += 1

    def _unzip(self, f: Path, name: str, counts: dict[str, int], depth: int) -> None:
        def fail(reason: str, member: str = "") -> None:
            counts["failed"] += 1
            self._record(f"{name}!{member}" if member else f"{name}!", None, 0, "", "failed", reason)

        if depth > MAX_ARCHIVE_DEPTH:
            return fail(f"Archive nested deeper than {MAX_ARCHIVE_DEPTH} levels")
        try:
            with zipfile.ZipFile(f) as z:
                infos = [i for i in z.infolist() if not i.is_dir()]
                total = sum(i.file_size for i in infos)
                if total > MAX_ARCHIVE_BYTES or total > max(f.stat().st_size, 1) * MAX_ARCHIVE_RATIO + 10**8:
                    return fail("Archive expands to a suspicious size; not extracted")
                for i in infos:
                    if junk(PurePosixPath(i.filename)):
                        continue
                    tmp = self.root / "tmp" / hashlib.sha256(f"{name}!{i.filename}".encode()).hexdigest()
                    try:
                        # Member names are only ever used as labels, never as paths on disk.
                        with z.open(i) as src, tmp.open("wb") as out:
                            shutil.copyfileobj(src, out)
                        self._add(tmp, f"{name}!{i.filename}", counts, depth)
                    except (RuntimeError, zipfile.BadZipFile, NotImplementedError, OSError) as e:
                        fail(f"Could not extract: {e}", i.filename)
                    finally:
                        tmp.unlink(missing_ok=True)
        except zipfile.BadZipFile as e:
            fail(f"Corrupt archive: {e}")

    def _unpost(self, f: Path, name: str, counts: dict[str, int], depth: int) -> None:
        """Mail messages: every attachment, and the text itself when it is laid out in HTML, where tables live."""
        from . import mail

        if depth > MAX_ARCHIVE_DEPTH:
            counts["failed"] += 1
            return self._record(f"{name}!", None, 0, "", "failed", "Messages nested too deeply")
        used: dict[str, int] = {}
        try:
            for member, data in mail.parts(f, PurePosixPath(name).suffix.lower().lstrip(".")):
                n = used[member] = used.get(member, 0) + 1
                if n > 1:
                    p = PurePosixPath(member)
                    member = f"{p.with_suffix('')} ({n}){p.suffix}"
                tmp = self.root / "tmp" / hashlib.sha256(f"{name}!{member}".encode()).hexdigest()
                try:
                    tmp.write_bytes(data)
                    self._add(tmp, f"{name}!{member}", counts, depth)
                finally:
                    tmp.unlink(missing_ok=True)
        except Exception as e:  # mail in the wild breaks its own rules in many ways
            counts["failed"] += 1
            self._record(f"{name}!", None, 0, "", "failed", f"Message could not be opened: {e}")

    def _untar(self, f: Path, name: str, counts: dict[str, int], depth: int) -> None:
        """tar, tar.gz and single .gz files. Streams are cut off at a size limit; links are never followed."""

        def fail(reason: str, member: str = "") -> None:
            counts["failed"] += 1
            self._record(f"{name}!{member}", None, 0, "", "failed", reason)

        if depth > MAX_ARCHIVE_DEPTH:
            return fail(f"Archive nested deeper than {MAX_ARCHIVE_DEPTH} levels")
        left = min(MAX_ARCHIVE_BYTES, f.stat().st_size * MAX_ARCHIVE_RATIO + 10**8)

        def take(src: Any, member: str) -> bool:
            nonlocal left
            member = readable(member)
            tmp = self.root / "tmp" / hashlib.sha256(f"{name}!{member}".encode()).hexdigest()
            try:
                with tmp.open("wb") as out:
                    while chunk := src.read(2**20):
                        left -= len(chunk)
                        if left < 0:
                            fail("Archive expands to a suspicious size; stopped here", member)
                            return False
                        out.write(chunk)
                self._add(tmp, f"{name}!{member}", counts, depth)
                return True
            finally:
                tmp.unlink(missing_ok=True)

        try:
            with f.open("rb") as src:
                mode = (
                    "r:gz" if src.read(2) == b"\x1f\x8b" else "r:*"
                )  # by chance, packed data can pass for a plain tar
            try:
                t = tarfile.open(f, mode)  # noqa: SIM115
            except tarfile.TarError:
                t = None
            if t:
                with t:
                    for m in t:
                        if m.isfile() and not junk(PurePosixPath(m.name)):
                            if not take(t.extractfile(m), m.name):
                                return
            else:
                with gzip.open(f) as src:
                    take(src, PurePosixPath(name).name.removesuffix(".gz"))
        except (tarfile.TarError, OSError, EOFError, zlib.error) as e:
            fail(f"Corrupt archive: {e}")

    # ---- keeping and deleting ----------------------------------------------
    def setting(self, name: str) -> int:
        r = self.rows("SELECT value FROM settings WHERE name=?", name)
        return int(r[0]["value"]) if r else SETTINGS[name]

    def set_setting(self, name: str, value: int) -> None:
        if name not in SETTINGS or not isinstance(value, int) or not 1 <= value <= 10_000:
            raise ValueError("Enter a number from 1 to 10,000")
        with self.db() as c:
            c.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (name, str(value)))

    def delete(self, source: int, by: str = "user") -> int:
        """Remove a file's contents for good, with everything opened from it. Its name stays, marked as deleted.
        Databases built from it go when the next one is ready."""
        found = self.rows("SELECT * FROM sources WHERE id=?", source)
        if not found or found[0]["status"] == "deleted":
            raise KeyError(source)
        if "!" in found[0]["path"]:
            raise ValueError(f"This came inside {found[0]['path'].split('!')[0]}. Delete that file instead.")
        path = found[0]["path"]
        with self.db() as c:
            gone = c.execute(
                "SELECT id, sha FROM sources WHERE id=? OR id IN (SELECT source FROM members WHERE archive=?) "
                "OR (path GLOB ? AND ?='archive')",
                (source, found[0]["sha"], _glob(path) + "!*", found[0]["status"]),
            ).fetchall()
            for r in gone:
                c.execute(
                    "UPDATE sources SET status='deleted', reason=?, size=0 WHERE id=?",
                    (f"Deleted by {by} on {now()[:10]}", r["id"]),
                )
            for sha in {r["sha"] for r in gone if r["sha"]}:
                kept = c.execute(
                    "SELECT id FROM sources WHERE sha=? AND status!='deleted' ORDER BY id LIMIT 1", (sha,)
                ).fetchone()
                if kept:  # an identical file is still here and now stands for itself
                    if not c.execute(
                        "SELECT 1 FROM sources WHERE sha=? AND status NOT IN ('duplicate','replaced','deleted')", (sha,)
                    ).fetchone():
                        c.execute(
                            "UPDATE sources SET status='pending', reason=NULL WHERE id=(SELECT id FROM sources "
                            "WHERE sha=? AND status='duplicate' ORDER BY id LIMIT 1)",
                            (sha,),
                        )
                    continue
                self.blob(sha).unlink(missing_ok=True)
                for g in c.execute("SELECT id FROM grids WHERE sha=?", (sha,)).fetchall():
                    (self.root / "grids" / f"{g['id']}.parquet").unlink(missing_ok=True)
                    c.execute("DELETE FROM profiles WHERE part GLOB ?", (_glob(g["id"]) + "*",))
                c.execute("DELETE FROM grids WHERE sha=?", (sha,))
                c.execute("DELETE FROM members WHERE archive=?", (sha,))
            c.execute("INSERT OR REPLACE INTO settings VALUES('purge','1')")
        return len(gone)

    def tidy(self) -> None:
        """After a build: drop old databases beyond the number to keep, and all of them if a file was deleted."""
        purge = bool(self.rows("SELECT 1 FROM settings WHERE name='purge'"))
        keep = 1 if purge else self.setting("keep_builds")
        with self.db() as c:
            for r in c.execute("SELECT id, file FROM builds ORDER BY id DESC LIMIT -1 OFFSET ?", (keep,)).fetchall():
                try:
                    (self.root / "builds" / r["file"]).unlink(missing_ok=True)
                except OSError:  # still open on Windows; tried again after the next build
                    purge = False
                    continue
                c.execute("DELETE FROM builds WHERE id=?", (r["id"],))
                c.execute("DELETE FROM changes WHERE build=?", (r["file"],))
            if purge:
                shutil.rmtree(self.root / "exports", ignore_errors=True)
                (self.root / "exports").mkdir(exist_ok=True)
                c.execute("DELETE FROM changes")  # the examples in it may quote the deleted file
                c.execute("DELETE FROM settings WHERE name='purge'")

    def assign(self, review: str, who: str, note: str, by: str) -> None:
        with self.db() as c:
            if who:
                c.execute("INSERT OR REPLACE INTO assignments VALUES(?,?,?,?,?)", (review, who, note, by, now()))
            else:
                c.execute("DELETE FROM assignments WHERE review=?", (review,))

    # ---- decisions ---------------------------------------------------------
    def decide(
        self, kind: str, key: str, value: Any, author: str = "user", note: str = "", status: str = "active"
    ) -> int:
        if kind not in DECISION_KINDS:
            raise ValueError(f"Unknown decision kind: {kind}")
        if status not in ("active", "proposed"):
            raise ValueError(f"Bad status: {status}")
        if kind == "output":
            key, value = _output(key, value)
        if kind == "extract":
            from .web import check_recipe

            value = check_recipe(value)
            key = f"{value['match']}|{value['name']}"
        with self.db() as c:
            if status == "active":
                c.execute(
                    "UPDATE decisions SET status='superseded', closed_at=? WHERE kind=? AND key=? AND status='active'",
                    (now(), kind, key),
                )
            cur = c.execute(
                "INSERT INTO decisions(kind,key,value,status,author,note,created_at) VALUES(?,?,?,?,?,?,?)",
                (kind, key, json.dumps(value), status, author, note, now()),
            )
            return int(cur.lastrowid)

    def resolve(self, decision_id: int, action: str) -> None:
        """approve/reject a proposal, or revoke an active decision."""
        row = self.rows("SELECT * FROM decisions WHERE id=?", decision_id)
        if not row:
            raise KeyError(decision_id)
        want = {"approve": "proposed", "reject": "proposed", "revoke": "active"}.get(action)
        if want is None or row[0]["status"] != want:
            raise ValueError(f"Cannot {action} a decision that is {row[0]['status']}")
        to = {"approve": "active", "reject": "rejected", "revoke": "revoked"}[action]
        with self.db() as c:
            if to == "active":
                c.execute(
                    "UPDATE decisions SET status='superseded', closed_at=? WHERE kind=? AND key=? AND status='active'",
                    (now(), row[0]["kind"], row[0]["key"]),
                )
            c.execute(
                "UPDATE decisions SET status=?, closed_at=? WHERE id=?",
                (to, None if to == "active" else now(), decision_id),
            )

    def active(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {k: {} for k in DECISION_KINDS}
        for r in self.rows("SELECT kind,key,value FROM decisions WHERE status='active' ORDER BY id"):
            out[r["kind"]][r["key"]] = json.loads(r["value"])
        return out

    def latest_build(self) -> dict | None:
        r = self.rows("SELECT * FROM builds ORDER BY id DESC LIMIT 1")
        if not r:
            return None
        return {**r[0], "summary": json.loads(r[0]["summary"]), "path": self.root / "builds" / r[0]["file"]}
