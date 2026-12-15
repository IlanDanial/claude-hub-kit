"""Set up Claude Hub on this PC, and take it off again.

    python -m hub.setup detect                     Claude config folders here, and who is signed in
    python -m hub.setup plan  [--preset full ...]  list every change setup would make (changes nothing)
    python -m hub.setup init  [--preset full ...]  write config.json: profiles, preset, options
    python -m hub.setup hooks install|uninstall    the hub's hooks in each profile's settings.json
    python -m hub.setup mcp install|uninstall      the hub's MCP server, user scope, every profile
    python -m hub.setup tasks install|uninstall    the scheduled tasks that start the hub at logon
    python -m hub.setup briefing [--remove]        CLAUDE.md in each Remote Control folder (for Duet)
    python -m hub.setup export                     config values for the PowerShell scripts (JSON)
    python -m hub.setup status                     what is installed right now
    python -m hub.setup doctor                     check what the hub needs, say what is missing
    python -m hub.setup next-steps                 what is left for you to do by hand

Every command that changes the machine takes --dry-run and then only prints what it would do.
--home and --data-dir point any command at another home folder and data dir, for a trial run
that leaves the real ones alone. setup.ps1 and uninstall.ps1 at the repository root run these
commands in the right order.

Two choices are made once, at `init`:

    --preset careful   (default) sessions the hub starts, and Remote Control sessions, run in auto
                       mode. Setup adds the hub's hooks, its MCP server and one scheduled task.
                       Nothing else in the Claude settings changes.
    --preset full      those sessions run without permission prompts (bypassPermissions) under the
                       Duet guard, which is installed with administrator rights, and
                       "crossSessionInbound": "accept" is set in the profiles' settings.json so
                       the hub can message such sessions.
    --duet IDS         connect Claude Duet (off by default, works with either preset): each named
                       profile gets a Remote Control server, a folder for it with a briefing
                       (CLAUDE.md), and the Remote Control scheduled task is installed.

What setup changes is recorded in <data dir>\\setup-state.json (paths and checksums only), so
`uninstall` can put every settings.json back exactly as it was.

Rules this module keeps: it never opens a credential file (login state and the account label
come from `claude auth status`, run with the profile's environment), it never prints a secret,
it never answers one of Claude Code's own prompts for the user (folder trust, the warning about
running without permission prompts: `next-steps` prints the command to run instead), and it
imports only hub.config and the standard library, so it runs before the hub's dependencies
are installed.
"""
from __future__ import annotations

import argparse
import copy
import difflib
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from hub import config as hubconfig

REPO_ROOT = hubconfig.REPO_ROOT
MCP_NAME = "claude-hub"
PRESETS = ("careful", "full")
BYPASS = hubconfig.BYPASS
# The Claude Code events the hub listens to (one async command hook each).
EVENTS = ["SessionStart", "SessionEnd", "Notification", "Stop", "StopFailure", "UserPromptSubmit"]
HOOK_TIMEOUT_S = 3
HOOK_MARK = "--hub-hook"          # a word in every hook command setup writes: how it finds its own
STATE_NAME = "setup-state.json"
BRIEFING_NAME = "CLAUDE.md"
BRIEFING_MARK = "hub-briefing-sha256:"
# config.json keys only setup and the ops scripts read (hub.config keeps them in Config.extra).
TASK_KEYS = {"hub": ("task_name", "ClaudeHub"), "rc": ("rc_task_name", "ClaudeHubRC"),
             "connector": ("connector_task_name", "ClaudeHubConnector")}
DEFAULT_RC_CAPACITY = 32
PY_MIN = (3, 12)                  # older: not supported
PY_TESTED_MAX = (3, 14)           # newer: said so, then it goes on
CLAUDE_MIN = (2, 1, 295)          # the guard's settings file uses hook options from this version on
# settings.json keys the "full" preset sets for profiles whose sessions run in bypass mode.
BYPASS_KEYS = {"crossSessionInbound": "accept"}
KEY_WHY = {
    "crossSessionInbound": "lets the hub deliver its messages to this account's sessions when they "
                           "run without permission prompts",
}
# Claude Code writes this key itself when the user accepts its warning about bypass mode. Setup
# only looks at it (background sessions can't start in bypass without it) and never sets it.
ACCEPT_KEY = "skipDangerousModePermissionPrompt"
_MISSING = object()


class SetupError(Exception):
    """Something setup can't do. The message is written for the user."""


# ---------------------------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------------------------
def say(text: str = "") -> None:
    print(text)


class Ran(NamedTuple):
    rc: int
    out: str
    err: str


def _run(argv, env=None, timeout: float = 60, cwd=None) -> Ran:
    """Run a program and capture its output. rc 127: not found, 124: no answer in time.
    Every call to claude, PowerShell, schtasks or tailscale goes through here (tests replace it)."""
    try:
        p = subprocess.run([str(a) for a in argv], env=env, cwd=str(cwd) if cwd else None,
                           capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except FileNotFoundError:
        return Ran(127, "", "not found: %s" % argv[0])
    except subprocess.TimeoutExpired:
        return Ran(124, "", "no answer after %d s" % timeout)
    except OSError as e:
        return Ran(126, "", str(e))
    return Ran(p.returncode, (p.stdout or b"").decode("utf-8", "replace"),
               (p.stderr or b"").decode("utf-8", "replace"))


def _norm(p) -> str:
    return os.path.normcase(os.path.normpath(str(p))).rstrip("\\/")


def _same_path(a, b) -> bool:
    return _norm(a) == _norm(b)


def _fwd(p) -> str:
    return str(p).replace("\\", "/")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def _cmdline(argv) -> str:
    return subprocess.list2cmdline([str(a) for a in argv])


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _backup(path: Path, stamp: str) -> Path:
    """Copy `path` to <name>.bak-hub-<stamp> next to it (never over an existing backup)."""
    b = path.with_name("%s.bak-hub-%s" % (path.name, stamp))
    n = 1
    while b.exists():
        b = path.with_name("%s.bak-hub-%s-%d" % (path.name, stamp, n))
        n += 1
    b.write_bytes(path.read_bytes())
    return b


def _powershell() -> Path:
    return (Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / "WindowsPowerShell"
            / "v1.0" / "powershell.exe")


def _version(text: str) -> tuple:
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text or "")
    return tuple(int(x or 0) for x in m.groups()) if m else ()


def _shell_profile() -> str | None:
    """The Profile known folder (FOLDERID_Profile) as the Windows shell reports it."""
    import ctypes
    import uuid
    from ctypes import wintypes
    fid = (ctypes.c_ubyte * 16).from_buffer_copy(uuid.UUID("5E6C858F-0E22-4760-9AFE-EA3317B67173").bytes_le)
    shell32, ole32 = ctypes.WinDLL("shell32"), ctypes.WinDLL("ole32")
    shell32.SHGetKnownFolderPath.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.HANDLE,
                                             ctypes.POINTER(ctypes.c_void_p)]
    shell32.SHGetKnownFolderPath.restype = ctypes.c_long
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree.restype = None
    found = ctypes.c_void_p()
    try:                                          # 0x4000: without checking that the folder exists
        if shell32.SHGetKnownFolderPath(fid, 0x4000, None, ctypes.byref(found)) != 0 or not found.value:
            return None
        return ctypes.wstring_at(found.value)
    finally:
        ole32.CoTaskMemFree(found)


def _account_profile() -> str | None:
    """The profile folder in the account's own record (GetUserProfileDirectory)."""
    import ctypes
    from ctypes import wintypes
    k32, advapi, userenv = ctypes.WinDLL("kernel32"), ctypes.WinDLL("advapi32"), ctypes.WinDLL("userenv")
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    userenv.GetUserProfileDirectoryW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    token = wintypes.HANDLE()
    if not advapi.OpenProcessToken(k32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):       # TOKEN_QUERY
        return None
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        return buf.value if userenv.GetUserProfileDirectoryW(token, buf, ctypes.byref(size)) else None
    finally:
        k32.CloseHandle(token)


def real_home() -> Path | None:
    """The home folder Windows itself gives this account, whatever USERPROFILE says in this
    process. --home and a trial run point that variable at another folder, but what Windows or
    Claude Code starts later (a scheduled task, a hook, the MCP server) gets the account's own.
    Asked from the shell, else from the account's profile record; None when Windows does not say."""
    for ask in (_shell_profile, _account_profile):
        try:
            text = ask()
        except (AttributeError, OSError, ValueError):
            text = None
        if text and text.strip():
            return Path(text.strip())
    return None


@dataclass
class Ctx:
    """Where this run looks: the home folder, the hub's data dir and this checkout."""
    home: Path
    data_dir: Path
    repo: Path = REPO_ROOT

    @classmethod
    def current(cls) -> "Ctx":
        return cls(home=hubconfig.home(), data_dir=hubconfig.data_dir())

    @property
    def default_data_dir(self) -> bool:
        """Is this the data dir that everything finds by itself, with nothing naming it: a hook
        without --data-dir, an MCP server without CLAUDE_HUB_DATA_DIR, a scheduled task or a
        supervisor without -HubDir? That is <home>\\.claude-hub of the REAL home folder
        (real_home), not of `home`: under --home (a trial run) no data dir is the default one,
        so everything setup writes names it, and a task without -HubDir is never taken for ours."""
        real = real_home()
        return real is not None and _same_path(self.data_dir, real / ".claude-hub")

    @property
    def config_path(self) -> Path:
        return self.data_dir / hubconfig.CONFIG_NAME

    def python(self, windowless: bool = False, assume_venv: bool = False) -> Path:
        """The interpreter the hub runs with: the checkout's .venv (pythonw.exe where no console
        window may show). Without a .venv it is the interpreter running this command, unless
        `assume_venv` (a plan made before setup.ps1 has created the .venv)."""
        scripts = self.repo / ".venv" / "Scripts"
        names = ["pythonw.exe", "python.exe"] if windowless else ["python.exe"]
        for name in names:
            if (scripts / name).is_file():
                return scripts / name
        if assume_venv:
            return scripts / names[0]
        here = Path(sys.executable)
        if windowless and (here.parent / "pythonw.exe").is_file():
            return here.parent / "pythonw.exe"
        return here


# What has to go with a command that setup prints, so that it means this run's folders when it is
# typed later in a normal window (the account's own USERPROFILE, no CLAUDE_HUB_DATA_DIR).
def is_trial(ctx: Ctx) -> bool:
    """This run is on a home folder that is not the account's own (--home, setup.ps1 -HomeDir)."""
    real = real_home()
    return real is None or not _same_path(ctx.home, real)


def engine_args(ctx: Ctx) -> str:
    """For `python -m hub.setup ...`: ' --home "H" --data-dir "D"', each only when needed."""
    return (' --home "%s"' % ctx.home if is_trial(ctx) else "") + \
        ("" if ctx.default_data_dir else ' --data-dir "%s"' % ctx.data_dir)


def script_args(ctx: Ctx) -> str:
    """For setup.ps1 and uninstall.ps1: ' -HomeDir "H" -DataDir "D"', each only when needed."""
    return (' -HomeDir "%s"' % ctx.home if is_trial(ctx) else "") + \
        ("" if ctx.default_data_dir else ' -DataDir "%s"' % ctx.data_dir)


def hubdir_arg(ctx: Ctx) -> str:
    """For the scripts in ops\\: ' -HubDir "D"' unless the data dir is the default one."""
    return "" if ctx.default_data_dir else ' -HubDir "%s"' % ctx.data_dir


def hub_cli(ctx: Ctx, words: str) -> str:
    """`python -m hub <words>` as one PowerShell line (that command line takes no folder option,
    so another data dir is named through its variable)."""
    line = '& "%s" -m hub %s' % (ctx.python(), words)
    return line if ctx.default_data_dir else "$env:CLAUDE_HUB_DATA_DIR = '%s'; %s" % (ctx.data_dir, line)


# ---------------------------------------------------------------------------------------------
# config.json, read without changing it
# ---------------------------------------------------------------------------------------------
def _not_utf8(path) -> SetupError:
    """config.json in another encoding (Notepad's "Unicode" is UTF-16): said plainly, like bad JSON."""
    return SetupError("%s is not valid UTF-8 JSON: save it as UTF-8" % path)


def read_config(ctx: Ctx) -> hubconfig.Config:
    """The config as it loads. Never creates or changes anything (hub.config.peek)."""
    try:
        return hubconfig.peek(ctx.data_dir)
    except hubconfig.ConfigError as e:        # not JSON, or not UTF-8: said in the same words as below
        raise SetupError(str(e)) from None


def read_raw(ctx: Ctx) -> dict:
    try:
        text = ctx.config_path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise SetupError("can't read %s: %s" % (ctx.config_path, e)) from None
    except UnicodeDecodeError:
        raise _not_utf8(ctx.config_path) from None
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError as e:
        raise SetupError("%s is not valid JSON (%s): fix it or move it away" % (ctx.config_path, e)) from None
    if not isinstance(data, dict):
        raise SetupError("%s must hold a JSON object" % ctx.config_path)
    return data


