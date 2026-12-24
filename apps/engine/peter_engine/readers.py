"""Turn any supported file into raw text grids. No typing or cleaning happens here."""

from __future__ import annotations

import csv
import datetime as dt
import json
import multiprocessing
import os
import posixpath
import re
import struct
import tempfile
import warnings
import zipfile
from bisect import bisect_left
from collections import Counter
from collections.abc import Iterable, Iterator
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from itertools import chain, count, islice, zip_longest
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from .regions import is_value

csv.field_size_limit(2**30)
CORES = os.cpu_count() or 1
DELIMITERS = [",", "\t", ";", "|"]
LARGE_CSV = 50 * 1024**2
NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
RID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


EXPANDED = 500 * 1024**2  # text in one workbook
UNPACKED = 300 * 1024**2  # workbooks larger than this once unzipped are not gone through cell by cell


class Unreadable(Exception):
    """The file is understood to be unprocessable; the message is shown to the user."""

    def __init__(self, message: str, status: str = "failed"):
        super().__init__(message)
        self.status = status


@dataclass
class Grid:
    sheet: str
    kind: str
    rows: list[list[str | None]] | None = None  # raw text cells
    row_no: list[int] | None = None  # position in the source, 1-based
    page: list[int] | None = None  # PDF page
    parent_row: list[int] | None = None  # row in the parent JSON grid
    parent: int | None = None  # index of the parent grid
    header: list[str] | None = None  # known field names (JSON, Parquet)
    parquet_sql: str | None = None  # large files stream straight to parquet
    hold: Any = None  # keeps a temporary folder alive until the grid is written
    meta: dict[str, Any] = field(default_factory=dict)


def text(v: Any) -> str | None:
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() and abs(v) < 1e15 else repr(v)
    if isinstance(v, dt.datetime):
        return v.date().isoformat() if v.time() == dt.time() else v.isoformat(sep=" ")
    if isinstance(v, (dt.date, dt.time)):
        return v.isoformat()
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    s = str(v)
    return s if s.strip() else None


# ---- delimited text --------------------------------------------------------
def detect_encoding(path: Path) -> str:
    with path.open("rb") as f:
        head = f.read(4)
        if head[:2] in (b"\xff\xfe", b"\xfe\xff"):
            return "utf-16"
        f.seek(0)
        import codecs

        dec = codecs.getincrementaldecoder("utf-8")()
        try:
            while chunk := f.read(2**20):
                dec.decode(chunk)
            dec.decode(b"", True)
            return "utf-8-sig"
        except UnicodeDecodeError:
            f.seek(0)
            # In files from DOS-era systems the pound sign is the byte that Windows uses for the letter œ, which
            # only ever stands inside a word.
            pound = word = False
            tail = b""
            while chunk := f.read(2**20):
                part = tail + chunk
                pound |= b"\x9c" in part
                word |= bool(re.search(rb"[A-Za-z\x80-\xff]\x9c|\x9c[A-Za-z\x80-\xff]|\xa3", part))
                tail = part[-1:]
            return "cp850" if pound and not word else "cp1252"


def detect_delimiter(sample: list[str], ext: str) -> str | None:
    best, best_score = None, 0.0
    for d in DELIMITERS:
        widths = [len(r) for r in csv.reader(sample, delimiter=d) if any(c.strip() for c in r)]
        if not widths:
            continue
        width, n = Counter(w for w in widths).most_common(1)[0]
        score = (n / len(widths)) * width if width > 1 else 0
        if ext == "tsv" and d == "\t":
            score *= 2
        if score > best_score:
            best, best_score = d, score
    return best


def _spaced(sample: list[str]) -> bool:
    """Numbers lined up with spaces. Every line has to hold as many of them, so that sentences are not taken for one."""
    rows = [r for r in _records(sample, " ") if r]
    if len(rows) < 3:
        return False
    (width, n), *_ = Counter(map(len, rows[1:])).most_common(1)
    body = [c for r in rows[1:] for c in r]
    return (
        width > 1
        and width - len(rows[0]) in (0, 1)
        and n >= 0.95 * (len(rows) - 1)
        and sum(map(is_value, body)) >= 0.6 * len(body)
    )


def _records(lines: Iterable[str], delim: str) -> Iterator[list[str]]:
    lines = (ln.replace("\0", "") for ln in lines)
    if delim == " ":
        return csv.reader((ln.strip().replace("\t", " ") for ln in lines), delimiter=" ", skipinitialspace=True)
    return csv.reader(lines, delimiter=delim)


def read_delimited(path: Path, ext: str) -> list[Grid]:
    enc = detect_encoding(path)
    with path.open(encoding=enc, errors="replace", newline="") as f:
        sample = [line for _, line in zip(range(300), f)]
    if not "".join(sample).strip():
        raise Unreadable("File is empty", "empty")
    delim = detect_delimiter(sample, ext) or (" " if _spaced(sample) else None)
    if delim is None:
        if ext == "txt":
            raise Unreadable("Free text with no table structure", "unsupported")
        delim = ","
    meta = {"encoding": enc, "delimiter": delim}
    if path.stat().st_size > LARGE_CSV and enc == "utf-8-sig" and delim != " ":
        width = max(len(r) for r in csv.reader(sample, delimiter=delim))
        return [Grid("", "csv", meta={**meta, "width": width, "large": True})]
    if path.stat().st_size > LARGE_CSV:
        return [Grid("", "csv", meta={**meta, "large": True})]
    return [_python_csv(path, enc, delim, meta)]


