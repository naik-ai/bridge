"""Sources that are read again and again. Database and storage tests talk to real servers of those kinds where one is
available; Google Drive, Microsoft Graph and IMAP are answered by small stand-ins that follow the published protocol."""

import json
import os
import sqlite3
import threading
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import duckdb
import pytest

from peter_engine import build, places, query
from peter_engine.store import Workspace

CSV = "Ref,Supplier,Amount\n" + "".join(f"R{i},Firm {i},{i}.50\n" for i in range(1, 9))


def total(ws):
    con = query.connect(ws)
    t = next(t["name"] for t in query.tables(con) if not t["derived"])
    return con.execute(f"SELECT count(*), sum(amount)::DOUBLE FROM {t}").fetchone()


def test_folder_keeps_up_with_changes(tmp_path):
    src = tmp_path / "in"
    src.mkdir()
    (src / "jan.csv").write_text(CSV)
    (src / "copy of jan.csv").write_text(CSV)
    ws = Workspace(tmp_path / "ws")
    places.add(ws, "Exports", "folder", {"path": str(src)})
    r = places.sync(ws, "Exports")
    assert (r["new"], r["duplicate"], r["updated"]) == (1, 1, 0)
    build.update(ws)
    assert total(ws) == (8, 40.0)

    assert places.sync(ws, "Exports")["unchanged"] == 2
    (src / "copy of jan.csv").write_text(CSV.replace("R8,Firm 8,8.50", "R8,Firm 8,9.50"))  # the one that was loaded
    r = places.sync(ws, "Exports")
    assert (r["new"], r["updated"], r["unchanged"]) == (1, 1, 1)
    build.update(ws)
    live = {s["path"]: s["status"] for s in ws.rows("SELECT path, status FROM sources WHERE status!='replaced'")}
    assert live == {"Exports/copy of jan.csv": "parsed", "Exports/jan.csv": "parsed"}

    (src / "copy of jan.csv").write_text(CSV)  # and back again
    places.sync(ws, "Exports")
    build.update(ws)
    assert total(ws)[0] == 8
    (src / "jan.csv").unlink()
    assert places.sync(ws, "Exports")["gone"] == ["jan.csv"]


def test_what_changed_since_the_last_build(tmp_path):
    f, ws = tmp_path / "a.csv", Workspace(tmp_path / "ws")
    f.write_text(CSV)
    (tmp_path / "other.csv").write_text(CSV.replace("\nR", "\nQ"))
    ws.add_path(f)
    ws.add_path(tmp_path / "other.csv")
    build.update(ws)
    assert not ws.rows("SELECT 1 FROM changes")
    # One record edited, one taken out, two added, the rest in another order.
    rows = CSV.replace("R3,Firm 3,3.50", "R3,Firm 3,33.50").splitlines()
    f.write_text("\n".join([rows[0], *reversed(rows[2:]), "R9,Firm 9,9.50", "R10,Firm 10,10.50"]) + "\n")
    ws.add_path(f)
    build.update(ws)
    r = json.loads(ws.rows("SELECT report FROM changes")[0]["report"])
    t = next(t for t in r["tables"] if "examples" in t)
    assert (t["before"], t["after"], t["added"], t["removed"], t["edited"], t["key"]) == (16, 17, 2, 1, 1, "ref")
    assert t["examples"][0]["changes"] == [{"column": "amount", "before": "3.50", "after": "33.50"}]
    assert not t["read_differently"]
    assert r["files"] == [{"file": "a.csv", "before": 8, "after": 9}]
    # A new column, and an amount with more decimals, change what is stored but not the records that were there.
    lines = f.read_text().splitlines()
    f.write_text(
        "\n".join([lines[0] + ",Site", *(x + ",North" for x in lines[1:]), "R11,Firm 11,1.12345,South"]) + "\n"
    )
    ws.add_path(f)
    build.update(ws)
    t = json.loads(ws.rows("SELECT report FROM changes ORDER BY build DESC")[0]["report"])["tables"]
    t = next(x for x in t if x["columns_added"])
    assert (t["columns_added"], t["added"], t["removed"], t["edited"], t["read_differently"]) == (["site"], 1, 0, 0, 0)
    build.update(ws)
    assert json.loads(ws.rows("SELECT report FROM changes ORDER BY build DESC")[0]["report"])["tables"] == []


def test_same_file_added_twice_from_one_path_is_a_new_version(tmp_path):
    f, ws = tmp_path / "a.csv", Workspace(tmp_path / "ws")
    f.write_text(CSV)
    ws.add_path(f)
    build.update(ws)
    f.write_text(CSV + "R9,Firm 9,9.50\n")
    assert ws.add_path(f)["updated"] == 1
    build.update(ws)
    assert total(ws) == (9, 49.5)


