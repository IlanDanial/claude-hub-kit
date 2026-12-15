"""hub.config and hub.db (and the packaging files that list the dependencies)."""
import json
import os
import re
import tomllib
from pathlib import Path

import duckdb
import pytest

from hub import config, db

ROOT = Path(__file__).resolve().parents[1]


def _raw(d):
    return json.loads((Path(d) / "config.json").read_text(encoding="utf-8"))


def _write(d, data):
    Path(d).mkdir(parents=True, exist_ok=True)
    (Path(d) / "config.json").write_text(json.dumps(data), encoding="utf-8")


# ---------------------------------------------------------------------------- first run
def test_load_creates_config_once(tmp_path):
    cfg = config.load(tmp_path / "hub")
    raw = _raw(tmp_path / "hub")
    assert len(raw["api_token"]) >= 40 and len(raw["hook_secret"]) >= 40
    assert raw["api_token"] != raw["hook_secret"] and raw["passcode_hash"] is None
    assert cfg.db_path == tmp_path / "hub" / "hub.duckdb" and cfg.port == 8787
    again = config.load(tmp_path / "hub")
    assert again.api_token == cfg.api_token and again.hook_secret == cfg.hook_secret
    assert cfg.api_token not in repr(cfg) and cfg.hook_secret not in str(cfg)
    # the same argument under its other name
    assert config.load(data_dir=tmp_path / "hub").api_token == cfg.api_token


def test_defaults_of_a_new_config(tmp_path):
    cfg = config.load(tmp_path)
    raw = _raw(tmp_path)
    # plain options are written with their defaults ...
    assert raw["permission_mode"] == "auto" and cfg.permission_mode == "auto" and not cfg.bypass
    assert raw["drive_reports_enabled"] is False and cfg.drive_reports_enabled is False
    assert raw["drive_reports_dir"] is None and cfg.drive_reports_dir is None
    assert raw["daily_report_time"] == "07:30" and cfg.daily_report_time == "07:30"
    assert raw["dispatch_enabled"] is True and raw["dispatch_daily_token_budget"] == {}
    # ... what comes from this PC is worked out on every load and never written
    for key in ("profiles", "pc_name", "guard_settings", "desktop_sessions_dirs", "db_path"):
        assert key not in raw
    assert cfg.pc_name == config.default_pc_name() and cfg.pc_name
    assert cfg.guard_settings == config.default_guard_settings()
    assert cfg.guard_settings.name == "duet-settings.json" and cfg.guard_settings.parent.name == "duet"
    assert cfg.repo_root == ROOT and (cfg.repo_root / "hub" / "config.py").is_file()
    assert cfg.desktop_dirs == config.default_desktop_dirs() and cfg.extra == {} and cfg.problems == []
    assert cfg.path == tmp_path / "config.json"


def test_no_profiles_means_one_default_profile(tmp_path):
    """A PC with one Claude account: nothing listed, so the standard folder is the only profile."""
    cfg = config.load(tmp_path)
    assert [p.id for p in cfg.profiles] == ["default"]
    p = cfg.profiles[0]
    assert p.config_dir == config.home() / ".claude" and p.env_unset and p.dispatch
    assert not p.chrome and not p.remote_control and p.alias == "" and p.account == ""
    assert p.rc_dir == config.home() / "claude-hub-rc" / "default"
    assert p.claude_json == config.home() / ".claude.json"          # next to the folder, not inside
    assert not any(k.upper() == "CLAUDE_CONFIG_DIR" for k in p.env())
    assert cfg.dispatch_profiles() == [p] and cfg.profile_ids(dispatch_only=True) == ["default"]
    assert cfg.profiles_help() == "default" and cfg.profile_for_config_dir("") is p
    assert cfg.profile_for_config_dir(str(p.config_dir)) is p
    for empty in ([], None, "junk"):
        _write(tmp_path / "e", {"profiles": empty})
        assert [q.id for q in config.load(tmp_path / "e").profiles] == ["default"]