def _python_csv(path: Path, enc: str, delim: str, meta: dict) -> Grid:
    rows, nos, bad = [], [], 0
    with path.open(encoding=enc, errors="replace", newline="") as f:
        for i, r in enumerate(_records(f, delim), 1):
            bad += any("\ufffd" in c for c in r)
            rows.append([text(c) for c in r])
            nos.append(i)
    if bad:
        meta = {**meta, "undecodable_rows": bad}
    if _unnamed_first(rows):
        rows[0].insert(0, None)
        meta = {**meta, "unnamed_first": True}
    return Grid("", "csv", rows, nos, meta=meta)


def _unnamed_first(rows: list[list[str | None]]) -> bool:
    """R writes the name of each row in front of it and no heading above them, so every heading would name the column
    before its own."""
    head, body = rows[0] if rows else [], [r for r in rows[1:] if any(r)]
    if len(head) < 1 or len(body) < 2 or not all(head) or any(map(is_value, head)):
        return False
    if any(len(r) != len(head) + 1 for r in body) or not any(r[-1] for r in body):
        return False
    return len({r[0] for r in body} - {None}) == len(body)


# ---- spreadsheets ----------------------------------------------------------
def _xlsx_facts(path: Path) -> tuple[dict[str, dict], dict]:
    """Facts the value reader drops: formulas, hidden rows, macros, external links."""
    sheets: dict[str, dict] = {}
    book: dict[str, Any] = {}
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        book["macros"] = any(n.endswith("vbaProject.bin") for n in names)
        book["external_links"] = sum(bool(re.match(r"xl/externalLinks/[^/]+\.xml$", n)) for n in names)
        if "xl/workbook.xml" not in names:
            return sheets, book
        large = sum(i.file_size for i in z.infolist()) > UNPACKED
        rels = {r.get("Id"): r.get("Target", "") for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))}
        for s in ET.fromstring(z.read("xl/workbook.xml")).iterfind(".//m:sheet", NS):
            target = rels.get(s.get(RID), "").lstrip("/")
            target = target if target.startswith("xl/") else f"xl/{target}"
            facts = {
                "comments": _comments(z, names, target),
                "formulas": 0,
                "uncached_formulas": 0,
                "hidden_rows": [],
                "sum_rows": [],
                "errors": [],
            }
            sheets[s.get("name", "")] = facts
            if target not in names:
                continue
            if large:  # too big to go through cell by cell here, but failed formulas must still be reported
                with z.open(target) as f:
                    facts["errors_unplaced"] = sum(
                        chunk.count(b' t="e"') for chunk in iter(lambda f=f: f.read(2**24), b"")
                    )
                continue
            with z.open(target) as f:
                for _, el in ET.iterparse(f):
                    if el.tag != f"{{{NS['m']}}}row":
                        continue
                    r = int(el.get("r") or 0)
                    if el.get("hidden") in ("1", "true"):
                        facts["hidden_rows"].append(r)
                    at = 0
                    for c in el:
                        at = _column(c.get("r")) or at + 1
                        if c.get("t") == "e":
                            facts["errors"].append((r, at, c.findtext("m:v", "", NS)))
                        fx = c.find("m:f", NS)
                        if fx is None:
                            continue
                        facts["formulas"] += 1
                        v = c.find("m:v", NS)
                        if v is None or v.text is None:
                            facts["uncached_formulas"] += 1
                        if re.match(r"\s*(SUM|SUBTOTAL)\(", fx.text or "", re.I) and re.search(
                            r"[A-Z]+\$?\d+:\$?[A-Z]+\$?(\d+)", fx.text or ""
                        ):
                            a, b = re.search(r"[A-Z]+\$?(\d+):\$?[A-Z]+\$?(\d+)", fx.text).groups()
                            if a != b:  # a vertical sum, i.e. a total row rather than a row-wise sum
                                facts["sum_rows"].append(r)
                    el.clear()
            facts["sum_rows"] = sorted(set(facts["sum_rows"]))
    return sheets, book


def _comments(z: zipfile.ZipFile, names: set[str], sheet: str) -> list[list]:
    """Notes pinned to cells, as [row, cell, text]. A reply thread is also stored as a plain note, which is skipped."""
    rels = f"{posixpath.dirname(sheet)}/_rels/{posixpath.basename(sheet)}.rels"
    if rels not in names:
        return []
    notes: dict[str, list[str]] = {}
    for r in ET.fromstring(z.read(rels)):
        part = posixpath.normpath(posixpath.join(posixpath.dirname(sheet), r.get("Target", ""))).lstrip("/")
        kind = r.get("Type", "").rsplit("/", 1)[-1]
        if kind not in ("comments", "threadedComment") or part not in names or z.getinfo(part).file_size > UNPACKED:
            continue
        for el in ET.fromstring(z.read(part)).iter():
            tag = el.tag.rsplit("}", 1)[-1]
            said = "".join(t.text or "" for t in el.iter() if t.tag.rsplit("}", 1)[-1] in ("t", "text")).strip()
            if tag in ("comment", "threadedComment") and el.get("ref") and said and "[Threaded comment]" not in said:
                notes.setdefault(el.get("ref"), []).append(said)
    return [[int(re.sub(r"\D", "", ref) or 0), ref, "\n".join(said)] for ref, said in notes.items()]


