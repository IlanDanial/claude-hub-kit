"""hub.dispatch without starting any session: exact command lines per account and permission mode,
the guard, Chrome per profile, prompt spill, workspace trust, the restart refusals (busy, prompting,
Remote Control), the refusal of profiles that are not set up for dispatch, the single default
profile, resume (same id vs copy) and control_info.

`claude` itself is replaced by a recorder (run_cli / messaging._spawn), so nothing here starts a
session. Accounts are temp folders listed in a temp Config; roster rows, session files and job
state files in them are small literal cases (a busy session, a prompt on screen, a Remote Control
host). Two tests at the end read the installing user's own Claude folders, read-only, and only
with CLAUDE_HUB_LIVE=1.
"""
from __future__ import annotations

import json
import os
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

import conftest
from hub import alerts, board, config, dispatch, messaging, roster
from test_data_support import open_db

CLAUDE = config.claude_exe()
OLD = "0a1b2c3d-1111-4222-8333-444455556666"
NEW = "9f8e7d6c-1111-4222-8333-444455556666"
PIPE = "\\\\.\\pipe\\LOCAL\\cc-msg-" + "cd" * 16
BYPASS = "bypassPermissions"
ASK = "Claude needs your permission to use" + " Grep"      # Claude Code's own wording


# --------------------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------------------
@pytest.fixture
def guard(tmp_path, monkeypatch):
    g = tmp_path / "guard" / "duet-settings.json"
    g.parent.mkdir()
    g.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_HUB_GUARD_SETTINGS", str(g))
    return str(g)