def test_new_version_of_an_archive(tmp_path):
    import zipfile

    f, ws = tmp_path / "a.zip", Workspace(tmp_path / "ws")
    other = CSV.replace("R", "Q")
    with zipfile.ZipFile(f, "w") as z:
        z.writestr("jan.csv", CSV)
        z.writestr("feb.csv", other)
    ws.add_path(f)
    with zipfile.ZipFile(f, "w") as z:
        z.writestr("jan.csv", CSV)
        z.writestr("mar.csv", other.replace("Q", "M"))
    ws.add_path(f)
    now = {s["path"]: s["status"] for s in ws.rows("SELECT path, status FROM sources ORDER BY id")}
    assert (
        now["a.zip!jan.csv"] == "pending" and now["a.zip!feb.csv"] == "replaced" and now["a.zip!mar.csv"] == "pending"
    )


def test_mail_attachments_and_database_files(tmp_path):
    m = EmailMessage()
    m["Subject"], m["From"], m["To"] = "Report", "a@example.org", "b@example.org"
    m.set_content("See attached")
    m.add_attachment(CSV.encode(), maintype="text", subtype="csv", filename="../../report.csv")
    (tmp_path / "m.eml").write_bytes(bytes(m))
    con = sqlite3.connect(tmp_path / "shop.db")
    con.execute("CREATE TABLE customers(id INTEGER PRIMARY KEY, name TEXT, joined TEXT)")
    con.executemany("INSERT INTO customers VALUES(?,?,?)", [(i, f"Person {i}", f"2026-01-0{i}") for i in range(1, 6)])
    con.commit()
    con.close()
    con = duckdb.connect(str(tmp_path / "w.duckdb"))
    con.execute("CREATE TABLE stock AS SELECT i AS sku, i * 2 AS quantity, 'Bay ' || i AS bay FROM range(1, 7) t(i)")
    con.close()
    ws = Workspace(tmp_path / "ws")
    for n in ("m.eml", "shop.db", "w.duckdb"):
        ws.add_path(tmp_path / n)
    build.update(ws)
    status = {s["path"]: s["status"] for s in ws.rows("SELECT path, status FROM sources")}
    assert status == {"m.eml": "archive", "m.eml!.._.._report.csv": "parsed", "shop.db": "parsed", "w.duckdb": "parsed"}
    con = query.connect(ws)
    assert sorted(t["rows"] for t in query.tables(con) if not t["derived"]) == [5, 6, 8]


def test_a_saved_mailbox(tmp_path):
    """Two months of one report under one name, and one of them inside a forwarded message."""
    import mailbox

    def mail(body, wrap=False):
        m = EmailMessage()
        m["Subject"], m["From"] = "Report", "a@example.org"
        m.set_content("From here on, see attached")  # a line that could be taken for the next message
        m.add_attachment(body, maintype="text", subtype="csv", filename="report.csv")
        if not wrap:
            return m
        outer = EmailMessage()
        outer["Subject"], outer["From"] = "Fwd: Report", "b@example.org"
        outer.set_content("From here on, see below")
        outer.add_attachment(m)
        return outer

    box = mailbox.mbox(tmp_path / "all.mbox")
    box.add(mail(CSV.encode()))
    box.add(mail(CSV.replace("R", "S").replace("Sef", "Ref").encode(), wrap=True))
    box.close()
    ws = Workspace(tmp_path / "ws")
    ws.add_path(tmp_path / "all.mbox")
    build.update(ws)
    status = {s["path"]: s["status"] for s in ws.rows("SELECT path, status FROM sources")}
    assert status == {
        "all.mbox": "archive",
        "all.mbox!message 1/report.csv": "parsed",
        "all.mbox!message 2/report.csv": "parsed",
    }
    assert sum(t["rows"] for t in query.tables(query.connect(ws)) if not t["derived"]) == 16


def database(tmp_path, url, secret, run, quoted):
    run("DROP TABLE IF EXISTS peter_orders")
    run("CREATE TABLE peter_orders(id INT PRIMARY KEY, customer VARCHAR(40), amount DECIMAL(10,2), placed DATE)")
    for i in range(1, 8):
        run(f"INSERT INTO peter_orders VALUES ({i}, 'Ünï {i}', {i}.25, '2026-02-0{i}')")
    ws = Workspace(tmp_path / "ws")
    with pytest.raises(ValueError, match="password"):
        places.add(ws, "Shop", "database", {"url": url.replace("@", ":secret@")})
    places.add(ws, "Shop", "database", {"url": url, "tables": "peter_orders"})
    assert places.sync(ws, "Shop", secret)["new"] == 1
    build.update(ws)
    assert total(ws) == (7, 29.75)
    assert places.sync(ws, "Shop", secret)["already_known"] == 1  # nothing changed, so the copy is identical
    run("UPDATE peter_orders SET amount = 100 WHERE id = 7")
    assert places.sync(ws, "Shop", secret)["updated"] == 1
    build.update(ws)
    assert total(ws) == (7, 122.5)
    assert secret not in (tmp_path / "ws" / "catalog.sqlite").read_bytes().decode("latin-1")
    run("DROP TABLE peter_orders")


