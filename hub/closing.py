"""Close a session: end its process if it has one and show it as ended everywhere, until it is
really active again. Nothing is deleted: the transcript, the job card (its ask) and the job's own
files stay, and the session can be resumed (`claude rm` would delete jobs/<id8>, so it isn't used).

How each kind is ended (always through dispatch.stop_session):
  parked background job, no process   nothing to end: only the marker below
  background session                  `claude stop <id8>`
  terminal session                    TerminateProcess on exactly its claude.exe (pid AND start time
                                      as in its session file, checked again right before); not its
                                      terminal, not its parent, not what it started
  desktop app, Remote Control server, refused: another program owns the process
  SDK client, another claude.exe

The marker is an entry {at, by, pid, state, ask} in the meta row `closed_sessions` (additive: no
schema change). roster.list_sessions honours it only while nothing newer happened (closed_now): a new
prompt, a newer job card or a process started later brings the session back with its real state.

`close` never acts on its own: without `confirm` it refuses, with the reasons, when the session is
working, has a prompt or background work pending, waits for an answer, holds something on the board or
runs a job. `seen` is the fingerprint of what the user was shown: anything new since asks again.
"""
from __future__ import annotations

import hashlib
import json
import threading
from datetime import timedelta

from . import alerts as hubalerts
from . import board, dispatch, roster
from . import db as hubdb

META_KEY = roster.CLOSED_KEY
KEEP = timedelta(days=30)               # a marker of a session the roster no longer lists
_SHELLS = ("powershell.exe", "pwsh.exe", "cmd.exe", "bash.exe", "sh.exe")
_LOCK = threading.Lock()                # one close at a time (a double tap must not act twice)


def _board_texts(conn, sid: str) -> list[str]:
    out = ["%s%s" % (c.get("display") or c["resource"], " (task #%s)" % c["task_id"] if c.get("task_id") else "")
           for c in board.active_claims(conn) if c["holder_session"] == sid]
    out += ["%s task #%s \"%s\"" % (t["status"], t["id"], " ".join(str(t["title"] or "").split())[:60])
            for t in board.list_tasks(conn, statuses=board.OPEN_STATUSES, limit=500) if t["session_id"] == sid]
    return out


def _job_of(conn, jobs, sid: str) -> dict | None:
    for st in ("starting", "running") if jobs is not None else ():
        for j in jobs.list_jobs(conn, status=st, limit=500):
            if j.get("session_id") == sid:
                return j
    return None


def _host(profile_id: str, f: dict, table: dict) -> str | None:
    """Why a live process can't be ended safely from here, or None."""
    if f.get("kind") in ("bg", "background"):
        return None                     # `claude stop` asks its background service
    entry = str(f.get("entrypoint") or "").lower()
    if "desktop" in entry:
        return ("it belongs to the Claude desktop app, which owns its process; ending it from here could break the "
                "app. Close it in the desktop app")
    parent = table.get(table.get(int(f["pid"]), (0, ""))[0], (0, ""))[1]
    if entry.startswith("sdk") or parent in ("claude.exe", "claude"):
        if f.get("bridgeSessionId"):
            return ("it runs under the Remote Control server (a Duet session in the Claude app), which owns its "
                    "process. End it in the Claude app")
        return "another program started it and owns its process (an SDK client, a headless run or another claude.exe)"
    return None


