"""Explainable checks. Each finding says what was compared with what."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .build import Builder

NUMERIC = ("DECIMAL(24,4)", "DOUBLE", "BIGINT")
AMOUNTS = ("amount", "net_amount", "gross_amount")
DATES = ("payment_date", "transaction_date", "invoice_date", "posting_date", "date")


def check(b: Builder) -> None:
    from .build import q

    con = b.con
    con.execute(
        "CREATE TABLE _meta.columns(dataset VARCHAR, col VARCHAR, type VARCHAR, filled BIGINT, "
        "total BIGINT, distinct_values BIGINT, min_value VARCHAR, max_value VARCHAR, invalid BIGINT, "
        "is_key BOOLEAN)"
    )
    con.execute(
        "CREATE TABLE _meta.anomalies(kind VARCHAR, dataset VARCHAR, row_id VARCHAR, col VARCHAR, "
        "score DOUBLE, why VARCHAR)"
    )
    for ds, cols in b.columns.items():
        if not cols:
            continue
        parts = ", ".join(
            f"count({q(c)}), approx_count_distinct({q(c)}), min({q(c)})::VARCHAR, max({q(c)})::VARCHAR" for c in cols
        )
        row = con.execute(f"SELECT count(*), {parts} FROM {q(ds)}").fetchone()
        bad = dict(
            con.execute("SELECT col, count(*) FROM _meta.cell_issues WHERE dataset=? GROUP BY 1", [ds]).fetchall()
        )
        out = []
        for i, (c, t) in enumerate(cols.items()):
            filled, distinct, lo, hi = row[1 + i * 4 : 5 + i * 4]
            exact = b.stats.get((ds, c))
            out.append(
                (ds, c, t, filled, row[0], exact[2] if exact else distinct, lo, hi, bad.get(c, 0), b.keys.get(ds) == c)
            )
            if bad.get(c):
                ex = [
                    r[0]
                    for r in con.execute(
                        "SELECT DISTINCT raw FROM _meta.cell_issues WHERE dataset=? AND col=? ORDER BY 1 LIMIT 5",
                        [ds, c],
                    ).fetchall()
                ]
                b.review(
                    "invalid",
                    f"{ds}|{c}",
                    f"{bad[c]:,} values in {ds}.{c} did not convert",
                    f"Expected {t}. The original text is kept and the typed value is empty.",
                    "Check the examples.",
                    bad[c],
                    ex,
                )
        b.insert("_meta.columns", out)
        amount = [c for c in AMOUNTS if cols.get(c) in NUMERIC]
        date = [c for c in DATES if cols.get(c) in ("DATE", "TIMESTAMP")]
        org = next((c for c in cols if c.endswith("_org_id")), None)
        if amount and org:
            _outliers(b, ds, amount, org)
        if amount and org and date:
            _duplicates(b, ds, amount, org, date)
        if date:
            _missing_months(b, ds, date)


def _first(cols: list[str]) -> str:
    """Layouts in one table may fill different columns, so each row is checked on the first it has."""
    from .build import q

    return f"coalesce({', '.join(map(q, cols))})"


def _named(cols: list[str]) -> str:
    from .build import q

    return "CASE " + " ".join(f"WHEN {q(c)} IS NOT NULL THEN '{c}'" for c in cols) + " END"


def _outliers(b: Builder, ds: str, amount: list[str], org: str) -> None:
    """Median and MAD on a log scale, per organisation, so one huge payment cannot hide itself."""
    from .build import q

    b.con.execute(f"""INSERT INTO _meta.anomalies
      WITH x AS (SELECT _id, {q(org)} AS o, {_first(amount)}::DOUBLE AS a, ln({_first(amount)}::DOUBLE) AS l,
                        {_named(amount)} AS col FROM {q(ds)} WHERE {_first(amount)} > 0 AND {q(org)} IS NOT NULL),
           m AS (SELECT o, median(l) AS med, median(a) AS typical, count(*) AS n FROM x GROUP BY o HAVING count(*) >= 8),
           d AS (SELECT o, median(abs(l - med)) AS mad FROM x JOIN m USING(o) GROUP BY o)
      SELECT 'unusual_amount', '{ds}', _id, col, a / typical,
             printf('%.1f times the usual amount for this organisation (median of %d records)', a / typical, n)
      FROM x JOIN m USING(o) JOIN d USING(o)
      WHERE l - med > greatest(5 * 1.4826 * mad, ln(5))""")
    _note(
        b,
        "unusual_amount",
        ds,
        "Unusually large amounts",
        "Far above the normal range for the same organisation.",
        "Open the largest first.",
    )


def _duplicates(b: Builder, ds: str, amount: list[str], org: str, date: list[str]) -> None:
    from .build import q

    refs = [c for c in ("transaction_ref", "invoice_ref") if c in b.columns[ds]]
    extra = "".join(f", {q(c)}" for c in refs)
    b.con.execute(f"""INSERT INTO _meta.anomalies
      SELECT 'possible_duplicate', '{ds}', _id, col, n,
             printf('%d records share organisation, date, amount{" and reference" if refs else ""}', n)
      FROM (SELECT _id, {_named(amount)} AS col, count(*) OVER (PARTITION BY {q(org)}, {_first(date)}, {_first(amount)}{extra}) AS n FROM {q(ds)}
            WHERE {q(org)} IS NOT NULL AND {_first(date)} IS NOT NULL AND {_first(amount)} IS NOT NULL) WHERE n > 1""")
    _note(
        b,
        "possible_duplicate",
        ds,
        "Possible duplicate payments",
        "Same organisation, date and amount. Repeats can be legitimate, so nothing was removed.",
        "Compare the source rows.",
    )


def _note(b: Builder, kind: str, ds: str, title: str, why: str, rec: str) -> None:
    n = b.con.execute("SELECT count(*) FROM _meta.anomalies WHERE kind=? AND dataset=?", [kind, ds]).fetchone()[0]
    if n:
        b.review(kind, ds, f"{title} in {ds}", why, rec, n)


def _missing_months(b: Builder, ds: str, date: list[str]) -> None:
    """Gaps between the first and last month, per source folder."""
    from .build import q

    rows = b.con.execute(f"""
      WITH m AS (SELECT regexp_replace(split_part(_file, '!', 1), '[^/]*$', '') AS folder, date_trunc('month', {_first(date)})::DATE AS mth,
                        count(*) AS n FROM {q(ds)} WHERE {_first(date)} IS NOT NULL GROUP BY ALL),
           big AS (SELECT folder, mth FROM m QUALIFY n >= 0.05 * median(n) OVER (PARTITION BY folder)),
           s AS (SELECT folder, min(mth) AS a, max(mth) AS z, count(*) AS k FROM big GROUP BY 1 HAVING count(*) >= 3)
      SELECT s.folder, list(g.d::DATE::VARCHAR ORDER BY g.d) FROM s,
        LATERAL (SELECT unnest(generate_series(s.a::TIMESTAMP, s.z::TIMESTAMP, INTERVAL 1 MONTH)) AS d) g
      WHERE date_diff('month', s.a, s.z) < 3 * s.k
        AND NOT EXISTS (SELECT 1 FROM m WHERE m.folder = s.folder AND m.mth = g.d::DATE)
      GROUP BY 1 ORDER BY 1""").fetchall()
    for folder, months in rows:
        names = ", ".join(m[:7] for m in months)
        b.review(
            "missing_period",
            f"{ds}|{folder}",
            f"Missing months in {folder or ds}",
            f"No {ds} records for {names}, although earlier and later months exist.",
            "Look for the missing files.",
            len(months),
            months,
        )