@pytest.mark.skipif("PETER_TEST_PG" not in os.environ, reason="needs a PostgreSQL server")
def test_postgresql_as_a_source(tmp_path):
    import psycopg

    with psycopg.connect(os.environ["PETER_TEST_PG"], autocommit=True) as c:
        c.execute("DROP ROLE IF EXISTS peter_reader")
        c.execute("CREATE ROLE peter_reader LOGIN SUPERUSER PASSWORD 'sl1ghtly-odd'")
        i = c.info
        url = f"postgresql://peter_reader@{i.host}:{i.port}/{i.dbname}"
        database(tmp_path, url, "sl1ghtly-odd", c.execute, '"')
        c.execute("DROP ROLE peter_reader")


@pytest.mark.skipif("PETER_TEST_MYSQL" not in os.environ, reason="needs a MySQL or MariaDB server")
def test_mysql_as_a_source(tmp_path):
    import pymysql

    u = urlsplit(os.environ["PETER_TEST_MYSQL"])
    c = pymysql.connect(
        host=u.hostname, port=u.port, user=u.username, password=u.password, database=u.path[1:], autocommit=True
    )
    url = f"mysql://{u.username}@{u.hostname}:{u.port}{u.path}"
    with c.cursor() as cur:
        database(tmp_path, url, u.password, cur.execute, "`")


def test_object_storage(tmp_path):
    boto3 = pytest.importorskip("boto3")
    server = pytest.importorskip("moto.server").ThreadedMotoServer(port=0)
    server.start()
    try:
        _, port = server.get_host_and_port()
        end = f"http://127.0.0.1:{port}"
        s3 = boto3.client(
            "s3", endpoint_url=end, region_name="us-east-1", aws_access_key_id="k", aws_secret_access_key="s"
        )
        s3.create_bucket(Bucket="reports")
        s3.put_object(Bucket="reports", Key="2026/jan.csv", Body=CSV.encode())
        s3.put_object(Bucket="reports", Key="other/x.csv", Body=b"a,b\n1,2\n")
        ws = Workspace(tmp_path / "ws")
        places.add(
            ws, "Bucket", "objects", {"bucket": "reports", "prefix": "2026/", "endpoint": end, "region": "us-east-1"}
        )
        assert places.sync(ws, "Bucket", "k:s")["new"] == 1
        assert places.sync(ws, "Bucket", "k:s")["unchanged"] == 1
        build.update(ws)
        assert total(ws) == (8, 40.0)
    finally:
        server.stop()


class Cloud(BaseHTTPRequestHandler):
    """Answers like the listing and download calls of Google Drive v3 and Microsoft Graph."""

    def log_message(self, *a):
        pass

    def do_GET(self):
        u, q = urlsplit(self.path), parse_qs(urlsplit(self.path).query)
        if self.headers["authorization"] != "Bearer good":
            return self.answer(401, {"error": "bad token"})
        base = f"http://{self.headers['host']}"
        if u.path == "/files" and "'top'" in q["q"][0]:
            if "pageToken" not in q:
                f = {"id": "sub", "name": "2026", "mimeType": "application/vnd.google-apps.folder", "modifiedTime": "1"}
                return self.answer(200, {"files": [f], "nextPageToken": "2"})
            f = {"id": "s1", "name": "Plan", "mimeType": "application/vnd.google-apps.spreadsheet", "modifiedTime": "1"}
            return self.answer(200, {"files": [f]})
        if u.path == "/files":
            f = {"id": "f1", "name": "jan.csv", "mimeType": "text/csv", "modifiedTime": "1", "md5Checksum": "x"}
            return self.answer(200, {"files": [f]})
        if u.path == "/me/drive/root:/Finance:/children":
            return self.answer(
                200, {"value": [{"id": "d", "name": "2026", "folder": {}}], "@odata.nextLink": f"{base}/more"}
            )
        if u.path == "/more":
            return self.answer(200, {"value": []})
        if u.path == "/me/drive/items/d/children":
            return self.answer(200, {"value": [{"id": "f", "name": "jan.csv", "file": {}, "cTag": "1"}]})
        if u.path in ("/files/f1", "/me/drive/items/f/content"):
            return self.answer(200, CSV)
        if u.path == "/files/s1/export":
            from io import BytesIO

            from openpyxl import Workbook

            wb, out = Workbook(), BytesIO()
            for r in [("Site", "Budget")] + [(f"Site {i}", i * 10) for i in range(1, 6)]:
                wb.active.append(r)
            wb.save(out)
            return self.answer(200, out.getvalue())
        self.answer(404, {"error": u.path})

    def answer(self, code, body):
        data = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(code)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def cloud(monkeypatch):
    s = ThreadingHTTPServer(("127.0.0.1", 0), Cloud)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    for n in ("PETER_GOOGLE_URL", "PETER_GRAPH_URL"):
        monkeypatch.setenv(n, f"http://127.0.0.1:{s.server_port}")
    yield
    s.shutdown()


