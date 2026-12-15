"""The PowerShell side of setup, run with Windows PowerShell 5.1 on a fake home and temp data dirs.

* every .ps1 in the repository parses under PowerShell 5.1, is ASCII only, and has no
  $PSScriptRoot in a param() default (it is empty there in 5.1);
* ops\\hub-common.ps1 reads config.json the way hub.config does (compared with `hub.setup export`);
* the ops scripts' dry runs say what they would do and change nothing (Task Scheduler is never
  asked: every dry run returns before it would be);
* setup.ps1 and uninstall.ps1 on a fake home, with a stub in place of the claude program and no
  guard: their dry runs change nothing; without -Yes and without a console they stop before the
  first change; a trial run keeps its data in the trial home; uninstall.ps1 -Purge refuses a
  folder that is not a hub data folder; README.md lists exactly the options the two scripts have.

Windows only (skipped elsewhere). In the default run no hub is started, no request goes to any
port, and Task Scheduler is never asked.

With CLAUDE_HUB_LIVE=1 one more test runs a whole trial install and uninstall on a fake home:
setup.ps1 starts a hub there on port 18811 (the stub stands in for claude; no scheduled task is
registered, because the home folder is not the user's own), and uninstall.ps1 -Purge stops it and
takes everything off again.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest

import conftest
from hub import setup

ROOT = Path(__file__).resolve().parents[1]
OPS = ROOT / "ops"
PS = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
SKIP_DIRS = {".venv", ".git", "_tools", "__pycache__", "node_modules"}

pytestmark = pytest.mark.skipif(sys.platform != "win32" or not PS.is_file(),
                                reason="Windows PowerShell 5.1 is needed")


def ps1_files() -> list[Path]:
    out = []
    for dirpath, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        out += [Path(dirpath) / f for f in files if f.lower().endswith(".ps1")]
    return sorted(out)


def ps_env(home: Path, **extra) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("CLAUDE", "ANTHROPIC_"))}
    env["USERPROFILE"] = str(home)
    env.update({k: str(v) for k, v in extra.items()})
    return env


def run_ps_file(script: Path, *args, env=None, timeout=120) -> subprocess.CompletedProcess:
    return subprocess.run([str(PS), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                           str(script), *[str(a) for a in args]], capture_output=True, env=env, timeout=timeout,
                          encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL)


def snapshot(*folders) -> dict:
    """Every folder and file (sha256) below `folders`, except <folder>\\AppData: with USERPROFILE
    pointing at a fake home, Windows resolves the per-user folders (%USERPROFILE%\\AppData\\...)
    there, and powershell.exe creates its own cache folders in them at start-up."""
    out = {}
    for folder in folders:
        folder = Path(folder)
        if not folder.exists():
            out[str(folder)] = None
            continue
        for dirpath, dirs, files in os.walk(folder):
            if Path(dirpath) == folder:
                dirs[:] = [d for d in dirs if d.lower() != "appdata"]
            out[dirpath] = "dir"
            for f in files:
                p = Path(dirpath) / f
                out[str(p)] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def write_config(data: Path, raw: dict) -> None:
    data.mkdir(parents=True, exist_ok=True)
    raw = dict(raw)
    raw.setdefault("api_token", "t" * 32)                    # fake values, built here
    raw.setdefault("hook_secret", "h" * 32)
    (data / "config.json").write_text(json.dumps(raw, indent=2), encoding="utf-8")


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("USERPROFILE", str(h))
    monkeypatch.delenv("CLAUDE_HUB_GUARD_SETTINGS", raising=False)
    monkeypatch.delenv("CLAUDE_HUB_DATA_DIR", raising=False)
    return h


# ------------------------------------------------------------------------------------- every script
def test_every_script_parses_under_powershell_5_1(tmp_path):
    files = ps1_files()
    assert any(f.name == "hub-common.ps1" for f in files)
    checker = tmp_path / "parse.ps1"
    checker.write_text(
        "$out = @(\"version $($PSVersionTable.PSVersion.Major).$($PSVersionTable.PSVersion.Minor)\")\n"
        "foreach ($f in $args) {\n"
        "  $t = $null; $e = $null\n"
        "  $ast = [System.Management.Automation.Language.Parser]::ParseFile($f, [ref]$t, [ref]$e)\n"
        "  foreach ($x in $e) { $out += \"$($f):$($x.Extent.StartLineNumber): $($x.Message)\" }\n"
        "  if ($ast.ParamBlock -and $ast.ParamBlock.Extent.Text -match '\\$PSScriptRoot') {\n"
        "    $out += \"$($f): `$PSScriptRoot in a param() default (empty there in 5.1)\" }\n"
        "}\n"
        "$out\n", encoding="ascii")
    p = run_ps_file(checker, *files)
    lines = [ln for ln in p.stdout.splitlines() if ln.strip()]
    assert p.returncode == 0, p.stderr
    assert lines[0] == "version 5.1"
    assert lines[1:] == [], "\n".join(lines[1:])


def test_every_script_is_ascii():
    bad = []
    for f in ps1_files():
        data = f.read_bytes()
        for n, line in enumerate(data.split(b"\n"), 1):
            if any(b > 127 for b in line):
                bad.append("%s:%d" % (f.relative_to(ROOT), n))
    assert bad == []


# ------------------------------------------------------------------------------------- hub-common.ps1 vs hub.config
def hub_settings_from_ps(home: Path, data: Path) -> dict:
    script = data.parent / "show-settings.ps1"
    script.write_text(
        "param([string]$Common, [string]$DataDir, [string]$Root)\n"
        ". $Common\n"
        "Get-HubSettings -DataDir $DataDir -Root $Root | Select-Object * -ExcludeProperty ApiToken |"
        " ConvertTo-Json -Depth 5\n", encoding="ascii")
    p = run_ps_file(script, "-Common", OPS / "hub-common.ps1", "-DataDir", data, "-Root", ROOT, env=ps_env(home))
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)


def norm(p) -> str:
    return os.path.normcase(os.path.normpath(str(p)))


def assert_same(ps: dict, ex: dict) -> None:
    assert ps["Port"] == ex["port"] and ps["HubUrl"] == ex["hub_url"]
    assert ps["PermissionMode"] == ex["permission_mode"]
    assert norm(ps["GuardSettings"]) == norm(ex["guard"]["settings"])
    assert norm(ps["GuardDir"]) == norm(ex["guard"]["dir"])
    assert ps["PcName"].lower() == ex["pc_name"].lower()
    assert [ps["TaskName"], ps["RcTaskName"], ps["ConnectorTaskName"]] == \
        [ex["tasks"]["hub"], ex["tasks"]["rc"], ex["tasks"]["connector"]]
    assert ps["RcCapacity"] == ex["rc_capacity"]
    assert norm(ps["DataDir"]) == norm(ex["data_dir"]) and ps["DataDirIsDefault"] == ex["data_dir_is_default"]
    assert norm(ps["ConfigPath"]) == norm(ex["config_path"]) and norm(ps["LogDir"]) == norm(ex["log_dir"])
    profiles = ps["Profiles"] if isinstance(ps["Profiles"], list) else [ps["Profiles"]]
    got = [(p["Id"], norm(p["ConfigDir"]), p["Account"], p["EnvUnset"], p["Dispatch"], p["Chrome"],
            p["RemoteControl"], norm(p["RcDir"])) for p in profiles]
    want = [(p["id"], norm(p["config_dir"]), p["account"], p["env_unset"], p["dispatch"], p["chrome"],
             p["remote_control"], norm(p["rc_dir"])) for p in ex["profiles"]]
    assert got == want


def test_hub_common_reads_no_config_like_hub_config(home, tmp_path):
    data = tmp_path / "data"
    ctx = setup.Ctx(home=home, data_dir=data)
    assert_same(hub_settings_from_ps(home, data), setup.export(ctx))
    assert not data.exists()


def test_hub_common_reads_a_full_config_like_hub_config(home, tmp_path):
    data = home / ".claude-hub"                               # named like the standard data dir
    write_config(data, {
        "port": 18787, "permission_mode": "AUTO", "pc_name": " my-pc ",
        "task_name": "Trial Hub", "rc_task_name": "Trial RC", "connector_task_name": "Trial Conn",
        "rc_capacity": 5, "guard_settings": "~\\guard\\duet-settings.json",
        "profiles": [
            {"id": "default", "config_dir": str(home / ".claude"), "env_unset": True, "account": " alex@example.com "},
            {"id": "team", "config_dir": "~\\.claude-team", "remote_control": "yes", "chrome": 1,
             "rc_dir": "~\\rc\\team", "dispatch": "off"},
            {"id": "Bad Id", "config_dir": str(home / "x")},
            {"id": "team", "config_dir": str(home / "dup")},
            {"id": "nodir"},
            "not an object",
        ]})
    ctx = setup.Ctx(home=home, data_dir=data)
    ps, ex = hub_settings_from_ps(home, data), setup.export(ctx)
    assert_same(ps, ex)
    # Under a fake home no data dir is the default one: that is <home>\.claude-hub of the home
    # folder Windows gives the account, which a task or hook without a named folder would use.
    assert ps["DataDirIsDefault"] is False and ps["RcCapacity"] == 5
    assert [p["Id"] for p in ps["Profiles"]] == ["default", "team"]


def test_hub_common_defaults_for_odd_values(home, tmp_path):
    data = tmp_path / "data"
    write_config(data, {"port": "8800", "permission_mode": "sometimes", "rc_capacity": 99,
                        "profiles": [{"id": "solo", "config_dir": str(home / ".claude-solo")}]})
    assert_same(hub_settings_from_ps(home, data), setup.export(setup.Ctx(home=home, data_dir=data)))


def test_data_dir_matching_of_command_lines(home, tmp_path):
    data = tmp_path / "data"
    script = tmp_path / "match.ps1"
    script.write_text(
        "param([string]$Common, [string]$DataDir)\n"
        ". $Common\n"
        "$hub = Get-HubSettings -DataDir $DataDir\n"
        "$std = Get-HubSettings -DataDir (Join-Path (Get-HubHome) '.claude-hub')\n"
        "$cases = @(\n"
        "  @(('-File \"C:\\x\\ops\\start-hub.ps1\" -HubDir \"' + $DataDir + '\"'), $hub),\n"
        "  @(('-File C:\\x\\ops\\start-hub.ps1 -HubDir ' + $DataDir + '\\'), $hub),\n"
        "  @('-File \"C:\\x\\ops\\start-hub.ps1\" -HubDir \"C:\\elsewhere\"', $hub),\n"
        "  @('-File \"C:\\x\\ops\\start-hub.ps1\"', $hub),\n"
        "  @('-File \"C:\\x\\ops\\start-hub.ps1\"', $std))\n"
        "foreach ($c in $cases) { [string](Test-HubDataDirArg $c[0] $c[1]) }\n", encoding="ascii")
    p = run_ps_file(script, "-Common", OPS / "hub-common.ps1", "-DataDir", data, env=ps_env(home))
    assert p.returncode == 0, p.stderr
    # The last case: a command line without -HubDir is the real install's, not that of a hub
    # whose data dir is the fake home's .claude-hub.
    assert p.stdout.split() == ["True", "True", "False", "False", "False"]


# ------------------------------------------------------------------------------------- dry runs of the ops scripts
@pytest.fixture
def trial(home, tmp_path):
    """A temp data dir whose config.json names one Remote Control profile and its own task names."""
    data = tmp_path / "data"
    write_config(data, {
        "port": 18787, "permission_mode": "auto",
        "task_name": "TrialHubTask", "rc_task_name": "TrialRcTask", "connector_task_name": "TrialConnTask",
        "profiles": [{"id": "default", "config_dir": str(home / ".claude"), "env_unset": True},
                     {"id": "team", "config_dir": str(home / ".claude-team"), "remote_control": True}]})
    env = ps_env(home, CLAUDE_HUB_GUARD_SETTINGS=tmp_path / "no-guard" / "duet-settings.json")
    return data, env


def test_register_tasks_dry_run(trial, home):
    data, env = trial
    before = snapshot(home, data)
    p = run_ps_file(OPS / "register-tasks.ps1", "-HubDir", data, "-DryRun", env=env)
    assert p.returncode == 0, p.stderr
    out = p.stdout
    assert "DRY RUN: would register task TrialHubTask" in out and "DRY RUN: would register task TrialRcTask" in out
    assert str(OPS / "start-hub.ps1") in out and str(OPS / "start-rc.ps1") in out
    assert '-HubDir "%s"' % data in out                       # not the standard data dir: handed on
    p = run_ps_file(OPS / "register-tasks.ps1", "-HubDir", data, "-DryRun", "-Unregister", env=env)
    assert p.returncode == 0 and "would remove task TrialHubTask" in p.stdout
    assert snapshot(home, data) == before


def test_start_rc_show_args(trial, home):
    data, env = trial
    p = run_ps_file(OPS / "start-rc.ps1", "-HubDir", data, "-ShowArgs", env=env)
    assert p.returncode == 0, p.stderr
    assert "[team] mode=auto" in p.stdout and "--permission-mode auto" in p.stdout
    assert '--name "team hub"' in p.stdout and "[default]" not in p.stdout
    assert "CLAUDE_CONFIG_DIR=%s" % (home / ".claude-team") in p.stdout


def test_start_rc_and_stop_hub_dry_runs(trial, home):
    data, env = trial
    before = snapshot(home, data)
    p = run_ps_file(OPS / "start-rc.ps1", "-HubDir", data, "-DryRun", env=env)
    assert p.returncode == 0 and "would supervise the Remote Control servers of: team" in p.stdout
    p = run_ps_file(OPS / "start-rc.ps1", "-HubDir", data, "-Stop", "-DryRun", env=env)
    assert p.returncode == 0 and "would stop the Remote Control supervisor of data dir %s" % data in p.stdout
    p = run_ps_file(OPS / "stop-hub.ps1", "-HubDir", data, "-DryRun", "-IncludeRC", env=env)
    assert p.returncode == 0, p.stderr
    assert "would stop the hub on 127.0.0.1:18787 (data dir %s)" % data in p.stdout
    assert "TrialHubTask stays registered" in p.stdout and "Remote Control supervisor" in p.stdout
    assert snapshot(home, data) == before


def test_connector_and_tailscale_dry_runs(trial, home):
    data, env = trial
    before = snapshot(home, data)
    p = run_ps_file(OPS / "start-connector.ps1", "-HubDir", data, "-Register", "-DryRun", env=env)
    assert p.returncode == 0 and "would register task TrialConnTask" in p.stdout
    p = run_ps_file(OPS / "start-connector.ps1", "-HubDir", data, "-Unregister", "-DryRun", env=env)
    assert p.returncode == 0 and "would remove task TrialConnTask" in p.stdout
    p = run_ps_file(OPS / "start-connector.ps1", "-HubDir", data, "-Stop", "-DryRun", env=env)
    assert p.returncode == 0 and "would stop the connector on 127.0.0.1:8790" in p.stdout
    p = run_ps_file(OPS / "tailscale-serve.ps1", "-HubDir", data, "-DryRun", env=env)
    assert p.returncode == 0 and "--https=443 http://127.0.0.1:18787" in p.stdout
    assert snapshot(home, data) == before


# ------------------------------------------------------------------------------------- setup.ps1, uninstall.ps1
# Every run below gets -HomeDir (the fake home: that makes it a trial run, which registers no
# scheduled task and never asks for administrator rights), -DataDir (a temp folder; two dry runs
# leave it out on purpose), a stub in place of the claude program and a guard settings file that
# does not exist. A run that is not a dry run gets a port that is free, never 8787: with -Port,
# or in the config.json of its data folder.
SETUP = ROOT / "setup.ps1"
UNINSTALL = ROOT / "uninstall.ps1"
OWN_SETTINGS = (b'{\r\n\t"model": "opus",\r\n\t"hooks": {"Stop": [{"hooks": [{"type": "command", '
                b'"command": "echo done"}]}]}\r\n}\r\n')          # tabs, CRLF and a hook that is not the hub's
TRIAL_PORT = 18811                                                # the opt-in trial install only


def stub_claude(folder: Path) -> Path:
    """A stand-in for the claude program, so that no test runs the real one: `--version` answers
    like Claude Code 2.1.400, `agents` with an empty list, everything else does nothing (exit 0)."""
    stub = Path(folder) / "claude.cmd"
    stub.write_bytes(b'@echo off\r\n'
                     b'if "%~1"=="--version" echo 2.1.400 (Claude Code)\r\n'
                     b'if "%~1"=="agents" echo []\r\n'
                     b'exit /b 0\r\n')
    return stub


def trial_env(home: Path, tmp_path: Path) -> dict:
    """The environment of a setup.ps1 / uninstall.ps1 run: the fake home, no guard, the stub claude."""
    return ps_env(home, CLAUDE_HUB_GUARD_SETTINGS=tmp_path / "no-guard" / "duet-settings.json",
                  CLAUDE_HUB_CLAUDE_EXE=stub_claude(tmp_path))


def claude_folders(home: Path) -> None:
    """Two Claude config folders in the fake home (profiles `default` and `team`), a settings.json
    of the user's own in the first, and a file that has nothing to do with any of it."""
    (home / ".claude" / "projects").mkdir(parents=True)
    (home / ".claude-team" / "projects").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_bytes(OWN_SETTINGS)
    (home / "notes.txt").write_text("an unrelated file\n", encoding="utf-8")


