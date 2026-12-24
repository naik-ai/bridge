"""Tables in Word 97 to 2003 documents (.doc). Only text and table marks are read. Macros and embedded objects are not
opened. The layout of the file is described in Microsoft's published specification, [MS-DOC]."""

from __future__ import annotations

import re
import struct
from bisect import bisect_right
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import NamedTuple, TypeVar

from .markup import _grid, signs, symbol
from .readers import Grid, Unreadable

IN_TABLE, ROW_END, DELETED, SYMBOL = 0x2416, 0x2417, 0x0800, 0x6A09
COLUMNS = 0xD608
NEAR = 30  # twentieths of a point
T = TypeVar("T")
SIZES = {0: 1, 1: 1, 2: 2, 3: 4, 4: 2, 5: 2, 7: 3}
FIELD = re.compile("\x13[^\x13\x14\x15]*(?:\x14([^\x13\x15]*))?\x15")  # {instruction | what it shows}


def tables(path: Path) -> tuple[list[list[list[str]]], bool]:
    """Every table as rows of cells, and whether the document has any text."""
    import olefile

    try:
        with olefile.OleFileIO(path) as o:
            main = o.openstream("WordDocument").read()
            if len(main) < 0x1AA:
                raise Unreadable("The Word document is damaged")
            flags = struct.unpack_from("<H", main, 0x0A)[0]
            if flags & 0x0100:
                raise Unreadable("The document is protected by a password")
            if struct.unpack_from("<H", main, 2)[0] < 0x00C1:
                raise Unreadable("Documents from before Word 97 are not read", "unsupported")
            side = o.openstream("1Table" if flags & 0x0200 else "0Table").read()
        return _tables(main, side)
    except (OSError, struct.error, IndexError, ValueError) as e:
        raise Unreadable(f"The Word document is damaged: {e}") from e


def _tables(main: bytes, side: bytes) -> tuple[list[list[list[str]]], bool]:
    # The body comes first, then footnotes, headers, macros, comments, endnotes and the text of boxes.
    body, *between, boxes = struct.unpack_from("<7i", main, 0x4C)
    boxed = body + sum(between)
    wanted = ((0, body), (boxed, boxed + boxes))
    starts, kinds = _runs(main, side, 0x102, 13, _marks)
    changes, looks = _runs(main, side, 0xFA, 1, _look)
    found: list[list[list[str]]] = []
    rows: list[tuple[list[str], Marks]] = []
    row: list[str] = []
    text: list[str] = []
    any_text = False

    def close() -> None:
        nonlocal rows, row
        if row:
            rows.append((row, Marks()))
        if rows:
            found.append(_squared(rows))
        rows, row = [], []

    spans = [
        (max(a, first), min(b, last), at + (max(a, first) - first) * (2 if wide else 1), wide)
        for a, b in wanted
        for first, last, at, wide in _pieces(main, side)
        if max(a, first) < min(b, last)
    ]
    for first, last, at, wide in spans:
        raw = main[at : at + (last - first) * (2 if wide else 1)]
        chars = raw.decode("utf-16-le", "replace") if wide else raw.decode("cp1252", "replace")
        for i, c in enumerate(chars):
            if c not in "\r\x07\x0c":
                k = bisect_right(changes, at + i * (2 if wide else 1)) - 1
                gone, symbol = looks[k] if k >= 0 else (False, None)
                if gone:
                    continue
                c = c if symbol is None else symbol
                text.append(c)
                any_text = any_text or not c.isspace()
                continue
            k = bisect_right(starts, at + i * (2 if wide else 1)) - 1
            mark = kinds[k] if k >= 0 else Marks()
            stray = c == "\x07" and not mark.inside  # only tables have this sign, whatever the formatting says
            if not mark.inside and not stray:
                close()
                text = []
            elif c == "\x07" and (mark.ends_row or (stray and row and not text)):
                if row:
                    rows.append((row, mark))
                row, text = [], []
            elif c == "\x07":
                row.append(_clean("".join(text)))
                text = []
            else:
                text.append("\n")
    close()
    return found, any_text


def _squared(rows: list[tuple[list[str], Marks]]) -> list[list[str]]:
    """Cells in the columns they stand in: a wide one takes several, and one merged with the cell above repeats it."""
    edges: list[int] = []
    for e in sorted({e for _, m in rows for e in m.edges}):
        if not edges or e - edges[-1] > NEAR:
            edges.append(e)
    out: list[list[str]] = []
    above: dict[int, str] = {}
    for cells, m in rows:
        if len(m.edges) != len(cells) + 1:
            out.append(cells)
            above = {}
            continue
        at = [bisect_right(edges, e) - 1 for e in m.edges]
        line = [""] * at[0]
        for i, text in enumerate(cells):
            if m.goes_on[i] and not text:
                text = above.get(at[i], "")
            above[at[i]] = text
            line += [text] + [""] * (max(at[i + 1] - at[i], 1) - 1)
        out.append(line)
    return out


