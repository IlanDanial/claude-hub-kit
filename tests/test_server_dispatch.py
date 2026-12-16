"""Dispatcher routes in hub/server.py: auth, validation, now / later / repeating jobs, the runner
thread, hook forwarding, resume / restart-bypass / control, pauses, /api/sessions/new through
dispatch.launch, the digest and NEEDS YOU wiring, and the CLI.

Uses the contract-shaped stubs (test_server_dispatch_stubs): no real Claude session is started or
stopped. The real hub/jobs.py and hub/dispatch.py behind the same routes are covered in
test_server_dispatch_real.py. The accounts are the example profiles of test_server_fakes.make_cfg:
default (dispatch=false), personal, team (with an alias) and client."""
from __future__ import annotations

import json
import time
import types

import pytest
from test_server_dispatch_stubs import (BROKEN_SID, BUSY_SID, STUB_BG, STUB_SID, StubJobs, dispatch_server,  # noqa: F401
                                        stub_hub)
from test_server_fakes import (API_TOKEN, HOOK_SECRET, LEAKY_TOKEN, PASSCODE, bearer, client, hook_headers,
                               make_cfg)

from hub import server
from hub.stamp import UNKNOWN_LINE

TEAM_ALIAS = getattr(make_cfg().profile("team"), "alias", None)   # the example alias of the "team" profile

LIVE_SID = "11111111-aaaa-bbbb-cccc-000000000001"   # FakeRoster's live team session


def body(tmp_path, **kw):
    b = {"profile": "team", "cwd": str(tmp_path), "prompt": "run the nightly checks"}
    b.update(kw)
    return b


# ----------------------------------------------------------------- auth

ROUTES = [("GET", "/api/dispatch"), ("POST", "/api/dispatch"), ("GET", "/api/jobs"), ("GET", "/api/jobs/1"),
          ("POST", "/api/jobs/1/cancel"), ("GET", "/api/pauses"), ("POST", "/api/pauses"),
          ("POST", f"/api/sessions/team/{LIVE_SID}/resume"), ("POST", f"/api/sessions/team/{LIVE_SID}/restart-bypass"),
          ("GET", f"/api/sessions/team/{LIVE_SID}/control"), ("POST", "/api/sessions/new")]


def test_every_dispatch_route_needs_auth(tmp_path):
    hub = stub_hub()
    c = client(hub)
    for method, path in ROUTES:
        r = c.request(method, path, json={})
        assert r.status_code == 401, (method, path)
        r = c.request(method, path, json={}, headers={"Authorization": "Bearer wrong-token"})
        assert r.status_code == 401, (method, path)
    assert hub.lib.jobs.created == [] and hub.lib.dispatch.calls == []


def test_cookie_posts_need_the_ui_header(tmp_path):
    hub = stub_hub()
    c = client(hub)
    assert c.post("/api/login", json={"passcode": PASSCODE}).status_code == 200
    r = c.post("/api/dispatch", json=body(tmp_path))
    assert r.status_code == 403 and "X-Hub-UI" in r.json()["error"]
    r = c.post("/api/dispatch", json=body(tmp_path), headers={"X-Hub-UI": "1"})
    assert r.status_code == 200
    assert hub.lib.jobs.created[-1]["created_by"] == "ui"
    assert c.get("/api/jobs").status_code == 200          # GETs work with the cookie alone


# ----------------------------------------------------------------- POST /api/dispatch: validation

def test_dispatch_validation(tmp_path):
    hub = stub_hub()
    c = client(hub)
    h = bearer()
    cases = [
        ({"profile": "zzz"}, 400, "unknown account 'zzz': use one of personal, team, client"),
        ({"profile": "default"}, 409, "account 'default' is not set up for dispatch (dispatch=false in config.json)"),
        ({"profile": None}, 400, "unknown account"),
        ({"cwd": "relative\\dir"}, 400, "absolute"),
        ({"cwd": str(tmp_path / "missing")}, 400, "does not exist"),
        ({"prompt": "   "}, 400, "prompt"),
        ({"prompt": "x" * 100_001}, 413, "longer"),
        ({"title": 5}, 400, "title"),
        ({"title": "t" * 201}, 400, "title"),
        ({"priority": "high"}, 400, "priority"),
        ({"priority": 101}, 400, "priority"),
        ({"priority": True}, 400, "priority"),
        ({"retries": 11}, 400, "retries"),
        ({"max_runtime_min": 0}, 400, "max_runtime_min"),
        ({"model": "rm -rf /"}, 400, "model"),
        ({"when": "bogus"}, 400, "can't read"),         # jobs.create's ValueError
        ({"recurrence": "bogus"}, 400, "can't read"),
    ]
    for extra, status, words in cases:
        r = c.post("/api/dispatch", json=body(tmp_path, **extra), headers=h)
        assert r.status_code == status, (extra, r.text)
        assert words.lower() in r.json()["error"].lower(), (extra, r.json())
    assert hub.lib.jobs.created == []
    hub.auth["client"] = {"logged_in": False, "checked": 0}
    r = c.post("/api/dispatch", json=body(tmp_path, profile="client"), headers=h)
    assert r.status_code == 409 and "not signed in" in r.json()["error"]
    assert c.post("/api/dispatch", content=b"not json", headers=h).status_code == 400


