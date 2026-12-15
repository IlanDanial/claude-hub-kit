"""hub.setup on a fake home and a temp data dir.

No claude program and no Task Scheduler: every program hub.setup would run goes through
`setup._run`, which these tests replace. Nothing outside tmp_path is read or written.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from hub import config as hubconfig
from hub import setup

ACCOUNT = "alex@example.com"


class FakeRun:
    """Stands in for setup._run: answers by the words of the command, records every call."""

    def __init__(self, auth=None, schtasks_xml=None, register_out="", register_rc=0):
        self.calls: list[list[str]] = []
        self.auth = auth or {}                  # config dir (str) -> dict printed by `auth status`
        self.schtasks_xml = schtasks_xml or {}  # task name -> XML text (missing: no such task)
        self.register_out = register_out
        self.register_rc = register_rc

    def __call__(self, argv, env=None, timeout=60, cwd=None):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        if argv[-2:] == ["auth", "status"]:
            cdir = (env or {}).get("CLAUDE_CONFIG_DIR", "(standard)")
            data = self.auth.get(cdir, {"loggedIn": True, "authMethod": "claude.ai", "email": ACCOUNT})
            return setup.Ran(0, json.dumps(data), "")
        if argv[-1:] == ["--version"]:
            return setup.Ran(0, "2.1.400 (Claude Code)", "")
        if argv and argv[0].lower().endswith("schtasks.exe"):
            name = argv[argv.index("/tn") + 1]
            if name in self.schtasks_xml:
                return setup.Ran(0, self.schtasks_xml[name], "")
            return setup.Ran(1, "", "ERROR: The system cannot find the file specified.")
        if any(a.endswith("register-tasks.ps1") for a in argv):
            return setup.Ran(self.register_rc, self.register_out, "")
        return setup.Ran(0, "", "")

    def ran(self, word: str) -> list[list[str]]:
        return [c for c in self.calls if any(word in a for a in c)]


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A fake home with two Claude config folders (the standard one and a named one), a data
    dir that does not exist yet, and a FakeRun in place of every program."""
    home = tmp_path / "home"
    (home / ".claude" / "projects").mkdir(parents=True)
    (home / ".claude-team" / "projects").mkdir(parents=True)
    (home / ".claude-empty").mkdir()                       # not a config folder: nothing in it
    data = tmp_path / "data"
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("CLAUDE_HUB_DATA_DIR", str(data))
    fake = FakeRun()
    monkeypatch.setattr(setup, "_run", fake)
    ctx = setup.Ctx(home=home, data_dir=data)
    return ctx, fake


def run(ctx, *argv) -> int:
    return setup.main(list(argv) + ["--home", str(ctx.home), "--data-dir", str(ctx.data_dir)])


def snapshot(*folders) -> dict:
    out = {}
    for folder in folders:
        folder = Path(folder)
        if not folder.exists():
            out[str(folder)] = None
            continue
        for dirpath, _dirs, files in os.walk(folder):
            out[dirpath] = "dir"
            for f in files:
                p = Path(dirpath) / f
                out[str(p)] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def raw_config(ctx) -> dict:
    return json.loads(ctx.config_path.read_text(encoding="utf-8"))


# ------------------------------------------------------------------------------------- detect
def test_detect_finds_the_standard_and_named_folders(box):
    ctx, fake = box
    res = setup.detect(ctx, auth=False)
    ids = {p["id"]: p for p in res["profiles"]}
    assert set(ids) == {"default", "team"}
    assert ids["default"]["env_unset"] is True and ids["team"]["env_unset"] is False
    assert Path(ids["team"]["config_dir"]) == ctx.home / ".claude-team"
    assert fake.calls == []                                  # auth=False: no program runs


