"""Hub configuration: the Claude profiles (accounts) on this PC, the data directory and
the hub's own secrets and options.

Nothing about one particular machine lives in this file. The home folder comes from
USERPROFILE, the data dir is <home>\\.claude-hub (CLAUDE_HUB_DATA_DIR overrides), the PC
name comes from the OS, the repository root from this package's own location, and every
account from config.json.

config.json (in the data dir; `load()` creates it on first run):

    key                          default
    api_token, hook_secret       random, generated on first run (the CLI/MCP bearer token and
                                 the X-Hub-Secret of the hook endpoint)
    passcode_hash                null (the web UI passcode, stored only as an scrypt hash)
    port                         8787
    profiles                     none listed -> one profile: id "default", <home>\\.claude,
                                 env_unset true (worked out on load, not written)
    permission_mode              "auto"; or "bypassPermissions" (for dispatched sessions)
    guard_settings               %ProgramFiles%\\ClaudeCode\\duet\\duet-settings.json (not written)
    drive_reports_enabled        false
    drive_reports_dir            null
    daily_report_time            "07:30" (local)
    pc_name                      the OS host name (not written)
    dispatch_enabled             true
    dispatch_daily_token_budget  {} ({"<profile id>": tokens}; missing or null = no budget)
    desktop_sessions_dirs        the Claude desktop app's session folders (not written)
    db_path                      <data dir>\\hub.duckdb (not written)

A profile is one Claude Code config dir, which is one Claude account:

    {"id": "team", "config_dir": "%USERPROFILE%\\\\.claude-team", "account": "alex@example.com",
     "env_unset": false, "dispatch": true, "chrome": false, "remote_control": false,
     "rc_dir": null, "alias": ""}

Only `id` and `config_dir` are required; unknown keys are ignored, so a file written by an
older version keeps loading. Paths may use %VAR% and ~. Top-level keys this module does not
know stay in the file untouched and are available as `Config.extra`.

Secrets are never printed: `Config.__repr__` masks them.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import logging
import os
import platform
import re
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("hub.config")

CONFIG_NAME = "config.json"
LOCK_NAME = ".config.lock"
DB_NAME = "hub.duckdb"
DEFAULT_PORT = 8787
DEFAULT_PROFILE_ID = "default"
DEFAULT_DAILY_REPORT_TIME = "07:30"            # local time
BYPASS = "bypassPermissions"
PERMISSION_MODES = ("auto", BYPASS)
DEFAULT_PERMISSION_MODE = "auto"
PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
_HHMM = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$")
# Package family name of the Claude desktop app (the same on every PC).
_DESKTOP_PACKAGE = "Claude_pzs8sxrjxfjjc"

SCRYPT_N, SCRYPT_R, SCRYPT_P, SCRYPT_LEN = 2 ** 14, 8, 1, 32
_lock = threading.RLock()
_warned: set[str] = set()


class ConfigError(ValueError):
    """config.json can't be read, or a value given to `update` is not valid."""


# --------------------------------------------------------------------------------------
# machine facts, asked from the OS when they are needed
# --------------------------------------------------------------------------------------
def home() -> Path:
    """The user's home folder (USERPROFILE). Read on every call, so a test's fake home works."""
    return Path(os.environ.get("USERPROFILE") or Path.home())


def data_dir() -> Path:
    """The hub's data dir: CLAUDE_HUB_DATA_DIR, else <home>\\.claude-hub."""
    return Path(os.environ.get("CLAUDE_HUB_DATA_DIR") or (home() / ".claude-hub"))


_LONG_PREFIX = "\\\\?\\"


def long_path(path, always: bool = False) -> str:
    """`path` in a form Windows opens past MAX_PATH (260 characters) even where long paths are
    not enabled: the extended-length form (\\\\?\\C:\\...) of a long local path (of any local
    path with always=True: a folder whose files may be long). Short paths, UNC paths and other
    systems: unchanged. Claude Code names a transcript's folder after the session's folder (up
    to 200 characters), so a session in a deep folder has a transcript path past that limit."""
    s = str(path)
    if os.name != "nt" or s.startswith("\\\\") or (len(s) < 240 and not always):
        return s
    return _LONG_PREFIX + os.path.abspath(s)


