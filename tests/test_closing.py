"""Closing sessions (hub/closing.py, POST .../close, hub_close_session, `python -m hub close`) and the
ask on a needs-you row (the job card's `needs`).

No real session is touched: `claude` is test_dispatch's recorder (`acct`), processes are made up
(pid_alive / process_table / _terminate are fakes), except one harmless dummy process the last test
of the process section starts itself."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import types
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_data_support import open_db
from test_dispatch import _job, _session_file, acct  # noqa: F401 - fixture
from test_ops_mcp import call, hub as fake_hub  # noqa: F401 - fixture
from test_server_fakes import PASSCODE, FakeCapacity, FakeConfig, FakeIngest, FakeMessaging, bearer, make_cfg

from hub import alerts, board, closing, dispatch, drive_reports, jobs, roster, search, server, state_words
from hub import mcp_server as ms

ASK = "Which test database should project-alpha use: (a) a local copy, (b) the shared staging one, or (c) none"
REPORT = "The changelog is updated and the tests pass. Nothing was pushed."
ME = "aaaabbbb-0000-4000-8000-00000000cafe"


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def iso(t):
    return t.isoformat() + "Z"


class Pc:
    """The made-up PC: which pids run (pid -> (procStart, parent pid, exe)) and what was terminated."""

    def __init__(self):
        self.procs = {900: (1, 1, "powershell.exe"), 901: (1, 1, "claude.exe"), 902: (1, 1, "windowsterminal.exe")}
        self.killed = []
        self.refuse_kill = False

    def alive(self, pid, proc_start=None):
        p = self.procs.get(pid)
        return bool(p) and (not proc_start or int(proc_start) == p[0])

    def table(self):
        return {pid: (ppid, exe) for pid, (_s, ppid, exe) in self.procs.items()}

    def terminate(self, pid):
        self.killed.append(pid)
        if self.refuse_kill:
            return False
        self.procs.pop(pid, None)
        return True


@pytest.fixture
def pc(acct, tmp_path, monkeypatch):  # noqa: F811
    p = Pc()
    p.acct, p.conn = acct, open_db(tmp_path)
    monkeypatch.setattr(roster, "pid_alive", p.alive)
    monkeypatch.setattr(dispatch, "process_table", p.table)
    monkeypatch.setattr(dispatch, "_terminate", p.terminate)
    monkeypatch.setattr(dispatch, "wait_gone", lambda pid, timeout=15.0, proc_start=None: not p.alive(pid, proc_start))
    real_cli = dispatch.run_cli

    def cli(profile, args, cwd=None, timeout=60):
        if args[0] == "stop":                      # `claude stop <id8>` ends that worker
            for f in dispatch.session_files(profile):
                if f.get("jobId") == args[1]:
                    p.procs.pop(f["pid"], None)
        return real_cli(profile, args, cwd, timeout)
    monkeypatch.setattr(dispatch, "run_cli", cli)
    # the real refresh, without `claude agents`: parked jobs come from the cards themselves
    monkeypatch.setattr(roster, "run_agents", lambda prof, timeout=None: (p.agents(prof), None))
    yield p
    p.conn.close()


def _agents(prof):
    out = []
    for f in sorted((Path(prof.config_dir) / "jobs").glob("*/state.json")):
        c = json.loads(f.read_text(encoding="utf-8"))
        out.append({"sessionId": c["sessionId"], "id": f.parent.name, "kind": "background", "state": c["state"]})
    return out


Pc.agents = staticmethod(_agents)


def card(pc, profile, sid, *, state="blocked", tempo="blocked", needs=ASK, at=None, **extra):
    d = Path(pc.acct.prof(profile).config_dir) / "jobs" / sid[:8]
    d.mkdir(parents=True, exist_ok=True)
    data = {"sessionId": sid, "state": state, "tempo": tempo, "updatedAt": iso(at or now() - timedelta(hours=3)),
            "respawnFlags": [], **extra}
    if needs:
        data["needs"] = needs
    (d / "state.json").write_text(json.dumps(data), encoding="utf-8")


def process(pc, profile, sid, pid, *, parent=900, start=5_000, status="idle", started=None, status_at=None, **extra):
    """A live claude.exe with its sessions/<pid>.json."""
    pc.procs[pid] = (start, parent, "claude.exe")
    t = started or now() - timedelta(hours=1)
    ms_ = lambda d: int(d.replace(tzinfo=timezone.utc).timestamp() * 1000)  # noqa: E731
    _session_file(pc.acct.prof(profile), sid, pid, procStart=str(start), status=status, startedAt=ms_(t),
                  statusUpdatedAt=ms_(status_at or t), **extra)


def transcript_row(pc, profile, sid, text=REPORT, at=None):
    pc.conn.execute("INSERT INTO sessions(profile, session_id, last_ts, last_text, last_role, n_prompts, custom_title) "
                    "VALUES (?, ?, ?, ?, 'assistant', 1, ?)", [profile, sid, at or now() - timedelta(hours=3), text,
                                                              "title " + sid[:4]])


def hook(pc, profile, sid, event, at=None, **extra):
    alerts.record_event(pc.conn, profile, {"hook_event_name": event, "session_id": sid, **extra})
    if at:
        pc.conn.execute("UPDATE hook_events SET ts = ? WHERE id = (SELECT max(id) FROM hook_events)", [at])


def tick(pc):
    roster.refresh(pc.conn, pc.acct.cfg.profiles)


def row(pc, profile, sid):
    return roster.get_session(pc.conn, profile, sid)


def close(pc, profile, sid, **kw):
    kw.setdefault("by", "a test")
    return closing.close(pc.conn, pc.acct.cfg, profile, sid, **kw)


def new():
    return str(uuid.uuid4())


def parked(pc, profile="client", **kw):
    sid = new()
    transcript_row(pc, profile, sid)
    card(pc, profile, sid, **kw)
    tick(pc)
    return sid


def terminal(pc, profile="team", pid=7001, **kw):
    sid = new()
    transcript_row(pc, profile, sid)
    process(pc, profile, sid, pid, **kw)
    tick(pc)
    return sid


def worker(pc, profile="client", pid=7101, state="done", tempo="idle", needs=None, inflight=None, **kw):
    sid = new()
    transcript_row(pc, profile, sid)
    card(pc, profile, sid, state=state, tempo=tempo, needs=needs, **({"inFlight": inflight} if inflight else {}))
    process(pc, profile, sid, pid, kind="bg", jobId=sid[:8], **kw)
    tick(pc)
    return sid


def codes(res):
    return {w["code"] for w in res["warnings"]}


# ----------------------------------------------------------------- the ask on a needs-you row

def test_a_parked_jobs_ask_replaces_its_last_message(pc):
    sid = parked(pc)
    hook(pc, "client", sid, "Notification", notification_type="idle_prompt", message="Claude is waiting for your input")
    r = row(pc, "client", sid)
    assert (r["ui_state"], r["ui_reason"], r["parked"]) == ("needs_you", "blocked", True)
    assert r["ask"] == ASK and r["attention_detail"] == ASK and r["last_text"] == REPORT
    text = "\n".join(state_words.session_line(r))
    assert "needs you: " + ASK in text and "last: " + REPORT in text
    dig = alerts.digest(pc.conn, since="1d")
    assert ASK in dig and "Claude is waiting for your input" not in dig
    items, _ = drive_reports.needs_you_items(pc.conn)
    assert [i["needs"] for i in items if sid[:8] in i["session"]] == [ASK]


def test_a_long_ask_is_not_cut_to_the_old_length(pc):
    long = "Decide: " + "x" * 280 + " END"
    sid = parked(pc, needs=long)
    r = row(pc, "client", sid)
    assert r["attention_detail"].endswith("END") and "END" in "\n".join(state_words.session_line(r))
    assert "END" in alerts.digest(pc.conn, since="1d")
    items, _ = drive_reports.needs_you_items(pc.conn)
    assert any(i["needs"].endswith("END") for i in items)


def test_a_live_blocked_worker_shows_its_ask(pc):
    sid = worker(pc, state="blocked", tempo="blocked", needs=ASK)
    assert row(pc, "client", sid)["attention_detail"] == ASK


def test_a_stale_cards_ask_is_never_shown(pc):
    # the card says done now, with a leftover needs
    a = worker(pc, pid=7201, state="done", tempo="idle", needs=ASK)
    assert row(pc, "client", a)["ui_state"] == "idle" and row(pc, "client", a)["ask"] is None
    # a terminal runs the session the blocked card belonged to; its own last reply asked something else
    b = new()
    transcript_row(pc, "client", b, text="Should I push the branch?")
    card(pc, "client", b)
    process(pc, "client", b, 7202)
    tick(pc)
    r = row(pc, "client", b)
    assert r["ui_reason"] == "question" and r["ask"] is None and ASK not in (r["attention_detail"] or "")
    # resumed after the card: ended, nothing asked
    c = parked(pc)
    hook(pc, "client", c, "UserPromptSubmit")
    r = row(pc, "client", c)
    assert (r["ui_state"], r["ask"], r["attention_detail"]) == ("ended", None, None)


def test_the_ask_survives_a_failed_claude_agents_call(pc, monkeypatch):
    sid = parked(pc)
    monkeypatch.setattr(roster, "run_agents", lambda prof, timeout=None: ([], "timeout after 20s"))
    tick(pc)
    assert row(pc, "client", sid)["attention_detail"] == ASK


# ----------------------------------------------------------------- closing: the three kinds

def test_a_parked_session_asks_first_then_closes_with_a_marker_only(pc):
    sid = parked(pc)
    hook(pc, "client", sid, "Notification", notification_type="idle_prompt", message="Claude is waiting for your input")
    res = close(pc, "client", sid)
    assert res["result"] == "needs_confirm" and not res["ok"] and codes(res) == {"ask"} and res["ask"] == ASK
    assert row(pc, "client", sid)["ui_state"] == "needs_you"                       # nothing happened yet
    res = close(pc, "client", sid, confirm=True)
    assert res["ok"] and res["result"] == "closed" and "resumable" in res["detail"]
    assert pc.acct.calls == [] and pc.killed == []                                # no process, no `claude rm`
    for _ in range(2):                                                            # and after a refresh
        r = row(pc, "client", sid)
        assert (r["ui_state"], r["parked"], r["needs_attention"], r["ask"]) == ("ended", False, False, None)
        assert r["can_send"] and r["send_via"] == "resume" and r["closed_at"] and r["job_state"] == "blocked"
        tick(pc)
    assert (Path(pc.acct.prof("client").config_dir) / "jobs" / sid[:8] / "state.json").exists()
    assert sid not in json.dumps(drive_reports.needs_you_items(pc.conn)[0], default=str)
    assert "NEEDS YOU" not in alerts.digest(pc.conn, since="1d")
    assert not [a for a in alerts.list_alerts(pc.conn) if a["needs_user"] and not a["resolved"]]
    assert close(pc, "client", sid)["result"] == "already_ended"


def test_an_idle_worker_is_stopped_with_claude_stop(pc):
    sid = worker(pc)
    res = close(pc, "client", sid)
    assert res["ok"] and res["result"] == "closed"
    assert [c["args"] for c in pc.acct.calls] == [["stop", sid[:8]]] and pc.killed == []
    assert row(pc, "client", sid)["ui_state"] == "ended"          # at once, before the next refresh
    tick(pc)
    assert row(pc, "client", sid)["ui_state"] == "ended"


def test_a_blocked_worker_stays_closed_though_its_card_still_says_blocked(pc):
    sid = worker(pc, state="blocked", tempo="blocked", needs=ASK)
    assert close(pc, "client", sid)["result"] == "needs_confirm"
    assert close(pc, "client", sid, confirm=True)["ok"]
    card(pc, "client", sid, at=now() + timedelta(seconds=2))      # the daemon's last write, a moment later
    tick(pc)
    assert row(pc, "client", sid)["ui_state"] == "ended"


def test_a_terminal_session_ends_only_its_own_claude_exe(pc):
    sid = terminal(pc)
    pc.procs[7050] = (6000, 7001, "node.exe")                    # something it started, e.g. a scrape
    res = close(pc, "team", sid)
    assert res["ok"] and pc.killed == [7001]
    assert 7050 in pc.procs and 900 in pc.procs                  # its children and its terminal are left alone
    assert "terminal window" in res["detail"] and "stays open" in res["detail"]
    assert row(pc, "team", sid)["ui_state"] == "ended"
    tick(pc)
    assert row(pc, "team", sid)["ui_state"] == "ended"


def test_a_terminal_that_runs_a_parked_jobs_session_is_ended_by_pid(pc):
    sid = new()
    transcript_row(pc, "client", sid)
    card(pc, "client", sid)                                       # an old blocked card under the same id
    process(pc, "client", sid, 7301)
    tick(pc)
    res = close(pc, "client", sid, confirm=True)
    assert res["ok"] and pc.killed == [7301] and pc.acct.calls == []
    tick(pc)
    assert row(pc, "client", sid)["ui_state"] == "ended"          # the card doesn't bring it back as parked


# ----------------------------------------------------------------- the process checks

def test_a_reused_pid_is_never_terminated(pc):
    sid = terminal(pc)
    pc.procs[7001] = (9_999, 900, "claude.exe")                  # the session is gone; another claude has its pid
    res = close(pc, "team", sid, confirm=True)
    assert pc.killed == [] and 7001 in pc.procs
    assert res["result"] == "already_ended"


def test_the_pid_is_checked_again_at_the_moment_of_ending(pc, monkeypatch):
    sid = terminal(pc)
    real = dispatch.stop_session

    def late(*a, **k):                                           # the pid changes hands right before the stop
        pc.procs[7001] = (9_999, 900, "claude.exe")
        return real(*a, **k)
    monkeypatch.setattr(dispatch, "stop_session", late)
    close(pc, "team", sid)
    assert pc.killed == [] and 7001 in pc.procs


def test_a_pid_that_is_not_claude_is_never_terminated(pc):
    sid = terminal(pc)
    pc.procs[7001] = (5_000, 900, "node.exe")
    res = close(pc, "team", sid, confirm=True)
    assert pc.killed == [] and res["result"] == "failed" and not res["ok"]
    assert row(pc, "team", sid)["closed_at"] is None


def test_without_a_start_time_the_process_is_left_alone(pc):
    sid = terminal(pc)
    _session_file(pc.acct.prof("team"), sid, 7001)               # no procStart in the file
    res = close(pc, "team", sid, confirm=True)
    assert res["result"] == "refused" and "start time" in res["detail"] and pc.killed == []


def test_a_process_that_does_not_end_is_a_failure_not_a_closed_session(pc):
    sid = terminal(pc)
    pc.refuse_kill = True
    res = close(pc, "team", sid)
    assert res["result"] == "failed" and not res["ok"]
    r = row(pc, "team", sid)
    assert r["live"] and r["ui_state"] == "idle" and r["closed_at"] is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows processes")
def test_one_real_dummy_process_is_ended_and_a_bystander_is_not(acct, tmp_path):  # noqa: F811
    """A copy of ping.exe named claude.exe, started here. Not a Claude session. The only real kill."""
    exe = tmp_path / "claude.exe"
    shutil.copyfile(r"C:\Windows\System32\PING.EXE", exe)
    p = subprocess.Popen([str(exe), "-n", "60", "127.0.0.1"], stdout=subprocess.DEVNULL,
                         creationflags=dispatch.CREATE_NO_WINDOW)
    bystander = subprocess.Popen([str(exe), "-n", "60", "127.0.0.1"], stdout=subprocess.DEVNULL,
                                 creationflags=dispatch.CREATE_NO_WINDOW)
    conn = open_db(tmp_path)
    try:
        sid, start = new(), dispatch.process_start(p.pid)
        _session_file(acct.prof("team"), sid, p.pid, procStart=str(start - 10 ** 9))      # somebody else's start time
        assert dispatch.live_session_file(acct.prof("team"), sid) is None
        _session_file(acct.prof("team"), sid, p.pid, procStart=str(start))
        conn.execute("INSERT INTO roster(profile, session_id, pid, live, kind, status, started_at, status_at, source) "
                     "VALUES ('team', ?, ?, true, 'interactive', 'idle', ?, ?, 'file')", [sid, p.pid, now(), now()])
        res = closing.close(conn, acct.cfg, "team", sid, by="a test")
        assert res["ok"], res
        assert p.wait(10) is not None and bystander.poll() is None
        assert roster.get_session(conn, "team", sid)["ui_state"] == "ended"
    finally:
        for q in (p, bystander):
            if q.poll() is None:
                q.kill()
            q.wait(10)
        conn.close()


# ----------------------------------------------------------------- refusals

def test_a_session_never_closes_itself_even_with_confirm(pc):
    sid = terminal(pc)
    for who in (("team", sid), (None, sid)):
        res = close(pc, "team", sid, requester=who, confirm=True)
        assert res["result"] == "refused" and "itself" in res["detail"]
    assert pc.killed == []
    assert close(pc, "team", sid, requester=("team", ME))["ok"]


def test_sessions_hosted_by_another_program_are_refused(pc):
    desktop = terminal(pc, "default", 7401, parent=901, entrypoint="claude-desktop")
    res = close(pc, "default", desktop, confirm=True)
    assert res["result"] == "refused" and "desktop app" in res["detail"]
    duet = terminal(pc, "team", 7402, parent=901, entrypoint="sdk-cli", bridgeSessionId="session_x")
    res = close(pc, "team", duet, confirm=True)
    assert res["result"] == "refused" and "Remote Control" in res["detail"]
    program = terminal(pc, "team", 7403, parent=902, entrypoint="sdk-py")
    assert close(pc, "team", program, confirm=True)["result"] == "refused"
    nested = terminal(pc, "team", 7404, parent=901)
    assert close(pc, "team", nested, confirm=True)["result"] == "refused"
    assert pc.killed == [] and pc.acct.calls == []
    # a terminal session that is also connected to the Claude app is still a terminal session
    both = terminal(pc, "team", 7405, bridgeSessionId="session_y")
    assert close(pc, "team", both)["ok"] and pc.killed == [7405]


def test_unknown_sessions(pc):
    assert close(pc, "team", new())["result"] == "unknown"
    assert close(pc, "nope", new())["result"] == "unknown"


# ----------------------------------------------------------------- warnings (go ahead with confirm)

def test_a_working_session_needs_confirm(pc):
    sid = terminal(pc, status="busy")
    res = close(pc, "team", sid)
    assert res["result"] == "needs_confirm" and codes(res) == {"working"} and pc.killed == []
    assert close(pc, "team", sid, confirm=True)["ok"] and pc.killed == [7001]


def test_work_that_started_after_the_last_refresh_is_seen(pc):
    sid = terminal(pc)
    process(pc, "team", sid, 7001, status="busy")                 # the file says busy; the roster doesn't yet
    assert codes(close(pc, "team", sid)) == {"working"} and pc.killed == []


def test_a_prompt_newer_than_its_status_needs_confirm(pc):
    sid = terminal(pc)
    hook(pc, "team", sid, "UserPromptSubmit")
    res = close(pc, "team", sid)
    assert res["result"] == "needs_confirm" and codes(res) & {"working", "prompt"} and pc.killed == []


def test_pending_background_work_needs_confirm(pc):
    sid = worker(pc, inflight={"tasks": 2, "queued": 1, "kinds": ["local_workflow", "session_cron"]})
    res = close(pc, "client", sid)
    assert res["result"] == "needs_confirm" and codes(res) == {"background"}
    assert "3 background tasks" in res["warnings"][0]["text"] and "workflow" in res["warnings"][0]["text"]
    assert pc.acct.calls == []
    assert close(pc, "client", sid, confirm=True)["ok"]


def test_an_unanswered_question_or_prompt_gives_its_text(pc):
    sid = terminal(pc)
    pc.conn.execute("UPDATE sessions SET last_text = 'Should I push the branch?' WHERE session_id = ?", [sid])
    res = close(pc, "team", sid)
    assert res["result"] == "needs_confirm" and codes(res) == {"ask"} and "push the branch" in res["ask"]
    other = terminal(pc, pid=7002)
    hook(pc, "team", other, "Notification", notification_type="permission_prompt",
         message="Claude needs your permission to use" + " Bash")
    res = close(pc, "team", other)
    assert codes(res) == {"ask"} and "permission to use Bash" in res["ask"] and pc.killed == []


def test_live_claims_need_confirm_and_are_released_like_at_a_session_end(pc, tmp_path):
    sid = terminal(pc)
    t = board.start_task(pc.conn, profile="team", session_id=sid, title="Refactor", scope=[str(tmp_path / "proj")])
    res = close(pc, "team", sid)
    assert res["result"] == "needs_confirm" and codes(res) == {"board"} and "proj" in res["warnings"][0]["text"]
    ended = []
    res = close(pc, "team", sid, confirm=True, end_board=lambda p, s: ended.append((p, s)) or
                board.release_session(pc.conn, p, s))
    assert res["ok"] and ended == [("team", sid)] and board.active_claims(pc.conn) == [] and t


def test_a_running_jobs_session_warns_and_the_job_is_cancelled_so_it_is_not_retried(pc):
    sid = worker(pc)
    cancelled = []
    fake = types.SimpleNamespace(
        list_jobs=lambda conn, status=None, profile=None, limit=100: [
            {"id": 12, "session_id": sid, "status": "running", "title": "nightly", "recurrence": "daily 06:00"}]
        if status == "running" else [],
        cancel=lambda conn, job_id, **k: cancelled.append((job_id, k)))
    res = close(pc, "client", sid, jobs=fake)
    assert codes(res) == {"job"} and "#12" in res["warnings"][0]["text"] and "repeat" in res["warnings"][0]["text"]
    assert cancelled == []
    assert close(pc, "client", sid, jobs=fake, confirm=True)["ok"] and cancelled == [(12, {})]


def test_check_only_reports_and_never_closes(pc):
    idle, ask = terminal(pc), parked(pc)
    assert close(pc, "team", idle, check=True)["result"] == "can_close"
    res = close(pc, "client", ask, check=True, confirm=True)
    assert res["result"] == "needs_confirm" and res["ask"] == ASK and res["seen"]
    assert pc.killed == [] and row(pc, "client", ask)["ui_state"] == "needs_you"


def test_confirming_an_old_dialog_does_not_cover_something_new(pc):
    sid = terminal(pc)
    shown = close(pc, "team", sid, check=True)
    process(pc, "team", sid, 7001, status="busy")                 # it started working since the dialog opened
    res = close(pc, "team", sid, confirm=True, seen=shown["seen"])
    assert res["result"] == "needs_confirm" and codes(res) == {"working"} and pc.killed == []
    assert close(pc, "team", sid, confirm=True, seen=res["seen"])["ok"]
    # another question than the one shown
    p = parked(pc)
    shown = close(pc, "client", p, check=True)
    card(pc, "client", p, needs="Something else entirely?")
    tick(pc)
    res = close(pc, "client", p, confirm=True, seen=shown["seen"])
    assert res["result"] == "needs_confirm" and res["ask"] == "Something else entirely?"


# ----------------------------------------------------------------- a closed session comes back when it is active

def test_a_closed_session_resumed_and_parked_again_on_a_new_question_is_back(pc):
    sid = parked(pc)
    assert close(pc, "client", sid, confirm=True)["ok"]
    later = now() + timedelta(minutes=5)
    process(pc, "client", sid, 7501, kind="bg", jobId=sid[:8], started=later, status="busy")
    card(pc, "client", sid, state="working", tempo="active", needs=None, at=later)
    tick(pc)
    r = row(pc, "client", sid)
    assert r["live"] and r["ui_state"] == "working" and r["closed_at"] is None
    pc.procs.pop(7501)
    card(pc, "client", sid, needs="A new question", at=later + timedelta(minutes=1))
    tick(pc)
    r = row(pc, "client", sid)
    assert (r["ui_state"], r["parked"], r["attention_detail"], r["closed_at"]) == ("needs_you", True, "A new question", None)


@pytest.mark.parametrize("event,extra,reason", [
    ("Notification", {"notification_type": "permission_prompt", "message": "needs your permission"}, "permission_prompt"),
    ("Notification", {"notification_type": "elicitation_dialog", "message": "pick one"}, "elicitation_dialog"),
    ("StopFailure", {"error": "rate_limit"}, "stop_failure"),
])
def test_a_marker_never_hides_a_later_prompt_question_or_failure(pc, event, extra, reason):
    sid = terminal(pc)
    assert close(pc, "team", sid)["ok"]
    process(pc, "team", sid, 7600, started=now() + timedelta(seconds=1), start=8_000)
    tick(pc)
    hook(pc, "team", sid, event, at=now() + timedelta(seconds=30), **extra)
    r = row(pc, "team", sid)
    assert (r["live"], r["ui_state"], r["ui_reason"], r["closed_at"]) == (True, "needs_you", reason, None)


def test_a_prompt_seconds_after_the_close_counts(pc):
    sid = parked(pc)
    assert close(pc, "client", sid, confirm=True)["ok"]
    hook(pc, "client", sid, "UserPromptSubmit", at=now() + timedelta(seconds=1))
    card(pc, "client", sid, needs="Again?", at=now() + timedelta(seconds=3))
    tick(pc)
    assert row(pc, "client", sid)["attention_detail"] == "Again?"


def test_a_session_resumed_under_the_same_pid_number_is_not_taken_for_the_closed_process(pc):
    sid = terminal(pc)
    assert close(pc, "team", sid)["ok"]
    process(pc, "team", sid, 7001, started=now() + timedelta(seconds=1), start=8_000)
    tick(pc)
    assert row(pc, "team", sid)["live"] and row(pc, "team", sid)["ui_state"] == "idle"


def test_the_close_is_recorded_with_who_when_state_and_ask(pc):
    sid = parked(pc)
    close(pc, "client", sid, confirm=True, by="you, in the hub's interface")
    from hub import db
    m = json.loads(db.meta_get(pc.conn, "closed_sessions"))["client/" + sid]
    assert (m["by"], m["state"], m["ask"]) == ("you, in the hub's interface", "needs_you (blocked)", ASK) and m["at"]


def test_roster_check_accepts_a_closed_parked_session(pc):
    import importlib.util
    spec = importlib.util.spec_from_file_location("roster_check", Path(server.__file__).parents[1] / "ops" / "roster-check.py")
    rc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rc)
    sid = parked(pc)
    facts = {p.id: rc.truth(p) for p in pc.acct.cfg.profiles}
    rows = lambda: json.loads(json.dumps(roster.list_sessions(pc.conn), default=lambda v: iso(v)))  # noqa: E731
    assert rc.compare(rows(), facts, now()) == []
    close(pc, "client", sid, confirm=True)
    assert rc.compare(rows(), facts, now()) == []
    facts["client"][sid]["card_at"] = now() + timedelta(minutes=5)          # a newer card must not stay hidden
    assert [m["field"] for m in rc.compare(rows(), facts, now())]


# ----------------------------------------------------------------- HTTP: one, many, who asked

@pytest.fixture
def web(pc):
    cfg = make_cfg()
    cfg.profiles = pc.acct.cfg.profiles
    lib = types.SimpleNamespace(config=FakeConfig(cfg), board=board, alerts=alerts, roster=roster, search=search,
                                capacity=FakeCapacity(), messaging=FakeMessaging(), ingest=FakeIngest(),
                                dispatch=dispatch, jobs=jobs, closing=closing, db=types.SimpleNamespace())
    h = server.Hub(cfg, pc.conn.cursor(), lib, ingest=False, roster=False, drive=False, jobs=False)
    return types.SimpleNamespace(hub=h, c=TestClient(server.create_app(h, background=False), client=("127.0.0.1", 50000)))


def ui(web):
    assert web.c.post("/api/login", json={"passcode": PASSCODE}).status_code == 200
    return {"X-Hub-UI": "1"}


def test_the_close_route(pc, web, caplog):
    caplog.set_level("INFO", logger="hub.server")
    sid = parked(pc)
    url = f"/api/sessions/client/{sid}/close"
    assert web.c.post(url, json={}).status_code == 401
    r = web.c.post(url, json={}, headers=bearer())
    assert r.status_code == 409 and r.json()["result"] == "needs_confirm" and r.json()["ask"] == ASK and r.json()["error"]
    r = web.c.post(url, json={"confirm": True}, headers=ui(web))
    assert r.status_code == 200 and r.json()["result"] == "closed"
    line = next(m for m in caplog.messages if "closed session" in m)
    assert sid[:8] in line and "in the hub's interface" in line and ASK[:40] in line
    assert web.c.post(f"/api/sessions/team/{new()}/close", json={"confirm": True}, headers=bearer()).status_code == 404
    assert web.c.post("/api/sessions/team/..bad/close", json={}, headers=bearer()).status_code == 400


def test_the_asking_session_is_named_and_cannot_close_itself(pc, web, caplog):
    caplog.set_level("INFO", logger="hub.server")
    sid = terminal(pc)
    url = f"/api/sessions/team/{sid}/close"
    r = web.c.post(url, json={"confirm": True, "sender": {"session_id": sid, "profile": "team"}}, headers=bearer())
    assert r.status_code == 409 and r.json()["result"] == "refused" and pc.killed == []
    r = web.c.post(url, json={"sender": {"session_id": ME, "profile": "client"}}, headers=bearer())
    assert r.status_code == 200
    assert any("client session aaaabbbb" in m for m in caplog.messages)


def test_confirm_must_be_a_real_true(pc, web):
    sid = parked(pc)
    for v in ("yes", 1, "false", None):
        assert web.c.post(f"/api/sessions/client/{sid}/close", json={"confirm": v}, headers=bearer()).status_code == 409


def test_bulk_close_reports_each_one_and_one_failure_does_not_stop_the_rest(pc, web, monkeypatch):
    broken, idle, ask = terminal(pc, pid=7001), terminal(pc, pid=7002), parked(pc)
    real = dispatch.stop_session

    def stop(profile_id, **k):
        if k.get("pid") == 7001:
            raise RuntimeError("simulated failure")
        return real(profile_id, **k)
    monkeypatch.setattr(dispatch, "stop_session", stop)
    body = {"sessions": [{"profile": "team", "session_id": broken}, {"profile": "client", "session_id": ask},
                         {"profile": "team", "session_id": new()}, "junk", {"profile": "team", "session_id": idle}]}
    r = web.c.post("/api/sessions/close", json=body, headers=bearer())
    assert r.status_code == 200
    assert [x["result"] for x in r.json()["results"]] == ["failed", "needs_confirm", "unknown", "unknown", "closed"]
    assert r.json()["closed"] == 1 and pc.killed == [7002]
    assert row(pc, "client", ask)["ui_state"] == "needs_you" and row(pc, "team", broken)["ui_state"] == "idle"
    # the confirmation covers only what was shown for each
    body = {"confirm": True, "sessions": [{"profile": "client", "session_id": ask, "seen": "nothing"}]}
    assert web.c.post("/api/sessions/close", json=body, headers=bearer()).json()["results"][0]["result"] == "needs_confirm"
    for bad in ({}, {"sessions": []}, {"sessions": "x"}, {"sessions": [body["sessions"][0]] * 101}):
        assert web.c.post("/api/sessions/close", json=bad, headers=bearer()).status_code == 400


def test_closing_releases_the_board_like_a_session_end(pc, web, tmp_path):
    sid = terminal(pc)
    board.start_task(pc.conn, profile="team", session_id=sid, title="Refactor", scope=[str(tmp_path / "proj")])
    assert web.c.post(f"/api/sessions/team/{sid}/close", json={"confirm": True}, headers=bearer()).status_code == 200
    assert board.active_claims(pc.conn) == [] and board.list_tasks(pc.conn)[0]["status"] == "cancelled"


# ----------------------------------------------------------------- the MCP tool, the CLI, the app

@pytest.fixture
def ident(monkeypatch):
    monkeypatch.setattr(ms, "_claude_ancestor", lambda: None)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ME)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", r"C:\Users\alex\.claude-team")


@pytest.fixture
def asked(monkeypatch):
    sent = []

    async def request(method, path, *, params=None, body=None, timeout=30.0, ok_statuses=()):
        sent.append((method, path, body))
        results = [{"profile": s["profile"], "session_id": s["session_id"], "title": "T", "result":
                    "closed" if body.get("confirm") else "needs_confirm", "ok": bool(body.get("confirm")), "ask": ASK,
                    "warnings": [{"code": "ask", "text": "it is waiting for an answer"}], "detail": "d"}
                   for s in body["sessions"]]
        return types.SimpleNamespace(json=lambda: {"results": results, "closed": 0})
    monkeypatch.setattr(ms, "request", request)
    return sent


def test_hub_close_session(ident, asked):
    out = call("hub_close_session", {"profile": "client", "session_id": "s-1"})
    assert asked[-1] == ("POST", "/api/sessions/close", {
        "sessions": [{"profile": "client", "session_id": "s-1"}], "confirm": False,
        "sender": {"session_id": ME, "config_dir": r"C:\Users\alex\.claude-team"}})
    assert "NOT closed" in out and ASK in out and "confirm" in out
    out = call("hub_close_session", {"sessions": [{"profile": "client", "session_id": "s-1"},
                                                  {"profile": "team", "session_id": "s-2"}], "confirm": True})
    assert len(asked[-1][2]["sessions"]) == 2 and asked[-1][2]["confirm"] is True and "Closed" in out
    from mcp.server.mcpserver.exceptions import ToolError
    with pytest.raises(ToolError):
        call("hub_close_session", {})


def test_hub_close_session_refuses_when_it_cannot_tell_who_is_asking(asked, monkeypatch):
    from mcp.server.mcpserver.exceptions import ToolError
    monkeypatch.setattr(ms, "_claude_ancestor", lambda: None)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    with pytest.raises(ToolError, match="which Claude session"):
        call("hub_close_session", {"profile": "client", "session_id": "s-1"})
    assert asked == []


def test_the_tool_says_when_it_may_be_used():
    import asyncio
    d = " ".join(next(t for t in asyncio.run(ms.mcp.list_tools()) if t.name == "hub_close_session").description.split())
    assert "only when the user asked for that session, or for a group it clearly belongs to, to be closed" in d
    assert "show the user the ask before using `confirm`" in d
    assert "hub_close_session" in ms.TOOL_NAMES and "hub_close_session" in ms.INSTRUCTIONS


def test_cli_close(monkeypatch, capsys):
    from hub import cli
    sent = []

    def api(cfg, method, path, body=None, timeout=60.0):
        sent.append((method, path, body))
        return {"closed": 1, "results": [
            {"profile": "team", "session_id": "s-1", "title": "T", "result": "closed", "ok": True, "detail": "closed it"},
            {"profile": "client", "session_id": "s-2", "title": "U", "result": "needs_confirm", "ok": False, "ask": ASK,
             "warnings": [{"code": "ask", "text": "it is waiting for an answer"}], "detail": "x"}]}
    monkeypatch.setattr(cli, "_cfg", lambda: None)
    monkeypatch.setattr(cli, "_api", api)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ME)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "X")
    assert cli.main(["close", "team/s-1", "client/s-2"]) == 1                # one still needs --confirm
    out = capsys.readouterr().out
    assert ASK in out and "--confirm" in out and "closed it" in out
    assert sent[-1] == ("POST", "/api/sessions/close", {
        "sessions": [{"profile": "team", "session_id": "s-1"}, {"profile": "client", "session_id": "s-2"}],
        "confirm": False, "sender": {"session_id": ME, "config_dir": "X"}})
    cli.main(["close", "team", "s-1", "--confirm"])                         # like `resume team <id>`
    assert sent[-1][2]["sessions"] == [{"profile": "team", "session_id": "s-1"}] and sent[-1][2]["confirm"] is True


def test_the_app_closes_through_its_own_sheet():
    js = (Path(server.__file__).parent / "static" / "app.js").read_text(encoding="utf-8")
    for s in ("'/api/sessions/close'", "check: true", "confirm: true", "seen:", "showModal", "Close selected"):
        assert s in js, s
    part = js[js.index("// ------------------------------------------------------------------ close"):]
    part = part[:part.index("// ------------------------------------------------------------------", 10)]
    assert "window.confirm" not in part and "alert(" not in part
