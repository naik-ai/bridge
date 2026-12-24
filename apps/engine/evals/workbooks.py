"""Every cell of real workbooks read by the engine and by two unrelated libraries, and compared.

Each file runs in a process of its own with a time and memory limit, so one that hangs or crashes is counted.
Usage: python evals/workbooks.py FOLDER [workers] [-v]"""

from __future__ import annotations

import datetime as dt
import multiprocessing as mp
import resource
import sys
import time
import warnings
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SECONDS, MEMORY = 30, 4 << 30
KINDS = {".xls", ".xlsx", ".xlsm", ".xlsb", ".xltx", ".xlt", ".ods"}


def plain(v):
    """One form for a value, however a library hands it over."""
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, dt.datetime):
        v = v.isoformat(sep=" ")
    elif isinstance(v, (dt.date, dt.time)):
        v = v.isoformat()
    if str(v).strip().lower() == "nan":
        return "nan"
    try:
        return round(float(v), 9) if abs(float(v)) < 1e9 else float(f"{float(v):.12g}")
    except (ValueError, OverflowError):
        return " ".join(str(v).replace("_x000D_", " ").replace("_x000d_", " ").split()).removesuffix(" 00:00:00")


def reference(path: Path) -> dict[str, dict]:
    """{sheet: {(row, column): value}} from xlrd or openpyxl."""
    if path.suffix == ".xls" or path.suffix == ".xlt":
        import xlrd

        wb = xlrd.open_workbook(str(path), logfile=open("/dev/null", "w"))
        out = {}
        for s in wb.sheets():
            cells = out[s.name] = {}
            for r in range(s.nrows):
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
                        v = xlrd.error_text_from_code.get(v, v)
                    if (p := plain(v)) is not None:
                        cells[r + 1, c + 1] = p
        return out
    import openpyxl

    wb = openpyxl.load_workbook(path, data_only=True)
    return {
        s.title: {
            (c.row, c.column): p for row in s.iter_rows() for c in row if (p := plain(c.value)) is not None
        }
        for s in wb.worksheets
    }  # fmt: skip


def engine(path: Path) -> tuple[dict[str, dict], list[str]]:
    from peter_engine import readers

    out, notes = {}, []
    for g in readers.read(path, readers.sniff_ext(path, path.suffix[1:].lower())):
        if g.meta.get("error"):
            notes.append(f"{g.sheet}: {g.meta['error']}")
            continue
        if g.meta.get("skipped"):
            continue
        out[g.sheet] = {
            (n, i + 1): p for n, r in zip(g.row_no or [], g.rows or []) for i, v in enumerate(r) if (p := plain(v)) is not None
        }  # fmt: skip
    return out, notes


def one(path: str, out) -> None:
    warnings.simplefilter("ignore")
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))
    from peter_engine import readers

    p, r = Path(path), {"file": path}
    try:
        got, r["notes"] = engine(p)
        r["state"] = "read"
    except readers.Unreadable as e:
        got, r["state"], r["why"] = {}, "refused", str(e)
    except BaseException as e:
        got, r["state"], r["why"] = {}, "crashed", f"{type(e).__name__}: {e}"
    try:
        want = reference(p)
    except BaseException as e:
        r["reference"] = f"{type(e).__name__}: {e}"[:200]
    else:
        n = same = 0
        r["wrong"] = []
        for sheet, cells in want.items():
            mine = got.get(sheet, {})
            for at, v in cells.items():
                n += 1
                if mine.get(at) == v:
                    same += 1
                elif len(r["wrong"]) < 400:
                    r["wrong"].append((sheet, at, v, mine.get(at)))
        r |= {"cells": n, "same": same, "extra": sum(len(c.keys() - want.get(s, {}).keys()) for s, c in got.items())}
    out.put(r)


def run(path: Path) -> dict:
    ctx = mp.get_context("spawn")
    q = ctx.Queue()
    p = ctx.Process(target=one, args=(str(path), q))
    p.start()
    start = time.time()
    r = None
    while time.time() - start < SECONDS:
        try:
            r = q.get(timeout=0.5)
            break
        except Exception:
            if not p.is_alive() and q.empty():
                break
    p.join(1)
    if r is None:
        r = {"file": str(path), "state": "killed" if not p.is_alive() else "too slow", "why": f"exit {p.exitcode}"}
    if p.is_alive():
        p.kill()
    return r


def main() -> None:
    folder, workers = Path(sys.argv[1]), int(sys.argv[2]) if len(sys.argv) > 2 else 4
    files = sorted(f for f in folder.rglob("*") if f.suffix.lower() in KINDS)
    with ThreadPoolExecutor(workers) as pool:
        got = list(pool.map(run, files))
    print("files", len(got), dict(Counter(r["state"] for r in got)))
    both = [r for r in got if "cells" in r and r["state"] == "read"]
    cells, same = sum(r["cells"] for r in both), sum(r["same"] for r in both)
    print(f"compared {len(both)} files, {cells:,} cells, {same:,} the same ({same / max(1, cells):.4%})")
    print("every cell the same:", sum(r["cells"] == r["same"] for r in both), "of", len(both))
    print("cells only the engine has:", sum(r["extra"] for r in both))
    print("reference opened it, engine did not:", sum("cells" in r and r["state"] != "read" for r in got))
    print("engine opened it, reference did not:", sum("reference" in r and r["state"] == "read" for r in got))
    if "-v" in sys.argv:
        for r in got:
            name = Path(r["file"]).name
            if r["state"] != "read":
                print(
                    "-",
                    r["state"],
                    name,
                    r.get("why", "")[:110],
                    "| reference:",
                    r.get("reference", f"{r.get('cells')} cells")[:90],
                )
            elif r.get("cells", 0) != r.get("same", 0):
                print("~", name, r["same"], "/", r["cells"], r["wrong"][:3], r["notes"][:2])
            elif r["notes"]:
                print("!", name, r["notes"][:2])


if __name__ == "__main__":
    main()
