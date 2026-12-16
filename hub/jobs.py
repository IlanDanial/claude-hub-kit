"""The dispatcher's job queue: run prompts as live background sessions, now, later or on a schedule.

A job is one run of a prompt in its own session under one account (any profile with dispatch
true in config.json), started by hub/dispatch.py in the hub's permission mode:

    queued -> starting -> running -> done | failed | cancelled

`tick` is one runner pass; `run_forever` (the server's runner thread) calls it every 30 s and
whenever a job is queued (`wake`). One pass:

1. Lifts pauses that ran out; pauses an account whose optional daily token budget is used up.
2. Watches the starting and running jobs (below): done, failed, retried, timed out, continued.
3. Starts ready jobs (status queued, not_before passed) by priority, then age, while
   capacity.recommend() leaves at least HEADROOM session of RAM headroom, on accounts that
   aren't paused, and only when the job's folder can be claimed on the coordination board
   (board.start_task under the holder `job:<id>`, handed to the session once it exists). A job
   that can't start says why in `waiting_reason` (paused, folder busy, memory ...).

Watching a job merges every signal the hub has about its session, oldest first:
    hook_events   Stop (turn finished, with last_assistant_message), StopFailure, SessionEnd,
                  UserPromptSubmit, Notification (the server records every hook; it also calls
                  on_hook_event, which reacts at once instead of on the next pass)
    transcript    the session's .jsonl: user prompts, assistant text, API error records
                  (isApiErrorMessage, with quotaLimits.resetsAt for usage limits) and the
                  `turn_duration` system record written when a turn ends
    background    <config>/jobs/<id8>/timeline.jsonl (done / blocked per turn, with the reply)
                  and state.json (stopped) of a live background session
    process       a headless (`claude -p`) fallback session ends when its process exits
The first finished turn after the job's prompt makes it done (result = the last assistant
message); keep_alive (default) leaves the session running for follow-ups, otherwise it is stopped.
A turn that failed (StopFailure, an API error), a session that ended first, or a run longer than
max_runtime_min (the session is stopped) fails the attempt: it is retried after a backoff
(BACKOFF_BASE_S * 2^(attempt-1), at most BACKOFF_MAX_S) while attempts <= retries, then the job
fails (needs-you alert `job_failed`). A finished run of a recurring job queues the next run as a
new row with the same series_id; cancelling a run ends its series.

Usage limits. Every usage-limit signal from any session of an account (StopFailure with error
rate_limit, "You've hit your session/weekly limit · resets 4:30pm (Europe/London)", an API
error record, a quota Notification) pauses new starts on that account until the reset time
(quotaLimits.resetsAt from the transcript, else the "resets ..." text, else DEFAULT_PAUSE) and
raises a needs-you `usage_limit` alert, resolved when the pause ends. A running job that hits the
limit waits (limited_at; its runtime clock stops) instead of failing: if Claude Code doesn't go on
by itself once the limit has reset, the hub sends the session a continue message (or resumes it),
at most MAX_CONTINUES times. Optional per-account daily token budgets (config
`dispatch_daily_token_budget`, default off) count input + output + cache-write tokens (cache reads
are excluded: they dwarf everything and cost little) from the usage table since local midnight,
and pause the account until the next local midnight when used up.

Times: the DB holds naive UTC. `when` and calendar recurrences are local time (LOCAL_TZ, default
the PC's zone): "now", "tonight" (23:00), "tomorrow [HH:MM]", "in 2h" / "in 1h30m", "HH:MM" /
"9pm" (the next one), or an ISO timestamp (naive = local). Recurrence: "every 30m" / "every 2h" /
"hourly", "daily 06:00", "weekdays 09:00", "weekends 10:00", "@daily"-style or a 5-field cron
(minute hour day-of-month month day-of-week; *, lists, ranges, steps, names).

Alerts the dispatcher adds (alerts.add_alert): `job_failed` (needs you, session_id `job:<id>`),
`job_done` (informational), `usage_limit` and `token_budget` (needs you, per account). needs_you()
lists dispatcher items that no open alert already covers, so NEEDS YOU never shows one twice.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import alerts as hubalerts
from . import board
from . import capacity
from . import config as hubconfig
from . import db as hubdb
from . import dispatch
from . import stamp

log = logging.getLogger("hub.jobs")

STATUSES = ("queued", "starting", "running", "done", "failed", "cancelled")
OPEN = ("queued", "starting", "running")
ACTIVE = ("starting", "running")
FINISHED = ("done", "failed", "cancelled")

HEADROOM = 1                                # sessions of RAM headroom left after a start
BACKOFF_BASE_S = 60
BACKOFF_MAX_S = 3600
MAX_RETRIES = 10
MAX_RUNTIME_MIN = 7 * 24 * 60
DEFAULT_PAUSE = timedelta(hours=1)          # a usage limit without a reset time
MAX_PAUSE = timedelta(days=8)               # weekly limits reset within 7 days
LIMIT_GRACE = timedelta(minutes=2)          # Claude Code's own auto-continue goes first
CONTINUE_WAIT = timedelta(minutes=10)       # after the hub's continue, before trying again
MAX_CONTINUES = 3
STARTING_STALE = timedelta(minutes=5)       # a launch that never reported back
CLAIM_TTL_MIN = 60
CLAIM_RENEW_EVERY = timedelta(minutes=10)
SINCE_SLACK = timedelta(seconds=5)          # signals this close before started_at still count
TAIL_BYTES = 1024 * 1024
RESULT_MAX = 4000
NEEDS_YOU_WINDOW = timedelta(hours=24)
CONTINUE_TEXT = stamp.QUEUE_LINE + ("\nThe usage limit has reset. Continue the task you were working on when "
                                    "the limit was reached; do not repeat work that is already complete.")
LOCAL_TZ = None                             # a tzinfo to override the PC's zone (tests)

_LOCK = threading.RLock()                   # job state transitions (runner, hooks, API threads)
_TICK = threading.Lock()                    # one runner pass at a time
_WAKE = threading.Event()
_last_cfg = None
_renewed: dict[int, datetime] = {}
_tpaths: dict[tuple[str, str], Path] = {}

_COLS = ("id", "series_id", "created_at", "updated_at", "created_by", "title", "prompt", "profile", "cwd",
         "model", "priority", "not_before", "recurrence", "max_runtime_min", "retries", "attempts", "keep_alive",
         "notify", "status", "mode", "session_id", "bg_id", "pid", "task_id", "started_at", "finished_at",
         "stopped_at", "continued_at", "result", "error", "waiting_reason", "limited_at", "continues")
_PAUSE_COLS = ("profile", "until_ts", "reason", "source", "alert_id", "created_at")


class JobError(dispatch.DispatchError):
    """A request the queue refuses (bad account, folder, time, recurrence, unknown job ...)."""


# --------------------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------------------
def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _naive_utc(dt):
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


def _local(utc_naive: datetime) -> datetime:
    """Naive UTC -> aware local time."""
    aware = utc_naive.replace(tzinfo=timezone.utc)
    return aware.astimezone(LOCAL_TZ) if LOCAL_TZ is not None else aware.astimezone()


def _from_local(local_naive: datetime) -> datetime:
    """Naive local wall time -> naive UTC."""
    if LOCAL_TZ is not None:
        return local_naive.replace(tzinfo=LOCAL_TZ).astimezone(timezone.utc).replace(tzinfo=None)
    return local_naive.astimezone(timezone.utc).replace(tzinfo=None)


def _clip(v, n: int):
    if v is None:
        return None
    v = str(v).strip()
    if not v:
        return None
    return v if len(v) <= n else v[: n - 3] + "..."


def _one(text, n: int = 160) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 3] + "..."


def _hm(ts) -> str:
    return ts.strftime("%H:%M") if isinstance(ts, datetime) else "--:--"


def _dur(td: timedelta) -> str:
    secs = max(0, int(td.total_seconds()))
    if secs < 90:
        return "%d s" % secs
    if secs < 5400:
        return "%d min" % round(secs / 60)
    if secs < 2 * 86400:
        return "%.1f h" % (secs / 3600)
    return "%.1f d" % (secs / 86400)


def _ts(value) -> datetime | None:
    """An ISO string (Z or offset) or epoch seconds/ms -> naive UTC."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return _naive_utc(value)
    if isinstance(value, (int, float)):
        v = float(value)
        if v > 1e11:
            v /= 1000.0
        try:
            return datetime.fromtimestamp(v, tz=timezone.utc).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            return None
    s = str(value).strip()
    if re.fullmatch(r"\d{9,13}(\.\d+)?", s):
        return _ts(float(s))
    try:
        return _naive_utc(datetime.fromisoformat(s.replace("Z", "+00:00")))
    except ValueError:
        return None


def _int(v, name: str, lo: int, hi: int) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise JobError("%s must be a whole number" % name) from None
    if isinstance(v, float) and v != n:
        raise JobError("%s must be a whole number" % name)
    if not lo <= n <= hi:
        raise JobError("%s must be between %d and %d" % (name, lo, hi))
    return n


def wake() -> None:
    """Make the runner pass now (a job for "now" was queued) instead of at the next interval."""
    _WAKE.set()


