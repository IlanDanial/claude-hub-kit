"""Cross-check the hub's session roster (/api/sessions) against ground truth, read-only.

    python ops/roster-check.py                      # the running hub (port from config.json)
    python ops/roster-check.py --port 8799          # another instance (same api_token)
    python ops/roster-check.py --url http://127.0.0.1:8799 --token-file <config.json>
    python ops/roster-check.py --json               # mismatches as JSON

Ground truth, for every profile in config.json:
  * `claude agents --json --all` (CLAUDE_CONFIG_DIR set to the profile's config folder,
    removed for the standard folder; every inherited CLAUDE*/ANTHROPIC_* variable cleared);
  * sessions/<pid>.json (key fields only; *.key files are never opened) and whether that
    pid is alive (checked against the file's procStart, so a reused pid doesn't count);
  * jobs/<id8>/state.json of background sessions (state, tempo, updatedAt only);
  * for a background session with no process: the time of the last real user prompt in
    its transcript (a `claude -p --resume` copy that ran after the job card was written
    means the card no longer describes the session), and whether the same session id has a
    newer job card or a live process under another profile (moved to that account).

Checks (field by field): live, pid, kind, status, state, ui_state, needs_attention /
attention_reason / ui_reason consistency, parked, send_via. Live-process fields can lag
the roster's 15 s refresh, so a mismatch on them is only reported if it is still there
after a second round (--rounds, default 2, 16 s apart).

Prints one line per mismatch and exits 1 if there is any, 0 if none, 2 if the hub or a
profile could not be read. Never writes anything and never touches a session.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from hub import config as hubconfig  # noqa: E402
from hub import roster  # noqa: E402  (only its read-only primitives: pid_alive, run_agents,
#                                       read_session_files, read_job_card)

CARD_SLACK = timedelta(seconds=120)
BUSY = ("busy", "work", "running", "thinking", "streaming", "tool", "compact")
WAIT = ("wait", "input", "permission", "elicit", "blocked")
PROMPT_REASONS = ("permission_prompt", "elicitation_dialog", "agent_needs_input", "waiting",
                  "blocked", "desktop_blocked")
STATES = ("working", "needs_you", "idle", "ended")


def _utc(ms):
    if isinstance(ms, (int, float)) and ms > 0:
        return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).replace(tzinfo=None)
    return None


def _iso(s):
    if not isinstance(s, str) or not s:
        return None
    try:
        d = datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return d.astimezone(timezone.utc).replace(tzinfo=None) if d.tzinfo else d


def _kind(k):
    return "background" if k in ("bg", "background") else k


# --------------------------------------------------------------------------------------
# ground truth
# --------------------------------------------------------------------------------------
def last_user_prompt(profile, session_id) -> datetime | None:
    """The newest real user prompt in a session's transcript (not a tool result, not meta)."""
    best = None
    for path in Path(profile.config_dir, "projects").glob("*/%s.jsonl" % session_id):
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if '"type":"user"' not in line and '"type": "user"' not in line:
                        continue
                    try:
                        o = json.loads(line)
                    except ValueError:
                        continue
                    if o.get("type") != "user" or o.get("isMeta") or o.get("isSidechain"):
                        continue
                    c = (o.get("message") or {}).get("content")
                    real = isinstance(c, str) or (isinstance(c, list) and any(
                        isinstance(b, dict) and b.get("type") == "text" for b in c))
                    ts = _iso(o.get("timestamp"))
                    if real and ts and (best is None or ts > best):
                        best = ts
        except OSError:
            continue
    return best


def truth(profile) -> dict:
    """{session_id: facts} for one profile, plus '_error'."""
    agents, err = roster.run_agents(profile, timeout=60)
    out: dict = {"_error": err}
    for f in roster.read_session_files(profile):
        alive = roster.pid_alive(f.get("pid"), f.get("procStart"))
        t = out.setdefault(f["sessionId"], {"procs": [], "agents": []})
        t["procs"].append({"pid": f.get("pid"), "alive": alive, "kind": _kind(f.get("kind")),
                           "status": f.get("status"), "job": f.get("jobId"),
                           "status_at": _utc(f.get("statusUpdatedAt") or f.get("updatedAt"))})
    for a in agents:
        t = out.setdefault(a["sessionId"], {"procs": [], "agents": []})
        t["agents"].append(a)
        pid = a.get("pid")
        if isinstance(pid, int) and not any(p["pid"] == pid for p in t["procs"]):
            t["procs"].append({"pid": pid, "alive": roster.pid_alive(pid), "kind": _kind(a.get("kind")),
                               "status": a.get("status"), "job": a.get("id"), "status_at": None})
    for sid, t in list(out.items()):
        if sid == "_error":
            continue
        live = [p for p in t["procs"] if p["alive"]]
        t["live"] = live[0] if live else None
        bg = next((a for a in t["agents"] if _kind(a.get("kind")) == "background"), None)
        short = (bg or {}).get("id") or next((p["job"] for p in t["procs"] if p["job"]), None)
        card = roster.read_job_card(profile, short) if short else None
        t["card"] = card
        t["bg_state"] = (bg or {}).get("state")
        if card and card.get("tempo") == "blocked" and card.get("state") == "working":
            t["bg_state"] = "blocked"
        t["bg_state"] = t["bg_state"] or (card or {}).get("state")
        t["card_at"] = _iso((card or {}).get("updatedAt"))
        t["is_bg"] = bg is not None or any(p["kind"] == "background" for p in t["procs"])
        t["parked"] = False
        if t["live"] is None and t["is_bg"] and t["bg_state"] == "blocked":
            prompt = last_user_prompt(profile, sid)
            t["last_prompt"] = prompt
            t["parked"] = not (prompt and t["card_at"] and prompt > t["card_at"] + CARD_SLACK)
    return out


