"""Read side: paged tables, provenance, the pipeline graph and locked-down SQL."""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Any

import duckdb

from .build import RESERVED, q
from .readers import sql_str
from .store import Workspace

MAX_PAGE = 500
OPS = {
    "contains": "{c}::VARCHAR ILIKE '%' || ? || '%' ESCAPE '\\'",
    "eq": "{c}::VARCHAR = ?",
    "gte": "{c} >= ?",
    "lte": "{c} <= ?",
}
INTERNAL = ("_id", "_parent_id", "_file", "_sheet", "_row", "_page", "_part", "_fp")


class NoBuild(LookupError):
    pass


def connect(ws: Workspace, sandbox: bool = False) -> duckdb.DuckDBPyConnection:
    b = ws.latest_build()
    if not b:
        raise NoBuild("Nothing has been built yet")
    con = duckdb.connect(str(b["path"]), read_only=True)
    if sandbox:  # user and agent SQL: no files, no network, no settings changes
        con.execute("SET enable_external_access=false")
        con.execute("SET memory_limit='2GB'")
        con.execute("SET lock_configuration=true")
    return con


def dicts(cur: Any) -> list[dict]:
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


def tables(con: duckdb.DuckDBPyConnection) -> list[dict]:
    out = []
    made = {n for (n,) in con.execute("SELECT DISTINCT name FROM _meta.outputs").fetchall()}
    for (t,) in con.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema='main' AND table_catalog != 'temp' ORDER BY 1"
    ).fetchall():
        cols = con.execute(
            "SELECT column_name, data_type FROM information_schema.columns WHERE "
            "table_schema='main' AND table_name=? ORDER BY ordinal_position",
            [t],
        ).fetchall()
        out.append(
            {
                "name": t,
                "rows": con.execute(f"SELECT count(*) FROM {q(t)}").fetchone()[0],
                "derived": t in RESERVED,
                "output": t in made,
                "columns": [{"name": c, "type": ty} for c, ty in cols if c not in INTERNAL],
            }
        )
    return out


def page(
    con: duckdb.DuckDBPyConnection,
    table: str,
    offset: int = 0,
    limit: int = 100,
    sort: str | None = None,
    desc: bool = False,
    filters: list[dict] | None = None,
) -> dict:
    known = {
        r[0]
        for r in con.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema='main' AND table_name=?", [table]
        ).fetchall()
    }
    if not known:
        raise KeyError(table)
    where, args = [], []
    for f in filters or []:
        if f["column"] not in known or f["op"] not in OPS:
            raise ValueError(f"Bad filter: {f}")
        v = str(f["value"])
        if f["op"] == "contains":
            v = v.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where.append(OPS[f["op"]].format(c=q(f["column"])))
        args.append(v)
    if sort and sort not in known:
        raise ValueError(f"Unknown column: {sort}")
    cond = f" WHERE {' AND '.join(where)}" if where else ""
    order = f" ORDER BY {q(sort)} {'DESC' if desc else 'ASC'} NULLS LAST, rowid" if sort else ""
    total = con.execute(f"SELECT count(*) FROM {q(table)}{cond}", args).fetchone()[0]
    hide = ", ".join(q(c) for c in ("_fp", "_part") if c in known)
    rows = dicts(
        con.execute(
            f"SELECT *{f' EXCLUDE ({hide})' if hide else ''} FROM {q(table)}{cond}{order} "
            f"LIMIT {min(int(limit), MAX_PAGE)} OFFSET {int(offset)}",
            args,
        )
    )
    return {"total": total, "offset": offset, "rows": rows}


