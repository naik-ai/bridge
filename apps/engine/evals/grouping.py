"""Which files ended up in one table, against a key written by someone who had not seen the result.

The key is JSON: groups (items that belong in one table), unsure (pairs not scored), nodata (items without a table) and
links ([item, column, item, column]). The index lists each item as [number, folder, file, sheet].
Usage: python evals/grouping.py WORKSPACE INDEX KEY [-v]"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter, defaultdict
from itertools import combinations

from peter_engine import query
from peter_engine.store import Workspace


def plain(name: str) -> str:
    return re.sub(r"\W+", "", str(name)).lower()


def main() -> None:
    ws, verbose = Workspace(sys.argv[1]), "-v" in sys.argv
    index, key = json.load(open(sys.argv[2])), json.load(open(sys.argv[3]))
    con = query.connect(ws)
    held: dict[tuple, Counter] = defaultdict(Counter)
    for file, sheet, table, rows in con.execute("SELECT file, sheet, dataset, records FROM _meta.parts").fetchall():
        for at in ((file, sheet or ""), (file, None)):
            held[at][table] += rows or 0
    copies = {}
    for r in ws.rows("SELECT path, reason FROM sources WHERE status='duplicate'"):
        copies[r["path"]] = r["reason"].removeprefix("Identical to ")
    root = {r["path"].split("/")[0] for r in ws.rows("SELECT path FROM sources")}.pop()
    table: dict[int, str] = {}
    for n, folder, file, sheet in index:
        path = f"{root}/{folder}/{file}"
        path = copies.get(path, path)
        got = held.get((path, sheet)) if sheet else held.get((path, None))
        if got:
            table[n] = got.most_common(1)[0][0]
    empty, name = set(key["nodata"]), {i[0]: f"{i[1][:30]}/{i[2][-50:]} {i[3]}" for i in index}
    items = [i[0] for i in index if i[0] not in empty]
    want = {frozenset(p) for g in key["groups"] for p in combinations(g, 2)}
    skip = {frozenset(p[:2]) for p in key["unsure"]}
    got = {frozenset(p) for p in combinations(items, 2) if p[0] in table and table[p[0]] == table.get(p[1])}
    want = {p for p in want if not p & empty}
    want, got = want - skip, got - skip
    print(f"items {len(index)}, with data {len(items)}, of those in a table {sum(i in table for i in items)}")
    print(f"without data but in a table: {sum(i in table for i in empty)} of {len(empty)}")
    print(f"pairs joined rightly {len(want & got):,} of {len(got):,} joined ({len(want & got) / max(len(got), 1):.2%})")
    print(f"pairs found {len(want & got):,} of {len(want):,} in the key ({len(want & got) / max(len(want), 1):.2%})")
    groups = [set(g) - empty for g in key["groups"] if len(set(g) - empty) > 1]
    whole = [g for g in groups if len({table.get(i) for i in g}) == 1 and table.get(next(iter(g)))]
    print(f"lists kept whole {len(whole)} of {len(groups)}")
    mixed = {table[next(iter(p))] for p in got - want}
    used = {table[i] for i in items if i in table}
    print(f"tables that mix lists {len(mixed)} of {len(used)}")
    links = {(a, plain(x), b, plain(y)) for a, x, b, y in con.execute(LINKS).fetchall()}
    links |= {(c, d, a, b) for a, b, c, d in links}
    into = defaultdict(set)  # two tables that point at one key can be joined through it
    for a, x, b, y in links:
        into[a, x].add((b, y))
    links |= {(*p, *r) for ends in list(into.values()) for p in ends for r in ends if p != r}
    names = defaultdict(set)
    for t, k, title in con.execute("SELECT dataset, target_column, source_column FROM _meta.mappings").fetchall():
        names[t, plain(title)].add(plain(k))
    found = missed = same = 0
    for a, x, b, y in key["links"]:
        ta, tb = table.get(int(a)), table.get(int(b))
        if ta == tb:
            same += 1
            continue
        pairs = {(ta, p, tb, r) for p in names[ta, plain(x)] | {plain(x)} for r in names[tb, plain(y)] | {plain(y)}}
        ok = bool(pairs & links)
        found, missed = found + ok, missed + (not ok)
        if verbose and not ok:
            print("  link not found:", ta, x, "->", tb, y)
    print(f"links found {found} of {found + missed}; {same} more are inside one table")
    if verbose:
        for t in sorted(mixed):
            print("  mixed:", t, [name[i] for i in items if table.get(i) == t][:12])
        for g in groups:
            if g not in whole:
                print(
                    "  split:",
                    {str(t): [name[i] for i in g if table.get(i) == t][:4] for t in {table.get(i) for i in g}},
                )
        for i in items:
            if i not in table:
                print("  no table:", i, name[i])


LINKS = "SELECT from_table, from_column, to_table, to_column FROM _meta.relationships"

if __name__ == "__main__":
    main()
