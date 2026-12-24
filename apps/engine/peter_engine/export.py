"""Hand the database over in forms that work without this application."""

from __future__ import annotations

import csv
import io
import shutil
import zipfile
from pathlib import Path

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


def export(ws: Workspace, fmt: str) -> Path:
    if fmt not in ("csv", "parquet", "xlsx", "duckdb"):
        raise ValueError(f"Unknown format: {fmt}")
    con = query.connect(ws)
    try:
        dest = query.export_dir(ws)
        if fmt == "xlsx":
            return _xlsx(con, dest / "database.xlsx")
        if fmt == "duckdb":
            out = dest / "database.duckdb"
            shutil.copyfile(ws.latest_build()["path"], out)
            return out
        tmp = ws.root / "tmp" / f"export_{fmt}"
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        opts = "FORMAT csv, HEADER" if fmt == "csv" else "FORMAT parquet"
        for t, cols in _schema(con).items():
            con.execute(
                f"COPY (SELECT {', '.join(q(c) for c, _ in cols)} FROM {q(t)}) "
                f"TO '{sql_str(tmp / f'{t}.{fmt}')}' ({opts})"
            )
        (tmp / "DATA_DICTIONARY.md").write_text(dictionary(con), encoding="utf-8")
        out = dest / f"database_{fmt}.zip"
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for f in sorted(tmp.iterdir()):
                z.write(f, f.name)
        shutil.rmtree(tmp)
        return out
    finally:
        con.close()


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
        if not isinstance(v, str):
            return v
        v = ILLEGAL_CHARACTERS_RE.sub("", v)[:32767]
        if not v.startswith("="):
            return v
        c = WriteOnlyCell(sheet, value=v)  # text from a source file must never become a formula
        c.data_type = "s"
        return c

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
                n += 1
    wb.save(out)
    return out


def to_postgres(ws: Workspace, dsn: str, schema: str = "peter") -> dict[str, int]:
    """Create a fresh schema with keys. Refuses to touch a schema that already holds anything."""
    import psycopg
    from psycopg import sql as S

    con = query.connect(ws)
    try:
        tables = _schema(con)
        rels = query.dicts(con.execute("SELECT * FROM _meta.relationships WHERE orphans=0"))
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
                with cur.copy(
                    S.SQL("COPY {} FROM STDIN (FORMAT csv, NULL '\\N')").format(S.Identifier(schema, t))
                ) as cp:
                    while rows := src.fetchmany(20_000):
                        buf = io.StringIO()
                        w = csv.writer(buf)
                        for r in rows:
                            w.writerow(
                                ["\\N" if v is None else v.replace("\0", "") if isinstance(v, str) else v for v in r]
                            )
                        cp.write(buf.getvalue())
                        n += len(rows)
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