def config_from_raw(raw: dict, ctx: Ctx) -> hubconfig.Config:
    """The config a raw dict would load as, without writing it into the data dir (for plans)."""
    with tempfile.TemporaryDirectory(prefix="hub-plan-") as tmp:
        (Path(tmp) / hubconfig.CONFIG_NAME).write_text(json.dumps(raw), encoding="utf-8")
        try:
            cfg = hubconfig.peek(tmp)
        except hubconfig.ConfigError as e:
            raise SetupError(str(e)) from None
    cfg.data_dir = ctx.data_dir
    cfg.path = ctx.config_path
    if not raw.get("db_path"):
        cfg.db_path = ctx.data_dir / hubconfig.DB_NAME
    return cfg


def has_profiles(raw: dict) -> bool:
    return isinstance(raw.get("profiles"), list) and bool(raw["profiles"])


def task_names(cfg) -> dict:
    out = {}
    for key, (name, default) in TASK_KEYS.items():
        v = cfg.extra.get(name)
        out[key] = v.strip() if isinstance(v, str) and v.strip() else default
    return out


def preset_of(cfg) -> str:
    return "full" if cfg.bypass else "careful"


def hub_url(cfg) -> str:
    return "http://127.0.0.1:%d" % cfg.port


def guard_settings(cfg) -> Path:
    """The Duet guard's settings file (CLAUDE_HUB_GUARD_SETTINGS overrides config.json, as in hub.config)."""
    return Path(os.environ.get("CLAUDE_HUB_GUARD_SETTINGS") or cfg.guard_settings)


def guard_dir(cfg) -> Path:
    return guard_settings(cfg).parent


def guard_installed(cfg) -> bool:
    return guard_settings(cfg).is_file() and (guard_dir(cfg) / "guard-paths.json").is_file()


