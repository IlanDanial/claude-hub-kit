"""Dispatcher routes with the REAL hub.dispatch and hub.jobs behind them (test_server_dispatch.py
covers the same routes over stubs).

Nothing here starts, stops or messages a Claude session:
* hub.dispatch's actuators (its subprocess module, run_cli, launch_headless, process termination,
  messaging._spawn) are replaced by guards that record the call and refuse, so a start or a resume
  goes through every real check and stops at the `claude --bg ...` command line;
* restart is only exercised on paths that refuse before acting (unknown / ended sessions);
* jobs are created for days ahead on a hub whose runner is off (jobs=False): no pass ever runs,
  and every job row made here is deleted afterwards.

The default run is hermetic: an empty hub DB (conftest.real_hub), the example accounts of
test_server_fakes.make_cfg (default has dispatch off) and literal or random session ids.

CLAUDE_HUB_LIVE=1 adds read-only checks on the sessions of whoever runs the tests
(conftest.live_hub, their own Claude folders): the control route on their real sessions, and a
resume of one of their ended sessions that passes every real check and stops at the blocked
command line. They skip on a PC without such sessions."""
from __future__ import annotations

import dataclasses
import os
import types
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from test_server_fakes import FakeCapacity, FakeConfig, FakeIngest, FakeMessaging, FakeSearch, bearer, client, make_cfg

from hub import server
from hub.stamp import UNKNOWN_LINE

CREATED_BY = "test-surfaces"
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _Blocked(AssertionError):
    pass


@pytest.fixture
def blocked_dispatch(monkeypatch):
    """The real hub.dispatch with every way of acting on a session blocked (and recorded)."""
    from hub import dispatch, messaging
    calls = []

    def refuse(name, result=None):
        def fn(*a, **k):
            calls.append((name, a, k))
            if result is not None:
                return result
            raise _Blocked(f"{name} blocked in tests")
        return fn

    guard = types.SimpleNamespace(run=refuse("subprocess.run"), Popen=refuse("subprocess.Popen"),
                                  TimeoutExpired=__import__("subprocess").TimeoutExpired,
                                  DEVNULL=-3, PIPE=-1, list2cmdline=__import__("subprocess").list2cmdline)
    monkeypatch.setattr(dispatch, "subprocess", guard)
    monkeypatch.setattr(dispatch, "run_cli", refuse("run_cli", (1, "synthetic: blocked in tests")))
    monkeypatch.setattr(dispatch, "launch_headless", refuse("launch_headless"))
    for name in ("terminate_pid", "_terminate"):
        if hasattr(dispatch, name):
            monkeypatch.setattr(dispatch, name, refuse(name))
    monkeypatch.setattr(messaging, "_spawn", refuse("messaging._spawn"))
    monkeypatch.setattr(dispatch, "_check_login", lambda prof: None)     # `claude auth status` is a subprocess too
    return types.SimpleNamespace(mod=dispatch, calls=calls)


def _jobs_module():
    from hub import alerts
    mod, err = alerts.jobs_module()
    assert err is None, f"hub/jobs.py is there but does not import: {err}"
    return mod


def _hub(cfg, conn, blocked, **kw):
    from hub import alerts, board, roster
    lib = types.SimpleNamespace(config=FakeConfig(cfg), roster=roster, alerts=alerts, board=board,
                                dispatch=blocked.mod, jobs=_jobs_module(), capacity=FakeCapacity(),
                                search=FakeSearch(), messaging=FakeMessaging(), ingest=FakeIngest(),
                                db=types.SimpleNamespace())
    return server.Hub(cfg, conn, lib, ingest=False, roster=False, drive=False, **kw)


@pytest.fixture
def real_dispatch_hub(real_hub, blocked_dispatch):
    hub = _hub(make_cfg(), real_hub.conn.cursor(), blocked_dispatch, jobs=False)
    yield types.SimpleNamespace(hub=hub, c=client(hub), real=real_hub, blocked=blocked_dispatch)
    try:
        real_hub.conn.execute("DELETE FROM jobs WHERE created_by = ?", [CREATED_BY])
    except Exception:  # noqa: BLE001 - nothing to delete
        pass


# ----------------------------------------------------------------- refusals (no session is touched)

