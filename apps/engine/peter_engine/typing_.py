"""Column typing. Conversion rules are SQL so that they run over millions of rows inside DuckDB."""

from __future__ import annotations

import re
from dataclasses import dataclass

NULLS = "('', '-', '--', 'n/a', '#n/a', 'null', 'nan')"
NULLS_TYPED = "('', '-', '--', 'n/a', '#n/a', 'null', 'nan', 'na', 'none', 'nil', 'tbc', '.', '..')"  # SAS and Stata write a missing number as a dot
ISO = [
    "%Y-%m-%d",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M:%SZ",
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S.%fZ",
    "%Y/%m/%d",
]
NAMED = ["%d-%b-%y", "%d-%b-%Y", "%d %b %y", "%d %b %Y", "%d %B %Y", "%d-%B-%Y", "%b %d, %Y", "%B %d, %Y"]
DMY = [f"%d{s}%m{s}{y}{t}" for s in "/-." for y in ("%y", "%Y") for t in ("", " %H:%M", " %H:%M:%S")]
MDY = [f"%m{s}%d{s}{y}{t}" for s in "/-." for y in ("%y", "%Y") for t in ("", " %H:%M", " %H:%M:%S")]
SLASHED = r"^\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}( .*)?$"


@dataclass
class Kind:
    kind: str  # integer decimal double date timestamp boolean text empty
    fmt: str = ""  # dot|comma for numbers, dmy|mdy|iso|ambiguous for dates
    scale: int = 0
    clean: bool = False  # every value is known to convert

    @property
    def sql_type(self) -> str:
        return {
            "integer": "BIGINT",
            "decimal": "DECIMAL(24,4)",
            "double": "DOUBLE",
            "date": "DATE",
            "timestamp": "TIMESTAMP",
            "boolean": "BOOLEAN",
        }.get(self.kind, "VARCHAR")


def _fmts(f: list[str]) -> str:
    return "[" + ",".join(f"'{x}'" for x in f) + "]"


MACROS = [
    "CREATE OR REPLACE TEMP MACRO off4(x) AS abs(try_cast(x AS DOUBLE) - round(try_cast(x AS DOUBLE), 4))",
    # £1,234.50  (1,234.50)  1234.50-  1.234,50.  Accounting formats print zero as £-
    r"""CREATE OR REPLACE TEMP MACRO num_core(x) AS
        regexp_replace(regexp_replace(trim(x), '(GBP|USD|EUR|[£$€₹¥\s])', '', 'g'), '^\((.*)\)$|^(.*)-$', '-\1\2')""",
    r"""CREATE OR REPLACE TEMP MACRO num_dot(x) AS CASE
        WHEN regexp_full_match(num_core(x), '[+-]?(\d{1,3}(,\d{3})+|\d+)?(\.\d+)?([eE][+-]?\d+)?')
             AND regexp_matches(num_core(x), '\d')
        THEN replace(num_core(x), ',', '')
        WHEN regexp_full_match(trim(x), '[£$€₹¥]\s*-') THEN '0' END""",
    r"""CREATE OR REPLACE TEMP MACRO num_comma(x) AS CASE
        WHEN regexp_full_match(num_core(x), '[+-]?(\d{1,3}(\.\d{3})+|\d+)(,\d+)?')
        THEN replace(replace(num_core(x), '.', ''), ',', '.') END""",
    f"CREATE OR REPLACE TEMP MACRO d_iso(x) AS coalesce(try_strptime(trim(x), {_fmts(ISO + NAMED)}), "
    r"CASE WHEN regexp_full_match(trim(x), '\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d(\.\d+)?)?[+-]\d\d:?\d\d') "
    "THEN try_cast(trim(x) AS TIMESTAMP) END)",  # offsets are converted to UTC
    f"CREATE OR REPLACE TEMP MACRO d_dmy(x) AS coalesce(try_strptime(trim(x), {_fmts(DMY)}), d_iso(x))",
    f"CREATE OR REPLACE TEMP MACRO d_mdy(x) AS coalesce(try_strptime(trim(x), {_fmts(MDY)}), d_iso(x))",
    r"CREATE OR REPLACE TEMP MACRO d_serial(x) AS CASE WHEN regexp_full_match(trim(x), '[2-6]\d{4}') "
    "THEN (DATE '1899-12-30' + trim(x)::INT)::TIMESTAMP END",
    # A cell printed as ##### was too narrow for its value, and #REF! is a formula that failed. Either way the value is
    # unknown and says nothing about its column.
    r"CREATE OR REPLACE TEMP MACRO clipped(x) AS regexp_full_match(trim(coalesce(x, '')), "
    r"'#{3,}|#(REF!|N/A|VALUE!|DIV/0!|NAME\?|NUM!|NULL!|SPILL!|CALC!|FIELD!|BLOCKED!)')",
    f"CREATE OR REPLACE TEMP MACRO blank(x) AS (x IS NULL OR lower(trim(x)) IN {NULLS})",
    f"CREATE OR REPLACE TEMP MACRO blank_typed(x) AS (x IS NULL OR lower(trim(x)) IN {NULLS_TYPED})",
]
ID_NAME = re.compile(r"\b(id|no|number|code|ref|reference|crn|postcode|zip|phone|telephone|sku|account|tailnum)\b")


