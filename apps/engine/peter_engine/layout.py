"""Tables that have no ruled lines: found from where words sit on the page. Used for plain PDFs, scans and photos."""

from __future__ import annotations

import os
import re
import statistics
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

BINS = 1000  # horizontal positions, as a share of the page width
MAX_PIXELS = 40_000_000
DPI = 200
SURE = 0.85  # below this the reading of a cell is shown as uncertain


@dataclass
class Word:
    text: str
    x0: float
    x1: float
    top: float
    bottom: float
    sure: float = 1.0
    chars: list[tuple[str, float, float]] = field(default_factory=list)  # (character, x0, x1) when known
    spaced: bool | None = None  # is there a stored space before it? None when the file does not say


@dataclass
class Page:
    no: int
    width: float
    height: float
    words: list[Word]
    turned: float = 0.0


@dataclass
class Row:
    page: int
    cells: list[str | None]
    sure: list[float]
    box: tuple[float, float, float, float]  # as shares of the page


@dataclass
class Line:
    page: Page
    words: list[Word]
    spans: list[tuple[float, float]] | None = None

    @property
    def top(self) -> float:
        return min(w.top for w in self.words)

    @property
    def bottom(self) -> float:
        return max(w.bottom for w in self.words)


def tolerance(page) -> float:
    """How far apart the tops of one line's characters may be: spreadsheets are sometimes printed a point high."""
    heights = [c["bottom"] - c["top"] for c in page.chars]
    return min(3.0, 0.35 * statistics.median(heights)) if heights else 3.0


def lines_of(page: Page) -> list[Line]:
    out: list[list[Word]] = []
    for w in sorted(page.words, key=lambda w: ((w.top + w.bottom) / 2, w.x0)):
        mid = (w.top + w.bottom) / 2
        for ln in reversed(out[-3:]):
            top, bottom = statistics.median(x.top for x in ln), statistics.median(x.bottom for x in ln)
            if top < mid < bottom and abs(mid - (top + bottom) / 2) < 0.5 * min(bottom - top, w.bottom - w.top):
                ln.append(w)
                break
        else:
            out.append([w])
    return [Line(page, sorted(ln, key=lambda w: w.x0)) for ln in out]


def _spans(line: Line) -> list[tuple[float, float]]:
    """Stretches of ink, joining words that are only a space apart."""
    if line.spans is None:
        line.spans = _find_spans(line)
    return line.spans


def _find_spans(line: Line) -> list[tuple[float, float]]:
    height = statistics.median(w.bottom - w.top for w in line.words)
    out: list[list[float]] = []
    for w in line.words:
        most = {None: 0.45 if w.chars else 0.2, True: 1.0, False: 0.1}[w.spaced]  # a scan's words come in phrases
        if out and w.x0 - out[-1][1] < most * height:
            out[-1][1] = max(out[-1][1], w.x1)
        else:
            out.append([w.x0, w.x1])
    k = BINS / line.page.width
    return [(a * k, b * k) for a, b in out]


FIGURE = re.compile(r"^[-(£$€]*[\d.,/:]*\d[\d.,/:)%-]*$")
MONTH = re.compile(r"^(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?$", re.I)


def _numeric(t: str) -> bool:
    return bool(FIGURE.match(t) or MONTH.match(t)) or t in ("-", "£", "$", "€")


def _heading(line: Line) -> bool:
    return not any(FIGURE.match(w.text) and sum(c.isdigit() for c in w.text) > 2 for w in line.words)


def _aligned(lines: list[Line]) -> list[float]:
    """Places where words start, or numbers end, at one position on most lines although what precedes them varies.
    That separates columns whose gap is no wider than a space."""
    starts: dict[int, list[tuple[float, float, bool]]] = {}
    ends: dict[int, list[tuple[float, float, bool]]] = {}
    for ln in lines:
        k = BINS / ln.page.width
        for prev, w in zip(ln.words, ln.words[1:]):
            if w.spaced:
                continue
            gap = (w.x0 - prev.x1) / max(w.bottom - w.top, 1e-6)
            fact = (w.x0 * k, gap, w.spaced is False or _numeric(prev.text) != _numeric(w.text))
            starts.setdefault(round(w.x0 * k), []).append(fact)
            if FIGURE.match(w.text):
                ends.setdefault(round(w.x1 * k), []).append(fact)
    out = []
    for places in (starts, ends):
        for x in places:
            near = [f for d in (-1, 0, 1) for f in places.get(x + d, [])]
            if len(places[x]) < max(len(places.get(x - 1, [])), len(places.get(x + 1, []))):
                continue
            if len(near) < max(0.5 * len(lines), 4):
                continue
            gaps = sorted(f[1] for f in near)
            changes = sum(f[2] for f in near) / len(near)
            if gaps[int(0.9 * (len(gaps) - 1))] - gaps[int(0.1 * (len(gaps) - 1))] >= 0.6 or changes >= 0.8:
                out.append(min(f[0] for f in near))
    return out


