"""Claude Hub HTTP server.

One process owns the DuckDB file (single writer). FastAPI listens on 127.0.0.1 only;
Tailscale `serve` is the only way in from outside. Background threads:

* ingest loop: ``ingest_all(max_seconds=20)`` every 60 s at below-normal priority,
  followed by ``search.ensure_index`` (lazy, DATA decides when to rebuild);
* roster refresh every 15 s (also re-reads config.json, so a new passcode, profile or option
  applies without a restart), then the coordination board's sweep (expired leases; claims of
  sessions the roster shows ended);
* Drive reports every 10 s (``hub.drive_reports``): NEEDS YOU / hourly / daily status files in
  the Google Drive folder that Duet's scheduled jobs read (event-bus events wake it); off
  unless config.json enables them and names a folder;
* hook worker: ``/api/hook`` only enqueues, this thread registers endpoints and records events;
  a SessionEnd also releases that session's board claims (``hub.board.release_session``);
  every processed event also goes to ``hub.jobs.on_hook_event`` (job completion, usage limits);
* dispatcher: ``hub.jobs.run_forever`` (queued, scheduled and recurring jobs, each a live
  background session started through ``hub.dispatch`` in the configured permission mode),
  when config ``dispatch_enabled`` (default true). ``POST /api/dispatch`` wakes it so a job
  for "now" starts at once.

Nothing here assumes particular accounts: the profiles, which of them the hub may dispatch
to, their aliases and the permission mode of dispatched sessions all come from config.json
(``hub.config``: ``Config.profiles``, ``Profile.dispatch`` / ``alias`` / ``chrome``,
``Config.permission_mode``). ``GET /api/profiles`` gives the same list to the phone app and
the connector.

Every thread talks to DuckDB through its own cursor (``Hub.cursor()``, a ``hub.db.Conn``:
it never leaves a result, and so a transaction, open while the thread is idle); writers retry
on transaction conflicts. The roster loop also watches the WAL's size (``Hub.wal_check``).
Live UI updates go out over Server-Sent Events (``/api/events``).
No response or log line ever carries a token or secret: JSON output is scrubbed by key
name and known secret values are redacted.
"""
from __future__ import annotations

import asyncio
import base64
import collections
import ctypes
import hashlib
import hmac
import importlib
import json
import logging
import os
import queue
import re
import secrets
import struct
import sys
import threading
import time
import zlib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.datastructures import Headers
from starlette.staticfiles import StaticFiles

from . import db as hubdb
from . import stamp

log = logging.getLogger("hub.server")

VERSION = "0.1.0"
STATIC_DIR = Path(__file__).with_name("static")
COOKIE_NAME = "hub_session"
COOKIE_MAX_AGE = 30 * 86400
LOGIN_MAX_FAILURES = 5          # per client per window
LOGIN_GLOBAL_MAX_FAILURES = 30  # all clients together per window
LOGIN_WINDOW = 600.0            # seconds
HOOK_MAX_BYTES = 4 * 1024 * 1024
DRIVE_INTERVAL = 10.0           # seconds between Drive-report passes (hub/drive_reports.py)
JOBS_INTERVAL = 30.0            # seconds between dispatcher passes (hub/jobs.py)
# DuckDB checkpoints by itself when the WAL passes 16 MiB. A WAL past this size means it could
# not (a transaction is being held open somewhere): Hub.wal_check then checkpoints and logs it.
WAL_CHECKPOINT_BYTES = 64 * 1024 * 1024
WAL_BLOCKED_WARN_AFTER = 60.0   # seconds a needed checkpoint may stay refused before a warning
WAL_WARN_GAP = 600.0            # seconds between those warnings
BYPASS = "bypassPermissions"    # config.json permission_mode: this, or "auto" (the default)
JOB_STATUSES = ("queued", "starting", "running", "done", "failed", "cancelled")
JOB_ACTIVE = ("queued", "starting", "running")
DISPATCH_WAIT_S = 15.0          # how long POST /api/dispatch waits for a "now" job to start
MAX_PROMPT = 100_000
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-\[\]]{0,79}$")
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_PROFILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_PIPE_RE = re.compile(r"^\\\\\.\\pipe\\[A-Za-z0-9_.\-\\]{1,200}$")
_FORWARDED_HEADERS = ("x-forwarded-for", "x-forwarded-host", "x-real-ip", "forwarded",
                      "tailscale-user-login", "tailscale-user-name", "tailscale-headers-info")


# --------------------------------------------------------------------------- DATA library

class _Lib:
    """Lazy accessor for DATA's modules (``hub.config``, ``hub.roster`` ...).

    Tests pass a namespace of fakes instead.
    """

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        mod = importlib.import_module(f"hub.{name}")
        setattr(self, name, mod)
        return mod


# --------------------------------------------------------------------------- helpers

_SECRET_KEY_RE = re.compile(
    r"token(?:_|$)|secret|passcode|password|passwd|credential|api_?key|authorization|cookie|"
    r"socket_?path|messaging_?socket", re.I)


def scrub(obj: Any) -> Any:
    """Drop dict keys that look like secrets (token, secret, passcode ...), recursively.

    Token *counts* (``input_tokens``, ``tokens``) are kept.
    """
    if isinstance(obj, dict):
        return {k: scrub(v) for k, v in obj.items()
                if not (isinstance(k, str) and _SECRET_KEY_RE.search(k))}
    if isinstance(obj, (list, tuple)):
        return [scrub(v) for v in obj]
    return obj


