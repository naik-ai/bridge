"""HTML, Markdown, Word, XML, Avro and SQL dumps. Content is only ever read: nothing in a file is run or fetched."""

from __future__ import annotations

import re
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree as ET

from .readers import Grid, Unreadable, detect_encoding, from_doc, text

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
MAX_XML = 500 * 1024**2


def _text_file(path: Path) -> str:
    return path.read_text(encoding=detect_encoding(path), errors="replace")


def _grid(sheet: str, kind: str, rows: list[list], merged: list[list[int]] | None = None, **meta) -> Grid:
    clean = [[text(" ".join(c.split()) if c else c) for c in r] for r in rows]
    return Grid(sheet, kind, clean, list(range(1, len(clean) + 1)), meta={"merged": merged or [], **meta})


# ---- HTML ------------------------------------------------------------------
class _Tables(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[dict] = []
        self.done: list[dict] = []
        self.skip = 0
        self.has_text = False

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in ("script", "style", "template"):
            self.skip += 1
        elif tag == "table":
            self.stack.append({"rows": [], "cell": None, "caption": "", "in_caption": False})
        elif not self.stack:
            return
        elif tag == "caption":
            self.stack[-1]["in_caption"] = True
        elif tag == "tr":
            self._close()
            self.stack[-1]["rows"].append([])
        elif tag in ("td", "th"):
            self._close()
            t = self.stack[-1]
            if not t["rows"]:
                t["rows"].append([])
            a = dict(attrs)
            span = lambda k: min(max(int(a[k]), 1), 1000) if (a.get(k) or "").isdigit() else 1
            t["cell"] = {"text": [], "cols": span("colspan"), "rows": span("rowspan")}
        elif tag in ("br", "p", "div", "li"):
            self.handle_data(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "template"):
            self.skip = max(0, self.skip - 1)
        elif not self.stack:
            return
        elif tag == "caption":
            self.stack[-1]["in_caption"] = False
        elif tag in ("td", "th", "tr"):
            self._close()
        elif tag == "table":
            self._close()
            self.done.append(self.stack.pop())

    def handle_data(self, data: str) -> None:
        if self.skip:
            return
        self.has_text = self.has_text or bool(data.strip())
        if self.stack:
            t = self.stack[-1]
            if t["in_caption"]:
                t["caption"] += data
            elif t["cell"]:
                t["cell"]["text"].append(data)

    def _close(self) -> None:
        t = self.stack[-1]
        if t["cell"]:
            t["rows"][-1].append(t["cell"])
            t["cell"] = None


def _expand(rows: list[list[dict]]) -> tuple[list[list], list[list[int]]]:
    """Row spans repeat their value on every row they cover; column spans are recorded as merged cells."""
    out: list[list] = []
    merged: list[list[int]] = []
    carry: dict[int, tuple[int, str]] = {}
    for r, cells in enumerate(rows):
        line: dict[int, str] = {}
        for c, (left, v) in list(carry.items()):
            line[c] = v
            if left == 1:
                del carry[c]
            else:
                carry[c] = (left - 1, v)
        c = 0
        for cell in cells:
            while c in line:
                c += 1
            v = "".join(cell["text"])
            for k in range(cell["cols"]):
                line[c + k] = v if k == 0 else ""
                if cell["rows"] > 1:
                    carry[c + k] = (cell["rows"] - 1, line[c + k])
            if cell["cols"] > 1:
                merged.append([r, c, r, c + cell["cols"] - 1])
            c += cell["cols"]
        out.append([line.get(i, "") for i in range(max(line, default=-1) + 1)])
    return out, [m for m in merged if m[0] < 50]


def read_html(path: Path, ext: str, label: str = "", recipes: list[dict] | None = None) -> list[Grid]:
    """Ordinary tables first. A page without them, or one with a saved recipe, is read by web.py."""
    from . import web

    html = _text_file(path)
    if recipes:
        return web.read(html, label, recipes)
    p = _Tables()
    p.feed(html)
    p.close()
    while p.stack:  # unclosed tables are common in the wild
        p.handle_endtag("table")
    grids = []
    for t in p.done:
        rows, merged = _expand(t["rows"])
        if len(rows) > 1 and max(map(len, rows)) > 1:
            grids.append(_grid(" ".join(t["caption"].split()) or f"table {len(grids) + 1}", "html", rows, merged))
    if not grids:
        if not p.has_text and "<script" not in html.lower():
            raise Unreadable("Web page is empty", "empty")
        return web.read(html, label, [])
    return grids


def read_markdown(path: Path, ext: str) -> list[Grid]:
    grids: list[Grid] = []
    block: list[str] = []
    for line in [*_text_file(path).splitlines(), ""]:
        if "|" in line:
            block.append(line)
            continue
        if len(block) > 2 and re.fullmatch(r"[\s|:\-]+", block[1]) and "-" in block[1]:
            rows = [
                [c.replace("\\|", "|") for c in re.split(r"(?<!\\)\|", ln.strip().removeprefix("|").removesuffix("|"))]
                for i, ln in enumerate(block)
                if i != 1
            ]
            grids.append(_grid(f"table {len(grids) + 1}", "markdown", rows))
        block = []
    if not grids:
        raise Unreadable("Text has no tables", "needs_extraction")
    return grids


def _safe_xml(data: bytes) -> ET.Element:
    if re.search(rb"<!(DOCTYPE|ENTITY)", data[:100_000], re.I) or b"<\0!\0" in data[:200]:
        raise Unreadable("XML defines entities, which can be used to attack readers; not opened", "failed")
    try:
        return ET.fromstring(data)
    except (ET.ParseError, RecursionError) as e:
        raise Unreadable(f"Invalid XML: {e}") from e


# Signs that Word takes from the fonts Symbol and Wingdings, where a tick may be all that a cell says.
SIGNS = {0xA3: "≤", 0xB0: "°", 0xB1: "±", 0xB2: "″", 0xB3: "≥", 0xB4: "×", 0xB7: "•", 0xB9: "≠", 0xBB: "≈", 0xD6: "√",
         0x61: "α", 0x62: "β", 0x6D: "µ", 0xFC: "✓", 0xFB: "✗", 0xFE: "☑", 0xFD: "☒", 0xA8: "☐", 0x6F: "☐", 0xA7: "▪"}  # fmt: skip


def symbol(code: int) -> str:
    return SIGNS.get(code & 0xFF, "\N{REPLACEMENT CHARACTER}")


def signs(s: str) -> str:
    """The same fonts again, where their signs were typed as private characters."""
    return re.sub("[\uf020-\uf0ff]", lambda m: symbol(ord(m[0])), s)


def _said(e: ET.Element) -> str:
    """The text of a paragraph. What a tracked change deleted is kept under another name in the file, and left out."""
    out = []
    for t in e.iter():
        if t.tag not in (f"{W}t", f"{W}sym"):
            continue
        out.append(symbol(int(t.get(f"{W}char", "0"), 16)) if t.tag == f"{W}sym" else t.text or "")
    return signs("".join(out))


def read_docx(path: Path, ext: str) -> list[Grid]:
    try:
        with zipfile.ZipFile(path) as z:
            info = z.getinfo("word/document.xml")
            if info.file_size > MAX_XML:
                raise Unreadable("Document is too large to open safely")
            root = _safe_xml(z.read(info))
    except (KeyError, zipfile.BadZipFile) as e:
        raise Unreadable(f"Word document could not be opened: {e}") from e
    grids = []
    for tbl in root.iter(f"{W}tbl"):
        rows, merged = [], []
        above: dict[int, str] = {}
        for r, tr in enumerate(tbl.findall(f"{W}tr")):
            line: list[str] = []
            for tc in tr.findall(f"{W}tc"):
                v = " ".join(_said(p) for p in tc.iter(f"{W}p"))
                span = tc.find(f"{W}tcPr/{W}gridSpan")
                n = int(span.get(f"{W}val", "1")) if span is not None else 1
                vm = tc.find(f"{W}tcPr/{W}vMerge")
                if vm is not None and vm.get(f"{W}val") != "restart":
                    v = above.get(len(line), "")
                above[len(line)] = v
                if n > 1:
                    merged.append([r, len(line), r, len(line) + n - 1])
                line += [v] + [""] * (min(n, 1000) - 1)
            rows.append(line)
        if len(rows) > 1 and max(map(len, rows)) > 1:
            grids.append(_grid(f"table {len(grids) + 1}", "word", rows, merged))
    if not grids:
        has = any((t.text or "").strip() for t in root.iter(f"{W}t"))
        raise Unreadable("Document has no tables", "needs_extraction" if has else "empty")
    return grids


# ---- records ---------------------------------------------------------------
ABOUT_A_MAP = {"Esri", "idinfo", "dataIdInfo", "mdDateSt", "identificationInfo", "GEMINI_Metadata"}


def read_xml(path: Path, ext: str) -> list[Grid]:
    if path.stat().st_size > MAX_XML:
        raise Unreadable("XML file is too large to open safely")
    root = _safe_xml(path.read_bytes())
    name = lambda e: e.tag.rsplit("}", 1)[-1] if isinstance(e.tag, str) else ""
    if name(root) in ("MD_Metadata", "metadata") and {name(c) for c in root} & ABOUT_A_MAP:
        raise Unreadable("Describes the map file it belongs to. It holds no records", "unsupported")
    # A tag that repeats under any parent is a list under every parent, so one-item lists look the same.
    many: set[tuple[str, str]] = set()

    def scan(e: ET.Element) -> None:
        seen = set()
        for c in e:
            if name(c) in seen:
                many.add((name(e), name(c)))
            seen.add(name(c))
            scan(c)

    def convert(e: ET.Element):
        out: dict = {k.rsplit("}", 1)[-1]: v for k, v in e.attrib.items()}
        for c in e:
            v = convert(c)
            if (name(e), name(c)) in many:
                out.setdefault(name(c), []).append(v if isinstance(v, dict) else {"value": v})
            else:
                out[name(c)] = v
        body = (e.text or "").strip()
        if not out:
            return body
        if body:
            out["value"] = body
        return out

    scan(root)
    doc = convert(root)
    while isinstance(doc, dict) and len(doc) == 1 and isinstance(next(iter(doc.values())), (dict, list)):
        doc = next(iter(doc.values()))  # wrappers around the record list carry no information
    if not isinstance(doc, (dict, list)):
        raise Unreadable("XML does not contain records", "unsupported")
    return from_doc(doc, "xml")


def read_avro(path: Path, ext: str) -> list[Grid]:
    import fastavro

    with path.open("rb") as f:
        try:
            rows = list(fastavro.reader(f))
        except Exception as e:  # malformed files raise many types
            raise Unreadable(f"Avro file could not be read: {e}") from e
    if not rows:
        raise Unreadable("File has no records", "empty")
    return from_doc(rows, "avro")


NAME = r'(?:[`"\[]?[\w$ ]+[`"\]]?\.)*[`"\[]?([\w$ ]+?)[`"\]]?'
SQL_TOKEN = re.compile(
    r"\s*(?:(?P<open>\()|(?P<close>\))|(?P<comma>,)|(?P<end>;)"
    r"|(?:[NEBX]|_\w+\s)?'(?P<str>(?:[^'\\]|''|\\.)*)'|(?P<raw>[^\s,()';][^,()';]*))",
    re.S,
)
ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "0": ""}


