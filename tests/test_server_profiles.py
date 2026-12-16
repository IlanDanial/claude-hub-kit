"""Profiles from config.json, through the hub's HTTP API (hub/server.py).

* A PC with one account: the lone "default" profile (the standard Claude Code folder) is
  dispatchable like any other and works end to end: listed, offered, dispatched, started,
  resumed, restarted, with plain attach hints and the configured permission mode.
* A profile with dispatch=false is watched but never dispatched: every route that starts or
  resumes refuses it with the generic text, before anything is started.
* GET /api/profiles has the same fields for every profile, in config.json order, and follows
  config.json (old-style entries, a file without profiles, edits picked up without a restart).
* The engine integration is gone: no route, no stats key, no CLI command, no MCP tool, no
  Hub(engine=) argument.

No real Claude session is started: test_server_dispatch_stubs's StubJobs / StubDispatch stand in
for hub/jobs.py and hub/dispatch.py.
"""
from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import os
import types
from pathlib import Path

import pytest
from test_server_dispatch_stubs import STUB_BG, STUB_SID, stub_hub
from test_server_fakes import API_TOKEN, HOOK_SECRET, HOME, bearer, client, make_cfg, single_cfg

from hub import cli, server
from hub import config as hubconfig
from hub.stamp import UNKNOWN_LINE

LIVE_SID = "11111111-aaaa-bbbb-cccc-000000000001"
TEAM_ALIAS = "hubteam"          # a profile alias, as config.json may set one
FIELDS = {"id", "account", "label", "alias", "config_dir", "dispatch", "chrome", "remote_control", "logged_in"}
OFF = "account 'default' is not set up for dispatch (dispatch=false in config.json)"
BYPASS = server.BYPASS


def _body(tmp_path, **kw):
    return {"profile": "default", "cwd": str(tmp_path), "prompt": "run the checks", **kw}


def _watch_only_default():
    return make_cfg(profiles=[hubconfig.Profile(id="default", config_dir=HOME / ".claude", env_unset=True,
                                                dispatch=False)])


# ----------------------------------------------------------------- one account: the lone "default"

@pytest.mark.parametrize("mode,word", [("auto", "auto"), (BYPASS, "bypass")])
def test_lone_default_profile_end_to_end(tmp_path, mode, word, monkeypatch):
    guard = tmp_path / "duet-settings.json"                     # the guard is installed: bypass means bypass
    guard.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_HUB_GUARD_SETTINGS", str(guard))
    hub = stub_hub(single_cfg(permission_mode=mode))
    c = client(hub)
    h = bearer()
    profs = c.get("/api/profiles", headers=h).json()
    assert profs == [{"id": "default", "account": "", "label": "default", "alias": None,
                      "config_dir": str(HOME / ".claude"), "dispatch": True, "chrome": False,
                      "remote_control": False, "logged_in": None}]
    info = c.get("/api/dispatch", headers=h).json()
    assert [p["id"] for p in info["profiles"]] == ["default"] and info["permission_mode"] == mode

    # queued work, started at once
    r = c.post("/api/dispatch", json=_body(tmp_path, title="checks"), headers=h)
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["started"] and res["job"]["profile"] == "default" and res["permission_mode"] == mode
    assert f"claude attach {STUB_BG}" in res["detail"] and f"in {word} mode" in res["detail"]
    assert hub.lib.jobs.created[-1]["profile"] == "default"
    # a live session right now: the standard folder needs no CLAUDE_CONFIG_DIR in the hint
    r = c.post("/api/sessions/new", json=_body(tmp_path), headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["permission_mode"] == mode
    assert r.json()["attach"] == {"id": STUB_BG, "command": f"claude attach {STUB_BG}", "alias_command": None,
                                  "full_command": f"claude attach {STUB_BG}", "note": r.json()["attach"]["note"]}
    assert hub.lib.dispatch.calls[-1][:2] == ("launch", "default")
    # resume and restart under the hub's control
    r = c.post(f"/api/sessions/default/{LIVE_SID}/resume", json={"prompt": "go on"}, headers=h)
    assert r.status_code == 200 and r.json()["session_id"] == STUB_SID, r.text
    assert r.json()["attach"]["full_command"] == f"claude attach {STUB_BG}"
    assert hub.lib.dispatch.calls[-1][:4] == ("resume", "default", LIVE_SID, UNKNOWN_LINE + "\ngo on")
    r = c.post(f"/api/sessions/default/{LIVE_SID}/restart-bypass", headers=h)
    assert r.status_code == 200 and r.json()["restarted"], r.text
    info = c.get(f"/api/sessions/default/{LIVE_SID}/control", headers=h).json()
    assert info["hub_permission_mode"] == mode and info["dispatchable"] is True
    # pauses take the lone account too
    r = c.post("/api/pauses", json={"profile": "default", "action": "unpause"}, headers=h)
    assert r.status_code == 200 and r.json()["pauses"] == []
    # another id is unknown here, and the refusal names the one there is
    r = c.post("/api/dispatch", json=_body(tmp_path, profile="team"), headers=h)
    assert r.status_code == 400 and r.json()["error"] == "unknown account 'team': use one of default"
    # the digest is asked for this PC's accounts
    assert c.get("/api/digest", headers=h).status_code == 200
    assert hub.lib.alerts.digest_profiles == ["default"]


# ----------------------------------------------------------------- dispatch=false

def test_dispatch_false_is_refused_with_the_generic_text(tmp_path):
    hub = stub_hub(_watch_only_default())
    c = client(hub)
    h = bearer()
    assert c.get("/api/profiles", headers=h).json()[0]["dispatch"] is False
    assert c.get("/api/dispatch", headers=h).json()["profiles"] == []
    refusals = [c.post("/api/dispatch", json=_body(tmp_path), headers=h),
                c.post("/api/sessions/new", json=_body(tmp_path), headers=h),
                c.post(f"/api/sessions/default/{LIVE_SID}/resume", json={}, headers=h),
                c.post(f"/api/sessions/default/{LIVE_SID}/restart-bypass", headers=h)]
    for r in refusals:
        assert r.status_code == 409 and r.json()["error"] == OFF, r.text      # nothing usable: no "use one of"
        assert "desktop" not in r.json()["error"]
    r = c.post("/api/dispatch", json=_body(tmp_path, profile="zzz"), headers=h)
    assert r.status_code == 400 and r.json()["error"] == "unknown account 'zzz': use one of (none)"
    assert hub.lib.jobs.created == [] and not [x for x in hub.lib.dispatch.calls if x[0] != "control_info"]
    # the hub still watches it: its sessions are listed
    assert any(r["profile"] == "default" for r in c.get("/api/sessions", headers=h).json())


def test_dispatch_false_next_to_dispatchable_accounts_names_them(tmp_path):
    hub = stub_hub(make_cfg())                     # default (dispatch=false), personal, team, client
    r = client(hub).post("/api/dispatch", json=_body(tmp_path), headers=bearer())
    assert r.status_code == 409 and r.json()["error"] == OFF + "; use one of personal, team, client"


# ----------------------------------------------------------------- the profile list follows config.json

def _write(data_dir: Path, raw: dict) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "config.json").write_text(json.dumps({"api_token": API_TOKEN, "hook_secret": HOOK_SECRET, **raw}),
                                          encoding="utf-8")


