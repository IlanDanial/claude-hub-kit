"""API surface: sessions (no secret leaks), alerts, digest, search, send/new, transcript + stats
SQL against DATA's real schema, SSE, static UI and icons."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from test_server_fakes import API_TOKEN, HOOK_SECRET, LEAKY_TOKEN, bearer, client, make_hub

from hub import server
from hub.stamp import UNKNOWN_LINE


def test_sessions_never_leak_tokens_or_sockets():
    hub = make_hub()
    hub.redactor.add(LEAKY_TOKEN)  # as if it had arrived in an X-Msg-Token header
    c = client(hub)
    r = c.get("/api/sessions?days=7", headers=bearer())
    assert r.status_code == 200
    text = r.text
    assert LEAKY_TOKEN not in text and API_TOKEN not in text and HOOK_SECRET not in text
    assert "cc-msg-abc" not in text
    rows = r.json()
    assert isinstance(rows, list) and len(rows) == 2
    for row in rows:
        assert "token" not in row and "socket_path" not in row
    team = next(x for x in rows if x["profile"] == "team")
    assert team["endpoint"] == {"pid": 4242}
    assert team["ui_state"] == "working"
    assert "[redacted]" in team["last_text"]
    assert next(x for x in rows if x["profile"] == "default")["ui_state"] == "ended"


def test_env_style_token_redacted_even_when_unknown():
    hub = make_hub()  # LEAKY_TOKEN not registered: the env-style pattern still catches it
    rows = client(hub).get("/api/sessions", headers=bearer()).json()
    assert LEAKY_TOKEN not in json.dumps(rows)


def test_scrub_keeps_token_counts():
    data = {"input_tokens": 5, "tokens": 9, "cache_read_tokens": 1, "token": "x", "msgToken": "y",
            "hook_secret": "z", "passcode_hash": "h", "nested": [{"api_key": "k", "output_tokens": 3}]}
    assert server.scrub(data) == {"input_tokens": 5, "tokens": 9, "cache_read_tokens": 1,
                                  "nested": [{"output_tokens": 3}]}


def test_ui_state_mapping():
    assert server.ui_state({"live": True, "status": "busy"}) == "working"
    assert server.ui_state({"live": True, "status": "idle"}) == "idle"
    assert server.ui_state({"live": True, "status": "idle", "needs_attention": True}) == "needs_you"
    assert server.ui_state({"live": True, "status": "waiting"}) == "needs_you"
    assert server.ui_state({"live": False, "status": "busy"}) == "ended"


def test_jsonify_marks_naive_timestamps_as_utc():
    out = server.jsonify({"ts": datetime(2026, 12, 11, 10, 0, 0), "big": 2 ** 63, "nan": float("nan"),
                          "aware": datetime(2026, 12, 11, 12, 0, tzinfo=timezone(timedelta(hours=2)))})
    assert out == {"ts": "2026-12-11T10:00:00Z", "big": str(2 ** 63), "nan": None, "aware": "2026-12-11T10:00:00Z"}


def test_parse_since():
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    two_h = server.parse_since("2h")
    assert two_h.tzinfo is None and abs((now - two_h).total_seconds() - 7200) < 5
    assert server.parse_since("2026-12-11T10:00:00Z") == datetime(2026, 12, 11, 10, 0)
    assert server.parse_since("2026-12-11T12:00:00+02:00") == datetime(2026, 12, 11, 10, 0)
    assert server.parse_since("") is None
    with pytest.raises(ValueError):
        server.parse_since("yesterday-ish")


def test_digest_is_text_plain():
    hub = make_hub()
    c = client(hub)
    r = c.get("/api/digest?since=2h", headers=bearer())
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    assert r.text.startswith("digest fixture (since 2h)")
    # the digest gets the configured profile ids, so its per-account line can name every account
    assert hub.lib.alerts.digest_profiles == ["default", "personal", "team", "client"]
    assert c.get("/api/digest?since=bogus", headers=bearer()).status_code == 400


def test_alerts_list_ack_and_ack_all():
    hub = make_hub()
    c = client(hub)
    rows = c.get("/api/alerts?since=2h&unread=1", headers=bearer()).json()
    assert [a["id"] for a in rows] == [1, 2]
    call = hub.lib.alerts.calls[-1]
    assert call["unread_only"] is True and isinstance(call["since"], datetime) and call["since"].tzinfo is None
    assert rows[0]["ts"] == "2026-12-11T10:00:00"  # strings pass through untouched
    assert c.post("/api/alerts/1/ack", headers=bearer()).json() == {"ok": True}
    assert hub.lib.alerts.acked == [1]
    assert c.post("/api/alerts/ack-all", headers=bearer()).json() == {"ok": True, "acked": 1}
    assert hub.lib.alerts.acked == [1, 2]
    assert c.get("/api/alerts?since=nonsense", headers=bearer()).status_code == 400


def test_search():
    hub = make_hub()
    c = client(hub)
    assert c.get("/api/search?q=", headers=bearer()).json() == []
    rows = c.get("/api/search?q=duckdb&profile=team&limit=5", headers=bearer()).json()
    assert rows[0]["snippet"] == "found duckdb"
    assert hub.lib.search.calls[-1] == ("duckdb", "team", 5)
    hub.lib.search.fail = True
    assert c.get("/api/search?q=x", headers=bearer()).status_code == 503


def test_send_validates_and_redacts_result():
    hub = make_hub()
    hub.redactor.add(LEAKY_TOKEN)
    c = client(hub)
    sid = "11111111-aaaa-bbbb-cccc-000000000001"
    assert c.post(f"/api/sessions/nope/{sid}/send", json={"text": "hi"}, headers=bearer()).status_code == 400
    assert c.post(f"/api/sessions/team/{sid}/send", json={"text": "  "}, headers=bearer()).status_code == 400
    assert c.post("/api/sessions/team/--evil/send", json={"text": "hi"}, headers=bearer()).status_code == 400
    r = c.post(f"/api/sessions/team/{sid}/send", json={"text": "hello there"}, headers=bearer())
    assert r.status_code == 200 and r.json()["ok"] is True and r.json()["via"] == "pipe"
    assert LEAKY_TOKEN not in r.text
    assert hub.lib.messaging.sent == [("team", sid, UNKNOWN_LINE + "\nhello there")]


def test_send_failure_has_error_message():
    hub = make_hub()
    hub.lib.messaging.send = lambda conn, p, s, t: {"ok": False, "via": "resume", "detail": "claude exited 1"}
    hub.auth["default"] = {"logged_in": False, "checked": 0}
    r = client(hub).post("/api/sessions/default/22222222-aaaa-bbbb-cccc-000000000002/send",
                         json={"text": "x"}, headers=bearer())
    assert r.status_code == 502
    assert r.json()["error"].startswith("claude exited 1") and "not signed in" in r.json()["error"]




def test_profiles_and_cwds(tmp_path):
    hub = make_hub()
    hub.lib.roster.rows[0]["cwd"] = str(tmp_path)
    hub.auth["team"] = {"logged_in": True, "checked": 0}
    c = client(hub)
    profs = c.get("/api/profiles", headers=bearer()).json()
    assert [p["id"] for p in profs] == ["default", "personal", "team", "client"]     # config.json order
    assert {p["id"]: p["logged_in"] for p in profs}["team"] is True
    assert {p["id"]: p["logged_in"] for p in profs}["default"] is None
    cwds = c.get("/api/cwds?profile=team", headers=bearer()).json()
    assert cwds == [{"cwd": str(tmp_path), "last_activity": "2026-12-11T10:00:00"}]


# ----------------------------------------------------------------- real schema (DATA's hub/db.py)

@pytest.fixture()
def real_db():
    db = pytest.importorskip("hub.db")
    conn = db.open_db(":memory:")
    yield conn
    conn.close()


def _msg(conn, i, ts, role="assistant", type_="text", text="t", sid="S1", profile="team", tool_use_id=None):
    conn.execute("INSERT INTO messages (id, profile, session_id, uuid, ts, role, type, text, tool_use_id) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", [i, profile, sid, f"u{i}", ts, role, type_, text, tool_use_id])


def test_transcript_paging_against_real_schema(real_db):
    base = datetime(2026, 12, 11, 9, 0, 0)
    for i in range(1, 8):
        _msg(real_db, i, base + timedelta(minutes=i), text=f"m{i}")
    _msg(real_db, 50, base + timedelta(minutes=7), text="same-ts")  # same ts as m7, later seq
    _msg(real_db, 99, base, sid="OTHER")
    _msg(real_db, 98, base, profile="default")
    hub = make_hub(conn=real_db)
    c = client(hub)
    r = c.get("/api/sessions/team/S1/transcript?limit=3", headers=bearer()).json()
    assert [m["text"] for m in r["messages"]] == ["m6", "m7", "same-ts"]
    assert r["has_more"] is True
    assert r["messages"][0]["ts"] == "2026-12-11T09:06:00Z"
    first = r["messages"][1]  # page before m7 by (ts, seq)
    r2 = c.get(f"/api/sessions/team/S1/transcript?limit=10&before={first['ts']}&before_seq={first['seq']}",
               headers=bearer()).json()
    assert [m["text"] for m in r2["messages"]] == ["m1", "m2", "m3", "m4", "m5", "m6"]
    assert r2["has_more"] is False
    assert set(r2["messages"][0]) >= {"uuid", "seq", "ts", "role", "type", "text", "tool_name", "tool_use_id", "is_error"}
    assert c.get("/api/sessions/team/S1/transcript?before=junk", headers=bearer()).status_code == 400
    assert c.get("/api/sessions/team/bad%20id/transcript", headers=bearer()).status_code == 400


def test_stats_against_real_schema(real_db):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    real_db.execute("INSERT INTO usage (id, profile, response_id, ts, input_tokens, output_tokens, cost_usd) "
                    "VALUES (1, 'team', 'r1', ?, 100, 50, 1.25), (2, 'team', 'r2', ?, 10, 5, 0.75), "
                    "(3, 'default', 'r3', ?, 1, 1, 0.5), (4, 'team', 'r4', ?, 1, 1, 9.0)",
                    [now, now, now - timedelta(days=1), now - timedelta(days=60)])
    real_db.execute("INSERT INTO transcripts (path, profile, bytes_done, size) VALUES ('a', 'team', 100, 100), "
                    "('b', 'team', 50, 200)")
    real_db.execute("INSERT INTO sessions (profile, session_id, is_subagent) VALUES ('team', 'S1', false), "
                    "('team', 'A1', true)")
    hub = make_hub(conn=real_db)
    hub.ingest_status["last"] = {"bytes_pending": 150, "files_pending": 1, "complete": False}
    st = client(hub).get("/api/stats", headers=bearer()).json()
    assert st["progress"]["bytes_done"] == 150 and st["progress"]["bytes_total"] == 300
    assert st["progress"]["percent"] == pytest.approx(50.0)
    assert st["progress"]["files_done"] == 1 and st["progress"]["files_total"] == 2
    assert st["counts"]["sessions"] == 1 and st["counts"]["subagents"] == 1
    assert len(st["day_list"]) == 14
    team_today = [d for d in st["daily"] if d["profile"] == "team"]
    assert len(team_today) == 1 and team_today[0]["cost_usd"] == pytest.approx(2.0)
    assert team_today[0]["input_tokens"] == 110 and team_today[0]["day"] in st["day_list"]
    tot = {t["profile"]: t for t in st["totals"]}
    assert tot["team"]["cost_usd_30d"] == pytest.approx(2.0) and tot["team"]["cost_usd_all"] == pytest.approx(11.0)


# ----------------------------------------------------------------- SSE

def test_events_stream_requires_auth_and_says_hello():
    hub = make_hub()
    c = client(hub)
    assert c.get("/api/events").status_code == 401
    hub.begin_shutdown()  # makes the (otherwise endless) stream finish after the greeting
    r = c.get("/api/events", headers=bearer())
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    assert "event: hello" in r.text and '"unread": 2' in r.text


def test_event_bus_delivers_scrubbed_events():
    hub = make_hub()
    hub.redactor.add(LEAKY_TOKEN)

    async def run():
        q = hub.bus.subscribe(asyncio.get_running_loop())
        hub.bus.publish("alert", {"id": 1, "token": "x", "detail": "has " + LEAKY_TOKEN})
        kind, data = await asyncio.wait_for(q.get(), 2)
        return kind, json.loads(data)
    kind, data = asyncio.run(run())
    assert kind == "alert" and data == {"id": 1, "detail": "has [redacted]"}


# ----------------------------------------------------------------- UI shell

def test_static_shell_manifest_sw_and_icons():
    c = client(make_hub())
    html = c.get("/").text
    assert 'rel="manifest"' in html and "/static/app.js" in html
    m = c.get("/manifest.webmanifest")
    assert m.headers["content-type"].startswith("application/manifest+json")
    assert m.json()["display"] == "standalone"
    sw = c.get("/sw.js")
    assert sw.headers["service-worker-allowed"] == "/"
    for path in ("/static/app.js", "/static/app.css", "/static/icon.svg"):
        assert c.get(path).status_code == 200, path
    png = c.get("/icon-192.png")
    assert png.status_code == 200 and png.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert c.get("/icon-180.png").content[:4] == b"\x89PNG"
    assert c.get("/icon-7.png").status_code == 404


# ----------------------------------------------------------------- capacity (recommendation, not a cap)

def test_capacity_endpoint_stats_and_new_session(tmp_path):
    from test_server_dispatch_stubs import StubDispatch
    hub = make_hub()
    hub.lib.dispatch = StubDispatch()  # never runs claude
    c = client(hub)
    cap = c.get("/api/capacity", headers=bearer()).json()
    assert cap["level"] == "ok" and cap["recommended_additional_sessions"] == 9
    assert c.get("/api/stats", headers=bearer()).json()["capacity"]["level"] == "ok"
    hub.lib.capacity.level = "critical"
    hub.capacity_tick()
    r = c.post("/api/sessions/new", json={"profile": "team", "cwd": str(tmp_path), "prompt": "x"}, headers=bearer())
    assert r.status_code == 200  # critical is advice, never a refusal
    assert r.json()["capacity"]["level"] == "critical"


def test_capacity_critical_alerts_once_per_30_minutes():
    hub = make_hub()
    published = []
    hub.bus.publish = lambda kind, data=None: published.append((kind, data))
    caps = hub.lib.capacity
    n0 = len(hub.lib.alerts.alerts)
    caps.level = "ok"
    hub.capacity_tick()
    caps.level = "critical"
    hub.capacity_tick()
    hub.capacity_tick()                     # still critical: no repeat
    caps.level = "tight"
    hub.capacity_tick()
    caps.level = "critical"
    hub.capacity_tick()                     # back to critical within 30 min: no repeat
    new = hub.lib.alerts.alerts[n0:]
    assert [a["kind"] for a in new] == ["capacity_critical"]
    assert new[0]["profile"] == "hub" and new[0]["session_id"] is None
    assert [k for k, _ in published].count("alert") == 1
    assert [d["level"] for k, d in published if k == "capacity"] == ["ok", "critical", "tight", "critical"]
    hub._cap_alert_at -= server.CAPACITY_ALERT_GAP + 1   # 30 minutes later
    caps.level = "ok"
    hub.capacity_tick()
    caps.level = "critical"
    hub.capacity_tick()
    assert [a["kind"] for a in hub.lib.alerts.alerts[n0:]] == ["capacity_critical", "capacity_critical"]


def test_capacity_failure_is_reported_not_raised():
    hub = make_hub()

    def fail(use_cache=True):
        raise OSError("no powershell")
    hub.lib.capacity.recommend = fail
    cap = client(hub).get("/api/capacity", headers=bearer()).json()
    assert cap["level"] == "unknown" and "OSError" in cap["advice"]


def test_post_alert_creates_needs_user_notice():
    hub = make_hub()
    c = client(hub)
    assert c.post("/api/alerts", json={"title": ""}, headers=bearer()).status_code == 400
    r = c.post("/api/alerts", json={"title": "Nightly backup finished", "detail": "see backup.log"},
               headers=bearer())
    assert r.status_code == 200 and r.json()["ok"]
    a = r.json()["alert"]
    assert a["kind"] == "notice" and a["profile"] == "hub" and a["needs_user"] is True
    assert c.post("/api/alerts", json={"title": "x"}).status_code in (401, 403)   # auth required