def plain_path(path) -> str:
    """`path` without the prefix long_path() adds (for keys and display)."""
    s = str(path)
    return s[len(_LONG_PREFIX):] if s.startswith(_LONG_PREFIX) else s


HOME = home()                    # as they were when this module was imported; prefer the functions
DATA_DIR = data_dir()
REPO_ROOT = Path(__file__).resolve().parent.parent


def _appdata() -> Path:
    return Path(os.environ.get("APPDATA") or (home() / "AppData" / "Roaming"))


def _localappdata() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or (home() / "AppData" / "Local"))


def default_pc_name() -> str:
    """This PC's name as the OS reports it."""
    return (platform.node() or os.environ.get("COMPUTERNAME") or "").strip() or "this-pc"


def default_guard_settings() -> Path:
    """Where ops/duet-guard installs its settings file (an admin-only folder)."""
    root = os.environ.get("ProgramW6432") or os.environ.get("ProgramFiles") or r"C:\Program Files"
    return Path(root) / "ClaudeCode" / "duet" / "duet-settings.json"


def default_desktop_dirs() -> list[Path]:
    """Read-only metadata of the Claude desktop app's Code tab (titles, post-turn summaries).
    The app is an MSIX package: outside the package its Roaming folder lives under LocalCache;
    a process started from inside the app sees the redirected AppData path."""
    return [_localappdata() / "Packages" / _DESKTOP_PACKAGE / "LocalCache" / "Roaming" / "Claude"
            / "claude-code-sessions",
            _appdata() / "Claude" / "claude-code-sessions"]


def default_rc_dir(profile_id: str) -> Path:
    """The folder a profile's Remote Control server runs in unless config.json names another."""
    return home() / "claude-hub-rc" / str(profile_id)


def _path(value) -> Path:
    """A path from config.json: %VAR% and ~ are expanded."""
    return Path(os.path.expandvars(os.path.expanduser(str(value).strip().strip('"'))))


def _bool(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "yes", "on", "1"):
            return True
        if low in ("false", "no", "off", "0"):
            return False
    return default


def valid_profile_id(value) -> bool:
    return isinstance(value, str) and bool(PROFILE_ID_RE.match(value))


def normalize_permission_mode(value) -> str | None:
    """"auto" or "bypassPermissions" ("bypass" and any letter case are accepted); None for
    anything else."""
    low = str(value or "").strip().lower()
    if low == "auto":
        return "auto"
    if low in ("bypasspermissions", "bypass"):
        return BYPASS
    return None


