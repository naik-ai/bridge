"""Places that are read again and again: folders, databases, object storage, cloud drives and mailboxes.

Every sync takes a copy into the workspace, so a build never depends on the place being reachable. When an item has
changed, the new copy takes over and the old one stays on disk. Passwords and tokens are given for one sync or taken
from the environment. They are never written to the workspace.
"""

from __future__ import annotations

import email.utils
import json
import os
import re
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlsplit

import httpx
import pyarrow as pa
import pyarrow.parquet as pq

from .store import SKIP_NAMES, Workspace, now

BATCH = 20_000
GOOGLE = "https://www.googleapis.com/drive/v3"
GRAPH = "https://graph.microsoft.com/v1.0"
GOOGLE_AS = {  # Google's own formats have no file behind them until they are exported
    "application/vnd.google-apps.spreadsheet": (
        "xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ),
    "application/vnd.google-apps.document": (
        "docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ),
}
# One item: (name, stamp that changes when the item does, function that writes it to a path)
Item = tuple[str, str, Callable[[Path], None]]


def add(ws: Workspace, name: str, kind: str, spec: dict[str, Any]) -> dict:
    name = " ".join(name.split())
    if not name or "/" in name or "!" in name:
        raise ValueError("Give the source a name without / or !")
    if kind not in KINDS:
        raise ValueError(f"Unknown kind of source: {kind}")
    needed, _ = KINDS[kind]
    spec = {k: v.strip() if isinstance(v, str) else v for k, v in spec.items() if v not in (None, "")}
    if missing := [n for n in needed if not spec.get(n)]:
        raise ValueError(f"Missing: {', '.join(missing)}")
    if kind == "folder" and not Path(spec["path"]).expanduser().is_dir():
        raise ValueError(f"No such folder: {spec['path']}")
    if kind == "database":
        u = urlsplit(spec["url"])
        if u.scheme not in ENGINES:
            raise ValueError(f"The address must start with one of: {', '.join(f'{e}://' for e in ENGINES)}")
        if u.password is not None:
            raise ValueError("Leave the password out of the address; it is asked for when the source is read")
    with ws.db() as c:
        if c.execute("SELECT 1 FROM places WHERE name=?", (name,)).fetchone():
            raise ValueError(f"There is already a source called {name}")
        c.execute("INSERT INTO places VALUES(?,?,?,?,NULL,NULL,'{}')", (name, kind, json.dumps(spec), now()))
    return {"name": name}


def listing(ws: Workspace) -> list[dict]:
    return [
        r | {"spec": json.loads(r["spec"]), "report": json.loads(r["report"] or "null")}
        for r in ws.rows("SELECT name, kind, spec, added_at, synced_at, report FROM places ORDER BY name")
    ]


def forget(ws: Workspace, name: str) -> None:
    """Stop reading a place. What was already copied stays in the database."""
    with ws.db() as c:
        if not c.execute("DELETE FROM places WHERE name=?", (name,)).rowcount:
            raise KeyError(name)


def sync(ws: Workspace, name: str, secret: str = "", progress: Callable[[str], None] = lambda s: None) -> dict:
    """Copy what is new or changed. One item that fails is reported and does not stop the others."""
    found = ws.rows("SELECT * FROM places WHERE name=?", name)
    if not found:
        raise KeyError(name)
    place, spec = found[0], json.loads(found[0]["spec"])
    before = json.loads(place["stamps"])
    stamps, failed = {}, []
    counts = {"new": 0, "duplicate": 0, "already_known": 0, "failed": 0, "updated": 0, "unchanged": 0}
    try:
        for item, stamp, fetch in KINDS[place["kind"]][1](spec, secret):
            if stamp and before.get(item) == stamp:
                counts["unchanged"] += 1
                stamps[item] = stamp
                continue
            progress(f"Copying {name}: {item}")
            fd, tmp = tempfile.mkstemp(dir=ws.root / "tmp")
            os.close(fd)
            try:
                fetch(Path(tmp))
                ws.put(Path(tmp), f"{name}/{item}", f"place:{name}/{item}", counts)
                stamps[item] = stamp
            except Exception as e:  # reported against the item
                failed.append({"item": item, "reason": _plain(e, secret)})
            finally:
                Path(tmp).unlink(missing_ok=True)
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"{name} could not be read: {_plain(e, secret)}") from None
    failing = {f["item"] for f in failed}
    # Items that have gone keep their last copy: a file missing from a folder is not proof that its records are wrong.
    gone = sorted(set(before) - set(stamps) - failing)
    report = counts | {"failed": len(failed), "problems": failed, "gone": gone}
    keep = {k: v for k, v in before.items() if k in failing} | stamps
    with ws.db() as c:
        c.execute(
            "UPDATE places SET synced_at=?, report=?, stamps=? WHERE name=?",
            (now(), json.dumps(report), json.dumps(keep), name),
        )
    return report


def _plain(e: Exception, secret: str) -> str:
    said = f"{type(e).__name__}: {e}"
    return said.replace(secret, "•••") if secret else said


# ---- folders ---------------------------------------------------------------
def _folder(spec: dict, _: str) -> Iterator[Item]:
    root = Path(spec["path"]).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"The folder is not there: {root}")
    for f in sorted(p for p in root.rglob(spec.get("pattern") or "*") if p.is_file()):
        if f.name in SKIP_NAMES or f.name.startswith(("~$", ".")) or not f.resolve().is_relative_to(root):
            continue
        s = f.stat()
        yield f.relative_to(root).as_posix(), f"{s.st_size}:{s.st_mtime_ns}", lambda to, f=f: _copy(f, to)


