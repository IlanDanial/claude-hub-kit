"""hub.alerts: hook events -> alerts, resolution, ack, digest layout.

The hook payloads follow Claude Code's hook JSON (hook_event_name, session_id, cwd,
notification_type, ...); they are inputs for the rules, not fabricated session data."""
import json
from datetime import timedelta

import pytest

from hub import alerts, ingest
from test_data_support import (SID, assistant, jl, open_db, profile, project_dir, text,
                               user)

S2 = "99999999-2222-4333-8444-555555555555"


def hook(event, sid=SID, **kw):
    return {"hook_event_name": event, "session_id": sid, "cwd": "C:\\work\\demo",
            "transcript_path": "C:\\x\\%s.jsonl" % sid, **kw}


def test_notification_alert_dedupe_and_resolve(tmp_path):
    conn = open_db(tmp_path)
    a = alerts.record_event(conn, "p1", hook("Notification", notification_type="permission_prompt",
                                             message="Claude needs your permission to use" + " Edit"))
    assert a and a["kind"] == "permission_prompt" and a["needs_user"] and not a["acked"]
    # the same prompt again: no second alert
    assert alerts.record_event(conn, "p1", hook("Notification",
                                                notification_type="permission_prompt",
                                                message="again")) is None
    assert len(alerts.list_alerts(conn)) == 1
    # an old client without notification_type: inferred from the message
    b = alerts.record_event(conn, "p1", hook("Notification", sid=S2,
                                             message="Claude is waiting for your input"))
    assert b and b["kind"] == "idle_prompt"
    # the user answers: resolved
    alerts.record_event(conn, "p1", hook("UserPromptSubmit", prompt="yes go"))
    rows = {r["session_id"]: r for r in alerts.list_alerts(conn)}
    assert rows[SID]["resolved"] and not rows[S2]["resolved"]
    # ack
    alerts.ack(conn, rows[S2]["id"])
    assert [r["session_id"] for r in alerts.list_alerts(conn, unread_only=True)] == [SID]
    assert conn.execute("SELECT count(*) FROM hook_events").fetchone()[0] == 4


def test_stop_failure_session_end_and_long_turn(tmp_path, monkeypatch):
    conn = open_db(tmp_path)
    assert alerts.record_event(conn, "p1", hook("Stop")) is None     # no prompt seen yet
    f = alerts.record_event(conn, "p1", hook("StopFailure", error="rate_limit"))
    assert f["kind"] == "stop_failure" and f["detail"] == "rate_limit"
    assert alerts.record_event(conn, "p1", hook("SessionEnd", reason="prompt_input_exit")) \
        is None
    e = alerts.record_event(conn, "p1", hook("SessionEnd", sid=S2, reason="crash",
                                             error="crash"))
    assert e["kind"] == "session_error"
    monkeypatch.setattr(alerts, "LONG_TURN_S", 0)
    alerts.record_event(conn, "p1", hook("UserPromptSubmit", sid=S2, prompt="long job"))
    d = alerts.record_event(conn, "p1", hook("Stop", sid=S2,
                                             last_assistant_message="All 40 files migrated."))
    assert d["kind"] == "long_turn_done" and not d["needs_user"]
    assert d["title"].startswith("Finished after") and "40 files" in d["detail"]


def test_secrets_are_not_stored(tmp_path):
    conn = open_db(tmp_path)
    alerts.record_event(conn, "p1", hook("SessionStart", source="startup",
                                         messaging_token="SECRET-VALUE",
                                         nested={"apiKey": "SECRET2", "ok": 1}))
    data = conn.execute("SELECT data FROM hook_events").fetchone()[0]
    assert "SECRET" not in data and json.loads(data)["nested"]["ok"] == 1


def test_list_alerts_since(tmp_path):
    conn = open_db(tmp_path)
    alerts.record_event(conn, "p1", hook("StopFailure", error="x"))
    conn.execute("UPDATE alerts SET ts = ts - INTERVAL 3 HOUR")
    alerts.record_event(conn, "p1", hook("StopFailure", sid=S2, error="y"))
    assert len(alerts.list_alerts(conn, since="1h")) == 1
    assert len(alerts.list_alerts(conn, since="4h")) == 2
    since = alerts._now() - timedelta(hours=2)
    assert len(alerts.list_alerts(conn, since=since)) == 1
    assert len(alerts.list_alerts(conn, since=since.isoformat() + "Z")) == 1


