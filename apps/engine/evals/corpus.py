"""Generate a SYNTHETIC adversarial corpus with an exact answer key.

It measures whether the engine recovers what was written, across layouts and known traps. It says
nothing about real publishers; that needs the real held-out files (see docs/engine/STATUS.md).
"""

from __future__ import annotations

import csv
import io
import json
import random
import sys
import zipfile
from datetime import date, timedelta
from pathlib import Path

from openpyxl import Workbook

SUPPLIERS = [
    ("Total Gas & Power Ltd", "02172239"),
    ("ABC Engineering Limited", "01234567"),
    ("Northgate Care Homes Ltd", "03456789"),
    ("Smith & Sons (Builders) Ltd", "04567890"),
    ("Veritas Legal LLP", "OC301234"),
    ("Grand Total Catering Ltd", "05678901"),
    ("Penrose Highways PLC", "00987654"),
    ("Müller Reinigung GmbH", "FC012345"),
    ("O'Brien Transport Ltd", "06789012"),
    ("Oakfield Primary Supplies Ltd", "07890123"),
    ("Rivers Trust Foundation", "08901234"),
    ("Unit 4 Business Software Ltd", "01737985"),
]
VARIANTS = {
    "Total Gas & Power Ltd": ["TOTAL GAS & POWER LIMITED", "Total Gas and Power Ltd."],
    "ABC Engineering Limited": ["ABC ENGINEERING LTD", "A.B.C. Engineering Ltd"],
    "Smith & Sons (Builders) Ltd": ["SMITH AND SONS (BUILDERS) LIMITED"],
}
DEPTS = ["Adult Social Care", "Highways", "Education", "Corporate Services"]
CATS = ["Agency staff", "Utilities", "Building works", "Professional fees"]
MONTHS = [date(2024, m, 1) for m in range(4, 10)]


def money(rng: random.Random) -> float:
    return round(rng.choice([1, 1, 1, -0.2]) * rng.uniform(500, 60000), 2)


