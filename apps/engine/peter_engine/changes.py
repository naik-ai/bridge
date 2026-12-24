"""What is different from the build before: records, columns, files and questions.

A record from a file that has not changed is the same record, however it is read now. For new versions of files, records
are compared by value, and where a column identifies them, the ones that were edited are paired up field by field.
"""

from __future__ import annotations

import json
import re
from typing import Any

import duckdb

from .readers import sql_str


def q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


SHOWN = 200  # edited records kept as examples; the counts always cover all of them


def compare(old: str, new: str) -> dict[str, Any]:
    con = duckdb.connect()
    try:
        con.execute(f"ATTACH '{sql_str(old)}' AS a (READ_ONLY)")
        con.execute(f"ATTACH '{sql_str(new)}' AS b (READ_ONLY)")
        con.execute("USE memory")
        was, now = _columns(con, "a"), _columns(con, "b")
        tables = []
        for t in sorted(was.keys() | now.keys()):
            r = _table(con, t, was.get(t), now.get(t))
            if r:
                tables.append(r)
        files = _files(con)
        qs = {
            d: dict(con.execute(f"SELECT id, title FROM {d}._meta.reviews WHERE options != '[]'").fetchall())
            for d in "ab"
        }
        return {
            "tables": tables,
            "files": files,
            "questions": {
                "new": [t for k, t in qs["b"].items() if k not in qs["a"]],
                "gone": [t for k, t in qs["a"].items() if k not in qs["b"]],
            },
        }
    finally:
        con.close()


def _columns(con: duckdb.DuckDBPyConnection, db: str) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for t, c, kind in con.execute(
        "SELECT table_name, column_name, data_type FROM duckdb_columns() "
        "WHERE database_name=? AND schema_name='main' ORDER BY table_name, column_index",
        [db],
    ).fetchall():
        out.setdefault(t, {})[c] = kind
    return out


def _files(con: duckdb.DuckDBPyConnection) -> list[dict]:
    """Files whose loaded records differ, with both counts."""
    return [
        dict(zip(("file", "before", "after"), r))
        for r in con.execute("""
            SELECT coalesce(x.file, y.file), x.n, y.n FROM
              (SELECT file, sum(loaded)::BIGINT n, list(DISTINCT part ORDER BY part) p FROM a._meta.parts GROUP BY 1) x
              FULL JOIN
              (SELECT file, sum(loaded)::BIGINT n, list(DISTINCT part ORDER BY part) p FROM b._meta.parts GROUP BY 1) y
              ON x.file = y.file
            WHERE x.n IS DISTINCT FROM y.n OR x.p IS DISTINCT FROM y.p ORDER BY 1""").fetchall()
    ]


def _table(con: duckdb.DuckDBPyConnection, t: str, was: dict | None, now: dict | None) -> dict | None:
    count = lambda db: con.execute(f"SELECT count(*) FROM {db}.main.{q(t)}").fetchone()[0]
    before, after = count("a") if was else 0, count("b") if now else 0
    r: dict[str, Any] = {"table": t, "before": before, "after": after, "state": "same"}
    if not was or not now:
        return r | {"state": "new" if now else "gone"}
    own = lambda c: [k for k in c if not k.startswith("_")]
    r["columns_added"] = [k for k in own(now) if k not in was]
    r["columns_gone"] = [k for k in own(was) if k not in now]
    r["types"] = [{"column": k, "before": was[k], "after": now[k]} for k in own(now) if k in was and was[k] != now[k]]
    r["added"] = r["removed"] = r["edited"] = r["read_differently"] = 0
    if "_fp" in was and "_fp" in now:
        _records(con, t, r, {k: _as(was[k], now[k]) for k in own(now) if k in was})
    moved = before != after or any(r[k] for k in ("columns_added", "columns_gone", "types", "added", "edited"))
    if not (moved or r["read_differently"]):
        return None
    return r | {"state": "changed"}


def _as(was: str, now: str) -> str:
    """What to compare a column's values as, so that 3.50 and 3.5000 are one number."""
    if was == now:
        return now
    return "DOUBLE" if all(re.match("DECIMAL|DOUBLE|.*INT", k) for k in (was, now)) else "VARCHAR"