# --------------------------------------------------------------------------------------
# when
# --------------------------------------------------------------------------------------
_DUR_PART = re.compile(r"(\d+(?:\.\d+)?)\s*(days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)(?![a-z])", re.I)
_CLOCK_RE = re.compile(r"^(\d{1,2})(?::(\d{2}))?\s*(am|pm)?$", re.I)
_UNIT_S = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def parse_duration(text: str) -> timedelta:
    """'2h', '30m', '1h30m', '90 minutes', '1 day' -> timedelta."""
    s = str(text or "").strip().lower()
    pos, total, n = 0, 0.0, 0
    for m in _DUR_PART.finditer(s):
        if s[pos:m.start()].strip(" ,and"):
            raise JobError("can't read the duration %r (try 30m, 2h, 1h30m)" % text)
        total += float(m.group(1)) * _UNIT_S[m.group(2)[0].lower()]
        pos, n = m.end(), n + 1
    if not n or s[pos:].strip():
        raise JobError("can't read the duration %r (try 30m, 2h, 1h30m)" % text)
    return timedelta(seconds=total)


def _clock(text: str) -> tuple[int, int] | None:
    """'06:00', '9:30pm', '9pm' -> (hour, minute); None when it isn't a clock time."""
    m = _CLOCK_RE.match(str(text or "").strip())
    if not m or (m.group(2) is None and m.group(3) is None):
        return None
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
    if ap:
        if not 1 <= h <= 12:
            return None
        h = (h % 12) + (12 if ap == "pm" else 0)
    if h > 23 or mi > 59:
        return None
    return h, mi


def _next_local(now: datetime, h: int, mi: int, day_offset: int = 0, strictly_after: bool = True) -> datetime:
    """The next local h:mi (today if still ahead, else tomorrow), as naive UTC."""
    loc = _local(now).replace(tzinfo=None)
    cand = loc.replace(hour=h, minute=mi, second=0, microsecond=0) + timedelta(days=day_offset)
    if day_offset == 0 and (cand <= loc if strictly_after else cand < loc):
        cand += timedelta(days=1)
    return _from_local(cand)


def parse_when(when, now: datetime | None = None) -> datetime | None:
    """When a job may start, as naive UTC (None = now). See the module docstring for the forms."""
    now = now or _utcnow()
    if when is None:
        return None
    if isinstance(when, datetime):
        return _naive_utc(when)
    s = str(when).strip()
    low = s.lower()
    if low in ("", "now", "asap", "immediately", "right away"):
        return None
    if low == "tonight":
        loc = _local(now).replace(tzinfo=None)
        if loc.hour >= 23:
            return None
        return _from_local(loc.replace(hour=23, minute=0, second=0, microsecond=0))
    m = re.match(r"^tomorrow(?:\s+(?:at\s+)?(.+))?$", low)
    if m:
        hm = _clock(m.group(1)) if m.group(1) else (9, 0)
        if hm is None:
            raise JobError("can't read the time in %r (try 'tomorrow 08:30')" % s)
        return _next_local(now, hm[0], hm[1], day_offset=1)
    m = re.match(r"^in\s+(.+)$", low)
    if m:
        return now + parse_duration(m.group(1))
    m = re.match(r"^(?:today\s+)?(?:at\s+)?(.+)$", low)
    hm = _clock(m.group(1)) if m else None
    if hm is not None:
        return _next_local(now, hm[0], hm[1])
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        raise JobError("can't read the time %r: use now, tonight, tomorrow 08:00, in 2h, HH:MM or an ISO "
                       "timestamp" % s) from None
    return _naive_utc(dt) if dt.tzinfo else _from_local(dt)


# --------------------------------------------------------------------------------------
# recurrence
# --------------------------------------------------------------------------------------
_DOW = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}
_MON = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9,
        "oct": 10, "nov": 11, "dec": 12}
_CRON_ALIASES = {"@hourly": "0 * * * *", "@daily": "0 0 * * *", "@midnight": "0 0 * * *",
                 "@weekly": "0 0 * * 0", "@monthly": "0 0 1 * *", "@yearly": "0 0 1 1 *",
                 "@annually": "0 0 1 1 *"}
_CRON_BOUNDS = ((0, 59, None), (0, 23, None), (1, 31, None), (1, 12, _MON), (0, 7, _DOW))


def _cron_value(tok: str, names) -> int:
    t = tok.lower()
    if names and t[:3] in names and t.isalpha():
        return names[t[:3]]
    if not t.isdigit():
        raise ValueError(tok)
    return int(t)


def _cron_field(text: str, lo: int, hi: int, names) -> tuple[frozenset, bool]:
    vals: set[int] = set()
    for part in text.split(","):
        if not part:
            raise ValueError(text)
        rng, _, step = part.partition("/")
        step_n = int(step) if step else 1
        if step and (not step.isdigit() or step_n < 1):
            raise ValueError(part)
        if rng == "*":
            a, b = lo, hi
        elif "-" in rng:
            x, y = rng.split("-", 1)
            a, b = _cron_value(x, names), _cron_value(y, names)
        else:
            a = _cron_value(rng, names)
            b = hi if step else a
        if not (lo <= a <= hi and lo <= b <= hi) or a > b:
            raise ValueError(part)
        vals.update(range(a, b + 1, step_n))
    return frozenset(vals), text == "*"


def parse_recurrence(text) -> dict:
    """{"kind": "every", "seconds": n, "text"} or {"kind": "cron", "cron": "m h dom mon dow",
    "fields": (...), "text"}. JobError when it can't be read."""
    raw = " ".join(str(text or "").split())
    low = raw.lower()
    if not low:
        raise JobError("empty recurrence")
    if low in ("hourly", "every hour"):
        return {"kind": "every", "seconds": 3600, "text": raw}
    m = re.match(r"^every\s+(.+)$", low)
    if m:
        secs = parse_duration(m.group(1)).total_seconds()
        if secs < 60:
            raise JobError("a recurring job runs at most every minute")
        return {"kind": "every", "seconds": int(secs), "text": raw}
    m = re.match(r"^(daily|every day|weekdays|weekends)\s+(?:at\s+)?(.+)$", low)
    if m:
        hm = _clock(m.group(2))
        if hm is None:
            raise JobError("can't read the time in %r (try 'daily 06:00')" % raw)
        dow = {"weekdays": "1-5", "weekends": "0,6"}.get(m.group(1), "*")
        cron = "%d %d * * %s" % (hm[1], hm[0], dow)
    elif low in ("daily", "weekdays", "weekends"):
        raise JobError("say when: e.g. '%s 06:00'" % low)
    else:
        cron = _CRON_ALIASES.get(low, low)
    parts = cron.split()
    if len(parts) != 5:
        raise JobError("can't read the recurrence %r: use every 30m, every 2h, daily 06:00, weekdays 09:00 "
                       "or a 5-field cron" % raw)
    try:
        fields = tuple(_cron_field(p, lo, hi, names) for p, (lo, hi, names) in zip(parts, _CRON_BOUNDS))
    except ValueError as e:
        raise JobError("bad cron field %r in %r" % (str(e), raw)) from None
    dow_vals, dow_star = fields[4]
    fields = fields[:4] + ((frozenset({d % 7 for d in dow_vals}), dow_star),)
    return {"kind": "cron", "cron": cron, "fields": fields, "text": raw}


def _cron_next(fields, after_utc: datetime) -> datetime:
    (mins, _), (hours, _), (doms, dom_star), (mons, _), (dows, dow_star) = fields
    loc = _local(after_utc).replace(tzinfo=None, second=0, microsecond=0) + timedelta(minutes=1)
    day = loc.replace(hour=0, minute=0)
    for _ in range(366 * 9):                # Feb 29 every 4 (or 8) years
        if day.month in mons:
            dom_ok, dow_ok = day.day in doms, ((day.weekday() + 1) % 7) in dows
            if (dom_ok or dow_ok) if not (dom_star or dow_star) else (dom_ok and dow_ok):
                for h in sorted(hours):
                    for mi in sorted(mins):
                        cand = day.replace(hour=h, minute=mi)
                        if cand >= loc:
                            return _from_local(cand)
        day += timedelta(days=1)
    raise JobError("that cron schedule never fires")


def next_run(recurrence, after: datetime, anchor: datetime | None = None) -> datetime:
    """The next run (naive UTC) strictly after `after`. "every N" keeps the grid of `anchor`
    (the previous run's scheduled time): runs missed while one was still going are skipped."""
    rec = recurrence if isinstance(recurrence, dict) else parse_recurrence(recurrence)
    if rec["kind"] == "every":
        step = timedelta(seconds=rec["seconds"])
        if anchor is None:
            return after + step
        nxt = anchor + step
        if nxt <= after:
            nxt += step * (int((after - nxt) / step) + 1)
        return nxt
    return _cron_next(rec["fields"], after)


# --------------------------------------------------------------------------------------
# rows
# --------------------------------------------------------------------------------------
def _job_dict(row) -> dict:
    d = dict(zip(_COLS, row))
    d["continues"] = d.get("continues") or 0
    return d


def _fetch(conn, where: str, params: list, order: str = "id", limit: int | None = None) -> list[dict]:
    sql = "SELECT %s FROM jobs WHERE %s ORDER BY %s" % (", ".join(_COLS), where, order)
    if limit:
        sql += " LIMIT %d" % int(limit)
    return [_job_dict(r) for r in conn.execute(sql, params).fetchall()]


def get(conn, job_id) -> dict | None:
    try:
        jid = int(job_id)
    except (TypeError, ValueError):
        return None
    rows = _fetch(conn, "id = ?", [jid])
    return rows[0] if rows else None


def list_jobs(conn, status=None, profile: str | None = None, limit: int = 100) -> list[dict]:
    """Newest first. status: one status, a list, "open" (queued/starting/running) or "finished"."""
    where, params = ["TRUE"], []
    if status:
        if isinstance(status, str):
            st = {"open": list(OPEN), "active": list(ACTIVE), "finished": list(FINISHED)}.get(
                status.lower(), [s.strip() for s in status.split(",") if s.strip()])
        else:
            st = [str(s) for s in status]
        where.append("status IN (SELECT unnest(?::VARCHAR[]))")
        params.append(st)
    if profile:
        where.append("profile = ?")
        params.append(profile)
    return _fetch(conn, " AND ".join(where), params, "id DESC", max(1, min(int(limit or 100), 1000)))


