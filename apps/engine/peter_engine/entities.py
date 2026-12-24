"""Organisations across datasets, and relationships between tables. Precision comes before coverage."""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING

from rapidfuzz import fuzz, process

from .semantics import CONCEPTS, ORG_NORM, org_core

if TYPE_CHECKING:
    from .build import Builder

ORG_COLUMNS = [c for c, (_, role, _) in CONCEPTS.items() if role == "org"]
MAX_FUZZY = 200_000
BAD_NUMBERS = "regexp_matches(upper(trim({n}::VARCHAR)), '^(0+|N/?A|NONE|TBC|UNKNOWN)$')"


def resolve(b: Builder) -> None:
    from .build import h, q

    con = b.con
    norm = lambda x: ORG_NORM.format(x=x)
    uses, registries = [], []
    for ds, cols in b.columns.items():
        for c in cols:
            if c not in ORG_COLUMNS or cols[c] != "VARCHAR":
                continue
            num = "company_number" if "company_number" in cols else None
            if num and c == "company_name":
                n, d, nn = con.execute(
                    f"SELECT count(*), count(DISTINCT company_number), count(company_number) FROM {q(ds)}"
                ).fetchone()
                if n >= 20 and n == d == nn:  # one row per registered company
                    registries.append(ds)
                    continue
            uses.append((ds, c, num))
    b.registries = registries
    if not uses:
        return
    selects = " UNION ALL ".join(
        f"SELECT '{ds}' AS dataset, '{c}' AS col, {q(c)} AS name, "
        + (f"CASE WHEN {BAD_NUMBERS.format(n=num)} THEN NULL ELSE upper(trim({num}::VARCHAR)) END" if num else "NULL")
        + f" AS number FROM {q(ds)} WHERE {q(c)} IS NOT NULL"
        for ds, c, num in uses
    )
    names = con.execute(
        f"SELECT name, {norm('name')} AS norm, number, count(*) FROM ({selects}) GROUP BY ALL ORDER BY ALL"
    ).fetchall()

    # Union-find over (name, number) uses.
    up: dict[tuple, tuple] = {}

    def find(x: tuple) -> tuple:
        while up[x] != x:
            up[x] = up[up[x]]
            x = up[x]
        return x

    node = lambda n, num: ("num", num) if num else ("norm", n)
    split = b.dec["org_split"]
    numbers: dict[str, set[str]] = defaultdict(set)
    for _, nrm, num, _ in names:
        if num:
            numbers[nrm].add(num)
    where: dict[tuple, tuple] = {}
    method: dict[tuple, str] = {}
    for name, nrm, num, _ in names:
        nrm = nrm or name.lower()
        if split.get(name):
            k = ("split", name)
            method[(name, num)] = "decision: kept separate"
        elif num:
            k = node(nrm, num)
            method[(name, num)] = "registration number"
        elif len(numbers[nrm]) == 1:
            k = ("num", next(iter(numbers[nrm])))
            method[(name, num)] = "same name as a record with a registration number"
        else:
            k = ("norm", nrm)
            method[(name, num)] = "same name after normalising case, punctuation and Ltd/Limited"
            if len(numbers[nrm]) > 1:
                b.review(
                    "org_ambiguous",
                    nrm,
                    f"{name}: which company?",
                    f"This name is used with {len(numbers[nrm])} different registration numbers, so rows "
                    "without a number were left unlinked to either.",
                    "Check the source records.",
                    evidence=sorted(numbers[nrm]),
                )
        up.setdefault(k, k)
        where[(name, num)] = k

    label: dict[tuple, tuple[int, str]] = {}
    for name, _, num, n in names:
        k = where[(name, num)]
        if k not in label or (n, name) > label[k]:
            label[k] = (n, name)
    norms: dict[tuple, str] = {}
    for name, nrm, num, _ in names:
        norms.setdefault(where[(name, num)], nrm or name.lower())
    by_norm = {v: k for k, v in reversed(list(norms.items()))}

    for pair, verdict in b.dec["org_match"].items():
        x, _, y = pair.partition("|")
        if verdict and x in by_norm and y in by_norm:
            rx, ry = sorted((find(by_norm[x]), find(by_norm[y])))
            up[ry] = rx
    _suggest(b, norms, label, find, numbers)

    org_id = lambda k: h("org", *find(k))
    orgs: dict[str, tuple] = {}
    for k in up:
        r = find(k)
        nums = sorted(m[1] for m in up if m[0] == "num" and find(m) == r) if r[0] != "norm" or k[0] == "num" else []
        cur = orgs.get(org_id(k))
        best = max(label[k], (cur[1], cur[2])) if cur else label[k]
        orgs[org_id(k)] = (org_id(k), best[0], best[1], (nums or ([cur[3]] if cur and cur[3] else [None]))[0])
    con.execute(
        "CREATE TABLE organisations(org_id VARCHAR, name VARCHAR, company_number VARCHAR, "
        "registry_match VARCHAR, registry_dataset VARCHAR)"
    )
    b.insert("organisations(org_id, name, company_number)", [(o[0], o[2], o[3]) for o in sorted(orgs.values())])
    con.execute(
        "CREATE TABLE organisation_names(name VARCHAR, company_number VARCHAR, org_id VARCHAR, "
        "uses BIGINT, method VARCHAR)"
    )
    b.insert(
        "organisation_names",
        [
            (
                name,
                num,
                org_id(where[(name, num)]),
                n,
                method[(name, num)] if find(where[(name, num)]) == where[(name, num)] else "confirmed match",
            )
            for name, _, num, n in names
        ],
    )
    for ds, c, num in uses:
        key = f"{c.removesuffix('_name')}_org_id"
        con.execute(f"ALTER TABLE {q(ds)} ADD COLUMN {q(key)} VARCHAR")
        nx = (
            f"CASE WHEN {BAD_NUMBERS.format(n='t.' + num)} THEN NULL ELSE upper(trim(t.{num}::VARCHAR)) END"
            if num
            else "NULL"
        )
        con.execute(
            f"UPDATE {q(ds)} t SET {q(key)} = o.org_id FROM organisation_names o WHERE o.name = t.{q(c)} "
            f"AND o.company_number IS NOT DISTINCT FROM {nx}"
        )
        b.columns[ds][key] = "VARCHAR"
    for reg in registries:
        _registry(b, reg, norm)


