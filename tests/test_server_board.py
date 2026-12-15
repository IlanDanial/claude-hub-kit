"""Board HTTP API (auth, claim/renew/release, tasks, the guard's check), release on SessionEnd
through the real hook path, and the CLI against a real local hub (conftest.board_server).
The hub DB is conftest.real_hub: empty by default, so the two claim holders are literal session
ids; with CLAUDE_HUB_LIVE=1 they are sessions of whoever runs the tests."""
from __future__ import annotations

import types

import pytest
from fastapi.testclient import TestClient
from test_server_fakes import (API_TOKEN, PASSCODE, FakeConfig, FakeIngest, FakeMessaging, bearer, hook_headers,
                               make_cfg)

from conftest import real_holders
from hub import alerts, board, capacity, cli, roster, search, server

ROUTES = [("GET", "/api/board"), ("GET", "/api/tasks"), ("POST", "/api/tasks"), ("POST", "/api/tasks/1"),
          ("GET", "/api/claims"), ("GET", "/api/claims/check?path=C:/x"), ("POST", "/api/claims"),
          ("POST", "/api/claims/renew"), ("POST", "/api/claims/release")]


@pytest.fixture
def api(board_db):
    cfg = make_cfg()
    lib = types.SimpleNamespace(config=FakeConfig(cfg), board=board, alerts=alerts, roster=roster, capacity=capacity,
                                search=search, messaging=FakeMessaging(), ingest=FakeIngest(), db=types.SimpleNamespace())
    hub = server.Hub(cfg, board_db.conn.cursor(), lib, ingest=False, roster=False)
    c = TestClient(server.create_app(hub, background=False), client=("127.0.0.1", 50000))
    (pa, a, _), (pb, b, _) = real_holders(board_db, 2)
    return types.SimpleNamespace(c=c, hub=hub, conn=board_db.conn, a=a, b=b, pa=pa, pb=pb,
                                 dir_a=str(server_profile_dir(cfg, pa)), dir_b=str(server_profile_dir(cfg, pb)))


def server_profile_dir(cfg, pid):
    p = next((p for p in cfg.profiles if p.id == pid), None)
    return "" if p is None or p.env_unset else p.config_dir


@pytest.mark.parametrize("method,path", ROUTES)
def test_board_routes_need_auth(api, method, path):
    r = api.c.request(method, path, json={})
    assert r.status_code == 401
    r = api.c.request(method, path, json={}, headers={"Authorization": "Bearer wrong-token"})
    assert r.status_code == 401


def test_cookie_can_read_but_writes_need_the_ui_header(api):
    assert api.c.post("/api/login", json={"passcode": PASSCODE}).status_code == 200
    assert api.c.get("/api/board").status_code == 200
    assert api.c.post("/api/claims", json={"resources": ["chrome"], "session_id": api.a}).status_code == 403
    r = api.c.post("/api/claims", json={"resources": ["chrome"], "session_id": api.a}, headers={"X-Hub-UI": "1"})
    assert r.status_code == 200


def test_claim_conflict_check_renew_release(api, tmp_path):
    proj = str(tmp_path / "proj")
    r = api.c.post("/api/claims", headers=bearer(), json={"resources": [proj], "purpose": "refactor",
                                                         "session_id": api.a, "config_dir": api.dir_a})
    assert r.status_code == 200 and r.json()["ok"]
    claim = r.json()["claims"][0]
    assert claim["holder_profile"] == api.pa and claim["expires_at"].endswith("Z")   # profile from CLAUDE_CONFIG_DIR
    r = api.c.post("/api/claims", headers=bearer(), json={"resources": [proj + "\\src"], "session_id": api.b,
                                                         "config_dir": api.dir_b, "purpose": "tests"})
    assert r.status_code == 409
    body = r.json()
    assert body["ok"] is False and body["conflicts"][0]["holder_session"] == api.a and api.a[:8] in body["error"]
    # the guard's question
    r = api.c.get("/api/claims/check", headers=bearer(), params={"path": [proj + "\\a.py", "C:\\elsewhere\\b.py"],
                                                                "session_id": api.b})
    assert r.status_code == 200 and r.json()["allowed"] is False and r.json()["conflict"]["id"] == claim["id"]
    r = api.c.get("/api/claims/check", headers=bearer(), params={"path": proj + "\\a.py", "session_id": api.a})
    assert r.json()["allowed"] is True
    assert api.c.get("/api/claims/check", headers=bearer()).json()["allowed"] is True      # nothing asked
    # list, renew, release
    assert [c["id"] for c in api.c.get("/api/claims", headers=bearer()).json()] == [claim["id"]]
    r = api.c.post("/api/claims/renew", headers=bearer(), json={"session_id": api.a, "ttl_minutes": 90})
    assert r.json()["ok"] and r.json()["renewed"][0]["expires_at"] > claim["expires_at"]
    r = api.c.post("/api/claims/release", headers=bearer(), json={"session_id": api.b, "claim_ids": [claim["id"]]})
    assert r.json()["released"] == [] and r.json()["not_yours"][0]["id"] == claim["id"]
    r = api.c.post("/api/claims/release", headers=bearer(), json={"session_id": api.a})
    assert [c["id"] for c in r.json()["released"]] == [claim["id"]]
    assert api.c.get("/api/claims", headers=bearer()).json() == []


