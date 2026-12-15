"""hub.roster and hub.messaging (no session is touched: the pipe test talks to a named pipe
this test creates; profiles are temp folders). One test, with CLAUDE_HUB_LIVE=1 only, runs a
read-only roster refresh over the Claude folders of whoever runs the tests."""
import ctypes
import json
import os
import secrets
import subprocess
import sys
import threading
from ctypes import wintypes as wt
from datetime import datetime, timedelta, timezone

import pytest

import conftest
from hub import config, messaging, roster
from test_data_support import SID, jl, open_db, profile, project_dir, user

win = pytest.mark.skipif(sys.platform != "win32", reason="Windows named pipes")
PIPE = "\\\\.\\pipe\\LOCAL\\cc-msg-" + "ab" * 16


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _roster_row(conn, prof, sid, pid, live, socket=None, kind="interactive", status="idle",
                state=None):
    conn.execute("INSERT INTO roster(profile, session_id, pid, live, kind, status, state, cwd, "
                 "name, started_at, status_at, socket_path, source, seen_at) VALUES "
                 "(?, ?, ?, ?, ?, ?, ?, 'C:\\x', 'n', ?, ?, ?, 'file', ?)",
                 [prof, sid, pid, live, kind, status, state, _now(), _now(), socket, _now()])


def test_pid_alive():
    assert roster.pid_alive(os.getpid())
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    assert not roster.pid_alive(p.pid)
    assert not roster.pid_alive(None) and not roster.pid_alive(-5)


def test_session_files_never_open_key_files(tmp_path, monkeypatch):
    prof = profile(tmp_path)
    d = prof.config_dir / "sessions"
    d.mkdir()
    (d / "4242.json").write_text(json.dumps({
        "pid": 4242, "sessionId": SID, "cwd": "C:\\x", "kind": "interactive", "status": "idle",
        "messagingSocketPath": PIPE, "other": "dropped"}))
    (d / "4242.deadbeef.key").write_text("must never be read")
    (d / "notes.json").write_text("{}")
    opened = []
    real_open = open

    def spy(path, *a, **kw):
        opened.append(str(path))
        return real_open(path, *a, **kw)
    monkeypatch.setattr(roster, "open", spy, raising=False)
    rows = roster.read_session_files(prof)
    assert len(rows) == 1 and rows[0]["pid"] == 4242 and "other" not in rows[0]
    assert opened == [str(d / "4242.json")]


def test_run_agents_never_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "claude_exe", lambda: [str(tmp_path / "missing.exe")])
    rows, err = roster.run_agents(profile(tmp_path))
    assert rows == [] and err


def test_register_endpoint_idempotent_and_validated(tmp_path):
    conn = open_db(tmp_path)
    roster.register_endpoint(conn, "p1", SID, 123, PIPE, "tok-1")
    at = conn.execute("SELECT registered_at FROM endpoints").fetchone()[0]
    roster.register_endpoint(conn, "p1", SID, 123, PIPE, "tok-1")     # unchanged: no write
    assert conn.execute("SELECT registered_at FROM endpoints").fetchone()[0] == at
    roster.register_endpoint(conn, "p1", SID, 124, PIPE, "tok-2")
    assert conn.execute("SELECT pid, token FROM endpoints").fetchone() == (124, "tok-2")
    roster.register_endpoint(conn, "p1", "other", 1, "\\\\.\\pipe\\evil", "t")
    roster.register_endpoint(conn, "p1", "other", 1, PIPE, None)
    assert conn.execute("SELECT count(*) FROM endpoints").fetchone()[0] == 1


def test_list_sessions_send_via_and_attention(tmp_path):
    prof = profile(tmp_path, "p1")
    ts = (_now() - timedelta(hours=1)).isoformat() + "Z"
    s_pipe, s_view, s_dead, s_old = (SID, SID[:-1] + "1", SID[:-1] + "2", SID[:-1] + "3")
    for sid in (s_pipe, s_view, s_dead):
        (project_dir(prof) / (sid + ".jsonl")).write_bytes(jl(
            user("u-" + sid, "Task for " + sid[-1], ts=ts, sid=sid)))
    (project_dir(prof) / (s_old + ".jsonl")).write_bytes(jl(
        user("u-old", "ancient", ts="2026-01-01T00:00:00Z", sid=s_old)))
    conn = open_db(tmp_path)
    from hub import alerts, ingest
    ingest.ingest_all(conn, [prof], desktop_dirs=[])
    me = os.getpid()
    _roster_row(conn, "p1", s_pipe, me, True, PIPE)
    _roster_row(conn, "p1", s_view, me, True, PIPE.replace("ab", "cd"))
    _roster_row(conn, "p1", s_dead, None, False)
    roster.register_endpoint(conn, "p1", s_pipe, me, PIPE, "tok")
    alerts.record_event(conn, "p1", {"hook_event_name": "Notification", "session_id": s_view,
                                     "notification_type": "permission_prompt",
                                     "message": "Claude needs your permission to use" + " Grep"})
    rows = {r["session_id"]: r for r in roster.list_sessions(conn, 7)}
    assert set(rows) == {s_pipe, s_view, s_dead}            # the old one is out of range
    assert (rows[s_pipe]["send_via"], rows[s_pipe]["can_send"]) == ("pipe", True)
    assert (rows[s_view]["send_via"], rows[s_view]["can_send"]) == ("none", False)
    assert (rows[s_dead]["send_via"], rows[s_dead]["can_send"]) == ("resume", True)
    assert rows[s_view]["needs_attention"] and rows[s_view]["attention_reason"] == \
        "permission_prompt"
    assert not rows[s_pipe]["needs_attention"]
    assert rows[s_pipe]["title"] == "Task for " + s_pipe[-1]
    assert "token" not in json.dumps(rows, default=str)
    first = roster.list_sessions(conn, 7)[0]
    assert first["session_id"] == s_view                     # needs-you sorts first
    assert roster.get_session(conn, "p1", s_old)["title"] == "ancient"
    assert len(roster.list_sessions(conn, 400)) == 4


