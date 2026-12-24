"""Hand the database over in forms that work without this application."""

from __future__ import annotations

import csv
import datetime as dt
import io
import math
import shutil
import zipfile
from collections.abc import Iterator
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import duckdb

from . import query
from .build import q
from .readers import sql_str
from .store import Workspace

XLSX_MAX = 1_048_575
PG = {
    "BIGINT": "bigint",
    "DOUBLE": "double precision",
    "DATE": "date",
    "TIMESTAMP": "timestamp",
    "BOOLEAN": "boolean",
    "VARCHAR": "text",
    "INTEGER": "integer",
    "UBIGINT": "numeric(20)",
}


def _schema(con: duckdb.DuckDBPyConnection) -> dict[str, list[tuple[str, str]]]:
    out = {}
    for t in query.tables(con):
        cols = con.execute(
            "SELECT column_name, data_type FROM information_schema.columns WHERE table_schema='main' "
            "AND table_name=? ORDER BY ordinal_position",
            [t["name"]],
        ).fetchall()
        out[t["name"]] = [c for c in cols if c[0] not in ("_fp", "_part")]
    return out


def dictionary(con: duckdb.DuckDBPyConnection) -> str:
    """Plain-language description shipped with every export."""
    out = [
        "# Data dictionary",
        "",
        "Columns starting with an underscore record where each row came from: `_file`, `_sheet`, `_row`, `_page`.",
        "",
    ]
    stats = {(r["dataset"], r["col"]): r for r in query.dicts(con.execute("SELECT * FROM _meta.columns"))}
    maps: dict[tuple[str, str], set[str]] = {}
    for ds, src, tgt in con.execute("SELECT dataset, source_column, target_column FROM _meta.mappings").fetchall():
        maps.setdefault((ds, tgt), set()).add(src)
    for t in query.tables(con):
        out += [
            f"## {t['name']} ({t['rows']:,} rows)",
            "",
            "| Column | Type | Filled | Source headings |",
            "|---|---|---|---|",
        ]
        for c in t["columns"]:
            s = stats.get((t["name"], c["name"]))
            fill = f"{s['filled'] / s['total']:.0%}" if s and s["total"] else ""
            src = ", ".join(sorted(maps.get((t["name"], c["name"]), []))).replace("|", "\\|")
            out.append(f"| {c['name']} | {c['type']} | {fill} | {src} |")
        out.append("")
    out += ["## Relationships", "", "| From | To | Basis | Rows without a match |", "|---|---|---|---|"]
    for r in query.dicts(con.execute("SELECT * FROM _meta.relationships")):
        out.append(
            f"| {r['from_table']}.{r['from_column']} | {r['to_table']}.{r['to_column']} | "
            f"{r['kind']}: {r['evidence']} | {r['orphans']:,} |"
        )
    return "\n".join(out) + "\n"


FORMATS = ("csv", "parquet", "xlsx", "duckdb", "json", "sql")


def export(ws: Workspace, fmt: str) -> Path:
    """Write the database out, open the result again and compare it with the original before handing it over."""
    if fmt not in FORMATS:
        raise ValueError(f"Unknown format: {fmt}")
    con = query.connect(ws)
    try:
        dest = query.export_dir(ws)
        if fmt == "xlsx":
            out = _xlsx(con, dest / "database.xlsx")
            _same_rows(con, _xlsx_rows(con, out))
            return out
        if fmt == "duckdb":
            out = dest / "database.duckdb"
            shutil.copyfile(ws.latest_build()["path"], out)
            with duckdb.connect(str(out), read_only=True) as back:
                for t, cols in _schema(con).items():
                    _compare(t, _print(con, q(t), cols), _print(back, q(t), cols))
            return out
        tmp = ws.root / "tmp" / f"export_{fmt}"
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        opts = {"csv": "FORMAT csv, HEADER", "json": "FORMAT json", "sql": ""}.get(fmt, "FORMAT parquet")
        if fmt == "sql":
            _sql(con, tmp / "database.sql")
            _same_rows(con, _sql_rows(con, tmp / "database.sql", tmp / "check.sqlite"))
            (tmp / "check.sqlite").unlink()
        for t, cols in _schema(con).items() if fmt != "sql" else ():
            con.execute(
                f"COPY (SELECT {', '.join(q(c) for c, _ in cols)} FROM {q(t)}) "
                f"TO '{sql_str(tmp / f'{t}.{fmt}')}' ({opts})"
            )
            _compare(t, _print(con, q(t), cols), _print(con, _reader(tmp / f"{t}.{fmt}", fmt, cols), cols))
        (tmp / "DATA_DICTIONARY.md").write_text(dictionary(con), encoding="utf-8")
        out = dest / f"database_{fmt}.zip"
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for f in sorted(tmp.iterdir()):
                z.write(f, f.name)
        shutil.rmtree(tmp)
        return out
    finally:
        con.close()


