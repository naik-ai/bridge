"""Organisations across datasets, and relationships between tables. Precision comes before coverage."""

from __future__ import annotations

import re
from collections import defaultdict
from functools import cache
from typing import TYPE_CHECKING

from rapidfuzz import fuzz, process

from . import contracts, naming, readers, register
from .semantics import CONCEPTS, ORG_NORM, ORG_SUFFIX, org_core

if TYPE_CHECKING:
    from .build import Builder

ORG_COLUMNS = [c for c, (_, role, _) in CONCEPTS.items() if role == "org"]
MAX_FUZZY = 200_000
BAD_NUMBERS = "regexp_matches(upper(trim({n}::VARCHAR)), '^(0+|N/?A|NONE|TBC|UNKNOWN)$')"


# Payees the publisher has hidden. They are different people, so they must never become one organisation.
HIDDEN = re.compile(r"\b(redacted|withheld|anonymised|anonymized)\b")
HIDDEN_WORDS = set(
    "redacted withheld anonymised anonymized personal data name names individual individuals confidential information "
    "details supplier payee vendor person private sensitive under gdpr foi exempt due to for reasons the and of".split()
)
# Names that repeat from town to town: the same words at two publishers are not evidence of one organisation.
LOCAL = re.compile(
    r"\b(schools?|academy|nursery|nurseries|pre ?school|playgroup|church|parish|pcc|diocese|surgery|medical centre|"
    r"health centre|pharmacy|village hall|community centre|scouts?|guides?|allotments?|care home|nursing home|"
    r"mr|mrs|miss|ms|dr|rev|cllr|councillor)\b"
)
# Words that tell one organisation from another beside it, however alike the rest of the two names is.
APART = set(
    "north south east west northern southern eastern western central upper lower greater great little new old first "
    "second third junior infant infants primary secondary high boys girls men women red green blue white black".split()
)
CODES = re.compile(r"^(supplier|vendor|creditor|payee|merchant)_(id|number|no|code|ref|reference)$")
RATES = {  # share of pairs that were one company, measured on names with known numbers in public contract notices
    "legal_form": "94%",
    "spelling": "96%",
}


def hidden(norm: str) -> bool:
    return bool(HIDDEN.search(norm)) and set(norm.split()) <= HIDDEN_WORDS


def folder_sql(col: str) -> str:
    return f"regexp_replace(split_part({col}, '!', 1), '/?[^/]*$', '')"


