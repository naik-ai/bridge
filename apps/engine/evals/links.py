"""Links between tables found without help, against the published design of databases made by other people.

Usage: python evals/links.py FOLDER TRUTH.json
FOLDER has one folder of files per database. TRUTH is {database: [[table, column, table referred to, its key]]}."""

from __future__ import annotations

import json
import re
import sys
import tempfile
import time
from pathlib import Path

from peter_engine import build, query
from peter_engine.store import Workspace


def main() -> None:
    truth = json.loads(Path(sys.argv[2]).read_text())
    for name, links in truth.items():
        with tempfile.TemporaryDirectory() as d:
            ws = Workspace(d)
            ws.add_path(Path(sys.argv[1]) / name)
            start = time.time()
            build.update(ws)
            took = time.time() - start
            con = query.connect(ws)
            stem = lambda f: Path(f.split(" › ")[0]).stem
            files: dict[str, set] = {}
            for ds, f in con.execute("SELECT dataset, file FROM _meta.parts WHERE dataset IS NOT NULL").fetchall():
                files.setdefault(ds, set()).add(stem(f))
            flat = lambda s: re.sub(r"\W|_", "", s).lower()
            heading: dict[tuple, set] = {}
            for ds, key, h in con.execute(
                "SELECT DISTINCT dataset, target_column, source_column FROM _meta.mappings"
            ).fetchall():
                heading.setdefault((ds, key), set()).add(flat(h))
            found = con.execute(
                "SELECT from_table, from_column, to_table, to_column FROM _meta.relationships WHERE kind='inferred'"
            ).fetchall()
            same = lambda w, f: (
                w[0] in files.get(f[0], ()) and flat(w[1]) in heading.get((f[0], f[1]), ())
                and w[2] in files.get(f[2], ()) and flat(w[3]) in heading.get((f[2], f[3]), ())
            )  # fmt: skip
            hit = [w for w in links if any(same(w, f) for f in found)]
            wrong = [f for f in found if not any(same(w, f) for w in links)]
            tables = {w[0] for w in links} | {w[2] for w in links}
            alone = sum(len(files.get(d, ())) == 1 for d in files)
            print(
                f"{name}: {len(files)} tables from {len({x for s in files.values() for x in s})} files "
                f"({len(tables)} in the design, {alone} from one file), links {len(hit)}/{len(links)}, "
                f"extra {len(wrong)}, questions {sum(r['need'] in ('now', 'later') for r in query.reviews(ws))}, {took:.1f}s"
            )
            for w in links:
                if w not in hit:
                    print("   missed", ".".join(w[:2]), "->", ".".join(w[2:]))
            for f in wrong:
                print("   extra ", ".".join(f[:2]), "->", ".".join(f[2:4]))
            for fs in files.values():
                if len(fs) > 1:
                    print("   one table from", sorted(fs))


if __name__ == "__main__":
    main()