def test_cloud_drives(tmp_path, cloud):
    ws = Workspace(tmp_path / "ws")
    places.add(ws, "Drive", "google_drive", {"folder": "https://drive.google.com/drive/folders/top?usp=sharing"})
    places.add(ws, "Library", "microsoft", {"folder": "Finance"})
    with pytest.raises(ValueError, match="sign-in token"):
        places.sync(ws, "Drive")
    with pytest.raises(ValueError, match="401"):
        places.sync(ws, "Drive", "stale")
    assert places.sync(ws, "Drive", "good")["new"] == 2
    assert places.sync(ws, "Library", "good")["duplicate"] == 1  # the same report is in both
    assert {s["path"] for s in ws.rows("SELECT path FROM sources")} == {
        "Drive/2026/jan.csv", "Drive/Plan.xlsx", "Library/2026/jan.csv",
    }  # fmt: skip


@pytest.mark.skipif("PETER_TEST_MAIL" not in os.environ, reason="needs the mail server that tests/mail/start.sh starts")
def test_mailbox(tmp_path, monkeypatch):
    import imaplib
    import ssl
    from email.message import EmailMessage

    cert, secret = os.environ["PETER_TEST_MAIL"], "only-for-this-test"
    trusted = ssl.create_default_context(cafile=cert)

    def send(subject: str, day: int, name: str = "", body: str = "", inline: bool = False) -> None:
        m = EmailMessage()
        m["Subject"], m["From"], m["To"] = subject, "a@example.org", "b@example.org"
        m["Date"] = f"Mon, {day:02} Jan 2024 10:00:00 +0000"
        m.set_content("Please see the attachment.")
        if name:
            m.add_attachment(body, filename=name, disposition="inline" if inline else "attachment")
        with imaplib.IMAP4_SSL("localhost", 10993, ssl_context=trusted) as box:
            box.login("reader", secret)
            box.append("INBOX", None, None, m.as_bytes())

    with imaplib.IMAP4_SSL("localhost", 10993, ssl_context=trusted) as box:
        box.login("reader", secret)
        if int(box.select("INBOX")[1][0]):  # left by an earlier run
            box.store("1:*", "+FLAGS", "\\Deleted")
            box.expunge()
    send("January sales", 1, "sales.csv", "shop,amount\nLeeds,10\nYork,20\n")
    send("Only words", 2)
    send("From a phone", 3, "more.csv", "shop,amount\nHull,30\nRipon,40\n", inline=True)
    ws = Workspace(tmp_path / "ws")
    places.add(ws, "post", "mail", {"host": "localhost", "port": 10993, "user": "reader"})
    with pytest.raises(ValueError, match="(?i)certificate"):  # nobody vouches for this server, so no password is sent
        places.sync(ws, "post", secret)
    monkeypatch.setenv("SSL_CERT_FILE", cert)
    with pytest.raises(ValueError, match="(?i)auth"):
        places.sync(ws, "post", "wrong")
    assert places.sync(ws, "post", secret)["new"] == 2
    build.update(ws)
    with query.connect(ws) as con:
        (table,) = [t["name"] for t in query.tables(con)]
        assert con.execute(f"SELECT sum(amount) FROM {table}").fetchone()[0] == 100
    send("February sales", 5, "sales feb.csv", "shop,amount\nLeeds,50\nYork,60\n")
    again = places.sync(ws, "post", secret)
    assert (again["new"], again["unchanged"]) == (1, 2)
    with imaplib.IMAP4_SSL("localhost", 10993, ssl_context=trusted) as box:
        box.login("reader", secret)
        box.select("INBOX", readonly=True)
        assert len(box.search(None, "UNSEEN")[1][0].split()) == 4  # reading a mailbox leaves it as it was
