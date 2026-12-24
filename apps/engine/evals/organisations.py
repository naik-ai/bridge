"""Supplier names as buyers typed them, merged by the engine, against the company numbers those buyers published.

Usage: PETER_REGISTER=register.duckdb python evals/organisations.py CONTRACTS_FOLDER
The folder holds Contracts Finder releases (*.jsonl.gz from data.open-contracting.org). The engine is given names only.

Buyers get numbers wrong too: two of them write "Corndel Limited" and one gives the number of another company. So each
merged pair whose numbers differ is looked up in the register. It counts as right only if both spell one name, exactly one
company ever had that name, and that is the company one of the two buyers gave. Every other pair counts as wrong."""

from __future__ import annotations

import csv
import gzip
import itertools
import json
import os
import sys
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

import duckdb
from rapidfuzz import fuzz

from peter_engine import build, query
from peter_engine.semantics import ORG_NORM, org_core
from peter_engine.store import Workspace


def suppliers(folder: Path) -> list[tuple[str, str]]:
    out = []
    for f in sorted(folder.glob("*.jsonl.gz")):
        with gzip.open(f, "rt", encoding="utf-8") as lines:
            for line in lines:
                for p in json.loads(line).get("parties", []):
                    i = p.get("identifier") or {}
                    if "supplier" in (p.get("roles") or []) and p.get("name") and i.get("scheme") == "GB-COH":
                        number = (i.get("id") or "").upper().strip().rjust(8, "0")
                        out.append((" ".join(p["name"].split()), number))
    return out


def main() -> None:
    reg = duckdb.connect(os.environ["PETER_REGISTER"], read_only=True)
    known = {n for (n,) in reg.execute("SELECT number FROM companies").fetchall()}
    rows = [r for r in suppliers(Path(sys.argv[1])) if r[1] in known]
    half = {n: reg.execute("SELECT hash(?) % 2", [n]).fetchone()[0] for n in {r[1] for r in rows}}
    for name, side in (("development half", 0), ("other half", 1)):
        score(name, [r for r in rows if half[r[1]] == side], reg)


def score(name: str, rows: list[tuple[str, str]], reg: duckdb.DuckDBPyConnection) -> None:
    given: dict[str, Counter] = defaultdict(Counter)
    for n, number in rows:
        given[n][number] += 1
    own = {n: c.most_common(1)[0][0] for n, c in given.items()}
    with tempfile.TemporaryDirectory() as d:
        with (Path(d) / "suppliers.csv").open("w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows([("Supplier Name",), *((n,) for n, _ in rows)])
        ws = Workspace(Path(d) / "ws")
        ws.add_path(Path(d) / "suppliers.csv")
        build.update(ws)
        with query.connect(ws) as con:
            merged = con.execute(
                "SELECT n.name, n.org_id, o.company_number, o.likely_company_number FROM organisation_names n "
                "JOIN organisations o USING (org_id)"
            ).fetchall()
            asked = [r for r in query.reviews(ws) if r["need"] in ("now", "later")]
    groups, linked = defaultdict(list), []
    outcome: dict[str, Counter] = defaultdict(Counter)
    called: dict[str, list] = defaultdict(list)
    for number, norm, former in reg.execute(
        "SELECT number, norm, former FROM names WHERE number IN (SELECT unnest(?))", [list(set(own.values()))]
    ).fetchall():
        called[number].append((norm, former))
    for n, org, number, likely in merged:
        n = " ".join(n.split())
        groups[org].append(n)
        if number:
            linked.append(number in given[n])
        found = "confirmed" if number else "probable" if likely else "unmatched"
        outcome[written(n, called[own[n]], reg)][
            found if found == "unmatched" else f"{found} {'same' if (number or likely) in given[n] else 'other'}"
        ] += 1
    pairs = [p for g in groups.values() for p in itertools.combinations(sorted(set(g)), 2)]
    differ = [p for p in pairs if own[p[0]] != own[p[1]]]
    real = [p for p in differ if not slip(p, own, reg)]
    should = Counter(own.values())
    want = sum(v * (v - 1) // 2 for v in should.values())
    print(f"{name}: {len(rows):,} suppliers, {len(own):,} spellings")
    print(
        f"  linked to a registered company: {len(linked):,}, same number as the buyer {sum(linked) / len(linked):.2%}"
    )
    print(f"  merged pairs: {len(pairs):,}, published numbers agree {1 - len(differ) / len(pairs):.2%}")
    print(f"  of the {len(differ)} that differ, the register shows a buyer's slip in {len(differ) - len(real)}")
    print(
        f"  right: {1 - len(real) / len(pairs):.2%}. Merged of all that share a number: {(len(pairs) - len(real)) / want:.1%}"
    )
    print(f"  questions for a person: {len(asked)}, about {sum(r['affected'] or 0 for r in asked):,} names")
    print(f"  {'how the buyer wrote the name':34}" + "".join(f"{c:>17}" for c in OUTCOMES))
    for how, n in sorted(outcome.items(), key=lambda x: -x[1].total()):
        print(f"  {how:34}" + "".join(f"{n[c]:17,}" for c in OUTCOMES))
    for a, b in real:
        print(f"    {a} ({own[a]}) | {b} ({own[b]})")


OUTCOMES = ("confirmed same", "confirmed other", "probable same", "probable other", "unmatched")


def written(name: str, names: list[tuple[str, bool]], reg: duckdb.DuckDBPyConnection) -> str:
    """How a buyer's spelling differs from the names in the register of the company whose number they gave."""
    norm = reg.execute(f"SELECT {ORG_NORM.format(x='?')}", [name] * ORG_NORM.count("{x}")).fetchone()[0]
    if (norm, False) in names:
        return "as registered"
    if (norm, True) in names:
        return "a previous name"
    core = org_core(norm)
    if core and core in {org_core(n) for n, _ in names}:
        return "legal form differs or missing"
    if max((fuzz.ratio(core, org_core(n)) for n, _ in names), default=0) >= 85:
        return "misspelt or cut short"
    if any(core and (org_core(n).startswith(core + " ") or core.startswith(org_core(n) + " ")) for n, _ in names):
        return "words left out or added"
    return "another name, or a wrong number"


def slip(pair: tuple[str, str], own: dict[str, str], reg: duckdb.DuckDBPyConnection) -> bool:
    a, b = (reg.execute(f"SELECT {ORG_NORM.format(x='?')}", [n] * ORG_NORM.count("{x}")).fetchone()[0] for n in pair)
    core = org_core(a)
    if not core or org_core(b) != core:
        return False
    near = reg.execute("SELECT DISTINCT norm, number FROM names WHERE starts_with(norm, ?)", [core]).fetchall()
    holders = {number for norm, number in near if org_core(norm) == core}
    return len(holders) == 1 and bool(holders & {own[n] for n in pair})


if __name__ == "__main__":
    main()