def _assess(conn, cfg, profile_id, sid, requester, jobs) -> dict:
    """What closing this session means right now, read from its own files where they are fresher than
    the roster: {result: can_close | needs_confirm | refused | already_ended | unknown, ...}."""
    out = {"profile": profile_id, "session_id": sid, "title": None, "state": None, "warnings": [], "ask": None,
           "detail": None, "note": None, "seen": None, "_file": None, "_job": None, "_marker": False}

    def done(result, detail):
        out.update(result=result, detail=detail)
        return out
    prof = cfg.profile(profile_id)
    row = roster.get_session(conn, profile_id, sid) if prof is not None else None
    if row is None:
        return done("unknown", "the hub doesn't know this session")
    out["title"] = row.get("title") or row.get("name")
    ui = row["ui_state"]
    out["state"] = "%s (%s)" % (ui, row["ui_reason"]) if row["ui_reason"] else ui
    if requester and requester[1] == sid and requester[0] in (None, profile_id):
        return done("refused", "a session can't close itself")
    f = out["_file"] = dispatch.live_session_file(prof, sid)
    if f is None and row["live"]:
        named = any(s.get("sessionId") == sid and s.get("pid") == row["pid"] for s in dispatch.session_files(prof))
        if not named and roster.pid_alive(row["pid"]):
            return done("refused", "its process (pid %s) has no session file, so the hub can't check that it is the "
                                   "right one" % row["pid"])
    if f is None and not (row["parked"] and ui == "needs_you"):
        return done("already_ended", "it has already ended; it stays resumable")
    if f is not None:
        table = dispatch.process_table()
        why = _host(profile_id, f, table)
        if why:
            return done("refused", why)
        if not f.get("procStart"):
            return done("refused", "its session file has no start time, so the hub can't check that pid %s is still "
                                   "that session" % f.get("pid"))
        shell = table.get(table.get(int(f["pid"]), (0, ""))[0], (0, ""))[1]
        if shell in _SHELLS and f.get("kind") not in ("bg", "background"):
            out["note"] = "its terminal window stays open on the PC, back at the %s prompt" % shell.split(".")[0]
    out["_marker"] = True
    bg = f is None or f.get("kind") in ("bg", "background")
    card = (dispatch.job_state(prof, (f or {}).get("jobId") or row.get("bg_id") or sid[:8]) or {}) if bg else {}
    if card.get("sessionId") not in (None, sid):
        card = {}
    blocked = "blocked" in (card.get("tempo"), card.get("state"))
    warn = out["warnings"]

    def add(code, text):
        warn.append({"code": code, "text": text})
    status = str((f or {}).get("status") or "").lower()
    waiting = any(w in status for w in dispatch._WAIT_WORDS)
    if f is not None:
        at = roster._ms(f.get("statusUpdatedAt") or f.get("updatedAt"))
        if not waiting and not blocked and (any(w in status for w in dispatch._BUSY_WORDS)
                                            or (card.get("state") == "working" and card.get("tempo") == "active")):
            add("working", "it is working right now; what it is doing is cut off")
        elif row["last_event"] == "UserPromptSubmit" and row["last_event_at"] and (
                at is None or row["last_event_at"] > at):
            add("prompt", "a message was just sent to it and it hasn't answered yet")
        fly = card.get("inFlight") if isinstance(card.get("inFlight"), dict) else {}
        n = sum(v for v in (fly.get("tasks"), fly.get("queued")) if isinstance(v, int))
        if n > 0:
            kinds = ", ".join(str(k).replace("_", " ") for k in (fly.get("kinds") or [])[:6])
            add("background", "%d background task%s pending%s; they stop with it" % (
                n, "" if n == 1 else "s", " (%s)" % kinds if kinds else ""))
    if ui == "needs_you" or blocked or waiting:
        out["ask"] = (card.get("needs") if blocked else None) or row["attention_detail"] or \
            "(%s)" % (row["ui_reason"] or "waiting").replace("_", " ")
        add("ask", "the last turn failed" if row["ui_reason"] == "stop_failure" else "it is waiting for an answer")
    held = _board_texts(conn, sid)
    if held:
        add("board", "it holds %s; its claims are released and its open tasks cancelled" % ", ".join(held[:6])
            + (" and %d more" % (len(held) - 6) if len(held) > 6 else ""))
    job = out["_job"] = _job_of(conn, jobs, sid)
    if job:
        add("job", "it runs job #%s, which is cancelled with it%s" % (
            job["id"], " and stops repeating (%s)" % job["recurrence"] if job.get("recurrence") else ""))
    out["seen"] = ",".join(sorted(w["code"] for w in warn)) + ":" + (
        hashlib.sha256(str(out["ask"]).encode("utf-8", "replace")).hexdigest()[:12] if out["ask"] else "")
    if warn:
        return done("needs_confirm", "; ".join(w["text"] for w in warn))
    return done("can_close", "nothing is pending")


