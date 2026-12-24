"""Many people on one engine: who gets in, what each role may do, and that nothing crosses between workspaces."""

import itertools
import time

import pytest
from fastapi.testclient import TestClient

from peter_engine import accounts, api, shared
from peter_engine.store import Workspace

PW = "correct horse battery"


@pytest.fixture
def office(tmp_path):
    """Two organisations, one person per role in the first, and a workspace with data in each."""
    app = shared.create(tmp_path / "home")
    acc = accounts.Accounts(tmp_path / "home")

    def join(token, name):
        c = TestClient(app)
        assert c.post("/api/account/join", json={"token": token, "password": PW, "name": name}).status_code == 200
        return c

    people = {"owner": join(acc.create_org("Alder", "owner@alder.test"), "Owner")}
    people["rival"] = join(acc.create_org("Birch", "rival@birch.test"), "Rival")
    org = {k: people[k].get("/api/account").json()["orgs"][0]["id"] for k in ("owner", "rival")}
    for role in ("viewer", "reviewer", "editor", "admin"):
        r = people["owner"].post(
            f"/api/orgs/{org['owner']}/invites", json={"email": f"{role}@alder.test", "role": role}
        )
        people[role] = join(r.json()["token"], role.title())
    ws = {}
    for who, secret in (("owner", "alderstuff"), ("rival", "birchstuff")):
        ws[who] = people[who].post(f"/api/orgs/{org[who]}/workspaces", json={"name": "Spend"}).json()["id"]
        at = f"/w/{ws[who]}/api"
        rows = "".join(f"{secret} {i},{i}\n" for i in range(20))
        r = people[who].post(f"{at}/upload", files=[("files", ("a.csv", f"name,amount\n{rows}"))])
        assert r.json()["new"] == 1
        people[who].post(f"{at}/build")
        while people[who].get(f"{at}/state").json()["job"]["running"]:
            time.sleep(0.05)
    return app, acc, people, org, ws


def test_nothing_crosses_between_organisations(office):
    app, acc, people, org, ws = office
    theirs = f"/w/{ws['rival']}/api"
    for who in ("owner", "admin", "viewer"):
        c = people[who]
        for path in ("state", "graph", "reviews", "decisions", "export/csv", "queries"):
            assert c.get(f"{theirs}/{path}").status_code == 404
        assert c.post(f"{theirs}/sql", json={"sql": "SELECT 1"}).status_code == 404
        assert c.get(f"/api/orgs/{org['rival']}/people").status_code == 404
        assert c.get(f"/api/orgs/{org['rival']}/history").status_code == 404
        assert c.post(f"/api/workspaces/{ws['rival']}/delete", json={"name": "Spend"}).status_code == 404
    # nor by naming another place in the address, or reading the disk through SQL
    mine = f"/w/{ws['owner']}"
    for path in (f"{mine}/../{ws['rival']}/api/graph", f"{mine}/%2e%2e/{ws['rival']}/api/graph", "/w//api/graph"):
        assert people["owner"].get(path).status_code in (404, 403)
    other = str(acc.folder(ws["rival"]) / "builds" / "build_00001.duckdb")
    for sql in (f"SELECT * FROM read_blob('{other}')", f"ATTACH '{other}' AS x"):
        assert people["owner"].post(f"{mine}/api/sql", json={"sql": sql}).status_code == 422
    assert "birchstuff" not in people["owner"].get(f"{mine}/api/export/csv").text
    assert str(acc.home) not in people["owner"].get(f"{mine}/api/state").text