def test_dispatch_without_jobs_module_is_503(tmp_path):
    hub = stub_hub()
    del hub.lib.jobs
    c = client(hub)
    r = c.post("/api/dispatch", json=body(tmp_path), headers=bearer())
    assert r.status_code == 503 and "jobs.py" in r.json()["error"]
    assert c.get("/api/jobs", headers=bearer()).status_code == 503
    info = c.get("/api/dispatch", headers=bearer()).json()
    assert info["available"] is False and info["error"]


# ----------------------------------------------------------------- now / later / repeating

def test_dispatch_now_starts_at_once(tmp_path):
    hub = stub_hub()
    published = []
    orig = hub.bus.publish
    hub.bus.publish = lambda kind, data=None: (published.append((kind, data)), orig(kind, data))
    c = client(hub)
    r = c.post("/api/dispatch", json=body(tmp_path, title="Nightly", priority="2", retries=1, max_runtime_min=90,
                                          model="opus", when="now"), headers=bearer())
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["ok"] and res["started"] and res["runner"] == "inline"      # no runner thread in tests: one pass here
    job = res["job"]
    assert job["status"] == "running" and job["session_id"] == STUB_SID and job["bg_id"] == STUB_BG
    # the answer names the configured permission mode (make_cfg: auto), never a fixed one
    assert f"claude attach {STUB_BG}" in res["detail"] and "in auto mode" in res["detail"]
    assert res["permission_mode"] == "auto" and "bypass" not in res["detail"]
    assert isinstance(hub.lib.jobs.cfgs[-1], server.LiveConfig)     # jobs.create gets the live config
    assert hub.lib.jobs.created == [dict(profile="team", cwd=str(tmp_path), prompt="run the nightly checks",
                                         title="Nightly", priority=2, when=None, recurrence=None, max_runtime_min=90,
                                         retries=1, model="opus", created_by="api")]
    assert hub.lib.jobs.ticks == 1
    kinds = [k for k, _ in published]
    assert "jobs" in kinds and "sessions" in kinds


def test_dispatch_answer_follows_the_configured_permission_mode(tmp_path, monkeypatch):
    guard = tmp_path / "guard" / "duet-settings.json"
    guard.parent.mkdir()
    guard.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_HUB_GUARD_SETTINGS", str(guard))
    hub = stub_hub(make_cfg(permission_mode="bypassPermissions"))
    res = client(hub).post("/api/dispatch", json=body(tmp_path), headers=bearer()).json()
    assert res["started"] and res["permission_mode"] == "bypassPermissions" and "in bypass mode" in res["detail"]
    assert client(hub).get("/api/dispatch", headers=bearer()).json()["permission_mode"] == "bypassPermissions"


def test_bypass_without_the_guard_is_reported_as_auto(tmp_path, monkeypatch):
    """config.json asks for bypass and the guard's settings file is not there: the dispatcher
    starts sessions in auto mode, and every answer that names the hub's mode says auto."""
    monkeypatch.setenv("CLAUDE_HUB_GUARD_SETTINGS", str(tmp_path / "missing" / "duet-settings.json"))
    cfg = make_cfg(permission_mode="bypassPermissions")
    assert server.permission_mode(cfg) == "auto" and server.mode_word(cfg) == "auto"
    hub = stub_hub(cfg)
    c = client(hub)
    assert c.get("/api/dispatch", headers=bearer()).json()["permission_mode"] == "auto"
    res = c.post("/api/dispatch", json=body(tmp_path), headers=bearer()).json()
    assert res["started"] and res["permission_mode"] == "auto" and "in auto mode" in res["detail"]
    info = c.get(f"/api/sessions/team/{LIVE_SID}/control", headers=bearer()).json()
    assert info["hub_permission_mode"] == "auto"
    (tmp_path / "missing").mkdir()                              # the guard is installed: bypass again
    (tmp_path / "missing" / "duet-settings.json").write_text("{}", encoding="utf-8")
    assert server.permission_mode(cfg) == "bypassPermissions" and server.mode_word(cfg) == "bypass"
    assert server.permission_mode(make_cfg()) == "auto"         # auto is auto, guard or not