def _zipped(path: Path) -> bool:
    """An old .xls can hold a small zip file inside, so only the first bytes tell the formats apart."""
    with path.open("rb") as f:
        return f.read(4) == b"PK\x03\x04"


def _column(ref: str | None) -> int:
    n = 0
    for ch in ref or "":
        if not ch.isalpha():
            break
        n = n * 26 + ord(ch.upper()) - 64
    return n


def _other_excel(path: Path) -> dict[str, dict]:
    """The same workbook through a second reader, for files the fast one refuses and for facts it leaves out."""
    out: dict[str, dict] = {}
    if _zipped(path):
        import openpyxl

        with zipfile.ZipFile(path) as z:
            if sum(i.file_size for i in z.infolist()) > UNPACKED:
                raise ValueError("too large for the second reader")
        with (
            warnings.catch_warnings(),
            path.open("rb") as f,
        ):  # by name it refuses stored files, which have no extension
            warnings.simplefilter("ignore")
            wb = openpyxl.load_workbook(f, data_only=True)
        for s in wb.worksheets:
            rows = [[text(v) for v in r] for r in s.iter_rows(min_row=1, min_col=1, values_only=True)]
            out[s.title] = {"rows": rows, "errors": [], "visible": s.sheet_state == "visible"}
        return out
    import xlrd

    with open(os.devnull, "w", encoding="utf-8") as quiet:
        wb = xlrd.open_workbook(str(path), logfile=quiet)
    for s in wb.sheets():
        rows, errors = [], []
        for r in range(s.nrows):
            line: list[str | None] = []
            for c in range(s.row_len(r)):
                kind, v = s.cell_type(r, c), s.cell_value(r, c)
                if kind == xlrd.XL_CELL_DATE:
                    try:
                        v = xlrd.xldate.xldate_as_datetime(v, wb.datemode)
                        v = v.time() if v.year < 1900 else v
                    except (ValueError, OverflowError):
                        pass
                elif kind == xlrd.XL_CELL_BOOLEAN:
                    v = bool(v)
                elif kind == xlrd.XL_CELL_ERROR:
                    v = xlrd.error_text_from_code.get(v, "#N/A")
                    errors.append((r + 1, c + 1, v))
                line.append(text(v))
            rows.append(line)
        out[s.name] = {"rows": rows, "errors": errors, "visible": s.visibility == 0, "old": wb.biff_version < 80}
    return out


def read_excel(path: Path, ext: str) -> list[Grid]:
    from python_calamine import CalamineError, CalamineWorkbook

    whole = lambda sheets: [
        Grid(n, "excel", s["rows"], list(range(1, len(s["rows"]) + 1)), meta={"visible": s["visible"]})
        for n, s in sheets.items()
    ]
    try:
        wb = CalamineWorkbook.from_path(str(path))
    except (CalamineError, OSError, ValueError) as e:
        if "password" in str(e):
            raise Unreadable(LOCKED) from e
        try:
            return _bounded(path, whole(_other_excel(path)))
        except Unreadable:
            raise
        except Exception as other:  # neither reader can open it; the first one's reason is shown
            if "encrypted" in str(other):
                raise Unreadable(LOCKED) from e
            raise Unreadable(f"Workbook could not be opened: {e}") from e
    second: dict[str, dict] | None = None
    if not _zipped(path):  # the old binary format, where only the second reader reports failed formulas
        try:
            second = _other_excel(path)
        except Exception:
            second = {}
        if any(s["old"] for s in second.values()):  # before Excel 97, where the fast reader mistakes numbers for dates
            return whole(second)
    facts, book = ({}, {})
    if _zipped(path) and ext != "xlsb":
        try:
            facts, book = _xlsx_facts(path)
        except (ET.ParseError, KeyError, zipfile.BadZipFile) as e:
            book = {"facts_error": str(e)}
    out = []
    for m in wb.sheets_metadata:
        meta = {**book, **facts.get(m.name, {}), "visible": "Visible" in str(m.visible)}
        if "Work" not in str(m.typ):
            out.append(Grid(m.name, "excel", [], [], meta={**meta, "skipped": f"{m.typ} is not a sheet of data"}))
            continue
        errors = meta.pop("errors", []) or (second or {}).get(m.name, {}).get("errors", [])
        try:
            sh = wb.get_sheet_by_name(m.name)
            data = sh.to_python(skip_empty_area=False)
        except Exception as e:  # calamine raises several types on damaged sheets
            if second is None:
                try:
                    second = _other_excel(path)
                except Exception:
                    second = {}
            if m.name in second:
                out += whole({m.name: second[m.name]})
                continue
            out.append(Grid(m.name, "excel", [], [], meta={**meta, "error": str(e)}))
            continue
        rows = [[text(c) for c in r] for r in data]
        for i, line in enumerate((second or {}).get(m.name, {}).get("rows", [])):  # cells the fast reader passed over
            if any(
                v is not None and (i >= len(rows) or j >= len(rows[i]) or rows[i][j] is None)
                for j, v in enumerate(line)
            ):
                rows += [[] for _ in range(i + 1 - len(rows))]
                rows[i] = [a if a is not None else b for a, b in zip_longest(rows[i], line)]
        for r, c, v in errors:  # the value reader leaves failed formulas out, as if the cells had been empty
            rows += [[] for _ in range(r - len(rows))]
            rows[r - 1] += [None] * (c - len(rows[r - 1]))
            rows[r - 1][c - 1] = v or "#N/A"
        meta["error_cells"] = len(errors) or meta.get("errors_unplaced", 0)
        merged = [[*a, *b] for a, b in (sh.merged_cell_ranges or [])]
        meta["merged"] = [x for x in merged if x[1] != x[3] and x[0] < 50]
        out.append(Grid(m.name, "excel", rows, list(range(1, len(rows) + 1)), meta=meta))
    if second is None and not any(c for g in out for r in g.rows or [] for c in r):
        try:  # nothing at all: some writers number cells in ways that the fast reader passes over
            return _bounded(path, whole(_other_excel(path)))
        except Unreadable:
            raise
        except Exception:
            pass
    return _bounded(path, out)