def test_each_role_may_do_its_own_work_and_no_more(office):
    _, _, people, org, ws = office
    at = f"/w/{ws['owner']}/api"
    asks = [
        ("viewer", "GET", "/graph", None),
        ("viewer", "POST", "/sql", {"sql": "SELECT 1"}),
        ("reviewer", "POST", "/decisions", {"kind": "org_match", "key": "a|b", "value": True}),
        ("reviewer", "POST", "/assignments", {"review": "x", "who": "viewer@alder.test"}),
        ("editor", "POST", "/places/sync", {"name": "nowhere"}),
        ("editor", "GET", "/export/parquet", None),
        ("admin", "POST", "/settings", {"name": "keep_builds", "value": 3}),
        ("admin", "POST", "/files/delete", {"id": 999}),
        ("admin", "POST", "/something/new", {}),
    ]
    for (need, method, path, body), who in itertools.product(asks, accounts.ROLES):
        r = people[who].request(method, at + path, json=body)
        allowed = accounts.rank(who) >= accounts.rank(need)
        assert (r.status_code != 403) == allowed, (who, path, r.status_code)
    # a folder on the server is not for anyone who comes in over the network
    assert people["owner"].post(f"{at}/add", json={"path": "/etc"}).status_code == 403
    r = people["owner"].post(f"{at}/places", json={"name": "x", "kind": "folder", "spec": {"path": "/etc"}})
    assert r.status_code == 403
    mine = [d for d in people["owner"].get(f"{at}/decisions").json() if d["kind"] == "org_match"]
    assert {d["author"] for d in mine} == {f"{w}@alder.test" for w in ("reviewer", "editor", "admin", "owner")}
    # who may export is the organisation's choice
    people["admin"].post(f"/api/orgs/{org['owner']}/exports", json={"role": "admin"})
    assert people["editor"].get(f"{at}/export/csv").status_code == 403
    said = people["admin"].get(f"/api/orgs/{org['owner']}/history").json()
    assert {"answered a question", "exported the data", "added files"} <= {h["what"] for h in said}
    assert people["editor"].get(f"/api/orgs/{org['owner']}/history").status_code == 403


def test_a_closed_workspace_is_for_those_let_in(office):
    _, acc, people, _, ws = office
    users = {u["email"].split("@")[0]: u["id"] for u in acc.rows("SELECT id, email FROM users")}
    at = f"/api/workspaces/{ws['owner']}"
    assert people["editor"].post(at, json={"open": False}).status_code == 403
    assert people["admin"].post(at, json={"open": False}).status_code == 200
    assert people["editor"].get(f"/w/{ws['owner']}/api/state").status_code == 404
    assert people["editor"].get("/api/account").json()["orgs"][0]["workspaces"] == []
    people["admin"].post(at, json={"user": users["editor"], "role": "viewer"})
    assert people["editor"].get(f"/w/{ws['owner']}/api/state").status_code == 200
    assert people["editor"].post(f"/w/{ws['owner']}/api/build").status_code == 403
    assert people["admin"].post(at, json={"user": users["rival"], "role": "viewer"}).status_code == 404


def test_people_come_and_go(office):
    app, acc, people, org, _ = office
    o, at = org["owner"], f"/api/orgs/{org['owner']}"
    users = {u["email"].split("@")[0]: u["id"] for u in acc.rows("SELECT id, email FROM users")}
    # nobody can raise anyone above themselves, or touch someone above them
    assert people["admin"].post(f"{at}/invites", json={"email": "x@x.test", "role": "owner"}).status_code == 403
    assert people["admin"].post(f"{at}/members", json={"user": users["owner"], "role": "viewer"}).status_code == 403
    assert people["admin"].post(f"{at}/members", json={"user": users["editor"], "role": "owner"}).status_code == 403
    assert people["owner"].post(f"{at}/members", json={"user": users["owner"], "role": None}).status_code == 422
    # someone removed is out on their very next request, although their session is still valid
    assert people["owner"].post(f"{at}/members", json={"user": users["editor"], "role": None}).status_code == 200
    assert people["editor"].get(f"{at}/people").status_code == 404
    # an invitation works once, and only until it is withdrawn
    token = people["owner"].post(f"{at}/invites", json={"email": "new@alder.test"}).json()["token"]
    people["owner"].post(f"{at}/invites/withdraw", json={"email": "new@alder.test"})
    c = TestClient(app)
    assert c.post("/api/account/join", json={"token": token, "password": PW, "name": "N"}).status_code == 422
    token = acc._invite(o, "rival@birch.test", "viewer", "test")
    assert c.post("/api/account/join", json={"token": token, "password": "not the right one"}).status_code == 401
    assert c.post("/api/account/join", json={"token": token, "password": PW}).status_code == 200
    assert len(c.get("/api/account").json()["orgs"]) == 2
    assert c.post("/api/account/join", json={"token": token, "password": PW}).status_code == 422