def _set(conn, job_id: int, now: datetime, **fields) -> None:
    if not fields:
        return
    cols = list(fields)
    conn.execute("UPDATE jobs SET %s, updated_at = ? WHERE id = ?" % ", ".join("%s = ?" % c for c in cols),
                 [fields[c] for c in cols] + [now, int(job_id)])


def _title(job: dict) -> str:
    return job.get("title") or _one((job.get("prompt") or "").strip().splitlines()[0] if job.get("prompt") else "",
                                    80) or "job #%s" % job["id"]


# --------------------------------------------------------------------------------------
# create / cancel
# --------------------------------------------------------------------------------------
def _cfg(cfg=None):
    """The config to use: the one given, else the runner's last one, else config.json."""
    return cfg if cfg is not None else (_last_cfg if _last_cfg is not None else hubconfig.load())


def _check_profile(profile, cfg=None) -> str:
    """The id of an account the hub may dispatch under (dispatch=true in config.json); JobError
    with dispatch.check_profile's message otherwise."""
    try:
        return dispatch.check_profile(profile, _cfg(cfg)).id
    except JobError:
        raise
    except dispatch.DispatchError as e:
        raise JobError(str(e)) from None


def _check_cwd(cwd) -> str:
    if not isinstance(cwd, str) or not cwd.strip() or not os.path.isabs(cwd.strip().strip('"')):
        raise JobError("cwd must be an absolute folder path")
    cwd = os.path.normpath(cwd.strip().strip('"'))
    if not os.path.isdir(cwd):
        raise JobError("folder not found: %s" % cwd)
    return cwd


def create(conn, *, profile, cwd, prompt, title=None, priority=0, when=None, recurrence=None,
           max_runtime_min=None, retries=0, model=None, created_by=None, keep_alive: bool = True,
           notify: bool = True, now: datetime | None = None, cfg=None) -> dict:
    """Queue a job and return its row. A calendar recurrence (daily, weekdays, cron) with no
    `when` first runs at its next time; "every N" first runs now (or at `when`). `cfg`: the
    hub's config (default: the runner's last one, else config.json); it says which accounts
    may be dispatched."""
    now = _naive_utc(now) or _utcnow()
    profile = _check_profile(profile, cfg)
    cwd = _check_cwd(cwd)
    if not isinstance(prompt, str) or not prompt.strip():
        raise JobError("a prompt is required")
    if len(prompt) > dispatch.MAX_PROMPT:
        raise JobError("prompt longer than %d characters" % dispatch.MAX_PROMPT)
    priority = _int(priority or 0, "priority", -1000, 1000)
    retries = _int(retries or 0, "retries", 0, MAX_RETRIES)
    runtime = None if max_runtime_min in (None, "", 0) else _int(max_runtime_min, "max_runtime_min", 1,
                                                                   MAX_RUNTIME_MIN)
    rec = parse_recurrence(recurrence) if recurrence not in (None, "") else None
    not_before = parse_when(when, now)
    if rec and rec["kind"] == "cron" and (when is None or (isinstance(when, str) and not when.strip())):
        not_before = next_run(rec, now)
    with _LOCK:
        with hubdb.transaction(conn):
            jid = conn.execute("SELECT nextval('job_seq')").fetchone()[0]
            conn.execute(
                "INSERT INTO jobs(id, series_id, created_at, updated_at, created_by, title, prompt, profile, cwd, "
                "model, priority, not_before, recurrence, max_runtime_min, retries, attempts, keep_alive, notify, "
                "status, continues) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 'queued', 0)",
                [jid, jid if rec else None, now, now, _clip(created_by, 100), _clip(title, 200), prompt, profile,
                 cwd, _clip(model, 100), priority, not_before, rec["text"] if rec else None, runtime, retries,
                 bool(keep_alive), bool(notify)])
    if not_before is None or not_before <= now:
        wake()
    return get(conn, jid)


def cancel(conn, job_id, *, stop_session: bool = False, cfg=None, now: datetime | None = None) -> dict:
    """Cancel a queued or running job (a recurring series ends with it). stop_session also
    stops its session (`claude stop`; a headless run's process)."""
    now = _naive_utc(now) or _utcnow()
    with _LOCK:
        job = get(conn, job_id)
        if job is None:
            raise JobError("no job #%s" % job_id)
        if job["status"] in FINISHED:
            raise JobError("job #%s is already %s" % (job["id"], job["status"]))
        stop = None
        if stop_session and job["status"] in ACTIVE:
            stop = _stop(job, cfg)
        _set(conn, job["id"], now, status="cancelled", finished_at=now, waiting_reason=None,
             stopped_at=now if stop and stop.get("ok") else job["stopped_at"])
        _finish_task(conn, job, "cancelled", now, "cancelled")
        _resolve_job_alerts(conn, job["id"], now)
    out = get(conn, job["id"])
    if stop is not None:
        out["stop"] = stop
    return out


def _stop(job: dict, cfg=None) -> dict:
    """Stop a job's session: `claude stop <id8>` for a background one, else its process."""
    if not job.get("bg_id") and not job.get("pid"):
        return {"ok": False, "detail": "nothing to stop (no session yet)"}
    try:
        return dispatch.stop_session(job["profile"], bg_id=job.get("bg_id"),
                                     pid=None if job.get("bg_id") else job.get("pid"), cfg=cfg)
    except Exception as e:      # noqa: BLE001 - a refusal or a CLI problem; report it
        return {"ok": False, "detail": "%s: %s" % (type(e).__name__, e)}


# --------------------------------------------------------------------------------------
# board (claims on the job's folder)
# --------------------------------------------------------------------------------------
def _holder(job: dict) -> str:
    return job.get("session_id") or "job:%d" % job["id"]


def _claim(conn, job: dict, now: datetime) -> tuple[bool, str | None, int | None]:
    """Claim the job's folder under its board task. (ok, why not, task id)."""
    holder = "job:%d" % job["id"]
    title = "job #%d: %s" % (job["id"], _title(job))
    tid = job.get("task_id")
    row = conn.execute("SELECT status, session_id FROM tasks WHERE id = ?", [tid]).fetchone() if tid else None
    try:
        if row and row[0] in board.OPEN_STATUSES and row[1] == holder:
            res = board.update_task(conn, tid, session_id=holder, status="active", ttl_minutes=CLAIM_TTL_MIN,
                                    now=now)
        else:
            try:
                res = board.start_task(conn, profile=job["profile"], session_id=holder, title=title,
                                       detail=_one(job["prompt"], 500), scope=[job["cwd"]],
                                       ttl_minutes=CLAIM_TTL_MIN, now=now)
            except board.BoardError:    # too broad to claim (a drive, ~/Code ...): run without a claim
                res = board.start_task(conn, profile=job["profile"], session_id=holder, title=title,
                                       detail=_one(job["prompt"], 500), now=now)
            tid = res["task"]["id"]
    except board.BoardError as e:
        return False, "board: %s" % e, tid
    if res.get("ok"):
        return True, None, tid
    c = (res.get("conflicts") or [{}])[0]
    who = "%s %s" % (c.get("holder_profile") or "?", board.short_id(c.get("holder_session")))
    if c.get("session_title") or c.get("task_title"):
        who += ' "%s"' % _one(c.get("task_title") or c.get("session_title"), 50)
    return False, "folder busy: %s is claimed by %s" % (c.get("display") or board.display(job["cwd"]), who), tid


def _finish_task(conn, job: dict, status: str, now: datetime, result=None) -> None:
    if not job.get("task_id"):
        return
    try:
        board.finish_task(conn, job["task_id"], session_id=None, status=status, result=_clip(result, 500),
                          force=True, now=now)
    except board.BoardError:
        pass
    _renewed.pop(job["id"], None)


def _renew(conn, job: dict, now: datetime) -> None:
    last = _renewed.get(job["id"])
    if last is not None and now - last < CLAIM_RENEW_EVERY:
        return
    _renewed[job["id"]] = now
    try:
        board.renew(conn, session_id=_holder(job), resources=[job["cwd"]], ttl_minutes=CLAIM_TTL_MIN, now=now)
    except board.BoardError:
        pass


def _handover(conn, job: dict, session_id: str) -> None:
    """Give the folder claim (held as job:<id> or by the previous session) to the job's session."""
    old = job.get("session_id") or "job:%d" % job["id"]
    if session_id and session_id != old:
        try:
            board.reassign(conn, old, session_id, job["profile"])
        except Exception as e:      # noqa: BLE001 - the claim is a courtesy; the job goes on
            log.warning("jobs: handing job #%s's claim to %s failed: %s", job["id"], session_id[:8], e)


# --------------------------------------------------------------------------------------
# alerts and pauses
# --------------------------------------------------------------------------------------
def _alert(conn, job_or_profile, kind: str, needs: bool, title: str, detail, cwd=None, session_id=None,
           dedupe: bool = False, out: dict | None = None):
    profile = job_or_profile["profile"] if isinstance(job_or_profile, dict) else job_or_profile
    try:
        a = hubalerts.add_alert(conn, profile, session_id, kind, needs, _clip(title, 300), _clip(detail, 1000),
                                cwd, None, dedupe=dedupe)
    except Exception as e:      # noqa: BLE001 - an alert never breaks the queue
        log.warning("jobs: alert %s failed: %s", kind, e)
        return None
    if a and out is not None:
        out.setdefault("alerts", []).append(a)
    return a