def make(out: Path, seed: int = 7) -> dict:
    rng = random.Random(seed)
    out.mkdir(parents=True, exist_ok=True)
    key: dict = {"payments": {}, "statuses": {}, "variants": VARIANTS, "suppliers": dict(SUPPLIERS)}

    def records(month: date, n: int = 40) -> list[dict]:
        rows = []
        for _ in range(n):
            name = rng.choice(SUPPLIERS)[0]
            name = rng.choice([name, *VARIANTS.get(name, [])])
            rows.append(
                dict(
                    supplier=name,
                    date=month + timedelta(days=rng.randrange(28)),
                    amount=money(rng),
                    dept=rng.choice(DEPTS),
                    cat=rng.choice(CATS),
                    ref=f"{rng.randrange(10**6):07d}",
                )
            )
        return rows

    def note(path: str, rows: list[dict]) -> None:
        key["payments"][path] = [[r["supplier"], r["date"].isoformat(), r["amount"], r["ref"]] for r in rows]

    def put(path: str, data: bytes) -> None:
        p = out / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    def as_csv(rows: list[list], enc: str = "utf-8", delim: str = ",") -> bytes:
        f = io.StringIO(newline="")
        csv.writer(f, delimiter=delim).writerows(rows)
        return f.getvalue().encode(enc)

    for m in MONTHS:
        tag = m.strftime("%b-%Y").lower()
        # A: clean CSV, UTF-8, day first
        r = records(m)
        note(f"alder/spend-{tag}.csv", r)
        put(
            f"alder/spend-{tag}.csv",
            as_csv(
                [["Supplier Name", "Payment Date", "Amount (£)", "Directorate", "Expense Type", "Transaction Number"]]
                + [
                    [x["supplier"], x["date"].strftime("%d/%m/%Y"), f"{x['amount']:.2f}", x["dept"], x["cat"], x["ref"]]
                    for x in r
                ]
            ),
        )
        # B: cp1252, other names and order, £ and thousands separators, bracketed negatives, trailing total
        if m.month != 7:  # deliberately missing month
            r = records(m)
            note(f"birch/{tag} payments.csv", r)
            fm = lambda a: f"£{a:,.2f}" if a >= 0 else f"(£{-a:,.2f})"
            put(
                f"birch/{tag} payments.csv",
                as_csv(
                    [
                        ["Payments over £500"],
                        [],
                        ["Service Area", "Vendor", "Trans No", "Date Paid", "Value", "Category"],
                    ]
                    + [
                        [x["dept"], x["supplier"], x["ref"], x["date"].strftime("%d-%b-%y"), fm(x["amount"]), x["cat"]]
                        for x in r
                    ]
                    + [["Total", "", "", "", fm(sum(x["amount"] for x in r)), ""]],
                    "cp1252",
                ),
            )
        # C: Excel with title, merged group header, subtotals per department, notes, summary sheet
        r = sorted(records(m), key=lambda x: x["dept"])
        note(f"cedar/{m:%Y-%m}.xlsx", r)
        wb = Workbook()
        ws = wb.active
        ws.title = "Payments"
        ws["A1"] = f"Cedar spending report {m:%B %Y}"
        ws["B3"], ws["E3"] = "Payee details", "Payment"
        ws.merge_cells("B3:D3")
        ws.merge_cells("E3:F3")
        ws.append(["Department", "Payee", "Reference", "Purpose", "Date Paid", "Amount"])
        line, _start = 5, 5
        for d in DEPTS:
            part = [x for x in r if x["dept"] == d]
            for x in part:
                ws.append([d, x["supplier"], x["ref"], x["cat"], x["date"], x["amount"]])
                line += 1
            if part:
                ws.append([f"{d} Total", None, None, None, None, sum(x["amount"] for x in part)])
                line += 1
        ws.append([])
        ws.append(["Source: finance ledger. Personal data removed."])
        s = wb.create_sheet("Summary")
        s.append(["Department", "Payments", "Spend"])
        for d in DEPTS:
            part = [x for x in r if x["dept"] == d]
            s.append([d, len(part), round(sum(x["amount"] for x in part), 2)])
        buf = io.BytesIO()
        wb.save(buf)
        put(f"cedar/{m:%Y-%m}.xlsx", buf.getvalue())
        # D: semicolons, decimal comma, ISO dates
        r = records(m)
        note(f"douglas/export_{m:%Y%m}.csv", r)
        fd = lambda a: f"{a:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
        put(
            f"douglas/export_{m:%Y%m}.csv",
            as_csv(
                [["Beneficiary", "Payment Date", "Amount", "Department", "Category", "Payment Ref"]]
                + [[x["supplier"], x["date"].isoformat(), fd(x["amount"]), x["dept"], x["cat"], x["ref"]] for x in r],
                delim=";",
            ),
        )
        # E: JSON records
        r = records(m)
        note(f"elm/{m:%Y-%m}.json", r)
        put(
            f"elm/{m:%Y-%m}.json",
            json.dumps(
                {
                    "publisher": "Elm",
                    "period": f"{m:%Y-%m}",
                    "payments": [
                        {
                            "supplier": {"name": x["supplier"]},
                            "paymentDate": x["date"].isoformat(),
                            "amount": x["amount"],
                            "department": x["dept"],
                            "expenseType": x["cat"],
                            "transactionId": x["ref"],
                        }
                        for x in r
                    ],
                }
            ).encode(),
        )

    # F: every date is ambiguous; the engine must ask, not guess
    r = records(date(2024, 5, 1), 12)
    for x in r:
        x["date"] = date(2024, 5, rng.randrange(1, 5))
    note("fir/may.csv", r)
    put(
        "fir/may.csv",
        as_csv(
            [["Creditor Name", "Payment Date", "Amount", "Service", "Expenditure Type"]]
            + [[x["supplier"], x["date"].strftime("%m/%d/%Y"), x["amount"], x["dept"], x["cat"]] for x in r]
        ),
    )
    # Identical copy, near-identical revision, nested archive, unreadable and unsupported files
    put("alder/copy of spend-apr-2024.csv", (out / "alder/spend-apr-2024.csv").read_bytes())
    rev = (out / "alder/spend-may-2024.csv").read_text().splitlines()
    rev[1] = rev[1].replace("/05/2024", "/06/2024")
    put("alder/spend-may-2024-v2.csv", ("\n".join(rev) + "\n").encode())
    r = records(date(2024, 10, 1))
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as z:
        z.writestr(
            "spend-oct-2024.csv",
            as_csv(
                [["Supplier Name", "Payment Date", "Amount (£)", "Directorate", "Expense Type", "Transaction Number"]]
                + [
                    [x["supplier"], x["date"].strftime("%d/%m/%Y"), f"{x['amount']:.2f}", x["dept"], x["cat"], x["ref"]]
                    for x in r
                ]
            ),
        )
    outer = io.BytesIO()
    with zipfile.ZipFile(outer, "w") as z:
        z.writestr("inner.zip", inner.getvalue())
    put("alder/archive.zip", outer.getvalue())
    note("alder/archive.zip!inner.zip!spend-oct-2024.csv", r)
    put("misc/broken.xlsx", b"PK\x03\x04 this is not a workbook")
    put("misc/photo.png", b"\x89PNG\r\n\x1a\n")
    put("misc/plan.dwg", b"AC1032\x00\x00")
    put("misc/empty.csv", b"")
    key["statuses"] = {
        "misc/broken.xlsx": "failed",
        "misc/photo.png": "failed",  # a picture that is cut short; pictures themselves can be read
        "misc/plan.dwg": "unsupported",
        "misc/empty.csv": "empty",
        "alder/copy of spend-apr-2024.csv": "duplicate",
    }

    # Registry and nested contracts
    put(
        "registry/companies.csv",
        as_csv(
            [["CompanyName", "CompanyNumber", "Status", "Postcode"]]
            + [[n.upper(), c, "Active", f"AB{i} 1CD"] for i, (n, c) in enumerate(SUPPLIERS)]
            + [[f"UNRELATED COMPANY {i} LTD", f"{9000000 + i:08d}", "Dissolved", f"ZZ{i} 9ZZ"] for i in range(200)]
            + [["VERITAS LEGAL LLP", "OC399999", "Active", "QQ1 1QQ"]]
        ),
    )  # same name twice: must abstain
    rel = []
    for i in range(30):
        s, c = SUPPLIERS[i % 11]
        rel.append(
            {
                "ocid": f"ocds-{i:05d}",
                "tender": {
                    "title": f"Works {i}",
                    "value": {"amount": 1000 * (i + 1), "currency": "GBP"},
                    "items": [{"id": f"{i}-{j}", "description": "Item"} for j in range(i % 3)],
                },
                "awards": [
                    {
                        "id": f"aw-{i}",
                        "date": f"2024-0{i % 9 + 1}-15T00:00:00Z",
                        "suppliers": [{"supplierName": s.upper(), "companyNumber": c}],
                    }
                ],
            }
        )
    put("contracts/2024.json", json.dumps({"uri": "x", "releases": rel}).encode())

    # PDF twin of a CSV month, so extraction can be scored against the original
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle

    r = records(date(2024, 11, 1), 70)
    note("alder/spend-nov-2024.pdf", r)
    data = [["Supplier Name", "Payment Date", "Amount (£)", "Directorate", "Expense Type", "Transaction Number"]] + [
        [x["supplier"], x["date"].strftime("%d/%m/%Y"), f"{x['amount']:,.2f}", x["dept"], x["cat"], x["ref"]] for x in r
    ]
    buf = io.BytesIO()
    t = Table(data, repeatRows=1)
    t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.black), ("FONTSIZE", (0, 0), (-1, -1), 7)]))
    SimpleDocTemplate(buf, pagesize=A4, invariant=1).build([t])
    put("alder/spend-nov-2024.pdf", buf.getvalue())
    return key


if __name__ == "__main__":
    target = Path(sys.argv[1])
    k = make(target / "files")
    (target / "key.json").write_text(json.dumps(k, indent=1, ensure_ascii=False))