def _suggest(b: Builder, norms: dict, label: dict, find, numbers: dict) -> None:
    """Near matches become questions. They are never applied automatically."""
    items = sorted((n, k) for k, n in norms.items())
    if len(items) > MAX_FUZZY:
        b.review(
            "org_fuzzy_skipped",
            "all",
            "Similar-name search skipped",
            f"{len(items):,} organisations is above the {MAX_FUZZY:,} limit.",
            "Resolve by number instead.",
        )
        return
    decided = b.dec["org_match"]
    for i, j, score in _near([n for n, _ in items]):
        (na, ka), (nb, kb) = items[i], items[j]
        if find(ka) == find(kb) or ka[0] == kb[0] == "num" or "split" in (ka[0], kb[0]):
            continue  # different registration numbers: different companies
        pair = "|".join(sorted((na, nb)))
        if pair in decided:
            continue
        why = {
            SAME_CORE: "they differ only in legal form",
            EXTENDS: "one name extends the other, which may be a branch",
        }.get(score, f"the names are {score:.0f}% alike")
        b.review(
            "org_match",
            pair,
            f"{label[ka][1]} = {label[kb][1]}?",
            f"Kept separate because {why} and no shared identifier proves a match.",
            "Confirm only if you know they are the same.",
            label[ka][0] + label[kb][0],
            None,
            [
                dict(label="Same organisation", kind="org_match", key=pair, value=True),
                dict(label="Different", kind="org_match", key=pair, value=False),
            ],
        )


SAME_CORE, EXTENDS = -1, -2


def _near(norms: list[str]) -> list[tuple[int, int, float]]:
    """Candidate pairs, without comparing everything to everything.

    Words containing digits must agree exactly ("Unit 4" and "Unit 5" differ by design), so they form the block.
    """
    cores = [org_core(n) for n in norms]
    digits = [" ".join(sorted({w for w in n.split() if any(c.isdigit() for c in w)})) for n in norms]
    found: dict[tuple[int, int], float] = {}
    by_core, blocks = defaultdict(list), defaultdict(list)
    for i, c in enumerate(cores):
        by_core[c, digits[i]].append(i)
        blocks[c[:4], digits[i]].append(i)
    for block in blocks.values():
        names = [cores[i] for i in block]
        for start in range(0, len(block) if len(block) > 1 else 0, 1000):
            scores = process.cdist(
                names[start : start + 1000], names, scorer=fuzz.token_sort_ratio, score_cutoff=90, workers=-1
            )
            for x, y in zip(*scores.nonzero()):
                if start + x < y:
                    i, j = sorted((block[start + x], block[y]))
                    found[i, j] = float(scores[x, y])
    for i, c in enumerate(cores):
        for j in by_core[c, digits[i]]:
            if i < j:
                found[i, j] = SAME_CORE
        words = c.split()
        for k in range(1, len(words)):
            head = " ".join(words[:k])
            if len(head) > 8:
                for j in by_core.get((head, digits[i]), []):
                    found[min(i, j), max(i, j)] = EXTENDS
    return sorted((i, j, s) for (i, j), s in found.items())


