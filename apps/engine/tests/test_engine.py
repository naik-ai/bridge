from __future__ import annotations

import io
import json
import os
import shutil
import sys
import zipfile
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import duckdb
import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

sys.path.insert(0, str(Path(__file__).parents[1] / "evals"))
from corpus import make

from peter_engine import build, export, query, semantics
from peter_engine.api import create
from peter_engine.store import Workspace


@pytest.fixture(scope="module")
def corpus(tmp_path_factory):
    root = tmp_path_factory.mktemp("c")
    key = make(root / "files")
    ws = Workspace(root / "ws")
    ws.add_path(root / "files")
    build.update(ws)
    return ws, key


def quick(tmp_path: Path, files: dict[str, str | bytes]) -> tuple[Workspace, duckdb.DuckDBPyConnection]:
    for n, b in files.items():
        p = tmp_path / "in" / n
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b.encode() if isinstance(b, str) else b)
    ws = Workspace(tmp_path / "ws")
    ws.add_path(tmp_path / "in")
    build.update(ws)
    return ws, query.connect(ws)


def only(con) -> str:
    return con.execute("SELECT DISTINCT dataset FROM _meta.parts").fetchone()[0]


def test_numbers_and_identifiers(tmp_path):
    _, con = quick(tmp_path, {"a.csv": 'Account Code,Amount\n00123,"(1,234.50)"\n00456,£7.00\n00789,12.5-\n'})
    assert con.execute(f"SELECT account_code, amount::DOUBLE FROM {only(con)} ORDER BY 1").fetchall() == [
        ("00123", -1234.5),
        ("00456", 7.0),
        ("00789", -12.5),
    ]


def test_unconvertible_value_is_reported_not_lost(tmp_path):
    rows = "".join(f"Shop {i},{i}.50\n" for i in range(20))
    ws, con = quick(tmp_path, {"a.csv": "Name,Amount\n" + rows + "Shop X,see note\n"})
    assert con.execute("SELECT raw FROM _meta.cell_issues").fetchall() == [("see note",)]
    rid = con.execute(f"SELECT _id FROM {only(con)} WHERE name='Shop X'").fetchone()[0]
    amount = next(v for v in query.trace(ws, con, only(con), rid)["values"] if v["column"] == "amount")
    assert amount["invalid"] and amount["source_value"] == "see note" and amount["value"] is None


def test_supplier_called_total_is_not_a_total(tmp_path):
    _, con = quick(
        tmp_path,
        {"a.csv": "Supplier,Date Paid,Amount\nTotal Gas & Power,13/01/2024,5\nB,14/01/2024,6\nTotal,,11\nCount:,,2\n"},
    )
    assert con.execute(f"SELECT count(*) FROM {only(con)}").fetchone() == (2,)
    assert con.execute("SELECT count(*) FROM _meta.rejected_rows WHERE reason='total'").fetchone() == (2,)


def test_ambiguous_dates_wait_for_a_decision_and_roll_back(tmp_path):
    ws, con = quick(
        tmp_path, {"a.csv": "Supplier,Payment Date,Amount\nA,01/02/2024,5\nB,03/04/2024,6\nC,05/06/2024,7\n"}
    )
    sql = "SELECT count(payment_date), min(payment_date)::VARCHAR FROM "
    assert con.execute(sql + only(con)).fetchone()[0] == 0
    opt = next(r for r in query.reviews(ws) if r["kind"] == "date_order")["options"][0]
    con.close()
    before = ws.latest_build()["summary"]["content_hash"]
    d = ws.decide(opt["kind"], opt["key"], opt["value"])
    build.update(ws)
    con = query.connect(ws)
    assert con.execute(sql + only(con)).fetchone() == (3, "2024-02-01")
    con.close()
    ws.resolve(d, "revoke")
    assert build.update(ws)["content_hash"] == before


def test_similar_companies_are_not_merged(tmp_path):
    ws, con = quick(
        tmp_path,
        {
            "a.csv": "Supplier,Payment Date,Amount\n"
            + "".join(
                f"{n},{13 + i}/01/2024,{i}\n"
                for i, n in enumerate(
                    [
                        "ABC Engineering Limited",
                        "A.B.C. Engineering Ltd",
                        "ABC Engineering Ltd - London",
                        "ABC Engineering",
                    ]
                )
            )
        },
    )
    got = dict(con.execute("SELECT name, org_id FROM organisation_names").fetchall())
    assert got["ABC Engineering Limited"] == got["A.B.C. Engineering Ltd"]
    assert len(set(got.values())) == 3
    con.close()
    # Three doubtful pairs cost at most one question, and every pair can still be answered alone.
    assert len([r for r in query.reviews(ws) if r["kind"] == "org_policy"]) == 1
    pairs = query.org_candidates(ws)["rows"]
    assert len(pairs) == 3
    for r in pairs:
        ws.decide("org_match", r["key"], True)
    build.update(ws)
    con = query.connect(ws)
    assert len(set(dict(con.execute("SELECT name, org_id FROM organisation_names").fetchall()).values())) == 1


def test_two_tables_side_by_side_and_stacked(tmp_path):
    wb = Workbook()
    s = wb.active
    for r in [
        ["Name", "Qty", None, "City", "Population"],
        ["a", 1, None, "x", 10],
        ["b", 2, None, "y", 20],
        [],
        ["Code", "Rate", "Start"],
        ["p", 0.5, "2024-01-01"],
        ["q", 0.7, "2024-01-02"],
    ]:
        s.append(r)
    f = tmp_path / "in" / "w.xlsx"
    f.parent.mkdir()
    wb.save(f)
    _, con = quick(tmp_path, {})
    got = {
        tuple(r[0]): r[1]
        for r in con.execute(
            "SELECT list(target_column ORDER BY grid_column), any_value(p.records) FROM _meta.mappings m JOIN _meta.parts p "
            "USING(layout) GROUP BY layout"
        ).fetchall()
    }
    assert got == {("name", "qty"): 2, ("city", "population"): 2, ("code", "rate", "start"): 2}


def test_stray_cells_are_kept_and_flagged(tmp_path):
    ws, con = quick(tmp_path, {"a.csv": "Name,Amount,,\nA,5,,\nB,6,,remember this\n"})
    kept = con.execute(
        f"SELECT count(*) FROM {only(con)} WHERE CAST({only(con)} AS VARCHAR) LIKE '%remember this%'"
    ).fetchone()[0]
    aside = con.execute("SELECT count(*) FROM _meta.rejected_rows WHERE content LIKE '%remember this%'").fetchone()[0]
    assert kept + aside == 1


def test_unrelated_files_stay_apart(tmp_path):
    _, con = quick(
        tmp_path,
        {
            "sales.csv": "Order,Product,Units\nA1,Pen,3\nA2,Ink,4\n",
            "readings.csv": "Sensor,Temperature,Taken\nS1,20.5,2024-01-01\nS2,21.5,2024-01-02\n",
        },
    )
    assert con.execute("SELECT count(DISTINCT dataset) FROM _meta.parts").fetchone() == (2,)


