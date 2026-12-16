"""One vocabulary for a session's state, shared by every consumer of the roster.

The hub's MCP tools (hub/mcp_server.py), the claude.ai connector (hub/connector/tools.py),
the digest (hub/alerts.py) and the Drive reports (hub/drive_reports.py) all describe a
session with the same four words, read from the ONE canonical state field that
/api/sessions (roster.list_sessions) puts on every row:

    working              its process is running a turn
    needs you (reason)   waiting on the user: a permission prompt, a question, an idle prompt
                         after a reply that asked something, a failed turn, a blocked
                         background job, ...
    idle                 its process is running, nothing to do, nothing asked
    ended                its process is gone (it can be resumed)

Rules every consumer follows:
- "ended"/"exited"/"finished" are said of a SESSION only when its process is gone.
- A turn ending (a Stop hook, a "long turn" alert) is "turn ended", never "finished":
  the session is still open.
- Counts cover every account, also when the list shown is filtered.
- A filtered or capped list says how many rows it left out ("N more not shown").

Account names are never assumed here: the per-account lines name the profile ids a caller
passes in (the ones in the hub's config.json) plus every profile that has a session.

This module has no dependencies (the connector imports it too).
"""
from __future__ import annotations

from collections import Counter

# ---- the canonical field (data side: hub/roster.py list_sessions, NOTES-ROSTER.md) -------
# ui_state   working | needs_you | idle | ended, on every /api/sessions and list_sessions row
# ui_reason  why a needs_you session waits (null otherwise); attention_reason is the same value
# ui_note    what an idle session still holds on the board ("holds task #49"; null otherwise)
# live       its process is alive; parked = a background session with no process whose job
#            waits on the user (the only non-live row that can be needs_you)
# `derive_state` is only for rows from a hub that predates ui_state (an old hub process still
# serving); it never overrides the canonical value.
CANON_FIELDS = ("ui_state",)
REASON_FIELDS = ("ui_reason", "attention_reason")
# ----------------------------------------------------------------------------------------

STATES = ("needs_you", "working", "idle", "ended")
ORDER = {s: i for i, s in enumerate(STATES)}
WORDS = {"needs_you": "needs you", "working": "working", "idle": "idle", "ended": "ended"}
REASONS = {
    "permission_prompt": "permission prompt",
    "elicitation_dialog": "question dialog",
    "agent_needs_input": "needs your input",
    "question": "asked you something",
    "blocked": "job blocked on you",
    "waiting": "waiting for input",
    "stop_failure": "turn failed",
    "desktop_blocked": "blocked in the desktop app",
    "idle_prompt": "waiting for your reply",          # older hubs
    "session_error": "ended with an error",
}
_ALIASES = {"needs you": "needs_you", "needs-you": "needs_you", "needsyou": "needs_you",
            "needs_user": "needs_you", "busy": "working", "running": "working"}


def _norm(value) -> str | None:
    s = str(value or "").strip().lower()
    s = _ALIASES.get(s, s)
    return s if s in ORDER else None


def derive_state(row: dict) -> str:
    """ADAPTER fallback for rows without the canonical field: needs_attention first, then
    process gone -> ended, then busy -> working, else idle."""
    if row.get("needs_attention"):
        return "needs_you"
    if not row.get("live"):
        return "ended"
    s = str(row.get("status") or "").lower()
    if any(w in s for w in ("busy", "working", "running", "thinking", "streaming")):
        return "working"
    return "idle"


def state_of(row: dict) -> str:
    """The canonical state of one /api/sessions row: needs_you | working | idle | ended."""
    for f in CANON_FIELDS:
        st = _norm(row.get(f))
        if st:
            return st
    return derive_state(row)


def reason_of(row: dict) -> str | None:
    """Why a needs_you session waits, in words (None for the other states)."""
    if state_of(row) != "needs_you":
        return None
    for f in REASON_FIELDS:
        r = row.get(f)
        if r:
            r = str(r)
            return REASONS.get(r, r.replace("_", " "))
    return None


def state_text(row: dict) -> str:
    """'working' | 'needs you (permission prompt)' | 'idle' | 'idle (holds task #49)' | 'ended'."""
    st = state_of(row)
    word = WORDS[st]
    if st == "needs_you":
        r = reason_of(row)
        return "%s (%s)" % (word, r) if r else word
    if st == "idle" and row.get("ui_note"):
        return "%s (%s)" % (word, row["ui_note"])
    return word


