"""Live, controllable Claude Code sessions: start, resume, restart, stop.

Which accounts and which permission mode come from config.json (hub/config.py). A session may be
started, resumed, restarted or stopped under any profile with `dispatch` true, and it gets the
hub's `permission_mode`:

    auto               claude --bg --permission-mode auto
    bypassPermissions  claude --bg --permission-mode bypassPermissions --settings <guard_settings>
                       (the Duet guard's settings file). The hub never starts a session in bypass
                       mode without the guard: when that file is not there, the session gets
                       `--permission-mode auto` instead (as ops\\start-rc.ps1 does for Remote Control
                       servers), and every result says so: `permission_mode` is the mode that was
                       used and `mode_note` the reason. `target_mode` is that mode, `configured_mode`
                       what config.json asks for.

then `--chrome` for a profile with `chrome` true, then [-n <title>] [--model <model>] "<prompt>".

Launch (verified on Claude Code 2.1.341 with throwaway sessions, tests/test_dispatch_e2e.py): the
command runs in the session's folder with the account's CLAUDE_CONFIG_DIR (left unset for the
standard folder, Profile.env_unset) and an environment cleaned of inherited CLAUDE*/ANTHROPIC_*
variables (config.Profile.env). `--bg` hands the session to Claude Code's per-account background
service (`claude daemon run --origin transient`, started on demand through WMI, so it outlives
the hub and exits once its last session is gone) and returns in about a second, printing
`backgrounded · <8-hex id>`. The session is a normal interactive session in a hidden
pseudo-terminal: it is listed by `claude agents` (kind background), writes sessions/<pid>.json
(kind "bg", jobId = the 8-hex id) with a messaging pipe (the hub's hooks register it, so hub_send
reaches it), fires every hook, and `claude attach <id>` opens it in a terminal.
<config>/jobs/<id8>/state.json holds its full session id, its state and tempo (see Status below),
a one-line `detail` of the last turn and the flags it was started with (respawnFlags).
`--session-id` is ignored with `--bg`, so the id comes from that file. The prompt reaches the
session byte for byte (quotes, newlines, %VAR%, ^ verified); one longer than a command line can
carry goes to <data>/dispatch/prompts/<stamp>.md and the session is told to read that file.

Resume (session not running): `claude --bg --resume <session id> [flags] [prompt]` in its folder.
  * A session the background service knows (jobs/<id8>/state.json) keeps its saved flags. Without
    flags the same id wakes with them; with flags Claude Code starts a COPY under a new id (the
    conversation carried over). So: saved flags already give the hub's mode (+ the guard in bypass
    mode, + --chrome for a chrome profile) -> resume without flags, same id; otherwise -> with the
    flags, new id. The copy gets the old session's other saved flags too (model, name ...), and its
    board claims and tasks.
  * Any other session (terminal, -p, desktop app) resumes under the same id with the flags.
  * `--resume <id>` with no transcript silently starts an EMPTY session under that id, so the
    transcript is checked first, and so is a live process on that id (never two at once).

Restart (`restart_bypass`: the name is from when bypass was the only mode; it restarts into the
hub's permission mode): for a running session the hub can't message, or that isn't in that mode.
Only when it is idle, checked again from the session's own files right before acting (the roster
can be seconds old). "Waiting for your input" (idle_prompt) and a failed last turn count as idle;
a permission prompt, a question or a blocked background session do not. Background sessions:
`claude stop <id8>`. Others: TerminateProcess on that claude.exe and then on the processes it
started (MCP servers, shells: what a normal exit closes); the terminal that hosted it stays open.
Then resume as above. Refused when it is busy, showing a prompt, hosted by another program (a
Remote Control server = a Duet session, the desktop app, an SDK client: its sessions file has a
bridgeSessionId or an sdk-* entrypoint, or its parent is claude.exe), or in a folder that isn't
trusted for the account (it could not come back live).

Status (measured): sessions/<pid>.json `status` is busy | waiting (a permission prompt or a
question on screen) | idle. For a background session jobs/<id8>/state.json has `state` working |
done | stopped and `tempo` active | blocked | idle: a prompt keeps state "working" and sets tempo
"blocked" (`claude agents` then shows state "blocked", status "waiting"); `detail` is Claude
Code's one-line summary of the turn (job_status). `claude stop <id8>` ends the process (the
background service exits by itself about 6 s after its last session); `claude rm <id8>` takes a
stopped session off the list and deletes jobs/<id8>; the transcript stays resumable.

Workspace trust: `--bg` refuses a folder that isn't trusted for the account ("Workspace not
trusted"), and trust does not carry into a git repository from a parent folder: each repository
root needs its own, while a plain folder under a trusted one is covered. Trust is recorded in the
account's .claude.json (Profile.claude_json), which is only ever read here. A new start in an
untrusted folder falls back to a headless `claude -p --session-id <new id>` run with the same
flags: it does the prompt and exits (the trust dialog is skipped by design with -p). The hub
never accepts a trust dialog for you.

A profile with `dispatch` false, or an id that is not in config.json, is refused everywhere here.
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import sys
import time
import uuid as _uuid
from datetime import datetime, timezone
from pathlib import Path

from . import config as hubconfig
from . import stamp

BYPASS = hubconfig.BYPASS
MAX_PROMPT = 100_000
MAX_ARG_PROMPT = 24_000          # longer prompts (as quoted on the command line) go to a file:
                                 # Windows command lines end at 32,767 UTF-16 units
CLI_TIMEOUT_S = 60
RESOLVE_TIMEOUT_S = 10.0
PID_TIMEOUT_S = 6.0
CREATE_NO_WINDOW = 0x08000000

_BG_RE = re.compile(r"backgrounded\W+([0-9a-f]{8})\b")
_COPY_RE = re.compile(r"started a copy as ([0-9a-f]{8})\b")
_UNTRUSTED_RE = re.compile(r"workspace not trusted", re.I)
_NO_SESSION_RE = re.compile(r"no session matching", re.I)
_SID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_SHORT_RE = re.compile(r"^[0-9a-f]{8}$")
_SESSION_FILE_RE = re.compile(r"^\d+\.json$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,99}$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[()][0-9A-Za-z]|\r")
_MODE_RE = re.compile(rb'"permissionMode"\s*:\s*"([A-Za-z]+)"')
_BUSY_WORDS = ("busy", "work", "running", "thinking", "streaming", "tool", "compact")
_WAIT_WORDS = ("wait", "input", "permission", "blocked", "elicit")
# Attention reasons that still mean idle: idle_prompt ("waiting for your input") is Claude Code's
# notice that a session has sat idle for a minute, and a failed or errored turn has ended. Any
# other reason (permission_prompt, elicitation_dialog, agent_needs_input, blocked ...) means a
# prompt is on screen and a restart would lose the answer.
_IDLE_REASONS = ("idle_prompt", "question", "stop_failure", "session_error", "long_turn_done")
# respawnFlags the dispatcher sets itself (dropped from a copy's carried flags).
_OWN_VALUE_FLAGS = ("--permission-mode", "--resume", "-r", "--session-id", "--settings")
_OWN_BARE_FLAGS = ("--dangerously-skip-permissions", "--allow-dangerously-skip-permissions", "--chrome",
                   "--no-chrome", "--fork-session", "--bg", "--background", "-p", "--print", "-c", "--continue")
_AUTO = object()


class DispatchError(ValueError):
    """A request the dispatcher refuses (account, folder, session state ...): a 400/409, not a crash."""


# --------------------------------------------------------------------------------------
# accounts and modes (all from config.json)
# --------------------------------------------------------------------------------------
def _load(cfg=None):
    return cfg if cfg is not None else hubconfig.load()


def _profiles(cfg) -> list:
    return list(getattr(cfg, "profiles", None) or [])


def dispatch_ids(cfg=None) -> list[str]:
    """Ids of the profiles the hub may start and resume sessions under (dispatch=true)."""
    return [p.id for p in _profiles(_load(cfg)) if getattr(p, "dispatch", True)]


def dispatchable(profile_id, cfg=None) -> bool:
    return isinstance(profile_id, str) and profile_id in dispatch_ids(cfg)


def check_profile(profile_id, cfg=None):
    """The Profile of a dispatchable account. DispatchError for an id that is not in config.json
    or a profile with dispatch=false."""
    cfg = _load(cfg)
    prof = next((p for p in _profiles(cfg) if p.id == profile_id), None) if isinstance(profile_id, str) else None
    if prof is None:
        ids = dispatch_ids(cfg)
        raise DispatchError("unknown account %r: %s" % (
            profile_id, ("use one of " + ", ".join(ids)) if ids else "config.json has no account set up for dispatch"))
    if not getattr(prof, "dispatch", True):
        raise DispatchError("account %r is not set up for dispatch (dispatch=false in config.json)" % (profile_id,))
    return prof


def _prof(profile, cfg=None):
    return check_profile(profile, cfg) if isinstance(profile, str) else profile


def configured_mode(cfg=None) -> str:
    """What config.json asks for: `permission_mode` (auto, or bypassPermissions)."""
    return (hubconfig.normalize_permission_mode(getattr(_load(cfg), "permission_mode", None))
            or hubconfig.DEFAULT_PERMISSION_MODE)


def target_mode(cfg=None, guard=_AUTO) -> str:
    """The permission mode dispatched sessions get: config.json `permission_mode`, except that
    bypassPermissions is only ever used with the Duet guard. While the guard's settings file is
    not there it is auto (mode_note says why)."""
    return _resolve_mode(cfg, guard)[0]


def mode_text(mode) -> str:
    return "bypass mode" if mode == BYPASS else "%s mode" % (mode or "default")


def guard_path(cfg=None) -> str:
    """Where the Duet guard's settings file is expected: config.json `guard_settings`
    (CLAUDE_HUB_GUARD_SETTINGS overrides it)."""
    return str(os.environ.get("CLAUDE_HUB_GUARD_SETTINGS") or getattr(_load(cfg), "guard_settings", None)
               or hubconfig.default_guard_settings())


def guard_settings(cfg=None) -> str | None:
    """The admin-installed Duet guard settings file, if it is there."""
    p = guard_path(cfg)
    return p if p and os.path.isfile(p) else None


def _resolve_mode(cfg=None, guard=_AUTO) -> tuple[str, str | None]:
    """(the mode sessions get, the guard's settings file that goes with it). Bypass mode always
    comes with the guard's file; when config.json asks for bypass and the file is not there, the
    answer is ("auto", None): the hub never starts a session in bypass mode without the guard.
    `guard` overrides the lookup (a path, or None for "not installed")."""
    cfg = _load(cfg)
    mode = configured_mode(cfg)
    if mode != BYPASS:
        return mode, None
    g = guard_settings(cfg) if guard is _AUTO else guard
    return (BYPASS, str(g)) if g else ("auto", None)


def mode_note(cfg=None, guard=_AUTO, session: str = "this session") -> str | None:
    """Why sessions do not get the mode config.json asks for (None when they do): it asks for
    bypassPermissions and the Duet guard is not installed. Part of every start, resume and
    restart result, and of control_info."""
    cfg = _load(cfg)
    if configured_mode(cfg) != BYPASS or _resolve_mode(cfg, guard)[0] == BYPASS:
        return None
    return ("the Duet guard is not installed (%s is missing), so %s runs in auto mode instead of bypass mode; "
            "setup.ps1 -Preset full installs the guard" % (guard_path(cfg), session))


def _noted(detail: str, note: str | None) -> str:
    return "%s. Note: %s" % (detail, note) if note else detail


def run_hint(prof) -> str:
    """What the owner types to open Claude Code under this account (for hints only): the
    profile's alias when it has one."""
    alias = str(getattr(prof, "alias", "") or "").strip()
    if alias:
        return "run `%s` in that folder" % alias
    if getattr(prof, "env_unset", False):
        return "run `claude` in that folder"
    return "run `claude` in that folder with this account's CLAUDE_CONFIG_DIR (%s)" % prof.config_dir


def untrusted_help(prof) -> str:
    return ("isn't trusted for the %s account (a git repository needs its own trust, apart from the folder "
            "above it). To get live sessions there, %s once and accept the trust prompt." % (prof.id, run_hint(prof)))


# --------------------------------------------------------------------------------------
# flags
# --------------------------------------------------------------------------------------
def mode_flags(cfg=None, guard=_AUTO) -> list[str]:
    """`--permission-mode <the mode sessions get>` (target_mode). Bypass mode always comes with
    the Duet guard's settings file; without the guard the mode is auto, which needs no guard flag."""
    mode, g = _resolve_mode(cfg, guard)
    flags = ["--permission-mode", mode]
    if g:
        flags += ["--settings", g]
    return flags


def session_flags(profile, cfg=None, guard=_AUTO, chrome: bool | None = None) -> list[str]:
    """The permission mode sessions get (and the guard with bypass mode), plus Claude in Chrome
    for a profile with chrome=true (or a session that was started with it)."""
    cfg = _load(cfg)
    flags = mode_flags(cfg, guard)
    if getattr(_prof(profile, cfg), "chrome", False) or chrome:
        flags.append("--chrome")
    return flags


def _prompt_arg(prompt: str) -> str:
    # A prompt starting with "-" would be read as an option.
    return ("Task: " + prompt) if prompt.lstrip().startswith("-") else prompt


def start_args(profile, prompt: str, *, name: str | None = None, model: str | None = None,
               guard=_AUTO, cfg=None) -> list[str]:
    args = ["--bg"] + session_flags(profile, cfg, guard)
    if name:
        args += ["-n", name]
    if model:
        args += ["--model", model]
    return args + [_prompt_arg(prompt)]


def carried_flags(saved, cfg=None) -> list[str]:
    """A background session's saved respawnFlags minus the ones the dispatcher sets itself
    (permission mode, the guard, Chrome, resume/session ids): its model, name, effort, extra
    folders ... carry over to a copy. Other --settings files stay; only the guard is re-added
    by session_flags."""
    saved = [str(f) for f in (saved or []) if isinstance(f, (str, int, float))]
    g = guard_path(cfg)
    out: list[str] = []
    i = 0
    while i < len(saved):
        f = saved[i]
        name, eq, val = f.partition("=")
        if name in _OWN_VALUE_FLAGS:
            value = val if eq else (saved[i + 1] if i + 1 < len(saved) else "")
            step = 1 if eq else 2
            if name == "--settings" and not (g and os.path.normcase(value) == os.path.normcase(g)):
                out += saved[i:i + step]          # a settings file of the user's own: keep it
            i += step
            continue
        if f in _OWN_BARE_FLAGS:
            i += 1
            continue
        out.append(f)
        i += 1
    return out


def resume_args(profile, session_id: str, prompt: str | None = None, *, keep_saved: bool = False,
                guard=_AUTO, saved=None, model: str | None = None, cfg=None) -> list[str]:
    args = ["--bg", "--resume", session_id]
    if not keep_saved:
        cfg = _load(cfg)
        saved = [str(f) for f in (saved or [])]
        args += session_flags(profile, cfg, guard, chrome="--chrome" in saved)
        extra = carried_flags(saved, cfg)
        if model:
            extra = _drop_flag(extra, "--model") + ["--model", model]
        args += extra
    if prompt:
        args.append(_prompt_arg(prompt))
    return args


def _drop_flag(flags: list[str], name: str) -> list[str]:
    out, i = [], 0
    while i < len(flags):
        if flags[i] == name:
            i += 2
            continue
        if flags[i].startswith(name + "="):
            i += 1
            continue
        out.append(flags[i])
        i += 1
    return out


def headless_args(profile, session_id: str, prompt: str, *, resume: bool = False,
                  name: str | None = None, model: str | None = None, guard=_AUTO, cfg=None) -> list[str]:
    args = ["-p", "--resume" if resume else "--session-id", session_id] + session_flags(profile, cfg, guard)
    if name and not resume:
        args += ["-n", name]
    if model:
        args += ["--model", model]
    return args + [_prompt_arg(prompt)]


def command_line(args: list[str]) -> str:
    """The full command as one line (for logs and answers; it carries no secret)."""
    return subprocess.list2cmdline(hubconfig.claude_exe() + list(args))


def _flag_values(flags, name) -> list[str]:
    flags = list(flags or [])
    out = []
    for i, f in enumerate(flags):
        if f == name and i + 1 < len(flags):
            out.append(str(flags[i + 1]))
        elif isinstance(f, str) and f.startswith(name + "="):
            out.append(f.split("=", 1)[1])
    return out


def flags_mode(flags) -> str | None:
    flags = list(flags or [])
    if "--dangerously-skip-permissions" in flags:
        return BYPASS
    vals = _flag_values(flags, "--permission-mode")
    return vals[-1] if vals else None


def saved_flags_ok(profile, flags, guard=_AUTO, cfg=None) -> bool:
    """Do a background session's saved flags already give what the dispatcher wants (the mode
    sessions get, in bypass mode with the guard's settings file, Chrome for a chrome profile)?
    Then it can wake under its own id. Saved bypass flags never fit while the guard is not
    installed: such a session comes back in auto mode, as a copy."""
    cfg = _load(cfg)
    flags = list(flags or [])
    mode, g = _resolve_mode(cfg, guard)
    if flags_mode(flags) != mode:
        return False
    if g and not any(os.path.normcase(v) == os.path.normcase(g) for v in _flag_values(flags, "--settings")):
        return False
    return not getattr(_prof(profile, cfg), "chrome", False) or "--chrome" in flags


# --------------------------------------------------------------------------------------
# the CLI and Claude Code's own files
# --------------------------------------------------------------------------------------
def run_cli(profile, args: list[str], cwd: str | None = None, timeout: float = CLI_TIMEOUT_S) -> tuple[int, str]:
    """Run `claude <args>` for one account, clean environment, no window. (exit code, output)."""
    try:
        r = subprocess.run(hubconfig.claude_exe() + list(args), cwd=cwd or str(hubconfig.home()), env=profile.env(),
                           capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL,
                           creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    except subprocess.TimeoutExpired:
        return 124, "claude did not answer within %d s" % timeout
    except (OSError, ValueError) as exc:
        return 127, "cannot run claude: %s" % exc
    text = (r.stdout or b"").decode("utf-8", "replace") + "\n" + (r.stderr or b"").decode("utf-8", "replace")
    return r.returncode, _ANSI_RE.sub("", text).strip()


def _tail(text: str, n: int = 400) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else "..." + text[-n:]


def job_state(profile, short: str) -> dict | None:
    """The background service's record of a session (<config>/jobs/<id8>/state.json): only the
    fields the hub uses (never providerEnv)."""
    if not short or not isinstance(short, str) or not _SHORT_RE.match(short):
        return None
    try:
        with open(Path(profile.config_dir) / "jobs" / short / "state.json", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return {k: data.get(k) for k in ("sessionId", "respawnFlags", "state", "name", "cwd", "daemonShort",
                                     "detail", "tempo", "tokens", "updatedAt", "lastTerminalAt",
                                     "needs", "inFlight")}


def job_status(profile_id: str, bg_id: str, cfg=None) -> dict | None:
    """A background session's own status for the queue: {state (working | done | stopped ...),
    tempo (active | idle | blocked: blocked = a permission prompt or question on screen), detail
    (Claude Code's one-line summary of the current or last turn), tokens, updated_at,
    session_id}. None if the background service has no such session."""
    prof = check_profile(profile_id, cfg)
    st = job_state(prof, bg_id)
    if not st:
        return None
    return {"state": st.get("state"), "detail": st.get("detail"), "tempo": st.get("tempo"),
            "tokens": st.get("tokens"), "updated_at": st.get("updatedAt"), "session_id": st.get("sessionId"),
            "name": st.get("name"), "cwd": st.get("cwd")}


def session_files(profile) -> list[dict]:
    """sessions/<pid>.json of one account (only <digits>.json is opened, never *.key), with the
    fields the dispatcher needs, including bridgeSessionId (a Remote Control session)."""
    out = []
    d = Path(profile.config_dir) / "sessions"
    try:
        names = [e.name for e in os.scandir(d) if e.is_file() and _SESSION_FILE_RE.match(e.name)]
    except OSError:
        return out
    for name in names:
        try:
            with open(d / name, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("sessionId"), str):
            out.append({k: data.get(k) for k in ("pid", "sessionId", "cwd", "kind", "status", "jobId", "procStart",
                                                 "entrypoint", "bridgeSessionId", "messagingSocketPath",
                                                 "statusUpdatedAt", "updatedAt")})
    return out


def live_session_file(profile, session_id: str = None, *, job_id: str = None) -> dict | None:
    """The sessions file of a RUNNING process for that session id (or background job id)."""
    from . import roster
    for f in session_files(profile):
        if session_id and f.get("sessionId") != session_id:
            continue
        if job_id and f.get("jobId") != job_id:
            continue
        if roster.pid_alive(f.get("pid"), f.get("procStart")):
            return f
    return None


def resolve_session_id(profile, short: str, timeout: float = RESOLVE_TIMEOUT_S) -> str | None:
    """Full session id of a background session from its 8-hex id: jobs/<id>/state.json, else a
    sessions/<pid>.json whose jobId matches."""
    deadline = time.monotonic() + timeout
    while True:
        st = job_state(profile, short)
        if st and isinstance(st.get("sessionId"), str) and _SID_RE.match(st["sessionId"]):
            return st["sessionId"]
        for f in session_files(profile):
            if f.get("jobId") == short and _SID_RE.match(str(f.get("sessionId") or "")):
                return f["sessionId"]
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.25)


def bg_pid(profile, short: str, timeout: float | None = None) -> int | None:
    """The claude.exe pid of a background session once it has written its sessions file."""
    deadline = time.monotonic() + (PID_TIMEOUT_S if timeout is None else timeout)
    while True:
        f = live_session_file(profile, job_id=short)
        if f and isinstance(f.get("pid"), int):
            return f["pid"]
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.25)


def find_transcript(profile, session_id: str) -> Path | None:
    """The session's transcript file, in a form that opens even past MAX_PATH (a session in a
    deep folder): see config.long_path."""
    name = "%s.jsonl" % session_id
    try:
        with os.scandir(Path(profile.config_dir) / "projects") as it:
            for d in it:
                if not d.is_dir(follow_symlinks=False):
                    continue
                p = hubconfig.long_path(os.path.join(d.path, name))
                if os.path.isfile(p):
                    return Path(p)
    except OSError:
        pass
    return None


def transcript_cwd(path: Path) -> str | None:
    try:
        with open(hubconfig.long_path(path), "rb") as fh:
            for _ in range(400):
                line = fh.readline(2_000_000)
                if not line:
                    break
                m = re.search(rb'"cwd"\s*:\s*"((?:[^"\\]|\\.)*)"', line)
                if m:
                    return json.loads(b'"' + m.group(1) + b'"')
    except (OSError, ValueError):
        pass
    return None


def transcript_mode(path: Path | None, tail_bytes: int = 512 * 1024) -> str | None:
    """The permission mode of the session's latest turn: every user record carries it, and a
    `permission-mode` record is written whenever the session (re)starts or the mode changes."""
    if path is None:
        return None
    try:
        with open(hubconfig.long_path(path), "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - tail_bytes))
            chunk = fh.read()
    except OSError:
        return None
    found = _MODE_RE.findall(chunk)
    return found[-1].decode() if found else None


def _trust_key(p) -> str:
    return str(p).replace("\\", "/").rstrip("/").lower()


def is_trusted(profile, cwd: str) -> bool | None:
    """Would `claude --bg` accept this folder for this account? Read-only look at the account's
    .claude.json trust flags (inside a named config dir; next to the standard one): the folder or
    a parent counts, but not across a git repository root (a repo needs its own trust). The home
    folder's trust is never recorded. None = can't tell."""
    state_file = getattr(profile, "claude_json", None) or (Path(profile.config_dir) / ".claude.json")
    try:
        with open(state_file, encoding="utf-8") as fh:
            projects = (json.load(fh) or {}).get("projects") or {}
    except FileNotFoundError:
        return False
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(projects, dict):
        return None
    trusted = {_trust_key(k) for k, v in projects.items() if isinstance(v, dict) and v.get("hasTrustDialogAccepted")}
    home = _trust_key(hubconfig.home())
    cur = Path(os.path.abspath(cwd))
    while True:
        key = _trust_key(cur)
        if key in trusted and key != home:
            return True
        if (cur / ".git").exists() or cur.parent == cur:
            return False
        cur = cur.parent


# --------------------------------------------------------------------------------------
# processes
# --------------------------------------------------------------------------------------
def process_table() -> dict[int, tuple[int, str]]:
    """{pid: (parent pid, exe name lower-case)} through a Toolhelp snapshot (Windows)."""
    if sys.platform != "win32":
        return {}
    from ctypes import wintypes

    class PE(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.Process32FirstW.argtypes = k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PE)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k32.CreateToolhelp32Snapshot(0x2, 0)
    if not h or h == wintypes.HANDLE(-1).value:
        return {}
    out: dict[int, tuple[int, str]] = {}
    try:
        e = PE()
        e.dwSize = ctypes.sizeof(PE)
        ok = k32.Process32FirstW(h, ctypes.byref(e))
        while ok:
            out[int(e.th32ProcessID)] = (int(e.th32ParentProcessID), e.szExeFile.lower())
            ok = k32.Process32NextW(h, ctypes.byref(e))
    finally:
        k32.CloseHandle(h)
    return out


def descendants(pid: int, table: dict | None = None) -> list[int]:
    """Every process started (directly or not) by `pid`, from one snapshot."""
    table = process_table() if table is None else table
    kids: dict[int, list[int]] = {}
    for p, (ppid, _exe) in table.items():
        if p != ppid:
            kids.setdefault(ppid, []).append(p)
    out, todo, seen = [], [int(pid)], {int(pid)}
    while todo:
        for c in kids.get(todo.pop(), []):
            if c not in seen:
                seen.add(c)
                out.append(c)
                todo.append(c)
    return out


def _terminate(pid: int) -> bool:
    if sys.platform != "win32":     # pragma: no cover
        try:
            os.kill(pid, 15)
            return True
        except OSError:
            return False
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k32.OpenProcess(0x0001 | 0x1000, False, int(pid))        # PROCESS_TERMINATE | QUERY_LIMITED
    if not h:
        return False
    try:
        return bool(k32.TerminateProcess(h, 1))
    finally:
        k32.CloseHandle(h)


def terminate_pid(pid: int, proc_start=None, *, tree: bool = False) -> bool:
    """TerminateProcess on one claude.exe (never its parent). Checks it is the same process the
    session file named (procStart) and that it is claude.exe. With `tree`, the processes it
    started (MCP servers, shells) follow it, as on a normal exit."""
    from . import roster
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0 or not roster.pid_alive(pid, proc_start):
        return False
    table = process_table()
    if sys.platform == "win32" and table.get(pid, (0, ""))[1] not in ("claude.exe", "claude"):
        return False
    kids = descendants(pid, table) if tree else []
    if not _terminate(pid):
        return False
    if kids:
        now = process_table()
        for k in kids:
            # still the same process (same parent link as in the snapshot taken before)
            if k in now and now[k][0] == table[k][0]:
                _terminate(k)
    return True


def process_start(pid) -> int | None:
    """Creation time of a running process as a FILETIME integer, the sessions files' procStart:
    with it, roster.pid_alive(pid, start) can't be fooled by Windows reusing the pid."""
    if sys.platform != "win32" or not pid:
        return None
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    try:
        h = k32.OpenProcess(0x1000, False, int(pid))
    except (TypeError, ValueError, OverflowError):
        return None
    if not h:
        return None
    try:
        c, e, k, u = (wintypes.FILETIME() for _ in range(4))
        if not k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
            return None
        return (c.dwHighDateTime << 32) | c.dwLowDateTime
    finally:
        k32.CloseHandle(h)


def wait_gone(pid, timeout: float = 15.0, proc_start=None) -> bool:
    """Has that process exited (or, given its procStart, been replaced by another one)?"""
    from . import roster
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not pid or not roster.pid_alive(pid, proc_start):
            return True
        time.sleep(0.2)
    return not roster.pid_alive(pid, proc_start)


def host_of(profile, session_id: str, pid=None, kind: str | None = None) -> str | None:
    """Who drives a running session other than a terminal or the background service:
    'remote-control' (a Duet / Remote Control session), 'sdk' (an SDK client or a headless
    claude -p run), 'claude' (another claude.exe: the desktop app or a Remote Control server).
    None = a terminal or the background service, safe to stop and bring back."""
    f = None
    for s in session_files(profile):
        if s.get("sessionId") == session_id and (pid is None or s.get("pid") == pid):
            f = s
            break
    if f:
        if f.get("bridgeSessionId"):
            return "remote-control"
        if str(f.get("entrypoint") or "").lower().startswith("sdk"):
            return "sdk"
        kind = kind or f.get("kind")
        pid = pid or f.get("pid")
    if (kind or "") in ("background", "bg"):
        return None                       # its parent is the background service's pty host
    if pid and sys.platform == "win32":
        table = process_table()
        parent = table.get(int(pid), (0, ""))[0]
        if table.get(parent, (0, ""))[1] in ("claude.exe", "claude"):
            return "claude"
    return None


_HOST_TEXT = {"remote-control": "it runs under a Remote Control server (a Duet session); restarting it would cut "
                                "Duet off",
              "sdk": "it is driven by a program over the SDK (or is a headless claude -p run that ends on its own)",
              "claude": "it is hosted by another claude.exe (a Remote Control server or the desktop app); "
                        "restarting it would cut that host off"}


# --------------------------------------------------------------------------------------
# checks
# --------------------------------------------------------------------------------------
def _check_cwd(cwd) -> str:
    if not isinstance(cwd, str) or not cwd.strip() or not os.path.isabs(cwd.strip()):
        raise DispatchError("cwd must be an absolute folder path")
    cwd = os.path.normpath(cwd.strip())
    if not os.path.isdir(cwd):
        raise DispatchError("folder not found: %s" % cwd)
    return cwd


def _check_prompt(prompt) -> str:
    if not isinstance(prompt, str) or not prompt.replace("\x00", "").strip():
        raise DispatchError("a prompt is required")
    prompt = prompt.replace("\x00", "")         # a command line can't carry NUL
    if len(prompt) > MAX_PROMPT:
        raise DispatchError("prompt longer than %d characters" % MAX_PROMPT)
    return prompt


def _check_model(model) -> str | None:
    if model is None or (isinstance(model, str) and not model.strip()):
        return None
    if not isinstance(model, str) or not _MODEL_RE.match(model.strip()):
        raise DispatchError("model must be a model name or alias such as opus, sonnet, haiku or claude-sonnet-4-5")
    return model.strip()


def _check_name(name) -> str | None:
    # one line, and never read as an option
    name = " ".join(str(name).split()).lstrip("-").strip()[:100] if name else ""
    return name or None


def _check_sid(session_id) -> str:
    if not isinstance(session_id, str) or not _SID_RE.match(session_id.strip()):
        raise DispatchError("bad session id (want the full UUID)")
    return session_id.strip().lower()


def _check_login(prof) -> None:
    from . import messaging
    ok, why = messaging.logged_in(prof)
    if not ok and "not logged in" in str(why):
        raise DispatchError("the %s account's Claude CLI is not signed in on this PC (%s): %s and sign in"
                            % (prof.id, why, run_hint(prof).replace(" in that folder", "")))


def arg_units(text: str) -> int:
    """UTF-16 units `text` takes on a Windows command line once quoted."""
    return len(subprocess.list2cmdline([text]).encode("utf-16-le")) // 2


def _spill(prompt: str, cfg=None) -> str:
    """A prompt too long for a command line goes to a file the session is told to read (the hub's
    sender stamp, if it has one, stays in front)."""
    if arg_units(_prompt_arg(prompt)) <= MAX_ARG_PROMPT:
        return prompt
    cfg = cfg or hubconfig.load()
    d = Path(cfg.data_dir) / "dispatch" / "prompts"
    d.mkdir(parents=True, exist_ok=True)
    path = d / ("%s-%s.md" % (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"), _uuid.uuid4().hex[:8]))
    head, body = stamp.split(prompt)
    path.write_text(body, encoding="utf-8")
    return head + "Your task is in the file %s. Read all of it first, then do it." % path


def busy_reason(row: dict) -> str | None:
    """Why a roster row is not idle (None = idle), the restart guard. "Waiting for your input"
    (idle_prompt) and a failed last turn are idle; a permission prompt or a question is not."""
    reason = row.get("attention_reason")
    if row.get("needs_attention") and reason not in _IDLE_REASONS:
        return "it is showing a prompt (%s)" % (reason or "needs you")
    s = ("%s %s" % (row.get("status") or "", row.get("state") or "")).lower()
    if any(w in s for w in _WAIT_WORDS):
        return "it is waiting for an answer (%s)" % s.strip()
    if any(w in s for w in _BUSY_WORDS):
        return "it is busy (%s)" % (row.get("status") or row.get("state"))
    if row.get("last_event") == "UserPromptSubmit":
        return "a turn is in progress"
    return None


def fresh_busy_reason(profile, row: dict) -> str | None:
    """busy_reason with the status read again from the session's own files (sessions/<pid>.json,
    and jobs/<id8>/state.json for a background session) instead of the roster's cached copy."""
    fresh = dict(row)
    f = live_session_file(profile, row.get("session_id"))
    if f:
        fresh["status"] = f.get("status") or fresh.get("status")
    short = row.get("bg_id") or (f or {}).get("jobId")
    if (row.get("kind") or (f or {}).get("kind")) in ("background", "bg") and short:
        # state.json: state working|done|..., tempo active|idle|blocked (blocked = a permission
        # prompt or a question on screen, while state still says working)
        st = job_state(profile, short)
        if st and (st.get("state") or st.get("tempo")):
            fresh["state"] = "blocked" if st.get("tempo") == "blocked" else (st.get("state") or fresh.get("state"))
    if f and str(f.get("status") or "").lower() == "idle" and fresh.get("last_event") == "UserPromptSubmit":
        fresh["last_event"] = None        # the file is newer than a missed Stop hook
    return busy_reason(fresh)


def _reassign(conn, old: str, new: str | None, profile_id: str) -> dict | None:
    """A copy takes over the old session's board claims and open tasks."""
    if conn is None or not new or new == old:
        return None
    try:
        from . import board
        return board.reassign(conn, old, new, profile_id)
    except Exception:      # noqa: BLE001 - the board is optional here
        return None


# --------------------------------------------------------------------------------------
# start / resume / restart / stop
# --------------------------------------------------------------------------------------
def launch(profile_id: str, cwd: str, prompt: str, *, name: str | None = None, model: str | None = None,
           allow_headless: bool = True, cfg=None) -> dict:
    """Start a new live background session in the mode sessions get (target_mode). Returns {ok,
    mode: live|headless, permission_mode (the mode it was started in), mode_note (None, or why
    that is not config.json's mode: the guard is not installed, so it runs in auto mode; then
    `detail` says so too), session_id, bg_id, pid, command, detail, untrusted}.
    DispatchError for a request that can't work (account, folder, prompt, CLI not signed in)."""
    cfg = _load(cfg)
    prof = check_profile(profile_id, cfg)
    pmode, guard = _resolve_mode(cfg)
    note = mode_note(cfg, guard)
    cwd = _check_cwd(cwd)
    prompt = _check_prompt(prompt)
    name, model = _check_name(name), _check_model(model)
    _check_login(prof)
    text = _spill(prompt, cfg)
    args = start_args(prof, text, name=name, model=model, guard=guard, cfg=cfg)
    rc, out = run_cli(prof, args, cwd)
    m = _BG_RE.search(out)
    if rc == 0 and m:
        short = m.group(1)
        sid = resolve_session_id(prof, short)
        pid = bg_pid(prof, short)
        return {"ok": True, "mode": "live", "permission_mode": pmode, "mode_note": note, "session_id": sid,
                "bg_id": short, "pid": pid,
                "proc_start": process_start(pid), "cwd": cwd, "untrusted": False, "spilled": text != prompt,
                "command": command_line(args),
                "detail": _noted("live background session %s started in %s (claude attach %s)" % (
                    short, mode_text(pmode), short), note)}
    if _UNTRUSTED_RE.search(out):
        why = "%s %s" % (cwd, untrusted_help(prof))
        if not allow_headless:
            return {"ok": False, "mode": None, "permission_mode": pmode, "mode_note": note, "session_id": None,
                    "bg_id": None, "pid": None, "untrusted": True,
                    "command": command_line(args), "detail": why[0].upper() + why[1:]}
        res = launch_headless(prof, cwd, text, name=name, model=model, guard=guard, cfg=cfg)
        res.update(untrusted=True, cwd=cwd, spilled=text != prompt)
        res["detail"] = _noted(res["detail"] + ". Ran headless because " + why, note)
        return res
    return {"ok": False, "mode": None, "permission_mode": pmode, "mode_note": note, "session_id": None,
            "bg_id": None, "pid": None, "untrusted": False,
            "command": command_line(args), "detail": "claude --bg failed (exit %s): %s" % (rc, _tail(out))}


def launch_headless(prof, cwd: str, prompt: str, *, session_id: str | None = None, resume: bool = False,
                    name: str | None = None, model: str | None = None, guard=_AUTO, cfg=None) -> dict:
    """`claude -p` with the same flags, detached (output in <data>/logs). Finishes and exits.
    The same rule for the mode: bypass only with the guard, else auto (permission_mode, mode_note)."""
    from . import messaging
    cfg = _load(cfg)
    pmode, guard = _resolve_mode(cfg, guard)
    note = mode_note(cfg, guard)
    sid = session_id or str(_uuid.uuid4())
    args = headless_args(prof, sid, prompt, resume=resume, name=name, model=model, guard=guard, cfg=cfg)
    try:
        proc = messaging._spawn(prof, args, cwd, "dispatch-%s" % sid[:8], cfg=cfg)
    except (OSError, ValueError) as exc:
        return {"ok": False, "mode": None, "permission_mode": pmode, "mode_note": note, "session_id": None,
                "bg_id": None, "pid": None,
                "command": command_line(args), "detail": "cannot start claude -p: %s" % exc}
    return {"ok": True, "mode": "headless", "permission_mode": pmode, "mode_note": note, "session_id": sid,
            "bg_id": None, "pid": proc.pid,
            "proc_start": process_start(proc.pid), "command": command_line(args),
            "detail": "headless claude -p session started (pid %d)" % proc.pid}


def resume(conn, profile_id: str, session_id: str, prompt: str | None = None, *, cfg=None,
           check_live: bool = True, model: str | None = None) -> dict:
    """Bring a session that isn't running back as a live background session in the mode sessions
    get (target_mode; optionally with a first message). Returns {ok, mode, permission_mode (the
    mode it came back in), mode_note (as for launch), session_id (the new one if Claude Code made
    a copy), same_id, previous_session_id, bg_id, pid, command, detail}."""
    cfg = _load(cfg)
    prof = check_profile(profile_id, cfg)
    pmode, guard = _resolve_mode(cfg)
    note = mode_note(cfg, guard)
    session_id = _check_sid(session_id)
    model = _check_model(model)
    if prompt is not None:
        prompt = _check_prompt(prompt) if str(prompt).replace("\x00", "").strip() else None
    row = None
    if conn is not None:
        from . import roster
        row = roster.get_session(conn, profile_id, session_id)
    if check_live and ((row and row.get("live")) or live_session_file(prof, session_id)):
        raise DispatchError("that session is already running; message it, or restart it from the hub "
                            "(it must be idle)")
    tpath = find_transcript(prof, session_id)
    if tpath is None:
        raise DispatchError("no saved conversation %s under the %s account" % (session_id, profile_id))
    cwd = (row or {}).get("cwd") or transcript_cwd(tpath)
    if not cwd or not os.path.isdir(cwd):
        raise DispatchError("the session's folder no longer exists (%s)" % cwd)
    _check_login(prof)
    text = _spill(prompt, cfg) if prompt else None
    st = job_state(prof, session_id[:8])
    known_bg = bool(st and st.get("sessionId") == session_id)
    # Its saved flags already do it (and no other model was asked for): wake it under its own id.
    keep = bool(known_bg and saved_flags_ok(prof, st.get("respawnFlags"), guard=guard, cfg=cfg)
                and (not model or model in _flag_values(st.get("respawnFlags"), "--model")))
    args = resume_args(prof, session_id, text, keep_saved=keep, guard=guard,
                       saved=st.get("respawnFlags") if known_bg else None, model=None if keep else model, cfg=cfg)
    rc, out = run_cli(prof, args, cwd)
    m = _BG_RE.search(out)
    if rc == 0 and m:
        short = m.group(1)
        copy = _COPY_RE.search(out)
        if copy:
            short = copy.group(1)
        new_sid = session_id if short == session_id[:8] else (resolve_session_id(prof, short) or None)
        same = new_sid == session_id
        detail = ("resumed live in the background in %s under the same id" % mode_text(pmode) if same else
                  "Claude Code kept this background session's own saved options, so the resume in %s is a "
                  "copy with a new id %s (the conversation is carried over)" % (mode_text(pmode), new_sid or short))
        pid = bg_pid(prof, short)
        res = {"ok": True, "mode": "live", "permission_mode": pmode, "mode_note": note, "session_id": new_sid,
               "same_id": same,
               "previous_session_id": session_id, "bg_id": short, "pid": pid, "proc_start": process_start(pid),
               "cwd": cwd, "untrusted": False, "command": command_line(args), "detail": _noted(detail, note)}
        moved = _reassign(conn, session_id, new_sid, profile_id) if not same else None
        if moved and (moved.get("claims") or moved.get("tasks")):
            res["board_moved"] = moved
        return res
    if _UNTRUSTED_RE.search(out):
        why = "%s %s" % (cwd, untrusted_help(prof))
        if text:
            res = launch_headless(prof, cwd, text, session_id=session_id, resume=True, model=model, guard=guard,
                                  cfg=cfg)
            res.update(untrusted=True, same_id=True, previous_session_id=session_id, cwd=cwd)
            res["detail"] = _noted(res["detail"] + " (resumed headless with your message, because %s)" % why, note)
            return res
        return {"ok": False, "mode": None, "session_id": None, "untrusted": True, "previous_session_id": session_id,
                "command": command_line(args), "detail": "Can't resume it live: " + why}
    return {"ok": False, "mode": None, "session_id": None, "untrusted": False, "previous_session_id": session_id,
            "command": command_line(args), "detail": "claude --bg --resume failed (exit %s): %s" % (rc, _tail(out))}


def permission_mode(profile, session_id: str) -> str | None:
    """The mode a session runs in: its latest turn's mode from the transcript, else the flags the
    background service saved for it."""
    mode = transcript_mode(find_transcript(profile, session_id))
    if mode:
        return mode
    st = job_state(profile, session_id[:8])
    if st and st.get("sessionId") == session_id:
        return flags_mode(st.get("respawnFlags")) or "default"
    return None


def control_info(conn, profile_id: str, session_id: str, cfg=None) -> dict:
    """What the hub can do with a session: {dispatchable, live, can_send, send_via, controllable
    (live and reachable through its pipe), mode / permission_mode (the mode it runs in), bypass
    (that mode is bypassPermissions), target_mode (the mode a session the hub starts, resumes or
    restarts gets: config.json's, or auto while it asks for bypass and the guard is not installed;
    mode_note then says so), mode_ok (it runs in that mode), busy, busy_reason, hosted_by,
    can_resume, can_restart, reason, ...}. Never raises."""
    out = {"profile": profile_id, "session_id": session_id, "dispatchable": False,
           "live": False, "kind": None, "bg_id": None, "pid": None, "cwd": None,
           "can_send": False, "send_via": None, "controllable": False,
           "permission_mode": None, "mode": None, "bypass": False, "target_mode": None, "mode_note": None,
           "mode_ok": False, "busy": False, "busy_reason": None,
           "hosted_by": None, "trusted": None, "can_resume": False, "can_restart": False, "reason": None}
    try:
        cfg = _load(cfg)
        want, guard = _resolve_mode(cfg)
        out["target_mode"] = want
        out["mode_note"] = mode_note(cfg, guard, session="a session the hub starts or resumes")
        prof = check_profile(profile_id, cfg)
        out["dispatchable"] = True
    except DispatchError as e:
        out["reason"] = str(e)
        return out
    except Exception as e:     # noqa: BLE001 - config.json unreadable: a reason, not a crash
        out["reason"] = "could not read the hub's config: %s" % type(e).__name__
        return out
    if not isinstance(session_id, str) or not _SID_RE.match(session_id or ""):
        out["reason"] = "not a Claude Code session id"
        return out
    row = None
    if conn is not None:
        try:
            from . import roster
            row = roster.get_session(conn, profile_id, session_id)
        except Exception as e:     # noqa: BLE001 - a read problem is a reason, not a crash
            out["reason"] = "roster unavailable: %s" % type(e).__name__
    try:
        mode = permission_mode(prof, session_id)
        out.update(permission_mode=mode, mode=mode, bypass=mode == BYPASS, mode_ok=mode == want)
        f = live_session_file(prof, session_id)
        live = bool((row and row.get("live")) or f)
        out["live"] = live
        if row:
            out.update(kind=row.get("kind"), bg_id=row.get("bg_id"), pid=row.get("pid"), cwd=row.get("cwd"),
                       send_via=row.get("send_via"))
        if f:
            out["pid"] = out["pid"] or f.get("pid")
            out["kind"] = out["kind"] or ("background" if f.get("kind") == "bg" else f.get("kind"))
            out["bg_id"] = out["bg_id"] or f.get("jobId")
            out["cwd"] = out["cwd"] or f.get("cwd")
        if not live:
            has = find_transcript(prof, session_id) is not None
            out["send_via"] = out["send_via"] or ("resume" if has else None)
            out["can_send"] = has
            out["can_resume"] = has
            out["reason"] = out["reason"] or (None if has else "no saved conversation for this id")
            return out
        out["controllable"] = out["send_via"] == "pipe"
        out["can_send"] = out["controllable"]
        if not out["controllable"] and out["send_via"] is None:
            out["send_via"] = "none"
        busy = fresh_busy_reason(prof, row or {"session_id": session_id, "kind": out["kind"],
                                                "bg_id": out["bg_id"]})
        out["busy"], out["busy_reason"] = bool(busy), busy
        host = host_of(prof, session_id, out["pid"], out["kind"])
        out["hosted_by"] = host
        if out["cwd"]:
            out["trusted"] = is_trusted(prof, out["cwd"])
        if out["controllable"] and out["mode_ok"]:
            out["reason"] = "already live, controllable from the hub and in %s" % mode_text(want)
        elif host:
            out["reason"] = "can't restart: " + _HOST_TEXT[host]
        elif out["trusted"] is False:
            out["reason"] = "can't restart: its folder " + untrusted_help(prof)
        elif busy:
            out["reason"] = "can restart once idle: " + busy
        else:
            out["can_restart"] = True
            out["reason"] = ("live but the hub can't message it" if not out["controllable"]
                             else "live but not in %s (it runs in %s)" % (mode_text(want), mode_text(mode)))
    except Exception as e:     # noqa: BLE001 - never raises
        out["reason"] = out["reason"] or "could not inspect it: %s" % type(e).__name__
    return out


def restart_bypass(conn, profile_id: str, session_id: str, *, cfg=None) -> dict:
    """Restart an idle live session as a live, hub-controllable background session in the mode
    sessions get (target_mode: never bypass without the guard; the name dates from when bypass
    was the only mode)."""
    from . import roster
    cfg = _load(cfg)
    prof = check_profile(profile_id, cfg)
    want = target_mode(cfg)
    session_id = _check_sid(session_id)
    row = roster.get_session(conn, profile_id, session_id) if conn is not None else None
    if not row:
        raise DispatchError("unknown session")
    if not row.get("live"):
        raise DispatchError("that session isn't running; resume it instead")
    host = host_of(prof, session_id, row.get("pid"), row.get("kind"))
    if host:
        raise DispatchError("not restarting: " + _HOST_TEXT[host])
    controllable = row.get("send_via") == "pipe"
    mode = permission_mode(prof, session_id)
    if controllable and mode == want:
        raise DispatchError("nothing to do: it is already live, controllable from the hub and in %s"
                            % mode_text(want))
    busy = fresh_busy_reason(prof, row)
    if busy:
        raise DispatchError("not restarting: %s. Try again when it is idle." % busy)
    cwd = row.get("cwd")
    if not cwd or not os.path.isdir(cwd):
        raise DispatchError("its folder isn't there any more (%s)" % cwd)
    if is_trusted(prof, cwd) is False:
        raise DispatchError("not restarting, it could not come back as a live session: %s %s"
                            % (cwd, untrusted_help(prof)))
    pid = row.get("pid")
    proc_start = next((f.get("procStart") for f in session_files(prof)
                       if f.get("sessionId") == session_id and f.get("pid") == pid), None)
    background = (row.get("kind") or "") in ("background", "bg")
    if background:
        short = row.get("bg_id") or session_id[:8]
        rc, out = run_cli(prof, ["stop", short])
        if rc != 0 and not _NO_SESSION_RE.search(out):
            return {"ok": False, "detail": "claude stop %s failed: %s" % (short, _tail(out))}
    else:
        if not terminate_pid(pid, proc_start, tree=True):
            return {"ok": False, "detail": "could not stop its process (pid %s)" % pid}
    if pid and not wait_gone(pid, 15.0, proc_start):
        return {"ok": False, "detail": "its process (pid %s) did not exit" % pid}
    res = resume(conn, profile_id, session_id, cfg=cfg, check_live=False)
    res.update(restarted=True, previous_pid=pid, previous_mode=mode, was_controllable=controllable)
    if res.get("ok"):
        res["detail"] = "restarted in %s: %s" % (mode_text(res.get("permission_mode") or want), res["detail"])
    return res


def stop_session(profile_id: str, *, bg_id: str | None = None, pid: int | None = None, remove: bool = False,
                 session_id: str | None = None, proc_start=None, tree: bool = True, cfg=None) -> dict:
    """Stop a dispatched session: `claude stop` (+ `claude rm` with remove, which only takes it off
    the background list; the conversation stays resumable) or, for a headless one, its process
    (and, with `tree`, what it started; pass the launch result's proc_start so a reused pid is
    never hit).
    With only `session_id`, the background id or live pid is looked up. A process that has
    already ended counts as stopped."""
    from . import roster
    prof = check_profile(profile_id, cfg)
    if not bg_id and not pid and session_id:
        st = job_state(prof, str(session_id)[:8])
        if st and st.get("sessionId") == session_id:
            bg_id = str(session_id)[:8]
        else:
            f = live_session_file(prof, session_id)
            if f:
                bg_id = f.get("jobId") or None
                pid = None if bg_id else f.get("pid")
    if bg_id:
        if not _SHORT_RE.match(str(bg_id)):
            raise DispatchError("bad background session id %r" % (bg_id,))
        rc, out = run_cli(prof, ["stop", bg_id])
        ok = rc == 0 or bool(_NO_SESSION_RE.search(out))
        if remove:
            run_cli(prof, ["rm", bg_id])
        return {"ok": ok, "detail": _tail(out, 200)}
    if pid:
        if proc_start is None:
            files = [f for f in session_files(prof) if f.get("pid") == pid]
            mine = [f for f in files if session_id and f.get("sessionId") == session_id]
            proc_start = ((mine or files or [{}])[0]).get("procStart")
        if not roster.pid_alive(pid, proc_start):
            return {"ok": True, "detail": "pid %s has already ended" % pid}
        ok = terminate_pid(pid, proc_start, tree=tree)
        return {"ok": ok, "detail": ("terminated pid %s" % pid) if ok else "pid %s is not a running claude.exe" % pid}
    return {"ok": False, "detail": "nothing to stop"}