def _resolve_alert(conn, alert_id, now: datetime) -> None:
    if alert_id:
        conn.execute("UPDATE alerts SET resolved_at = ? WHERE id = ? AND resolved_at IS NULL", [now, alert_id])


def _resolve_job_alerts(conn, job_id: int, now: datetime) -> None:
    conn.execute("UPDATE alerts SET resolved_at = ? WHERE session_id = ? AND kind = 'job_failed' "
                 "AND resolved_at IS NULL", [now, "job:%d" % job_id])


def _pause_row(conn, profile: str) -> dict | None:
    row = conn.execute("SELECT %s FROM account_pauses WHERE profile = ?" % ", ".join(_PAUSE_COLS),
                       [profile]).fetchone()
    return dict(zip(_PAUSE_COLS, row)) if row else None


def _active_pause(conn, profile: str, now: datetime) -> dict | None:
    p = _pause_row(conn, profile)
    return p if p and p["until_ts"] > now else None


_PAUSE_TEXT = {"usage_limit": ("usage_limit", "Usage limit: no new jobs on %s until %s"),
               "budget": ("token_budget", "Daily token budget used: no new jobs on %s until %s"),
               "manual": ("account_paused", "Paused by hand: no new jobs on %s until %s")}


def _pause(conn, profile: str, until: datetime, reason, *, source: str, now: datetime,
           out: dict | None = None) -> dict:
    """Pause new starts on an account until `until` (a later existing pause wins). The needs-you
    alert is raised once per pause and refreshed when it is extended."""
    until = min(until, now + MAX_PAUSE)
    with _LOCK:
        cur = _pause_row(conn, profile)
        if cur and cur["until_ts"] > now and cur["until_ts"] >= until:
            return cur
        kind, fmt = _PAUSE_TEXT.get(source, _PAUSE_TEXT["manual"])
        loc = _local(until)
        title = fmt % (profile, loc.strftime("%a %H:%M") + " local")
        a = _alert(conn, profile, kind, True, title, reason, dedupe=True, out=out)
        alert_id = a["id"] if a else (cur["alert_id"] if cur and cur["until_ts"] > now else None)
        if alert_id is None:
            row = conn.execute("SELECT id FROM alerts WHERE profile = ? AND session_id IS NULL AND kind = ? "
                               "AND resolved_at IS NULL ORDER BY id DESC LIMIT 1", [profile, kind]).fetchone()
            alert_id = row[0] if row else None
        if alert_id is not None:
            conn.execute("UPDATE alerts SET title = ?, detail = ? WHERE id = ?",
                         [_clip(title, 300), _clip(reason, 1000), alert_id])
        if cur and cur["alert_id"] and cur["alert_id"] != alert_id:
            _resolve_alert(conn, cur["alert_id"], now)      # the pause it raised is replaced
        conn.execute(
            "INSERT INTO account_pauses(profile, until_ts, reason, source, alert_id, created_at) VALUES "
            "(?, ?, ?, ?, ?, ?) ON CONFLICT (profile) DO UPDATE SET until_ts = excluded.until_ts, "
            "reason = excluded.reason, source = excluded.source, alert_id = excluded.alert_id, "
            "created_at = excluded.created_at", [profile, until, _clip(reason, 1000), source, alert_id, now])
        if out is not None:
            out.setdefault("paused", []).append(profile)
        log.info("jobs: %s paused until %s UTC (%s: %s)", profile, until, source, _one(reason, 120))
        return _pause_row(conn, profile)


def pause(conn, profile: str, until=None, reason: str | None = None, *, minutes: float | None = None,
          now: datetime | None = None, cfg=None) -> dict:
    """Pause new job starts on an account by hand, until `until` (naive UTC or aware) or for
    `minutes` (default 60)."""
    now = _naive_utc(now) or _utcnow()
    _check_profile(profile, cfg)
    end = _naive_utc(until) if isinstance(until, datetime) else (parse_when(until, now) if until else None)
    end = end or now + timedelta(minutes=float(minutes or 60))
    if end <= now:
        raise JobError("the pause must end in the future")
    with _LOCK:
        cur = _pause_row(conn, profile)
        if cur:                         # a hand pause replaces whatever is there
            conn.execute("DELETE FROM account_pauses WHERE profile = ?", [profile])
            _resolve_alert(conn, cur["alert_id"], now)
        return _pause(conn, profile, end, reason or "paused by hand", source="manual", now=now)


def unpause(conn, profile: str, now: datetime | None = None) -> None:
    """Let new jobs start on that account again (the pause's alert is resolved)."""
    now = _naive_utc(now) or _utcnow()
    with _LOCK:
        cur = _pause_row(conn, profile)
        if cur:
            conn.execute("DELETE FROM account_pauses WHERE profile = ?", [profile])
            _resolve_alert(conn, cur["alert_id"], now)
    wake()


def pauses(conn, now: datetime | None = None) -> list[dict]:
    """Active pauses: [{profile, until_ts, reason, source, alert_id, created_at, until_local}]."""
    now = _naive_utc(now) or _utcnow()
    rows = conn.execute("SELECT %s FROM account_pauses WHERE until_ts > ? ORDER BY profile"
                        % ", ".join(_PAUSE_COLS), [now]).fetchall()
    out = []
    for r in rows:
        d = dict(zip(_PAUSE_COLS, r))
        d["until_local"] = _local(d["until_ts"]).strftime("%Y-%m-%d %H:%M %Z")
        out.append(d)
    return out


def _expire_pauses(conn, now: datetime) -> list[str]:
    with _LOCK:
        rows = conn.execute("DELETE FROM account_pauses WHERE until_ts <= ? RETURNING profile, alert_id",
                            [now]).fetchall()
        for _, alert_id in rows:
            _resolve_alert(conn, alert_id, now)
    return [r[0] for r in rows]


def _budget_tokens(conn, profile: str, start: datetime) -> int:
    row = conn.execute("SELECT coalesce(sum(input_tokens + output_tokens + cache_write_tokens), 0) FROM usage "
                       "WHERE profile = ? AND ts >= ?", [profile, start]).fetchone()
    return int(row[0] or 0)


def budget_status(conn, cfg, now: datetime | None = None) -> dict:
    """{profile: {budget, used, since}} for accounts with a daily token budget."""
    now = _naive_utc(now) or _utcnow()
    budgets = getattr(cfg, "dispatch_daily_token_budget", None) or {}
    midnight = _from_local(_local(now).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0))
    out = {}
    for prof, limit in budgets.items():
        try:
            limit = int(limit or 0)
        except (TypeError, ValueError):
            continue
        if limit > 0:
            out[prof] = {"budget": limit, "used": _budget_tokens(conn, prof, midnight), "since": midnight}
    return out


def _budget_check(conn, cfg, now: datetime, out: dict) -> None:
    status = budget_status(conn, cfg, now)
    paused = [r[0] for r in conn.execute("SELECT profile FROM account_pauses WHERE source = 'budget'").fetchall()]
    for prof in dict.fromkeys(dispatch.dispatch_ids(cfg) + paused):
        cur = _active_pause(conn, prof, now)
        st = status.get(prof)
        if st and st["used"] >= st["budget"]:
            nxt = _from_local(_local(now).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
                              + timedelta(days=1))
            _pause(conn, prof, nxt, "%s of the %s-token daily budget used today (input + output + cache-write "
                   "tokens since local midnight)" % (_tok(st["used"]), _tok(st["budget"])),
                   source="budget", now=now, out=out)
        elif cur and cur["source"] == "budget":     # budget raised or removed: lift it
            unpause(conn, prof, now)


def _tok(n) -> str:
    n = int(n or 0)
    return "%.1fM" % (n / 1e6) if n >= 1_000_000 else ("%.0fk" % (n / 1e3) if n >= 1000 else str(n))


# --------------------------------------------------------------------------------------
# usage limits
# --------------------------------------------------------------------------------------
_LIMIT_RE = re.compile(r"(?:hit|reached)\s+your\s+[\w .'-]{0,40}?limit|usage limit|rate limit|out of (?:usage )?"
                       r"credits|spend limit|quota", re.I)
_RESET_NOTE_RE = re.compile(r"available again|limit has reset|usage limit has reset|auto_resume_fired|"
                            r"quota_auto_resume_fired|limit_reset", re.I)
_RESETS_RE = re.compile(r"resets\s+(?:at\s+)?(?:(?P<mon>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2}),?\s+(?:at\s+)?)?"
                        r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm)?(?:\s*\((?P<tz>[^)]+)\))?", re.I)
_EPOCH_RE = re.compile(r"limit reached\|(\d{9,13})", re.I)


def is_limit_text(text) -> bool:
    return bool(text) and bool(_LIMIT_RE.search(str(text))) and not _RESET_NOTE_RE.search(str(text))


def _zone(name: str | None):
    if name:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(name.strip())
        except Exception:       # noqa: BLE001 - no tz database on Windows: the PC's own zone
            pass
    return LOCAL_TZ


