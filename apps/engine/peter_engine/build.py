"""Build the normalised database from the workspace. Deterministic given files and decisions."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
from collections import Counter, defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from itertools import combinations
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from . import changes, contracts, entities, intake, personal, quality, readers, regions, register, semantics, typing_
from .store import Workspace, now
from .typing_ import MACROS, SAMPLE, Kind, cast_sql, combine, decide, profile, profile_many

VERSIONS = {"raw", "clean", "cleaned", "summary", "totals", "lookup", "metadata"}  # another table on the same subject
MERGE_AT, SUGGEST_AT, OVERLAP_AT = 0.6, 0.35, 0.8


RESERVED = ("organisations", "organisation_names", "registered_companies", "possible_payment_contracts")
TOTAL = re.compile(r"\b(sub ?)?totals?\b", re.I)
NESTED = ("json", "xml", "avro", "sql")  # each list or table inside the file has its own meaning
PRINTED = ("pdf", "image")
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
NAMED_MONTH = re.compile(
    r"(?<![a-z])(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*[\W_]*((?:20)?\d\d)(?!\d)", re.I
)
# What a question is for. URGENT: until it is answered some values are missing or a file is held back. DONE: already
# settled on evidence, and can be undone. Anything else can wait: the data is complete and correct either way.
URGENT = {"overlap", "date_order", "output"}
DONE = {"same_kind", "same_layout", "one_date", "snapshots", "two_formats"}
DATE_FIRST = ("payment_date", "date", "posting_date", "transaction_date")
GATHERED = {  # note kinds that can occur once per name or file -> title when there are many
    "org_ambiguous": "{n} names are used with several company numbers",
    "registry_ambiguous": "{n} names fit several registered companies",
    "encoding": "Unreadable characters in {n} files",
    "missing_period": "Missing months in {n} places",
    "invalid": "Values in {n} columns did not convert",
    "pdf_pages": "Pages without tables in {n} PDF files",
    "ocr_unsure": "Uncertain readings in {n} scanned files",
    "file": "{n} files were not loaded",
    "uneven_rows": "Some lines are too short in {n} files",
    "formula_errors": "Failed formulas in {n} sheets",
    "uncached_formulas": "Formulas without saved results in {n} files",
    "personal": "{n} tables may hold personal information",
    "beside_table": "Text beside a table in {n} places",
    "orphans": "{n} links have rows without a match",
}


class AccountingError(RuntimeError):
    """Rows went missing. The build is discarded rather than published."""


def q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def h(*parts: Any) -> str:
    return hashlib.sha256("\x1f".join(map(str, parts)).encode()).hexdigest()[:16]


@dataclass
class Part:
    """One table found in one sheet of one file."""

    id: str
    grid: dict
    source: dict
    region: regions.Region
    status_sql: str
    kinds: list[Kind] = field(default_factory=list)
    keys: list[str] = field(default_factory=list)
    how: list[str] = field(default_factory=list)
    family: str = ""
    dataset: str = ""
    counts: dict[str, int] = field(default_factory=dict)
    held: str = ""
    date_source: dict[str, str] = field(default_factory=dict)
    says: dict[str, str] = field(default_factory=dict)  # columns with one value for the whole table

    @property
    def path(self) -> str:
        return self.grid["file"]

    @property
    def kind_map(self) -> dict[str, str]:
        return {k: v.kind for k, v in zip(self.keys, self.kinds)}


def parse_pending(ws: Workspace, progress: Callable[[str], None] = lambda s: None) -> dict[str, int]:
    """Read new files only. One bad file never stops the batch."""
    from .web import matches

    done: dict[str, int] = defaultdict(int)
    recipes = list(ws.active()["extract"].values())
    chosen: dict[int, list[dict]] = {}
    # A page is read again when the recipes that apply to it have changed.
    pages = ws.rows(
        "SELECT s.id, s.sha, s.status, coalesce(p.url, s.path) AS label, r.recipe FROM sources s "
        "LEFT JOIN pages p ON p.source=s.id LEFT JOIN reads r ON r.source=s.id "
        "WHERE s.ext IN ('html','htm') AND s.status NOT IN ('duplicate','replaced','deleted')"
    )
    label = {p["id"]: p["label"] for p in pages}
    with ws.db() as c:
        for p in pages:
            use = chosen[p["id"]] = [r for r in recipes if matches(r, p["label"])]
            sig = json.dumps(use, sort_keys=True)
            if p["status"] != "pending" and sig != (p["recipe"] or "[]"):
                c.execute("UPDATE sources SET status='pending', reason=NULL WHERE id=?", (p["id"],))
                c.execute("DELETE FROM grids WHERE sha=?", (p["sha"],))
            c.execute("INSERT OR REPLACE INTO reads VALUES(?,?)", (p["id"], sig))
    todo = ws.rows("SELECT * FROM sources WHERE status='pending' ORDER BY id")
    by, jobs = {s["id"]: s for s in todo}, []
    folder = ws.root / "grids"
    for s in todo:
        use = chosen.get(s["id"], [])
        stem = s["sha"][:16] + (h(json.dumps(use, sort_keys=True))[:6] if use else "")
        name = label.get(s["id"], s["path"])
        jobs.append((s["id"], str(ws.blob(s["sha"])), s["ext"], name, use, str(folder), stem))
    if jobs:
        progress(f"Reading {len(jobs):,} files" if len(jobs) > 1 else f"Reading {todo[0]['path']}")
    for i, (sid, (status, reason, grids)) in enumerate(intake.read_all(jobs), 1):
        s, found = by[sid], []
        for gid, idx, sheet, kind, parent, n, w, meta in grids:
            companies = register.index(ws, folder / f"{gid}.parquet", n)
            if companies:
                status, reason = "register", f"Company register: {companies:,} companies, used to look up names"
                continue
            found.append((gid, s["sha"], idx, sheet, kind, parent, n, w, meta))
        if status == "parsed" and not any(f[6] for f in found):
            status, reason = "empty", "No cells with content"
        with ws.db() as c:
            c.executemany("INSERT OR REPLACE INTO grids VALUES(?,?,?,?,?,?,?,?,?)", found)
            c.execute("UPDATE sources SET status=?, reason=? WHERE id=?", (status, reason, sid))
        done[status] += 1
        progress(f"Read {i:,} of {len(jobs):,}: {s['path']}")
    return dict(done)


LOOKALIKE = "'\u2010\u2011\u2012\u2013\u2014\u2212\u2018\u2019\u201c\u201d\u00a0', '------''''\"\" '"


def _called(p: Part) -> str:
    """The name of a table's sheet or file without its dates and numbers, or nothing if that is all it is."""
    stem = Path(p.source["path"].split("!")[-1]).stem
    if p.grid["kind"] in NESTED and p.grid["sheet"]:
        return ""  # a list inside a file has a name of its own, which is compared already
    return semantics.dataset_name([stem], "") or semantics.dataset_name([p.grid["sheet"] or ""], "")


def _folder(p: Part) -> str:
    return Path(p.source["path"].split("!")[0]).parent.name


def _folder_path(p: Part) -> str:
    return Path(p.source["path"].split("!")[0]).parent.as_posix()


def _stamp(name: str) -> tuple[int, int, int] | None:
    """The date in a file's name, as far as it goes. Numbers that could be read two ways count as day first."""
    name = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name)  # UnderOccJun20
    year = lambda y: int(y) + 2000 if len(y) == 2 else int(y)
    ways = [
        (r"(?<!\d)(20\d\d)[-_. ]?([01]\d)[-_. ]?([0-3]\d)(?!\d)", lambda y, m, d: (int(y), int(m), int(d))),
        (r"(?<!\d)([0-3]?\d)[-_. ]([01]?\d)[-_. ](20\d\d|\d\d)(?!\d)", lambda d, m, y: (year(y), int(m), int(d))),
        (r"(?<!\d)([0-3]\d)([01]\d)(20\d\d)(?!\d)", lambda d, m, y: (int(y), int(m), int(d))),
        (NAMED_MONTH.pattern, lambda m, y: (year(y), MONTHS.index(m[:3].lower()) + 1, 0)),
        (r"(?<!\d)(20\d\d)(?!\d)", lambda y: (int(y), 0, 0)),
    ]
    for pattern, read in ways:
        found = {read(*m) for m in re.findall(pattern, name, re.I) for m in [m if isinstance(m, tuple) else (m,)]}
        found = {(y, m, d) for y, m, d in found if m <= 12 and d <= 31}
        if len(found) == 1:
            return found.pop()
    return None


