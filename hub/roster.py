"""Who is running: the live and recent Claude Code sessions of every profile.

`refresh` merges, per profile:
  - `claude agents --json --all` (interactive and background sessions; `state` for
    background ones), run concurrently with a 20 s timeout and the profile's own clean
    environment (Profile.env);
  - sessions/<pid>.json (only the key fields; *.key files are never opened);
  - pid liveness through OpenProcess/GetExitCodeProcess, checked against the file's
    procStart so a reused pid does not count as alive;
and stores the result in the `roster` table (the cache `list_sessions` reads).

`list_sessions` joins the roster with ingested sessions active in the last N days, the
latest hook event, open alerts, registered messaging endpoints and the desktop app's
session titles, and computes the canonical state, can_send and send_via:
  pipe    live, and an endpoint token was registered by a hook of this process
  resume  not live: `claude -p --resume <id>` under its profile
  none    live but no endpoint registered: view only

The canonical state (`session_state`, the ONE definition every surface uses):
  ui_state   working | needs_you | idle | ended
  ui_reason  only for needs_you: permission_prompt | elicitation_dialog | agent_needs_input
             (a prompt still on screen) | question (idle, and the last reply asked something)
             | blocked (a background job waiting on the user) | waiting (the session file
             says so) | stop_failure | desktop_blocked
  parked     a background session with no process whose job waits on the user (the only
             way a non-live session is needs_you; every other non-live session is ended)
  needs_attention / attention_reason mirror ui_state == needs_you / ui_reason.
  state      the background job card's state when it still describes the session; None
             when a separate live process runs the session, or the session moved on after
             the card was written (a `claude -p --resume` copy never updates the card);
             job_state is the raw card state.
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config as hubconfig
from . import db as hubdb

AGENTS_TIMEOUT_S = 20
TITLE_MAX = 100
NEEDS_YOU = ("permission_prompt", "idle_prompt", "agent_needs_input", "elicitation_dialog")
# Notifications that mean a prompt is on screen (until the transcript moves past it).
PROMPTS = ("permission_prompt", "elicitation_dialog", "agent_needs_input")
UI_STATES = ("working", "needs_you", "idle", "ended")
UI_REASONS = ("permission_prompt", "elicitation_dialog", "agent_needs_input", "question",
              "blocked", "waiting", "stop_failure", "desktop_blocked")
# A job card older than the session's last turn (UserPromptSubmit/Stop hook) by more than
# this no longer describes it. The transcript alone needs a wider margin: Claude Code appends
# system lines (stop_hook_summary, away_summary ~3 min later) to a session that is idle.
CARD_SLACK = timedelta(seconds=120)
CARD_TRANSCRIPT_SLACK = timedelta(minutes=30)
# A prompt notification is over once the session file's status changed after it.
PROMPT_SLACK = timedelta(seconds=3)
_BUSY_WORDS = ("busy", "work", "running", "thinking", "streaming", "tool", "compact")
_WAIT_WORDS = ("wait", "input", "permission", "elicit", "blocked")
_SHORT_RE = re.compile(r"^[0-9a-f]{8}$")
_CARD_KEYS = ("sessionId", "state", "tempo", "updatedAt")
_SESSION_FILE = re.compile(r"^\d+\.json$")
_PIPE_RE = re.compile(r"^\\\\\.\\pipe\\(LOCAL\\)?cc-msg-[0-9a-fA-F]{16,64}$")
_SESSION_KEYS = ("pid", "sessionId", "cwd", "kind", "name", "status", "startedAt",
                 "updatedAt", "statusUpdatedAt", "messagingSocketPath", "entrypoint",
                 "jobId", "procStart", "version")
CREATE_NO_WINDOW = 0x08000000


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _ms(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        try:
            return datetime.fromtimestamp(value / 1000.0, tz=timezone.utc).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            return None
    return None


# --------------------------------------------------------------------------------------
# process liveness (no psutil)
# --------------------------------------------------------------------------------------
if sys.platform == "win32":
    from ctypes import wintypes as _wt

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.OpenProcess.restype = _wt.HANDLE
    _k32.OpenProcess.argtypes = [_wt.DWORD, _wt.BOOL, _wt.DWORD]
    _k32.GetExitCodeProcess.argtypes = [_wt.HANDLE, ctypes.POINTER(_wt.DWORD)]
    _k32.GetProcessTimes.argtypes = [_wt.HANDLE] + [ctypes.POINTER(_wt.FILETIME)] * 4
    _k32.CloseHandle.argtypes = [_wt.HANDLE]
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _STILL_ACTIVE = 259
    _ERROR_ACCESS_DENIED = 5

    def pid_alive(pid, proc_start=None) -> bool:
        """True if `pid` is a running process (and, given the session file's procStart
        FILETIME, the same process that wrote it)."""
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            return False
        if pid <= 0:
            return False
        h = _k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            # access denied means it exists (another user's or an elevated process)
            return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
        try:
            code = _wt.DWORD()
            if not _k32.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != _STILL_ACTIVE:
                return False
            if proc_start:
                try:
                    want = int(proc_start)
                except (TypeError, ValueError):
                    return True
                c, e, k, u = (_wt.FILETIME() for _ in range(4))
                if _k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k),
                                        ctypes.byref(u)):
                    got = (c.dwHighDateTime << 32) | c.dwLowDateTime
                    if abs(got - want) > 20_000_000:     # > 2 s apart: pid was reused
                        return False
            return True
        finally:
            _k32.CloseHandle(h)
else:   # pragma: no cover - the hub runs on Windows
    def pid_alive(pid, proc_start=None) -> bool:
        try:
            os.kill(int(pid), 0)
            return True
        except (OSError, TypeError, ValueError):
            return False


# --------------------------------------------------------------------------------------
# sources
# --------------------------------------------------------------------------------------
def read_session_files(profile) -> list[dict]:
    """Key fields of sessions/<pid>.json. Only files named <digits>.json are opened."""
    out = []
    d = Path(profile.config_dir) / "sessions"
    try:
        names = [e.name for e in os.scandir(d) if e.is_file()]
    except OSError:
        return out
    for name in names:
        if not _SESSION_FILE.match(name):
            continue                      # never *.key or anything else
        try:
            with open(d / name, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("sessionId"), str):
            out.append({k: data.get(k) for k in _SESSION_KEYS})
    return out


def _iso(value):
    """'2026-01-02T03:04:05.678Z' -> naive UTC datetime (None if unparseable)."""
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


def read_job_card(profile, short) -> dict | None:
    """A background session's job card (<config>/jobs/<id8>/state.json): state, tempo and
    updatedAt only (never providerEnv or anything else)."""
    if not isinstance(short, str) or not _SHORT_RE.match(short):
        return None
    try:
        with open(Path(profile.config_dir) / "jobs" / short / "state.json", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return {k: data.get(k) for k in _CARD_KEYS}


def run_agents(profile, timeout: float = AGENTS_TIMEOUT_S) -> tuple[list[dict], str | None]:
    """`claude agents --json --all` for one profile. Never raises."""
    try:
        r = subprocess.run(hubconfig.claude_exe() + ["agents", "--json", "--all"],
                           env=profile.env(), capture_output=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, cwd=str(hubconfig.home()),
                           creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    except subprocess.TimeoutExpired:
        return [], "timeout after %ss" % timeout
    except OSError as exc:
        return [], "cannot run claude: %s" % exc
    text = r.stdout.decode("utf-8", "replace").strip()
    start = text.find("[")
    if start < 0:
        err = r.stderr.decode("utf-8", "replace").strip().splitlines()
        return [], "exit %s: %s" % (r.returncode, (err[-1] if err else "no JSON")[:200])
    try:
        data = json.loads(text[start:])
    except ValueError:
        return [], "unparseable output"
    return [a for a in data if isinstance(a, dict) and isinstance(a.get("sessionId"), str)], \
        None


# --------------------------------------------------------------------------------------
# refresh
# --------------------------------------------------------------------------------------
_ROSTER_COLS = ("profile", "session_id", "pid", "live", "kind", "status", "state", "bg_id",
                "cwd", "name", "started_at", "status_at", "socket_path", "entrypoint",
                "source", "seen_at")


def _kind(kind):
    return "background" if kind in ("bg", "background") else kind


def _merge(profile, agents, files, agents_ok) -> list[dict]:
    """One row per session. A session can show up twice in `claude agents`: as its parked
    background job (no pid, the job card's state) and as the live process that resumed it
    (`claude --resume`, Remote Control ...). The live process decides pid, kind and status;
    the card's state is kept (raw) and list_sessions decides whether it still applies.
    status_at: the session file's statusUpdatedAt for a process, the job card's updatedAt
    for a background session with no live process."""
    rows: dict[str, dict] = {}
    for f in files:
        sid = f["sessionId"]
        alive = pid_alive(f.get("pid"), f.get("procStart"))
        rows[sid] = {
            "profile": profile.id, "session_id": sid,
            "pid": f.get("pid") if isinstance(f.get("pid"), int) else None,
            "live": alive, "kind": _kind(f.get("kind")), "status": f.get("status"),
            "state": None, "bg_id": f.get("jobId"), "cwd": f.get("cwd"), "name": f.get("name"),
            "started_at": _ms(f.get("startedAt")),
            "status_at": _ms(f.get("statusUpdatedAt") or f.get("updatedAt")),
            "socket_path": f.get("messagingSocketPath"), "entrypoint": f.get("entrypoint"),
            "source": "file"}
    for a in agents:
        sid = a["sessionId"]
        row = rows.get(sid)
        pid = a.get("pid") if isinstance(a.get("pid"), int) else None
        if row is None:
            row = rows[sid] = {
                "profile": profile.id, "session_id": sid, "pid": pid,
                "live": bool(pid) and pid_alive(pid), "kind": _kind(a.get("kind")),
                "status": a.get("status"), "state": a.get("state"), "bg_id": a.get("id"),
                "cwd": a.get("cwd"), "name": a.get("name"),
                "started_at": _ms(a.get("startedAt")), "status_at": None,
                "socket_path": None, "entrypoint": None, "source": "agents"}
            continue
        row["source"] = "file+agents" if row["source"] != "agents" else "agents"
        row["state"] = a.get("state") or row["state"]
        row["bg_id"] = a.get("id") or row["bg_id"]
        row["name"] = a.get("name") or row["name"]
        if pid and not row["live"]:
            alive = pid_alive(pid)
            if alive or not row["pid"]:
                row["pid"], row["live"] = pid, alive
                if alive:                       # the live process, not the parked card
                    row["kind"] = _kind(a.get("kind")) or row["kind"]
                    row["status"] = a.get("status") or row["status"]
                    row["started_at"] = _ms(a.get("startedAt")) or row["started_at"]
        elif pid and pid == row["pid"]:
            row["status"] = a.get("status") or row["status"]
        elif not pid and not row["live"]:
            row["status"] = a.get("status") or row["status"]
    for row in rows.values():
        if row["kind"] == "background" and row["bg_id"]:
            card = read_job_card(profile, row["bg_id"])
            if card and card.get("sessionId") in (None, row["session_id"]):
                # tempo "blocked" = a permission prompt or a question on screen while the
                # card's state still says working
                if card.get("tempo") == "blocked" and card.get("state") == "working":
                    row["state"] = "blocked"
                else:
                    row["state"] = row["state"] or card.get("state")
                if not row["live"]:
                    row["status_at"] = _iso(card.get("updatedAt")) or row["status_at"]
        if not row["live"]:
            row["status"] = row["status"] if row["kind"] == "background" else "ended"
    return list(rows.values())


def refresh(conn, profiles) -> list[dict]:
    """Run the per-profile sources concurrently, store the merged roster and return it.
    A profile whose `claude agents` call fails keeps its background (non-live) rows from
    the last good refresh; its live sessions still come from sessions/*.json."""
    profiles = list(profiles)
    now = _utcnow()
    with ThreadPoolExecutor(max_workers=max(1, min(4, len(profiles)))) as pool:
        agents = dict(zip([p.id for p in profiles], pool.map(run_agents, profiles)))
    merged: list[dict] = []
    errors = {}
    for p in profiles:
        found, err = agents.get(p.id, ([], "not run"))
        if err:
            errors[p.id] = err
        rows = _merge(p, found, read_session_files(p), err is None)
        if err:
            seen = {r["session_id"] for r in rows}
            for old in _roster_rows(conn, p.id):
                if old["session_id"] not in seen and old["source"] in ("agents", "file+agents"):
                    old["live"] = bool(old["pid"]) and pid_alive(old["pid"])
                    rows.append(old)
        for r in rows:
            r["seen_at"] = now
        merged.extend(rows)
    with hubdb.transaction(conn):
        ids = [p.id for p in profiles]
        conn.execute("DELETE FROM roster WHERE profile IN (SELECT unnest(?::VARCHAR[]))", [ids])
        if merged:
            lists = [[r.get(c) for r in merged] for c in _ROSTER_COLS]
            types = ("VARCHAR", "VARCHAR", "BIGINT", "BOOLEAN", "VARCHAR", "VARCHAR", "VARCHAR",
                     "VARCHAR", "VARCHAR", "VARCHAR", "TIMESTAMP", "TIMESTAMP", "VARCHAR",
                     "VARCHAR", "VARCHAR", "TIMESTAMP")
            conn.execute(
                "INSERT INTO roster(%s) SELECT %s FROM (SELECT %s) ON CONFLICT DO NOTHING" % (
                    ", ".join(_ROSTER_COLS), ", ".join(_ROSTER_COLS),
                    ", ".join("unnest(?::%s[]) AS %s" % (t, c)
                              for c, t in zip(_ROSTER_COLS, types))), lists)
        hubdb.meta_set(conn, "roster_errors", json.dumps(errors))
        hubdb.meta_set(conn, "roster_at", now.isoformat())
    return merged


def _roster_rows(conn, profile_id) -> list[dict]:
    cur = conn.execute("SELECT %s FROM roster WHERE profile = ?" % ", ".join(_ROSTER_COLS),
                       [profile_id])
    return [dict(zip(_ROSTER_COLS, r)) for r in cur.fetchall()]


def register_endpoint(conn, profile, session_id, pid, socket_path, token) -> None:
    """Store a session's messaging endpoint (from a hook). Idempotent and cheap: nothing
    is written when the row already holds the same values. The token is never returned
    by any function of the hub."""
    if not profile or not session_id or not socket_path or not token:
        return
    socket_path = str(socket_path)
    if sys.platform == "win32" and not _PIPE_RE.match(socket_path):
        return                          # only Claude Code's own cc-msg pipes
    try:
        pid = int(pid) if pid is not None else None
    except (TypeError, ValueError):
        pid = None
    row = conn.execute("SELECT pid, socket_path, token = ? FROM endpoints WHERE profile = ? "
                       "AND session_id = ?", [token, profile, session_id]).fetchone()
    if row and row[1] == socket_path and row[2] and (pid is None or row[0] == pid):
        return
    conn.execute(
        "INSERT INTO endpoints VALUES (?, ?, ?, ?, ?, (now() AT TIME ZONE 'UTC')) "
        "ON CONFLICT (profile, session_id) DO UPDATE SET "
        "pid = coalesce(excluded.pid, endpoints.pid), socket_path = excluded.socket_path, "
        "token = excluded.token, registered_at = excluded.registered_at",
        [profile, session_id, pid, socket_path, token])


def endpoint_for(conn, profile, session_id) -> dict | None:
    """The registered endpoint (with token) for messaging.py only."""
    row = conn.execute("SELECT pid, socket_path, token, registered_at FROM endpoints "
                       "WHERE profile = ? AND session_id = ?", [profile, session_id]).fetchone()
    if not row:
        return None
    return {"pid": row[0], "socket_path": row[1], "token": row[2], "registered_at": row[3]}


# --------------------------------------------------------------------------------------
# list_sessions
# --------------------------------------------------------------------------------------
def _clip(text, n=TITLE_MAX):
    if not text:
        return None
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1] + "…"


def list_sessions(conn, include_inactive_days: int = 7, profile: str | None = None,
                  session_id: str | None = None) -> list[dict]:
    """Live sessions plus sessions active in the last `include_inactive_days` days
    (subagents excluded), newest activity first. With `session_id` (and `profile`): that
    one session regardless of age."""
    now = _utcnow()
    since = now - timedelta(days=max(0, include_inactive_days or 0))
    one = session_id is not None
    params: list = []
    where_r = "TRUE"
    if profile:
        where_r = "r.profile = ?"
        params.append(profile)
    if one:
        where_r += " AND r.session_id = ?"
        params.append(session_id)
    roster = {(r[0], r[1]): r for r in conn.execute(
        "SELECT r.profile, r.session_id, r.pid, r.live, r.kind, r.status, r.state, r.bg_id, "
        "r.cwd, r.name, r.started_at, r.status_at, r.socket_path, r.entrypoint "
        "FROM roster r WHERE " + where_r, params).fetchall()}
    sp: list = []
    cond = "NOT s.is_subagent AND s.last_ts >= ?"
    sp.append(since)
    if profile:
        cond += " AND s.profile = ?"
        sp.append(profile)
    if one:
        cond = "s.session_id = ?" + (" AND s.profile = ?" if profile else "")
        sp = [session_id] + ([profile] if profile else [])
    sessions = {}
    for r in conn.execute(
            "SELECT s.profile, s.session_id, s.cwd, s.first_prompt, s.custom_title, "
            "s.ai_title, s.summary, s.first_ts, s.last_ts, s.model, s.last_text, s.last_role, "
            "s.n_prompts, s.entrypoint, s.git_branch FROM sessions s WHERE " + cond,
            sp).fetchall():
        sessions[(r[0], r[1])] = r
    # roster rows whose session was not active in the window still need their transcript
    # metadata
    missing = [k for k in roster if k not in sessions]
    if missing:
        for r in conn.execute(
                "SELECT s.profile, s.session_id, s.cwd, s.first_prompt, s.custom_title, "
                "s.ai_title, s.summary, s.first_ts, s.last_ts, s.model, s.last_text, "
                "s.last_role, s.n_prompts, s.entrypoint, s.git_branch FROM sessions s "
                "JOIN (SELECT unnest(?::VARCHAR[]) p, unnest(?::VARCHAR[]) sid) k "
                "ON s.profile = k.p AND s.session_id = k.sid",
                [[k[0] for k in missing], [k[1] for k in missing]]).fetchall():
            sessions[(r[0], r[1])] = r
    keys = set(roster) | set(sessions)
    if not keys:
        return []
    karr = ([k[0] for k in keys], [k[1] for k in keys])
    kjoin = ("JOIN (SELECT unnest(?::VARCHAR[]) p, unnest(?::VARCHAR[]) sid) k "
             "ON x.profile = k.p AND x.session_id = k.sid")
    events = {}
    for r in conn.execute(
            "SELECT x.profile, x.session_id, arg_max(x.event, x.id), "
            "arg_max(x.notification_type, x.id), max(x.ts), arg_max(x.message, x.id), "
            "max(x.ts) FILTER (WHERE x.event IN ('UserPromptSubmit', 'Stop', 'StopFailure')) "
            "FROM hook_events x " + kjoin + " GROUP BY ALL", list(karr)).fetchall():
        events[(r[0], r[1])] = r[2:]
    alerts = {}
    for r in conn.execute(
            "SELECT x.profile, x.session_id, count(*), arg_max(x.title, x.id), "
            "arg_max(x.kind, x.id) FROM alerts x " + kjoin + " WHERE x.needs_user AND "
            "x.acked_at IS NULL AND x.resolved_at IS NULL GROUP BY ALL", list(karr)).fetchall():
        alerts[(r[0], r[1])] = r[2:]
    endpoints = {}
    for r in conn.execute(
            "SELECT x.profile, x.session_id, x.pid, x.socket_path, x.token IS NOT NULL "
            "FROM endpoints x " + kjoin, list(karr)).fetchall():
        endpoints[(r[0], r[1])] = r[2:]
    desktop = {}
    try:
        for r in conn.execute(
                "SELECT cli_session_id, title, status_category, status_detail, needs_action, "
                "archived FROM desktop_sessions WHERE cli_session_id IN "
                "(SELECT unnest(?::VARCHAR[]))", [karr[1]]).fetchall():
            desktop[r[0]] = r[1:]
    except Exception:          # noqa: BLE001 - optional source
        pass
    out = []
    for key in keys:
        r = roster.get(key)
        s = sessions.get(key)
        ev = events.get(key)
        al = alerts.get(key)
        ep = endpoints.get(key)
        dk = desktop.get(key[1])      # the desktop app's own record of this session id, if any
        live = bool(r and r[3])
        kind = r[4] if r else None
        state = r[6] if r else None
        status = (r[5] if r else None) or ("ended" if s else None)
        name = (r[9] if r else None) or (dk[0] if dk else None)
        title = _clip((s[4] if s else None) or (s[3] if s else None) or name
                      or (s[5] if s else None) or (s[6] if s else None))
        last_activity = max([t for t in ((s[8] if s else None), (ev[2] if ev else None),
                                         (r[11] if r else None)) if t is not None],
                            default=(r[10] if r else None))
        if not one and not live and (last_activity is None or last_activity < since):
            continue
        st = session_state(
            live=live, kind=kind, status=status, state=state,
            status_at=r[11] if r else None, ev=ev[:4] if ev else None,
            last_turn_at=ev[4] if ev else None, last_ts=s[8] if s else None,
            last_role=s[11] if s else None, last_text=s[10] if s else None,
            desktop=(dk[1], dk[3]) if dk and live else None)
        needs = st["ui_state"] == "needs_you"
        reason = st["ui_reason"]
        pid = r[2] if r else None
        ep_ok = bool(ep and ep[2] and (ep[0] is None or pid is None or ep[0] == pid)
                     and (not r or not r[12] or ep[1] == r[12]))
        if live and ep_ok:
            via = "pipe"
        elif not live:
            via = "resume"
        else:
            via = "none"
        out.append({
            "profile": key[0], "session_id": key[1], "pid": pid, "live": live,
            "kind": kind or ("interactive" if s else None), "status": status,
            "state": st["state"], "job_state": state,
            "bg_id": r[7] if r else None,
            "cwd": (r[8] if r else None) or (s[2] if s else None), "name": name,
            "title": title, "started_at": (r[10] if r else None) or (s[7] if s else None),
            "last_activity": last_activity,
            "last_text": s[10] if s else None, "last_role": s[11] if s else None,
            "model": s[9] if s else None, "prompts": s[12] if s else 0,
            "entrypoint": (r[13] if r else None) or (s[13] if s else None),
            "git_branch": s[14] if s else None,
            "last_event": ev[0] if ev else None, "last_event_at": ev[2] if ev else None,
            "ui_state": st["ui_state"], "ui_reason": reason, "parked": st["parked"],
            "needs_attention": needs, "attention_reason": reason,
            "attention_detail": (st["detail"] or (al[1] if al else None)) if needs else None,
            "open_alerts": al[0] if al else 0,
            "desktop_status": dk[1] if dk else None,
            "can_send": via != "none", "send_via": via,
            "has_transcript": s is not None,
        })
    out.sort(key=lambda x: (not x["needs_attention"], not x["live"],
                            -(x["last_activity"].timestamp() if x["last_activity"] else 0)))
    return out


# --------------------------------------------------------------------------------------
# the canonical state
# --------------------------------------------------------------------------------------
def _asked(text):
    """The question at the end of an assistant reply (drive_reports.asked: the same rule
    NEEDS YOU.md uses), or None."""
    if not text:
        return None
    try:
        from .drive_reports import asked
    except Exception:          # noqa: BLE001 - never break the roster over the heuristic
        return None
    try:
        return asked(text)
    except Exception:          # noqa: BLE001
        return None


def session_state(*, live, kind, status, state, status_at=None, ev=None, last_turn_at=None,
                  last_ts=None, last_role=None, last_text=None, desktop=None) -> dict:
    """THE state of one session: {ui_state, ui_reason, state, parked, detail}.

    live        a process of this session is running (pid checked against procStart)
    kind        interactive | background | ...; status: the process's own (busy | idle ...)
    state       the background job card's raw state (from `claude agents`)
    status_at   when status (live) or the job card (no process) was written, naive UTC
    ev          the latest hook event (event, notification_type, ts, message)
    last_turn_at  the latest UserPromptSubmit/Stop/StopFailure; last_ts: transcript's last
    desktop     (status_category, detail) of the desktop app, for a live session

    Rules, in order:
      no process: a background job whose (fresh) card says blocked is parked and needs_you
        ("blocked"); anything else is ended (a finished job, a retired worker's leftover
        idle_prompt, a card the session moved past, an exited interactive session)
      process: a prompt still on screen (the latest hook is a permission/question
        notification and the session file's status hasn't changed since) -> needs_you(<type>); a live
        background worker whose card says blocked -> needs_you(blocked); a status that says
        waiting -> needs_you(waiting); the desktop app's blocked -> needs_you(desktop_blocked);
        a turn in progress (status busy, even after a Stop while background tasks run, or a
        UserPromptSubmit newer than the status) -> working; the last turn failed ->
        needs_you(stop_failure); the last reply asked
        something -> needs_you(question); else idle.
    A job card belongs to the background worker: when another (live) process runs the
    session, or the session had a turn after the card was written, it is ignored."""
    bg = kind in ("background", "bg")
    eff = state if bg else None
    if bg and not live and eff is not None and status_at is not None:
        if (last_turn_at is not None and last_turn_at > status_at + CARD_SLACK) or (
                last_ts is not None and last_ts > status_at + CARD_TRANSCRIPT_SLACK):
            eff = None                                  # resumed elsewhere since the card
    eff_l = str(eff or "").lower()
    asked_q = _asked(last_text) if last_role == "assistant" else None

    def res(ui, reason=None, detail=None, parked=False):
        return {"ui_state": ui, "ui_reason": reason if ui == "needs_you" else None,
                "state": eff, "parked": parked, "detail": detail if ui == "needs_you" else None}

    if not live:
        if bg and eff_l == "blocked":
            return res("needs_you", "blocked", asked_q or _clip(last_text, 220), parked=True)
        return res("ended")
    ev_type, ntype, ev_ts, msg = (tuple(ev) + (None,) * 4)[:4] if ev else (None,) * 4
    if ev_type == "Notification" and ntype in PROMPTS and not (
            status_at is not None and ev_ts is not None and status_at > ev_ts + PROMPT_SLACK):
        return res("needs_you", ntype, msg)
    if bg and eff_l == "blocked":
        return res("needs_you", "blocked", asked_q or _clip(last_text, 220))
    st = str(status or "").lower()
    if any(w in st for w in _WAIT_WORDS):
        return res("needs_you", "waiting", asked_q)
    if desktop and desktop[0] == "blocked" and desktop[1]:
        return res("needs_you", "desktop_blocked", desktop[1])
    # The process's own status decides (a session stays busy after its Stop while background
    # agents/tasks run). Only a turn that began after the last status write (the roster
    # re-reads files every 15 s) counts as working before the file says so.
    active = any(w in st for w in _BUSY_WORDS) or (
        ev_type == "UserPromptSubmit" and ev_ts is not None
        and (status_at is None or ev_ts > status_at))
    if active:
        return res("working")
    if ev_type == "StopFailure":
        return res("needs_you", "stop_failure", msg)
    if asked_q:
        return res("needs_you", "question", asked_q)
    return res("idle")


def get_session(conn, profile: str, session_id: str) -> dict | None:
    """One session's row as list_sessions builds it (any age)."""
    rows = list_sessions(conn, profile=profile, session_id=session_id)
    return rows[0] if rows else None