def trace(ws: Workspace, con: duckdb.DuckDBPyConnection, table: str, row_id: str) -> dict:
    """Follow a database row back to the exact source cells."""
    if table not in {t["name"] for t in tables(con)}:
        raise KeyError(table)
    made = con.execute("SELECT col, source_table, source_column FROM _meta.outputs WHERE name=?", [table]).fetchall()
    if made:  # the user's own output: find the discovered table this row came from
        row_id, _, cell = row_id.partition("~")  # one of several rows made from it, each from one cell
        for origin in dict.fromkeys(t for _, t, _ in made):
            if con.execute(f"SELECT 1 FROM {q(origin)} WHERE _id=?", [row_id]).fetchone():
                got = trace(ws, con, origin, row_id)
                names = [(col, src) for col, t, src in made if t == origin and src]
                by = {v["column"]: v for v in got["values"]}
                got["values"] = [{**by[src], "column": col} for col, src in names if src in by]
                if cell in by:
                    got["values"].append(
                        {**by[cell], "column": next(c for c, t, s in made if c.startswith("value") and not s)}
                    )
                return got | {"table": table}
        raise KeyError(row_id)
    row = dicts(con.execute(f"SELECT * EXCLUDE (_fp) FROM {q(table)} WHERE _id=?", [row_id]))
    if not row:
        raise KeyError(row_id)
    r = row[0]
    part = dicts(con.execute("SELECT * FROM _meta.parts WHERE part=?", [r["_part"]]))[0]
    maps = dicts(con.execute("SELECT * FROM _meta.mappings WHERE layout=? ORDER BY grid_column", [part["layout"]]))
    for m, at in zip(maps, part.get("grid_columns") or []):
        m["grid_column"] = at  # files with the same headings may keep them in other places
    raw = dicts(
        con.execute(
            f"SELECT * FROM '{sql_str(ws.root / 'grids' / (part['grid'] + '.parquet'))}' WHERE _row=?", [r["_row"]]
        )
    )[0]
    invalid = {
        c
        for (c,) in con.execute(
            "SELECT col FROM _meta.cell_issues WHERE dataset=? AND row_id=?", [table, row_id]
        ).fetchall()
    }
    sheet = part["kind"] == "excel"
    unsure = {c: s for i, c, s in _meta(ws, part["grid"]).get("unsure", []) if i == r["_row"]}
    return {
        "file": r["_file"],
        "sheet": r["_sheet"],
        "row": r["_row"],
        "page": r["_page"],
        "picture": bool(_box(ws, part["grid"], r["_row"])),
        "table": table,
        "context": part["context"],
        "comments": [
            {"cell": c, "text": t} for row, c, t in _meta(ws, part["grid"]).get("comments", []) if row == r["_row"]
        ],
        "values": [
            {
                "column": m["target_column"],
                "value": r.get(m["target_column"]),
                "source_column": m["source_column"],
                "source_value": raw.get(f"c{m['grid_column']}"),
                "cell": f"{_letter(m['grid_column'])}{r['_row']}" if sheet else None,
                "how": m["how"],
                "sure": unsure.get(m["grid_column"]),
                "format": m["format"],
                "invalid": m["target_column"] in invalid,
            }
            for m in maps
        ],
    }


def _meta(ws: Workspace, grid: str) -> dict:
    return json.loads(ws.rows("SELECT meta FROM grids WHERE id=?", grid)[0]["meta"])


def _box(ws: Workspace, grid: str, row: int) -> list[float] | None:
    boxes = _meta(ws, grid).get("boxes") or []
    return boxes[row - 1] if row <= len(boxes) else None