LOCKED = "The file is protected by a password"


def _bounded(path: Path, sheets: list[Grid]) -> list[Grid]:
    """A small workbook can point every cell at one huge text. Such a file is made to fill up the computer."""
    size = sum(len(c) for g in sheets for r in g.rows or [] for c in r if c)
    if size > max(EXPANDED, 200 * path.stat().st_size):
        raise Unreadable(f"The workbook expands to {size / 1e9:,.1f} GB of text, which no real one does")
    return sheets


# ---- JSON ------------------------------------------------------------------
def _is_records(v: Any) -> bool:
    return isinstance(v, list) and bool(v) and all(isinstance(x, dict) for x in v)


def read_json(path: Path, ext: str) -> list[Grid]:
    enc = detect_encoding(path)
    try:
        with path.open(encoding=enc) as f:
            if ext in ("jsonl", "ndjson"):
                doc: Any = [json.loads(ln) for ln in f if ln.strip()]
            else:
                doc = json.load(f)
    except (json.JSONDecodeError, RecursionError) as e:
        raise Unreadable(f"Invalid JSON: {e}") from e
    return from_doc(doc, "json")


def from_doc(doc: Any, kind: str) -> list[Grid]:
    """Nested records -> one grid per list, linked to its parent row."""
    order: list[str] = []
    recs: dict[str, list[tuple[int | None, dict]]] = {}
    parents: dict[str, str | None] = {}

    def add(name: str, parent: str | None, parent_row: int | None, obj: dict) -> None:
        if name not in recs:
            recs[name] = []
            order.append(name)
            parents[name] = parent
        flat: dict[str, Any] = {}
        recs[name].append((parent_row, flat))
        me = len(recs[name])

        def walk(o: dict, prefix: str) -> None:
            for k, v in o.items():
                key = f"{prefix}{k}"
                if isinstance(v, dict) and v:
                    walk(v, key + ".")
                elif _is_records(v):
                    for item in v:
                        add(f"{name}.{key}" if name else key, name, me, item)
                else:
                    flat[key] = v

        walk(obj, "")

    if _is_records(doc):
        for d in doc:
            add("", None, None, d)
    elif isinstance(doc, dict):
        add("", None, None, doc)
    elif isinstance(doc, list) and doc and all(isinstance(x, list) for x in doc):
        rows = [[text(c) for c in r] for r in doc]
        return [Grid("", kind, rows, list(range(1, len(rows) + 1)))]
    else:
        raise Unreadable("File does not contain records", "unsupported")
    out = []
    for name in order:
        keys = list(dict.fromkeys(k for _, o in recs[name] for k in o))
        rows = [[text(o.get(k)) for k in keys] for _, o in recs[name]]
        p = parents[name]
        out.append(
            Grid(
                name,
                kind,
                rows,
                list(range(1, len(rows) + 1)),
                header=keys,
                parent=None if p is None else order.index(p),
                parent_row=None if p is None else [r for r, _ in recs[name]],
            )
        )
    return out


# ---- PDF -------------------------------------------------------------------
def _one_thread() -> None:
    os.environ["PETER_OCR_THREADS"] = "1"


def _cell_texts(table, near: float) -> list[list[str | None]]:
    """What pdfplumber's Table.extract returns, looking only at the characters level with each row. The library looks
    through the whole page for every row, which takes minutes on a page with hundreds of them."""
    from pdfplumber.utils import extract_text

    chars = sorted(table.page.chars, key=lambda c: c["top"] + c["bottom"])
    mids = [(c["top"] + c["bottom"]) / 2 for c in chars]
    order = {id(c): i for i, c in enumerate(table.page.chars)}
    out: list[list[str | None]] = []
    for row in table.rows:
        _, top, _, bottom = row.bbox
        level = chars[bisect_left(mids, top) : bisect_left(mids, bottom)]
        level.sort(key=lambda c: order[id(c)])
        texts: list[str | None] = []
        for cell in row.cells:
            if cell is None:
                texts.append(None)
                continue
            x0, a, x1, b = cell
            mine = [c for c in level if x0 <= (c["x0"] + c["x1"]) / 2 < x1 and a <= (c["top"] + c["bottom"]) / 2 < b]
            texts.append(extract_text(mine, x_tolerance_ratio=0.2, y_tolerance=near) if mine else "")
        out.append(texts)
    return out