def columns(lines: list[Line]) -> list[float]:
    """Left edges of the columns: where white space runs down through nearly every line, or values line up."""
    rows = [(ln, sp) for ln, sp in zip(lines, map(_spans, lines)) if len(sp) >= 3]
    if len(rows) < 3:
        return []
    data = [r for r in rows if not _heading(r[0])]
    if len(data) < 3:
        data = rows
    spans = [sp for _, sp in data]
    ink = [0] * (BINS + 2)
    for s in spans:
        for a, b in s:
            for x in range(max(int(a), 0), min(int(b) + 1, BINS + 1)):
                ink[x] += 1
    few = max(len(spans) * 0.03, 0.5) if len(spans) >= 20 else 0.5
    edges, x = [], 0
    while x <= BINS:
        if ink[x] > few:
            start = x
            while x <= BINS and ink[x] > few:
                x += 1
            edges.append((start, x))
        else:
            x += 1
    cols = [[float(a), float(b)] for a, b in edges]
    height = statistics.median((w.bottom - w.top) * BINS / ln.page.width for ln, _ in rows for w in ln.words)
    data = [ln for ln, _ in data]
    for x in sorted(_aligned(data)):
        i = next((i for i, (a, b) in enumerate(cols) if a + 0.8 * height < x < b), None)
        if i is None:
            continue
        # Both sides must hold values of their own on several rows, or it is one column seen twice.
        k = BINS / data[0].page.width
        left = sum(any(cols[i][0] - 2 <= w.x0 * k and w.x1 * k <= x + 1.5 for w in ln.words) for ln in data)
        if left >= max(0.1 * len(data), 2):
            cols[i : i + 1] = [[cols[i][0], x - 1], [x, cols[i][1]]]
    if _heading(rows[0][0]):
        for a, b in rows[0][1]:
            over = [i for i, (s, e) in enumerate(cols) if s < b and e > a]
            if not over:  # a heading over an empty column still marks it
                cols.append([a, b])
                cols.sort()
            elif len(over) == 1 and (over[0] == 0 or a > cols[over[0] - 1][1]):
                cols[over[0]][0] = min(cols[over[0]][0], a)
        # A heading set left over numbers set right: neither its place nor theirs has the other.
        i = 0
        while i + 1 < len(cols):
            a, b = cols[i]
            own = [{sum(c[0] <= x + 1.5 for c in cols) - 1 for x, _ in sp} for sp in spans]
            alone = sum(i in f for f in own)  # only the odd long number reaches back under the heading
            empty = alone <= 0.05 * len(own) and not any(i in f and i + 1 in f for f in own)
            named = any(s < cols[i + 1][1] and e > cols[i + 1][0] for s, e in rows[0][1])
            if empty and not named and any(s < b and e > a for s, e in rows[0][1]):
                cols[i : i + 2] = [[a, cols[i + 1][1]]]
            i += 1
        # Numbers set right and words set left in one column look like two; one heading and never both filled says one.
        filled = [{sum(c[0] <= a + 1.5 for c in cols) - 1 for a, _ in sp} for sp in spans]
        i = 0
        while i + 1 < len(cols):
            left, right = (sum(j in f for f in filled) for j in (i, i + 1))
            both = sum(i in f and i + 1 in f for f in filled)
            shared = any(a < cols[i][1] and b > cols[i + 1][0] + 0.5 * height for a, b in rows[0][1])
            if shared and left and right and both <= 0.01 * min(left, right):
                cols[i : i + 2] = [[cols[i][0], cols[i + 1][1]]]
                filled = [{j - (j > i) for j in f} for f in filled]
            else:
                i += 1
    return [c[0] for c in cols]