# ---- opening an export again -------------------------------------------------
def _reader(path: Path, fmt: str, cols: list[tuple[str, str]]) -> str:
    f = sql_str(path)
    if fmt == "parquet":
        return f"read_parquet('{f}')"
    types = ", ".join(f"'{sql_str(c)}': '{t}'" for c, t in cols)
    if fmt == "json":
        return f"read_json('{f}', format='newline_delimited', columns={{{types}}}, maximum_object_size=1000000000)"
    return f"read_csv('{f}', header=true, columns={{{types}}}, delim=',', quote='\"', escape='\"', max_line_size=100000000, allow_quoted_nulls=false)"


def _print(con: duckdb.DuckDBPyConnection, source: str, cols: list[tuple[str, str]]) -> tuple:
    """Rows, and a sum of row fingerprints that changes when any cell of any row does."""
    return con.execute(
        f"SELECT count(*), sum(hash({', '.join(q(c) for c, _ in cols)})::HUGEINT) FROM {source}"
    ).fetchone()


def _compare(table: str, want: tuple, got: tuple) -> None:
    if want != got:
        raise RuntimeError(f"The exported {table} did not match the database when read back; the export was stopped")


def _same_rows(con: duckdb.DuckDBPyConnection, back: Iterator[tuple[str, Iterator[tuple]]]) -> None:
    """Row by row, for formats that hold values as their own types."""
    tables = _schema(con)
    for t, rows in back:
        cols = tables.pop(t)
        cur = con.cursor().execute(f"SELECT {', '.join(q(c) for c, _ in cols)} FROM {q(t)}")
        while batch := cur.fetchmany(10_000):
            for want in batch:
                got = next(rows, None)
                if got is None or [_plain(v) for v in want] != [
                    _plain(v) for v in (*got, *[None] * len(want))[: len(want)]
                ]:
                    _compare(t, (want,), (got,))
        if next(rows, None) is not None:
            _compare(t, (0,), (1,))
    if tables:
        _compare(next(iter(tables)), (1,), (0,))


def _plain(v: Any) -> Any:
    if v is None or v == "":
        return None
    if isinstance(v, (bool, int, float, Decimal)):
        return f"{Decimal(str(v)):.4f}"
    if isinstance(v, dt.datetime):
        return v.strftime("%Y-%m-%d") if v.time() == dt.time() else v.replace(microsecond=0).isoformat(" ")
    if isinstance(v, dt.date):
        return v.isoformat()
    v = _clean(str(v))
    try:  # digits kept as text because they are too long for the format
        return f"{Decimal(v):.4f}" if v.lstrip("-")[:1].isdigit() else v
    except InvalidOperation:
        return v.removesuffix(" 00:00:00")


