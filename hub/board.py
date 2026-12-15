"""The coordination board: tasks and claims (leases) shared by every Claude session on this PC.

Sessions of different Claude accounts (and the Duets that drive them through separate Remote
Control sessions) work on the same machine and can't talk to each other. The board is how
they avoid stepping on each other:

    tasks   who is doing what (title, scope, status queued|active|blocked|done|failed|cancelled)
    claims  a lease on a shared resource; one active holder per resource

Resources (normalized keys):
    path:<abs path>   a folder or file: lower case, forward slashes, no trailing slash,
                      junctions/8.3 names resolved. A claim covers everything under it, so a
                      claim on a parent blocks a child and vice versa (siblings never clash).
    chrome            Claude in Chrome (the real, logged-in Chrome)
    heavy-job         a RAM-heavy job (see hub/capacity.py; one at a time)
    <name>:<value>    any other shared thing (`port:8081`, `db:orders`): exact match only

A lease lasts `ttl_minutes` (default 30, renewable). An expired lease is free. Claims are
released by their holder, when their task finishes, when the holder session ends (the
server calls `release_session` on a SessionEnd hook) and when the roster shows the holder's
process is gone (`sweep`, after a crash that sent no SessionEnd).

Atomicity: every claim-changing function runs under one module lock and in one DuckDB
transaction. The hub server is the DB's single writer, so the lock makes check-then-insert
atomic across its threads. Timestamps are naive UTC (hub/db.py convention).
"""
from __future__ import annotations

import os
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import db as hubdb

STATUSES = ("queued", "active", "blocked", "done", "failed", "cancelled")
OPEN_STATUSES = ("queued", "active", "blocked")
FINISHED = ("done", "failed", "cancelled")
DEFAULT_TTL_MIN = 30
MAX_TTL_MIN = 8 * 60
MAX_RESOURCES = 20
NAMED = {
    "chrome": "Claude in Chrome (real, logged-in Chrome)",
    "heavy-job": "RAM-heavy job (one at a time)",
}
_ALIASES = {
    "chrome": "chrome", "browser": "chrome", "claude-in-chrome": "chrome", "claude_in_chrome": "chrome",
    "heavy-job": "heavy-job", "heavy_job": "heavy-job", "heavyjob": "heavy-job", "heavy": "heavy-job",
}
_OPAQUE_RE = re.compile(r"^[a-z0-9][a-z0-9_.@+-]*:[^\s\"'<>|]{1,200}$")
_PATHISH_RE = re.compile(r"^(?:[a-zA-Z]:(?:[\\/]|$)|~(?:[\\/]|$)|\\\\|/|\.{1,2}(?:[\\/]|$)|%[A-Za-z_]+%|\$\{?env:|\$\{?home\b|file:)",
                         re.I)
_GLOB_RE = re.compile(r"[*?\[]")
HOME = str(Path(os.environ.get("USERPROFILE") or Path.home()))

_LOCK = threading.RLock()

_CLAIM_COLS = ("id", "resource", "kind", "holder_profile", "holder_session", "task_id", "purpose",
               "acquired_at", "renewed_at", "expires_at", "released_at", "release_reason")
_TASK_COLS = ("id", "created_at", "updated_at", "profile", "session_id", "title", "detail", "scope",
              "status", "result", "finished_at")


class BoardError(ValueError):
    """A bad request (unknown task, bad resource, not your claim ...): a 400, not a crash."""


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# --------------------------------------------------------------------------------------
# resource keys
# --------------------------------------------------------------------------------------
def norm_path(p: str, cwd: str | None = None) -> str:
    """An absolute Windows path, normalized for comparison: `c:/users/alex/code/x`.

    Accepts backslashes or slashes, `~`, %VAR% / $env:VAR, Git Bash `/c/...`, `file:///`,
    and (with `cwd`) relative paths. Junctions, symlinks and 8.3 names are resolved."""
    s = str(p or "").strip().strip('"').strip("'").strip()
    if not s:
        raise BoardError("empty path")
    s = re.sub(r"^file:/*", "", s, flags=re.I)
    s = re.sub(r"\$\{?env:([A-Za-z_][A-Za-z0-9_]*)\}?", r"%\1%", s, flags=re.I)
    s = re.sub(r"^\$\{?home\}?(?=[\\/]|$)", "~", s, flags=re.I)
    if s == "~" or s.startswith(("~/", "~\\")):
        s = HOME + s[1:]
    s = os.path.expandvars(s)
    m = re.match(r"^/(?:mnt/|cygdrive/)?([a-zA-Z])(/.*)?$", s)
    if m:
        s = m.group(1) + ":" + (m.group(2) or "/")
    if not re.match(r"^(?:[a-zA-Z]:[\\/]|\\\\|//)", s) and not re.match(r"^[a-zA-Z]:$", s):
        if s.startswith(("/", "\\")):        # rooted on the current drive
            s = os.path.splitdrive(HOME)[0] + s
        elif cwd:
            s = os.path.join(norm_path(cwd), s)
        else:
            raise BoardError("give an absolute path (got %r)" % str(p)[:200])
    if re.match(r"^[a-zA-Z]:$", s):
        s += "\\"
    s = os.path.normpath(s)
    if not _GLOB_RE.search(s) and not s.startswith(("\\\\", "//")):   # no network lookups
        try:
            s = os.path.realpath(s)
        except (OSError, ValueError):
            pass
    s = s.replace("\\", "/").lower()
    if s.startswith("//?/"):
        s = s[4:]
    s = s.rstrip("/")
    return s or "/"


