"""Finds columns that hold personal information, by what the values are and by what the heading says.

Nothing is changed or removed. The columns are listed for a person to judge, and numbers that can be misused are hidden
from whatever the assistant reads."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .build import Builder

SAMPLE = 2000
EMAIL = r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"
NI = r"(?<![A-Z0-9])[A-CEGHJ-PR-TW-Z][A-CEGHJ-NPR-TW-Z] ?\d{2} ?\d{2} ?\d{2} ?[A-D](?![A-Z0-9])"
SSN = r"(?<![\d-])(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?![\d-])"
CARD = r"(?<![\d.-])(?:[2-6]\d{3}([ -]?)\d{4}\1\d{4}\1\d{4}|3[47]\d{2}([ -]?)\d{6}\2\d{5})(?![\d-]|\.\d)"
IBAN = r"(?<![A-Z0-9])[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?(?![A-Z0-9])"
PHONE = r"(?:\+\d{1,3}[ .-]?(?:\(0\))?|\(?0)\d{2,4}\)?[ .-]?\d{3,4}[ .-]?\d{3,4}"
HEADINGS = {
    "date of birth": {"dob", "date_of_birth", "birth_date", "birthdate", "birthday"},
    "home address": {"home_address", "residential_address"},
    "pay": {"salary", "wage", "wages", "annual_salary", "base_salary", "gross_pay", "net_pay"},
    "health": {"diagnosis", "medical_condition", "disability", "blood_type", "medication", "nhs_number", "patient_id"},
    "ethnicity, religion or belief": {"ethnicity", "race", "religion", "sexual_orientation", "trade_union"},
    "identity document": {"passport", "passport_number", "driving_licence", "drivers_license", "national_id"},
    "person's name": {"first_name", "last_name", "surname", "forename", "middle_name", "maiden_name", "employee_name"},
}


def luhn(s: str) -> bool:
    d = [int(c) for c in s if c.isdigit()]
    return 13 <= len(d) <= 19 and sum(sum(divmod(x * 2, 10)) if i % 2 else x for i, x in enumerate(d[::-1])) % 10 == 0


def iban(s: str) -> bool:
    s = s.replace(" ", "")
    return 15 <= len(s) <= 34 and int("".join(str(int(c, 36)) for c in s[4:] + s[:4])) % 97 == 1


KINDS = {
    "email address": (EMAIL, None),
    "National Insurance number": (NI, None),
    "US social security number": (SSN, None),
    "payment card number": (CARD, luhn),
    "bank account number (IBAN)": (IBAN, iban),
    "phone number": (PHONE, None),
}


def kind_of(values: list[str]) -> tuple[str, float] | None:
    """What most of the values are, as whole values. One in ten numbers passes a card's check digit by chance, so all but
    a few of a column must pass before it is called one."""
    for kind, (pattern, test) in KINDS.items():
        hits = sum(bool(re.fullmatch(pattern, v)) and (not test or test(v)) for v in values)
        if hits and hits / len(values) >= (0.8 if test or kind == "phone number" else 0.5):
            return kind, hits / len(values)
    return None


def hide(s: str) -> str:
    """Numbers that let someone act as another person are of no use to the assistant, so it never sees them."""
    s = re.sub(NI, "[National Insurance number hidden]", s)
    s = re.sub(SSN, "[social security number hidden]", s)
    s = re.sub(CARD, lambda m: "[card number hidden]" if luhn(m[0]) else m[0], s)
    return re.sub(IBAN, lambda m: "[bank account hidden]" if iban(m[0]) else m[0], s)


def check(b: Builder) -> None:
    from .build import q

    b.con.execute(
        "CREATE TABLE _meta.personal(dataset VARCHAR, col VARCHAR, kind VARCHAR, seen_in VARCHAR, share DOUBLE)"
    )
    for ds, cols in b.columns.items():
        found = []
        for c, t in cols.items():
            got = None
            if t in ("VARCHAR", "BIGINT"):
                got = kind_of(
                    [
                        v.strip()
                        for (v,) in b.con.execute(
                            f"SELECT DISTINCT {q(c)}::VARCHAR FROM (SELECT {q(c)} FROM {q(ds)} "
                            f"WHERE {q(c)} IS NOT NULL LIMIT {SAMPLE})"
                        ).fetchall()
                    ]
                    or [""]
                )
            if got:
                found.append((ds, c, got[0], "values", got[1]))
            elif kind := next((k for k, names in HEADINGS.items() if c in names), None):
                found.append((ds, c, kind, "heading", None))
        if found:
            b.insert("_meta.personal", found)
            b.review(
                "personal",
                ds,
                f"{ds} may hold personal information",
                "Judged from " + " and ".join(sorted({f[3] for f in found})) + ". Nothing was changed or removed.",
                "Leave these columns out of what you share unless you may share them.",
                len(found),
                [f"{c}: {kind}" for _, c, kind, *_ in found],
            )