def _hub_on(data_dir: Path):
    """A hub whose config comes from config.json in `data_dir`, re-read like the running hub does."""
    hub = stub_hub(hubconfig.load(data_dir))
    hub.lib.config = types.SimpleNamespace(load=lambda: hubconfig.load(data_dir))
    return hub


def test_profile_list_fields_from_old_and_new_entries(tmp_path):
    d = tmp_path / "hub-data"
    _write(d, {"profiles": [
        # as the old version wrote them: only id, config_dir, account, env_unset
        {"id": "default", "config_dir": str(HOME / ".claude"), "account": "alex@example.com", "env_unset": True},
        {"id": "team", "config_dir": str(HOME / ".claude-team"), "account": "", "env_unset": False},
        # the new keys, plus one the hub does not know (ignored)
        {"id": "lab", "config_dir": str(HOME / ".claude-lab"), "alias": TEAM_ALIAS, "dispatch": False,
         "chrome": True, "remote_control": True, "colour": "green"},
    ]})
    c = client(_hub_on(d))
    profs = c.get("/api/profiles", headers=bearer()).json()
    assert [p["id"] for p in profs] == ["default", "team", "lab"]                   # config.json order
    assert all(set(p) == FIELDS for p in profs)
    by = {p["id"]: p for p in profs}
    assert by["default"]["account"] == "alex@example.com" and by["default"]["config_dir"] == str(HOME / ".claude")
    for pid in ("default", "team"):                                                   # old entries: the defaults
        assert by[pid]["dispatch"] is True and by[pid]["chrome"] is False and by[pid]["alias"] is None
        assert by[pid]["remote_control"] is False and by[pid]["label"] == pid
    assert by["lab"] == {"id": "lab", "account": "", "label": f"lab ({TEAM_ALIAS})", "alias": TEAM_ALIAS,
                         "config_dir": str(HOME / ".claude-lab"), "dispatch": False, "chrome": True,
                         "remote_control": True, "logged_in": None}
    assert [p["id"] for p in c.get("/api/dispatch", headers=bearer()).json()["profiles"]] == ["default", "team"]


def test_config_without_profiles_is_the_lone_default(tmp_path):
    d = tmp_path / "hub-data"
    _write(d, {})
    profs = client(_hub_on(d)).get("/api/profiles", headers=bearer()).json()
    home = Path(os.environ["USERPROFILE"])                       # conftest's fake home
    assert [(p["id"], p["config_dir"], p["dispatch"]) for p in profs] == [("default", str(home / ".claude"), True)]