def test_dispatch_now_that_has_to_wait_says_why(tmp_path):
    hub = stub_hub()
    hub.lib.jobs.tick_waiting_reason = "memory is critical (synthetic)"
    t0 = time.monotonic()
    res = client(hub).post("/api/dispatch", json=body(tmp_path), headers=bearer()).json()
    assert time.monotonic() - t0 < 5                       # returns as soon as the reason is known
    assert res["started"] is False and res["job"]["status"] == "queued"
    assert "waiting: memory is critical" in res["detail"]


def test_dispatch_later_and_repeating_do_not_tick(tmp_path):
    hub = stub_hub()
    c = client(hub)
    res = c.post("/api/dispatch", json=body(tmp_path, when="in 2h", created_by="mcp:abc"), headers=bearer()).json()
    assert res["started"] is False and res["job"]["status"] == "queued" and res["runner"] == "queued"
    assert res["detail"].startswith("queued for 20") and res["job"]["not_before"].endswith("Z")
    assert hub.lib.jobs.created[-1]["created_by"] == "mcp:abc"
    assert hub.lib.jobs.ticks == 0
    t0 = time.monotonic()
    res = c.post("/api/dispatch", json=body(tmp_path, recurrence="weekdays 09:00"), headers=bearer()).json()
    assert time.monotonic() - t0 < 5                       # first run is tomorrow: no waiting for it
    assert res["job"]["recurrence"] == "weekdays 09:00" and "repeating weekdays 09:00" in res["detail"]
    assert hub.lib.jobs.created[-1]["recurrence"] == "weekdays 09:00"


def test_dispatch_with_runner_disabled_never_starts(tmp_path):
    hub = stub_hub(jobs=False)
    res = client(hub).post("/api/dispatch", json=body(tmp_path), headers=bearer()).json()
    assert res["runner"] == "off" and res["started"] is False and hub.lib.jobs.ticks == 0
    assert "dispatch_enabled" in res["detail"]
    hub = stub_hub()
    hub.cfg.dispatch_enabled = False
    res = client(hub).post("/api/dispatch", json=body(tmp_path), headers=bearer()).json()
    assert res["runner"] == "off" and hub.lib.jobs.ticks == 0


def test_dispatch_job_failing_to_start(tmp_path):
    hub = stub_hub()
    jobs = hub.lib.jobs

    def failing_tick(conn, cfg, now=None):
        for r in jobs.rows.values():
            r.update(status="failed", error="claude --bg failed (exit 1): synthetic")
    jobs.tick = failing_tick
    res = client(hub).post("/api/dispatch", json=body(tmp_path), headers=bearer()).json()
    assert res["ok"] and res["started"] is False and res["detail"].startswith("failed to start: claude --bg failed")


# ----------------------------------------------------------------- the runner thread

def _bg_hub(**kw):
    return stub_hub(drive=False, jobs_interval=30.0, **kw)    # make_hub: no ingest/roster


def test_runner_thread_starts_wakes_and_stops():
    hub = _bg_hub()
    hub.start(background=True)
    try:
        deadline = time.time() + 5
        while not hub.lib.jobs.forever and time.time() < deadline:
            time.sleep(0.02)
        call = hub.lib.jobs.forever[0]
        assert isinstance(call["stop_event"], server.RunnerEvent) and call["interval_s"] == 30.0
        assert isinstance(call["cfg"], server.LiveConfig) and call["cfg"].api_token == API_TOKEN
        assert call["cfg"].profile("team").id == "team"
        assert hub.runner_alive() and hub.jobs_status["enabled"] is True
        while hub.lib.jobs.ticks < 1 and time.time() < deadline:
            time.sleep(0.02)
        before = hub.lib.jobs.ticks
        assert hub.kick_jobs() == "runner"                 # wakes the 30 s sleep at once
        while hub.lib.jobs.ticks == before and time.time() < deadline:
            time.sleep(0.02)
        assert hub.lib.jobs.ticks == before + 1
    finally:
        t0 = time.monotonic()
        hub.stop()
        assert time.monotonic() - t0 < 5                   # the stop event ends the 30 s wait too
    assert not hub.runner_alive()


