"""Hook events, the alert feed and the plain-text digest.

`record_event` stores every hook event (without secrets) and turns some into alerts:

    Notification  permission_prompt, idle_prompt, agent_needs_input, elicitation_dialog
                  -> needs-you alert (one open alert per session and kind)
    StopFailure   -> needs-you alert (the turn failed: API error, limit, ...)
    Stop          after a turn of at least LONG_TURN_S (from that session's last
                  UserPromptSubmit) -> informational "finished" alert
    SessionEnd    with an error (an `error` field, or a reason outside the normal ones)
                  -> needs-you alert

Needs-you alerts resolve themselves when the session moves on: UserPromptSubmit and
SessionEnd resolve all of that session's open ones, Stop resolves permission and
question prompts. `ack` is the user's "seen"; list_alerts(unread_only) shows unacked ones.
"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from . import db as hubdb
from . import state_words

LONG_TURN_S = 300
NEEDS_YOU = {
    "permission_prompt": "Permission needed",
    "idle_prompt": "Waiting for your input",
    "agent_needs_input": "Needs your input",
    "elicitation_dialog": "Question for you",
}
NORMAL_END = {"clear", "logout", "prompt_input_exit", "other", "exit", "resume",
              "bypass_permissions_disabled", "compact", None, ""}
_SECRET_KEY = re.compile(r"token|secret|password|credential|api[_-]?key|authorization",
                         re.I)
_REL = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*$", re.I)


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def parse_since(since, default: str | None = None):
    """'15m', '2h', '3d', '1w', an ISO timestamp or a datetime -> naive UTC datetime."""
    if since is None or (isinstance(since, str) and not since.strip()):
        if default is None:
            return None
        since = default
    if isinstance(since, datetime):
        return since.astimezone(timezone.utc).replace(tzinfo=None) if since.tzinfo else since
    m = _REL.match(str(since))
    if m:
        n, unit = float(m.group(1)), m.group(2).lower()
        return _now() - timedelta(seconds=n * {"s": 1, "m": 60, "h": 3600, "d": 86400,
                                                "w": 604800}[unit])
    text = str(since).strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(text)
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


def _scrub(obj, depth=0):
    """A copy of the hook payload without secret-looking keys and with long strings cut."""
    if depth > 6:
        return None
    if isinstance(obj, dict):
        return {k: ("<redacted>" if _SECRET_KEY.search(str(k)) else _scrub(v, depth + 1))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub(v, depth + 1) for v in obj[:50]]
    if isinstance(obj, str):
        return obj if len(obj) <= 2000 else obj[:2000] + "...[cut]"
    return obj


def _s(v, n=500):
    return v[:n] if isinstance(v, str) else None


def _alert_dict(row, cols) -> dict:
    d = dict(zip(cols, row))
    d["acked"] = d.get("acked_at") is not None
    d["resolved"] = d.get("resolved_at") is not None
    return d


_ALERT_COLS = ("id", "ts", "profile", "session_id", "kind", "needs_user", "title", "detail",
               "cwd", "event_id", "acked_at", "resolved_at")


def _resolve(conn, profile, session_id, kinds=None):
    sql = ("UPDATE alerts SET resolved_at = ? WHERE profile = ? AND session_id = ? "
           "AND needs_user AND resolved_at IS NULL")
    params = [_now(), profile, session_id]
    if kinds:
        sql += " AND kind IN (SELECT unnest(?::VARCHAR[]))"
        params.append(list(kinds))
    conn.execute(sql, params)


def _add_alert(conn, profile, session_id, kind, needs_user, title, detail, cwd, event_id,
               dedupe=True):
    if needs_user and dedupe:
        row = conn.execute(
            "SELECT id FROM alerts WHERE profile = ? AND session_id IS NOT DISTINCT FROM ? "
            "AND kind = ? AND resolved_at IS NULL AND acked_at IS NULL ORDER BY id DESC LIMIT 1",
            [profile, session_id, kind]).fetchone()
        if row:                         # the same prompt is still open: refresh it
            conn.execute("UPDATE alerts SET ts = ?, detail = ?, event_id = ? WHERE id = ?",
                         [_now(), detail, event_id, row[0]])
            return None
    row = conn.execute(
        "INSERT INTO alerts(ts, profile, session_id, kind, needs_user, title, detail, cwd, "
        "event_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING " + ", ".join(_ALERT_COLS),
        [_now(), profile, session_id, kind, needs_user, title, detail, cwd, event_id]
    ).fetchone()
    return _alert_dict(row, _ALERT_COLS)


def add_alert(conn, profile, session_id, kind, needs_user, title, detail, cwd=None, event_id=None,
              *, dedupe: bool = True):
    """Record an alert that doesn't come from a hook event (e.g. the hub's own capacity alert,
    or a notice posted to POST /api/alerts).
    An open needs-user alert of the same kind for the same session is refreshed, not duplicated.
    dedupe=False always inserts: for callers with their own idempotency (an integration that
    keeps one alert per event of its own, where several of the same kind can be open at once)."""
    return _add_alert(conn, profile, session_id, kind, needs_user, title, detail, cwd, event_id,
                      dedupe)


def _turn_seconds(conn, profile, session_id, event_id):
    row = conn.execute(
        "SELECT max(ts) FROM hook_events WHERE profile = ? AND session_id = ? AND "
        "event = 'UserPromptSubmit' AND id < ?", [profile, session_id, event_id]).fetchone()
    if not row or row[0] is None:
        return None
    return (_now() - row[0]).total_seconds()


def record_event(conn, profile: str, hook: dict) -> dict | None:
    """Store a raw hook event; return the alert it created, if any."""
    if not isinstance(hook, dict):
        return None
    event = _s(hook.get("hook_event_name") or hook.get("event"), 64)
    sid = _s(hook.get("session_id"), 100)
    cwd = _s(hook.get("cwd"), 1000)
    ntype = _s(hook.get("notification_type"), 64)
    message = _s(hook.get("message") or hook.get("title"), 1000)
    if event == "Notification" and not ntype and message:
        low = message.lower()
        if "permission" in low:
            ntype = "permission_prompt"
        elif "waiting for your input" in low or "is waiting" in low:
            ntype = "idle_prompt"
    try:
        data = json.dumps(_scrub(hook), ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        data = None
    with hubdb.transaction(conn):
        eid = conn.execute(
            "INSERT INTO hook_events(ts, profile, session_id, event, notification_type, cwd, "
            "message, data) VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
            [_now(), profile, sid, event, ntype, cwd, message, data]).fetchone()[0]
        alert = None
        if not sid:
            pass
        elif event == "UserPromptSubmit":
            _resolve(conn, profile, sid)
        elif event == "SessionEnd":
            _resolve(conn, profile, sid)
            reason = hook.get("reason")
            err = hook.get("error") or hook.get("error_message")
            if err or reason not in NORMAL_END:
                alert = _add_alert(conn, profile, sid, "session_error", True,
                                   "Session ended with an error",
                                   _s(str(err or reason), 1000), cwd, eid)
        elif event == "Notification" and ntype in NEEDS_YOU:
            alert = _add_alert(conn, profile, sid, ntype, True, NEEDS_YOU[ntype], message,
                               cwd, eid)
        elif event == "StopFailure":
            err = hook.get("error") or hook.get("error_message") or hook.get("reason") \
                or message
            alert = _add_alert(conn, profile, sid, "stop_failure", True, "Turn failed",
                               _s(str(err) if err else "the turn stopped with an error",
                                  1000), cwd, eid)
        elif event == "Stop":
            _resolve(conn, profile, sid, ("permission_prompt", "elicitation_dialog",
                                          "agent_needs_input"))
            secs = _turn_seconds(conn, profile, sid, eid)
            if secs is not None and secs >= LONG_TURN_S:
                last = _s(hook.get("last_assistant_message"), 600)
                if not last:
                    row = conn.execute("SELECT last_text FROM sessions WHERE profile = ? AND "
                                       "session_id = ?", [profile, sid]).fetchone()
                    last = row[0] if row else None
                alert = _add_alert(conn, profile, sid, "long_turn_done", False,
                                   "Finished after %s" % _dur(secs), last, cwd, eid)
    return alert


def _dur(secs: float) -> str:
    secs = int(secs)
    if secs < 90:
        return "%d s" % secs
    if secs < 5400:
        return "%d min" % round(secs / 60)
    return "%.1f h" % (secs / 3600)


def list_alerts(conn, since=None, unread_only: bool = False, limit: int = 200) -> list[dict]:
    """Newest first. `since`: datetime, '1h'-style or ISO string."""
    where, params = ["TRUE"], []
    since_dt = parse_since(since)
    if since_dt is not None:
        where.append("a.ts >= ?")
        params.append(since_dt)
    if unread_only:
        where.append("a.acked_at IS NULL")
    params.append(max(1, min(int(limit or 200), 10_000)))
    from .search import title_sql
    cols = ", ".join("a." + c for c in _ALERT_COLS)
    rows = conn.execute(
        "SELECT %s, %s AS session_title FROM alerts a LEFT JOIN sessions s ON "
        "s.profile = a.profile AND s.session_id = a.session_id WHERE %s "
        "ORDER BY a.ts DESC, a.id DESC LIMIT ?" % (cols, title_sql("s"), " AND ".join(where)),
        params).fetchall()
    return [_alert_dict(r, _ALERT_COLS + ("session_title",)) for r in rows]


def ack(conn, alert_id) -> None:
    conn.execute("UPDATE alerts SET acked_at = ? WHERE id = ? AND acked_at IS NULL",
                 [_now(), int(alert_id)])


def ack_all(conn, before=None) -> int:
    params = [_now()]
    sql = "UPDATE alerts SET acked_at = ? WHERE acked_at IS NULL"
    if before is not None:
        sql += " AND ts <= ?"
        params.append(parse_since(before))
    return conn.execute(sql + " RETURNING id", params).fetchall().__len__()


# --------------------------------------------------------------------------------------
# digest
# --------------------------------------------------------------------------------------
def _fmt_tokens(n) -> str:
    n = int(n or 0)
    if n >= 1_000_000:
        return "%.1fM" % (n / 1e6)
    if n >= 1000:
        return "%.0fk" % (n / 1e3)
    return str(n)


def _hm(ts) -> str:
    return ts.strftime("%H:%M") if ts else "--:--"


def _line(text, n=160) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 3] + "..."


def session_states(conn, days: int = 7) -> dict:
    """{(profile, session_id): its /api/sessions row} from roster.list_sessions: the one place a
    session's state (working / needs you / idle / ended, hub/state_words.py) comes from. Live
    sessions of any age and every session active in the last `days` days. {} if the roster
    can't be read (the digest then shows no state tags rather than guessing)."""
    try:
        from . import roster
        rows = roster.list_sessions(conn, include_inactive_days=max(1, int(days)))
    except Exception:          # noqa: BLE001 - the digest never breaks on the roster
        return {}
    return {(r.get("profile"), r.get("session_id")): r for r in rows if isinstance(r, dict)}