def resolve(b: Builder) -> None:
    from .build import h, q

    con = b.con
    norm = lambda x: ORG_NORM.format(x=x)
    uses, registries = [], []
    linked = contracts.scoped(b)
    for ds, cols in b.columns.items():
        num = _number_sql(b, ds)
        named = [c for c in cols if contracts.ORG_FIELD.search(c) and c not in ORG_COLUMNS]
        if contracts.org_list(b, ds):
            named.append("name")
        uses += [(ds, c, num if c == "name" else None) for c in named if (ds, c) not in linked and cols[c] == "VARCHAR"]
        for c in cols:
            if c not in ORG_COLUMNS or cols[c] != "VARCHAR":
                continue
            if num and "company_number" in cols and c == "company_name":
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
        f"SELECT {q(c)} AS name, {num or 'NULL'} AS number, {folder_sql('_file')} AS folder "
        f"FROM {q(ds)} t WHERE {q(c)} IS NOT NULL"
        for ds, c, num in uses
    )
    con.execute(
        f"CREATE TEMP TABLE _t_org_uses AS SELECT name, {norm('name')} AS norm, number, folder, count(*) AS n "
        f"FROM ({selects}) GROUP BY ALL"
    )
    raw = con.execute("SELECT name, norm, number, folder, n FROM _t_org_uses ORDER BY ALL").fetchall()
    con.execute("DROP TABLE _t_org_uses")
    clean = {}
    for name, nrm, *_ in raw:
        if name not in clean:
            kept = " ".join(HIDDEN.sub(" ", nrm).split())
            clean[name] = None if hidden(nrm) else kept or nrm or name.lower()
    reg = _look_up(b, sorted({v for v in clean.values() if v}), sorted({r[2] for r in raw if r[2]}))

    # Union-find over what is known to be one organisation.
    up: dict[tuple, tuple] = {}

    def find(x: tuple) -> tuple:
        while up[x] != x:
            up[x] = up[up[x]]
            x = up[x]
        return x

    split = b.dec["org_split"]
    numbers: dict[str, set[str]] = defaultdict(set)
    for name, _, num, _, _ in raw:
        if num and clean[name]:
            numbers[clean[name]].add(num)
    where: dict[tuple, tuple] = {}  # (name, number, publisher or None) -> node
    method: dict[tuple, str] = {}
    uses_of: dict[tuple, int] = defaultdict(int)
    spot: dict[tuple, tuple] = {}  # (name, number, folder) -> key of `where`
    mistyped: list[tuple[str, str, str]] = []
    for name, _, num, folder, n in raw:
        nrm = clean[name]
        if nrm is None:
            continue
        official = reg.exact.get(nrm)
        local = not official and not num and len(numbers[nrm]) != 1 and LOCAL.search(nrm)
        key = (name, num, folder if local else None)
        spot[(name, num, folder)] = key
        uses_of[key] += n
        if key in where:
            continue
        if split.get(name):
            k, why = ("split", name), "decision: kept separate"
        elif official and num and official != num.zfill(8):
            # Company names are unique in the register, while typed numbers often have a wrong digit.
            k, why = ("num", official), "registered name; the number given belongs to another company or none"
            mistyped.append((name, num, official))
        elif official:
            k, why = ("num", official), "registered name"
        elif num:
            k, why = ("num", num.zfill(8) if num.isdigit() else num), "registration number"
        elif len(numbers[nrm]) == 1:
            one = next(iter(numbers[nrm]))
            k = ("num", one.zfill(8) if one.isdigit() else one)
            why = "same name as a record with a registration number"
        elif local:
            k, why = ("norm", f"{nrm}\x1f{folder}"), "same name at the same publisher"
        else:
            k, why = ("norm", nrm), "same name after normalising case, punctuation and Ltd/Limited"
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
        where[key], method[key] = k, why
    if mistyped:
        b.review(
            "org_number",
            "all",
            f"{len(mistyped):,} company numbers do not belong to the company named",
            "The name is a registered company with a different number, so the registered number was used. "
            "The number in the file is kept.",
            "Nothing, unless a name was wrong rather than its number.",
            len(mistyped),
            [f"{n}: {a} given, {o} registered" for n, a, o in mistyped],
        )

    label: dict[tuple, tuple[int, str]] = {}
    norms: dict[tuple, str] = {}
    for key, k in where.items():
        if k not in label or (uses_of[key], key[0]) > label[k]:
            label[k] = (uses_of[key], key[0])
        # A number is known by its unregistered spelling only when no better one exists.
        norms.setdefault(k, clean[key[0]])
    known = reg.numbers | set(reg.exact.values())

    def join(x: tuple, y: tuple, why: str) -> None:
        rx, ry = sorted((find(x), find(y)))
        if rx == ry:
            return
        up[ry] = rx
        for key, k in where.items():
            if k in (x, y) and "number" not in method[key] and method[key] != "registered name":
                method[key] = why

    by_norm = defaultdict(list)
    for key, k in where.items():
        if k not in by_norm[clean[key[0]]]:
            by_norm[clean[key[0]]].append(k)
    for pair, verdict in b.dec["org_match"].items():
        x, _, y = pair.partition("|")
        if verdict and by_norm.get(x) and by_norm.get(y):
            for other in by_norm[x][1:] + by_norm[y]:
                join(by_norm[x][0], other, "confirmed match")
    distinct = lambda x, y: _number(find(x), up, find) and _number(find(y), up, find)
    _same_code(b, uses, spot, where, clean, join, distinct, find, known)
    _candidates(b, norms, label, find, distinct, join)

    org_id = lambda k: h("org", *find(k))
    orgs: dict[str, tuple] = {}
    for k in up:
        oid = org_id(k)
        num = k[1] if k[0] == "num" else None
        cur = orgs.get(oid)
        best = max(label[k], cur[0]) if cur else label[k]
        orgs[oid] = (best, min(filter(None, (num, cur and cur[1])), default=None))
    con.execute(
        "CREATE TABLE organisations(org_id VARCHAR, name VARCHAR, company_number VARCHAR, registry_match VARCHAR, "
        "registry_dataset VARCHAR, likely_company_number VARCHAR, likely_because VARCHAR)"
    )
    likely = {}
    for k in up:
        if (hit := reg.likely.get(norms[k])) and not orgs[org_id(k)][1]:
            likely[org_id(k)] = hit
    b.insert(
        "organisations",
        [
            (
                o,
                best[1],
                num,
                "company register" if num in known else None,
                "register" if num in known else None,
                *likely.get(o, (None, None)),
            )
            for o, (best, num) in sorted(orgs.items())
        ],
    )
    con.execute(
        "CREATE TABLE organisation_names(name VARCHAR, company_number VARCHAR, publisher VARCHAR, org_id VARCHAR, "
        "uses BIGINT, method VARCHAR)"
    )
    b.insert(
        "organisation_names",
        [
            (name, num, folder, org_id(k), uses_of[(name, num, folder)], method[(name, num, folder)])
            for (name, num, folder), k in sorted(where.items(), key=lambda x: tuple(map(str, x[0])))
        ],
    )
    for ds, c, num in uses:
        key = contracts.org_key(b, ds, c)
        con.execute(f"ALTER TABLE {q(ds)} ADD COLUMN {q(key)} VARCHAR")
        con.execute(
            f"UPDATE {q(ds)} t SET {q(key)} = o.org_id FROM organisation_names o WHERE o.name = t.{q(c)} "
            f"AND o.company_number IS NOT DISTINCT FROM {num or 'NULL::VARCHAR'} "
            f"AND (o.publisher IS NULL OR o.publisher = {folder_sql('t._file')})"
        )
        b.columns[ds][key] = "VARCHAR"
    for (ds, c), (home, link) in linked.items():
        key, theirs = contracts.org_key(b, ds, c), contracts.org_key(b, home, "name")
        con.execute(f"ALTER TABLE {q(ds)} ADD COLUMN {q(key)} VARCHAR")
        con.execute(f"UPDATE {q(ds)} t SET {q(key)} = p.{q(theirs)} FROM {q(home)} p WHERE p._id = t.{q(link)}")
        b.columns[ds][key] = "VARCHAR"
    if known:
        path = readers.sql_str(str(register.path(b.ws)))
        con.execute(f"ATTACH '{path}' AS reg (READ_ONLY)")
        con.execute(
            "CREATE TABLE registered_companies AS SELECT c.* FROM reg.companies c WHERE number IN "
            "(SELECT company_number FROM organisations UNION SELECT likely_company_number FROM organisations)"
            " ORDER BY number"
        )
        con.execute("DETACH reg")
    for r in registries:
        _registry(b, r, norm)


