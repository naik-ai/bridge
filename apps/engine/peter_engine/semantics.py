"""What a column means, and which layouts describe the same kind of record."""

from __future__ import annotations

import re
from collections import Counter

# concept -> (required type or None, role, names). Net, gross and VAT stay separate on purpose, as do
# payment, invoice and transaction dates: similar names are not proof that columns are equivalent.
CONCEPTS: dict[str, tuple[str | None, str | None, list[str]]] = {
    "supplier_name": (
        "text",
        "org",
        [
            "supplier",
            "supplier name",
            "vendor",
            "vendor name",
            "payee",
            "payee name",
            "beneficiary",
            "beneficiary name",
            "creditor",
            "creditor name",
            "merchant",
            "merchant name",
            "paid to",
            "name of supplier",
            "suppliers name",
            "supplier name redacted",
            "apar name",  # Agresso finance exports: accounts payable/receivable name
        ],
    ),
    "customer_name": ("text", "org", ["customer", "customer name", "client", "client name", "debtor name"]),
    "company_name": (
        "text",
        "org",
        ["company", "company name", "registered name", "organisation name", "organization name"],
    ),
    "company_number": (
        "id",
        "org_id",
        [
            "company number",
            "company no",
            "registration no",
            "registration number",
            "company registration number",
            "company reg no",
            "crn",
            "company registration no",
            "reg no",
            "comp reg no",
            "companies house number",
        ],
    ),
    "publisher_name": (
        "text",
        None,
        [
            "body name",
            "body",
            "council",
            "council name",
            "authority",
            "authority name",
            "local authority",
            "organisation code",
        ],
    ),
    "payment_date": (
        "date",
        None,
        ["payment date", "date paid", "paid on", "paid date", "pay date", "date of payment", "actual payment date"],
    ),
    "transaction_date": ("date", None, ["transaction date", "date of transaction", "trans date"]),
    "invoice_date": ("date", None, ["invoice date", "date of invoice"]),
    "posting_date": ("date", None, ["posting date", "posted date", "date posted", "gl date"]),
    "date": ("date", None, ["date"]),
    "amount": (
        "number",
        None,
        [
            "amount",
            "value",
            "expenditure",
            "payment amount",
            "amount paid",
            "payment value",
            "transaction amount",
            "spend",
            "paid amount",
            "transaction value",
            "invoice amount",
        ],
    ),
    "net_amount": (
        "number",
        None,
        [
            "net amount",
            "net",
            "amount net",
            "net value",
            "amount excl vat",
            "amount excluding vat",
            "amount ex vat",
            "net of vat",
        ],
    ),
    "gross_amount": (
        "number",
        None,
        [
            "gross amount",
            "gross",
            "amount gross",
            "gross value",
            "amount incl vat",
            "amount including vat",
            "amount inc vat",
        ],
    ),
    "vat_amount": ("number", None, ["vat", "vat amount", "irrecoverable vat", "tax amount"]),
    "department": (
        "text",
        None,
        [
            "department",
            "directorate",
            "service area",
            "department name",
            "directorate name",
            "dept",
            "service",
            "service area name",
            "service label",
            "organisational unit",
        ],
    ),
    "expense_category": (
        "text",
        None,
        [
            "expense type",
            "expense category",
            "expenditure category",
            "expense area",
            "category",
            "spend category",
            "expenditure type",
            "purpose of expenditure",
            "purpose",
        ],
    ),
    "supplier_id": (
        None,
        None,
        [
            "supplier id",
            "supplier number",
            "supplier no",
            "supplier code",
            "vendor id",
            "vendor number",
            "vendor no",
            "vendor code",
            "creditor number",
            "creditor no",
            "creditor id",
        ],
    ),
    "transaction_ref": (
        "id",
        None,
        [
            "transaction number",
            "transaction no",
            "transaction ref",
            "transaction reference",
            "transaction id",
            "trans no",
            "payment reference",
            "payment ref",
        ],
    ),
    "invoice_ref": ("id", None, ["invoice number", "invoice no", "invoice ref", "invoice reference", "inv no"]),
    "description": ("text", None, ["description", "details", "narrative", "detail"]),
}
LOOKUP = {n: c for c, (_, _, names) in CONCEPTS.items() for n in names}
VAT_BASIS = [
    (re.compile(r"\b(amount|value|total)\b.*\b(net of|excl|excluding|ex|exc|less) vat$"), "net_amount"),
    (re.compile(r"\b(amount|value|total)\b.*\b(incl|including|inc) vat$"), "gross_amount"),
]
WRITTEN = {re.sub(r"\W+", "", n): n for n in LOOKUP if " " in n}  # vocabulary by letters alone
REFERENCE = re.compile(r"(^|_)(ref|reference)(_|$)")
NOISE = {"gbp", "usd", "eur", "£", "$", "€", "the"}