def process_text(row: dict) -> str:
    """Whether the session's process is running. Not the state: a parked background session
    needs you while it has no process."""
    if row.get("live"):
        return "process running"
    if row.get("parked"):
        return "parked, no process (resumes when you reply)"
    return "process gone (resumable)" if row.get("has_transcript", True) else "process gone"


def counts(rows) -> dict:
    """{'total', 'by_state': Counter, 'running', 'open_by_profile': Counter, 'profiles': the
    profile ids seen, sorted} over all rows."""
    by_state: Counter = Counter()
    open_by: Counter = Counter()
    seen: set = set()
    running = 0
    for r in rows:
        st = state_of(r)
        by_state[st] += 1
        seen.add(r.get("profile") or "?")
        if st != "ended":
            open_by[r.get("profile") or "?"] += 1
        running += bool(r.get("live"))
    return {"total": sum(by_state.values()), "by_state": by_state, "running": running,
            "open_by_profile": open_by, "profiles": sorted(seen)}


def counts_text(c: dict) -> str:
    """'4 working, 7 need you, 2 idle, 85 ended (13 with a running process)'."""
    bs = c["by_state"]
    return "%d working, %d need%s you, %d idle, %d ended (%d with a running process)" % (
        bs["working"], bs["needs_you"], "s" if bs["needs_you"] == 1 else "", bs["idle"],
        bs["ended"], c["running"])


def open_by_profile_text(c: dict, profiles=None) -> str:
    """'personal 5, team 3, client 0': first the accounts in `profiles` (the configured profile
    ids, in that order, zeros included), then every other account that has a session."""
    ob = c["open_by_profile"]
    names = [str(p) for p in (profiles or ())]
    names += sorted(p for p in set(c.get("profiles") or ()) | set(ob) if p not in names)
    return ", ".join("%s %d" % (p, ob.get(p, 0)) for p in names) or "none"


def sort_rows(rows) -> list:
    """needs you, working, idle, ended; newest activity first within each."""
    rows = sorted(rows, key=lambda r: str(r.get("last_activity") or r.get("started_at") or ""),
                  reverse=True)
    return sorted(rows, key=lambda r: ORDER[state_of(r)])


# --------------------------------------------------------------------------------------
# the session list (hub_sessions in the stdio MCP server and in the connector)
# --------------------------------------------------------------------------------------
LEGEND = ("States: working | needs you (reason) | idle | ended. Only 'ended' means the "
          "process is gone (resume it with hub_resume); a turn that ended is not a session "
          "that ended. A filtered list does not tell you a left-out session's state: the "
          "'not shown' line does.")


def _one_line(s, n: int) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _short(sid) -> str:
    return str(sid or "?")[:8]


def _left_out_text(rows) -> str:
    """'3 need you (team 1a2b3c4d, team 5e6f7a8b, personal 9c0d1e2f), 82 ended'."""
    if not rows:
        return ""
    by: dict = {}
    for r in rows:
        by.setdefault(state_of(r), []).append(r)
    parts = []
    for st in STATES:
        rs = by.get(st)
        if not rs:
            continue
        label = "%d %s" % (len(rs), "need you" if st == "needs_you" and len(rs) != 1 else
                           "needs you" if st == "needs_you" else WORDS[st])
        if st != "ended":
            ids = ", ".join("%s %s" % (r.get("profile") or "?", _short(r.get("session_id")))
                            for r in rs[:12])
            label += " (%s%s)" % (ids, ", ..." if len(rs) > 12 else "")
        parts.append(label)
    return ", ".join(parts)


def session_line(r: dict, who: str = "you") -> list[str]:
    title = _one_line(r.get("title") or r.get("name") or "(untitled)", 80)
    bits = [state_text(r), process_text(r)]
    if r.get("can_send"):
        bits.append("can send via %s" % (r.get("send_via") or "?"))
    elif r.get("live"):
        bits.append("view only (no messaging endpoint)")
    if r.get("bg_id") and r.get("live") and r.get("kind") in ("background", "bg"):
        bits.append("bg %s" % r["bg_id"])
    out = ["- [%s] %s | %s | last %s | cwd %s | session %s" % (
        r.get("profile") or "?", title, " | ".join(bits), r.get("last_activity") or "?",
        r.get("cwd") or "?", r.get("session_id"))]
    if state_of(r) == "needs_you" and r.get("attention_detail"):
        out.append("    needs %s: %s" % (who, _one_line(r["attention_detail"], 600 if r.get("ask") else 200)))
    if r.get("last_text"):
        out.append("    last: %s" % _one_line(r["last_text"], 200))
    return out