def port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(2)
        return s.connect_ex(("127.0.0.1", port)) == 0


@pytest.fixture
def installed(home, tmp_path):
    """What `python -m hub.setup` leaves behind on a fake home: config.json (two profiles, `team`
    connected to Duet, a free port, task names of its own), the hub's hooks in both settings.json
    files and one Duet briefing. No program runs for it. Returns (data dir, environment, port)."""
    claude_folders(home)
    data = tmp_path / "data"
    port = conftest.free_port()
    where = ["--home", str(home), "--data-dir", str(data)]
    assert setup.main(["init", "--no-auth", "--port", str(port), "--duet", "team", "--task-name", "TrialHubTask",
                       "--rc-task-name", "TrialRcTask"] + where) == 0
    assert setup.main(["hooks", "install"] + where) == 0
    assert setup.main(["briefing"] + where) == 0
    return data, trial_env(home, tmp_path), port


def test_setup_and_uninstall_are_among_the_scripts_checked():
    """The parse, param() and ASCII checks at the top of this file walk every .ps1: these three too."""
    names = {f.relative_to(ROOT).as_posix() for f in ps1_files()}
    assert {"setup.ps1", "uninstall.ps1", "ops/setup-common.ps1"} <= names


def test_readme_lists_the_options_the_scripts_have(tmp_path):
    """README.md ("Install", "Uninstall") names exactly the parameters of setup.ps1 and
    uninstall.ps1, and each script's own help describes every one of them."""
    checker = tmp_path / "params.ps1"
    checker.write_text(
        "foreach ($f in $args) {\n"
        "  $t = $null; $e = $null\n"
        "  $ast = [System.Management.Automation.Language.Parser]::ParseFile($f, [ref]$t, [ref]$e)\n"
        "  $names = @($ast.ParamBlock.Parameters | ForEach-Object { $_.Name.VariablePath.UserPath })\n"
        "  ([IO.Path]::GetFileName($f)) + ':' + ($names -join ',')\n"
        "}\n", encoding="ascii")
    p = run_ps_file(checker, SETUP, UNINSTALL)
    assert p.returncode == 0, p.stderr
    params = {name: set(rest.split(",")) for name, rest in (ln.split(":", 1) for ln in p.stdout.split())}
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for script, heading in (("setup.ps1", "Install"), ("uninstall.ps1", "Uninstall")):
        section = readme.split("\n## %s\n" % heading, 1)[1].split("\n## ", 1)[0]
        cells = re.findall(r"^\| (`-[^|]*)\|", section, flags=re.M)        # first cell of each option row
        listed = {m for cell in cells for m in re.findall(r"`-([A-Za-z]+)", cell)}
        assert listed == params[script], "README.md, %s" % heading
        described = set(re.findall(r"^\.PARAMETER (\w+)", (ROOT / script).read_text(encoding="ascii"), flags=re.M))
        assert described == params[script], "the help text of %s" % script