def test_refresh_without_the_claude_program(tmp_path, monkeypatch):
    """No claude program on the PC (or it fails): refresh still returns what the session files
    say, records the error per profile and never raises. The profiles are whatever is passed in."""
    monkeypatch.setattr(config, "claude_exe", lambda: [str(tmp_path / "missing.exe")])
    one, two = profile(tmp_path, "solo"), profile(tmp_path, "second-account")
    d = one.config_dir / "sessions"
    d.mkdir()
    (d / ("%d.json" % os.getpid())).write_text(json.dumps({
        "pid": os.getpid(), "sessionId": SID, "cwd": "C:\\x", "kind": "interactive", "status": "idle"}))
    conn = open_db(tmp_path)
    rows = roster.refresh(conn, [one, two])
    assert [(r["profile"], r["session_id"], r["live"], r["status"]) for r in rows] == [("solo", SID, True, "idle")]
    errors = json.loads(conn.execute("SELECT value FROM meta WHERE key = 'roster_errors'").fetchone()[0])
    assert set(errors) == {"solo", "second-account"}
    assert conn.execute("SELECT count(*) FROM roster").fetchone()[0] == 1
    assert roster.refresh(conn, []) == []                       # no profiles at all is fine too


def test_desktop_titles_attach_by_session_id_whatever_the_profile_is_called(tmp_path):
    """The desktop app's record of a session (title, status) is matched on the session id; the
    profile of the standard folder need not be called "default"."""
    conn = open_db(tmp_path)
    _roster_row(conn, "main", SID, os.getpid(), True)
    conn.execute("UPDATE roster SET name = NULL")
    conn.execute("INSERT INTO desktop_sessions(cli_session_id, local_id, title, status_category, needs_action) "
                 "VALUES (?, 'local_1', 'Tidy the garden notes', 'blocked', 'Approve the edit?')", [SID])
    row = roster.get_session(conn, "main", SID)
    assert row["name"] == "Tidy the garden notes" and row["title"] == "Tidy the garden notes"
    assert (row["ui_state"], row["ui_reason"], row["desktop_status"]) == ("needs_you", "desktop_blocked", "blocked")
    assert row["attention_detail"] == "Approve the edit?"


@pytest.mark.skipif(not conftest.LIVE, reason="set CLAUDE_HUB_LIVE=1 for the read-only refresh over this PC's Claude folders")
def test_live_refresh_over_this_pcs_profiles(tmp_path, real_env):
    """Read-only: runs `claude agents --json --all` and reads sessions/*.json of every Claude
    folder of whoever runs the tests. Never fails, whatever their state."""
    profiles = conftest.real_profiles()
    if not profiles:
        pytest.skip("no Claude data on this PC")
    conn = open_db(tmp_path)
    rows = roster.refresh(conn, profiles)
    assert isinstance(rows, list)
    for r in rows:
        assert r["profile"] in {p.id for p in profiles} and r["session_id"]
    assert conn.execute("SELECT count(*) FROM roster").fetchone()[0] == len(rows)
    listed = roster.list_sessions(conn, 1)
    assert all(r["send_via"] in ("pipe", "resume", "none") for r in listed)


# ---- messaging ------------------------------------------------------------------------
def test_frames():
    raw = messaging.frames("t0k", 'say "hi"\nplease')
    a, u, rest = raw.split(b"\n")
    assert rest == b""
    assert json.loads(a) == {"type": "auth", "token": "t0k"}
    assert json.loads(u) == {"type": "user", "message": {"role": "user",
                                                         "content": 'say "hi"\nplease'}}