def test_runner_respects_dispatch_enabled_false():
    hub = _bg_hub()
    hub.cfg.dispatch_enabled = False
    hub.start(background=True)
    try:
        assert "jobs" not in hub._threads and hub.jobs_status["enabled"] is False
    finally:
        hub.stop()


def test_runner_absent_module_is_reported():
    hub = _bg_hub()
    del hub.lib.jobs
    hub.start(background=True)
    try:
        time.sleep(0.2)
        assert not hub.runner_alive() and hub.jobs_status["last_error"]
    finally:
        hub.stop()


def test_stats_show_the_dispatcher():
    hub = stub_hub()
    st = client(hub).get("/api/stats", headers=bearer()).json()
    assert st["jobs"]["running"] is False and "hook_errors" in st["jobs"]


# ----------------------------------------------------------------- hooks reach jobs.on_hook_event

def test_every_hook_event_reaches_the_dispatcher():
    hub = stub_hub()
    c = client(hub)
    events = ["SessionStart", "UserPromptSubmit", "Notification", "Stop", "StopFailure", "SessionEnd"]
    team_dir = str(make_cfg().profile("team").config_dir)      # the "team" profile's CLAUDE_CONFIG_DIR
    for ev in events:
        r = c.post("/api/hook", json={"hook_event_name": ev, "session_id": LIVE_SID},
                   headers=hook_headers(**{"X-Hub-Profile": team_dir}))
        assert r.status_code == 200
    hub.drain_hooks()
    assert hub.lib.jobs.hooks == [("team", ev, LIVE_SID) for ev in events]
    # a broken record_event (or a broken on_hook_event) never stops the other
    hub.lib.alerts.record_event = lambda conn, profile, hook: 1 / 0
    c.post("/api/hook", json={"hook_event_name": "Stop", "session_id": "s9"}, headers=hook_headers())
    hub.drain_hooks()
    assert hub.lib.jobs.hooks[-1] == ("default", "Stop", "s9")
    hub.lib.jobs.on_hook_event = lambda conn, profile, hook: 1 / 0
    c.post("/api/hook", json={"hook_event_name": "Stop", "session_id": "s9"}, headers=hook_headers())
    hub.drain_hooks()
    assert hub.jobs_status["hook_errors"] == 1


# ----------------------------------------------------------------- GET /api/jobs, cancel

def test_jobs_list_get_and_filters(tmp_path):
    hub = stub_hub()
    c = client(hub)
    long_prompt = "step " * 200
    c.post("/api/dispatch", json=body(tmp_path, prompt=long_prompt), headers=bearer())        # running
    c.post("/api/dispatch", json=body(tmp_path, when="23:00", profile="personal"), headers=bearer())  # queued
    rows = c.get("/api/jobs", headers=bearer()).json()
    assert [r["id"] for r in rows] == [2, 1]
    assert rows[1]["prompt_truncated"] and len(rows[1]["prompt"]) == 400 and rows[1]["prompt_chars"] == len(long_prompt)
    assert c.get("/api/jobs/1", headers=bearer()).json()["prompt"] == long_prompt
    assert [r["id"] for r in c.get("/api/jobs?status=active", headers=bearer()).json()] == [2, 1]
    assert [r["id"] for r in c.get("/api/jobs?status=queued", headers=bearer()).json()] == [2]
    assert [r["id"] for r in c.get("/api/jobs?status=running,queued", headers=bearer()).json()] == [2, 1]
    assert [r["id"] for r in c.get("/api/jobs?profile=personal", headers=bearer()).json()] == [2]
    assert c.get("/api/jobs?status=exploded", headers=bearer()).status_code == 400
    assert c.get("/api/jobs?profile=../x", headers=bearer()).status_code == 400
    assert c.get("/api/jobs/99", headers=bearer()).status_code == 404
    assert c.get("/api/jobs/abc", headers=bearer()).status_code == 400
    assert c.get("/api/jobs/%231", headers=bearer()).status_code == 200      # "#1" works too


def test_cancel(tmp_path):
    hub = stub_hub()
    c = client(hub)
    c.post("/api/dispatch", json=body(tmp_path, when="in 2h"), headers=bearer())
    c.post("/api/dispatch", json=body(tmp_path), headers=bearer())
    r = c.post("/api/jobs/1/cancel", json={}, headers=bearer())
    assert r.status_code == 200 and r.json()["job"]["status"] == "cancelled"
    r = c.post("/api/jobs/2/cancel", json={"stop_session": True}, headers=bearer())
    assert r.status_code == 200 and r.json()["detail"] == "session stopped"
    assert hub.lib.jobs.cancels == [(1, False), (2, True)]
    r = c.post("/api/jobs/1/cancel", json={}, headers=bearer())
    assert r.status_code == 409 and "already cancelled" in r.json()["error"]
    assert c.post("/api/jobs/42/cancel", json={}, headers=bearer()).status_code == 404
    assert c.post("/api/jobs/x/cancel", json={}, headers=bearer()).status_code == 400


