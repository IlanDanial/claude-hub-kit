"""Send a message to a Claude Code session, or start a new one.

Live session with a registered endpoint ("pipe"): connect to its messaging socket
(`\\\\.\\pipe\\LOCAL\\cc-msg-<hex>` on Windows), write one auth line and one user line
(newline-delimited JSON), close:

    {"type":"auth","token":"<CLAUDE_CODE_MESSAGING_TOKEN of that session>"}
    {"type":"user","message":{"role":"user","content":"<text>"}}

The session queues the message like typed input. Claude Code may hold a message from
another session for its user's approval instead (its cross-session rules; setup's `full`
preset sets `crossSessionInbound: "accept"` in the profiles' settings for that reason).

Session not live ("resume"): `claude -p --resume <id> <text>` under the session's
profile (clean environment; CLAUDE_CONFIG_DIR set, or left unset for the standard folder),
in the session's cwd, detached; its output goes to <data dir>/logs/.

Live session without a registered endpoint: not sendable (view only).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid as _uuid
from datetime import datetime, timezone
from pathlib import Path

from . import config as hubconfig
from . import roster

MAX_TEXT = 100_000
PIPE_TIMEOUT_S = 10.0
AUTH_CACHE_S = 600
PERMISSION_MODES = ("default", "acceptEdits", "auto", "plan", "bypassPermissions",
                    "dontAsk")
_PIPE_RE = re.compile(r"^\\\\\.\\pipe\\(LOCAL\\)?cc-msg-[0-9a-fA-F]{16,64}$")
_SESSION_RE = re.compile(r"^[0-9a-fA-F-]{8,64}$")
_auth_cache: dict[str, tuple[float, bool, str]] = {}
_auth_lock = threading.Lock()

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
ERROR_PIPE_BUSY = 231


def _cfg(cfg=None):
    return cfg if cfg is not None else hubconfig.load()


def _signed_out(profile, why) -> str:
    text = "the %s account can't run sessions from the hub: %s" % (profile.id, why)
    if "not logged in" in str(why):
        text += " (open Claude Code under that account and sign in)"
    return text


# --------------------------------------------------------------------------------------
# pipe
# --------------------------------------------------------------------------------------
def frames(token: str, text: str) -> bytes:
    """The two protocol lines (auth, then the user message)."""
    auth = json.dumps({"type": "auth", "token": token}, separators=(",", ":"))
    user = json.dumps({"type": "user", "message": {"role": "user", "content": text}},
                      ensure_ascii=False, separators=(",", ":"))
    return (auth + "\n" + user + "\n").encode("utf-8")


def pipe_send(socket_path: str, token: str, text: str, timeout: float = PIPE_TIMEOUT_S,
              read_reply: float = 0.0) -> dict:
    """Write the auth and user lines to a session's messaging pipe. With `read_reply`
    seconds, also collect whatever the session writes back (diagnostics; the token is
    never part of the result)."""
    if not socket_path or (sys.platform == "win32" and not _PIPE_RE.match(socket_path)):
        return {"ok": False, "detail": "not a Claude Code messaging pipe"}
    deadline = time.monotonic() + timeout
    fh = None
    last = None
    while fh is None:
        try:
            fh = open(socket_path, "r+b", buffering=0)
        except FileNotFoundError:
            return {"ok": False, "detail": "pipe not found (session gone?)"}
        except PermissionError as exc:
            last = exc
            try:
                fh = open(socket_path, "wb", buffering=0)
            except OSError as exc2:
                last = exc2
        except OSError as exc:
            last = exc
            if getattr(exc, "winerror", None) != ERROR_PIPE_BUSY:
                return {"ok": False, "detail": "cannot open pipe: %s" % exc.strerror}
        if fh is None:
            if time.monotonic() >= deadline:
                return {"ok": False, "detail": "pipe busy or refused: %s" % last}
            time.sleep(0.1)
    reply: list[bytes] = []
    try:
        # One synchronous handle: a blocking read on another thread would serialize
        # with (and break) the write, so replies are only polled with PeekNamedPipe.
        fh.write(frames(token, text))
        fh.flush()
        if read_reply > 0 and fh.readable():
            reply = _poll_reply(fh, read_reply)
    except OSError as exc:
        return {"ok": False, "detail": "write failed: %s" % (exc.strerror or exc)}
    finally:
        try:
            fh.close()
        except OSError:
            pass
    out = {"ok": True, "detail": "written to pipe"}
    if reply:
        out["reply"] = b"".join(reply).decode("utf-8", "replace")[:2000]
    return out


def _poll_reply(fh, seconds: float) -> list[bytes]:
    if sys.platform != "win32":
        return []
    import ctypes
    import msvcrt
    from ctypes import wintypes as wt
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    peek = k32.PeekNamedPipe
    peek.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p,
                     ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    handle = msvcrt.get_osfhandle(fh.fileno())
    out: list[bytes] = []
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        avail = wt.DWORD(0)
        if not peek(handle, None, 0, None, ctypes.byref(avail), None):
            break                           # closed by the session
        if avail.value:
            out.append(fh.read(min(avail.value, 65536)))
        else:
            time.sleep(0.05)
    return out


# --------------------------------------------------------------------------------------
# claude CLI
# --------------------------------------------------------------------------------------
def logged_in(profile) -> tuple[bool, str]:
    """`claude auth status` for a profile, cached for AUTH_CACHE_S."""
    now = time.monotonic()
    with _auth_lock:
        hit = _auth_cache.get(profile.id)
        if hit and now - hit[0] < AUTH_CACHE_S:
            return hit[1], hit[2]
    ok, detail = False, "unknown"
    try:
        r = subprocess.run(hubconfig.claude_exe() + ["auth", "status"], env=profile.env(),
                           capture_output=True, timeout=20, stdin=subprocess.DEVNULL,
                           creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0)
        text = r.stdout.decode("utf-8", "replace")
        start = text.find("{")
        data = json.loads(text[start:]) if start >= 0 else {}
        ok = bool(data.get("loggedIn"))
        detail = "logged in" if ok else "not logged in for the CLI"
    except subprocess.TimeoutExpired:
        detail = "auth status timed out"
    except (OSError, ValueError) as exc:
        detail = "auth status failed: %s" % type(exc).__name__
    with _auth_lock:
        _auth_cache[profile.id] = (now, ok, detail)
    return ok, detail


def _spawn(profile, args: list[str], cwd: str, log_name: str, cfg=None) -> subprocess.Popen:
    """claude <args>, detached, its output in <data dir>\\logs (the data dir of `cfg`)."""
    cfg = _cfg(cfg)
    logs = Path(cfg.data_dir) / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    log_path = logs / ("%s-%s.log" % (log_name, stamp))
    log = open(log_path, "ab")
    flags = 0
    if sys.platform == "win32":
        flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    try:
        return subprocess.Popen(hubconfig.claude_exe() + args, cwd=cwd, env=profile.env(),
                                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                creationflags=flags, close_fds=True)
    finally:
        log.close()


def _session_cwd(conn, profile_id, session_id) -> str | None:
    row = conn.execute("SELECT cwd FROM sessions WHERE profile = ? AND session_id = ?",
                       [profile_id, session_id]).fetchone()
    if row and row[0]:
        return row[0]
    row = conn.execute("SELECT cwd FROM roster WHERE profile = ? AND session_id = ?",
                       [profile_id, session_id]).fetchone()
    return row[0] if row and row[0] else None


def resume(conn, profile, session_id: str, text: str,
           permission_mode: str = "auto", cfg=None) -> dict:
    ok, why = logged_in(profile)
    if not ok:
        return {"ok": False, "via": "resume", "detail": _signed_out(profile, why)}
    cwd = _session_cwd(conn, profile.id, session_id)
    if not cwd or not os.path.isdir(cwd):
        return {"ok": False, "via": "resume", "detail": "session folder not found"}
    if permission_mode not in PERMISSION_MODES:
        permission_mode = "default"
    try:
        proc = _spawn(profile, ["-p", "--resume", session_id, "--permission-mode",
                                permission_mode, text], cwd, "resume-%s" % session_id[:8], cfg=cfg)
    except OSError as exc:
        return {"ok": False, "via": "resume", "detail": "cannot start claude: %s" % exc}
    return {"ok": True, "via": "resume", "detail": "claude -p --resume started (pid %d)"
            % proc.pid, "pid": proc.pid}


# --------------------------------------------------------------------------------------
# public API
# --------------------------------------------------------------------------------------
def send(conn, profile: str, session_id: str, text: str, *, cfg=None) -> dict:
    """Deliver `text` to a session. Returns {ok, via, detail}. `cfg`: the hub's config
    (default: config.json)."""
    cfg = _cfg(cfg)
    prof = cfg.profile(profile)
    if prof is None:
        return {"ok": False, "via": "none", "detail": "unknown profile"}
    if not isinstance(session_id, str) or not _SESSION_RE.match(session_id):
        return {"ok": False, "via": "none", "detail": "bad session id"}
    if not isinstance(text, str) or not text.strip():
        return {"ok": False, "via": "none", "detail": "empty message"}
    if len(text) > MAX_TEXT:
        return {"ok": False, "via": "none", "detail": "message longer than %d chars" % MAX_TEXT}
    row = roster.get_session(conn, profile, session_id)
    if row is None:
        return {"ok": False, "via": "none", "detail": "unknown session"}
    if row["live"]:
        if row["send_via"] != "pipe":
            return {"ok": False, "via": "none",
                    "detail": "session is running but has no registered messaging endpoint "
                              "(view only)"}
        ep = roster.endpoint_for(conn, profile, session_id)
        if not ep or not ep.get("token"):
            return {"ok": False, "via": "none", "detail": "no endpoint token"}
        res = pipe_send(ep["socket_path"], ep["token"], text)
        return {"ok": res["ok"], "via": "pipe", "detail": res["detail"]}
    return resume(conn, prof, session_id, text, cfg=cfg)


def start(profile: str, cwd: str, prompt: str, permission_mode: str = "auto", *, cfg=None) -> dict:
    """Start a new headless session (`claude -p --session-id <new id>`) under a profile,
    detached. Returns {ok, session_id, detail}."""
    cfg = _cfg(cfg)
    prof = cfg.profile(profile)
    if prof is None:
        return {"ok": False, "session_id": None, "detail": "unknown profile"}
    if not isinstance(prompt, str) or not prompt.strip():
        return {"ok": False, "session_id": None, "detail": "empty prompt"}
    if len(prompt) > MAX_TEXT:
        return {"ok": False, "session_id": None, "detail": "prompt too long"}
    if not cwd or not os.path.isdir(cwd):
        return {"ok": False, "session_id": None, "detail": "folder not found"}
    if permission_mode not in PERMISSION_MODES:
        return {"ok": False, "session_id": None, "detail": "unknown permission mode"}
    ok, why = logged_in(prof)
    if not ok:
        return {"ok": False, "session_id": None, "detail": _signed_out(prof, why)}
    sid = str(_uuid.uuid4())
    try:
        proc = _spawn(prof, ["-p", "--session-id", sid, "--permission-mode", permission_mode,
                             prompt], os.path.abspath(cwd), "start-%s" % sid[:8], cfg=cfg)
    except OSError as exc:
        return {"ok": False, "session_id": None, "detail": "cannot start claude: %s" % exc}
    return {"ok": True, "session_id": sid, "pid": proc.pid,
            "detail": "started headless session (pid %d)" % proc.pid}
