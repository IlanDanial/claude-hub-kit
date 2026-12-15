"""Hook intake: fast enqueue, profile mapping, endpoint registration, alerts, no token leaks."""
from __future__ import annotations

import logging
import time

from test_server_fakes import LEAKY_TOKEN, client, hook_headers, make_cfg, make_hub

from hub import server

PIPE = r"\\.\pipe\LOCAL\cc-msg-0123abcd"


def test_profile_mapping_from_header():
    profiles = make_cfg().profiles
    m = server.profile_for_hook
    assert m(profiles, "") == "default"
    assert m(profiles, None) == "default"
    assert m(profiles, "$CLAUDE_CONFIG_DIR") == "default"       # not interpolated = unset
    assert m(profiles, "${CLAUDE_CONFIG_DIR}") == "default"
    assert m(profiles, r"C:\Users\alex\.claude-team") == "team"
    assert m(profiles, r"c:\users\ALEX\.claude-client\\") == "client"   # case + trailing slash
    assert m(profiles, "C:/Users/alex/.claude-personal") == "personal"
    assert m(profiles, r'"C:\Users\alex\.claude"') == "default"      # quoted, explicit default dir
    assert m(profiles, r"C:\Users\alex\.claude-foo") == "foo"        # unknown profile dir
    assert m(profiles, r"D:\elsewhere") == "unknown"


def test_profile_mapping_falls_back_to_transcript_path():
    profiles = make_cfg().profiles
    tp = r"C:\Users\alex\.claude-client\projects\C--x\abc.jsonl"
    assert server.profile_for_hook(profiles, "", tp) == "client"
    # a real header wins
    assert server.profile_for_hook(profiles, r"C:\Users\alex\.claude-team", tp) == "team"
    # .claude must not swallow .claude-team paths
    tp2 = r"C:\Users\alex\.claude-team\projects\C--x\abc.jsonl"
    assert server.profile_for_hook(profiles, "", tp2) == "team"


def test_hook_is_fast_and_queued_then_processed():
    hub = make_hub()
    c = client(hub)
    body = {"hook_event_name": "SessionStart", "session_id": "sess-1", "cwd": r"C:\x", "source": "startup"}
    t0 = time.perf_counter()
    r = c.post("/api/hook", json=body, headers=hook_headers(**{
        "X-Hub-Profile": r"C:\Users\alex\.claude-team", "X-Msg-Socket": PIPE, "X-Msg-Token": LEAKY_TOKEN,
        "X-Hub-Pid": "777"}))
    elapsed = time.perf_counter() - t0
    assert r.status_code == 200 and r.json() == {}
    assert elapsed < 0.25  # TestClient overhead included; the handler itself only enqueues
    assert hub.lib.alerts.events == []  # not processed in the request
    assert hub.drain_hooks() == 1
    assert hub.lib.roster.registered == [("team", "sess-1", 777, PIPE, LEAKY_TOKEN)]
    assert hub.lib.alerts.events == [("team", body)]


def test_hook_processed_by_worker_thread_under_lifespan():
    hub = make_hub()
    with client(hub) as c:
        r = c.post("/api/hook", json={"hook_event_name": "Stop", "session_id": "s"}, headers=hook_headers())
        assert r.status_code == 200
        deadline = time.time() + 3
        while not hub.lib.alerts.events and time.time() < deadline:
            time.sleep(0.02)
    assert hub.lib.alerts.events == [("default", {"hook_event_name": "Stop", "session_id": "s"})]


def test_any_event_with_socket_and_token_registers_once():
    hub = make_hub()
    c = client(hub)
    h = hook_headers(**{"X-Hub-Profile": r"C:\Users\alex\.claude-client", "X-Msg-Socket": PIPE,
                        "X-Msg-Token": LEAKY_TOKEN})
    for ev in ("UserPromptSubmit", "Stop", "Notification"):  # session started while the hub was down
        c.post("/api/hook", json={"hook_event_name": ev, "session_id": "late"}, headers=h)
    hub.drain_hooks()
    assert hub.lib.roster.registered == [("client", "late", None, PIPE, LEAKY_TOKEN)]  # upsert once
    # a new token for the same session (restart with resume) registers again
    c.post("/api/hook", json={"hook_event_name": "SessionStart", "session_id": "late"},
           headers={**h, "X-Msg-Token": LEAKY_TOKEN + "-v2"})
    hub.drain_hooks()
    assert len(hub.lib.roster.registered) == 2