def _shown(col: str, kind: str) -> str:
    text = f"{col}::VARCHAR"
    return f"regexp_replace({text}, '(\\.\\d\\d\\d*?)0+$', '\\1')" if kind.startswith("DECIMAL") else text


def _records(con: duckdb.DuckDBPyConnection, t: str, r: dict, both: dict[str, str]) -> None:
    same = f"hash({', '.join(f'{q(k)}::{v}' for k, v in both.items())})" if both else "0"
    for db, other in (("a", "b"), ("b", "a")):
        con.execute(
            f"CREATE OR REPLACE TEMP TABLE only_{db} AS SELECT *, {same} AS _same FROM {db}.main.{q(t)} x WHERE NOT EXISTS "
            f"(SELECT 1 FROM {other}.main.{q(t)} y WHERE y._id = x._id)"
        )
    r["read_differently"] = con.execute(
        f"SELECT count(*) FROM (SELECT _id, {same} s FROM a.main.{q(t)}) x "
        f"JOIN (SELECT _id, {same} s FROM b.main.{q(t)}) y USING (_id) WHERE x.s != y.s"
    ).fetchone()[0]
    # A new version of a file repeats most of the old one: records with the same values cancel out one for one.
    for db in "ab":
        con.execute(
            f"CREATE OR REPLACE TEMP TABLE left_{db} AS SELECT *, "
            f"row_number() OVER (PARTITION BY _same ORDER BY _id) AS _nth FROM only_{db}"
        )
    con.execute(
        "CREATE OR REPLACE TEMP TABLE gone_rows AS SELECT * FROM left_a x ANTI JOIN left_b y "
        "ON x._same = y._same AND x._nth = y._nth"
    )
    con.execute(
        "CREATE OR REPLACE TEMP TABLE new_rows AS SELECT * FROM left_b x ANTI JOIN left_a y "
        "ON x._same = y._same AND x._nth = y._nth"
    )
    gone, new = (con.execute(f"SELECT count(*) FROM {x}").fetchone()[0] for x in ("gone_rows", "new_rows"))
    r["removed"], r["added"] = gone, new
    key = _key(con, both, gone, new) if gone and new else None
    if key:
        fields = [k for k in both if k != key]
        differs = lambda k: f"x.{q(k)}::{both[k]} IS DISTINCT FROM y.{q(k)}::{both[k]}"
        diffs = ", ".join(
            f"CASE WHEN {differs(k)} THEN {{'column': '{sql_str(k)}', 'before': {_shown(f'x.{q(k)}', both[k])}, "
            f"'after': {_shown(f'y.{q(k)}', both[k])}}} END"
            for k in fields
        )
        rows = con.execute(
            f"SELECT y._id, y._file, y.{q(key)}::VARCHAR, to_json(list_filter([{diffs}], lambda d: d IS NOT NULL)) "
            f"FROM gone_rows x JOIN new_rows y ON x.{q(key)} = y.{q(key)} AND x._file = y._file ORDER BY y._file, y._row"
        ).fetchall()
        r["edited"], r["key"] = len(rows), key
        r["removed"], r["added"] = gone - len(rows), new - len(rows)
        r["examples"] = [
            {"id": i, "file": f, "key": k, "changes": json.loads(d)} for i, f, k, d in rows[:SHOWN]
        ]  # fmt: skip
    for x in ("only_a", "only_b", "left_a", "left_b", "gone_rows", "new_rows"):
        con.execute(f"DROP TABLE {x}")


def _key(con: duckdb.DuckDBPyConnection, both: dict[str, str], gone: int, new: int) -> str | None:
    """A column that names each record once on both sides and links at least half of the smaller side."""
    best: tuple[int, str] | None = None
    for k in both:
        a, b = (con.execute(f"SELECT count(DISTINCT {q(k)}) FROM {x}").fetchone()[0] for x in ("gone_rows", "new_rows"))
        if a < gone or b < new:
            continue
        n = con.execute(
            f"SELECT count(*) FROM gone_rows x JOIN new_rows y ON x.{q(k)} = y.{q(k)} AND x._file = y._file"
        ).fetchone()[0]
        if n * 2 >= min(gone, new) and n and (not best or n > best[0]):
            best = (n, k)
    return best[1] if best else None