def test_setup_ps1_dry_run_changes_nothing(home, tmp_path):
    (home / ".claude" / "projects").mkdir(parents=True)
    (home / "notes.txt").write_text("an unrelated file\n", encoding="utf-8")
    data = tmp_path / "data"
    env = trial_env(home, tmp_path)
    before = snapshot(home, data, ROOT / "hub")
    p = run_ps_file(SETUP, "-HomeDir", home, "-DataDir", data, "-Port", 18797, "-Duet", "all", "-NoTasks",
                    "-DryRun", env=env, timeout=300)
    assert p.returncode == 0, p.stdout + p.stderr
    out = p.stdout
    assert "Claude Hub setup plan" in out and "Claude Duet: connected for default" in out      # the plan
    assert "http://127.0.0.1:18797" in out and "Dry run: nothing was changed." in out
    assert snapshot(home, data, ROOT / "hub") == before


def test_a_trial_run_keeps_its_data_in_the_trial_home(home, tmp_path):
    """-HomeDir without -DataDir means <that home>\\.claude-hub, also when CLAUDE_HUB_DATA_DIR of the
    calling window names another folder (it could be the data folder of the user's own hub)."""
    (home / ".claude" / "projects").mkdir(parents=True)
    elsewhere = tmp_path / "own-hub-data"
    env = trial_env(home, tmp_path)
    env["CLAUDE_HUB_DATA_DIR"] = str(elsewhere)
    before = snapshot(home, elsewhere)
    for script in (SETUP, UNINSTALL):
        p = run_ps_file(script, "-HomeDir", home, "-DryRun", env=env, timeout=300)
        assert p.returncode == 0, p.stdout + p.stderr
        assert str(home / ".claude-hub") in p.stdout and str(elsewhere) not in p.stdout
    assert snapshot(home, elsewhere) == before