# {v} is the raw value, {k} whether it is present; {d} {m} are both date readings, {p} {c} both number readings.
METRICS = {
    "n": "{k}",
    "clipped": "clipped({v})",
    "bool": "lower(trim({v})) IN ('true','false','yes','no','y','n')",
    "lead0": r"regexp_matches(trim({v}), '^0\d')",
    # Too long for a number, unless it is a fraction written out in full: 0.000764238630508426 is one.
    "big": r"length(regexp_replace({v}, '\D', '', 'g')) > 18 "
    r"AND NOT regexp_full_match(trim({v}), '[-+]?\d{{0,15}}\.\d+([eE][-+]?\d+)?')",
    "money": r"regexp_matches({v}, '[£$€₹¥]|\d,\d{{3}}|^\(.*\)$')",
}
NUMBER_METRICS = {
    "dot": "{k} AND {p} IS NOT NULL",
    "comma": "{k} AND {c} IS NOT NULL",
    "frac": "{k} AND regexp_matches({p}, '[.eE]')",
    "exp": "regexp_matches({p}, '[eE]')",
    # Written with an exponent and not exact at four decimals. Adding up pounds and pence in Excel leaves 9.09E-13 where
    # zero should be, always a whole number of 2^-44ths, which a real small number such as 3E-9 is not.
    "far": "regexp_matches({p}, '[eE]') AND (abs(try_cast({p} AS DOUBLE)) >= 1e15 OR off4({p}) > 1e-7 "
    "OR abs(off4({p}) * pow(2, 44) - round(off4({p}) * pow(2, 44))) > 0.02)",
    "part": "regexp_matches({p}, '[.eE]') AND try_cast({p} AS DOUBLE) % 1 <> 0",
    # More than 4 decimals that mean something. Excel stores 929548.94 as 929548.9400000003, which does not count.
    "fine": r"regexp_matches({p}, '\.\d{{5,}}') AND off4({p}) > greatest(1e-9, abs(try_cast({p} AS DOUBLE)) * 1e-14)",
}
DATE_METRICS = {
    "dmy": "{k} AND {d} IS NOT NULL",
    "mdy": "{k} AND {m} IS NOT NULL",
    "slashed": "regexp_matches(trim({v}), '" + SLASHED.replace("{", "{{").replace("}", "}}") + "')",
    "version": r"regexp_full_match(trim({v}), '\d{{1,2}}\.\d\.\d{{1,2}}|\d\.\d{{1,2}}\.\d{{1,2}}|\d{{1,2}}\.\d{{1,2}}\.\d')",
    "serial": "{k} AND regexp_full_match(trim({v}), '[2-6]\\d{{4}}')",  # Excel's day number
    "timed": "{d}::TIME != TIME '00:00:00' OR {m}::TIME != TIME '00:00:00'",
}
SAMPLE = 3000


def profile(con, table: str, cols: list[str], rows: int) -> list[dict]:
    """Count how each column's values convert. Small tables take one query. Columns of large tables are screened on
    an even sample, and only the conversions that could apply are then run in full, over distinct values."""
    if rows <= 2 * SAMPLE:
        out = _count(con, table, cols, "1", [NUMBER_METRICS, DATE_METRICS])
        return [_serials(con, table, c, s) for c, s in zip(cols, out)]
    out: list[dict] = []
    for col in cols:
        s = _count(con, table, [col], "1", [NUMBER_METRICS, DATE_METRICS], f" WHERE _row % {rows // SAMPLE} = 0")[0]
        groups = [NUMBER_METRICS, DATE_METRICS]
        if s["n"]:
            hits = (max(s["dot"], s["comma"]), max(s["dmy"], s["mdy"]))
            groups = [g for g, n in zip(groups, hits) if n >= 0.5 * s["n"]]
            if not groups and s["bool"] < s["n"]:
                out.append(s)
                continue
        full = _count(con, f"(SELECT {col}, count(*) AS n FROM {table} GROUP BY 1)", [col], "n", groups)
        out.append(_serials(con, table, col, full[0]))
    return out