def parse_reset(text, now: datetime | None = None) -> datetime | None:
    """The reset time in a limit message ("resets 4:30pm (Europe/London)", "resets Nov 9,
    1pm (...)", "usage limit reached|<epoch>") as naive UTC; None when there is none."""
    now = now or _utcnow()
    s = str(text or "")
    m = _EPOCH_RE.search(s)
    if m:
        return _ts(int(m.group(1)))
    m = _RESETS_RE.search(s)
    if not m or (m.group("m") is None and m.group("ap") is None and m.group("mon") is None):
        return None
    h, mi, ap = int(m.group("h")), int(m.group("m") or 0), (m.group("ap") or "").lower()
    if ap:
        if not 1 <= h <= 12:
            return None
        h = (h % 12) + (12 if ap == "pm" else 0)
    if h > 23 or mi > 59:
        return None
    tz = _zone(m.group("tz"))
    aware_now = now.replace(tzinfo=timezone.utc)
    loc_now = (aware_now.astimezone(tz) if tz is not None else aware_now.astimezone())
    if m.group("mon"):
        mon = _MON.get(m.group("mon")[:3].lower())
        if not mon:
            return None
        try:
            cand = loc_now.replace(month=mon, day=int(m.group("day")), hour=h, minute=mi, second=0, microsecond=0)
        except ValueError:
            return None
        if cand < loc_now - timedelta(days=1):
            try:
                cand = cand.replace(year=cand.year + 1)
            except ValueError:
                return None
    else:
        cand = loc_now.replace(hour=h, minute=mi, second=0, microsecond=0)
        if cand <= loc_now:
            cand += timedelta(days=1)
    if tz is None:      # rebuild through the local zone so DST is right
        return _from_local(cand.replace(tzinfo=None))
    return _naive_utc(cand)


def _record_limit(rec: dict) -> datetime | None:
    q = rec.get("quotaLimits") if isinstance(rec.get("quotaLimits"), dict) else {}
    return _ts(q.get("resetsAt")) or _ts(q.get("overageResetsAt"))


def _transcript_reset(path, now: datetime) -> datetime | None:
    """quotaLimits.resetsAt of the newest usage-limit API error record in a transcript (last 30 min)."""
    for rec in reversed(_tail_records(path, 256 * 1024)):
        if rec.get("isApiErrorMessage"):
            ts = _ts(rec.get("timestamp"))
            if ts and abs((now - ts).total_seconds()) > 1800:
                return None
            return _record_limit(rec)
    return None


def limit_from_hook(hook: dict, now: datetime | None = None) -> dict | None:
    """A usage-limit signal in a hook event: {until (naive UTC or None), reason}; None if it isn't one."""
    now = now or _utcnow()
    event = hook.get("hook_event_name") or hook.get("event")
    parts = [hook.get(k) for k in ("error", "error_details", "error_message", "last_assistant_message", "message",
                                   "title", "reason")]
    text = " · ".join(str(p) for p in parts if isinstance(p, str) and p.strip())
    if event == "StopFailure":
        err = str(hook.get("error") or "").lower()
        limit = err == "rate_limit" or (err in ("", "unknown") and is_limit_text(text))
    elif event == "Notification":
        nt = str(hook.get("notification_type") or "").lower()
        if nt in hubalerts.NEEDS_YOU or _RESET_NOTE_RE.search(nt + " " + text):
            return None
        limit = (("quota" in nt or "limit" in nt) and "near" not in nt) or is_limit_text(text)
    else:
        return None
    if not limit:
        return None
    until = None
    for k in ("resets_at", "resetsAt", "reset_at", "resetAt"):
        until = until or _ts(hook.get(k))
    if until is None and hook.get("transcript_path"):
        until = _transcript_reset(hook["transcript_path"], now)
    until = until or parse_reset(text, now)
    if until is not None and not (now - timedelta(minutes=1) < until <= now + MAX_PAUSE):
        until = None
    msg = hook.get("last_assistant_message") or hook.get("error_details") or hook.get("message") or text
    return {"until": until, "reason": _one(msg or "usage limit (%s)" % (hook.get("error") or event), 300)}


def is_reset_note(hook: dict) -> bool:
    if (hook.get("hook_event_name") or hook.get("event")) != "Notification":
        return False
    return bool(_RESET_NOTE_RE.search("%s %s" % (hook.get("notification_type") or "", hook.get("message") or "")))


# --------------------------------------------------------------------------------------
# signals about a job's session
# --------------------------------------------------------------------------------------
def _tail_records(path, nbytes: int = TAIL_BYTES) -> list[dict]:
    try:
        with open(hubconfig.long_path(path), "rb") as fh:       # a deep folder: past MAX_PATH
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - nbytes)
            fh.seek(start)
            data = fh.read()
    except OSError:
        return []
    lines = data.split(b"\n")
    if start > 0:
        lines = lines[1:]
    out = []
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        if isinstance(d, dict):
            out.append(d)
    return out