def test_job_rows_are_redacted(tmp_path):
    hub = stub_hub()
    c = client(hub)
    c.post("/api/dispatch", json=body(tmp_path, prompt="use CLAUDE_CODE_MESSAGING_TOKEN=" + LEAKY_TOKEN), headers=bearer())
    for path in ("/api/jobs", "/api/jobs/1"):
        text = c.get(path, headers=bearer()).text
        assert LEAKY_TOKEN not in text and API_TOKEN not in text and HOOK_SECRET not in text


# ----------------------------------------------------------------- pauses + the Dispatch summary

def test_pauses_and_dispatch_info(tmp_path):
    hub = stub_hub()
    hub.lib.jobs.add_pause("team")
    hub.auth["client"] = {"logged_in": False, "checked": 0}
    c = client(hub)
    info = c.get("/api/dispatch", headers=bearer()).json()
    # only the profiles with dispatch on in config.json are offered (make_cfg: default has it off)
    assert [p["id"] for p in info["profiles"]] == ["personal", "team", "client"]
    by = {p["id"]: p for p in info["profiles"]}
    assert by["team"]["paused"]["reason"].startswith("usage limit") and by["personal"]["paused"] is None
    assert by["team"]["alias"] == TEAM_ALIAS and by["personal"]["alias"] is None and by["client"]["logged_in"] is False
    assert by["personal"]["chrome"] is True and all(p["dispatch"] for p in info["profiles"])
    assert info["permission_mode"] == "auto"
    assert info["available"] and info["enabled"] and info["runner"] is False and info["capacity"]["level"] == "ok"
    assert [p["profile"] for p in c.get("/api/pauses", headers=bearer()).json()] == ["team"]
    r = c.post("/api/pauses", json={"profile": "default"}, headers=bearer())
    assert r.status_code == 400 and "one of personal, team, client" in r.json()["error"]
    assert c.post("/api/pauses", json={"profile": "team", "action": "explode"}, headers=bearer()).status_code == 400
    r = c.post("/api/pauses", json={"profile": "team", "action": "unpause"}, headers=bearer())
    assert r.status_code == 200 and r.json()["pauses"] == []
    assert c.get("/api/pauses", headers=bearer()).json() == []


def test_manual_pause_uses_jobs_pause_when_there():
    hub = stub_hub()
    c = client(hub)
    jobs = hub.lib.jobs
    jobs.pause = None                                       # this jobs.py has no pause(): 501
    assert c.post("/api/pauses", json={"profile": "team", "action": "pause"}, headers=bearer()).status_code == 501
    got = []
    jobs.pause = lambda conn, profile, until, reason=None: (got.append((profile, until, reason)),
                                                            jobs.add_pause(profile, reason=reason))
    r = c.post("/api/pauses", json={"profile": "team", "action": "pause", "minutes": 30, "reason": "lunch"},
               headers=bearer())
    assert r.status_code == 200 and got[0][0] == "team" and got[0][2] == "lunch"
    assert [p["profile"] for p in r.json()["pauses"]] == ["team"]


# ----------------------------------------------------------------- resume / restart-bypass / control

def test_resume(tmp_path):
    hub = stub_hub()
    c = client(hub)
    r = c.post(f"/api/sessions/team/{LIVE_SID}/resume", json={"prompt": "  carry on  "}, headers=bearer())
    assert r.status_code == 200 and r.json()["session_id"] == STUB_SID
    assert r.json()["attach"]["alias_command"] == f"{TEAM_ALIAS} attach {STUB_BG}"
    assert r.json()["permission_mode"] == "auto"
    call = hub.lib.dispatch.calls[-1]
    assert call[:4] == ("resume", "team", LIVE_SID, UNKNOWN_LINE + "\ncarry on") and isinstance(call[4], server.LiveConfig)
    c.post(f"/api/sessions/team/{LIVE_SID}/resume", json={}, headers=bearer())
    assert hub.lib.dispatch.calls[-1][3] is None
    r = c.post(f"/api/sessions/team/{BUSY_SID}/resume", json={}, headers=bearer())
    assert r.status_code == 409 and "already running" in r.json()["error"]
    r = c.post(f"/api/sessions/team/{BROKEN_SID}/resume", json={}, headers=bearer())
    assert r.status_code == 502 and "crash" in r.json()["error"]
    n = len(hub.lib.dispatch.calls)
    r = c.post(f"/api/sessions/default/{LIVE_SID}/resume", json={}, headers=bearer())
    assert r.status_code == 409 and "not set up for dispatch (dispatch=false in config.json)" in r.json()["error"]
    assert c.post(f"/api/sessions/nope/{LIVE_SID}/resume", json={}, headers=bearer()).status_code == 400
    assert c.post("/api/sessions/team/bad id!/resume", json={}, headers=bearer()).status_code in (400, 404)
    assert c.post(f"/api/sessions/team/{LIVE_SID}/resume", json={"prompt": 5}, headers=bearer()).status_code == 400
    assert len(hub.lib.dispatch.calls) == n


