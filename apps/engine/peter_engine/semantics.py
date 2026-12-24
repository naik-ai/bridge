"""What a column means, and which layouts describe the same kind of record."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from functools import cache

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
CURRENCY = {"gbp", "usd", "eur", "£", "$", "€"}
NOISE = CURRENCY | {"the"}


def phrase(header: str) -> str:
    # SchoolCode is two words, DfE and MoD are one
    s = re.sub(r"(?<!\b[A-Z][a-z](?=[A-Z]\b))(?<=[a-z0-9])(?=[A-Z])", " ", header)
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


# Words that mean something particular in a list of payments and nothing in particular elsewhere: the value of a
# measurement is not an amount of money, and a product's category is not a kind of expense.
VAGUE = {"value", "expenditure", "spend", "net", "gross", "net value", "gross value", "body", "council", "authority"}
VAGUE |= {"service", "category", "purpose"}
LEDGER = {"supplier_name", "supplier_id", "payment_date", "invoice_date", "posting_date", "transaction_date"}
LEDGER |= {"invoice_ref", "transaction_ref", "vat_amount", "net_amount", "gross_amount"}


def map_columns(
    names: list[str], kinds: list[str], decided: dict[str, str], family: str
) -> tuple[list[str], list[str], list[str]]:
    """Return (key, how, conflicts). User decisions win; then the vocabulary; then the cleaned header."""
    keys: list[str] = []
    how: list[str] = []
    conflicts: list[str] = []
    composed = _composed(names, kinds)
    pays_someone = "supplier_name" in composed.values() or any(LOOKUP.get(phrase(n)) == "supplier_name" for n in names)
    ledger = pays_someone or any(LOOKUP.get(phrase(n)) in LEDGER for n in names if phrase(n) not in VAGUE)
    for n, k in zip(names, kinds):
        p = phrase(n)
        choice = decided.get(f"{family}|{p}") or decided.get(f"*|{p}")
        known = LOOKUP.get(p) or next((c for rx, c in VAT_BASIS if rx.search(p)), None)
        if p in VAGUE and not ledger:
            known = None
        if p in ("organisation name", "organization name") and pays_someone:
            known = "publisher_name"  # the supplier has its own column, so this is who is paying
        known = known or composed.get(n)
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
        if key.endswith("_org_id"):
            key += "_in_file"  # the engine numbers organisations itself, also in files that it exported before
        if key in keys:
            conflicts.append(f"'{n}' and '{names[keys.index(key)]}' both mean {key}")
            key, why = slug(n), "header"
            base, i = key, 2
            while key in keys:
                key, i = f"{base}_{i}", i + 1
        keys.append(key)
        how.append(why)
    return keys, how, conflicts


PARTY = ("supplier", "vendor", "payee", "beneficiary", "creditor", "merchant")
PARTY_GLUE = {"name", "names", "of", "redacted", "full"}
SUMS = {"amount", "value", "total"}
SUM_GLUE = SUMS | set(
    "payment paid invoice invoiced actual transaction settlement spend expenditure line grand".split()
)


def _composed(names: list[str], kinds: list[str]) -> dict[str, str]:
    """Headings read by the words they are made of: "Supplier (Beneficiary) Name" is a supplier and "Invoiced Value",
    where it is the only sum of money in a list of who was paid, is the amount. A column is only taken when no other
    in the table has that meaning."""
    said = {LOOKUP.get(phrase(n)) for n in names}
    words = {n: phrase(n).split() for n in names}
    party = lambda w: any(w.removesuffix("s") == p or one_letter_apart(w, p) for p in PARTY)
    out: dict[str, str] = {}
    if "supplier_name" not in said:
        who = [
            n
            for n, k in zip(names, kinds)
            if k in ("text", "empty")
            and any(map(party, words[n]))
            and all(party(w) or w in PARTY_GLUE for w in words[n])
        ]
        if len(who) == 1:
            out[who[0]] = "supplier_name"
    if ("supplier_name" in said or out) and not said & set(MONEY):
        sums = [
            n
            for n, k in zip(names, kinds)
            if compatible("number", k)
            and k != "empty"
            and (SUMS & {*words[n]} and SUM_GLUE >= {*words[n]} or {*words[n]} <= CURRENCY)
        ]
        if len(sums) == 1:
            out[sums[0]] = "amount"
    return out


BROKEN = re.compile(r"(?<=[^\W\d_]{3}) (?!(?:of|to|in|no|id|by|on|at|or|is|a|vat|ref)\b)([a-z]{1,2})(?=$|[ /)])")


def mend(names: list[str], proper: dict[str, str]) -> list[str]:
    """Headings wrapped in a narrow PDF column break inside words: "TransactionN umber". Another file of the same
    kind, or the vocabulary, shows how they are written; failing that a stray letter or two rejoins its word."""
    out = []
    for n in names:
        s = squeeze(n)
        use = proper.get(s, n)
        if use == n and len(s) > 8:  # the first letter was printed in the column before
            whole = {v for k, v in proper.items() if k[1:] == s}
            use = whole.pop() if len(whole) == 1 else n
        out.append(use if use != n else BROKEN.sub(r"\1", n))
    return out


def squeeze(s: str) -> str:
    return re.sub(r"[\W_]+", "", s).lower()


ANYWHERE = frozenset(
    "age category class code count date day factor freq frequency gender group id index key label length level mean month "
    "n name no number numeric obs observation order percent period rate rank row sample sd sex score state status subject "
    "time total treatment trial type unit value values variable weight width year "
    "jan feb mar apr may jun jul aug sep sept oct nov dec january february march april june july august september october "
    "november december mon tue wed thu fri sat sun q1 q2 q3 q4 "
    "source_row source_column geometry geometry_type geometry_coordinates coordinates features crs crs_type crs_properties_name bbox long lat "
    "longitude latitude xcoord ycoord x_coord y_coord poly_id polyid point_id area perimeter shape_leng shape_area "
    "easting northing eastings northings x_coordinate y_coordinate grid_reference shape shape_length shape_le_1 shape_ar_1 "
    "objectid fid gid globalid created_date last_edited_date created_user last_edited_user version "
    "address address1 address2 address3 address4 address_1 address_2 address_3 address_4 town city county country "
    "postcode post_code ward district region telephone telephone_no phone email website url contact notes comments "
    "description total_number grand_total".split()
)


_MONTH = (
    "jan|feb|mar|apr|may|jun|jul|aug|sept?|oct|nov|dec|january|february|march|april|june|july|august|september|october"
    "|november|december"
)
PERIOD = re.compile(
    rf"_?(?:({_MONTH})(_?\d{{2}}|_?\d{{4}})?|\d{{4}}_({_MONTH})|[a-z]{{0,2}}_?(1[89]|20)\d\d(_(?:\d\d?|(?:19|20)\d\d)){{0,2}}"
    r"|q[1-4](_?\d{2,4})?|\d{4}_q[1-4])"
)


@cache
def dated(key: str) -> bool:
    """A column for one stretch of time, such as apr_2014 or n_2012_13. Next year's file has others in its place."""
    return bool(PERIOD.fullmatch(key) and re.search(r"\d\d", key))