# --------------------------------------------------------------------------------------
# profiles
# --------------------------------------------------------------------------------------
@dataclass
class Profile:
    id: str                         # short name: [a-z0-9][a-z0-9_-]{0,23}
    config_dir: Path
    account: str = ""               # display label (usually the e-mail); may be ""
    env_unset: bool = False         # True: run claude with CLAUDE_CONFIG_DIR unset (the standard ~/.claude)
    dispatch: bool = True           # the hub may start / resume sessions under this profile
    chrome: bool = False            # start its dispatched and Remote Control sessions with --chrome
    remote_control: bool = False    # ops/start-rc.ps1 runs a Remote Control server for it (for Duet)
    rc_dir: Path | None = None      # that server's folder; None becomes <home>\claude-hub-rc\<id>
    alias: str = ""                 # the command the owner types for this account, used only in hints

    def __post_init__(self) -> None:
        self.id = str(self.id)
        self.config_dir = Path(self.config_dir)
        self.account = str(self.account or "")
        self.alias = str(self.alias or "")
        self.rc_dir = Path(self.rc_dir) if self.rc_dir else default_rc_dir(self.id)

    def env(self, base: dict | None = None) -> dict:
        """A clean environment for a `claude` subprocess of this profile: every inherited
        CLAUDE*/ANTHROPIC_* variable that is not part of the user's persistent environment
        is removed (a hub started from inside a session would otherwise pass on that
        session's identity, messaging token or desktop proxy), then CLAUDE_CONFIG_DIR is
        set for a named config dir and left unset for the standard one (env_unset)."""
        env = clean_env(base)
        for key in list(env):
            if key.upper() == "CLAUDE_CONFIG_DIR":
                del env[key]
        if not self.env_unset:
            env["CLAUDE_CONFIG_DIR"] = str(self.config_dir)
        return env

    @property
    def projects_dir(self) -> Path:
        return self.config_dir / "projects"

    @property
    def sessions_dir(self) -> Path:
        return self.config_dir / "sessions"

    @property
    def claude_json(self) -> Path:
        """Claude Code's own state file for this account (folder trust is recorded there):
        inside a named config dir, but next to the standard one (<home>\\.claude.json)."""
        return (home() / ".claude.json") if self.env_unset else (self.config_dir / ".claude.json")

    def to_json(self) -> dict:
        """This profile as a config.json entry."""
        return {"id": self.id, "config_dir": str(self.config_dir), "account": self.account,
                "env_unset": self.env_unset, "dispatch": self.dispatch, "chrome": self.chrome,
                "remote_control": self.remote_control, "rc_dir": str(self.rc_dir), "alias": self.alias}


def default_profile() -> Profile:
    """The one profile of a PC whose config.json lists none: the standard Claude Code folder."""
    return Profile(id=DEFAULT_PROFILE_ID, config_dir=home() / ".claude", env_unset=True)


def profile_from_json(entry) -> Profile:
    """A config.json profile entry -> Profile. Only id and config_dir are required; unknown
    keys are ignored and missing ones take the defaults. ConfigError when it can't be one."""
    if not isinstance(entry, dict):
        raise ConfigError("a profile must be an object with id and config_dir")
    pid = entry.get("id")
    if not valid_profile_id(pid):
        raise ConfigError("bad profile id %r: use lower-case letters, digits, - or _ (at most 24 "
                          "characters, starting with a letter or digit)" % (pid,))
    cdir = entry.get("config_dir")
    if not isinstance(cdir, str) or not cdir.strip():
        raise ConfigError("profile %r has no config_dir" % pid)
    rc = entry.get("rc_dir")
    return Profile(id=pid, config_dir=_path(cdir),
                   account=str(entry.get("account") or "").strip(),
                   env_unset=_bool(entry.get("env_unset"), False),
                   dispatch=_bool(entry.get("dispatch"), True),
                   chrome=_bool(entry.get("chrome"), False),
                   remote_control=_bool(entry.get("remote_control"), False),
                   rc_dir=_path(rc) if isinstance(rc, str) and rc.strip() else None,
                   alias=" ".join(str(entry.get("alias") or "").split())[:60])


def _profiles(raw_list, problems: list[str]) -> list[Profile]:
    out: list[Profile] = []
    seen: set[str] = set()
    for entry in raw_list if isinstance(raw_list, list) else []:
        try:
            p = profile_from_json(entry)
        except ConfigError as e:
            problems.append("profile skipped: %s" % e)
            continue
        if p.id in seen:
            problems.append("profile skipped: the id %r is listed twice" % p.id)
            continue
        seen.add(p.id)
        out.append(p)
    return out