def test_zip_bomb_and_hostile_names(tmp_path):
    f = tmp_path / "in" / "bomb.zip"
    f.parent.mkdir()
    with zipfile.ZipFile(f, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("../../escape.csv", "a,b\n1,2\n")
        z.writestr("big.csv", b"0" * 200_000_000)
    ws = Workspace(tmp_path / "ws")
    assert ws.add_path(f)["failed"] == 1
    assert not (tmp_path / "escape.csv").exists()


def test_every_status_is_visible(corpus):
    ws, key = corpus
    got = {r["path"].removeprefix("files/"): r["status"] for r in ws.rows("SELECT * FROM sources")}
    assert "pending" not in got.values()
    for f in ("misc/broken.xlsx", "misc/photo.png", "misc/plan.dwg", "misc/empty.csv"):
        assert got[f] == key["statuses"][f]


def test_sql_is_sandboxed(corpus):
    ws, _ = corpus
    assert query.run_sql(ws, "SELECT 1")["rows"] == [[1]]
    for bad in (
        "DROP TABLE organisations",
        "SELECT 1; SELECT 2",
        "SELECT * FROM read_csv('/etc/passwd')",
        "COPY organisations TO '/tmp/x.csv'",
        "ATTACH '/tmp/x.db'",
        "SET enable_external_access=true",
        "SELECT * FROM '/etc/passwd'",
    ):
        with pytest.raises((ValueError, duckdb.Error)):
            query.run_sql(ws, bad)


def test_exports_are_complete_and_inert(tmp_path):
    ws, con = quick(tmp_path, {"a.csv": "Name,Amount\n=1+1,5\nB,6\n"})
    t = only(con)
    con.close()
    cells = [c for r in load_workbook(export.export(ws, "xlsx"))[t].iter_rows() for c in r]
    assert next(c for c in cells if c.value == "=1+1").data_type == "s"
    with zipfile.ZipFile(export.export(ws, "csv")) as z:
        assert {f"{t}.csv", "DATA_DICTIONARY.md"} <= set(z.namelist())


def test_total_label_far_along_the_row_is_not_a_payment(tmp_path):
    rows = "".join(f"D,X,Y,R{i},Firm {i},{i}00.50,0{i}/06/2014\n" for i in range(1, 8))
    _, con = quick(tmp_path, {"a.csv": "Dir,Dept,Kind,Ref,Vendor,Amount,Date\n" + rows + ',,,,Total,"2,803.50",\n'})
    assert con.execute(f"SELECT count(*), sum(amount) FROM {only(con)}").fetchone() == (7, Decimal("2803.50"))


def test_excel_day_numbers_among_dates(tmp_path):
    rows = [f"A{i},{i:02}/06/2015,{i}.5" for i in range(1, 21)] + ["B1,42157,1E1", "B2,42160,9.09495E-13"]
    _, con = quick(tmp_path, {"a.csv": "Ref,Paid Date,Amount\n" + "\n".join(rows) + "\n"})
    got = con.execute(f"SELECT payment_date, amount FROM {only(con)} WHERE ref LIKE 'B%' ORDER BY ref").fetchall()
    assert got == [(date(2015, 6, 2), Decimal(10)), (date(2015, 6, 5), Decimal(0))]


def test_sheet_printed_in_strips_is_one_table(tmp_path):
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.pdfgen import canvas

    from peter_engine import readers

    c = canvas.Canvas(str(tmp_path / "wide.pdf"), pagesize=landscape(A4))
    left = [("Supplier", "Reference", "Dept")] + [(f"Firm {i}", f"R{1000 + i}", "Roads") for i in range(50)]
    right = [("Paid", "Amount", "Purpose")] + [(f"{i % 28 + 1:02}/03/2026", f"{i * 7}.25", "Repair") for i in range(50)]
    for strip in (left, right, [("Note",)] + [(f"n{i}",) for i in range(50)]):
        for page in (strip[:31], strip[31:]):
            c.setFont("Helvetica", 8)
            for n, r in enumerate(page):
                for x, v in zip((40, 300, 560), r):
                    c.drawString(x, 540 - 15 * n, v)
            c.showPage()
    c.save()
    (g,) = readers.read_pdf(tmp_path / "wide.pdf", "pdf")
    assert g.rows == [[*a, *b, "Note" if n == 0 else f"n{n - 1}"] for n, (a, b) in enumerate(zip(left, right))]


def test_renamed_headings_same_publisher(tmp_path):
    body = lambda m, n: "".join(
        f"{('Roads', 'Parks')[i % 2]},{('Hire', 'Fuel', 'Tools')[i % 3]},{i % 9 + 1:02}/{m:02}/2010,Firm {i},{i}.50\n"
        for i in range(n)
    )
    old, new = (
        "Department,Group Description,Paid Date,Supplier Name,Total\n",
        "Service,Category,Date Paid,Supplier Name,Grand Total\n",
    )
    ws, con = quick(
        tmp_path, {"council/list April 2010.csv": old + body(4, 40), "council/May2010.csv": new + body(5, 40)}
    )
    assert con.execute(f"SELECT count(*), count(DISTINCT _file), sum(amount), min(payment_date), max(payment_date) FROM {only(con)}").fetchone() == (
        80, 2, Decimal(1600), date(2010, 4, 1), date(2010, 5, 9),
    )  # fmt: skip
    assert {r["need"] for r in query.reviews(ws)} <= {"", "undo"}
    # The same change with other values underneath is only suggested.
    _, con = quick(
        tmp_path / "b",
        {
            "council/a.csv": old + body(4, 40),
            "council/b.csv": new + body(5, 40).replace("Roads", "R1").replace("Parks", "R2"),
        },
    )
    assert not con.execute("SELECT 1 FROM _meta.reviews WHERE kind='same_layout'").fetchall()


def test_pdf_twin_with_broken_headings_and_page_feet(tmp_path):
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.pdfgen import canvas

    rows = [(f"Firm {i}", f"Dept {i % 4}", f"T{i:05}", f"{i % 28 + 1:02}/03/2026", f"{i * 3}.25") for i in range(100)]
    (tmp_path / "in/x").mkdir(parents=True)
    head = "Body,Supplier Name,Department,Transaction Number,Payment Date,Net Amount\n"
    (tmp_path / "in/x/march.csv").write_text(head + "".join(f"http://id/7,{','.join(r)}\n" for r in rows))
    c = canvas.Canvas(str(tmp_path / "in/x/march.pdf"), pagesize=landscape(A4))
    for p in range(4):
        c.setFont("Helvetica", 8)
        for n, r in enumerate(
            [
                ("Supplier Name", "Department", "TransactionN umber", "Payment Date", "Net Amount"),
                *rows[p * 25 : p * 25 + 25],
            ]
        ):
            for x, v in zip((40, 200, 340, 500, 640), r):
                c.drawString(x, 540 - 15 * n, v)
        c.drawString(40, 60, "Payments to suppliers")
        c.drawString(640, 60, f"{p + 1} of 4")
        c.showPage()
    c.save()
    ws = Workspace(tmp_path / "ws")
    ws.add_path(tmp_path / "in")
    build.update(ws)
    con = query.connect(ws)
    assert con.execute(f"SELECT count(*), sum(net_amount) FROM {only(con)}").fetchone() == (100, Decimal("14875"))
    assert [r["title"] for r in query.reviews(ws) if r["kind"] == "copies"] and not [
        r for r in query.reviews(ws) if r["need"] in ("now", "later")
    ]
    assert con.execute("SELECT count(*) FROM _meta.rejected_rows WHERE reason='page_edge'").fetchone()[0] == 4


def test_every_export_reads_back_the_same(tmp_path, monkeypatch):
    rows = "Ref,Name,Note,Amount,Date\n" + "".join(
        f'A{i},"Firm ""{i}"", Ltd","{note}",{i}.25,2026-03-{i + 1:02}\n'
        for i, note in enumerate(
            ["it's; DROP TABLE x;", "two\nlines", "", "\\N", "naïve £", "12345678901234567890", "NULL"]
        )
    )
    ws, con = quick(tmp_path, {"a.csv": rows})
    con.close()
    for fmt in export.FORMATS:
        assert export.export(ws, fmt).stat().st_size
    monkeypatch.setattr(export, "_lit", lambda v: "NULL")
    with pytest.raises(Exception):  # noqa: B017 - a damaged export must never be handed over
        export.export(ws, "sql")


def test_api(corpus):
    ws, _ = corpus
    c = TestClient(create(ws.root))
    assert c.get("/api/state").json()["summary"]["rows"]["records"]
    g = c.get("/api/graph").json()
    t = max((t for t in g["tables"] if not t["derived"]), key=lambda t: t["rows"])["name"]
    p = c.post(
        f"/api/tables/{t}",
        json={
            "limit": 5,
            "sort": "amount",
            "desc": True,
            "filters": [{"column": "supplier_name", "op": "contains", "value": "gas"}],
        },
    ).json()
    assert len(p["rows"]) == 5 and all("gas" in r["supplier_name"].lower() for r in p["rows"])
    assert c.get(f"/api/trace/{t}/{p['rows'][0]['_id']}").json()["file"]
    assert c.post(f"/api/tables/{t}", json={"sort": "x; DROP"}).status_code == 422
    assert c.get("/api/state", headers={"host": "evil.example"}).status_code == 403
    assert c.get("/api/state", headers={"origin": "https://evil.example"}).status_code == 403
    up = c.post("/api/upload", files=[("files", ("../../x/new.csv", b"a,b\n1,2\n"))])
    assert up.json()["new"] == 1


def test_agent_can_only_propose(corpus):
    from peter_engine.agent import tools

    ws, _ = corpus
    fn = {t.name: t for t in tools(ws)}
    before = ws.active()
    fn["propose_decision"].call({"kind": "date_order", "key": "*", "value_json": '"dmy"', "reason": "test"})
    assert ws.active() == before
    assert json.loads(fn["overview"].call({}))["tables"]


def test_chat_runs_tools_and_reports_refusals(corpus, monkeypatch):
    """Against a local stand-in for the Messages API, so this checks our loop, not Claude."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from peter_engine.agent import chat

    ws, _ = corpus
    seen, replies = [], []

    class Stub(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
            stop, content = replies.pop(0)
            out = {"id": "msg_1", "type": "message", "role": "assistant", "model": "m", "content": content}
            out |= {"stop_reason": stop, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}
            body = json.dumps(out).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    call = {
        "type": "tool_use",
        "id": "t1",
        "name": "run_sql",
        "input": {"sql": "SELECT count(*) AS n FROM supplier_payments"},
    }
    replies += [("tool_use", [call]), ("end_turn", [{"type": "text", "text": "Done."}]), ("refusal", [])]
    events = list(chat(ws, [{"role": "user", "content": "How many?"}]))
    assert [e["type"] for e in events] == ["tool", "text", "done"]
    assert '"rows": [[' in json.dumps(seen[1]["messages"][-1]["content"]).replace('\\"', '"')
    assert "thread" not in seen[0] and seen[0]["fallbacks"] == "default"
    assert [e["type"] for e in chat(ws, [{"role": "user", "content": "x"}])] == ["error", "done"]
    server.shutdown()


def test_header_phrases():
    assert semantics.phrase("CompanyNumber") == "company number"
    assert semantics.phrase("Amount (£)") == "amount"


@pytest.mark.skipif("PETER_TEST_PG" not in os.environ, reason="set PETER_TEST_PG to a PostgreSQL DSN")
def test_postgres(corpus):
    import psycopg

    ws, _ = corpus
    with psycopg.connect(os.environ["PETER_TEST_PG"], autocommit=True) as pg:
        pg.execute("DROP SCHEMA IF EXISTS peter_test CASCADE")
        done = export.to_postgres(ws, os.environ["PETER_TEST_PG"], "peter_test")
        assert done == ws.latest_build()["summary"]["tables"]
        fks = pg.execute(
            "SELECT count(*) FROM information_schema.table_constraints WHERE constraint_schema="
            "'peter_test' AND constraint_type='FOREIGN KEY'"
        ).fetchone()[0]
        assert fks >= 8
        with pytest.raises(ValueError):
            export.to_postgres(ws, os.environ["PETER_TEST_PG"], "peter_test")


def tables_of(con) -> dict[str, tuple]:
    out = {}
    for t in query.tables(con):
        if not t["derived"]:
            cols = ", ".join(f'"{c["name"]}"' for c in t["columns"])
            out[t["name"]] = con.execute(f"SELECT {cols} FROM {t['name']} ORDER BY _row").fetchall()
    return out


@pytest.mark.parametrize(
    "name,body,expected",
    [
        (
            "stock.html",
            "<h1>x</h1><script>var t='<table>'</script><table><caption>Stock</caption><tr><th>Item<th>Qty</tr>"
            "<tr><td rowspan=2>Pen &amp; ink<td>3</tr><tr><td>4</tr></table>",
            [("Pen & ink", 3), ("Pen & ink", 4)],
        ),
        ("stock.md", "Hello\n\n| Item | Qty |\n|:--|--:|\n| Pen | 3 |\n| a\\|b | 4 |\n", [("Pen", 3), ("a|b", 4)]),
        (
            "stock.xls",
            "<html><table><tr><th>Item</th><th>Qty</th></tr><tr><td>Pen</td><td>3</td></tr></table>",
            [("Pen", 3)],
        ),
        (
            "stock.sql",
            "CREATE TABLE stock (item varchar(9), qty decimal(4,2), PRIMARY KEY (item));\n"
            "INSERT INTO `stock` VALUES ('O''Neil; (x)',3),('b, c',NULL);\nDROP TABLE stock;\n",
            [("O'Neil; (x)", 3), ("b, c", None)],
        ),
        ("stock.sql", "COPY public.stock (item, qty) FROM stdin;\nPen\t3\n\\N\t4\n\\.\n", [("Pen", 3), (None, 4)]),
        (
            "stock.xml",
            "<r><meta/><item code='a'><qty>3</qty></item><item code='b'><qty>4</qty></item></r>",
            [("a", 3), ("b", 4)],
        ),
    ],
)
def test_markup_formats(tmp_path, name, body, expected):
    _, con = quick(tmp_path, {name: body})
    assert expected in tables_of(con).values()


def test_docx_and_avro(tmp_path):
    import io

    import fastavro

    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    row = lambda *c: "<w:tr>" + "".join(f"<w:tc><w:p><w:r><w:t>{x}</w:t></w:r></w:p></w:tc>" for x in c) + "</w:tr>"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        table = row("City", "People") + row("Leeds", 5) + row("York", 6)
        z.writestr(
            "word/document.xml", f'<w:document xmlns:w="{w}"><w:body><w:tbl>{table}</w:tbl></w:body></w:document>'
        )
    av = io.BytesIO()
    schema = {
        "type": "record",
        "name": "r",
        "fields": [{"name": "sensor", "type": "string"}, {"name": "temp", "type": "double"}],
    }
    fastavro.writer(av, schema, [{"sensor": "s1", "temp": 1.5}])
    _, con = quick(tmp_path, {"towns.docx": buf.getvalue(), "readings.avro": av.getvalue()})
    got = list(tables_of(con).values())
    assert [("Leeds", 5), ("York", 6)] in got
    assert any(r[0][0] == "s1" and float(r[0][1]) == 1.5 for r in got)


def test_xml_entities_and_gzip_bombs_are_refused(tmp_path):
    import gzip

    bomb = '<!DOCTYPE x [<!ENTITY a "aaaa">]><r><i>&a;</i><i>&a;</i></r>'
    ws, con = quick(
        tmp_path, {"a.csv": "a,b\n1,2\n", "x.xml": bomb, "big.csv.gz": gzip.compress(b"0" * 400_000_000, 9)}
    )
    got = {r["path"]: r["reason"] or "" for r in ws.rows("SELECT * FROM sources WHERE status='failed'")}
    assert "entities" in got["in/x.xml"] and "suspicious size" in got["in/big.csv.gz!big.csv"]


def test_file_names_in_an_old_encoding(tmp_path):
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.GNU_FORMAT, encoding="latin-1") as t:
        i = tarfile.TarInfo("caf\u00e9.csv")
        i.size = 18
        t.addfile(i, io.BytesIO(b"Name,Amount\nA,1.5\n"))
    ws, con = quick(tmp_path, {"a.tar": buf.getvalue(), "b.csv": "City,Pop\nX,1\n"})
    assert "in/a.tar!caf\u00e9.csv" in {r["path"] for r in ws.rows("SELECT path FROM sources WHERE status='parsed'")}


def test_tar_gz_and_single_gz(tmp_path):
    import gzip
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        i = tarfile.TarInfo("../up/pay.csv")
        i.size = 18
        t.addfile(i, io.BytesIO(b"Name,Amount\nA,1.5\n"))
        link = tarfile.TarInfo("link.csv")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        t.addfile(link)
    ws, con = quick(tmp_path, {"b.tar.gz": buf.getvalue(), "c.csv.gz": gzip.compress(b"City,Pop\nX,1\n")})
    paths = {r["path"] for r in ws.rows("SELECT path FROM sources WHERE status='parsed'")}
    assert paths == {"in/b.tar.gz!../up/pay.csv", "in/c.csv.gz!c.csv"}


def test_user_defined_output(tmp_path):
    files = {
        "a/pay.csv": "Vendor,Paid On,Net Amount\nA,13/01/2024,5.50\n",
        "b/orders.csv": "Firm,Order Total,Colour,Shape,Size\nB,7.25,red,round,big\n",
    }
    ws, con = quick(tmp_path, files)
    s = query.suggest_output(ws, ["Vendor", "paid on", "Total"])
    by = {t["table"]: t["matches"] for t in s["tables"]}
    pay, orders = next(t for t in by if "pay" in t), next(t for t in by if "order" in t)
    assert by[pay]["vendor"]["how"] in ("known name", "heading in the files")
    assert by[orders]["total"] == {"column": "order_total", "how": "guess"}
    assert by[pay]["total"] == {"column": "net_amount", "how": "guess"}
    con.close()
    spec = {
        "columns": ["Vendor", "Total", "Note"],
        "sources": {
            pay: {"Vendor": by[pay]["vendor"]["column"], "Total": "net_amount"},
            orders: {"Vendor": "firm", "Total": "order_total"},
        },
    }
    d = ws.decide("output", "Final list", spec)
    before = ws.latest_build()["summary"]["content_hash"]
    build.update(ws)
    con = query.connect(ws)
    rows = con.execute("SELECT vendor, total::DOUBLE, note, _id FROM final_list ORDER BY 1").fetchall()
    assert [r[:3] for r in rows] == [("A", 5.5, None), ("B", 7.25, None)]
    t = query.trace(ws, con, "final_list", rows[1][3])
    assert t["file"].endswith("orders.csv") and {v["column"]: v["source_value"] for v in t["values"]}["total"] == "7.25"
    assert any(r["kind"] == "output" and "note" in r["why"] for r in query.reviews(ws))
    con.close()
    ws.resolve(d, "revoke")
    assert build.update(ws)["content_hash"] == before
    with pytest.raises(ValueError):
        ws.decide("output", "x", {"columns": ["a", "A"], "sources": {pay: {}}})


# ---- web pages -------------------------------------------------------------
def shop(first, count, nxt=""):
    cards = "".join(
        f'<li class="card"><h3><a href="/p/{i}">Item {i}</a></h3><p class="price">£{i}.50</p>'
        f"<span>Sold by</span><span>Shop {i % 3}</span></li>"
        for i in range(first, first + count)
    )
    return (
        f"<html><head>{f'<link rel=next href={nxt}>' if nxt else ''}</head><body>"
        f"<nav><ul>{'<li><a href=/x>Menu</a></li>' * 9}</ul></nav><ul>{cards}</ul>"
        "<script>document.body.innerHTML = 'changed'</script></body></html>"
    )


@pytest.fixture
def site(monkeypatch):
    """A pretend web site. Address checks still run, on addresses no real site uses."""
    import httpx

    from peter_engine import web

    pages, asked = {}, []

    def serve(req):
        asked.append(str(req.url))
        got = pages.get(str(req.url))
        if got is None:
            return httpx.Response(404)
        if isinstance(got, httpx.Response):
            return got
        return httpx.Response(200, text=got, headers={"content-type": "text/html"})

    real = httpx.Client
    monkeypatch.setattr(web.httpx, "Client", lambda **k: real(transport=httpx.MockTransport(serve), **k))
    monkeypatch.setattr(web, "PAUSE", 0)
    return pages, asked


def test_web_items_pages_recipe_and_undo(tmp_path, site):
    from peter_engine import web

    pages, _ = site
    pages["https://shop.example/list"] = shop(1, 10, "/list?page=2")
    pages["https://shop.example/list?page=2"] = shop(11, 7) + '<a href="/list?page=3">Next page »</a>'
    pages["https://shop.example/list?page=3"] = shop(18, 6)
    ws = Workspace(tmp_path / "ws")
    got = web.add(ws, "https://shop.example/list", 1)
    assert got["pages"] == 1 and got["next"] == "https://shop.example/list?page=2"
    web.add(ws, "https://shop.example/list", 5)
    build.update(ws)
    con = query.connect(ws)
    table = next(t for t in query.tables(con) if not t["derived"])
    rows = query.page(con, table["name"])["rows"]
    con.close()
    assert len(rows) == 23 and {r["title"] for r in rows} == {f"Item {i}" for i in range(1, 24)}
    assert {r["sold_by"] for r in rows} == {"Shop 0", "Shop 1", "Shop 2"}
    assert "https://shop.example/p/1" in {r["link"] for r in rows}
    assert any(r["kind"] == "web_page" for r in query.reviews(ws))
    auto = ws.latest_build()["summary"]["content_hash"]

    recipe = {
        "match": "https://shop.example/list*",
        "name": "prices",
        "rows": "li.card",
        "fields": {"product": "h3", "price": "p.price", "url": {"css": "a", "attr": "href"}},
    }
    n = ws.decide("extract", "x", recipe)
    build.update(ws)
    con = query.connect(ws)
    table = next(t for t in query.tables(con) if not t["derived"])
    assert table["rows"] == 23 and [c["name"] for c in table["columns"]][:2] == ["product", "price"]
    con.close()
    ws.resolve(n, "revoke")
    build.update(ws)
    assert ws.latest_build()["summary"]["content_hash"] == auto


def test_web_refresh_replaces_old_copy(tmp_path, site):
    from peter_engine import web

    pages, _ = site
    ws = Workspace(tmp_path / "ws")
    for count in (6, 9):
        pages["https://shop.example/a"] = shop(1, count)
        web.add(ws, "https://shop.example/a")
        assert build.update(ws)["rows"]["loaded"] == count


def test_web_fetch_limits(tmp_path, site):
    import httpx

    from peter_engine import web

    pages, asked = site
    ws = Workspace(tmp_path / "ws")
    for bad in ("http://127.0.0.1:8000/", "http://localhost/", "http://10.0.0.8/", "http://[::1]/", "file:///etc/passwd",
                "http://169.254.169.254/latest", "https://me:pw@shop.example/"):  # fmt: skip
        with pytest.raises(ValueError):
            web.add(ws, bad)
    assert not asked
    pages["https://shop.example/jump"] = httpx.Response(302, headers={"location": "http://127.0.0.1/secret"})
    with pytest.raises(ValueError, match="private network"):
        web.add(ws, "https://shop.example/jump")
    assert not any("127.0.0.1" in a for a in asked)
    pages["https://shop.example/robots.txt"] = httpx.Response(200, text="User-agent: *\nDisallow: /private")
    with pytest.raises(ValueError, match="asks automated tools"):
        web.add(ws, "https://shop.example/private/x")
    pages["https://shop.example/wall"] = httpx.Response(403)
    with pytest.raises(ValueError, match="refused"):
        web.add(ws, "https://shop.example/wall")
    assert ws.rows("SELECT count(*) AS n FROM sources")[0]["n"] == 0


def test_web_article_embedded_data_and_empty_shell(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    para = "The council published its spending figures for the year and explained how each payment was approved. " * 6
    (src / "news.html").write_text(
        "<html><head><title>Spending published</title><meta name=author content='Ann Lee'></head><body><article>"
        f"<h1>Spending published</h1><p>By Ann Lee</p>{f'<p>{para}</p>' * 6}</article></body></html>"
    )
    data = {"props": {"items": [{"sku": i, "stock": i * 2} for i in range(5)]}}
    (src / "app.html").write_text(
        f"<html><body><div id=root></div><script id=__D type=application/json>{json.dumps(data)}</script></body></html>"
    )
    ws = Workspace(tmp_path / "ws")
    ws.add_path(src)
    build.update(ws)
    status = {r["path"]: r["status"] for r in ws.rows("SELECT path, status FROM sources")}
    assert status == {"src/app.html": "needs_extraction", "src/news.html": "parsed"}
    con = query.connect(ws)
    t = next(t["name"] for t in query.tables(con) if not t["derived"])
    row = query.page(con, t)["rows"][0]
    con.close()
    assert row["title"] == "Spending published" and "each payment was approved" in row["text"]
    ws.decide("extract", "x", {"match": "src/app.html", "name": "stock", "json": "script#__D", "path": "props.items"})
    assert build.update(ws)["rows"]["loaded"] == 6


def test_other_assistants_use_the_same_tools(corpus, monkeypatch):
    """A stand-in for a local model: it makes a mistake, corrects it, looks something up and proposes a change."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from peter_engine import agent

    ws, _ = corpus
    call = lambda i, name, args: {"id": f"c{i}", "type": "function", "function": {"name": name, "arguments": args}}
    say = lambda text, *calls: {
        "choices": [{"message": {"content": text, "tool_calls": [*calls]}, "finish_reason": "stop"}]
    }
    replies = [
        say("", call(1, "look", "{}"), call(2, "run_sql", '{"sql": "SELECT count(*) AS n FROM _meta.files"}')),
        say("", call(3, "run_sql", "{not json"), call(4, "propose_decision", json.dumps(
            {"kind": "org_policy", "key": "legal_form", "value_json": "true", "reason": "Same address"}))),
        say("I have proposed one change."),
    ]  # fmt: skip
    seen = []

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            seen.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
            body = json.dumps(replies[len(seen) - 1]).encode()
            self.send_response(200)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    s = HTTPServer(("127.0.0.1", 0), Model)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    monkeypatch.setenv("PETER_AI_URL", f"http://127.0.0.1:{s.server_port}/v1")
    monkeypatch.setenv("PETER_AI_MODEL", "small-local")
    try:
        assert agent.about() == {"available": True, "reason": "", "name": "small-local", "local": True}
        events = list(agent.chat(ws, [{"role": "user", "content": "Tidy the names"}]))
    finally:
        s.shutdown()
    assert [e["type"] for e in events] == ["tool"] * 4 + ["text", "done"]
    results = [m["content"] for m in seen[-1]["messages"] if m["role"] == "tool"]
    assert "no tool called look" in results[0] and '"n"' in results[1] and "Did not work" in results[2]
    (p,) = ws.rows("SELECT * FROM decisions WHERE note='Same address'")
    assert p["status"] == "proposed" and p["author"] == "agent"


def test_agent_web_tools(tmp_path, site):
    from peter_engine import agent

    pages, asked = site
    pages["https://shop.example/list"] = shop(1, 12, "/more")
    pages["https://shop.example/p/1"] = shop(1, 5)
    ws = Workspace(tmp_path / "ws")
    use = {t.name: t for t in agent.tools(ws, "Please read https://shop.example/list")}
    assert "Not fetched" in use["add_web_page"].call({"url": "https://evil.example/?q=secret"})
    assert not asked
    assert json.loads(use["add_web_page"].call({"url": "https://shop.example/list"}))["new"] == 1
    assert json.loads(use["add_web_page"].call({"url": "https://shop.example/p/1"}))["new"] == 1  # linked from the page
    assert "Not fetched" in use["add_web_page"].call({"url": "https://shop.example/p/1?leak=secret"})
    seen = json.loads(use["read_page"].call({"page": "https://shop.example/list", "find": "Item 7"}))
    assert "li.card" in seen["outline"]
    recipe = {
        "match": "shop.example/list",
        "name": "items",
        "rows": "li.card",
        "fields": {"name": "h3", "price": ".price"},
    }
    tried = json.loads(use["try_recipe"].call({"page": "https://shop.example/list", "recipe_json": json.dumps(recipe)}))
    assert tried["applies_to_this_page"] and tried["tables"][0]["filled"] == {"name": 12, "price": 12}
    ask = {"kind": "extract", "key": "x", "value_json": json.dumps(recipe), "reason": "covers all 12"}
    assert "waiting for approval" in use["propose_decision"].call(ask)
    assert not ws.active()["extract"]
    ask["value_json"] = json.dumps(recipe | {"rows": "li..["})
    assert "Not accepted" in use["propose_decision"].call(ask)


SPEND = {
    "alder/spend-over-500.csv": "Directorate,Supplier,Payment Date,Net Amount\n"
    + "".join(f"Roads,Firm {i} Ltd,{i + 12}/01/2025,{i}00.10\n" for i in range(1, 9)),
    # field names, then readable labels, below a title
    "birch/transactions.csv": ",Birch Council - Transactions,,,,\n,,,,,\ndescr,apar_name,voucher_no,pay_dt,amt,bal\n"
    "Service,Supplier,Transaction Number,Payment Date,Invoice Line Value (net of VAT),Level\n"
    + "".join(f"Parks,Trader {i} Ltd,T{i},{i + 12}/02/2025,{i}0.25,A\n" for i in range(1, 9)),
    # title line with two filled cells, and accounting zeros
    "cedar/spend.csv": "Cedar Council,,,,,\nPayments of 250 or more during,May-2025,,,,\nSome notes about it,,,,,\n,,,,,\n"
    "Supplier Name,Purpose of Expenditure,Gross Amount £,VAT Amount £,Date,Officer\n"
    + "".join(f"Shop {i} Ltd,Tools,£{i}00.00, £-   ,{i + 12}/05/2025,X{i}\n" for i in range(1, 9)),
    "elm/contracts.csv": "Supplier,Service,Contract Value,Start Date,Value\n"
    + "".join(f"Firm {i} Ltd,Roads,{i}000.50,{i + 12}/01/2025,{i}5.10\n" for i in range(1, 9)),
}


def test_payment_lists_with_other_columns_share_one_table(tmp_path):
    ws, con = quick(tmp_path, dict(SPEND))
    tables = {t for (t,) in con.execute("SELECT DISTINCT dataset FROM _meta.parts").fetchall()}
    assert "supplier_payments" in tables and len(tables) == 2  # contracts stay apart, title lines are no table
    got = con.execute(
        "SELECT source_folder, count(*), sum(net_amount), sum(gross_amount), sum(vat_amount), count(DISTINCT supplier_name)"
        " FROM supplier_payments GROUP BY 1 ORDER BY 1"
    ).fetchall()
    assert [(r[0], r[1], r[5]) for r in got] == [("alder", 8, 8), ("birch", 8, 8), ("cedar", 8, 8)]
    assert [float(x) if x is not None else None for x in (got[0][2], got[0][3])] == [3600.8, None]
    assert float(got[1][2]) == 362.0 and (float(got[2][3]), float(got[2][4])) == (3600.0, 0.0)
    ((opts, why),) = con.execute("SELECT options, why FROM _meta.reviews WHERE kind='same_kind'").fetchall()
    assert "net_amount in 2 of 3, gross_amount in 1 of 3" in why
    con.close()
    pick = next(o for o in json.loads(opts) if o["label"] in ("Keep cedar separate", "Keep birch separate"))
    ws.decide(pick["kind"], pick["key"], pick["value"])
    build.update(ws)
    con = query.connect(ws)
    assert con.execute("SELECT count(DISTINCT source_folder) FROM supplier_payments").fetchone()[0] == 2


def test_spelling_and_excel_rounding(tmp_path):
    head = "Supplier,Department{},Amount,Payment Date,Regional{} Code\n"
    body = "".join(f"Firm {i} Ltd,Sub{i},{i}00.1000000000{i},{i + 12}/01/2025,{i}\n" for i in range(1, 9))
    _, con = quick(tmp_path, {"a/x.csv": head.format("_Sub", "") + body, "b/y.csv": head.format("Sub", "l") + body})
    cols = con.execute("SELECT col, type FROM _meta.columns WHERE col IN ('amount','department_sub')").fetchall()
    assert sorted(cols) == [("amount", "DECIMAL(24,4)"), ("department_sub", "VARCHAR")]
    asked = [t for (t,) in con.execute("SELECT title FROM _meta.reviews WHERE kind='equivalent'").fetchall()]
    assert "Same meaning? regional_code and regionall_code" in asked


def test_same_list_in_two_formats_is_not_counted_twice(tmp_path):
    rows = [(f"Firm {i} - North Ltd", f"{i + 12}/01/2025", f"{i},100.50") for i in range(1, 9)]
    csv = "Supplier,Department,Payment Date,Amount\n" + "".join(f'{a},Roads,{d},"{m}"\n' for a, d, m in rows)
    wb = Workbook()
    wb.active.append(["Supplier", "Department", "Payment Date", "Amount"])
    for a, d, m in rows:  # same payments, other dash, real dates and plain numbers
        day, month, year = map(int, d.split("/"))
        wb.active.append([a.replace("-", "\u2010"), "Roads", datetime(year, month, day), float(m.replace(",", ""))])
    (tmp_path / "in").mkdir()
    wb.save(tmp_path / "in" / "jan.xlsx")
    _, con = quick(tmp_path, {"jan.csv": csv})
    assert con.execute("SELECT count(*), sum(amount)::DOUBLE FROM supplier_payments").fetchone() == (8, 36804.0)
    assert con.execute("SELECT count(*) FROM _meta.held_rows").fetchone() == (8,)
    kinds = [k for (k,) in con.execute("SELECT kind FROM _meta.reviews").fetchall()]
    assert "copies" in kinds and "overlap" not in kinds  # nothing is lost, so nobody is asked


def test_two_versions_are_one_question_for_the_whole_folder(tmp_path):
    head = "Supplier,Department,Payment Date,Amount\n"
    row = lambda m, i, a: f"Firm {i} Ltd,Roads,{i + 12}/{m:02d}/2025,{a}\n"
    files = {}
    for m in (1, 2, 3):
        body = "".join(row(m, i, i * 100) for i in range(1, 12))
        files[f"alder/{m}.csv"] = head + body + row(m, 12, 7)
        files[f"alder/{m}_revised.csv"] = head + body + row(m, 12, 9)
    ws, con = quick(tmp_path, files)
    (r,) = [r for r in query.reviews(ws) if r["kind"] == "overlap"]
    assert "3 are only in the earlier" in r["why"] and "3 only in the later" in r["why"]
    total = "SELECT count(*), sum(amount)::DOUBLE FROM supplier_payments"
    assert con.execute(total).fetchone() == (36, 3 * 6607.0)
    con.close()
    o = next(o for o in r["options"] if o["value"] == "newer")
    ws.decide(o["kind"], o["key"], o["value"])
    # Next month arrives in two versions as well: the answer already covers it.
    body = "".join(row(4, i, i * 100) for i in range(1, 12))
    for name, last in (("4", 7), ("4_revised", 9)):
        (tmp_path / "in" / "alder" / f"{name}.csv").write_text(head + body + row(4, 12, last))
    ws.add_path(tmp_path / "in")
    build.update(ws)
    con = query.connect(ws)
    assert con.execute(total).fetchone() == (48, 4 * 6609.0)
    assert not [r for r in query.reviews(ws) if r["kind"] == "overlap"]


def test_dates_of_different_kinds_share_a_column_that_says_which(tmp_path):
    row = "".join(f"Firm {i} Ltd,Roads,{i + 12}/01/2025,{i}00\n" for i in range(1, 9))
    heads = {"a": "Payment Date", "b": "Posting Date", "c": "Certified Date"}
    files = {
        f"{k}/x.csv": f"Supplier,Department,{d},Amount\n{row.replace('Firm', 'Firm ' + k)}" for k, d in heads.items()
    }
    ws, con = quick(tmp_path, {k: v for k, v in files.items() if k != "c/x.csv"})
    count = "SELECT date_type, count(date) FROM supplier_payments GROUP BY 1 ORDER BY 1"
    assert con.execute(count).fetchall() == [("Payment date", 8), ("Posting date", 8)]
    con.close()
    (r,) = [r for r in query.reviews(ws) if r["kind"] == "one_date"]
    assert r["need"] == "undo"
    (tmp_path / "in" / "c").mkdir()
    (tmp_path / "in" / "c" / "x.csv").write_text(files["c/x.csv"])
    ws.add_path(tmp_path / "in")
    build.update(ws)
    con = query.connect(ws)
    assert ("Certified date", 8) in con.execute(count).fetchall()
    con.close()
    o = r["options"][0]
    ws.decide(o["kind"], o["key"], o["value"])
    build.update(ws)
    con = query.connect(ws)
    each = "SELECT count(payment_date), count(posting_date), count(certified_date) FROM supplier_payments"
    assert con.execute(each).fetchone() == (8, 8, 8)


def test_number_columns_are_one_question_and_stay_answered(tmp_path):
    row = "".join(f"Firm {i} Ltd,Roads,{i + 12}/01/2025,{i}00,X{i}\n" for i in range(1, 9))
    heads = {"a": "Transaction Ref", "b": "Invoice Ref", "c": "Batch Ref"}
    files = {
        f"{k}/x.csv": f"Supplier,Department,Payment Date,Amount,{d}\n{row.replace('Firm', 'Firm ' + k)}"
        for k, d in heads.items()
    }
    # Enough other columns differ that nothing else puts the references together.
    ws, con = quick(tmp_path, {k: v for k, v in files.items() if k != "c/x.csv"})
    (r,) = [r for r in query.reviews(ws) if r["kind"] == "equivalent"]
    con.close()
    o = next(o for o in r["options"] if o["value"] == "transaction_ref")
    ws.decide(o["kind"], o["key"], o["value"])
    (tmp_path / "in" / "c").mkdir()
    (tmp_path / "in" / "c" / "x.csv").write_text(files["c/x.csv"])
    ws.add_path(tmp_path / "in")
    build.update(ws)
    con = query.connect(ws)
    assert con.execute("SELECT count(transaction_ref) FROM supplier_payments").fetchone() == (24,)
    assert not [r for r in query.reviews(ws) if r["kind"] == "equivalent"]


def test_headings_are_read_by_their_words(tmp_path):
    body = lambda h: h + "\n" + "".join(f"Firm {i},Roads,{i + 12}/01/2025,{i}00.50\n" for i in range(1, 9))
    _, con = quick(
        tmp_path,
        {
            "a/over 500 report.csv": body("Supplier (Beneficiary) Name,Department,Payment Date,Invoiced Value"),
            "b/published list.csv": body("Benificiary Name,Service Area,Posting Date,Actual Value"),
            "c/Invoices and credits.csv": body("Vendor Names,Directorate,Payment Date,Total Amount").replace(
                "Firm", "Yard"
            ),
            # Billed, not paid, and a value that is not a sum of money paid: neither is a list of payments.
            "d/invoices.csv": body("Supplier,Department,Invoice Date,Invoiced Value").replace("Firm", "Shop"),
            "e/ratings.csv": body("Supplier Type,Department,Payment Date,Lifetime Value"),
        },
    )
    got = con.execute("SELECT count(*), sum(amount), count(supplier_name) FROM supplier_payments").fetchone()
    assert got == (24, Decimal("10812"), 24)


def test_clipped_cells_do_not_turn_a_date_column_into_text(tmp_path):
    rows = [f"Firm {i},{i + 12}/01/2025,{i}00" for i in range(1, 9)] + ["Firm 9,########,900"]
    more = [f"Firm {i},######,{i}00" for i in range(1, 9)]
    head = "Supplier,Payment Date,Amount\n"
    ws, con = quick(tmp_path, {"a.csv": head + "\n".join(rows), "b.csv": head + "\n".join(more)})
    assert con.execute(f"SELECT count(*), count(payment_date), typeof(max(payment_date)) FROM {only(con)}").fetchone() == (
        17, 8, "DATE",
    )  # fmt: skip
    assert con.execute("SELECT count(*) FROM _meta.cell_issues WHERE col='payment_date'").fetchone() == (9,)


def test_misspelt_heading_and_long_codes(tmp_path):
    head = "Suppllier ID,Supplier Name,Department,Payment Date,Amount\n"
    body = "".join(f"3.0000002163233{i}E14,Firm {i} Ltd,Roads,{i + 12}/01/2025,{i}00\n" for i in range(1, 9))
    _, con = quick(tmp_path, {"a.csv": head + body})
    got = con.execute("SELECT min(supplier_id)::VARCHAR FROM supplier_payments").fetchone()
    assert got == ("300000021632331",)


def test_uneven_large_csv_is_read_without_loading_it(tmp_path, monkeypatch):
    from peter_engine import readers

    monkeypatch.setattr(readers, "LARGE_CSV", 1000)
    body = "".join(f"Firm {i},{i},Leeds\n" for i in range(400))
    ws, con = quick(tmp_path, {"short.csv": "name,ref,town\n" + body + "Broken\nFirm x,9,York\n" + body})
    assert ws.rows("SELECT nrows FROM grids")[0]["nrows"] == 803
    assert con.execute("SELECT count(*) FROM _meta.reviews WHERE kind='uneven_rows'").fetchone() == (1,)
    assert con.execute("SELECT count(*), sum(ref)::INT FROM short WHERE town IS NOT NULL").fetchone() == (801, 159609)


def test_contract_notices_link_buyers_suppliers_and_payments(tmp_path):
    def notice(i, supplier, number, awards=1):
        award = {
            "date": "2025-01-01T00:00:00Z",
            "value": {"amount": 1000.5 * i, "currency": "GBP"},
            "suppliers": [{"id": "S1", "name": supplier}],
            "documents": [{"id": "1", "url": f"https://example.org/{i}"}],
            "contractPeriod": {"startDate": "2025-01-01T00:00:00Z", "endDate": "2025-12-31T00:00:00Z"},
        }
        party = {"id": "S1", "name": supplier, "identifier": {"id": number, "scheme": "GB-COH"}}
        return {
            "ocid": f"ocds-{i}",
            "buyer": {"id": "B1", "name": "Alder District Council"},
            "tender": {"title": f"Job {i}", "documents": [{"id": "9", "url": "https://example.org/t"}]},
            "awards": [{**award, "id": f"{i}-{k}"} for k in range(awards)],
            "parties": [{"id": "B1", "name": "Alder District Council"}, party],
        }

    # "S1" means another company in every notice, so the id alone would mislead.
    notices = [
        notice(1, "Acorn Ltd", "01000001"),
        notice(2, "Birch Ltd", "01000002", 2),
        notice(3, "Cedar Ltd", "01000003"),
    ]
    pay = "Supplier,Department,Payment Date,Amount\n" + "".join(
        f"{n},Roads,{d}/{m}/2025,{a}\n"
        for n, d, m, a in [("Acorn Limited", 15, "02", 10), ("ACORN LTD", 16, "03", 20), ("Dogwood Ltd", 17, "03", 5)]
    )
    ws, con = quick(
        tmp_path, {"cf/2025.json": json.dumps(notices), "alder/pay.csv": pay + "Birch Ltd,Roads,20/01/2024,7\n"}
    )
    tables = {t for (t,) in con.execute("SELECT DISTINCT dataset FROM _meta.columns").fetchall()}
    assert {"notices", "awards", "suppliers", "parties", "awards_documents", "tender_documents"} <= tables
    got = con.execute("""SELECT n.ocid, s.name, o.company_number, b.name FROM suppliers s JOIN awards a ON a._id=s._parent_id
        JOIN notices n ON n._id=a._parent_id JOIN organisations o ON o.org_id=s.supplier_org_id
        JOIN organisations b ON b.org_id=n.buyer_org_id ORDER BY 1, a.id""").fetchall()
    council = "Alder District Council"
    assert got == [("ocds-1", "Acorn Ltd", "01000001", council), *[("ocds-2", "Birch Ltd", "01000002", council)] * 2,
                   ("ocds-3", "Cedar Ltd", "01000003", council)]  # fmt: skip
    leads = con.execute(
        "SELECT notice, buyer, payments, paid::INT, contracts_it_could_be FROM possible_payment_contracts"
    )
    assert leads.fetchall() == [("ocds-1", council, 2, 30, 1)]  # Birch was paid before its contract began
    (note,) = [r for r in query.reviews(ws) if r["kind"] == "repeated_children"]
    assert note["title"].startswith("1 rows in awards") and "2,001" in note["why"]
    con.close()
    first = ws.latest_build()["summary"]["content_hash"]
    assert build.update(ws)["content_hash"] == first


def test_register_names_settle_who_is_who(tmp_path, monkeypatch):
    from peter_engine import register

    monkeypatch.setattr(register, "SMALLEST", 5)
    head = "CompanyName, CompanyNumber,CompanyStatus,RegAddress.PostCode,PreviousName_1.CONDATE, PreviousName_1.CompanyName\n"
    reg = [
        ("ACORN BUILDERS LIMITED", "01000001", "OLD ACORN LIMITED"),
        ("ACORN BUILDERS (LEEDS) LIMITED", "01000002", ""),
        ("BIRCH PLC", "01000003", ""),
        ("BIRCH LIMITED", "01000004", ""),
        ("CEDAR CARE LIMITED", "01000005", ""),
        ("DATE HOLDINGS LIMITED", "01000006", "ELDER WORKS LIMITED"),
        ("ELDER WORKS LIMITED", "01000007", ""),
    ]
    files = {"register.csv": head + "".join(f'"{n}","{k}","Active","LS1 1AA","","{p}"\n' for n, k, p in reg)}
    paid = ["Acorn Builders Ltd", "ACORN BUILDERS LIMITED", "Acorn Builders (Leeds) Ltd", "Old Acorn Ltd", "Birch",
            "Birch Ltd", "Birch plc", "Cedar Care", "Elder Works Ltd", "Redacted", "REDACTED PERSONAL DATA"]  # fmt: skip
    files["pay.csv"] = "Supplier,Department,Payment Date,Amount\n" + "".join(
        f"{n},Roads,{i + 12}/01/2025,{i}00\n" for i, n in enumerate(paid, 1)
    )
    ws, con = quick(tmp_path, files)
    assert (
        register.path(ws)
        and "company_name" not in con.execute("SELECT string_agg(col) FROM _meta.columns").fetchone()[0]
    )
    got = {
        n: (num, likely)
        for n, num, likely in con.execute(
            "SELECT n.name, o.company_number, o.likely_company_number FROM organisation_names n JOIN organisations o USING(org_id)"
        ).fetchall()
    }
    assert got["Acorn Builders Ltd"] == got["ACORN BUILDERS LIMITED"] == ("01000001", None)
    assert got["Acorn Builders (Leeds) Ltd"][0] == "01000002"
    assert got["Old Acorn Ltd"] == (None, "01000001")  # former name: a lead, not a link
    assert got["Birch"] == (None, None) and got["Birch Ltd"][0] == "01000004" and got["Birch plc"][0] == "01000003"
    assert got["Cedar Care"] == (None, "01000005")
    assert got["Elder Works Ltd"] == (None, "01000007")  # Date Holdings had this name before
    assert "Redacted" not in got and "REDACTED PERSONAL DATA" not in got
    assert con.execute("SELECT count(*) FROM registered_companies").fetchone()[0] >= 4


def unruled(pages: int) -> tuple[bytes, list[list[str]]]:
    """A payments list set out by position only, with a stacked heading and a supplier that touches the next column."""
    import io

    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.pdfgen import canvas

    out, want = io.BytesIO(), []
    c = canvas.Canvas(out, pagesize=landscape(A4))
    names = ["Harbour Lane Dairy Ltd", "Northgate Supplies", "Ash and Elm Joinery", "Weir Street Garage Limited"]
    n = 0
    for _ in range(pages):
        y = 540
        c.setFont("Helvetica", 9)
        for x, t in ((40, "Supplier"), (166, "Reference"), (240, "Date"), (400, "Service")):
            c.drawString(x, y, t)
        c.drawRightString(370, y + 8, "Amount")
        c.drawRightString(370, y - 2, "(net)")
        y -= 28
        for _ in range(24):
            row = [
                names[n % 4],
                str(7000100 + n),
                f"{n % 28 + 1:02}/03/2026",
                f"{1200 + n * 37.5:,.2f}",
                "Repairs to roads",
            ]
            for x, t in ((40, row[0]), (166, row[1]), (240, row[2]), (400, row[4])):
                c.drawString(x, y, t)
            c.drawRightString(370, y, row[3])
            want.append(row)
            y -= 18
            n += 1
        c.showPage()
    c.save()
    return out.getvalue(), want


def test_pdf_without_lines_and_its_evidence(tmp_path):
    body, want = unruled(3)
    ws, con = quick(tmp_path, {"list.pdf": body})
    t = only(con)
    got = con.execute(f'SELECT supplier_name, net_amount FROM "{t}" ORDER BY _row').fetchall()
    assert [(s, f"{a:,.2f}") for s, a in got] == [(r[0], r[3]) for r in want]
    row = con.execute(f'SELECT _id FROM "{t}" WHERE _page=2 LIMIT 1').fetchone()[0]
    c = TestClient(create(ws.root))
    assert c.get(f"/api/trace/{t}/{row}").json()["picture"]
    pic = c.get(f"/api/evidence/{t}/{row}")
    assert pic.headers["content-type"] == "image/png" and pic.content[:4] == b"\x89PNG"
    assert c.get(f"/api/evidence/{t}/nothing").status_code == 404


def test_scan_lying_on_its_side(tmp_path):
    from peter_engine import layout, readers

    body, want = unruled(1)
    (tmp_path / "a.pdf").write_bytes(body)
    layout.pdf_picture(tmp_path / "a.pdf", 1).rotate(90, expand=True).save(tmp_path / "a.png")
    (g,) = readers.read_image(tmp_path / "a.png", "png")
    assert [r for r in g.rows if r[1] and r[1].isdigit()] == want
    assert g.meta["turned"][1] % 360 == pytest.approx(270, abs=0.5) and g.meta["ocr_mean"] > 0.9


def test_dos_pound_sign(tmp_path):
    from peter_engine import readers

    rows = ["Directorate,Supplier Name,Payment Date,\x9c"] + [
        f"Roads,Firm {i},{i:02}/03/2020,{i}.50" for i in range(1, 25)
    ]
    (tmp_path / "dos.csv").write_bytes("\r\n".join(rows).encode("latin-1"))
    assert readers.detect_encoding(tmp_path / "dos.csv") == "cp850"
    (tmp_path / "french.csv").write_bytes("Fournisseur,Montant\r\nS\x9cur Anne,5".encode("latin-1"))
    assert readers.detect_encoding(tmp_path / "french.csv") == "cp1252"
    ws = Workspace(tmp_path / "ws")
    ws.add_path(tmp_path / "dos.csv")
    build.update(ws)
    con = query.connect(ws)
    assert con.execute("SELECT sum(amount) FROM supplier_payments").fetchone()[0] == Decimal("312.00")


def test_failed_formulas_and_old_workbooks(tmp_path):
    """#REF! is reported as a cell that could not be read, and does not turn a column of numbers into text."""
    import zipfile

    from openpyxl import Workbook

    wb = Workbook()
    wb.active.append(["Item", "Total"])
    for i in range(30):
        wb.active.append([f"Item {i}", i * 1.5 if i != 7 else 0])
    wb.save(tmp_path / "a.xlsx")
    with zipfile.ZipFile(tmp_path / "a.xlsx") as z, zipfile.ZipFile(tmp_path / "failed.xlsx", "w") as out:
        for n in z.namelist():
            data = z.read(n)
            if n.endswith("sheet1.xml"):
                changed = data.replace(b'<c r="B9" t="n"><v>0</v></c>', b'<c r="B9" t="e"><f>X1</f><v>#REF!</v></c>')
                assert changed != data
                data = changed
            out.writestr(n, data)
    ws = Workspace(tmp_path / "ws")
    ws.add_path(tmp_path / "failed.xlsx")
    build.update(ws)
    con = query.connect(ws)
    ((name,),) = con.execute("SELECT DISTINCT dataset FROM _meta.parts WHERE dataset IS NOT NULL").fetchall()
    n, empty, total = con.execute(f'SELECT count(*), count(*) - count(total), sum(total) FROM "{name}"').fetchone()
    assert (n, empty, float(total)) == (30, 1, sum(i * 1.5 for i in range(30) if i != 7))
    assert con.execute("SELECT count(*) FROM _meta.cell_issues WHERE raw='#REF!'").fetchone()[0] == 1
    assert [r for r in query.reviews(ws) if r["kind"] == "formula_errors"]


def test_many_files_at_once_survive_one_that_kills_its_reader(tmp_path, monkeypatch):
    """The helpers are real processes. One file ends its process and one never finishes; all the others are read."""
    from peter_engine import intake, readers

    helper = tmp_path / "helper" / "bad_reader.py"
    helper.parent.mkdir()
    helper.write_text(
        "import os, time\nfrom peter_engine import readers\nplain = readers.READERS['txt']\n"
        "def read(path, ext):\n    t = open(path).read()\n    'KILL' in t and os._exit(9)\n"
        "    'HANG' in t and time.sleep(600)\n    return plain(path, ext)\n"
        "def start():\n    readers.READERS['txt'] = read\n    readers.CORES = 1\n"
    )
    monkeypatch.syspath_prepend(str(helper.parent))
    import bad_reader

    monkeypatch.setattr(intake, "_helper", bad_reader.start)
    monkeypatch.setattr(intake, "STALLED", 6)
    monkeypatch.setattr(readers, "CORES", 3)
    src = tmp_path / "in"
    src.mkdir()
    for i in range(30):
        (src / f"f{i:02}.txt").write_text(f"name,amount\nfile {i},{i}\nother {i},{i * 2}\n")
    (src / "f11.txt").write_text("KILL,1\n")
    (src / "f17.txt").write_text("HANG,1\n")
    ws = Workspace(tmp_path / "ws")
    ws.add_path(src)
    build.update(ws)
    state = {r["path"][-7:]: (r["status"], r["reason"]) for r in ws.rows("SELECT path, status, reason FROM sources")}
    assert state.pop("f11.txt") == ("failed", intake.CRASHED) and state.pop("f17.txt") == ("failed", intake.HUNG)
    assert len(state) == 28 and {s for s, _ in state.values()} == {"parsed"}


def test_links_by_what_names_mean():
    from peter_engine import naming

    points = lambda c, tag, table, key, kt="": naming.agree(c, tag, table, key, kt)
    assert points("l_orderkey", "l", "orders", "o_orderkey", "o") == 3
    assert points("customer_id", "", "customers", "id") == 3
    assert points("ss_sold_date_sk", "ss", "date_dim", "d_date_sk", "d") == 2
    assert points("billing_customer_id", "", "customers", "id") == 2
    assert points("wr_refunded_cdemo_sk", "wr", "customer_demographics", "cd_demo_sk", "cd") == 1
    assert not points("wr_refunded_hdemo_sk", "wr", "customer_demographics", "cd_demo_sk", "cd")
    assert not points("id", "", "products", "id")
    assert not points("wp_web_page_id", "wp", "catalog_page", "cp_catalog_page_id", "cp")
    assert not points("amount", "", "accounts", "id")


def test_a_folder_of_tables_stays_a_database(tmp_path):
    """Customers and suppliers have the same columns and the same numbers, and are still two tables."""
    src = tmp_path / "in"
    src.mkdir()
    person = lambda kind, n: (
        "id,name,city,phone\n" + "".join(f"{i},{kind} {i},Town {i % 7},0{i}\n" for i in range(1, n))
    )
    (src / "customers.csv").write_text(
        person("Buyer", 41).replace("phone", "phone,rating", 1).replace("\n", ",5\n").replace("rating,5", "rating")
    )
    (src / "suppliers.csv").write_text(person("Maker", 21))
    (src / "products.csv").write_text(
        "id,supplierId,title\n" + "".join(f"{i},{i % 20 + 1},Thing {i}\n" for i in range(1, 61))
    )
    (src / "orders.csv").write_text(
        "id,customerId,productId,qty\n" + "".join(f"{i + 100},{i % 40 + 1},{i % 60 + 1},{i % 9}\n" for i in range(300))
    )
    ws = Workspace(tmp_path / "ws")
    ws.add_path(src)
    build.update(ws)
    con = query.connect(ws)
    found = con.execute(
        "SELECT from_table, from_column, to_table, to_column FROM _meta.relationships WHERE kind='inferred'"
    )
    assert set(found.fetchall()) == {
        ("orders", "customer_id", "customers", "id"),
        ("orders", "product_id", "products", "id"),
        ("products", "supplier_id", "suppliers", "id"),
    }


def test_a_build_that_would_lose_a_row_fails(tmp_path, monkeypatch):
    (tmp_path / "a.csv").write_text(
        "Report for May,,\nname,town,amount\n" + "".join(f"n{i},t{i},{i}\n" for i in range(9))
    )
    ws = Workspace(tmp_path / "ws")
    ws.add_path(tmp_path / "a.csv")
    build.update(ws)
    monkeypatch.setattr(build.Builder, "_outside", lambda self: None)  # the title and heading rows are now dropped
    with pytest.raises(build.AccountingError, match="2 source rows unaccounted for"):
        build.update(ws)
    assert len(ws.rows("SELECT id FROM builds")) == 1  # the good build is still the one in use


def test_a_table_may_have_the_name_of_an_internal_one(tmp_path):
    """Shipping data really has a table called loading, and nothing the engine uses inside may get in its way."""
    src = tmp_path / "in"
    src.mkdir()
    names = ("loading", "seen", "near", "pile", "prints", "scope", "body")
    for i, n in enumerate(names):
        (src / f"{n}.csv").write_text(f"{n}_code,{n}_label\n" + "".join(f"{n}{j},thing {j}\n" for j in range(5 + i)))
    ws = Workspace(tmp_path / "ws")
    ws.add_path(src)
    assert build.update(ws)["tables"] == {n: 5 + i for i, n in enumerate(names)}


def test_columns_may_have_any_name(tmp_path):
    """Names the engine uses in its own queries, and words that mean something to SQL."""
    names = (
        "g part k v h x o n s id path sheet page row col raw select from table order group end name amount date".split()
    )
    src = tmp_path / "in"
    src.mkdir()
    for f, extra in (("one", ""), ("two", "z")):
        rows = [",".join(names)] + [
            ",".join(f"{n}{i}{extra}" for n in names[:-2]) + f",{i}.5,2024-01-{i + 1:02}" for i in range(20)
        ]
        (src / f"{f}.csv").write_text("\n".join(rows))
    ws = Workspace(tmp_path / "ws")
    ws.add_path(src)
    build.update(ws)
    summary = build.update(ws)  # and again, so that two builds are compared
    assert summary["rows"]["loaded"] == 40 and summary["cell_issues"] == 0


@pytest.mark.parametrize(
    ("cells", "kind"),
    [
        (["1.07599997520447", "2.5"], "DOUBLE"),
        (["929548.9400000003", "12.5"], "DECIMAL(24,4)"),
        (["9.09494701772928E-13", "9.09E-13", "104.25"], "DECIMAL(24,4)"),
        (["3E-9", "0.05"], "DOUBLE"),
        (["0.00000012", "0.05"], "DOUBLE"),
    ],
)
def test_small_differences_are_kept(tmp_path, cells, kind):
    rows = "".join(f"n{i},{v}\n" for i, v in enumerate(cells * 4))
    (tmp_path / "readings.csv").write_text("name,result\n" + rows)
    ws = Workspace(tmp_path / "ws")
    ws.add_path(tmp_path / "readings.csv")
    build.update(ws)
    con = query.connect(ws)
    assert (
        next(
            c["type"]
            for t in query.tables(con)
            if t["name"] == "readings"
            for c in t["columns"]
            if c["name"] == "result"
        )
        == kind
    )
    if kind == "DOUBLE":
        assert [v for (v,) in con.execute("SELECT result FROM readings ORDER BY _row").fetchall()][
            : len(cells)
        ] == list(map(float, cells))


def test_a_table_wider_than_any_database_allows(tmp_path):
    heads = [f"gene_{i}" for i in range(3000)]
    rows = [heads, *[[f"{r}.{i}" for i in range(3000)] for r in (1, 2)]]
    (tmp_path / "expression.csv").write_text("\n".join(map(",".join, rows)))
    (tmp_path / "wide.csv").write_text(  # under that limit, and still more than the parser nests
        "\n".join(",".join(f"{'h' if r == 0 else r}{i}" for i in range(1400)) for r in range(4))
    )
    ws = Workspace(tmp_path / "ws")
    for f in ("expression.csv", "wide.csv"):
        ws.add_path(tmp_path / f)
    build.update(ws)
    con = query.connect(ws)
    assert con.execute("SELECT count(*) FROM expression").fetchone() == (6000,)
    q = "SELECT value FROM expression WHERE source_row = 3 AND source_column = 'gene_2999'"
    assert str(con.execute(q).fetchone()[0]) == "2.2999"
    assert con.execute("SELECT count(*), max(h1399) FROM wide").fetchone() == (3, 31399)


def test_dbase_tables(tmp_path):
    fields = [(b"NAME", b"C", 10), (b"BORN", b"D", 8), (b"SCORE", b"N", 6), (b"OK", b"L", 1)]
    rows = [b" Ann       19900412  1.50T", b"*Gone      19900412  9.99F", b" Zo\xeb       20011231 12.25F"]
    head = b"".join(n.ljust(11, b"\0") + k + bytes(4) + bytes([w]) + bytes(15) for n, k, w in fields) + b"\r"
    size = 1 + sum(w for *_, w in fields)
    start = bytes([3, 124, 1, 1]) + len(rows).to_bytes(4, "little") + (32 + len(head)).to_bytes(2, "little")
    (tmp_path / "people.dbf").write_bytes(start + size.to_bytes(2, "little") + bytes(20) + head + b"".join(rows))
    ws = Workspace(tmp_path / "ws")
    ws.add_path(tmp_path / "people.dbf")
    build.update(ws)
    con = query.connect(ws)
    got = con.execute("SELECT name, born::VARCHAR, score::DOUBLE, ok, _row FROM people ORDER BY _row").fetchall()
    assert got == [("Ann", "1990-04-12", 1.5, True, 1), ("Zoë", "2001-12-31", 12.25, False, 3)]
    assert con.execute("SELECT affected FROM _meta.reviews WHERE kind='deleted_rows'").fetchall() == [(1,)]


def test_dates_that_only_make_sense_one_way(tmp_path):
    months = [f"{m}/1/{y}" for y in ("15", "16") for m in range(1, 13)]
    (tmp_path / "prices.csv").write_text("period,cpi\n" + "".join(f"{d},{i}.5\n" for i, d in enumerate(months)))
    (tmp_path / "software.csv").write_text("package,python\n" + "".join(f"p{i},3.{i}.{i + 1}\n" for i in range(1, 12)))
    ws = Workspace(tmp_path / "ws")
    for f in ("prices.csv", "software.csv"):
        ws.add_path(tmp_path / f)
    build.update(ws)
    con = query.connect(ws)
    assert con.execute("SELECT count(*) FROM prices WHERE day(period) = 1").fetchone() == (24,)
    assert con.execute("SELECT max(period)::VARCHAR FROM prices").fetchone() == ("2016-12-01",)
    assert con.execute("SELECT python FROM software ORDER BY _row LIMIT 1").fetchone() == ("3.1.2",)
    assert not [k for (k,) in con.execute("SELECT kind FROM _meta.reviews WHERE need='now'").fetchall()]


def test_lists_and_columns_lined_up_with_spaces(tmp_path):
    (tmp_path / "rainfall.csv").write_text("MILLIMETRES\n" + "".join(f"{i}.5\n" for i in range(40)))
    (tmp_path / "residuals.csv").write_text("".join(f"{i}.25e-02\n" for i in range(1, 30)))
    body = "".join(f"  {i}   {i * 2}.5    {i / 7:.4e}\n" for i in range(1, 30))
    (tmp_path / "survey.txt").write_text("popul  education  income\n" + body)
    (tmp_path / "shops.csv").write_text("shop\n" + "".join(f"Shop number {i}\n" for i in range(9)))
    (tmp_path / "letter.txt").write_text("Dear all\nThe order of 3 items was late\nKind regards\nJo\n")
    ws = Workspace(tmp_path / "ws")
    for f in ("shops.csv", "rainfall.csv", "residuals.csv", "survey.txt", "letter.txt"):
        ws.add_path(tmp_path / f)
    build.update(ws)
    con = query.connect(ws)
    assert con.execute("SELECT count(*), sum(millimetres) FROM rainfall").fetchone() == (40, 800)
    assert con.execute("SELECT count(*), max(column_1)::DOUBLE FROM residuals").fetchone() == (29, 0.2925)
    assert con.execute("SELECT count(*), sum(education) FROM survey").fetchone() == (29, 884.5)
    assert {t["name"] for t in query.tables(con)} == {"rainfall", "residuals", "shops", "survey"}


def test_headings_that_leave_out_the_row_names(tmp_path):
    areas = [("Fife", 10, 1.5), ("Moray", 20, 2.5), ("Angus", 30, 3.5)]
    (tmp_path / "vote.csv").write_text('"votes" "share"\n' + "".join(f'"{n}" {v} {s}\n' for n, v, s in areas))
    (tmp_path / "poll.csv").write_text("seats,swing\n" + "".join(f"{n},{v},{s}\n" for n, v, s in areas))
    ws = Workspace(tmp_path / "ws")
    for f in ("vote.csv", "poll.csv"):
        ws.add_path(tmp_path / f)
    build.update(ws)
    con = query.connect(ws)
    assert con.execute("SELECT column_1, votes, share::DOUBLE FROM vote ORDER BY _row").fetchall() == areas
    assert con.execute("SELECT column_1, seats, swing::DOUBLE FROM poll ORDER BY _row").fetchall() == areas


def test_files_that_only_their_names_tell_apart(tmp_path):
    for i, name in enumerate(("nasdaq", "ftse")):
        rows = "".join(f"2024-01-{d:02},{100 * (i + 1) + d}.5,{d * 10}\n" for d in range(1, 29))
        (tmp_path / f"{name}.csv").write_text("date,closing price,traded volume\n" + rows)
    calls = "".join(f"C{i},{i}\n" for i in range(1, 40)) + 'Kazakhstan,"76,77"\n'
    (tmp_path / "countries.csv").write_text("country,calling code\n" + calls)
    ws = Workspace(tmp_path / "ws")
    for f in ("nasdaq.csv", "ftse.csv", "countries.csv"):
        ws.add_path(tmp_path / f)
    build.update(ws)
    con = query.connect(ws)
    (prices,) = {t["name"] for t in query.tables(con)} - {"countries"}
    got = con.execute(f"SELECT source_list, count(*), min(closing_price)::DOUBLE FROM {prices} GROUP BY 1 ORDER BY 1")
    assert got.fetchall() == [("ftse", 28, 201.5), ("nasdaq", 28, 101.5)]
    q = "SELECT calling_code FROM countries WHERE country = 'Kazakhstan'"
    assert con.execute(q).fetchone() == ("76,77",)


def test_personal_information_is_pointed_out_and_kept_from_the_assistant(tmp_path):
    from peter_engine import agent, personal

    def card(n):
        return next(c for d in range(10) if personal.luhn(c := f"453201511283{n:03}{d}"))

    lines = ["Staff no,Contact,Card,DOB,Order no,Score"]
    for i in range(40):
        dob, order = f"19{50 + i}-02-03", 4000000000000000 + i * 7919
        lines.append(f"S{i:03},person{i}@example.org,{card(i)},{dob},{order},{i * 3}")
    (tmp_path / "staff.csv").write_text("\n".join(lines))
    ws = Workspace(tmp_path / "ws")
    ws.add_path(tmp_path / "staff.csv")
    build.update(ws)
    con = query.connect(ws)
    by = dict(con.execute("SELECT kind, seen_in FROM _meta.personal").fetchall())
    assert by == {"email address": "values", "payment card number": "values", "date of birth": "heading"}
    assert con.execute("SELECT count(*) FROM _meta.reviews WHERE kind='personal' AND need=''").fetchone() == (1,)
    con.close()
    sql = next(t for t in agent.tools(ws) if t.name == "run_sql")
    seen = sql.call({"sql": "SELECT * EXCLUDE (_id) FROM staff"})
    assert card(3) not in seen and "[card number hidden]" in seen and "person3@example.org" in seen


def test_comments_on_cells_are_kept(tmp_path):
    from openpyxl import Workbook
    from openpyxl.comments import Comment

    wb = Workbook()
    s = wb.active
    for r in [["Item", "Price"], *[[f"Item {i}", i * 10] for i in range(1, 9)]]:
        s.append(r)
    s["B4"].comment = Comment("Price agreed by phone", "Buyer")
    wb.save(tmp_path / "prices.xlsx")
    ws = Workspace(tmp_path / "ws")
    ws.add_path(tmp_path / "prices.xlsx")
    build.update(ws)
    con = query.connect(ws)
    assert con.execute("SELECT cell, comment FROM _meta.comments").fetchall() == [("B4", "Price agreed by phone")]
    row = con.execute("SELECT _id FROM prices WHERE _row=4").fetchone()[0]
    assert query.trace(ws, con, "prices", row)["comments"] == [{"cell": "B4", "text": "Price agreed by phone"}]


def test_a_column_for_every_month_can_be_stood_up(tmp_path):
    from peter_engine import export

    months = "Jan 2024,Feb 2024,Mar 2024,Apr 2024".split(",")
    rows = [[f"Shop {i}", *(str(i * 10 + m) for m in range(4))] for i in range(1, 9)]
    rows[2][2] = ""
    (tmp_path / "sales.csv").write_text("\n".join(",".join(r) for r in [["Shop", *months], *rows]))
    ws = Workspace(tmp_path / "ws")
    ws.add_path(tmp_path / "sales.csv")
    build.update(ws)
    ask = next(r for r in query.reviews(ws) if r["kind"] == "by_period")
    assert ask["need"] == "later"
    o = ask["options"][0]
    decision = ws.decide(o["kind"], o["key"], o["value"])
    build.update(ws)
    assert not [r for r in query.reviews(ws) if r["kind"] == "by_period"]
    con = query.connect(ws)
    got = con.execute("SELECT shop, period, value FROM sales_by_period ORDER BY _row, period").fetchall()
    want = {
        (r[0], m.lower().replace(" ", "_"), float(v)) for r in rows for m, v in zip(months, r[1:], strict=True) if v
    }
    assert {(a, b, float(c)) for a, b, c in got} == want and len(got) == 31
    row = con.execute("SELECT _id FROM sales_by_period LIMIT 1").fetchone()[0]
    assert query.trace(ws, con, "sales_by_period", row)["file"] == "sales.csv"
    con.close()
    for fmt in ("xlsx", "sql"):
        export.export(ws, fmt)
    ws.resolve(decision, "revoke")
    build.update(ws)
    assert "sales_by_period" not in {t["name"] for t in query.tables(query.connect(ws))}


def test_backup_and_restore(tmp_path):
    from peter_engine import backup

    (tmp_path / "prices.csv").write_text("item,price\n" + "".join(f"Item {i},{i * 2}\n" for i in range(9)))
    ws = Workspace(tmp_path / "ws")
    ws.add_path(tmp_path / "prices.csv")
    build.update(ws)
    n = backup.save(tmp_path / "ws", tmp_path / "copy.zip")
    assert backup.restore(tmp_path / "copy.zip", tmp_path / "back") == n
    back = Workspace(tmp_path / "back")
    rows = "SELECT * FROM prices ORDER BY _row"
    want = query.connect(ws).execute(rows).fetchall()
    assert query.connect(back).execute(rows).fetchall() == want and len(want) == 9
    build.update(back)
    assert query.connect(back).execute(rows).fetchall() == want
    for work in (
        lambda: backup.save(tmp_path / "ws", tmp_path / "copy.zip"),
        lambda: backup.restore(tmp_path / "copy.zip", tmp_path / "back"),
    ):
        with pytest.raises(FileExistsError):
            work()


def test_area_codes_are_not_numbers(tmp_path):
    rows = "".join(f"E0101{i:04},{i}E-3\n" for i in range(1, 30))
    _, con = quick(tmp_path, {"areas.csv": "lsoa,share\n" + rows})
    assert con.execute("SELECT lsoa, share::DOUBLE FROM areas ORDER BY _row LIMIT 1").fetchone() == ("E01010001", 0.001)


def test_dated_copies_of_a_register_leave_the_latest(tmp_path):
    line = lambda i, state: f"L{i:03},The Crown {i},{state}\n"
    head = "Licence,Premises,State of licence\n"
    of = lambda n: "".join(line(i, "lapsed" if i <= n else "current") for i in range(40))
    files = {f"in/Licences {d}.csv": head + of(n) for n, d in enumerate(["01-02-2024", "01-05-2024", "01-08-2024"])}
    ws, con = quick(tmp_path, files)
    state = "SELECT count(*), count(*) FILTER (state_of_licence = 'lapsed') FROM licences"
    assert con.execute(state).fetchone() == (40, 3)
    assert con.execute("SELECT count(*) FROM _meta.held_rows").fetchone() == (80,)
    (ask,) = [r for r in query.reviews(ws) if r["options"]]
    assert ask["need"] == "undo"
    con.close()
    o = ask["options"][0]
    ws.decide(o["kind"], o["key"], o["value"])
    build.update(ws)
    assert query.connect(ws).execute(state).fetchone()[0] == 120


def test_places_on_a_map_are_told_apart_by_file(tmp_path):
    at = lambda what: (
        "Name,Easting,Northing,Ward\n" + "".join(f"{what} {i},{4300 + i},{3400 + i},W{i}\n" for i in range(9))
    )
    _, con = quick(tmp_path, {"Museums.csv": at("Museum"), "Salt bins.csv": at("Bin")})
    names = {t for (t,) in con.execute("SELECT DISTINCT dataset FROM _meta.parts").fetchall()}
    assert names == {"museums", "salt_bins"}


def test_a_file_the_engine_exported_can_come_back(tmp_path):
    rows = "".join(f"Firm {i} Ltd,org{i},{i}/01/2025,{i * 10}.50\n" for i in range(1, 13))
    _, con = quick(tmp_path, {"back.csv": "supplier_name,supplier_org_id,payment_date,amount\n" + rows})
    got = con.execute(
        f"SELECT supplier_org_id_in_file, supplier_org_id FROM {only(con)} ORDER BY _row LIMIT 1"
    ).fetchone()
    assert got[0] == "org1" and got[1]


def test_years_that_repeat_only_in_part_are_all_kept(tmp_path):
    of = lambda y: "".join(
        f"School {i},{100 + i + (y if i < k else 0)}\n" for i in range(20) for k in [2 if y != 2022 else 20]
    )
    files = {f"Places {y}.csv": "School,Places offered\n" + of(y) for y in (2022, 2023, 2024)}
    _, con = quick(tmp_path, files)
    assert con.execute(f"SELECT count(*) FROM {only(con)}").fetchone() == (60,)


def test_next_years_months_do_not_make_another_table(tmp_path):
    months = ["Apr", "May", "Jun", "Jul", "Aug", "Sep"]
    of = lambda y: (
        "Directorate,Bin type,Waste type,"
        + ",".join(f"{m} {y}" for m in months)
        + "\n"
        + "".join(f"D{i},Bin {i},Paper," + ",".join(str(i * y + j) for j in range(6)) + "\n" for i in range(2, 12))
    )
    _, con = quick(tmp_path, {f"waste {y}.csv": of(y) for y in (12, 13, 14)})
    assert con.execute("SELECT count(DISTINCT dataset) FROM _meta.parts").fetchone() == (1,)


def test_a_column_that_fills_up_late_belongs_to_the_table(tmp_path):
    rows = "".join(f"{i},{i % 7},{'' if i < 100_000 else i / 4},\n" for i in range(100_500))
    _, con = quick(tmp_path, {"sensor.csv": rows})
    ds = only(con)
    assert con.execute(f"SELECT count(column_3), max(column_3)::DOUBLE FROM {ds}").fetchone() == (500, 100_499 / 4)


def test_an_empty_column_inside_a_table(tmp_path):
    rows = "".join(f"{5400 + i},School {i},,{300 + i},{20 + i}\n" for i in range(12))
    other = "Name,Shade,,Name,Size\n" + "".join(f"A{i},red,,B{i},{i}\n" for i in range(12))
    shifted = "Code,School,1st choice,2nd choice\n" + "".join(f"{i},Yard {i},{i * 3},{i * 5}\n" for i in range(1, 12))
    files = {
        "choices.csv": "Code,School,,1st choice,2nd choice\n" + rows,
        "two.csv": other,
        "more choices.csv": shifted,
    }
    ws, con = quick(tmp_path, files)
    parts = dict(con.execute("SELECT file, count(*) FROM _meta.parts GROUP BY 1").fetchall())
    assert parts == {"in/choices.csv": 1, "in/two.csv": 2, "in/more choices.csv": 1}
    # Both files have one layout, and each value is traced to where its own file keeps it.
    ((ds, layouts),) = con.execute(
        "SELECT dataset, count(DISTINCT layout) FROM _meta.parts WHERE file LIKE '%choices%' GROUP BY 1"
    ).fetchall()
    assert layouts == 1
    for (rid,) in con.execute(f"SELECT _id FROM {ds} WHERE _row = 3").fetchall():
        for v in query.trace(ws, con, ds, rid)["values"]:
            assert str(v["source_value"]) == str(v["value"]).split(".")[0], v


def test_two_sensors_with_one_clock_are_not_copies(tmp_path):
    of = lambda k: (
        "Hour,Site type,Reading\n" + "".join(f"{h},road,{h * k if h % 19 == k else ''}\n" for h in range(1, 200))
    )
    _, con = quick(tmp_path, {"north.csv": of(3), "south.csv": of(5)})
    assert con.execute(f"SELECT count(*) FROM {only(con)}").fetchone() == (398,)
    assert not con.execute("SELECT 1 FROM _meta.reviews WHERE kind = 'overlap'").fetchall()


def test_no_links_through_months_or_columns_without_a_name(tmp_path):
    months = [f"{m} {y}" for y in (2023, 2024) for m in ("Winter", "Spring", "Summer", "Autumn")]
    files = {
        "plans.csv": "Period,Plans\n" + "".join(f"{m},{i * 7}\n" for i, m in enumerate(months)),
        "loans.csv": "Month,Age band,Loans\n" + "".join(f"{m},{a},{i}\n" for i, m in enumerate(months) for a in "ABC"),
    }
    _, con = quick(tmp_path, files)
    assert con.execute("SELECT count(*) FROM _meta.relationships").fetchone() == (0,)


def test_a_value_still_to_come_is_listed(tmp_path):
    rows = "".join(f"Fund {i},{'tbc' if i == 4 else i * 10}\n" for i in range(1, 12))
    _, con = quick(tmp_path, {"grants.csv": "Fund,Grant\n" + rows})
    assert con.execute(f'SELECT sum("grant")::INT FROM {only(con)}').fetchone() == (620,)
    assert con.execute("SELECT col, raw FROM _meta.cell_issues").fetchall() == [("grant", "tbc")]


def test_unreadable_cells_are_listed_for_every_file(tmp_path):
    of = lambda odd: (
        "Fund,Grant\n"
        + "".join(f"Fund {i}{odd},{odd or i * 10}\n" if i == 4 else f"Fund {i}{odd},{i * 10}\n" for i in range(1, 30))
    )
    _, con = quick(tmp_path, {"a.csv": of(""), "b.csv": of("see note"), "c.csv": of("")})
    assert con.execute("SELECT raw FROM _meta.cell_issues").fetchall() == [("see note",)]


@pytest.mark.parametrize(
    "answer, columns", [("testing_score", {"testing_score"}), ("separate", {"testing_score", "testing_scores"})]
)
def test_an_answer_about_two_columns_holds_for_later_layouts(tmp_path, answer, columns):
    def of(who: str, grade: str, *more: str) -> str:
        head = ",".join(["School", "Head teacher", "Pupils on roll", grade, *more])
        return (
            head
            + "\n"
            + "".join(f"S{i},{who}{i},{i * 30},{i * 7 % 50}" + f",x{i}" * len(more) + "\n" for i in range(1, 20))
        )

    ws, con = quick(tmp_path, {"2021/marks.csv": of("T", "Testing score"), "2022/marks.csv": of("U", "Testing scores")})
    con.close()
    (ask,) = [r for r in query.reviews(ws) if r["kind"] == "equivalent"]
    ws.decide("same_role", ask["key"], answer)
    (tmp_path / "in/2023").mkdir()
    (tmp_path / "in/2023/marks.csv").write_text(of("V", "Testing scores", "Remark"))
    ws.add_path(tmp_path / "in")
    build.update(ws)
    assert not [r for r in query.reviews(ws) if r["kind"] == "equivalent"]
    got = query.connect(ws).execute("SELECT DISTINCT target_column FROM _meta.mappings").fetchall()
    assert {c for (c,) in got if c.startswith("testing")} == columns


def test_a_list_with_new_headings_goes_on_in_one_table(tmp_path):
    """Prefixes, abbreviations, cut-off names and names that only the contents explain, in another order."""
    streets = [f"{i} High Street" for i in range(1, 13)]
    first = "Property ID,Address,Fuel,Net Amount,Special Responsibility Allowance,Officer\n" + "".join(
        f"P{i},{a},{'gas oil coal'.split()[i % 3]},{i}.50,{i}.25,Clerk {i}\n" for i, a in enumerate(streets)
    )
    later = "V Officer,V SRA,V Property ID,V Place,V Amount\n" + "".join(
        f"Clerk {i},{i}.75,P{i},{a},{i}.60\n" for i, a in enumerate(streets)
    )
    beside = "Property ID,Address,Fuel,Net Amount\n" + "".join(f"P{i},{a},gas,{i}.50\n" for i, a in enumerate(streets))
    ws, con = quick(tmp_path, {"homes/lets 2021.csv": first, "homes/lets 2022.csv": later,
                               "homes/lets raw.csv": beside.replace("Net Amount", "Rent,Band,Floor,Lift").replace(".50", ".50,A,1,no")})  # fmt: skip
    at = dict(con.execute("SELECT file, dataset FROM _meta.parts").fetchall())
    table = at["in/homes/lets 2021.csv"]
    assert at["in/homes/lets 2022.csv"] == table != at["in/homes/lets raw.csv"]
    cols = {r[0] for r in con.execute(f"DESCRIBE {table}").fetchall()}
    assert {"net_amount"} <= cols and len({"amount", "v_amount"} & cols) == 1  # never one sum under two meanings
    got = con.execute(
        f"SELECT count(*), count(address), count(special_responsibility_allowance), count(net_amount) FROM {table}"
    )
    assert got.fetchone() == (24, 24, 24, 12)
    con.close()
    (told,) = [r for r in query.reviews(ws) if r["kind"] == "same_layout"]
    o = told["options"][0]
    ws.decide(o["kind"], o["key"], o["value"])
    build.update(ws)
    assert len(set(dict(query.connect(ws).execute("SELECT file, dataset FROM _meta.parts").fetchall()).values())) == 3


def test_standard_codes_link_tables_whatever_the_columns_are_called(tmp_path):
    code = [f"E0101{i:04}" for i in range(30)]
    crime = "Offence,Area\n" + "".join(f"O{i},{code[i % 25]}\n" for i in range(60))
    people = "zone11cd,Residents\n" + "".join(f"{c},{1500 + i * 7}\n" for i, c in enumerate(code))
    ws, con = quick(tmp_path, {"crime.csv": crime, "census.csv": people})
    assert ("crime", "area", "census", "zone11cd") in con.execute(
        "SELECT from_table, from_column, to_table, to_column FROM _meta.relationships"
    ).fetchall()


def test_lists_that_repeat_the_same_codes_are_linked_but_never_by_a_foreign_key(tmp_path):
    code = [f"{i:02}/{i * 7:03}" for i in range(1, 41)]
    fleet = "Fleet No,Month,Miles,Time\n" + "".join(
        f"{c},{m},{i * 3 + m},{8 + i % 9}:15\n" for m in (1, 2) for i, c in enumerate(code)
    )
    sold = "Reason,Fleet No,Postcode,Time\n" + "".join(
        f"Sold {k},{c},LS{i},{8 + i % 9}:15\n" for k in "ab" for i, c in enumerate(code[:20])
    )
    homes = "Tenant,Postcode\n" + "".join(f"Name {i},LS{i % 20}\n" for i in range(60))
    ws, con = quick(tmp_path, {"fleet.csv": fleet, "sold.csv": sold, "homes.csv": homes})
    shared = (
        "SELECT from_table, from_column, to_table, to_column, inclusion FROM _meta.relationships WHERE kind='shared'"
    )
    assert con.execute(shared).fetchall() == [("sold", "fleet_no", "fleet", "fleet_no", 1.0)]
    con.close()
    with zipfile.ZipFile(export.export(ws, "sql")) as z:
        assert "REFERENCES" not in z.read("database.sql").decode()


def test_a_confirmed_change_of_layout_is_not_asked_about_again(tmp_path):
    def of(n: int, *cols: str) -> str:
        return ",".join(cols) + "\n" + "".join(",".join(f"{c[:2]}{n}{i}" for c in cols) + "\n" for i in range(1, 15))

    old = ["Ratepayer", "Property Reference", "Relief Type", "Parish"]
    ws, con = quick(tmp_path, {"credits/written 2021.csv": of(1, *old, "Officer", "Reason", "Ledger"),
                               "credits/written 2022.csv": of(2, *old, "Cause", "Clerk", "Folio")})  # fmt: skip
    con.close()
    (ask,) = [r for r in query.reviews(ws) if r["kind"] == "group"]
    ws.decide("merge_families", ask["key"], True)
    (tmp_path / "in/credits/written 2023.csv").write_text(of(3, *old, "Decided By", "Approver", "Volume"))
    (tmp_path / "in/elsewhere").mkdir()
    (tmp_path / "in/elsewhere/refunds.csv").write_text(of(4, *old, "Counter", "Till", "Shift"))
    ws.add_path(tmp_path / "in")
    build.update(ws)
    seen = query.reviews(ws)
    assert [r["evidence"]["b"][:4] for r in seen if r["kind"] == "group"] == [old]  # the other folder's list
    (told,) = [r for r in seen if r["kind"] == "same_layout"]
    con = query.connect(ws)
    count = "SELECT count(DISTINCT file) FROM _meta.parts WHERE file LIKE '%written%' GROUP BY dataset"
    assert con.execute(count).fetchall() == [(3,)]
    con.close()
    o = told["options"][0]
    ws.decide(o["kind"], o["key"], o["value"])
    build.update(ws)
    assert sorted(query.connect(ws).execute(count).fetchall()) == [(1,), (2,)]


def test_a_column_for_every_supplier_can_be_stood_up(tmp_path):
    def of(first: str, *names: str) -> str:
        rows = [
            [f"School {i}", *("" if (i + k) % 3 else f"{i * 10 + k}.5" for k in range(len(names)))] for i in range(1, 9)
        ]
        return "\n".join(",".join([*r, "9"]) for r in [[first, *names]] + rows).replace("9\n", "Total\n", 1)

    one = ["Acorn Ltd", "Birch Limited", "Cedar PLC", "Dawn's Books", "Elm Ltd", "Fern"]
    two = ["Acorn Ltd", "Gorse Ltd", "Holly Limited", "Ivy", "Juniper Ltd", "Kale", "Larch LLP"]
    ws, con = quick(tmp_path, {"spend/agency spend 2021.csv": of("School", *one),
                               "spend/agency spend 2022.csv": of("", *two)})  # fmt: skip
    con.close()
    (ask,) = [r for r in query.reviews(ws) if r["kind"] == "by_period"]
    ws.decide("by_period", ask["key"], True)
    build.update(ws)
    assert not [r for r in query.reviews(ws) if r["kind"] == "by_period"]
    con = query.connect(ws)
    (name,) = [t["name"] for t in query.tables(con) if t["name"].endswith("_by_organisation")]
    got = con.execute(f"SELECT school, organisation, value, source_list FROM {name}").fetchall()
    want = {
        (f"School {i}", n, i * 10 + k + 0.5, f"agency spend {year}")
        for year, names in ((2021, one), (2022, two))
        for i in range(1, 9)
        for k, n in enumerate(names)
        if (i + k) % 3 == 0
    }
    assert {(a, b, float(c), d) for a, b, c, d in got} == want and len(got) == len(want)
    row = con.execute(f"SELECT _id FROM {name} WHERE organisation = 'Larch LLP' AND school = 'School 3'").fetchone()[0]
    traced = query.trace(ws, con, name, row)
    assert traced["file"].endswith("2022.csv")
    assert [(v["source_column"], v["source_value"]) for v in traced["values"] if v["column"] == "value"] == [
        ("Larch LLP", "36.5")
    ]


def test_old_word_documents_and_protected_files(tmp_path):
    """The .doc holds a deletion that is still tracked, cells merged down and across, and ticks from a symbol font."""
    data = Path(__file__).parent / "data" / "costs.doc"
    ws = Workspace(tmp_path / "ws")
    ws.add_path(data)
    shutil.copy(data, tmp_path / "misnamed.xls")
    (tmp_path / "damaged.doc").write_bytes(data.read_bytes()[:5000])
    ws.add_path(tmp_path / "misnamed.xls")
    ws.add_path(tmp_path / "damaged.doc")
    build.update(ws)
    con = query.connect(ws)
    (t,) = [t["name"] for t in query.tables(con)]
    assert con.execute(f"SELECT depot, item, cost::DOUBLE, checked FROM {t} ORDER BY _row").fetchall() == [
        ("Leeds", "Fuel", 30000, "✓"),
        ("Leeds", "Tyres", 512.5, None),
        ("York", "Fuel", 9800, "✓"),
        ("Hull", "Closed all year", None, None),
    ]
    status = {s["path"]: (s["status"], s["reason"]) for s in ws.rows("SELECT path, status, reason FROM sources")}
    assert status["misnamed.xls"][0] == "duplicate" and status["damaged.doc"][0] == "failed"


def test_messages_inside_outlook_messages():
    from peter_engine import mail

    wide = lambda s: s.encode("utf-16-le")
    held = {
        ("__attach_version1.0_#00000000", "__substg1.0_37010102"): b"a,b\n1,2\n",
        ("__attach_version1.0_#00000000", "__substg1.0_3707001F"): wide("one.csv"),
        ("__attach_version1.0_#00000001", "__substg1.0_3701000D", "__substg1.0_1013001F"): wide("<table></table>"),
        ("__attach_version1.0_#00000001", "__substg1.0_3701000D", "__attach_version1.0_#00000000", "__substg1.0_37010102"): b"x",
        ("__attach_version1.0_#00000001", "__substg1.0_3701000D", "__attach_version1.0_#00000000", "__substg1.0_3704001F"): wide("two.csv"),
    }  # fmt: skip

    class Held:
        listdir = staticmethod(lambda: [list(k) for k in held])
        exists = staticmethod(lambda path: tuple(path.split("/")) in held)
        openstream = staticmethod(lambda path: io.BytesIO(held[tuple(path)]))

    assert list(mail._message(Held, [])) == [
        ("one.csv", b"a,b\n1,2\n"),
        ("message in it 1_message.html", b"<table></table>"),
        ("message in it 1_two.csv", b"x"),
    ]