# Columns that publishing rules put in front of any table: who published it, and when the copy was taken.
WRAPPER = frozenset(
    f"{who}_{what}" for who in ("organisation", "service_type", "publisher") for what in ("uri", "label", "code")
) | {"extract_date", "extracted_date", "access_date", "effective_date"}


COMPANY = re.compile(r"\b(ltd|limited|plc|llp|inc|gmbh|corp|pty)\b\.?", re.I)


@cache
def telling(key: str) -> bool:
    """Whether a heading says something about what is recorded. x, v3, year and a missing heading are in any table."""
    return key not in ANYWHERE | WRAPPER and not re.fullmatch(
        r"column_\d+|n_(19|20)\d\d(_\d+)?|[a-z]{1,2}_?\d*|[a-z]+_?\d+", key
    )


def similarity(a: dict[str, str], b: dict[str, str]) -> tuple[float, list[str]]:
    """Weighted Jaccard over column keys; a shared name holding different types is not a match, and one that any
    table could have counts for little."""
    shared = [k for k in a if k in b and compatible(_family(a[k]), b[k])]
    w = lambda k: 1.5 if k in CONCEPTS else 0 if dated(k) or k in WRAPPER else 1.0 if telling(k) else 0.3
    union = sum(w(k) for k in {*a, *b})
    return (sum(map(w, shared)) / union if union else 0.0), shared


def bare(keys: list[str]) -> dict[str, str]:
    """Headings without a first word that nearly all of them carry, such as p_ or properties_. {key: short key}"""
    first = Counter(k.split("_")[0] for k in keys if "_" in k)
    common = {w for w, n in first.items() if n >= 3 and n >= 0.6 * len(keys)}
    short = {k: k.partition("_")[2] if k.split("_")[0] in common else k for k in keys}
    return short if len(set(short.values())) == len(short) else {k: k for k in keys}


def _named_alike(a: str, b: str) -> int:
    """How sure two headings are one name: 3 the same letters, 2 a slip, a cut-off or an abbreviation, 1 one is a
    part of the other, 0 no sign of it."""
    x, y = squeeze(a), squeeze(b)
    if x == y:
        return 3
    if re.sub(r"\d", "", a) == re.sub(r"\d", "", b):
        return 0  # address_1 and address_2
    if one_letter_apart(x, y):
        return 2
    few, many = sorted((a.split("_"), b.split("_")), key=len)
    if len(few) == len(many) and all(
        p[:3] == q[:3] and (p.startswith(q) or q.startswith(p)) for p, q in zip(few, many)
    ):
        return 2  # dist_to_ke, odo and waiting_list_no
    if len(few) == 1 and len(many) > 2 and few[0] == "".join(w[:1] for w in many):
        return 2  # sra
    return 1 if set(few) <= set(many) and len(many) <= len(few) + 3 else 0