def test_bad_input_is_400(api):
    h = bearer()
    assert api.c.post("/api/claims", headers=h, json={"resources": ["C:\\"], "session_id": api.a}).status_code == 400
    assert api.c.post("/api/claims", headers=h, json={"resources": ["chrome"]}).status_code == 400       # no session
    assert api.c.post("/api/claims", headers=h, json={"resources": ["chrome"], "session_id": "../x y"}).status_code == 400
    assert api.c.post("/api/claims", headers=h, json={"resources": ["chrome"], "session_id": api.a,
                                                     "ttl_minutes": 0}).status_code == 400
    # a bare word that is not a named resource is refused (name:value is the form for anything else)
    assert api.c.post("/api/claims", headers=h, json={"resources": ["gui"], "session_id": api.a}).status_code == 400
    assert api.c.post("/api/claims", headers=h, json={"resources": ["port:8081"], "session_id": api.a}).status_code == 200
    assert api.c.post("/api/tasks", headers=h, json={"session_id": api.a, "title": ""}).status_code == 400
    assert api.c.post("/api/tasks/77777", headers=h, json={"session_id": api.a, "detail": "x"}).status_code == 400
    assert api.c.post("/api/tasks/abc", headers=h, json={"session_id": api.a}).status_code == 400
    assert api.c.get("/api/tasks?status=nope", headers=h).status_code == 400
    assert api.c.post("/api/claims/release", headers=h, json={"session_id": api.a, "claim_ids": ["x"]}).status_code == 400


def test_tasks_flow_and_board_text(api, tmp_path):
    h, proj = bearer(), str(tmp_path / "proj")
    r = api.c.post("/api/tasks", headers=h, json={"session_id": api.a, "config_dir": api.dir_a,
                                                 "title": "Refactor ingest", "scope": [proj]})
    ta = r.json()["task"]
    assert r.status_code == 200 and r.json()["ok"] and ta["status"] == "active" and ta["profile"] == api.pa
    r = api.c.post("/api/tasks", headers=h, json={"session_id": api.b, "config_dir": api.dir_b,
                                                 "title": "Run tests", "scope": [proj]})
    tb = r.json()["task"]
    assert r.json()["ok"] is False and tb["status"] == "queued" and r.json()["conflicts"][0]["task_id"] == ta["id"]
    rows = api.c.get("/api/tasks?status=queued,active", headers=h).json()
    assert {t["id"] for t in rows} == {ta["id"], tb["id"]}
    text = api.c.get("/api/board?format=text", headers=h)
    assert text.headers["content-type"].startswith("text/plain")
    assert "Refactor ingest" in text.text and "QUEUED" in text.text and "Capacity:" in text.text
    snap = api.c.get("/api/board", headers=h).json()
    assert {t["id"] for t in snap["open"]} == {ta["id"], tb["id"]} and snap["capacity"]["level"]
    r = api.c.post(f"/api/tasks/{tb['id']}", headers=h, json={"session_id": api.a, "status": "cancelled"})
    assert r.status_code == 400 and "belongs to" in r.json()["error"]
    r = api.c.post(f"/api/tasks/{ta['id']}", headers=h, json={"session_id": api.a, "status": "done", "result": "ok"})
    assert r.json()["task"]["status"] == "done" and len(r.json()["released"]) == 1
    r = api.c.post(f"/api/tasks/{tb['id']}", headers=h, json={"session_id": api.b, "status": "active"})
    assert r.json()["ok"] and r.json()["task"]["status"] == "active"


def test_session_end_hook_releases_claims(api, tmp_path):
    """The real hook path: POST /api/hook (X-Hub-Secret) -> worker -> alerts.record_event on the
    copy, then the board releases. A Stop does not release (claims outlive a turn)."""
    h = bearer()
    api.c.post("/api/tasks", headers=h, json={"session_id": api.a, "config_dir": api.dir_a, "title": "job",
                                             "scope": [str(tmp_path / "proj"), "chrome"]})
    hdr = hook_headers(**{"X-Hub-Profile": api.dir_a})
    api.c.post("/api/hook", headers=hdr, json={"hook_event_name": "Stop", "session_id": api.a})
    assert api.hub.drain_hooks() == 1
    assert len(api.c.get("/api/claims", headers=h).json()) == 2
    api.c.post("/api/hook", headers=hdr, json={"hook_event_name": "SessionEnd", "session_id": api.a,
                                               "reason": "prompt_input_exit"})
    assert api.hub.drain_hooks() == 1
    assert api.c.get("/api/claims", headers=h).json() == []
    t = api.c.get("/api/tasks", headers=h).json()[0]
    assert t["status"] == "cancelled"
    reasons = {r[0] for r in api.conn.execute("SELECT release_reason FROM claims").fetchall()}
    assert reasons == {"session_end"}