def test_digest_layout(tmp_path):
    prof = profile(tmp_path, "p1")
    now = alerts._now()
    ts = (now - timedelta(minutes=10)).isoformat() + "Z"
    (project_dir(prof) / (SID + ".jsonl")).write_bytes(jl(
        user("u1", "Migrate the billing tables", ts=ts),
        assistant("a1", "msg_1", [text("Migration finished; 12 tables moved.")], ts=ts)))
    (project_dir(prof) / (S2 + ".jsonl")).write_bytes(jl(
        user("v1", "Write the release notes", ts=ts, sid=S2)))
    conn = open_db(tmp_path)
    ingest.ingest_all(conn, [prof], desktop_dirs=[])
    # S2's process is running (as the roster would record it): the digest takes each session's
    # state from roster.list_sessions, and a session with no live process can't be showing a prompt
    conn.execute("INSERT INTO roster(profile, session_id, pid, live, kind, status, source, seen_at) "
                 "VALUES ('p1', ?, 4242, TRUE, 'interactive', 'idle', 'file', (now() AT TIME ZONE 'UTC'))",
                 [S2])
    alerts.record_event(conn, "p1", hook("Notification", sid=S2,
                                         notification_type="permission_prompt",
                                         message="Claude needs your permission to use" + " NotebookEdit"))
    out = alerts.digest(conn, "1h")
    assert out.startswith("Claude Hub digest, last 1h")
    assert "NEEDS YOU: 1 item" in out and "== p1 ==" in out
    i_needs = out.index("Write the release notes")
    i_other = out.index("Migrate the billing tables")
    assert i_needs < i_other                          # needs-you session first
    assert "NEEDS YOU" in out[i_needs:i_other] and "use NotebookEdit" in out[i_needs:i_other]
    assert "Migration finished" in out and "tokens:" in out and "ALL PROFILES" in out
    assert "Engine" not in out                        # the digest has no engine section any more
    # the per-account line: the accounts that have sessions; with the configured profile ids
    # (what the server passes) an account without any session is named too, with a zero
    assert "Open (not ended) per account: p1 1." in out
    named = alerts.digest(conn, "1h", profiles=["p1", "p2"])
    assert "Open (not ended) per account: p1 1, p2 0." in named
    assert "no activity" in alerts.digest(open_db(tmp_path / "empty"), "1h")


def test_notices_without_a_session(tmp_path):
    """A hub notice (the hub's own alert, or one posted to POST /api/alerts) has no session. An open
    one of the same kind is refreshed, not doubled; dedupe=False always adds (a caller with its own
    ids); the digest counts and lists them under their sender."""
    conn = open_db(tmp_path)
    a = alerts.add_alert(conn, "hub", None, "notice", True, "Disk is almost full", "2 GB left")
    assert a and a["session_id"] is None and a["needs_user"]
    assert alerts.add_alert(conn, "hub", None, "notice", True, "Disk is almost full", "1 GB left") is None
    assert [r["detail"] for r in alerts.list_alerts(conn)] == ["1 GB left"]
    b = alerts.add_alert(conn, "hub", None, "notice", True, "Backup finished", "see backup.log", dedupe=False)
    assert b and b["id"] != a["id"] and len(alerts.list_alerts(conn, unread_only=True)) == 2
    out = alerts.digest(conn, "1h")
    assert "NEEDS YOU: 2 items" in out and "== hub ==" in out
    assert "Disk is almost full" in out and "Backup finished" in out
    assert not hasattr(alerts, "ENGINE_PROFILE") and not hasattr(alerts, "_engine_section")


def test_parse_since():
    now = alerts._now()
    assert abs((now - alerts.parse_since("2h")).total_seconds() - 7200) < 5
    assert alerts.parse_since("2026-12-01T10:00:00Z").hour == 10
    assert alerts.parse_since(None) is None
    with pytest.raises(ValueError):
        alerts.parse_since("yesterday-ish")