def test_home_and_data_dir_follow_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "someone"))
    monkeypatch.delenv("CLAUDE_HUB_DATA_DIR")
    assert config.home() == tmp_path / "someone"
    assert config.data_dir() == tmp_path / "someone" / ".claude-hub"
    assert config.default_profile().config_dir == tmp_path / "someone" / ".claude"
    monkeypatch.setenv("CLAUDE_HUB_DATA_DIR", str(tmp_path / "elsewhere"))
    assert config.data_dir() == tmp_path / "elsewhere"
    assert config.load().path == tmp_path / "elsewhere" / "config.json"


# ---------------------------------------------------------------------------- profiles
def test_profile_entries_and_their_defaults(tmp_path):
    _write(tmp_path, {"profiles": [
        {"id": "home", "config_dir": r"%USERPROFILE%\.claude", "env_unset": True, "account": "alex@example.com"},
        {"id": "team", "config_dir": str(tmp_path / "claude-team"), "chrome": True, "remote_control": True,
         "rc_dir": str(tmp_path / "rc-team"), "alias": "claude-team", "some_future_key": 1},
        {"id": "readonly", "config_dir": str(tmp_path / "ro"), "dispatch": False},
    ]})
    cfg = config.load(tmp_path)
    home, team, ro = cfg.profiles
    assert home.config_dir == config.home() / ".claude" and home.env_unset and home.account == "alex@example.com"
    assert (team.chrome, team.remote_control, team.rc_dir, team.alias) == (True, True, tmp_path / "rc-team", "claude-team")
    assert team.dispatch and not team.env_unset and team.claude_json == tmp_path / "claude-team" / ".claude.json"
    assert not ro.dispatch and not ro.chrome and ro.rc_dir == config.home() / "claude-hub-rc" / "readonly"
    assert [p.id for p in cfg.dispatch_profiles()] == ["home", "team"]
    assert [p.id for p in cfg.remote_control_profiles()] == ["team"]
    assert cfg.profile_ids() == ["home", "team", "readonly"] and cfg.profile_ids(dispatch_only=True) == ["home", "team"]
    assert cfg.profiles_help() == "home, team, readonly" and cfg.profiles_help(dispatch_only=True) == "home, team"
    assert cfg.profile("team") is team and cfg.profile("nope") is None
    assert team.to_json()["rc_dir"] == str(tmp_path / "rc-team") and team.to_json()["chrome"] is True
    assert config.profile_from_json(team.to_json()) == team


def test_bad_profile_entries_are_skipped_and_reported(tmp_path):
    _write(tmp_path, {"profiles": [
        {"id": "ok", "config_dir": str(tmp_path / "a")},
        {"id": "Has Space", "config_dir": str(tmp_path / "b")},
        {"id": "ok", "config_dir": str(tmp_path / "c")},
        {"id": "nodir"}, "not an object"]})
    cfg = config.load(tmp_path)
    assert [p.id for p in cfg.profiles] == ["ok"] and cfg.profiles[0].config_dir == tmp_path / "a"
    assert len(cfg.problems) == 4 and any("twice" in m for m in cfg.problems)
    _write(tmp_path / "none", {"profiles": [{"id": "UPPER", "config_dir": "x"}]})
    cfg = config.load(tmp_path / "none")
    assert [p.id for p in cfg.profiles] == ["default"] and cfg.problems     # falls back, and says so
    for good in ("a", "team-2", "w_1", "0", "x" * 24):
        assert config.valid_profile_id(good), good
    for bad in ("", "Team", "-a", "a b", "x" * 25, None, 3):
        assert not config.valid_profile_id(bad), bad


def test_profile_mapping_and_env(tmp_path, monkeypatch):
    _write(tmp_path / "hub", {"profiles": [
        {"id": "main", "config_dir": str(config.home() / ".claude"), "env_unset": True},
        {"id": "team", "config_dir": str(tmp_path / "claude-team")}]})
    cfg = config.load(tmp_path / "hub")
    assert cfg.profile_for_config_dir("").id == "main"
    assert cfg.profile_for_config_dir(None).id == "main"
    team = str(cfg.profile("team").config_dir)
    assert cfg.profile_for_config_dir(team.upper() + "\\").id == "team"
    assert cfg.profile_for_config_dir("C:\\nowhere") is None
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "C:\\elsewhere")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "inherited")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://proxy")
    monkeypatch.setenv("UNRELATED_VAR", "kept")
    env = cfg.profile("team").env()
    assert env["CLAUDE_CONFIG_DIR"] == team and env["UNRELATED_VAR"] == "kept"
    assert "CLAUDE_CODE_SESSION_ID" not in env and "ANTHROPIC_BASE_URL" not in env
    env = cfg.profile("main").env()
    assert not any(k.upper() == "CLAUDE_CONFIG_DIR" for k in env)
    # no env_unset profile: an empty header still finds the profile of the standard folder
    _write(tmp_path / "h2", {"profiles": [{"id": "team", "config_dir": str(tmp_path / "t")},
                                          {"id": "std", "config_dir": str(config.home() / ".claude")}]})
    assert config.load(tmp_path / "h2").profile_for_config_dir("").id == "std"