def digest(conn, since: str = "1h", profiles=None) -> str:
    """Plain-text summary of the window, grouped by profile and session: what needs the
    user first, then what finished and what each session did, then tokens and cost, then
    the dispatcher (jobs run, failed, queued; paused accounts; hub/jobs.py), then
    the coordination board (who holds which resource; queued work).
    `profiles`: the configured profile ids, so the per-account line also names an account
    that has no session (without it, the line names the accounts that have sessions).
    Times are UTC."""
    start = parse_since(since, "1h")
    now = _now()
    label = since if isinstance(since, str) and since.strip() else "1h"
    # sessions touched in the window (subagent activity rolls up to the parent)
    act = conn.execute(
        "SELECT m.profile, coalesce(s.parent_session, m.session_id) AS sid, m.role, m.type, "
        "m.tool_name, count(*), max(m.ts) FROM messages m LEFT JOIN sessions s ON "
        "s.profile = m.profile AND s.session_id = m.session_id WHERE m.ts >= ? "
        "GROUP BY ALL", [start]).fetchall()
    stats: dict = defaultdict(lambda: {"prompts": 0, "replies": 0, "tools": Counter(),
                                       "sub": 0, "last": None, "cost": 0.0, "tok_in": 0,
                                       "tok_out": 0, "needs": [], "finished": [],
                                       "events": Counter()})
    for prof, sid, role, typ, tool, n, last in act:
        st = stats[(prof, sid)]
        if role == "user" and typ in ("text", "peer", "command"):
            st["prompts"] += n
        elif role == "assistant" and typ == "text":
            st["replies"] += n
        elif typ == "tool_use":
            st["tools"][tool or "?"] += n
        if st["last"] is None or (last and last > st["last"]):
            st["last"] = last
    for prof, sid, tin, tout, cost in conn.execute(
            "SELECT u.profile, coalesce(s.parent_session, u.session_id), "
            "sum(u.input_tokens + u.cache_read_tokens + u.cache_write_tokens), "
            "sum(u.output_tokens), sum(coalesce(u.cost_usd, 0)) FROM usage u "
            "LEFT JOIN sessions s ON s.profile = u.profile AND s.session_id = u.session_id "
            "WHERE u.ts >= ? GROUP BY ALL", [start]).fetchall():
        st = stats[(prof, sid)]
        st["tok_in"] += int(tin or 0)
        st["tok_out"] += int(tout or 0)
        st["cost"] += float(cost or 0)
    for prof, sid, kind, needs, title, detail, ts, resolved, acked in conn.execute(
            "SELECT profile, session_id, kind, needs_user, title, detail, ts, "
            "resolved_at IS NOT NULL, acked_at IS NOT NULL FROM alerts WHERE ts >= ? OR "
            "(needs_user AND resolved_at IS NULL AND acked_at IS NULL) ORDER BY ts",
            [start]).fetchall():
        st = stats[(prof, sid)]
        if needs and not resolved:
            st["needs"].append((ts, title, detail))
        elif not needs:
            st["finished"].append((ts, title, detail, kind))
    for prof, sid, ev, n in conn.execute(
            "SELECT profile, session_id, event, count(*) FROM hook_events WHERE ts >= ? "
            "GROUP BY ALL", [start]).fetchall():
        stats[(prof, sid)]["events"][ev] += n
    # each session's state in the shared words; a session that needs you is listed (and
    # counted) even when nothing happened in it during the window, and an open prompt alert
    # of a session that has moved on is shown as such, not counted
    states = session_states(conn, days=max(7, (now - start).days + 1))
    for key, row in states.items():
        if state_words.state_of(row) == "needs_you":
            st = stats[key]
            if row.get("ask"):          # the job card says what it needs: not "waiting for your input"
                st["needs"] = [x for x in st["needs"] if x[1] != NEEDS_YOU["idle_prompt"]]
                st["needs"].append((row.get("last_event_at") or row.get("last_activity"),
                                    state_words.state_text(row).replace("needs you", "Needs you", 1), row["ask"]))
            elif not st["needs"]:
                st["needs"].append((row.get("last_event_at") or row.get("last_activity"),
                                    state_words.state_text(row).replace("needs you", "Needs you", 1),
                                    row.get("attention_detail")))
    board_lines = _board_section(conn, start, now)
    jobs_lines = _jobs_section(conn, start, now)
    if not stats:
        text = "Claude Hub digest, last %s (%s to %s UTC): no activity in Claude sessions.\n" % (
            label, start.strftime("%Y-%m-%d %H:%M"), now.strftime("%H:%M"))
        if jobs_lines:
            text += "\n" + "\n".join(jobs_lines) + "\n"
        if board_lines:
            text += "\n" + "\n".join(board_lines) + "\n"
        return text
    keys = list(stats)
    from .search import title_sql
    meta = {}
    for prof, sid, cwd, title, last_text in conn.execute(
            "SELECT s.profile, s.session_id, s.cwd, %s, s.last_text FROM sessions s JOIN "
            "(SELECT unnest(?::VARCHAR[]) p, unnest(?::VARCHAR[]) sid) k ON s.profile = k.p "
            "AND s.session_id = k.sid" % title_sql("s"),
            [[k[0] for k in keys], [k[1] for k in keys]]).fetchall():
        meta[(prof, sid)] = (cwd, title, last_text)

    out = ["Claude Hub digest, last %s (%s to %s UTC)" % (
        label, start.strftime("%Y-%m-%d %H:%M"), now.strftime("%H:%M")), ""]

    def _waiting(k) -> bool:
        row = states.get(k)
        return row is None or state_words.state_of(row) == "needs_you"

    needs_total = sum(len(v["needs"]) for k, v in stats.items() if _waiting(k))
    if needs_total:
        out.append("NEEDS YOU: %d item%s" % (needs_total, "" if needs_total == 1 else "s"))
    if states:
        c = state_words.counts(states.values())
        out.append("SESSIONS NOW, all accounts: %s. Open (not ended) per account: %s." % (
            state_words.counts_text(c), state_words.open_by_profile_text(c, profiles)))
    if needs_total or states:
        out.append("")
    grand = {"in": 0, "out": 0, "cost": 0.0, "sessions": 0}
    for prof in sorted({k[0] for k in keys}, key=lambda p: (p is None, p or "")):
        sess = [k for k in keys if k[0] == prof]
        sess.sort(key=lambda k: (not (stats[k]["needs"] and _waiting(k)),
                                 -(stats[k]["last"] or start).timestamp() if stats[k]["last"]
                                 else 0))
        out.append("== %s ==" % (prof or "unknown profile"))
        p_in = p_out = 0
        p_cost = 0.0
        for k in sess:
            st = stats[k]
            cwd, title, last_text = meta.get(k, (None, None, None))
            row = states.get(k)
            name = (title or (row.get("title") or row.get("name") if row else None)
                    or (k[1] or "?")[:8])
            state = " [%s]" % state_words.state_text(row) if row else ""
            out.append("* %s%s" % (_line(name, 90), state))
            if cwd or (row and row.get("cwd")):
                out.append("    in %s" % (cwd or row.get("cwd")))
            waiting = _waiting(k)
            for ts, t, d in st["needs"]:
                if waiting:
                    n = 600 if row and d and d == row.get("ask") else 140
                    out.append("    NEEDS YOU %s: %s%s" % (_hm(ts), t, (" - " + _line(d, n))
                                                        if d else ""))
                else:
                    out.append("    earlier prompt %s (not waiting now, the session is %s): %s"
                               % (_hm(ts), state_words.state_text(row), t))
            for ts, t, d, kind in st["finished"]:
                label = "turn ended" if kind in state_words.TURN_ENDED_KINDS else "note"
                out.append("    %s %s: %s%s" % (label, _hm(ts), state_words.alert_title(kind, t),
                                                (" - " + _line(d, 140)) if d else ""))
            did = []
            if st["prompts"]:
                did.append("%d prompt%s" % (st["prompts"], "" if st["prompts"] == 1 else "s"))
            if st["replies"]:
                did.append("%d repl%s" % (st["replies"], "y" if st["replies"] == 1 else "ies"))
            ntools = sum(st["tools"].values())
            if ntools:
                top = ", ".join("%s %d" % (t, n) for t, n in st["tools"].most_common(4))
                did.append("%d tool call%s (%s)" % (ntools, "" if ntools == 1 else "s", top))
            turns = st["events"].get("Stop", 0)
            if turns:
                did.append("%d turn%s ended" % (turns, "" if turns == 1 else "s"))
            fails = st["events"].get("StopFailure", 0)
            if fails:
                did.append("%d failed" % fails)
            if did:
                out.append("    did: " + "; ".join(did))
            if last_text and (st["replies"] or st["prompts"]):
                out.append("    last: \"%s\"" % _line(last_text, 160))
            if st["tok_in"] or st["tok_out"]:
                out.append("    tokens: %s in, %s out, ~$%.2f" % (
                    _fmt_tokens(st["tok_in"]), _fmt_tokens(st["tok_out"]), st["cost"]))
            p_in += st["tok_in"]
            p_out += st["tok_out"]
            p_cost += st["cost"]
        out.append("  %s total: %d session%s, %s tokens in, %s out, ~$%.2f" % (
            prof, len(sess), "" if len(sess) == 1 else "s", _fmt_tokens(p_in),
            _fmt_tokens(p_out), p_cost))
        out.append("")
        grand["in"] += p_in
        grand["out"] += p_out
        grand["cost"] += p_cost
        grand["sessions"] += len(sess)
    out.append("ALL PROFILES: %d session%s in this digest, %s tokens in, %s out, ~$%.2f (API list-price "
               "estimate; subscriptions are not billed this way)" % (
                   grand["sessions"], "" if grand["sessions"] == 1 else "s",
                   _fmt_tokens(grand["in"]), _fmt_tokens(grand["out"]), grand["cost"]))
    if jobs_lines:
        out.append("")
        out.extend(jobs_lines)
    if board_lines:
        out.append("")
        out.extend(board_lines)
    return "\n".join(out) + "\n"