def _fits(page_lines: list[Line], edges: list[float]) -> bool:
    """Does another page keep to these columns? Words may run over an edge now and then, not as a rule."""
    rows = [ln for ln in page_lines if len(_spans(ln)) >= 3]
    if not rows:
        return True
    for e in edges[1:]:
        over = 0
        for ln in rows:
            k = BINS / ln.page.width
            over += any(
                w.x0 * k < e - 3 and w.x1 * k > e + 3 and not any(abs(x * k - e) < 1.5 for _, x, _ in w.chars)
                for w in ln.words
            )
        if over > max(0.25 * len(rows), 1):
            return False
    filled = [sum(c is not None for c in _cells(ln, edges)[0]) for ln in rows]
    return statistics.median(filled) >= 0.5 * len(edges)


def _cells(line: Line, edges: list[float]) -> tuple[list[str | None], list[float]]:
    k = BINS / line.page.width
    parts: list[list[tuple[str, float, float]]] = [[] for _ in edges]
    sure = [1.0] * len(edges)
    at = lambda x: max((i for i, e in enumerate(edges) if e <= x * k + 1.5), default=0)
    spans = _spans(line)
    title = len(spans) < 3  # a sentence across the page, not a record
    heading = _heading(line)
    for w in line.words:
        whole = title or heading or not w.chars or bool(FIGURE.match(w.text))  # a number is never cut in two
        first, last = at(w.x0), at(w.x1 - 1e-6)
        if first == last or whole or (last - first == 1 and edges[last] / k > w.x1 - 0.15 * (w.bottom - w.top)):
            home = first
            if title:
                home = at(next(a for a, b in reversed(spans) if a <= w.x0 * k + 1e-6) / k)
            elif heading:
                a, b = next((a, b) for a, b in reversed(spans) if a <= w.x0 * k + 1e-6)
                stops = [*edges[1:], BINS]
                home = max(range(len(edges)), key=lambda i: min(b, stops[i]) - max(a, edges[i]))
            elif whole:
                home = at((w.x0 + w.x1) / 2)
            parts[home].append((w.text, w.x0, w.x1))
            sure[home] = min(sure[home], w.sure)
            continue
        for ch, x0, x1 in w.chars:  # text that ran into the next column is cut at that column's edge
            parts[at(x0)].append((ch, x0, x1))
    space = 0.12 * statistics.median(w.bottom - w.top for w in line.words)
    out: list[str | None] = []
    for ps in parts:
        t = ""
        for i, (c, x0, _) in enumerate(ps):
            t += c if i == 0 or x0 - ps[i - 1][2] < space else f" {c}"
        out.append(t.strip() or None)
    return out, sure


def tables(pages: list[Page]) -> list[list[Row]]:
    return strips(pages) or _tables(pages)


def strips(pages: list[Page]) -> list[list[Row]] | None:
    """A spreadsheet too wide for the paper is printed in strips: every page of its left columns, then every page of the
    next ones. The strips are put side by side only when each line of each strip stands level with a line of the first."""
    if len(pages) < 2 or any(p.turned or not p.words for p in pages):
        return None
    first = lines_of(pages[0])
    at = next((ln for ln in first if len(_spans(ln)) >= 3), None)
    if at is None or not _heading(at):
        return None
    off = 0.3 * statistics.median(w.bottom - w.top for w in at.words)
    top = lambda p: min(p.words, key=lambda w: w.top)
    words = lambda ln: " ".join(w.text for w in ln.words)
    heads = {0: words(at)}
    for i, p in enumerate(pages[1:], 1):
        if (p.width, p.height) != (pages[0].width, pages[0].height):
            return None
        if abs(top(p).top - at.top) <= off and _heading(ln := lines_of(p)[0]):
            heads[i] = words(ln)
    for size in heads:
        starts = range(0, len(pages), size) if size else []
        if 2 <= len(starts) <= 12 and len({heads.get(i, heads[0]) for i in starts}) == len(starts):
            if got := _side_by_side(pages, list(starts), size, off):
                return [got]
    return None