def _clean(s: str) -> str:
    while (t := FIELD.sub(lambda m: m[1] or "", s)) != s:
        s = t
    return " ".join(signs(re.sub("[\x00-\x08\x0e-\x1f]", "", s.replace("\x1e", "-").replace("\x0b", " "))).split())


def _pieces(main: bytes, side: bytes) -> list[tuple[int, int, int, bool]]:
    """Where each run of characters is kept: first and last character, place in the file, and whether two bytes each."""
    at, size = struct.unpack_from("<II", main, 0x1A2)
    clx, i = side[at : at + size], 0
    while i < len(clx) and clx[i] == 1:  # formatting shared by pieces
        i += 3 + struct.unpack_from("<H", clx, i + 1)[0]
    if i >= len(clx) or clx[i] != 2:
        raise ValueError("its text cannot be found")
    plc = clx[i + 5 : i + 5 + struct.unpack_from("<I", clx, i + 1)[0]]
    n = (len(plc) - 4) // 12
    ends = struct.unpack_from(f"<{n + 1}i", plc)
    out = []
    for k in range(n):
        fc = struct.unpack_from("<I", plc, 4 * (n + 1) + 8 * k + 2)[0]
        narrow = bool(fc & 0x40000000)
        fc &= 0x3FFFFFFF
        out.append((ends[k], ends[k + 1], fc // 2 if narrow else fc, not narrow))
    return out


def _runs(main: bytes, side: bytes, where: int, width: int, read: Callable[[bytes], T]) -> tuple[list[int], list[T]]:
    """What the formatting says about each paragraph or run of characters, by its place in the file."""
    at, size = struct.unpack_from("<II", main, where)
    plc = side[at : at + size]
    n = (len(plc) - 4) // 8
    found: dict[int, T] = {}
    for k in range(max(n, 0)):
        page = (struct.unpack_from("<I", plc, 4 * (n + 1) + 4 * k)[0] & 0x3FFFFF) * 512
        block = main[page : page + 512]
        if len(block) < 512:
            continue
        count = block[511]
        if 4 * (count + 1) + width * count > 511:
            continue
        begins = struct.unpack_from(f"<{count + 1}I", block)
        for j in range(count):
            spot = block[4 * (count + 1) + width * j] * 2
            props = b""
            if spot and width == 1:
                props = block[spot + 1 : spot + 1 + block[spot]]
            elif spot:
                length = block[spot]
                props = (
                    block[spot + 1 : spot + 2 * length] if length else block[spot + 2 : spot + 2 + 2 * block[spot + 1]]
                )
                props = props[2:]  # the number of the style comes first
            found[begins[j]] = read(props)
    order = sorted(found)
    return order, [found[b] for b in order]


class Marks(NamedTuple):
    inside: bool = False  # the paragraph is in a table
    ends_row: bool = False
    edges: tuple[int, ...] = ()  # where the cells of the row begin, and where the last one ends
    goes_on: tuple[bool, ...] = ()  # cells that are merged with the one above


def _marks(props: bytes) -> Marks:
    said = dict(_properties(props))
    edges, goes_on = (), ()
    if (d := said.get(COLUMNS)) and len(d) > 3 and len(d) >= 3 + 2 * (d[2] + 1):
        n = d[2]
        edges = struct.unpack_from(f"<{n + 1}h", d, 3)
        first = 3 + 2 * (n + 1)
        flags = [
            struct.unpack_from("<H", d, first + 20 * i)[0] if first + 20 * i + 2 <= len(d) else 0 for i in range(n)
        ]
        goes_on = tuple(f >> 5 & 3 == 1 for f in flags)
    return Marks(any(said.get(IN_TABLE, b"")), any(said.get(ROW_END, b"")), edges, goes_on)


def _look(props: bytes) -> tuple[bool, str | None]:
    """Whether a tracked change has deleted the text, and the sign that stands for it if it is one from a symbol font."""
    gone, sign = False, None
    for code, value in _properties(props):
        if code == DELETED:
            gone = any(value)
        elif code == SYMBOL and len(value) == 4:
            sign = symbol(struct.unpack("<H", value[2:])[0])
    return gone, sign


def _properties(props: bytes) -> Iterator[tuple[int, bytes]]:
    i = 0
    while i + 2 <= len(props):
        code = struct.unpack_from("<H", props, i)[0]
        i += 2
        kind = code >> 13
        if kind != 6:
            size = SIZES[kind]
        elif code == COLUMNS:  # the columns of a table, the one property with a long length
            size = 1 + struct.unpack_from("<H", props, i)[0] if i + 2 <= len(props) else 2
        else:
            size = 1 + (props[i] if i < len(props) else 0)
        yield code, props[i : i + size]
        i += size


def read_doc(path: Path, ext: str) -> list[Grid]:
    found, any_text = tables(path)
    grids = []
    for rows in found:
        if len(rows) > 1 and max(map(len, rows)) > 1:
            grids.append(_grid(f"table {len(grids) + 1}", "word", rows))
    if not grids:
        raise Unreadable("Document has no tables", "needs_extraction" if any_text else "empty")
    return grids
