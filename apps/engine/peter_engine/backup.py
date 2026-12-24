"""A copy of a workspace, or of a whole shared engine, in one zip file, and back again."""

from __future__ import annotations

import sqlite3
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path

SKIP = {"tmp", "exports"}  # work in progress and files that can be made again


def save(home: str | Path, to: str | Path) -> int:
    """Safe while the engine is running: databases are copied by SQLite itself, and all other files never change once
    written. The copy is read back in full before it takes its final name."""
    home, to = Path(home).resolve(), Path(to).resolve()
    if not home.is_dir() or not any(home.glob("*.sqlite")):
        raise FileNotFoundError(f"{home} is not a workspace or a shared engine")
    if to.exists():
        raise FileExistsError(f"{to} already exists")
    part, n = to.with_name(to.name + ".part"), 0
    dbs = sorted(home.rglob("*.sqlite"))
    try:
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z, tempfile.TemporaryDirectory() as d:
            for i, db in enumerate(dbs):  # first, so that every file they mention is copied after them
                copy = Path(d) / str(i)
                with closing(sqlite3.connect(db)) as a, closing(sqlite3.connect(copy)) as b:
                    a.backup(b)
                z.write(copy, db.relative_to(home).as_posix())
                n += 1
            for f in sorted(home.rglob("*")):
                rel = f.relative_to(home)
                done = (
                    f in dbs or f == part or f.name.endswith((".part", ".sqlite-wal", ".sqlite-shm", ".sqlite-journal"))
                )
                if done or not f.is_file() or f.is_symlink() or SKIP & set(rel.parts[:-1]):
                    continue
                z.write(f, rel.as_posix())
                n += 1
        with zipfile.ZipFile(part) as z:
            if bad := z.testzip():
                raise OSError(f"{bad} was not written correctly")
        part.replace(to)
    finally:
        part.unlink(missing_ok=True)
    return n


def restore(copy: str | Path, home: str | Path) -> int:
    """Only into a new or empty folder, so nothing is ever overwritten."""
    home = Path(home).resolve()
    if home.exists() and any(home.iterdir()):
        raise FileExistsError(f"{home} is not empty")
    with zipfile.ZipFile(copy) as z:
        if not any(n.endswith(".sqlite") for n in z.namelist()):
            raise ValueError(f"{copy} is not a backup")
        home.mkdir(parents=True, exist_ok=True)
        for i in z.infolist():
            if not (home / i.filename).resolve().is_relative_to(home):
                raise ValueError(f"{copy} is not a backup")
        z.extractall(home)
        for db in home.rglob("accounts.sqlite"):
            db.chmod(0o600)
        return len(z.namelist())