def test_resume_and_restart_refusals(real_dispatch_hub):
    t = real_dispatch_hub
    unknown = str(uuid.uuid4())
    r = t.c.post(f"/api/sessions/team/{unknown}/resume", json={}, headers=bearer())
    assert r.status_code == 409 and "no saved conversation" in r.json()["error"]
    r = t.c.post(f"/api/sessions/team/{unknown}/restart-bypass", headers=bearer())
    assert r.status_code == 409 and "unknown session" in r.json()["error"]
    # an account with dispatch=false in config.json: refused with the generic text, whatever its name
    for action in ("resume", "restart-bypass"):
        r = t.c.post(f"/api/sessions/default/{unknown}/{action}", json={}, headers=bearer())
        assert r.status_code == 409, r.text
        assert "account 'default' is not set up for dispatch (dispatch=false in config.json)" in r.json()["error"]
    assert t.blocked.calls == []


def test_control_says_when_an_account_is_not_dispatchable(real_dispatch_hub):
    t = real_dispatch_hub
    sid = str(uuid.uuid4())
    info = t.c.get(f"/api/sessions/default/{sid}/control", headers=bearer()).json()
    assert info["dispatchable"] is False and info["can_resume"] is False and info["can_restart"] is False
    assert "not set up for dispatch" in info["reason"]
    info = t.c.get(f"/api/sessions/team/{sid}/control", headers=bearer()).json()
    assert info["dispatchable"] is True and info["live"] is False and info["attach"] is None
    assert info["hub_permission_mode"] == "auto"
    assert t.blocked.calls == []                            # read-only: nothing was run


@pytest.mark.parametrize("mode,guard,flag", [("auto", True, "auto"), ("auto", False, "auto"),
                                             ("bypassPermissions", True, "bypassPermissions"),
                                             ("bypassPermissions", False, "auto")])
def test_new_session_goes_through_real_launch_in_the_configured_mode(real_hub, blocked_dispatch, mode, guard, flag,
                                                                     tmp_path, monkeypatch):
    """config.json's permission_mode, with one rule on top: bypass only with the Duet guard's
    settings file. Without it the session is started in auto mode, and the answer says so."""
    settings = tmp_path / "guard" / "duet-settings.json"
    if guard:
        settings.parent.mkdir()
        settings.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_HUB_GUARD_SETTINGS", str(settings))
    hub = _hub(make_cfg(permission_mode=mode), real_hub.conn.cursor(), blocked_dispatch, jobs=False)
    r = client(hub).post("/api/sessions/new", json={"profile": "team", "cwd": REPO, "prompt": "say hi", "title": "T"},
                         headers=bearer())
    assert r.status_code == 502 and "synthetic: blocked in tests" in r.json()["error"]
    name, args, kw = blocked_dispatch.calls[-1]
    argv = args[1]
    assert name == "run_cli" and argv[0] == "--bg" and argv[-1] == "say hi"
    assert argv[argv.index("--permission-mode") + 1] == flag
    if flag == "bypassPermissions":                                    # bypass always carries the guard
        assert argv[argv.index("--settings") + 1] == str(settings)
    else:
        assert "--settings" not in argv and "bypassPermissions" not in argv
    assert ["-n", "T"] == argv[argv.index("-n"):argv.index("-n") + 2] and args[2] == REPO
    assert args[0].id == "team"                                        # run under that profile
    res = r.json()
    assert res["permission_mode"] == flag                              # the mode that was used
    if mode == "bypassPermissions" and not guard:
        assert "the Duet guard is not installed" in res["mode_note"] and str(settings) in res["mode_note"]
    else:
        assert res["mode_note"] is None
    info = client(hub).get(f"/api/sessions/team/{uuid.uuid4()}/control", headers=bearer()).json()
    assert info["target_mode"] == flag == info["hub_permission_mode"]
    assert bool(info["mode_note"]) == (mode == "bypassPermissions" and not guard)


# ----------------------------------------------------------------- the real hub/jobs.py