def _names(s: str) -> list[str]:
    return [c.strip().strip('`"[]') for c in s.split(",")]


def read_sql(path: Path, ext: str) -> list[Grid]:
    """Rows from INSERT and COPY statements. The dump is parsed as text and never executed."""
    src = _text_file(path)
    heads: dict[str, list[str]] = {}
    for m in re.finditer(rf"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?{NAME}\s*\((.*?)\)[^()]*;", src, re.I | re.S):
        cols = [re.match(r'\s*[`"\[]?([\w$]+)', ln) for ln in re.split(r",(?![^()]*\))", m[2])]
        skip = {"primary", "foreign", "unique", "key", "constraint", "check", "index", "fulltext"}
        heads[m[1].lower()] = [c[1] for c in cols if c and c[1].lower() not in skip]
    tables: dict[tuple[str, tuple], list[list]] = {}
    pos, bad = 0, 0
    start = re.compile(
        rf"^\s*INSERT\s+(?:IGNORE\s+)?INTO\s+{NAME}\s*(?:\(([^()]*)\)\s*)?VALUES\s*"
        rf"|^\s*COPY\s+{NAME}\s*(?:\(([^()]*)\))?\s+FROM\s+stdin[^\n]*\n",
        re.I | re.M,
    )
    while m := start.search(src, pos):
        pos = m.end()
        name = (m[1] or m[3]).strip()
        cols = tuple(_names(m[2] or m[4] or "")) if (m[2] or m[4]) else tuple(heads.get(name.lower(), ()))
        out = tables.setdefault((name, cols), [])
        if m[3]:
            end = src.find("\n\\.", pos - 1)
            end = len(src) if end < 0 else end
            for ln in src[pos:end].splitlines():
                out.append(
                    [
                        None
                        if c == "\\N"
                        else re.sub(r"\\(.)", lambda e: {"n": "\n", "t": "\t", "r": "\r"}.get(e[1], e[1]), c)
                        for c in ln.split("\t")
                    ]
                )
            pos = end
            continue
        row, depth = None, 0
        value: list[str | None] = [None]
        while t := SQL_TOKEN.match(src, pos):
            pos = t.end()
            kind = t.lastgroup
            if kind == "open":
                depth += 1
                if depth == 1:
                    row, value = [], [None]
            elif kind == "close":
                depth -= 1
                if depth == 0 and row is not None:
                    out.append([*row, value[0]])
                    row = None
            elif kind == "comma":
                if depth == 1 and row is not None:
                    row.append(value[0])
                    value = [None]
            elif kind == "end":
                break
            elif kind == "str":
                v = re.sub(r"\\(.)", lambda e: ESCAPES.get(e[1], e[1]), t["str"].replace("''", "'"), flags=re.S)
                value[0] = (value[0] or "") + v
            elif depth == 0:
                pos = t.start()  # ON DUPLICATE KEY ... or the next statement
                break
            elif t["raw"].strip().upper() != "NULL":
                value[0] = (value[0] or "") + t["raw"].strip()
        if row is not None:
            bad += 1
    grids = []
    for (name, cols), rows in tables.items():
        if not rows:
            continue
        width = max(map(len, rows))
        header = list(cols) if len(cols) == width else [f"column {i + 1}" for i in range(width)]
        cells = [[text(v) for v in r] for r in rows]
        meta = {"error": f"{bad} statements were cut off"} if bad else {}
        grids.append(Grid(name, "sql", cells, list(range(1, len(rows) + 1)), header=header, meta=meta))
    if not grids:
        raise Unreadable("SQL file has no INSERT or COPY data", "unsupported")
    return grids