def _side_by_side(pages: list[Page], starts: list[int], size: int, off: float) -> list[Row] | None:
    lines = [lines_of(p) for p in pages]
    if len(lines[size - 1]) < 2 and size > 1:
        return None
    # The first strip's last page must be as short as some other's, or the pages do not run in step.
    ends = [max(ln.bottom for ln in lines[s + size - 1]) for s in starts if s + size <= len(pages)]
    if len(ends) < 2 or min(abs(ends[0] - e) for e in ends[1:]) > off:
        return None
    made = []
    for s in starts:
        got = _tables(pages[s : s + size])
        if not got:  # a strip of one column
            got = [
                [_row([ln], [" ".join(w.text for w in ln.words)], [min(w.sure for w in ln.words)]) for ln in part]
                for part in [[ln for some in lines[s : s + size] for ln in some]]
            ]
        if len(got) != 1:
            return None
        made.append(got[0])
    index = {p.no: i for i, p in enumerate(pages)}
    height = pages[0].height
    level: dict[int, list[tuple[float, list[Row | None]]]] = {}
    for r in made[0]:
        level.setdefault(index[r.page], []).append((r.box[1] * height, [r]))
    alone = 0
    for n, (s, rows) in enumerate(zip(starts[1:], made[1:]), 1):
        for r in rows:
            y = r.box[1] * height
            here = level.setdefault(index[r.page] - s, [])
            near = min(here, key=lambda b: abs(b[0] - y), default=None)
            if near is None or abs(near[0] - y) > off:
                alone += 1  # such as a total under the last row, printed in this strip only
                near = (y, [])
                here.append(near)
            elif len(near[1]) > n:
                return None
            near[1].extend([None] * (n - len(near[1])))
            near[1].append(r)
    if alone > max(3, 0.001 * sum(map(len, made[1:]))):
        return None
    widths = [len(rows[0].cells) for rows in made]
    out = []
    for i in sorted(level):
        for _, got in sorted(level[i], key=lambda b: b[0]):
            got = got + [None] * (len(starts) - len(got))
            cells = [c for x, n in zip(got, widths) for c in (x.cells if x else [None] * n)]
            sure = [c for x, n in zip(got, widths) for c in (x.sure if x else [1.0] * n)]
            some = next(x for x in got if x)
            out.append(Row(some.page, cells, sure, some.box))
    return out