def _number_sql(b: Builder, ds: str) -> str | None:
    """Where this table keeps a company number: its own column, or an identifier marked as one."""
    from .build import q

    cols = b.columns[ds]
    if "company_number" in cols:
        n, only = "t.company_number", "true"
    elif {"identifier_id", "identifier_scheme"} <= cols.keys():
        n, only = "t.identifier_id", f"t.identifier_scheme = '{contracts.COMPANY_SCHEME}'"
        if not b.con.execute(f"SELECT count(*) FROM {q(ds)} t WHERE {only}").fetchone()[0]:
            return None
    else:
        return None
    return f"CASE WHEN NOT coalesce({only}, false) OR {BAD_NUMBERS.format(n=n)} THEN NULL ELSE upper(trim({n}::VARCHAR)) END"


def _number(root: tuple, up: dict, find) -> str | None:
    if root[0] == "num":  # "num" sorts after "norm", so a joined group may have either as its root
        return root[1]
    return next((k[1] for k in up if k[0] == "num" and find(k) == root), None)


class Register:
    """What the official register says about the names and numbers in use."""

    def __init__(self) -> None:
        self.exact: dict[str, str] = {}  # current registered name, held by one company
        self.likely: dict[str, tuple[str, str]] = {}  # good leads that are wrong too often to accept
        self.numbers: set[str] = set()