def _registry(b: Builder, reg: str, norm) -> None:
    from .build import q

    con = b.con
    con.execute(f"""CREATE TEMP TABLE reg AS SELECT {norm("company_name")} AS norm,
        upper(trim(company_number::VARCHAR)) AS number FROM {q(reg)}""")
    con.execute(f"""UPDATE organisations o SET registry_match='registration number', registry_dataset='{reg}'
        FROM reg WHERE o.company_number = reg.number AND o.registry_match IS NULL""")
    con.execute(f"""CREATE TEMP TABLE hits AS SELECT n.org_id, count(DISTINCT reg.number) AS k,
        min(reg.number) AS number FROM (SELECT DISTINCT org_id, {norm("name")} AS norm FROM organisation_names) n
        JOIN reg USING(norm) GROUP BY 1""")
    con.execute(f"""UPDATE organisations o SET company_number=hits.number, registry_match='unique exact name',
        registry_dataset='{reg}' FROM hits WHERE hits.org_id=o.org_id AND k=1 AND o.company_number IS NULL""")
    for org, name, k in con.execute("""SELECT o.org_id, o.name, k FROM hits JOIN organisations o USING(org_id)
            WHERE k > 1 AND o.company_number IS NULL ORDER BY 2""").fetchall():
        b.review(
            "registry_ambiguous",
            org,
            f"{name}: {k} registered companies",
            "The registry lists several companies with this exact name.",
            "Check an address or number.",
            1,
        )
    con.execute("DROP TABLE reg; DROP TABLE hits")


def relationships(b: Builder) -> None:
    """Foreign keys: explicit from nesting or resolved ids, inferred from value containment."""
    from .build import q

    con = b.con
    rel: list[tuple] = []
    grids = {p.grid["id"]: p for p in b.parts}
    for ds, parts in b.datasets.items():
        for up in sorted({grids[p.grid["parent"]].dataset for p in parts if p.grid["parent"] in grids}):
            rel.append((ds, "_parent_id", up, "_id", 1.0, 0, "explicit", "Nested inside the parent record"))
        for c in b.columns[ds]:
            if c.endswith("_org_id"):
                rel.append((ds, c, "organisations", "org_id", 1.0, 0, "explicit", "Organisation resolution"))

    stats: dict[tuple[str, str], tuple] = {}
    for ds, cols in b.columns.items():
        usable = [c for c, t in cols.items() if t in ("VARCHAR", "BIGINT") and not c.endswith("_org_id")]
        if not usable:
            continue
        row = con.execute(
            "SELECT count(*), "
            + ", ".join(f"count({q(c)}), count(DISTINCT {q(c)}), max(length({q(c)}::VARCHAR))" for c in usable)
            + f" FROM {q(ds)}"
        ).fetchone()
        for i, c in enumerate(usable):
            stats[(ds, c)] = (row[0], *row[1 + i * 3 : 4 + i * 3])
    b.stats = stats
    keys = [(ds, c) for (ds, c), (n, nn, d, w) in stats.items() if n and n == nn == d and n >= 3 and (w or 0) <= 60]
    b.keys = {}
    for ds, c in keys:
        b.keys.setdefault(ds, c)
    for (ds, c), (n, _nn, d, _w) in stats.items():
        if d < 2:
            continue
        options = []
        for kd, kc in keys:
            if kd == ds or b.columns[ds][c] != b.columns[kd][kc]:
                continue
            is_int = b.columns[ds][c] == "BIGINT"
            named = c == kc or c in (f"{kd.rstrip('s')}_id", f"{kd.rstrip('s')}_{kc}", f"{kd}_{kc}")
            if is_int and not named:
                continue  # small integers overlap by accident
            if not named and d < 3:
                continue
            hit = con.execute(
                f"SELECT count(*) FROM (SELECT DISTINCT {q(c)} AS v FROM {q(ds)} WHERE {q(c)} IS NOT "
                f"NULL) WHERE v IN (SELECT {q(kc)} FROM {q(kd)})"
            ).fetchone()[0]
            inc = hit / d
            if inc >= (0.6 if named else 0.9):
                options.append((named, inc, kd, kc))
        if (ds, c) in keys:  # a key that points at another key is only a link if names agree
            options = [o for o in options if o[0] and stats[(o[2], o[3])][0] >= n]
        if not options:
            continue
        named, inc, kd, kc = max(options)
        orphans = con.execute(
            f"SELECT count(*) FROM {q(ds)} WHERE {q(c)} IS NOT NULL AND {q(c)} NOT IN (SELECT {q(kc)} FROM {q(kd)})"
        ).fetchone()[0]
        rel.append(
            (
                ds,
                c,
                kd,
                kc,
                inc,
                orphans,
                "inferred",
                f"{inc:.1%} of distinct values exist in {kd}.{kc}" + (" and the names agree" if named else ""),
            )
        )
        if orphans:
            b.review(
                "orphans",
                f"{ds}|{c}|{kd}",
                f"{orphans:,} rows in {ds} have no match in {kd}",
                f"{ds}.{c} points at {kd}.{kc}, but some values are missing there.",
                "Look for a missing file or an incomplete reference list.",
                orphans,
            )
    con.execute(
        "CREATE TABLE _meta.relationships(from_table VARCHAR, from_column VARCHAR, to_table VARCHAR, "
        "to_column VARCHAR, inclusion DOUBLE, orphans BIGINT, kind VARCHAR, evidence VARCHAR)"
    )
    b.insert("_meta.relationships", rel)