def test_session_start_without_token_or_with_bad_socket_does_not_register():
    hub = make_hub()
    c = client(hub)
    c.post("/api/hook", json={"hook_event_name": "SessionStart", "session_id": "a"},
           headers=hook_headers(**{"X-Msg-Socket": PIPE}))
    c.post("/api/hook", json={"hook_event_name": "SessionStart", "session_id": "b"},
           headers=hook_headers(**{"X-Msg-Socket": r"C:\Windows\evil.txt", "X-Msg-Token": LEAKY_TOKEN}))
    c.post("/api/hook", json={"hook_event_name": "SessionStart", "session_id": "c"},
           headers=hook_headers(**{"X-Msg-Socket": "$CLAUDE_CODE_MESSAGING_SOCKET",
                                   "X-Msg-Token": "$CLAUDE_CODE_MESSAGING_TOKEN"}))
    hub.drain_hooks()
    assert hub.lib.roster.registered == []
    assert [e[1]["session_id"] for e in hub.lib.alerts.events] == ["a", "b", "c"]


def test_alert_from_hook_is_published_to_sse_bus():
    hub = make_hub()
    published = []
    hub.bus.publish = lambda kind, data=None: published.append((kind, data))
    c = client(hub)
    c.post("/api/hook", json={"hook_event_name": "Notification", "session_id": "s9", "message": "needs permission",
                              "notification_type": "permission_prompt"},
           headers=hook_headers(**{"X-Hub-Profile": r"C:\Users\alex\.claude-personal"}))
    hub.drain_hooks()
    kinds = [k for k, _ in published]
    assert kinds == ["hook", "alert"]
    assert published[0][1]["profile"] == "personal"
    assert published[1][1]["detail"] == "needs permission"


def test_bad_hook_bodies():
    c = client(make_hub())
    assert c.post("/api/hook", content=b"not json", headers=hook_headers()).status_code == 400
    assert c.post("/api/hook", content=b"[1,2]", headers=hook_headers()).status_code == 400
    big = b'{"x":"' + b"a" * (server.HOOK_MAX_BYTES + 10) + b'"}'
    assert c.post("/api/hook", content=big, headers=hook_headers()).status_code == 413


def test_token_never_logged_on_failure(caplog):
    hub = make_hub()

    def crash(conn, profile, sid, pid, sock, tok):
        raise RuntimeError(f"could not store token {tok} for {sock}")
    hub.lib.roster.register_endpoint = crash
    c = client(hub)
    with caplog.at_level(logging.DEBUG):
        c.post("/api/hook", json={"hook_event_name": "SessionStart", "session_id": "s"},
               headers=hook_headers(**{"X-Msg-Socket": PIPE, "X-Msg-Token": LEAKY_TOKEN}))
        hub.drain_hooks()
    assert hub.hook_status["errors"] == 1
    assert "SessionStart" in caplog.text
    assert LEAKY_TOKEN not in caplog.text


def test_hook_write_conflicts_are_retried():
    hub = make_hub()
    calls = []

    class TransactionException(Exception):
        pass

    def flaky(conn, profile, hook):
        calls.append(1)
        if len(calls) < 3:
            raise TransactionException("Conflict on tuple deletion")
        return None
    hub.lib.alerts.record_event = flaky
    c = client(hub)
    c.post("/api/hook", json={"hook_event_name": "Stop", "session_id": "s"}, headers=hook_headers())
    hub.drain_hooks()
    assert len(calls) == 3 and hub.hook_status["processed"] == 1