# --------------------------------------------------------------------------------------
# compare
# --------------------------------------------------------------------------------------
def compare(rows: list[dict], facts: dict[str, dict], now: datetime) -> list[dict]:
    mism = []

    def bad(prof, sid, field, api, want, why, volatile=False):
        mism.append({"profile": prof, "session_id": sid, "field": field, "api": api,
                     "truth": want, "why": why, "volatile": volatile})

    api = {(r.get("profile"), r.get("session_id")): r for r in rows}
    for prof, sessions in facts.items():
        for sid, t in sessions.items():
            if sid == "_error":
                continue
            r = api.get((prof, sid))
            lv = t["live"]
            if lv and r is None:
                bad(prof, sid, "present", None, True, "a live process (pid %s) is missing from /api/sessions"
                    % lv["pid"], volatile=True)
                continue
            if t["parked"] and r is None:
                continue        # out of the days window: fine
            if r is None:
                continue
            # closed through the hub (hub/closing.py) and no newer job card: rightly shown as ended
            closed = _iso(r.get("closed_at"))
            parked = t["parked"] and not (closed and (t["card_at"] is None or t["card_at"] <= closed + roster.CLOSE_SLACK))
            if bool(r.get("live")) != bool(lv):
                bad(prof, sid, "live", r.get("live"), bool(lv),
                    "pid %s alive" % lv["pid"] if lv else "no live process", volatile=True)
                continue
            if lv:
                if r.get("pid") != lv["pid"]:
                    bad(prof, sid, "pid", r.get("pid"), lv["pid"], "the live process", volatile=True)
                if _kind(r.get("kind")) != lv["kind"]:
                    bad(prof, sid, "kind", r.get("kind"), lv["kind"], "kind of the live process")
                if (r.get("status") or None) != (lv["status"] or None):
                    bad(prof, sid, "status", r.get("status"), lv["status"], "the live process's status",
                        volatile=True)
                if lv["kind"] != "background" and r.get("state") is not None:
                    bad(prof, sid, "state", r.get("state"), None,
                        "a non-background process runs the session: the job card (%s) is not its state"
                        % t["bg_state"])
            # the canonical state
            ui = r.get("ui_state")
            reason = r.get("ui_reason", r.get("attention_reason"))
            if ui not in STATES:
                bad(prof, sid, "ui_state", ui, "one of " + "|".join(STATES), "missing/unknown")
                continue
            if bool(r.get("needs_attention")) != (ui == "needs_you"):
                bad(prof, sid, "needs_attention", r.get("needs_attention"), ui == "needs_you",
                    "must equal ui_state == needs_you")
            if (r.get("attention_reason") or None) != ((reason or None) if ui == "needs_you" else None):
                bad(prof, sid, "attention_reason", r.get("attention_reason"), reason if ui == "needs_you" else None,
                    "must equal ui_reason")
            if not lv:
                want = "needs_you" if parked else "ended"
                if ui != want:
                    why = ("parked background job blocked on the user (card %s)" % t["card_at"]) if parked \
                        else ("no process; job card %s%s%s" % (t["bg_state"] or "-",
                              ", resumed since (prompt %s)" % t.get("last_prompt") if t.get("last_prompt") else "",
                              ", moved to %s" % t["moved_to"] if t.get("moved_to") else ""))
                    bad(prof, sid, "ui_state", "%s(%s)" % (ui, reason) if reason else ui, want, why)
                if "parked" in r and bool(r.get("parked")) != parked:
                    bad(prof, sid, "parked", r.get("parked"), parked, "background job card / transcript")
                if r.get("send_via") != "resume":
                    bad(prof, sid, "send_via", r.get("send_via"), "resume", "no live process")
                if not t["is_bg"] and r.get("status") != "ended":
                    bad(prof, sid, "status", r.get("status"), "ended", "no live process")
                continue
            if r.get("send_via") not in ("pipe", "none"):
                bad(prof, sid, "send_via", r.get("send_via"), "pipe|none", "live process")
            st = str(lv["status"] or "").lower()
            busy = any(w in st for w in BUSY)
            waiting = any(w in st for w in WAIT)
            if ui == "ended":
                bad(prof, sid, "ui_state", ui, "working|needs_you|idle", "pid %s alive" % lv["pid"], volatile=True)
            elif busy and not waiting and ui != "working" and not (ui == "needs_you" and reason in PROMPT_REASONS):
                bad(prof, sid, "ui_state", "%s(%s)" % (ui, reason) if reason else ui, "working",
                    "status %s and no prompt on screen" % lv["status"], volatile=True)
            elif ui == "needs_you" and reason == "blocked" and not (
                    lv["kind"] == "background" and t["bg_state"] == "blocked"):
                bad(prof, sid, "ui_state", "needs_you(blocked)", "working" if busy else "idle|needs_you",
                    "the job card (%s) belongs to a parked worker, not to the live %s process"
                    % (t["bg_state"], lv["kind"]))
            elif not busy and ui == "working" and r.get("last_event") != "UserPromptSubmit":
                bad(prof, sid, "ui_state", ui, "idle|needs_you", "status %s" % lv["status"], volatile=True)
    # rows the API shows live that ground truth doesn't
    for (prof, sid), r in api.items():
        if r.get("live") and prof in facts and not (facts[prof].get(sid) or {}).get("live"):
            bad(prof, sid, "live", True, False, "no live process for this session", volatile=True)
    return mism