def test_restart_bypass(tmp_path):
    hub = stub_hub()
    c = client(hub)
    r = c.post(f"/api/sessions/team/{LIVE_SID}/restart-bypass", headers=bearer())
    assert r.status_code == 200 and r.json()["restarted"] and r.json()["attach"]["command"] == "claude attach 11111111"
    assert hub.lib.dispatch.calls[-1][:3] == ("restart_bypass", "team", LIVE_SID)
    r = c.post(f"/api/sessions/team/{BUSY_SID}/restart-bypass", headers=bearer())
    assert r.status_code == 409 and "idle" in r.json()["error"]
    assert c.post(f"/api/sessions/default/{LIVE_SID}/restart-bypass", headers=bearer()).status_code == 409


def test_control_info_and_attach_hint():
    rows = [{"profile": "team", "session_id": LIVE_SID, "live": True, "kind": "background", "bg_id": "1a2b3c4d",
             "cwd": r"C:\x", "can_send": False, "send_via": "none"},
            {"profile": "personal", "session_id": "22222222-0000-4000-8000-000000000002", "live": True,
             "kind": "interactive", "bg_id": None}]
    hub = stub_hub(roster_rows=rows)
    c = client(hub)
    info = c.get(f"/api/sessions/team/{LIVE_SID}/control", headers=bearer()).json()
    assert info["can_restart"] and info["permission_mode"] == "auto" and info["kind"] == "background"
    assert info["hub_permission_mode"] == "auto"            # what a resume / restart would start it in
    # team has an alias in config.json: the hint is that command
    assert info["attach"] == {"id": "1a2b3c4d", "command": "claude attach 1a2b3c4d",
                              "alias_command": f"{TEAM_ALIAS} attach 1a2b3c4d",
                              "full_command": f"{TEAM_ALIAS} attach 1a2b3c4d", "note": info["attach"]["note"]}
    assert f"`{TEAM_ALIAS} attach 1a2b3c4d`" in info["attach"]["note"]
    info = c.get("/api/sessions/personal/22222222-0000-4000-8000-000000000002/control", headers=bearer()).json()
    assert info["attach"] is None                           # a terminal session can't be attached
    assert c.get(f"/api/sessions/nope/{LIVE_SID}/control", headers=bearer()).status_code == 400
    assert server.attach_hint(hub.profile("team"), {"live": False, "bg_id": "1a2b3c4d"}) is None


def test_attach_hint_without_an_alias_is_a_generic_command():
    cfg = make_cfg()
    row = {"live": True, "bg_id": "1a2b3c4d"}
    # no alias, a named config dir: a PowerShell line that selects that account's folder first
    hint = server.attach_hint(cfg.profile("client"), row)
    assert hint["alias_command"] is None and hint["command"] == "claude attach 1a2b3c4d"
    assert hint["full_command"] == "$env:CLAUDE_CONFIG_DIR = '%s'; claude attach 1a2b3c4d" % cfg.profile("client").config_dir
    assert "alias" in hint["note"]
    # no alias, the standard folder (env_unset): the plain command is enough
    hint = server.attach_hint(cfg.profile("default"), row)
    assert hint["alias_command"] is None and hint["full_command"] == "claude attach 1a2b3c4d"
    # a profile that is not in config.json: still a usable plain command, no account wording
    hint = server.attach_hint(None, row)
    assert hint["full_command"] == "claude attach 1a2b3c4d" and hint["alias_command"] is None
    # a quote in the folder name is escaped for PowerShell
    from hub.config import Profile
    odd = Profile(id="odd", config_dir=r"C:\Users\alex\alex's\.claude-odd")
    assert "'C:\\Users\\alex\\alex''s\\.claude-odd'" in server.attach_hint(odd, row)["full_command"]


# ----------------------------------------------------------------- /api/sessions/new = dispatch.launch

