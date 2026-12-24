"""What column and table names say about links. ss_sold_date_sk points at d_date_sk, customerId at customers.id, and
refunded_cdemo_sk at the key of customer_demographics, though no two of those names are the same."""

from __future__ import annotations

import re
from collections import Counter

KEYWORDS = {"id", "key", "sk", "pk", "fk", "code", "no", "num", "number", "ref", "uid", "uuid"}


def words(name: str) -> list[str]:
    out = []
    for w in name.lower().split("_"):
        joined = re.fullmatch(r"([a-z]{3,})(key|id)", w)  # orderkey
        out += joined.groups() if joined else [w] if w else []
    return out


def singular(w: str) -> str:
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if re.search(r"(ss|x|ch|sh)es$", w):
        return w[:-2]
    return w[:-1] if w.endswith("s") and not w.endswith(("ss", "us", "is")) and len(w) > 3 else w


def prefix(columns: list[str]) -> str:
    """The short tag some designs put before every column of a table, such as l_ in lineitem."""
    first = Counter(c.split("_")[0] for c in columns if "_" in c)
    if len(columns) < 2 or not first:
        return ""
    tag, n = first.most_common(1)[0]
    return tag if len(tag) <= 4 and n >= max(2, 0.8 * len(columns)) else ""


def split(name: str, tag: str) -> tuple[list[str], bool]:
    """(words that carry meaning, whether the name says it is an identifier)"""
    w = words(name[len(tag) + 1 :] if tag and name.startswith(tag + "_") else name)
    said = [x for x in w if x not in KEYWORDS]
    return said, len(said) < len(w)


def shortened(w: str, full: list[str]) -> bool:
    """addr for address, cdemo for customer demographics: beginnings of the last words, in order."""

    def fits(rest: str, at: int) -> bool:
        if at == len(full):
            return not rest
        most = next((i for i, (a, b) in enumerate(zip(rest, full[at])) if a != b), min(len(rest), len(full[at])))
        least = 3 if at == len(full) - 1 else 1
        return any(fits(rest[n:], at + 1) for n in range(most, least - 1, -1))

    return any(fits(w, i) for i in range(len(full)))


def own(column: str, tag: str, table: str) -> bool:
    """Whether the column is the table's own identifier, such as demo_sk in customer_demographics."""
    f = [singular(w) for w in split(column, tag)[0]]
    t = [singular(w) for w in words(table)]
    return not f or f == t[-len(f) :] or (len(f) == 1 < len(t) and len(f[0]) >= 3 and shortened(f[0], t))


def agree(column: str, tag: str, table: str, key: str, key_tag: str) -> int:
    """How plainly a column's name says it holds that table's key: 3 the same, 2 with a role before it (billing
    customer), 1 by abbreviation, 0 not at all."""
    f, f_id = split(column, tag)
    k, k_id = split(key, key_tag)
    t = [singular(w) for w in words(table)]
    if not f:
        return 0  # a column called only "id" is a table's own
    if any(re.fullmatch(r"column_\d+|[a-z]{1,2}_?\d+", x) for x in (column, key)):
        return 0  # no heading, or one like v3: such a name says nothing
    f = [singular(w) for w in f]
    k = [singular(w) for w in k]
    if k and f == k and f_id == k_id:
        return 3
    if not k and f == t:
        return 3
    if not f_id:
        return 0
    if k and f[-len(k) :] == k or f[-len(t) :] == t:
        return 2
    if len(f) > 1 and f[-1] in t:
        return 0  # a web page is not a catalog page
    return 1 if len(f[-1]) >= 3 and shortened(f[-1], t) else 0