# --------------------------------------------------------------------------------------
# the config
# --------------------------------------------------------------------------------------
@dataclass
class Config:
    profiles: list[Profile]
    data_dir: Path
    db_path: Path
    port: int = DEFAULT_PORT
    api_token: str = ""
    hook_secret: str = ""
    passcode_hash: str | None = None
    desktop_dirs: list[Path] = field(default_factory=list)
    path: Path | None = None
    # Drive reports (hub/drive_reports.py): plain-text status files written into a folder that
    # Google Drive for desktop syncs. Off until setup finds (or the user names) that folder.
    drive_reports_enabled: bool = False
    drive_reports_dir: Path | None = None
    daily_report_time: str = DEFAULT_DAILY_REPORT_TIME
    pc_name: str = field(default_factory=default_pc_name)
    # The dispatcher (hub/jobs.py): the queue runner on/off, and optional per-account daily
    # token budgets ({"<profile id>": 5000000}; missing or null = no budget, the default).
    dispatch_enabled: bool = True
    dispatch_daily_token_budget: dict = field(default_factory=dict)
    # Dispatched sessions (hub/dispatch.py): "auto", or "bypassPermissions" (then always with
    # `--settings <guard_settings>`; while that file is not there they run in auto mode instead).
    permission_mode: str = DEFAULT_PERMISSION_MODE
    guard_settings: Path = field(default_factory=default_guard_settings)
    repo_root: Path = REPO_ROOT
    extra: dict = field(default_factory=dict)           # config.json keys this module does not use
    problems: list[str] = field(default_factory=list)   # profile entries that were skipped, and why

    def __repr__(self) -> str:      # never show the secrets
        return ("Config(profiles=%r, data_dir=%r, db_path=%r, port=%r, permission_mode=%r, "
                "api_token='***', hook_secret='***', passcode_hash=%s)" % (
                    [p.id for p in self.profiles], str(self.data_dir), str(self.db_path),
                    self.port, self.permission_mode, "set" if self.passcode_hash else None))

    __str__ = __repr__

    def profile(self, profile_id: str) -> Profile | None:
        for p in self.profiles:
            if p.id == profile_id:
                return p
        return None

    def profile_for_config_dir(self, value: str | None) -> Profile | None:
        """The profile whose CLAUDE_CONFIG_DIR is `value` (the X-Hub-Profile header). Empty or
        missing means the profile of the standard folder (the variable is unset there)."""
        if value is None or not str(value).strip():
            for p in self.profiles:
                if p.env_unset:
                    return p
            standard = _norm(str(home() / ".claude"))
            for p in self.profiles:
                if _norm(str(p.config_dir)) == standard:
                    return p
            return self.profiles[0] if self.profiles else None
        want = _norm(value)
        for p in self.profiles:
            if _norm(str(p.config_dir)) == want:
                return p
        return None

    def dispatch_profiles(self) -> list[Profile]:
        """The profiles the hub may start and resume sessions under (dispatch=true)."""
        return [p for p in self.profiles if p.dispatch]

    def remote_control_profiles(self) -> list[Profile]:
        """The profiles that get a Remote Control server (remote_control=true)."""
        return [p for p in self.profiles if p.remote_control]

    def profile_ids(self, dispatch_only: bool = False) -> list[str]:
        return [p.id for p in (self.dispatch_profiles() if dispatch_only else self.profiles)]

    def profiles_help(self, dispatch_only: bool = False) -> str:
        """The profile ids as text for messages and tool descriptions: "default, team"."""
        return ", ".join(self.profile_ids(dispatch_only)) or "none"

    @property
    def bypass(self) -> bool:
        """Dispatched sessions run in bypass mode (permission_mode "bypassPermissions")."""
        return self.permission_mode == BYPASS

    def guard_file(self) -> Path | None:
        """The Duet guard's settings file when it is installed, else None
        (CLAUDE_HUB_GUARD_SETTINGS overrides the configured path)."""
        p = os.environ.get("CLAUDE_HUB_GUARD_SETTINGS") or self.guard_settings
        return Path(p) if p and os.path.isfile(str(p)) else None


_STRIP_PREFIXES = ("CLAUDE", "ANTHROPIC_")
# Set by a parent Claude Code session or the desktop app for its own children (MCP start-up
# tuning); a session the hub starts should behave like one started from a terminal.
_STRIP_NAMES = ("MCP_CONNECTION_NONBLOCKING", "MCP_SERVER_CONNECTION_BATCH_SIZE")