def _xlsx_rows(con: duckdb.DuckDBPyConnection, out: Path) -> Iterator[tuple[str, Iterator[tuple]]]:
    from openpyxl import load_workbook

    wb = load_workbook(out, read_only=True)
    sheets: dict[str, list] = {}
    parts = iter(wb.worksheets)
    for t in _schema(con):
        total = con.execute(f"SELECT count(*) FROM {q(t)}").fetchone()[0]
        sheets[t] = [next(parts) for _ in range(max(1, -(-total // XLSX_MAX)))]
    for t, ws in sheets.items():
        yield t, (r for s in ws for r in s.iter_rows(min_row=2, values_only=True))
    wb.close()


def _sql_rows(con: duckdb.DuckDBPyConnection, sql: Path, db: Path) -> Iterator[tuple[str, Iterator[tuple]]]:
    import sqlite3

    lite = sqlite3.connect(db)
    lite.execute("PRAGMA foreign_keys=ON")
    text = ""
    with sql.open(encoding="utf-8", newline="") as f:
        for line in f:
            text += line
            if text.endswith(";\n") and sqlite3.complete_statement(text):
                lite.execute(text)
                text = ""
    for t in _schema(con):
        yield t, iter(lite.execute(f"SELECT * FROM {q(t)} ORDER BY rowid"))
    lite.close()


# ---- plain SQL ---------------------------------------------------------------
def _sql(con: duckdb.DuckDBPyConnection, out: Path) -> None:
    """Standard SQL that creates and fills the tables, with keys and links, in an order that satisfies them."""
    tables = _schema(con)
    rels = query.dicts(con.execute("SELECT * FROM _meta.relationships WHERE orphans=0 AND kind!='shared'"))
    keys = {(d, c) for d, c in con.execute("SELECT dataset, col FROM _meta.columns WHERE is_key").fetchall()}
    order: list[str] = []
    while len(order) < len(tables):
        ready = [
            t for t in tables if t not in order
            and all(r["to_table"] in (*order, t) for r in rels if r["from_table"] == t)
        ]  # fmt: skip
        order += ready or [next(t for t in tables if t not in order)]
    with out.open("w", encoding="utf-8", newline="") as f:
        for t in order:
            cols = tables[t]
            pk = "_id" if cols[0][0] == "_id" else "org_id" if t == "organisations" else None
            defs = [
                f"{q(c)} {ty if ty.startswith('DECIMAL') else PG.get(ty, 'text')}{' PRIMARY KEY' if c == pk else ''}"
                for c, ty in cols
            ]
            mine = [r for r in rels if r["from_table"] == t and r["to_table"] in order[: order.index(t) + 1]]
            unique = {c for d, c in keys if d == t} | {r["to_column"] for r in rels if r["to_table"] == t}
            defs += [f"UNIQUE ({q(c)})" for c in sorted(unique) if c != pk]
            # Links inside one table are listed but not enforced while rows arrive one after another.
            defs += [
                f"FOREIGN KEY ({q(r['from_column'])}) REFERENCES {q(r['to_table'])} ({q(r['to_column'])})"
                for r in mine if r["to_table"] != t
            ]  # fmt: skip
            f.write(f"CREATE TABLE {q(t)} (\n  " + ",\n  ".join(defs) + "\n);\n")
        for t in order:
            cols = tables[t]
            cur = con.cursor().execute(f"SELECT {', '.join(q(c) for c, _ in cols)} FROM {q(t)}")
            while rows := cur.fetchmany(500):
                f.write(
                    f"INSERT INTO {q(t)} VALUES\n" + ",\n".join(f"({', '.join(map(_lit, r))})" for r in rows) + ";\n"
                )


def _lit(v: Any) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (int, Decimal)):
        return str(v)
    if isinstance(v, float) and math.isfinite(v):
        return repr(v)
    return "'" + str(v).replace("\0", "").replace("'", "''") + "'"


def _clean(v: str) -> str:
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

    return ILLEGAL_CHARACTERS_RE.sub("", v).replace("\r\n", "\n").replace("\r", "\n")[:32767]


def _xlsx(con: duckdb.DuckDBPyConnection, out: Path) -> Path:
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

    wb = Workbook(write_only=True)
    used: set[str] = set()

    def new_sheet(table: str, part: int, cols: list[tuple[str, str]]):
        name, i = table[:27] + (f"_{part}" if part > 1 else ""), 2
        while name.lower() in used:
            name, i = f"{table[:24]}~{i}", i + 1
        used.add(name.lower())
        sheet = wb.create_sheet(name)
        sheet.append([c for c, _ in cols])
        return sheet

    def cell(sheet, v):
        if (
            isinstance(v, (int, Decimal))
            and not isinstance(v, bool)
            and len(Decimal(v).normalize().as_tuple().digits) > 15
        ):
            v = f"{v:f}" if isinstance(v, Decimal) else str(v)  # Excel keeps 15 digits; longer ones stay whole as text
        if not isinstance(v, str):
            return v
        v = ILLEGAL_CHARACTERS_RE.sub("", v)[:32767]
        if not v.startswith("="):
            return v
        c = WriteOnlyCell(sheet, value=v)  # text from a source file must never become a formula
        c.data_type = "s"
        return c

    cut: list[tuple] = []
    for t, cols in _schema(con).items():
        cur = con.execute(f"SELECT {', '.join(q(c) for c, _ in cols)} FROM {q(t)}")
        part, n = 1, 0
        sheet = new_sheet(t, part, cols)
        while batch := cur.fetchmany(10_000):
            for r in batch:
                if n == XLSX_MAX:  # Excel's row limit: continue on another sheet
                    part, n = part + 1, 0
                    sheet = new_sheet(t, part, cols)
                sheet.append([cell(sheet, v) for v in r])
                cut += [
                    (t, str(r[0]), c, len(v)) for (c, _), v in zip(cols, r) if isinstance(v, str) and len(v) > 32767
                ]
                n += 1
    if cut:  # Excel holds 32,767 characters in a cell: say which ones are longer
        sheet = wb.create_sheet("texts_cut_by_excel")
        sheet.append(["table", "row", "column", "full_length"])
        for c in cut:
            sheet.append(c)
    wb.save(out)
    return out


def to_postgres(ws: Workspace, dsn: str, schema: str = "peter") -> dict[str, int]:
    """Create a fresh schema with keys. Refuses to touch a schema that already holds anything."""
    import psycopg
    from psycopg import sql as S

    con = query.connect(ws)
    try:
        tables = _schema(con)
        rels = query.dicts(con.execute("SELECT * FROM _meta.relationships WHERE orphans=0 AND kind!='shared'"))
        keys = {(d, c) for d, c in con.execute("SELECT dataset, col FROM _meta.columns WHERE is_key").fetchall()}
        keys |= {(r["to_table"], r["to_column"]) for r in rels if not r["to_column"].startswith("_")}
        done = {}
        with psycopg.connect(dsn) as pg, pg.cursor() as cur:
            if cur.execute(
                "SELECT 1 FROM information_schema.tables WHERE table_schema=%s LIMIT 1", (schema,)
            ).fetchone():
                raise ValueError(f"Schema '{schema}' already contains tables; choose another name")
            cur.execute(S.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(S.Identifier(schema)))
            for t, cols in tables.items():
                pk = "_id" if cols[0][0] == "_id" else "org_id" if t == "organisations" else None
                defs = [
                    S.SQL("{} {}{}").format(
                        S.Identifier(c),
                        S.SQL(
                            ty.lower().replace("decimal", "numeric") if ty.startswith("DECIMAL") else PG.get(ty, "text")
                        ),
                        S.SQL(" PRIMARY KEY" if c == pk else ""),
                    )
                    for c, ty in cols
                ]
                cur.execute(S.SQL("CREATE TABLE {} ({})").format(S.Identifier(schema, t), S.SQL(", ").join(defs)))
                src = con.cursor().execute(f"SELECT {', '.join(q(c) for c, _ in cols)} FROM {q(t)}")
                n = 0
                with cur.copy(S.SQL("COPY {} FROM STDIN (FORMAT csv, NULL '')").format(S.Identifier(schema, t))) as cp:
                    while rows := src.fetchmany(20_000):
                        buf = io.StringIO()
                        w = csv.writer(buf, quoting=csv.QUOTE_NOTNULL)  # an empty text and a missing value stay apart
                        for r in rows:
                            w.writerow([v.replace("\0", "") if isinstance(v, str) else v for v in r])
                        cp.write(buf.getvalue())
                        n += len(rows)
                figures = [c for c, ty in cols if ty.startswith("DECIMAL") or ty in ("BIGINT", "INTEGER")]
                sums = ", ".join(["count(*)", *(f"count({q(c)}), sum({q(c)})" for c, _ in cols if c in figures)])
                back = cur.execute(f"SELECT {sums} FROM {q(schema)}.{q(t)}").fetchone()
                _compare(
                    t,
                    tuple(map(_plain, con.execute(f"SELECT {sums} FROM {q(t)}").fetchone())),
                    tuple(map(_plain, back)),
                )
                done[t] = n
            for t, c in sorted(keys):
                if c not in ("_id", "org_id") and t in tables:
                    cur.execute(
                        S.SQL("ALTER TABLE {} ADD UNIQUE ({})").format(S.Identifier(schema, t), S.Identifier(c))
                    )
            for r in rels:
                cur.execute(
                    S.SQL("ALTER TABLE {} ADD FOREIGN KEY ({}) REFERENCES {} ({})").format(
                        S.Identifier(schema, r["from_table"]),
                        S.Identifier(r["from_column"]),
                        S.Identifier(schema, r["to_table"]),
                        S.Identifier(r["to_column"]),
                    )
                )
        return done
    finally:
        con.close()