def _pdf_pages(path: Path, first: int, count: int) -> tuple[dict, dict, list[int], list[int]]:
    import pdfplumber

    from . import layout

    ruled: dict[int, list[tuple[list[list], list]]] = {}
    pages: dict[int, layout.Page] = {}
    scans, plain = [], []
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages[first : first + count]:
            no = page.page_number
            if not page.chars:
                if page.images:
                    scans.append(no)
                page.close()
                continue
            pages[no] = layout.text_page(page)
            near = layout.tolerance(page)
            close = {f"{k}_tolerance": near for k in ("snap", "join", "intersection")} if near < 3 else {}
            found = [(t, x) for x in page.find_tables(close) if (t := _cell_texts(x, near)) and max(map(len, t)) > 1]
            if found:
                w, h = float(page.width), float(page.height)
                ruled[no] = [
                    (t, [[round(float(v), 4) for v in (b[0] / w, b[1] / h, b[2] / w, b[3] / h)]
                         for b in (r.bbox for r in x.rows)])
                    for t, x in found
                ]  # fmt: skip
            elif layout.columns(layout.lines_of(pages[no])):
                plain.append(no)
            page.close()
    for no in scans:
        pages[no] = layout.picture_page(layout.pdf_picture(path, no), no)
    return ruled, pages, scans, plain