@pytest.fixture
def no_guard(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_HUB_GUARD_SETTINGS", str(tmp_path / "missing" / "duet-settings.json"))


def _config(tmp_path, mode=BYPASS):
    """default (the standard folder: env_unset), personal (chrome, alias `cp`), team, client and
    viewer (dispatch=false), each in its own temp folder."""
    profiles = []
    for pid, extra in (("default", dict(env_unset=True)), ("personal", dict(chrome=True, alias="cp")),
                       ("team", {}), ("client", {}), ("viewer", dict(dispatch=False))):
        d = tmp_path / ("cfg-" + pid)
        for sub in ("projects", "sessions", "jobs"):
            (d / sub).mkdir(parents=True)
        profiles.append(config.Profile(id=pid, config_dir=d, **extra))
    data = tmp_path / "hubdata"
    data.mkdir()
    return config.Config(profiles=profiles, data_dir=data, db_path=data / "hub.duckdb", permission_mode=mode)


@pytest.fixture
def acct(tmp_path, monkeypatch):
    """A temp Config in bypass mode (set ns.cfg.permission_mode = "auto" for the other mode), with
    `claude` replaced by a recorder and the login check answered 'logged in'."""
    cfg = _config(tmp_path)
    work = tmp_path / "Code" / "proj"
    work.mkdir(parents=True)
    calls = []
    replies = []

    def fake_cli(profile, args, cwd=None, timeout=dispatch.CLI_TIMEOUT_S):
        calls.append({"profile": profile.id, "args": list(args), "cwd": cwd})
        return replies.pop(0) if replies else (0, "")

    spawned = []

    class P:
        pid = 4242

    def fake_spawn(profile, args, cwd, log_name, cfg=None):
        spawned.append({"profile": profile.id, "args": list(args), "cwd": cwd, "cfg": cfg})
        return P()

    monkeypatch.setattr(dispatch, "run_cli", fake_cli)
    monkeypatch.setattr(dispatch, "PID_TIMEOUT_S", 0.0)
    monkeypatch.setattr(messaging, "_spawn", fake_spawn)
    monkeypatch.setattr(messaging, "logged_in", lambda prof: (True, "logged in"))
    ns = type("Acct", (), {})()
    ns.cfg, ns.calls, ns.replies, ns.spawned, ns.cwd, ns.tmp = cfg, calls, replies, spawned, str(work), tmp_path
    ns.prof = cfg.profile
    return ns


def _trust(prof, *folders):
    Path(prof.claude_json).write_text(json.dumps(
        {"projects": {f.replace("\\", "/"): {"hasTrustDialogAccepted": True} for f in folders}}), encoding="utf-8")


def _job(prof, sid, flags, state="done", short=None, tempo="idle"):
    d = Path(prof.config_dir) / "jobs" / (short or sid[:8])
    d.mkdir(parents=True, exist_ok=True)
    (d / "state.json").write_text(json.dumps({"sessionId": sid, "respawnFlags": flags, "state": state,
                                              "detail": "did the thing", "tempo": tempo, "name": "n",
                                              "providerEnv": {"SECRET": "never-read"}}), encoding="utf-8")


def _session_file(prof, sid, pid=None, **extra):
    pid = pid or os.getpid()
    data = {"pid": pid, "sessionId": sid, "cwd": extra.pop("cwd", "C:\\x"), "kind": "interactive",
            "entrypoint": "cli", "status": "idle", "messagingSocketPath": PIPE}
    data.update(extra)
    (Path(prof.config_dir) / "sessions" / ("%d.json" % pid)).write_text(json.dumps(data), encoding="utf-8")


def _transcript(prof, sid, cwd, mode="default"):
    d = Path(prof.config_dir) / "projects" / "C--x"
    d.mkdir(parents=True, exist_ok=True)
    (d / (sid + ".jsonl")).write_text(
        json.dumps({"type": "permission-mode", "permissionMode": mode, "sessionId": sid}) + "\n" +
        json.dumps({"type": "user", "cwd": cwd, "sessionId": sid, "permissionMode": mode,
                    "message": {"role": "user", "content": "hi"}}) + "\n", encoding="utf-8")


def _roster(conn, profile, sid, *, cwd, pid=None, live=True, kind="interactive", status="idle", state=None,
            bg_id=None, socket=None):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    conn.execute("INSERT INTO roster(profile, session_id, pid, live, kind, status, state, bg_id, cwd, name, "
                 "started_at, status_at, socket_path, source, seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'n', ?, ?, "
                 "?, 'file', ?)", [profile, sid, pid or os.getpid(), live, kind, status, state, bg_id, cwd, now, now,
                                   socket, now])


# --------------------------------------------------------------------------------------
# command lines: permission mode x guard x chrome
# --------------------------------------------------------------------------------------
@pytest.mark.parametrize("profile_id, chrome", [("default", False), ("personal", True), ("team", False)])
def test_start_command_bypass_with_guard(acct, profile_id, chrome, guard):
    args = dispatch.start_args(profile_id, "fix the tests", name="Nightly", model="sonnet", cfg=acct.cfg)
    want = ["--bg", "--permission-mode", BYPASS, "--settings", guard] + (["--chrome"] if chrome else []) \
        + ["-n", "Nightly", "--model", "sonnet", "fix the tests"]
    assert args == want


@pytest.mark.parametrize("profile_id, chrome", [("default", False), ("personal", True), ("team", False)])
def test_start_command_is_never_bypass_without_the_guard(acct, profile_id, chrome, no_guard):
    """config.json asks for bypass, the guard's settings file is not there: auto mode, no guard flag."""
    assert dispatch.guard_settings(acct.cfg) is None
    assert dispatch.configured_mode(acct.cfg) == BYPASS and dispatch.target_mode(acct.cfg) == "auto"
    assert dispatch.start_args(profile_id, "go", cfg=acct.cfg) == \
        ["--bg", "--permission-mode", "auto"] + (["--chrome"] if chrome else []) + ["go"]
    assert dispatch.mode_flags(acct.cfg) == ["--permission-mode", "auto"]


def test_mode_note_says_why_the_mode_is_not_the_configured_one(acct, tmp_path, monkeypatch):
    missing = tmp_path / "missing" / "duet-settings.json"
    monkeypatch.setenv("CLAUDE_HUB_GUARD_SETTINGS", str(missing))
    note = dispatch.mode_note(acct.cfg)
    assert note == ("the Duet guard is not installed (%s is missing), so this session runs in auto mode instead of "
                    "bypass mode; setup.ps1 -Preset full installs the guard" % missing)
    missing.parent.mkdir()
    missing.write_text("{}", encoding="utf-8")                  # the guard is there: bypass, nothing to say
    assert dispatch.mode_note(acct.cfg) is None and dispatch.target_mode(acct.cfg) == BYPASS
    missing.unlink()
    acct.cfg.permission_mode = "auto"                           # auto is what was asked for: nothing to say
    assert dispatch.mode_note(acct.cfg) is None and dispatch.target_mode(acct.cfg) == "auto"


def test_no_command_line_asks_for_bypass_without_the_guards_settings_file(acct, tmp_path, monkeypatch):
    """Every command line the dispatcher builds, with and without the guard, also for sessions whose
    saved flags ask for bypass: bypassPermissions only ever appears together with --settings <guard>."""
    g = tmp_path / "g" / "duet-settings.json"
    monkeypatch.setenv("CLAUDE_HUB_GUARD_SETTINGS", str(g))
    sid = str(uuid.uuid4())
    saved_sets = [None, ["--permission-mode", BYPASS], ["--dangerously-skip-permissions", "--model", "haiku"],
                  ["--permission-mode=bypassPermissions", "--settings", str(g), "--chrome"],
                  ["--allow-dangerously-skip-permissions", "--settings=" + str(g)]]

    def lines():
        for pid in ("default", "personal", "team", "client"):
            yield dispatch.start_args(pid, "go", name="n", model="haiku", cfg=acct.cfg)
            yield dispatch.headless_args(pid, sid, "go", cfg=acct.cfg)
            yield dispatch.headless_args(pid, sid, "go", resume=True, cfg=acct.cfg)
            for saved in saved_sets:
                yield dispatch.resume_args(pid, sid, "go", saved=saved, cfg=acct.cfg)

    for installed in (False, True):
        if installed:
            g.parent.mkdir()
            g.write_text("{}", encoding="utf-8")
        seen = list(lines())
        for args in seen:
            assert "--dangerously-skip-permissions" not in args and "--allow-dangerously-skip-permissions" not in args
            assert dispatch.flags_mode(args) == (BYPASS if installed else "auto"), args
            assert dispatch._flag_values(args, "--settings") == ([str(g)] if installed else []), args
        assert len(seen) == 4 * (3 + len(saved_sets))
    # the lookup can be overridden, and the rule stays: no file given, no bypass
    assert dispatch.mode_flags(acct.cfg, guard=None) == ["--permission-mode", "auto"]
    assert dispatch.mode_flags(acct.cfg, guard="X:\\g.json") == ["--permission-mode", BYPASS, "--settings", "X:\\g.json"]
    assert dispatch.target_mode(acct.cfg, guard=None) == "auto" and dispatch.target_mode(acct.cfg) == BYPASS


@pytest.mark.parametrize("profile_id, chrome", [("default", False), ("personal", True), ("team", False)])
@pytest.mark.parametrize("with_guard", [True, False])
def test_start_command_auto_mode_never_takes_the_guard(acct, profile_id, chrome, with_guard, tmp_path, monkeypatch):
    g = tmp_path / "g.json"
    if with_guard:
        g.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_HUB_GUARD_SETTINGS", str(g))
    acct.cfg.permission_mode = "auto"
    assert dispatch.target_mode(acct.cfg) == "auto"
    assert dispatch.start_args(profile_id, "go", name="t", cfg=acct.cfg) == \
        ["--bg", "--permission-mode", "auto"] + (["--chrome"] if chrome else []) + ["-n", "t", "go"]
    assert dispatch.mode_flags(acct.cfg) == ["--permission-mode", "auto"]


def test_mode_comes_from_config_only(acct, guard):
    assert dispatch.target_mode(acct.cfg) == BYPASS == dispatch.configured_mode(acct.cfg)
    for junk in ("plan", "", None, "default"):                # anything else is treated as auto
        acct.cfg.permission_mode = junk
        assert dispatch.target_mode(acct.cfg) == "auto" == dispatch.configured_mode(acct.cfg)
        assert dispatch.mode_note(acct.cfg) is None
    acct.cfg.permission_mode = "bypass"
    assert dispatch.session_flags("team", acct.cfg) == ["--permission-mode", BYPASS, "--settings", guard]
    assert dispatch.mode_text(BYPASS) == "bypass mode" and dispatch.mode_text("auto") == "auto mode"


def test_guard_path_from_config_and_environment(acct, tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_HUB_GUARD_SETTINGS", raising=False)
    g = tmp_path / "Program Files" / "duet-settings.json"         # a path with a space, as the real one has
    acct.cfg.guard_settings = g
    assert dispatch.guard_path(acct.cfg) == str(g) and dispatch.guard_settings(acct.cfg) is None
    assert dispatch.session_flags("team", acct.cfg) == ["--permission-mode", "auto"]     # not installed: never bypass
    assert str(g) in dispatch.mode_note(acct.cfg)
    g.parent.mkdir()
    g.write_text("{}", encoding="utf-8")
    assert dispatch.guard_settings(acct.cfg) == str(g) and dispatch.mode_note(acct.cfg) is None
    assert dispatch.session_flags("team", acct.cfg) == ["--permission-mode", BYPASS, "--settings", str(g)]
    line = dispatch.command_line(dispatch.start_args("personal", "hello world", cfg=acct.cfg))
    assert line == subprocess.list2cmdline(CLAUDE + ["--bg", "--permission-mode", BYPASS, "--settings", str(g),
                                                     "--chrome", "hello world"])
    assert '"%s"' % g in line                                   # quoted on the command line
    other = tmp_path / "other.json"
    other.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_HUB_GUARD_SETTINGS", str(other))   # the variable wins over config.json
    assert dispatch.guard_settings(acct.cfg) == str(other)
    assert config.default_guard_settings().parts[-3:] == ("ClaudeCode", "duet", "duet-settings.json")


def test_chrome_follows_the_profile(acct, no_guard):
    acct.cfg.permission_mode = "auto"
    acct.prof("team").chrome = True
    acct.prof("personal").chrome = False
    assert "--chrome" in dispatch.start_args("team", "x", cfg=acct.cfg)
    assert "--chrome" not in dispatch.start_args("personal", "x", cfg=acct.cfg)
    sid = str(uuid.uuid4())
    assert dispatch.headless_args("team", sid, "p", cfg=acct.cfg) == \
        ["-p", "--session-id", sid, "--permission-mode", "auto", "--chrome", "p"]
    # a Profile object works as well as its id
    assert dispatch.start_args(acct.prof("team"), "x", cfg=acct.cfg) == dispatch.start_args("team", "x", cfg=acct.cfg)
    assert dispatch.saved_flags_ok("team", ["--permission-mode", "auto", "--chrome"], cfg=acct.cfg)
    assert not dispatch.saved_flags_ok("team", ["--permission-mode", "auto"], cfg=acct.cfg)       # Chrome missing
    assert dispatch.saved_flags_ok("personal", ["--permission-mode", "auto"], cfg=acct.cfg)


def test_headless_and_resume_commands(acct, guard):
    sid = str(uuid.uuid4())
    assert dispatch.headless_args("client", sid, "p", name="x", model="haiku", cfg=acct.cfg) == \
        ["-p", "--session-id", sid, "--permission-mode", BYPASS, "--settings", guard,
         "-n", "x", "--model", "haiku", "p"]
    assert dispatch.headless_args("personal", sid, "p", resume=True, name="ignored", cfg=acct.cfg) == \
        ["-p", "--resume", sid, "--permission-mode", BYPASS, "--settings", guard, "--chrome", "p"]
    assert dispatch.resume_args("personal", sid, "more", keep_saved=True, cfg=acct.cfg) == \
        ["--bg", "--resume", sid, "more"]
    assert dispatch.resume_args("team", sid, None, cfg=acct.cfg) == ["--bg", "--resume", sid, "--permission-mode",
                                                                    BYPASS, "--settings", guard]
    acct.cfg.permission_mode = "auto"
    assert dispatch.resume_args("team", sid, "go on", cfg=acct.cfg) == \
        ["--bg", "--resume", sid, "--permission-mode", "auto", "go on"]


def test_carried_flags_keep_the_sessions_own_options(acct, guard):
    saved = ["--permission-mode", "default", "--settings", guard, "--chrome", "-n", "My task", "--model", "haiku",
             "--settings=C:\\mine.json", "--add-dir", "D:\\data", "--dangerously-skip-permissions", "--fork-session",
             "--permission-mode=plan"]
    assert dispatch.carried_flags(saved, acct.cfg) == ["-n", "My task", "--model", "haiku", "--settings=C:\\mine.json",
                                                       "--add-dir", "D:\\data"]
    sid = str(uuid.uuid4())
    # team keeps a --chrome the session was started with; the model can be overridden
    assert dispatch.resume_args("team", sid, "x", saved=saved, model="opus", cfg=acct.cfg) == \
        ["--bg", "--resume", sid, "--permission-mode", BYPASS, "--settings", guard, "--chrome",
         "-n", "My task", "--settings=C:\\mine.json", "--add-dir", "D:\\data", "--model", "opus", "x"]
    # in auto mode the guard file a session was once started with is not carried along either
    acct.cfg.permission_mode = "auto"
    assert dispatch.resume_args("team", sid, saved=["--permission-mode", BYPASS, "--settings", guard,
                                                    "--model", "haiku"], cfg=acct.cfg) == \
        ["--bg", "--resume", sid, "--permission-mode", "auto", "--model", "haiku"]


def test_saved_flags_ok(acct, guard):
    ok = lambda pid, flags: dispatch.saved_flags_ok(pid, flags, cfg=acct.cfg)     # noqa: E731
    assert ok("team", ["--permission-mode", BYPASS, "--settings", guard])
    assert ok("team", ["--dangerously-skip-permissions", "--settings=" + guard.upper()])
    assert not ok("team", ["--permission-mode", BYPASS])                                # no guard
    assert not ok("personal", ["--permission-mode", BYPASS, "--settings", guard])       # a chrome profile
    assert ok("personal", ["--permission-mode", BYPASS, "--settings", guard, "--chrome"])
    assert not ok("client", ["--permission-mode", "default", "--settings", guard])
    assert not ok("team", ["--permission-mode", "auto"])                                # the hub wants bypass
    acct.cfg.permission_mode = "auto"
    assert ok("team", ["--permission-mode", "auto"]) and ok("team", ["--permission-mode=auto", "--model", "haiku"])
    assert not ok("team", ["--permission-mode", BYPASS, "--settings", guard])           # the hub wants auto
    assert not ok("team", ["--model", "haiku"]) and not ok("team", ["--dangerously-skip-permissions"])


def test_saved_flags_ok_without_the_guard(acct, no_guard):
    """config.json asks for bypass, the guard is not installed: only auto flags fit, so no session
    is ever woken with saved bypass flags."""
    ok = lambda pid, flags: dispatch.saved_flags_ok(pid, flags, cfg=acct.cfg)     # noqa: E731
    assert ok("team", ["--permission-mode", "auto"]) and ok("personal", ["--permission-mode", "auto", "--chrome"])
    assert not ok("team", ["--permission-mode", BYPASS]) and not ok("team", ["--dangerously-skip-permissions"])
    assert not ok("team", ["--permission-mode", BYPASS, "--settings", dispatch.guard_path(acct.cfg)])


# --------------------------------------------------------------------------------------
# launch
# --------------------------------------------------------------------------------------
@pytest.mark.parametrize("profile_id", ["default", "personal", "team", "client"])
def test_launch_live_exact_command(acct, guard, profile_id):
    prof = acct.prof(profile_id)
    sid = str(uuid.uuid4())
    _job(prof, sid, ["--permission-mode", BYPASS], state="working")
    _session_file(prof, sid, kind="bg", jobId=sid[:8])
    acct.replies.append((0, "backgrounded · %s · Nightly\n  claude attach %s" % (sid[:8], sid[:8])))
    res = dispatch.launch(profile_id, acct.cwd, "check the build", name="Nightly", model="haiku", cfg=acct.cfg)
    call = acct.calls[-1]
    assert call["cwd"] == acct.cwd and call["profile"] == profile_id
    assert call["args"] == ["--bg", "--permission-mode", BYPASS, "--settings", guard] + \
        (["--chrome"] if profile_id == "personal" else []) + ["-n", "Nightly", "--model", "haiku", "check the build"]
    assert res["ok"] and res["mode"] == "live" and res["session_id"] == sid and res["bg_id"] == sid[:8]
    assert res["permission_mode"] == BYPASS and "bypass mode" in res["detail"]
    assert res["mode_note"] is None and "Note:" not in res["detail"]
    assert res["pid"] == os.getpid() and res["untrusted"] is False and not res["spilled"]
    assert res["command"] == subprocess.list2cmdline(CLAUDE + call["args"])


def test_launch_in_auto_mode(acct, guard):
    acct.cfg.permission_mode = "auto"
    prof = acct.prof("team")
    sid = str(uuid.uuid4())
    _job(prof, sid, ["--permission-mode", "auto"], state="working")
    acct.replies.append((0, "backgrounded · " + sid[:8]))
    res = dispatch.launch("team", acct.cwd, "check the build", cfg=acct.cfg)
    assert acct.calls[-1]["args"] == ["--bg", "--permission-mode", "auto", "check the build"]     # no guard flag
    assert res["ok"] and res["permission_mode"] == "auto" and "auto mode" in res["detail"]
    assert res["mode_note"] is None and "Note:" not in res["detail"]


@pytest.mark.parametrize("profile_id", ["default", "personal", "team", "client"])
def test_launch_without_the_guard_runs_in_auto_mode_and_says_so(acct, no_guard, profile_id):
    """config.json asks for bypass and the guard is not installed: the session starts in auto mode,
    and the result gives the mode that was used and the reason."""
    prof = acct.prof(profile_id)
    sid = str(uuid.uuid4())
    _job(prof, sid, ["--permission-mode", "auto"], state="working")
    acct.replies.append((0, "backgrounded · %s · Nightly\n  claude attach %s" % (sid[:8], sid[:8])))
    res = dispatch.launch(profile_id, acct.cwd, "check the build", name="Nightly", cfg=acct.cfg)
    call = acct.calls[-1]
    assert call["args"] == ["--bg", "--permission-mode", "auto"] + \
        (["--chrome"] if profile_id == "personal" else []) + ["-n", "Nightly", "check the build"]
    assert res["ok"] and res["mode"] == "live" and res["session_id"] == sid and res["permission_mode"] == "auto"
    assert res["mode_note"] == dispatch.mode_note(acct.cfg) and "the Duet guard is not installed" in res["mode_note"]
    assert "started in auto mode" in res["detail"] and res["detail"].endswith(". Note: " + res["mode_note"])
    assert BYPASS not in res["command"] and "--settings" not in res["command"]


def test_launch_without_the_guard_headless_and_failed_starts(acct, no_guard):
    """The headless fallback (a folder that is not trusted) follows the same rule, and a start
    that fails still names the mode it asked for."""
    msg = "Workspace not trusted. Run `claude` in %s once and accept the trust prompt, then retry." % acct.cwd
    acct.replies.append((1, msg))
    res = dispatch.launch("client", acct.cwd, "summarize", name="t", cfg=acct.cfg)
    assert res["ok"] and res["mode"] == "headless" and res["untrusted"] and res["permission_mode"] == "auto"
    assert acct.spawned[-1]["args"] == ["-p", "--session-id", res["session_id"], "--permission-mode", "auto",
                                        "-n", "t", "summarize"]
    assert "Ran headless because" in res["detail"] and res["detail"].endswith(". Note: " + res["mode_note"])
    acct.replies.append((1, msg))
    res = dispatch.launch("client", acct.cwd, "summarize", allow_headless=False, cfg=acct.cfg)
    assert not res["ok"] and res["untrusted"] and res["permission_mode"] == "auto" and res["mode_note"]
    acct.replies.append((1, "some error from claude"))
    res = dispatch.launch("client", acct.cwd, "x", cfg=acct.cfg)
    assert not res["ok"] and res["permission_mode"] == "auto" and res["mode_note"] and len(acct.spawned) == 1
    for call in acct.calls:
        assert dispatch.flags_mode(call["args"]) == "auto" and "--settings" not in call["args"]


def _fake_run(monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen.update(kw, argv=argv)
        return subprocess.CompletedProcess(argv, 0, b"backgrounded \xc2\xb7 abcdef12", b"")
    monkeypatch.setattr(dispatch.subprocess, "run", fake_run)
    return seen


def test_run_cli_cleans_the_environment(monkeypatch, tmp_path):
    keep = config._persistent_env_names()
    leaked = {k: "x" for k in ("CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDECODE", "ANTHROPIC_BASE_URL",
                               "CLAUDE_CODE_SESSION_ID", "MCP_CONNECTION_NONBLOCKING", "CLAUDE_CONFIG_DIR") if k not in keep}
    for k, v in leaked.items():
        monkeypatch.setenv(k, v)
    seen = _fake_run(monkeypatch)
    prof = config.Profile(id="client", config_dir=tmp_path / "claude-client")
    rc, out = dispatch.run_cli(prof, ["agents"], str(tmp_path))
    assert rc == 0 and "abcdef12" in out
    assert seen["argv"] == CLAUDE + ["agents"] and seen["cwd"] == str(tmp_path)
    assert seen["env"]["CLAUDE_CONFIG_DIR"] == str(prof.config_dir)
    for k in leaked:
        if k != "CLAUDE_CONFIG_DIR":
            assert k not in seen["env"]
    assert seen["stdin"] == subprocess.DEVNULL and seen["creationflags"] == dispatch.CREATE_NO_WINDOW
    dispatch.run_cli(prof, ["agents"])                           # no folder given: the home folder
    assert seen["cwd"] == str(config.home())


# --------------------------------------------------------------------------------------
# one account: the default profile of a PC whose config.json lists none
# --------------------------------------------------------------------------------------
def test_lone_default_profile_is_dispatchable(tmp_path, monkeypatch, no_guard):
    """A new config.json (no profiles): the only profile is "default", the standard Claude folder.
    Sessions start under it with CLAUDE_CONFIG_DIR unset, whatever the hub's own environment has."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("USERPROFILE", str(home))
    cfg = config.load(tmp_path / "data")
    assert cfg.profile_ids() == ["default"] and dispatch.dispatch_ids(cfg) == ["default"]
    prof = dispatch.check_profile("default", cfg)
    assert prof.env_unset and prof.config_dir == home / ".claude"
    assert dispatch.dispatchable("default", cfg) and not dispatch.dispatchable("team", cfg)
    # the exact command line (auto mode is the default of a new install)
    assert dispatch.start_args("default", "sort the notes", cfg=cfg) == \
        ["--bg", "--permission-mode", "auto", "sort the notes"]
    # the environment claude gets: no CLAUDE_CONFIG_DIR, even if the hub inherited one
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "some-other-account"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "inherited")
    monkeypatch.setattr(messaging, "logged_in", lambda p: (True, "logged in"))
    monkeypatch.setattr(dispatch, "PID_TIMEOUT_S", 0.0)
    seen = _fake_run(monkeypatch)
    sid = str(uuid.uuid4())
    _job(prof, sid, ["--permission-mode", "auto"], state="working", short="abcdef12")   # in <home>\.claude\jobs
    work = tmp_path / "proj"
    work.mkdir()
    res = dispatch.launch("default", str(work), "sort the notes", cfg=cfg)
    assert res["ok"] and res["mode"] == "live" and res["bg_id"] == "abcdef12" and res["session_id"] == sid
    assert res["permission_mode"] == "auto"
    assert seen["argv"] == CLAUDE + ["--bg", "--permission-mode", "auto", "sort the notes"]
    assert seen["cwd"] == str(work)
    assert not any(k.upper() == "CLAUDE_CONFIG_DIR" for k in seen["env"])
    assert ("CLAUDE_CODE_SESSION_ID" in seen["env"]) == ("CLAUDE_CODE_SESSION_ID" in config._persistent_env_names())
    assert seen["env"]["USERPROFILE"] == str(home)
    # folder trust is read from <home>\.claude.json, next to the standard folder
    assert dispatch.is_trusted(prof, str(work)) is False
    (home / ".claude.json").write_text(json.dumps(
        {"projects": {str(tmp_path).replace("\\", "/"): {"hasTrustDialogAccepted": True}}}), encoding="utf-8")
    assert dispatch.is_trusted(prof, str(work)) is True
    info = dispatch.control_info(None, "default", str(uuid.uuid4()), cfg)
    assert info["dispatchable"] and info["target_mode"] == "auto" and "no saved conversation" in info["reason"]
    assert dispatch.job_status("default", "abcdef12", cfg)["session_id"] == sid


def test_old_format_config_dispatches_every_listed_profile(tmp_path, no_guard):
    """Entries written by the previous version (id, config_dir, account, env_unset only): every one
    is dispatchable, the one named default included, in auto mode until config.json says otherwise."""
    (tmp_path / "config.json").write_text(json.dumps({"profiles": [
        {"id": "default", "config_dir": str(tmp_path / "c0"), "account": "alex@example.com", "env_unset": True},
        {"id": "personal", "config_dir": str(tmp_path / "c1"), "account": "alex@example.com", "env_unset": False},
        {"id": "team", "config_dir": str(tmp_path / "c2"), "account": "alex@example.org", "env_unset": False}]}),
        encoding="utf-8")
    cfg = config.load(tmp_path)
    assert dispatch.dispatch_ids(cfg) == ["default", "personal", "team"]
    for pid in dispatch.dispatch_ids(cfg):
        assert dispatch.start_args(pid, "go", cfg=cfg) == ["--bg", "--permission-mode", "auto", "go"]   # no Chrome
    assert "CLAUDE_CONFIG_DIR" not in dispatch.check_profile("default", cfg).env()
    assert dispatch.check_profile("team", cfg).env()["CLAUDE_CONFIG_DIR"] == str(tmp_path / "c2")


def test_prompt_spill_and_quoting(acct, guard):
    prof = acct.prof("team")
    sid = str(uuid.uuid4())
    _job(prof, sid, [])
    long = "Rewrite the report.\n" + ("x" * dispatch.MAX_ARG_PROMPT)
    acct.replies.append((0, "backgrounded · " + sid[:8]))
    res = dispatch.launch("team", acct.cwd, long, cfg=acct.cfg)
    arg = acct.calls[-1]["args"][-1]
    assert res["spilled"] and arg.startswith("Your task is in the file ") and len(arg) < 300
    path = Path(arg[len("Your task is in the file "):].split(". Read all")[0])
    assert path.parent == Path(acct.cfg.data_dir) / "dispatch" / "prompts"
    assert path.read_text(encoding="utf-8") == long
    # quotes double on the command line: 13,000 of them don't fit even though len() does
    quoted = '"' * 13_000
    assert len(quoted) < dispatch.MAX_ARG_PROMPT < dispatch.arg_units(quoted)
    assert dispatch._spill(quoted, acct.cfg).startswith("Your task is in the file ")
    # short prompts pass unchanged (newlines, quotes, %VAR% and ^ included)
    text = 'Say "a b"\nline2 %PATH% ^caret'
    assert dispatch._spill(text, acct.cfg) == text
    # a prompt that looks like an option, and NUL bytes a command line can't carry
    assert dispatch.start_args("team", "--help me", cfg=acct.cfg)[-1] == "Task: --help me"
    acct.replies.append((0, "backgrounded · " + sid[:8]))
    dispatch.launch("team", acct.cwd, "do\x00it", cfg=acct.cfg)
    assert acct.calls[-1]["args"][-1] == "doit"


def test_launch_input_checks(acct):
    with pytest.raises(dispatch.DispatchError, match="absolute"):
        dispatch.launch("team", "relative\\path", "x", cfg=acct.cfg)
    with pytest.raises(dispatch.DispatchError, match="not found"):
        dispatch.launch("team", str(acct.tmp / "nope"), "x", cfg=acct.cfg)
    with pytest.raises(dispatch.DispatchError, match="prompt is required"):
        dispatch.launch("team", acct.cwd, "  \x00 ", cfg=acct.cfg)
    with pytest.raises(dispatch.DispatchError, match="longer than"):
        dispatch.launch("team", acct.cwd, "x" * (dispatch.MAX_PROMPT + 1), cfg=acct.cfg)
    for bad in ("--dangerously-skip-permissions", "opus; rm", "a b"):
        with pytest.raises(dispatch.DispatchError, match="model"):
            dispatch.launch("team", acct.cwd, "x", model=bad, cfg=acct.cfg)
    assert acct.calls == []
    assert dispatch._check_model("claude-opus-5-5[1m]") == "claude-opus-5-5[1m]" and dispatch._check_model("") is None
    assert dispatch._check_name("--chrome  two\nlines") == "chrome two lines" and dispatch._check_name("--") is None


def test_launch_refuses_signed_out_cli(acct, monkeypatch):
    monkeypatch.setattr(messaging, "logged_in", lambda prof: (False, "not logged in for the CLI"))
    with pytest.raises(dispatch.DispatchError, match="not signed in") as e:
        dispatch.launch("personal", acct.cwd, "x", cfg=acct.cfg)
    assert "run `cp`" in str(e.value)                            # the hint names the profile's alias
    with pytest.raises(dispatch.DispatchError, match="not signed in") as e:
        dispatch.launch("default", acct.cwd, "x", cfg=acct.cfg)
    assert "run `claude` and sign in" in str(e.value)
    assert acct.calls == []


def test_launch_untrusted_falls_back_to_headless(acct, guard):
    msg = "Workspace not trusted. Run `claude` in %s once and accept the trust prompt, then retry." % acct.cwd
    acct.replies.append((1, msg))
    res = dispatch.launch("client", acct.cwd, "summarize", name="t", model="haiku", cfg=acct.cfg)
    assert res["ok"] and res["mode"] == "headless" and res["untrusted"] and res["pid"] == 4242 and res["bg_id"] is None
    sp = acct.spawned[-1]
    assert sp["cwd"] == acct.cwd and sp["profile"] == "client"
    assert sp["cfg"] is acct.cfg                    # its output goes to that config's data dir
    assert sp["args"] == ["-p", "--session-id", res["session_id"], "--permission-mode", BYPASS,
                          "--settings", guard, "-n", "t", "--model", "haiku", "summarize"]
    assert "Ran headless" in res["detail"] and "client account" in res["detail"]
    # no alias: the hint spells out the account's config dir
    assert "run `claude` in that folder with this account's CLAUDE_CONFIG_DIR (%s)" % acct.prof("client").config_dir \
        in res["detail"]
    acct.replies.append((1, msg))
    res = dispatch.launch("client", acct.cwd, "summarize", allow_headless=False, cfg=acct.cfg)
    assert not res["ok"] and res["untrusted"] and res["session_id"] is None and len(acct.spawned) == 1


def test_trust_hint_uses_the_alias_when_there_is_one(acct):
    assert dispatch.untrusted_help(acct.prof("personal")).endswith(
        "To get live sessions there, run `cp` in that folder once and accept the trust prompt.")
    assert "run `claude` in that folder once" in dispatch.untrusted_help(acct.prof("default"))     # standard folder
    text = dispatch.untrusted_help(acct.prof("team"))
    assert "isn't trusted for the team account" in text and "CLAUDE_CONFIG_DIR (%s)" % acct.prof("team").config_dir in text


def test_launch_cli_failure_is_reported(acct):
    acct.replies.append((1, "some error from claude"))
    res = dispatch.launch("team", acct.cwd, "x", cfg=acct.cfg)
    assert not res["ok"] and "some error" in res["detail"] and res["untrusted"] is False


# --------------------------------------------------------------------------------------
# accounts
# --------------------------------------------------------------------------------------
NOT_SET_UP = "account 'viewer' is not set up for dispatch (dispatch=false in config.json)"


def test_profile_without_dispatch_is_refused_everywhere(acct):
    sid = str(uuid.uuid4())
    assert dispatch.dispatch_ids(acct.cfg) == ["default", "personal", "team", "client"]
    for call in (lambda: dispatch.launch("viewer", acct.cwd, "x", cfg=acct.cfg),
                 lambda: dispatch.resume(None, "viewer", sid, cfg=acct.cfg),
                 lambda: dispatch.restart_bypass(None, "viewer", sid, cfg=acct.cfg),
                 lambda: dispatch.stop_session("viewer", bg_id="abcdef12", cfg=acct.cfg),
                 lambda: dispatch.job_status("viewer", "abcdef12", cfg=acct.cfg),
                 lambda: dispatch.start_args("viewer", "x", cfg=acct.cfg)):
        with pytest.raises(dispatch.DispatchError) as e:
            call()
        assert str(e.value) == NOT_SET_UP
    info = dispatch.control_info(None, "viewer", sid, cfg=acct.cfg)
    assert info["reason"] == NOT_SET_UP and not info["dispatchable"] and not info["can_restart"]
    assert acct.calls == []
    # switching it on in the config is all it takes
    acct.prof("viewer").dispatch = True
    assert dispatch.check_profile("viewer", acct.cfg).id == "viewer"


def test_unknown_account_names_the_ones_that_work(acct):
    for bad in ("nobody", "", None, 7, "Team"):
        with pytest.raises(dispatch.DispatchError) as e:
            dispatch.check_profile(bad, acct.cfg)
        assert str(e.value) == "unknown account %r: use one of default, personal, team, client" % (bad,)
    info = dispatch.control_info(None, "nobody", str(uuid.uuid4()), cfg=acct.cfg)
    assert info["reason"].startswith("unknown account 'nobody'") and not info["dispatchable"]
    for p in acct.cfg.profiles:
        p.dispatch = False
    with pytest.raises(dispatch.DispatchError, match="no account set up for dispatch"):
        dispatch.check_profile("nobody", acct.cfg)


def test_the_name_default_is_not_special(acct):
    """A profile is dispatchable because its config says so, whatever it is called."""
    assert dispatch.check_profile("default", acct.cfg).env_unset
    acct.prof("default").dispatch = False
    with pytest.raises(dispatch.DispatchError, match="'default' is not set up for dispatch"):
        dispatch.check_profile("default", acct.cfg)


# --------------------------------------------------------------------------------------
# trust
# --------------------------------------------------------------------------------------
def test_is_trusted_rules(acct):
    prof = acct.prof("team")
    code = acct.tmp / "Code"
    repo = code / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "sub").mkdir()
    assert dispatch.is_trusted(prof, str(code / "proj")) is False          # no .claude.json yet
    _trust(prof, str(code))
    assert dispatch.is_trusted(prof, str(code / "proj")) is True
    assert dispatch.is_trusted(prof, str(repo / "sub")) is False           # trust stops at a repo root
    _trust(prof, str(code), str(repo))
    assert dispatch.is_trusted(prof, str(repo / "sub")) is True
    _trust(prof, str(Path.home()))
    assert dispatch.is_trusted(prof, str(Path.home() / "Documents")) is False   # home never counts
    (Path(prof.config_dir) / ".claude.json").write_text("{not json", encoding="utf-8")
    assert dispatch.is_trusted(prof, str(code)) is None


def test_is_trusted_reads_the_right_file_per_profile(acct, tmp_path, monkeypatch):
    """A named config dir keeps .claude.json inside; the standard folder keeps it next to itself."""
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    std, team = acct.prof("default"), acct.prof("team")
    assert std.claude_json == tmp_path / "home" / ".claude.json"
    assert team.claude_json == Path(team.config_dir) / ".claude.json"
    code = str(acct.tmp / "Code")
    _trust(team, code)
    assert dispatch.is_trusted(team, acct.cwd) is True and dispatch.is_trusted(std, acct.cwd) is False
    _trust(std, code)
    assert dispatch.is_trusted(std, acct.cwd) is True


# --------------------------------------------------------------------------------------
# busy / prompting / hosted: the restart refusals
# --------------------------------------------------------------------------------------
@pytest.mark.parametrize("row, why", [
    ({"status": "idle"}, None),
    ({"status": "idle", "needs_attention": True, "attention_reason": "idle_prompt"}, None),
    ({"status": "idle", "needs_attention": True, "attention_reason": "stop_failure"}, None),
    ({"status": "idle", "needs_attention": True, "attention_reason": "permission_prompt"}, "prompt"),
    ({"status": "idle", "needs_attention": True, "attention_reason": "elicitation_dialog"}, "prompt"),
    ({"status": "busy"}, "busy"),
    ({"status": None, "state": "working"}, "busy"),
    ({"status": None, "state": "running"}, "busy"),
    ({"status": "idle", "state": "blocked"}, "waiting"),
    ({"status": "waiting"}, "waiting"),
    ({"status": "idle", "last_event": "UserPromptSubmit"}, "in progress"),
    ({"status": "idle", "state": "done", "last_event": "Stop"}, None),
])
def test_busy_reason(row, why):
    got = dispatch.busy_reason(row)
    assert (got is None) if why is None else (why in got)


@pytest.fixture
def live_row(acct):
    """A live interactive team session in a trusted folder, idle, in default mode, without a pipe."""
    prof = acct.prof("team")
    _trust(prof, str(acct.tmp / "Code"))
    conn = open_db(acct.tmp)
    _roster(conn, "team", OLD, cwd=acct.cwd)
    _transcript(prof, OLD, acct.cwd, mode="default")
    yield conn, prof
    conn.close()


def test_restart_refused_when_busy_per_fresh_file(acct, live_row):
    conn, prof = live_row
    _session_file(prof, OLD, status="busy", cwd=acct.cwd)       # the roster still says idle
    with pytest.raises(dispatch.DispatchError, match="busy"):
        dispatch.restart_bypass(conn, "team", OLD, cfg=acct.cfg)
    assert dispatch.control_info(conn, "team", OLD, cfg=acct.cfg)["busy"] is True
    assert acct.calls == []


def test_restart_refused_when_prompting(acct, live_row, guard):
    conn, prof = live_row
    _session_file(prof, OLD, cwd=acct.cwd)
    alerts.record_event(conn, "team", {"hook_event_name": "Notification", "session_id": OLD,
                                       "notification_type": "permission_prompt", "message": ASK})
    with pytest.raises(dispatch.DispatchError, match="showing a prompt"):
        dispatch.restart_bypass(conn, "team", OLD, cfg=acct.cfg)
    info = dispatch.control_info(conn, "team", OLD, cfg=acct.cfg)
    assert not info["can_restart"] and "idle" in info["reason"]
    # the notice a minute after a turn ended (idle_prompt) is idle, not a prompt
    alerts.record_event(conn, "team", {"hook_event_name": "UserPromptSubmit", "session_id": OLD})
    alerts.record_event(conn, "team", {"hook_event_name": "Stop", "session_id": OLD})
    alerts.record_event(conn, "team", {"hook_event_name": "Notification", "session_id": OLD,
                                       "notification_type": "idle_prompt", "message": "Claude is waiting for your input"})
    row = roster.get_session(conn, "team", OLD)
    # canonical state (roster.session_state): idle_prompt alone is idle, not needs_you
    assert row["ui_state"] == "idle" and not row["needs_attention"] and dispatch.busy_reason(row) is None
    # a "question" (the last reply asked something) is still idle for the restart guard
    assert dispatch.busy_reason(dict(row, needs_attention=True, attention_reason="question")) is None
    info = dispatch.control_info(conn, "team", OLD, cfg=acct.cfg)
    assert info["can_restart"] and not info["busy"] and info["mode"] == "default" and not info["controllable"]
    assert info["target_mode"] == BYPASS and not info["mode_ok"] and not info["bypass"]
    assert info["mode_note"] is None                          # the guard is installed: bypass is what sessions get
    assert acct.calls == []


def test_restart_refused_for_blocked_background_session(acct, live_row):
    conn, prof = live_row
    sid = str(uuid.uuid4())
    _roster(conn, "team", sid, cwd=acct.cwd, kind="background", status="idle", state="done", bg_id=sid[:8],
            pid=os.getpid())
    _session_file(prof, sid, kind="bg", jobId=sid[:8], cwd=acct.cwd)
    # as measured on a real prompt: state.json keeps "working", tempo turns "blocked"; fresher than the roster
    _job(prof, sid, ["--permission-mode", "default"], state="working", tempo="blocked")
    with pytest.raises(dispatch.DispatchError, match="waiting"):
        dispatch.restart_bypass(conn, "team", sid, cfg=acct.cfg)
    assert acct.calls == []


@pytest.mark.parametrize("extra, host", [({"bridgeSessionId": "cse_01abc", "entrypoint": "sdk-cli"}, "Remote Control"),
                                         ({"entrypoint": "sdk-cli"}, "SDK")])
def test_restart_refused_for_hosted_sessions(acct, live_row, extra, host):
    conn, prof = live_row
    _session_file(prof, OLD, cwd=acct.cwd, **extra)
    with pytest.raises(dispatch.DispatchError, match=host):
        dispatch.restart_bypass(conn, "team", OLD, cfg=acct.cfg)
    info = dispatch.control_info(conn, "team", OLD, cfg=acct.cfg)
    assert info["hosted_by"] and not info["can_restart"]
    assert acct.calls == []


def test_restart_refused_in_untrusted_folder_and_when_nothing_to_do(acct, live_row, guard):
    conn, prof = live_row
    _session_file(prof, OLD, cwd=acct.cwd)
    _trust(prof)                                    # nothing trusted any more
    with pytest.raises(dispatch.DispatchError, match="trusted"):
        dispatch.restart_bypass(conn, "team", OLD, cfg=acct.cfg)
    _trust(prof, str(acct.tmp / "Code"))
    roster.register_endpoint(conn, "team", OLD, os.getpid(), PIPE, "tok")
    _transcript(prof, OLD, acct.cwd, mode=BYPASS)
    with pytest.raises(dispatch.DispatchError, match="nothing to do"):
        dispatch.restart_bypass(conn, "team", OLD, cfg=acct.cfg)
    info = dispatch.control_info(conn, "team", OLD, cfg=acct.cfg)
    assert info["controllable"] and info["can_send"] and info["bypass"] and info["mode_ok"] and not info["can_restart"]
    with pytest.raises(dispatch.DispatchError, match="unknown session"):
        dispatch.restart_bypass(conn, "team", str(uuid.uuid4()), cfg=acct.cfg)
    assert acct.calls == []


def test_restart_targets_the_hubs_mode(acct, live_row):
    """With permission_mode auto, a controllable session in auto mode needs nothing; one in another
    mode can be restarted, and comes back with `--permission-mode auto`."""
    conn, prof = live_row
    acct.cfg.permission_mode = "auto"
    _session_file(prof, OLD, cwd=acct.cwd)
    roster.register_endpoint(conn, "team", OLD, os.getpid(), PIPE, "tok")
    _transcript(prof, OLD, acct.cwd, mode="auto")
    with pytest.raises(dispatch.DispatchError, match="nothing to do: it is already live, controllable from the hub "
                                                     "and in auto mode"):
        dispatch.restart_bypass(conn, "team", OLD, cfg=acct.cfg)
    info = dispatch.control_info(conn, "team", OLD, cfg=acct.cfg)
    assert info["mode_ok"] and info["target_mode"] == "auto" and not info["bypass"] and not info["can_restart"]
    _transcript(prof, OLD, acct.cwd, mode=BYPASS)              # it runs in bypass, the hub wants auto
    info = dispatch.control_info(conn, "team", OLD, cfg=acct.cfg)
    assert info["can_restart"] and info["bypass"] and not info["mode_ok"]
    assert info["reason"] == "live but not in auto mode (it runs in bypass mode)"
    assert acct.calls == []


def test_restart_background_session_stops_then_copies(acct, live_row, guard):
    conn, prof = live_row
    sid = str(uuid.uuid4())
    _roster(conn, "team", sid, cwd=acct.cwd, kind="background", status="idle", state="done", bg_id=sid[:8],
            pid=999_999_991)                         # a pid that is not running
    _job(prof, sid, ["--permission-mode", "default", "--model", "haiku", "-n", "Nightly"], state="done")
    _transcript(prof, sid, acct.cwd, mode="default")
    new = str(uuid.uuid4())
    _job(prof, new, ["--permission-mode", BYPASS], state="working")
    board.claim(conn, [acct.cwd], profile="team", session_id=sid, purpose="job")
    acct.replies += [(0, "stopped " + sid[:8]), (0, "backgrounded · " + new[:8])]
    res = dispatch.restart_bypass(conn, "team", sid, cfg=acct.cfg)
    assert acct.calls[0]["args"] == ["stop", sid[:8]]
    assert acct.calls[1]["args"] == ["--bg", "--resume", sid, "--permission-mode", BYPASS,
                                     "--settings", guard, "--model", "haiku", "-n", "Nightly"]
    assert acct.calls[1]["cwd"] == acct.cwd
    assert res["ok"] and res["restarted"] and not res["same_id"] and res["session_id"] == new
    assert res["previous_mode"] == "default" and res["board_moved"]["claims"] == 1
    assert res["detail"].startswith("restarted in bypass mode: ")
    assert [c["holder_session"] for c in board.active_claims(conn)] == [new]


def test_restart_in_auto_mode_command(acct, live_row, no_guard):
    conn, prof = live_row
    acct.cfg.permission_mode = "auto"
    sid = str(uuid.uuid4())
    _roster(conn, "team", sid, cwd=acct.cwd, kind="background", status="idle", state="done", bg_id=sid[:8],
            pid=999_999_991)                         # a pid that is not running
    _job(prof, sid, ["--permission-mode", "default"], state="done")
    _transcript(prof, sid, acct.cwd, mode="default")
    new = str(uuid.uuid4())
    _job(prof, new, ["--permission-mode", "auto"], state="working")
    acct.replies += [(0, "stopped " + sid[:8]), (0, "backgrounded · " + new[:8])]
    res = dispatch.restart_bypass(conn, "team", sid, cfg=acct.cfg)
    assert acct.calls[1]["args"] == ["--bg", "--resume", sid, "--permission-mode", "auto"]
    assert res["ok"] and res["permission_mode"] == "auto" and res["detail"].startswith("restarted in auto mode: ")
    assert res["mode_note"] is None and "Note:" not in res["detail"]        # auto is what config.json asks for


def test_control_info_and_restart_without_the_guard_target_auto_mode(acct, live_row, no_guard):
    """config.json asks for bypass, the guard is not installed: what the hub would do with a
    session is said for auto mode. A session still running in bypass can be restarted (into auto);
    one in auto mode needs nothing."""
    conn, prof = live_row
    _session_file(prof, OLD, cwd=acct.cwd)
    roster.register_endpoint(conn, "team", OLD, os.getpid(), PIPE, "tok")
    _transcript(prof, OLD, acct.cwd, mode=BYPASS)              # it was started in bypass earlier
    info = dispatch.control_info(conn, "team", OLD, cfg=acct.cfg)
    assert info["target_mode"] == "auto" and info["bypass"] and not info["mode_ok"] and info["can_restart"]
    assert info["reason"] == "live but not in auto mode (it runs in bypass mode)"
    assert info["mode_note"] == dispatch.mode_note(acct.cfg, session="a session the hub starts or resumes")
    assert "so a session the hub starts or resumes runs in auto mode instead of bypass mode" in info["mode_note"]
    _transcript(prof, OLD, acct.cwd, mode="auto")
    info = dispatch.control_info(conn, "team", OLD, cfg=acct.cfg)
    assert info["mode_ok"] and not info["can_restart"] and info["mode_note"]
    assert info["reason"] == "already live, controllable from the hub and in auto mode"
    with pytest.raises(dispatch.DispatchError, match="nothing to do: it is already live, controllable from the hub "
                                                     "and in auto mode"):
        dispatch.restart_bypass(conn, "team", OLD, cfg=acct.cfg)
    assert acct.calls == []
    # an account that is not dispatchable still learns the mode and the reason
    info = dispatch.control_info(conn, "viewer", OLD, cfg=acct.cfg)
    assert info["target_mode"] == "auto" and info["mode_note"] and not info["dispatchable"]


def test_restart_without_the_guard_brings_a_bypass_session_back_in_auto_mode(acct, live_row, no_guard):
    conn, prof = live_row
    sid = str(uuid.uuid4())
    _roster(conn, "team", sid, cwd=acct.cwd, kind="background", status="idle", state="done", bg_id=sid[:8],
            pid=999_999_991)                         # a pid that is not running
    _job(prof, sid, ["--permission-mode", BYPASS, "--settings", dispatch.guard_path(acct.cfg), "--model", "haiku"],
         state="done")
    _transcript(prof, sid, acct.cwd, mode=BYPASS)
    new = str(uuid.uuid4())
    _job(prof, new, ["--permission-mode", "auto"], state="working")
    acct.replies += [(0, "stopped " + sid[:8]), (0, "backgrounded · " + new[:8])]
    res = dispatch.restart_bypass(conn, "team", sid, cfg=acct.cfg)
    assert acct.calls[0]["args"] == ["stop", sid[:8]]
    assert acct.calls[1]["args"] == ["--bg", "--resume", sid, "--permission-mode", "auto", "--model", "haiku"]
    assert res["ok"] and res["restarted"] and res["session_id"] == new and res["previous_mode"] == BYPASS
    assert res["permission_mode"] == "auto" and "the Duet guard is not installed" in res["mode_note"]
    assert res["detail"].startswith("restarted in auto mode: ") and res["detail"].endswith(". Note: " + res["mode_note"])


# --------------------------------------------------------------------------------------
# resume
# --------------------------------------------------------------------------------------
def test_resume_checks_transcript_and_liveness(acct):
    sid = str(uuid.uuid4())
    with pytest.raises(dispatch.DispatchError, match="bad session id"):
        dispatch.resume(None, "team", "not-a-uuid", cfg=acct.cfg)
    with pytest.raises(dispatch.DispatchError, match="no saved conversation"):
        dispatch.resume(None, "team", sid, cfg=acct.cfg)
    prof = acct.prof("team")
    _transcript(prof, sid, acct.cwd)
    _session_file(prof, sid, cwd=acct.cwd)          # a live process on that id
    with pytest.raises(dispatch.DispatchError, match="already running"):
        dispatch.resume(None, "team", sid, cfg=acct.cfg)
    _transcript(prof, sid, str(acct.tmp / "gone"))
    (Path(prof.config_dir) / "sessions" / ("%d.json" % os.getpid())).unlink()
    with pytest.raises(dispatch.DispatchError, match="no longer exists"):
        dispatch.resume(None, "team", sid, cfg=acct.cfg)
    assert acct.calls == []


def test_resume_background_session_with_the_hubs_flags_keeps_its_id(acct, guard):
    prof = acct.prof("personal")
    sid = str(uuid.uuid4())
    _transcript(prof, sid, acct.cwd, mode=BYPASS)
    _job(prof, sid, ["--permission-mode", BYPASS, "--settings", guard, "--chrome", "--model", "haiku"])
    acct.replies.append((0, "backgrounded · " + sid[:8]))
    res = dispatch.resume(None, "personal", sid, "next step", cfg=acct.cfg)
    assert acct.calls[-1]["args"] == ["--bg", "--resume", sid, "next step"] and acct.calls[-1]["cwd"] == acct.cwd
    assert res["ok"] and res["same_id"] and res["session_id"] == sid and res["bg_id"] == sid[:8]
    # another model forces the flags, so a copy
    new = str(uuid.uuid4())
    _job(prof, new, [])
    acct.replies.append((0, "started a copy as %s\nbackgrounded · %s" % (new[:8], new[:8])))
    res = dispatch.resume(None, "personal", sid, cfg=acct.cfg, model="opus")
    assert acct.calls[-1]["args"] == ["--bg", "--resume", sid, "--permission-mode", BYPASS,
                                      "--settings", guard, "--chrome", "--model", "opus"]
    assert res["ok"] and not res["same_id"] and res["session_id"] == new and res["previous_session_id"] == sid
    # the same saved flags no longer fit once the hub is switched to auto: flags again, so a copy
    acct.cfg.permission_mode = "auto"
    acct.replies.append((0, "started a copy as %s\nbackgrounded · %s" % (new[:8], new[:8])))
    res = dispatch.resume(None, "personal", sid, cfg=acct.cfg)
    assert acct.calls[-1]["args"] == ["--bg", "--resume", sid, "--permission-mode", "auto", "--chrome",
                                      "--model", "haiku"]
    assert res["ok"] and not res["same_id"] and "auto mode" in res["detail"]


def test_resume_other_session_same_id_with_flags(acct, guard):
    prof = acct.prof("client")
    sid = str(uuid.uuid4())
    _transcript(prof, sid, acct.cwd)
    acct.replies.append((0, "backgrounded · " + sid[:8]))
    res = dispatch.resume(None, "client", sid, cfg=acct.cfg)
    assert acct.calls[-1]["args"] == ["--bg", "--resume", sid, "--permission-mode", BYPASS, "--settings", guard]
    assert res["ok"] and res["same_id"] and res["mode"] == "live" and res["permission_mode"] == BYPASS
    assert res["mode_note"] is None and "Note:" not in res["detail"]


def test_resume_without_the_guard_runs_in_auto_mode_and_says_so(acct, no_guard):
    """config.json asks for bypass, the guard is not installed: whatever a session ran in before,
    it comes back in auto mode, and the result says so."""
    prof = acct.prof("client")
    sid = str(uuid.uuid4())
    _transcript(prof, sid, acct.cwd, mode=BYPASS)               # a terminal session that ran in bypass
    acct.replies.append((0, "backgrounded · " + sid[:8]))
    res = dispatch.resume(None, "client", sid, cfg=acct.cfg)
    assert acct.calls[-1]["args"] == ["--bg", "--resume", sid, "--permission-mode", "auto"]
    assert res["ok"] and res["same_id"] and res["permission_mode"] == "auto"
    assert res["mode_note"] == dispatch.mode_note(acct.cfg)
    assert "in auto mode under the same id" in res["detail"] and res["detail"].endswith(". Note: " + res["mode_note"])
    # A background session started in bypass (with the guard that is gone now, or without one): its
    # saved flags no longer fit, so it is not woken with them. It comes back with the hub's flags.
    for saved in (["--permission-mode", BYPASS, "--settings", dispatch.guard_path(acct.cfg), "--model", "haiku"],
                  ["--dangerously-skip-permissions", "--model", "haiku"]):
        old = str(uuid.uuid4())
        _transcript(prof, old, acct.cwd, mode=BYPASS)
        _job(prof, old, saved)
        assert not dispatch.saved_flags_ok("client", saved, cfg=acct.cfg)
        new = str(uuid.uuid4())
        _job(prof, new, [])
        acct.replies.append((0, "started a copy as %s\nbackgrounded · %s" % (new[:8], new[:8])))
        res = dispatch.resume(None, "client", old, cfg=acct.cfg)
        assert acct.calls[-1]["args"] == ["--bg", "--resume", old, "--permission-mode", "auto", "--model", "haiku"]
        assert res["ok"] and not res["same_id"] and res["session_id"] == new
        assert res["permission_mode"] == "auto" and res["detail"].endswith(". Note: " + res["mode_note"])
    # one whose saved flags already say auto wakes under its own id
    old = str(uuid.uuid4())
    _transcript(prof, old, acct.cwd, mode="auto")
    _job(prof, old, ["--permission-mode", "auto"])
    assert dispatch.saved_flags_ok("client", ["--permission-mode", "auto"], cfg=acct.cfg)
    acct.replies.append((0, "backgrounded · " + old[:8]))
    res = dispatch.resume(None, "client", old, "go on", cfg=acct.cfg)
    assert acct.calls[-1]["args"] == ["--bg", "--resume", old, "go on"]
    assert res["same_id"] and res["permission_mode"] == "auto" and res["mode_note"]
    # a folder that is not trusted: the headless resume is in auto mode as well
    acct.replies.append((1, "Workspace not trusted. Run `claude` in X once and accept the trust prompt, then retry."))
    res = dispatch.resume(None, "client", sid, "continue please", cfg=acct.cfg)
    assert res["ok"] and res["mode"] == "headless" and res["permission_mode"] == "auto"
    assert acct.spawned[-1]["args"] == ["-p", "--resume", sid, "--permission-mode", "auto", "continue please"]
    assert "resumed headless with your message" in res["detail"] and res["detail"].endswith(". Note: " + res["mode_note"])


def test_resume_untrusted(acct, guard):
    prof = acct.prof("team")
    sid = str(uuid.uuid4())
    _transcript(prof, sid, acct.cwd)
    msg = "Workspace not trusted. Run `claude` in X once and accept the trust prompt, then retry."
    acct.replies.append((1, msg))
    res = dispatch.resume(None, "team", sid, cfg=acct.cfg)
    assert not res["ok"] and res["untrusted"] and acct.spawned == []
    acct.replies.append((1, msg))
    res = dispatch.resume(None, "team", sid, "continue please", cfg=acct.cfg)
    assert res["ok"] and res["mode"] == "headless" and res["same_id"] and res["session_id"] == sid
    assert acct.spawned[-1]["args"] == ["-p", "--resume", sid, "--permission-mode", BYPASS,
                                        "--settings", guard, "continue please"]


# --------------------------------------------------------------------------------------
# control_info, permission_mode, job_status, stop
# --------------------------------------------------------------------------------------
def test_control_info_not_live(acct):
    prof = acct.prof("team")
    sid = str(uuid.uuid4())
    info = dispatch.control_info(None, "team", sid, cfg=acct.cfg)
    assert not info["live"] and not info["can_resume"] and "no saved conversation" in info["reason"]
    _transcript(prof, sid, acct.cwd, mode="plan")
    info = dispatch.control_info(None, "team", sid, cfg=acct.cfg)
    assert info["can_resume"] and info["can_send"] and info["send_via"] == "resume" and info["mode"] == "plan"
    assert dispatch.control_info(None, "team", "junk", cfg=acct.cfg)["reason"] == "not a Claude Code session id"


def test_permission_mode_falls_back_to_saved_flags(acct):
    prof = acct.prof("team")
    sid = str(uuid.uuid4())
    assert dispatch.permission_mode(prof, sid) is None
    _job(prof, sid, ["--model", "haiku"])
    assert dispatch.permission_mode(prof, sid) == "default"
    _job(prof, sid, ["--dangerously-skip-permissions"])
    assert dispatch.permission_mode(prof, sid) == BYPASS
    _transcript(prof, sid, acct.cwd, mode="acceptEdits")
    assert dispatch.permission_mode(prof, sid) == "acceptEdits"


def test_job_status_never_exposes_provider_env(acct):
    prof = acct.prof("team")
    sid = str(uuid.uuid4())
    _job(prof, sid, [], state="done")
    st = dispatch.job_status("team", sid[:8], cfg=acct.cfg)
    assert st["state"] == "done" and st["detail"] == "did the thing" and st["session_id"] == sid
    assert "never-read" not in json.dumps(st) and "never-read" not in json.dumps(dispatch.job_state(prof, sid[:8]))
    assert dispatch.job_status("team", "00000000", cfg=acct.cfg) is None


def test_stop_session(acct):
    prof = acct.prof("team")
    sid = str(uuid.uuid4())
    _job(prof, sid, [])
    acct.replies += [(0, "stopped " + sid[:8]), (0, "removed")]
    assert dispatch.stop_session("team", session_id=sid, remove=True, cfg=acct.cfg)["ok"]
    assert [c["args"] for c in acct.calls] == [["stop", sid[:8]], ["rm", sid[:8]]]
    acct.replies.append((1, "No session matching 'abcdef12'. Run 'claude agents' to list running sessions."))
    assert dispatch.stop_session("team", bg_id="abcdef12", cfg=acct.cfg)["ok"]        # already gone
    with pytest.raises(dispatch.DispatchError):
        dispatch.stop_session("team", bg_id="abc; rm", cfg=acct.cfg)
    # a pid that isn't claude.exe is never terminated (this test's own python)
    assert not dispatch.stop_session("team", pid=os.getpid(), cfg=acct.cfg)["ok"]
    # an ended process (or a pid now used by another process) counts as stopped
    me = dispatch.process_start(os.getpid())
    assert dispatch.stop_session("team", pid=os.getpid(), proc_start=me - 10 ** 9, cfg=acct.cfg) == \
        {"ok": True, "detail": "pid %d has already ended" % os.getpid()}
    assert dispatch.stop_session("team", cfg=acct.cfg) == {"ok": False, "detail": "nothing to stop"}


def test_terminate_refuses_non_claude_processes():
    p = subprocess.Popen(["cmd.exe", "/c", "ping -n 30 127.0.0.1 >NUL"], creationflags=dispatch.CREATE_NO_WINDOW)
    try:
        assert not dispatch.terminate_pid(p.pid, tree=True)
        assert p.poll() is None
        assert dispatch.descendants(os.getpid(), dispatch.process_table()).count(p.pid) == 1
    finally:
        p.kill()
        p.wait(10)


def test_clean_env_drops_inherited_session_variables(monkeypatch):
    keep = config._persistent_env_names()
    base = {"PATH": "C:\\Windows", "CLAUDE_CODE_MESSAGING_TOKEN": "t", "ANTHROPIC_BASE_URL": "http://proxy",
            "MCP_CONNECTION_NONBLOCKING": "1", "MCP_SERVER_CONNECTION_BATCH_SIZE": "8", "MCP_TIMEOUT": "60000"}
    env = config.clean_env(base)
    assert env["PATH"] == "C:\\Windows" and env["MCP_TIMEOUT"] == "60000"
    for k in ("CLAUDE_CODE_MESSAGING_TOKEN", "ANTHROPIC_BASE_URL", "MCP_CONNECTION_NONBLOCKING",
              "MCP_SERVER_CONNECTION_BATCH_SIZE"):
        assert (k in env) == (k in keep), k


def test_process_start_guards_against_pid_reuse():
    me = dispatch.process_start(os.getpid())
    assert isinstance(me, int) and roster.pid_alive(os.getpid(), me)
    assert not roster.pid_alive(os.getpid(), me - 10 ** 9)        # another process' start time
    p = subprocess.Popen(["cmd.exe", "/c", "exit 0"], creationflags=dispatch.CREATE_NO_WINDOW)
    start = dispatch.process_start(p.pid)
    p.wait(10)
    assert dispatch.wait_gone(p.pid, 5, start) and dispatch.process_start(None) is None


def test_board_reassign(tmp_path):
    conn = open_db(tmp_path)
    try:
        board.claim(conn, [str(tmp_path)], profile=None, session_id="job:7", purpose="job 7")
        t = board.start_task(conn, profile=None, session_id="job:7", title="nightly")
        assert board.reassign(conn, "job:7", OLD, "team") == {"claims": 1, "tasks": 1}
        c = board.active_claims(conn)[0]
        assert (c["holder_session"], c["holder_profile"]) == (OLD, "team")
        assert board.list_tasks(conn)[0]["session_id"] == OLD and t
        assert board.reassign(conn, OLD, OLD) == {"claims": 0, "tasks": 0}
        assert board.reassign(conn, "nobody", NEW) == {"claims": 0, "tasks": 0}
    finally:
        conn.close()


def test_no_account_names_in_the_module():
    """Nothing in hub/dispatch.py decides by a profile id: the lists of constants are gone."""
    for gone in ("DISPATCH_PROFILES", "CHROME_PROFILES", "ALIASES", "DEFAULT_REFUSAL", "GUARD_SETTINGS",
                 "UNTRUSTED_HELP"):
        assert not hasattr(dispatch, gone), gone


# --------------------------------------------------------------------------------------
# CLAUDE_HUB_LIVE=1: read-only checks on the Claude folders of whoever runs the tests
# --------------------------------------------------------------------------------------
live = pytest.mark.skipif(not conftest.LIVE, reason="set CLAUDE_HUB_LIVE=1 for the read-only checks on this PC's data")


def _live_cfg(tmp_path):
    profs = conftest.real_profiles()
    if not profs:
        pytest.skip("no Claude data on this PC")
    for p in profs:
        p.dispatch = True               # only so control_info inspects them; nothing is started
    return config.Config(profiles=profs, data_dir=tmp_path, db_path=tmp_path / "hub.duckdb")


@live
def test_live_trust_files_are_read_per_account(real_env, tmp_path):
    """Each account's own .claude.json: the home folder's own entry never counts (it is trusted only
    through a trusted folder above it, as for any folder), and a plain folder the file marks as
    trusted is reported trusted."""
    cfg = _live_cfg(tmp_path)
    checked = 0
    home_dir = Path(real_env)
    for prof in cfg.profiles:
        above = False if (home_dir / ".git").exists() else dispatch.is_trusted(prof, str(home_dir.parent))
        assert dispatch.is_trusted(prof, str(home_dir)) == above, prof.id
        try:
            projects = json.loads(Path(prof.claude_json).read_text(encoding="utf-8")).get("projects") or {}
        except (OSError, ValueError):
            continue
        home = str(real_env).replace("\\", "/").rstrip("/").lower()
        for folder, flags in projects.items():
            key = folder.replace("\\", "/").rstrip("/").lower()
            if not (isinstance(flags, dict) and flags.get("hasTrustDialogAccepted")) or key == home:
                continue
            if os.path.isdir(folder):
                assert dispatch.is_trusted(prof, folder) is True, prof.id
                checked += 1
                break
    if not checked:
        pytest.skip("no account on this PC has a trusted folder that still exists")


@live
def test_live_hosted_sessions_are_recognised(real_env, tmp_path):
    """The running sessions of this PC: one under a Remote Control server is 'hosted' (so a restart
    refuses it before doing anything); a terminal session is not."""
    cfg = _live_cfg(tmp_path)
    rc, terminal = [], []
    for prof in cfg.profiles:
        for f in dispatch.session_files(prof):
            if not roster.pid_alive(f.get("pid"), f.get("procStart")):
                continue
            if f.get("bridgeSessionId"):
                rc.append((prof, f))
            elif f.get("kind") == "interactive" and f.get("entrypoint") == "cli":
                terminal.append((prof, f))
    if not rc and not terminal:
        pytest.skip("no live sessions on this PC right now")
    for prof, f in rc:
        assert dispatch.host_of(prof, f["sessionId"], f["pid"], "interactive") == "remote-control"
        info = dispatch.control_info(None, prof.id, f["sessionId"], cfg)
        assert info["live"] and info["hosted_by"] == "remote-control" and not info["can_restart"], info["reason"]
    for prof, f in terminal:
        assert dispatch.host_of(prof, f["sessionId"], f["pid"], "interactive") in (None, "claude")