def test_detect_skips_the_data_dir_and_makes_ids(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude-Team Two" / "projects").mkdir(parents=True)
    (home / ".claude-hub" / "projects").mkdir(parents=True)  # the hub's own data dir
    monkeypatch.setenv("USERPROFILE", str(home))
    ctx = setup.Ctx(home=home, data_dir=home / ".claude-hub")
    res = setup.detect(ctx, auth=False, extra=[("extra", tmp_path / "elsewhere")])
    assert [p["id"] for p in res["profiles"]] == ["team-two", "extra"]


def test_detect_asks_claude_for_the_account(box):
    ctx, fake = box
    fake.auth[str(ctx.home / ".claude-team")] = {"loggedIn": False, "authMethod": "none"}
    res = setup.detect(ctx, auth=True)
    ids = {p["id"]: p for p in res["profiles"]}
    assert ids["default"]["logged_in"] is True and ids["default"]["account"] == ACCOUNT
    assert ids["team"]["logged_in"] is False and ids["team"]["account"] == ""
    assert len(fake.ran("auth")) == 2


@pytest.mark.parametrize("ran, logged, note", [
    (setup.Ran(127, "", "not found"), None, "not found"),
    (setup.Ran(124, "", ""), None, "did not answer"),
    (setup.Ran(0, "Logged in", ""), True, ""),
    (setup.Ran(1, "", "Not logged in"), False, ""),
])
def test_ask_auth_reads_every_kind_of_answer(monkeypatch, tmp_path, ran, logged, note):
    monkeypatch.setattr(setup, "_run", lambda *a, **k: ran)
    info = setup.ask_auth(tmp_path, env_unset=False)
    assert info["logged_in"] is logged
    assert note in info["error"]


# ------------------------------------------------------------------------------------- init
def test_init_first_time_is_careful_and_duet_is_off(box):
    ctx, _ = box
    assert run(ctx, "init", "--no-auth") == 0
    raw = raw_config(ctx)
    assert raw["permission_mode"] == "auto" and raw["preset"] == "careful"
    assert [p["id"] for p in raw["profiles"]] == ["default", "team"]
    assert not any(p["remote_control"] for p in raw["profiles"])
    assert all(p["dispatch"] for p in raw["profiles"])
    team = [p for p in raw["profiles"] if p["id"] == "team"][0]
    assert Path(team["rc_dir"]) == ctx.home / "claude-hub-rc" / "team"
    assert len(raw["api_token"]) >= 16 and len(raw["hook_secret"]) >= 16


def test_init_keeps_choices_until_they_are_changed(box):
    ctx, _ = box
    assert run(ctx, "init", "--no-auth", "--duet", "team", "--port", "18787") == 0
    token = raw_config(ctx)["api_token"]
    assert run(ctx, "init", "--no-auth") == 0               # nothing given: everything stays
    raw = raw_config(ctx)
    assert {p["id"]: p["remote_control"] for p in raw["profiles"]} == {"default": False, "team": True}
    assert raw["port"] == 18787 and raw["api_token"] == token
    assert run(ctx, "init", "--no-auth", "--preset", "full") == 0
    assert raw_config(ctx)["permission_mode"] == "bypassPermissions"
    assert run(ctx, "init", "--no-auth", "--duet", "none", "--preset", "careful") == 0
    raw = raw_config(ctx)
    assert raw["permission_mode"] == "auto" and not any(p["remote_control"] for p in raw["profiles"])


def test_init_leaves_out_signed_out_folders_unless_asked(box):
    ctx, fake = box
    fake.auth[str(ctx.home / ".claude-team")] = {"loggedIn": False, "authMethod": "none"}
    assert run(ctx, "init") == 0
    assert [p["id"] for p in raw_config(ctx)["profiles"]] == ["default"]
    assert raw_config(ctx)["profiles"][0]["account"] == ACCOUNT
    assert run(ctx, "init", "--all") == 0
    assert [p["id"] for p in raw_config(ctx)["profiles"]] == ["default", "team"]


def ids_in(ctx) -> list[str]:
    return [p["id"] for p in raw_config(ctx)["profiles"]]


def test_an_account_left_out_with_profiles_stays_out(box, capsys):
    """--profiles default leaves `team` out. A later run without --profiles must not bring it
    back (it would get the hub's hooks and tools, and with `full` a settings key): the choice is
    kept in config.json, the plan says so, and naming it again (or --profiles all) takes it back."""
    ctx, _ = box
    team = str(ctx.home / ".claude-team")
    assert run(ctx, "init", "--no-auth", "--profiles", "default") == 0
    assert ids_in(ctx) == ["default"] and raw_config(ctx)["profiles_left_out"] == [team]
    capsys.readouterr()
    assert run(ctx, "init", "--no-auth", "--preset", "full") == 0                 # nothing about profiles given
    out = capsys.readouterr().out
    assert ids_in(ctx) == ["default"] and raw_config(ctx)["profiles_left_out"] == [team]
    assert "left out earlier: team (%s)" % team in out
    assert "--profiles default,team" in out and "--profiles all" in out
    assert run(ctx, "plan", "--no-auth") == 0                                     # the plan says it too, and leaves it alone
    out = capsys.readouterr().out
    assert "left out earlier: team (%s)" % team in out and team + "\\settings.json" not in out
    assert not (ctx.home / ".claude-team" / "settings.json").exists()
    assert run(ctx, "hooks", "install") == 0 and not (ctx.home / ".claude-team" / "settings.json").exists()
    # a folder that turns up later was never left out: it is still picked up
    (ctx.home / ".claude-client" / "projects").mkdir(parents=True)
    assert run(ctx, "init", "--no-auth") == 0
    assert ids_in(ctx) == ["default", "client"] and raw_config(ctx)["profiles_left_out"] == [team]
    # named again: back in, and no longer remembered as left out; what is not named now is
    assert run(ctx, "init", "--no-auth", "--profiles", "default,team") == 0
    assert ids_in(ctx) == ["default", "team"]
    assert raw_config(ctx)["profiles_left_out"] == [str(ctx.home / ".claude-client")]
    capsys.readouterr()
    assert run(ctx, "init", "--no-auth", "--profiles", "all") == 0                # every account again
    assert ids_in(ctx) == ["default", "team", "client"] and raw_config(ctx)["profiles_left_out"] == []
    assert "left out earlier" not in capsys.readouterr().out


def test_left_out_accounts_and_the_other_ways_of_naming_one(box, capsys):
    ctx, fake = box
    team = ctx.home / ".claude-team"
    assert run(ctx, "init", "--no-auth", "--profiles", "default") == 0
    # --add names a folder outright: it is taken, left out earlier or not
    assert run(ctx, "init", "--no-auth", "--add", "team=%s" % team) == 0
    assert ids_in(ctx) == ["default", "team"] and raw_config(ctx)["profiles_left_out"] == []
    # a dry run remembers nothing
    before = ctx.config_path.read_bytes()
    assert run(ctx, "init", "--no-auth", "--profiles", "team", "--dry-run") == 0
    assert ctx.config_path.read_bytes() == before
    # left out while signed out, signed in later: still out, until it is named
    fake.auth[str(team)] = {"loggedIn": False, "authMethod": "none"}
    assert run(ctx, "init", "--profiles", "default") == 0
    assert ids_in(ctx) == ["default"] and raw_config(ctx)["profiles_left_out"] == [str(team)]
    fake.auth.pop(str(team))
    capsys.readouterr()
    assert run(ctx, "init") == 0
    assert ids_in(ctx) == ["default"] and "left out earlier: team" in capsys.readouterr().out
    assert run(ctx, "init", "--profiles", "nobody") == 2                          # still an error, nothing written
    assert "no Claude config folder for nobody" in capsys.readouterr().err
    assert ids_in(ctx) == ["default"]


def test_init_options(box):
    ctx, _ = box
    assert run(ctx, "init", "--no-auth", "--chrome", "team", "--no-dispatch", "default",
               "--task-name", "Trial Hub", "--rc-task-name", "Trial RC", "--pc-name", "my-pc",
               "--drive-reports", str(ctx.home / "reports")) == 0
    raw = raw_config(ctx)
    by = {p["id"]: p for p in raw["profiles"]}
    assert by["team"]["chrome"] is True and by["default"]["chrome"] is False
    assert by["default"]["dispatch"] is False and by["team"]["dispatch"] is True
    assert raw["task_name"] == "Trial Hub" and raw["rc_task_name"] == "Trial RC" and raw["pc_name"] == "my-pc"
    assert raw["drive_reports_enabled"] is True and (ctx.home / "reports").is_dir()


def test_init_dry_run_writes_nothing(box):
    ctx, _ = box
    before = snapshot(ctx.home, ctx.data_dir)
    assert run(ctx, "init", "--no-auth", "--dry-run", "--duet", "all", "--preset", "full") == 0
    assert snapshot(ctx.home, ctx.data_dir) == before


@pytest.mark.parametrize("argv, words", [
    (["--duet", "nobody"], "no profile named nobody"),
    (["--profiles", "nobody"], "no Claude config folder for nobody"),
    (["--task-name", "bad|name"], "--task-name"),
])
def test_init_refuses_bad_options(box, capsys, argv, words):
    ctx, _ = box
    assert run(ctx, "init", "--no-auth", *argv) == 2
    assert words in capsys.readouterr().err
    assert not ctx.config_path.exists()


def test_init_without_any_config_folder(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(setup, "_run", FakeRun())
    assert setup.main(["init", "--no-auth", "--home", str(tmp_path), "--data-dir", str(tmp_path / "d")]) == 2
    assert "No Claude Code config folder" in capsys.readouterr().err


# ------------------------------------------------------------------------------------- plan
def test_plan_lists_every_step_and_changes_nothing(box, capsys):
    ctx, fake = box
    before = snapshot(ctx.home, ctx.data_dir)
    assert run(ctx, "plan", "--no-auth", "--duet", "team", "--port", "18787") == 0
    out = capsys.readouterr().out
    assert snapshot(ctx.home, ctx.data_dir) == before
    for words in ("1. Hub config", "2. Claude settings", "3. MCP server", "4. Scheduled tasks",
                  "5. Claude Duet", "6. Start", "http://127.0.0.1:18787", str(ctx.home / ".claude-team")):
        assert words in out, words
    assert not fake.ran("schtasks") and not fake.ran("register-tasks")   # a plan asks Windows nothing


def test_plan_full_preset_and_no_tasks(box, capsys):
    ctx, _ = box
    assert run(ctx, "plan", "--no-auth", "--preset", "full", "--no-tasks", "--no-start") == 0
    out = capsys.readouterr().out
    assert "WITHOUT permission prompts" in out and "Duet guard" in out
    assert "goes back to the careful preset" in out
    assert "Scheduled tasks: none (a trial run on another home folder registers none)" in out   # the fake home
    assert "nothing is started (-NoStart)" in out


# ------------------------------------------------------------------------------------- export, status, doctor
def test_export_has_what_the_scripts_need_and_no_secret(box, capsys):
    ctx, _ = box
    assert run(ctx, "init", "--no-auth", "--duet", "team", "--port", "18787") == 0
    capsys.readouterr()
    assert run(ctx, "export") == 0
    text = capsys.readouterr().out
    data = json.loads(text)
    raw = raw_config(ctx)
    assert raw["api_token"] not in text and raw["hook_secret"] not in text
    assert data["initialized"] is True and data["port"] == 18787 and data["hub_url"] == "http://127.0.0.1:18787"
    assert data["preset"] == "careful" and data["rc_profiles"] == ["team"]
    assert data["tasks"] == {"hub": "ClaudeHub", "rc": "ClaudeHubRC", "connector": "ClaudeHubConnector"}
    assert data["guard"]["needed"] is False and data["guard"]["owner"] == "none"
    assert data["guard"]["protect"]["rc_dirs"] == [str(ctx.home / "claude-hub-rc" / "team")]
    assert data["installed"] == {"settings_files": [], "tasks": {}, "created_dirs": []}
    assert Path(data["data_dir"]) == ctx.data_dir and data["data_dir_is_default"] is False
    assert [p["id"] for p in data["profiles"]] == ["default", "team"]


def test_export_before_setup(box, capsys):
    ctx, _ = box
    assert run(ctx, "export") == 0
    data = json.loads(capsys.readouterr().out)
    assert data["initialized"] is False and [p["id"] for p in data["profiles"]] == ["default"]
    assert not ctx.data_dir.exists()                          # export never creates the data dir


def test_status_and_doctor_without_probes_run_nothing(box, capsys):
    ctx, fake = box
    assert run(ctx, "init", "--no-auth", "--duet", "team") == 0
    fake.calls.clear()
    st = setup.status(ctx, probe=False)
    assert st["initialized"] and st["duet"] == ["team"] and st["hub_running"] is None and st["tasks"] == {}
    assert {p["id"]: p["hooks"] for p in st["profiles"]} == {"default": "missing", "team": "missing"}
    assert {p["id"]: p["briefing"] for p in st["profiles"]} == {"default": None, "team": "missing"}
    checks = setup.doctor(ctx, auth=False, probe=False)
    states = {c["text"]: c["state"] for c in checks}
    assert any(t.startswith("config.json: preset careful") and s == "ok" for t, s in states.items())
    assert any("passcode" in t and s == "todo" for t, s in states.items())
    assert not any(c["state"] == "missing" for c in checks if c["name"] not in ("claude", "tailscale", "packages"))
    assert fake.calls == []
    capsys.readouterr()
    assert run(ctx, "doctor", "--no-probe", "--no-auth") == 0
    assert "setup step(s) still to do" in capsys.readouterr().out


def test_doctor_prereq_reports_claude(box):
    ctx, fake = box
    checks = setup.doctor(ctx, prereq_only=True)
    claude = [c for c in checks if c["name"] == "claude"][0]
    assert claude["state"] == "ok" and "2.1.400" in claude["text"]
    assert not any(c["name"] == "config" for c in checks)        # prereq: nothing about setup steps


def test_next_steps_names_the_one_time_duet_step(box, capsys):
    ctx, _ = box
    assert run(ctx, "init", "--no-auth", "--duet", "team") == 0
    capsys.readouterr()
    assert run(ctx, "next-steps") == 0
    out = capsys.readouterr().out
    assert "claude remote-control" in out and str(ctx.home / "claude-hub-rc" / "team") in out
    assert "hub passcode" in out


# ------------------------------------------------------------------------------------- the commands setup prints
def test_printed_commands_mean_this_runs_folders(box, capsys):
    """A trial home and a data dir of its own (as every test here has): each command that
    next-steps, plan and doctor print carries what makes it mean these folders when it is typed
    later, and no scheduled task is named when setup registered none."""
    ctx, _ = box
    home, data, ops = str(ctx.home), str(ctx.data_dir), ctx.repo / "ops"
    assert run(ctx, "init", "--no-auth", "--duet", "all", "--preset", "full") == 0
    capsys.readouterr()
    assert run(ctx, "next-steps") == 0
    out = capsys.readouterr().out
    assert "$env:CLAUDE_HUB_DATA_DIR = '%s'; & \"%s\" -m hub passcode" % (data, ctx.python()) in out
    assert '-File "%s" -HubDir "%s"' % (ops / "tailscale-serve.ps1", data) in out
    assert '-File "%s" -Stop -HubDir "%s"' % (ops / "start-rc.ps1", data) in out
    assert 'powershell -ExecutionPolicy Bypass -File "%s" -HubDir "%s"' % (ops / "start-rc.ps1", data) in out
    assert "Start-ScheduledTask" not in out and "No scheduled task was registered" in out
    # the standard Claude folder of a trial home is only the standard one with that home
    assert "$env:USERPROFILE = '%s'" % home in out and "$env:CLAUDE_CONFIG_DIR = '%s'" % (ctx.home / ".claude-team") in out
    assert "$env:USERPROFILE = '%s'; Remove-Item Env:CLAUDE_CONFIG_DIR -ErrorAction SilentlyContinue; claude " % home in out
    assert 'setup.ps1 -HomeDir "%s" -DataDir "%s" -Preset full again' % (home, data) in out
    assert out.rstrip().endswith('-m hub.setup doctor --home "%s" --data-dir "%s"' % (home, data))
    # a task that setup registered is named instead
    state = setup.load_state(ctx)
    state["tasks"] = {"hub": "TrialHub", "rc": "TrialRC"}
    setup.save_state(ctx, state)
    assert run(ctx, "next-steps") == 0
    out = capsys.readouterr().out
    assert "Start-ScheduledTask 'TrialRC'" in out and "No scheduled task was registered" not in out
    fixes = [c["fix"] for c in setup.doctor(ctx, auth=False, probe=False)]
    assert '.venv\\Scripts\\python.exe -m hub.setup hooks install --home "%s" --data-dir "%s"' % (home, data) in " ".join(fixes)
    assert "Run: $env:CLAUDE_HUB_DATA_DIR = '%s'; & \"%s\" -m hub passcode" % (data, ctx.python()) in fixes
    # plan: no task for a trial run, and the scripts get the data dir
    assert run(ctx, "plan", "--no-auth", "--no-tasks", "--duet", "none") == 0
    out = capsys.readouterr().out
    assert ('Start the hub yourself with ops\\start-hub.ps1 -HubDir "%s"' % data) in out
    assert 'connect later: setup.ps1 -HomeDir "%s" -DataDir "%s" -Duet <profile ids>' % (home, data) in out
    assert run(ctx, "plan", "--no-auth") == 0
    assert '%s -HubDir "%s" (logon + 30 s)' % (ops / "start-hub.ps1", data) in capsys.readouterr().out


def test_printed_commands_are_plain_for_the_accounts_own_folders(box, monkeypatch, capsys):
    ctx, _ = box
    own = setup.Ctx(home=ctx.home, data_dir=ctx.home / ".claude-hub")
    monkeypatch.setattr(setup, "real_home", lambda: ctx.home)     # as where Windows gives the account this home
    assert run(own, "init", "--no-auth", "--duet", "default") == 0
    capsys.readouterr()
    assert run(own, "next-steps") == 0
    out = capsys.readouterr().out
    assert '       & "%s" -m hub passcode' % own.python() in out
    for word in ("CLAUDE_HUB_DATA_DIR", "-HubDir", "--home", "--data-dir", "-HomeDir", "-DataDir", "USERPROFILE"):
        assert word not in out, word
    assert out.rstrip().endswith("-m hub.setup doctor")
    assert run(own, "plan", "--no-auth", "--no-tasks") == 0
    out = capsys.readouterr().out
    assert "Scheduled tasks: none (-NoTasks). Start the hub yourself with ops\\start-hub.ps1 and" in out
    assert setup.is_trial(own) is False and setup.is_trial(setup.Ctx(home=ctx.home / "x", data_dir=ctx.data_dir)) is True


# ------------------------------------------------------------------------------------- a config.json that can't be read
EVERY_COMMAND = [["detect", "--no-auth"], ["plan", "--no-auth"], ["init", "--no-auth"], ["init", "--no-auth", "--dry-run"],
                 ["hooks", "install", "--dry-run"], ["hooks", "uninstall"], ["mcp", "install", "--dry-run"],
                 ["tasks", "install", "--dry-run"], ["tasks", "uninstall"], ["briefing", "--dry-run"], ["export"],
                 ["status", "--no-probe"], ["doctor", "--no-probe", "--no-auth"], ["next-steps"]]


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-be", "cp1252"])
def test_config_that_is_not_utf8_is_a_plain_error(box, capsys, encoding):
    """config.json saved as "Unicode" in Notepad (UTF-16), or as ANSI with a letter outside ASCII:
    every command says so in one line and ends with 2, as for a file that is not JSON. No
    traceback, the file stays as it is, and no program is run."""
    ctx, fake = box
    ctx.data_dir.mkdir(parents=True)
    text = json.dumps({"port": 18787, "pc_name": "café"}, ensure_ascii=False)
    data = ("﻿" + text).encode(encoding) if encoding == "utf-16-be" else text.encode(encoding)
    ctx.config_path.write_bytes(data)
    want = "setup: %s is not valid UTF-8 JSON: save it as UTF-8" % ctx.config_path
    for command in EVERY_COMMAND:
        capsys.readouterr()
        assert run(ctx, *command) == 2, command
        assert capsys.readouterr().err.strip() == want, command
    for read in (setup.read_raw, setup.read_config):
        with pytest.raises(setup.SetupError, match="is not valid UTF-8 JSON: save it as UTF-8"):
            read(ctx)
    assert ctx.config_path.read_bytes() == data and fake.calls == []
    assert sorted(p.name for p in ctx.data_dir.iterdir()) == ["config.json"]


def test_config_that_is_not_json_is_the_same_kind_of_error(box, capsys):
    ctx, _ = box
    ctx.data_dir.mkdir(parents=True)
    ctx.config_path.write_text("{not json", encoding="utf-8")
    for command in EVERY_COMMAND:
        capsys.readouterr()
        assert run(ctx, *command) == 2, command
        err = capsys.readouterr().err.strip()
        assert err.startswith("setup: %s is not valid JSON (" % ctx.config_path) and "\n" not in err, command


# ------------------------------------------------------------------------------------- tasks
def _task_xml(script: Path, hub_dir: Path | None) -> str:
    args = '-NoProfile -File "%s"' % script
    if hub_dir is not None:
        args += ' -HubDir "%s"' % hub_dir
    return ("<?xml version=\"1.0\" encoding=\"UTF-16\"?><Task><Actions><Exec><Command>conhost.exe</Command>"
            "<Arguments>--headless &quot;powershell.exe&quot; %s</Arguments></Exec></Actions></Task>"
            % args.replace('"', "&quot;"))


def test_task_owner(box, monkeypatch):
    ctx, fake = box
    script = ctx.repo / "ops" / "start-hub.ps1"
    assert setup.task_owner(ctx, "Absent", script) == "none"
    fake.schtasks_xml["Mine"] = _task_xml(script, ctx.data_dir)
    fake.schtasks_xml["OtherDir"] = _task_xml(script, ctx.home / "another-data")
    fake.schtasks_xml["OtherCheckout"] = _task_xml(Path(r"C:\Users\alex\other-hub\ops\start-hub.ps1"), ctx.data_dir)
    fake.schtasks_xml["NoDir"] = _task_xml(script, None)
    assert setup.task_owner(ctx, "Mine", script) == "this"
    assert setup.task_owner(ctx, "OtherDir", script) == "other"
    assert setup.task_owner(ctx, "OtherCheckout", script) == "other"
    assert setup.task_owner(ctx, "NoDir", script) == "other"      # this data dir is not the standard one
    # A task without -HubDir runs on the REAL home folder's .claude-hub: Windows starts it with the
    # account's own USERPROFILE. Under a fake home it is the real install's task, also when this
    # data dir is called <fake home>\.claude-hub.
    trial = setup.Ctx(home=ctx.home, data_dir=ctx.home / ".claude-hub")
    assert trial.default_data_dir is False
    assert setup.task_owner(trial, "NoDir", script) == "other"
    monkeypatch.setattr(setup, "real_home", lambda: ctx.home)     # as where Windows gives the account this home
    assert trial.default_data_dir is True
    assert setup.task_owner(trial, "NoDir", script) == "this"
    assert setup.task_owner(ctx, "NoDir", script) == "other"
    monkeypatch.setattr(setup, "real_home", lambda: None)         # Windows does not say: nothing is taken for ours
    assert setup.task_owner(trial, "NoDir", script) == "other"


def test_real_home_does_not_come_from_the_environment(tmp_path, monkeypatch):
    """USERPROFILE (and so --home) names a fake home in every test; Windows still knows the
    account's own. Both ways of asking give the same folder; when neither answers, None."""
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    real = setup.real_home()
    assert real is not None and real.is_absolute() and not setup._same_path(real, tmp_path)
    assert setup._same_path(setup._shell_profile(), real) and setup._same_path(setup._account_profile(), real)
    assert hubconfig.home() == tmp_path                           # what --home changes, and all it changes

    def gone():
        raise OSError("not available")
    monkeypatch.setattr(setup, "_shell_profile", gone)
    assert setup._same_path(setup.real_home(), real)              # the account's profile record answers instead
    monkeypatch.setattr(setup, "_account_profile", lambda: None)
    assert setup.real_home() is None
    assert setup.Ctx(home=tmp_path, data_dir=real / ".claude-hub").default_data_dir is False


def test_a_trial_run_never_takes_the_real_installs_tasks_for_its_own(box, monkeypatch, capsys):
    """`tasks uninstall` (and install) with --home <fake home> and the data dir <fake home>\\.claude-hub:
    a task of the same name without -HubDir belongs to the real install and is left alone."""
    ctx, fake = box
    trial = setup.Ctx(home=ctx.home, data_dir=ctx.home / ".claude-hub")
    assert run(trial, "init", "--no-auth", "--duet", "team") == 0
    fake.schtasks_xml["ClaudeHub"] = _task_xml(trial.repo / "ops" / "start-hub.ps1", None)
    fake.schtasks_xml["ClaudeHubRC"] = _task_xml(trial.repo / "ops" / "start-rc.ps1", None)
    for action in ("uninstall", "install"):
        capsys.readouterr()
        assert run(trial, "tasks", action) == 1
        assert capsys.readouterr().out.count("starts another Claude Hub") == 2
    assert fake.ran("register-tasks.ps1") == []                   # nothing was handed to Task Scheduler
    fake.schtasks_xml["ClaudeHubRC"] = _task_xml(trial.repo / "ops" / "start-rc.ps1", trial.data_dir)
    assert run(trial, "tasks", "uninstall") == 1                  # its own task (it names the data dir) goes
    calls = fake.ran("register-tasks.ps1")
    assert len(calls) == 1 and "-Unregister" in calls[0] and "-RCOnly" in calls[0]
    monkeypatch.setattr(setup, "real_home", lambda: ctx.home)     # the account's own home folder: both are its tasks
    fake.calls.clear()
    assert run(trial, "tasks", "uninstall") == 0
    calls = fake.ran("register-tasks.ps1")
    assert len(calls) == 1 and "-RCOnly" not in calls[0] and "-HubOnly" not in calls[0]


def test_under_a_fake_home_the_hook_and_the_mcp_server_name_the_data_dir(box, monkeypatch):
    """A hook without --data-dir and an MCP server without CLAUDE_HUB_DATA_DIR use the real home
    folder's .claude-hub (Claude Code starts them with the account's own USERPROFILE), so a trial
    run's data dir is always named, whatever it is called."""
    ctx, _ = box
    trial = setup.Ctx(home=ctx.home, data_dir=ctx.home / ".claude-hub")
    argv = setup.hook_argv(trial)
    assert argv[argv.index("--data-dir") + 1] == str(trial.data_dir).replace("\\", "/")
    assert "CLAUDE_HUB_DATA_DIR=%s" % trial.data_dir in setup.mcp_commands(trial)[1]
    assert setup.export(trial)["data_dir_is_default"] is False
    monkeypatch.setattr(setup, "real_home", lambda: ctx.home)
    assert "--data-dir" not in setup.hook_argv(trial)
    assert not [a for a in setup.mcp_commands(trial)[1] if str(a).startswith("CLAUDE_HUB_DATA_DIR=")]
    assert setup.export(trial)["data_dir_is_default"] is True


def test_tasks_install_records_and_uninstall_forgets(box):
    ctx, fake = box
    assert run(ctx, "init", "--no-auth", "--duet", "team") == 0
    fake.register_out = ("Registered task ClaudeHub (state Ready, priority 7, at logon of my-pc\\alex +PT30S)\r\n"
                         "Registered task ClaudeHubRC (state Ready, priority 7, at logon of my-pc\\alex +PT90S)\r\n")
    assert run(ctx, "tasks", "install") == 0
    assert setup.load_state(ctx)["tasks"] == {"hub": "ClaudeHub", "rc": "ClaudeHubRC"}
    fake.register_out = "Removed task ClaudeHub.\r\nTask ClaudeHubRC not registered.\r\n"
    assert run(ctx, "tasks", "uninstall") == 0
    assert setup.load_state(ctx)["tasks"] == {}
    calls = fake.ran("register-tasks.ps1")
    assert "-Unregister" in calls[-1] and "-HubDir" in calls[-1] and str(ctx.data_dir) in calls[-1]


def test_tasks_leave_another_hubs_task_alone(box, capsys):
    ctx, fake = box
    assert run(ctx, "init", "--no-auth") == 0
    other = Path(r"C:\Users\alex\other-hub\ops\start-hub.ps1")
    fake.schtasks_xml["ClaudeHub"] = _task_xml(other, None)
    capsys.readouterr()
    assert run(ctx, "tasks", "install") == 1
    assert "starts another Claude Hub" in capsys.readouterr().out
    calls = fake.ran("register-tasks.ps1")
    assert len(calls) == 1 and "-RCOnly" in calls[0]               # only the part that is free
    assert "hub" not in setup.load_state(ctx)["tasks"]
    fake.calls.clear()
    assert run(ctx, "tasks", "install", "--force") == 0           # --force: no question asked
    assert not fake.ran("schtasks") and "-RCOnly" not in fake.ran("register-tasks.ps1")[0]


def test_tasks_dry_run_asks_windows_nothing(box):
    ctx, fake = box
    assert run(ctx, "init", "--no-auth") == 0
    assert run(ctx, "tasks", "install", "--dry-run") == 0
    assert not fake.ran("schtasks")
    assert "-DryRun" in fake.ran("register-tasks.ps1")[0]
    assert setup.load_state(ctx)["tasks"] == {}


# ------------------------------------------------------------------------------------- folders setup creates
def test_created_folder_helpers(tmp_path):
    deep = tmp_path / "a" / "b" / "c"
    assert setup._missing_dirs(deep) == [deep, deep.parent, deep.parent.parent]
    deep.mkdir(parents=True)
    assert setup._missing_dirs(deep) == []
    assert setup._inside(deep, tmp_path / "a") and setup._inside(deep, deep)
    assert not setup._inside(tmp_path / "a", deep) and not setup._inside(deep, tmp_path / "ab")
    (deep / "keep.txt").write_text("x", encoding="utf-8")
    assert setup._rmdir_empty(deep) is False and deep.is_dir()      # never removes a folder with files
    (deep / "keep.txt").unlink()
    assert setup._rmdir_empty(deep) is True and not deep.exists()


def test_state_file_of_an_older_version_loads(box):
    ctx, _ = box
    ctx.data_dir.mkdir(parents=True)
    (ctx.data_dir / setup.STATE_NAME).write_text(json.dumps({"version": 1, "settings": {}}), encoding="utf-8")
    st = setup.load_state(ctx)
    assert st["tasks"] == {} and st["created_dirs"] == []


def test_single_default_profile(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude" / "projects").mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("CLAUDE_HUB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(setup, "_run", FakeRun())
    ctx = setup.Ctx(home=home, data_dir=tmp_path / "data")
    assert run(ctx, "init", "--no-auth", "--duet", "all") == 0
    cfg = hubconfig.peek(ctx.data_dir)
    assert cfg.profile_ids() == ["default"] and cfg.dispatch_profiles()[0].env_unset
    assert [p.id for p in cfg.remote_control_profiles()] == ["default"]