_HOME_KEY: str | None = None


def _home_key() -> str:
    global _HOME_KEY
    if _HOME_KEY is None:
        _HOME_KEY = norm_path(HOME)
    return _HOME_KEY


def too_broad(path_key: str) -> bool:
    """A drive or share root, the home folder or an ancestor of it, or one of the big shared
    folders (Code, Downloads, Documents, Desktop, AppData). Claim the project folder instead."""
    p = path_key[5:] if path_key.startswith("path:") else path_key
    if re.match(r"^[a-z]:$", p) or (p.startswith("//") and p.count("/") <= 3):
        return True
    home = _home_key()
    if p == home or home.startswith(p + "/"):
        return True
    return p in {home + "/" + d for d in ("code", "downloads", "documents", "desktop", "appdata")}


def normalize_resource(value: str, cwd: str | None = None, *, allow_broad: bool = False) -> tuple[str, str]:
    """(key, kind) for a resource given as a path, `path:<path>`, a named resource (chrome,
    heavy-job and their aliases) or an opaque `name:value` key."""
    s = str(value or "").strip()
    if not s:
        raise BoardError("empty resource")
    low = s.lower()
    if low in _ALIASES:
        return _ALIASES[low], _ALIASES[low]
    if low.startswith("path:"):
        path = s[5:]
    elif _PATHISH_RE.match(s) or (("\\" in s or "/" in s) and not re.match(r"^[a-z0-9_.-]{2,}:", low)):
        path = s
    else:
        if not _OPAQUE_RE.match(low):
            raise BoardError("bad resource %r: use an absolute folder path, chrome, heavy-job or "
                             "name:value (e.g. port:8081)" % s[:100])
        return low, "other"
    key = "path:" + norm_path(path, cwd)
    if not allow_broad and too_broad(key):
        raise BoardError("%s is too broad to claim; claim the project folder you will change" % display(key))
    return key, "path"


def kind_of(key: str) -> str:
    if key.startswith("path:"):
        return "path"
    return key if key in NAMED else "other"


def display(key: str) -> str:
    """`path:c:/users/alex/code/x` -> `~/code/x` (other keys unchanged)."""
    if not key.startswith("path:"):
        return key
    p, home = key[5:], _home_key()
    if p == home or p.startswith(home + "/"):
        return "~" + p[len(home):]
    return p


def overlaps(a: str, b: str) -> bool:
    """Two claims clash: the same key, or one path is inside the other."""
    if a == b:
        return True
    if a.startswith("path:") and b.startswith("path:"):
        pa, pb = a[5:], b[5:]
        return pa.startswith(pb + "/") or pb.startswith(pa + "/")
    return False


def covers(outer: str, inner: str) -> bool:
    """`outer` is `inner` or a folder that contains it."""
    if outer == inner:
        return True
    return outer.startswith("path:") and inner.startswith("path:") and inner[5:].startswith(outer[5:] + "/")


def _norm_list(resources, cwd=None) -> list[tuple[str, str]]:
    if resources is None:
        return []
    if isinstance(resources, str):
        resources = [resources]
    out, seen = [], set()
    for r in resources:
        key, kind = normalize_resource(r, cwd)
        if key not in seen:
            seen.add(key)
            out.append((key, kind))
    if len(out) > MAX_RESOURCES:
        raise BoardError("at most %d resources per call" % MAX_RESOURCES)
    return out


def _ttl(ttl_minutes) -> timedelta:
    try:
        m = float(ttl_minutes if ttl_minutes is not None else DEFAULT_TTL_MIN)
    except (TypeError, ValueError):
        raise BoardError("ttl_minutes must be a number") from None
    if not 1 <= m <= MAX_TTL_MIN:
        raise BoardError("ttl_minutes must be between 1 and %d" % MAX_TTL_MIN)
    return timedelta(minutes=m)


def _clip(v, n):
    if v is None:
        return None
    v = str(v).strip()
    return v[:n] if v else None