def _persistent_env_names() -> set[str]:
    """Names of variables in the user's and the machine's persistent environment."""
    names: set[str] = set()
    try:
        import winreg
    except ImportError:
        return names
    for root, sub in ((winreg.HKEY_CURRENT_USER, r"Environment"),
                      (winreg.HKEY_LOCAL_MACHINE,
                       r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment")):
        try:
            with winreg.OpenKey(root, sub) as key:
                i = 0
                while True:
                    try:
                        name = winreg.EnumValue(key, i)[0]
                    except OSError:
                        break
                    names.add(name.upper())
                    i += 1
        except OSError:
            continue
    return names


def clean_env(base: dict | None = None) -> dict:
    """os.environ (or `base`) without inherited CLAUDE*/ANTHROPIC_* variables (and the MCP
    start-up tuning a parent session passes down), keeping those the user set persistently."""
    env = dict(os.environ if base is None else base)
    keep = _persistent_env_names()
    for key in list(env):
        up = key.upper()
        if (up.startswith(_STRIP_PREFIXES) or up in _STRIP_NAMES) and up not in keep:
            del env[key]
    return env


def claude_exe() -> list[str]:
    """The command that runs the Claude Code CLI, as an argv prefix. Prefers the native
    claude.exe (no console shim); CLAUDE_HUB_CLAUDE_EXE overrides."""
    import shutil
    override = os.environ.get("CLAUDE_HUB_CLAUDE_EXE")
    if override and Path(override).is_file():
        return _argv(override)
    for cand in (_appdata() / "npm" / "node_modules" / "@anthropic-ai" / "claude-code" / "bin"
                 / "claude.exe", home() / ".local" / "bin" / "claude.exe"):
        if cand.is_file():
            return [str(cand)]
    found = shutil.which("claude.exe") or shutil.which("claude")
    return _argv(found) if found else ["claude"]


def _argv(exe: str) -> list[str]:
    """A batch shim (claude.cmd from npm) has to go through cmd.exe. Through `call`, so that the
    command line does not start with a quotation mark: for a shim in a folder with a space
    (quoted), cmd /c would otherwise take the first and the last quotation mark of the whole
    line away as soon as another argument is quoted too, and find no program."""
    if exe.lower().endswith((".cmd", ".bat")):
        return ["cmd.exe", "/d", "/c", "call", exe]
    return [exe]


def _norm(path: str) -> str:
    path = os.path.expandvars(os.path.expanduser(str(path).strip().strip('"')))
    return os.path.normcase(os.path.normpath(path)).rstrip("\\/")


# --------------------------------------------------------------------------------------
# config.json
# --------------------------------------------------------------------------------------
def _write_json(path: Path, data: dict) -> None:
    """Write atomically: a temp file in the same folder, then replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_raw(path: Path) -> dict:
    """config.json as a dict ({} when there is none). A byte-order mark is accepted (Windows
    PowerShell writes one). A file that is not a JSON object, or not UTF-8 (Notepad's "Unicode"
    is UTF-16), is a ConfigError: a damaged file is never silently replaced by a fresh one with
    new tokens."""
    try:
        with open(path, encoding="utf-8-sig") as fh:
            text = fh.read()
    except FileNotFoundError:
        return {}
    except UnicodeDecodeError:
        raise ConfigError("%s is not valid UTF-8 JSON: save it as UTF-8" % path) from None
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError as e:
        raise ConfigError("%s is not valid JSON (%s): fix it or move it away" % (path, e)) from None
    if not isinstance(data, dict):
        raise ConfigError("%s must hold a JSON object" % path)
    return data


@contextlib.contextmanager
def _file_lock(root: Path, timeout: float = 10.0):
    """One writer of config.json at a time across processes (the hub, the CLI, setup). Best
    effort: after `timeout` seconds the write goes ahead without the lock."""
    fh = None
    try:
        import msvcrt
        root.mkdir(parents=True, exist_ok=True)
        fh = open(root / LOCK_NAME, "a+b")
        deadline = time.monotonic() + timeout
        while True:
            try:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    fh.close()
                    fh = None
                    break
                time.sleep(0.05)
    except (ImportError, OSError):
        if fh is not None:
            fh.close()
        fh = None
    try:
        yield
    finally:
        if fh is not None:
            try:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            fh.close()


def _fill_defaults(raw: dict) -> bool:
    """Add the keys every config.json carries (the secrets and the plain options) and repair
    unusable values. What comes from this PC (profiles, PC name, folders) is worked out on
    every load instead of being written. True when something was added or changed."""
    changed = False
    for key in ("api_token", "hook_secret"):
        if not isinstance(raw.get(key), str) or not raw[key]:
            raw[key] = secrets.token_urlsafe(32)
            changed = True
    if "passcode_hash" not in raw:
        raw["passcode_hash"] = None
        changed = True
    if not isinstance(raw.get("port"), int) or isinstance(raw.get("port"), bool):
        raw["port"] = DEFAULT_PORT
        changed = True
    mode = normalize_permission_mode(raw.get("permission_mode")) or DEFAULT_PERMISSION_MODE
    if raw.get("permission_mode") != mode:
        raw["permission_mode"] = mode
        changed = True
    if not isinstance(raw.get("drive_reports_enabled"), bool):
        raw["drive_reports_enabled"] = False
        changed = True
    drive = raw.get("drive_reports_dir", "")
    if not (drive is None or (isinstance(drive, str) and drive.strip())):
        raw["drive_reports_dir"] = None
        changed = True
    if not isinstance(raw.get("daily_report_time"), str) \
            or not _HHMM.match(raw["daily_report_time"].strip()):
        raw["daily_report_time"] = DEFAULT_DAILY_REPORT_TIME
        changed = True
    if not isinstance(raw.get("dispatch_enabled"), bool):
        raw["dispatch_enabled"] = True
        changed = True
    if not isinstance(raw.get("dispatch_daily_token_budget"), dict):
        raw["dispatch_daily_token_budget"] = {}
        changed = True
    return changed


_KNOWN_KEYS = frozenset((
    "api_token", "hook_secret", "passcode_hash", "port", "profiles", "permission_mode", "guard_settings",
    "drive_reports_enabled", "drive_reports_dir", "daily_report_time", "pc_name", "drive_reports_pc_name",
    "dispatch_enabled", "dispatch_daily_token_budget", "desktop_sessions_dirs", "db_path"))


def _text(raw: dict, key: str) -> str | None:
    v = raw.get(key)
    return v.strip() if isinstance(v, str) and v.strip() else None


def _build(raw: dict, root: Path, path: Path) -> Config:
    problems: list[str] = []
    profiles = _profiles(raw.get("profiles"), problems)
    if not profiles:
        if raw.get("profiles"):
            problems.append("config.json lists no usable profile: using the standard Claude Code folder")
        profiles = [default_profile()]
    for msg in problems:
        if msg not in _warned:
            _warned.add(msg)
            log.warning("config: %s", msg)
    desktop = raw.get("desktop_sessions_dirs")
    desktop_dirs = ([_path(d) for d in desktop if isinstance(d, str) and d.strip()]
                    if isinstance(desktop, list) else default_desktop_dirs())
    drive_dir = _text(raw, "drive_reports_dir")
    guard = _text(raw, "guard_settings")
    db_path = _text(raw, "db_path")
    return Config(
        profiles=profiles, data_dir=root, db_path=_path(db_path) if db_path else root / DB_NAME,
        port=raw["port"], api_token=raw["api_token"], hook_secret=raw["hook_secret"],
        passcode_hash=raw.get("passcode_hash"), desktop_dirs=desktop_dirs, path=path,
        drive_reports_enabled=raw["drive_reports_enabled"],
        drive_reports_dir=_path(drive_dir) if drive_dir else None,
        daily_report_time=raw["daily_report_time"].strip(),
        # drive_reports_pc_name: the key an older version wrote
        pc_name=_text(raw, "pc_name") or _text(raw, "drive_reports_pc_name") or default_pc_name(),
        dispatch_enabled=raw["dispatch_enabled"],
        dispatch_daily_token_budget=_budgets(raw["dispatch_daily_token_budget"]),
        permission_mode=raw["permission_mode"],
        guard_settings=_path(guard) if guard else default_guard_settings(),
        repo_root=REPO_ROOT,
        extra={k: v for k, v in raw.items() if k not in _KNOWN_KEYS},
        problems=problems)


def _root(first, second=None) -> Path:
    chosen = first if first else second
    return Path(chosen) if chosen else data_dir()


def load(data_dir_path: str | os.PathLike | None = None, *,
         data_dir: str | os.PathLike | None = None) -> Config:
    """Read config.json from the data dir, creating the dir and the file (with random api_token
    and hook_secret) on first run. Missing option keys are filled in and saved. A file that
    lists no profiles gives one: "default", the standard Claude Code folder.

    `data_dir_path` and `data_dir` are the same argument under two names (default: the hub's
    data dir, `config.data_dir()`)."""
    root = _root(data_dir_path, data_dir)
    path = root / CONFIG_NAME
    with _lock:
        root.mkdir(parents=True, exist_ok=True)
        raw = _read_raw(path)
        if _fill_defaults(dict(raw)):
            with _file_lock(root):
                raw = _read_raw(path)       # again under the lock: another process may have written
                if _fill_defaults(raw):
                    _write_json(path, raw)
    return _build(raw, root, path)


def peek(data_dir: str | os.PathLike | None = None, *,
         data_dir_path: str | os.PathLike | None = None) -> Config:
    """What `load` would return, read-only: never creates the data dir or config.json and
    never writes. Without a file (or without tokens in it) api_token and hook_secret are ""
    (only `load` and `update` generate them). For status, doctor and dry runs."""
    root = _root(data_dir, data_dir_path)
    path = root / CONFIG_NAME
    raw = _read_raw(path)
    had = [k for k in ("api_token", "hook_secret") if isinstance(raw.get(k), str) and raw[k]]
    _fill_defaults(raw)
    for key in ("api_token", "hook_secret"):
        if key not in had:
            raw[key] = ""
    return _build(raw, root, path)


def _jsonable(value):
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Profile):
        return value.to_json()
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


def _check_patch(patch) -> dict:
    """The patch with Paths and Profiles turned into JSON values. ConfigError for a value that
    `load` would not take as given."""
    if not isinstance(patch, dict) or not all(isinstance(k, str) and k for k in patch):
        raise ConfigError("the patch must be a dict of config.json keys")
    out = _jsonable(patch)
    if "profiles" in out:
        if not isinstance(out["profiles"], list):
            raise ConfigError("profiles must be a list")
        seen: set[str] = set()
        for entry in out["profiles"]:
            p = profile_from_json(entry)
            if p.id in seen:
                raise ConfigError("the profile id %r is listed twice" % p.id)
            seen.add(p.id)
    if "permission_mode" in out:
        mode = normalize_permission_mode(out["permission_mode"])
        if mode is None:
            raise ConfigError("permission_mode must be one of: %s" % ", ".join(PERMISSION_MODES))
        out["permission_mode"] = mode
    if "port" in out and (not isinstance(out["port"], int) or isinstance(out["port"], bool)
                          or not 1 <= out["port"] <= 65535):
        raise ConfigError("port must be a number from 1 to 65535")
    if "daily_report_time" in out and not (isinstance(out["daily_report_time"], str)
                                           and _HHMM.match(out["daily_report_time"].strip())):
        raise ConfigError("daily_report_time must look like 07:30")
    for key in ("drive_reports_enabled", "dispatch_enabled"):
        if key in out and not isinstance(out[key], bool):
            raise ConfigError("%s must be true or false" % key)
    if "dispatch_daily_token_budget" in out and not isinstance(out["dispatch_daily_token_budget"], dict):
        raise ConfigError("dispatch_daily_token_budget must be an object: {profile id: tokens}")
    for key in ("api_token", "hook_secret"):
        if key in out and (not isinstance(out[key], str) or len(out[key]) < 16):
            raise ConfigError("%s must be a string of at least 16 characters" % key)
    try:
        json.dumps(out)
    except (TypeError, ValueError) as e:
        raise ConfigError("the patch can't be written as JSON: %s" % e) from None
    return out


def update(patch: dict, data_dir: str | os.PathLike | None = None, *, remove=(),
           data_dir_path: str | os.PathLike | None = None) -> Config:
    """Merge `patch` into config.json and return the config as it then loads.

    Top-level keys are replaced whole (give the full `profiles` list; Profile objects and Paths
    are accepted). None is written as null. Keys named in `remove` are deleted, which puts them
    back to their default. The file is rewritten atomically (temp file, then replace) under a
    lock, so every other key stays, including ones this module does not know, and a running
    hub never reads a half-written file. ConfigError (a ValueError) for a value that is not
    valid; nothing is written then."""
    clean = _check_patch(patch)
    gone = [remove] if isinstance(remove, str) else [str(k) for k in remove or ()]
    root = _root(data_dir, data_dir_path)
    path = root / CONFIG_NAME
    with _lock:
        root.mkdir(parents=True, exist_ok=True)
        with _file_lock(root):
            raw = _read_raw(path)
            raw.update(clean)
            for key in gone:
                raw.pop(key, None)
            _fill_defaults(raw)
            _write_json(path, raw)
    return _build(raw, root, path)


def _budgets(raw: dict) -> dict:
    """{profile: positive int tokens}; null, 0, negative or junk means no budget."""
    out = {}
    for k, v in (raw or {}).items():
        try:
            n = int(v) if v is not None and not isinstance(v, bool) else 0
        except (TypeError, ValueError):
            n = 0
        if n > 0:
            out[str(k)] = n
    return out


# --------------------------------------------------------------------------------------
# the web UI passcode
# --------------------------------------------------------------------------------------
def _hash(pw: str, salt: bytes, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=SCRYPT_LEN):
    return hashlib.scrypt(pw.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=dklen,
                          maxmem=64 * 1024 * 1024)


def hash_passcode(pw: str) -> str:
    salt = secrets.token_bytes(16)
    digest = _hash(pw, salt)
    b64 = lambda b: base64.b64encode(b).decode("ascii")  # noqa: E731
    return "scrypt$%d$%d$%d$%s$%s" % (SCRYPT_N, SCRYPT_R, SCRYPT_P, b64(salt), b64(digest))


def verify_passcode(pw: str, stored: str | None) -> bool:
    if not stored or not isinstance(pw, str):
        return False
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        want = base64.b64decode(digest)
        got = _hash(pw, base64.b64decode(salt), int(n), int(r), int(p), len(want))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, want)


def set_passcode(pw: str, data_dir_path: str | os.PathLike | None = None, *,
                 data_dir: str | os.PathLike | None = None) -> None:
    if not isinstance(pw, str) or not pw:
        raise ValueError("passcode must be a non-empty string")
    update({"passcode_hash": hash_passcode(pw)}, _root(data_dir_path, data_dir))


def check_passcode(pw: str, data_dir_path: str | os.PathLike | None = None, *,
                   data_dir: str | os.PathLike | None = None) -> bool:
    """Constant-time check against the stored scrypt hash; False when none is set."""
    return verify_passcode(pw, load(_root(data_dir_path, data_dir)).passcode_hash)