def align(a: dict[str, str], b: dict[str, str], alike: Callable[[str, str], bool]) -> list[tuple[str, str]]:
    """Which column of one layout is which of the other, one to one: by name, then, where names say nothing, by
    `alike`, which compares what two columns hold. Columns for a period and those publishers put on any table are
    left out."""
    use = [[k for k in x if k not in WRAPPER and not dated(k)] for x in (a, b)]
    na, nb = map(bare, use)
    left, right = map(list, use)
    pairs: list[tuple[str, str]] = []

    def take(x: str, y: str) -> None:
        pairs.append((x, y))
        left.remove(x)
        right.remove(y)

    money = {*MONEY, "vat_amount", "net", "gross", "vat", "tax"}

    def fits(x: str, y: str) -> bool:
        p, q = na[x], nb[y]
        if {p, q} <= money and p.removesuffix("_amount") != q.removesuffix("_amount"):
            return False  # with and without tax are different sums, however the headings read
        return compatible(_family(a[x]), b[y])

    for x in [x for x in left if x in right and fits(x, x)]:
        take(x, x)
    for sure in (3, 2, 1):
        found = [(x, y) for x in left for y in right if fits(x, y) and _named_alike(na[x], nb[y]) >= sure]
        one, two = Counter(x for x, _ in found), Counter(y for _, y in found)
        for x, y in found:
            if one[x] == two[y] == 1:  # with two candidates the name does not say which
                take(x, y)
    if len(pairs) < 0.3 * min(map(len, use)):
        return pairs  # what the columns hold can complete a match, not make one
    for x in list(left):
        same = [y for y in right if fits(x, y) and alike(x, y)]
        if len(same) == 1:
            take(x, same[0])
    return pairs


MONEY = ("amount", "net_amount", "gross_amount")
CLASSIFIED = re.compile(r"(^|_)(department|directorate|expense|service|cost_cent(re|er)|account|subj\w*|purpose)(_|$)")
OTHER_RECORD = re.compile(
    r"(^|_)(due|quantity|qty|unit_price|contracts?|tender|quote|budget|forecast|outstanding|status|order_date)(_|$)"
)
OTHER_FILE = re.compile(r"\b(orders?|contracts?|tenders?|quotes?|refunds?|budgets?|forecasts?|income)\b")
INVOICES = re.compile(r"\binvoices?\b")
CARD_FILE = re.compile(r"\b(cards?|p ?cards?)\b")
CARD = re.compile(r"(^|_)(mcc|cardholder\w*|card_holder\w*|card_number)(_|$)")
CARDISH = re.compile(r"(^|_)merchant_category(_|$)")  # some publishers sort all their spending by it


def record_kind(kinds: dict[str, str], places: list[str]) -> str | None:
    """What one row records, judged from the parts that make it up rather than from how many names agree. All of
    them are needed, and any sign of another kind of record (a contract, an order, an invoice list) rules it out."""
    money = any(k in kinds and compatible("number", kinds[k]) for k in MONEY)
    when = any(_family(t) == "date" or k.endswith("_date") for k, t in kinds.items()) or "period" in kinds
    sorted_by = any(rx.search(k) for rx in (CLASSIFIED, CARD, CARDISH) for k in kinds)
    if not ("supplier_name" in kinds and money and when and sorted_by):
        return None
    most = lambda rx: 2 * sum(bool(rx.search(phrase(p))) for p in places) > len(places)
    other = [k for k in kinds if OTHER_RECORD.search(k) and not (k == "contract" and "payment_date" in kinds)]
    if other or most(OTHER_FILE):
        return None
    all_spending = any(map(CLASSIFIED.search, kinds))
    if any(map(CARD.search, kinds)) or most(CARD_FILE) or (any(map(CARDISH.search, kinds)) and not all_spending):
        return "card_transactions"
    if most(INVOICES) and "payment_date" not in kinds:
        return None  # what was billed, which may not have been paid
    return "supplier_payments"


def one_letter_apart(a: str, b: str) -> bool:
    if a == b or min(len(a), len(b)) < 8 or abs(len(a) - len(b)) > 1 or re.search(r"\d", a + b):
        return False
    i = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
    return a[i + 1 :] == b[i + 1 :] or a[i:] == b[i + 1 :] or a[i + 1 :] == b[i:]


def slip(a: str, b: str) -> bool:
    """service_divison_label for service_division_label: all words the same but one long one, a letter out."""
    x, y = a.split("_"), b.split("_")
    differ = [(p, q) for p, q in zip(x, y) if p != q]
    return len(x) == len(y) > 1 and len(differ) == 1 and one_letter_apart(*differ[0])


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


PLAIN = set(
    "over from and the for all with new final data file copy sheet table report reports list published publish csv xls "
    "xlsx pdf monthly quarterly annual weekly ommitted omitted city council borough".split()
)


def dataset_name(candidates: list[str], fallback: str) -> str:
    words: Counter = Counter()
    for c in candidates:
        w = [x for x in re.split(r"[^a-z]+", phrase(c).lower()) if len(x) > 1 and x not in MONTHS]
        while w and w[0] in PLAIN:
            w.pop(0)
        w = [x for x in w if len(x) > 2 or x in ("hr", "it")]
        while w and w[-1] in PLAIN:
            w.pop()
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