def fetch(url: str, token: str, days: int) -> list[dict]:
    req = urllib.request.Request(url.rstrip("/") + "/api/sessions?days=%d" % days,
                                 headers={"Authorization": "Bearer " + token})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)


def mark_moved(facts: dict[str, dict]) -> dict[str, dict]:
    """A parked job whose session id has a newer job card or a live process under another
    profile was moved to that account: its old card no longer waits on the user."""
    for prof, sessions in facts.items():
        for sid, t in sessions.items():
            if sid == "_error" or not t.get("parked"):
                continue
            for other, theirs in facts.items():
                o = theirs.get(sid) if other != prof else None
                if o and (o.get("live") or (o.get("card_at") and t.get("card_at")
                                            and o["card_at"] > t["card_at"] + CARD_SLACK)):
                    t["parked"], t["moved_to"] = False, other
    return facts


def one_round(url, token, days, profiles):
    facts = mark_moved({p.id: truth(p) for p in profiles})
    rows = fetch(url, token, days)
    return compare(rows, facts, datetime.now(timezone.utc).replace(tzinfo=None)), facts, rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--url", help="hub base URL (default http://127.0.0.1:<port>)")
    ap.add_argument("--port", type=int, help="hub port (default: config.json's)")
    ap.add_argument("--token-file", help="config.json holding api_token (default: the hub's)")
    ap.add_argument("--days", type=int, default=2)
    ap.add_argument("--rounds", type=int, default=2, help="rounds for volatile fields (16 s apart)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    cfg = hubconfig.peek()          # read-only: this check never creates or changes config.json
    token = cfg.api_token
    if a.token_file:
        token = json.loads(Path(a.token_file).read_text(encoding="utf-8"))["api_token"]
    url = a.url or "http://127.0.0.1:%d" % (a.port or cfg.port)
    try:
        mism, facts, rows = one_round(url, token, a.days, cfg.profiles)
        for _ in range(max(0, a.rounds - 1)):
            if not any(m["volatile"] for m in mism):
                break
            time.sleep(16)
            again, facts, rows = one_round(url, token, a.days, cfg.profiles)
            keep = {(m["profile"], m["session_id"], m["field"]) for m in again}
            mism = [m for m in mism if not m["volatile"] or (m["profile"], m["session_id"], m["field"]) in keep]
    except (urllib.error.URLError, OSError, ValueError) as e:
        print("roster-check: cannot read %s: %s" % (url, e), file=sys.stderr)
        return 2
    errors = {p: f["_error"] for p, f in facts.items() if f.get("_error")}
    live = {p: sum(1 for k, t in f.items() if k != "_error" and t["live"]) for p, f in facts.items()}
    parked = {p: sum(1 for k, t in f.items() if k != "_error" and t["parked"]) for p, f in facts.items()}
    if a.json:
        print(json.dumps({"url": url, "live": live, "parked": parked, "errors": errors,
                          "mismatches": mism}, default=str, indent=1))
    else:
        print("roster-check %s: %d API rows; live processes %s; parked %s%s" % (
            url, len(rows), live, parked, ("; agents errors %s" % errors) if errors else ""))
        for m in mism:
            print("MISMATCH %-8s %s %-16s api=%-22s truth=%-22s %s" % (
                m["profile"], m["session_id"][:8], m["field"], m["api"], m["truth"], m["why"]))
        print("%d mismatch(es)" % len(mism))
    if errors:
        return 2
    return 1 if mism else 0


if __name__ == "__main__":
    sys.exit(main())
