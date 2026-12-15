"""The canonical session state (roster.session_state / list_sessions ui_state) and the roster merge.

The rules, which hold for any data:

  * a session with no running process is "ended", never "needs you" (the one exception is by
    design: a parked background job whose card still asks the user something);
  * a live process wins over a parked job card of the same session;
  * a background job card only counts until a newer prompt or turn-end event of that session;
  * the idle notice ("waiting for your input") alone is idle, not needs you;
  * needs_attention / attention_reason always mirror ui_state / ui_reason.

Default run: each rule on a few literal values (one session at a time, no data files).
CLAUDE_HUB_LIVE=1: the same rules on the sessions of whoever runs the tests, read-only: a temp
hub DB is filled from their own Claude folders (roster refresh + their sessions' transcripts)
and cross-checked against ground truth the way ops/roster-check.py does it.
"""
import importlib.util
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import conftest
from hub import alerts, config, roster, server
from test_data_support import open_db

A = "a1a1a1a1-0000-4000-8000-000000000001"       # literal session ids; the job id is the first 8
B = "b2b2b2b2-0000-4000-8000-000000000002"
C = "c3c3c3c3-0000-4000-8000-000000000003"
T0 = datetime(2026, 12, 12, 12, 0, 0)
IDLE_NOTICE = "Claude is waiting for your input"
ASK = "Claude needs your permission to use" + " Grep"      # Claude Code's own wording


def _ms(dt):
    return int(dt.replace(tzinfo=timezone.utc).timestamp() * 1000)


def _iso(dt):
    return dt.isoformat(timespec="milliseconds") + "Z"


def _profile(tmp_path, pid="team", cards=None):
    """A temp profile; `cards`: {job id: state.json fields} written as its job cards."""
    d = Path(tmp_path) / pid
    for short, card in (cards or {}).items():
        (d / "jobs" / short).mkdir(parents=True, exist_ok=True)
        (d / "jobs" / short / "state.json").write_text(json.dumps(card), encoding="utf-8")
    (d / "projects").mkdir(parents=True, exist_ok=True)
    return config.Profile(id=pid, config_dir=d)


@pytest.fixture
def alive(monkeypatch):
    """pid_alive answers from this set instead of asking Windows."""
    pids = set()
    monkeypatch.setattr(roster, "pid_alive", lambda pid, proc_start=None: pid in pids)
    return pids


def _st(**kw):
    base = dict(live=True, kind="interactive", status="idle", state=None, status_at=T0 - timedelta(minutes=5))
    base.update(kw)
    return roster.session_state(**base)


# ---------------------------------------------------------------------------------------
# merge: `claude agents` + sessions/<pid>.json + job cards -> one row per session
# ---------------------------------------------------------------------------------------
def _parked_and_live(sid=A):
    """`claude agents` lists a session twice: its parked background job (no pid, state blocked)
    and the live process that resumed it."""
    return [{"id": sid[:8], "kind": "background", "sessionId": sid, "state": "blocked", "cwd": "C:\\x",
             "name": "nightly", "startedAt": _ms(T0 - timedelta(hours=9))},
            {"pid": 4101, "kind": "interactive", "sessionId": sid, "status": "busy", "cwd": "C:\\x",
             "name": "nightly", "startedAt": _ms(T0 - timedelta(hours=1))}]


def test_merge_live_process_wins_over_parked_job_card(tmp_path, alive):
    alive.add(4101)
    files = [{"pid": 4101, "sessionId": A, "cwd": "C:\\x", "kind": "interactive", "status": "busy",
              "entrypoint": "sdk-cli", "statusUpdatedAt": _ms(T0)}]
    rows = {r["session_id"]: r for r in roster._merge(_profile(tmp_path), _parked_and_live(), files, True)}
    r = rows[A]
    assert (r["live"], r["pid"], r["kind"], r["status"]) == (True, 4101, "interactive", "busy")
    assert r["state"] == "blocked" and r["bg_id"] == A[:8]          # the raw card, kept for display
    assert r["status_at"] == T0 and len(rows) == 1