# --------------------------------------------------------------------------------------
# rows
# --------------------------------------------------------------------------------------
def _claim_rows(conn, where: str, params: list) -> list[dict]:
    rows = conn.execute("SELECT %s FROM claims WHERE %s ORDER BY acquired_at, id"
                        % (", ".join(_CLAIM_COLS), where), params).fetchall()
    return [dict(zip(_CLAIM_COLS, r)) for r in rows]


def _active(conn, now) -> list[dict]:
    return _claim_rows(conn, "released_at IS NULL AND expires_at > ?", [now])


def _task(conn, task_id) -> dict | None:
    try:
        tid = int(task_id)
    except (TypeError, ValueError):
        raise BoardError("task_id must be a number") from None
    row = conn.execute("SELECT %s FROM tasks WHERE id = ?" % ", ".join(_TASK_COLS), [tid]).fetchone()
    return dict(zip(_TASK_COLS, row)) if row else None


def _expire(conn, now) -> int:
    return len(conn.execute(
        "UPDATE claims SET released_at = expires_at, release_reason = 'expired' "
        "WHERE released_at IS NULL AND expires_at <= ? RETURNING id", [now]).fetchall())


def _titles(conn, pairs) -> dict:
    """{(profile, session_id): display title} from the sessions table, else the roster name."""
    pairs = {(p, s) for p, s in pairs if s}
    if not pairs:
        return {}
    from .search import title_sql
    ps, ss = [p or "" for p, _ in pairs], [s for _, s in pairs]
    out = {}
    try:
        for p, s, t in conn.execute(
                "SELECT s.profile, s.session_id, %s FROM sessions s JOIN (SELECT unnest(?::VARCHAR[]) p, "
                "unnest(?::VARCHAR[]) sid) k ON s.profile = k.p AND s.session_id = k.sid" % title_sql("s"),
                [ps, ss]).fetchall():
            if t:
                out[(p, s)] = " ".join(str(t).replace("﻿", " ").split())
        for p, s, n in conn.execute(
                "SELECT r.profile, r.session_id, r.name FROM roster r JOIN (SELECT unnest(?::VARCHAR[]) p, "
                "unnest(?::VARCHAR[]) sid) k ON r.profile = k.p AND r.session_id = k.sid", [ps, ss]).fetchall():
            if n and (p, s) not in out:
                out[(p, s)] = " ".join(str(n).replace("﻿", " ").split())
    except Exception:       # noqa: BLE001 - titles are decoration; never fail a claim over them
        pass
    return out


def _enrich_claims(conn, claims: list[dict], now) -> list[dict]:
    if not claims:
        return claims
    titles = _titles(conn, [(c["holder_profile"], c["holder_session"]) for c in claims])
    tids = sorted({c["task_id"] for c in claims if c.get("task_id") is not None})
    task_titles = {}
    if tids:
        task_titles = dict(conn.execute("SELECT id, title FROM tasks WHERE id IN (SELECT unnest(?::BIGINT[]))",
                                        [tids]).fetchall())
    for c in claims:
        c["display"] = display(c["resource"])
        c["session_title"] = titles.get((c["holder_profile"], c["holder_session"]))
        c["task_title"] = task_titles.get(c.get("task_id"))
        c["active"] = c.get("released_at") is None and c["expires_at"] > now
        c["expires_in_s"] = int((c["expires_at"] - now).total_seconds()) if c["active"] else 0
    return claims


def _enrich_tasks(conn, tasks: list[dict]) -> list[dict]:
    titles = _titles(conn, [(t["profile"], t["session_id"]) for t in tasks])
    for t in tasks:
        t["scope"] = list(t.get("scope") or [])
        t["scope_display"] = [display(k) for k in t["scope"]]
        t["session_title"] = titles.get((t["profile"], t["session_id"]))
    return tasks


# --------------------------------------------------------------------------------------
# claims
# --------------------------------------------------------------------------------------
def _claim_tx(conn, keys, *, profile, session_id, purpose, task_id, ttl, now) -> dict:
    """Inside the lock and an open transaction: all-or-nothing claim of `keys`."""
    _expire(conn, now)
    active = _active(conn, now)
    mine = [c for c in active if c["holder_session"] == session_id]
    others = [c for c in active if c["holder_session"] != session_id]
    conflicts, renew_ids, new = [], [], []
    for key, kind in keys:
        clash = [c for c in others if overlaps(key, c["resource"])]
        if clash:
            for c in clash:
                if c["id"] not in {x["id"] for x in conflicts}:
                    conflicts.append(dict(c, requested=key))
            continue
        own = next((c for c in mine if covers(c["resource"], key)), None)
        if own is not None:
            if own["id"] not in renew_ids:
                renew_ids.append(own["id"])
        else:
            new.append((key, kind))
    if conflicts:
        return {"ok": False, "conflicts": conflicts}
    expires = now + ttl
    out = []
    for cid in renew_ids:
        row = conn.execute(
            "UPDATE claims SET expires_at = greatest(expires_at, ?), renewed_at = ?, "
            "task_id = coalesce(?, task_id), purpose = coalesce(?, purpose) WHERE id = ? RETURNING %s"
            % ", ".join(_CLAIM_COLS), [expires, now, task_id, purpose, cid]).fetchone()
        out.append(dict(zip(_CLAIM_COLS, row), renewed=True))
    for key, kind in new:
        row = conn.execute(
            "INSERT INTO claims(resource, kind, holder_profile, holder_session, task_id, purpose, "
            "acquired_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING %s" % ", ".join(_CLAIM_COLS),
            [key, kind, profile, session_id, task_id, purpose, now, expires]).fetchone()
        out.append(dict(zip(_CLAIM_COLS, row), renewed=False))
    return {"ok": True, "claims": out}