def _copy(f: Path, to: Path) -> None:
    import shutil

    shutil.copyfile(f, to)


# ---- databases -------------------------------------------------------------
SYSTEM = "('information_schema','pg_catalog','mysql','performance_schema','sys','INFORMATION_SCHEMA')"


def _postgres(u, secret: str):
    import psycopg

    c = psycopg.connect(
        host=u.hostname, port=u.port or 5432, user=_un(u.username), password=secret or None,
        dbname=u.path.strip("/") or None, connect_timeout=15, **dict(parse_qsl(u.query)),
    )  # fmt: skip
    c.read_only = True
    return c, lambda name: '"' + name.replace('"', '""') + '"', lambda c: c.cursor(name="peter_read")


def _mysql(u, secret: str):
    import pymysql
    from pymysql.cursors import SSCursor

    c = pymysql.connect(
        host=u.hostname, port=u.port or 3306, user=_un(u.username), password=secret,
        database=u.path.strip("/") or None, connect_timeout=15, charset="utf8mb4",
    )  # fmt: skip
    with c.cursor() as cur:
        cur.execute("START TRANSACTION READ ONLY")
    return c, lambda name: "`" + name.replace("`", "``") + "`", lambda c: c.cursor(SSCursor)


def _mssql(u, secret: str):
    import pymssql

    c = pymssql.connect(
        server=u.hostname, port=str(u.port or 1433), user=_un(u.username), password=secret,
        database=u.path.strip("/"), login_timeout=15,
    )  # fmt: skip
    return c, lambda name: "[" + name.replace("]", "]]") + "]", lambda c: c.cursor()


ENGINES = {"postgresql": _postgres, "postgres": _postgres, "mysql": _mysql, "mariadb": _mysql, "sqlserver": _mssql}


def _un(s: str | None) -> str | None:
    return unquote(s) if s else None


def _database(spec: dict, secret: str) -> Iterator[Item]:
    """Each table and view as one item, read in key order so that unchanged data gives an identical copy."""
    u = urlsplit(spec["url"])
    con, quoted, cursor = ENGINES[u.scheme](u, secret or os.environ.get("PETER_DB_PASSWORD", ""))
    wanted = {t.strip().lower() for t in str(spec.get("tables") or "").split(",") if t.strip()}
    own = " AND table_schema = DATABASE()" if ENGINES[u.scheme] is _mysql and u.path.strip("/") else ""
    try:
        cur = con.cursor()
        cur.execute(
            "SELECT table_schema, table_name FROM information_schema.tables "
            f"WHERE table_schema NOT IN {SYSTEM}{own} ORDER BY 1, 2"
        )
        tables = [(str(a), str(b)) for a, b in cur.fetchall()]
        cur.execute(
            "SELECT k.table_schema, k.table_name, k.column_name FROM information_schema.key_column_usage k "
            "JOIN information_schema.table_constraints t ON t.constraint_name = k.constraint_name "
            "AND t.table_schema = k.table_schema AND t.table_name = k.table_name "
            "WHERE t.constraint_type = 'PRIMARY KEY' ORDER BY k.ordinal_position"
        )
        keys: dict[tuple[str, str], list[str]] = {}
        for a, b, col in cur.fetchall():
            keys.setdefault((str(a), str(b)), []).append(str(col))
        for schema, table in tables:
            if wanted and not wanted & {table.lower(), f"{schema}.{table}".lower()}:
                continue
            by = ", ".join(quoted(k) for k in keys.get((schema, table), []))
            sql = f"SELECT * FROM {quoted(schema)}.{quoted(table)}" + (f" ORDER BY {by}" if by else "")

            def fetch(to: Path, sql: str = sql) -> None:
                c = cursor(con)
                try:
                    c.execute(sql)
                    snapshot(c, to)
                finally:
                    c.close()

            yield f"{schema}.{table}.parquet", "", fetch
    finally:
        con.close()