def test_merge_without_session_file_takes_kind_from_live_entry(tmp_path, alive):
    """The same list while sessions/*.json is not readable (between writes): the pid-less
    background entry comes first, the live interactive one must still decide kind and status."""
    alive.add(4101)
    rows = {r["session_id"]: r for r in roster._merge(_profile(tmp_path), _parked_and_live(), [], True)}
    r = rows[A]
    assert (r["live"], r["pid"], r["kind"], r["status"]) == (True, 4101, "interactive", "busy")


def test_merge_parked_workers_carry_their_card_time(tmp_path, alive):
    alive.add(4202)
    card_at = T0 - timedelta(hours=5, minutes=22)
    cards = {A[:8]: {"sessionId": A, "state": "working", "tempo": "blocked", "updatedAt": _iso(card_at)},
             B[:8]: {"sessionId": B, "state": "done", "tempo": "idle", "updatedAt": _iso(card_at + timedelta(hours=1)),
                     "providerEnv": {"never": "read"}},
             C[:8]: {"sessionId": C, "state": "working", "tempo": "active", "updatedAt": _iso(T0)}}
    agents = [{"id": A[:8], "kind": "background", "sessionId": A, "state": "blocked"},
              {"id": B[:8], "kind": "background", "sessionId": B, "state": "done"},
              {"id": C[:8], "kind": "background", "sessionId": C, "state": "working"}]
    files = [{"pid": 4202, "sessionId": C, "kind": "bg", "jobId": C[:8], "status": "busy",
              "statusUpdatedAt": _ms(T0)}]
    rows = {r["session_id"]: r for r in roster._merge(_profile(tmp_path, cards=cards), agents, files, True)}
    for sid, state, at in ((A, "blocked", card_at), (B, "done", card_at + timedelta(hours=1))):
        r = rows[sid]
        assert (r["live"], r["pid"], r["kind"], r["state"]) == (False, None, "background", state)
        assert r["status_at"] == at                                   # no process: the card's own time
    w = rows[C]
    assert (w["live"], w["kind"], w["status"], w["state"]) == (True, "background", "busy", "working")
    assert roster.read_job_card(_profile(tmp_path), B[:8]).keys() == {"sessionId", "state", "tempo", "updatedAt"}


def test_merge_marks_a_dead_interactive_session_ended(tmp_path, alive):
    files = [{"pid": 4303, "sessionId": A, "kind": "interactive", "status": "busy"}]       # its process is gone
    r = roster._merge(_profile(tmp_path), [], files, True)[0]
    assert (r["live"], r["status"]) == (False, "ended")


# ---------------------------------------------------------------------------------------
# the rules on roster.session_state
# ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("extra", [
    dict(kind="interactive", status="busy"),
    dict(kind="interactive", status="waiting"),
    dict(kind="interactive", status="idle", ev=("Notification", "permission_prompt", T0, ASK)),
    dict(kind="interactive", status="idle", ev=("StopFailure", None, T0, "rate limited")),
    dict(kind="interactive", status="idle", last_role="assistant", last_text="Shall I go on?"),
    dict(kind="interactive", status="idle", desktop=("blocked", "Approve?")),
    dict(kind="background", status="busy", state="working"),
    dict(kind="background", status=None, state="done"),
    dict(kind="background", status=None, state=None),
])
def test_no_process_means_ended_never_needs_you(extra):
    s = _st(live=False, **extra)
    assert (s["ui_state"], s["ui_reason"], s["parked"], s["detail"]) == ("ended", None, False, None)