def _need_session(session_id) -> str:
    sid = _clip(session_id, 128)
    if not sid:
        raise BoardError("session_id is required (which session is asking?)")
    return sid


def claim(conn, resources, *, profile: str | None, session_id: str, purpose: str | None = None,
          task_id: int | None = None, ttl_minutes: float | None = None, cwd: str | None = None,
          now: datetime | None = None) -> dict:
    """Claim every resource or none. ok=True: {claims: [...]} (an own claim that already
    covers a resource is renewed instead). ok=False: {conflicts: [the other holders' claims]}."""
    sid = _need_session(session_id)
    keys = _norm_list(resources, cwd)
    if not keys:
        raise BoardError("name at least one resource to claim")
    ttl = _ttl(ttl_minutes)
    now = now or _now()
    if task_id is not None and _task(conn, task_id) is None:
        raise BoardError("no task #%s" % task_id)
    if task_id is None:     # the session's one active task, if it has exactly one
        mine = conn.execute("SELECT id FROM tasks WHERE session_id = ? AND status = 'active'", [sid]).fetchall()
        task_id = mine[0][0] if len(mine) == 1 else None
    with _LOCK:
        with hubdb.transaction(conn):
            res = _claim_tx(conn, keys, profile=profile, session_id=sid, purpose=_clip(purpose, 500),
                            task_id=task_id, ttl=ttl, now=now)
        if not res["ok"]:
            res["conflicts"] = _enrich_claims(conn, res["conflicts"], now)
        else:
            res["claims"] = _enrich_claims(conn, res["claims"], now)
    res["requested"] = [k for k, _ in keys]
    return res


def renew(conn, *, session_id: str, resources=None, claim_ids=None, ttl_minutes: float | None = None,
          cwd: str | None = None, now: datetime | None = None) -> dict:
    """Extend this session's active claims (all of them when nothing is named) to now + ttl."""
    sid = _need_session(session_id)
    keys = [k for k, _ in _norm_list(resources, cwd)]
    ids = {int(i) for i in (claim_ids or [])}
    ttl = _ttl(ttl_minutes)
    now = now or _now()
    with _LOCK:
        with hubdb.transaction(conn):
            _expire(conn, now)
            mine = [c for c in _active(conn, now) if c["holder_session"] == sid]
            pick = [c for c in mine if (not keys and not ids) or c["id"] in ids
                    or any(covers(k, c["resource"]) or covers(c["resource"], k) for k in keys)]
            out = []
            for c in pick:
                row = conn.execute("UPDATE claims SET expires_at = greatest(expires_at, ?), renewed_at = ? "
                                   "WHERE id = ? RETURNING %s" % ", ".join(_CLAIM_COLS),
                                   [now + ttl, now, c["id"]]).fetchone()
                out.append(dict(zip(_CLAIM_COLS, row)))
        found = {c["id"] for c in pick}
        missing = [k for k in keys if not any(covers(k, c["resource"]) or covers(c["resource"], k) for c in pick)]
        missing += ["#%d" % i for i in ids if i not in found]
        return {"ok": bool(out) and not missing, "renewed": _enrich_claims(conn, out, now), "missing": missing}