def snapshot(cur: Any, to: Path) -> int:
    """All rows of an open cursor as text columns, a batch at a time."""
    from .readers import text

    rows = cur.fetchmany(BATCH)  # a server-side cursor knows its columns only after the first rows
    seen: dict[str, int] = {}
    names = []
    for d in cur.description:
        n = seen[d[0]] = seen.get(d[0], 0) + 1
        names.append(d[0] if n == 1 else f"{d[0]}_{n}")
    schema, total = pa.schema([(n, pa.string()) for n in names]), 0
    plain = lambda v: "0x" + bytes(v).hex() if isinstance(v, (bytes, bytearray, memoryview)) else text(v)
    with pq.ParquetWriter(to, schema, compression="zstd") as w:
        while rows:
            w.write_table(pa.table([[plain(r[i]) for r in rows] for i in range(len(names))], schema=schema))
            total += len(rows)
            rows = cur.fetchmany(BATCH)
    return total


# ---- object storage --------------------------------------------------------
def _objects(spec: dict, secret: str) -> Iterator[Item]:
    """Amazon S3 and services that speak its protocol. Keys come from the usual AWS settings, or `id:secret`."""
    import boto3

    own = {}
    if secret:
        own["aws_access_key_id"], _, own["aws_secret_access_key"] = secret.partition(":")
    s3 = boto3.client("s3", endpoint_url=spec.get("endpoint"), region_name=spec.get("region"), **own)
    prefix = spec.get("prefix", "")
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=spec["bucket"], Prefix=prefix):
        for o in page.get("Contents", []):
            key = o["Key"]
            if key.endswith("/"):
                continue
            yield (
                key.removeprefix(prefix).lstrip("/") or key,
                f"{o['ETag']}:{o['Size']}",
                lambda to, key=key: s3.download_file(spec["bucket"], key, str(to)),
            )


# ---- cloud drives ----------------------------------------------------------
def _save(c: httpx.Client, url: str, to: Path, **params: str) -> None:
    with c.stream("GET", url, params=params or None, follow_redirects=True) as r:
        r.raise_for_status()
        with to.open("wb") as out:
            for chunk in r.iter_bytes():
                out.write(chunk)


def _token(secret: str, env: str, who: str) -> dict[str, str]:
    token = secret or os.environ.get(env, "")
    if not token:
        raise ValueError(f"{who} needs a sign-in token: paste one for this sync or set {env}")
    return {"authorization": f"Bearer {token}"}


def _google(spec: dict, secret: str) -> Iterator[Item]:
    base = os.environ.get("PETER_GOOGLE_URL", GOOGLE)
    folder = spec["folder"].rstrip("/").rsplit("/", 1)[-1].split("?")[0]
    with httpx.Client(headers=_token(secret, "GOOGLE_OAUTH_ACCESS_TOKEN", "Google Drive"), timeout=60) as c:
        todo, seen = [("", folder)], set()
        while todo:
            at, fid = todo.pop()
            if fid in seen:
                continue
            seen.add(fid)
            page = ""
            while True:
                r = c.get(
                    f"{base}/files",
                    params={
                        "q": f"'{fid.replace(chr(39), '')}' in parents and trashed = false",
                        "fields": "nextPageToken,files(id,name,mimeType,modifiedTime,md5Checksum)",
                        "pageSize": "1000", "supportsAllDrives": "true", "includeItemsFromAllDrives": "true",
                        "orderBy": "name", **({"pageToken": page} if page else {}),
                    },
                )  # fmt: skip
                r.raise_for_status()
                got = r.json()
                for f in got.get("files", []):
                    name, kind = at + f["name"].replace("/", "_"), f["mimeType"]
                    stamp = f.get("md5Checksum") or f["modifiedTime"]
                    url = f"{base}/files/{quote(f['id'], safe='')}"
                    if kind == "application/vnd.google-apps.folder":
                        todo.append((f"{name}/", f["id"]))
                    elif kind in GOOGLE_AS:
                        ext, mime = GOOGLE_AS[kind]
                        yield (
                            f"{name}.{ext}",
                            stamp,
                            lambda to, u=url, m=mime: _save(c, f"{u}/export", to, mimeType=m),
                        )
                    elif not kind.startswith("application/vnd.google-apps."):
                        yield name, stamp, lambda to, u=url: _save(c, u, to, alt="media", supportsAllDrives="true")
                page = got.get("nextPageToken", "")
                if not page:
                    break


