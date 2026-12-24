"""Every cell of every CSV in a folder, read by Python's own csv module, against the database the engine built from it.

Usage: python evals/cells.py FOLDER [WORKSPACE]
A cell is right when the database holds the same text, or the same number or date. An empty cell must be empty. Rows that
the engine set aside must be listed with a reason."""

from __future__ import annotations

import csv
import io
import json
import re
import sys
import tempfile
from collections import Counter
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from peter_engine import build, query, readers
from peter_engine.build import q
from peter_engine.readers import detect_encoding
from peter_engine.store import Workspace

EMPTY = {"", "na", "n/a", "null", "none", "nan", "nil", ".", "..", "-", "#n/a"}


def rows_of(f: Path) -> list[list[str]]:
    """The delimiter is the one that cuts most lines into the same number of cells, and more than one."""
    text = f.read_bytes().decode(detect_encoding(f), "replace")
    best = (0.0, ",")
    for d in ",;\t|":
        widths = Counter(len(r) for r in csv.reader(io.StringIO(text[:200_000], newline=""), delimiter=d) if r)
        width, n = max(widths.items(), key=lambda x: (x[0] > 1, x[1]), default=(1, 0))
        best = max(best, ((width > 1) * n / max(1, widths.total()), d), key=lambda x: x[0])
    rows = list(csv.reader(io.StringIO(text, newline=""), delimiter=best[1]))
    if best[0] == 0:  # one cell a line: lined up with spaces, if every line then has as many cells
        spaced = [[c.strip('"') for c in ln.split()] for ln in text.splitlines()]
        if len({len(r) for r in spaced[1:] if r}) == 1:
            rows = spaced
    return rows


def number(s: str) -> Decimal | None:
    t = re.sub(r"[£$€,\s%]", "", s)
    if t == "-" and re.search(r"[£$€]", s):
        return Decimal(0)  # how spreadsheets print nought in an accounting column
    t = f"-{t[1:-1]}" if re.fullmatch(r"\(.*\)", t) else t
    try:
        v = Decimal(t)
        return v if v.is_finite() else None
    except InvalidOperation:
        return None


def same(raw: str, got: object) -> bool:
    raw = raw.strip()
    if got is None:
        return raw.lower() in EMPTY
    if isinstance(got, bool):
        return raw.lower() in (("true", "t", "yes", "y", "1") if got else ("false", "f", "no", "n", "0"))
    if isinstance(got, (date, datetime)):
        parts = [int(x) for x in re.findall(r"\d+", raw)]
        return got.day in parts and (got.year in parts or got.year % 100 in parts)
    if isinstance(got, str):
        squash = lambda s: re.sub(r"\s+", " ", s).strip()
        return squash(raw) == squash(got)
    n = number(raw)
    return n is not None and (n == Decimal(str(got)) or abs(float(n) - float(got)) <= 1e-9 * max(1.0, abs(float(n))))