def test_the_one_parked_exception_and_its_staleness():
    """A background job with no process whose card still says blocked is parked: needs you. The
    card stops counting once the session had a prompt or a turn end after it."""
    card = T0
    base = dict(live=False, kind="background", status=None, state="blocked", status_at=card)
    s = _st(**base, last_role="assistant", last_text="Reply yes to run the long tests, or no to skip them.")
    assert (s["ui_state"], s["ui_reason"], s["parked"]) == ("needs_you", "blocked", True)
    assert "Reply yes" in s["detail"]
    assert _st(**base, last_turn_at=card + timedelta(seconds=1))["parked"]          # its own Stop
    assert _st(**base, last_ts=card + timedelta(minutes=3))["parked"]               # a late system line
    for moved_on in (dict(last_turn_at=card + timedelta(hours=2)), dict(last_ts=card + timedelta(hours=2))):
        s = _st(**base, **moved_on)                                                 # resumed elsewhere since
        assert (s["ui_state"], s["parked"], s["state"]) == ("ended", False, None)
    assert _st(**dict(base, state="done"))["ui_state"] == "ended"


def test_a_live_process_wins_over_a_parked_card():
    # a card is never the state of a different (non-background) live process
    s = _st(kind="interactive", status="busy", state="blocked")
    assert (s["ui_state"], s["ui_reason"], s["state"]) == ("working", None, None)
    assert _st(kind="interactive", status="idle", state="blocked")["ui_state"] == "idle"
    # the live background worker's own card does count
    assert _st(kind="background", status="busy", state="blocked")["ui_reason"] == "blocked"
    assert _st(kind="background", status="busy", state="working")["ui_state"] == "working"


def test_idle_notice_alone_is_idle():
    s = _st(status="idle", ev=("Notification", "idle_prompt", T0, IDLE_NOTICE))
    assert (s["ui_state"], s["ui_reason"]) == ("idle", None)
    # ... unless the last reply asked something: then it is a question for the user
    s = _st(status="idle", ev=("Notification", "idle_prompt", T0, IDLE_NOTICE), last_role="assistant",
            last_text="I can do either. Which one do you want?")
    assert (s["ui_state"], s["ui_reason"]) == ("needs_you", "question")
    assert "Which one" in s["detail"]


def test_permission_prompt_pending_until_status_changes():
    ev = ("Notification", "permission_prompt", T0, ASK)
    s = _st(status="busy", ev=ev)
    assert (s["ui_state"], s["ui_reason"], s["detail"]) == ("needs_you", "permission_prompt", ev[3])
    # a transcript line written after it (e.g. away_summary) does not end it
    assert _st(status="busy", ev=ev, last_ts=T0 + timedelta(minutes=4))["ui_state"] == "needs_you"
    # the process rewrote its status after the prompt: answered
    assert _st(status="busy", ev=ev, status_at=T0 + timedelta(seconds=30))["ui_state"] == "working"


def test_status_and_hooks():
    # busy after a Stop (background tasks still running) stays working
    assert _st(status="busy", ev=("Stop", None, T0, None))["ui_state"] == "working"
    # a turn started after the last status write: working before the file says so
    assert _st(status="idle", ev=("UserPromptSubmit", None, T0, None))["ui_state"] == "working"
    assert _st(status="idle", ev=("UserPromptSubmit", None, T0, None), status_at=T0 + timedelta(seconds=9))[
        "ui_state"] == "idle"
    assert _st(status="waiting")["ui_reason"] == "waiting"
    assert _st(ev=("StopFailure", None, T0, "rate limited"))["ui_reason"] == "stop_failure"
    assert _st(desktop=("blocked", "Approve the edit?"))["ui_reason"] == "desktop_blocked"
    for s in (_st(), _st(status="busy"), _st(status="waiting"), _st(live=False)):
        assert s["ui_state"] in roster.UI_STATES
        assert (s["ui_reason"] is None) == (s["ui_state"] != "needs_you")
        assert s["ui_reason"] is None or s["ui_reason"] in roster.UI_REASONS