def test_profile_edits_apply_without_a_restart(tmp_path):
    d = tmp_path / "hub-data"
    _write(d, {"profiles": [{"id": "default", "config_dir": str(HOME / ".claude"), "env_unset": True}]})
    hub = _hub_on(d)
    c = client(hub)
    h = bearer()
    assert c.post("/api/dispatch", json=_body(tmp_path, profile="team"), headers=h).status_code == 400
    _write(d, {"profiles": [
        {"id": "default", "config_dir": str(HOME / ".claude"), "env_unset": True, "dispatch": False},
        {"id": "team", "config_dir": str(HOME / ".claude-team"), "alias": TEAM_ALIAS}]})
    hub.reload_config()                            # what the roster loop does every 15 s
    assert [p["id"] for p in c.get("/api/profiles", headers=h).json()] == ["default", "team"]
    assert [p["id"] for p in c.get("/api/dispatch", headers=h).json()["profiles"]] == ["team"]
    r = c.post("/api/dispatch", json=_body(tmp_path, profile="team"), headers=h)
    assert r.status_code == 200 and r.json()["job"]["profile"] == "team", r.text
    assert c.post("/api/dispatch", json=_body(tmp_path), headers=h).json()["error"] == OFF + "; use one of team"
    # the dispatcher keeps a live view of the config, not the one it started with
    assert hub.lib.jobs.cfgs[-1].profile("team").alias == TEAM_ALIAS


# ----------------------------------------------------------------- the engine integration is gone

def test_engine_routes_and_commands_are_gone():
    from hub import db, mcp_server
    from hub.connector.tools import TOOL_NAMES

    assert importlib.util.find_spec("hub.engine") is None
    assert "engine" not in inspect.signature(server.Hub).parameters
    with pytest.raises(TypeError):
        server.Hub(make_cfg(), None, None, engine=True)
    conn = db.open_db(":memory:")
    try:
        hub = stub_hub(conn=conn)
        c = client(hub)
        assert c.get("/api/engine", headers=bearer()).status_code == 404
        stats = c.get("/api/stats", headers=bearer()).json()
        assert "engine" not in stats and "ingest" in stats
        digest = c.get("/api/digest?since=1d", headers=bearer()).text
        assert "engine" not in digest.lower()
    finally:
        conn.close()
    assert "engine" not in cli.build_parser().format_help().lower()
    with pytest.raises(SystemExit):
        cli.main(["engine"])
    names = {t.name for t in asyncio.run(mcp_server.build_server().list_tools())}
    assert "hub_engine" not in names and "hub_digest" in names
    assert "hub_engine" not in TOOL_NAMES
    js = (Path(server.__file__).parent / "static" / "app.js").read_text(encoding="utf-8")
    assert "/api/engine" not in js


def test_cli_status_line_names_the_profiles():
    assert cli._profiles_line(single_cfg()) == "profiles: default; dispatched sessions run in auto mode"
    assert cli._profiles_line(make_cfg(permission_mode=BYPASS)) == \
        "profiles: default (watch only), personal, team, client; dispatched sessions run in bypass mode"


@pytest.mark.skipif(os.name != "nt", reason="the stand-in is a .cmd file")
def test_cli_logged_in_runs_the_configured_claude_program(tmp_path, monkeypatch):
    """CLAUDE_HUB_CLAUDE_EXE names the claude program (a trial run's stand-in): the sign-in check
    runs that one, with the account's CLAUDE_CONFIG_DIR, and never a `claude` that is merely on
    the PATH (there it would be the real program, asked about a trial's account)."""
    on_path = tmp_path / "on-path"
    on_path.mkdir()
    (on_path / "claude.cmd").write_bytes(b'@echo off\r\necho ran> "%~dp0ran.txt"\r\necho {"loggedIn": false}\r\n')
    monkeypatch.setenv("PATH", str(on_path) + os.pathsep + os.environ.get("PATH", ""))
    stub = tmp_path / "my stub" / "claude.cmd"
    stub.parent.mkdir()
    stub.write_bytes(b'@echo off\r\necho %CLAUDE_CONFIG_DIR%> "%~dp0seen.txt"\r\n'
                     b'echo {"loggedIn": true, "authMethod": "claude.ai"}\r\n')
    monkeypatch.setenv("CLAUDE_HUB_CLAUDE_EXE", str(stub))
    prof = hubconfig.Profile(id="team", config_dir=tmp_path / ".claude-team")
    assert server.cli_logged_in(prof) is True
    assert (stub.parent / "seen.txt").read_text(encoding="ascii").strip() == str(prof.config_dir)
    assert not (on_path / "ran.txt").exists()
    stub.write_bytes(b'@echo off\r\necho {"loggedIn": false}\r\n')
    assert server.cli_logged_in(prof) is False
    stub.write_bytes(b'@echo off\r\necho not json\r\n')
    assert server.cli_logged_in(prof) is None