def jobs_module():
    """(hub.jobs, None); (None, None) while it isn't there; (None, "Type: message") when it is
    there but doesn't import. (`from . import jobs` raises a plain ImportError when it's absent.)"""
    try:
        from . import jobs
        return jobs, None
    except ImportError as e:
        import importlib.util
        try:
            missing = importlib.util.find_spec(__package__ + ".jobs") is None
        except (ImportError, ValueError):
            missing = False
        if missing:
            return None, None
        return None, "%s: %s" % (type(e).__name__, e)
    except Exception as e:      # noqa: BLE001 - a broken module
        return None, "%s: %s" % (type(e).__name__, e)


def _jobs_section(conn, start, now) -> list[str]:
    """The dispatcher (hub/jobs.py): jobs started, finished, failed and queued in the window,
    paused accounts. `start` is the window's naive-UTC start. [] while hub/jobs.py isn't
    there; dispatcher trouble never breaks the digest."""
    jobs, err = jobs_module()
    if jobs is None:
        return ["== Dispatcher ==", "  unavailable: %s" % _line(err, 200)] if err else []
    try:
        text = jobs.digest_section(conn, start)
    except Exception as e:      # noqa: BLE001
        return ["== Dispatcher ==", "  unavailable: %s: %s" % (type(e).__name__, _line(str(e), 200))]
    lines = [ln.rstrip() for ln in str(text or "").strip("\n").splitlines()]
    if not any(ln.strip() for ln in lines):
        return []
    if not lines[0].startswith("=="):
        lines.insert(0, "== Dispatcher ==")
    return lines


def _board_section(conn, start, now) -> list[str]:
    """The coordination board (hub/board.py): active tasks per account, active claims,
    queued/blocked work and tasks finished in the window. Never breaks the digest."""
    try:
        from . import board
        return board.digest_lines(conn, start, now)
    except Exception as e:      # noqa: BLE001
        return ["== Board ==", "  unavailable: %s: %s" % (type(e).__name__, _line(str(e), 200))]