# ---------------------------------------------------------------------------------------
# one background session through refresh + list_sessions (the wiring of the rules)
# ---------------------------------------------------------------------------------------
def test_parked_job_through_refresh_and_list_sessions(tmp_path, monkeypatch, alive):
    """A background job is retired while its card asks the user something: parked, needs you.
    Its own Stop and the idle notice right after the card change nothing. Once the session gets
    a new prompt (someone resumed it elsewhere) the card is history: ended."""
    card_at = T0 - timedelta(hours=2)
    prof = _profile(tmp_path, cards={A[:8]: {"sessionId": A, "state": "working", "tempo": "blocked",
                                              "updatedAt": _iso(card_at)}})
    agents = [{"id": A[:8], "kind": "background", "sessionId": A, "state": "blocked", "cwd": "C:\\x", "name": "job"}]
    monkeypatch.setattr(roster, "run_agents", lambda p, timeout=None: (agents, None))
    monkeypatch.setattr(roster, "_utcnow", lambda: T0)
    conn = open_db(tmp_path)
    roster.refresh(conn, [prof])
    conn.execute("INSERT INTO sessions(profile, session_id, last_ts, last_text, last_role) VALUES ('team', ?, ?, ?, "
                 "'assistant')", [A, card_at, "Reply yes to run the long tests, or no to skip them."])

    def event(at, name, ntype=None, msg=None):
        conn.execute("INSERT INTO hook_events(ts, profile, session_id, event, notification_type, message) "
                     "VALUES (?, 'team', ?, ?, ?, ?)", [at, A, name, ntype, msg])

    def row():
        r = roster.get_session(conn, "team", A)
        assert r["needs_attention"] == (r["ui_state"] == "needs_you") and r["attention_reason"] == r["ui_reason"]
        return r

    r = row()
    assert (r["live"], r["ui_state"], r["ui_reason"], r["parked"]) == (False, "needs_you", "blocked", True)
    assert r["state"] == "blocked" and "Reply yes" in r["attention_detail"] and r["send_via"] == "resume"
    event(card_at + timedelta(seconds=1), "Stop")
    event(card_at + timedelta(seconds=61), "Notification", "idle_prompt", IDLE_NOTICE)
    assert row()["parked"] and row()["ui_state"] == "needs_you"
    event(card_at + timedelta(hours=1), "UserPromptSubmit")              # resumed elsewhere, after the card
    r = row()
    assert (r["live"], r["ui_state"], r["ui_reason"], r["parked"]) == (False, "ended", None, False)
    assert r["state"] is None and r["job_state"] == "blocked"           # the raw card value stays visible
    assert not r["needs_attention"] and r["attention_reason"] is None and r["send_via"] == "resume"
    assert server.ui_state(r) == "ended"                                # what the app badge reads


def test_live_process_over_card_through_refresh_and_list_sessions(tmp_path, monkeypatch, alive):
    alive.add(4101)
    prof = _profile(tmp_path, cards={A[:8]: {"sessionId": A, "state": "working", "tempo": "blocked",
                                              "updatedAt": _iso(T0 - timedelta(hours=9))}})
    files = [{"pid": 4101, "sessionId": A, "cwd": "C:\\x", "kind": "interactive", "status": "busy",
              "entrypoint": "sdk-cli", "statusUpdatedAt": _ms(T0)}]
    monkeypatch.setattr(roster, "run_agents", lambda p, timeout=None: (_parked_and_live(), None))
    monkeypatch.setattr(roster, "read_session_files", lambda p: files)
    monkeypatch.setattr(roster, "_utcnow", lambda: T0)
    conn = open_db(tmp_path)
    roster.refresh(conn, [prof])
    r = roster.get_session(conn, "team", A)
    assert (r["live"], r["kind"], r["status"], r["ui_state"], r["ui_reason"]) == \
        (True, "interactive", "busy", "working", None)
    assert r["state"] is None and r["job_state"] == "blocked" and not r["parked"]
    assert server.ui_state(r) == "working"


def test_idle_notice_through_list_sessions(tmp_path, alive):
    alive.add(os.getpid())
    conn = open_db(tmp_path)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    conn.execute("INSERT INTO roster(profile, session_id, pid, live, kind, status, status_at, source, seen_at) VALUES "
                 "('team', ?, ?, true, 'interactive', 'idle', ?, 'file', ?)",
                 [B, os.getpid(), now - timedelta(minutes=10), now])
    for name, ntype, msg in (("UserPromptSubmit", None, None), ("Stop", None, None),
                             ("Notification", "idle_prompt", IDLE_NOTICE)):
        alerts.record_event(conn, "team", {"hook_event_name": name, "session_id": B, "notification_type": ntype,
                                           "message": msg})
    r = roster.get_session(conn, "team", B)
    assert (r["ui_state"], r["ui_reason"], r["needs_attention"]) == ("idle", None, False)