def _microsoft(spec: dict, secret: str) -> Iterator[Item]:
    """OneDrive and SharePoint document libraries, through Microsoft Graph. `drive` is me/drive, drives/<id> or
    sites/<host>:/sites/<name>:/drive."""
    base = os.environ.get("PETER_GRAPH_URL", GRAPH)
    drive = (spec.get("drive") or "me/drive").strip("/")
    with httpx.Client(headers=_token(secret, "MICROSOFT_GRAPH_TOKEN", "Microsoft 365"), timeout=60) as c:
        path = quote(spec.get("folder", "").strip("/"))
        todo = [("", f"{base}/{drive}/root" + (f":/{path}:" if path else "") + "/children")]
        while todo:
            at, url = todo.pop()
            while url:
                r = c.get(url)
                r.raise_for_status()
                got = r.json()
                for f in got.get("value", []):
                    name = at + f["name"]
                    here = f"{base}/{drive}/items/{quote(f['id'], safe='')}"
                    if "folder" in f:
                        todo.append((f"{name}/", f"{here}/children"))
                    elif "file" in f:
                        stamp = f.get("cTag") or f.get("eTag") or f.get("lastModifiedDateTime", "")
                        yield name, stamp, lambda to, u=here: _save(c, f"{u}/content", to)
                url = got.get("@odata.nextLink")
                if url and urlsplit(url).netloc != urlsplit(base).netloc:
                    raise ValueError("Microsoft Graph pointed to another site; stopped")


# ---- mail ------------------------------------------------------------------
# Some mail programs send a spreadsheet as inline content with a name, as they do a logo in a signature.
ATTACHED = re.compile(rb'"attachment"|"[^"]*\.(csv|tsv|xls[xmb]?|ods|json|xml|pdf|docx|zip|gz|parquet|txt)"', re.I)


def _mail(spec: dict, secret: str) -> Iterator[Item]:
    """Messages with attachments in one mailbox folder, opened read-only so nothing is marked as seen."""
    import imaplib
    import ssl

    password = secret or os.environ.get("PETER_MAIL_PASSWORD", "")
    # imaplib does not check who the server is unless it is told to, and the password goes to that server.
    more = {} if spec.get("plain") else {"ssl_context": ssl.create_default_context()}
    kind = imaplib.IMAP4 if spec.get("plain") else imaplib.IMAP4_SSL
    with kind(spec["host"], int(spec.get("port") or (143 if spec.get("plain") else 993)), timeout=30, **more) as m:
        m.login(spec["user"], password)
        folder = spec.get("folder") or "INBOX"
        if m.select('"' + folder.replace('"', "") + '"', readonly=True)[0] != "OK":
            raise ValueError(f"No mail folder called {folder}")
        _, got = m.uid("search", None, "ALL")
        for uid in (got[0] or b"").decode().split():
            _, head = m.uid("fetch", uid, "(BODYSTRUCTURE BODY.PEEK[HEADER.FIELDS (DATE)])")
            raw = b" ".join(p if isinstance(p, bytes) else b" ".join(p) for p in head if p)
            if not ATTACHED.search(raw):
                continue
            said = raw.partition(b"Date:")[2].split(b"\r\n")[0].decode("ascii", "replace").strip()
            try:
                day = email.utils.parsedate_to_datetime(said).date().isoformat()
            except (ValueError, TypeError):
                day = "undated"

            def fetch(to: Path, uid: str = uid) -> None:
                _, body = m.uid("fetch", uid, "(BODY.PEEK[])")
                to.write_bytes(next(p[1] for p in body if isinstance(p, tuple)))

            yield f"{day} message {uid}.eml", uid, fetch


KINDS: dict[str, tuple[tuple[str, ...], Callable[[dict, str], Iterator[Item]]]] = {
    "folder": (("path",), _folder),
    "database": (("url",), _database),
    "objects": (("bucket",), _objects),
    "google_drive": (("folder",), _google),
    "microsoft": ((), _microsoft),
    "mail": (("host", "user"), _mail),
}