def profile_many(con, piled: str, widths: dict[int, int]) -> dict[int, list[dict]]:
    """The same counts for many small tables in one query. `piled` holds (part, vals), a list of values per record."""
    want = METRICS | NUMBER_METRICS | DATE_METRICS
    at = dict(v="v", k="k", p="p", c="c", d="d", m="m")
    sel = ", ".join(f"coalesce(sum(n) FILTER ({e.format(**at)}), 0)::BIGINT" for e in want.values())
    rows = con.execute(
        f"SELECT part, i, {sel}, coalesce(max(length(regexp_extract(p, '\\.(\\d+)$', 1))), 0) FROM ("
        "SELECT *, NOT blank_typed(v) AND NOT clipped(v) AS k, num_dot(v) AS p, num_comma(v) AS c, d_dmy(v) AS d, "
        "d_mdy(v) AS m FROM (SELECT part, i, v, count(*) AS n FROM (SELECT part, unnest(vals) AS v, "
        f"generate_subscripts(vals, 1) - 1 AS i FROM {piled}) GROUP BY ALL)) GROUP BY part, i"
    ).fetchall()
    names = [*want, "scale"]
    zero = dict.fromkeys(names, 0)
    out = {part: [dict(zero) for _ in range(w)] for part, w in widths.items()}
    for part, i, *counts in rows:
        one = f"(SELECT vals[{i + 1}] AS v FROM {piled} WHERE part={part})"
        out[part][i] = _serials(con, one, "v", dict(zip(names, counts)))
    return out


def _serials(con, table: str, c: str, s: dict) -> dict:
    """Day numbers among real dates are dates too, when nearly all fall in the same period as the written ones."""
    if s["serial"] and max(s["dmy"], s["mdy"]) >= 0.5 * s["n"]:
        read = "d_dmy" if s["dmy"] >= s["mdy"] else "d_mdy"
        inside = con.execute(
            f"WITH w AS (SELECT min({read}({c})) - INTERVAL 31 DAY AS a, max({read}({c})) + INTERVAL 31 DAY AS b "
            f"FROM {table}) SELECT count(*) FILTER (d_serial({c}) BETWEEN a AND b) FROM {table}, w"
        ).fetchone()[0]
        s["serial_dates"] = s["serial"] if inside >= 0.95 * s["serial"] else 0
    return s


def _count(con, source: str, cols: list[str], weight: str, groups: list[dict], where: str = "") -> list[dict]:
    want = dict(METRICS)
    for g in groups:
        want |= g
    names = [*want, *(["scale"] if NUMBER_METRICS in groups else [])]
    once, sel = ([] if weight == "1" else [weight]), []
    for i, c in enumerate(cols):
        # Each conversion is worked out once here and only counted below.
        once += [f"{c} AS v{i}", f"NOT blank_typed({c}) AND NOT clipped({c}) AS k{i}"]
        if NUMBER_METRICS in groups:
            once += [f"num_dot({c}) AS p{i}", f"num_comma({c}) AS c{i}_"]
        if DATE_METRICS in groups:
            once += [f"d_dmy({c}) AS d{i}", f"d_mdy({c}) AS m{i}"]
        at = dict(v=f"v{i}", k=f"k{i}", p=f"p{i}", c=f"c{i}_", d=f"d{i}", m=f"m{i}")
        sel += [f"coalesce(sum({weight}) FILTER ({e.format(**at)}), 0)::BIGINT" for e in want.values()]
        if "scale" in names:
            sel.append(f"coalesce(max(length(regexp_extract(p{i}, '\\.(\\d+)$', 1))), 0)")
    if not sel:
        return []
    row = con.execute(f"SELECT {', '.join(sel)} FROM (SELECT {', '.join(once)} FROM {source}{where})").fetchone()
    zero = dict.fromkeys([*METRICS, *NUMBER_METRICS, *DATE_METRICS, "scale"], 0)
    k = len(names)
    return [zero | dict(zip(names, row[i * k : (i + 1) * k])) for i in range(len(cols))]


THRESHOLD = 0.9


def decide(p: dict, header: str) -> Kind:
    kind = _decide(p, header)
    if p.get("clipped") and kind.kind != "text":
        kind.clean = False  # so each one is listed as a cell that could not be read
    return kind