def _covers(seen, res: dict) -> bool:
    """Was everything `res` warns about already in what the user was shown (`seen`)?"""
    if not isinstance(seen, str) or ":" not in seen:
        return False
    codes, ask = seen.split(":", 1)
    now_codes, now_ask = res["seen"].split(":", 1)
    return set(filter(None, now_codes.split(","))) <= set(codes.split(",")) and now_ask in ("", ask)


def _record(conn, profile_id, sid, entry: dict) -> None:
    """Store the marker and resolve the session's open needs-you alerts, as a SessionEnd does."""
    with hubdb.transaction(conn):
        data = json.loads(hubdb.meta_get(conn, META_KEY) or "{}")
        known = {"%s/%s" % r for r in conn.execute("SELECT profile, session_id FROM roster").fetchall()}
        old = (roster._utcnow() - KEEP).isoformat()
        data = {k: v for k, v in data.items() if k in known or str(v.get("at") or "") > old}
        data["%s/%s" % (profile_id, sid)] = entry
        hubdb.meta_set(conn, META_KEY, json.dumps(data))
        hubalerts._resolve(conn, profile_id, sid)


def _end(prof_id, cfg, f: dict) -> tuple[bool, str]:
    """End the process named by session file `f`. (gone, what happened)."""
    pid, start = f["pid"], f["procStart"]
    if f.get("kind") in ("bg", "background") and f.get("jobId"):
        res = dispatch.stop_session(prof_id, bg_id=f["jobId"], cfg=cfg)
        note = "its background process was stopped"
    else:
        res = dispatch.stop_session(prof_id, pid=pid, proc_start=start, tree=False, cfg=cfg)
        note = "its claude.exe was ended"
    if not res.get("ok"):
        return False, "its process (pid %s) could not be ended: %s" % (pid, res.get("detail") or "unknown reason")
    if not dispatch.wait_gone(pid, 15.0, start):
        return False, "its process (pid %s) did not exit" % pid
    return True, note


def close(conn, cfg, profile_id: str, session_id: str, *, by: str, requester=None, confirm: bool = False, seen=None,
          check: bool = False, jobs=None, write=None, end_board=None) -> dict:
    """Close one session. {result, ok, profile, session_id, title, state, warnings: [{code, text}], ask,
    note (an empty terminal window that stays behind), seen, detail}. result: closed | already_ended |
    needs_confirm | refused | failed | unknown, and with `check` (look, change nothing) can_close. `requester` is the asking session (profile | None, id):
    it can never close itself. `write(fn, *args)` runs a DB write; `end_board(profile, id)` does what
    the hub does on the board when a session ends."""
    write = write or (lambda fn, *a, **k: fn(conn, *a, **k))
    with _LOCK:
        res = _assess(conn, cfg, profile_id, session_id, requester, jobs)     # right before acting
        f, job, act = res.pop("_file"), res.pop("_job"), res.pop("_marker")
        res["ok"] = res["result"] in ("already_ended", "can_close")
        if check:
            return res
        if not act:
            if res["result"] == "already_ended":                 # a leftover alert would keep it in NEEDS YOU
                write(hubalerts._resolve, profile_id, session_id)
            return res
        if res["result"] == "needs_confirm" and not (confirm is True and (seen is None or _covers(seen, res))):
            return res
        note = "it had no process"
        if job:
            write(jobs.cancel, job["id"])           # first, or the queue would retry it as a failure
        if f is not None:
            gone, note = _end(profile_id, cfg, f)
            if not gone:
                return {**res, "result": "failed", "ok": False, "detail": note}
            note += "; " + res["note"] if res["note"] else ""
        at = roster._utcnow()
        write(_record, profile_id, session_id, {"at": at.isoformat(), "by": by, "pid": (f or {}).get("pid"),
                                                "state": res["state"], "ask": res["ask"]})
        if end_board is not None:
            end_board(profile_id, session_id)
        other = dispatch.live_session_file(cfg.profile(profile_id), session_id)
        if other:
            return {**res, "result": "failed", "ok": False, "detail": "%s, but another process of this session still "
                                                                     "runs (pid %s)" % (note, other.get("pid"))}
        return {**res, "result": "closed", "ok": True, "detail": "closed: %s. The conversation is kept and stays "
                                                                 "resumable." % note}