def test_setup_ps1_without_yes_and_without_a_console_changes_nothing(home, tmp_path):
    """Nobody can answer "Make these changes?" here (-NonInteractive, no input), so a run that is
    not a dry run shows the plan and stops. -NoStart: even a broken script could start nothing."""
    claude_folders(home)
    data = tmp_path / "data"
    env = trial_env(home, tmp_path)
    before = snapshot(home, data)
    p = run_ps_file(SETUP, "-HomeDir", home, "-DataDir", data, "-Port", conftest.free_port(), "-NoStart",
                    env=env, timeout=300)
    out = p.stdout
    assert p.returncode == 1, out + p.stderr
    assert "Trial run" in out and "Scheduled tasks: none" in out          # not the user's own home: no tasks
    assert "Claude Hub setup plan" in out and "-Yes" in out
    assert snapshot(home, data) == before


def test_uninstall_ps1_dry_run_changes_nothing(installed, home):
    data, env, port = installed
    ctx = setup.Ctx(home=home, data_dir=data)
    state = setup.load_state(ctx)
    state["tasks"] = {"hub": "TrialHubTask", "rc": "TrialRcTask"}           # as in a data folder copied from a real install
    setup.save_state(ctx, state)
    before = snapshot(home, data)
    p = run_ps_file(UNINSTALL, "-HomeDir", home, "-DataDir", data, "-Purge", "-DryRun", env=env, timeout=300)
    out = p.stdout
    assert p.returncode == 0, out + p.stderr
    assert "127.0.0.1:%d" % port in out and "Remote Control servers" in out    # what it would stop
    assert "TrialHubTask" not in out and "TrialRcTask" not in out           # a trial run removes no scheduled task
    assert "would delete it" in out                                         # the briefing setup wrote
    assert "mcp remove claude-hub -s user" in out                           # printed, not run
    assert "puts back the original file, byte for byte" in out              # default: the user's own settings.json
    assert "deletes the file" in out                                        # team: setup created its settings.json
    assert str(data) in out and "Dry run: nothing was changed." in out
    assert snapshot(home, data) == before