def release(conn, *, session_id: str | None, resources=None, claim_ids=None, task_id: int | None = None,
            force: bool = False, reason: str = "released", cwd: str | None = None,
            now: datetime | None = None) -> dict:
    """Release claims. Nothing named: all of this session's. A path releases this session's
    claims on it and under it. Another session's claim only with force=True (the user said so)."""
    keys = [k for k, _ in _norm_list(resources, cwd)] if resources else []
    ids = {int(i) for i in (claim_ids or [])}
    if not keys and not ids and task_id is None:
        _need_session(session_id)
    now = now or _now()
    with _LOCK:
        with hubdb.transaction(conn):
            _expire(conn, now)
            cands = _claim_rows(conn, "released_at IS NULL", [])
            pick, not_yours = [], []
            for c in cands:
                hit = ((not keys and not ids and task_id is None and c["holder_session"] == session_id)
                       or c["id"] in ids
                       or (task_id is not None and c.get("task_id") == int(task_id))
                       or any(covers(k, c["resource"]) for k in keys))
                if not hit:
                    continue
                if c["holder_session"] != session_id and not force:
                    not_yours.append(c)
                    continue
                pick.append(c)
            out = []
            why = reason if not force or all(c["holder_session"] == session_id for c in pick) else "forced"
            for c in pick:
                row = conn.execute("UPDATE claims SET released_at = ?, release_reason = ? WHERE id = ? "
                                   "RETURNING %s" % ", ".join(_CLAIM_COLS), [now, why, c["id"]]).fetchone()
                out.append(dict(zip(_CLAIM_COLS, row)))
        return {"ok": bool(out), "released": _enrich_claims(conn, out, now),
                "not_yours": _enrich_claims(conn, not_yours, now)}


def active_claims(conn, now: datetime | None = None) -> list[dict]:
    now = now or _now()
    return _enrich_claims(conn, _active(conn, now), now)


def check(conn, paths, session_id: str | None = None, cwd: str | None = None,
          now: datetime | None = None) -> dict:
    """Would writing to these paths touch another session's claim? (The guard's question.)
    A path conflicts when it is a claimed folder or inside one. Unparseable paths are skipped.
    Wildcards are cut at the first segment that has one."""
    now = now or _now()
    keys = []
    for p in ([paths] if isinstance(paths, str) else list(paths or []))[:50]:
        p = str(p or "").strip()
        if not p:
            continue
        m = _GLOB_RE.search(p)
        if m:
            p = re.split(r"[\\/]", p[:m.start()])
            p = "/".join(p[:-1]) if len(p) > 1 else ""
            if not p:
                continue
        try:
            keys.append("path:" + norm_path(p, cwd))
        except BoardError:
            continue
    if not keys:
        return {"allowed": True, "conflict": None, "paths": []}
    claims = [c for c in _active(conn, now) if c["kind"] == "path" and c["holder_session"] != session_id]
    for k in keys:
        for c in claims:
            if covers(c["resource"], k):
                return {"allowed": False, "path": display(k), "paths": keys,
                        "conflict": _enrich_claims(conn, [c], now)[0]}
    return {"allowed": True, "conflict": None, "paths": keys}


# --------------------------------------------------------------------------------------
# tasks
# --------------------------------------------------------------------------------------
def start_task(conn, *, profile: str | None, session_id: str, title: str, detail: str | None = None,
               scope=None, ttl_minutes: float | None = None, cwd: str | None = None,
               now: datetime | None = None) -> dict:
    """Create a task and claim its scope in one step. Every scope resource free: the task is
    `active` and holds the claims. Any of them held by another session: the task is `queued`,
    holds nothing, and `conflicts` says who holds what."""
    sid = _need_session(session_id)
    title = _clip(title, 300)
    if not title:
        raise BoardError("a task needs a title")
    keys = _norm_list(scope, cwd)
    ttl = _ttl(ttl_minutes)
    now = now or _now()
    with _LOCK:
        with hubdb.transaction(conn):
            tid = conn.execute(
                "INSERT INTO tasks(created_at, updated_at, profile, session_id, title, detail, scope, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?::VARCHAR[], 'active') RETURNING id",
                [now, now, profile, sid, title, _clip(detail, 4000), [k for k, _ in keys]]).fetchone()[0]
            res = {"ok": True, "claims": []}
            if keys:
                res = _claim_tx(conn, keys, profile=profile, session_id=sid, purpose=title, task_id=tid,
                                ttl=ttl, now=now)
                if not res["ok"]:
                    conn.execute("UPDATE tasks SET status = 'queued' WHERE id = ?", [tid])
        task = _enrich_tasks(conn, [_task(conn, tid)])[0]
        if res["ok"]:
            return {"ok": True, "task": task, "claims": _enrich_claims(conn, res["claims"], now)}
        return {"ok": False, "task": task, "conflicts": _enrich_claims(conn, res["conflicts"], now)}


def _owned(task: dict, session_id, force: bool) -> None:
    if task["session_id"] != session_id and not force:
        raise BoardError("task #%s belongs to %s session %s; only change it if the user asked you to "
                         "(force=true)" % (task["id"], task.get("profile") or "?", short_id(task["session_id"])))


