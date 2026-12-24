"""Find the tables inside a grid, and account for every row that is not a record."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from .semantics import LOOKUP, phrase

NUMERIC = re.compile(r"^\s*[-(+]?\s*[£$€₹¥]?\s*-?\d[\d,. ]*([eE][-+]?\d+)?\)?%?-?\s*$")
DATEISH = re.compile(r"^\s*(\d{4}-\d\d-\d\d.*|\d{1,2}[/.-](\d{1,2}|[A-Za-z]{3,9})[/.-]\d{2,4}.*)$")
FULL_SCAN_ROWS = 100_000


@dataclass
class Region:
    idx: int
    header_row: int | None  # source row number
    first: int  # first and last source rows of the body
    last: int
    cols: list[int]  # grid column positions
    names: list[str]
    context: list[str] = field(default_factory=list)  # titles found above the table
    issues: list[str] = field(default_factory=list)


def is_value(s: str) -> bool:
    return bool(NUMERIC.match(s) or DATEISH.match(s))


def _header_like(row: list[str | None], cols: list[int]) -> bool:
    cells = [row[c] for c in cols if row[c]]
    return (
        len(cells) >= 2
        and not any(is_value(c) for c in cells)
        and len(set(cells)) >= 0.5 * len(cells)
        and all(len(c) < 100 for c in cells)
    )


def _filled(row: list[str | None]) -> list[int]:
    return [i for i, c in enumerate(row) if c]


def _names(
    rows: list[list], h: int, cols: list[int], merged: list[list[int]], src: list[int], first_allowed: int
) -> list[str]:
    base = [(rows[h][c] or "").strip() for c in cols]
    if h - 1 >= first_allowed:
        up = rows[h - 1]
        up_filled = [c for c in cols if up[c]]
        spans = [m for m in merged if m[0] == src[h - 1] - 1]
        dup = len(set(filter(None, base))) < len([b for b in base if b])
        if len(up_filled) >= 1 and (spans or (dup and len(up_filled) >= 2)) and len(up_filled) < len(cols):
            group: dict[int, str] = {c: up[c] for c in up_filled}
            for _r0, c0, _r1, c1 in spans:
                for c in range(c0, c1 + 1):
                    if up[c0]:
                        group[c] = up[c0]
            if not spans:
                cur = None
                for c in cols:
                    cur = up[c] or cur
                    if cur:
                        group[c] = cur
            # The group label is only needed when the names under it are not distinct on their own.
            seen = Counter(base)
            base = [
                f"{group[c].strip()} {b}".strip() if c in group and (not b or seen[b] > 1) else b
                for c, b in zip(cols, base)
            ]
    return base


def unique_names(names: list[str]) -> list[str]:
    seen: Counter = Counter()
    out = []
    for i, n in enumerate(names):
        n = re.sub(r"\s+", " ", n).strip() or f"column {i + 1}"
        seen[n.lower()] += 1
        out.append(n if seen[n.lower()] == 1 else f"{n} {seen[n.lower()]}")
    return out


def find(
    rows: list[list[str | None]],
    src: list[int],
    meta: dict[str, Any],
    total_rows: int,
    last_src: int,
    filled: set[int] = frozenset(),
) -> list[Region]:
    """`rows` is the whole grid, or its head when the grid is very large. Then `filled` says which columns hold
    anything at all: a sensor may report its first value years into the file."""
    width = max((len(r) for r in rows), default=0)
    if not width:
        return []
    whole = len(rows) == total_rows
    if width == 1 and (one := _one_column(rows, src, last_src, "delimiter" in meta)):
        return [one]
    merged = meta.get("merged") or []
    blocks: list[tuple[int, int]] = []
    start = None
    for i, r in enumerate(rows + [[None] * width]):
        if any(r):
            start = i if start is None else start
        elif start is not None:
            blocks.append((start, i))
            start = None

    regions: list[Region] = []
    context: list[str] = []
    for a, b in blocks:
        for cols in _split_columns(rows[a:b], width):
            _block(rows, src, a, b, cols, merged, regions, context)
    if not whole and regions:
        regions = regions[:1]  # very large grids hold one table
        one = regions[0]
        one.last = last_src
        head = rows[src.index(one.header_row)] if one.header_row else [None] * width
        names = dict(zip(one.cols, one.names))
        one.cols = sorted(filled | set(one.cols))
        one.names = unique_names([names.get(c) or (head[c] or "").strip() for c in one.cols])
        if not one.header_row:
            one.names = [f"column {i + 1}" for i in range(len(one.cols))]
    for i, r in enumerate(regions):
        r.idx = i
    return regions


def _one_column(rows: list[list], src: list[int], last_src: int, text_file: bool) -> Region | None:
    """A file that is one list of numbers, dates or names, with or without a heading."""
    at = [i for i, r in enumerate(rows) if r and r[0]]
    cells = [rows[i][0] for i in at]
    if len(at) < 5:
        return None
    if sum(map(is_value, cells[1:])) < 0.9 * (len(at) - 1):
        # Names are short. A sheet with one column of words is more often a page of notes than a list.
        if not text_file or sum(len(c.split()) <= 8 for c in cells) < 0.9 * len(cells):
            return None
    head = cells[0]
    if is_value(head) or head in cells[1:]:
        return Region(0, None, src[at[0]], last_src, [0], ["column 1"], issues=["no_header"])
    return Region(0, src[at[0]], src[at[1]], last_src, [0], unique_names([head]))


def _split_columns(block: list[list], width: int) -> list[list[int]]:
    """Side-by-side tables are separated by an empty column and each has its own header."""
    used = [any(r[c] for r in block) for c in range(width)]
    groups: list[list[int]] = []
    for c in range(width):
        if used[c]:
            if c and used[c - 1] and groups:
                groups[-1].append(c)
            else:
                groups.append([c])
    everything = [c for g in groups for c in g]
    if len(groups) < 2 or len(block) < 3:
        return [everything]
    for g in groups:
        top = next((r for r in block if any(r[c] for c in g)), None)
        if len(g) < 2 or top is None or not _header_like(top, g):
            return [everything]
    out = [groups[0]]
    for g in groups[1:]:
        if _goes_on(block, out[-1], g):
            out[-1] = out[-1] + g
        else:
            out.append(g)
    return out


def _goes_on(block: list[list], left: list[int], right: list[int]) -> bool:
    """Whether what follows an empty column is the rest of the same table: numbers on the very same rows, under
    headings of their own, with nothing beside them that says what they are numbers of."""
    rows = lambda g: [i for i, r in enumerate(block) if any(r[c] for c in g)]
    at = rows(right)
    if at != rows(left):
        return False
    head = block[at[0]]
    names = [phrase(head[c] or "") for c in right]
    if set(names) & {phrase(head[c] or "") for c in left}:
        return False
    body = [r[c] for i in at[1:] for r in [block[i]] for c in right if r[c]]
    return bool(body) and sum(bool(NUMERIC.match(x)) for x in body) >= 0.95 * len(body)


def _block(
    rows: list, src: list[int], a: int, b: int, cols: list[int], merged: list, regions: list[Region], context: list[str]
) -> None:
    body = rows[a:b]
    widths = [sum(1 for c in cols if r[c]) for r in body]
    modal = Counter(w for w in widths if w > 1).most_common(1)
    if not modal or len(cols) < 2:
        if regions and len(cols) < len(regions[-1].cols) and set(cols) <= set(regions[-1].cols):
            regions[-1].last = src[b - 1]  # footnotes: classified later, still inside the table
        else:
            context += [c for r in body for c in r if c][:20]
        return
    target = max(2, 0.6 * max(modal[0][0], sorted(widths)[len(widths) // 2]))
    h = next((i for i in range(min(len(body), 30)) if widths[i] >= target), None)
    header = h if h is not None and _header_like(body[h], cols) else None
    below = body[h + 1 : h + 30] if header is not None else []
    typed_below = any(
        r[c] and is_value(r[c]) and not (body[h][c] and is_value(body[h][c])) for r in below for c in cols
    )
    if header is not None and b < len(rows) and body[h + 1 :] and all(w < 2 for w in widths[h + 1 :]):
        context += [c for r in body for c in r if c][:20]  # title lines such as "Payments during | May 2025"
        return
    prev = regions[-1] if regions else None
    if prev and (header is None or not typed_below) and set(cols) <= set(prev.cols):
        prev.last = src[b - 1]  # same table continuing after a blank row
        return
    if header is not None and prev and prev.header_row and cols == prev.cols:
        prev_header = rows[src.index(prev.header_row)]
        if [body[h][c] for c in cols] == [prev_header[c] for c in cols]:
            prev.last = src[b - 1]  # same header repeated after a blank row
            return
    if header is None:
        regions.append(
            Region(
                0,
                None,
                src[a],
                src[b - 1],
                cols,
                [f"column {i + 1}" for i in range(len(cols))],
                context[-5:],
                ["no_header"],
            )
        )
    else:
        base = _names(rows, a + h, cols, merged, src, a)
        labels = _second_header(body, h, cols, target)
        head = h
        if labels:
            better = sum(phrase(x) in LOOKUP for x in labels) > sum(phrase(x) in LOOKUP for x in base)
            if better:
                base, h = [x or y for x, y in zip(labels, base)], h + 1
            head = h if better else h + 1
        names = unique_names(base)
        ctx = context[-5:] + [c for r in body[:h] for c in r if c][:10]
        first = src[a + head] + 1
        regions.append(Region(0, src[a + h], first, max(src[b - 1], first - 1), cols, names, ctx))
    context.clear()


def _second_header(body: list, h: int, cols: list[int], target: float) -> list[str] | None:
    """System exports often put readable labels, or units, under the field names. Such a row has words exactly
    where every later row has numbers and dates."""
    if len(body) < h + 5 or not _header_like(body[h + 1], cols) or sum(1 for c in cols if body[h + 1][c]) < target:
        return None
    below = body[h + 2 : h + 32]
    typed = []
    for c in cols:
        got = [is_value(r[c]) for r in below if r[c]]
        if len(got) >= 3 and sum(got) >= 0.8 * len(got):
            typed.append(c)
    if len(typed) < 2 or not all(body[h + 1][c] for c in typed):
        return None
    return [(body[h + 1][c] or "").strip() for c in cols]


def joined(parts: list[str], op: str) -> str:
    """a OR b OR c, bracketed in halves so that a table of thousands of columns does not nest thousands deep."""
    if len(parts) <= 100:
        return f" {op} ".join(parts)
    half = len(parts) // 2
    return f"({joined(parts[:half], op)}) {op} ({joined(parts[half:], op)})"


def row_status_sql(
    r: Region, sum_rows: list[int], header: list[str | None] | None, edge_rows: list[int] | None = None
) -> str:
    """SQL CASE labelling each body row. Anything not 'record' is kept in _meta.rejected_rows."""
    cs = [f"c{c}" for c in r.cols]
    filled = joined([f"({c} IS NOT NULL)::INT" for c in cs], "+")
    first = f"trim(coalesce({', '.join(cs)}))"
    half = max(1, len(cs) // 2)
    label = r"^(sub|grand|running|overall)?[\s-]*totals?\s*[:=]?$|^(sub|grand)[\s-]*totals?\b|^totals?\s+(for|of)\b|^(count|sum)\s*[:=]$"
    parts = [f"WHEN ({filled}) = 0 THEN 'blank'"]
    if edge_rows:
        parts.append(f"WHEN _row IN ({','.join(map(str, edge_rows))}) THEN 'page_edge'")
    if header:
        same = joined([f"{c} IS NOT DISTINCT FROM {_lit(h)}" for c, h in zip(cs, header)], "AND")
        parts.append(f"WHEN {same} THEN 'repeated_header'")
    any_total = " OR ".join(f"regexp_matches(lower(trim({c})), '{label}')" for c in cs[:4])
    # Sparse as well as labelled: "Total Gas & Power Ltd" is a real supplier, not a total.
    parts.append(f"WHEN ({filled}) <= {half + 1} AND ({any_total}) THEN 'total'")
    parts.append(f"WHEN ({filled}) <= {half} AND regexp_matches(lower({first}), '\\stotal$') THEN 'total'")
    if len(cs) > 4:  # further along the row only a bare label counts, on a row with little else in it
        bare = joined(
            [f"regexp_full_match(lower(trim({c})), '((sub|grand|overall)[\\s-]*)?totals?\\s*[:=]?')" for c in cs[4:]],
            "OR",
        )
        parts.append(f"WHEN ({filled}) <= {min(half, 3)} AND ({bare}) THEN 'total'")
    if sum_rows:
        parts.append(f"WHEN _row IN ({','.join(map(str, sum_rows))}) AND ({filled}) <= {half} THEN 'total'")
    if len(cs) >= 3:
        parts.append(f"WHEN ({filled}) = 1 THEN 'note'")
    return "CASE " + " ".join(parts) + " ELSE 'record' END"


def _lit(v: str | None) -> str:
    return "NULL" if v is None else "'" + v.replace("'", "''") + "'"