def test_uninstall_ps1_dry_run_where_nothing_is_set_up(home, tmp_path):
    claude_folders(home)
    data = tmp_path / "data"
    env = trial_env(home, tmp_path)
    before = snapshot(home, data)
    p = run_ps_file(UNINSTALL, "-HomeDir", home, "-DataDir", data, "-DryRun", env=env, timeout=300)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "not set up here" in p.stdout
    assert snapshot(home, data) == before


def test_uninstall_ps1_without_yes_and_without_a_console_changes_nothing(installed, home):
    data, env, _port = installed
    before = snapshot(home, data)
    p = run_ps_file(UNINSTALL, "-HomeDir", home, "-DataDir", data, env=env, timeout=300)
    assert p.returncode == 1, p.stdout + p.stderr
    assert "What uninstall will do" in p.stdout and "-Yes" in p.stdout
    assert snapshot(home, data) == before


def test_uninstall_ps1_purge_refuses_a_folder_that_is_not_a_hub_data_folder(home, tmp_path):
    """-Purge deletes a folder only when it is a hub's data folder. This one belongs to something
    else, although it has a config.json and a logs folder of its own. It is refused before the
    first step, so nothing is stopped; the port in its config.json is a free one in any case."""
    claude_folders(home)
    other = tmp_path / "another-program"
    (other / "logs").mkdir(parents=True)
    (other / "logs" / "app.log").write_text("started\n", encoding="utf-8")
    (other / "config.json").write_text(json.dumps({"name": "another program", "port": conftest.free_port()}),
                                       encoding="utf-8")
    (other / "notes.txt").write_text("not the hub's\n", encoding="utf-8")
    env = trial_env(home, tmp_path)
    before = snapshot(home, other)
    p = run_ps_file(UNINSTALL, "-HomeDir", home, "-DataDir", other, "-Purge", "-Yes", env=env, timeout=300)
    out = p.stdout
    assert p.returncode == 1, out + p.stderr
    assert "was NOT deleted" in out
    assert "Stopping the hub" not in out                                    # refused before any step
    assert snapshot(home, other) == before