def phrase(header: str) -> str:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", header)
    s = re.sub(r"[^\w£$€]+|_", " ", s.lower(), flags=re.UNICODE).strip()
    words = [w for w in s.split() if w not in NOISE]
    return " ".join(words) or s


def slug(s: str, default: str = "column") -> str:
    s = re.sub(r"\W+", "_", phrase(s).replace(" ", "_"), flags=re.UNICODE).strip("_")[:60]
    if not s:
        return default
    return f"n_{s}" if s[0].isdigit() else s


def compatible(need: str | None, kind: str) -> bool:
    return (
        need is None
        or kind == "empty"
        or need == kind
        or (need == "id" and kind in ("text", "integer"))
        or (need == "number" and kind in ("integer", "decimal", "double"))
        or (need == "date" and kind in ("date", "timestamp"))
    )


def map_columns(
    names: list[str], kinds: list[str], decided: dict[str, str], family: str
) -> tuple[list[str], list[str], list[str]]:
    """Return (key, how, conflicts). User decisions win; then the vocabulary; then the cleaned header."""
    keys: list[str] = []
    how: list[str] = []
    conflicts: list[str] = []
    pays_someone = any(LOOKUP.get(phrase(n)) == "supplier_name" for n in names)
    no_amount = pays_someone and not any(LOOKUP.get(phrase(n)) in MONEY for n in names)
    for n, k in zip(names, kinds):
        p = phrase(n)
        choice = decided.get(f"{family}|{p}") or decided.get(f"*|{p}")
        known = LOOKUP.get(p) or next((c for rx, c in VAT_BASIS if rx.search(p)), None)
        if p in ("organisation name", "organization name") and pays_someone:
            known = "publisher_name"  # the supplier has its own column, so this is who is paying
        if not known and no_amount and p in ("total", "grand total", "total value") and compatible("number", k):
            known, no_amount = "amount", False  # the only money in a list of who was paid
        if not known and not choice:  # "suppllier id" is a misspelling, not a new column
            near = {c for c in CONCEPTS if one_letter_apart(slug(n), c) and compatible(CONCEPTS[c][0], k)}
            if len(near) == 1 and not near & {LOOKUP.get(phrase(x)) for x in names}:
                keys.append(near.pop())
                how.append("spelling")
                continue
        if choice:
            key, why = slug(choice), "decision"
        elif known and compatible(CONCEPTS[known][0], k):
            key, why = known, "vocabulary"
        else:
            key, why = slug(n), "header"
            if known:
                conflicts.append(f"'{n}' looks like {known} but holds {k} values")
        if key in keys:
            conflicts.append(f"'{n}' and '{names[keys.index(key)]}' both mean {key}")
            key, why = slug(n), "header"
            base, i = key, 2
            while key in keys:
                key, i = f"{base}_{i}", i + 1
        keys.append(key)
        how.append(why)
    return keys, how, conflicts


BROKEN = re.compile(r"(?<=[^\W\d_]{3}) (?!(?:of|to|in|no|id|by|on|at|or|is|a|vat|ref)\b)([a-z]{1,2})(?=$|[ /)])")


def mend(names: list[str], proper: dict[str, str]) -> list[str]:
    """Headings wrapped in a narrow PDF column break inside words: "TransactionN umber". Another file of the same
    kind, or the vocabulary, shows how they are written; failing that a stray letter or two rejoins its word."""
    out = []
    for n in names:
        use = proper.get(squeeze(n), n)
        out.append(use if use != n else BROKEN.sub(r"\1", n))
    return out