def _texts(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text") or "" for b in content if isinstance(b, dict) and b.get("type") == "text").strip()
    return ""


def _transcript(prof, job: dict) -> Path | None:
    key = (job["profile"], job["session_id"])
    p = _tpaths.get(key)
    if p is not None and p.is_file():
        return p
    p = dispatch.find_transcript(prof, job["session_id"])
    if p is not None:
        _tpaths[key] = p
    return p


def _transcript_events(path, since: datetime) -> list:
    ev = []
    for rec in _tail_records(path):
        if rec.get("isSidechain"):
            continue
        ts = _ts(rec.get("timestamp"))
        if ts is None or ts < since:
            continue
        typ = rec.get("type")
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        if typ == "user" and not rec.get("isMeta") and not rec.get("isCompactSummary"):
            c = msg.get("content")
            if isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
                continue
            text = _texts(c)
            if text and not text.lstrip().startswith(("<command-", "<local-command")):
                ev.append((ts, "activity", None))
        elif typ == "assistant":
            text = _texts(msg.get("content"))
            if rec.get("isApiErrorMessage"):
                if str(rec.get("error") or "").lower() == "rate_limit" or is_limit_text(text):
                    ev.append((ts, "limit", {"until": _record_limit(rec) or parse_reset(text, ts),
                                             "reason": _one(text or "usage limit", 300)}))
                else:
                    ev.append((ts, "failure", _one(text or rec.get("error") or "API error", 500)))
            elif text:
                ev.append((ts, "text", {"text": text, "final": msg.get("stop_reason") in ("end_turn", "stop_sequence")}))
        elif typ == "system" and rec.get("subtype") == "turn_duration":
            ev.append((ts, "done", None))
    return ev


def _hook_events(conn, job: dict, since: datetime) -> list:
    ev = []
    rows = conn.execute("SELECT ts, event, notification_type, message, data FROM hook_events WHERE profile = ? AND "
                        "session_id = ? AND ts >= ? ORDER BY id", [job["profile"], job["session_id"], since]).fetchall()
    for ts, event, ntype, message, data in rows:
        try:
            hook = json.loads(data) if data else {}
        except ValueError:
            hook = {}
        if not isinstance(hook, dict):
            hook = {}
        hook.setdefault("hook_event_name", event)
        hook.setdefault("notification_type", ntype)
        hook.setdefault("message", message)
        ev.extend(_hook_to_events(hook, ts))
    return ev


def _hook_to_events(hook: dict, ts: datetime) -> list:
    event = hook.get("hook_event_name") or hook.get("event")
    if event == "UserPromptSubmit":
        return [(ts, "activity", None)]
    if event == "Stop":
        text = hook.get("last_assistant_message")
        return ([(ts, "text", {"text": text, "final": True})] if isinstance(text, str) and text.strip() else []) + \
            [(ts, "done", None)]
    if event == "StopFailure":
        lim = limit_from_hook(hook, ts)
        if lim:
            return [(ts, "limit", lim)]
        err = hook.get("error_details") or hook.get("last_assistant_message") or hook.get("error") or "turn failed"
        kind = hook.get("error")
        return [(ts, "failure", _one("%s%s" % ("%s: " % kind if kind and kind not in str(err) else "", err), 500))]
    if event == "SessionEnd":
        return [(ts, "ended", "the session ended (%s)" % (hook.get("reason") or hook.get("error") or "no reason"))]
    if event == "Notification":
        lim = limit_from_hook(hook, ts)
        if lim:
            return [(ts, "limit", lim)]
        if hook.get("notification_type") in hubalerts.NEEDS_YOU:
            return [(ts, "waiting", _one(hook.get("message") or hubalerts.NEEDS_YOU[hook["notification_type"]], 200))]
    return []


def _bg_events(prof, job: dict, since: datetime) -> tuple[list, bool]:
    """Events from the background service's timeline, and whether it says the session stopped."""
    ev, stopped = [], False
    d = Path(prof.config_dir) / "jobs" / str(job["bg_id"])
    for rec in _tail_records(d / "timeline.jsonl", 256 * 1024):
        ts = _ts(rec.get("at"))
        if ts is None or ts < since:
            continue
        state, detail, text = rec.get("state"), rec.get("detail"), rec.get("text")
        if state == "done":
            if isinstance(text, str) and text.strip():
                ev.append((ts, "text", {"text": text, "final": True}))
            ev.append((ts, "done", None))
        elif state == "blocked":
            msg = " · ".join(str(x) for x in (detail, text) if x)
            if is_limit_text(msg):
                ev.append((ts, "limit", {"until": parse_reset(msg, ts), "reason": _one(detail or text, 300)}))
            else:
                ev.append((ts, "waiting", _one("needs input: %s" % (detail or text or "blocked"), 200)))
    try:
        with open(d / "state.json", encoding="utf-8") as fh:
            st = json.load(fh)
        if isinstance(st, dict) and st.get("state") == "stopped" and st.get("sessionId") in (None, job["session_id"]):
            upd = _ts(st.get("updatedAt"))
            stopped = upd is None or upd >= since
    except (OSError, ValueError):
        pass
    return ev, stopped


def _alive(prof, job: dict) -> bool:
    """Is the job's session process running (a background one may be parked: not running, not ended)?"""
    from . import roster
    if job.get("mode") == "headless" and job.get("pid"):
        return roster.pid_alive(job["pid"])
    for f in roster.read_session_files(prof):
        if f.get("sessionId") == job["session_id"] or (job.get("bg_id") and f.get("jobId") == job["bg_id"]):
            if roster.pid_alive(f.get("pid"), f.get("procStart")):
                return True
    return False


def _signals(conn, prof, job: dict, now: datetime, extra: list | None = None) -> dict:
    """What the job's session did since the job (re)started: {state: done|failure|limit|None,
    result, error, limit, ended, waiting, alive}. The first finished turn wins; a usage limit
    holds until new activity or new output follows it."""
    since = (job.get("started_at") or now) - SINCE_SLACK
    events: list = []
    tpath = None
    if job.get("session_id"):
        events += [(ts, 0, k, v) for ts, k, v in _hook_events(conn, job, since)]
        tpath = _transcript(prof, job) if prof is not None else None
        if tpath is not None:
            events += [(ts, 1, k, v) for ts, k, v in _transcript_events(tpath, since)]
    stopped = False
    if job.get("bg_id") and prof is not None:
        bev, stopped = _bg_events(prof, job, since)
        events += [(ts, 2, k, v) for ts, k, v in bev]
    events += [(ts, 3, k, v) for ts, k, v in (extra or [])]
    events.sort(key=lambda e: (e[0], e[1]))
    out = {"state": None, "result": None, "error": None, "limit": None, "ended": None, "waiting": None,
           "alive": None, "transcript": tpath}
    last_text, final_after = None, False
    limit_ts, text_after_limit = None, False
    cont = job.get("continued_at")
    for ts, _, kind, val in events:
        if limit_ts is not None and cont and cont > limit_ts and ts >= cont:
            limit_ts, out["limit"] = None, None     # the hub continued it after this limit
        if kind == "activity":
            out["ended"], out["waiting"], final_after = None, None, False
            if limit_ts is not None:
                limit_ts, out["limit"] = None, None
        elif kind == "text":
            last_text, final_after = val["text"], bool(val.get("final"))
            if limit_ts is not None:
                text_after_limit = True
        elif kind == "done":
            if limit_ts is not None and not text_after_limit:
                continue                            # the turn that hit the limit ended
            out.update(state="done", result=last_text)
            return out
        elif kind == "failure":
            out.update(state="failure", error=val)
            return out
        elif kind == "limit":
            limit_ts, text_after_limit = ts, False
            out["limit"] = dict(val, ts=ts)
        elif kind == "ended":
            out["ended"] = val
        elif kind == "waiting":
            out["waiting"] = val
    if out["limit"] is not None:
        out["state"] = "limit"
        return out
    if job.get("mode") == "headless" and job.get("pid") and prof is not None:
        out["alive"] = _alive(prof, job)
        if not out["alive"]:
            if final_after and last_text:           # -p sessions may not write turn_duration
                out.update(state="done", result=last_text)
                return out
            out["ended"] = out["ended"] or "the headless session's process exited"
    if stopped and not out["ended"]:
        out["ended"] = "the background session was stopped"
    return out


# --------------------------------------------------------------------------------------
# transitions
# --------------------------------------------------------------------------------------
def _backoff(attempt: int) -> timedelta:
    return timedelta(seconds=min(BACKOFF_MAX_S, BACKOFF_BASE_S * (2 ** max(0, attempt - 1))))


def _attempt_failed(conn, cfg, job: dict, error: str, now: datetime, out: dict, *, stop: bool = False) -> None:
    if stop:
        res = _stop(job, cfg)
        if res.get("ok"):
            _set(conn, job["id"], now, stopped_at=now)
    _finish_task(conn, job, "failed", now, error)
    sid = job.get("session_id")
    err = _clip("attempt %d%s: %s" % (job["attempts"] or 1, " (session %s)" % sid[:8] if sid else "", error),
                RESULT_MAX)
    if (job["attempts"] or 0) <= (job["retries"] or 0):
        at = now + _backoff(job["attempts"] or 1)
        _set(conn, job["id"], now, status="queued", not_before=at, error=err, limited_at=None,
             waiting_reason="retry %d of %d at %s UTC" % (job["attempts"], job["retries"], _hm(at)))
        out.setdefault("retrying", []).append(job["id"])
        log.info("jobs: #%s attempt %s failed, retrying at %s: %s", job["id"], job["attempts"], at, _one(error, 200))
        return
    _set(conn, job["id"], now, status="failed", finished_at=now, error=err, waiting_reason=None, limited_at=None)
    out.setdefault("failed", []).append(job["id"])
    log.info("jobs: #%s failed: %s", job["id"], _one(error, 200))
    if job.get("notify", True):
        _alert(conn, job, "job_failed", True, "Job #%d failed: %s" % (job["id"], _title(job)), err, job["cwd"],
               "job:%d" % job["id"], out=out)
    _schedule_next(conn, job, now, out)


def _done(conn, cfg, job: dict, result, now: datetime, out: dict) -> None:
    result = _clip(result, RESULT_MAX)
    _set(conn, job["id"], now, status="done", finished_at=now, result=result, waiting_reason=None, limited_at=None)
    _finish_task(conn, job, "done", now, result)
    _resolve_job_alerts(conn, job["id"], now)
    out.setdefault("done", []).append(job["id"])
    log.info("jobs: #%s done", job["id"])
    if not job.get("keep_alive", True) and job.get("mode") != "headless":
        res = _stop(job, cfg)
        if res.get("ok"):
            _set(conn, job["id"], now, stopped_at=now)
    if job.get("notify", True):
        _alert(conn, job, "job_done", False, "Job #%d done: %s" % (job["id"], _title(job)),
               _one(result or "(no reply text)", 600), job["cwd"], job.get("session_id"), out=out)
    _schedule_next(conn, job, now, out)


def _schedule_next(conn, job: dict, now: datetime, out: dict) -> dict | None:
    if not job.get("recurrence"):
        return None
    try:
        rec = parse_recurrence(job["recurrence"])
    except JobError:
        return None
    series = job.get("series_id") or job["id"]
    if conn.execute("SELECT 1 FROM jobs WHERE series_id = ? AND id <> ? AND status IN (SELECT unnest(?::VARCHAR[]))",
                    [series, job["id"], list(OPEN)]).fetchone():
        return None
    nxt = next_run(rec, now, anchor=job.get("not_before") or job.get("created_at"))
    jid = conn.execute(
        "INSERT INTO jobs(series_id, created_at, updated_at, created_by, title, prompt, profile, cwd, model, priority, "
        "not_before, recurrence, max_runtime_min, retries, attempts, keep_alive, notify, status, continues) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 'queued', 0) RETURNING id",
        [series, now, now, job.get("created_by"), job.get("title"), job["prompt"], job["profile"], job["cwd"],
         job.get("model"), job.get("priority") or 0, nxt, job["recurrence"], job.get("max_runtime_min"),
         job.get("retries") or 0, job.get("keep_alive", True), job.get("notify", True)]).fetchone()[0]
    out.setdefault("scheduled", []).append(jid)
    return get(conn, jid)


def _limited(conn, cfg, prof, job: dict, sig: dict, now: datetime, out: dict) -> None:
    lim = sig["limit"]
    until = lim.get("until") or (lim["ts"] + DEFAULT_PAUSE)
    _renew(conn, job, now)                  # it keeps its folder while it waits
    seen = job.get("limited_at")            # the same limit seen through another source is a few s apart
    if seen is None or abs((seen - lim["ts"]).total_seconds()) > 120:   # new: note it and pause (once)
        _set(conn, job["id"], now, limited_at=lim["ts"],
             waiting_reason=_one("usage limit until %s: %s" % (_local(until).strftime("%a %H:%M local"),
                                                                lim.get("reason") or ""), 300))
        job = get(conn, job["id"])
        if until > now:
            _pause(conn, job["profile"], until, lim.get("reason") or "usage limit", source="usage_limit", now=now,
                   out=out)
    if _active_pause(conn, job["profile"], now) or now < max(until, lim["ts"]) + LIMIT_GRACE:
        return
    if job.get("continued_at") and job["continued_at"] > lim["ts"] and now - job["continued_at"] < CONTINUE_WAIT:
        return
    if (job.get("continues") or 0) >= MAX_CONTINUES:
        _attempt_failed(conn, cfg, job, "stopped by usage limits %d times" % (MAX_CONTINUES + 1), now, out)
        return
    _continue(conn, cfg, prof, job, sig, now, out)


def _continue(conn, cfg, prof, job: dict, sig: dict, now: datetime, out: dict) -> None:
    """The limit has reset and the session didn't go on by itself: message it, or resume it."""
    from . import messaging
    detail = None
    alive = sig["alive"] if sig.get("alive") is not None else _alive(prof, job)
    if alive:
        try:
            res = messaging.send(conn, job["profile"], job["session_id"], CONTINUE_TEXT)
        except Exception as e:      # noqa: BLE001
            res = {"ok": False, "detail": "%s: %s" % (type(e).__name__, e)}
        if res.get("ok"):
            _set(conn, job["id"], now, continued_at=now, continues=(job.get("continues") or 0) + 1,
                 waiting_reason="continued after the usage limit reset")
            out.setdefault("continued", []).append(job["id"])
            return
        detail = res.get("detail")
    else:
        try:
            res = dispatch.resume(conn, job["profile"], job["session_id"], CONTINUE_TEXT, cfg=cfg, check_live=False)
        except Exception as e:      # noqa: BLE001 - DispatchError and CLI trouble
            res = {"ok": False, "detail": "%s: %s" % (type(e).__name__, e)}
        if res.get("ok"):
            sid = res.get("session_id") or job["session_id"]
            _handover(conn, job, sid)
            _set(conn, job["id"], now, continued_at=now, continues=(job.get("continues") or 0) + 1,
                 session_id=sid, bg_id=res.get("bg_id") or (job["bg_id"] if sid == job["session_id"] else None),
                 pid=res.get("pid"), mode=res.get("mode") or job.get("mode"),
                 waiting_reason="resumed after the usage limit reset")
            out.setdefault("continued", []).append(job["id"])
            return
        detail = res.get("detail")
    _attempt_failed(conn, cfg, job, "could not continue it after the usage limit reset: %s" % detail, now, out)


def _watch(conn, cfg, job: dict, now: datetime, out: dict, extra: list | None = None) -> None:
    prof = cfg.profile(job["profile"]) if cfg is not None else None
    if job["status"] == "starting":
        if job.get("started_at") and now - job["started_at"] > STARTING_STALE:
            _attempt_failed(conn, cfg, job, "the launch never reported back (was the hub restarted?)", now, out)
        return
    if not job.get("session_id") and job.get("bg_id") and prof is not None:
        sid = dispatch.resolve_session_id(prof, job["bg_id"], timeout=0)
        if sid:
            _handover(conn, job, sid)
            _set(conn, job["id"], now, session_id=sid)
            job = get(conn, job["id"])
    sig = _signals(conn, prof, job, now, extra)
    if sig["state"] == "done":
        _done(conn, cfg, job, sig["result"], now, out)
        return
    if sig["state"] == "failure":
        _attempt_failed(conn, cfg, job, sig["error"], now, out)
        return
    if sig["state"] == "limit":
        _limited(conn, cfg, prof, job, sig, now, out)
        return
    if sig["ended"]:
        _attempt_failed(conn, cfg, job, sig["ended"] + " before the job finished", now, out)
        return
    fields = {}
    if job.get("limited_at"):
        fields["limited_at"] = None
    want = sig["waiting"] or (job["waiting_reason"] if (job.get("waiting_reason") or "").startswith(
        ("continued", "resumed")) else None)
    if (job.get("waiting_reason") or None) != want:
        fields["waiting_reason"] = want
    if fields:
        _set(conn, job["id"], now, **fields)
    if job.get("max_runtime_min") and job.get("started_at"):
        t0 = max(job["started_at"], job.get("continued_at") or job["started_at"])
        if now - t0 > timedelta(minutes=job["max_runtime_min"]):
            out.setdefault("timed_out", []).append(job["id"])
            _attempt_failed(conn, cfg, job, "ran longer than max_runtime_min (%d min); the session was stopped"
                            % job["max_runtime_min"], now, out, stop=True)
            return
    _renew(conn, job, now)


def _launch(conn, cfg, job: dict, now: datetime, out: dict) -> bool:
    """Start one claimed job (marked starting). True when a session started."""
    name = _one("#%d %s" % (job["id"], _title(job)), 60)
    try:
        res = dispatch.launch(job["profile"], job["cwd"], job["prompt"], name=name, model=job.get("model"), cfg=cfg)
    except dispatch.DispatchError as e:
        res = {"ok": False, "detail": str(e)}
    except Exception as e:      # noqa: BLE001 - a CLI or OS problem: this attempt failed
        res = {"ok": False, "detail": "%s: %s" % (type(e).__name__, e)}
    with _LOCK:
        cur = get(conn, job["id"])
        if not res.get("ok"):
            if cur and cur["status"] == "starting":
                _attempt_failed(conn, cfg, cur, "could not start a session: %s" % (res.get("detail") or "?"), now, out)
            return False
        sid = res.get("session_id")
        fields = dict(mode=res.get("mode"), session_id=sid, bg_id=res.get("bg_id"), pid=res.get("pid"))
        if cur and cur["status"] == "starting":
            fields["status"] = "running"
        elif cur and cur["status"] == "cancelled":     # cancelled while it was starting: don't leave it running
            stop = _stop(dict(cur, **fields), cfg)
            if stop.get("ok"):
                fields["stopped_at"] = now
        _set(conn, job["id"], now, **fields)
        if sid:
            _handover(conn, dict(job, session_id=None), sid)
        out.setdefault("started", []).append(job["id"])
        log.info("jobs: #%s started on %s (%s, session %s)", job["id"], job["profile"], res.get("mode"),
                 (sid or res.get("bg_id") or "?")[:8])
        return True


def _set_waiting(conn, job: dict, why: str | None, now: datetime, out: dict) -> None:
    if (job.get("waiting_reason") or None) != why:
        _set(conn, job["id"], now, waiting_reason=why)
    if why:
        out.setdefault("waiting", {})[job["id"]] = why


def _room(out: dict) -> int:
    try:
        rec = capacity.recommend()
    except Exception as e:      # noqa: BLE001 - can't measure: start one at a time
        out["capacity"] = {"level": "unknown", "error": "%s: %s" % (type(e).__name__, e)}
        return 1
    out["capacity"] = {k: rec.get(k) for k in ("level", "recommended_additional_sessions", "available_gb")}
    room = rec.get("recommended_additional_sessions")
    if rec.get("level") == "critical":
        return 0
    if room is None:                        # can't tell: start one at a time
        return 1
    try:
        return max(0, int(room) - HEADROOM)
    except (TypeError, ValueError):
        return 0


def _start_ready(conn, cfg, now: datetime, out: dict) -> None:
    ready = _fetch(conn, "status = 'queued' AND coalesce(not_before, created_at) <= ?", [now],
                   "priority DESC, created_at, id")
    if not ready:
        return
    if not getattr(cfg, "dispatch_enabled", True):
        for job in ready:
            _set_waiting(conn, job, "the dispatcher is turned off (config dispatch_enabled)", now, out)
        return
    room = None
    for job in ready:
        p = _active_pause(conn, job["profile"], now)
        if p:
            _set_waiting(conn, job, _one("%s paused until %s: %s" % (
                job["profile"], _local(p["until_ts"]).strftime("%a %H:%M local"), p["reason"] or p["source"]), 300),
                now, out)
            continue
        if room is None:
            room = _room(out)
        if room <= 0:
            cap = out.get("capacity") or {}
            _set_waiting(conn, job, "not enough free memory for another session (capacity %s; one session's worth "
                         "is kept spare)" % (cap.get("level") or "unknown"), now, out)
            continue
        with _LOCK:
            cur = get(conn, job["id"])
            if not cur or cur["status"] != "queued":
                continue
            ok, why, tid = _claim(conn, cur, now)
            if tid != cur.get("task_id"):
                _set(conn, cur["id"], now, task_id=tid)
                cur["task_id"] = tid
            if not ok:
                _set_waiting(conn, cur, why, now, out)
                continue
            _set(conn, cur["id"], now, status="starting", started_at=now, attempts=(cur["attempts"] or 0) + 1,
                 waiting_reason=None, session_id=None, bg_id=None, pid=None, mode=None, finished_at=None,
                 stopped_at=None, continued_at=None, limited_at=None, continues=0, result=None)
            cur = get(conn, cur["id"])
        if _launch(conn, cfg, cur, now, out):
            room -= 1


# --------------------------------------------------------------------------------------
# the runner
# --------------------------------------------------------------------------------------
def tick(conn, cfg, now: datetime | None = None) -> dict:
    """One runner pass (see the module docstring). Returns what it did: {started, done, failed,
    retrying, timed_out, continued, scheduled, waiting {job id: why}, paused, unpaused, capacity,
    alerts (new alert rows, for the event bus)}."""
    global _last_cfg
    now = _naive_utc(now) or _utcnow()
    _last_cfg = cfg
    out: dict = {"now": now}
    with _TICK:
        unpaused = _expire_pauses(conn, now)
        if unpaused:
            out["unpaused"] = unpaused
        try:
            _budget_check(conn, cfg, now, out)
        except Exception as e:      # noqa: BLE001 - a budget problem never stops the queue
            log.warning("jobs: budget check failed: %s: %s", type(e).__name__, e)
        for job in _fetch(conn, "status IN ('starting', 'running')", [], "id"):
            with _LOCK:
                cur = get(conn, job["id"])
                if cur and cur["status"] in ACTIVE:
                    try:
                        _watch(conn, cfg, cur, now, out)
                    except Exception as e:      # noqa: BLE001 - one bad job never stops the others
                        log.warning("jobs: watching #%s failed: %s: %s", job["id"], type(e).__name__, e)
                        out.setdefault("errors", []).append("#%s: %s: %s" % (job["id"], type(e).__name__, e))
        _start_ready(conn, cfg, now, out)
    return out


def run_forever(get_conn, stop_event, cfg, interval_s: float = 30, *, publish=None) -> None:
    """Thread target: tick every interval_s (sooner after wake() or a kick of stop_event) until
    stop_event is set. Never raises; errors are logged. `cfg` may be a config object or a
    callable returning one; `publish(kind, payload)` (optional) gets new alerts ('alert') and a
    'jobs' event whenever a pass changed something."""
    log.info("jobs: runner started (every %ss)", interval_s)
    last_err = None
    while not stop_event.is_set():
        conn = None
        try:
            c = cfg() if callable(cfg) and not hasattr(cfg, "profile") else cfg
            conn = get_conn()
            res = tick(conn, c)
            last_err = None
            if publish is not None:
                for a in res.get("alerts") or []:
                    publish("alert", a)
                changed = {k: res[k] for k in ("started", "done", "failed", "retrying", "timed_out", "continued",
                                               "scheduled", "paused", "unpaused") if res.get(k)}
                if changed:
                    publish("jobs", changed)
        except Exception as e:      # noqa: BLE001 - never let the runner die
            msg = "%s: %s" % (type(e).__name__, str(e)[:300])
            if msg != last_err:
                log.warning("jobs: runner pass failed: %s", msg)
            last_err = msg
            try:
                if conn is not None:
                    conn.execute("ROLLBACK")
            except Exception:       # noqa: BLE001
                pass
        _sleep(stop_event, interval_s)
    log.info("jobs: runner stopped")


def _sleep(stop_event, interval_s: float) -> None:
    deadline = time.monotonic() + max(0.05, float(interval_s))
    while not stop_event.is_set():
        left = deadline - time.monotonic()
        if left <= 0:
            return
        if _WAKE.is_set():
            _WAKE.clear()
            return
        step = min(1.0, left)
        t0 = time.monotonic()
        if stop_event.wait(step):
            return
        if time.monotonic() - t0 < step * 0.5:      # an event that returns early when kicked
            return


# --------------------------------------------------------------------------------------
# hooks
# --------------------------------------------------------------------------------------
def on_hook_event(conn, profile: str, hook: dict, *, cfg=None, now: datetime | None = None) -> None:
    """The server calls this for every hook event, after recording it. Usage limits from any
    session pause the account (a 'limit available again' notification lifts that pause); events
    of a job's session update the job at once. Raises only a DuckDB write conflict (so the
    caller's retry runs it again); anything else is logged. Idempotent."""
    try:
        if not isinstance(hook, dict):
            return
        now = _naive_utc(now) or _utcnow()
        cfg = _cfg(cfg)
        ours = dispatch.dispatchable(profile, cfg)      # only accounts the hub starts jobs on are paused
        lim = limit_from_hook(hook, now) if ours else None
        if lim:
            _pause(conn, profile, lim["until"] or now + DEFAULT_PAUSE, lim["reason"], source="usage_limit", now=now)
        elif ours and is_reset_note(hook):
            cur = _pause_row(conn, profile)
            if cur and cur["source"] == "usage_limit":
                unpause(conn, profile, now)
        sid = hook.get("session_id")
        if not sid:
            return
        job_rows = _fetch(conn, "profile = ? AND session_id = ? AND status IN ('starting', 'running')", [profile, sid])
        if not job_rows:
            return
        out: dict = {}
        with _LOCK:
            job = get(conn, job_rows[0]["id"])
            if job and job["status"] in ACTIVE:
                _watch(conn, cfg, job, now, out, extra=_hook_to_events(hook, now))
    except Exception as e:      # noqa: BLE001
        if "TransactionException" in type(e).__name__ or "conflict" in str(e).lower():
            raise                   # a DuckDB write conflict: the server's write() retries the event
        log.warning("jobs: hook %s for %s failed: %s: %s", (hook or {}).get("hook_event_name"), profile,
                    type(e).__name__, str(e)[:300])


# --------------------------------------------------------------------------------------
# digest and NEEDS YOU
# --------------------------------------------------------------------------------------
def _job_line(j: dict, now: datetime) -> str:
    return '#%d %s "%s"' % (j["id"], j["profile"], _one(_title(j), 60))


def digest_section(conn, since) -> str:
    """The digest's Dispatcher section: counts, paused accounts, running jobs, jobs finished in
    the window and the queue. "" when there is nothing to say. Times UTC."""
    now = _utcnow()
    start = hubalerts.parse_since(since, "1h") if not isinstance(since, datetime) else _naive_utc(since)
    open_jobs = _fetch(conn, "status IN ('queued', 'starting', 'running')", [], "priority DESC, created_at, id")
    fin = _fetch(conn, "finished_at >= ? AND status IN ('done', 'failed', 'cancelled')", [start],
                 "finished_at DESC, id DESC", 50)
    started_n = conn.execute("SELECT count(*) FROM jobs WHERE started_at >= ?", [start]).fetchone()[0]
    ps = pauses(conn, now)
    if not open_jobs and not fin and not ps and not started_n:
        return ""
    running = [j for j in open_jobs if j["status"] in ACTIVE]
    queued = [j for j in open_jobs if j["status"] == "queued"]
    ready = [j for j in queued if (j["not_before"] or j["created_at"]) <= now]
    n = {s: sum(1 for j in fin if j["status"] == s) for s in FINISHED}
    out = ["== Dispatcher (times UTC, now %s) ==" % _hm(now),
           "  %d running, %d queued (%d ready, %d scheduled); in the window: %d started, %d done, %d failed%s" % (
               len(running), len(queued), len(ready), len(queued) - len(ready), started_n, n["done"], n["failed"],
               ", %d cancelled" % n["cancelled"] if n["cancelled"] else "")]
    for p in ps:
        out.append("  PAUSED %s until %s UTC (%s): %s" % (p["profile"], _hm(p["until_ts"]), p["source"],
                                                         _one(p["reason"], 140)))
    if running:
        out.append("  Running:")
        for j in running:
            line = "    %s since %s (%s)" % (_job_line(j, now), _hm(j["started_at"]),
                                            _dur(now - j["started_at"]) if j["started_at"] else "?")
            if j["session_id"]:
                line += " session %s" % j["session_id"][:8]
            out.append(line)
            if j["waiting_reason"]:
                out.append("      waiting: " + _one(j["waiting_reason"], 160))
    if fin:
        out.append("  Finished:")
        for j in fin[:15]:
            tag = {"done": "done", "failed": "FAILED", "cancelled": "cancelled"}[j["status"]]
            text = j["result"] if j["status"] == "done" else j["error"]
            out.append("    %s %s %s%s" % (_job_line(j, now), tag, _hm(j["finished_at"]),
                                           (" - " + _one(text, 140)) if text else ""))
    if queued:
        out.append("  Queued:")
        for j in queued[:15]:
            at = j["not_before"] or j["created_at"]
            when = "ready" if at <= now else "at %s" % (at.strftime("%m-%d %H:%M") if at - now > timedelta(hours=20)
                                                        else _hm(at))
            line = "    %s %s%s" % (_job_line(j, now), when, " (%s)" % j["recurrence"] if j["recurrence"] else "")
            if j["priority"]:
                line += " priority %d" % j["priority"]
            out.append(line)
            if j["waiting_reason"]:
                out.append("      waiting: " + _one(j["waiting_reason"], 160))
    return "\n".join(out) + "\n"


def needs_you(conn, now: datetime | None = None, *, include_alerted: bool = False) -> list[dict]:
    """Dispatcher items for NEEDS YOU: jobs that failed in the last 24 h, running jobs waiting for
    input, paused accounts. Items an open needs-you alert already covers (job_failed,
    usage_limit, token_budget ...) are left out unless include_alerted, so nothing shows twice.
    Item: {key, kind, what, needs, profile, job_id, title, session_id, cwd, since, alert_id}."""
    now = _naive_utc(now) or _utcnow()
    open_alerts = {}
    for aid, prof, sid, kind in conn.execute(
            "SELECT id, profile, session_id, kind FROM alerts WHERE needs_user AND acked_at IS NULL AND "
            "resolved_at IS NULL AND kind IN ('job_failed', 'usage_limit', 'token_budget', 'account_paused')").fetchall():
        open_alerts[(prof, sid, kind)] = aid
    acked = {r[0] for r in conn.execute(
        "SELECT session_id FROM alerts WHERE kind = 'job_failed' AND (acked_at IS NOT NULL OR resolved_at IS NOT NULL)"
    ).fetchall()}
    items = []
    for j in _fetch(conn, "status = 'failed' AND finished_at >= ?", [now - NEEDS_YOU_WINDOW], "finished_at DESC"):
        key = "job:%d" % j["id"]
        aid = open_alerts.get((j["profile"], key, "job_failed"))
        if (aid and not include_alerted) or (key in acked and not aid):
            continue
        items.append({"key": key + ":failed", "kind": "job_failed", "what": "Dispatcher job failed",
                      "needs": _one(j["error"] or "failed", 260), "profile": j["profile"], "job_id": j["id"],
                      "title": _title(j), "session_id": j["session_id"], "cwd": j["cwd"], "since": j["finished_at"],
                      "alert_id": aid})
    for j in _fetch(conn, "status IN ('starting', 'running') AND waiting_reason IS NOT NULL", [], "id"):
        if j["limited_at"] or (j["waiting_reason"] or "").startswith(("continued", "resumed")):
            continue
        items.append({"key": "job:%d:waiting" % j["id"], "kind": "job_waiting", "what": "Dispatcher job waiting",
                      "needs": _one(j["waiting_reason"], 260), "profile": j["profile"], "job_id": j["id"],
                      "title": _title(j), "session_id": j["session_id"], "cwd": j["cwd"],
                      "since": j["updated_at"], "alert_id": None})
    kinds = {"usage_limit": "usage_limit", "budget": "token_budget", "manual": "account_paused"}
    for p in pauses(conn, now):
        aid = open_alerts.get((p["profile"], None, kinds.get(p["source"], "account_paused")))
        if aid and not include_alerted:
            continue
        items.append({"key": "pause:%s" % p["profile"], "kind": "account_paused", "what": "Account paused",
                      "needs": _one("no new jobs until %s UTC: %s" % (p["until_ts"].strftime("%m-%d %H:%M"),
                                                                       p["reason"] or p["source"]), 260),
                      "profile": p["profile"], "job_id": None, "title": None, "session_id": None, "cwd": None,
                      "since": p["created_at"], "until": p["until_ts"], "source": p["source"], "alert_id": aid})
    return items