def _later_iso(days=3):
    return (datetime.now(timezone.utc) + timedelta(days=days)).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def test_real_jobs_queue_list_get_cancel(real_dispatch_hub):
    t = real_dispatch_hub
    b = {"profile": "team", "cwd": REPO, "prompt": "far-future test job (never runs)", "title": "surfaces test",
         "when": _later_iso(), "priority": 1, "retries": 1, "max_runtime_min": 5, "created_by": CREATED_BY}
    r = t.c.post("/api/dispatch", json=b, headers=bearer())
    assert r.status_code == 200, r.text
    res = r.json()
    job = res["job"]
    assert res["started"] is False and job["status"] == "queued" and job["profile"] == "team"
    assert job["created_by"] == CREATED_BY and job["not_before"] and res["detail"].startswith("queued")
    jid = job["id"]
    rows = t.c.get("/api/jobs?status=queued&profile=team", headers=bearer()).json()
    assert jid in [x["id"] for x in rows]
    assert t.c.get(f"/api/jobs/{jid}", headers=bearer()).json()["prompt"] == b["prompt"]
    rec = t.c.post("/api/dispatch", json={**b, "when": None, "recurrence": "weekdays 09:00", "title": "surfaces rec"},
                   headers=bearer()).json()
    assert rec["job"]["recurrence"] and rec["job"]["status"] == "queued" and rec["runner"] == "off"
    for x in (jid, rec["job"]["id"]):
        r = t.c.post(f"/api/jobs/{x}/cancel", json={}, headers=bearer())
        assert r.status_code == 200, r.text
        assert r.json()["ok"] is True and r.json()["job"]["id"] == x and r.json()["job"]["status"] == "cancelled"
        assert t.c.get(f"/api/jobs/{x}", headers=bearer()).json()["status"] == "cancelled"
    r = t.c.post(f"/api/jobs/{jid}/cancel", json={}, headers=bearer())
    assert r.status_code == 409 and "already cancelled" in r.json()["error"]
    assert t.c.post("/api/jobs/987654321/cancel", json={}, headers=bearer()).status_code == 404
    bad = t.c.post("/api/dispatch", json={**b, "when": "the day after never"}, headers=bearer())
    assert bad.status_code == 400
    # the queue takes its accounts from the hub's config too: dispatch=false is refused before a row exists
    r = t.c.post("/api/dispatch", json={**b, "profile": "default"}, headers=bearer())
    assert r.status_code == 409 and "not set up for dispatch" in r.json()["error"]
    assert t.blocked.calls == []                            # queueing never launched anything


def test_real_jobs_pauses_digest_and_needs_you(real_dispatch_hub):
    t = real_dispatch_hub
    from hub import alerts, drive_reports
    r = t.c.get("/api/pauses", headers=bearer())
    assert r.status_code == 200 and isinstance(r.json(), list)
    info = t.c.get("/api/dispatch", headers=bearer()).json()
    assert info["available"] is True and info["pauses_error"] is None
    assert [p["id"] for p in info["profiles"]] == ["personal", "team", "client"]
    had = {p["profile"] for p in r.json()}
    prof = next((p for p in ("client", "team", "personal") if p not in had), None)
    if prof:     # a hand pause on the private DB (no session is touched), then lifted again
        r = t.c.post("/api/pauses", json={"profile": prof, "action": "pause", "minutes": 30, "reason": "surfaces test"},
                     headers=bearer())
        assert r.status_code == 200, r.text
        assert any(p["profile"] == prof and p["reason"] == "surfaces test" for p in r.json()["pauses"])
        by = {p["id"]: p for p in t.c.get("/api/dispatch", headers=bearer()).json()["profiles"]}
        assert by[prof]["paused"]["reason"] == "surfaces test"
        r = t.c.post("/api/pauses", json={"profile": prof, "action": "unpause"}, headers=bearer())
        assert r.status_code == 200 and prof not in {p["profile"] for p in r.json()["pauses"]}
    text = alerts.digest(t.real.conn, since="1d")
    assert "unavailable" not in text.split("== Dispatcher ==")[-1].split("==")[0] if "== Dispatcher ==" in text else True
    items, notes = drive_reports.needs_you_items(t.real.conn)
    assert not any("dispatcher" in n for n in notes), notes
    for it in items:
        if it["group"] == "jobs":
            assert it["what"] and it["account"] and it["needs"]


# ----------------------------------------------------------------- the real runner thread + hook path

def test_real_runner_thread_and_usage_limit_hook(tmp_path, blocked_dispatch):
    """The hub's runner thread running the real jobs.run_forever, and a hook going through
    /api/hook -> the real on_hook_event, on a FRESH, EMPTY hub DB (no job exists, so no pass can
    start anything; dispatch's actuators are blocked anyway). A StopFailure with error=rate_limit
    pauses the account; the runner's pass publishes on the event bus."""
    import time
    from hub import db
    from test_server_fakes import hook_headers
    jobs = _jobs_module()
    conn = db.open_db(tmp_path / "hub.duckdb")
    cfg = make_cfg()
    cfg.dispatch_daily_token_budget = {}
    hub = _hub(cfg, conn, blocked_dispatch, jobs_interval=30.0)
    seen = []
    hub.bus.listeners.append(seen.append)
    hub.start(background=True)
    try:
        assert hub.runner_alive()
        c = client(hub)
        sid = str(uuid.uuid4())
        until = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(microsecond=0)
        r = c.post("/api/hook", json={"hook_event_name": "StopFailure", "session_id": sid, "error": "rate_limit",
                                      "error_details": "You've hit your session limit (synthetic)",
                                      "resets_at": until.isoformat()},
                   headers=hook_headers(**{"X-Hub-Profile": str(cfg.profile("client").config_dir)}))
        assert r.status_code == 200
        deadline = time.time() + 10
        while time.time() < deadline and not jobs.pauses(conn.cursor()):
            time.sleep(0.1)
        ps = c.get("/api/pauses", headers=bearer()).json()
        assert [p["profile"] for p in ps] == ["client"] and "session limit" in ps[0]["reason"]
        assert c.get("/api/dispatch", headers=bearer()).json()["runner"] is True
        assert hub.kick_jobs() == "runner"
        r = c.post("/api/pauses", json={"profile": "client", "action": "unpause"}, headers=bearer())
        assert r.status_code == 200 and r.json()["pauses"] == []
        while time.time() < deadline and "jobs" not in seen:     # the next pass lifts nothing, but
            time.sleep(0.1)                                      # the unpause published 'jobs'
        assert "jobs" in seen
    finally:
        t0 = time.monotonic()
        hub.stop()
        assert time.monotonic() - t0 < 10
    assert not hub.runner_alive() and blocked_dispatch.calls == []