def close_line(r: dict) -> str:
    """One session's answer from POST /api/sessions/close as text (the MCP tool and the CLI)."""
    who = "%s %s \"%s\"" % (r.get("profile") or "?", _short(r.get("session_id")), _one_line(r.get("title") or "?", 80))
    res = r.get("result")
    if res == "needs_confirm":
        out = "- NOT closed, needs confirm: %s: %s." % (
            who, "; ".join(str(w.get("text")) for w in r.get("warnings") or []) or r.get("detail"))
        return out + ("\n    its ask: %s" % _one_line(r["ask"], 600) if r.get("ask") else "")
    word = {"closed": "Closed", "already_ended": "Already ended"}.get(res, "NOT closed (%s)" % (res or "?"))
    return "- %s: %s: %s" % (word, who, r.get("detail") or "")


def format_session_list(rows, days: int, *, profile: str | None = None, live_only: bool = False,
                        needs_attention_only: bool = False, limit: int = 60,
                        max_chars: int = 40_000, who: str = "you", profiles=None) -> str:
    """The roster as text. Counts cover ALL rows (every account); filters and the `limit`
    / size cap say exactly how many rows they left out and which open ones. `profiles`: the
    configured profile ids, so an account with no session still shows with a zero."""
    rows = [r for r in rows if isinstance(r, dict)]
    c = counts(rows)
    if not rows:
        return "No sessions in the last %d day(s), on any account." % days
    head = ["%d session(s) in the last %d day(s), all accounts: %s." % (c["total"], days,
                                                                      counts_text(c)),
            "Open (not ended) per account: %s." % open_by_profile_text(c, profiles),
            LEGEND]
    shown = rows
    filters = []
    if profile:
        shown = [r for r in shown if r.get("profile") == profile]
        filters.append("account %s" % profile)
    if live_only:
        shown = [r for r in shown if r.get("live")]
        filters.append("live_only (process running)")
    if needs_attention_only:
        shown = [r for r in shown if state_of(r) == "needs_you"]
        filters.append("needs_attention_only (needs you)")
    shown = sort_rows(shown)
    if filters:
        keep = {id(r) for r in shown}
        dropped = sort_rows([r for r in rows if id(r) not in keep])
        line = "Filter %s: %d match." % (" + ".join(filters), len(shown))
        if dropped:
            line += " Not shown because of the filter: %d (%s)." % (len(dropped),
                                                                  _left_out_text(dropped))
        head.append(line)
    if not shown:
        head.append("Nothing matches the filter.")
        return "\n".join(head)
    limit = max(1, int(limit or 1))
    body: list[str] = []
    size = sum(len(h) + 1 for h in head) + 400       # room for the 'more' line
    n = 0
    for r in shown:
        if n >= limit:
            break
        lines = session_line(r, who)
        add = sum(len(x) + 1 for x in lines)
        if n and size + add > max_chars:
            break
        body += lines
        size += add
        n += 1
    rest = shown[n:]
    if rest:
        body.append("… %d more not shown (raise `limit` or filter): %s." % (
            len(rest), _left_out_text(rest)))
    return "\n".join(head + body)


# --------------------------------------------------------------------------------------
# alerts
# --------------------------------------------------------------------------------------
TURN_ENDED_KINDS = {"long_turn_done"}


def alert_title(kind, title) -> str:
    """An alert's title in the shared words. A long turn that ended is 'Long turn ended after
    7m': the alerts are stored as 'Finished after 7m', which reads as if the session had
    finished. A turn ending says nothing about the session's state (its own state word does)."""
    t = str(title or "")
    if kind in TURN_ENDED_KINDS:
        if t.lower().startswith("finished after"):
            t = "Long turn ended after" + t[len("finished after"):]
        elif not t:
            t = "Long turn ended"
    return t