def main() -> None:
    csv.field_size_limit(10**9)
    folder = Path(sys.argv[1]).resolve()
    with tempfile.TemporaryDirectory() as d:
        ws = Workspace(sys.argv[2] if len(sys.argv) > 2 else d)
        if not ws.latest_build():
            ws.add_path(folder)
            build.update(ws)
        con = query.connect(ws)
        tally, wrong = Counter(), []
        kept = Counter()
        invalid = set(con.execute("SELECT row_id, col FROM _meta.cell_issues").fetchall())
        for r in ws.rows("SELECT path, status, sha FROM sources WHERE ext='csv'"):
            kept[r["status"]] += 1
            if r["status"] != "parsed":
                continue
            f = ws.blob(r["sha"])
            if f.read_bytes()[:4] in (b"PK\x03\x04", b"\xd0\xcf\x11\xe0"):
                tally["workbooks named .csv, not compared"] += 1
                continue
            rows = rows_of(f)
            tally["files"] += 1
            if max(map(len, rows)) > readers.WIDEST:  # kept as one record per cell
                (ds,) = con.execute("SELECT DISTINCT dataset FROM _meta.parts WHERE file=?", [r["path"]]).fetchone()
                got = con.execute(f"SELECT source_row, source_column, value FROM {q(ds)} WHERE _file=?", [r["path"]])
                got = {(int(n), str(c)): v for n, c, v in got.fetchall()}
                named = any(not c.isdigit() for _, c in got)
                want = {
                    (n, rows[0][i] if named else str(i + 1)): c
                    for n, row in enumerate(rows, 1)
                    for i, c in enumerate(row)
                    if c.strip() and not (named and n == 1)
                }
                right = sum(k in got and same(c, got[k]) for k, c in want.items())
                tally["cells of very wide tables"] += len(want)
                tally["right in very wide tables"] += right
                if right < len(want) or len(got) > len(want):
                    wrong.append((r["path"], 0, "wide", f"{len(want)} cells", f"{right} right of {len(got)}"))
                continue
            aside = dict(
                con.execute("SELECT source_row, reason FROM _meta.rejected_rows WHERE file=?", [r["path"]]).fetchall()
            )
            held = {
                x
                for (x,) in con.execute(
                    "SELECT source_row FROM _meta.held_rows h JOIN _meta.parts p ON p.part=h.part WHERE p.file=?",
                    [r["path"]],
                ).fetchall()
            }
            found: dict[int, dict[int, object]] = {}
            beside: dict[int, list] = {}
            for n, cells in con.execute(
                "SELECT source_row, content FROM _meta.rejected_rows WHERE file=? AND reason='beside_table'",
                [r["path"]],
            ).fetchall():
                beside[n] = [c for c in json.loads(cells) if c is not None]
            for part, ds, layout, places in con.execute(
                "SELECT part, dataset, layout, grid_columns FROM _meta.parts WHERE file=?", [r["path"]]
            ).fetchall():
                cols = con.execute(
                    "SELECT target_column FROM _meta.mappings WHERE layout=? AND dataset=? ORDER BY grid_column",
                    [layout, ds],
                ).fetchall()
                cols = [(at, c) for at, (c,) in zip(places, cols, strict=True)]
                sel = ", ".join(q(c) for _, c in cols)
                for row in con.execute(f"SELECT _row, _id, {sel} FROM {q(ds)} WHERE _part=?", [part]).fetchall():
                    found.setdefault(row[0], {}).update({i: (v, (row[1], c)) for (i, c), v in zip(cols, row[2:])})
            for n, row in enumerate(rows, 1):
                if not any(c.strip() for c in row):
                    continue
                tally["rows"] += 1
                if n in found:
                    tally["records"] += 1
                    for i, raw in enumerate(row):
                        got, at = found[n].get(i, (None, None))
                        tally["cells"] += 1
                        if same(raw, got):
                            tally["right"] += 1
                        elif at in invalid:
                            tally["listed as unreadable"] += 1
                        elif at is None and n in held:
                            tally["in a table beside it, held back"] += 1
                        elif at is None and raw.strip() in (x.strip() for x in beside.get(n, ())):
                            tally["set aside beside a table"] += 1
                        else:
                            tally["wrong"] += 1
                            wrong.append((r["path"], n, i, raw[:60], str(got)[:60]))
                elif n in held:
                    tally["held back with a reason"] += 1
                elif n in aside:
                    tally[f"set aside: {aside[n]}"] += 1
                else:
                    tally["LOST"] += 1
                    wrong.append((r["path"], n, "row", str(row)[:80], "nowhere"))
        print(dict(kept), dict(tally))
        for (p, i), n in Counter((w[0], w[2]) for w in wrong).most_common(25):
            print(f"{n:7} {p} column {i}", next(w[1:] for w in wrong if (w[0], w[2]) == (p, i)))


if __name__ == "__main__":
    main()