def squeeze(s: str) -> str:
    return re.sub(r"[\W_]+", "", s).lower()


def similarity(a: dict[str, str], b: dict[str, str]) -> tuple[float, list[str]]:
    """Weighted Jaccard over column keys; a shared name holding different types is not a match."""
    shared = [k for k in a if k in b and compatible(_family(a[k]), b[k])]
    w = lambda k: 1.5 if k in CONCEPTS else 1.0
    union = sum(w(k) for k in {*a, *b})
    return (sum(map(w, shared)) / union if union else 0.0), shared


MONEY = ("amount", "net_amount", "gross_amount")
CLASSIFIED = re.compile(r"(^|_)(department|directorate|expense|service|cost_cent(re|er)|account|subj\w*|purpose)(_|$)")
OTHER_RECORD = re.compile(
    r"(^|_)(due|quantity|qty|unit_price|contracts?|tender|quote|budget|forecast|outstanding|status|order_date)(_|$)"
)
OTHER_FILE = re.compile(
    r"\b(invoices?|orders?|contracts?|tenders?|quotes?|refunds?|budgets?|forecasts?|cards?|income)\b"
)


def record_kind(kinds: dict[str, str], places: list[str]) -> str | None:
    """What one row records, judged from the parts that make it up rather than from how many names agree. All of
    them are needed, and any sign of another kind of record (a contract, an order, an invoice list) rules it out."""
    money = any(k in kinds and compatible("number", kinds[k]) for k in MONEY)
    when = any(_family(t) == "date" or k.endswith("_date") for k, t in kinds.items()) or "period" in kinds
    if not ("supplier_name" in kinds and money and when and any(map(CLASSIFIED.search, kinds))):
        return None
    if any(map(OTHER_RECORD.search, kinds)) or any(OTHER_FILE.search(phrase(p)) for p in places):
        return None
    return "supplier_payments"


def one_letter_apart(a: str, b: str) -> bool:
    if a == b or min(len(a), len(b)) < 8 or abs(len(a) - len(b)) > 1 or re.search(r"\d", a + b):
        return False
    i = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
    return a[i + 1 :] == b[i + 1 :] or a[i:] == b[i + 1 :] or a[i + 1 :] == b[i:]


def _family(kind: str) -> str | None:
    if kind in ("integer", "decimal", "double"):
        return "number"
    if kind in ("date", "timestamp"):
        return "date"
    return None if kind in ("empty", "text") else kind


MONTHS = (
    "jan feb mar apr may jun jul aug sep sept oct nov dec january february march april june july august "
    "september october november december q1 q2 q3 q4 sheet table copy final"
).split()


def dataset_name(candidates: list[str], fallback: str) -> str:
    words: Counter = Counter()
    for c in candidates:
        w = [x for x in re.split(r"[^a-z]+", phrase(c).lower()) if len(x) > 1 and x not in MONTHS]
        if w:
            words["_".join(w[-3:])] += 1
    return words.most_common(1)[0][0] if words else fallback


ORG_SUFFIX = {
    "limited",
    "plc",
    "llp",
    "llc",
    "inc",
    "incorporated",
    "corp",
    "corporation",
    "gmbh",
    "lp",
    "cic",
    "co",
    "company",
    "sa",
    "bv",
    "ag",
}
# Case, punctuation and abbreviation differences only. Words are never dropped here.
ORG_NORM = """trim(regexp_replace(regexp_replace(regexp_replace(regexp_replace(regexp_replace(regexp_replace(
  replace(lower({x}), '&', ' and '), '[.''’`]', '', 'g'), '[^\\w]+', ' ', 'g'),
  '\\bltd\\b', 'limited', 'g'), '\\bpublic limited company\\b', 'plc', 'g'),
  '\\blimited liability partnership\\b', 'llp', 'g'), '\\s+', ' ', 'g'))"""


def org_core(norm: str) -> str:
    w = norm.split()
    while len(w) > 1 and w[-1] in ORG_SUFFIX:
        w.pop()
    return " ".join(w)