def test_server_ui_state_passes_the_canonical_value_through():
    assert server.ui_state({"ui_state": "working", "live": True, "state": "blocked", "status": "busy"}) == "working"
    assert server.ui_state({"ui_state": "ended", "needs_attention": True}) == "ended"
    assert server.ui_state({"live": True, "status": "busy"}) == "working"         # legacy fallback


# ---------------------------------------------------------------------------------------
# ops/roster-check.py: ground truth vs the roster
# ---------------------------------------------------------------------------------------
def _check_module():
    spec = importlib.util.spec_from_file_location("roster_check", Path(__file__).parents[1] / "ops" / "roster-check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_roster_check_agrees_with_the_roster_and_flags_a_wrong_row(tmp_path, monkeypatch, alive):
    """Two literal sessions: a retired background job that was resumed elsewhere after its card
    (ended) and a live process over a parked card (working). The hub's rows match the check's
    ground truth; rows that claim "needs you" for them are flagged."""
    alive.add(4101)
    card_at = T0 - timedelta(hours=9)
    cards = {A[:8]: {"sessionId": A, "state": "working", "tempo": "blocked", "updatedAt": _iso(card_at)},
             B[:8]: {"sessionId": B, "state": "working", "tempo": "blocked", "updatedAt": _iso(card_at)}}
    prof = _profile(tmp_path, cards=cards)
    agents = _parked_and_live(A) + [{"id": B[:8], "kind": "background", "sessionId": B, "state": "blocked"}]
    files = [{"pid": 4101, "sessionId": A, "cwd": "C:\\x", "kind": "interactive", "status": "busy",
              "entrypoint": "sdk-cli", "statusUpdatedAt": _ms(T0)}]
    mod = _check_module()
    for m in (roster, mod.roster):
        monkeypatch.setattr(m, "run_agents", lambda p, timeout=None: (agents, None))
        monkeypatch.setattr(m, "read_session_files", lambda p: files)
    monkeypatch.setattr(roster, "_utcnow", lambda: T0)
    resumed_at = card_at + timedelta(hours=2)
    monkeypatch.setattr(mod, "last_user_prompt", lambda p, sid: resumed_at if sid == B else None)
    conn = open_db(tmp_path)
    roster.refresh(conn, [prof])
    conn.execute("INSERT INTO hook_events(ts, profile, session_id, event) VALUES (?, 'team', ?, 'UserPromptSubmit')",
                 [resumed_at, B])
    rows = roster.list_sessions(conn, include_inactive_days=2)
    by = {r["session_id"]: r for r in rows}
    assert by[A]["ui_state"] == "working" and by[B]["ui_state"] == "ended"
    facts = {"team": mod.truth(prof)}
    assert mod.compare(rows, facts, T0) == []
    wrong = [dict(by[A], ui_state="needs_you", ui_reason="blocked", needs_attention=True,
                  attention_reason="blocked", state="blocked"),
             dict(by[B], ui_state="needs_you", ui_reason="blocked", needs_attention=True,
                  attention_reason="blocked", parked=True)]
    flagged = {(m["session_id"], m["field"]) for m in mod.compare(wrong, facts, T0)}
    assert {(A, "state"), (A, "ui_state"), (B, "ui_state")} <= flagged


# ---------------------------------------------------------------------------------------
# CLAUDE_HUB_LIVE=1: the same rules on the sessions of whoever runs the tests (read-only)
# ---------------------------------------------------------------------------------------
live = pytest.mark.skipif(not conftest.LIVE, reason="set CLAUDE_HUB_LIVE=1 to check the rules on this PC's own sessions")


@live
def test_live_rules_hold_for_every_session(live_hub):
    rows = live_hub.rows
    for r in rows:
        who = "%s %s" % (r["profile"], r["session_id"][:8])
        assert r["ui_state"] in roster.UI_STATES, who
        assert r["needs_attention"] == (r["ui_state"] == "needs_you"), who
        assert r["attention_reason"] == r["ui_reason"], who
        assert (r["ui_reason"] is None) == (r["ui_state"] != "needs_you"), who
        assert r["ui_reason"] is None or r["ui_reason"] in roster.UI_REASONS, who
        bg = r["kind"] in ("background", "bg")
        if not r["live"]:
            # no running process: ended, unless it is a parked background job blocked on the user
            assert r["send_via"] == "resume", who
            if r["ui_state"] != "ended":
                assert (r["ui_state"], r["ui_reason"], r["parked"]) == ("needs_you", "blocked", True), who
                assert bg and str(r["job_state"]).lower() == "blocked" and r["state"] == r["job_state"], who
            else:
                assert not r["parked"] and not r["needs_attention"], who
        else:
            assert r["ui_state"] != "ended" and not r["parked"] and r["send_via"] in ("pipe", "none"), who
            if not bg:
                # a live process wins over a parked job card: the card is not its state
                assert r["state"] is None and r["ui_reason"] != "blocked", who
        assert server.ui_state(r) == r["ui_state"], who
    # counts add up: everything that is not ended has a process or is parked
    open_ = [r for r in rows if r["ui_state"] != "ended"]
    assert len(open_) == sum(1 for r in rows if r["live"]) + sum(1 for r in rows if r["parked"])
    # the roster holds one row per session and profile, each from a known profile
    keys = [(r["profile"], r["session_id"]) for r in rows]
    assert len(keys) == len(set(keys)) and {p for p, _ in keys} <= {p.id for p in live_hub.profiles}


def _unexplained(mism, facts, conn):
    """Mismatches the temp hub can't be blamed for: it has no hook events, so for a background
    job that was resumed between 2 and 30 minutes after its card (or whose transcript was not in
    the bounded ingest) only the transcript's last line could have told it."""
    out = []
    for m in mism:
        t = (facts.get(m["profile"]) or {}).get(m["session_id"]) or {}
        if m["field"] in ("ui_state", "parked") and t.get("live") is None and t.get("is_bg"):
            prompt, card = t.get("last_prompt"), t.get("card_at")
            ingested = conn.execute("SELECT count(*) FROM sessions WHERE profile = ? AND session_id = ?",
                                    [m["profile"], m["session_id"]]).fetchone()[0]
            if not ingested or (prompt and card and prompt <= card + roster.CARD_TRANSCRIPT_SLACK):
                continue
        out.append(m)
    return out


@live
def test_live_roster_matches_ground_truth(tmp_path, real_env):
    """A fresh roster refresh over this PC's own Claude folders against ground truth read the
    same moment (`claude agents`, sessions/*.json, pid liveness, job cards, transcripts): field
    by field, the way ops/roster-check.py does it. Fields of live processes can change between
    the two looks, so those only count when they differ in two rounds."""
    profiles = conftest.real_profiles()
    if not profiles:
        pytest.skip("no Claude data on this PC")
    mod = _check_module()
    conn = open_db(tmp_path)
    rounds = []
    for attempt in range(2):
        roster.refresh(conn, profiles)
        conftest.ingest_sample(conn, profiles)
        rows = roster.list_sessions(conn, include_inactive_days=2)
        facts = {p.id: mod.truth(p) for p in profiles}
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        rounds.append(_unexplained(mod.compare(rows, facts, now), facts, conn))
        if not any(m["volatile"] for m in rounds[-1]):
            break
        time.sleep(5)
    if not rows:
        pytest.skip("no sessions in the last 2 days on this PC")
    again = {(m["profile"], m["session_id"], m["field"]) for m in rounds[-1]}
    left = [m for m in rounds[0] if not m["volatile"] or (m["profile"], m["session_id"], m["field"]) in again]
    assert left == [], "\n".join("%s %s %s: roster=%r truth=%r (%s)" % (
        m["profile"], m["session_id"][:8], m["field"], m["api"], m["truth"], m["why"]) for m in left)
