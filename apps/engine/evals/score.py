"""Score the engine. `python evals/score.py` prints JSON; every rate comes with its denominator."""

from __future__ import annotations

import json
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).parent))
from corpus import SUPPLIERS, VARIANTS, make

from peter_engine import build
from peter_engine.store import Workspace


def synthetic(seed: int, root: Path) -> dict:
    """First with no human input, then after answering only the 'same meaning?' question it raises."""
    key = make(root / "files", seed)
    ws = Workspace(root / "ws")
    ws.add_path(root / "files")
    before = measure(ws, key, root)
    con = duckdb.connect(str(ws.latest_build()["path"]), read_only=True)
    asked = [
        json.loads(o)
        for (o,) in con.execute(
            "SELECT options FROM _meta.reviews WHERE kind='equivalent' AND title LIKE '%reference%'"
        ).fetchall()
    ]
    con.close()
    for o in asked:
        pick = next(x for x in o if x["value"] == "transaction_ref")
        ws.decide(pick["kind"], pick["key"], pick["value"])
    after = measure(ws, key, root)
    return {
        "seed": seed,
        "unaided": before,
        "answers_given": len(asked),
        "after_answers": {k: after[k] for k in ("records_fully_correct", "mismatches")},
    }


def measure(ws: Workspace, key: dict, root: Path) -> dict:
    t = time.time()
    summary = build.update(ws)
    took = time.time() - t
    con = duckdb.connect(str(ws.latest_build()["path"]), read_only=True)
    out: dict = {"seconds": round(took, 2)}
    table = con.execute("SELECT dataset FROM _meta.parts WHERE file LIKE '%alder/spend-jun%'").fetchone()[0]
    out["layouts_sharing_one_payments_table"] = con.execute(
        "SELECT count(DISTINCT split_part(file, '/', 2)) FROM _meta.parts WHERE dataset=? "
        "AND split_part(file, '/', 2) != 'contracts' AND sheet != 'Summary'",
        [table],
    ).fetchone()[0]
    out["payment_layouts_expected"] = 6
    want, got, exact = 0, 0, Counter()
    wrong = []
    dup = dict(con.execute("SELECT path, reason FROM _meta.files WHERE status='duplicate'").fetchall())
    for f, rows in key["payments"].items():
        path = f"files/{f}"
        if path in dup:
            path = dup[path].removeprefix("Identical to ")
        have = con.execute(
            f"SELECT supplier_name, payment_date::DATE::VARCHAR, amount::DOUBLE, transaction_ref "
            f"FROM {table} WHERE _file=?",
            [path],
        ).fetchall()
        held = con.execute("SELECT count(*) FROM _meta.held_rows WHERE file=?", [path]).fetchone()[0]
        if held:
            out["held_as_revision"] = out.get("held_as_revision", 0) + held
            continue
        want += len(rows)
        got += len(have)
        if f.startswith("fir/"):  # unknowable dates: correct behaviour is to abstain
            out["ambiguous_dates_abstained"] = f"{sum(h[1] is None for h in have)}/{len(rows)}"
            rows = [[r[0], None, r[2], None] for r in rows]
            have = [(h[0], None, h[2], None) for h in have]
        a, b = Counter(map(tuple, rows)), Counter(map(tuple, have))
        exact["ok"] += sum((a & b).values())
        if a != b:
            wrong.append([f, sum((a - b).values()), list((a - b).items())[:1], list((b - a).items())[:1]])
    out["records_fully_correct"] = f"{exact['ok']}/{want}"
    out["records_returned"] = got
    out["mismatches"] = wrong
    truth = {v: c for n, c in SUPPLIERS for v in [n, *VARIANTS.get(n, [])]}
    links = con.execute(
        "SELECT n.name, o.company_number, o.org_id FROM organisation_names n JOIN organisations o USING(org_id)"
    ).fetchall()
    known = {n.lower(): c for n, c in truth.items()}
    out["org_links_correct"] = f"{sum(known.get(n.lower()) == c for n, c, _ in links)}/{len(links)}"
    out["org_false_merges"] = sum(len(v) > 1 for v in _by(links, known).values())
    st = dict(con.execute("SELECT path, status FROM _meta.files").fetchall())
    out["file_statuses_correct"] = (
        f"{sum(st['files/' + f] == s or s == 'duplicate' for f, s in key['statuses'].items())}/{len(key['statuses'])}"
    )
    out["rebuild_identical"] = build.update(ws)["content_hash"] == summary["content_hash"]
    out["re_add_creates_nothing"] = ws.add_path(root / "files")["new"] == 0
    con.close()
    return out


def _by(links: list, known: dict) -> dict:
    g: dict = {}
    for n, _, o in links:
        g.setdefault(o, set()).add(known.get(n.lower()))
    return g


FLIGHT_KEYS = {
    ("flights", "carrier", "airlines", "carrier"),
    ("flights", "tailnum", "planes", "tailnum"),
    ("flights", "origin", "airports", "faa"),
    ("flights", "dest", "airports", "faa"),
    ("weather", "origin", "airports", "faa"),
}


def flights(root: Path) -> dict:
    """Real public data from another industry, with documented keys the engine is never told."""
    from importlib.util import find_spec  # the package itself needs pkg_resources; only its CSVs are used

    data = Path(find_spec("nycflights13").submodule_search_locations[0]) / "data"
    ws = Workspace(root / "ws")
    ws.add_path(data)
    t = time.time()
    s = build.update(ws)
    took = time.time() - t
    con = duckdb.connect(str(ws.latest_build()["path"]), read_only=True)
    found = set(
        con.execute(
            "SELECT from_table, from_column, to_table, to_column FROM _meta.relationships WHERE kind='inferred'"
        ).fetchall()
    )
    con.close()
    return {
        "tables": s["tables"],
        "seconds": round(took, 2),
        "keys_found": f"{len(found & FLIGHT_KEYS)}/{len(FLIGHT_KEYS)}",
        "missed": sorted(FLIGHT_KEYS - found),
        "extra": sorted(found - FLIGHT_KEYS),
        "cell_issues": s["cell_issues"],
        "rows": s["rows"],
    }


if __name__ == "__main__":
    from concurrent.futures import ProcessPoolExecutor

    with tempfile.TemporaryDirectory() as d, ProcessPoolExecutor(4) as pool:
        runs = [pool.submit(synthetic, s, Path(d) / f"s{s}") for s in (7, 8, 9)]
        fl = pool.submit(flights, Path(d) / "f")
        report = {"synthetic": [r.result() for r in runs], "nycflights13": fl.result()}
    print(json.dumps(report, indent=1, ensure_ascii=False, default=str))