class Redactor:
    """Replaces known secret values (and env-style token assignments) inside strings.

    Linear time: one regex pass finds word-like runs, each run is checked against a set of
    known secrets (exact, or as a substring at the known secret lengths). Secrets are the
    api_token, hook_secret and every messaging token seen in a hook (32 hex chars today).
    """

    _ENV_RE = re.compile(
        r"((?:CLAUDE_CODE_MESSAGING_TOKEN|HUB_API_TOKEN|HUB_HOOK_SECRET|X-Msg-Token|X-Hub-Secret)"
        r"[\"']?\s*[:=]\s*[\"']?)[^\s\"',;]+", re.I)
    _RUN_RE = re.compile(r"[A-Za-z0-9_\-]{12,}")
    _RUN_CHARS = re.compile(r"^[A-Za-z0-9_\-]+$")
    MAX_VALUES = 5000

    def __init__(self) -> None:
        self._values: set[str] = set()
        self._lens: tuple[int, ...] = ()
        self._odd: tuple[str, ...] = ()  # secrets with characters outside _RUN_RE (rare)
        self._lock = threading.Lock()

    def add(self, value: Any) -> None:
        if not isinstance(value, str) or len(value) < 12 or value in self._values:
            return
        with self._lock:
            if len(self._values) >= self.MAX_VALUES:  # bounded; old session tokens are dead anyway
                self._values = set(list(self._values)[self.MAX_VALUES // 2:])
            self._values.add(value)
            self._lens = tuple(sorted({len(v) for v in self._values if self._RUN_CHARS.match(v)}, reverse=True))
            self._odd = tuple(v for v in self._values if not self._RUN_CHARS.match(v))

    def _run(self, m: re.Match) -> str:
        run = m.group(0)
        values, lens = self._values, self._lens
        if run in values:
            return "[redacted]"
        n = len(run)
        if not lens or n <= lens[-1]:
            return run
        out, start, i = [], 0, 0
        while i < n:
            hit = next((ln for ln in lens if i + ln <= n and run[i:i + ln] in values), 0)
            if hit:
                out.append(run[start:i])
                out.append("[redacted]")
                i += hit
                start = i
            else:
                i += 1
        if not out:
            return run
        out.append(run[start:])
        return "".join(out)

    def text(self, s: str) -> str:
        s = self._ENV_RE.sub(r"\1[redacted]", s)
        if self._values:
            s = self._RUN_RE.sub(self._run, s)
            for v in self._odd:
                if v in s:
                    s = s.replace(v, "[redacted]")
        return s

    def redact(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self.text(obj)
        if isinstance(obj, dict):
            return {k: self.redact(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.redact(v) for v in obj]
        return obj


def ui_state(row: dict) -> str:
    """The session's badge: working | needs_you | idle | ended. Rows from roster.list_sessions
    carry the canonical value (roster.session_state) and it is returned as is; the fallback
    below only serves rows that don't have it (raw roster rows, old callers)."""
    canon = row.get("ui_state")
    if canon in ("working", "needs_you", "idle", "ended"):
        return canon
    if row.get("needs_attention"):
        return "needs_you"
    if not row.get("live"):
        return "ended"
    s = f"{row.get('status') or ''} {row.get('state') or ''}".lower()
    if any(w in s for w in ("wait", "input", "permission", "blocked", "elicit")):
        return "needs_you"
    if any(w in s for w in ("busy", "work", "running", "thinking", "streaming", "tool", "compact")):
        return "working"
    return "idle"


_REL_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*$", re.I)


def parse_since(since: str | None) -> datetime | None:
    """'15m' / '2h' / '3d' / '1w' / ISO timestamp -> naive UTC datetime (the DB's convention:
    TIMESTAMP columns hold naive UTC). Naive ISO input is taken as UTC. '' -> None."""
    if since is None or not str(since).strip():
        return None
    m = _REL_RE.match(str(since))
    if m:
        n, unit = float(m.group(1)), m.group(2).lower()
        secs = n * {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[unit]
        return datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=secs)
    s = str(since).strip().replace("Z", "+00:00").replace(" ", "T", 1)
    dt = datetime.fromisoformat(s)
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


def jsonify(obj: Any) -> Any:
    """JSON-safe copy. Naive datetimes are UTC (DB convention) and get a 'Z'; ints beyond
    2**53 become strings (JS precision); NaN/inf become null."""
    if obj is None or isinstance(obj, (str, bool)):
        return obj
    if isinstance(obj, int):
        return str(obj) if abs(obj) > 2 ** 53 else obj
    if isinstance(obj, float):
        return obj if obj == obj and obj not in (float("inf"), float("-inf")) else None
    if isinstance(obj, dict):
        return {str(k): jsonify(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [jsonify(v) for v in obj]
    if isinstance(obj, datetime):
        if obj.tzinfo is not None:
            obj = obj.astimezone(timezone.utc).replace(tzinfo=None)
        return obj.isoformat() + "Z"
    if isinstance(obj, date):
        return obj.isoformat()
    if isinstance(obj, (bytes, bytearray)):
        return None
    return jsonable_encoder(obj)


def _norm_dir(p: str | os.PathLike | None) -> str:
    s = str(p or "").strip().strip('"').strip("'")
    # Uninterpolated placeholders ("$CLAUDE_CONFIG_DIR", "${...}", "%...%") mean "unset".
    if not s or s.startswith("$") or (s.startswith("%") and s.endswith("%")):
        return ""
    s = os.path.expanduser(s)
    return os.path.normcase(os.path.normpath(s)).rstrip("\\/")


def profile_for_hook(profiles: list, header_dir: str | None, transcript_path: str | None = None) -> str:
    """Map an ``X-Hub-Profile`` header (a CLAUDE_CONFIG_DIR value) to a profile id.

    Empty / uninterpolated header = the default profile, unless the hook's transcript_path
    sits under another profile's config dir (that is ground truth).
    """
    norm = {_norm_dir(p.config_dir): p.id for p in profiles}
    h = _norm_dir(header_dir)
    if h and h in norm:
        return norm[h]
    tp = _norm_dir(transcript_path)
    if tp:
        for d, pid in sorted(norm.items(), key=lambda kv: -len(kv[0])):
            if d and tp.startswith(d + os.sep):
                return pid
    if not h:
        default = next((p for p in profiles if getattr(p, "env_unset", False)), None)
        return default.id if default else "default"
    base = os.path.basename(h)
    if base.startswith(".claude-"):
        derived = re.sub(r"[^A-Za-z0-9_-]", "", base[len(".claude-"):])
        if derived:
            return derived
    return "unknown"


# --------------------------------------------------------------------------- profiles (config.json)

def permission_mode(cfg) -> str:
    """The mode sessions the hub starts run in: config.json `permission_mode`, "auto" (the
    default) or "bypassPermissions". Bypass only ever with the Duet guard: while the guard's
    settings file is not there the dispatcher starts sessions in auto mode (hub.dispatch
    target_mode), so that is the answer here too."""
    if getattr(cfg, "permission_mode", None) != BYPASS:
        return "auto"
    guard = getattr(cfg, "guard_file", None)
    return BYPASS if callable(guard) and guard() else "auto"


def mode_word(cfg) -> str:
    """That mode as a word for sentences: 'auto' | 'bypass'."""
    return "bypass" if permission_mode(cfg) == BYPASS else "auto"


def is_dispatchable(profile) -> bool:
    """May the hub start / resume sessions under this profile? (`dispatch` in its config.json
    entry, true unless set to false.)"""
    return profile is not None and bool(getattr(profile, "dispatch", True))


def profile_alias(profile) -> str:
    """The command the owner types for this account (config.json `alias`), or ''."""
    return str(getattr(profile, "alias", "") or "").strip()


def profile_label(profile) -> str:
    """'id (alias)' when the profile has an alias, else its id."""
    alias = profile_alias(profile)
    return "%s (%s)" % (profile.id, alias) if alias and alias != profile.id else str(profile.id)


def ids_text(profiles) -> str:
    """'personal, team' for messages; '(none)' when the list is empty."""
    return ", ".join(str(p.id) for p in profiles) or "(none)"


def _accepts(fn, name: str) -> bool:
    """Does this callable take a keyword argument `name`? (optional hub/jobs.py features)"""
    import inspect
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _is_conflict(e: BaseException) -> bool:
    return "TransactionException" in type(e).__name__ or "conflict" in str(e).lower()


def _safe_rollback(cur) -> None:
    try:
        cur.rollback()
    except Exception:
        pass


def _lower_thread_priority() -> None:
    """Below-normal priority for the calling thread (ingest). Best effort."""
    try:
        if sys.platform == "win32":
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetCurrentThread.restype = wintypes.HANDLE
            k32.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
            k32.SetThreadPriority(k32.GetCurrentThread(), -1)  # THREAD_PRIORITY_BELOW_NORMAL
        elif hasattr(os, "setpriority"):
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 5)
    except Exception:  # pragma: no cover - platform dependent
        pass


def _client_host(scope) -> str:
    client = scope.get("client")
    return client[0] if client else ""


def _is_forwarded(headers: Headers) -> bool:
    return any(h in headers for h in _FORWARDED_HEADERS)


def client_key(scope, headers: Headers) -> str:
    """Identity for login rate limiting. Behind `tailscale serve` every peer is 127.0.0.1,
    so use the hop the proxy appended (last X-Forwarded-For entry)."""
    xff = headers.get("x-forwarded-for")
    if xff:
        last = xff.split(",")[-1].strip()
        if last:
            return last
    return _client_host(scope) or "?"


def _is_https(scope, headers: Headers) -> bool:
    return (scope.get("scheme") == "https"
            or headers.get("x-forwarded-proto", "").lower() == "https"
            or headers.get("host", "").split(":")[0].endswith(".ts.net"))


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


# --------------------------------------------------------------------------- auth pieces

class LoginLimiter:
    """5 failed passcodes per 10 minutes per client -> locked until the window clears.
    A global cap stops a distributed guess (all tailnet peers together)."""

    def __init__(self, per_client: int = LOGIN_MAX_FAILURES, global_max: int = LOGIN_GLOBAL_MAX_FAILURES,
                 window: float = LOGIN_WINDOW, clock: Callable[[], float] = time.monotonic):
        self.per_client, self.global_max, self.window, self.clock = per_client, global_max, window, clock
        self._fails: dict[str, collections.deque] = {}
        self._global: collections.deque = collections.deque()
        self._lock = threading.Lock()

    def _prune(self, dq: collections.deque, now: float) -> None:
        while dq and now - dq[0] >= self.window:
            dq.popleft()

    def locked_for(self, key: str) -> float:
        """Seconds until this client may try again (0 = allowed)."""
        now = self.clock()
        with self._lock:
            waits = [0.0]
            dq = self._fails.get(key)
            if dq is not None:
                self._prune(dq, now)
                if len(dq) >= self.per_client:
                    waits.append(dq[-self.per_client] + self.window - now)
            self._prune(self._global, now)
            if len(self._global) >= self.global_max:
                waits.append(self._global[-self.global_max] + self.window - now)
            return max(waits)

    def fail(self, key: str) -> int:
        """Record a failure; returns attempts left before lockout."""
        now = self.clock()
        with self._lock:
            dq = self._fails.setdefault(key, collections.deque())
            self._prune(dq, now)
            dq.append(now)
            self._global.append(now)
            if len(self._fails) > 10000:
                self._fails = {k: v for k, v in self._fails.items() if v}
            return max(0, self.per_client - len(dq))

    def reset(self, key: str) -> None:
        with self._lock:
            self._fails.pop(key, None)


class SessionSigner:
    """Stateless UI session cookie: ``issued.nonce.hmac``.

    The key derives from api_token + passcode_hash, so setting a new passcode (or rotating the
    api token) signs every device out. Logout revokes the nonce in memory.
    """

    def __init__(self, get_cfg: Callable[[], Any]):
        self._get_cfg = get_cfg
        self._revoked: set[str] = set()

    def _key(self) -> bytes | None:
        cfg = self._get_cfg()
        ph = getattr(cfg, "passcode_hash", None)
        tok = getattr(cfg, "api_token", None)
        if not ph or not tok:
            return None
        return hmac.new(str(tok).encode(), b"hub-ui-session\0" + str(ph).encode(), hashlib.sha256).digest()

    def issue(self) -> str:
        key = self._key()
        if key is None:
            raise RuntimeError("passcode not set")
        body = f"{int(time.time())}.{secrets.token_urlsafe(12)}"
        return f"{body}.{_b64(hmac.new(key, body.encode(), hashlib.sha256).digest())}"

    def verify(self, value: str | None) -> bool:
        if not value or value.count(".") != 2:
            return False
        key = self._key()
        if key is None:
            return False
        issued, nonce, sig = value.split(".")
        want = _b64(hmac.new(key, f"{issued}.{nonce}".encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig.encode(), want.encode()):
            return False
        try:
            age = time.time() - int(issued)
        except ValueError:
            return False
        return -300 < age < COOKIE_MAX_AGE and nonce not in self._revoked

    def revoke(self, value: str | None) -> None:
        if value and value.count(".") == 2 and self.verify(value):
            self._revoked.add(value.split(".")[1])


# --------------------------------------------------------------------------- SSE bus

class EventBus:
    """Fan-out from worker threads to SSE subscribers (one asyncio.Queue each)."""

    def __init__(self) -> None:
        self._subs: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()
        self._lock = threading.Lock()
        self.serialize: Callable[[Any], str] = lambda d: json.dumps(d, default=str)
        # In-process listeners, called with the event kind only (the Drive reports' wake-up).
        self.listeners: list[Callable[[str | None], None]] = []

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        with self._lock:
            self._subs.add((loop, q))
        return q

    def unsubscribe(self, loop, q) -> None:
        with self._lock:
            self._subs.discard((loop, q))

    @property
    def subscribers(self) -> int:
        return len(self._subs)

    def publish(self, kind: str | None, data: Any = None) -> None:
        for fn in list(self.listeners):
            try:
                fn(kind)
            except Exception:  # a listener never breaks the bus
                pass
        msg = (kind, None if kind is None else self.serialize(data))
        with self._lock:
            subs = list(self._subs)
        for loop, q in subs:
            try:
                loop.call_soon_threadsafe(_put_latest, q, msg)
            except RuntimeError:  # loop closed
                self.unsubscribe(loop, q)

    def close(self) -> None:
        self.publish(None)


def _put_latest(q: asyncio.Queue, msg) -> None:
    if q.full():
        try:
            q.get_nowait()
        except asyncio.QueueEmpty:
            pass
    q.put_nowait(msg)


# --------------------------------------------------------------------------- dispatcher plumbing

class RunnerEvent:
    """The stop event handed to ``jobs.run_forever``. It is set when the hub stops; its
    ``wait()`` also returns early when the hub kicks the runner (a job for "now" was queued),
    so the job starts at once instead of on the next 30 s pass."""

    def __init__(self, stopping: threading.Event):
        self._stop = stopping
        self._kick = threading.Event()

    def is_set(self) -> bool:
        return self._stop.is_set()

    isSet = is_set

    def set(self) -> None:
        self._stop.set()
        self._kick.set()

    def kick(self) -> None:
        self._kick.set()

    def wait(self, timeout: float | None = None) -> bool:
        if not self._stop.is_set():
            self._kick.wait(timeout)
            self._kick.clear()
        return self._stop.is_set()


class LiveConfig:
    """The hub's current config (config.json is re-read every 15 s), for code that keeps a cfg
    for a long time (the dispatcher's runner). ``profile(id)`` works on any config object."""

    def __init__(self, hub: "Hub"):
        self._hub = hub

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)
        return getattr(self._hub.cfg, name)

    def profile(self, profile_id: str):
        return self._hub.profile(profile_id)

    def __bool__(self) -> bool:
        return True

    def __repr__(self) -> str:
        return "LiveConfig(%r)" % (self._hub.cfg,)


# --------------------------------------------------------------------------- the hub

class Hub:
    """Server state: config, DB connection + per-thread cursors, threads, auth helpers."""

    def __init__(self, cfg, conn, lib=None, *, ingest: bool = True, roster: bool = True,
                 ingest_interval: float = 60.0, ingest_max_seconds: float = 20.0,
                 roster_interval: float = 15.0, drive: bool = True,
                 drive_interval: float = DRIVE_INTERVAL, jobs: bool = True,
                 jobs_interval: float = JOBS_INTERVAL):
        self.cfg = cfg
        self.conn = conn
        self.lib = lib if lib is not None else _Lib()
        self.enable_ingest, self.enable_roster = ingest, roster
        self.ingest_interval, self.ingest_max_seconds = ingest_interval, ingest_max_seconds
        self.roster_interval = roster_interval
        self.stopping = threading.Event()
        self.started_at = time.time()
        self._local = threading.local()
        self._cursors: list = []       # (thread, its cursor)
        self._cursor_lock = threading.Lock()
        self._wal_path: Path | None | bool = None     # False: no WAL file (in-memory DB, a fake)
        self._wal_warned = float("-inf")
        self._wal_blocked_at: float | None = None
        self.wal_status: dict[str, Any] = {"bytes": None, "checkpoints": 0, "last_checkpoint": None,
                                           "blocked_since": None, "last_error": None}
        self.bus = EventBus()
        self.redactor = Redactor()
        self.redactor.add(getattr(cfg, "api_token", None))
        self.redactor.add(getattr(cfg, "hook_secret", None))
        self.bus.serialize = lambda d: json.dumps(self.clean(d), default=str)
        self.limiter = LoginLimiter()
        self.signer = SessionSigner(lambda: self.cfg)
        self.hooks: queue.Queue = queue.Queue(maxsize=5000)
        self._threads: dict[str, threading.Thread] = {}
        self._last_states: dict[tuple[str, str], str] | None = None
        self.request_exit: Callable[[], None] | None = None
        self.ingest_status: dict[str, Any] = {
            "enabled": ingest, "running": False, "passes": 0, "last_started": None,
            "last_finished": None, "last_seconds": None, "last": None, "last_error": None}
        self.roster_status: dict[str, Any] = {"enabled": roster, "last": None, "last_error": None, "count": None}
        self.hook_status: dict[str, Any] = {"received": 0, "processed": 0, "dropped": 0, "errors": 0, "last": None}
        self._endpoints_seen: dict[tuple[str, str], str] = {}  # (profile, sid) -> sha256(socket, token)
        self._ingest_wake = threading.Event()  # hook events nudge a short extra ingest pass
        self._last_pass_start = 0.0
        self.nudge_min_gap = NUDGE_MIN_GAP
        self.auth: dict[str, dict] = {}  # profile id -> {"logged_in": bool | None, "checked": epoch}
        self.capacity: dict | None = None  # hub.capacity.recommend(), refreshed by the roster loop
        self.capacity_at = 0.0
        self._cap_level: str | None = None
        self._cap_alert_at = float("-inf")
        self.enable_drive, self.drive_interval = drive, drive_interval
        self.drive = None  # hub.drive_reports.DriveReports, made by the drive thread
        self.drive_status: dict[str, Any] = {"enabled": None, "passes": 0, "last_error": None}
        # dispatcher (hub/jobs.py): `jobs=False` never ticks the queue (tests)
        self.enable_jobs, self.jobs_interval = jobs, jobs_interval
        self.live_cfg = LiveConfig(self)
        self.jobs_event = RunnerEvent(self.stopping)
        self._tick_lock = threading.Lock()
        self._jobs_import_error: str | None = None
        self.jobs_status: dict[str, Any] = {"enabled": None, "running": False, "started": None,
                                            "last_error": None, "hook_errors": 0}

    # ---- db
    def cursor(self):
        """The calling thread's cursor, a ``hubdb.Conn``: every statement is read to its end
        when it runs, so an idle thread never holds a result, and with it a transaction, open
        (that blocks DuckDB's checkpoints and cleanup for everyone; see ``hub.db.Conn``).
        Cursors of threads that have ended (thread-pool workers come and go) are closed."""
        cur = getattr(self._local, "cur", None)
        if cur is None:
            cur = hubdb.wrap(self.conn.cursor())
            self._local.cur = cur
            with self._cursor_lock:
                dead = [c for t, c in self._cursors if not t.is_alive()]
                self._cursors = [(t, c) for t, c in self._cursors if t.is_alive()]
                self._cursors.append((threading.current_thread(), cur))
            mine, main = hubdb.raw(cur), hubdb.raw(self.conn)
            for c in dead:
                if hubdb.raw(c) is not mine and hubdb.raw(c) is not main:   # (fakes share one object)
                    try:
                        c.close()
                    except Exception:
                        pass
        return cur

    def write(self, fn: Callable, *args, tries: int = 5, **kw):
        """Run a DATA write with this thread's cursor, retrying on DuckDB write conflicts."""
        cur = self.cursor()
        for i in range(tries):
            try:
                return fn(cur, *args, **kw)
            except Exception as e:
                _safe_rollback(cur)
                if i == tries - 1 or not _is_conflict(e):
                    raise
                time.sleep(0.1 * (i + 1))

    # ---- WAL safety net
    def _wal_file(self) -> Path | None:
        if self._wal_path is None:
            try:
                row = self.cursor().execute("SELECT path FROM duckdb_databases() "
                                            "WHERE database_name = current_database()").fetchone()
                self._wal_path = Path(str(row[0]) + ".wal") if row and row[0] else False
            except Exception:
                self._wal_path = False
        return self._wal_path or None

    def wal_check(self) -> dict | None:
        """Safety net, every roster tick. DuckDB checkpoints by itself when the WAL passes
        16 MiB, unless some connection holds a transaction open: then the WAL only grows and
        every later change stays in memory and spills to the temp folder. So a WAL past
        WAL_CHECKPOINT_BYTES is checkpointed here, with a log line; if DuckDB refuses for
        longer than WAL_BLOCKED_WARN_AFTER, a warning says so (at most every WAL_WARN_GAP) and
        /api/stats shows it. Never FORCE CHECKPOINT: that waits for the holder, which may never
        let go, and stops every new transaction meanwhile. Returns None when there was nothing
        to do."""
        wal = self._wal_file()
        if wal is None:
            return None
        st = self.wal_status
        try:
            size = wal.stat().st_size
        except OSError:
            size = 0
        st["bytes"] = size
        if size < WAL_CHECKPOINT_BYTES:
            self._wal_blocked_at = None
            st.update(blocked_since=None, last_error=None)
            return None
        cur = self.cursor()
        err = None
        for _ in range(3):                  # another thread's commit may be in flight: brief retry
            try:
                cur.execute("CHECKPOINT")
                err = None
                break
            except Exception as e:
                _safe_rollback(cur)
                err = f"{type(e).__name__}: {self.redactor.text(str(e))[:200]}"
                if self.stopping.wait(0.2):
                    break
        mb = size / 1048576
        if err is not None:
            now = time.monotonic()
            if self._wal_blocked_at is None:
                self._wal_blocked_at = now
                st["blocked_since"] = _now_iso()
            st["last_error"] = err
            if now - self._wal_blocked_at >= WAL_BLOCKED_WARN_AFTER and now - self._wal_warned >= WAL_WARN_GAP:
                self._wal_warned = now
                log.warning("WAL is %.0f MB and CHECKPOINT is blocked since %s (%s): a connection is holding a "
                            "transaction open, so DuckDB cannot checkpoint or free old row versions; "
                            "restart the hub if this goes on", mb, st["blocked_since"], err)
            return {"checkpointed": False, "wal_bytes": size, "error": err}
        try:
            after = wal.stat().st_size
        except OSError:
            after = 0
        self._wal_blocked_at = None
        self._wal_warned = float("-inf")
        st.update(bytes=after, checkpoints=st["checkpoints"] + 1, last_checkpoint=_now_iso(),
                  blocked_since=None, last_error=None)
        log.info("WAL was %.0f MB (DuckDB's own checkpoint had not run): checkpointed, WAL now %.1f MB",
                 mb, after / 1048576)
        return {"checkpointed": True, "wal_bytes_before": size, "wal_bytes": after}

    # ---- output
    def clean(self, obj: Any) -> Any:
        return self.redactor.redact(jsonify(scrub(obj)))

    def out(self, obj: Any, status: int = 200, headers: dict | None = None) -> JSONResponse:
        return JSONResponse(self.clean(obj), status_code=status, headers=headers)

    def err(self, status: int, msg: str, **extra) -> JSONResponse:
        return self.out({"error": msg, **extra}, status)

    # ---- config
    @property
    def profiles(self) -> list:
        return list(getattr(self.cfg, "profiles", []) or [])

    def profile(self, pid: str):
        return next((p for p in self.profiles if p.id == pid), None)

    @property
    def dispatch_profiles(self) -> list:
        """The profiles the hub may start / resume sessions under (config.json `dispatch`)."""
        return [p for p in self.profiles if is_dispatchable(p)]

    def profile_info(self, p) -> dict:
        """One profile as the API shows it (GET /api/profiles, GET /api/dispatch)."""
        return {"id": p.id, "account": getattr(p, "account", "") or "", "label": profile_label(p),
                "alias": profile_alias(p) or None, "config_dir": str(p.config_dir),
                "dispatch": is_dispatchable(p), "chrome": bool(getattr(p, "chrome", False)),
                "remote_control": bool(getattr(p, "remote_control", False)),
                "logged_in": self.logged_in(p.id)}

    def reload_config(self) -> None:
        try:
            cfg = self.lib.config.load()
        except Exception as e:  # half-written file etc.; keep the old one
            log.debug("config reload failed: %s", type(e).__name__)
            return
        self.cfg = cfg
        self.redactor.add(getattr(cfg, "api_token", None))
        self.redactor.add(getattr(cfg, "hook_secret", None))

    # ---- auth
    def auth_kind(self, headers: Headers) -> str | None:
        """'bearer' | 'cookie' | None"""
        authz = headers.get("authorization", "")
        if authz[:7].lower() == "bearer ":
            tok = str(getattr(self.cfg, "api_token", "") or "")
            given = authz[7:].strip()
            if tok and given and hmac.compare_digest(given.encode(), tok.encode()):
                return "bearer"
            return None
        cookie = _get_cookie(headers, COOKIE_NAME)
        if cookie and self.signer.verify(cookie):
            return "cookie"
        return None

    def hook_auth_error(self, scope, headers: Headers) -> str | None:
        if _client_host(scope) != "127.0.0.1" or _is_forwarded(headers):
            return "hook intake is local only"
        secret = str(getattr(self.cfg, "hook_secret", "") or "")
        given = headers.get("x-hub-secret", "")
        if not secret or not given or not hmac.compare_digest(given.encode(), secret.encode()):
            return "bad hook secret"
        return None

    # ---- hooks
    def enqueue_hook(self, profile: str, hook: dict, sock: str | None, tok: str | None, pid: int | None) -> bool:
        self.hook_status["received"] += 1
        if tok:
            self.redactor.add(tok)
        try:
            self.hooks.put_nowait((profile, hook, sock, tok, pid))
            return True
        except queue.Full:
            self.hook_status["dropped"] += 1
            return False

    def drain_hooks(self) -> int:
        """Process every queued hook on the calling thread (tests, shutdown)."""
        n = 0
        while True:
            try:
                item = self.hooks.get_nowait()
            except queue.Empty:
                return n
            if item is not None:
                self._process_hook(item)
                n += 1

    def _find_pid(self, profile: str, session_id: str) -> int | None:
        p = self.profile(profile)
        if p is None:
            return None
        d = Path(p.config_dir) / "sessions"
        try:
            for f in d.glob("*.json"):
                try:
                    with f.open("r", encoding="utf-8") as fh:
                        data = json.load(fh)
                except Exception:
                    continue
                if data.get("sessionId") == session_id and isinstance(data.get("pid"), int):
                    return data["pid"]
        except OSError:
            pass
        return None

    def _process_hook(self, item) -> None:
        profile, hook, sock, tok, pid = item
        event = hook.get("hook_event_name") or hook.get("event") or ""
        sid = hook.get("session_id") or ""
        try:
            # Any event that carries socket + token registers (upserts) the endpoint, so a session
            # that started while the hub was down becomes messageable on its next prompt/Stop.
            if sock and tok and sid:
                if _PIPE_RE.match(sock) or (os.name != "nt" and sock.startswith("/")):
                    fp = hashlib.sha256(f"{sock}\0{tok}".encode()).hexdigest()
                    if self._endpoints_seen.get((profile, sid)) != fp:
                        if pid is None:
                            pid = self._find_pid(profile, sid)
                        self.write(self.lib.roster.register_endpoint, profile, sid, pid, sock, tok)
                        self._endpoints_seen[(profile, sid)] = fp
                else:
                    log.warning("hook: ignoring malformed messaging socket path for %s/%s", profile, sid[:8])
            alert = self.write(self.lib.alerts.record_event, profile, hook)
            self.hook_status["processed"] += 1
            self.hook_status["last"] = {"at": _now_iso(), "profile": profile, "event": event}
            self.bus.publish("hook", {"profile": profile, "session_id": sid, "event": event,
                                      "notification_type": hook.get("notification_type")})
            if alert:
                self.bus.publish("alert", alert)
            if event in NUDGE_EVENTS and self.enable_ingest:
                self._ingest_wake.set()
        except Exception as e:
            self.hook_status["errors"] += 1
            log.warning("hook %s for %s failed: %s: %s", event, profile, type(e).__name__,
                        self.redactor.text(str(e))[:300])
        self.jobs_hook(profile, hook)
        if event == "SessionEnd" and sid:
            self.board_session_end(profile, sid)

    # ---- dispatcher (hub/jobs.py: the queue; hub/dispatch.py: live background sessions)
    def jobs_mod(self):
        """hub.jobs, or None while it isn't there (or doesn't import)."""
        try:
            return getattr(self.lib, "jobs", None)
        except Exception as e:  # ModuleNotFoundError, or a broken module
            msg = f"{type(e).__name__}: {str(e)[:200]}"
            if msg != self._jobs_import_error:
                self._jobs_import_error = msg
                log.warning("dispatcher unavailable: %s", msg)
            return None

    def dispatch_mod(self):
        try:
            return getattr(self.lib, "dispatch", None)
        except Exception as e:
            log.warning("hub.dispatch unavailable: %s: %s", type(e).__name__, str(e)[:200])
            return None

    def dispatcher_enabled(self) -> bool:
        """config.json `dispatch_enabled` (also read as `dispatcher_enabled`); default true."""
        for key in ("dispatch_enabled", "dispatcher_enabled"):
            v = getattr(self.cfg, key, None)
            if isinstance(v, bool):
                return v
        return True

    def runner_alive(self) -> bool:
        t = self._threads.get("jobs")
        return bool(t is not None and t.is_alive())

    def jobs_hook(self, profile: str, hook: dict) -> None:
        """Every processed hook event goes to the dispatcher (job finished, failed, hit a usage
        limit ...). Never breaks hook processing."""
        mod = self.jobs_mod()
        fn = getattr(mod, "on_hook_event", None) if mod is not None else None
        if not callable(fn):
            return
        kw = {"cfg": self.live_cfg} if _accepts(fn, "cfg") else {}
        try:
            self.write(fn, profile, hook, tries=3, **kw)
        except Exception as e:
            _safe_rollback(self.cursor())
            self.jobs_status["hook_errors"] += 1
            log.warning("jobs: hook %s for %s failed: %s: %s", hook.get("hook_event_name"), profile,
                        type(e).__name__, self.redactor.text(str(e))[:200])

    def _jobs_loop(self) -> None:
        mod = self.jobs_mod()
        st = self.jobs_status
        if mod is None or not callable(getattr(mod, "run_forever", None)):
            st["last_error"] = self._jobs_import_error or "hub/jobs.py has no run_forever"
            return
        st.update(running=True, started=_now_iso(), last_error=None)
        kw = {"publish": self.bus.publish} if _accepts(mod.run_forever, "publish") else {}
        try:
            mod.run_forever(self.cursor, self.jobs_event, self.live_cfg, interval_s=self.jobs_interval, **kw)
        except Exception as e:  # the contract says it never raises; be safe anyway
            _safe_rollback(self.cursor())
            st["last_error"] = f"{type(e).__name__}: {self.redactor.text(str(e))[:200]}"
            log.warning("dispatcher runner died: %s", st["last_error"])
        finally:
            st["running"] = False

    def kick_jobs(self) -> str:
        """Start what is ready now: wake the runner thread ('runner'); with no runner (tests,
        `serve` without background threads) run one pass here ('inline'); 'off' when the
        dispatcher is disabled."""
        mod = self.jobs_mod()
        if mod is None:
            return "off"
        if self.runner_alive():
            self.jobs_event.kick()
            wake = getattr(mod, "wake", None)
            if callable(wake):
                try:
                    wake()
                except Exception:  # noqa: BLE001 - the kick above is enough
                    pass
            return "runner"
        if not (self.enable_jobs and self.dispatcher_enabled()):
            return "off"
        with self._tick_lock:
            self.write(mod.tick, self.live_cfg, tries=3)
        return "inline"

    def wait_job(self, job_id, timeout: float) -> dict | None:
        """Poll a job until it has started (session id known), finished, or says why it waits."""
        mod = self.jobs_mod()
        deadline = time.monotonic() + max(0.0, timeout)
        job = None
        while True:
            try:
                job = mod.get(self.cursor(), job_id)
            except Exception as e:
                _safe_rollback(self.cursor())
                log.debug("wait_job: %s", type(e).__name__)
            if not job:
                return job
            status = job.get("status")
            if status not in ("queued", "starting") or job.get("session_id") or job.get("waiting_reason"):
                return job
            if time.monotonic() >= deadline or self.stopping.is_set():
                return job
            time.sleep(0.4)

    # ---- coordination board (hub/board.py)
    def board_session_end(self, profile: str, sid: str) -> dict | None:
        """A session ended (any reason, /clear included): release its claims and cancel its open
        tasks. Not on Stop: a Duet session's claim has to survive between its turns (the lease
        TTL and the roster sweep cover sessions that die without a SessionEnd)."""
        board = getattr(self.lib, "board", None)
        if board is None:
            return None
        try:
            res = self.write(board.release_session, profile, sid, reason="session_end")
        except Exception as e:
            log.warning("board: releasing %s/%s failed: %s: %s", profile, sid[:8], type(e).__name__, str(e)[:200])
            return None
        if res and (res.get("released") or res.get("cancelled")):
            log.info("board: session %s/%s ended; released %d claim(s), cancelled %d task(s)", profile, sid[:8],
                     res["released"], res["cancelled"])
            self.bus.publish("board", {"session_end": sid, **res})
        return res

    def board_sweep(self) -> dict | None:
        board = getattr(self.lib, "board", None)
        if board is None:
            return None
        res = self.write(board.sweep, tries=3)
        if res and (res.get("expired") or res.get("released") or res.get("cancelled")):
            log.info("board sweep: %s", {k: res[k] for k in ("expired", "released", "cancelled")})
            self.bus.publish("board", {"sweep": res})
        return res

    def _hook_worker(self) -> None:
        while True:
            item = self.hooks.get()
            if item is None:
                return
            self._process_hook(item)

    # ---- roster
    def roster_tick(self) -> None:
        rows = self.write(self.lib.roster.refresh, self.profiles, tries=3) or []
        states = {}
        canon = None
        try:    # the canonical state of the live/parked sessions (what /api/sessions shows)
            lister = getattr(self.lib.roster, "list_sessions", None)
            if callable(lister):
                canon = lister(self.cursor(), include_inactive_days=2)
        except Exception as e:
            _safe_rollback(self.cursor())
            log.debug("roster tick: list_sessions failed: %s", type(e).__name__)
            canon = None
        for r in (canon if canon is not None else rows):
            if isinstance(r, dict) and r.get("session_id"):
                states[(str(r.get("profile")), str(r["session_id"]))] = ui_state(r)
        if self._last_states is not None:
            changed = [{"profile": k[0], "session_id": k[1], "state": v}
                       for k, v in states.items() if self._last_states.get(k) != v]
            changed += [{"profile": k[0], "session_id": k[1], "state": "ended"}
                        for k in self._last_states if k not in states]
            if changed:
                self.bus.publish("sessions", {"changed": changed[:200]})
        self._last_states = states
        self.roster_status.update(last=_now_iso(), count=len(rows), last_error=None)

    def _roster_loop(self) -> None:
        while not self.stopping.is_set():
            try:
                self.roster_tick()
            except Exception as e:
                self.roster_status["last_error"] = f"{type(e).__name__}: {self.redactor.text(str(e))[:200]}"
                log.warning("roster refresh failed: %s", self.roster_status["last_error"])
            else:
                try:   # after a good refresh only: the sweep trusts the roster's "ended"
                    self.board_sweep()
                except Exception as e:
                    _safe_rollback(self.cursor())
                    log.warning("board sweep failed: %s: %s", type(e).__name__, str(e)[:200])
            self.reload_config()
            self.refresh_auth(max_age=AUTH_CHECK_INTERVAL)
            try:
                self.capacity_tick()
            except Exception as e:
                log.warning("capacity check failed: %s: %s", type(e).__name__, str(e)[:200])
            try:
                self.wal_check()
            except Exception as e:
                log.warning("WAL check failed: %s: %s", type(e).__name__, str(e)[:200])
            self.stopping.wait(self.roster_interval)

    # ---- Drive reports (hub/drive_reports.py): status files in the Google Drive folder for Duet
    def _drive_loop(self) -> None:
        """Every `drive_interval` s: write whatever report is due (nothing while config.json
        has them off or names no folder, which is the default). Bus events (alerts, hooks,
        board, roster, ingest) wake NEEDS YOU's rebuild; the writer debounces. Config changes
        (enable/disable, folder, daily time) apply on the next tick. Never dies."""
        mod = getattr(self.lib, "drive_reports", None)
        if mod is None:
            return
        _lower_thread_priority()
        try:
            self.drive = mod.DriveReports(lambda: self.cfg, self.cursor, redact=self.redactor.text)
        except Exception as e:
            log.warning("drive reports unavailable: %s: %s", type(e).__name__, str(e)[:200])
            return
        self.bus.listeners.append(self.drive.notify)
        self.stopping.wait(min(8.0, self.drive_interval))  # let the server come up first
        last = None
        while not self.stopping.is_set():
            st = self.drive_status
            try:
                res = self.drive.tick()
                st["last_error"] = self.drive.status.get("last_error")
                if res.get("wrote"):
                    st["last_write"] = {"at": _now_iso(), "files": res["wrote"]}
                last = None
            except Exception as e:  # DB trouble, a bug: log once per distinct error, keep going
                _safe_rollback(self.cursor())
                msg = f"{type(e).__name__}: {self.redactor.text(str(e))[:200]}"
                if msg != last:
                    log.warning("drive reports failed: %s", msg)
                last = st["last_error"] = msg
            st["passes"] += 1
            st.update({k: self.drive.status.get(k) for k in ("enabled", "dir", "available", "needs_items")})
            st["writes"] = dict(self.drive.status.get("writes") or {})
            self.stopping.wait(self.drive_interval)

    # ---- capacity (RAM-based recommendation; never a cap)
    def get_capacity(self, max_age: float | None = None) -> dict:
        max_age = CAPACITY_MAX_AGE if max_age is None else max_age
        if self.capacity is not None and time.time() - self.capacity_at < max_age:
            return self.capacity
        try:
            rec = dict(self.lib.capacity.recommend())
        except Exception as e:
            return {"level": "unknown", "recommended_additional_sessions": None,
                    "advice": f"capacity unavailable ({type(e).__name__})"}
        self.capacity, self.capacity_at = rec, time.time()
        return rec

    def capacity_tick(self) -> dict:
        """Refresh the recommendation; publish changes; alert when the level turns critical
        (at most once per CAPACITY_ALERT_GAP)."""
        before = self.capacity
        rec = self.get_capacity(max_age=0)
        level = rec.get("level")
        prev, self._cap_level = self._cap_level, level
        if level == "critical" and prev != "critical" and time.monotonic() - self._cap_alert_at >= CAPACITY_ALERT_GAP:
            self._cap_alert_at = time.monotonic()
            alert = self.write(_capacity_alert, self.lib.alerts, rec)
            if alert:
                self.bus.publish("alert", alert)
        keys = ("level", "recommended_additional_sessions", "available_gb")
        if before is None or any(before.get(k) != rec.get(k) for k in keys):
            self.bus.publish("capacity", rec)
        return rec

    def refresh_auth(self, max_age: float = 0.0) -> None:
        """`claude auth status` per profile (cached). A profile whose CLI is not signed in
        can't run new sessions or headless resumes; the API says so instead of failing late."""
        now = time.time()
        for p in self.profiles:
            if self.stopping.is_set():
                return
            cur = self.auth.get(p.id)
            if cur and now - cur["checked"] < max_age:
                continue
            self.auth[p.id] = {"logged_in": self._check_login(p), "checked": now}

    def _check_login(self, p) -> bool | None:
        fn = getattr(self.lib.messaging, "logged_in", None)  # DATA's cached `claude auth status`
        if callable(fn):
            try:
                ok, detail = fn(p)
                return True if ok else (False if "not logged in" in str(detail) else None)
            except Exception:
                return None
        return cli_logged_in(p)

    def logged_in(self, profile_id: str) -> bool | None:
        st = self.auth.get(profile_id)
        return None if st is None else st["logged_in"]

    # ---- ingest
    def ingest_pass(self, max_seconds: float | None = None) -> dict | None:
        st = self.ingest_status
        st.update(running=True, last_started=_now_iso())
        t0 = self._last_pass_start = time.monotonic()
        try:
            stats = self.lib.ingest.ingest_all(self.cursor(), self.profiles,
                                               max_seconds=max_seconds or self.ingest_max_seconds)
            st.update(last=stats, last_error=None)
            return stats
        except Exception as e:
            _safe_rollback(self.cursor())
            st["last_error"] = f"{type(e).__name__}: {self.redactor.text(str(e))[:300]}"
            log.warning("ingest failed: %s", st["last_error"])
            return None
        finally:
            st.update(running=False, last_finished=_now_iso(), last_seconds=round(time.monotonic() - t0, 2))
            st["passes"] += 1
            self.bus.publish("ingest", {k: st[k] for k in ("passes", "last_finished", "last_seconds", "last", "last_error")})

    def _ingest_loop(self) -> None:
        """A full pass (max 20 s) every 60 s. In between, a hook event (Stop, prompt ...) wakes a
        short pass (max 5 s, newest files first) so live transcripts lag seconds, not a minute;
        those are throttled to one per `nudge_min_gap` seconds."""
        _lower_thread_priority()
        self.stopping.wait(3)  # let the server come up first
        next_full = 0.0
        while not self.stopping.is_set():
            quick = time.monotonic() < next_full
            if not quick:
                next_full = time.monotonic() + self.ingest_interval
            self.ingest_pass(max_seconds=NUDGE_MAX_SECONDS if quick else self.ingest_max_seconds)
            if self.stopping.is_set():
                break
            if not quick:
                try:
                    self.lib.search.ensure_index(self.cursor())
                except Exception as e:
                    _safe_rollback(self.cursor())
                    log.warning("ensure_index failed: %s: %s", type(e).__name__, str(e)[:200])
            self._ingest_wake.clear()
            while not self.stopping.is_set():
                remaining = next_full - time.monotonic()
                if remaining <= 0:
                    break
                if self._ingest_wake.wait(timeout=remaining):
                    self._ingest_wake.clear()
                    gap = self.nudge_min_gap - (time.monotonic() - self._last_pass_start)
                    if gap > 0:
                        self.stopping.wait(min(gap, max(0.0, next_full - time.monotonic())))
                    break

    # ---- lifecycle
    def _spawn(self, name: str, target: Callable) -> None:
        t = threading.Thread(target=target, name=f"hub-{name}", daemon=True)
        self._threads[name] = t
        t.start()

    def start(self, background: bool = True) -> None:
        self._spawn("hooks", self._hook_worker)
        if background and self.enable_roster:
            self._spawn("roster", self._roster_loop)
        if background and self.enable_ingest:
            self._spawn("ingest", self._ingest_loop)
        if background and self.enable_drive:
            self._spawn("drive", self._drive_loop)
        jobs_on = background and self.enable_jobs and self.dispatcher_enabled()
        self.jobs_status["enabled"] = jobs_on
        if jobs_on:
            self._spawn("jobs", self._jobs_loop)
        log.info("hub started (ingest=%s roster=%s drive=%s dispatcher=%s; profiles: %s; dispatch to: %s; "
                 "permission mode of dispatched sessions: %s)",
                 background and self.enable_ingest, background and self.enable_roster,
                 background and self.enable_drive, jobs_on, ids_text(self.profiles),
                 ids_text(self.dispatch_profiles), permission_mode(self.cfg))

    def begin_shutdown(self) -> None:
        if not self.stopping.is_set():
            self.stopping.set()
            self.jobs_event.kick()
            self._ingest_wake.set()
            self.bus.close()

    def stop(self) -> None:
        self.begin_shutdown()
        try:
            self.hooks.put_nowait(None)
        except queue.Full:
            pass
        waits = {"hooks": 5.0, "roster": 10.0, "ingest": self.ingest_max_seconds + 5.0,
                 "drive": 15.0, "jobs": 20.0}
        alive = []
        for name, t in self._threads.items():
            t.join(waits.get(name, 5.0))
            if t.is_alive():
                alive.append(name)
        if alive:
            # A statement that outlasts its wait (a long index build, a slow scan) is cancelled:
            # its thread gets DuckDB's InterruptException, sees `stopping` and ends, so the DB
            # is still checkpointed and closed below instead of being left to WAL recovery.
            log.warning("threads still running at shutdown: %s; interrupting their queries", alive)
            late = [self._threads[n] for n in alive]
            with self._cursor_lock:
                held = [c for t, c in self._cursors if t in late]
            for c in held:
                try:
                    c.interrupt()
                except Exception:
                    pass
            deadline = time.monotonic() + 15.0
            for t in late:
                t.join(max(0.0, deadline - time.monotonic()))
            alive = [n for n in alive if self._threads[n].is_alive()]
        if alive:
            log.warning("threads still running at shutdown: %s; leaving the DB to WAL recovery", alive)
            return
        with self._cursor_lock:
            for _, c in self._cursors:
                try:
                    c.close()
                except Exception:
                    pass
            self._cursors.clear()
        if self.conn is not None:
            try:
                self.conn.execute("CHECKPOINT")
            except Exception:
                pass
            try:
                self.conn.close()
            except Exception:
                pass
        log.info("hub stopped")

    # ---- read models that are not in DATA's API (schema-aware SQL, see _q_*)
    def transcript(self, profile: str, session_id: str, limit: int, before: str | None,
                   before_seq: int | None = None) -> dict:
        return _q_transcript(self, self.cursor(), profile, session_id, limit, before, before_seq)

    def stats(self) -> dict:
        return _q_stats(self, self.cursor())


AUTH_CHECK_INTERVAL = 600.0
NUDGE_EVENTS = {"Stop", "SubagentStop", "StopFailure", "UserPromptSubmit", "Notification", "SessionEnd"}
NUDGE_MAX_SECONDS = 5.0
NUDGE_MIN_GAP = 10.0
_CHILD_ENV_DROP = ("CLAUDECODE", "CLAUDE_CONFIG_DIR", "ANTHROPIC_BASE_URL")


def child_env(profile) -> dict:
    """Environment for a `claude` child of this profile, without what a parent Claude session
    leaks (CLAUDECODE, CLAUDE_CODE_*, the desktop proxy's ANTHROPIC_BASE_URL)."""
    base = {k: v for k, v in os.environ.items()
            if not (k.upper() in _CHILD_ENV_DROP or k.upper().startswith("CLAUDE_CODE_"))}
    if hasattr(profile, "env"):
        return profile.env(base)
    if not getattr(profile, "env_unset", False):
        base["CLAUDE_CONFIG_DIR"] = str(profile.config_dir)
    return base


def cli_logged_in(profile, timeout: float = 25.0) -> bool | None:
    """True/False from `claude auth status --json` (only `loggedIn` is read); None if unknown.
    The claude program is the one everything else runs (hub.config.claude_exe: the one named by
    CLAUDE_HUB_CLAUDE_EXE first), never just whatever `claude` is on the PATH."""
    import subprocess
    try:
        from hub import config as hubconfig
        res = subprocess.run(hubconfig.claude_exe() + ["auth", "status", "--json"], env=child_env(profile),
                             capture_output=True,
                             timeout=timeout, stdin=subprocess.DEVNULL,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        data = json.loads(res.stdout.decode("utf-8", "replace") or "{}")
        return bool(data.get("loggedIn")) if isinstance(data, dict) and "loggedIn" in data else None
    except Exception:
        return None


CAPACITY_MAX_AGE = 30.0
CAPACITY_ALERT_GAP = 1800.0


def _capacity_alert(conn, alerts_mod, rec: dict) -> dict | None:
    """A 'memory critical' alert (profile 'hub', no session)."""
    title = "Memory is critical"
    detail = (f"{rec.get('advice') or ''} Free RAM {rec.get('available_gb')} GB of {rec.get('total_gb')} GB "
              f"(reserve {rec.get('reserve_gb')} GB).").strip()
    return alerts_mod.add_alert(conn, "hub", None, "capacity_critical", True, title, detail)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _get_cookie(headers: Headers, name: str) -> str | None:
    raw = headers.get("cookie")
    if not raw:
        return None
    for part in raw.split(";"):
        k, _, v = part.strip().partition("=")
        if k == name:
            return v.strip().strip('"')
    return None


# --------------------------------------------------------------------------- read models (DATA's schema, hub/db.py)

def _tables(cur) -> set[str]:
    return {r[0] for r in cur.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'").fetchall()}


def _rows(cur, sql: str, params: list | None = None) -> list[dict]:
    res = cur.execute(sql, params or [])
    cols = [d[0] for d in res.description]
    return [dict(zip(cols, r)) for r in res.fetchall()]


_MSG_COLS = "uuid, seq, ts, role, type, text, chars, tool_name, tool_use_id, is_sidechain, is_error"


def _q_transcript(hub: Hub, cur, profile: str, session_id: str, limit: int, before: str | None,
                  before_seq: int | None = None) -> dict:
    """Newest `limit` messages of a session older than (before, before_seq), oldest first."""
    where = "profile = ? AND session_id = ?"
    params: list[Any] = [profile, session_id]
    if before:
        b = parse_since(before)
        if before_seq is not None:
            where += " AND (ts < ? OR (ts = ? AND seq < ?))"
            params += [b, b, int(before_seq)]
        else:
            where += " AND ts < ?"
            params.append(b)
    rows = _rows(cur, f"SELECT {_MSG_COLS} FROM messages WHERE {where} "
                      "ORDER BY ts DESC NULLS LAST, seq DESC LIMIT ?", params + [limit + 1])
    has_more = len(rows) > limit
    rows = rows[:limit]
    rows.reverse()
    return {"messages": rows, "has_more": has_more}


def _q_stats(hub: Hub, cur, days: int = 14) -> dict:
    out: dict[str, Any] = {"ingest": dict(hub.ingest_status), "roster": dict(hub.roster_status),
                           "hooks": dict(hub.hook_status),
                           "drive": dict(hub.drive_status),
                           "jobs": {**hub.jobs_status, "running": hub.runner_alive()},
                           "db": {"wal_bytes": hub.wal_status["bytes"],
                                  "wal_checkpoints": hub.wal_status["checkpoints"],
                                  "wal_last_checkpoint": hub.wal_status["last_checkpoint"],
                                  "wal_blocked_since": hub.wal_status["blocked_since"]},
                           "counts": {}, "progress": None,
                           "daily": [], "day_list": [], "totals": []}
    tables = _tables(cur)
    last = hub.ingest_status.get("last")
    if not last and "meta" in tables:
        row = cur.execute("SELECT value FROM meta WHERE key = 'ingest_last'").fetchone()
        try:
            last = json.loads(row[0]) if row and row[0] else None
        except ValueError:
            last = None
        at = cur.execute("SELECT value FROM meta WHERE key = 'ingest_last_at'").fetchone()
        if at and at[0] and not out["ingest"].get("last_finished"):
            out["ingest"]["last_finished"] = at[0] + ("" if at[0].endswith("Z") else "Z")
    if "transcripts" in tables:
        known, finished, bytes_done = cur.execute(
            "SELECT count(*), count(*) FILTER (WHERE bytes_done >= coalesce(size, 0)), "
            "coalesce(sum(bytes_done), 0) FROM transcripts").fetchone()
        pend_b = (last or {}).get("bytes_pending")
        pend_f = (last or {}).get("files_pending")
        total = int(bytes_done) + int(pend_b or 0)
        out["progress"] = {
            "files_done": int(finished), "files_known": int(known),
            "files_total": int(finished) + max(int(pend_f or 0), 0) if last else None,
            "bytes_done": int(bytes_done), "bytes_total": total if last else None,
            "percent": (100.0 * int(bytes_done) / total if total else 100.0) if last else None,
            "complete": (last or {}).get("complete"),
        }
    counts = out["counts"]
    if "sessions" in tables:
        counts["sessions"], counts["subagents"] = cur.execute(
            "SELECT count(*) FILTER (WHERE NOT is_subagent), count(*) FILTER (WHERE is_subagent) "
            "FROM sessions").fetchone()
    for key, sql in (("messages", "SELECT count(*) FROM messages"),
                     ("alerts_unread", "SELECT count(*) FROM alerts WHERE acked_at IS NULL"),
                     ("hook_events", "SELECT count(*) FROM hook_events"),
                     ("live", "SELECT count(*) FROM roster WHERE live")):
        if sql.split(" FROM ")[1].split()[0] in tables:
            counts[key] = cur.execute(sql).fetchone()[0]
    if "usage" in tables:
        now_local = datetime.now().astimezone()
        offset = int(now_local.utcoffset().total_seconds())
        start_local = (now_local - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
        start_utc = start_local.astimezone(timezone.utc).replace(tzinfo=None)
        out["day_list"] = [(start_local + timedelta(days=i)).date().isoformat() for i in range(days)]
        out["timezone_offset_s"] = offset
        out["daily"] = _rows(cur, """
            SELECT profile, CAST(ts + to_seconds(CAST(? AS BIGINT)) AS DATE)::VARCHAR AS day,
                   sum(input_tokens) AS input_tokens, sum(output_tokens) AS output_tokens,
                   sum(cache_read_tokens) AS cache_read_tokens,
                   sum(cache_write_tokens) AS cache_write_tokens,
                   round(sum(cost_usd), 4) AS cost_usd, count(*) AS responses
            FROM usage WHERE ts >= ? GROUP BY ALL ORDER BY day, profile""", [offset, start_utc])
        since30 = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=30)
        out["totals"] = _rows(cur, """
            SELECT profile,
                   round(sum(cost_usd) FILTER (WHERE ts >= ?), 2) AS cost_usd_30d,
                   sum(input_tokens + output_tokens + cache_read_tokens + cache_write_tokens)
                       FILTER (WHERE ts >= ?) AS tokens_30d,
                   round(sum(cost_usd), 2) AS cost_usd_all,
                   sum(input_tokens + output_tokens + cache_read_tokens + cache_write_tokens) AS tokens_all
            FROM usage GROUP BY profile ORDER BY profile""", [since30, since30])
    return out


# --------------------------------------------------------------------------- ASGI middleware

_CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; manifest-src 'self'; worker-src 'self'; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'self'; object-src 'none'")
_PUBLIC_API = {"/api/health", "/api/login", "/api/logout"}


class HubMiddleware:
    """Auth for /api/* plus security headers on every response."""

    def __init__(self, app, hub: Hub):
        self.app, self.hub = app, hub

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_wrapped(message):
            if message["type"] == "http.response.start":
                hs = list(message.get("headers", []))
                names = {k.lower() for k, _ in hs}
                for k, v in ((b"x-content-type-options", b"nosniff"), (b"referrer-policy", b"no-referrer"),
                             (b"x-frame-options", b"DENY"), (b"content-security-policy", _CSP.encode())):
                    if k not in names:
                        hs.append((k, v))
                if scope["path"].startswith("/api/") and b"cache-control" not in names:
                    hs.append((b"cache-control", b"no-store"))
                message = {**message, "headers": hs}
            await send(message)

        path = scope["path"]
        if path.startswith("/api/") and path not in _PUBLIC_API:
            headers = Headers(scope=scope)
            if path == "/api/hook":
                why = self.hub.hook_auth_error(scope, headers)
                if why:
                    return await JSONResponse({"error": why}, 403)(scope, receive, send_wrapped)
            else:
                kind = self.hub.auth_kind(headers)
                if kind is None:
                    return await JSONResponse({"error": "unauthorized"}, 401)(scope, receive, send_wrapped)
                if (kind == "cookie" and scope["method"] not in ("GET", "HEAD", "OPTIONS")
                        and headers.get("x-hub-ui") != "1"):
                    return await JSONResponse({"error": "missing X-Hub-UI header"}, 403)(scope, receive, send_wrapped)
                scope.setdefault("state", {})["auth"] = kind
        return await self.app(scope, receive, send_wrapped)


class _Static(StaticFiles):
    def file_response(self, *args, **kwargs):
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


# --------------------------------------------------------------------------- app

async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


# --------------------------------------------------------------------------- dispatcher requests

class BadRequest(ValueError):
    def __init__(self, msg: str, status: int = 400):
        super().__init__(msg)
        self.status = status


def _opt_str(body: dict, key: str, maxlen: int) -> str | None:
    v = body.get(key)
    if v is None:
        return None
    if not isinstance(v, str):
        raise BadRequest(f"{key} must be a string")
    v = v.strip()
    if len(v) > maxlen:
        raise BadRequest(f"{key} is longer than {maxlen} characters")
    return v or None


def _opt_int(body: dict, key: str, lo: int, hi: int, default=None):
    v = body.get(key)
    if v is None or v == "":
        return default
    if isinstance(v, bool):
        raise BadRequest(f"{key} must be a whole number")
    if isinstance(v, str) and re.fullmatch(r"\s*-?\d+\s*", v):
        v = int(v)
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    if not isinstance(v, int):
        raise BadRequest(f"{key} must be a whole number")
    if not lo <= v <= hi:
        raise BadRequest(f"{key} must be between {lo} and {hi}")
    return v


def dispatch_profile(hub: "Hub", profile) -> str:
    """A dispatchable account id, or BadRequest: 400 for an account that is not in config.json,
    409 for one with dispatch=false or whose Claude CLI is signed out."""
    usable = hub.dispatch_profiles
    prof = hub.profile(profile) if isinstance(profile, str) else None
    if prof is None:
        shown = "'%s'" % profile[:64] if isinstance(profile, str) and profile.strip() else "(none given)"
        raise BadRequest("unknown account %s: use one of %s" % (shown, ids_text(usable)))
    if not is_dispatchable(prof):
        raise BadRequest("account '%s' is not set up for dispatch (dispatch=false in config.json)"
                         % profile + ("; use one of %s" % ids_text(usable) if usable else ""), 409)
    if hub.logged_in(profile) is False:
        raise BadRequest(f"the '{profile}' account's Claude CLI is not signed in on this PC: sign in there "
                         "(run `claude` once under that account), or use another account", 409)
    return profile


def _check_cwd(cwd) -> str:
    if not isinstance(cwd, str) or not cwd.strip() or not os.path.isabs(cwd.strip()):
        raise BadRequest("cwd must be an absolute path")
    cwd = cwd.strip()
    if not os.path.isdir(cwd):
        raise BadRequest("folder does not exist")
    return os.path.normpath(cwd)


def _check_prompt(prompt) -> str:
    if not isinstance(prompt, str) or not prompt.strip():
        raise BadRequest("prompt is required")
    if len(prompt) > MAX_PROMPT:
        raise BadRequest(f"prompt longer than {MAX_PROMPT} characters", 413)
    return stamp.neutralize(prompt)      # a first prompt is not stamped, so it must not imitate one


def _check_model(body: dict) -> str | None:
    model = _opt_str(body, "model", 80)
    if model and not _MODEL_RE.match(model):
        raise BadRequest("model must be a model name or alias such as opus, sonnet or claude-sonnet-4-5")
    return model


def job_spec(hub: "Hub", body: dict) -> dict:
    """Validate a POST /api/dispatch body into jobs.create() keyword arguments."""
    spec = {
        "profile": dispatch_profile(hub, body.get("profile")),
        "cwd": _check_cwd(body.get("cwd")),
        "prompt": _check_prompt(body.get("prompt")),
        "title": _opt_str(body, "title", 200),
        "priority": _opt_int(body, "priority", -100, 100, 0),
        "when": _opt_str(body, "when", 100),
        "recurrence": _opt_str(body, "recurrence", 100),
        "max_runtime_min": _opt_int(body, "max_runtime_min", 1, 7 * 24 * 60),
        "retries": _opt_int(body, "retries", 0, 10, 0),
        "model": _check_model(body),
    }
    if spec["when"] and spec["when"].lower() == "now":
        spec["when"] = None
    return spec


def attach_hint(prof, row: dict | None) -> dict | None:
    """How to open a live background session in a terminal on the PC. `prof`: the session's
    Profile (None if it is not in config.json).

    {id, command: `claude attach <id>`, alias_command: `<alias> attach <id>` when config.json
    gives the profile an alias (else None), full_command: what to type as it is (the alias form;
    without an alias, the plain command for the standard config dir, or a PowerShell line that
    sets CLAUDE_CONFIG_DIR first for any other profile), note}."""
    if not row or not row.get("live"):
        return None
    bg = row.get("bg_id")
    if not bg and (row.get("kind") or "") not in ("background", "bg"):
        return None
    bg = str(bg or str(row.get("session_id") or "")[:8])
    plain = f"claude attach {bg}"
    alias = profile_alias(prof)
    name = getattr(prof, "id", None) or "session's"
    cfg_dir = "" if prof is None or getattr(prof, "env_unset", False) else str(getattr(prof, "config_dir", "") or "")
    if alias:
        full = f"{alias} attach {bg}"
        note = f"In a terminal on the PC: `{full}` (`{alias}` is the {name} account's command)."
    elif cfg_dir:
        full = "$env:CLAUDE_CONFIG_DIR = '%s'; %s" % (cfg_dir.replace("'", "''"), plain)
        note = (f"In PowerShell on the PC: `{full}` (the {name} account's sessions live in that config "
                "folder; give the profile an `alias` in config.json to get a shorter hint).")
    else:
        full = plain
        note = f"In a terminal on the PC: `{plain}`."
    return {"id": bg, "command": plain, "alias_command": f"{alias} attach {bg}" if alias else None,
            "full_command": full, "note": note}


def _due_now(job: dict, slack_s: float = 5.0) -> bool:
    """Is this job's start time (naive UTC not_before) now or past? None = now."""
    nb = job.get("not_before")
    if nb is None or nb == "":
        return True
    try:
        if not isinstance(nb, datetime):
            nb = parse_since(str(nb))
        elif nb.tzinfo is not None:
            nb = nb.astimezone(timezone.utc).replace(tzinfo=None)
    except ValueError:
        return True
    return nb <= datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=slack_s)


def job_brief(job: dict, max_prompt: int = 400) -> dict:
    """A job row for lists: the prompt cut to a preview (the full one is in GET /api/jobs/{id})."""
    j = dict(job)
    p = j.get("prompt")
    if isinstance(p, str) and len(p) > max_prompt:
        j["prompt"] = p[:max_prompt]
        j["prompt_truncated"] = True
        j["prompt_chars"] = len(p)
    return j


def job_detail_text(job: dict | None, runner: str, mode: str = "auto") -> str:
    """One sentence on what happened to a job just created. `mode`: the configured permission
    mode of dispatched sessions as a word (mode_word(cfg))."""
    if not job:
        return "queued"
    st = job.get("status")
    sid = str(job.get("session_id") or "")
    if st in ("running", "starting") and sid:
        bg = job.get("bg_id") or sid[:8]
        extra = f" (attach: claude attach {bg})" if job.get("mode") != "headless" else " (headless)"
        return f"started: session {sid} on {job.get('profile')} in {mode} mode{extra}"
    if st == "starting":
        return "starting now"
    if st == "failed":
        return "failed to start: " + str(job.get("error") or "unknown error")
    if st in ("done", "cancelled"):
        return st
    out = "queued"
    nb = job.get("not_before")
    if nb:
        try:
            dt = nb if isinstance(nb, datetime) else parse_since(str(nb))
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            out += " for " + dt.strftime("%Y-%m-%d %H:%M") + " UTC"
        except (ValueError, TypeError, AttributeError):
            out += " for " + str(jsonify(nb))
    if job.get("recurrence"):
        out += ", repeating " + str(job["recurrence"])
    if job.get("waiting_reason"):
        out += "; waiting: " + str(job["waiting_reason"])
    if runner == "off":
        out += ("; the dispatcher is off (config.json dispatch_enabled=false), so nothing starts until it "
                "is turned back on")
    return out


def create_app(hub: Hub, *, background: bool = True) -> FastAPI:
    """Build the FastAPI app around a Hub. ``background=False`` skips ingest/roster threads
    (tests); the hook worker always runs while the app's lifespan is active."""
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lifespan(app):
        hub.start(background=background)
        try:
            yield
        finally:
            await run_in_threadpool(hub.stop)

    app = FastAPI(title="Claude Hub", version=VERSION, docs_url=None, redoc_url=None,
                  openapi_url=None, lifespan=lifespan)
    app.state.hub = hub
    app.add_middleware(HubMiddleware, hub=hub)

    # ---------------- public
    @app.get("/api/health")
    def health(request: Request):
        cfg = hub.cfg
        return hub.out({
            "ok": True, "service": "claude-hub", "version": VERSION,
            "uptime_s": round(time.time() - hub.started_at),
            "login_configured": bool(getattr(cfg, "passcode_hash", None)),
            "authenticated": hub.auth_kind(request.headers) is not None,
        })

    @app.post("/api/login")
    async def login(request: Request):
        key = client_key(request.scope, request.headers)

        def locked(wait: float) -> JSONResponse:
            secs = int(wait) + 1
            return JSONResponse({"error": "too many attempts; try again later", "retry_after": secs},
                                status_code=429, headers={"Retry-After": str(secs)})
        wait = hub.limiter.locked_for(key)
        if wait > 0:
            return locked(wait)
        body = await _json_body(request)
        pw = body.get("passcode")
        await run_in_threadpool(hub.reload_config)
        if not getattr(hub.cfg, "passcode_hash", None):
            return hub.err(503, "no passcode set; run `python -m hub passcode` on the PC")
        ok = False
        if isinstance(pw, str) and 0 < len(pw) <= 256:
            ok = bool(await run_in_threadpool(hub.lib.config.check_passcode, pw))
        if not ok:
            left = hub.limiter.fail(key)
            log.info("login failed (%s attempts left)", left)
            if left == 0:
                return locked(hub.limiter.locked_for(key))
            return hub.err(401, "wrong passcode", attempts_left=left)
        hub.limiter.reset(key)
        resp = JSONResponse({"ok": True})
        resp.set_cookie(COOKIE_NAME, hub.signer.issue(), max_age=COOKIE_MAX_AGE, path="/", httponly=True,
                        samesite="strict", secure=_is_https(request.scope, request.headers))
        return resp

    @app.post("/api/logout")
    def logout(request: Request):
        hub.signer.revoke(_get_cookie(request.headers, COOKIE_NAME))
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(COOKIE_NAME, path="/", httponly=True, samesite="strict",
                           secure=_is_https(request.scope, request.headers))
        return resp

    # ---------------- hook intake (X-Hub-Secret + 127.0.0.1, checked in middleware)
    @app.post("/api/hook")
    async def hook(request: Request):
        cl = request.headers.get("content-length")
        if cl and cl.isdigit() and int(cl) > HOOK_MAX_BYTES:
            return JSONResponse({"error": "too large"}, 413)
        raw = await request.body()
        if len(raw) > HOOK_MAX_BYTES:
            return JSONResponse({"error": "too large"}, 413)
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            return JSONResponse({"error": "bad json"}, 400)
        if not isinstance(data, dict):
            return JSONResponse({"error": "bad json"}, 400)
        h = request.headers
        profile = profile_for_hook(hub.profiles, h.get("x-hub-profile"), data.get("transcript_path"))
        sock = (h.get("x-msg-socket") or "").strip() or None
        tok = (h.get("x-msg-token") or "").strip() or None
        if sock and sock.startswith("$"):
            sock = None
        if tok and (tok.startswith("$") or len(tok) > 512):
            tok = None
        pid_h = h.get("x-hub-pid", "")
        pid = int(pid_h) if pid_h.isdigit() else None
        hub.enqueue_hook(profile, data, sock, tok, pid)
        return JSONResponse({})  # empty hook output: no-op for Claude Code

    # ---------------- authenticated API
    @app.get("/api/profiles")
    def profiles():
        """Every profile in config.json, in that order: {id, account, label, alias, config_dir,
        dispatch (the hub may start sessions there), chrome, remote_control, logged_in}. The
        phone app's and the connector's account lists come from here."""
        return hub.out([hub.profile_info(p) for p in hub.profiles])

    @app.get("/api/sessions")
    def sessions(days: int = 7):
        days = max(0, min(int(days), 365))
        rows = hub.lib.roster.list_sessions(hub.cursor(), include_inactive_days=days)
        out = []
        for r in rows:
            r = dict(r)
            r["ui_state"] = ui_state(r)
            out.append(r)
        return hub.out(out)

    @app.get("/api/sessions/{profile}/{session_id}/transcript")
    def transcript(profile: str, session_id: str, limit: int = 100, before: str | None = None,
                   before_seq: int | None = None):
        if not _PROFILE_ID_RE.match(profile) or not _SESSION_ID_RE.match(session_id):
            return hub.err(400, "bad profile or session id")
        limit = max(1, min(int(limit), 500))
        try:
            data = hub.transcript(profile, session_id, limit, before or None, before_seq)
        except ValueError as e:
            return hub.err(400, f"bad parameter: {e}")
        session = None
        try:
            get = getattr(hub.lib.roster, "get_session", None)
            if callable(get):
                session = get(hub.cursor(), profile, session_id)
            else:
                session = next((r for r in hub.lib.roster.list_sessions(hub.cursor(), include_inactive_days=3650)
                                if r.get("session_id") == session_id and r.get("profile") == profile), None)
            if session:
                session = dict(session)
                session["ui_state"] = ui_state(session)
        except Exception as e:
            _safe_rollback(hub.cursor())
            log.debug("transcript session lookup failed: %s", type(e).__name__)
        return hub.out({"profile": profile, "session_id": session_id, "session": session, **data})

    @app.post("/api/sessions/new")
    async def new_session(request: Request):
        """Start a live background session right now (hub.dispatch.launch): hub-controllable,
        attachable with `claude attach <id>`; headless `claude -p` in a folder the account
        doesn't trust. A `permission_mode` in the body is ignored: dispatched sessions run in
        the mode config.json sets (`permission_mode`: "auto" or "bypassPermissions"), and the
        answer says which. For queued/scheduled/recurring work use /api/dispatch."""
        body = await _json_body(request)
        dmod = hub.dispatch_mod()
        try:
            if not isinstance(body.get("profile"), str) or hub.profile(body.get("profile")) is None:
                dispatch_profile(hub, body.get("profile"))      # raises: unknown account ...
            cwd = _check_cwd(body.get("cwd"))
            prompt = _check_prompt(body.get("prompt"))
            title = _opt_str(body, "title", 200) or _opt_str(body, "name", 200)
            model = _check_model(body)
            profile = dispatch_profile(hub, body.get("profile"))
        except BadRequest as e:
            return hub.err(e.status, str(e))
        if dmod is None:
            return hub.err(503, "the dispatcher (hub/dispatch.py) is not available")
        try:
            res = await run_in_threadpool(dmod.launch, profile, cwd, prompt, name=title, model=model,
                                          cfg=hub.live_cfg)
        except ValueError as e:  # dispatch.DispatchError: a refusal with a readable reason
            return hub.err(409, str(e))
        except Exception as e:
            log.warning("start failed: %s: %s", type(e).__name__, hub.redactor.text(str(e))[:200])
            return hub.err(502, f"could not start: {type(e).__name__}: {str(e)[:200]}")
        res = dict(res or {})
        res.setdefault("permission_mode", permission_mode(hub.cfg))
        res["capacity"] = await run_in_threadpool(hub.get_capacity)
        if res.get("ok") and res.get("bg_id"):
            res["attach"] = attach_hint(hub.profile(profile), {"live": True, "bg_id": res["bg_id"]})
        if not res.get("ok"):
            res.setdefault("error", str(res.get("detail") or "could not start the session"))
        hub.bus.publish("sessions", {"changed": [{"profile": profile, "session_id": res.get("session_id"),
                                                  "state": "working"}]})
        return hub.out(res, 200 if res.get("ok") else 502)

    # ---------------- dispatcher: queued / scheduled / recurring jobs (hub/jobs.py) and live
    # background sessions (hub/dispatch.py): resume, restart under the hub's control, control info
    def _jobs_or_503():
        mod = hub.jobs_mod()
        if mod is None:
            return None, hub.err(503, "the dispatcher queue (hub/jobs.py) is not available"
                                 + (f": {hub._jobs_import_error}" if hub._jobs_import_error else ""))
        return mod, None

    def _job_id(job_id: str) -> int | None:
        s = str(job_id).strip().lstrip("#")
        return int(s) if s.isdigit() and len(s) < 19 else None

    def _session_row(profile: str, sid: str) -> dict | None:
        try:
            get = getattr(hub.lib.roster, "get_session", None)
            if callable(get):
                return get(hub.cursor(), profile, sid)
            return next((r for r in hub.lib.roster.list_sessions(hub.cursor(), include_inactive_days=3650)
                         if r.get("session_id") == sid and r.get("profile") == profile), None)
        except Exception as e:
            _safe_rollback(hub.cursor())
            log.debug("session lookup failed: %s", type(e).__name__)
            return None

    @app.get("/api/dispatch")
    def dispatch_info():
        """Everything the Dispatch screen needs in one call: the accounts the hub may dispatch
        to (config.json `dispatch`; with alias, sign-in and pause state), the permission mode
        dispatched sessions run in, whether the runner is on, pauses and RAM capacity."""
        mod = hub.jobs_mod()
        pauses: list = []
        err = None
        if mod is not None:
            try:
                pauses = list(mod.pauses(hub.cursor()) or [])
            except Exception as e:
                _safe_rollback(hub.cursor())
                err = f"{type(e).__name__}: {str(e)[:200]}"
        by = {p.get("profile"): p for p in pauses if isinstance(p, dict)}
        profiles = [{**hub.profile_info(p), "paused": by.get(p.id)} for p in hub.dispatch_profiles]
        return hub.out({"available": mod is not None, "enabled": hub.dispatcher_enabled(),
                        "runner": hub.runner_alive(), "interval_s": hub.jobs_interval,
                        "permission_mode": permission_mode(hub.cfg),
                        "profiles": profiles, "pauses": pauses, "pauses_error": err,
                        "capacity": hub.get_capacity(), "statuses": list(JOB_STATUSES),
                        "error": None if mod is not None else (hub._jobs_import_error or "hub/jobs.py not available")})

    @app.post("/api/dispatch")
    async def dispatch_create(request: Request):
        """Queue a job: now (starts at once when capacity, claims and pauses allow), later
        (`when`: ISO time, 'tonight', 'in 2h', 'HH:MM') or repeating (`recurrence`: 'every 30m',
        'daily 06:00', 'weekdays 09:00', cron). Runs as a live background session in the
        configured permission mode."""
        body = await _json_body(request)
        mod, err = _jobs_or_503()
        if err is not None:
            return err
        try:
            spec = job_spec(hub, body)
            wait_s = float(body.get("wait_s")) if isinstance(body.get("wait_s"), (int, float)) \
                and not isinstance(body.get("wait_s"), bool) else DISPATCH_WAIT_S
        except BadRequest as e:
            return hub.err(e.status, str(e))
        wait_s = max(0.0, min(wait_s, 30.0))
        cb = body.get("created_by")
        created_by = cb.strip()[:120] if isinstance(cb, str) and cb.strip() else \
            ("ui" if request.scope.get("state", {}).get("auth") == "cookie" else "api")

        def go():
            kw = {"cfg": hub.live_cfg} if _accepts(mod.create, "cfg") else {}
            try:
                job = hub.write(mod.create, **spec, created_by=created_by, **kw)
            except ValueError as e:  # bad when/recurrence, refused account ...
                _safe_rollback(hub.cursor())
                return None, None, hub.err(400, str(e))
            job = dict(job or {})
            runner = "queued"
            if not spec["when"]:
                try:
                    runner = hub.kick_jobs()
                except Exception as e:
                    _safe_rollback(hub.cursor())
                    log.warning("dispatch: starting job %s failed: %s: %s", job.get("id"), type(e).__name__,
                                hub.redactor.text(str(e))[:200])
                    runner = "error"
                if runner in ("runner", "inline") and job.get("id") is not None and _due_now(job):
                    job = dict(hub.wait_job(job["id"], wait_s) or job)
            elif not hub.runner_alive() and not (hub.enable_jobs and hub.dispatcher_enabled()):
                runner = "off"
            return job, runner, None
        try:
            job, runner, resp = await run_in_threadpool(go)
        except Exception as e:
            log.warning("dispatch failed: %s: %s", type(e).__name__, hub.redactor.text(str(e))[:200])
            return hub.err(500, f"could not queue the job: {type(e).__name__}: {str(e)[:200]}")
        if resp is not None:
            return resp
        started = job.get("status") in ("starting", "running")
        hub.bus.publish("jobs", {"job": job.get("id"), "status": job.get("status")})
        if started and job.get("session_id"):
            hub.bus.publish("sessions", {"changed": [{"profile": job.get("profile"),
                                                      "session_id": job.get("session_id"), "state": "working"}]})
        return hub.out({"ok": True, "job": job, "started": started, "runner": runner,
                        "permission_mode": permission_mode(hub.cfg),
                        "detail": job_detail_text(job, runner, mode_word(hub.cfg))})

    @app.get("/api/jobs")
    def jobs_list(status: str | None = None, profile: str | None = None, limit: int = 100):
        mod, err = _jobs_or_503()
        if err is not None:
            return err
        sts: list[str] = []
        for s in (status or "").split(","):
            s = s.strip().lower()
            if not s:
                continue
            if s == "active":
                sts += [x for x in JOB_ACTIVE if x not in sts]
            elif s in JOB_STATUSES:
                if s not in sts:
                    sts.append(s)
            else:
                return hub.err(400, "status must be among active, " + ", ".join(JOB_STATUSES))
        if profile and not _PROFILE_ID_RE.match(profile):
            return hub.err(400, "bad profile")
        limit = max(1, min(int(limit), 500))
        try:
            if len(sts) <= 1:
                rows = list(mod.list_jobs(hub.cursor(), status=sts[0] if sts else None, profile=profile or None,
                                          limit=limit) or [])
            else:
                rows = []
                for s in sts:
                    rows += list(mod.list_jobs(hub.cursor(), status=s, profile=profile or None, limit=limit) or [])
                rows.sort(key=lambda r: int(r.get("id") or 0), reverse=True)
                rows = rows[:limit]
        except Exception as e:
            _safe_rollback(hub.cursor())
            log.warning("jobs list failed: %s: %s", type(e).__name__, str(e)[:200])
            return hub.err(500, f"could not list jobs: {type(e).__name__}")
        return hub.out([job_brief(r) for r in rows])

    @app.get("/api/jobs/{job_id}")
    def jobs_get(job_id: str):
        mod, err = _jobs_or_503()
        if err is not None:
            return err
        jid = _job_id(job_id)
        if jid is None:
            return hub.err(400, "job id is a number")
        job = mod.get(hub.cursor(), jid)
        if not job:
            return hub.err(404, f"no job #{jid}")
        return hub.out(job)

    @app.post("/api/jobs/{job_id}/cancel")
    async def jobs_cancel(job_id: str, request: Request):
        mod, err = _jobs_or_503()
        if err is not None:
            return err
        jid = _job_id(job_id)
        if jid is None:
            return hub.err(400, "job id is a number")
        body = await _json_body(request)
        stop = bool(body.get("stop_session"))

        def go():
            if not mod.get(hub.cursor(), jid):
                return None, hub.err(404, f"no job #{jid}")
            try:
                return hub.write(mod.cancel, jid, stop_session=stop), None
            except LookupError as e:
                _safe_rollback(hub.cursor())
                return None, hub.err(404, str(e) or f"no job #{jid}")
            except ValueError as e:
                _safe_rollback(hub.cursor())
                return None, hub.err(409, str(e))
        res, resp = await run_in_threadpool(go)
        if resp is not None:
            return resp
        res = dict(res or {})
        if "job" not in res and "status" in res:     # hub/jobs.py returns the job row (+ "stop")
            stop = res.pop("stop", None)
            detail = None
            if isinstance(stop, dict):
                detail = ("session stopped (its conversation stays resumable)" if stop.get("ok")
                          else "session not stopped: " + str(stop.get("detail") or "unknown reason"))
            elif res.get("session_id") and not stop:
                detail = "its session keeps running"
            res = {"ok": True, "job": res, "stop": stop, "detail": detail}
        if res.get("ok") is False:
            res.setdefault("error", str(res.get("detail") or "not cancelled"))
            return hub.out(res, 409)
        hub.bus.publish("jobs", {"job": jid, "status": "cancelled"})
        return hub.out(res)


    @app.get("/api/pauses")
    def pauses_list():
        mod, err = _jobs_or_503()
        if err is not None:
            return err
        return hub.out(list(mod.pauses(hub.cursor()) or []))

    @app.post("/api/pauses")
    async def pauses_change(request: Request):
        """{"profile": "<id>", "action": "unpause"} lets new jobs start on that account again.
        {"action": "pause", "minutes": 120, "reason": "..."} pauses it (when hub/jobs.py has pause)."""
        mod, err = _jobs_or_503()
        if err is not None:
            return err
        body = await _json_body(request)
        profile = body.get("profile")
        action = str(body.get("action") or "unpause").lower()
        if not isinstance(profile, str) or not is_dispatchable(hub.profile(profile)):
            return hub.err(400, "profile must be an account the hub dispatches to: one of %s"
                           % ids_text(hub.dispatch_profiles))
        if action not in ("unpause", "pause"):
            return hub.err(400, "action must be unpause or pause")
        if action == "pause":
            fn = getattr(mod, "pause", None)
            if not callable(fn):
                return hub.err(501, "pausing by hand isn't supported by this hub/jobs.py")
            try:
                minutes = _opt_int(body, "minutes", 1, 7 * 24 * 60, 60)
                reason = _opt_str(body, "reason", 300) or "paused by hand"
            except BadRequest as e:
                return hub.err(e.status, str(e))
            until = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=minutes)
            kw = {"cfg": hub.live_cfg} if _accepts(fn, "cfg") else {}
            await run_in_threadpool(lambda: hub.write(fn, profile, until, reason=reason, **kw))
        else:
            await run_in_threadpool(hub.write, mod.unpause, profile)
        hub.bus.publish("jobs", {"pauses": profile, "action": action})
        return hub.out({"ok": True, "action": action, "profile": profile,
                        "pauses": list(mod.pauses(hub.cursor()) or [])})

    def _sess_args(profile: str, session_id: str):
        if hub.profile(profile) is None or not _SESSION_ID_RE.match(session_id):
            return hub.err(400, "bad profile or session id")
        return None

    @app.get("/api/sessions/{profile}/{session_id}/control")
    def session_control(profile: str, session_id: str):
        """What the hub can do with this session: live, controllable (messaging pipe), its
        permission mode, can_resume / can_restart and why not, the mode a resumed or restarted
        session would run in (`hub_permission_mode`, from config.json), plus the
        `claude attach` command for a live background session."""
        bad = _sess_args(profile, session_id)
        if bad is not None:
            return bad
        dmod = hub.dispatch_mod()
        if dmod is None:
            return hub.err(503, "the dispatcher (hub/dispatch.py) is not available")
        try:
            info = dict(dmod.control_info(hub.cursor(), profile, session_id, cfg=hub.live_cfg) or {})
        except Exception as e:
            _safe_rollback(hub.cursor())
            log.warning("control_info failed: %s: %s", type(e).__name__, str(e)[:200])
            return hub.err(500, f"could not inspect the session: {type(e).__name__}")
        row = _session_row(profile, session_id) or {}
        info["kind"] = info.get("kind") or row.get("kind")
        info["bg_id"] = info.get("bg_id") or row.get("bg_id")
        info["hub_permission_mode"] = permission_mode(hub.cfg)
        info["attach"] = attach_hint(hub.profile(profile),
                                     {"live": info.get("live") or row.get("live"), "bg_id": info["bg_id"],
                                      "kind": info["kind"], "session_id": session_id})
        return hub.out(info)

    async def _session_action(fn, profile: str, session_id: str, *args, **kw):
        try:
            res = await run_in_threadpool(lambda: fn(hub.cursor(), profile, session_id, *args, **kw))
        except ValueError as e:  # dispatch.DispatchError: refused, with the reason
            _safe_rollback(hub.cursor())
            return hub.err(409, str(e))
        except Exception as e:
            _safe_rollback(hub.cursor())
            log.warning("%s failed: %s: %s", getattr(fn, "__name__", "action"), type(e).__name__,
                        hub.redactor.text(str(e))[:200])
            return hub.err(502, f"failed: {type(e).__name__}: {str(e)[:200]}")
        res = dict(res or {})
        new_sid = res.get("session_id") or session_id
        if res.get("ok") and res.get("bg_id"):
            res["attach"] = attach_hint(hub.profile(profile), {"live": True, "bg_id": res["bg_id"]})
        if res.get("ok"):
            res.setdefault("permission_mode", permission_mode(hub.cfg))
        if not res.get("ok"):
            res.setdefault("error", str(res.get("detail") or "failed"))
        hub.bus.publish("sessions", {"changed": [{"profile": profile, "session_id": new_sid,
                                                  "state": "working" if res.get("ok") else "ended"}]})
        return hub.out(res, 200 if res.get("ok") else 502)

    @app.post("/api/sessions/{profile}/{session_id}/resume")
    async def session_resume(profile: str, session_id: str, request: Request):
        """Bring an ended session back as a live background session in the configured
        permission mode, with an optional first message (`prompt`)."""
        bad = _sess_args(profile, session_id)
        if bad is not None:
            return bad
        body = await _json_body(request)
        prompt = body.get("prompt")
        if prompt is not None and not isinstance(prompt, str):
            return hub.err(400, "prompt must be a string")
        if isinstance(prompt, str) and prompt.strip():
            prompt = await run_in_threadpool(_stamped, request, body, prompt.strip())
        if isinstance(prompt, str) and len(prompt) > MAX_PROMPT:
            return hub.err(413, "prompt too long")
        try:
            dispatch_profile(hub, profile)
        except BadRequest as e:
            return hub.err(e.status, str(e))
        dmod = hub.dispatch_mod()
        if dmod is None:
            return hub.err(503, "the dispatcher (hub/dispatch.py) is not available")
        return await _session_action(dmod.resume, profile, session_id, (prompt or "").strip() or None,
                                     cfg=hub.live_cfg)

    @app.post("/api/sessions/{profile}/{session_id}/restart-bypass")
    async def session_restart_bypass(profile: str, session_id: str):
        """Restart an idle live session (one the hub can't message, or one not running in the
        configured permission mode) as a live, hub-controllable background session in that
        mode. (The route keeps its historical name; with `permission_mode: "auto"` the
        session comes back in auto mode.)"""
        bad = _sess_args(profile, session_id)
        if bad is not None:
            return bad
        try:
            dispatch_profile(hub, profile)
        except BadRequest as e:
            return hub.err(e.status, str(e))
        dmod = hub.dispatch_mod()
        if dmod is None:
            return hub.err(503, "the dispatcher (hub/dispatch.py) is not available")
        return await _session_action(dmod.restart_bypass, profile, session_id, cfg=hub.live_cfg)

    def _stamped(request: Request, body: dict, text: str) -> str:
        """`text` with the hub's own first line (hub/stamp.py): "From the user" only for a request
        signed in with the UI's login cookie; an API-token request is named by the `sender` it
        reports ({session_id, config_dir | profile}, like the board's callers) or is unknown."""
        if request.scope.get("state", {}).get("auth") == "cookie":
            return stamp.apply(stamp.UI_LINE, text)
        sender = body.get("sender")
        sid = sender.get("session_id") if isinstance(sender, dict) else None
        prof = _caller(sender)[0] if isinstance(sid, str) and _SESSION_ID_RE.match(sid) else None
        if hub.profile(prof) is None:
            return stamp.apply(stamp.UNKNOWN_LINE, text)
        row = _session_row(prof, sid) or {}
        return stamp.apply(stamp.session_line(prof, sid, row.get("title") or row.get("name")), text)

    def _close_many(request: Request, body: dict, items: list) -> list[dict]:
        """hub.closing.close for each item, one after the other; one failure never stops the rest."""
        requester = None
        if request.scope.get("state", {}).get("auth") == "cookie":
            by = "you, in the hub's interface"
        else:
            sender = body.get("sender")
            sid = sender.get("session_id") if isinstance(sender, dict) else None
            if isinstance(sid, str) and _SESSION_ID_RE.match(sid):
                requester = (_caller(sender)[0], sid)
                by = f"{requester[0] or 'unknown account'} session {sid[:8]}"
            else:
                by = "an unknown caller with the API token"
        out = []
        for it in items:
            it = it if isinstance(it, dict) else {}
            prof, sid = it.get("profile"), it.get("session_id")
            if hub.profile(prof) is None or not isinstance(sid, str) or not _SESSION_ID_RE.match(sid):
                out.append({"profile": prof, "session_id": sid, "result": "unknown", "ok": False, "warnings": [],
                            "ask": None, "detail": "not a session id of a known account"})
                continue
            try:
                res = hub.lib.closing.close(
                    hub.cursor(), hub.live_cfg, prof, sid, by=by, requester=requester,
                    confirm=body.get("confirm") is True, check=body.get("check") is True, seen=it.get("seen"),
                    jobs=hub.jobs_mod(), write=hub.write, end_board=hub.board_session_end)
            except Exception as e:
                _safe_rollback(hub.cursor())
                log.warning("closing %s/%s failed: %s: %s", prof, sid[:8], type(e).__name__,
                            hub.redactor.text(str(e))[:200])
                res = {"profile": prof, "session_id": sid, "result": "failed", "ok": False, "warnings": [],
                       "ask": None, "detail": f"{type(e).__name__}: {str(e)[:200]}"}
            if res["result"] == "closed":
                log.info("closed session %s/%s, asked by %s; it was %s; %s%s", prof, sid[:8], by, res.get("state"),
                         hub.redactor.text(str(res["detail"])),
                         "; its ask: " + hub.redactor.text(" ".join(str(res["ask"]).split()))[:600] if res.get("ask") else "")
                hub.bus.publish("sessions", {"changed": [{"profile": prof, "session_id": sid, "state": "ended"}]})
            elif res["result"] == "failed":
                log.warning("session %s/%s not closed (asked by %s): %s", prof, sid[:8], by,
                            hub.redactor.text(str(res["detail"]))[:300])
            out.append(res)
        return out

    @app.post("/api/sessions/close")
    async def sessions_close(request: Request):
        """Close several sessions: {sessions: [{profile, session_id, seen?}], confirm, check, sender}.
        Each is handled and reported on its own (hub/closing.py); `check` only says what closing
        would do; without `confirm` a session that has something pending is returned, not closed."""
        body = await _json_body(request)
        items = body.get("sessions")
        if not isinstance(items, list) or not 0 < len(items) <= 100:
            return hub.err(400, "sessions must be a list of 1 to 100 {profile, session_id}")
        res = await run_in_threadpool(_close_many, request, body, items)
        return hub.out({"results": res, "closed": sum(r["result"] == "closed" for r in res)})

    @app.post("/api/sessions/{profile}/{session_id}/close")
    async def session_close(profile: str, session_id: str, request: Request):
        """Close one session: {confirm, check, seen, sender}. 409 when it needs `confirm` or is refused."""
        bad = _sess_args(profile, session_id)
        if bad is not None:
            return bad
        body = await _json_body(request)
        res = (await run_in_threadpool(_close_many, request, body, [
            {"profile": profile, "session_id": session_id, "seen": body.get("seen")}]))[0]
        if not res["ok"] and not body.get("check") is True:
            res["error"] = res["detail"]
        status = 200 if res["ok"] or body.get("check") is True else \
            {"unknown": 404, "failed": 502}.get(res["result"], 409)
        return hub.out(res, status)

    @app.post("/api/sessions/{profile}/{session_id}/send")
    async def send(profile: str, session_id: str, request: Request):
        if hub.profile(profile) is None or not _SESSION_ID_RE.match(session_id):
            return hub.err(400, "bad profile or session id")
        body = await _json_body(request)
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            return hub.err(400, "text is required")
        text = await run_in_threadpool(_stamped, request, body, text)
        if len(text) > 100_000:
            return hub.err(413, "text too long")

        def _send():
            fn = hub.lib.messaging.send
            kw = {"cfg": hub.live_cfg} if _accepts(fn, "cfg") else {}
            return fn(hub.cursor(), profile, session_id, text, **kw)
        try:
            res = dict(await run_in_threadpool(_send) or {})
        except Exception as e:
            log.warning("send failed: %s: %s", type(e).__name__, hub.redactor.text(str(e))[:200])
            return hub.err(502, f"send failed: {type(e).__name__}: {str(e)[:200]}")
        hub.bus.publish("sent", {"profile": profile, "session_id": session_id, "ok": res.get("ok"),
                                 "via": res.get("via")})
        res["text"] = text                  # as delivered: the UI matches its pending bubble on it
        if not res.get("ok"):
            res.setdefault("error", str(res.get("detail") or "not delivered"))
            if res.get("via") != "pipe" and hub.logged_in(profile) is False:
                res["error"] += (f" (the '{profile}' account's Claude CLI is not signed in on this PC, "
                                 "so it cannot be resumed)")
        return hub.out(res, 200 if res.get("ok") else 502)

    @app.get("/api/cwds")
    def cwds(profile: str | None = None, limit: int = 30):
        seen: dict[str, Any] = {}
        rows = hub.lib.roster.list_sessions(hub.cursor(), include_inactive_days=90)
        rows = sorted(rows, key=lambda r: str(r.get("last_activity") or r.get("started_at") or ""), reverse=True)
        for r in rows:
            if profile and r.get("profile") != profile:
                continue
            c = r.get("cwd")
            if not c or c in seen:
                continue
            seen[c] = r.get("last_activity")
        out = [{"cwd": c, "last_activity": t} for c, t in seen.items() if os.path.isdir(c)]
        return hub.out(out[: max(1, min(int(limit), 200))])

    @app.get("/api/search")
    def search(q: str = "", profile: str | None = None, limit: int = 50):
        q = q.strip()
        if not q:
            return hub.out([])
        limit = max(1, min(int(limit), 200))
        try:
            res = hub.lib.search.search(hub.cursor(), q, profile=profile or None, limit=limit)
        except Exception as e:
            _safe_rollback(hub.cursor())
            log.warning("search failed: %s: %s", type(e).__name__, str(e)[:200])
            return hub.err(503, "search index unavailable (rebuilding?); try again shortly")
        return hub.out(res)

    @app.get("/api/alerts")
    def alerts(since: str | None = None, unread: str | None = None, limit: int = 200):
        try:
            since_v = parse_since(since)
        except ValueError:
            return hub.err(400, "bad since (use 15m, 2h, 3d or an ISO timestamp)")
        unread_only = (unread or "").lower() in ("1", "true", "yes")
        limit = max(1, min(int(limit), 1000))
        return hub.out(hub.lib.alerts.list_alerts(hub.cursor(), since=since_v, unread_only=unread_only, limit=limit))

    @app.post("/api/alerts")
    async def add_alert(request: Request):
        """A hub notice that isn't tied to a hook event (e.g. 'fix deployed, see <doc>'); needs_user
        alerts show in NEEDS YOU until acked."""
        try:
            body = await request.json()
        except Exception:
            return hub.err(400, "expected a JSON body")
        title = str(body.get("title") or "").strip()[:200]
        if not title:
            return hub.err(400, "title is required")
        detail = str(body.get("detail") or "")[:2000]
        kind = str(body.get("kind") or "notice")[:40]
        profile = str(body.get("profile") or "hub")[:40]
        needs_user = bool(body.get("needs_user", True))
        alert = hub.write(hub.lib.alerts.add_alert, profile, None, kind, needs_user, title, detail)
        hub.bus.publish("alerts", {"new": alert})
        return hub.out({"ok": True, "alert": alert})

    @app.post("/api/alerts/ack-all")
    def ack_all():
        rows = hub.lib.alerts.list_alerts(hub.cursor(), unread_only=True, limit=10_000)
        n = 0
        for r in rows:
            aid = r.get("id")
            if aid is not None:
                hub.write(hub.lib.alerts.ack, aid)
                n += 1
        hub.bus.publish("alerts", {"acked": "all", "count": n})
        return hub.out({"ok": True, "acked": n})

    @app.post("/api/alerts/{alert_id}/ack")
    def ack(alert_id: str):
        aid: Any = int(alert_id) if alert_id.isdigit() else alert_id
        hub.write(hub.lib.alerts.ack, aid)
        hub.bus.publish("alerts", {"acked": aid})
        return hub.out({"ok": True})

    @app.get("/api/digest")
    def digest(since: str = "1h"):
        if not _REL_RE.match(since or ""):
            try:
                parse_since(since)
            except ValueError:
                return PlainTextResponse("bad since (use 15m, 2h, 3d or an ISO timestamp)\n", 400)
        fn = hub.lib.alerts.digest
        kw = {"profiles": [p.id for p in hub.profiles]} if _accepts(fn, "profiles") else {}
        text = fn(hub.cursor(), since=since, **kw)
        return PlainTextResponse(hub.redactor.text(str(text)), media_type="text/plain; charset=utf-8")

    @app.get("/api/stats")
    def stats():
        data = hub.stats()
        data["capacity"] = hub.get_capacity()
        return hub.out(data)

    @app.get("/api/capacity")
    def capacity():
        return hub.out(hub.get_capacity())

    # ---------------- coordination board (hub/board.py): tasks + claims shared by all sessions
    def _caller(body: dict) -> tuple[str | None, str | None]:
        """(profile, session_id) of the asking session. The MCP server sends the session's
        CLAUDE_CONFIG_DIR (mapped like a hook's X-Hub-Profile) or an explicit profile id."""
        sid = body.get("session_id")
        if sid is not None and (not isinstance(sid, str) or not _SESSION_ID_RE.match(sid)):
            raise hub.lib.board.BoardError("bad session_id")
        prof = body.get("profile")
        if isinstance(prof, str) and hub.profile(prof) is not None:
            return prof, sid
        if "config_dir" in body:
            cd = body.get("config_dir")
            return profile_for_hook(hub.profiles, cd if isinstance(cd, str) else ""), sid
        return (prof if isinstance(prof, str) and _PROFILE_ID_RE.match(prof) else None), sid

    def _board(fn, *args, **kw):
        """Run a board write; a BoardError (bad input, not yours, no such task) is a 400."""
        try:
            return hub.write(fn, *args, **kw), None
        except hub.lib.board.BoardError as e:
            _safe_rollback(hub.cursor())
            return None, hub.err(400, str(e))

    def _ids(v) -> list[int]:
        if v is None:
            return []
        out = []
        for x in (v if isinstance(v, list) else [v]):
            s = str(x).strip().lstrip("#")
            if not s.isdigit():
                raise hub.lib.board.BoardError("claim ids are numbers")
            out.append(int(s))
        return out

    @app.get("/api/board")
    def board_view(recent_hours: float = 12, format: str = "json"):
        recent_hours = max(0.0, min(float(recent_hours), 24 * 30))
        snap = hub.lib.board.board(hub.cursor(), recent_hours=recent_hours)
        if format == "text":
            text = "\n".join(hub.lib.board.format_board(snap, capacity=hub.get_capacity())) + "\n"
            return PlainTextResponse(hub.redactor.text(text), media_type="text/plain; charset=utf-8")
        snap["capacity"] = hub.get_capacity()
        return hub.out(snap)

    @app.get("/api/tasks")
    def tasks_list(status: str | None = None, profile: str | None = None, since: str | None = None,
                   limit: int = 100):
        sts = [s.strip() for s in (status or "").split(",") if s.strip()]
        if any(s not in hub.lib.board.STATUSES for s in sts):
            return hub.err(400, "status must be among " + ", ".join(hub.lib.board.STATUSES))
        try:
            since_v = parse_since(since)
        except ValueError:
            return hub.err(400, "bad since (use 15m, 2h, 3d or an ISO timestamp)")
        return hub.out(hub.lib.board.list_tasks(hub.cursor(), statuses=sts or None, profile=profile or None,
                                                since=since_v, limit=limit))

    @app.post("/api/tasks")
    async def tasks_start(request: Request):
        body = await _json_body(request)

        def go():
            try:
                profile, sid = _caller(body)
            except hub.lib.board.BoardError as e:
                return None, hub.err(400, str(e))
            return _board(hub.lib.board.start_task, profile=profile, session_id=sid, title=body.get("title"),
                          detail=body.get("detail"), scope=body.get("scope"), ttl_minutes=body.get("ttl_minutes"),
                          cwd=body.get("cwd"))
        res, err = await run_in_threadpool(go)
        if err is not None:
            return err
        hub.bus.publish("board", {"task": res["task"]["id"], "status": res["task"]["status"]})
        return hub.out(res)

    @app.post("/api/tasks/{task_id}")
    async def tasks_update(task_id: str, request: Request):
        body = await _json_body(request)
        if not task_id.lstrip("#").isdigit():
            return hub.err(400, "task id is a number")

        def go():
            try:
                _, sid = _caller(body)
            except hub.lib.board.BoardError as e:
                return None, hub.err(400, str(e))
            return _board(hub.lib.board.update_task, int(task_id.lstrip("#")), session_id=sid,
                          status=body.get("status"), detail=body.get("detail"), result=body.get("result"),
                          title=body.get("title"), ttl_minutes=body.get("ttl_minutes"),
                          force=bool(body.get("force")))
        res, err = await run_in_threadpool(go)
        if err is not None:
            return err
        hub.bus.publish("board", {"task": res["task"]["id"], "status": res["task"]["status"]})
        return hub.out(res)

    @app.get("/api/claims")
    def claims_list():
        return hub.out(hub.lib.board.active_claims(hub.cursor()))

    @app.get("/api/claims/check")
    def claims_check(path: list[str] = Query(default=[]), session_id: str | None = None, cwd: str | None = None):
        """For the Duet guard (300 ms budget): would writing these paths touch another
        session's claim? {allowed, conflict}. Read-only."""
        res = hub.lib.board.check(hub.cursor(), path[:50], session_id=session_id or None, cwd=cwd or None)
        return hub.out(res)

    @app.post("/api/claims")
    async def claims_claim(request: Request):
        body = await _json_body(request)

        def go():
            try:
                profile, sid = _caller(body)
            except hub.lib.board.BoardError as e:
                return None, hub.err(400, str(e))
            return _board(hub.lib.board.claim, body.get("resources") or body.get("resource"), profile=profile,
                          session_id=sid, purpose=body.get("purpose"), task_id=body.get("task_id"),
                          ttl_minutes=body.get("ttl_minutes"), cwd=body.get("cwd"))
        res, err = await run_in_threadpool(go)
        if err is not None:
            return err
        if not res.get("ok"):
            c = (res.get("conflicts") or [{}])[0]
            res["error"] = "%s is held by %s session %s" % (c.get("display") or c.get("resource"),
                                                           c.get("holder_profile"),
                                                           hub.lib.board.short_id(c.get("holder_session")))
            return hub.out(res, 409)
        hub.bus.publish("board", {"claimed": [c["resource"] for c in res["claims"]]})
        return hub.out(res)

    @app.post("/api/claims/renew")
    async def claims_renew(request: Request):
        body = await _json_body(request)

        def go():
            try:
                _, sid = _caller(body)
                ids = _ids(body.get("claim_ids"))
            except hub.lib.board.BoardError as e:
                return None, hub.err(400, str(e))
            return _board(hub.lib.board.renew, session_id=sid, resources=body.get("resources"), claim_ids=ids,
                          ttl_minutes=body.get("ttl_minutes"), cwd=body.get("cwd"))
        res, err = await run_in_threadpool(go)
        return err if err is not None else hub.out(res)

    @app.post("/api/claims/release")
    async def claims_release(request: Request):
        body = await _json_body(request)

        def go():
            try:
                _, sid = _caller(body)
                ids = _ids(body.get("claim_ids"))
            except hub.lib.board.BoardError as e:
                return None, hub.err(400, str(e))
            tid = body.get("task_id")
            return _board(hub.lib.board.release, session_id=sid, resources=body.get("resources"), claim_ids=ids,
                          task_id=int(tid) if str(tid or "").isdigit() else None, force=bool(body.get("force")),
                          cwd=body.get("cwd"))
        res, err = await run_in_threadpool(go)
        if err is not None:
            return err
        if res.get("released"):
            hub.bus.publish("board", {"released": [c["resource"] for c in res["released"]]})
        return hub.out(res)

    @app.get("/api/events")
    async def events(request: Request):
        loop = asyncio.get_running_loop()
        q = hub.bus.subscribe(loop)

        def _unread() -> int:
            try:
                return len(hub.lib.alerts.list_alerts(hub.cursor(), unread_only=True, limit=1000))
            except Exception:
                return -1
        unread = await run_in_threadpool(_unread)

        async def gen():
            try:
                yield "retry: 5000\n\n"
                yield f"event: hello\ndata: {json.dumps({'unread': unread, 'version': VERSION})}\n\n"
                while not hub.stopping.is_set():
                    try:
                        kind, data = await asyncio.wait_for(q.get(), timeout=15)
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
                        continue
                    if kind is None:
                        break
                    yield f"event: {kind}\ndata: {data}\n\n"
            finally:
                hub.bus.unsubscribe(loop, q)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/admin/board/delete")
    async def board_delete(request: Request):
        """Delete board rows outright (test rows): local bearer only, like shutdown."""
        if request.scope.get("state", {}).get("auth") != "bearer" or _is_forwarded(request.headers) \
                or _client_host(request.scope) != "127.0.0.1":
            return hub.err(403, "local bearer only")
        body = await _json_body(request)
        try:
            tids, cids = _ids(body.get("task_ids")), _ids(body.get("claim_ids"))
        except hub.lib.board.BoardError as e:
            return hub.err(400, str(e))
        res = await run_in_threadpool(hub.write, hub.lib.board.delete_rows, tids, cids)
        hub.bus.publish("board", {"deleted": res})
        return hub.out(res)

    @app.post("/api/admin/shutdown")
    def shutdown(request: Request):
        if request.scope.get("state", {}).get("auth") != "bearer" or _is_forwarded(request.headers) \
                or _client_host(request.scope) != "127.0.0.1":
            return hub.err(403, "local bearer only")
        if hub.request_exit is None:
            return hub.err(409, "not running under `python -m hub serve`")
        hub.begin_shutdown()
        threading.Timer(0.2, hub.request_exit).start()
        return hub.out({"ok": True, "stopping": True})

    # ---------------- UI (public shell; all data comes from the authenticated API)
    def _file(name: str, media_type: str | None = None, extra: dict | None = None) -> FileResponse:
        return FileResponse(STATIC_DIR / name, media_type=media_type,
                            headers={"Cache-Control": "no-cache", **(extra or {})})

    @app.get("/", include_in_schema=False)
    def index():
        return _file("index.html", "text/html; charset=utf-8")

    @app.get("/sw.js", include_in_schema=False)
    def sw():
        return _file("sw.js", "text/javascript; charset=utf-8", {"Service-Worker-Allowed": "/"})

    @app.get("/manifest.webmanifest", include_in_schema=False)
    def manifest():
        return _file("manifest.webmanifest", "application/manifest+json")

    @app.get("/icon-{size}.png", include_in_schema=False)
    async def icon_png(size: str):
        spec = {"180": (180, False), "192": (192, True), "512": (512, True), "maskable-512": (512, False),
                "32": (32, True)}.get(size)
        if spec is None:
            return Response(status_code=404)
        png = await run_in_threadpool(icon_png_bytes, *spec)
        return Response(png, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon():
        png = await run_in_threadpool(icon_png_bytes, 32, True)
        return Response(png, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})

    app.mount("/static", _Static(directory=STATIC_DIR), name="static")
    return app


# --------------------------------------------------------------------------- PNG icons
# Same geometry as static/icon.svg (512 units): a hub with four spokes.

_ICON_TOP, _ICON_BOT, _ICON_FG = (0xE2, 0x7D, 0x58), (0xB4, 0x4F, 0x2C), (0xFF, 0xF7, 0xEE)
_ICON_CIRCLES = [(256, 256, 60), (156, 156, 36), (356, 156, 36), (156, 356, 36), (356, 356, 36)]
_ICON_SEGS = [((256, 256), (156, 156)), ((256, 256), (356, 156)), ((256, 256), (156, 356)), ((256, 256), (356, 356))]
_ICON_SEG_HALF = 10.0
_ICON_RX = 112.0
_icon_cache: dict[tuple[int, bool], bytes] = {}
_icon_lock = threading.Lock()


def _seg_dist(px, py, ax, ay, bx, by) -> float:
    dx, dy = bx - ax, by - ay
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return ((px - ax - t * dx) ** 2 + (py - ay - t * dy) ** 2) ** 0.5


def icon_png_bytes(size: int, rounded: bool) -> bytes:
    """Rasterize the hub icon (anti-aliased SDF) into an RGBA PNG. Cached."""
    key = (size, rounded)
    with _icon_lock:
        if key in _icon_cache:
            return _icon_cache[key]
    s = 512.0 / size
    raw = bytearray()
    for y in range(size):
        py = (y + 0.5) * s
        t = py / 512.0
        bg = [a + (b - a) * t for a, b in zip(_ICON_TOP, _ICON_BOT)]
        raw.append(0)
        for x in range(size):
            px = (x + 0.5) * s
            alpha = 1.0
            if rounded:
                qx, qy = abs(px - 256) - (256 - _ICON_RX), abs(py - 256) - (256 - _ICON_RX)
                d = (max(qx, 0) ** 2 + max(qy, 0) ** 2) ** 0.5 + min(max(qx, qy), 0) - _ICON_RX
                alpha = min(1.0, max(0.0, 0.5 - d / s))
            d = 1e9
            if 100 - 2 * s < px < 412 + 2 * s and 100 - 2 * s < py < 412 + 2 * s:
                for cx, cy, r in _ICON_CIRCLES:
                    if abs(px - cx) < r + 2 * s and abs(py - cy) < r + 2 * s:
                        d = min(d, ((px - cx) ** 2 + (py - cy) ** 2) ** 0.5 - r)
                for (ax, ay), (bx, by) in _ICON_SEGS:
                    if min(ax, bx) - 12 < px < max(ax, bx) + 12 and min(ay, by) - 12 < py < max(ay, by) + 12:
                        d = min(d, _seg_dist(px, py, ax, ay, bx, by) - _ICON_SEG_HALF)
            f = min(1.0, max(0.0, 0.5 - d / s))
            raw += bytes((round(bg[0] + (_ICON_FG[0] - bg[0]) * f), round(bg[1] + (_ICON_FG[1] - bg[1]) * f),
                          round(bg[2] + (_ICON_FG[2] - bg[2]) * f), round(255 * alpha)))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b""))
    with _icon_lock:
        _icon_cache[key] = png
    return png


# --------------------------------------------------------------------------- entry point

def serve(port: int | None = None, *, db_path: str | None = None, ingest: bool = True,
          roster: bool = True, log_level: str = "info") -> int:
    """Run the hub in the foreground (``python -m hub serve``). Returns an exit code."""
    import uvicorn

    logging.basicConfig(level=getattr(logging, log_level.upper(), logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    lib = _Lib()
    cfg = lib.config.load()
    port = int(port or getattr(cfg, "port", 8787) or 8787)
    path = db_path or getattr(cfg, "db_path", None)
    try:
        conn = lib.db.open_db(path)
    except Exception as e:
        msg = str(e)
        if "lock" in msg.lower():
            print(f"cannot open the DB: it is locked by another process (is the hub already running?)",
                  file=sys.stderr)
        else:
            print(f"cannot open the DB: {type(e).__name__}: {msg[:300]}", file=sys.stderr)
        return 1
    hub = Hub(cfg, conn, lib, ingest=ingest, roster=roster)
    app = create_app(hub, background=True)

    class _Server(uvicorn.Server):
        def handle_exit(self, sig, frame):  # end SSE streams promptly so shutdown is not held up
            hub.begin_shutdown()
            super().handle_exit(sig, frame)

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level=log_level, access_log=False,
                            proxy_headers=False, server_header=False, timeout_graceful_shutdown=5,
                            lifespan="on")
    server = _Server(config)

    def _exit():
        server.should_exit = True
    hub.request_exit = _exit
    log.info("Claude Hub %s on http://127.0.0.1:%d", VERSION, port)
    server.run()
    return 0