def update_task(conn, task_id, *, session_id: str | None, status: str | None = None,
                detail: str | None = None, result: str | None = None, title: str | None = None,
                ttl_minutes: float | None = None, force: bool = False, now: datetime | None = None) -> dict:
    """Change a task. `active` on a queued/blocked task re-tries its scope claims (all or none;
    still held elsewhere: it stays as it was and `conflicts` says who holds them). Any update of
    an active task renews its claims, so it doubles as a heartbeat. done/failed/cancelled
    finish it (see finish_task)."""
    if status is not None and status not in STATUSES:
        raise BoardError("status must be one of " + ", ".join(STATUSES))
    if status in FINISHED:
        return finish_task(conn, task_id, session_id=session_id, status=status, result=result, force=force,
                           now=now)
    ttl = _ttl(ttl_minutes)
    now = now or _now()
    with _LOCK:
        task = _task(conn, task_id)
        if task is None:
            raise BoardError("no task #%s" % task_id)
        _owned(task, session_id, force)
        if task["status"] in FINISHED:
            raise BoardError("task #%s is already %s" % (task["id"], task["status"]))
        res: dict = {"ok": True}
        new_status = status or task["status"]
        with hubdb.transaction(conn):
            if new_status == "active":
                keys = [(k, kind_of(k)) for k in (task["scope"] or [])]
                if keys:
                    r = _claim_tx(conn, keys, profile=task["profile"], session_id=task["session_id"],
                                  purpose=task["title"], task_id=task["id"], ttl=ttl, now=now)
                    if not r["ok"]:
                        res = {"ok": False, "conflicts": r["conflicts"]}
                        if task["status"] == "active":
                            # It lost part of its scope (a lease ran out and someone else took it):
                            # back to the queue, holding nothing, like a task that never started.
                            new_status = "queued"
                            conn.execute("UPDATE claims SET released_at = ?, release_reason = 'requeued' "
                                         "WHERE task_id = ? AND released_at IS NULL", [now, task["id"]])
                        else:
                            new_status = task["status"]
            conn.execute(
                "UPDATE tasks SET status = ?, detail = coalesce(?, detail), result = coalesce(?, result), "
                "title = coalesce(?, title), updated_at = ? WHERE id = ?",
                [new_status, _clip(detail, 4000), _clip(result, 4000), _clip(title, 300), now, task["id"]])
        res["task"] = _enrich_tasks(conn, [_task(conn, task["id"])])[0]
        if "conflicts" in res:
            res["conflicts"] = _enrich_claims(conn, res["conflicts"], now)
        res["claims"] = _enrich_claims(conn, _claim_rows(
            conn, "task_id = ? AND released_at IS NULL AND expires_at > ?", [task["id"], now]), now)
        return res


def finish_task(conn, task_id, *, session_id: str | None, status: str = "done", result: str | None = None,
                force: bool = False, now: datetime | None = None) -> dict:
    """Mark a task done / failed / cancelled and release every claim it holds."""
    if status not in FINISHED:
        raise BoardError("a finished task is done, failed or cancelled")
    now = now or _now()
    with _LOCK:
        task = _task(conn, task_id)
        if task is None:
            raise BoardError("no task #%s" % task_id)
        _owned(task, session_id, force)
        with hubdb.transaction(conn):
            conn.execute("UPDATE tasks SET status = ?, result = coalesce(?, result), finished_at = ?, "
                         "updated_at = ? WHERE id = ?", [status, _clip(result, 4000), now, now, task["id"]])
            rel = conn.execute("UPDATE claims SET released_at = ?, release_reason = ? WHERE task_id = ? AND "
                               "released_at IS NULL RETURNING %s" % ", ".join(_CLAIM_COLS),
                               [now, "task_" + status, task["id"]]).fetchall()
        return {"ok": True, "task": _enrich_tasks(conn, [_task(conn, task["id"])])[0],
                "released": _enrich_claims(conn, [dict(zip(_CLAIM_COLS, r)) for r in rel], now)}


def list_tasks(conn, statuses=None, profile: str | None = None, since: datetime | None = None,
               limit: int = 100) -> list[dict]:
    where, params = ["TRUE"], []
    if statuses:
        where.append("status IN (SELECT unnest(?::VARCHAR[]))")
        params.append(list(statuses))
    if profile:
        where.append("profile = ?")
        params.append(profile)
    if since is not None:
        where.append("updated_at >= ?")
        params.append(since)
    params.append(max(1, min(int(limit or 100), 1000)))
    rows = conn.execute("SELECT %s FROM tasks WHERE %s ORDER BY updated_at DESC, id DESC LIMIT ?"
                        % (", ".join(_TASK_COLS), " AND ".join(where)), params).fetchall()
    return _enrich_tasks(conn, [dict(zip(_TASK_COLS, r)) for r in rows])