def test_new_session_launches_live_in_the_configured_mode(tmp_path):
    hub = stub_hub()
    c = client(hub)
    ok = {"profile": "team", "cwd": str(tmp_path), "prompt": "do it"}
    assert c.post("/api/sessions/new", json={**ok, "profile": "zzz"}, headers=bearer()).status_code == 400
    assert c.post("/api/sessions/new", json={**ok, "cwd": "relative\\dir"}, headers=bearer()).status_code == 400
    assert c.post("/api/sessions/new", json={**ok, "cwd": str(tmp_path / "missing")}, headers=bearer()).status_code == 400
    assert c.post("/api/sessions/new", json={**ok, "prompt": ""}, headers=bearer()).status_code == 400
    assert c.post("/api/sessions/new", json={**ok, "model": "a b"}, headers=bearer()).status_code == 400
    assert hub.lib.dispatch.calls == []
    r = c.post("/api/sessions/new", json={**ok, "permission_mode": "plan", "title": "T", "model": "sonnet"},
               headers=bearer())
    assert r.status_code == 200, r.text
    res = r.json()
    # the body's permission_mode is ignored: the mode is the hub's (make_cfg: auto)
    assert res["session_id"] == STUB_SID and res["permission_mode"] == "auto"
    assert res["attach"]["alias_command"] == f"{TEAM_ALIAS} attach {STUB_BG}" and res["capacity"]["level"] == "ok"
    call = hub.lib.dispatch.calls[-1]
    assert call[:6] == ("launch", "team", str(tmp_path), "do it", "T", "sonnet")
    assert hub.lib.messaging.started == []                 # the old headless path is gone
    r = c.post("/api/sessions/new", json={**ok, "profile": "default"}, headers=bearer())
    assert r.status_code == 409
    assert r.json()["error"].startswith("account 'default' is not set up for dispatch (dispatch=false in config.json)")
    bypass = stub_hub(make_cfg(permission_mode="bypassPermissions"))
    res = client(bypass).post("/api/sessions/new", json=ok, headers=bearer()).json()
    assert res["permission_mode"] == "bypassPermissions"
    r = c.post("/api/sessions/new", json={**ok, "prompt": "refuse me"}, headers=bearer())
    assert r.status_code == 409 and "refused" in r.json()["error"]
    hub.lib.dispatch.launch_result = {"ok": False, "untrusted": True, "detail": "Workspace not trusted (stub)"}
    r = c.post("/api/sessions/new", json=ok, headers=bearer())
    assert r.status_code == 502 and "not trusted" in r.json()["error"]


# ----------------------------------------------------------------- digest + NEEDS YOU wiring

def test_digest_and_needs_you_take_the_jobs_sections(monkeypatch, real_hub):
    """The real digest / NEEDS YOU code over a hub DB (conftest.real_hub: empty by default), with the
    jobs module swapped for the stub (hub/jobs.py itself is tested in test_server_dispatch_real.py)."""
    import sys
    from hub import alerts, drive_reports
    stub = StubJobs()
    stub.rows[7] = {"id": 7, "status": "failed", "profile": "team", "title": "Nightly (synthetic)",
                    "cwd": r"C:\Users\alex\Code", "error": "claude exited 1", "finished_at": "2026-12-11T10:00:00Z"}
    monkeypatch.setitem(sys.modules, "hub.jobs", stub)
    import hub as hubpkg
    monkeypatch.setattr(hubpkg, "jobs", stub, raising=False)
    text = alerts.digest(real_hub.conn, since="1h")
    assert "== Dispatcher ==" in text and "stub: 1 job(s) since" in text
    # the account label comes from config.json (id + alias when the profile has one)
    labels = drive_reports.profile_labels(make_cfg())
    assert labels["team"] == f"team ({TEAM_ALIAS})" and labels["personal"] == "personal"
    items, notes = drive_reports.needs_you_items(real_hub.conn, labels=labels)
    mine = [i for i in items if i["group"] == "jobs"]
    assert mine == [{"key": "job:7:job_failed", "since": mine[0]["since"], "what": "Dispatcher job failed",
                     "account": f"team ({TEAM_ALIAS})", "session": 'job #7 "Nightly (synthetic)"',
                     "folder": r"C:\Users\alex\Code", "needs": "claude exited 1", "group": "jobs"}]
    plain, _ = drive_reports.needs_you_items(real_hub.conn)             # no config at hand: the id itself
    assert [i["account"] for i in plain if i["group"] == "jobs"] == ["team"]
    assert mine[0]["since"].year == 2026 and mine[0]["since"].tzinfo is None
    assert "1 dispatcher item" in drive_reports._count_text(items)
    # a broken dispatcher never breaks either report
    stub.digest_section = lambda conn, since: 1 / 0
    stub.needs_you = lambda conn: 1 / 0
    assert "unavailable: ZeroDivisionError" in alerts.digest(real_hub.conn, since="1h")
    items, notes = drive_reports.needs_you_items(real_hub.conn)
    assert any("dispatcher could not be read" in n for n in notes)