def _look_up(b: Builder, norms: list[str], numbers: list[str]) -> Register:
    r = Register()
    path = register.path(b.ws)
    if not path or not norms:
        return r
    con = b.con
    con.execute(f"ATTACH '{readers.sql_str(str(path))}' AS reg (READ_ONLY)")
    con.execute("CREATE TEMP TABLE _t_wanted(norm VARCHAR, core VARCHAR, bare BOOLEAN, number VARCHAR)")
    b.insert("_t_wanted", [(n, org_core(n), org_core(n) == n, None) for n in norms])
    b.insert("_t_wanted", [(None, None, None, n.zfill(8)) for n in numbers])
    r.numbers = {
        n
        for (n,) in con.execute(
            "SELECT number FROM reg.companies WHERE number IN (SELECT number FROM _t_wanted)"
        ).fetchall()
    }
    suffix = "( (" + "|".join(sorted(ORG_SUFFIX)) + "))+$"
    con.execute(f"""CREATE TEMP TABLE _t_near AS SELECT norm, number, former, regexp_replace(norm, '{suffix}', '') AS core
        FROM reg.names WHERE norm IN (SELECT norm FROM _t_wanted)
           OR regexp_replace(norm, '{suffix}', '') IN (SELECT core FROM _t_wanted WHERE bare)""")
    r.exact = dict(
        con.execute("""SELECT norm, min(number) FROM _t_near WHERE NOT former AND norm IN (SELECT norm FROM _t_wanted)
                       GROUP BY 1 HAVING count(DISTINCT number) = 1""").fetchall()
    )
    # Buyers go on using the name that a company gave up, after another company has taken it.
    for nrm, num in con.execute(
        "SELECT a.norm, min(a.number) FROM _t_near a JOIN _t_near b ON a.norm = b.norm AND a.number <> b.number "
        "WHERE NOT a.former AND b.former GROUP BY 1 HAVING count(DISTINCT a.number) = 1"
    ).fetchall():
        if r.exact.pop(nrm, None):
            r.likely[nrm] = (num, "registered name, which another company had before")
    for nrm, num, why in con.execute("""
        WITH f AS (SELECT norm, min(number) AS number FROM _t_near WHERE former GROUP BY 1 HAVING count(DISTINCT number)=1),
             c AS (SELECT core, min(number) AS number FROM _t_near GROUP BY 1 HAVING count(DISTINCT number) = 1)
        SELECT w.norm, coalesce(f.number, c.number), CASE WHEN f.number IS NOT NULL THEN 'previous name of this company'
               ELSE 'only registered company with this name, before Ltd or similar' END
        FROM _t_wanted w LEFT JOIN f USING(norm) LEFT JOIN c ON c.core = w.core AND w.bare
        WHERE coalesce(f.number, c.number) IS NOT NULL""").fetchall():
        if nrm not in r.exact and nrm not in r.likely:
            r.likely[nrm] = (num, why)
    con.execute("DROP TABLE _t_near; DROP TABLE _t_wanted; DETACH reg")
    return r


def _same_code(b, uses, spot, where, clean, join, distinct, find, known) -> None:
    """One publisher's own supplier code on two similar names is good evidence. Alone it is not: codes get reused."""
    from .build import q

    for ds, c, num in uses:
        for code in [x for x in b.columns[ds] if CODES.match(x)]:
            rows = b.con.execute(
                f"SELECT f, code, list(DISTINCT {{'name': name, 'num': num}}) FROM (SELECT {folder_sql('_file')} AS f, "
                f"{q(code)}::VARCHAR AS code, {q(c)} AS name, {num or 'NULL'} AS num FROM {q(ds)} t) "
                "WHERE code IS NOT NULL AND name IS NOT NULL GROUP BY 1, 2 HAVING count(DISTINCT name) BETWEEN 2 AND 50 "
                "ORDER BY 1, 2"
            ).fetchall()
            for f, _, seen in rows:
                nodes = sorted(
                    {(clean[x["name"]], where[spot[(x["name"], x["num"], f)]]) for x in seen if clean[x["name"]]}
                )
                for i, (na, ka) in enumerate(nodes):
                    for nb, kb in nodes[i + 1 :]:
                        if find(ka) == find(kb) or distinct(ka, kb):
                            continue
                        ca, cb = org_core(na), org_core(nb)
                        longer = min(len(ca), len(cb)) >= 6 and (
                            f"{ca} ".startswith(f"{cb} ") or f"{cb} ".startswith(f"{ca} ")
                        )
                        if longer or fuzz.token_sort_ratio(ca, cb) >= 85:
                            join(ka, kb, "same supplier code at one publisher and a similar name")