# ---------------------------------------------------------------------------- old files
def test_config_written_by_the_old_version_still_loads(tmp_path):
    """The keys and profile entries the previous version wrote: no dispatch / chrome / alias keys,
    drive_reports_pc_name instead of pc_name, Drive reports on with a fixed folder."""
    token, secret = "t" * 43, "h" * 43
    _write(tmp_path, {
        "api_token": token, "hook_secret": secret, "passcode_hash": None, "port": 8787,
        "profiles": [
            {"id": "default", "config_dir": str(config.home() / ".claude"), "account": "alex@example.com",
             "env_unset": True},
            {"id": "personal", "config_dir": str(config.home() / ".claude-personal"),
             "account": "alex@example.com", "env_unset": False},
            {"id": "team", "config_dir": str(config.home() / ".claude-team"), "account": "alex@team.example",
             "env_unset": False}],
        "desktop_sessions_dirs": [str(tmp_path / "desktop")],
        "drive_reports_enabled": True, "drive_reports_dir": str(tmp_path / "My Drive" / "Claude Hub"),
        "daily_report_time": "06:45", "drive_reports_pc_name": "my-pc",
        "dispatch_enabled": True, "dispatch_daily_token_budget": {"personal": None, "team": 5000000}})
    cfg = config.load(tmp_path)
    assert (cfg.api_token, cfg.hook_secret) == (token, secret)              # never regenerated
    assert [p.id for p in cfg.profiles] == ["default", "personal", "team"]
    for p in cfg.profiles:                                                  # the new keys take their defaults
        assert p.dispatch and not p.chrome and not p.remote_control and p.alias == ""
        assert p.rc_dir == config.home() / "claude-hub-rc" / p.id
    assert cfg.profile("default").env_unset and not cfg.profile("team").env_unset
    assert cfg.profile("team").account == "alex@team.example"
    assert cfg.drive_reports_enabled is True and cfg.drive_reports_dir == tmp_path / "My Drive" / "Claude Hub"
    assert cfg.daily_report_time == "06:45" and cfg.pc_name == "my-pc"      # the old key feeds pc_name
    assert cfg.desktop_dirs == [tmp_path / "desktop"]
    assert cfg.dispatch_daily_token_budget == {"team": 5000000}
    assert cfg.permission_mode == "auto" and _raw(tmp_path)["permission_mode"] == "auto"   # added on load
    assert _raw(tmp_path)["drive_reports_pc_name"] == "my-pc"               # its other keys are untouched
    # a newer pc_name wins over the old key
    assert config.update({"pc_name": "study-pc"}, tmp_path).pc_name == "study-pc"


def test_dispatch_settings(tmp_path):
    cfg = config.load(tmp_path)                       # first run: defaults written
    raw = _raw(tmp_path)
    assert cfg.dispatch_enabled is True and cfg.dispatch_daily_token_budget == {}
    raw.update(dispatch_enabled=False,
               dispatch_daily_token_budget={"personal": 5_000_000, "team": 0, "other": "junk", "x": -3, "y": True})
    _write(tmp_path, raw)
    cfg = config.load(tmp_path)
    assert cfg.dispatch_enabled is False and cfg.dispatch_daily_token_budget == {"personal": 5_000_000}
    raw["dispatch_daily_token_budget"] = "nonsense"
    _write(tmp_path, raw)
    assert config.load(tmp_path).dispatch_daily_token_budget == {}
    assert cfg.api_token not in repr(cfg)


