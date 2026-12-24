"""Real council payment rows rendered as hard documents, then read back and compared cell by cell.

The pages are generated, so the right answer is known exactly; the rows on them are real published records.
Usage: python evals/documents.py FOLDER_WITH_CSV [workers] [first seed] [seeds]"""

from __future__ import annotations

import csv
import io
import json
import os
import random
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from PIL import Image, ImageFilter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle

from peter_engine import layout, readers


def real_rows(folder: Path, seed: int, n: int) -> list[list[str]]:
    """Columns of real records from one published file: supplier, date, reference, amount and a category."""
    rng = random.Random(seed)
    files = sorted(folder.rglob("*.csv"))
    rng.shuffle(files)
    for f in files:
        raw = f.read_bytes()
        for enc in ("utf-8-sig", "cp1252", "latin-1"):
            try:
                rows = list(csv.reader(io.StringIO(raw.decode(enc))))
                break
            except UnicodeDecodeError:
                continue
        width = Counter(map(len, rows)).most_common(1)[0][0]
        rows = [r for r in rows if len(r) == width and sum(bool(c.strip()) for c in r) >= 5]
        if len(rows) < n + 50 or width < 5:
            continue
        at = rng.randrange(1, len(rows) - n)
        body = [[c.strip()[:34].strip() for c in r] for r in [rows[0], *rows[at : at + n]]]
        keep = [i for i in range(width) if all(r[i] for r in body) and len({r[i] for r in body}) > n // 8][:6]
        if len(keep) >= 4 and all(ord(c) < 256 for r in body for i in keep for c in r[i]):
            return [[r[i] for i in keep] for r in body]
    raise SystemExit("No suitable file")


def pdf(rows: list[list[str]], out: Path, style: str) -> None:
    look = [("FONTSIZE", (0, 0), (-1, -1), 8), ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold")]
    figures = [i for i in range(len(rows[0])) if rows[1][i].replace(",", "").replace(".", "").lstrip("-£").isdigit()]
    look += [("ALIGN", (i, 0), (i, -1), "RIGHT") for i in figures]
    if style == "ruled":
        look.append(("GRID", (0, 0), (-1, -1), 0.5, colors.black))
    elif style == "lines":
        look.append(("LINEBELOW", (0, 0), (-1, -1), 0.4, colors.grey))
    SimpleDocTemplate(str(out), pagesize=landscape(A4)).build([Table(rows, repeatRows=1, style=TableStyle(look))])


def picture(src: Path, page: int, kind: str, rng: random.Random) -> Image.Image:
    img = layout.pdf_picture(src, page, 100 if kind == "low resolution" else 200).convert("RGB")
    if kind == "skewed":
        img = img.rotate(rng.uniform(1, 3) * rng.choice((-1, 1)), expand=True, fillcolor="white", resample=3)
    if kind == "sideways":
        img = img.rotate(rng.choice((90, 270)), expand=True)
    if kind == "upside down":
        img = img.rotate(180)
    if kind == "photo":  # perspective, uneven light, blur and heavy compression
        w, h = img.size
        d = lambda: rng.uniform(0, 0.015)
        quad = (-w * d(), -h * d(), -w * d(), h * (1 + d()), w * (1 + d()), h * (1 + d()), w * (1 + d()), -h * d())
        img = img.transform((w, h), Image.Transform.QUAD, quad, resample=3, fillcolor="grey")
        shade = Image.linear_gradient("L").resize((w, h)).point(lambda v: 150 + v * 105 // 255)
        img = Image.composite(img, Image.new("RGB", (w, h), (90, 85, 80)), shade).filter(ImageFilter.GaussianBlur(0.8))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=45)
        img = Image.open(buf).convert("RGB")
    return img


KINDS = ["ruled", "lines", "borderless", "scan", "skewed", "sideways", "upside down", "low resolution", "photo"]


def one(job: tuple[str, int, str]) -> dict:
    folder, seed, kind = job
    rng = random.Random(seed)
    rows = real_rows(Path(folder), seed, 60 if KINDS.index(kind) < 3 else 25)
    t = time.time()
    with tempfile.TemporaryDirectory() as d:
        src = Path(d) / "a.pdf"
        pdf(rows, src, kind if kind in ("ruled", "lines") else "borderless")
        if KINDS.index(kind) >= 3:
            img = picture(src, 1, kind, rng)
            path = Path(d) / ("a.jpg" if kind == "photo" else "a.png")
            img.save(path)
            read = readers.read_image
        else:
            path, read = src, readers.read_pdf
        try:
            grids = read(path, path.suffix[1:])
        except readers.Unreadable as e:
            return dict(kind=kind, seed=seed, want=0, records=0, exact=0, cells=0, right=0, silent=0, error=str(e))
        got = [[c for c in r] for g in grids for r in g.rows]
        low = {(i, c) for g in grids for i, c, _ in g.meta.get("unsure", [])}
    norm = lambda c: " ".join((c or "").split())
    if KINDS.index(kind) >= 3:  # only the first page was pictured
        import pdfplumber

        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "a.pdf"
            pdf(rows, src, "borderless")
            with pdfplumber.open(src) as p:
                rows = rows[: len(p.pages[0].extract_text().splitlines())]
    want = [tuple(map(norm, r)) for r in rows[1:]]
    have = [tuple(map(norm, r)) for r in got]
    exact = sum((Counter(want) & Counter(have)).values())
    right = silent = 0
    for w in want:  # pair each true record with the row that shares most cells
        i, best = max(enumerate(have), key=lambda h: sum(a == b for a, b in zip(w, h[1])), default=(0, ()))
        for c, a in enumerate(w):
            ok = c < len(best) and best[c] == a
            right += ok
            silent += not ok and (i + 1, c) not in low
    return dict(kind=kind, seed=seed, want=len(want), exact=exact, cells=len(want) * len(want[0]), right=right,
                silent=silent, records=len(have), wrong=[w for w in want if w not in have][:3], seconds=round(time.time() - t, 1))  # fmt: skip


if __name__ == "__main__":
    os.environ["PETER_OCR_THREADS"] = "1"
    folder, workers = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 4
    first, count = (int(x) for x in (sys.argv[3:5] + [0, 4][len(sys.argv[3:5]) :]))
    seeds = range(first, first + count)
    with ProcessPoolExecutor(workers) as pool:
        runs = list(pool.map(one, [(folder, s, k) for s in seeds for k in KINDS]))
    for k in KINDS:
        rs = [r for r in runs if r["kind"] == k]
        total = lambda f: sum(r[f] for r in rs)
        errors = [r["error"] for r in rs if "error" in r]
        print(
            f"{k:15} records exact {total('exact')}/{total('want')}  cells right {total('right')}/{total('cells')} "
            f"({total('right') / max(total('cells'), 1):.1%})  wrong and not flagged {total('silent')}  {errors or ''}"
        )
    Path(tempfile.gettempdir(), "documents.json").write_text(json.dumps(runs))