@win
def test_pipe_send_protocol():
    """A local pipe server stands in for the session's inbox and records the bytes."""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateNamedPipeW.restype = wt.HANDLE
    k32.CreateNamedPipeW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD,
                                     wt.DWORD, wt.DWORD, ctypes.c_void_p]
    k32.ConnectNamedPipe.argtypes = [wt.HANDLE, ctypes.c_void_p]
    k32.ReadFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD),
                             ctypes.c_void_p]
    k32.CloseHandle.argtypes = [wt.HANDLE]
    name = "\\\\.\\pipe\\LOCAL\\cc-msg-" + secrets.token_hex(16)
    h = k32.CreateNamedPipeW(name, 3, 0, 1, 65536, 65536, 0, None)   # duplex, byte mode
    assert h and h != wt.HANDLE(-1).value
    got = bytearray()

    def serve():
        k32.ConnectNamedPipe(h, None)
        buf = ctypes.create_string_buffer(65536)
        n = wt.DWORD()
        while k32.ReadFile(h, buf, 65536, ctypes.byref(n), None) and n.value:
            got.extend(buf.raw[:n.value])

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    res = messaging.pipe_send(name, "tok-xyz", "Reply with the single word PONG.")
    t.join(5)
    k32.CloseHandle(h)
    assert res["ok"], res
    lines = bytes(got).split(b"\n")
    assert json.loads(lines[0]) == {"type": "auth", "token": "tok-xyz"}
    assert json.loads(lines[1])["message"]["content"] == "Reply with the single word PONG."
    assert "tok-xyz" not in json.dumps(res)


def test_pipe_send_refuses_other_paths():
    assert not messaging.pipe_send("C:\\Windows\\notepad.exe", "t", "x")["ok"]
    assert not messaging.pipe_send("\\\\.\\pipe\\LOCAL\\cc-msg-" + "0" * 32, "t", "x")["ok"]


def _cfg(tmp_path):
    return config.Config(profiles=[profile(tmp_path, "personal"), config.default_profile()],
                         data_dir=tmp_path, db_path=tmp_path / "hub.duckdb")


def test_send_validation(tmp_path):
    conn = open_db(tmp_path)
    cfg = _cfg(tmp_path)
    assert messaging.send(conn, "nope", SID, "hi", cfg=cfg)["detail"] == "unknown profile"
    assert messaging.send(conn, "personal", "../../x", "hi", cfg=cfg)["detail"] == "bad session id"
    assert messaging.send(conn, "personal", SID, "  ", cfg=cfg)["detail"] == "empty message"
    assert messaging.send(conn, "personal", SID, "x" * (messaging.MAX_TEXT + 1), cfg=cfg)["ok"] is False
    assert messaging.send(conn, "personal", SID, "hi", cfg=cfg)["detail"] == "unknown session"
    _roster_row(conn, "personal", SID, os.getpid(), True, PIPE)
    r = messaging.send(conn, "personal", SID, "hi", cfg=cfg)
    assert r == {"ok": False, "via": "none", "detail": r["detail"]} and "view only" in r["detail"]
    # without cfg the profiles come from config.json: here the single default profile
    assert messaging.send(conn, "personal", SID, "hi")["detail"] == "unknown profile"
    assert messaging.send(conn, "default", SID, "hi")["detail"] == "unknown session"


def test_start_validation(tmp_path):
    cfg = _cfg(tmp_path)
    assert messaging.start("nope", str(tmp_path), "x", cfg=cfg)["ok"] is False
    assert messaging.start("personal", str(tmp_path / "missing"), "x", cfg=cfg)["detail"] == \
        "folder not found"
    assert messaging.start("personal", str(tmp_path), " ", cfg=cfg)["detail"] == "empty prompt"
    assert messaging.start("personal", str(tmp_path), "x", permission_mode="yolo", cfg=cfg)["ok"] is False


def test_signed_out_account_is_reported(monkeypatch, tmp_path):
    monkeypatch.setattr(messaging, "logged_in", lambda p: (False, "not logged in for the CLI"))
    for pid in ("default", "personal"):
        r = messaging.start(pid, str(tmp_path), "hello", cfg=_cfg(tmp_path))
        assert r["ok"] is False and "not logged in" in r["detail"] and ("the %s account" % pid) in r["detail"]
        assert "another profile" not in r["detail"]         # there may be no other one


def test_logged_in_asks_the_claude_program_once(monkeypatch, tmp_path):
    """`claude auth status` under the profile's own environment, cached per profile."""
    calls = []

    def fake_run(argv, **kw):
        calls.append((argv, kw["env"]))
        return subprocess.CompletedProcess(argv, 0, b'noise {"loggedIn": true, "authMethod": "x"}', b"")
    monkeypatch.setattr(messaging.subprocess, "run", fake_run)
    monkeypatch.setattr(messaging, "_auth_cache", {})
    std, named = config.default_profile(), profile(tmp_path, "team")
    assert messaging.logged_in(std) == (True, "logged in") and messaging.logged_in(std) == (True, "logged in")
    assert messaging.logged_in(named) == (True, "logged in")
    assert len(calls) == 2 and calls[0][0][-2:] == ["auth", "status"]
    assert not any(k.upper() == "CLAUDE_CONFIG_DIR" for k in calls[0][1])          # the standard folder
    assert calls[1][1]["CLAUDE_CONFIG_DIR"] == str(named.config_dir)