# ------------------------------------------------------------------------------------- opt-in: a whole trial install
def hub_health(port: int) -> dict:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))      # never through a proxy
    with opener.open("http://127.0.0.1:%d/api/health" % port, timeout=10) as resp:
        assert resp.status == 200
        return json.loads(resp.read().decode("utf-8"))


@pytest.mark.skipif(not conftest.LIVE, reason="set CLAUDE_HUB_LIVE=1 for the trial install and uninstall on a "
                                              "fake home (it starts a hub on port %d and stops it)" % TRIAL_PORT)
def test_trial_install_and_uninstall(home, tmp_path, monkeypatch):
    """setup.ps1 -Preset careful -Duet none -Yes on a fake home: the hub answers on its port, the
    hooks are in, no scheduled task is recorded. uninstall.ps1 -Purge -Yes: the port is closed,
    the home is as it was (byte for byte) and the data folder is gone. Whatever happens in
    between, the hub this test started is stopped again."""
    assert not port_open(TRIAL_PORT), "something already listens on 127.0.0.1:%d" % TRIAL_PORT
    claude_folders(home)
    data = tmp_path / "data"
    # The hub keeps DuckDB's search extension in <data folder>\duckdb-extensions and downloads it
    # on its first start. conftest's copy of the one this PC already has saves the trial hub that
    # download; -Purge deletes it with the data folder.
    if conftest.FTS_SEED.is_dir():
        shutil.copytree(conftest.FTS_SEED, data / "duckdb-extensions")
    env = trial_env(home, tmp_path)
    monkeypatch.setenv("CLAUDE_HUB_GUARD_SETTINGS", env["CLAUDE_HUB_GUARD_SETTINGS"])   # for setup.export below
    ctx = setup.Ctx(home=home, data_dir=data)
    where = ["-HomeDir", home, "-DataDir", data]
    before = snapshot(home)
    try:
        p = run_ps_file(SETUP, *where, "-Port", TRIAL_PORT, "-Preset", "careful", "-Duet", "none", "-Yes",
                        env=env, timeout=900)
        assert p.returncode == 0, p.stdout + p.stderr
        assert "Trial run" in p.stdout
        health = hub_health(TRIAL_PORT)
        assert health["ok"] is True and health["service"] == "claude-hub"
        ex = setup.export(ctx)
        assert ex["initialized"] and ex["port"] == TRIAL_PORT and ex["preset"] == "careful"
        assert ex["rc_profiles"] == [] and [q["id"] for q in ex["profiles"]] == ["default", "team"]
        assert ex["installed"]["tasks"] == {}                               # a trial run registers none
        assert len(ex["installed"]["settings_files"]) == 2
        assert [q["hooks"] for q in setup.status(ctx, probe=False)["profiles"]] == ["installed", "installed"]

        p = run_ps_file(UNINSTALL, *where, "-Purge", "-Yes", env=env, timeout=600)
        assert p.returncode == 0, p.stdout + p.stderr
        assert not port_open(TRIAL_PORT)
        assert snapshot(home) == before
        assert not data.exists()
    finally:
        if data.exists():                       # something went wrong on the way: stop what was started
            run_ps_file(UNINSTALL, *where, "-Yes", env=env, timeout=600)
        assert not port_open(TRIAL_PORT), "the trial hub on port %d is still running" % TRIAL_PORT