def test_roster_sweep_runs_after_a_good_refresh(api, tmp_path, board_db):
    """A session the roster shows as ended (its process is gone, no SessionEnd came) loses its claims
    at the next sweep. The ended session is one of the hub copy's, or one literal roster row."""
    ended = next((r for r in board_db.roster if not r["live"] and r["kind"] not in ("background", "bg")), None)
    added = None
    if ended is None:
        added = ended = {"profile": "team", "session_id": "ended-0-0000-4000-8000-000000000000"}
        api.conn.execute("INSERT INTO roster(profile, session_id, live, kind) VALUES (?, ?, false, 'interactive')",
                         [ended["profile"], ended["session_id"]])
    try:
        board.claim(api.conn, [str(tmp_path / "x")], profile=ended["profile"], session_id=ended["session_id"])
        res = api.hub.board_sweep()
        assert res["released"] == 1 and api.c.get("/api/claims", headers=bearer()).json() == []
    finally:
        if added:
            api.conn.execute("DELETE FROM roster WHERE profile = ? AND session_id = ?",
                             [added["profile"], added["session_id"]])


def test_admin_delete_is_local_bearer_only(api, tmp_path):
    h = bearer()
    t = api.c.post("/api/tasks", headers=h, json={"session_id": api.a, "title": "test row",
                                                 "scope": [str(tmp_path / "p")]}).json()["task"]
    extra = api.c.post("/api/claims", headers=h, json={"session_id": api.a, "resources": ["port:9999"]}).json()
    body = {"task_ids": [t["id"]], "claim_ids": [extra["claims"][0]["id"]]}
    assert api.c.post("/api/admin/board/delete", json=body).status_code == 401
    remote = TestClient(api.c.app, client=("100.64.0.9", 50000))
    assert remote.post("/api/admin/board/delete", json=body, headers=h).status_code == 403
    assert api.c.post("/api/admin/board/delete", json=body, headers={**h, "X-Forwarded-For": "1.2.3.4"}).status_code == 403
    assert api.c.post("/api/login", json={"passcode": PASSCODE}).status_code == 200
    assert api.c.post("/api/admin/board/delete", json=body, headers={"X-Hub-UI": "1"}).status_code == 403   # cookie
    api.c.cookies.clear()
    r = api.c.post("/api/admin/board/delete", json=body, headers=h)
    assert r.json() == {"tasks_deleted": 1, "claims_deleted": 2}
    assert api.conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0
    assert api.conn.execute("SELECT count(*) FROM claims").fetchone()[0] == 0


# ---------------------------------------------------------------------------- CLI against a real hub
@pytest.fixture
def cli_hub(board_server, board_db, monkeypatch):
    cfg = types.SimpleNamespace(port=board_server.port, api_token=board_server.token, profiles=[])
    monkeypatch.setattr(cli, "_cfg", lambda: cfg)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    return board_server


def test_cli_board_claim_release(cli_hub, board_db, capsys, tmp_path):
    proj = str(tmp_path / "proj")
    assert cli.main(["claim", proj, "--purpose", "manual edit", "--as", "alex"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("claimed #") and "label:alex" in out
    assert cli.main(["claim", proj + "\\sub", "--as", "other"]) == 1
    assert "REFUSED" in capsys.readouterr().out
    assert cli.main(["board"]) == 0
    out = capsys.readouterr().out
    assert "Coordination board" in out and "cli label:alex " in out and "manual edit" in out
    cid = board.active_claims(board_db.conn)[0]["id"]
    assert cli.main(["release", "--id", str(cid), "--as", "other"]) == 1
    assert "add --force" in capsys.readouterr().out
    assert cli.main(["release", "--as", "alex"]) == 0
    assert "released #%d" % cid in capsys.readouterr().out
    assert board.active_claims(board_db.conn) == []


def test_cli_uses_the_calling_session_id(cli_hub, board_db, capsys, monkeypatch, tmp_path):
    (_, sid, _), = real_holders(board_db, 1)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", r"C:\Users\alex\.claude-team")
    assert cli.main(["claim", "chrome", "--json"]) == 0
    c = board.active_claims(board_db.conn)[0]
    assert c["holder_session"] == sid and c["holder_profile"] == "team"


def test_cli_down(monkeypatch, capsys):
    from conftest import free_port
    cfg = types.SimpleNamespace(port=free_port(), api_token=API_TOKEN, profiles=[])
    monkeypatch.setattr(cli, "_cfg", lambda: cfg)
    for argv in (["board"], ["claim", "chrome"], ["release"]):
        assert cli.main(argv) == cli.EXIT_DOWN
        assert capsys.readouterr().out.strip() == "hub not running"