# ----------------------------------------------------------------- CLAUDE_HUB_LIVE=1: the runner's own sessions

@pytest.fixture
def live_dispatch_hub(live_hub, real_env, blocked_dispatch):
    """The routes over conftest.live_hub (the Claude folders of whoever runs the tests, read-only),
    with their profiles made dispatchable for the test only and every actuator blocked."""
    cfg = dataclasses.replace(live_hub.cfg, profiles=[dataclasses.replace(p, dispatch=True) for p in live_hub.profiles])
    hub = _hub(cfg, live_hub.conn.cursor(), blocked_dispatch, jobs=False)
    return types.SimpleNamespace(hub=hub, c=client(hub, ), live=live_hub, blocked=blocked_dispatch,
                                 headers={"Authorization": f"Bearer {cfg.api_token}"})


def test_live_control_on_my_own_sessions(live_dispatch_hub):
    """What the control route says about real sessions is consistent, and asking never runs anything."""
    t = live_dispatch_hub
    rows = [r for r in t.live.rows if r.get("session_id")][:8]
    for r in rows:
        res = t.c.get(f"/api/sessions/{r['profile']}/{r['session_id']}/control", headers=t.headers)
        assert res.status_code == 200, res.text
        info = res.json()
        assert info["dispatchable"] is True and info["session_id"] == r["session_id"]
        assert isinstance(info["live"], bool) and isinstance(info["can_resume"], bool)
        assert info["permission_mode"] is None or isinstance(info["permission_mode"], str)
        assert info["hub_permission_mode"] == "auto"
        assert not (info["can_resume"] and info["can_restart"])        # resume is for ended, restart for live
        if not info["live"]:
            assert info["attach"] is None and info["can_restart"] is False
        else:
            assert info["can_resume"] is False
        if info["attach"]:
            assert info["live"] and info["attach"]["command"] == f"claude attach {info['attach']['id']}"
            assert info["attach"]["full_command"].endswith(info["attach"]["command"]) \
                or info["attach"]["alias_command"]
    assert t.blocked.calls == []                            # read-only: nothing was run


def test_live_resume_of_my_ended_session_stops_at_the_command_line(live_dispatch_hub):
    """Every real check passes (account, id, not live, transcript, folder) and the call reaches
    `claude --bg --resume <id> ...` in the configured mode, which the guard refuses."""
    t = live_dispatch_hub
    from hub import dispatch, roster
    cand = None
    for r in t.live.rows:
        if r.get("live") or not r.get("session_id"):
            continue
        prof = t.hub.profile(r["profile"])
        row = roster.get_session(t.live.conn.cursor(), r["profile"], r["session_id"])
        if row and not row.get("live") and dispatch.find_transcript(prof, r["session_id"]) \
                and not dispatch.live_session_file(prof, r["session_id"]) and row.get("cwd") and os.path.isdir(row["cwd"]):
            cand = r
            break
    if cand is None:
        pytest.skip("no ended session with a transcript and an existing folder among this PC's sessions")
    res = t.c.post(f"/api/sessions/{cand['profile']}/{cand['session_id']}/resume", json={"prompt": "status?"},
                   headers=t.headers)
    assert res.status_code == 502 and "synthetic: blocked in tests" in res.json()["error"], res.text
    name, args, _ = t.blocked.calls[-1]
    assert name == "run_cli"
    argv = args[1]
    assert argv[:3] == ["--bg", "--resume", cand["session_id"]] and argv[-1] == "status?"
    assert argv[argv.index("--permission-mode") + 1] == "auto"
    assert [c[0] for c in t.blocked.calls] == ["run_cli"]   # nothing else was attempted