# --------------------------------------------------------------------------------------
# session end, crash sweep
# --------------------------------------------------------------------------------------
def release_session(conn, profile: str | None, session_id: str, reason: str = "session_end",
                    now: datetime | None = None) -> dict:
    """The session is gone: release all its claims and cancel its open tasks."""
    if not session_id:
        return {"released": 0, "cancelled": 0}
    now = now or _now()
    with _LOCK:
        with hubdb.transaction(conn):
            rel = conn.execute("UPDATE claims SET released_at = ?, release_reason = ? WHERE holder_session = ? "
                               "AND released_at IS NULL RETURNING id", [now, reason, session_id]).fetchall()
            can = conn.execute(
                "UPDATE tasks SET status = 'cancelled', finished_at = ?, updated_at = ?, "
                "result = coalesce(result || ' ', '') || ? WHERE session_id = ? AND "
                "status IN ('queued', 'active', 'blocked') RETURNING id",
                [now, now, "(auto: the session ended before hub_task_done)", session_id]).fetchall()
    return {"released": len(rel), "cancelled": len(can), "claim_ids": [r[0] for r in rel],
            "task_ids": [r[0] for r in can]}


def reassign(conn, old_session: str, new_session: str, profile: str | None = None) -> dict:
    """Hand an open holder's claims and tasks to another session id. The dispatcher claims a
    job's folder as `job:<id>` before the session exists (so two jobs can't race for it), then
    gives the claim to the session it started: the Duet guard lets a session write where it
    holds the claim itself."""
    if not old_session or not new_session or old_session == new_session:
        return {"claims": 0, "tasks": 0}
    with _LOCK:
        with hubdb.transaction(conn):
            nc = conn.execute("UPDATE claims SET holder_session = ?, holder_profile = coalesce(?, holder_profile) "
                              "WHERE holder_session = ? AND released_at IS NULL RETURNING id",
                              [new_session, profile, old_session]).fetchall()
            nt = conn.execute("UPDATE tasks SET session_id = ?, profile = coalesce(?, profile), updated_at = ? "
                              "WHERE session_id = ? AND status IN ('queued', 'active', 'blocked') RETURNING id",
                              [new_session, profile, _now(), old_session]).fetchall()
    return {"claims": len(nc), "tasks": len(nt)}


def sweep(conn, now: datetime | None = None) -> dict:
    """Mark expired leases, and release the claims (and cancel the open tasks) of sessions the
    roster shows as ended: a crash sends no SessionEnd. Background sessions are left alone
    (their process can come and go), and so are holders the roster doesn't know (TTL covers them)."""
    now = now or _now()
    with _LOCK:
        with hubdb.transaction(conn):
            expired = _expire(conn, now)
        try:
            gone = conn.execute(
                "SELECT DISTINCT r.profile, r.session_id FROM roster r WHERE NOT r.live "
                "AND coalesce(r.kind, '') NOT IN ('background', 'bg') AND r.session_id IN ("
                "SELECT holder_session FROM claims WHERE released_at IS NULL UNION "
                "SELECT session_id FROM tasks WHERE status IN ('queued', 'active', 'blocked'))").fetchall()
        except Exception:       # noqa: BLE001 - no roster table yet (fresh DB in a test)
            gone = []
        released = cancelled = 0
        for prof, sid in gone:
            r = release_session(conn, prof, sid, reason="session_gone", now=now)
            released += r["released"]
            cancelled += r["cancelled"]
    return {"expired": expired, "released": released, "cancelled": cancelled,
            "sessions": [s for _, s in gone]}


def delete_rows(conn, task_ids=None, claim_ids=None) -> dict:
    """Admin: delete tasks (with their claims) and claims outright, e.g. test rows. Normal use
    never deletes: finished tasks and released claims stay as history."""
    tids = [int(i) for i in (task_ids or [])]
    cids = [int(i) for i in (claim_ids or [])]
    with _LOCK:
        with hubdb.transaction(conn):
            nc = len(conn.execute("DELETE FROM claims WHERE id IN (SELECT unnest(?::BIGINT[])) OR task_id IN "
                                  "(SELECT unnest(?::BIGINT[])) RETURNING id", [cids, tids]).fetchall())
            nt = len(conn.execute("DELETE FROM tasks WHERE id IN (SELECT unnest(?::BIGINT[])) RETURNING id",
                                  [tids]).fetchall())
    return {"tasks_deleted": nt, "claims_deleted": nc}


# --------------------------------------------------------------------------------------
# board view
# --------------------------------------------------------------------------------------
def board(conn, recent_hours: float = 12, now: datetime | None = None) -> dict:
    """Open tasks (queued/blocked ones with `waiting_for`: who holds their scope now, empty =
    ready to start), tasks finished in the last `recent_hours`, and every active claim."""
    now = now or _now()
    claims = active_claims(conn, now)
    open_tasks = list_tasks(conn, statuses=OPEN_STATUSES, limit=200)
    for t in open_tasks:
        if t["status"] in ("queued", "blocked"):
            t["waiting_for"] = [c for c in claims if c["holder_session"] != t["session_id"]
                                and any(overlaps(k, c["resource"]) for k in t["scope"])]
            t["ready"] = t["status"] == "queued" and not t["waiting_for"]
    recent = list_tasks(conn, statuses=FINISHED, since=now - timedelta(hours=max(0.0, float(recent_hours))),
                        limit=50)
    return {"now": now, "open": open_tasks, "recent": recent, "claims": claims}