def _candidates(b: Builder, norms: dict, label: dict, find, distinct, join) -> None:
    """Near matches. Each is ruled out by the register, or listed as possible. None is accepted on likeness alone."""
    b.con.execute(
        "CREATE TABLE _meta.org_candidates(name_a VARCHAR, name_b VARCHAR, reason VARCHAR, likeness DOUBLE, "
        "records BIGINT, outcome VARCHAR, key VARCHAR)"
    )
    items = sorted(((n, k) for k, n in norms.items()), key=lambda x: (x[0], x[1]))
    if len(items) > MAX_FUZZY:
        b.review(
            "org_fuzzy_skipped",
            "all",
            "Similar-name search skipped",
            f"{len(items):,} organisations is above the {MAX_FUZZY:,} limit.",
            "Resolve by number instead.",
        )
        return
    decided, policy = b.dec["org_match"], b.dec["org_policy"]
    rows, seen, agreed = [], set(), []
    for i, j, score in _near([n for n, _ in items]):
        (na, ka), (nb, kb) = items[i], items[j]
        pair = "|".join(sorted((na, nb)))
        if na == nb or pair in seen or "split" in (ka[0], kb[0]):
            continue
        seen.add(pair)
        why = {SAME_CORE: "legal_form", EXTENDS: "longer_name"}.get(score, "spelling")
        if why == "spelling" and ({*na.split()} ^ {*nb.split()}) & APART:
            why = "one_word"
        if find(ka) == find(kb):
            outcome = "same"
        elif pair in decided:
            outcome = "same" if decided[pair] else "different: your decision"
        elif distinct(ka, kb):
            outcome = "different: two registered companies"
        elif policy.get(why):
            outcome = "same: your rule"
            agreed.append((ka, kb))
        else:
            outcome = "possible"
        a, z = label[ka][1], label[kb][1]
        rows.append((a, z, why, max(score, 0) or None, label[ka][0] + label[kb][0], outcome, pair))
    for ka, kb in agreed:
        if not distinct(ka, kb):  # an earlier link may have shown that they are two companies
            join(ka, kb, "your rule for similar names")
    b.insert("_meta.org_candidates", rows)
    text = {
        "legal_form": ("differ only by Ltd, plc or similar", "Treat a name without Ltd as the company with it?"),
        "spelling": ("are spelled almost the same", "Treat near-identical spellings as one organisation?"),
    }
    for why, (what, title) in text.items():
        left = [r for r in rows if r[2] == why and r[5] == "possible"]
        if not left or why in policy:
            continue
        left.sort(key=lambda r: (-r[4], r[0]))
        b.review(
            "org_policy",
            why,
            title,
            f"{len(left):,} pairs of supplier names {what}. Nothing in the files or the company register proves "
            f"they match, so they are separate. In public contract notices {RATES[why]} of such pairs were one company.",
            "One answer covers them all. You can still answer a single pair in the list below.",
            sum(r[4] for r in left),
            [f"{r[0]} = {r[1]}" for r in left],
            [
                dict(label="Treat as the same", kind="org_policy", key=why, value=True),
                dict(label="Keep separate", kind="org_policy", key=why, value=False),
            ],
        )
    longer = [r for r in rows if r[2] == "longer_name" and r[5] == "possible"]
    if longer:
        longer.sort(key=lambda r: (-r[4], r[0]))
        b.review(
            "org_related",
            "all",
            f"{len(longer):,} names extend another name",
            "The longer one may be a branch, a site or an unrelated organisation, and in public contract notices 17% "
            "were different companies. They are separate, and totals per "
            "organisation do not include each other.",
            "Nothing, unless you need them combined. Join any pair from the list of possible matches.",
            sum(r[4] for r in longer),
            [f"{r[0]} / {r[1]}" for r in longer],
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
    con.execute(f"""CREATE TEMP TABLE _t_reg AS SELECT {norm("company_name")} AS norm,
        upper(trim(company_number::VARCHAR)) AS number FROM {q(reg)}""")
    con.execute(f"""UPDATE organisations o SET registry_match='registration number', registry_dataset='{reg}'
        FROM _t_reg reg WHERE o.company_number = reg.number AND o.registry_match IS NULL""")
    con.execute(f"""CREATE TEMP TABLE _t_hits AS SELECT n.org_id, count(DISTINCT reg.number) AS k,
        min(reg.number) AS number FROM (SELECT DISTINCT org_id, {norm("name")} AS norm FROM organisation_names) n
        JOIN _t_reg reg USING(norm) GROUP BY 1""")
    con.execute(f"""UPDATE organisations o SET company_number=hits.number, registry_match='unique exact name',
        registry_dataset='{reg}' FROM _t_hits hits WHERE hits.org_id=o.org_id AND k=1 AND o.company_number IS NULL""")
    for org, name, k in con.execute("""SELECT o.org_id, o.name, k FROM _t_hits JOIN organisations o USING(org_id)
            WHERE k > 1 AND o.company_number IS NULL ORDER BY 2""").fetchall():
        b.review(
            "registry_ambiguous",
            org,
            f"{name}: {k} registered companies",
            "The registry lists several companies with this exact name.",
            "Check an address or number.",
            1,
        )
    con.execute("DROP TABLE _t_reg; DROP TABLE _t_hits")


CODE = r"[A-Z0-9][A-Z0-9/._-]{1,19}|https?://\S+[0-9]"  # what an identifier looks like: one word, capitals and digits
COUNTERS = {"object", "row", "record", "fid", "gid", "x", "y"}  # what a mapping tool numbers its rows or places by
NOT_CODE = r"[0-9.,]+%?|[0-9]{1,2}[:.][0-9]{2}.*|[0-9]{1,4}[/.-][0-9]{1,2}[/.-][0-9]{1,4}"  # sums, times and dates


def _shared_codes(b: Builder, stats: dict, tag: dict, rel: list[tuple]) -> list[tuple]:
    """Lists that use the same codes, such as fleet numbers, where the code repeats in each so neither is the key of the
    other. Rows can be matched on it, but it is no foreign key and is never exported as one."""
    from .build import q

    con = b.con
    codes: dict[tuple[str, str], bool] = {}  # whether the values look like codes whatever the column is called
    for (ds, c), (_n, _nn, d, w) in stats.items():
        if not 10 <= d <= 200_000 or (w or 0) > 120 or NAMELESS.fullmatch(c) or c in PERIODS:
            continue
        said, is_id = naming.split(c, tag[ds])
        if {"postcode", "zip", "of", "total"} & set(said) or set(said) <= COUNTERS:
            continue  # where something is, or how many there are, not which one it is
        if b.columns[ds][c] == "BIGINT":
            if is_id and said:
                codes[ds, c] = False
            continue
        good, letters = con.execute(
            f"SELECT avg(regexp_full_match({q(c)}, ?)::INT), avg((regexp_matches({q(c)}, '[A-Z]') AND NOT "
            f"regexp_full_match({q(c)}, ?))::INT) FROM {q(ds)} WHERE {q(c)} IS NOT NULL",
            [CODE, NOT_CODE],
        ).fetchone()
        if good >= 0.9 and (letters >= 0.9 or is_id):
            codes[ds, c] = letters >= 0.9
    if len(codes) < 2:
        return []
    cols = sorted(codes, key=lambda k: (-stats[k][2], k))
    con.execute("CREATE TEMP TABLE _t_codes(k INT, v VARCHAR)")
    for i, (ds, c) in enumerate(cols):
        con.execute(f"INSERT INTO _t_codes SELECT DISTINCT {i}, {q(c)}::VARCHAR FROM {q(ds)} WHERE {q(c)} IS NOT NULL")
    pairs = con.execute(
        "SELECT s.k, o.k, count(*) FROM _t_codes s JOIN _t_codes o ON s.v=o.v AND o.k < s.k GROUP BY 1, 2 "
        "HAVING count(*) >= 10 ORDER BY 3 DESC, 1, 2"
    ).fetchall()
    con.execute("DROP TABLE _t_codes")

    @cache
    def crowded(few: tuple, many: tuple) -> float:
        """The share of any other numbers of this size that would be in the longer list by chance."""
        of = lambda k: f"SELECT DISTINCT TRY_CAST({q(k[1])} AS DOUBLE) AS v FROM {q(k[0])}"
        low, high, n = con.execute(
            f"WITH f AS (SELECT quantile_cont(v, 0.05) AS low, quantile_cont(v, 0.95) AS high FROM ({of(few)})) "
            f"SELECT any_value(low), any_value(high), count(v) FROM ({of(many)}), f WHERE v BETWEEN low AND high"
        ).fetchone()
        return n / (high - low + 1) if n else 1.0

    def told(few: tuple, many: tuple, both: int) -> bool:
        d = stats[few][2]
        if codes[few] and codes[many] and both >= 20 and both >= 0.8 * d:
            return True
        if naming.agree(few[1], tag[few[0]], *many, tag[many[0]]) == 3 and both >= 0.5 * d:
            return "BIGINT" not in (b.columns[few[0]][few[1]], b.columns[many[0]][many[1]]) or crowded(few, many) <= 0.3
        numbered = all(naming.split(c, tag[ds])[1] for ds, c in (few, many))
        return numbered and both >= 20 and both >= 0.6 * d and crowded(few, many) <= 0.15

    # Columns already linked, directly or through a third, need no further link.
    root: dict[tuple, tuple] = {}

    def top(x: tuple) -> tuple:
        while root.get(x, x) != x:
            x = root[x]
        return x

    for r in rel:
        root[top(r[:2])] = top(r[2:4])
    out = []
    for i, j, both in pairs:
        (ds, c), (kd, kc) = few, many = cols[i], cols[j]
        d = stats[few][2]
        if ds == kd or top(few) == top(many) or not told(few, many, both):
            continue
        root[top(few)] = top(many)
        orphans = con.execute(
            f"SELECT count(*) FROM {q(ds)} WHERE {q(c)} IS NOT NULL AND {q(c)}::VARCHAR NOT IN "
            f"(SELECT {q(kc)}::VARCHAR FROM {q(kd)} WHERE {q(kc)} IS NOT NULL)"
        ).fetchone()[0]
        said = f"{both:,} of {d:,} codes are in both lists. A code can repeat in each, so this matches rows but is not a key"
        out.append((ds, c, kd, kc, both / d, orphans, "shared", said))
    return out


def _shared_values(b: Builder, stats: dict, keys: list[tuple[str, str]]) -> dict[tuple, list[tuple]]:
    """For each column, the keys that hold at least a tenth of a sample of its values. Every link worth having holds
    far more than that, and with hundreds of tables it saves comparing every column with every key in full."""
    from .build import q

    con, cols = b.con, [k for k, s in stats.items() if s[2]]
    at = {k: i for i, k in enumerate(cols)}
    con.execute("CREATE TEMP TABLE _t_some(k INT, v VARCHAR)")
    con.execute("CREATE TEMP TABLE _t_keys(k INT, v VARCHAR)")
    whole = lambda ds, some: (
        f"SELECT DISTINCT unnest([{', '.join(str(at[ds, c]) for c in some)}]) AS k, "
        f"unnest([{', '.join(q(c) + '::VARCHAR' for c in some)}]) AS v FROM {q(ds)}"
    )
    of: dict[str, list[str]] = {}
    for ds, c in cols:
        of.setdefault(ds, []).append(c)
    for ds, some in of.items():
        step = stats[ds, some[0]][0] // 20_000 + 1
        con.execute(
            f"INSERT INTO _t_some SELECT k, v FROM ({whole(ds, some)} WHERE rowid % {step} = 0) WHERE v IS NOT NULL "
            "QUALIFY row_number() OVER (PARTITION BY k ORDER BY hash(v), v) <= 200"
        )
    big = {k for k in keys if stats[k][0] > 100_000}  # looked up where they are rather than copied
    small: dict[str, list[str]] = {}
    for ds, c in keys:
        if (ds, c) not in big:
            small.setdefault(ds, []).append(c)
    for ds, some in small.items():
        con.execute(f"INSERT INTO _t_keys {whole(ds, some)}")
    found = con.execute(
        "WITH n AS (SELECT k, count(*) AS n FROM _t_some GROUP BY 1) SELECT s.k, o.k, count(*) FROM _t_some s "
        "JOIN _t_keys o USING (v) JOIN n ON n.k=s.k GROUP BY 1, 2, n.n HAVING count(*) >= n.n / 10"
    ).fetchall()
    for ds, c in big:
        found += con.execute(
            f"SELECT s.k, {at[ds, c]}, count(*) AS hit FROM _t_some s JOIN (SELECT k, count(*) AS n FROM _t_some GROUP BY 1) n "
            f"USING (k) WHERE v IN (SELECT {q(c)}::VARCHAR FROM {q(ds)}) GROUP BY 1, n.n HAVING hit >= n.n / 10"
        ).fetchall()
    con.execute("DROP TABLE _t_some; DROP TABLE _t_keys")
    out: dict[tuple, list[tuple]] = {}
    for a, z, _ in sorted(found, key=lambda r: r[1]):
        out.setdefault(cols[a], []).append(cols[z])
    return out


SHARED = set(
    "year time date month day week quarter hour period age sex gender amount value total count n x y rate".split()
)


def _points(column: str, tag: str, table: str) -> bool:
    """A year or an age is a measure, not a pointer, unless the other table is a list of exactly those."""
    said, is_id = naming.split(column, tag)
    if is_id or not said or not set(said) <= SHARED:
        return True
    return bool(set(said) & {naming.singular(w) for w in naming.words(table)})


NAMELESS = re.compile(r"column_\d+(_\d+)?")
PERIODS = {"month", "period", "year", "quarter", "week", "day", "financial_year"}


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

    rel += [(*link[:4], 1.0, 0, "explicit", link[4]) for link in b.links]

    stats: dict[tuple[str, str], tuple] = {}
    for ds, cols in b.columns.items():
        usable = [c for c, t in cols.items() if t in ("VARCHAR", "BIGINT") and not c.endswith(("_org_id", "party_id"))]
        if not usable:
            continue
        for some in (
            usable[i : i + 60] for i in range(0, len(usable), 60)
        ):  # the time to plan one query grows with the square of its columns
            row = con.execute(
                "SELECT count(*), "
                + ", ".join(f"count({q(c)}), count(DISTINCT {q(c)}), max(length({q(c)}::VARCHAR))" for c in some)
                + f" FROM {q(ds)}"
            ).fetchone()
            for i, c in enumerate(some):
                stats[(ds, c)] = (row[0], *row[1 + i * 3 : 4 + i * 3])
    b.stats = stats
    keys = [(ds, c) for (ds, c), (n, nn, d, w) in stats.items() if n and n == nn == d and (w or 0) <= 60]
    b.keys = {}
    tag = {ds: naming.prefix([*cols]) for ds, cols in b.columns.items()}
    for ds, c in keys:
        b.keys.setdefault(ds, c)
    near = _shared_values(b, stats, keys)

    @cache
    def counted(ds: str, c: str) -> bool:
        """Whether a key only numbers its rows, 1 to n, and so would contain any small numbers."""
        low, high = con.execute(f"SELECT min({q(c)}), max({q(c)}) FROM {q(ds)}").fetchone()
        return low in (0, 1) and high - low + 1 == stats[ds, c][0]

    @cache
    def coded(ds: str, c: str) -> bool:
        """Whether a column holds codes of one long pattern, such as E01010569. Two lists share those only on purpose."""
        if b.columns[ds][c] != "VARCHAR" or stats[ds, c][2] < 5:
            return False
        share = con.execute(
            f"SELECT avg(regexp_full_match({q(c)}, '[A-Z]{{1,3}}[0-9]{{5,}}')::INT) FROM {q(ds)} WHERE {q(c)} IS NOT NULL"
        ).fetchone()[0]
        return share >= 0.95

    for (ds, c), (n, _nn, d, _w) in stats.items():
        if not d:
            continue
        options, published = [], set()
        own = naming.own(c, tag[ds], ds)
        for kd, kc in near.get((ds, c), ()):
            if kd == ds or b.columns[ds][c] != b.columns[kd][kc]:
                continue
            is_int = b.columns[ds][c] == "BIGINT"
            if NAMELESS.fullmatch(c) or NAMELESS.fullmatch(kc) or {c, kc} & PERIODS:
                continue  # nothing says what the column holds, and rows of one month are not about the same thing
            named = naming.agree(c, tag[ds], kd, kc, tag[kd])
            code = not named and coded(ds, c) and coded(kd, kc)
            if is_int and not named:
                continue  # small integers overlap by accident
            if not code and own and c != kc and (not named or (ds, c) in keys):
                continue
            if min(d, stats[(kd, kc)][0]) < 3 and (named < 2 or not naming.split(kc, tag[kd])[1]):
                continue  # in very short lists anything can agree, so both names have to say it is an identifier
            if named and not _points(c, tag[ds], kd):
                continue  # rows of the same year are not about the same thing
            if not named and (stats[(kd, kc)][3] or 0) <= 3 and not naming.split(c, tag[ds])[1]:
                continue  # A, B and C are used to label everything
            if not named and (stats[(kd, kc)][3] or 0) > 20:
                continue  # streets and descriptions repeat without pointing at anything
            if (
                is_int
                and not naming.split(kc, tag[kd])[1]
                and not naming.agree(c, tag[ds], kd, "id", "")
                and counted(kd, kc)
            ):
                continue  # pairs 1 to 20 here and pairs 1 to 30 there are different pairs
            hit = con.execute(
                f"SELECT count(*) FROM (SELECT DISTINCT {q(c)} AS v FROM {q(ds)} WHERE {q(c)} IS NOT "
                f"NULL) WHERE v IN (SELECT {q(kc)} FROM {q(kd)})"
            ).fetchone()[0]
            inc = hit / d
            if inc >= (0.6 if named == 3 else 0.9):
                options.append((named, inc, kd, kc))
                published |= {(kd, kc)} if code else set()
        if (ds, c) in keys:  # a key that points at another key is only a link if names agree
            # and say it is an identifier: two lists of organisations both have a phone number
            options = [
                o
                for o in options
                if stats[o[2:]][0] >= n and (o[2:] in published or o[0] and naming.split(o[3], tag[o[2]])[1])
            ]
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
    rel += _shared_codes(b, stats, tag, rel)
    con.execute(
        "CREATE TABLE _meta.relationships(from_table VARCHAR, from_column VARCHAR, to_table VARCHAR, "
        "to_column VARCHAR, inclusion DOUBLE, orphans BIGINT, kind VARCHAR, evidence VARCHAR)"
    )
    b.insert("_meta.relationships", rel)