class Builder:
    def __init__(self, ws: Workspace, progress: Callable[[str], None] = lambda s: None):
        self.ws, self.progress = ws, progress
        self.dec = ws.active()
        self.parts: list[Part] = []
        self.reviews: dict[str, dict] = {}
        self.seen_values: dict[tuple[str, int], set[str]] = {}
        self.unplaced: list[dict] = []
        self.links: list[tuple] = []
        self.copies: list[tuple[Part, Part, int]] = []
        self.comments: list[tuple[str, str, str, str]] = []
        self.dated: set[tuple[str, str]] = set()  # tables and folders where each file is the state on its own date
        self.auto_pages: dict[tuple[str, str], list[dict]] = defaultdict(list)

    def review(
        self,
        kind: str,
        key: str,
        title: str,
        why: str,
        recommend: str,
        affected: int = 0,
        evidence: Any = None,
        options: list[dict] | None = None,
    ) -> None:
        """`options` are ready-made decisions: {label, kind, key, value}."""
        rid = h(kind, key)
        need = "" if not options else "undo" if kind in DONE else "now" if kind in URGENT else "later"
        self.reviews[rid] = dict(
            id=rid,
            kind=kind,
            need=need,
            key=key,
            title=title,
            why=why,
            recommend=recommend,
            affected=affected,
            evidence=json.dumps(evidence, default=str),
            options=json.dumps(options or []),
        )

    def run(self) -> dict:
        name = f"build_{self.ws.rows('SELECT coalesce(max(id), 0) + 1 AS n FROM builds')[0]['n']:05d}.duckdb"
        tmp = self.ws.root / "builds" / (name + ".part")
        tmp.unlink(missing_ok=True)
        shutil.rmtree(f"{tmp}.tmp", ignore_errors=True)  # what a build that was cut off had put aside
        self.con = duckdb.connect(str(tmp))
        self.con.execute(
            "SET memory_limit='60%'"
        )  # Python and the operating system need some too; the rest goes to disk
        try:
            self.con.execute("CREATE SCHEMA _meta")
            for m in MACROS:
                self.con.execute(m)
            steps = [
                ("Finding tables", self.find_parts),
                ("Typing columns", self.type_columns),
                ("Grouping layouts", self.group),
                ("Loading records", self.load),
                ("Checking revisions", self.hold_overlaps),
                ("Resolving organisations", self.resolve),
                ("Discovering relationships", self.relate),
                ("Checking quality", self.check),
                ("Preparing outputs", self.outputs),
                ("Accounting for every row", self.finish),
            ]
            for label, fn in steps:
                self.progress(label)
                fn()
            self.con.close()
            tmp.replace(self.ws.root / "builds" / name)
        except BaseException:
            self.con.close()
            tmp.unlink(missing_ok=True)
            raise
        self.progress("Comparing with the last build")
        before = self.ws.latest_build()
        report = None
        if before and Path(before["path"]).exists():
            try:
                report = changes.compare(str(before["path"]), str(self.ws.root / "builds" / name))
            except duckdb.Error as e:  # a build made by an older version of the engine may lack what is compared
                self.progress(f"The last build could not be compared: {e}")
        with self.ws.db() as c:
            if report:
                c.execute(
                    "INSERT OR REPLACE INTO changes VALUES(?,?,?)", (name, before["created_at"], json.dumps(report))
                )
            c.execute(
                "INSERT INTO builds(created_at,file,summary) VALUES(?,?,?)", (now(), name, json.dumps(self.summary))
            )
        self.ws.tidy()
        return self.summary

    # ---- 1. tables in grids ------------------------------------------------
    def find_parts(self) -> None:
        srcs = {
            s["sha"]: s
            for s in self.ws.rows("SELECT * FROM sources WHERE status IN ('parsed','empty') ORDER BY id DESC")
        }
        grids = self.ws.rows("SELECT * FROM grids ORDER BY sha, idx")
        grids.sort(key=lambda g: (srcs[g["sha"]]["path"], g["idx"]) if g["sha"] in srcs else ("", 0))
        for g in grids:
            src = srcs.get(g["sha"])
            if not src:
                continue
            meta = json.loads(g["meta"])
            g["file"] = str(self.ws.root / "grids" / f"{g['id']}.parquet")
            g["meta"] = meta
            where = f"{src['path']}" + (f" › {g['sheet']}" if g["sheet"] else "")
            g["where"] = where
            if meta.get("error"):
                self.review(
                    "sheet_error",
                    g["id"],
                    f"Could not read {where}",
                    meta["error"],
                    "Open the file, re-save it and add it again.",
                )
            if meta.get("uncached_formulas"):
                self.review(
                    "uncached_formulas",
                    g["id"],
                    f"Formulas without saved results in {where}",
                    f"{meta['uncached_formulas']} formulas have no stored value, so those cells are empty.",
                    "Open and save the workbook in Excel, then add it again.",
                    meta["uncached_formulas"],
                )
            if meta.get("error_cells"):
                self.review(
                    "formula_errors",
                    g["id"],
                    f"Failed formulas in {where}",
                    f"{meta['error_cells']:,} cells show an error such as #REF! or #N/A instead of a value. In number and "
                    "date columns they are empty and listed with the cells that could not be read.",
                    "Correct the workbook if those values matter.",
                    meta["error_cells"],
                )
            self.comments += [(src["path"], g["sheet"], cell, said) for _, cell, said in meta.get("comments", [])]
            if meta.get("undecodable_rows"):
                self.review(
                    "encoding",
                    g["id"],
                    f"Unreadable characters in {where}",
                    "Some bytes do not match the file's text encoding.",
                    "Check the affected names.",
                    meta["undecodable_rows"],
                )
            if meta.get("uneven_rows"):
                self.review(
                    "uneven_rows",
                    g["id"],
                    f"Some lines are too short in {where}",
                    "At least one line has fewer columns than the rest, often because a line break was published inside "
                    "a value. Its missing columns are empty.",
                    "Nothing, unless those records matter.",
                    1,
                )
            if meta.get("deleted_rows"):
                self.review(
                    "deleted_rows",
                    g["id"],
                    f"{len(meta['deleted_rows']):,} deleted records in {where}",
                    "The program that saved this file marked them as deleted without removing them. They are set aside.",
                    "Nothing, unless they should not have been deleted.",
                    len(meta["deleted_rows"]),
                )
            if meta.get("memo_columns"):
                self.review(
                    "memo_columns",
                    g["id"],
                    f"Long notes are missing from {where}",
                    f"{', '.join(meta['memo_columns'])} are kept in a second file (.dbt or .fpt) that is not read. The "
                    "columns hold its page numbers.",
                    "Save the table as CSV if the notes matter.",
                    g["nrows"],
                )
            if meta.get("stood_up"):
                self.review(
                    "stood_up",
                    g["id"],
                    f"{where} is too wide for a table",
                    f"No database takes more than {readers.WIDEST:,} columns, so each value is a record of its own that "
                    "says which row and column it came from.",
                    "Nothing. Filter by source_row or source_column to find a value.",
                    g["nrows"],
                )
            if meta.get("auto"):
                self.auto_pages[
                    (src["path"].split("/")[1] if "/" in src["path"] else src["path"], meta["auto"]["kind"])
                ].append(g)
            if meta.get("unsure"):
                rows = dict(
                    self.con.execute(
                        f"SELECT _row, _page FROM '{readers.sql_str(self.ws.root / 'grids' / (g['id'] + '.parquet'))}'"
                    ).fetchall()
                )
                said = {(r, c): s for r, c, s in meta["unsure"]}
                texts = self.con.execute(
                    "SELECT * EXCLUDE (_page, _parent) FROM "
                    f"'{readers.sql_str(self.ws.root / 'grids' / (g['id'] + '.parquet'))}' "
                    f"WHERE _row IN ({', '.join(str(r) for r in sorted({r for r, _ in said}))}) ORDER BY _row"
                ).fetchall()
                self.review(
                    "ocr_unsure",
                    g["id"],
                    f"{len(said):,} uncertain readings in {where}",
                    f"This was read from a picture. On average the reader was {meta['ocr_mean']:.0%} sure of a cell; "
                    "the cells listed are below 85%.",
                    "Compare them with the page. Open a record to see it.",
                    len(said),
                    [
                        f"page {rows[t[0]]}, line {t[0]}: {t[c + 1]} ({s:.0%})"
                        for t in texts
                        for (r, c), s in sorted(said.items())
                        if r == t[0]
                    ],
                )
            if meta.get("pages_without_tables"):
                self.review(
                    "pdf_pages",
                    g["id"],
                    f"Pages without tables in {where}",
                    f"Pages {meta['pages_without_tables']} contain text but no table, so nothing was "
                    "extracted from them.",
                    "Check whether those pages hold records.",
                    len(meta["pages_without_tables"]),
                )
            if not g["nrows"]:
                continue
            if meta.get("header"):
                w = len(meta["header"])
                found = (
                    [regions.Region(0, None, 1, g["nrows"], list(range(w)), regions.unique_names(meta["header"]))]
                    if w
                    else []
                )
                header_cells = None
            else:
                full = g["nrows"] <= regions.FULL_SCAN_ROWS
                t = (
                    pq.read_table(g["file"])
                    if full
                    else self.con.cursor()
                    .sql(f"SELECT * FROM '{readers.sql_str(g['file'])}' ORDER BY _row LIMIT 300")
                    .to_arrow_table()
                )
                data = (
                    list(zip(*(t.column(i).to_pylist() for i in range(3, t.num_columns)))) if t.num_columns > 3 else []
                )
                src_no = t.column("_row").to_pylist()
                last = self.con.execute(f"SELECT max(_row) FROM '{readers.sql_str(g['file'])}'").fetchone()[0]
                rows = [list(r) for r in data]
                used = set()
                if not full:
                    ask = ", ".join(f"count(c{i})" for i in range(g["ncols"]))
                    row = self.con.execute(f"SELECT {ask} FROM '{readers.sql_str(g['file'])}'").fetchone()
                    used = {i for i, n in enumerate(row) if n}
                found = regions.find(rows, src_no, meta, g["nrows"], last, used)
                pos = {n: i for i, n in enumerate(src_no)}
                header_cells = {r.idx: [rows[pos[r.header_row]][c] for c in r.cols] for r in found if r.header_row}
            before = len(self.parts)
            for r in found:
                st = regions.row_status_sql(
                    r,
                    meta.get("sum_rows") or [],
                    header_cells.get(r.idx) if header_cells else None,
                    meta.get("edge_rows") or [],
                )
                if meta.get("header"):
                    st = "'record'"
                if gone := meta.get("deleted_rows"):
                    st = f"CASE WHEN _row IN ({','.join(map(str, gone))}) THEN 'deleted' ELSE {st} END"
                self.parts.append(Part(f"{g['id']}_{r.idx}", g, src, r, st))
            self.unplaced.append({"grid": g, "parts": self.parts[before:]})
        for (site, kind), gs in self.auto_pages.items():
            n = sum(g["nrows"] for g in gs)
            self.review(
                "web_page",
                f"{site}|{kind}",
                f"Check what was read from {site}",
                f"Found automatically, because there is no ordinary table: {n} {'repeated item' if kind == 'items' else 'article'}"
                f"{'' if n == 1 else 's'} on {len(gs)} page{'' if len(gs) == 1 else 's'}.",
                "Look at a few rows. To take different fields, ask the assistant to read the page.",
                n,
                {"pages": [g["where"] for g in gs]},
            )
        self.per_grid = Counter(p.grid["id"] for p in self.parts)

    def body(self, p: Part, extra: str = "") -> str:
        """Rows of one table, labelled."""
        cols = ", ".join(f"c{c}" for c in p.region.cols)
        nonempty = regions.joined([f"c{c} IS NOT NULL" for c in p.region.cols], "OR")
        multi = self.per_grid[p.grid["id"]] > 1
        side = f" AND ({nonempty})" if multi else ""
        return (
            f"(SELECT _row, _page, _parent, {cols}, {p.status_sql} AS _status "
            f"FROM '{readers.sql_str(p.path)}' WHERE _row BETWEEN {p.region.first} AND {p.region.last}{side}{extra})"
        )

    # ---- 2. types ----------------------------------------------------------
    def type_columns(self) -> None:
        # A profile depends only on the stored file and the engine's own rules, so it is reused between builds.
        rules = h(*(Path(m.__file__).read_text(encoding="utf-8") for m in (typing_, regions)))
        sig = {p.id: h(rules, p.status_sql, p.region, self.per_grid[p.grid["id"]]) for p in self.parts}
        cache = {r["part"]: r for r in self.ws.rows("SELECT * FROM profiles")}
        todo = []
        for p in self.parts:
            hit = cache.get(p.id)
            if hit and hit["sig"] == sig[p.id]:
                p.counts, stats = json.loads(hit["counts"]), json.loads(hit["stats"])
                p.kinds = [decide(s, semantics.phrase(n)) for s, n in zip(stats, p.region.names)]
            else:
                todo.append(p)
        if todo:
            local = threading.local()

            def connection():
                if not hasattr(local, "con"):
                    local.con = self.con.cursor()
                    for m in MACROS:
                        local.con.execute(m)
                return local.con

            def work(p: Part) -> list[tuple]:
                con = connection()
                # Only the rows left out are written down: a copy of a very long table does not fit in memory.
                body = self.body(p)
                con.execute(
                    f"CREATE OR REPLACE TEMP TABLE _t_left AS SELECT _row, _status FROM {body} WHERE _status!='record'"
                )
                counts = dict(con.execute("SELECT _status, count(*) FROM _t_left GROUP BY 1").fetchall())
                n = con.execute(f"SELECT count(*) FROM {body}").fetchone()[0] - sum(counts.values())
                if n:
                    counts["record"] = n
                kept = (
                    self.body(p, " AND _row NOT IN (SELECT _row FROM _t_left)") if counts.keys() - {"record"} else body
                )
                stats = profile(con, kept, [f"c{c}" for c in p.region.cols], n)
                return [(p, counts, stats)]

            def work_many(some: list[Part]) -> list[tuple]:
                """Small tables cost more to ask about than to read, so they are typed in one query together."""
                con = connection()
                con.execute("CREATE OR REPLACE TEMP TABLE _t_pile(part INT, _status VARCHAR, vals VARCHAR[])")
                for i, p in enumerate(some):
                    vals = ", ".join(f"c{c}" for c in p.region.cols)
                    con.execute(f"INSERT INTO _t_pile SELECT {i}, _status, [{vals}] FROM {self.body(p)}")
                counts: dict[int, dict] = defaultdict(dict)
                for i, status, n in con.execute("SELECT part, _status, count(*) FROM _t_pile GROUP BY 1, 2").fetchall():
                    counts[i][status] = n
                con.execute("DELETE FROM _t_pile WHERE _status != 'record'")
                stats = profile_many(con, "_t_pile", {i: len(p.region.cols) for i, p in enumerate(some)})
                return [(p, counts[i], stats[i]) for i, p in enumerate(some)]

            failed: list[tuple[Part, str]] = []

            def careful(some: list[Part]) -> list[tuple]:
                """One table that cannot be worked out never stops the others."""
                try:
                    return work_many(some) if len(some) > 1 or some[0] not in large else work(some[0])
                except duckdb.Error as e:
                    if len(some) == 1:
                        failed.append((some[0], str(e).splitlines()[0]))
                        return []
                    return [r for p in some for r in careful([p])]

            saved = []
            with ThreadPoolExecutor(min(8, os.cpu_count() or 1)) as pool:
                small = [p for p in todo if p.region.last - p.region.first < 2 * SAMPLE]
                piles = [small[i : i + 100] for i in range(0, len(small), 100)]
                large = [p for p in todo if p.region.last - p.region.first >= 2 * SAMPLE]
                results = (r for rs in pool.map(careful, [*piles, *([p] for p in large)]) for r in rs)
                for i, (p, counts, stats) in enumerate(results, 1):
                    p.counts = counts
                    p.kinds = [decide(s, semantics.phrase(n)) for s, n in zip(stats, p.region.names)]
                    saved.append((p.id, sig[p.id], json.dumps(counts), json.dumps(stats)))
                    if i % 200 == 0:
                        self.progress(f"Typing columns {i}/{len(todo)}")
            with self.ws.db() as c:
                c.executemany("INSERT OR REPLACE INTO profiles VALUES(?,?,?,?)", saved)
            for p, why in failed:
                self.parts.remove(p)
                self.review(
                    "file",
                    p.id,
                    f"A table in {p.grid['where']} could not be read",
                    why,
                    "Its rows are kept with the rows that are outside any table. Every other table was loaded.",
                    p.region.last - p.region.first + 1,
                )
        keep = []
        for p in self.parts:
            # Unnamed columns with nothing in them are layout, not data.
            real = [
                i
                for i, (k, n) in enumerate(zip(p.kinds, p.region.names))
                if not (k.kind == "empty" and n.startswith("column "))
            ]
            p.region.cols = [p.region.cols[i] for i in real]
            p.region.names = [p.region.names[i] for i in real]
            p.kinds = [p.kinds[i] for i in real]
            if p.region.cols:
                keep.append(p)
        keep = self._settings(keep)
        self.parts = keep
        kept = {p.id for p in keep}
        for u in self.unplaced:
            u["parts"] = [p for p in u["parts"] if p.id in kept]

    def _settings(self, parts: list[Part]) -> list[Part]:
        """A few cells without headings, in a workbook that also holds a real table, are the settings or notes of a
        report. They are kept with the rows outside tables rather than becoming tables of their own."""
        biggest: dict[str, int] = defaultdict(int)
        for p in parts:
            biggest[p.grid["sha"]] = max(biggest[p.grid["sha"]], p.counts.get("record", 0))
        few = lambda p: p.counts.get("record", 0) <= 3 and "no_header" in p.region.issues
        return [p for p in parts if not (few(p) and biggest[p.grid["sha"]] >= 20)]

    # ---- 3. layouts and datasets -------------------------------------------
    def group(self) -> None:
        fams: dict[str, list[Part]] = defaultdict(list)
        printed = [p for p in self.parts if p.grid["kind"] in ("pdf", "image")]
        if printed:
            proper = dict(semantics.WRITTEN)
            for p in self.parts:
                if p.grid["kind"] not in ("pdf", "image"):
                    proper |= {semantics.squeeze(n): n for n in p.region.names}
            for p in printed:
                p.region.names = semantics.mend(p.region.names, proper)
        for p in self.parts:
            headerless = "no_header" in p.region.issues
            sig = [semantics.phrase(n) for n in p.region.names]
            p.family = h(
                p.grid["sheet"] if p.grid["kind"] in NESTED else "",
                *sig,
                *([k.kind for k in p.kinds] if headerless else []),
                *([p.id] if headerless and len(sig) < 3 else []),
                *(
                    []
                    if sum(semantics.telling(semantics.slug(n)) for n in p.region.names) >= min(2, len(sig))
                    else [_called(p)]  # headings such as x and n are in many lists, so what the file is called counts
                ),
            )
            fams[p.family].append(p)
        order = sorted(fams, key=lambda f: (-len(fams[f]), fams[f][0].grid["where"], f))
        for f in order:
            members = fams[f]
            # Layout-wide types: an empty or odd month must not change what a column means.
            kinds = []
            for i in range(len(members[0].region.names)):
                ks = [m.kinds[i] for m in members if m.kinds[i].kind != "empty"]
                kinds.append(max(ks, key=lambda k: sum(x.kind == k.kind for x in ks)).kind if ks else "empty")
            keys, how, conflicts = semantics.map_columns(members[0].region.names, kinds, self.dec["map_column"], f)
            for m in members:
                m.keys, m.how = keys, how
            for c in conflicts:
                self.review(
                    "mapping_conflict",
                    f"{f}|{c}",
                    "Two readings of a column",
                    c,
                    "Kept under its own name. Map it if you know better.",
                    len(members),
                    {"example": members[0].grid["where"]},
                )
            if "no_header" in members[0].region.issues:
                self.review(
                    "no_header",
                    f,
                    f"No header row in {members[0].grid['where']}",
                    "The first row looks like data, so columns were numbered.",
                    "Name the columns.",
                    sum(m.counts.get("record", 0) for m in members),
                    {"columns": members[0].region.names},
                )
        self._publisher_dates(order, fams)
        for f in order:
            self._date_order(f, fams[f])
        self._one_question()

        leader: dict[str, str] = {}
        groups: dict[str, list[str]] = {}
        decided = self.dec["merge_families"]
        means = {}
        for f in order:
            places = [Path(p.source["path"].split("!")[-1]).stem + " " + (p.grid["sheet"] or "") for p in fams[f]]
            means[f] = semantics.record_kind(fams[f][0].kind_map, places)
        files = {f: {p.source["id"] for p in fams[f]} for f in order}
        about = self._named_tables(fams)
        by_kind: dict[str, list[tuple[str, float]]] = defaultdict(list)
        for f in order:
            a = fams[f][0]
            best: tuple[float, str, list[str]] = (0.0, "", [])
            same = None  # a group whose rows record the same thing under other column names
            forced = None
            for g in groups:
                b = fams[g][0]
                verdicts = [decided.get("|".join(sorted((f, x)))) for x in groups[g]]
                if True in verdicts:
                    forced = g
                    break
                if False in verdicts:
                    continue
                if a.grid["kind"] == b.grid["kind"] and a.grid["kind"] in NESTED and a.grid["sheet"] != b.grid["sheet"]:
                    continue  # nested JSON lists are different things even if fields look alike
                if any("no_header" in x.region.issues for x in (a, b)):
                    continue
                if about[f] and any(about[x] and not about[f] & about[x] for x in groups[g]):
                    continue  # customers and suppliers, however alike their columns are
                s, shared = max(
                    (semantics.similarity(a.kind_map, fams[x][0].kind_map) for x in groups[g]), key=lambda t: t[0]
                )
                if s > best[0]:
                    best = (s, g, shared)
                if means[f] and not same and means[f] == means[g] and not any(files[f] & files[x] for x in groups[g]):
                    same = (g, s)
            s, g, shared = best
            tell, need = sum(map(semantics.telling, shared)), min(2, len(a.keys))
            if not forced and s < MERGE_AT:
                forced = self._successor(f, groups, fams, decided) or self._continued(f, groups, fams, decided, about)
            if forced:
                leader[f] = forced
            elif g and s >= self._enough(a, fams[g][0], shared) and len(shared) >= min(3, len(a.keys)) and tell >= need:
                leader[f] = g
            elif g and tell >= need and self._taught(f, g, s, groups[g], fams):
                leader[f] = g
            elif same:
                leader[f] = same[0]
                by_kind[same[0]].append((f, same[1]))
            else:
                leader[f] = f
                loose = (
                    any(x.grid["kind"] in PRINTED or x.source["ext"] in ("docx", "doc") for x in (a, fams[g][0]))
                    if g
                    else False
                )
                if s >= (MERGE_AT if loose else SUGGEST_AT) and tell >= 2:
                    pair = "|".join(sorted((f, g)))
                    self.review(
                        "group",
                        pair,
                        "Possibly the same kind of data",
                        f"{a.grid['where']} and {fams[g][0].grid['where']} share {', '.join(shared)} "
                        f"(similarity {s:.0%}, automatic merge needs {MERGE_AT:.0%}).",
                        "Compare the two layouts before combining them.",
                        sum(m.counts.get("record", 0) for m in fams[f]),
                        {"a": a.region.names, "b": fams[g][0].region.names},
                        [
                            dict(label="Combine", kind="merge_families", key=pair, value=True),
                            dict(label="Keep separate", kind="merge_families", key=pair, value=False),
                        ],
                    )
            groups.setdefault(leader[f], []).append(f)
        for g, joined in by_kind.items():
            self._explain_kind(g, joined, groups[g], fams)
        self.datasets: dict[str, list[Part]] = {}
        reserved = {
            r[0]
            for r in self.con.execute(
                "SELECT keyword_name FROM duckdb_keywords() WHERE keyword_category != 'unreserved'"
            ).fetchall()
        }
        self.kinds_of: set[str] = set()  # tables whose records were recognised for what they record
        self.folders: set[str] = set()  # tables that mix publishers, so each row says which folder it came from
        lists = Counter(
            s.split(".")[-1] for s in {p.grid["sheet"] or "" for p in self.parts if p.grid["kind"] in NESTED}
        )
        for lead, fs in groups.items():
            self._same_spelling([fams[f] for f in fs])
            parts = [p for f in fs for p in fams[f]]
            hints = []
            for p in parts:
                if p.grid["kind"] in NESTED and p.grid["sheet"]:
                    last = p.grid["sheet"].split(".")[-1]
                    alone = lists[last] == 1
                    hints.append(last if alone else p.grid["sheet"].replace(".", "_"))
                elif p.grid["kind"] in NESTED and "ocid" in p.keys:
                    hints.append("notices")  # Open Contracting data: one record per procurement
                else:
                    outer, *_, inner = p.source["path"].split("!") * 2
                    full, outer = Path(inner), Path(outer)
                    options = [full.stem, p.grid["sheet"] or "", full.parent.name, outer.name.split(".")[0]]
                    options.append(outer.parent.name)
                    hints.append(next((o for o in options if semantics.dataset_name([o], "")), ""))
            name = semantics.slug(semantics.dataset_name(hints, "dataset"), "dataset")
            if means[lead]:
                name = means[lead]
            elif any(re.fullmatch(r"(sum|count|average) of .+", semantics.phrase(n)) for n in parts[0].region.names):
                name = f"{name}_summary"  # a pivot table: totals of records that are usually listed elsewhere
            if name in reserved:
                name = f"{name}_data"
            if name in RESERVED:
                name = f"source_{name}"
            base, i = name, 2
            while name in self.datasets:
                name, i = f"{base}_{i}", i + 1
            self.datasets[name] = parts
            for p in parts:
                p.dataset = name
            if means[lead]:
                self.kinds_of.add(name)
            if means[lead] and len({_folder(p) for p in parts}) > 1 and "source_folder" not in parts[0].keys:
                self.folders.add(name)
        self._equivalents()

    def _named_tables(self, fams: dict[str, list[Part]]) -> dict[str, set]:
        """In a folder or workbook where every file or sheet has a name of its own and most have columns of their own,
        each is one table of a database. Returns {layout: names}, empty for layouts found anywhere else."""
        places: dict[str, dict[str, set]] = defaultdict(lambda: defaultdict(set))
        sheets = Counter(p.source["id"] for p in self.parts if p.grid["kind"] not in NESTED)
        at: dict[str, tuple[str, str]] = {}
        for f, members in fams.items():
            for p in members:
                inside = sheets[p.source["id"]] > 1
                name = (p.grid["sheet"] or "") if inside else Path(p.source["path"].split("!")[-1]).stem
                if re.search(r"\d", name):
                    name = ""  # numbered or dated, so one of a series
                words = semantics.dataset_name([name], "")
                at[p.id] = (p.source["path"] if inside else _folder_path(p), words and semantics.squeeze(name))
                places[at[p.id][0]][at[p.id][1]].add(f)
        tables = set()
        for place, names in places.items():
            alone = [n for n, fs in names.items() if n]
            layouts = {f for fs in names.values() for f in fs}
            if len(alone) >= 4 and len(names.get("", ())) <= len(alone) and len(layouts) >= 0.6 * len(names):
                tables.add(place)
        return {
            f: {at[p.id] for p in members} if all(at[p.id][0] in tables for p in members) else set()
            for f, members in fams.items()
        }

    def _gather_notes(self) -> None:
        """Many notes of one kind read as one note that lists every case."""
        kinds: dict[str, list[dict]] = defaultdict(list)
        for r in self.reviews.values():
            if r["options"] == "[]":
                kinds[r["kind"]].append(r)
        for kind, rs in kinds.items():
            if len(rs) <= 5 or kind not in GATHERED:
                continue
            gone = {id(r) for r in rs}
            self.reviews = {k: v for k, v in self.reviews.items() if id(v) not in gone}
            rs.sort(key=lambda r: (-r["affected"], r["title"]))
            self.review(
                kind,
                "all",
                GATHERED[kind].format(n=f"{len(rs):,}"),
                rs[0]["why"],
                rs[0]["recommend"],
                sum(r["affected"] for r in rs),
                [r["title"] for r in rs],
            )

    def _explain_kind(self, lead: str, joined: list, members: list[str], fams: dict) -> None:
        """Layouts put together for what a row means, not for matching names: say why, and allow taking one out."""
        money = {k: sum(k in fams[f][0].keys for f in members) for k in semantics.MONEY}
        uses = ", ".join(f"{k} in {n} of {len(members)}" for k, n in money.items() if n)
        records = lambda f: sum(m.counts.get("record", 0) for m in fams[f])
        folders = [_folder(fams[f][0]) for f, _ in joined]
        plain = all(folders) and len(set(folders)) == len(folders)
        label = lambda f: _folder(fams[f][0]) if plain else Path(fams[f][0].grid["where"]).name
        self.review(
            "same_kind",
            lead,
            "Payment lists with different columns were combined",
            f"{len(joined)} more layouts joined {fams[lead][0].grid['where']} because each row has a supplier, an "
            f"amount, a date or period and a spending category. Amounts were not mixed: {uses} layouts.",
            "Take out any layout that is not a list of payments. Do not add up one amount column alone.",
            sum(records(f) for f, _ in joined),
            [f"{fams[f][0].grid['where']} (column names {s:.0%} alike)" for f, s in joined],
            [
                dict(
                    label=f"Keep {label(f)} separate",
                    kind="merge_families",
                    key="|".join(sorted((f, lead))),
                    value=False,
                )
                for f, _ in joined
            ],
        )

    def _same_spelling(self, families: list[list[Part]]) -> None:
        """sub_section and subsection are one name. Real spelling differences are only suggested."""
        first: dict[str, str] = {}
        for members in families:
            keys, how = list(members[0].keys), list(members[0].how)
            for i, k in enumerate(keys):
                use = first.setdefault(k.replace("_", ""), k)
                if use != k and use not in keys and how[i] != "decision":
                    keys[i], how[i] = use, "spelling"
            for m in members:
                m.date_source = {keys[m.keys.index(k)]: v for k, v in m.date_source.items() if k in m.keys}
                m.keys, m.how = keys, how

    def _values(self, p: Part, i: int) -> set[str]:
        if (p.id, i) in self.seen_values:
            return self.seen_values[p.id, i]
        c = f"c{p.region.cols[i]}"
        got = self.con.execute(
            f"SELECT DISTINCT lower(trim({c})) FROM {self.body(p)} WHERE _status='record' AND NOT blank({c}) "
            "ORDER BY 1 LIMIT 5000"
        )
        got = self.seen_values[p.id, i] = {v for (v,) in got.fetchall()}
        return got

    def _alike(self, a: Part, i: int, b: Part, j: int) -> bool:
        if "integer" in (a.kinds[i].kind, b.kinds[j].kind):
            return False  # small whole numbers agree by chance
        x, y = self._values(a, i), self._values(b, j)
        return min(len(x), len(y)) >= 2 and len(x & y) >= 0.5 * min(len(x), len(y))

    def _same_values(self, a: Part, i: int, b: Part, j: int) -> bool:
        """The same without any help from place or name, so a few words such as yes and no are not enough."""
        few = min(len(self._values(a, i)), len(self._values(b, j)))
        both = len(self._values(a, i) & self._values(b, j))
        return self._alike(a, i, b, j) and (few >= 10 or few >= 3 and both >= 0.8 * few)

    def _successor(self, f: str, groups: dict, fams: dict, decided: dict) -> str | None:
        """One publisher's list after it renamed some headings: as many columns, in the same places, and each renamed
        one holds the same values as before. All of it has to agree, or the layouts are only suggested."""
        a = fams[f][0]
        n = len(a.keys)
        if n < 5 or "no_header" in a.region.issues or a.grid["kind"] in NESTED:
            return None
        for g, members in groups.items():
            for x in members:
                b = fams[x][0]
                if len(b.keys) != n or _folder_path(b) != _folder_path(a) or "no_header" in b.region.issues:
                    continue
                if decided.get("|".join(sorted((f, x)))) is False or b.grid["kind"] in NESTED:
                    continue
                differ = [i for i in range(n) if a.keys[i] != b.keys[i]]
                if not differ or len(differ) > n / 2 or any(a.keys[i] in b.keys or b.keys[i] in a.keys for i in differ):
                    continue
                one = lambda p, fam: sum(semantics._family(k.kind) == fam for k in p.kinds) == 1
                known = {"empty"}
                for i in differ:
                    ka, kb = a.kinds[i].kind, b.kinds[i].kind
                    fam = semantics._family(ka)
                    if known & {ka, kb} or fam != semantics._family(kb):
                        break
                    if fam == "date" and one(a, fam) and one(b, fam):
                        continue
                    if fam == "number" and set(a.keys[i].split("_")) & set(b.keys[i].split("_")):
                        continue
                    if not self._alike(a, i, b, i):
                        break
                else:
                    renamed = [f"{a.region.names[i]} = {b.region.names[i]}" for i in differ]
                    for m in fams[f]:
                        m.keys, m.how = [*m.keys], [*m.how]
                        m.date_source = {b.keys[a.keys.index(k)]: v for k, v in m.date_source.items()}
                    keys = [*b.keys]
                    for m in fams[f]:
                        for i in differ:
                            m.keys[i], m.how[i] = keys[i], "same place and values"
                    pair = "|".join(sorted((f, x)))
                    self.review(
                        "same_layout",
                        pair,
                        f"Renamed headings were recognised in {a.grid['where']}",
                        f"It has the same {n} columns in the same order as {b.grid['where']}, from the same folder, and "
                        "the renamed ones hold the same values.",
                        "Nothing, unless they are different lists.",
                        sum(m.counts.get("record", 0) for m in fams[f]),
                        renamed,
                        [dict(label="Keep separate", kind="merge_families", key=pair, value=False)],
                    )
                    return g
        return None

    def _continued(self, f: str, groups: dict, fams: dict, decided: dict, about: dict) -> str | None:
        """One publisher's list whose headings, order and number of columns changed. Within a folder, most columns of
        the smaller layout must have a counterpart in the other, by name or by what they hold."""
        a = fams[f][0]
        plain = lambda p: "no_header" not in p.region.issues and p.grid["kind"] not in NESTED
        if a.grid["kind"] in NESTED:
            return None
        sources = lambda x: {p.source["id"] for p in fams[x]}
        words = lambda p: set((_called(p) or "").split("_"))
        numbers = lambda p: re.findall(r"\d{4,}", Path(p.source["path"].split("!")[-1]).stem)
        report = lambda p: p.grid["kind"] in PRINTED or p.source["ext"] in ("docx", "doc")
        here = [p for p in self.parts if _folder_path(p) == _folder_path(a)]
        names = {_called(p) for p in here}
        collection = len(names) >= 8 and len(names) >= 0.5 * len({p.source["id"] for p in here})
        best: tuple[float, str, str, list] | None = None
        for g, members in groups.items():
            if any(decided.get("|".join(sorted((f, x)))) is False or sources(f) & sources(x) for x in members):
                continue  # sheets beside each other in one workbook are kept apart by whoever made it
            if about[f] and any(about[x] and not about[f] & about[x] for x in members):
                continue
            for x in members:
                b = fams[x][0]
                if _folder_path(a) != _folder_path(b) or plain(a) != plain(b) or b.grid["kind"] in NESTED:
                    continue
                if collection and not words(a) & words(b) or (words(a) ^ words(b)) & VERSIONS:
                    continue
                if numbers(a) and numbers(a) == numbers(b) and words(a) != words(b):
                    continue  # two files on the same days under two names hold two things
                if not plain(a):  # lists without headings: the same columns in the same places
                    n = len(a.keys)
                    if n < 3 or [semantics._family(k.kind) for k in a.kinds] != [
                        semantics._family(k.kind) for k in b.kinds
                    ]:
                        continue
                    held = sum(self._same_values(a, i, b, i) for i in range(n))
                    if held >= max(2, 0.5 * n) and (not best or held / n > best[0]):
                        best = (held / n, g, x, list(zip(a.keys, b.keys)))
                    continue
                at = lambda p, k: p.keys.index(k)
                pairs = semantics.align(
                    a.kind_map, b.kind_map, lambda i, j, b=b: self._same_values(a, at(a, i), b, at(b, j))
                )
                count = lambda p: sum(k not in semantics.WRAPPER and not semantics.dated(k) for k in p.keys)
                few, many = sorted((count(a), count(b)))
                tell = sum(semantics.telling(i) or semantics.telling(j) for i, j in pairs)
                periods = few == many == len(pairs) and _called(a) == _called(b) and (len(a.keys) > few < len(b.keys))
                # Small tables inside reports share headings such as action, outcome and date without being one list.
                most = 5 if report(a) and report(b) else 3
                if periods or (
                    len(pairs) >= most and tell >= 2 and len(pairs) >= 0.6 * few and len(pairs) >= 0.4 * many
                ):
                    score = len(pairs) / max(many, 1)
                    if not best or score > best[0]:
                        best = (score, g, x, pairs)
        if not best:
            return None
        score, g, x, pairs = best
        b, named = fams[x][0], dict(pairs)
        # A heading that moves to another column's name must not meet a column that already has it.
        free = lambda k, v: v == k or v not in a.keys or v in named and named[v] != v
        named = {k: v for k, v in pairs if v != k and free(k, v)}
        renamed = [f"{a.region.names[a.keys.index(k)]} = {b.region.names[b.keys.index(v)]}" for k, v in named.items()]
        for m in fams[f]:
            m.date_source = {named.get(k, k): v for k, v in m.date_source.items()}
            m.how = ["name or values" if k in named else h_ for k, h_ in zip(m.keys, m.how)]
            m.keys = [named.get(k, k) for k in m.keys]
        pair = "|".join(sorted((f, x)))
        self.review(
            "same_layout",
            pair,
            f"{a.grid['where']} was joined to an earlier layout of its list",
            f"It is in the same folder as {b.grid['where']}, and {len(pairs)} columns have a counterpart there."
            + (f" Renamed: {'; '.join(renamed)}." if renamed else ""),
            "Nothing, unless it is a different list.",
            sum(m.counts.get("record", 0) for m in fams[f]),
            {"a": a.region.names, "b": b.region.names},
            [dict(label="Keep separate", kind="merge_families", key=pair, value=False)],
        )
        return g

    def _taught(self, f: str, g: str, s: float, group: list[str], fams: dict[str, list[Part]]) -> bool:
        """A person has said that a list goes on although its columns changed. A later change to that list, in the same
        folder and no greater than the one they approved, is not asked again. It is listed and can be undone."""
        place = lambda x: _folder_path(fams[x][0])
        kinds = lambda x: fams[x][0].kind_map
        for pair, yes in self.dec["merge_families"].items():
            x, _, y = pair.partition("|")
            if not yes or x not in fams or y not in fams or not {x, y} & set(group):
                continue
            if place(x) == place(y) == place(f) and s >= semantics.similarity(kinds(x), kinds(y))[0]:
                a, b = (fams[k][0] for k in (f, g))
                key = "|".join(sorted((f, g)))
                self.review(
                    "same_layout",
                    key,
                    f"Another layout of {_called(b) or 'a list'} was joined to it",
                    f"You combined two layouts of this list before. {a.grid['where']} is in the same folder and at least "
                    "as similar as those were.",
                    "Nothing, unless it is a different list.",
                    sum(m.counts.get("record", 0) for m in fams[f]),
                    {"a": a.region.names, "b": b.region.names},
                    [dict(label="Keep separate", kind="merge_families", key=key, value=False)],
                )
                return True
        return False

    def _enough(self, a: Part, b: Part, shared: list[str]) -> float:
        """Lists from two places under two names must agree nearly in full: a table of regions and one of towns share
        every measure and are still two tables."""
        apart = _folder_path(a) != _folder_path(b) and _called(a) != _called(b)
        return 0.8 if apart and sum(k in semantics.CONCEPTS for k in shared) < 3 else MERGE_AT

    def _publisher_dates(self, order: list[str], fams: dict[str, list[Part]]) -> None:
        """A publisher writes dates one way. Its other files settle the ones that could be read both ways; so does a
        month in the file's name, when only one reading puts the dates in that month."""
        ways: dict[str, set[str]] = defaultdict(set)
        unsure = []
        for f in order:
            for p in fams[f]:
                for i, k in enumerate(p.kinds):
                    if k.fmt == "ambiguous":
                        unsure.append((p, i))
                    elif (way := k.fmt.removesuffix("+serial")) in ("dmy", "mdy"):
                        ways[_folder_path(p)].add(way)
        proven = set().union(*ways.values())
        for p, i in unsure:
            way = self._named_month(p, i)
            said = "the month in the file name"
            if not way and (way := self._first_of_month(p, i)):
                said = "most dates are the first of a month"
            if not way and len(ways[_folder_path(p)]) == 1 and _folder(p):
                (way,) = ways[_folder_path(p)]
                said = "other files in this folder"
            if not way and len(proven) == 1 and sum(map(bool, ways.values())) >= 3:
                (way,) = proven
                said = "every other file that shows it"
            if way:
                p.kinds[i] = Kind(p.kinds[i].kind, way)
                p.date_source[p.keys[i]] = said

    def _first_of_month(self, p: Part, i: int) -> str | None:
        """1/1/85, 2/1/85 and so on for years is one figure a month. Read the other way, all of it happened in January."""
        c = f"c{p.region.cols[i]}"
        a, b, months_a, months_b, years = self.con.execute(
            "SELECT avg((a = 1)::INT), avg((b = 1)::INT), count(DISTINCT a), count(DISTINCT b), count(DISTINCT y) FROM "
            "(SELECT x[1]::INT AS a, "
            f"x[2]::INT AS b, x[3] AS y FROM (SELECT regexp_extract_all({c}, '\\d+') AS x FROM {self.body(p)} "
            f"WHERE _status='record' AND regexp_matches(trim({c}), '{typing_.SLASHED}')))"
        ).fetchone()
        if years < 2:
            return None  # and a few other days among them do not change what the many firsts say
        if b >= 0.6 and a <= 0.3 and months_a >= 4:
            return "mdy"
        return "dmy" if a >= 0.6 and b <= 0.3 and months_b >= 4 else None

    def _named_month(self, p: Part, i: int) -> str | None:
        name = Path(p.source["path"].split("!")[-1]).stem + " " + (p.grid["sheet"] or "")
        found = {
            (int(y) if len(y) == 4 else 2000 + int(y), MONTHS.index(m.lower()[:3]) + 1)
            for m, y in NAMED_MONTH.findall(name)
        }
        if len(found) != 1:
            return None
        year, month = found.pop()
        c = f"c{p.region.cols[i]}"
        share = []
        for way in ("dmy", "mdy"):
            hit, n = self.con.execute(
                f"SELECT count(*) FILTER (year(d) = {year} AND month(d) = {month}), count(d) FROM "
                f"(SELECT d_{way}({c}) AS d FROM {self.body(p)} WHERE _status='record')"
            ).fetchone()
            share.append(hit / n if n else 0)
        if max(share) >= 0.9 and min(share) <= 0.5:
            return "dmy" if share[0] > share[1] else "mdy"
        return None

    def _date_order(self, fam: str, members: list[Part]) -> None:
        """01/02/2024 is unknowable alone; other files in the same layout usually settle it."""
        for i, key in enumerate(members[0].keys):
            amb = [m for m in members if m.kinds[i].fmt == "ambiguous"]
            if not amb:
                continue
            known = {m.kinds[i].fmt.removesuffix("+serial") for m in members} & {"dmy", "mdy"}
            forced = self.dec["date_order"].get(f"{fam}|{key}") or self.dec["date_order"].get("*")
            order = forced or (known.pop() if len(known) == 1 else None)
            for m in amb:
                if order in ("dmy", "mdy"):
                    m.kinds[i] = Kind(m.kinds[i].kind, order)
                    m.date_source[key] = "decision" if forced else "other files in this layout"
            if not order:
                n = sum(m.counts.get("record", 0) for m in amb)
                self.review(
                    "date_order",
                    f"{fam}|{key}",
                    f"Day or month first? ({key})",
                    f"Every date in {amb[0].grid['where']} is valid both ways, so none were converted.",
                    "Choose the order this publisher uses.",
                    n,
                    None,
                    [
                        dict(label="Day first", kind="date_order", key=f"{fam}|{key}", value="dmy"),
                        dict(label="Month first", kind="date_order", key=f"{fam}|{key}", value="mdy"),
                    ],
                )

    def _one_question(self) -> None:
        """Files from one country write dates one way, so many questions about it are asked once."""
        asked = [r for r in self.reviews.values() if r["kind"] == "date_order"]
        if len(asked) < 2:
            return
        for r in asked:
            del self.reviews[r["id"]]
        self.review(
            "date_order",
            "*",
            f"Day or month first, in {len(asked)} columns?",
            "Every date in them is valid both ways, so none were converted. The answer is used only where the dates "
            "themselves do not show it.",
            "Choose the order these publishers use.",
            sum(r["affected"] for r in asked),
            [r["title"].split("(")[-1].rstrip(")") + ": " + r["why"].split(" is valid")[0][14:] for r in asked],
            [
                dict(label="Day first", kind="date_order", key="*", value="dmy"),
                dict(label="Month first", kind="date_order", key="*", value="mdy"),
            ],
        )

    def _equivalents(self) -> None:
        """Columns that fill the same role in different layouts are suggested, never merged silently."""
        for ds, parts in self.datasets.items():
            fams = {p.family: p for p in parts}
            seen = set()
            for fa, a in fams.items():
                for fb, b in fams.items():
                    for x in a.keys:
                        for y in b.keys:
                            if x < y and (x, y) not in seen and semantics.one_letter_apart(x, y):
                                if y in a.keys or x in b.keys:
                                    continue
                                seen.add((x, y))
                                i, j = a.keys.index(x), b.keys.index(y)
                                said = self.dec["same_role"].get(f"{ds}|{x}|{y}")
                                if said == "separate":
                                    continue
                                # a typing slip: a long word is one letter out, or the values agree as well
                                texts = {a.kinds[i].kind, b.kinds[j].kind} <= {"text", "empty"}
                                if said or (texts and semantics.slip(x, y)) or self._alike(a, i, b, j):
                                    use = said or max((x, y), key=lambda k: sum(k in p.keys for p in parts))
                                    for m in parts:
                                        for k in {x, y} - {use}:
                                            if k in m.keys and use not in m.keys:
                                                at = m.keys.index(k)
                                                m.keys, m.how = [*m.keys], [*m.how]
                                                m.keys[at], m.how[at] = use, "decision" if said else "spelling"
                                    break
                                self._ask_same(ds, x, y, fams, fa, fb, "Their names differ by one letter.")
            self._one_date(ds, parts, fams)
            for role in ("date", "number", "reference"):
                holds: dict[str, list[str]] = defaultdict(list)  # column -> layouts where it is the only one
                for f, p in fams.items():
                    own = [
                        k
                        for k, t in p.kind_map.items()
                        if (semantics.REFERENCE.search(k) if role == "reference" else semantics._family(t) == role)
                    ]
                    if len(own) == 1 and not re.search(r"(19|20)\d\d|^column_\d+$", own[0]):
                        holds[own[0]].append(f)
                if len(holds) < 2:
                    continue
                key = f"{ds}|{role}"
                use = self.dec["same_role"].get(key)
                if use:
                    if use == "separate":
                        continue
                    for k, layouts in holds.items():
                        for m in (m for f in layouts for m in parts if m.family == f and k != use):
                            i = m.keys.index(k)
                            m.keys, m.how = [*m.keys], [*m.how]
                            m.keys[i], m.how[i] = use, "decision"
                            m.date_source = {use if x == k else x: v for x, v in m.date_source.items()}
                    continue
                size = {k: sum(m.counts.get("record", 0) for m in parts if m.family in fs) for k, fs in holds.items()}
                names = sorted(size, key=lambda k: (-size[k], k))
                self.review(
                    "equivalent",
                    key,
                    f"Same meaning? {', '.join(names[:-1])} and {names[-1]}",
                    f"Each is the only {role} column in its layout of {ds}. That suggests they match but does not "
                    "prove it, so they are separate columns for now.",
                    "One answer covers these layouts and later ones.",
                    sum(size.values()),
                    [f"{k}: {size[k]:,} records, such as {fams[holds[k][0]].grid['where']}" for k in names],
                    [dict(label=f"Use one column, {k}", kind="same_role", key=key, value=k) for k in names]
                    + [dict(label="Keep separate", kind="same_role", key=key, value="separate")],
                )

    def _one_date(self, ds: str, parts: list[Part], fams: dict[str, Part]) -> None:
        """Lists of payments date each one differently: when it was paid, posted or certified. They go in one column to
        sort and filter by, with a second that says which date it is, so nothing is claimed that the files do not say."""
        if ds not in self.kinds_of or self.dec["same_role"].get(f"{ds}|date"):
            return
        main = {}
        for f, p in fams.items():
            dates = [k for k, t in p.kind_map.items() if semantics._family(t) == "date"]
            first = [k for k in DATE_FIRST if k in dates]
            if first or len(dates) == 1:
                main[f] = first[0] if first else dates[0]
        if len(set(main.values())) < 2 or any("date" in fams[f].keys and k != "date" for f, k in main.items()):
            return
        named = {f: fams[f].region.names[fams[f].keys.index(k)] for f, k in main.items()}
        for m in parts:
            if k := main.get(m.family):
                i = m.keys.index(k)
                m.keys, m.how = [*m.keys], [*m.how]
                m.keys[i], m.how[i] = "date", "main date"
                m.says["date_type"] = " ".join(named[m.family].split()).capitalize()
                m.date_source = {"date" if x == k else x: v for x, v in m.date_source.items()}
        self.review(
            "one_date",
            ds,
            f"Dates of different kinds share a column in {ds}",
            "Each file gives one main date for a payment, and they are not all the same kind. The date is in date and "
            "date_type says which kind it is.",
            "Nothing. Filter by date_type where the difference matters.",
            sum(m.counts.get("record", 0) for m in parts if m.family in main),
            sorted({f"{named[f]}: {fams[f].grid['where']}" for f in main}),
            [dict(label="Keep them in separate columns", kind="same_role", key=f"{ds}|date", value="separate")],
        )

    def _ask_same(self, ds: str, a: str, b: str, fams: dict, fa: str, fb: str, why: str) -> None:
        x, y = sorted((a, b))
        key = f"{ds}|{x}|{y}"
        often = sorted((x, y), key=lambda k: -sum(k in p.keys for p in self.datasets[ds]))
        opts = [dict(label=f"Use one column, {k}", kind="same_role", key=key, value=k) for k in often]
        opts.append(dict(label="Keep separate", kind="same_role", key=key, value="separate"))
        self.review(
            "equivalent",
            key,
            f"Same meaning? {x} and {y}",
            f"{why} That suggests they match but does not prove it.",
            "One answer covers these files and later ones.",
            sum(m.counts.get("record", 0) for m in self.datasets[ds] if m.family in (fa, fb)),
            None,
            opts,
        )

    def _which_list(self, ds: str, parts: list[Part]) -> None:
        """Prices of two indexes in two files have the same columns, and only the files' names say which is which."""
        if ds in self.kinds_of or ds in self.folders or any("source_list" in p.keys for p in parts):
            return
        named = {p.id: p.grid["sheet"] if p.grid["kind"] in NESTED else _called(p) for p in parts}
        bare = len(parts) > 1 and all("no_header" in p.region.issues for p in parts)
        if len({n for n in named.values() if n}) < 2 and not bare:
            return
        for p in parts:
            stem = Path(p.source["path"].split("!")[-1]).stem
            p.says["source_list"] = (p.grid["sheet"] if p.grid["kind"] in NESTED else "") or stem

    # ---- 4. load -----------------------------------------------------------
    def load(self) -> None:
        self.columns: dict[str, dict[str, str]] = {}
        self.con.execute(
            "CREATE TABLE _meta.cell_issues(dataset VARCHAR, row_id VARCHAR, col VARCHAR, "
            "raw VARCHAR, expected VARCHAR)"
        )
        self.con.execute(
            "CREATE TABLE _meta.rejected_rows(file VARCHAR, sheet VARCHAR, part VARCHAR, "
            "source_row BIGINT, reason VARCHAR, content VARCHAR)"
        )
        by_grid = {(p.grid["id"]): p for p in self.parts}
        self.con.execute("BEGIN")
        for ds, parts in self.datasets.items():
            keys = list(dict.fromkeys(k for p in parts for k in p.keys))
            types = {}
            for k in keys:
                ks = [p.kinds[p.keys.index(k)] for p in parts if k in p.keys]
                types[k] = combine(ks)
                got = {x.kind for x in ks} - {"empty"}
                if types[k] == "VARCHAR" and len(got) > 1 and not got <= {"text", "integer"}:
                    self.review(
                        "type_conflict",
                        f"{ds}|{k}",
                        f"Mixed types in {ds}.{k}",
                        f"Different files hold {', '.join(sorted(got))} values, so it is stored as text.",
                        "Check whether these are really the same column.",
                        evidence=sorted(got),
                    )
            self._which_list(ds, parts)
            said = {k: "VARCHAR" for p in parts for k in p.says}
            types |= {k: t for k, t in said.items() if k not in types}
            if ds in self.folders:
                types = {"source_folder": "VARCHAR"} | types
            self.columns[ds] = types
            cols = ", ".join(f"{q(k)} {t}" for k, t in types.items())
            self.con.execute(
                f"CREATE TABLE {q(ds)}(_id VARCHAR, _parent_id VARCHAR, _file VARCHAR, _sheet VARCHAR, "
                f"_row BIGINT, _page INT, _part VARCHAR, _fp UBIGINT, {cols})"
            )
            self.plan_for(len(types))
            alike: dict[tuple, list[Part]] = defaultdict(list)  # files that load with the same SQL are loaded together
            for p in parts:
                exprs, vals = [], []
                for k, t in types.items():
                    if k in p.keys:
                        i = p.keys.index(k)
                        e = cast_sql(f"c{p.region.cols[i]}", p.kinds[i], t)
                        exprs.append(f"{e} AS {q(k)}")
                        # Compared by value: a PDF and a CSV of one list differ in dashes, quotes and number style.
                        raw = f"c{p.region.cols[i]}"
                        same = f"translate({e}, {LOOKALIKE})" if t == "VARCHAR" else f"({e})::VARCHAR"
                        vals.append(f"coalesce({same}, {raw}, '')")
                    elif k in p.says:
                        exprs.append(f"'{readers.sql_str(p.says[k])}' AS {q(k)}")
                    elif k == "source_folder" and ds in self.folders:
                        exprs.append("_folder AS source_folder")
                    else:
                        exprs.append(f"NULL::{t} AS {q(k)}")
                have = [k for k in types if k in p.keys]
                fp = ", ".join(f"'{n}:' || {vals[have.index(n)]}" for n in sorted(p.keys))
                many = self.per_grid[p.grid["id"]] > 1
                alike[", ".join(exprs), fp, p.status_sql, tuple(p.region.cols), many, p.grid["ncols"]].append(p)
            for (exprs, fp, *_), group in alike.items():
                for some in (group[i : i + 200] for i in range(0, len(group), 200)):
                    body = self._bodies(some, by_grid)
                    self.con.execute(
                        f"INSERT INTO {q(ds)} SELECT md5(_pid || ':' || _row), "
                        f"CASE WHEN _up IS NOT NULL THEN md5(_up || ':' || _parent) END, _path, _sheet, _row, _page, "
                        f"_pid, hash({fp}), {exprs} FROM {body} WHERE _status='record'"
                    )
                    self._cell_issues(ds, some, types, body)
                    if any(set(p.counts) - {"record", "blank"} for p in some):
                        bad = ", ".join(f"c{c}" for c in some[0].region.cols)
                        self.con.execute(
                            f"INSERT INTO _meta.rejected_rows SELECT _path, _sheet, _pid, _row, _status, "
                            f"to_json([{bad}]) FROM {body} WHERE _status NOT IN ('record','blank')"
                        )
        self.plan_for(0)
        self._outside()
        self.con.execute("COMMIT")

    def plan_for(self, columns: int) -> None:
        """DuckDB looks for repeated expressions by comparing each with all others. That saves work on long tables, and
        on wide ones takes far longer than the query itself."""
        self.con.execute(f"SET disabled_optimizers='{'common_subexpressions' if columns > 60 else ''}'")

    def _bodies(self, parts: list[Part], by_grid: dict[str, Part]) -> str:
        """Rows of several tables with the same columns in the same places, labelled, each with where it came from."""
        self.con.execute(
            "CREATE OR REPLACE TEMP TABLE _t_loading(_f VARCHAR, _pid VARCHAR, _up VARCHAR, _path VARCHAR, _sheet VARCHAR, "
            "_folder VARCHAR, _first BIGINT, _last BIGINT)"
        )
        up = lambda p: by_grid[p.grid["parent"]].id if p.grid["parent"] in by_grid else None
        self.insert(
            "_t_loading",
            [
                (
                    p.path,
                    p.id,
                    up(p),
                    p.source["path"],
                    p.grid["sheet"] or "",
                    _folder(p),
                    p.region.first,
                    p.region.last,
                )
                for p in parts
            ],
        )
        p = parts[0]
        cols = ", ".join(f"c{c}" for c in p.region.cols)
        some = regions.joined([f"c{c} IS NOT NULL" for c in p.region.cols], "OR")
        side = f" AND ({some})" if self.per_grid[p.grid["id"]] > 1 else ""
        files = ", ".join(f"'{readers.sql_str(f)}'" for f in dict.fromkeys(p.path for p in parts))
        return (
            f"(SELECT _row, _page, _parent, {cols}, {p.status_sql} AS _status, _pid, _up, _path, _sheet, _folder "
            f"FROM read_parquet([{files}], filename='_from') JOIN _t_loading ON _f=_from "
            f"WHERE _row BETWEEN _first AND _last{side})"
        )

    def _cell_issues(self, ds: str, parts: list[Part], types: dict[str, str], body: str) -> None:
        p = parts[0]
        doubtful = {i for x in parts for i, kd in enumerate(x.kinds) if not kd.clean or kd.kind == "text"}
        bad = [
            (k, c, f"(NOT blank_typed(c{c}) AND {cast_sql(f'c{c}', kd, types[k])} IS NULL)")
            for i, (k, c, kd) in enumerate(zip(p.keys, p.region.cols, p.kinds))
            if types[k] != "VARCHAR" and i in doubtful
        ]
        if not bad:
            return
        cells = ", ".join(f"{{'col': '{k}', 'raw': c{c}, 'as': '{types[k]}', 'bad': {test}}}" for k, c, test in bad)
        self.con.execute(
            f"INSERT INTO _meta.cell_issues SELECT '{ds}', id, x.col, x.raw, x.\"as\" FROM (SELECT md5(_pid || ':' || _row) "
            f"AS id, unnest([{cells}]) AS x FROM {body} WHERE _status='record' AND ({regions.joined([t for *_, t in bad], 'OR')})) "
            "WHERE x.bad"
        )

    def _outside(self) -> None:
        """Titles, notes and anything else in a grid that belongs to no table."""
        paths = self._paths()
        plain: dict[int, list[tuple]] = defaultdict(list)  # grids filled by one table, taken together by width
        rest = []
        for u in self.unplaced:
            g, parts = u["grid"], u["parts"]
            if (
                g["ncols"]
                and len(parts) == 1
                and len(parts[0].region.cols) == g["ncols"]
                and not g["meta"].get("header")
            ):
                r = parts[0].region
                plain[g["ncols"]].append(
                    (g["file"], paths[g["sha"]], g["sheet"] or "", r.first, r.last, r.header_row or 0)
                )
            else:
                rest.append(u)
        for width, found in plain.items():
            cells = ", ".join(f"c{i}" for i in range(width))
            for some in (found[i : i + 200] for i in range(0, len(found), 200)):
                self.con.execute(
                    "CREATE OR REPLACE TEMP TABLE _t_loading(_f VARCHAR, _path VARCHAR, _sheet VARCHAR, _first BIGINT, "
                    "_last BIGINT, _head BIGINT)"
                )
                self.insert("_t_loading", some)
                files = ", ".join(f"'{readers.sql_str(f[0])}'" for f in some)
                self.con.execute(
                    "INSERT INTO _meta.rejected_rows SELECT _path, _sheet, NULL, _row, "
                    f"CASE WHEN _row = _head THEN 'header' ELSE 'outside_table' END, to_json([{cells}]) "
                    f"FROM read_parquet([{files}], filename='_from') JOIN _t_loading ON _f=_from "
                    f"WHERE NOT (_row BETWEEN _first AND _last) AND coalesce({cells}) IS NOT NULL"
                )
        for u in rest:
            g, parts = u["grid"], u["parts"]
            meta_header = bool(g["meta"].get("header"))
            if meta_header:
                continue
            inside = " OR ".join(f"_row BETWEEN {p.region.first} AND {p.region.last}" for p in parts) or "false"
            heads = [p.region.header_row for p in parts if p.region.header_row]
            head = f"_row IN ({','.join(map(str, heads))})" if heads else "false"
            cells = [f"c{i}" for i in range(g["ncols"])]
            if not cells:
                continue
            src = paths[g["sha"]]
            self.con.execute(
                f"INSERT INTO _meta.rejected_rows SELECT '{readers.sql_str(src)}', "
                f"'{readers.sql_str(g['sheet'] or '')}', NULL, _row, CASE WHEN {head} THEN 'header' "
                f"ELSE 'outside_table' END, to_json([{', '.join(cells)}]) FROM '{readers.sql_str(g['file'])}' "
                f"WHERE NOT ({inside}) AND coalesce({', '.join(cells)}) IS NOT NULL"
            )
            self._stray_cells(g, parts, src)

    def _paths(self) -> dict[str, str]:
        """The file each stored content is known by: the first one added that is still in use."""
        return {
            r["sha"]: r["path"]
            for r in self.ws.rows(
                "SELECT sha, path FROM sources WHERE status NOT IN ('duplicate','replaced','deleted') ORDER BY id DESC"
            )
        }

    def _stray_cells(self, g: dict, parts: list[Part], path: str) -> None:
        """Cells beside a table, in columns no table claims. Kept and flagged rather than dropped."""
        stray = []
        for i in range(g["ncols"]):
            mine = (
                " OR ".join(f"_row BETWEEN {p.region.first} AND {p.region.last}" for p in parts if i in p.region.cols)
                or "false"
            )
            near = " OR ".join(f"_row BETWEEN {p.region.first} AND {p.region.last}" for p in parts) or "false"
            if mine != near:
                stray.append(f"CASE WHEN ({near}) AND NOT ({mine}) THEN c{i} END")
        if not stray:
            return
        before = self.con.execute("SELECT count(*) FROM _meta.rejected_rows").fetchone()[0]
        self.con.execute(
            f"INSERT INTO _meta.rejected_rows SELECT '{readers.sql_str(path)}', "
            f"'{readers.sql_str(g['sheet'] or '')}', NULL, _row, 'beside_table', to_json([{', '.join(stray)}]) "
            f"FROM '{readers.sql_str(g['file'])}' WHERE coalesce({', '.join(stray)}) IS NOT NULL"
        )
        n = self.con.execute("SELECT count(*) FROM _meta.rejected_rows").fetchone()[0] - before
        if n:
            self.review(
                "beside_table",
                g["id"],
                f"Cells beside a table in {g['where']}",
                f"{n} rows have values in columns that belong to no detected table.",
                "Open the source and check whether they matter.",
                n,
            )

    # ---- 5. revisions ------------------------------------------------------
    def hold_overlaps(self) -> None:
        """Two files with mostly the same records would double-count, so the later one is held back."""
        self.con.execute(
            "CREATE TABLE _meta.held_rows(dataset VARCHAR, part VARCHAR, file VARCHAR, "
            "same_as VARCHAR, row_id VARCHAR, source_row BIGINT)"
        )
        for ds, parts in self.datasets.items():
            by = {p.id: p for p in parts if not p.grid["parent"]}
            if len(by) < 2:
                continue
            self.con.execute(
                f"CREATE OR REPLACE TEMP TABLE _t_prints AS SELECT _part, _fp, count(*) n FROM {q(ds)} GROUP BY 1, 2"
            )
            size, rows = {}, {}
            for part, distinct, n in self.con.execute(
                "SELECT _part, count(*), sum(n) FROM _t_prints GROUP BY 1"
            ).fetchall():
                size[part], rows[part] = distinct, int(n)
            near = [
                (a, b, n)
                for a, b, n in self.con.execute("""
                    WITH rare AS (SELECT _fp FROM _t_prints GROUP BY 1 HAVING count(*) BETWEEN 2 AND 20)
                    SELECT a._part, b._part, count(*) FROM _t_prints a JOIN _t_prints b USING(_fp) JOIN rare USING(_fp)
                    WHERE a._part < b._part GROUP BY 1, 2 ORDER BY 3 DESC, 1, 2""").fetchall()
                if a in by and b in by and min(size[a], size[b]) >= 5 and n / min(size[a], size[b]) >= OVERLAP_AT
            ]
            pairs = []
            if near:
                self.con.execute("CREATE OR REPLACE TEMP TABLE _t_near_pairs(a VARCHAR, b VARCHAR, n BIGINT)")
                self.insert("_t_near_pairs", near)
                pairs = self.con.execute("""
                    SELECT p.a, p.b, sum(least(x.n, y.n))::BIGINT FROM _t_near_pairs p JOIN _t_prints x ON x._part = p.a
                    JOIN _t_prints y ON y._part = p.b AND y._fp = x._fp GROUP BY p.a, p.b, p.n ORDER BY p.n DESC, 1, 2
                    """).fetchall()
                self.con.execute("DROP TABLE _t_near_pairs")
            pairs += self._twins(ds, by, {x for a, b, _ in pairs for x in (a, b)}, rows)
            self.con.execute("DROP TABLE _t_prints")
            rank = {p.id: (p.source["id"], p.id) for p in parts}
            self._snapshots(ds, by, pairs, rows)
            ask: dict[tuple[str, str], list[dict]] = defaultdict(list)
            for a, b, common in pairs:
                old, new = sorted((a, b), key=lambda x: rank[x])
                pair, folder = f"{old}|{new}", tuple(_folder_path(by[x]) for x in (old, new))
                choice = self.dec["overlap"].get(pair) or self.dec["overlap"].get("|".join(("folder", *folder)))
                if choice == "both" or by[old].held or by[new].held:
                    continue
                stamps = {_stamp(Path(by[x].source["path"].split("!")[-1]).stem) for x in (old, new)}
                if not choice and folder[0] == folder[1] and (ds, folder[0]) in self.dated and len(stamps) == 2:
                    continue
                inside = common == rows[new], common == rows[old]
                if not any(inside) and not choice and self._printed_copy(ds, by[old], by[new]):
                    inside = (by[new].grid["kind"] in PRINTED,) * 2
                    if not inside[0]:
                        old, new, inside = new, old, (True, True)
                if not choice and not any(inside) and self._same_frame(ds, old, new):
                    continue
                if not choice and any(inside):  # every record is in the other file, so holding it loses nothing
                    drop, keep = (new, old) if inside[0] else (old, new)
                    if all(inside) and by[drop].grid["kind"] not in PRINTED and by[keep].grid["kind"] in PRINTED:
                        drop, keep = keep, drop  # a printed list cuts long texts off
                    elif all(inside) and by[keep].grid["kind"] in PRINTED:
                        pass
                    elif all(inside) and len(by[drop].keys) > len(by[keep].keys):
                        drop, keep = keep, drop  # the fuller of two equal lists stays
                    self.copies.append((by[drop], by[keep], rows[drop]))
                else:
                    drop, keep = (old, new) if choice == "newer" else (new, old)
                by[drop].held = keep
                if not choice and not any(inside):
                    ask[folder].append(dict(old=old, new=new, only_old=rows[old] - common, only_new=rows[new] - common))
            for folder, found in ask.items():
                one = len(found) == 1
                key = f"{found[0]['old']}|{found[0]['new']}" if one else "|".join(("folder", *folder))
                where = lambda x: by[x].grid["where"].split("/")[-1]
                self.review(
                    "overlap",
                    key,
                    "Two versions of the same file" if one else f"{len(found)} pairs of files are two versions",
                    f"Nearly all records are in both files, but {sum(f['only_old'] for f in found):,} are only in the "
                    f"earlier one and {sum(f['only_new'] for f in found):,} only in the later one. The later file is "
                    "held back so nothing is counted twice.",
                    "Use the corrected version." + ("" if one else " One answer covers every pair, and later ones."),
                    sum(f["only_new"] for f in found),
                    [
                        f"{where(f['old'])} ({f['only_old']} only here) / {where(f['new'])} ({f['only_new']})"
                        for f in found
                    ],
                    [
                        dict(label="Use the earlier file", kind="overlap", key=key, value="older"),
                        dict(label="Use the later file", kind="overlap", key=key, value="newer"),
                        dict(label="Load both", kind="overlap", key=key, value="both"),
                    ],
                )
            held = [p for p in by.values() if p.held]
            for p in held:
                self.con.execute(
                    f"INSERT INTO _meta.held_rows SELECT '{ds}', _part, _file, "
                    f"'{readers.sql_str(by[p.held].grid['where'])}', _id, _row FROM {q(ds)} "
                    f"WHERE _part='{p.id}'"
                )
                self.con.execute(f"DELETE FROM {q(ds)} WHERE _part='{p.id}'")
        if self.copies:
            self.review(
                "copies",
                "all",
                f"{len(self.copies):,} files or sheets repeat another one",
                "Every record in them is also in the file named beside them, so they were held back and nothing was "
                "counted twice.",
                "Nothing.",
                sum(n for _, _, n in self.copies),
                [f"{d.grid['where']} = {k.grid['where']}" for d, k, _ in self.copies],
            )
        # Nested JSON rows follow their parent.
        for _ in range(8):
            moved = 0
            for ds, parts in self.datasets.items():
                if any(p.grid["parent"] for p in parts):
                    w = "_parent_id IN (SELECT row_id FROM _meta.held_rows)"
                    moved += self.con.execute(f"SELECT count(*) FROM {q(ds)} WHERE {w}").fetchone()[0]
                    self.con.execute(
                        f"INSERT INTO _meta.held_rows SELECT '{ds}', _part, _file, 'parent held', "
                        f"_id, _row FROM {q(ds)} WHERE {w}"
                    )
                    self.con.execute(f"DELETE FROM {q(ds)} WHERE {w}")
            if not moved:
                break

    def _same_frame(self, ds: str, a: str, b: str) -> bool:
        """Two instruments that report every hour have all their hours in common. If the records that two files share
        leave a column empty which the others fill, in both files, they share a calendar and not its readings."""
        cols = [k for k in self.columns[ds] if k != "source_folder"]
        filled = ", ".join(f"avg(({q(k)} IS NOT NULL)::INT)" for k in cols)
        both, *apart = self.con.execute(
            f"SELECT n < 2, if(n = 2, '', _part), {filled} FROM (SELECT *, count(DISTINCT _part) OVER "
            f"(PARTITION BY _fp) AS n FROM {q(ds)} WHERE _part IN ('{a}', '{b}')) GROUP BY 1, 2 ORDER BY 1, 2"
        ).fetchall()
        return len(apart) == 2 and any(
            x < 0.01 and min(y, z) > 0.05 for x, y, z in zip(both[2:], *(p[2:] for p in apart))
        )

    def _snapshots(self, ds: str, by: dict[str, Part], pairs: list[tuple], rows: dict[str, int]) -> None:
        """Two cases that need no answer. One list saved in two formats is one list. And a register published again and
        again, each file named after its date, is one register: the latest is how things stand. Where only some of the dated
        files repeat each other they are not one register but a figure for each date, and all of them stay."""
        name = lambda x: Path(by[x].source["path"].split("!")[-1])
        dated = not self._pays(ds)
        near: dict[str, set[str]] = defaultdict(set)
        formats = []
        for a, b, common in pairs:
            pair = "|".join(sorted((a, b), key=lambda x: (by[x].source["id"], x)))
            folder = _folder_path(by[a])
            if folder != _folder_path(by[b]) or self.dec["overlap"].get(pair):
                continue
            if name(a).stem.casefold() == name(b).stem.casefold() and name(a).suffix != name(b).suffix:
                if common not in (rows[a], rows[b]) and not self._printed_copy(ds, by[a], by[b]):
                    formats.append((a, b))
            elif (
                dated and _stamp(name(a).stem) and _stamp(name(b).stem) and _stamp(name(a).stem) != _stamp(name(b).stem)
            ):
                near[a].add(b)
                near[b].add(a)
        told: dict[str, dict[str, list]] = {"two_formats": defaultdict(list), "snapshots": defaultdict(list)}

        def hold(kind: str, drop: str, keep: str) -> None:
            folder = _folder_path(by[keep])
            if self.dec["overlap"].get(f"folder|{folder}|{folder}") is None:
                by[drop].held = keep
                told[kind][folder].append((drop, keep))

        for a, b in formats:
            keep, drop = sorted((a, b), key=lambda x: (by[x].grid["kind"] in PRINTED, -rows[x], x))
            hold("two_formats", drop, keep)
        while near:
            todo, group = [next(iter(near))], set()
            while todo:
                x = todo.pop()
                if x not in group:
                    group.add(x)
                    todo += near.pop(x, ())
            folder = _folder_path(by[next(iter(group))])
            whole = {x for x in by if _folder_path(by[x]) == folder and _stamp(name(x).stem)}
            group = {x for x in group if not by[x].held}
            if {_stamp(name(x).stem) for x in whole} - {_stamp(name(x).stem) for x in group}:
                self.dated.add((ds, folder))
                continue
            keep = max(group, key=lambda x: (_stamp(name(x).stem), x), default=None)
            for x in sorted(group - {keep}):
                hold("snapshots", x, keep)
        why = {
            "two_formats": (
                "{n} lists were saved in two formats",
                "The files have one name and nearly all records in common. The fuller one is loaded and the other held "
                "back, so nothing is counted twice.",
            ),
            "snapshots": (
                "{n} earlier copies of a list were held back",
                "Each file is named after its date and repeats most of the one before. The latest is loaded; the "
                "records of the others are kept beside it.",
            ),
        }
        for kind, found in told.items():
            for folder, held in found.items():
                title, about = why[kind]
                self.review(
                    kind,
                    f"{ds}|{folder}",
                    title.format(n=len(held)) + f" in {ds}",
                    about,
                    "Load them all to compare one date with another.",
                    sum(rows[d] for d, _ in held),
                    [f"{by[d].grid['where'].split('/')[-1]} / {by[k].grid['where'].split('/')[-1]}" for d, k in held],
                    [dict(label="Load them all", kind="overlap", key=f"folder|{folder}|{folder}", value="both")],
                )

    def _pays(self, ds: str) -> bool:
        """Payments belong to the day they were made, so an older list of them is not out of date."""
        cols = self.columns[ds]
        return any(c in cols for c in semantics.MONEY) and any(c in cols for c in quality.DATES)

    def _printed_copy(self, ds: str, a: Part, b: Part) -> bool:
        """A PDF of a list that is here as data too. Texts may be cut off to fit the page, so what decides is that every
        date, number and reference is the same, record for record."""
        if (a.grid["kind"] in PRINTED) == (b.grid["kind"] in PRINTED):
            return False
        firm = [
            k
            for k in a.keys
            if k in b.keys
            and (semantics.REFERENCE.search(k) or semantics._family(a.kind_map[k]) or semantics._family(b.kind_map[k]))
        ]
        if len(firm) < 3:
            return False
        cells = ", ".join(f"upper(regexp_replace({q(k)}::VARCHAR, '\\s', '', 'g'))" for k in firm)
        distinct = ", ".join(f"count(DISTINCT {q(k)})" for k in firm)
        n, *varied = self.con.execute(f"SELECT count(*), {distinct} FROM {q(ds)} WHERE _part='{a.id}'").fetchone()
        if sum(v > 1 for v in varied) < 3 or n != b.counts.get("record", 0):
            return False
        printed, data = (a, b) if a.grid["kind"] in PRINTED else (b, a)
        side = lambda p, w="true": (
            f"SELECT hash({cells}) h, count(*) n, {', '.join(f'any_value({q(k)}) AS {q(k)}' for k in firm)} "
            f"FROM {q(ds)} WHERE _part='{p.id}' AND {w} GROUP BY 1"
        )
        self.con.execute(
            f"CREATE OR REPLACE TEMP TABLE _t_unpaired AS SELECT x.h IS NOT NULL AS printed, "
            f"coalesce(x.n, 0) - coalesce(y.n, 0) AS n, {', '.join(f'coalesce(x.{q(k)}, y.{q(k)}) AS {q(k)}' for k in firm)}, "
            f"y.h IS NOT NULL AS data FROM ({side(printed)}) x FULL JOIN ({side(data)}) y USING (h) "
            f"WHERE x.n IS DISTINCT FROM y.n"
        )
        # A few cells of the PDF may not have been readable. Everything else on those lines still has to agree.
        nulls = ", ".join(f"count(*) FILTER (printed AND {q(k)} IS NULL)" for k in firm)
        left, both, *empty = self.con.execute(
            f"SELECT coalesce(sum(n) FILTER (n > 0), 0), count(*) FILTER (printed AND data), {nulls} FROM _t_unpaired"
        ).fetchone()
        if not left and not both:
            return not self.con.execute("SELECT 1 FROM _t_unpaired LIMIT 1").fetchone()
        sure = [k for k, e in zip(firm, empty) if not e]
        if both or left > 0.01 * n or len(sure) < 2 or len(sure) == len(firm):
            return False
        cells = ", ".join(f"upper(regexp_replace({q(k)}::VARCHAR, '\\s', '', 'g'))" for k in sure)
        return not self.con.execute(
            f"SELECT hash({cells}) FROM _t_unpaired GROUP BY 1 HAVING sum(n) <> 0 LIMIT 1"
        ).fetchone()

    def _twins(self, ds: str, by: dict[str, Part], seen: set[str], rows: dict[str, int]) -> list[tuple[str, str, int]]:
        """One list published twice in different forms, such as a PDF beside a CSV with a column more. Same folder, as
        many records and the same total, and then record by record on the columns both have."""
        money = [k for k, t in self.columns[ds].items() if t.startswith("DECIMAL")]
        places: dict[tuple, list[Part]] = defaultdict(list)
        for p in by.values():
            if p.id not in seen and rows.get(p.id, 0) >= 20:
                places[_folder_path(p), next((k for k in money if k in p.keys), None)].append(p)
        out = []
        for (_, key), some in places.items():
            if key is None or len(some) < 2 or len({p.family for p in some}) < 2:
                continue
            ids = ", ".join(f"'{p.id}'" for p in some)
            sums: dict[Any, list[str]] = defaultdict(list)
            for part, s in self.con.execute(
                f"SELECT _part, sum({q(key)}) FROM {q(ds)} WHERE _part IN ({ids}) GROUP BY 1 ORDER BY 1"
            ).fetchall():
                if s:
                    sums[s].append(part)
            for a, b in (pair for g in sums.values() for pair in combinations(g, 2)):
                if by[a].family == by[b].family or abs(rows[a] - rows[b]) > 0.02 * rows[a]:
                    continue
                both = [k for k in by[a].keys if k in by[b].keys and k != "source_folder"]
                varied = self.con.execute(
                    f"SELECT {', '.join(f'count(DISTINCT {q(k)})' for k in both)} FROM {q(ds)} WHERE _part='{a}'"
                ).fetchone()
                both = [k for k, n in zip(both, varied) if n > 1]
                if len(both) < 4:
                    continue
                cells = ", ".join(f"translate(upper({q(k)}::VARCHAR), {LOOKALIKE})" for k in both)
                common = self.con.execute(
                    f"SELECT coalesce(sum(least(x.n, y.n)), 0)::BIGINT FROM "
                    f"(SELECT hash({cells}) h, count(*) n FROM {q(ds)} WHERE _part='{a}' GROUP BY 1) x JOIN "
                    f"(SELECT hash({cells}) h, count(*) n FROM {q(ds)} WHERE _part='{b}' GROUP BY 1) y USING (h)"
                ).fetchone()[0]
                if common >= OVERLAP_AT * min(rows[a], rows[b]):
                    out.append((a, b, int(common)))
        return out

    def resolve(self) -> None:
        entities.resolve(self)
        contracts.payments(self)

    def relate(self) -> None:
        entities.relationships(self)

    def check(self) -> None:
        quality.check(self)
        personal.check(self)
        contracts.repeated(self)

    # ---- 9. the user's own final format --------------------------------------
    def outputs(self) -> None:
        """Tables shaped by the user: chosen columns, names and order, from one or more discovered tables."""
        self.con.execute(
            "CREATE TABLE _meta.outputs(name VARCHAR, position INT, col VARCHAR, source_table VARCHAR, "
            "source_column VARCHAR)"
        )
        for name, spec in sorted(self.dec["output"].items()):
            problems, selects, rows = [], [], []
            if name in self.datasets or name in RESERVED:
                problems.append(f"The name {name} is already used by another table.")
            for table, mapping in spec["sources"].items():
                have = self.columns.get(table)
                if have is None:
                    problems.append(f"The table {table} no longer exists.")
                    continue
                cols = []
                for i, c in enumerate(spec["columns"]):
                    src = mapping.get(c)
                    if src and src not in have:
                        problems.append(f"{table} has no column {src}, so {c} is empty for its rows.")
                        src = None
                    cols.append(f"{q(src) if src else 'NULL'} AS {q(c)}")
                    rows.append((name, i, c, table, src))
                selects.append(f"SELECT _id, _file, _sheet, _row, _page, {', '.join(cols)} FROM {q(table)}")
            blocked = not selects or name in self.datasets or name in RESERVED
            if not blocked:
                self.con.execute(f"CREATE TABLE {q(name)} AS {' UNION ALL '.join(selects)}")
                self.insert("_meta.outputs", rows)
                for c in spec["columns"]:
                    if not any(m.get(c) for m in spec["sources"].values()):
                        problems.append(f"Nothing supplies {c}, so it is empty.")
            if problems:
                self.review(
                    "output",
                    name,
                    f"Output {name} {'could not be made' if blocked else 'is incomplete'}",
                    " ".join(problems),
                    "Edit the output.",
                )

        self._by_period()

    def _by_period(self) -> None:
        """A column for every month, or for every supplier, is one column of names and one of values. The rows are laid out
        that way in a table of their own when a person asks for it; the table as it was published stays."""
        found: list[tuple[str, list[str], str]] = []  # new table, the tables it is made of, the name of its new column
        across: dict[str, dict[str, str]] = {}  # table -> {column: what it stands for}
        series: dict[tuple[str, str], list[str]] = defaultdict(list)
        for ds, parts in self.datasets.items():
            cols = self.columns[ds]
            at = [c for c, t in cols.items() if semantics.PERIOD.fullmatch(c) and t in quality.NUMERIC]
            if len(at) >= 3:
                biggest = ", ".join(f"max({q(c)})" for c in at)
                if self.con.execute(f"SELECT greatest({biggest}) <= 1 FROM {q(ds)}").fetchone()[0] is False:
                    across[ds] = {c: c.lstrip("_") for c in at}  # otherwise yes or no for each month, about the row
                    found.append((f"{ds}_by_period", [ds], "period"))
                    continue
            said = {k: " ".join(n.split()) for p in parts for k, n in zip(p.keys, p.region.names)}
            at = [c for c, t in cols.items() if t in quality.NUMERIC and c in said and not TOTAL.search(said[c])]
            if len(at) >= 5 and sum(bool(semantics.COMPANY.search(said[c])) for c in at) >= max(3, len(at) / 4):
                across[ds] = {c: said[c] for c in at}
                series[(_folder_path(parts[0]), _called(parts[0]) or ds)].append(ds)
        found += [(f"{fs[0]}_by_organisation", fs, "organisation") for fs in series.values()]
        ask = []
        for name, made_of, heading in found:
            key = made_of[0]
            asked = self.dec["by_period"].get(key, self.dec["by_period"].get("*"))
            if asked is None:
                ask.append((key, made_of, heading))
            elif asked and not (name in self.datasets or name in RESERVED or name in self.dec["output"]):
                self._stand_up(name, made_of, heading, across)
        if ask:
            one, what = len(ask) == 1, " or ".join(sorted({h for *_, h in ask}, reverse=True))
            key, n = ask[0][0] if one else "*", sum(len(m) for _, m, _ in ask)
            names = lambda ds: [*across[ds].values()]
            self.review(
                "by_period",
                key,
                f"{ask[0][0] if n == 1 else f'{n} tables'} ha{'s' if n == 1 else 've'} a column for each {what}",
                f"One row for each {what} is easier to add up and chart. Tables of one series go together, with the file "
                "each row is from. Columns of totals are left out.",
                "The tables stay as they are either way.",
                n,
                [f"{ds}: {', '.join(names(ds)[:6])}{' and others' if len(across[ds]) > 6 else ''}"
                 for _, made_of, _ in ask for ds in made_of],
                [
                    dict(label=f"Also lay them out with a row for each {what}", kind="by_period", key=key, value=True),
                    dict(label="Leave them as they are", kind="by_period", key=key, value=False),
                ],
            )  # fmt: skip

    def _stand_up(self, name: str, made_of: list[str], heading: str, across: dict[str, dict[str, str]]) -> None:
        kept: dict[str, dict[str, str]] = {}  # table -> {column in the new table: column in the old one}
        first = Counter(
            k for ds in made_of if semantics.telling(k := next(iter(self.columns[ds]))) and k not in across[ds]
        )
        label = first.most_common(1)[0][0] if first else None
        for ds in made_of:
            cols = self.columns[ds]
            rest = [c for c in cols if c not in across[ds]]
            if heading == "organisation" and rest:
                has = self.con.execute(f"SELECT {', '.join(f'count({q(c)})' for c in rest)} FROM {q(ds)}").fetchone()
                names = {k: " ".join(n.split()) for p in self.datasets[ds] for k, n in zip(p.keys, p.region.names)}
                rest = [c for c, n in zip(rest, has) if n and not TOTAL.search(names.get(c, ""))]
            lead = label if rest and rest[0] == next(iter(cols)) and label not in rest[1:] else None
            kept[ds] = {(lead or c) if i == 0 else c: c for i, c in enumerate(rest)}
        out = list(dict.fromkeys(k for ks in kept.values() for k in ks))
        taken = {k.lower() for k in out}
        to = {self.columns[ds][c] for ds in made_of for c in across[ds]}
        places = [int(m[1]) if (m := re.search(r",\s*(\d+)\)", t)) else 0 for t in to]
        kind = next(iter(to)) if len(to) == 1 else "DOUBLE" if "DOUBLE" in to else f"DECIMAL(38,{max(places)})"
        new, value, said = (n if n not in taken else f"{n}_2" for n in (heading, "value", "source_list"))
        parts = []
        for ds in made_of:
            one = ", ".join(
                f"{{'c': '{readers.sql_str(c)}', 'p': '{readers.sql_str(v)}', 'v': {q(c)}::{kind}}}"
                for c, v in across[ds].items()
            )
            keep = "".join(f", {q(c)} AS {q(k)}" for k, c in kept[ds].items())
            tell = f", regexp_extract(_file, '([^/!]*?)(\\.[^./!]*)?$', 1) AS {q(said)}" if len(made_of) > 1 else ""
            parts.append(
                f"SELECT _id || '~' || u.c AS _id, _file, _sheet, _row, _page{keep}, u.p AS {q(new)}, "
                f"u.v AS {q(value)}{tell} FROM (SELECT *, unnest([{one}]) AS u FROM {q(ds)}) WHERE u.v IS NOT NULL"
            )
        self.con.execute(f"CREATE TABLE {q(name)} AS " + " UNION ALL BY NAME ".join(parts))
        out += [new, value] + ([said] if len(made_of) > 1 else [])
        self.insert("_meta.outputs", [(name, i, k, ds, kept[ds].get(k)) for ds in made_of for i, k in enumerate(out)])

    # ---- 10. accounting -----------------------------------------------------
    def finish(self) -> None:
        con = self.con
        ledger, totals = [], defaultdict(int)
        loaded = {}
        for ds in self.datasets:
            loaded.update(dict(con.execute(f"SELECT _part, count(*) FROM {q(ds)} GROUP BY 1").fetchall()))
        held = dict(con.execute("SELECT part, count(*) FROM _meta.held_rows GROUP BY 1").fetchall())
        for p in self.parts:
            rec = p.counts.get("record", 0)
            got = loaded.get(p.id, 0) + held.get(p.id, 0)
            if rec != got:
                raise AccountingError(f"{p.grid['where']}: {rec} records found but {got} accounted for")
            totals["records"] += rec
            totals["loaded"] += loaded.get(p.id, 0)
            totals["held"] += held.get(p.id, 0)
            ledger.append(
                (
                    p.id,
                    p.source["path"],
                    p.grid["sheet"],
                    p.grid["kind"],
                    p.dataset,
                    p.family,
                    p.region.header_row,
                    p.region.first,
                    p.region.last,
                    rec,
                    loaded.get(p.id, 0),
                    held.get(p.id, 0),
                    json.dumps(p.counts, sort_keys=True),
                    " | ".join(p.region.context),
                    p.grid["id"],
                    p.region.cols,
                )
            )
        # Independent check against the raw grids: every non-empty source row is a record, kept elsewhere
        # with a reason, or the build fails.
        grids = [u["grid"] for u in self.unplaced if u["grid"]["ncols"]]
        paths = self._paths()
        at = {g["id"]: i for i, g in enumerate(grids)}
        con.execute("CREATE TEMP TABLE _t_grid_of(part VARCHAR, g INT)")
        self.insert("_t_grid_of", [(p.id, at[u["grid"]["id"]]) for u in self.unplaced for p in u["parts"]])
        con.execute("CREATE TEMP TABLE _t_grid_at(f VARCHAR, path VARCHAR, sheet VARCHAR, g INT)")
        self.insert("_t_grid_at", [(g["file"], paths[g["sha"]], g["sheet"] or "", i) for i, g in enumerate(grids)])
        seen = [f"SELECT o.g, t._row FROM {q(t)} t JOIN _t_grid_of o ON o.part=t._part" for t in self.datasets]
        seen.append("SELECT g, source_row FROM _meta.held_rows JOIN _t_grid_of USING (part)")
        seen.append(
            "SELECT g, source_row FROM _meta.rejected_rows r JOIN _t_grid_at a ON a.path=r.file AND a.sheet=r.sheet"
        )
        con.execute(f"CREATE TEMP TABLE _t_seen(g, _row) AS {' UNION ALL '.join(seen)}")
        widths: dict[int, list[dict]] = defaultdict(list)
        for g in grids:
            widths[g["ncols"]].append(g)
            totals["source_rows"] += g["nrows"]
        for width, gs in widths.items():
            cells = ", ".join(f"c{i}" for i in range(width))
            for some in (gs[i : i + 500] for i in range(0, len(gs), 500)):
                files = ", ".join(f"'{readers.sql_str(g['file'])}'" for g in some)
                lost = con.execute(
                    f"SELECT g, count(*) FROM (SELECT g, _row FROM read_parquet([{files}], filename='_from') "
                    f"JOIN _t_grid_at ON f=_from WHERE coalesce({cells}) IS NOT NULL) ANTI JOIN _t_seen USING (g, _row) "
                    "GROUP BY 1 ORDER BY 1 LIMIT 1"
                ).fetchone()
                if lost:
                    raise AccountingError(f"{grids[lost[0]]['where']}: {lost[1]} source rows unaccounted for")
        con.execute("DROP TABLE _t_seen")

        con.execute("CREATE TABLE _meta.comments(file VARCHAR, sheet VARCHAR, cell VARCHAR, comment VARCHAR)")
        self.insert("_meta.comments", self.comments)
        self.con.execute(
            "CREATE TABLE _meta.parts(part VARCHAR, file VARCHAR, sheet VARCHAR, kind VARCHAR, dataset "
            "VARCHAR, layout VARCHAR, header_row BIGINT, first_row BIGINT, last_row BIGINT, records BIGINT, "
            "loaded BIGINT, held BIGINT, row_counts VARCHAR, context VARCHAR, grid VARCHAR, grid_columns INT[])"
        )
        self.insert("_meta.parts", ledger)
        con.execute(
            "CREATE TABLE _meta.mappings(layout VARCHAR, dataset VARCHAR, source_column VARCHAR, "
            "target_column VARCHAR, how VARCHAR, source_type VARCHAR, format VARCHAR, format_from VARCHAR, "
            "grid_column INT, files BIGINT)"
        )
        fams: dict[str, list[Part]] = defaultdict(list)
        for p in self.parts:
            fams[p.family].append(p)
        rows = []
        for f, ps in fams.items():
            for i, k in enumerate(ps[0].keys):
                rows.append(
                    (
                        f,
                        ps[0].dataset,
                        ps[0].region.names[i],
                        k,
                        ps[0].how[i],
                        ps[0].kinds[i].kind,
                        ps[0].kinds[i].fmt,
                        ps[0].date_source.get(k, ""),
                        ps[0].region.cols[i],
                        len(ps),
                    )
                )
        self.insert("_meta.mappings", rows)
        con.execute(
            "CREATE TABLE _meta.files AS SELECT * FROM (VALUES (0,'','','',0)) t(id,path,status,reason,size) "
            "WHERE false"
        )
        con.execute("ALTER TABLE _meta.files ALTER size TYPE BIGINT")
        self.insert(
            "_meta.files",
            [
                (s["id"], s["path"], s["status"], s["reason"], s["size"])
                for s in self.ws.rows("SELECT * FROM sources ORDER BY id")
            ],
        )
        for s in self.ws.rows(
            "SELECT * FROM sources WHERE status NOT IN ('parsed','duplicate','archive','register','replaced','deleted')"
        ):
            self.review(
                "file",
                str(s["id"]),
                f"Not loaded: {s['path']}",
                s["reason"] or s["status"],
                "Convert or replace the file if its contents matter.",
                1,
            )
        self._gather_notes()
        con.execute(
            "CREATE TABLE _meta.reviews(id VARCHAR, kind VARCHAR, key VARCHAR, title VARCHAR, why VARCHAR, "
            "recommend VARCHAR, affected BIGINT, evidence VARCHAR, options VARCHAR, need VARCHAR)"
        )
        self.insert(
            "_meta.reviews",
            [
                tuple(
                    r[k]
                    for k in (
                        *("id", "kind", "key", "title", "why", "recommend", "affected", "evidence", "options"),
                        "need",
                    )
                )
                for r in sorted(self.reviews.values(), key=lambda r: (r["kind"], r["key"]))
            ],
        )
        content = hashlib.sha256()
        tables = [
            t
            for (t,) in con.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema='main' AND table_catalog != 'temp' ORDER BY 1"
            ).fetchall()
        ]
        sizes = {}
        for t in tables:
            n, x = con.execute(f"SELECT count(*), bit_xor(hash(t)) FROM {q(t)} t").fetchone()
            sizes[t] = n
            content.update(f"{t}:{n}:{x};".encode())
        files = defaultdict(int)
        for s in self.ws.rows("SELECT status FROM sources"):
            files[s["status"]] += 1
        self.summary = {
            "files": dict(files),
            "layouts": len(fams),
            "tables": sizes,
            "rows": dict(totals),
            "reviews": len(self.reviews),
            "content_hash": content.hexdigest()[:16],
            "cell_issues": con.execute("SELECT count(*) FROM _meta.cell_issues").fetchone()[0],
        }

    def insert(self, table: str, rows: list[tuple]) -> None:
        if not rows:
            return
        n = len(rows[0])
        arrow = pa.table({f"a{i}": [r[i] for r in rows] for i in range(n)})  # noqa: F841
        self.con.execute(f"INSERT INTO {table} SELECT * FROM arrow")


def update(ws: Workspace, progress: Callable[[str], None] = lambda s: None) -> dict:
    parse_pending(ws, progress)
    return Builder(ws, progress).run()