def read_pdf(path: Path, ext: str) -> list[Grid]:
    """Ruled tables cell by cell; pages without rules by where the words sit; scanned pages by reading the picture."""
    import pdfplumber

    try:
        with pdfplumber.open(path) as pdf:
            npages = len(pdf.pages)
        if npages > 24 and (cores := min(CORES, 4)) > 1:
            size = max(npages // (cores * 4), 6)
            starts = range(0, npages, size)
            try:
                with ProcessPoolExecutor(cores, multiprocessing.get_context("spawn"), _one_thread) as pool:
                    parts = list(pool.map(_pdf_pages, [path] * len(starts), starts, [size] * len(starts)))
            except BrokenProcessPool:  # helpers could not start or ran out of memory: slower, but it still reads
                parts = [_pdf_pages(path, 0, npages)]
        else:
            parts = [_pdf_pages(path, 0, npages)]
    except Exception as e:  # pdfminer raises many types on malformed input
        raise Unreadable(f"PDF could not be read: {e}") from e
    ruled, pages, scans, plain = {}, {}, [], []
    for r, p, s, n in parts:
        ruled |= r
        pages |= p
        scans += s
        plain += n
    # One method for a run of pages: a table that loses its lines after page one is still one table.
    if plain or scans:
        grids = _laid_out([pages[n] for n in sorted(pages)], "pdf", scans)
    else:
        grids = _ruled(ruled)
    if not grids:
        if not any(p.words for p in pages.values()):
            raise Unreadable(f"Scanned PDF ({npages} pages) without readable text", "needs_ocr")
        raise Unreadable("PDF has text but nothing laid out as a table", "needs_extraction")
    for g in grids:
        if edge := _page_edges(g):
            g.meta["edge_rows"] = edge
    used = {p for g in grids for p in g.page or []}
    for g in grids:
        g.meta["pages_without_tables"] = [n for n in sorted(pages) if n not in used and pages[n].words]
    return grids


def _page_edges(g: Grid) -> list[int]:
    """Rows printed at the foot or head of most pages, such as "Spending over £500, page 3 of 108". They belong to the
    paper, not to the table."""
    pages: dict[int, list[int]] = {}
    for i, p in enumerate(g.page or []):
        pages.setdefault(p, []).append(i)
    if len(pages) < 3:
        return []
    joined = [" ".join(c for c in r if c) for r in g.rows or []]
    shape = lambda i: re.sub(r"\d+", "#", joined[i])
    seen: dict[tuple[bool, str], list[int]] = {}
    edge = set()
    for rows in pages.values():
        for foot, some in ((True, rows[-2:]), (False, rows[:2])):
            for i in some:
                seen.setdefault((foot, shape(i)), []).append(i)
                edge.add(i)
    inside = {shape(i) for i in range(len(joined)) if i not in edge}
    out: set[int] = set()
    for (foot, s), at in seen.items():
        often = len(at) >= max(3, 0.6 * len(pages)) and s not in inside
        # The same words at the head of every page are the column headings unless they count the pages.
        if often and (foot or len({joined[i] for i in at}) > 0.5 * len(at)) and re.search(r"[^\W\d]", s):
            out.update(at)
    return sorted((g.row_no or [])[i] for i in out)


def _ruled(found: dict[int, list[tuple[list[list], list]]]) -> list[Grid]:
    grids: list[Grid] = []
    for no, tables in found.items():
        for t, boxes in tables:
            rows = [[text(c.replace("\n", " ") if c else c) for c in r] for r in t]
            last = grids[-1] if grids else None
            # A table with the same width on the next page continues the previous one.
            if last and last.page[-1] == no - 1 and len(last.rows[0]) == len(rows[0]):
                start = last.row_no[-1]
            else:
                last = Grid(f"table {len(grids) + 1}", "pdf", [], [], page=[], meta={"boxes": []})
                grids.append(last)
                start = 0
            last.rows += rows
            last.row_no += range(start + 1, start + len(rows) + 1)
            last.page += [no] * len(rows)
            last.meta["boxes"] += boxes
    return grids


def _laid_out(pages: list, kind: str, scans: list[int]) -> list[Grid]:
    from . import layout

    grids = []
    for rows in layout.tables(pages):
        read = [r for r in rows if r.page in scans]
        unsure = [
            [i, c, round(s, 2)]
            for i, r in enumerate(rows, 1)
            if r.page in scans
            for c, s in enumerate(r.sure)
            if s < layout.SURE and r.cells[c]
        ]
        meta: dict[str, Any] = {"layout": "position", "boxes": [r.box for r in rows]}
        if read:
            cells = [s for r in read for c, s in zip(r.cells, r.sure) if c]
            meta |= {
                "ocr_pages": sorted({r.page for r in read}),
                "ocr_mean": round(sum(cells) / max(len(cells), 1), 3),
                "unsure": unsure,
                "turned": {p.no: p.turned for p in pages if p.turned},
            }
        grids.append(
            Grid(
                f"table {len(grids) + 1}",
                kind,
                [[text(c) for c in r.cells] for r in rows],
                list(range(1, len(rows) + 1)),
                page=[r.page for r in rows],
                meta=meta,
            )
        )
    return grids


def read_image(path: Path, ext: str) -> list[Grid]:
    from PIL import Image, ImageOps, ImageSequence

    from . import layout

    try:
        with Image.open(path) as im:
            pages = [
                layout.picture_page(ImageOps.exif_transpose(f.copy()), i)
                for i, f in enumerate(ImageSequence.Iterator(im), 1)
            ]
    except (OSError, ValueError, Image.DecompressionBombError) as e:
        raise Unreadable(f"Picture could not be read: {e}") from e
    grids = _laid_out(pages, "image", [p.no for p in pages])
    if not grids:
        some = any(p.words for p in pages)
        raise Unreadable(
            "The picture has text but nothing laid out as a table" if some else "No text found in the picture",
            "needs_extraction" if some else "needs_ocr",
        )
    return grids


def read_parquet(path: Path, ext: str) -> list[Grid]:
    names = pq.read_schema(path).names
    cols = ", ".join(f'"{n.replace(chr(34), chr(34) * 2)}"::VARCHAR AS c{i}' for i, n in enumerate(names))
    sql = (
        f"SELECT row_number() OVER () AS _row, NULL::INT AS _page, NULL::BIGINT AS _parent, {cols} "
        f"FROM read_parquet('{sql_str(path)}')"
    )
    return [Grid("", "parquet", parquet_sql=sql, header=names, meta={"width": len(names)})]


def _in_tables(rows_of: Iterable[tuple[str, Any]], kind: str) -> list[Grid]:
    from .places import snapshot

    grids = []
    for name, cur in rows_of:
        hold = tempfile.TemporaryDirectory(prefix="peter-")
        out = Path(hold.name) / "t.parquet"
        snapshot(cur, out)
        g = read_parquet(out, "parquet")[0]
        g.sheet, g.kind, g.hold = name, kind, hold
        grids.append(g)
    return grids


def read_sqlite(path: Path, ext: str) -> list[Grid]:
    """Every table and view. The file is opened read-only and as it is, so nothing in it can run or change."""
    import sqlite3

    con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    con.text_factory = lambda b: b.decode("utf-8", "replace")
    try:
        names = [
            n for (n,) in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        ]
        return _in_tables(
            ((n, con.execute(f'SELECT * FROM "{n.replace(chr(34), chr(34) * 2)}"')) for n in names), "sqlite"
        )
    except sqlite3.DatabaseError as e:
        raise Unreadable(f"Database file could not be read: {e}") from e
    finally:
        con.close()


def read_duckdb(path: Path, ext: str) -> list[Grid]:
    try:
        con = duckdb.connect(str(path), read_only=True, config={"enable_external_access": False})
    except duckdb.Error as e:
        raise Unreadable(f"Database file could not be read: {e}") from e
    try:
        tables = con.execute(
            "SELECT table_schema, table_name FROM information_schema.tables WHERE table_type='BASE TABLE' "
            "AND table_schema NOT LIKE '\\_%' ESCAPE '\\' ORDER BY 1, 2"
        ).fetchall()
        esc = lambda n: '"' + n.replace('"', '""') + '"'
        return _in_tables(
            (
                (t if s == "main" else f"{s}.{t}", con.cursor().execute(f"SELECT * FROM {esc(s)}.{esc(t)}"))
                for s, t in tables
            ),
            "duckdb",
        )
    finally:
        con.close()


def read_dbf(path: Path, ext: str) -> list[Grid]:
    """dBase tables, which map data is still published in. A record marked as deleted there is set aside."""
    raw = path.read_bytes()
    if len(raw) < 33:
        raise Unreadable("File is empty", "empty")
    n, start, size = int.from_bytes(raw[4:8], "little"), *struct.unpack("<HH", raw[8:12])
    fields, at = [], 1
    for i in range(32, start - 1, 32):
        d = raw[i : i + 32]
        if len(d) < 32 or d[0] == 0x0D:
            break
        name, kind, width = d[:11].split(b"\0")[0].decode("latin-1").strip(), chr(d[11]), d[16]
        width += d[17] * 256 if kind == "C" else 0
        fields.append((name, kind, at, width))
        at += width
    if not fields or at > size:
        raise Unreadable("This is not a dBase table")
    try:
        raw.decode("utf-8")
        enc = "utf-8"
    except UnicodeDecodeError:
        enc = {0x01: "cp437", 0x02: "cp850", 0xC9: "cp1251"}.get(raw[29], "cp1252")

    def value(kind: str, b: bytes) -> str | None:
        if kind == "I" and len(b) == 4:
            return str(int.from_bytes(b, "little", signed=True))
        if kind in "BO" and len(b) == 8:
            return text(struct.unpack("<d", b)[0])
        s = b.replace(b"\0", b"").decode(enc, "replace").strip()
        if kind == "D" and re.fullmatch(r"\d{8}", s):
            return f"{s[:4]}-{s[4:6]}-{s[6:]}"
        if kind == "L":
            return {"T": "true", "Y": "true", "F": "false", "N": "false"}.get(s.upper())
        if kind in "NF" and set(s) == {"*"}:
            return "###"  # too wide for its column when it was saved, so the value is lost
        return s or None

    rows, nos, gone = [], [], []
    for i in range(n):
        r = raw[start + i * size : start + (i + 1) * size]
        if len(r) < size - 1:
            raise Unreadable(f"The file ends after {i:,} of its {n:,} records")
        if r[:1] == b"*":
            gone.append(i + 1)
        rows.append([value(k, r[a : a + w]) for _, k, a, w in fields])
        nos.append(i + 1)
    meta = {"encoding": enc} | ({"deleted_rows": gone} if gone else {})
    if notes := [name for name, k, *_ in fields if k in "MG"]:
        meta["memo_columns"] = notes
    return [Grid("", "dbf", rows, nos, header=[f[0] for f in fields], meta=meta)]


READERS = {
    "dbf": read_dbf,
    **dict.fromkeys(["csv", "tsv", "txt"], read_delimited),
    **dict.fromkeys(["xlsx", "xlsm", "xls", "xlsb", "xltx", "xltm", "xlt", "ods"], read_excel),
    **dict.fromkeys(["json", "jsonl", "ndjson", "geojson"], read_json),
    "pdf": read_pdf,
    **dict.fromkeys(["png", "jpg", "jpeg", "tif", "tiff", "webp", "bmp"], read_image),
    "parquet": read_parquet,
    **dict.fromkeys(["sqlite", "sqlite3", "db", "db3"], read_sqlite),
    "duckdb": read_duckdb,
}
PLAIN = {
    "csv",
    "tsv",
    "txt",
    "xlsx",
    "xlsm",
    "xls",
    "json",
    "jsonl",
    "ndjson",
    "parquet",
    "html",
    "htm",
    "md",
    "xml",
    "docx",
    "sql",
}
MARKUP = {
    **dict.fromkeys(["html", "htm"], "read_html"),
    **dict.fromkeys(["md", "markdown"], "read_markdown"),
    "docx": "read_docx",
    "xml": "read_xml",
    "avro": "read_avro",
    "sql": "read_sql",
}


def sql_str(p: Any) -> str:
    return str(p).replace("'", "''")


def _old_office(path: Path) -> str:
    """Excel, Word, PowerPoint and Outlook once shared one container. What is in it tells them apart."""
    import olefile

    try:
        with olefile.OleFileIO(path) as o:
            held = {d[0].lower() for d in o.listdir()}
    except Exception:  # olefile raises several types on damaged files
        return "xls"
    if "encryptedpackage" in held:
        raise Unreadable(LOCKED)
    for name, ext in (("workbook", "xls"), ("book", "xls"), ("worddocument", "doc"), ("powerpoint document", "ppt")):
        if name in held:
            return ext
    return "msg" if "__properties_version1.0" in held else "xls"


def sniff_ext(path: Path, ext: str) -> str:
    """Files are often mislabelled: an .xls that is really CSV, HTML or XLSX."""
    with path.open("rb") as f:
        head = f.read(512)
    if head.startswith(b"SQLite format 3\0"):
        return "sqlite"
    if head[8:12] == b"DUCK":
        return "duckdb"
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"PK\x03\x04") and ext in ("xls", "csv", "txt", "xlsx"):
        return "xlsx"
    if head.startswith(b"\xd0\xcf\x11\xe0"):
        return _old_office(path)
    if ext in ("xls", "xlt") and head[:2] in (b"\x09\x00", b"\x09\x02", b"\x09\x04"):  # Excel 2 to 4
        return "xls"
    if ext in ("xls", "xlsx", "csv") and head.lstrip().lower().startswith((b"<html", b"<!doctype", b"<table")):
        return "html"
    if ext in ("xls", "xlsx") and head.lstrip().startswith(b"<?xml"):
        return "xml"
    if ext in ("xls", "xlsx") and b"\0" not in head:
        return "csv"
    return ext