def guard_owner(ctx: Ctx, cfg) -> str:
    """Whose guard is installed where config.json looks for it: "none" (no guard there), "this"
    (its guard-paths.json names this data dir) or "other" (it names another data dir, or it has
    no paths file: an older or foreign install). setup.ps1 and uninstall.ps1 replace or remove
    only a guard that is "none" or "this"."""
    gdir = guard_dir(cfg)
    if not guard_settings(cfg).is_file() and not (gdir / "guard-paths.json").is_file():
        return "none"
    try:
        data = json.loads((gdir / "guard-paths.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return "other"
    if isinstance(data, dict) and isinstance(data.get("data_dir"), str) and _same_path(data["data_dir"], ctx.data_dir):
        return "this"
    return "other"


def guard_up_to_date(ctx: Ctx, cfg) -> bool:
    """True when the installed guard protects exactly the folders it should today."""
    if not guard_installed(cfg):
        return False
    try:
        data = json.loads((guard_dir(cfg) / "guard-paths.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    want = protected_paths(ctx, cfg)
    for key in ("user_home", "repo_root", "data_dir"):
        if not isinstance(data.get(key), str) or not _same_path(data[key], want[key]):
            return False
    have = data.get("rc_dirs") if isinstance(data.get("rc_dirs"), list) else []
    return {_norm(d) for d in have if isinstance(d, str)} == {_norm(d) for d in want["rc_dirs"]}


def protected_paths(ctx: Ctx, cfg) -> dict:
    """What the Duet guard must protect on this PC. The elevated guard installer bakes these
    into guard-paths.json next to the guard."""
    return {"user_home": str(ctx.home), "repo_root": str(ctx.repo), "data_dir": str(ctx.data_dir),
            "rc_dirs": [str(p.rc_dir) for p in cfg.remote_control_profiles()]}


# ---------------------------------------------------------------------------------------------
# detect: Claude config folders and who is signed in
# ---------------------------------------------------------------------------------------------
def slug(name: str) -> str:
    """A profile id from a folder-name suffix: ".claude-Team 2" -> "team-2"."""
    s = re.sub(r"[^a-z0-9_-]+", "-", str(name).lower()).strip("-_")[:24].rstrip("-_")
    return s if hubconfig.valid_profile_id(s) else "profile"


def _unique(pid: str, taken) -> str:
    if pid not in taken:
        return pid
    for n in range(2, 100):
        cand = "%s-%d" % (pid[:21], n)
        if cand not in taken:
            return cand
    raise SetupError("too many profiles named %s" % pid)


def find_config_dirs(ctx: Ctx, extra=()) -> list[dict]:
    """Claude Code config folders: <home>\\.claude (the standard one) and every <home>\\.claude-*
    folder Claude Code has used, plus `extra` (id, path) pairs. Only folder names and the
    presence of Claude Code's own files are looked at; no file is opened."""
    home = ctx.home
    out: list[dict] = []
    taken: set[str] = set()
    std = home / ".claude"
    try:
        if std.is_dir() and ((std / "projects").is_dir() or (std / "settings.json").is_file()
                             or (home / ".claude.json").is_file()):
            out.append({"id": hubconfig.DEFAULT_PROFILE_ID, "config_dir": std, "env_unset": True})
            taken.add(hubconfig.DEFAULT_PROFILE_ID)
    except OSError:
        pass
    try:
        named = sorted((p for p in home.iterdir() if p.name.lower().startswith(".claude-")),
                       key=lambda p: p.name.lower())
    except OSError:
        named = []
    for p in named:
        try:
            if not p.is_dir() or _same_path(p, ctx.data_dir):
                continue
            if not ((p / ".claude.json").is_file() or (p / "projects").is_dir()):
                continue
        except OSError:
            continue
        pid = _unique(slug(p.name[len(".claude-"):]), taken)
        taken.add(pid)
        out.append({"id": pid, "config_dir": p, "env_unset": False})
    for pid, path in extra:
        path = Path(path)
        if any(_same_path(path, d["config_dir"]) for d in out):
            continue
        if not hubconfig.valid_profile_id(pid):
            raise SetupError("bad profile id %r: use lower-case letters, digits, - or _" % (pid,))
        if pid in taken:
            raise SetupError("the profile id %r is already used" % pid)
        taken.add(pid)
        out.append({"id": pid, "config_dir": path, "env_unset": _same_path(path, std)})
    return out


def ask_auth(config_dir: Path, env_unset: bool) -> dict:
    """Login state and account label of one config folder, as `claude auth status` reports them
    when it runs with that folder's environment. No credential file is read here."""
    info = {"logged_in": None, "account": "", "method": "", "error": ""}
    prof = hubconfig.Profile(id="probe", config_dir=config_dir, env_unset=env_unset)
    r = _run(hubconfig.claude_exe() + ["auth", "status"], env=prof.env(), timeout=45)
    if r.rc in (126, 127):
        info["error"] = "the claude command was not found"
        return info
    if r.rc == 124:
        info["error"] = "claude auth status did not answer"
        return info
    data = None
    try:
        data = json.loads(r.out[r.out.index("{"):r.out.rindex("}") + 1])
    except ValueError:
        pass
    if not isinstance(data, dict):
        info["logged_in"] = True if r.rc == 0 and r.out.strip() else (False if r.rc == 1 else None)
        if info["logged_in"] is None:
            info["error"] = "claude auth status gave no usable answer"
        return info
    method = str(data.get("authMethod") or "")
    logged = data.get("loggedIn")
    if not isinstance(logged, bool):
        logged = (method != "none") if method else (r.rc == 0)
    info["logged_in"] = logged
    info["method"] = method
    if logged:
        for key in ("email", "emailAddress", "account", "orgName"):
            v = data.get(key)
            if isinstance(v, str) and v.strip():
                info["account"] = " ".join(v.split())[:120]
                break
    return info


def claude_info() -> dict:
    argv = hubconfig.claude_exe()
    r = _run(argv + ["--version"], env=hubconfig.clean_env(), timeout=30)
    ok = r.rc == 0 and bool(_version(r.out))
    return {"found": ok, "command": argv[-1], "version": ".".join(str(n) for n in _version(r.out)) if ok else "",
            "error": "" if ok else (r.err.strip() or r.out.strip() or "no answer")[:200]}


def detect(ctx: Ctx, auth: bool = True, extra=()) -> dict:
    found = find_config_dirs(ctx, extra)
    raw = read_raw(ctx)
    known = {_norm(p.config_dir): p.id for p in read_config(ctx).profiles} if has_profiles(raw) else {}
    if auth and found:
        with ThreadPoolExecutor(max_workers=min(4, len(found))) as ex:
            infos = list(ex.map(lambda d: ask_auth(d["config_dir"], d["env_unset"]), found))
    else:
        infos = [{"logged_in": None, "account": "", "method": "", "error": "not asked"} for _ in found]
    profiles = []
    for d, info in zip(found, infos):
        key = _norm(d["config_dir"])
        profiles.append({"id": known.get(key, d["id"]), "config_dir": str(d["config_dir"]),
                         "env_unset": d["env_unset"], "logged_in": info["logged_in"],
                         "account": info["account"], "auth_method": info["method"],
                         "note": info["error"], "in_config": key in known})
    return {"home": str(ctx.home), "data_dir": str(ctx.data_dir), "profiles": profiles}


def _login_text(p: dict) -> str:
    if p["logged_in"] is True:
        return "signed in" + (" as " + p["account"] if p["account"] else "")
    if p["logged_in"] is False:
        return "not signed in"
    return "sign-in not checked" + (" (%s)" % p["note"] if p.get("note") and p["note"] != "not asked" else "")


def cmd_detect(ctx: Ctx, args) -> int:
    res = detect(ctx, auth=not args.no_auth, extra=_parse_add(args.add))
    if args.json:
        say(json.dumps(res, indent=2))
        return 0
    if not res["profiles"]:
        say("No Claude Code config folder found under %s." % ctx.home)
        say("Start `claude` once and sign in, then run this again. A config folder somewhere else")
        say("can be named with --add <id>=<folder>.")
        return 1
    say("Claude Code config folders under %s:" % ctx.home)
    for p in res["profiles"]:
        say("  %-12s %s" % (p["id"], p["config_dir"]))
        say("  %-12s %s%s" % ("", _login_text(p), "  [already in config.json]" if p["in_config"] else ""))
    return 0


def _parse_add(values) -> list[tuple[str, Path]]:
    out = []
    for v in values or []:
        if "=" not in v:
            raise SetupError("--add takes <id>=<config folder>, got %r" % v)
        pid, path = v.split("=", 1)
        out.append((pid.strip(), Path(os.path.expandvars(os.path.expanduser(path.strip().strip('"'))))))
    return out


def find_drive_folder(candidates=None) -> Path | None:
    """The "My Drive" folder of Google Drive for desktop, when there is one (asked only with
    --drive-reports auto)."""
    if candidates is None:
        candidates = []
        try:
            import ctypes
            mask = ctypes.windll.kernel32.GetLogicalDrives()
            for i in range(2, 26):                       # C: to Z:, fixed disks only
                root = "%s:\\" % chr(65 + i)
                if mask & (1 << i) and ctypes.windll.kernel32.GetDriveTypeW(root) == 3:
                    candidates.append(Path(root) / "My Drive")
        except (AttributeError, OSError):
            pass
        home = hubconfig.home()
        candidates += [home / "My Drive", home / "Google Drive" / "My Drive"]
    for c in candidates:
        try:
            if Path(c).is_dir():
                return Path(c)
        except OSError:
            continue
    return None


# ---------------------------------------------------------------------------------------------
# init / plan: the config.json setup writes
# ---------------------------------------------------------------------------------------------
def _ids_arg(value, all_ids, what: str):
    """"all" / "none" / "a,b" -> a set of profile ids; None when the option was not given."""
    if value is None:
        return None
    low = value.strip().lower()
    if low in ("", "none"):
        return set()
    if low == "all":
        return set(all_ids)
    ids = {x.strip() for x in value.split(",") if x.strip()}
    unknown = sorted(ids - set(all_ids))
    if unknown:
        raise SetupError("%s: no profile named %s (profiles: %s)" % (
            what, ", ".join(unknown), ", ".join(all_ids) or "none"))
    return ids


def _task_name(value: str, what: str) -> str:
    v = " ".join(str(value).split())
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,59}$", v):
        raise SetupError("%s: use letters, digits, spaces, - _ . (at most 60 characters)" % what)
    return v


def desired_config(ctx: Ctx, opts) -> dict:
    """Work out the config.json `init` would write, from what is on this PC and the options.
    Nothing is written. Returns the patch for hub.config.update, the config as it would then
    load, and notes for the user."""
    raw = read_raw(ctx)
    existing = [p.to_json() for p in read_config(ctx).profiles] if has_profiles(raw) else []
    first_time = not existing
    notes: list[str] = []
    found = detect(ctx, auth=not getattr(opts, "no_auth", False), extra=_parse_add(getattr(opts, "add", None)))
    rc_root = Path(opts.rc_root) if getattr(opts, "rc_root", None) else ctx.home / "claude-hub-rc"
    # --profiles a,b takes exactly those accounts, and the ones it leaves out stay out on later
    # runs (config.json `profiles_left_out`: their config folders) until one is named again, added
    # with --add, or --profiles all takes every account again.
    wanted = None
    every = (getattr(opts, "profiles", None) or "").strip().lower() == "all"
    if getattr(opts, "profiles", None) and not every:
        wanted = {x.strip() for x in opts.profiles.split(",") if x.strip()}
    listed = raw.get("profiles_left_out")
    left = {} if every or not isinstance(listed, list) else \
        {_norm(x): x for x in listed if isinstance(x, str) and x.strip()}
    added = {_norm(path) for _pid, path in _parse_add(getattr(opts, "add", None))}

    profiles = [dict(p) for p in existing]
    by_dir = {_norm(p["config_dir"]): p for p in profiles}
    taken = {p["id"] for p in profiles}
    skipped, new_ids, left_out = [], [], []
    for d in found["profiles"]:
        key = _norm(d["config_dir"])
        if key in by_dir:
            if d["account"]:
                by_dir[key]["account"] = d["account"]
            continue
        named = (wanted is not None and d["id"] in wanted) or key in added
        if not named and (wanted is not None or key in left):
            left.setdefault(key, str(d["config_dir"]))       # not chosen now, or left out earlier
            left_out.append(d)
            continue
        if d["logged_in"] is False and not named and not getattr(opts, "all", False):
            skipped.append(d)
            continue
        pid = _unique(d["id"], taken)
        taken.add(pid)
        new_ids.append(pid)
        profiles.append({"id": pid, "config_dir": d["config_dir"], "account": d["account"],
                         "env_unset": d["env_unset"], "dispatch": True, "chrome": False,
                         "remote_control": False, "rc_dir": str(rc_root / pid), "alias": ""})
    if wanted is not None:
        unknown = sorted(wanted - {p["id"] for p in profiles})
        if unknown:
            raise SetupError("--profiles: no Claude config folder for %s (found: %s)" % (
                ", ".join(unknown), ", ".join(d["id"] for d in found["profiles"]) or "none"))
        for p in profiles:
            if p["id"] not in wanted:                        # in config.json until now, left out from now on
                left.setdefault(_norm(p["config_dir"]), str(p["config_dir"]))
                left_out.append({"id": p["id"], "config_dir": str(p["config_dir"])})
        profiles = [p for p in profiles if p["id"] in wanted]
    for p in profiles:
        left.pop(_norm(p["config_dir"]), None)
    left_out = [d for d in left_out if _norm(d["config_dir"]) in left]
    if not profiles:
        if skipped:
            raise SetupError("No signed-in Claude account found (not signed in: %s). Start `claude` under "
                             "that account and sign in, or pass --all to include it anyway."
                             % ", ".join(d["id"] for d in skipped))
        raise SetupError("No Claude Code config folder found under %s. Start `claude` once and sign in, "
                         "or name a folder with --add <id>=<folder>." % ctx.home)
    for p in profiles:
        if not p.get("rc_dir"):
            p["rc_dir"] = str(rc_root / p["id"])
    ids = [p["id"] for p in profiles]

    # The preset decides the permission mode (and with it the guard and one settings key).
    mode = hubconfig.normalize_permission_mode(raw.get("permission_mode")) or hubconfig.DEFAULT_PERMISSION_MODE
    if opts.preset:
        mode = BYPASS if opts.preset == "full" else "auto"
    elif first_time:
        mode = "auto"
    preset = "full" if mode == BYPASS else "careful"
    # Connecting Claude Duet is a choice of its own: off until asked for.
    duet = _ids_arg(getattr(opts, "duet", None), ids, "--duet")
    if duet is not None:
        for p in profiles:
            p["remote_control"] = p["id"] in duet
    chrome = _ids_arg(getattr(opts, "chrome", None), ids, "--chrome")
    if chrome is not None:
        for p in profiles:
            p["chrome"] = p["id"] in chrome
    off = _ids_arg(getattr(opts, "no_dispatch", None), ids, "--no-dispatch")
    if off is not None:
        for p in profiles:
            p["dispatch"] = p["id"] not in off

    patch: dict = {"profiles": profiles, "permission_mode": mode, "preset": preset}
    if left or "profiles_left_out" in raw:
        patch["profiles_left_out"] = sorted(left.values(), key=str.lower)
    if getattr(opts, "port", None):
        if not 1 <= int(opts.port) <= 65535:
            raise SetupError("--port must be a number from 1 to 65535")
        patch["port"] = int(opts.port)
    if getattr(opts, "pc_name", None):
        patch["pc_name"] = " ".join(opts.pc_name.split())[:60]
    if getattr(opts, "task_name", None):
        patch["task_name"] = _task_name(opts.task_name, "--task-name")
    if getattr(opts, "rc_task_name", None):
        patch["rc_task_name"] = _task_name(opts.rc_task_name, "--rc-task-name")
    drive = getattr(opts, "drive_reports", None)
    if drive:
        if drive.strip().lower() == "off":
            patch["drive_reports_enabled"] = False
        else:
            folder = None
            if drive.strip().lower() == "auto":
                my_drive = find_drive_folder()
                if my_drive is None:
                    notes.append("Drive reports: no Google Drive folder found on this PC, so they stay off. "
                                 "Name the folder yourself with --drive-reports <folder>.")
                else:
                    folder = my_drive / "Claude Hub"
            else:
                folder = Path(os.path.expandvars(os.path.expanduser(drive.strip().strip('"'))))
            if folder is not None:
                patch["drive_reports_enabled"] = True
                patch["drive_reports_dir"] = str(folder)

    new_raw = dict(raw)
    new_raw.update(patch)
    cfg = config_from_raw(new_raw, ctx)
    return {"patch": patch, "cfg": cfg, "raw_before": raw, "first_time": first_time, "preset": preset,
            "skipped": skipped, "new_ids": new_ids, "notes": notes, "found": found, "left_out": left_out}


def _yn(v) -> str:
    return "yes" if v else "no"


def describe_config(ctx: Ctx, want: dict) -> list[str]:
    cfg, raw = want["cfg"], want["raw_before"]
    out = ["Hub config: %s (%s)" % (ctx.config_path, "new" if not raw else "updated")]
    if cfg.bypass:
        out.append("  preset full: sessions the hub starts run WITHOUT permission prompts (%s)," % cfg.permission_mode)
        out.append("  under the Duet guard's fixed block list")
    else:
        out.append("  preset careful: sessions the hub starts run in auto mode (Claude Code checks each action)")
    out.append("  hub address: %s (this PC only)" % hub_url(cfg))
    out.append("  profiles (one per Claude account):")
    for p in cfg.profiles:
        out.append("    %-12s %s%s" % (p.id, p.config_dir, "  [new]" if p.id in want["new_ids"] else ""))
        out.append("    %-12s account: %s | hub may start sessions: %s | Chrome: %s" % (
            "", p.account or "-", _yn(p.dispatch), _yn(p.chrome)))
    for d in want["skipped"]:
        out.append("  left out, not signed in: %s (%s)" % (d["id"], d["config_dir"]))
    for d in want["left_out"]:
        out.append("  left out earlier: %s (%s)" % (d["id"], d["config_dir"]))
    if want["left_out"]:
        both = ",".join([p.id for p in cfg.profiles] + [d["id"] for d in want["left_out"]])
        out.append("    take one back by naming it, for example --profiles %s, or every account with "
                   "--profiles all" % both)
        out.append("    (setup.ps1: -Profiles %s, or -Profiles all)" % both)
    rcp = cfg.remote_control_profiles()
    if rcp:
        out.append("  Claude Duet: connected for %s (a Remote Control server each, in %s mode)" % (
            ", ".join(p.id for p in rcp), cfg.permission_mode))
    else:
        out.append("  Claude Duet: not connected (connect later: setup.ps1%s -Duet <profile ids>)" % script_args(ctx))
    if "drive_reports_enabled" in want["patch"]:
        if want["patch"]["drive_reports_enabled"]:
            out.append("  Drive reports: on, written to %s" % want["patch"]["drive_reports_dir"])
        else:
            out.append("  Drive reports: off")
    for n in want["notes"]:
        out.append("  note: " + n)
    return out


def cmd_init(ctx: Ctx, args) -> int:
    want = desired_config(ctx, args)
    for line in describe_config(ctx, want):
        say(line)
    if args.dry_run:
        say("Dry run: config.json was not written.")
        return 0
    try:
        hubconfig.update(want["patch"], ctx.data_dir)
    except hubconfig.ConfigError as e:
        raise SetupError(str(e)) from None
    drive = want["patch"].get("drive_reports_dir")
    if drive and want["patch"].get("drive_reports_enabled"):
        try:
            Path(drive).mkdir(parents=True, exist_ok=True)
        except OSError as e:
            say("  note: could not create %s (%s); the hub retries when it writes a report" % (drive, e))
    say("Wrote %s" % ctx.config_path)
    return 0


# ---------------------------------------------------------------------------------------------
# hooks: the hub's entries in a Claude settings.json
# ---------------------------------------------------------------------------------------------
_SHELL_SAFE = re.compile(r"^[A-Za-z0-9_./:\-]+$")


def hook_argv(ctx: Ctx, assume_venv: bool = False) -> list[str]:
    """The hook command as words: pythonw (no console window), hooks/forward.py (standard library
    only), the marker, and the data dir when it is not the standard one."""
    argv = [_fwd(ctx.python(windowless=True, assume_venv=assume_venv)),
            _fwd(ctx.repo / "hooks" / "forward.py"), HOOK_MARK]
    if not ctx.default_data_dir:
        argv += ["--data-dir", _fwd(ctx.data_dir)]
    return argv


def hub_hook(argv: list[str]) -> dict:
    """The settings.json entry for the hook command.

    When every word is plain (no spaces or shell characters) it is one unquoted string, which
    reads the same in Git Bash, PowerShell and cmd (Claude Code hands a hook string to Git Bash,
    or to PowerShell when Git Bash is not installed; a quoted program path is a parse error in
    PowerShell). Otherwise it is the exec form (`command` + `args`), which no shell parses."""
    base: dict = {"type": "command"}
    if all(_SHELL_SAFE.match(a) for a in argv):
        base["command"] = " ".join(argv)
    else:
        base["command"] = argv[0]
        base["args"] = list(argv[1:])
    base["async"] = True
    base["timeout"] = HOOK_TIMEOUT_S
    return base


def hook_text(hook: dict) -> str:
    """The hook as one command line, for showing it."""
    return _cmdline([hook["command"]] + hook["args"]) if "args" in hook else hook["command"]


def _hook_text(h: dict) -> str:
    words = [str(h.get("command", ""))]
    if isinstance(h.get("args"), list):
        words += [str(a) for a in h["args"]]
    return " ".join(words).replace("\\", "/").lower()


def is_hub_hook(h, repo: Path | None = None) -> bool:
    """True for hook entries setup owns, in any past or present form: the forwarder with the
    marker (from any folder), the forwarder of this checkout or of a folder named claude-hub
    (written before the marker existed), and the http form of the first version."""
    if not isinstance(h, dict):
        return False
    if h.get("type") == "command":
        text = _hook_text(h)
        if "hooks/forward.py" not in text:
            return False
        if HOOK_MARK in text.split() or "claude-hub" in text:
            return True
        return (_fwd(repo or REPO_ROOT).lower() + "/hooks/forward.py") in text
    if h.get("type") == "http":
        url = str(h.get("url", "")).lower().rstrip("/")
        return url.endswith("/api/hook") and ("127.0.0.1:8787" in url or "localhost:8787" in url)
    return False


def _strip_hub(groups: list, repo=None) -> list:
    """Remove hub hooks from a list of matcher groups; drop groups left empty by that."""
    out = []
    for g in groups:
        if not isinstance(g, dict) or not isinstance(g.get("hooks"), list):
            out.append(g)
            continue
        kept = [h for h in g["hooks"] if not is_hub_hook(h, repo)]
        if len(kept) == len(g["hooks"]):
            out.append(g)
        elif kept:
            g2 = dict(g)
            g2["hooks"] = kept
            out.append(g2)
    return out


def merge_hooks(settings: dict, hook: dict, repo=None) -> dict:
    """A copy of settings with exactly one hub hook group per event; everything else as it was."""
    s = copy.deepcopy(settings)
    hooks = s.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
    for ev in EVENTS:
        groups = hooks.get(ev)
        groups = _strip_hub(groups, repo) if isinstance(groups, list) else []
        groups.append({"hooks": [copy.deepcopy(hook)]})
        hooks[ev] = groups
    s["hooks"] = hooks
    return s


def unmerge_hooks(settings: dict, repo=None) -> dict:
    """A copy of settings with every hub hook removed, and nothing else."""
    s = copy.deepcopy(settings)
    hooks = s.get("hooks")
    if not isinstance(hooks, dict):
        return s
    for ev in list(hooks):
        groups = hooks[ev]
        if not isinstance(groups, list):
            continue
        stripped = _strip_hub(groups, repo)
        if stripped != groups:
            if stripped:
                hooks[ev] = stripped
            else:
                del hooks[ev]
    if not hooks and settings.get("hooks") != {}:
        del s["hooks"]
    return s


def _hub_hooks(settings: dict, event: str, repo=None) -> list:
    hooks = settings.get("hooks")
    groups = hooks.get(event) if isinstance(hooks, dict) else None
    out = []
    for g in groups if isinstance(groups, list) else []:
        if isinstance(g, dict) and isinstance(g.get("hooks"), list):
            out += [h for h in g["hooks"] if is_hub_hook(h, repo)]
    return out


def _foreign_hooks(settings: dict, repo=None) -> list:
    out = []
    hooks = settings.get("hooks")
    for ev, groups in (hooks.items() if isinstance(hooks, dict) else []):
        if not isinstance(groups, list):
            out.append((ev, None, json.dumps(groups, sort_keys=True, default=str)))
            continue
        for g in groups:
            if not isinstance(g, dict) or not isinstance(g.get("hooks"), list):
                out.append((ev, None, json.dumps(g, sort_keys=True, default=str)))
                continue
            for h in g["hooks"]:
                if not is_hub_hook(h, repo):
                    out.append((ev, g.get("matcher"), json.dumps(h, sort_keys=True, default=str)))
    return sorted(out, key=str)


def hook_state(settings: dict, hook: dict, repo=None) -> str:
    """installed | outdated (points somewhere else) | partial | missing"""
    have = [_hub_hooks(settings, ev, repo) for ev in EVENTS]
    if not any(have):
        return "missing"
    if all(h == [hook] for h in have):
        return "installed"
    return "outdated" if all(have) else "partial"


class _Style(NamedTuple):
    """How a JSON file is written, so a changed copy looks like the original."""
    indent: object = 2
    eol: str = "\n"
    trailing: bool = True
    bom: bool = False
    ascii_only: bool = False


def _style_of(raw: bytes) -> _Style:
    bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    m = re.search(r"\n([ \t]+)\"", text)
    indent: object = m.group(1) if m else 2
    if isinstance(indent, str) and set(indent) == {" "}:
        indent = len(indent)
    return _Style(indent=indent, eol="\r\n" if "\r\n" in text else "\n", trailing=text.endswith("\n"),
                  bom=bom, ascii_only=("\\u" in text and all(ord(c) < 128 for c in text)))


def _dump(obj: dict, st: _Style = _Style()) -> bytes:
    text = json.dumps(obj, indent=st.indent, ensure_ascii=st.ascii_only)
    if st.trailing:
        text += "\n"
    if st.eol != "\n":
        text = text.replace("\n", st.eol)
    return (b"\xef\xbb\xbf" if st.bom else b"") + text.encode("utf-8")


def _pretty(obj: dict) -> list[str]:
    return (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").splitlines(True)


def process_settings(path, *, hook: dict | None = None, keys: dict | None = None, uninstall: bool = False,
                     dry_run: bool = False, entry: dict | None = None, stamp: str | None = None,
                     repo: Path | None = None) -> dict:
    """Install (or remove) the hub's entries in one settings.json and return a report.

    Install: exactly one hub hook per event, plus `keys` (settings the preset needs). Every other
    key and every other hook stays as it is. The file is backed up first
    (settings.json.bak-hub-<timestamp>), written in its own style (indent, line ends, BOM) and
    read back. Running it again changes nothing.

    Uninstall: when nothing but setup has touched the file since, the original bytes come back
    from the backup (or the file is deleted, if setup created it). Otherwise only the hub's
    hooks and the keys setup added are taken out.

    `entry` is what setup recorded about this file; report["entry"] is the record to keep."""
    path = Path(path)
    entry = dict(entry or {})
    existed = path.exists()
    raw = path.read_bytes() if existed else b""
    try:
        text = raw.decode("utf-8-sig")
        before = json.loads(text) if text.strip() else {}
    except ValueError as e:
        raise ValueError("%s is not valid JSON (%s); left untouched" % (path, e)) from None
    if not isinstance(before, dict):
        raise ValueError("%s: the top level is not a JSON object; left untouched" % path)
    style = _style_of(raw) if text.strip() else _Style()
    managed = {k: dict(v) for k, v in (entry.get("keys") or {}).items() if isinstance(v, dict)}
    intact = existed and bool(entry.get("installed_sha256")) and entry.get("installed_sha256") == _sha(raw)
    lines: list[str] = []

    if uninstall:
        after = unmerge_hooks(before, repo)
        events = [ev for ev in before["hooks"] if _hub_hooks(before, ev, repo)] \
            if isinstance(before.get("hooks"), dict) else []
        if events:
            lines.append("removes the hub's hook from: " + ", ".join(events))
        for k, m in managed.items():
            if after.get(k, _MISSING) == m.get("set", _MISSING):
                if m.get("had"):
                    after[k] = m.get("old")
                    lines.append('puts "%s" back to %s' % (k, json.dumps(m.get("old"))))
                else:
                    del after[k]
                    lines.append('removes "%s" (setup added it)' % k)
        managed_after: dict = {}
    else:
        if hook is None:
            raise ValueError("process_settings: a hook is needed to install")
        after = merge_hooks(before, hook, repo)
        added = [ev for ev in EVENTS if not _hub_hooks(before, ev, repo)]
        moved = [ev for ev in EVENTS if ev not in added and _hub_hooks(before, ev, repo) != [hook]]
        if added:
            lines.append("adds the hub's hook to: " + ", ".join(added))
        if moved:
            lines.append("updates the hub's hook (it pointed somewhere else) on: " + ", ".join(moved))
        want = dict(keys or {})
        managed_after = dict(managed)
        for k, v in want.items():
            if after.get(k, _MISSING) == v:
                continue                      # already so: setup's own from last time, or the user's choice
            was = "not set" if k not in after else json.dumps(after[k])
            if k in managed_after:
                managed_after[k]["set"] = v
            else:
                managed_after[k] = {"had": k in after, "old": after.get(k), "set": v}
            after[k] = v
            lines.append('sets "%s": %s (now: %s): %s' % (k, json.dumps(v), was, KEY_WHY.get(k, "needed by the hub")))
        for k in list(managed_after):
            if k not in want:                 # the preset no longer needs it: put it back
                m = managed_after.pop(k)
                if after.get(k, _MISSING) == m.get("set", _MISSING):
                    if m.get("had"):
                        after[k] = m.get("old")
                        lines.append('puts "%s" back to %s (no longer needed)' % (k, json.dumps(m.get("old"))))
                    else:
                        del after[k]
                        lines.append('removes "%s" (no longer needed)' % k)

    changed = after != before
    delete = uninstall and existed and bool(entry.get("created")) and (intact or after == {})
    exact = None                              # the original bytes, when they can simply come back
    if uninstall and intact and not delete and entry.get("original_backup"):
        try:
            data = Path(entry["original_backup"]).read_bytes()
            if _sha(data) == entry.get("original_sha256"):
                exact = data
        except OSError:
            pass
    report = {"path": str(path), "changed": changed or delete or (exact is not None and exact != raw),
              "backup": None, "dry_run": dry_run, "lines": lines, "deleted": False, "restored": False,
              "entry": entry or None,
              "diff": "".join(difflib.unified_diff(_pretty(before) if existed else [], _pretty(after),
                                                   fromfile="%s (before)" % path, tofile="%s (after)" % path))}
    if delete:
        lines.append("deletes the file (setup created it and nothing else is in it)")
    elif exact is not None:
        lines.append("puts back the original file, byte for byte, from %s" % Path(entry["original_backup"]).name)

    # Safety checks before touching the disk: nothing but the hub's own entries may change.
    ours = set(BYPASS_KEYS) | set(keys or {}) | set(managed)
    plain = lambda d: {k: v for k, v in d.items() if k != "hooks" and k not in ours}  # noqa: E731
    if plain(before) != plain(after):
        raise RuntimeError("%s: a key that is not the hub's would change; refusing" % path)
    if _foreign_hooks(before, repo) != _foreign_hooks(after, repo):
        raise RuntimeError("%s: a hook that is not the hub's would change; refusing" % path)

    if uninstall and not report["changed"]:
        report["entry"] = None                # nothing of the hub's is in it (any more)
        return report
    if not report["changed"] or dry_run:
        return report

    stamp = stamp or _stamp()
    if delete:
        path.unlink()
        report["deleted"] = True
        report["entry"] = None
        return report
    if exact is not None:
        _atomic_write(path, exact)
        report["restored"] = True
        report["entry"] = None
        try:
            Path(entry["original_backup"]).unlink()
        except OSError:
            pass
        return report

    new_bytes = _dump(after, style)
    if existed:
        keep_record = intact and (entry.get("created") or entry.get("original_backup")) and not uninstall
        if not keep_record:
            backup = _backup(path, stamp)
            report["backup"] = str(backup)
            pristine = not managed and unmerge_hooks(before, repo) == before
            entry = {"path": str(path), "created": bool(entry.get("created")),
                     "original_backup": str(backup) if pristine else None,
                     "original_sha256": _sha(raw) if pristine else None}
    else:
        entry = {"path": str(path), "created": True, "original_backup": None, "original_sha256": None}
    _atomic_write(path, new_bytes)
    if json.loads(path.read_bytes().decode("utf-8-sig")) != after:
        raise RuntimeError("%s: the file did not read back as written (backup: %s)" % (path, report["backup"]))
    if uninstall:
        report["entry"] = None
    else:
        entry["installed_sha256"] = _sha(new_bytes)
        entry["keys"] = managed_after
        report["entry"] = entry
    return report


def load_state(ctx: Ctx) -> dict:
    """setup-state.json: what setup changed, so that uninstall takes off exactly that.
      settings      {normalized path: record} per settings.json (see process_settings)
      tasks         {"hub"|"rc": task name} the scheduled tasks setup registered
      created_dirs  folders setup created (Remote Control folders and their parents)"""
    try:
        data = json.loads((ctx.data_dir / STATE_NAME).read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("settings"), dict):
            if not isinstance(data.get("tasks"), dict):
                data["tasks"] = {}
            if not isinstance(data.get("created_dirs"), list):
                data["created_dirs"] = []
            return data
    except (OSError, ValueError):
        pass
    return {"version": 1, "settings": {}, "tasks": {}, "created_dirs": []}


def save_state(ctx: Ctx, state: dict) -> None:
    _atomic_write(ctx.data_dir / STATE_NAME, (json.dumps(state, indent=2) + "\n").encode("utf-8"))


def settings_path(profile) -> Path:
    return Path(profile.config_dir) / "settings.json"


def wanted_keys(cfg, profile) -> dict:
    """The settings.json keys a profile needs besides the hooks: none in auto mode."""
    if cfg.bypass and (profile.dispatch or profile.remote_control):
        return dict(BYPASS_KEYS)
    return {}


def run_hooks(ctx: Ctx, cfg, *, uninstall: bool = False, dry_run: bool = False, diff: bool = False,
              only=None, paths=None, assume_venv: bool = False, indent: str = "") -> int:
    """Install or remove the hub's hooks (and the preset's key) for every profile, or for the
    settings files named in `paths`. Returns 0, or 1 when a file could not be handled."""
    state = load_state(ctx)
    entries = state["settings"]
    before_state = json.dumps(state, sort_keys=True)
    hook = hub_hook(hook_argv(ctx, assume_venv))
    targets: list[tuple[str, Path, dict, bool]] = []
    if paths:
        targets = [("", Path(p), {}, True) for p in paths]
    else:
        for p in cfg.profiles:
            if only is None or p.id in only:
                targets.append((p.id, settings_path(p), wanted_keys(cfg, p), False))
        if uninstall and only is None:        # files of profiles that left config.json since
            seen = {_norm(t[1]) for t in targets}
            for key, e in entries.items():
                if key not in seen and isinstance(e, dict) and e.get("path"):
                    targets.append(("(no longer in config.json)", Path(e["path"]), {}, True))
    if not uninstall:
        say("%shook command: %s" % (indent, hook_text(hook)))
    rc = 0
    stamp = _stamp()
    for label, path, keys, explicit in targets:
        say("%s%s%s" % (indent, label + ": " if label else "", path))
        if not explicit and not path.parent.is_dir():
            say("%s    the folder %s does not exist: skipped" % (indent, path.parent))
            continue
        key = _norm(path)
        try:
            rep = process_settings(path, hook=hook, keys=keys, uninstall=uninstall, dry_run=dry_run,
                                   entry=entries.get(key), stamp=stamp, repo=ctx.repo)
        except (ValueError, RuntimeError, OSError) as e:
            rc = 1
            say("%s    ERROR: %s" % (indent, e))
            continue
        if not rep["changed"]:
            say("%s    %s" % (indent, "nothing of the hub's is in it" if uninstall else "already up to date"))
        else:
            for line in rep["lines"]:
                say("%s    %s %s" % (indent, "would:" if dry_run else "done:", line))
            if rep["backup"]:
                say("%s    backup: %s" % (indent, rep["backup"]))
            elif dry_run and path.exists() and not uninstall:
                say("%s    a backup copy is made next to it first (%s.bak-hub-<time>)" % (indent, path.name))
        if diff and rep["diff"]:
            sys.stdout.write(rep["diff"])
        if not dry_run:
            if rep["entry"] is None:
                entries.pop(key, None)
            else:
                entries[key] = rep["entry"]
    if not dry_run and json.dumps(state, sort_keys=True) != before_state:
        save_state(ctx, state)
    return rc


def cmd_hooks(ctx: Ctx, args) -> int:
    cfg = read_config(ctx)
    uninstall = args.action == "uninstall"
    only = _ids_arg(args.profiles, cfg.profile_ids(), "--profiles")
    say(("Removing" if uninstall else "Installing") + " the hub's hooks" + (" (dry run)" if args.dry_run else ""))
    return run_hooks(ctx, cfg, uninstall=uninstall, dry_run=args.dry_run, diff=args.diff, only=only,
                     paths=args.settings, indent="  ")


# ---------------------------------------------------------------------------------------------
# mcp: the hub's MCP server, user scope, through the claude CLI
# ---------------------------------------------------------------------------------------------
def mcp_commands(ctx: Ctx, uninstall: bool = False, assume_venv: bool = False) -> list[list[str]]:
    """The claude commands for one profile. `add` fails when the name exists, so an install
    removes first. PYTHONPATH lets `python -m hub.mcp_server` start from any folder."""
    claude = hubconfig.claude_exe()
    remove = claude + ["mcp", "remove", MCP_NAME, "-s", "user"]
    if uninstall:
        return [remove]
    add = claude + ["mcp", "add", "-s", "user", MCP_NAME, "-e", "PYTHONPATH=%s" % ctx.repo]
    if not ctx.default_data_dir:
        add += ["-e", "CLAUDE_HUB_DATA_DIR=%s" % ctx.data_dir]
    add += ["--", str(ctx.python(assume_venv=assume_venv)), "-m", "hub.mcp_server"]
    return [remove, add]


def run_mcp(ctx: Ctx, cfg, *, uninstall: bool = False, dry_run: bool = False, only=None,
            assume_venv: bool = False, indent: str = "") -> int:
    rc = 0
    cmds = mcp_commands(ctx, uninstall, assume_venv)
    for p in cfg.profiles:
        if only is not None and p.id not in only:
            continue
        where = "CLAUDE_CONFIG_DIR not set (the standard folder)" if p.env_unset \
            else "CLAUDE_CONFIG_DIR=%s" % p.config_dir
        say("%s%s: %s" % (indent, p.id, where))
        if dry_run:
            for c in cmds:
                say("%s    would run: %s" % (indent, _cmdline(c)))
            continue
        if not Path(p.config_dir).is_dir():
            say("%s    the folder %s does not exist: skipped" % (indent, p.config_dir))
            continue
        env = p.env()
        for c in cmds:
            removing = c[-4:-2] == ["mcp", "remove"] or "remove" in c[:len(c) - 3]
            r = _run(c, env=env, timeout=90)
            if r.rc in (126, 127):
                say("%s    ERROR: the claude command was not found" % indent)
                rc = 1
                break
            tail = (r.err.strip() or r.out.strip() or "exit %d" % r.rc).splitlines()[-1][:300]
            if removing:
                if r.rc == 0 and uninstall:
                    say("%s    removed %s" % (indent, MCP_NAME))
                elif r.rc != 0 and uninstall:
                    if re.search(r"no mcp server|not found|does not exist|no such", tail, re.I):
                        say("%s    was not registered" % indent)
                    else:
                        say("%s    ERROR: %s" % (indent, tail))
                        rc = 1
                continue                      # before an install a failed remove just means "not there yet"
            if r.rc != 0:
                say("%s    ERROR: %s" % (indent, tail))
                rc = 1
                break
            say("%s    registered %s (user scope)" % (indent, MCP_NAME))
    return rc


def cmd_mcp(ctx: Ctx, args) -> int:
    cfg = read_config(ctx)
    uninstall = args.action == "uninstall"
    only = _ids_arg(args.profiles, cfg.profile_ids(), "--profiles")
    say(("Removing" if uninstall else "Registering") + " the MCP server %s (user scope)" % MCP_NAME
        + (" (dry run)" if args.dry_run else ""))
    return run_mcp(ctx, cfg, uninstall=uninstall, dry_run=args.dry_run, only=only, indent="  ")


def mcp_state(profile) -> str:
    """registered | missing | unknown, from the mcpServers list in the account's .claude.json
    (the only key looked at)."""
    try:
        path = profile.claude_json
        if not path.is_file():
            return "missing"
        if path.stat().st_size > 64 * 1024 * 1024:
            return "unknown"
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return "unknown"
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    return "registered" if isinstance(servers, dict) and MCP_NAME in servers else "missing"


# ---------------------------------------------------------------------------------------------
# tasks: the scheduled tasks (ops\register-tasks.ps1 does the work)
# ---------------------------------------------------------------------------------------------
def task_specs(ctx: Ctx, cfg) -> list[dict]:
    names = task_names(cfg)
    specs = [{"key": "hub", "name": names["hub"], "script": ctx.repo / "ops" / "start-hub.ps1",
              "what": "the hub server on %s" % hub_url(cfg), "delay": "30 s"}]
    rc = cfg.remote_control_profiles()
    if rc:
        specs.append({"key": "rc", "name": names["rc"], "script": ctx.repo / "ops" / "start-rc.ps1",
                      "what": "Remote Control server for: " + ", ".join(p.id for p in rc), "delay": "90 s"})
    return specs


def tasks_command(ctx: Ctx, *, uninstall: bool = False, dry_run: bool = False, hub_only: bool = False,
                  rc_only: bool = False) -> list[str]:
    argv = [str(_powershell()), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
            str(ctx.repo / "ops" / "register-tasks.ps1"), "-HubDir", str(ctx.data_dir)]
    if uninstall:
        argv.append("-Unregister")
    if hub_only:
        argv.append("-HubOnly")
    if rc_only:
        argv.append("-RCOnly")
    if dry_run:
        argv.append("-DryRun")
    return argv


_HUBDIR_ARG = re.compile(r'(?i)(?:^|\s)-HubDir\s+(?:"([^"]*)"|(\S+))')


def task_owner(ctx: Ctx, name: str, script: Path) -> str:
    """Whose scheduled task `name` is, from its action (one read-only `schtasks /query`):
    "none" (no such task), "this" (it starts `script` of this checkout for this data dir),
    "other" (another checkout or data dir) or "unknown" (Task Scheduler did not answer).
    A task without -HubDir runs on the real home folder's .claude-hub (Windows starts it with the
    account's own USERPROFILE), so it is "this" only when that is this data dir: never for the
    data dir of a trial run under --home, whatever it is called."""
    r = _run(["schtasks.exe", "/query", "/tn", name, "/xml"], timeout=30)
    if r.rc in (124, 126, 127):
        return "unknown"
    if r.rc != 0:
        return "none"
    import html
    text = r.out.replace("\x00", "")         # the XML may come as UTF-16
    words = " ".join(html.unescape(m) for m in re.findall(r"<(?:Command|Arguments)>(.*?)</(?:Command|Arguments)>",
                                                         text, re.S))
    if _fwd(script).lower() not in _fwd(words).lower():
        return "other"
    m = _HUBDIR_ARG.search(words)
    if m:
        return "this" if _same_path((m.group(1) or m.group(2)).strip(), ctx.data_dir) else "other"
    return "this" if ctx.default_data_dir else "other"


def run_tasks(ctx: Ctx, cfg, *, uninstall: bool = False, dry_run: bool = False, hub_only: bool = False,
              rc_only: bool = False, force: bool = False, indent: str = "") -> int:
    """ops\\register-tasks.ps1 registers (or removes) the tasks; with -DryRun it only prints them.

    A task of the same name that starts another Claude Hub (another checkout, or another data dir)
    is never replaced or removed (unless `force`): its part is left out and the result is 1."""
    refused = []
    if not dry_run and not force:
        names = task_names(cfg)
        scripts = {"hub": ctx.repo / "ops" / "start-hub.ps1", "rc": ctx.repo / "ops" / "start-rc.ps1"}
        for key in ("hub", "rc"):
            if (key == "hub" and rc_only) or (key == "rc" and hub_only):
                continue
            own = task_owner(ctx, names[key], scripts[key])
            if own in ("other", "unknown"):
                refused.append(key)
                if own == "other":
                    say("%sTask %s starts another Claude Hub (another checkout or data dir): left alone." % (
                        indent, names[key]))
                    say("%s    Give this hub other task names (init --task-name X --rc-task-name Y), or use --force."
                        % indent)
                else:
                    say("%sTask %s: Task Scheduler did not answer, so it is left alone." % (indent, names[key]))
        if "hub" in refused:
            rc_only = True
        if "rc" in refused:
            hub_only = True
        if hub_only and rc_only:
            return 1
    argv = tasks_command(ctx, uninstall=uninstall, dry_run=dry_run, hub_only=hub_only, rc_only=rc_only)
    r = _run(argv, timeout=180, cwd=ctx.repo)
    for line in (r.out + ("\n" + r.err if r.err.strip() else "")).splitlines():
        if line.strip():
            say(indent + line.rstrip())
    if r.rc in (126, 127):
        say("%sERROR: Windows PowerShell was not found at %s" % (indent, _powershell()))
    if not dry_run and r.rc not in (124, 126, 127):
        # Recorded so that uninstall.ps1 asks Task Scheduler about these tasks only, and only
        # when setup registered them (a run with -NoTasks never touches Task Scheduler).
        out = r.out.replace("\r\n", "\n")
        registered = set(re.findall(r"^Registered task (.+?) \(", out, re.M))
        gone = set(re.findall(r"^Removed task (.+?)(?: \([^()]*\))?\.$", out, re.M)) | \
            set(re.findall(r"^Task (.+?) (?:is )?not registered\.$", out, re.M))
        names = task_names(cfg)
        if uninstall:                           # not ours: nothing of setup's to remember either
            gone |= {names[k] for k in refused}
        state = load_state(ctx)
        before = json.dumps(state, sort_keys=True)
        for key, name in names.items():
            if key not in ("hub", "rc"):
                continue
            if name in registered:
                state["tasks"][key] = name
            elif name in gone:
                state["tasks"].pop(key, None)   # a task that was refused keeps its record as it was
        if json.dumps(state, sort_keys=True) != before:
            save_state(ctx, state)
    return 0 if r.rc == 0 and not refused else 1


def cmd_tasks(ctx: Ctx, args) -> int:
    cfg = read_config(ctx)
    uninstall = args.action == "uninstall"
    say(("Removing" if uninstall else "Registering") + " the scheduled tasks" + (" (dry run)" if args.dry_run else ""))
    return run_tasks(ctx, cfg, uninstall=uninstall, dry_run=args.dry_run, hub_only=args.hub_only,
                     rc_only=args.rc_only, force=args.force, indent="  ")


def task_state(name: str) -> str:
    r = _run(["schtasks.exe", "/query", "/tn", name], timeout=30)
    if r.rc == 0:
        return "registered"
    return "unknown" if r.rc in (124, 126, 127) else "missing"


# ---------------------------------------------------------------------------------------------
# briefing: CLAUDE.md for each Remote Control folder
# ---------------------------------------------------------------------------------------------
def template_path(ctx: Ctx) -> Path:
    return ctx.repo / "templates" / "duet-briefing.md"


def other_profiles_table(cfg, me) -> str:
    """{{OTHER_PROFILES}}: a markdown table of every profile but `me`."""
    others = [p for p in cfg.profiles if p.id != me.id]
    if not others:
        return "(none: this is the only profile)"
    rows = ["| Profile | Account | Config folder | Hub may start sessions | Remote Control server |",
            "|---|---|---|---|---|"]
    for p in others:
        folder = "`%s`" % p.config_dir
        if p.env_unset:
            folder += " (standard folder: leave CLAUDE_CONFIG_DIR unset)"
        rc = 'yes ("%s hub")' % p.id if p.remote_control else "no"
        rows.append("| `%s` | %s | %s | %s | %s |" % (p.id, p.account or "-", folder, _yn(p.dispatch), rc))
    return "\n".join(rows)


def render_briefing(template: str, cfg, profile, ctx: Ctx, assume_venv: bool = False) -> str:
    """The template with every {{PLACEHOLDER}} filled in for one profile."""
    values = {
        "PROFILE": profile.id, "ACCOUNT": profile.account, "PC_NAME": cfg.pc_name,
        "PERMISSION_MODE": cfg.permission_mode, "REPO_ROOT": str(ctx.repo), "DATA_DIR": str(ctx.data_dir),
        "HUB_URL": hub_url(cfg), "OTHER_PROFILES": other_profiles_table(cfg, profile),
        "PYTHON": str(ctx.python(assume_venv=assume_venv)),
    }
    unknown = sorted(set(re.findall(r"\{\{([A-Za-z0-9_]+)\}\}", template)) - set(values))
    if unknown:
        raise SetupError("templates/duet-briefing.md uses placeholders setup does not know: "
                         + ", ".join("{{%s}}" % u for u in unknown))
    text = re.sub(r"\{\{([A-Z0-9_]+)\}\}", lambda m: values[m.group(1)], template.replace("\r\n", "\n"))
    return "\n".join(line.rstrip() for line in text.split("\n")).rstrip("\n") + "\n"


def _briefing_file(body: str) -> str:
    head = ("<!-- Written by Claude Hub setup (python -m hub.setup briefing) from templates/duet-briefing.md. "
            "Setup writes this file again, so don't edit it: notes about this PC belong in ABOUT-THIS-PC.md "
            "next to it. %s %s -->" % (BRIEFING_MARK, _sha(body.encode("utf-8"))))
    return head + "\n" + body


def briefing_state(path: Path) -> str:
    """missing | generated (as setup wrote it) | edited (changed by hand, or not setup's)"""
    try:
        text = path.read_text(encoding="utf-8-sig").replace("\r\n", "\n")
    except FileNotFoundError:
        return "missing"
    except (OSError, ValueError):
        return "edited"
    head, _, body = text.partition("\n")
    m = re.search(re.escape(BRIEFING_MARK) + r"\s*([0-9a-f]{64})", head)
    return "generated" if m and m.group(1) == _sha(body.encode("utf-8")) else "edited"


def run_briefing(ctx: Ctx, cfg, *, dry_run: bool = False, remove: bool = False, only=None,
                 assume_venv: bool = False, indent: str = "") -> int:
    if remove:                                # also where Duet was connected before and is not now
        created_now = [Path(d) for d in load_state(ctx)["created_dirs"] if isinstance(d, str)]
        profiles = [p for p in cfg.profiles if (only is None or p.id in only) and (
            p.remote_control or briefing_state(Path(p.rc_dir) / BRIEFING_NAME) != "missing"
            or any(_inside(Path(p.rc_dir), d) for d in created_now))]
    else:
        profiles = [p for p in cfg.remote_control_profiles() if only is None or p.id in only]
    if not profiles:
        say("%sClaude Duet is not connected for any profile (remote_control is false everywhere): nothing to do"
            % indent)
        return 0
    template = ""
    if not remove:
        try:
            template = template_path(ctx).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as e:
            raise SetupError("can't read the briefing template %s: %s" % (template_path(ctx), e)) from None
    stamp = _stamp()
    setup_state = load_state(ctx)
    created = [str(d) for d in setup_state["created_dirs"] if isinstance(d, str)]
    created_before = list(created)
    for p in profiles:
        target = Path(p.rc_dir) / BRIEFING_NAME
        state = briefing_state(target)
        say("%s%s: %s" % (indent, p.id, target))
        if remove:
            if state == "missing":
                say("%s    not there" % indent)
            elif state == "edited":
                say("%s    left in place: it was edited by hand (or is not setup's)" % indent)
            elif dry_run:
                say("%s    would delete it (unchanged since setup wrote it)" % indent)
            else:
                target.unlink()
                say("%s    deleted" % indent)
            # Folders setup created for it go too, when nothing else is in them.
            for d in sorted((c for c in created if _inside(Path(p.rc_dir), Path(c))), key=len, reverse=True):
                if dry_run:
                    say("%s    would remove the folder %s if it is empty then (setup created it)" % (indent, d))
                    continue
                if _rmdir_empty(Path(d)):
                    say("%s    removed the empty folder %s (setup created it)" % (indent, d))
                if not Path(d).exists():
                    created.remove(d)
            continue
        new = _briefing_file(render_briefing(template, cfg, p, ctx, assume_venv))
        try:
            same = state != "missing" and target.read_text(encoding="utf-8-sig").replace("\r\n", "\n") == new
        except (OSError, ValueError):
            same = False
        if same:
            say("%s    already up to date" % indent)
            continue
        if dry_run:
            say("%s    would write the briefing (%d lines)%s" % (
                indent, new.count("\n"),
                "; the current file was edited by hand, so a backup copy is kept first" if state == "edited" else ""))
            continue
        for d in _missing_dirs(target.parent):
            if str(d) not in created:
                created.append(str(d))
        target.parent.mkdir(parents=True, exist_ok=True)
        if state == "edited":
            say("%s    the current file was edited by hand: backup %s" % (indent, _backup(target, stamp)))
        _atomic_write(target, new.encode("utf-8"))
        say("%s    written (%d lines)" % (indent, new.count("\n")))
    if not dry_run and created != created_before:
        setup_state["created_dirs"] = created
        save_state(ctx, setup_state)
    return 0


def _missing_dirs(folder: Path) -> list[Path]:
    """`folder` and those of its parents that don't exist yet (what mkdir(parents=True) creates)."""
    out = []
    cur = Path(folder)
    while not cur.exists() and cur.parent != cur:
        out.append(cur)
        cur = cur.parent
    return out


def _inside(folder: Path, path: Path) -> bool:
    """True when `path` is `folder` or one of its parents (a folder created for `folder`)."""
    f, p = _norm(folder), _norm(path)
    return f == p or f.startswith(p + os.sep)


def _rmdir_empty(folder: Path) -> bool:
    try:
        folder.rmdir()                        # only ever succeeds on an empty folder
        return True
    except OSError:
        return False


def cmd_briefing(ctx: Ctx, args) -> int:
    cfg = read_config(ctx)
    only = _ids_arg(args.profiles, cfg.profile_ids(), "--profiles")
    say(("Removing" if args.remove else "Writing") + " the Duet briefings" + (" (dry run)" if args.dry_run else ""))
    return run_briefing(ctx, cfg, dry_run=args.dry_run, remove=args.remove, only=only, indent="  ")


# ---------------------------------------------------------------------------------------------
# export: config values for the PowerShell scripts
# ---------------------------------------------------------------------------------------------
def export(ctx: Ctx, cfg=None) -> dict:
    """Everything setup.ps1 / uninstall.ps1 need to know, as plain JSON values. No secrets:
    the tokens and the passcode hash are never part of it."""
    raw = read_raw(ctx)
    cfg = cfg or read_config(ctx)
    cap = cfg.extra.get("rc_capacity")
    gdir = guard_dir(cfg)
    state = load_state(ctx)
    return {
        "initialized": has_profiles(raw),
        "repo_root": str(ctx.repo), "home": str(ctx.home), "data_dir": str(ctx.data_dir),
        "data_dir_is_default": ctx.default_data_dir,
        "config_path": str(ctx.config_path), "log_dir": str(ctx.data_dir / "logs"),
        "python": str(ctx.python()), "pythonw": str(ctx.python(windowless=True)),
        "port": cfg.port, "hub_url": hub_url(cfg), "pc_name": cfg.pc_name,
        "preset": preset_of(cfg), "permission_mode": cfg.permission_mode,
        "passcode_set": bool(cfg.passcode_hash),
        "tasks": task_names(cfg),
        "rc_capacity": cap if isinstance(cap, int) and not isinstance(cap, bool) and 1 <= cap <= 32
        else DEFAULT_RC_CAPACITY,
        "guard": {"needed": cfg.bypass, "settings": str(guard_settings(cfg)), "dir": str(gdir),
                  "paths_file": str(gdir / "guard-paths.json"), "installed": guard_installed(cfg),
                  "owner": guard_owner(ctx, cfg), "up_to_date": guard_up_to_date(ctx, cfg),
                  "protect": protected_paths(ctx, cfg)},
        # What setup changed on this PC (setup-state.json), for uninstall.ps1.
        "installed": {"settings_files": sorted(str(e.get("path")) for e in state["settings"].values()
                                               if isinstance(e, dict) and e.get("path")),
                      "tasks": {k: v for k, v in state["tasks"].items() if isinstance(v, str)},
                      "created_dirs": [d for d in state["created_dirs"] if isinstance(d, str)]},
        "drive_reports_enabled": cfg.drive_reports_enabled,
        "drive_reports_dir": str(cfg.drive_reports_dir) if cfg.drive_reports_dir else None,
        "profiles": [dict(p.to_json(), settings=str(settings_path(p))) for p in cfg.profiles],
        "rc_profiles": [p.id for p in cfg.remote_control_profiles()],
        "problems": list(cfg.problems),
    }


def cmd_export(ctx: Ctx, args) -> int:
    say(json.dumps(export(ctx), indent=2))
    return 0


# ---------------------------------------------------------------------------------------------
# plan: every change setup would make, before any is made
# ---------------------------------------------------------------------------------------------
def cmd_plan(ctx: Ctx, args) -> int:
    want = desired_config(ctx, args)
    cfg = want["cfg"]
    say("Claude Hub setup plan. Nothing is changed by this listing.")
    say()
    lines = describe_config(ctx, want)
    say("1. " + lines[0])
    for line in lines[1:]:
        say(" " + line)
    say()
    say("2. Claude settings: the hub's hooks" + (" and one key for running without prompts" if cfg.bypass else "")
        + " (every other key and hook stays as it is)")
    rc = run_hooks(ctx, cfg, dry_run=True, assume_venv=True, indent="   ")
    say()
    say("3. MCP server %s for Claude Code (user scope), so sessions get the hub's tools" % MCP_NAME)
    run_mcp(ctx, cfg, dry_run=True, assume_venv=True, indent="   ")
    say()
    rcp = cfg.remote_control_profiles()
    if getattr(args, "no_tasks", False):
        why = "a trial run on another home folder registers none" if is_trial(ctx) else "-NoTasks"
        say("4. Scheduled tasks: none (%s). Start the hub yourself with ops\\start-hub.ps1%s" % (why, hubdir_arg(ctx))
            + (" and the Remote Control servers with ops\\start-rc.ps1%s" % hubdir_arg(ctx) if rcp else ""))
    else:
        say("4. Scheduled tasks: start at logon, run as you, hidden, not elevated")
        for t in task_specs(ctx, cfg):
            say("   %-18s %s%s (logon + %s): %s" % (t["name"], t["script"], hubdir_arg(ctx), t["delay"], t["what"]))
    n = 5
    if rcp:
        say()
        say("%d. Claude Duet: a Remote Control folder per connected profile, each with a briefing (%s)"
            % (n, BRIEFING_NAME))
        run_briefing(ctx, cfg, dry_run=True, assume_venv=True, indent="   ")
        say("   The servers run in %s mode. Setup does not answer Claude Code's trust question for" % cfg.permission_mode)
        say("   these folders: afterwards it prints the one command to run per account.")
        n += 1
    if cfg.bypass:
        prot = protected_paths(ctx, cfg)
        say()
        say("%d. Duet guard: asks for administrator rights once (a Windows prompt)" % n)
        say("   installs guard.ps1, blocked-domains.txt, duet-settings.json and guard-paths.json into")
        say("   %s (only administrators can write there)" % guard_dir(cfg))
        say("   it protects: %s" % prot["repo_root"])
        say("                %s" % prot["data_dir"])
        for d in prot["rc_dirs"]:
            say("                %s" % d)
        own = guard_owner(ctx, cfg)
        if own == "this":
            say("   It is installed there already for this hub: installed again only if these folders changed.")
        elif own == "other":
            say("   A guard that protects another Claude Hub (or an older one) is installed there already:")
            say("   setup does not replace it, so this hub goes back to the careful preset (auto mode).")
        say("   If the guard can't be installed, setup goes back to the careful preset (auto mode).")
        n += 1
    say()
    if getattr(args, "no_start", False):
        say("%d. Start: nothing is started (-NoStart)" % n)
    else:
        say("%d. Start: the hub on %s%s" % (
            n, hub_url(cfg), (", and the Remote Control server for " + ", ".join(p.id for p in rcp)) if rcp else ""))
    return rc


# ---------------------------------------------------------------------------------------------
# status, doctor, next-steps
# ---------------------------------------------------------------------------------------------
def hub_alive(port: int) -> bool:
    """True when a hub answers on this PC's port (one local request, 2 s)."""
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open("http://127.0.0.1:%d/api/health" % port, timeout=2) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001 - refused, timed out, not a hub
        return False


def _settings_state(ctx: Ctx, cfg, profile, hook: dict) -> dict:
    """What a profile's settings.json holds of the hub's: hooks, the preset's key, and whether
    Claude Code's bypass warning was accepted there (only asked when sessions run in bypass)."""
    path = settings_path(profile)
    out = {"path": str(path), "hooks": "missing", "keys": {}, "bypass_accepted": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
    except (OSError, ValueError):
        out["hooks"] = "unreadable"
        return out
    if isinstance(data, dict):
        out["hooks"] = hook_state(data, hook, ctx.repo)
        keys = wanted_keys(cfg, profile)
        out["keys"] = {k: data.get(k, _MISSING) == v for k, v in keys.items()}
        if keys:
            out["bypass_accepted"] = data.get(ACCEPT_KEY) is True
    return out


def _account_lines(profile, ctx: Ctx | None = None) -> list[str]:
    """The PowerShell lines that make a window run claude under a profile's account. The standard
    folder is the one of the window's home folder, so a trial home has to be named first."""
    if not profile.env_unset:
        return ["$env:CLAUDE_CONFIG_DIR = '%s'" % profile.config_dir]
    lines = ["$env:USERPROFILE = '%s'" % ctx.home] if ctx is not None and is_trial(ctx) else []
    return lines + ["Remove-Item Env:CLAUDE_CONFIG_DIR -ErrorAction SilentlyContinue"]


def _claude_here(profile, command: str, ctx: Ctx | None = None) -> str:
    """One PowerShell line that runs `command` under a profile's account."""
    return "; ".join(_account_lines(profile, ctx) + [command])


def status(ctx: Ctx, probe: bool = True) -> dict:
    raw = read_raw(ctx)
    cfg = read_config(ctx)
    hook = hub_hook(hook_argv(ctx))
    names = task_names(cfg)
    rcp = cfg.remote_control_profiles()
    out = {
        "initialized": has_profiles(raw), "config_path": str(ctx.config_path),
        "preset": preset_of(cfg), "permission_mode": cfg.permission_mode, "hub_url": hub_url(cfg),
        "passcode_set": bool(cfg.passcode_hash), "profiles": [],
        "duet": [p.id for p in rcp],
        "guard": {"needed": cfg.bypass, "installed": guard_installed(cfg), "dir": str(guard_dir(cfg))},
        "tasks": {}, "hub_running": None, "problems": list(cfg.problems),
    }
    for p in cfg.profiles:
        s = _settings_state(ctx, cfg, p, hook)
        out["profiles"].append({
            "id": p.id, "config_dir": str(p.config_dir), "account": p.account, "dispatch": p.dispatch,
            "remote_control": p.remote_control, "rc_dir": str(p.rc_dir) if p.remote_control else None,
            "hooks": s["hooks"], "settings_keys": s["keys"], "bypass_accepted": s["bypass_accepted"],
            "mcp": mcp_state(p),
            "briefing": briefing_state(Path(p.rc_dir) / BRIEFING_NAME) if p.remote_control else None})
    if probe:
        out["tasks"][names["hub"]] = task_state(names["hub"])
        if rcp:
            out["tasks"][names["rc"]] = task_state(names["rc"])
        out["hub_running"] = hub_alive(cfg.port)
    return out


def cmd_status(ctx: Ctx, args) -> int:
    st = status(ctx, probe=not args.no_probe)
    if args.json:
        say(json.dumps(st, indent=2))
        return 0
    if not st["initialized"]:
        say("Claude Hub is not set up here yet (no profiles in %s). Run setup.ps1%s." % (st["config_path"], script_args(ctx)))
    say("Config: %s" % st["config_path"])
    say("Preset: %s (sessions the hub starts: %s)" % (st["preset"], st["permission_mode"]))
    running = {True: "running", False: "not running", None: "not checked"}[st["hub_running"]]
    say("Hub: %s, %s%s" % (st["hub_url"], running,
                           "" if st["passcode_set"] else "  [no passcode yet: %s]" % hub_cli(ctx, "passcode")))
    for name, state in st["tasks"].items():
        say("Scheduled task %s: %s" % (name, state))
    say("Claude Duet: " + ("connected for " + ", ".join(st["duet"]) if st["duet"] else "not connected"))
    if st["guard"]["needed"]:
        say("Duet guard: %s (%s)" % ("installed" if st["guard"]["installed"] else
                                     "NOT installed, so the sessions the hub starts and the Remote Control "
                                     "sessions run in auto mode", st["guard"]["dir"]))
    say("Profiles:")
    for p in st["profiles"]:
        say("  %-12s %s  %s" % (p["id"], p["config_dir"], p["account"] or ""))
        bits = ["hooks: " + p["hooks"], "MCP server: " + p["mcp"]]
        for k, ok in p["settings_keys"].items():
            bits.append("%s: %s" % (k, "set" if ok else "NOT set"))
        if p["bypass_accepted"] is False:
            bits.append("bypass warning: not accepted yet (see next-steps)")
        if p["remote_control"]:
            bits.append("Remote Control: %s, briefing %s" % (p["rc_dir"], p["briefing"]))
        say("  %-12s %s" % ("", " | ".join(bits)))
    for msg in st["problems"]:
        say("config.json problem: " + msg)
    return 0


def _tailscale() -> list[str]:
    import shutil
    found = shutil.which("tailscale.exe")
    if found:
        return [found]
    cand = Path(os.environ.get("ProgramFiles") or r"C:\Program Files") / "Tailscale" / "tailscale.exe"
    return [str(cand)] if cand.is_file() else []


def doctor(ctx: Ctx, prereq_only: bool = False, auth: bool = True, probe: bool = True) -> list[dict]:
    """A list of checks: {"name", "state": ok | missing | optional | todo, "text", "fix"}.
    "missing" is something the hub can't work without; "todo" is a setup step not done yet."""
    checks: list[dict] = []

    def add(name, state, text, fix=""):
        checks.append({"name": name, "state": state, "text": text, "fix": fix})

    # ---- what must be on the PC
    add("windows", "ok" if os.name == "nt" else "missing",
        "Windows" if os.name == "nt" else "this version of Claude Hub only runs on Windows 10 / 11")
    v = sys.version_info[:3]
    vs = "%d.%d.%d" % v
    if v[:2] < PY_MIN:
        add("python", "missing", "Python %s is too old" % vs,
            "Install Python %d.%d or newer from python.org, then run setup.ps1 again." % PY_MIN)
    elif v[:2] > PY_TESTED_MAX:
        add("python", "ok", "Python %s (newer than the versions tested, %d.%d to %d.%d; it should work)"
            % ((vs,) + PY_MIN + PY_TESTED_MAX))
    else:
        add("python", "ok", "Python %s" % vs)
    has_ps = _powershell().is_file()
    add("powershell", "ok" if has_ps else "missing",
        "Windows PowerShell 5.1" if has_ps else "Windows PowerShell was not found at %s" % _powershell(),
        "" if has_ps else "Windows PowerShell 5.1 is part of Windows 10 / 11: repair the Windows installation.")
    venv = ctx.repo / ".venv" / "Scripts" / "python.exe"
    add("venv", "ok" if venv.is_file() else "todo",
        ".venv in the checkout" if venv.is_file() else "no .venv in %s yet" % ctx.repo,
        "" if venv.is_file() else "Run setup.ps1: it creates .venv and installs what the hub needs.")
    import importlib.util
    lacking = [m for m in ("duckdb", "fastapi", "uvicorn", "mcp", "httpx") if importlib.util.find_spec(m) is None]
    add("packages", "todo" if lacking else "ok",
        ("Python packages not installed: " + ", ".join(lacking)) if lacking else "Python packages installed",
        "Run setup.ps1, or: .venv\\Scripts\\python.exe -m pip install -r requirements.txt" if lacking else "")
    if probe:
        ci = claude_info()
        if not ci["found"]:
            add("claude", "missing", "the Claude Code command `claude` was not found",
                "Install Claude Code (https://claude.com/claude-code), start `claude` once and sign in.")
        elif _version(ci["version"]) < CLAUDE_MIN:
            add("claude", "missing", "Claude Code %s is too old (the hub needs %s or newer)" % (
                ci["version"], ".".join(str(n) for n in CLAUDE_MIN)), "Update it: claude update")
        else:
            add("claude", "ok", "Claude Code %s" % ci["version"])
        ts = _tailscale()
        if not ts:
            add("tailscale", "optional", "Tailscale is not installed: the hub works on this PC, but not from your phone",
                "Optional: install Tailscale (https://tailscale.com/download), sign in, then run ops\\tailscale-serve.ps1")
        else:
            r = _run(ts + ["status", "--json"], timeout=20)
            name = ""
            try:
                data = json.loads(r.out)
                if data.get("BackendState") == "Running":
                    name = str((data.get("Self") or {}).get("DNSName") or "").rstrip(".")
            except (ValueError, AttributeError):
                pass
            if name:
                add("tailscale", "ok", "Tailscale is connected: this PC is %s" % name)
            else:
                add("tailscale", "optional", "Tailscale is installed but not connected",
                    "Optional: open Tailscale and sign in, then run ops\\tailscale-serve.ps1 for phone access.")
    if prereq_only:
        return checks

    # ---- what setup does
    raw = read_raw(ctx)
    cfg = read_config(ctx)
    if not has_profiles(raw):
        add("config", "todo", "the hub is not set up yet (no profiles in %s)" % ctx.config_path,
            "Run setup.ps1%s." % script_args(ctx))
        return checks
    add("config", "ok", "config.json: preset %s, %d profile(s): %s" % (
        preset_of(cfg), len(cfg.profiles), cfg.profiles_help()))
    for msg in cfg.problems:
        add("config", "missing", "config.json: " + msg, "Fix that entry in %s." % ctx.config_path)
    hook = hub_hook(hook_argv(ctx))
    found = {}
    if auth and probe:
        with ThreadPoolExecutor(max_workers=min(4, len(cfg.profiles))) as ex:
            found = dict(zip([p.id for p in cfg.profiles],
                             ex.map(lambda p: ask_auth(p.config_dir, p.env_unset), cfg.profiles)))
    eargs, sargs = engine_args(ctx), script_args(ctx)      # so that each command means this run's folders
    setup_py = ".venv\\Scripts\\python.exe -m hub.setup"
    for p in cfg.profiles:
        tag = "profile %s" % p.id
        if not Path(p.config_dir).is_dir():
            add(tag, "missing", "%s: the folder %s does not exist" % (tag, p.config_dir),
                "Correct config_dir in %s, or take the profile out." % ctx.config_path)
            continue
        info = found.get(p.id)
        if info and info["logged_in"] is False:
            add(tag, "missing", "%s: not signed in" % tag,
                "Sign in: run  %s  and use /login." % _claude_here(p, "claude", ctx))
        elif info and info["logged_in"]:
            add(tag, "ok", "%s: signed in%s" % (tag, " as " + info["account"] if info["account"] else ""))
        s = _settings_state(ctx, cfg, p, hook)
        if s["hooks"] == "installed":
            add(tag, "ok", "%s: hooks installed" % tag)
        else:
            add(tag, "todo", "%s: hooks %s in %s" % (tag, s["hooks"], s["path"]), "Run: %s hooks install%s" % (setup_py, eargs))
        for k, ok in s["keys"].items():
            if not ok:
                add(tag, "todo", '%s: "%s" is not set in settings.json (it %s)' % (tag, k, KEY_WHY.get(k, "is needed")),
                    "Run: %s hooks install%s" % (setup_py, eargs))
        if s["bypass_accepted"] is False:
            add(tag, "todo", "%s: Claude Code's warning about running without permission prompts was not accepted "
                "yet, so background sessions can't start that way" % tag,
                "Run  %s  once, accept the warning, then /exit."
                % _claude_here(p, "claude --permission-mode bypassPermissions", ctx))
        m = mcp_state(p)
        add(tag, "ok" if m == "registered" else "todo",
            "%s: MCP server %s %s" % (tag, MCP_NAME, m if m != "unknown" else "could not be checked"),
            "" if m == "registered" else "Run: %s mcp install%s" % (setup_py, eargs))
        if p.remote_control:
            b = briefing_state(Path(p.rc_dir) / BRIEFING_NAME)
            add(tag, "ok" if b == "generated" else "todo",
                "%s: Remote Control folder %s, briefing %s" % (tag, p.rc_dir, b),
                "" if b == "generated" else "Run: %s briefing%s" % (setup_py, eargs))
    if cfg.bypass:
        ok = guard_installed(cfg)
        add("guard", "ok" if ok else "todo",
            "Duet guard installed in %s" % guard_dir(cfg) if ok else
            "the Duet guard is not installed: the sessions the hub starts and the Remote Control sessions "
            "run in auto mode (never without prompts and without the guard)",
            "" if ok else "Run setup.ps1%s -Preset full again (it asks for administrator rights once), "
                          "or make auto mode the choice with setup.ps1%s -Preset careful" % (sargs, sargs))
    add("passcode", "ok" if cfg.passcode_hash else "todo",
        "passcode for the phone / web page is set" if cfg.passcode_hash else "no passcode for the phone / web page yet",
        "" if cfg.passcode_hash else "Run: %s" % hub_cli(ctx, "passcode"))
    if probe:
        names = task_names(cfg)
        wanted = [names["hub"]] + ([names["rc"]] if cfg.remote_control_profiles() else [])
        for name in wanted:
            st = task_state(name)
            add("task", "ok" if st == "registered" else "todo", "scheduled task %s: %s" % (name, st),
                "" if st == "registered" else "Run: %s tasks install%s" % (setup_py, eargs))
        alive = hub_alive(cfg.port)
        add("hub", "ok" if alive else "todo",
            "the hub answers on %s" % hub_url(cfg) if alive else "the hub is not running on %s" % hub_url(cfg),
            "" if alive else "Start it: %s   (log: %s)" % (
                _start_hint(ctx, "hub", "start-hub.ps1"), ctx.data_dir / "logs" / "hub.log"))
    return checks


def cmd_doctor(ctx: Ctx, args) -> int:
    checks = doctor(ctx, prereq_only=args.prereq, auth=not args.no_auth, probe=not args.no_probe)
    if args.json:
        say(json.dumps(checks, indent=2))
    else:
        label = {"ok": "[ok]      ", "missing": "[MISSING] ", "optional": "[optional]", "todo": "[to do]   "}
        for c in checks:
            say("%s %s" % (label[c["state"]], c["text"]))
            if c["fix"]:
                say("           -> %s" % c["fix"])
        bad = [c for c in checks if c["state"] == "missing"]
        todo = [c for c in checks if c["state"] == "todo"]
        say()
        if bad:
            say("%d thing(s) missing. Fix them, then run setup.ps1 again." % len(bad))
        elif todo:
            say("Nothing is missing. %d setup step(s) still to do (see above)." % len(todo))
        else:
            say("Everything the hub needs is in place.")
    return 1 if any(c["state"] == "missing" for c in checks) else 0


def _start_hint(ctx: Ctx, key: str, script: str) -> str:
    """The PowerShell line that starts the hub ("hub") or the Remote Control servers ("rc") of
    this run: its scheduled task when setup registered one (setup-state.json), else the script
    itself, for this data dir."""
    name = load_state(ctx)["tasks"].get(key)
    if name:
        return "Start-ScheduledTask '%s'" % name
    return 'powershell -ExecutionPolicy Bypass -File "%s"%s' % (ctx.repo / "ops" / script, hubdir_arg(ctx))


def cmd_next_steps(ctx: Ctx, args) -> int:
    """What is left for the user to do by hand, in plain words. Setup never answers one of Claude
    Code's own prompts, so those are listed here with the command to run."""
    cfg = read_config(ctx)
    py = ctx.python()
    ops = ctx.repo / "ops"
    hook = hub_hook(hook_argv(ctx))
    say("Next steps")
    n = 1
    if not cfg.passcode_hash:
        say("%d. Set the passcode for the hub's page (only you, at this PC):" % n)
        say("       %s" % hub_cli(ctx, "passcode"))
        n += 1
    say("%d. Open the hub on this PC: %s" % (n, hub_url(cfg)))
    n += 1
    say("%d. Phone (optional): install Tailscale on this PC and on the phone, sign in to the same Tailscale" % n)
    say("   account on both, then run this. It prints the https address to open on the phone:")
    say('       powershell -ExecutionPolicy Bypass -File "%s"%s' % (ops / "tailscale-serve.ps1", hubdir_arg(ctx)))
    n += 1
    rcp = cfg.remote_control_profiles()
    if rcp:
        say("%d. Claude Duet: once per connected account, open a terminal and run the lines below." % n)
        say("   Claude Code asks whether it may trust the folder and whether to enable Remote Control:")
        say("   answer yes to both, then press Ctrl+C. Setup can't answer these for you.")
        for p in rcp:
            say("     %s:" % p.id)
            for line in _account_lines(p, ctx):
                say("       %s" % line)
            say("       Set-Location '%s'" % p.rc_dir)
            say("       claude remote-control")
        say("   Then restart the servers:")
        say('       powershell -ExecutionPolicy Bypass -File "%s" -Stop%s' % (ops / "start-rc.ps1", hubdir_arg(ctx)))
        say("       %s" % _start_hint(ctx, "rc", "start-rc.ps1"))
        if not load_state(ctx)["tasks"].get("rc"):
            say("   (No scheduled task was registered for them in this run, so that window is their supervisor:")
            say("   they run until it is closed.)")
        say("   How to use it from Duet: docs\\DUET.md")
        n += 1
    else:
        say("%d. Claude Duet (optional): connect it with  setup.ps1%s -Duet <profile ids>  (see docs\\DUET.md)."
            % (n, script_args(ctx)))
        n += 1
    if cfg.bypass:
        todo = [p for p in cfg.profiles if _settings_state(ctx, cfg, p, hook)["bypass_accepted"] is False]
        if todo:
            say("%d. Running without permission prompts: Claude Code shows a warning the first time. Accept it" % n)
            say("   once per account (then type /exit); until then background sessions can't start that way:")
            for p in todo:
                say("       %s" % _claude_here(p, "claude --permission-mode bypassPermissions", ctx))
            n += 1
        if not guard_installed(cfg):
            say("%d. The Duet guard is NOT installed, so the sessions the hub starts and the Remote Control" % n)
            say("   sessions run in auto mode. Run setup.ps1%s -Preset full again and allow the administrator"
                % script_args(ctx))
            say("   prompt, or make auto mode the choice with setup.ps1%s -Preset careful." % script_args(ctx))
            n += 1
    say("%d. Check any time: & \"%s\" -m hub.setup doctor%s" % (n, py, engine_args(ctx)))
    return 0


# ---------------------------------------------------------------------------------------------
# command line
# ---------------------------------------------------------------------------------------------
def _add_init_options(p) -> None:
    p.add_argument("--preset", choices=PRESETS,
                   help="careful: sessions run in auto mode (default the first time). "
                        "full: no permission prompts, under the Duet guard")
    p.add_argument("--duet", metavar="IDS",
                   help="connect Claude Duet: the profiles that get a Remote Control server (ids, all or none)")
    p.add_argument("--profiles", metavar="IDS",
                   help="exactly these accounts (ids as `detect` shows them, comma separated). The ones left out "
                        "stay out on later runs too, until one is named again; all: every account again")
    p.add_argument("--add", action="append", metavar="ID=FOLDER", help="a Claude config folder outside the home folder")
    p.add_argument("--all", action="store_true", help="also take config folders that are not signed in")
    p.add_argument("--chrome", metavar="IDS", help="profiles whose sessions start with --chrome: ids, all or none")
    p.add_argument("--no-dispatch", metavar="IDS", help="profiles the hub must not start sessions under: ids or none")
    p.add_argument("--rc-root", metavar="FOLDER", help="parent of new Remote Control folders (default <home>\\claude-hub-rc)")
    p.add_argument("--port", type=int, help="the hub's port on 127.0.0.1 (default 8787)")
    p.add_argument("--pc-name", help="the name of this PC in reports (default: the Windows name)")
    p.add_argument("--task-name", help="name of the hub's scheduled task (default ClaudeHub)")
    p.add_argument("--rc-task-name", help="name of the Remote Control scheduled task (default ClaudeHubRC)")
    p.add_argument("--drive-reports", metavar="auto|off|FOLDER",
                   help="write status reports into a Google Drive folder (auto: find My Drive)")
    p.add_argument("--no-auth", action="store_true", help="don't ask `claude auth status` who is signed in")


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--home", default=argparse.SUPPRESS, metavar="FOLDER",
                        help="use this home folder instead of %%USERPROFILE%% (for a trial run)")
    common.add_argument("--data-dir", default=argparse.SUPPRESS, metavar="FOLDER",
                        help="the hub's data dir (default <home>\\.claude-hub, or CLAUDE_HUB_DATA_DIR)")
    ap = argparse.ArgumentParser(prog="python -m hub.setup", description=__doc__.split("\n\n")[0],
                                 epilog="Run a command with -h for its options.", parents=[common])
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="command")

    s = sub.add_parser("detect", parents=[common], help="Claude config folders here, and who is signed in")
    s.add_argument("--json", action="store_true")
    s.add_argument("--no-auth", action="store_true", help="don't ask `claude auth status`")
    s.add_argument("--add", action="append", metavar="ID=FOLDER", help="also look at this config folder")
    s.set_defaults(fn=cmd_detect)

    s = sub.add_parser("plan", parents=[common], help="list every change setup would make; changes nothing")
    _add_init_options(s)
    s.add_argument("--no-tasks", action="store_true", help="the plan of setup.ps1 -NoTasks")
    s.add_argument("--no-start", action="store_true", help="the plan of setup.ps1 -NoStart")
    s.set_defaults(fn=cmd_plan)

    s = sub.add_parser("init", parents=[common], help="write config.json: profiles, preset, options")
    _add_init_options(s)
    s.add_argument("--dry-run", action="store_true", help="show the config, write nothing")
    s.set_defaults(fn=cmd_init)

    s = sub.add_parser("hooks", parents=[common], help="the hub's hooks in each profile's settings.json")
    s.add_argument("action", choices=["install", "uninstall"])
    s.add_argument("--dry-run", action="store_true", help="show what would change, write nothing")
    s.add_argument("--diff", action="store_true", help="also print the changes as a diff")
    s.add_argument("--profiles", metavar="IDS", help="only these profiles")
    s.add_argument("--settings", nargs="+", type=Path, metavar="FILE",
                   help="work on these settings.json files instead of the profiles' (hooks only)")
    s.set_defaults(fn=cmd_hooks)

    s = sub.add_parser("mcp", parents=[common], help="the hub's MCP server, user scope, every profile")
    s.add_argument("action", choices=["install", "uninstall"])
    s.add_argument("--dry-run", action="store_true", help="print the claude commands, run none")
    s.add_argument("--profiles", metavar="IDS", help="only these profiles")
    s.set_defaults(fn=cmd_mcp)

    s = sub.add_parser("tasks", parents=[common], help="the scheduled tasks that start the hub at logon")
    s.add_argument("action", choices=["install", "uninstall"])
    s.add_argument("--dry-run", action="store_true", help="print the tasks, register none")
    s.add_argument("--hub-only", action="store_true", help="only the hub's task")
    s.add_argument("--rc-only", action="store_true", help="only the Remote Control task")
    s.add_argument("--force", action="store_true",
                   help="also replace or remove a task of the same name that starts another Claude Hub")
    s.set_defaults(fn=cmd_tasks)

    s = sub.add_parser("briefing", parents=[common], help="CLAUDE.md in each Remote Control folder (for Duet)")
    s.add_argument("--dry-run", action="store_true", help="show what would be written, write nothing")
    s.add_argument("--remove", action="store_true", help="delete the briefings setup wrote (edited ones stay)")
    s.add_argument("--profiles", metavar="IDS", help="only these profiles")
    s.set_defaults(fn=cmd_briefing)

    s = sub.add_parser("export", parents=[common], help="config values for the PowerShell scripts (JSON, no secrets)")
    s.set_defaults(fn=cmd_export)

    s = sub.add_parser("status", parents=[common], help="what is installed right now")
    s.add_argument("--json", action="store_true")
    s.add_argument("--no-probe", action="store_true", help="don't ask Windows about tasks or the hub's port")
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("doctor", parents=[common], help="check what the hub needs and say what is missing")
    s.add_argument("--json", action="store_true")
    s.add_argument("--prereq", action="store_true", help="only what must be on the PC before setup")
    s.add_argument("--no-auth", action="store_true", help="don't ask `claude auth status`")
    s.add_argument("--no-probe", action="store_true", help="run no other program and open no port")
    s.set_defaults(fn=cmd_doctor)

    s = sub.add_parser("next-steps", parents=[common], help="what is left for you to do by hand")
    s.set_defaults(fn=cmd_next_steps)
    return ap


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    # hub.config reads these on every call, so setting them points the whole run elsewhere.
    if getattr(args, "home", None):
        os.environ["USERPROFILE"] = str(Path(args.home).resolve())
    if getattr(args, "data_dir", None):
        os.environ["CLAUDE_HUB_DATA_DIR"] = str(Path(args.data_dir).resolve())
    ctx = Ctx.current()
    try:
        return int(args.fn(ctx, args) or 0)
    except SetupError as e:
        print("setup: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