def _hm(ts) -> str:
    return ts.strftime("%H:%M") if isinstance(ts, datetime) else "--:--"


def _left(secs) -> str:
    secs = int(secs or 0)
    if secs < 3600:
        return "%dm" % max(1, round(secs / 60))
    return "%dh%02dm" % (secs // 3600, (secs % 3600) // 60)


def _one(text, n) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 3] + "..."


def short_id(session_id) -> str:
    """A session UUID's first 8 characters; an explicit `label:name` in full."""
    s = str(session_id or "?")
    return s[:40] if s.startswith("label:") else s[:8]


def _who(profile, session_id, title) -> str:
    s = "%s %s" % (profile or "?", short_id(session_id))
    return s + (' "%s"' % _one(title, 50) if title else "")


def claim_line(c: dict) -> str:
    task = (' task #%s "%s"' % (c["task_id"], _one(c.get("task_title"), 50))) if c.get("task_id") else ""
    purpose = (' for "%s"' % _one(c["purpose"], 60)) if c.get("purpose") and c.get("purpose") != c.get("task_title") else ""
    return "%s  held by %s%s%s, until %s UTC (%s left)" % (
        c.get("display") or display(c["resource"]), _who(c["holder_profile"], c["holder_session"], c.get("session_title")),
        task, purpose, _hm(c["expires_at"]), _left(c.get("expires_in_s")))


def _task_line(t: dict, now) -> str:
    line = '#%s %s "%s" (%s) since %s' % (t["id"], t["status"].upper() if t["status"] != "active" else "active",
                                         _one(t["title"], 70), _who(t["profile"], t["session_id"], t.get("session_title")),
                                         _hm(t["created_at"]))
    if t.get("scope_display"):
        line += "; scope " + ", ".join(t["scope_display"][:6])
    return line


def format_board(snap: dict, capacity: dict | None = None, header: str = "Coordination board") -> list[str]:
    now = snap.get("now") or _now()
    claims, open_tasks, recent = snap["claims"], snap["open"], snap["recent"]
    out = ["== %s (all accounts; times UTC, now %s) ==" % (header, _hm(now))]
    active = [t for t in open_tasks if t["status"] == "active"]
    waiting = [t for t in open_tasks if t["status"] != "active"]
    profiles = sorted({t["profile"] or "?" for t in open_tasks} | {c["holder_profile"] or "?" for c in claims})
    if not open_tasks and not claims:
        out.append("  nothing claimed and no open tasks: every folder, Chrome and heavy jobs are free")
    for prof in profiles:
        mine = [t for t in active if (t["profile"] or "?") == prof]
        q = [t for t in waiting if (t["profile"] or "?") == prof]
        out.append("  %s: %d active task%s, %d queued/blocked" % (prof, len(mine), "" if len(mine) == 1 else "s", len(q)))
        for t in mine:
            out.append("    " + _task_line(t, now))
            if t.get("detail"):
                out.append("      " + _one(t["detail"], 160))
    if claims:
        out.append("  Claims (%d active):" % len(claims))
        for c in claims:
            out.append("    " + claim_line(c))
    if waiting:
        out.append("  Queued/blocked:")
        for t in waiting:
            out.append("    " + _task_line(t, now))
            if t.get("ready"):
                out.append("      READY: its scope is free now; that session can retry (hub_task_update status=active)")
            for c in t.get("waiting_for") or []:
                out.append("      waiting for " + claim_line(c))
    if recent:
        out.append("  Finished recently:")
        for t in recent[:10]:
            out.append('    #%s %s %s "%s" (%s)%s' % (t["id"], t["status"], _hm(t.get("finished_at")), _one(t["title"], 60),
                                                    _who(t["profile"], t["session_id"], None),
                                                    (" - " + _one(t["result"], 120)) if t.get("result") else ""))
    if capacity:
        advice = _one(capacity.get("advice"), 160) or "about %s more session(s) fit" % (
            capacity.get("recommended_additional_sessions"),)
        out.append("  Capacity: %s. %s (check hub_capacity before a heavy job)" % (capacity.get("level"), advice))
    return out


def board_text(conn, recent_hours: float = 12, capacity: dict | None = None) -> str:
    return "\n".join(format_board(board(conn, recent_hours), capacity)) + "\n"


def digest_lines(conn, start: datetime, now: datetime | None = None) -> list[str]:
    """The digest's Board section: active tasks per account, active claims, queued/blocked work
    and tasks finished in the digest window."""
    now = now or _now()
    hours = max(0.0, (now - start).total_seconds() / 3600.0)
    return format_board(board(conn, recent_hours=hours, now=now), header="Board")