def test_signing_in(office, monkeypatch):
    app, acc, people, org, ws = office
    c = TestClient(app)
    assert c.get(f"/w/{ws['owner']}/api/state").status_code == 401
    assert c.get("/api/account").json()["me"] is None
    r = c.post("/api/account/sign-in", json={"email": " Viewer@Alder.test", "password": PW})
    assert r.status_code == 200 and "httponly" in r.headers["set-cookie"].lower()
    assert c.get("/api/account").json()["me"]["email"] == "viewer@alder.test"
    # a page on another site cannot act through this browser
    bad = {"origin": "https://evil.test"}
    assert c.post("/api/account/sign-out", headers=bad).status_code == 403
    assert c.post(f"/w/{ws['owner']}/api/sql", json={"sql": "SELECT 1"}, headers=bad).status_code == 403
    old = dict(c.cookies)
    assert c.post("/api/account/password", json={"old": PW, "new": "short"}).status_code == 422
    assert c.post("/api/account/password", json={"old": PW, "new": "a much newer secret"}).status_code == 200
    assert TestClient(app, cookies=old).get(f"/w/{ws['owner']}/api/state").status_code == 401
    c.post("/api/account/sign-out")
    assert c.get(f"/w/{ws['owner']}/api/state").status_code == 401
    for _ in range(accounts.TRIES):
        assert (
            c.post("/api/account/sign-in", json={"email": "admin@alder.test", "password": "wrong"}).status_code == 401
        )
    r = c.post("/api/account/sign-in", json={"email": "admin@alder.test", "password": PW})
    assert r.status_code == 401 and "15 minutes" in r.text
    later = time.time() + accounts.SESSION + 1
    monkeypatch.setattr(accounts.time, "time", lambda: later)
    assert people["owner"].get(f"/w/{ws['owner']}/api/state").status_code == 401
    kept = (acc.home / "accounts.sqlite").read_bytes()
    assert PW.encode() not in kept and all(v.encode() not in kept for v in old.values())


def test_a_deleted_file_is_really_gone(tmp_path):
    src = tmp_path / "in"
    src.mkdir()
    for n in ("a", "b"):
        (src / f"{n}.csv").write_text("name,amount\n" + "".join(f"person{n} {i},{i}\n" for i in range(50)))
    (src / "c.csv").write_bytes((src / "b.csv").read_bytes())  # an identical copy that stays
    ws = Workspace(tmp_path / "ws")
    ws.add_path(src)
    c = TestClient(api.create(ws.root))

    def build():
        c.post("/api/build")
        while c.get("/api/state").json()["job"]["running"]:
            time.sleep(0.05)

    def holds(text):
        return [f.name for f in ws.root.rglob("*") if f.is_file() and text.encode() in f.read_bytes()]

    build()
    build()
    c.get("/api/export/csv")
    c.get("/api/export/duckdb")
    assert holds("persona 17")
    ids = {f["path"]: f["id"] for f in c.get("/api/graph").json()["files"]}
    assert c.post("/api/files/delete", json={"id": ids["in/a.csv"]}).json()["deleted"] == 1
    assert c.post("/api/files/delete", json={"id": ids["in/a.csv"]}).status_code == 404
    assert c.get("/api/state").json()["stale"]
    c.post("/api/files/delete", json={"id": ids["in/b.csv"]})
    build()
    assert not holds("persona 17") and holds("personb 17")
    assert len(list((ws.root / "builds").iterdir())) == 1 and c.get("/api/state").json()["stale"] is False
    status = {f["path"]: f["status"] for f in c.get("/api/graph").json()["files"]}
    assert status == {"in/a.csv": "deleted", "in/b.csv": "deleted", "in/c.csv": "parsed"}
    assert ws.add_path(src)["new"] == 1  # it can be added again on purpose
    build()
    assert holds("persona 17")


def test_old_databases_are_kept_up_to_a_limit(tmp_path):
    from peter_engine import build

    (tmp_path / "a.csv").write_text("name,amount\n" + "".join(f"n{i},{i}\n" for i in range(9)))
    ws = Workspace(tmp_path / "ws")
    ws.add_path(tmp_path / "a.csv")
    ws.set_setting("keep_builds", 2)
    for _ in range(4):
        build.update(ws)
    assert len(list((ws.root / "builds").iterdir())) == 2 == len(ws.rows("SELECT id FROM builds"))
    with pytest.raises(ValueError):
        ws.set_setting("keep_builds", 0)