@pytest.mark.parametrize("given, want", [("auto", "auto"), ("bypassPermissions", "bypassPermissions"),
                                          ("bypass", "bypassPermissions"), ("BypassPermissions", "bypassPermissions"),
                                          ("plan", "auto"), ("", "auto"), (None, "auto"), (7, "auto")])
def test_permission_mode_values(tmp_path, given, want):
    _write(tmp_path, {"permission_mode": given})
    cfg = config.load(tmp_path)
    assert cfg.permission_mode == want and cfg.bypass == (want == "bypassPermissions")
    assert _raw(tmp_path)["permission_mode"] == want       # an unusable value is repaired in the file


def test_guard_file_only_when_it_exists(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_HUB_GUARD_SETTINGS", raising=False)
    guard = tmp_path / "guard" / "duet-settings.json"
    cfg = config.update({"guard_settings": str(guard)}, tmp_path)
    assert cfg.guard_settings == guard and cfg.guard_file() is None
    guard.parent.mkdir()
    guard.write_text("{}", encoding="utf-8")
    assert cfg.guard_file() == guard
    other = tmp_path / "other.json"
    monkeypatch.setenv("CLAUDE_HUB_GUARD_SETTINGS", str(other))       # the variable overrides config.json
    assert cfg.guard_file() is None
    other.write_text("{}", encoding="utf-8")
    assert cfg.guard_file() == other


# ---------------------------------------------------------------------------- update / peek
def test_update_merges_and_keeps_everything_else(tmp_path):
    first = config.load(tmp_path)
    _write(tmp_path, dict(_raw(tmp_path), preset="careful", task_name="ClaudeHub"))
    profs = [config.Profile(id="team", config_dir=tmp_path / "t", account="alex@team.example", chrome=True),
             {"id": "side", "config_dir": str(tmp_path / "s"), "dispatch": False}]
    cfg = config.update({"profiles": profs, "permission_mode": "bypass", "port": 8799,
                         "drive_reports_dir": tmp_path / "drive", "drive_reports_enabled": True}, tmp_path)
    assert (cfg.api_token, cfg.hook_secret) == (first.api_token, first.hook_secret)
    assert [p.id for p in cfg.profiles] == ["team", "side"] and cfg.profile("team").chrome
    assert cfg.permission_mode == "bypassPermissions" and cfg.port == 8799
    assert cfg.drive_reports_dir == tmp_path / "drive" and cfg.drive_reports_enabled
    assert cfg.extra == {"preset": "careful", "task_name": "ClaudeHub"}      # keys of other modules stay
    raw = _raw(tmp_path)
    assert raw["profiles"][0]["rc_dir"] == str(config.home() / "claude-hub-rc" / "team")
    assert raw["permission_mode"] == "bypassPermissions" and raw["preset"] == "careful"
    again = config.load(tmp_path)
    assert [p.to_json() for p in again.profiles] == [p.to_json() for p in cfg.profiles]
    # null and remove
    cfg = config.update({"drive_reports_dir": None}, data_dir=tmp_path, remove=["profiles", "preset"])
    assert cfg.drive_reports_dir is None and [p.id for p in cfg.profiles] == ["default"]
    assert "preset" not in cfg.extra and "profiles" not in _raw(tmp_path)
    assert not list(tmp_path.glob(".config-*.tmp"))                         # no temp file left behind


@pytest.mark.parametrize("patch", [
    {"permission_mode": "plan"}, {"port": 0}, {"port": "8787"}, {"daily_report_time": "25:00"},
    {"profiles": "team"}, {"profiles": [{"id": "Team", "config_dir": "x"}]}, {"profiles": [{"id": "a"}]},
    {"profiles": [{"id": "a", "config_dir": "x"}, {"id": "a", "config_dir": "y"}]},
    {"dispatch_enabled": "yes"}, {"api_token": "short"}, {"x": object()}, {7: 1}, ["not", "a", "dict"]])
def test_update_refuses_bad_values_and_writes_nothing(tmp_path, patch):
    config.load(tmp_path)
    before = (tmp_path / "config.json").read_bytes()
    with pytest.raises(config.ConfigError):
        config.update(patch, tmp_path)
    assert (tmp_path / "config.json").read_bytes() == before


def test_update_creates_the_file_with_tokens(tmp_path):
    cfg = config.update({"permission_mode": "auto"}, tmp_path / "new")
    assert len(cfg.api_token) >= 40 and _raw(tmp_path / "new")["hook_secret"] == cfg.hook_secret


def test_peek_never_writes(tmp_path):
    d = tmp_path / "absent"
    cfg = config.peek(d)
    assert not d.exists() and cfg.api_token == "" and cfg.hook_secret == ""
    assert [p.id for p in cfg.profiles] == ["default"] and cfg.permission_mode == "auto" and cfg.port == 8787
    _write(d, {"profiles": [{"id": "team", "config_dir": str(tmp_path / "t")}], "port": 8801})
    before = (d / "config.json").read_bytes()
    cfg = config.peek(data_dir=d)
    assert [p.id for p in cfg.profiles] == ["team"] and cfg.port == 8801 and cfg.api_token == ""
    assert (d / "config.json").read_bytes() == before and sorted(os.listdir(d)) == ["config.json"]


@pytest.mark.parametrize("encoding", ["utf-16", "cp1252"])
def test_config_that_is_not_utf8_is_a_config_error(tmp_path, encoding):
    """Saved as "Unicode" (UTF-16) or ANSI in Notepad: a ConfigError that names the file and
    says what to do, from every way of reading it, and the file is never replaced."""
    data = json.dumps({"port": 8811, "pc_name": "café"}, ensure_ascii=False).encode(encoding)
    (tmp_path / "config.json").write_bytes(data)
    want = "%s is not valid UTF-8 JSON: save it as UTF-8" % (tmp_path / "config.json")
    for read in (config.load, config.peek, lambda d: config.update({"port": 8812}, d)):
        with pytest.raises(config.ConfigError) as e:
            read(tmp_path)
        assert str(e.value) == want
    assert (tmp_path / "config.json").read_bytes() == data


def test_damaged_or_bom_config(tmp_path):
    (tmp_path / "config.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(config.ConfigError):
        config.load(tmp_path)
    assert (tmp_path / "config.json").read_text(encoding="utf-8") == "{not json"   # never replaced
    d = tmp_path / "bom"
    d.mkdir()
    (d / "config.json").write_text(json.dumps({"port": 8811}), encoding="utf-8-sig")    # as Windows PowerShell writes
    assert config.load(d).port == 8811


def test_passcode(tmp_path):
    d = tmp_path / "hub"
    assert not config.check_passcode("x", d)
    config.set_passcode("correct horse", d)
    stored = config.load(d).passcode_hash
    assert stored.startswith("scrypt$") and "correct horse" not in stored
    assert config.check_passcode("correct horse", d)
    assert config.check_passcode("correct horse", data_dir_path=d) and config.check_passcode("correct horse", data_dir=d)
    assert not config.check_passcode("correct hors", d)
    assert not config.verify_passcode("x", "garbage")
    with pytest.raises(ValueError):
        config.set_passcode("", d)
    token = config.load(d).api_token
    config.set_passcode("another one", data_dir_path=d)                    # keeps every other key
    assert config.load(d).api_token == token and config.check_passcode("another one", d)


def test_claude_exe_override(tmp_path, monkeypatch):
    exe = tmp_path / "claude.exe"
    exe.write_bytes(b"")
    monkeypatch.setenv("CLAUDE_HUB_CLAUDE_EXE", str(exe))
    assert config.claude_exe() == [str(exe)]
    shim = tmp_path / "claude.cmd"
    shim.write_text("@echo off\n", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_HUB_CLAUDE_EXE", str(shim))
    assert config.claude_exe() == ["cmd.exe", "/d", "/c", "call", str(shim)]   # a batch shim goes through cmd


@pytest.mark.skipif(os.name != "nt", reason="cmd.exe")
@pytest.mark.parametrize("folder", ["plain", "my folder", "tools (x86)"])
def test_claude_cmd_shim_in_any_folder_gets_its_arguments(tmp_path, monkeypatch, folder):
    """A claude.cmd in a folder with a space (or brackets) is reached, also when another argument
    is quoted: cmd /c would otherwise drop the outer quotation marks and find no program."""
    import subprocess
    shim = tmp_path / folder / "claude.cmd"
    shim.parent.mkdir()
    shim.write_bytes(b'@echo off\r\n:next\r\nif "%~1"=="" exit /b 7\r\necho [%~1]\r\nshift\r\ngoto next\r\n')
    monkeypatch.setenv("CLAUDE_HUB_CLAUDE_EXE", str(shim))
    for args in (["auth", "status"], ["-n", "two words", "go on"],
                 ["mcp", "add", "-e", "PYTHONPATH=%s" % (tmp_path / "my folder"), "--", str(shim.parent / "python.exe")]):
        r = subprocess.run(config.claude_exe() + args, capture_output=True, text=True, timeout=60,
                           stdin=subprocess.DEVNULL)
        assert r.returncode == 7, r.stdout + r.stderr
        assert [ln[1:-1] for ln in r.stdout.splitlines()] == args


def test_no_machine_facts_in_the_module():
    """The module itself names no account, e-mail address or PC."""
    assert not hasattr(config, "DEFAULT_PROFILES") and not hasattr(config, "DEFAULT_PC_NAME")
    assert not hasattr(config, "DEFAULT_DRIVE_REPORTS_DIR")
    source = (ROOT / "hub" / "config.py").read_text(encoding="utf-8")
    assert set(re.findall(r"[\w.+-]+@[\w-]+\.[\w.]+", source)) <= {"alex@example.com"}


# ---------------------------------------------------------------------------- db
def test_open_db_limits_and_migrations(tmp_path):
    path = tmp_path / "x.duckdb"
    conn = db.open_db(path)
    assert db.schema_version(conn) == len(db.MIGRATIONS)
    assert conn.execute("SELECT current_setting('threads')").fetchone()[0] == db.THREADS
    limit = conn.execute("SELECT current_setting('memory_limit')").fetchone()[0]
    assert limit.replace(" ", "") in ("1GB", "1.0GiB", "953.6MiB", "1000.0MB", "1.0GB")
    tables = {r[0] for r in conn.execute(
        "SELECT table_name FROM information_schema.tables").fetchall()}
    assert {"transcripts", "sessions", "messages", "usage", "hook_events", "alerts",
            "endpoints", "roster", "desktop_sessions", "meta", "tasks", "claims", "jobs",
            "account_pauses"} <= tables
    db.meta_set(conn, "k", 1)
    assert db.meta_get(conn, "k") == "1"
    conn.close()
    conn = db.open_db(path)                    # reopen: migrations are not re-applied
    assert db.schema_version(conn) == len(db.MIGRATIONS)
    conn.close()
    ro = db.open_db(path, read_only=True)
    with pytest.raises(duckdb.Error):
        ro.execute("CREATE TABLE z(a INT)")
    ro.close()


def test_schema_versions_keep_their_numbers(tmp_path):
    """Migration 3 made a table for an integration that is gone. It stays (reserved, unused), so
    a database made by an older version and a new one end at the same version."""
    assert len(db.MIGRATIONS) == 6
    conn = db.open_db(tmp_path / "y.duckdb")
    assert conn.execute("SELECT count(*) FROM information_schema.tables WHERE table_name = 'engine_items'"
                        ).fetchone()[0] == 1
    assert [r[0] for r in conn.execute("SELECT version FROM schema_version ORDER BY 1").fetchall()] == [1, 2, 3, 4, 5, 6]
    conn.close()
    assert not (ROOT / "hub" / "engine.py").exists()


def test_key64_stable():
    assert db.key64("p", "u") == db.key64("p", "u")
    assert db.key64("p", "u") != db.key64("q", "u")
    assert 0 <= db.key64("a", "b") < 2 ** 64


# ---------------------------------------------------------------------------- packaging
def _requirements(name):
    lines = (ROOT / name).read_text(encoding="utf-8").splitlines()
    return [ln.strip() for ln in lines if ln.strip() and not ln.lstrip().startswith("#")]


def test_requirements_match_pyproject():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert _requirements("requirements.txt") == project["dependencies"]
    dev = _requirements("requirements-dev.txt")
    assert dev[0] == "-r requirements.txt" and dev[1:] == project["optional-dependencies"]["dev"]
    assert project["requires-python"] == ">=3.12"
    names = {ln.split("=")[0].split(">")[0].split("<")[0].split("[")[0] for ln in project["dependencies"]}
    assert names == {"duckdb", "fastapi", "uvicorn", "mcp", "httpx"}
