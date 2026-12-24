"""An official company register, kept once as an indexed reference instead of being copied into every build."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

import duckdb

from .semantics import ORG_NORM, phrase

if TYPE_CHECKING:
    from .store import Workspace

SMALLEST = 100_000  # shorter company lists are ordinary tables
FIELDS = {  # column -> headers that carry it, as phrases
    "number": ["company number"],
    "name": ["company name"],
    "status": ["company status"],
    "category": ["company category"],
    "incorporated": ["incorporation date"],
    "address_1": ["reg address address line1"],
    "address_2": ["reg address address line2"],
    "town": ["reg address post town"],
    "county": ["reg address county"],
    "postcode": ["reg address post code"],
    "country_of_origin": ["country of origin"],
    "activity": ["siccode sic text 1"],
    "uri": ["uri"],
}


def path(ws: Workspace) -> Path | None:
    own = ws.root / "register.duckdb"
    shared = os.environ.get("PETER_REGISTER")
    return own if own.exists() else Path(shared) if shared and Path(shared).exists() else None


def columns(header: list[str | None]) -> dict[str, int] | None:
    """Where each field sits, or None when this is not a register."""
    names = [phrase(h or "").strip() for h in header]
    found = {f: names.index(p) for f, ps in FIELDS.items() for p in ps if p in names}
    return found if {"number", "name", "status"} <= found.keys() else None


def index(ws: Workspace, grid: Path, rows: int) -> int | None:
    """Build the lookup from a grid if it is a register. Returns the number of companies."""
    if rows < SMALLEST:
        return None
    from .readers import sql_str

    con = duckdb.connect()
    out = ws.root / "register.duckdb"
    tmp = out.with_suffix(".part")
    try:
        head = con.execute(f"SELECT * EXCLUDE (_row, _page, _parent) FROM '{sql_str(grid)}' WHERE _row=1").fetchone()
        at = columns(list(head or []))
        if not at:
            return None
        n, distinct = con.execute(
            f"SELECT count(*), approx_count_distinct(c{at['number']}) FROM '{sql_str(grid)}' WHERE _row > 1"
        ).fetchone()
        if distinct < 0.9 * n:
            return None
        former = [
            i for i, h in enumerate(head) if h and phrase(h).startswith("previous name") and "company" in phrase(h)
        ]
        tmp.unlink(missing_ok=True)
        con.execute(f"ATTACH '{sql_str(tmp)}' AS r")
        fields = ", ".join(f"trim(c{i}) AS {f}" for f, i in at.items())
        ok = f"_row > 1 AND trim(c{at['number']}) != '' AND trim(c{at['name']}) != ''"
        con.execute(f"CREATE TABLE r.companies AS SELECT {fields} FROM '{sql_str(grid)}' WHERE {ok}")
        parts = ["SELECT name, number, false AS former FROM r.companies"] + [
            f"SELECT c{i}, trim(c{at['number']}), true FROM '{sql_str(grid)}' WHERE c{i} IS NOT NULL AND {ok}"
            for i in former
        ]
        con.execute(
            f"CREATE TABLE r.names AS SELECT {ORG_NORM.format(x='name')} AS norm, number, former "
            f"FROM ({' UNION ALL '.join(parts)}) ORDER BY norm"
        )
        count = con.execute("SELECT count(*) FROM r.companies").fetchone()[0]
        con.execute("DETACH r")
        tmp.replace(out)
        return count
    finally:
        con.close()
        tmp.unlink(missing_ok=True)
