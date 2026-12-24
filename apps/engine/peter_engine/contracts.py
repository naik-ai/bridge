"""Links that hold only inside one record, and leads from payments to the contracts they may belong to."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from .semantics import ORG_NORM

if TYPE_CHECKING:
    from .build import Builder

ORG_LISTS = {"suppliers", "parties", "buyers", "tenderers", "vendors", "organisations", "organizations"}
SINGULAR = {"parties": "party"}
ORG_FIELD = re.compile(r"(^|_)(buyer|supplier|procuring_entity)_name$")
COMPANY_SCHEME = "GB-COH"  # the public code for the Companies House register
COUNCIL_WORDS = "council|borough|district|county|city|of|the|metropolitan|royal|and|london|unitary|authority"


def org_list(b: Builder, ds: str) -> str | None:
    """A nested list whose items are organisations, such as the suppliers of an award."""
    sheet = (b.datasets[ds][0].grid["sheet"] or "").split(".")[-1].lower()
    return sheet if sheet in ORG_LISTS and b.columns[ds].get("name") == "VARCHAR" else None


def org_key(b: Builder, ds: str, col: str) -> str:
    if col == "name":
        kind = org_list(b, ds) or "organisation"
        return f"{SINGULAR.get(kind, kind.removesuffix('s'))}_org_id"
    return f"{col.removesuffix('_name')}_org_id"


def parents(b: Builder) -> dict[str, str]:
    grids = {p.grid["id"]: p for p in b.parts}
    out = {}
    for ds, parts in b.datasets.items():
        ups = {grids[p.grid["parent"]].dataset for p in parts if p.grid["parent"] in grids}
        if len(ups) == 1:
            out[ds] = ups.pop()
    return out


def chain(up: dict[str, str], ds: str) -> list[str]:
    out = [ds]
    while out[-1] in up and up[out[-1]] not in out:
        out.append(up[out[-1]])
    return out


def scoped(b: Builder) -> dict[tuple[str, str], tuple[str, str]]:
    """An id that is only unique inside one notice still points at one party of that notice. Where every row can be
    followed, store the link. Returns {(table, name column): (party table, link column)}."""
    from .build import q

    up, found = parents(b), {}
    homes = [ds for ds in b.datasets if org_list(b, ds) == "parties" and "id" in b.columns[ds] and ds in up]
    for home in homes:
        for ds in list(b.datasets):
            if ds == home:
                continue
            line = chain(up, ds)
            if up[home] not in line:
                continue
            fields = [c for c in b.columns[ds] if ORG_FIELD.search(c)]
            if org_list(b, ds):
                fields.append("name")
            for name in fields:
                ident = "id" if name == "name" else f"{name.removesuffix('_name')}_id"
                if ident not in b.columns[ds]:
                    continue
                joins, last = "", "t"
                for i, step in enumerate(line[1 : line.index(up[home]) + 1]):
                    joins += f" JOIN {q(step)} a{i} ON a{i}._id = {last}._parent_id"
                    last = f"a{i}"
                b.con.execute(f"""CREATE OR REPLACE TEMP TABLE _t_scope AS SELECT t._id AS row_id, min(p._id) AS party
                    FROM {q(ds)} t{joins} JOIN {q(home)} p ON p._parent_id = {last}._id
                    AND p.id::VARCHAR = t.{q(ident)}::VARCHAR GROUP BY 1""")
                n, hit = b.con.execute(
                    f"SELECT (SELECT count(*) FROM {q(ds)} WHERE {q(name)} IS NOT NULL), (SELECT count(*) FROM _t_scope)"
                ).fetchone()
                if n and hit >= n:
                    link = "party_id" if name == "name" else f"{name.removesuffix('_name')}_party_id"
                    while link in b.columns[ds]:
                        link += "_"
                    b.con.execute(f"ALTER TABLE {q(ds)} ADD COLUMN {q(link)} VARCHAR")
                    b.con.execute(f"UPDATE {q(ds)} t SET {q(link)} = s.party FROM _t_scope s WHERE s.row_id = t._id")
                    b.columns[ds][link] = "VARCHAR"
                    b.links.append((ds, link, home, "_id", "Same id inside the same record"))
                    found[(ds, name)] = (home, link)
                b.con.execute("DROP TABLE _t_scope")
    return found


def payments(b: Builder) -> None:
    """Payments and awards that share the buyer, the supplier and the contract period. A lead, never a stated fact:
    the payment lists carry no contract number."""
    from .build import q
    from .quality import AMOUNTS, DATES, NUMERIC

    up = parents(b)
    pay = "supplier_payments"
    cols = b.columns.get(pay, {})
    dates = [c for c in (*DATES, "period") if cols.get(c) in ("DATE", "TIMESTAMP")]
    money = [c for c in AMOUNTS if cols.get(c) in NUMERIC]
    # Who pays: the name in the file if there is one, else the folder the file came in.
    folder = "regexp_extract(split_part(_file, '!', 1), '([^/]*)/[^/]*$', 1)"
    who = [f"{q('publisher_name')}::VARCHAR"] if "publisher_name" in cols else []
    who.append(folder)
    if "supplier_org_id" not in cols or not dates or not money:
        return
    for ds in list(b.datasets):
        line = chain(up, ds)
        if org_list(b, ds) != "suppliers" or "supplier_org_id" not in b.columns[ds] or len(line) < 3:
            continue
        award, notice = line[1], line[-1]
        start = next((c for c in b.columns[award] if c.endswith("start_date")), None)
        end = next((c for c in b.columns[award] if c.endswith("end_date")), None)
        if not start or not end or "buyer_org_id" not in b.columns[notice]:
            continue
        joins, last = "", "s"
        for i, step in enumerate(line[1:]):
            joins += f" JOIN {q(step)} a{i} ON a{i}._id = {last}._parent_id"
            last = f"a{i}"
        ref = next((c for c in ("ocid", "id") if c in b.columns[notice]), "_id")
        title = next((c for c in ("tender_title", "title") if c in b.columns[notice]), None)
        value = next((c for c in b.columns[award] if c.endswith("amount")), None)
        norm = ORG_NORM.format(x="{x}")
        short = lambda x: (
            f"trim(regexp_replace(regexp_replace({norm.replace('{x}', x)}, '\\b({COUNCIL_WORDS})\\b', ' ', 'g'), "
            "'\\s+', ' ', 'g'))"
        )
        names = " UNION ".join(f"SELECT DISTINCT {x} AS shown, {x} AS name FROM {pay}" for x in who)
        day = f"coalesce({', '.join(f'{q(c)}::DATE' for c in dates)})"
        amount = f"coalesce({', '.join(map(q, money))})"
        b.con.execute(f"""
            CREATE TABLE possible_payment_contracts AS
            WITH council AS (
                SELECT DISTINCT o.org_id, {short("n.name")} AS place FROM organisation_names n JOIN organisations o USING(org_id)
                WHERE regexp_matches(lower(n.name), '\\bcouncil\\b') AND o.org_id IN (SELECT buyer_org_id FROM {q(notice)})),
            payer AS (SELECT shown, any_value(org_id) AS buyer FROM ({names}) JOIN council
                      ON place = {short("name")} AND place != '' GROUP BY 1 HAVING count(DISTINCT org_id) = 1),
            paid AS (SELECT DISTINCT r._id, y.buyer, r.supplier, r.day, r.amount FROM (
                         SELECT unnest([{", ".join(who)}]) AS shown, _id, supplier_org_id AS supplier, {day} AS day,
                                {amount} AS amount FROM {pay} WHERE supplier_org_id IS NOT NULL) r JOIN payer y USING(shown)),
            won AS (SELECT DISTINCT s.supplier_org_id AS supplier, {last}.buyer_org_id AS buyer, a0._id AS award_id,
                    {last}.{q(ref)} AS notice, {f"{last}.{q(title)}" if title else "NULL"} AS title,
                    a0.{q(start)}::DATE AS starts, a0.{q(end)}::DATE AS ends,
                    {f"a0.{q(value)}" if value else "NULL"} AS value FROM {q(ds)} s{joins})
            SELECT o.name AS buyer, w.buyer AS buyer_org_id, w.supplier AS supplier_org_id, w.notice, w.title,
                   w.award_id, w.starts AS contract_start, w.ends AS contract_end, w.value AS award_value,
                   count(*) AS payments, sum(p.amount) AS paid, min(p.day) AS first_payment, max(p.day) AS last_payment,
                   count(*) OVER (PARTITION BY w.buyer, w.supplier) AS contracts_it_could_be,
                   'same buyer and supplier, paid during the contract' AS evidence
            FROM paid p JOIN won w ON w.buyer = p.buyer AND w.supplier = p.supplier AND p.day BETWEEN w.starts AND w.ends
                 JOIN organisations o ON o.org_id = w.buyer
            GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, 9 ORDER BY 1, 4, 6""")
        n = b.con.execute("SELECT count(*) FROM possible_payment_contracts").fetchone()[0]
        if not n:
            b.con.execute("DROP TABLE possible_payment_contracts")
            return
        b.links += [
            (
                "possible_payment_contracts",
                "award_id",
                award,
                "_id",
                "Same buyer and supplier, paid during the contract",
            ),
            ("possible_payment_contracts", "supplier_org_id", "organisations", "org_id", "Organisation resolution"),
            ("possible_payment_contracts", "buyer_org_id", "organisations", "org_id", "Organisation resolution"),
        ]
        b.review(
            "possible_contracts",
            "all",
            f"{n:,} contracts may explain some payments",
            "The buyer and supplier are the same and the payments fall inside the contract period. The payment files "
            "carry no contract number, so this is a lead and not a confirmed link.",
            "See the table possible_payment_contracts. Where contracts_it_could_be is above 1, several fit equally well.",
            n,
        )
        return


def repeated(b: Builder) -> None:
    """A notice that is published again repeats its award. Adding both would count the money twice."""
    from .build import q

    for ds in parents(b):
        cols = b.columns[ds]
        money = [c for c in cols if c.endswith("amount") and cols[c].startswith("DECIMAL")]
        if not money or org_list(b, ds):
            continue
        same = [c for c in cols if c != "id" and not c.endswith(("_id", "published", "modified"))]
        n, total = b.con.execute(
            f"SELECT coalesce(sum(n - 1), 0), coalesce(sum((n - 1) * m), 0) FROM (SELECT count(*) n, any_value({q(money[0])}) m "
            f"FROM {q(ds)} WHERE {q(money[0])} != 0 GROUP BY _parent_id, {', '.join(map(q, same))} HAVING count(*) > 1)"
        ).fetchone()
        if n:
            b.review(
                "repeated_children",
                ds,
                f"{n:,} rows in {ds} repeat another row of the same record",
                f"Only their id or publication date differs. Adding up {money[0]} counts {total:,.0f} more than once.",
                "Nothing was removed. Count each combination once when you add amounts.",
                n,
            )