def _large_csv(g: Grid, out: Path, source: Path) -> tuple[int, int]:
    """Big files never sit in memory. The fast reader is tried first, then once more allowing short lines, and
    then a slower reader that accepts anything."""
    width = g.meta.pop("width", None)
    g.meta.pop("large")
    enc, delim = g.meta["encoding"], g.meta["delimiter"]
    if width and width <= WIDEST:
        cols = lambda n: ", ".join(f"'c{i}': 'VARCHAR'" for i in range(n))
        for uneven in (False, True):
            con = duckdb.connect()
            try:
                con.execute(
                    f"COPY (SELECT row_number() OVER () AS _row, NULL::INT AS _page, NULL::BIGINT AS _parent, * "
                    f"FROM read_csv('{sql_str(source)}', columns={{{cols(width)}}}, auto_detect=false, header=false, "
                    f"null_padding={uneven}, delim='{delim}', quote='\"', escape='\"')) "
                    f"TO '{sql_str(out)}' (FORMAT parquet)"
                )
                if uneven:
                    g.meta["uneven_rows"] = True
                return con.execute(f"SELECT count(*) FROM '{sql_str(out)}'").fetchone()[0], width
            except duckdb.Error:
                continue
            finally:
                con.close()

    def lines() -> Iterator[list[str]]:
        with source.open(encoding=enc, errors="replace", newline="") as f:
            yield from _records(f, delim)

    width = max((len(r) for r in lines()), default=0)
    if width > WIDEST:
        return _stand_up(((i, [text(c) for c in r]) for i, r in enumerate(lines(), 1)), out, g)
    names = ["_row", "_page", "_parent", *(f"c{i}" for i in range(width))]
    schema = pa.schema(list(zip(names, [pa.int64(), pa.int32(), pa.int64(), *[pa.string()] * width])))
    n = bad = 0
    with pq.ParquetWriter(out, schema) as w:
        source_rows = lines()
        while batch := list(islice(source_rows, 50_000)):
            bad += sum(any("\ufffd" in c for c in r) for r in batch)
            k = len(batch)
            data = [range(n + 1, n + k + 1), [None] * k, [None] * k]
            data += [[text(r[i]) if i < len(r) else None for r in batch] for i in range(width)]
            w.write_table(pa.table([pa.array(d, t) for d, t in zip(data, schema.types)], schema=schema))
            n += k
    if bad:
        g.meta["undecodable_rows"] = bad
    return n, width