# ----------------------------------------------------------------- CLI against a real server (stubs)

def test_cli_dispatch_commands(dispatch_server, tmp_path, monkeypatch, capsys):
    from hub import cli
    cfg = types.SimpleNamespace(port=dispatch_server.port, api_token=dispatch_server.token, profiles=[])
    monkeypatch.setattr(cli, "_cfg", lambda: cfg)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    jobs = dispatch_server.jobs
    assert cli.main(["dispatch", "team", str(tmp_path), "run", "the", "tests", "--title", "Tests", "--priority", "1",
                     "--retries", "2", "--max-runtime", "30", "--model", "sonnet"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("job #1: started") and f"claude attach {STUB_BG}" in out
    assert jobs.created[-1] == dict(profile="team", cwd=str(tmp_path), prompt="run the tests", title="Tests",
                                    priority=1, when=None, recurrence=None, max_runtime_min=30, retries=2,
                                    model="sonnet", created_by="cli")
    assert cli.main(["dispatch", "personal", str(tmp_path), "later", "--when", "tonight", "--repeat",
                     "daily 06:00", "--no-wait"]) == 0
    assert "queued for" in capsys.readouterr().out
    assert cli.main(["jobs"]) == 0
    out = capsys.readouterr().out
    assert "#2" in out and "queued" in out and "repeats daily 06:00" in out and "#1" in out and "running" in out
    assert cli.main(["jobs", "--status", "queued", "--json"]) == 0
    assert [j["id"] for j in json.loads(capsys.readouterr().out)] == [2]
    assert cli.main(["cancel", "#2"]) == 0 and "job #2 cancelled" in capsys.readouterr().out
    assert cli.main(["cancel", "2"]) == 1 and "already cancelled" in capsys.readouterr().err
    assert cli.main(["resume", "team", LIVE_SID, "keep", "going"]) == 0
    assert dispatch_server.dispatch.calls[-1][:4] == ("resume", "team", LIVE_SID, UNKNOWN_LINE + "\nkeep going")
    assert f"attach: {TEAM_ALIAS} attach" in capsys.readouterr().out
    assert cli.main(["restart", "team", LIVE_SID]) == 0 and "restarted team" in capsys.readouterr().out
    assert cli.main(["restart", "team", BUSY_SID]) == 1 and "idle" in capsys.readouterr().err
    jobs.add_pause("client")
    assert cli.main(["pauses"]) == 0 and "client" in capsys.readouterr().out
    assert cli.main(["pauses", "--unpause", "client"]) == 0
    assert "lifted the pause on client" in capsys.readouterr().out and jobs.paused == {}
    assert cli.main(["dispatch", "team", str(tmp_path)]) == 1 and "prompt is required" in capsys.readouterr().err


def test_cli_dispatch_commands_report_hub_not_running(monkeypatch, capsys):
    from conftest import free_port
    from hub import cli
    cfg = types.SimpleNamespace(port=free_port(), api_token="x", profiles=[])
    monkeypatch.setattr(cli, "_cfg", lambda: cfg)
    for argv in (["dispatch", "team", ".", "x"], ["jobs"], ["cancel", "1"], ["resume", "team", "abc"],
                 ["restart", "team", "abc"], ["pauses"]):
        assert cli.main(argv) == cli.EXIT_DOWN, argv
        assert capsys.readouterr().out.strip() == "hub not running"


def test_reports_are_quiet_while_jobs_py_is_absent(monkeypatch, real_hub):
    """No hub/jobs.py (simulated): no Dispatcher section, no NEEDS YOU note, no error line."""
    import sys
    import hub as hubpkg
    from hub import alerts, drive_reports
    monkeypatch.setitem(sys.modules, "hub.jobs", None)
    monkeypatch.delattr(hubpkg, "jobs", raising=False)
    assert alerts.jobs_module() == (None, None)
    text = alerts.digest(real_hub.conn, since="1h")
    assert "Dispatcher" not in text and "unavailable" not in text
    _, notes = drive_reports.needs_you_items(real_hub.conn)
    assert not any("dispatcher" in n for n in notes)