def _decide(p: dict, header: str) -> Kind:
    n = p["n"]
    if not n:
        return Kind("empty", clean=True)
    if serial := p.get("serial_dates"):
        rest = _decide(p | {"n": n - serial, "serial_dates": 0}, header)
        if rest.kind in ("date", "timestamp") and rest.fmt != "ambiguous":
            rest.fmt += "+serial"
        return rest
    if p["version"] and max(p["dmy"], p["mdy"]) <= p["version"] and not re.search(r"\b(date|day|datum)\b", header):
        return Kind("text")  # 3.11.9 is a version of something
    if max(p["dmy"], p["mdy"]) >= THRESHOLD * n:
        kind = "timestamp" if p["timed"] else "date"
        if not p["slashed"]:
            return Kind(kind, "iso", clean=p["dmy"] == n)
        if p["dmy"] == p["mdy"]:
            return Kind(kind, "ambiguous")
        return Kind(kind, "dmy" if p["dmy"] > p["mdy"] else "mdy", clean=max(p["dmy"], p["mdy"]) == n)
    if p["bool"] == n:
        return Kind("boolean", clean=True)
    # Identifiers are text even when every value is a digit: 00123 is not 123.
    if p["lead0"] or p["big"] or (ID_NAME.search(header) and not p["frac"] and not p["money"] and p["dot"] < n):
        return Kind("text")
    if p["exp"] and not p["part"] and p["dot"] == n and ID_NAME.search(header):
        return Kind("integer", "sci", clean=True)  # Excel shows long codes as 3.00000021632331E14
    if p["comma"] > p["dot"] and ID_NAME.search(header):
        return Kind("text")  # the calling codes of a country are 76,77 and not 76.77
    # A stray 76,77 in a column of whole numbers is a list or a slip, and says nothing of how the others are written.
    if p["dot"] >= THRESHOLD * n and (p["dot"] >= p["comma"] or p["dot"] >= 0.95 * n):
        if not p["frac"] and not p["money"]:
            return Kind("integer", "dot", clean=p["dot"] == n)
        return Kind(
            "decimal" if (p["scale"] <= 4 or not p["fine"]) and not p["far"] else "double",
            "dot",
            p["scale"],
            p["dot"] == n,
        )
    if p["comma"] >= THRESHOLD * n:
        return Kind("decimal", "comma", 2)
    return Kind("text")


def cast_sql(c: str, k: Kind, target: str) -> str:
    """Raw text column -> target SQL type, NULL when the value does not convert."""
    if target == "VARCHAR":
        return f"CASE WHEN blank({c}) THEN NULL ELSE regexp_replace(trim({c}), '\\s+', ' ', 'g') END"
    if target in ("BIGINT", "DECIMAL(24,4)", "DOUBLE"):
        num = f"num_{'comma' if k.fmt == 'comma' else 'dot'}({c})"
        if k.fmt == "sci":
            return f"try_cast(try_cast({num} AS DOUBLE) AS {target})"
        src = num if target != "BIGINT" else f"CASE WHEN NOT regexp_matches({num}, '[.eE]') THEN {num} END"
        return f"try_cast({src} AS {target})"
    if target in ("DATE", "TIMESTAMP"):
        if k.fmt == "ambiguous":
            return f"d_iso({c})::{target}"
        if k.fmt.endswith("+serial"):
            plain = cast_sql(c, Kind(k.kind, k.fmt.removesuffix("+serial")), target)
            return f"coalesce({plain}, d_serial({c})::{target})"
        return f"{ {'mdy': 'd_mdy', 'dmy': 'd_dmy'}.get(k.fmt, 'd_iso') }({c})::{target}".replace(" ", "")
    if target == "BOOLEAN":
        return (
            f"CASE WHEN lower(trim({c})) IN ('true','yes','y') THEN true "
            f"WHEN lower(trim({c})) IN ('false','no','n') THEN false END"
        )
    raise ValueError(target)


def combine(kinds: list[Kind]) -> str:
    """One SQL type for a column fed by several layouts."""
    k = {x.kind for x in kinds} - {"empty"}
    if not k:
        return "VARCHAR"
    if len(k) == 1:
        return next(x for x in kinds if x.kind != "empty").sql_type
    if k <= {"integer", "decimal", "double"}:
        return "DOUBLE" if "double" in k else "DECIMAL(24,4)"
    if k <= {"date", "timestamp"}:
        return "TIMESTAMP"
    return "VARCHAR"