WIDEST = 1500  # PostgreSQL allows 1,600 columns, and a few of them are the engine's own


def _stand_up(rows: Iterable[tuple[int, list[str | None]]], out: Path, g: Grid) -> tuple[int, int]:
    """A table with thousands of columns fits in no database and holds a list or a matrix written across the page.
    It is kept as one line per cell: which row, which column, and the value."""
    rows = iter(rows)
    first, second = next(rows, (1, [])), next(rows, None)
    names = first[1]
    rows = rows if second is None else chain([second], rows)
    headed = (
        second
        and len({*names}) == len(names)
        and None not in names
        and not any(re.fullmatch(r"[-+.\deE]+", c) for c in names)
    )
    if not headed:
        rows, names = chain([first], rows), []
    cells = (
        (str(no), names[i] if i < len(names) else str(i + 1), v)
        for no, r in rows
        for i, v in enumerate(r)
        if v is not None
    )
    keys = ["_row", "_page", "_parent", "c0", "c1", "c2"]
    schema = pa.schema(list(zip(keys, [pa.int64(), pa.int32(), pa.int64(), *[pa.string()] * 3])))
    n = 0
    with pq.ParquetWriter(out, schema) as w:
        batch = [("source_row", "source_column", "value")]
        while batch := [*batch, *islice(cells, 200_000)]:
            k = len(batch)
            data = [range(n + 1, n + k + 1), [None] * k, [None] * k, *zip(*batch)]
            w.write_table(pa.table([pa.array(d, t) for d, t in zip(data, schema.types)], schema=schema))
            n, batch = n + k, []
    g.meta["stood_up"] = True
    return n, 3


def write_grid(g: Grid, out: Path, source: Path) -> tuple[int, int]:
    """Persist a grid as text-only parquet and return (rows, columns)."""
    if g.meta.get("large"):
        return _large_csv(g, out, source)
    if g.parquet_sql:
        con = duckdb.connect()
        try:
            con.execute(f"COPY ({g.parquet_sql}) TO '{sql_str(out)}' (FORMAT parquet)")
            return con.execute(f"SELECT count(*) FROM '{sql_str(out)}'").fetchone()[0], g.meta["width"]
        finally:
            con.close()
    rows, n = g.rows or [], len(g.rows or [])
    width = max((len(r) for r in rows), default=0)
    if width > WIDEST and g.kind not in ("json", "xml", "avro", "sql"):
        return _stand_up(zip(g.row_no or count(1), rows), out, g)
    cols: dict[str, pa.Array] = {
        "_row": pa.array(g.row_no or [], pa.int64()),
        "_page": pa.array(g.page or [None] * n, pa.int32()),
        "_parent": pa.array(g.parent_row or [None] * n, pa.int64()),
    }
    for i in range(width):
        cols[f"c{i}"] = pa.array([r[i] if i < len(r) else None for r in rows], pa.string())
    pq.write_table(pa.table(cols), out)
    return n, width


def read(path: Path, ext: str, label: str = "", recipes: list[dict] | None = None) -> Iterable[Grid]:
    ext = sniff_ext(path, ext)
    if ext == "doc":
        from . import olddoc

        return olddoc.read_doc(path, ext)
    if ext in ("html", "htm"):
        from . import markup

        return markup.read_html(path, ext, label, recipes)
    if ext in MARKUP:
        from . import markup

        return getattr(markup, MARKUP[ext])(path, ext)
    if ext in MAP_FILES:
        raise Unreadable(MAP_FILES[ext], "unsupported")
    if ext not in READERS:
        raise Unreadable(f"No reader for .{ext or '(none)'} files yet", "unsupported")
    return READERS[ext](path, ext)


# A map comes as several files with one name. The .dbf holds a record for each thing on it.
_BESIDE = "Only helps to open the map file it belongs to. It holds no records"
MAP_FILES = dict.fromkeys("shx sbx sbn prj cpg qpj qix qmd fbn fbx ain aih atx ixs mxs lyr".split(), _BESIDE) | {
    "shp": "The outlines on this map are not loaded. What each of them stands for is in the .dbf file of the same name"
}


def iter_rows(parquet: Path) -> Iterator[tuple]:
    t = pq.read_table(parquet)
    yield from zip(*(c.to_pylist() for c in t.columns))