def evidence(ws: Workspace, con: duckdb.DuckDBPyConnection, table: str, row_id: str) -> bytes:
    """The page a record came from, as a picture with the record's line marked."""
    import io

    from PIL import Image, ImageDraw, ImageOps

    from . import layout

    if table not in {t["name"] for t in tables(con)}:
        raise KeyError(table)
    made = [
        t for (t,) in con.execute("SELECT DISTINCT source_table FROM _meta.outputs WHERE name=?", [table]).fetchall()
    ]
    for name in made or [table]:
        got = con.execute(f"SELECT _part, _row, _page FROM {q(name)} WHERE _id=?", [row_id.split("~")[0]]).fetchone()
        if got:
            break
    else:
        raise KeyError(row_id)
    part, row, page = got
    grid = con.execute("SELECT grid FROM _meta.parts WHERE part=?", [part]).fetchone()[0]
    box = _box(ws, grid, row)
    if box is None:
        raise KeyError("This record did not come from a page")
    src = ws.rows("SELECT g.sha, g.kind FROM grids g WHERE g.id=?", grid)[0]
    if src["kind"] == "image":
        with Image.open(ws.blob(src["sha"])) as im:
            im.seek(page - 1)
            img = ImageOps.exif_transpose(im.copy()).convert("RGB")
    else:
        img = layout.pdf_picture(ws.blob(src["sha"]), page, 130).convert("RGB")
    turned = _meta(ws, grid).get("turned", {}).get(str(page))
    if turned:
        img = img.rotate(turned, expand=True, fillcolor="white", resample=Image.Resampling.BICUBIC)
    img.thumbnail((2400, 2400))
    w, h = img.size
    pad = 0.003
    x0, y0, x1, y1 = (box[0] - pad) * w, (box[1] - pad) * h, (box[2] + pad) * w, (box[3] + pad) * h
    veil = Image.new("L", img.size, 90)
    ImageDraw.Draw(veil).rectangle((x0, y0, x1, y1), fill=0)
    img.paste((255, 255, 255), mask=veil)
    ImageDraw.Draw(img).rectangle((x0, y0, x1, y1), outline=(10, 10, 10), width=max(2, w // 700))
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def _letter(i: int) -> str:
    s = ""
    i += 1
    while i:
        i, m = divmod(i - 1, 26)
        s = chr(65 + m) + s
    return s


def suggest_output(ws: Workspace, columns: list[str]) -> dict:
    """Match the column names a user wants to what was found. Guesses are labelled so they can be checked."""
    from rapidfuzz import fuzz

    from .semantics import LOOKUP, phrase, slug

    wanted = list(dict.fromkeys(slug(c) for c in columns if c.strip()))
    said = {slug(c): phrase(c) for c in columns if c.strip()}
    con = connect(ws)
    try:
        heads: dict[str, dict[str, str]] = {}
        for t, src, tgt in con.execute("SELECT dataset, source_column, target_column FROM _meta.mappings").fetchall():
            heads.setdefault(t, {})[phrase(src)] = tgt
        out = []
        for t in tables(con):
            if t["derived"] or t["output"]:
                continue
            have, used, found = [c["name"] for c in t["columns"]], set(), {}
            money = [c["name"] for c in t["columns"] if c["type"].startswith("DECIMAL")]
            is_money = lambda w: re.search(r"\b(total|amount|value|cost|price|spend|spent|paid|sum)\b", said[w])
            rules = [
                ("same name", lambda w: w if w in have else None),
                ("known name", lambda w: LOOKUP.get(said[w]) if LOOKUP.get(said[w]) in have else None),
                ("heading in the files", lambda w: heads.get(t["name"], {}).get(said[w])),
                ("guess", lambda w: max(have, key=lambda c: fuzz.token_set_ratio(said[w], phrase(c)), default=None)),
                ("guess", lambda w: money[0] if len(money) == 1 and is_money(w) else None),
            ]
            for i, (how, rule) in enumerate(rules):
                for w in wanted:
                    c = None if w in found else rule(w)
                    if c and c not in used and (i != 3 or fuzz.token_set_ratio(said[w], phrase(c)) >= 85):
                        found[w] = {"column": c, "how": how}
                        used.add(c)
            out.append({"table": t["name"], "rows": t["rows"], "columns": have, "matches": found})
        out.sort(key=lambda x: (-len(x["matches"]), -x["rows"]))
        return {"columns": wanted, "tables": out}
    finally:
        con.close()


def graph(ws: Workspace) -> dict:
    """The pipeline as it actually ran: folders -> layouts -> tables, plus links between tables."""
    con = connect(ws)
    try:
        lay = dicts(
            con.execute("""SELECT layout, dataset, any_value(kind) AS kind, count(*) AS files,
            sum(records)::BIGINT AS records, sum(loaded)::BIGINT AS loaded, sum(held)::BIGINT AS held,
            min(file) AS example, arg_min(sheet, file) AS sheet, list(DISTINCT regexp_replace(split_part(file,'!',1), '/[^/]*$', '') ORDER BY 1)
            AS folders FROM _meta.parts GROUP BY 1, 2 ORDER BY 2, 5 DESC""")
        )
        maps = {}
        for m in dicts(
            con.execute(
                "SELECT layout, source_column, target_column, how, source_type, format "
                "FROM _meta.mappings ORDER BY grid_column"
            )
        ):
            maps.setdefault(m.pop("layout"), []).append(m)
        for x in lay:
            x["columns"] = maps.get(x["layout"], [])
        return {
            "layouts": lay,
            "tables": tables(con),
            "outputs": dicts(
                con.execute("SELECT name, col, source_table, source_column FROM _meta.outputs ORDER BY name, position")
            ),
            "relationships": dicts(con.execute("SELECT * FROM _meta.relationships")),
            "files": dicts(con.execute("SELECT * FROM _meta.files ORDER BY path")),
            "rejected": dicts(con.execute("SELECT reason, count(*) AS rows FROM _meta.rejected_rows GROUP BY 1")),
        }
    finally:
        con.close()


def reviews(ws: Workspace) -> list[dict]:
    con = connect(ws)
    try:
        rows = dicts(con.execute("SELECT * FROM _meta.reviews ORDER BY options='[]', affected DESC, title"))
    finally:
        con.close()
    active = ws.active()
    for r in rows:
        r["options"], r["evidence"] = json.loads(r["options"]), json.loads(r["evidence"] or "null")
        r["decided"] = any(o["key"] in active[o["kind"]] for o in r["options"])
    return rows


def org_candidates(
    ws: Workspace, outcome: str = "possible", search: str = "", offset: int = 0, limit: int = 50
) -> dict:
    """Similar names and what became of each pair, most used first."""
    con = connect(ws)
    try:
        if not con.execute("SELECT 1 FROM duckdb_tables() WHERE table_name='org_candidates'").fetchone():
            return {"total": 0, "outcomes": {}, "rows": []}
        outcomes = dict(
            con.execute("SELECT outcome, count(*) FROM _meta.org_candidates GROUP BY 1 ORDER BY 1").fetchall()
        )
        where = "outcome = ? AND (contains(lower(name_a), lower(?)) OR contains(lower(name_b), lower(?)))"
        args = [outcome, search, search]
        total = con.execute(f"SELECT count(*) FROM _meta.org_candidates WHERE {where}", args).fetchone()[0]
        rows = dicts(
            con.execute(
                f"SELECT * FROM _meta.org_candidates WHERE {where} ORDER BY records DESC, name_a, name_b LIMIT ? OFFSET ?",
                [*args, min(limit, MAX_PAGE), offset],
            )
        )
    finally:
        con.close()
    decided = ws.active()["org_match"]
    for r in rows:
        r["decided"] = decided.get(r["key"])
    return {"total": total, "outcomes": outcomes, "rows": rows}


def run_sql(ws: Workspace, sql: str, limit: int = 500, timeout: float = 20.0) -> dict:
    con = connect(ws, sandbox=True)
    timer = threading.Timer(timeout, con.interrupt)
    try:
        stmts = con.extract_statements(sql)
        if len(stmts) != 1 or stmts[0].type != duckdb.StatementType.SELECT:
            raise ValueError("Only a single SELECT statement is allowed")
        timer.start()
        cur = con.execute(stmts[0])
        cols = [d[0] for d in cur.description]
        rows = cur.fetchmany(limit + 1)
        return {"columns": cols, "rows": [list(r) for r in rows[:limit]], "truncated": len(rows) > limit}
    except duckdb.InterruptException as e:
        raise ValueError(f"Query stopped after {timeout:.0f} seconds") from e
    finally:
        timer.cancel()
        con.close()


def export_dir(ws: Workspace) -> Path:
    return ws.root / "exports"