def _tables(pages: list[Page]) -> list[list[Row]]:
    """One list of rows per table. Every word of every page lands in some row, so nothing is dropped unseen."""
    by_page = [(p, ln) for p, ln in ((p, lines_of(p)) for p in pages) if ln]
    groups: list[tuple[list[Line], list[float]]] = []
    while by_page:
        # The longest run of pages from here that shares one set of columns.
        size, edges = 1, columns(by_page[0][1])
        own, bad, step = edges, len(by_page) + 1, len(by_page)
        while size + 1 < bad and len(own) >= 2:
            run = by_page[:step]
            got = columns([x for _, ln in run for x in ln])
            same = all(abs(p.width - run[0][0].width) < 2 or p.turned for p, _ in run)
            if same and len(got) >= 2 and len(got) >= 0.6 * len(own) and all(_fits(ln, got) for _, ln in run):
                size, edges = step, got
            else:
                bad = step
            step = min(size * 2, (size + bad) // 2) if size * 2 < bad else (size + bad) // 2
        lines = [x for _, ln in by_page[:size] for x in ln]
        if groups and len(edges) < 2:  # a page of prose stays with the table before it as plain lines
            seen, known = groups[-1]
            if len(known) >= 2 and _fits(lines, known):
                groups[-1] = (seen + lines, known)
                by_page = by_page[size:]
                continue
        groups.append((lines, edges))
        by_page = by_page[size:]
    out = []
    for lines, edges in groups:
        if len(edges) < 2:
            continue
        rows: list[Row] = []
        ink = _ink(lines, edges)
        i = 0
        while i < len(lines):
            n, cells = _stacked_heading(lines[i : i + 5], edges, ink)
            some = lines[i : i + n]
            if cells:
                sure = [min(x.sure for ln in some for x in ln.words)] * len(edges)
            else:
                cells, sure = _cells(lines[i], edges)
            rows.append(_row(some, cells, sure))
            i += n
        out.append(_join_wrapped(rows))
    return out


def _row(some: list[Line], cells: list[str | None], sure: list[float]) -> Row:
    w, h = some[0].page.width, some[0].page.height
    words = [x for ln in some for x in ln.words]
    box = (min(x.x0 for x in words) / w, some[0].top / h, max(x.x1 for x in words) / w)
    box = (*box, max(ln.bottom for ln in some) / h)
    return Row(some[0].page.no, cells, sure, tuple(round(v, 4) for v in box))


def _ink(lines: list[Line], edges: list[float]) -> list[tuple[float, float]]:
    """How far the values of each column really reach, leaving out the odd one that runs over."""
    ends: list[list[tuple[float, float]]] = [[] for _ in edges]
    for ln in lines:
        if len(_spans(ln)) < 3 or _heading(ln):
            continue
        k = BINS / ln.page.width
        for w in ln.words:
            ends[max((i for i, e in enumerate(edges) if e <= w.x0 * k + 1.5), default=0)].append((w.x0 * k, w.x1 * k))
    out = []
    for i, xs in enumerate(ends):
        stop = edges[i + 1] if i + 1 < len(edges) else BINS
        right = sorted(x for _, x in xs)
        out.append((min(x for x, _ in xs), min(right[int(0.9 * (len(right) - 1))], stop)) if xs else (edges[i], stop))
    return out


def _stacked_heading(lines: list[Line], edges: list[float], ink: list[tuple[float, float]]) -> tuple[int, list | None]:
    """Headings written over several lines, set closer to each other than to the first record below them."""
    n = 0
    height = statistics.median(w.bottom - w.top for w in lines[0].words)
    gap = lambda a, b: (b.top - a.bottom) / max(height, 1e-6)
    while n < len(lines) and _heading(lines[n]) and lines[n].page is lines[0].page:
        if n and gap(lines[n - 1], lines[n]) > 0.35:
            break
        n += 1
    if n < 2 or n == len(lines) or not any(len(_spans(ln)) >= 3 for ln in lines[:n]):
        return 1, None
    widest = max(gap(a, b) for a, b in zip(lines[: n - 1], lines[1:n]))
    if lines[n].page is not lines[0].page or gap(lines[n - 1], lines[n]) < widest + 0.15 or len(_spans(lines[n])) < 3:
        return 1, None
    out: list[list[str]] = [[] for _ in edges]
    k = BINS / lines[0].page.width
    for ln in lines[:n]:
        for a, b in _spans(ln):
            shared = [min(b, y) - max(a, x) for x, y in ink]
            over = [i for i, s in enumerate(shared) if s > 0.3 * min(b - a, ink[i][1] - ink[i][0])]
            if len(over) > 1:  # one heading above several columns: a second level, not a second line
                return 1, None
            mid = (a + b) / 2
            i = max(range(len(edges)), key=lambda j: (shared[j], -abs(mid - sum(ink[j]) / 2)))
            out[i].append(" ".join(w.text for w in ln.words if a - 1e-6 <= w.x0 * k and w.x1 * k <= b + 1e-6))
    return n, [" ".join(t) or None for t in out]


def _join_wrapped(rows: list[Row]) -> list[Row]:
    """A second line of a long cell has nothing in the columns that every record fills."""
    full = [r for r in rows if sum(c is not None for c in r.cells) >= 3]
    if len(full) < 3:
        return rows
    n = len(rows[0].cells)
    always = [i for i in range(n) if sum(r.cells[i] is not None for r in full) >= 0.9 * len(full)]
    figures = {i for i in always if not _wordy(full, i)}
    steps = [b.box[1] - a.box[1] for a, b in zip(full, full[1:]) if a.page == b.page and b.box[1] > a.box[1]]
    step = statistics.median(steps) if steps else 0
    out: list[Row] = []
    for r in rows:
        last = out[-1] if out else None
        filled = [i for i, c in enumerate(r.cells) if c is not None]
        if (
            last
            and len(always) >= 2
            and last.page == r.page
            and sum(c is not None for c in last.cells) >= 3
            and not any(i in figures for i in filled)
            and sum(i in always for i in filled) < len(always)
            and all(last.cells[i] is not None for i in filled)
            and all(not re.search(r"\d{3}|total", r.cells[i] or "", re.I) for i in filled)
            and 0 < r.box[1] - last.box[3] < 0.35 * (last.box[3] - last.box[1])
            and r.box[1] - last.box[1] < 0.9 * step
        ):
            for i in filled:
                last.cells[i] = f"{last.cells[i]} {r.cells[i]}"
                last.sure[i] = min(last.sure[i], r.sure[i])
            last.box = (*map(min, zip(last.box[:2], r.box[:2])), *map(max, zip(last.box[2:], r.box[2:])))
        else:
            out.append(r)
    return out


def _wordy(rows: list[Row], i: int) -> bool:
    texts = [r.cells[i] for r in rows if r.cells[i]]
    return sum(bool(re.search(r"[A-Za-z]{3}", t)) for t in texts) > 0.7 * len(texts)


# ---- pages with a text layer -------------------------------------------------
def text_page(page: Any) -> Page:
    # Most files store the spaces inside a cell and none between cells, which settles where a cell ends.
    before = {id(c): p for p, c in zip(page.chars, page.chars[1:])}
    spaces = sum(c["text"] == " " for c in page.chars)
    known = spaces > 0.02 * len(page.chars)
    words = []
    for w in page.extract_words(return_chars=True, x_tolerance_ratio=0.2, y_tolerance=tolerance(page)):
        chars = [(c["text"], c["x0"], c["x1"]) for c in w["chars"]]
        p = before.get(id(w["chars"][0]))
        near = p is not None and p["text"] == " " and abs(w["x0"] - p["x1"]) < 0.5 * (w["bottom"] - w["top"])
        near = near and abs(p["top"] - w["top"]) < 0.5 * (w["bottom"] - w["top"])
        words.append(
            Word(w["text"], w["x0"], w["x1"], w["top"], w["bottom"], chars=chars, spaced=near if known else None)
        )
    return Page(page.page_number, float(page.width), float(page.height), words)


# ---- pictures ----------------------------------------------------------------
_engine: Any = None
_lock = threading.Lock()


def _ocr() -> Any:
    global _engine
    if _engine is None:
        import logging

        from rapidocr import RapidOCR

        logging.getLogger("RapidOCR").setLevel(logging.ERROR)
        threads = int(os.environ.get("PETER_OCR_THREADS", -1))
        _engine = RapidOCR(
            params={
                "Global.log_level": "error",
                "Global.use_cls": False,
                "EngineConfig.onnxruntime.intra_op_num_threads": threads,
            }
        )
    return _engine


def _read(img: Any) -> list[tuple[Any, str, float]]:
    import numpy as np

    with _lock:
        got = _ocr()(np.asarray(img)[:, :, ::-1])
    return [] if got.boxes is None else list(zip(got.boxes, got.txts, got.scores))


def picture_page(img: Any, no: int) -> Page:
    """Read one picture. A page lying on its side or slightly askew is straightened first."""
    import math

    img = img.convert("RGB")
    if img.width * img.height > MAX_PIXELS:
        k = math.sqrt(MAX_PIXELS / (img.width * img.height))
        img = img.resize((int(img.width * k), int(img.height * k)))
    found, turned = _read(img), 0.0
    side = lambda b: (math.dist(b[0], b[1]), math.dist(b[1], b[2]))
    sense = lambda f: sum(s * len(t) for _, t, s in f) / max(sum(len(t) for _, t, _ in f), 1)
    long = [b for b, t, _ in found if len(t) >= 4]
    lying = bool(long) and sum(side(b)[1] > side(b)[0] for b in long) > 0.6 * len(long)
    if lying or (found and sense(found) < 0.8):  # on its side or upside down
        best = (0.0, 0.0 if lying else sense(found), found)
        for a in (90, 270) if lying else (180,):
            f = _read(img.rotate(a, expand=True))
            best = max(best, (a, sense(f), f), key=lambda x: x[1])
            if best[1] > 0.9:
                break
        turned, _, found = best
        img = img.rotate(turned, expand=True)
    slopes = [math.degrees(math.atan2(b[1][1] - b[0][1], b[1][0] - b[0][0])) for b, t, _ in found if len(t) >= 6]
    if slopes and 0.4 < abs(skew := statistics.median(slopes)) < 20:
        img = img.rotate(skew, expand=True, fillcolor="white", resample=3)
        found, turned = _read(img), turned + skew
    words = [
        Word(t.strip(), float(min(p[0] for p in b)), float(max(p[0] for p in b)), float(min(p[1] for p in b)),
             float(max(p[1] for p in b)), float(s))
        for b, t, s in found if t.strip()
    ]  # fmt: skip
    return Page(no, img.width, img.height, words, round(turned, 2))


def pdf_picture(path: Path, no: int, dpi: int = DPI) -> Any:
    import pypdfium2

    pdf = pypdfium2.PdfDocument(str(path))
    try:
        page = pdf[no - 1]
        scale = min(dpi / 72, (MAX_PIXELS / max(page.get_width() * page.get_height(), 1)) ** 0.5)
        return page.render(scale=scale).to_pil()
    finally:
        pdf.close()
