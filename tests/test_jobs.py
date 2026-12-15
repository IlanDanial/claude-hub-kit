"""hub/jobs.py: the dispatcher queue, on a fresh hub DB with a fake clock and a fake hub.dispatch.

Nothing here starts a real session (tests/test_jobs_e2e.py does that once). The accounts are
temp profiles in a temp Config, so a job's "session" is a transcript / background timeline the
test writes: a few literal lines in the shapes Claude Code 2.1.341 writes (a `turn_duration`
system record at the end of a turn, isApiErrorMessage records with error/quotaLimits, StopFailure
error = rate_limit ...). They drive cases (a limit in the middle of a job, retries, timeouts)
that can't be staged for real without burning an account's limit. LIMIT_MESSAGES holds the
wording Claude Code uses for usage limits. One test (CLAUDE_HUB_LIVE=1 only) looks for a limit
record in the installing user's own transcripts, read-only.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import conftest
from hub import alerts, board, config, db, dispatch, jobs

FIXED_TZ = timezone(timedelta(hours=-5))      # the PC's zone in these tests: a fixed UTC-5, no DST
NOW = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
DEAD_PID = 4_194_300            # no such process

# (message text as Claude Code words it, quotaLimits.resetsAt, record timestamp): synthetic values in
# the shapes Claude Code writes; Etc/GMT+5 is the IANA name of a fixed UTC-5 (the same as FIXED_TZ)
LIMIT_MESSAGES = [
    ("You've hit your session limit · resets 6:40pm (Etc/GMT+5)", 1785886800,
     "2026-08-04T19:00:00.000Z"),
    ("You've hit your weekly limit · resets Nov 3, 2pm (Etc/GMT+5)", 1793732400, None),
    ("You've hit your weekly limit · resets Oct 12, 6am (Etc/GMT+5)", 1791802800, None),
    ("You've hit your session limit · resets 2:15pm (Etc/GMT+5)", 1793128500, None),
]


# ------------------------------------------------------------------------------- fixtures
class FakeDispatch:
    """Stands in for hub.dispatch's launch / stop / resume (no CLI, no session)."""

    def __init__(self):
        self.mode = "live"
        self.pid = None
        self.launches, self.stops, self.resumes = [], [], []
        self.fail_next: list = []

    def launch(self, profile_id, cwd, prompt, *, name=None, model=None, allow_headless=True, cfg=None):
        if self.fail_next:
            err = self.fail_next.pop(0)
            if isinstance(err, Exception):
                raise err
            return {"ok": False, "detail": err}
        sid = str(uuid.uuid4())
        self.launches.append(dict(profile=profile_id, cwd=cwd, prompt=prompt, name=name, model=model, session_id=sid))
        live = self.mode == "live"
        return {"ok": True, "mode": self.mode, "session_id": sid, "bg_id": sid[:8] if live else None,
                "pid": None if live else (self.pid or DEAD_PID), "command": "claude ...", "detail": "fake"}

    def stop_session(self, profile_id, *, bg_id=None, pid=None, remove=False, cfg=None):
        self.stops.append((profile_id, bg_id, pid))
        return {"ok": True, "detail": "stopped"}

    def resume(self, conn, profile_id, session_id, prompt=None, *, cfg=None, check_live=True):
        self.resumes.append((profile_id, session_id, prompt))
        return {"ok": True, "mode": "live", "session_id": session_id, "same_id": True, "bg_id": session_id[:8],
                "detail": "resumed"}

    def resolve_session_id(self, profile, short, timeout=10.0):
        return None


@pytest.fixture
def env(tmp_path, monkeypatch):
    profiles = [config.Profile(id=p, config_dir=tmp_path / ("cfg-" + p)) for p in ("personal", "team", "client")]
    profiles.append(config.Profile(id="viewer", config_dir=tmp_path / "cfg-viewer", dispatch=False))
    for p in profiles:
        (p.config_dir / "projects" / "C--scratch").mkdir(parents=True)
    cfg = config.Config(profiles=profiles, data_dir=tmp_path, db_path=tmp_path / "hub.duckdb")
    monkeypatch.setattr(jobs, "_last_cfg", None)
    conn = db.open_db(tmp_path / "hub.duckdb")
    fake = FakeDispatch()
    for name in ("launch", "stop_session", "resume", "resolve_session_id"):
        monkeypatch.setattr(dispatch, name, getattr(fake, name))
    cap = {"level": "ok", "recommended_additional_sessions": 10, "available_gb": 20.0}
    monkeypatch.setattr(jobs.capacity, "recommend", lambda use_cache=True: dict(cap))
    monkeypatch.setattr(jobs, "LOCAL_TZ", FIXED_TZ)
    jobs._renewed.clear()
    jobs._tpaths.clear()
    folders = {}

    def folder(name="proj"):
        if name not in folders:
            folders[name] = tmp_path / "work" / name
            folders[name].mkdir(parents=True)
        return str(folders[name])

    class Env:
        pass
    e = Env()
    e.conn, e.cfg, e.fake, e.cap, e.folder, e.tmp = conn, cfg, fake, cap, folder, tmp_path
    yield e
    conn.close()


def new(env, profile="personal", folder="proj", now=NOW, **kw):
    kw.setdefault("prompt", "run the checks")
    kw.setdefault("cfg", env.cfg)
    return jobs.create(env.conn, profile=profile, cwd=env.folder(folder), now=now, **kw)


def iso(ts: datetime) -> str:
    return ts.isoformat(timespec="milliseconds") + "Z"


def transcript(env, job, *records):
    """Transcript lines in Claude Code's format, appended to the job's session file."""
    j = jobs.get(env.conn, job["id"])
    prof = env.cfg.profile(j["profile"])
    path = Path(prof.config_dir) / "projects" / "C--scratch" / (j["session_id"] + ".jsonl")
    with open(path, "a", encoding="utf-8") as fh:
        for r in records:
            r.setdefault("sessionId", j["session_id"])
            r.setdefault("isSidechain", False)
            fh.write(json.dumps(r) + "\n")
    return path


def t_user(ts, text):
    return {"type": "user", "timestamp": iso(ts), "message": {"role": "user", "content": text},
            "origin": {"kind": "human"}}


def t_reply(ts, text, stop="end_turn"):
    return {"type": "assistant", "timestamp": iso(ts), "message": {
        "role": "assistant", "stop_reason": stop, "content": [{"type": "text", "text": text}]}}


def t_turn_done(ts):
    return {"type": "system", "subtype": "turn_duration", "timestamp": iso(ts), "durationMs": 2020}


def t_limit(ts, text, resets_at):
    """An API error record as Claude Code writes it for a usage limit."""
    return {"type": "assistant", "timestamp": iso(ts), "isApiErrorMessage": True, "error": "rate_limit",
            "apiErrorStatus": 429,
            "quotaLimits": {"status": "rejected", "resetsAt": resets_at, "rateLimitType": "five_hour"},
            "message": {"role": "assistant", "model": "<synthetic>", "stop_reason": "stop_sequence",
                        "content": [{"type": "text", "text": text}]}}


def hook(env, profile, payload, ts):
    """What the server does with a hook: record it (at `ts`), then hand it to jobs.on_hook_event."""
    env.conn.execute("INSERT INTO hook_events(ts, profile, session_id, event, notification_type, cwd, message, data) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     [ts, profile, payload.get("session_id"), payload.get("hook_event_name"),
                      payload.get("notification_type"), payload.get("cwd"), payload.get("message"),
                      json.dumps(payload)])
    jobs.on_hook_event(env.conn, profile, payload, cfg=env.cfg, now=ts)


def claims_of(conn, holder):
    return conn.execute("SELECT resource, holder_session FROM claims WHERE holder_session = ? AND released_at IS NULL",
                        [holder]).fetchall()


# ------------------------------------------------------------------------------- parsing
def test_parse_when_forms(monkeypatch):
    monkeypatch.setattr(jobs, "LOCAL_TZ", FIXED_TZ)
    now = datetime(2026, 12, 11, 20, 0)                     # 15:00 local (UTC-5), a Friday
    assert jobs.parse_when(None, now) is None and jobs.parse_when("now", now) is None
    assert jobs.parse_when("tonight", now) == datetime(2026, 12, 12, 4, 0)      # 23:00 local
    assert jobs.parse_when("tonight", datetime(2026, 12, 12, 4, 30)) is None    # 23:30 local: it is tonight
    assert jobs.parse_when("in 2h", now) == now + timedelta(hours=2)
    assert jobs.parse_when("in 1h30m", now) == now + timedelta(minutes=90)
    assert jobs.parse_when("in 45 minutes", now) == now + timedelta(minutes=45)
    assert jobs.parse_when("16:30", now) == datetime(2026, 12, 11, 21, 30)      # later today
    assert jobs.parse_when("06:00", now) == datetime(2026, 12, 12, 11, 0)       # passed: tomorrow
    assert jobs.parse_when("9pm", now) == datetime(2026, 12, 12, 2, 0)
    assert jobs.parse_when("tomorrow", now) == datetime(2026, 12, 12, 14, 0)    # 09:00 local
    assert jobs.parse_when("tomorrow 08:30", now) == datetime(2026, 12, 12, 13, 30)
    assert jobs.parse_when("2026-12-12T08:00", now) == datetime(2026, 12, 12, 13, 0)   # naive ISO = local
    assert jobs.parse_when("2026-12-12T08:00Z", now) == datetime(2026, 12, 12, 8, 0)
    assert jobs.parse_when(datetime(2026, 12, 12, 8, 0, tzinfo=timezone.utc), now) == datetime(2026, 12, 12, 8, 0)
    for bad in ("soon", "in a while", "25:00", "tomorrow at noonish"):
        with pytest.raises(jobs.JobError):
            jobs.parse_when(bad, now)


def test_recurrence_parsing_and_next_run(monkeypatch):
    monkeypatch.setattr(jobs, "LOCAL_TZ", FIXED_TZ)
    now = datetime(2026, 12, 11, 20, 7)                     # Fri 15:07 local
    nxt = lambda r, anchor=None: jobs.next_run(r, now, anchor=anchor)   # noqa: E731
    assert jobs.parse_recurrence("every 30m") == {"kind": "every", "seconds": 1800, "text": "every 30m"}
    # "every N" keeps the grid of the previous slot and skips slots missed while a run went long
    assert nxt("every 30m", anchor=datetime(2026, 12, 11, 20, 0)) == datetime(2026, 12, 11, 20, 30)
    assert nxt("every 30m", anchor=datetime(2026, 12, 11, 18, 0)) == datetime(2026, 12, 11, 20, 30)
    assert nxt("every 2h") == now + timedelta(hours=2)
    assert nxt("hourly", anchor=datetime(2026, 12, 11, 19, 30)) == datetime(2026, 12, 11, 20, 30)
    assert nxt("daily 06:00") == datetime(2026, 12, 12, 11, 0)
    assert nxt("daily 6pm") == datetime(2026, 12, 11, 23, 0)
    assert nxt("weekdays 09:00") == datetime(2026, 12, 14, 14, 0)          # Friday afternoon -> Monday
    assert nxt("weekends 10:00") == datetime(2026, 12, 12, 15, 0)
    assert nxt("*/15 9-17 * * mon-fri") == datetime(2026, 12, 11, 20, 15)
    assert nxt("0 9 1 * *") == datetime(2027, 1, 1, 14, 0)
    assert nxt("0 0 13 * fri") == datetime(2026, 12, 13, 5, 0)              # dom OR dow: Sunday the 13th
    assert nxt("0 0 29 2 *") == datetime(2028, 2, 29, 5, 0)
    assert nxt("@weekly") == datetime(2026, 12, 13, 5, 0)                   # Sunday 00:00 local
    assert nxt("30 7 * * 7") == datetime(2026, 12, 13, 12, 30)              # 7 = Sunday
    for bad in ("every 10s", "daily", "weekdays", "every day noon", "61 * * * *", "* * * *", "0 0 * * funday",
                "*/0 * * * *", "every fortnight"):
        with pytest.raises(jobs.JobError):
            jobs.parse_recurrence(bad)


def test_parse_reset_and_limit_text(monkeypatch):
    monkeypatch.setattr(jobs, "LOCAL_TZ", FIXED_TZ)
    for text, resets_at, rec_ts in LIMIT_MESSAGES:
        assert jobs.is_limit_text(text)
        want = datetime.fromtimestamp(resets_at, tz=timezone.utc).replace(tzinfo=None)
        seen = jobs._ts(rec_ts) if rec_ts else want - timedelta(hours=3)
        # without a tz database (Windows) the zone in the text falls back to FIXED_TZ; a zone with
        # daylight saving time could then be an hour off in summer
        got = jobs.parse_reset(text, seen)
        assert abs((got - want).total_seconds()) in (0, 3600), (text, got, want)
    assert jobs.parse_reset("Claude AI usage limit reached|1785886800") == datetime(2026, 8, 4, 23, 40)
    assert jobs.is_limit_text("You've reached your Fable limit. Run /usage-credits to continue")
    assert jobs.is_limit_text("You've hit your monthly spend limit. Run /usage-credits to manage your limit")
    assert jobs.is_limit_text("You're out of usage credits. Run /usage-credits to keep using Fable 5.1")
    assert not jobs.is_limit_text("Login expired · Please run /login")
    assert not jobs.is_limit_text("API Error: Server error mid-response. The response above may be incomplete.")
    assert not jobs.is_limit_text("Usage limit available again · continuing now")


def _limit_record_on_disk():
    """A usage-limit API error record from the transcripts of whoever runs the tests (read-only):
    first the transcripts the background service links to a session that hit a limit, then a
    bounded scan (smallest files first, 40 s at most)."""
    def pick(path):
        try:
            data = path.read_bytes()
        except OSError:
            return None
        if b'"isApiErrorMessage":true' not in data or b'"resetsAt":1' not in data:
            return None
        for line in reversed(data.splitlines()):
            if b'"resetsAt":1' in line and b'"isApiErrorMessage":true' in line:
                try:
                    return json.loads(line)
                except ValueError:
                    continue
        return None
    homes = [Path(p.config_dir) for p in conftest.real_profiles()]
    for st in [s for h in homes for s in (h / "jobs").glob("*/state.json")]:
        try:
            data = json.loads(st.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if "limit" in str(data.get("detail") or "") and data.get("linkScanPath") and Path(data["linkScanPath"]).is_file():
            rec = pick(Path(data["linkScanPath"]))
            if rec:
                return rec
    files = []
    for h in homes:
        for p in (h / "projects").rglob("*.jsonl"):
            try:
                files.append((p.stat().st_size, p))
            except OSError:
                pass
    deadline = time.monotonic() + 40
    for size, p in sorted(files):
        if time.monotonic() > deadline:
            break
        if size < 30_000_000:
            rec = pick(p)
            if rec:
                return rec
    return None


@pytest.mark.skipif(not conftest.LIVE, reason="set CLAUDE_HUB_LIVE=1 to look for a limit record in this PC's transcripts")
def test_live_limit_record_on_disk(tmp_path, monkeypatch):
    """The hub must take a limit record's quotaLimits.resetsAt as the pause end, from the
    transcript and through a StopFailure hook that points at it."""
    rec = _limit_record_on_disk()
    if not rec:
        pytest.skip("no session on this PC has hit a usage limit")
    ts = jobs._ts(rec["timestamp"])
    want = jobs._ts(rec["quotaLimits"]["resetsAt"])
    text = jobs._texts(rec["message"]["content"])
    assert rec.get("error") == "rate_limit" and jobs.is_limit_text(text)
    copy = tmp_path / "t.jsonl"                     # the record as the main thread of a session would hold it
    copy.write_text(json.dumps(dict(rec, isSidechain=False)) + "\n", encoding="utf-8")
    lim = [v for t, k, v in jobs._transcript_events(copy, ts - timedelta(seconds=1)) if k == "limit"]
    assert lim and lim[-1]["until"] == want
    hookish = {"hook_event_name": "StopFailure", "session_id": rec.get("sessionId"), "error": "rate_limit",
               "last_assistant_message": text, "transcript_path": str(copy)}
    got = jobs.limit_from_hook(hookish, ts)
    assert got and got["until"] == want and got["reason"] == jobs._one(text, 300)
    monkeypatch.setattr(jobs, "LOCAL_TZ", None)     # the text alone, in the PC's own zone
    if "resets" in text:
        assert abs((jobs.parse_reset(text, ts) - want).total_seconds()) <= 3600


# ------------------------------------------------------------------------------- create / validation
def test_create_validates_and_stores(env):
    with pytest.raises(jobs.JobError) as e:
        new(env, profile="viewer")
    assert str(e.value) == "account 'viewer' is not set up for dispatch (dispatch=false in config.json)"
    with pytest.raises(jobs.JobError) as e:
        new(env, profile="nobody")
    assert str(e.value) == "unknown account 'nobody': use one of personal, team, client"
    with pytest.raises(jobs.JobError, match="unknown account 'default'"):      # not in this config
        new(env, profile="default")
    for cwd in ("relative\\dir", str(env.tmp / "missing")):
        with pytest.raises(jobs.JobError):
            jobs.create(env.conn, profile="team", cwd=cwd, prompt="x", cfg=env.cfg)
    with pytest.raises(jobs.JobError):
        new(env, prompt="   ")
    with pytest.raises(jobs.JobError, match="can't read"):
        new(env, when="whenever")
    with pytest.raises(jobs.JobError):
        new(env, recurrence="every so often")
    with pytest.raises(jobs.JobError):
        new(env, retries=99)
    assert isinstance(jobs.JobError("x"), ValueError)
    j = new(env, profile="team", title="Nightly", priority=5, retries=2, max_runtime_min=30, model="haiku",
            created_by="test", keep_alive=False)
    assert j["status"] == "queued" and j["attempts"] == 0 and j["not_before"] is None and j["series_id"] is None
    assert (j["profile"], j["title"], j["priority"], j["retries"], j["max_runtime_min"], j["model"], j["keep_alive"]) == \
        ("team", "Nightly", 5, 2, 30, "haiku", False)
    assert jobs.get(env.conn, j["id"]) == j and jobs.get(env.conn, 999) is None
    r = new(env, recurrence="daily 06:00")                  # calendar recurrence: first run at its next time
    assert r["series_id"] == r["id"] and r["not_before"] == jobs.next_run("daily 06:00", NOW)
    e = new(env, recurrence="every 30m")                    # interval: first run now
    assert e["not_before"] is None and e["series_id"] == e["id"]
    assert [x["id"] for x in jobs.list_jobs(env.conn, profile="team")] == [j["id"]]
    assert len(jobs.list_jobs(env.conn, status="open")) == 3 and jobs.list_jobs(env.conn, status="done") == []


# ------------------------------------------------------------------------------- starting
def test_priority_age_and_capacity_headroom(env):
    a = new(env, folder="a", priority=0, now=NOW - timedelta(minutes=3))
    b = new(env, folder="b", priority=5, now=NOW - timedelta(minutes=1))
    c = new(env, folder="c", priority=0, now=NOW - timedelta(minutes=2))
    d = new(env, folder="d", priority=-1, now=NOW - timedelta(minutes=9))
    env.cap["recommended_additional_sessions"] = 3          # room for 3, keep 1 spare: start 2
    out = jobs.tick(env.conn, env.cfg, NOW)
    assert out["started"] == [b["id"], a["id"]]             # priority first, then age
    assert [x["cwd"] for x in env.fake.launches] == [b["cwd"], a["cwd"]]
    for x in (c, d):
        assert "memory" in jobs.get(env.conn, x["id"])["waiting_reason"]
    started = jobs.get(env.conn, b["id"])
    assert started["status"] == "running" and started["attempts"] == 1 and started["started_at"] == NOW
    assert started["mode"] == "live" and started["bg_id"] == started["session_id"][:8]
    assert env.fake.launches[0]["name"].startswith("#%d " % b["id"])
    env.cap["level"], env.cap["recommended_additional_sessions"] = "critical", 0
    assert not jobs.tick(env.conn, env.cfg, NOW + timedelta(seconds=30)).get("started")
    env.cap["level"], env.cap["recommended_additional_sessions"] = "ok", 2
    assert jobs.tick(env.conn, env.cfg, NOW + timedelta(seconds=60))["started"] == [c["id"]]
    assert jobs.get(env.conn, c["id"])["waiting_reason"] is None


def test_scheduled_job_waits_until_due_and_runner_off(env):
    j = new(env, when="in 2h")
    assert j["not_before"] == NOW + timedelta(hours=2)
    assert not jobs.tick(env.conn, env.cfg, NOW + timedelta(minutes=119)).get("started")
    env.cfg.dispatch_enabled = False
    out = jobs.tick(env.conn, env.cfg, NOW + timedelta(hours=2, minutes=1))
    assert not out.get("started") and "turned off" in out["waiting"][j["id"]]
    env.cfg.dispatch_enabled = True
    assert jobs.tick(env.conn, env.cfg, NOW + timedelta(hours=2, minutes=2))["started"] == [j["id"]]


def test_claims_collisions_and_handover(env):
    a = new(env, folder="shared")
    b = new(env, folder="shared", now=NOW + timedelta(seconds=1))
    out = jobs.tick(env.conn, env.cfg, NOW + timedelta(seconds=2))
    assert out["started"] == [a["id"]]
    ja, jb = jobs.get(env.conn, a["id"]), jobs.get(env.conn, b["id"])
    assert "folder busy" in jb["waiting_reason"] and "job #%d" % a["id"] in jb["waiting_reason"]
    # the claim moved from job:<id> to the session the job started, under the job's board task
    assert claims_of(env.conn, ja["session_id"]) and not claims_of(env.conn, "job:%d" % a["id"])
    task = env.conn.execute("SELECT status, session_id FROM tasks WHERE id = ?", [ja["task_id"]]).fetchone()
    assert task == ("active", ja["session_id"])
    # b's board task waits as queued (one task, reused every pass)
    jobs.tick(env.conn, env.cfg, NOW + timedelta(seconds=30))
    assert env.conn.execute("SELECT count(*) FROM tasks WHERE session_id = ?", ["job:%d" % b["id"]]).fetchone()[0] == 1
    # a finishes (per its transcript): its claim is released and b starts in the same pass
    t = NOW + timedelta(minutes=1)
    transcript(env, ja, t_user(t, "run the checks"), t_reply(t + timedelta(seconds=5), "All green."),
               t_turn_done(t + timedelta(seconds=6)))
    out = jobs.tick(env.conn, env.cfg, t + timedelta(seconds=10))
    assert out["done"] == [a["id"]] and out["started"] == [b["id"]]
    assert not claims_of(env.conn, ja["session_id"])
    assert env.conn.execute("SELECT status FROM tasks WHERE id = ?", [ja["task_id"]]).fetchone()[0] == "done"
    # another session's claim (e.g. a Duet session's) on a parent folder blocks a job too
    res = board.claim(env.conn, [env.folder("other")], profile="team", session_id="synthetic-duet-session",
                      purpose="refactor", now=t)
    assert res["ok"]
    c = new(env, folder="other", now=t)
    out = jobs.tick(env.conn, env.cfg, t + timedelta(seconds=20))
    assert c["id"] in out["waiting"] and "claimed by team syntheti" in out["waiting"][c["id"]]


# ------------------------------------------------------------------------------- finishing
def test_done_from_transcript_records_result_and_alert(env):
    j = new(env, title="Checks")
    jobs.tick(env.conn, env.cfg, NOW)
    j = jobs.get(env.conn, j["id"])
    t = NOW + timedelta(seconds=2)
    transcript(env, j, t_user(t, "run the checks"), t_reply(t + timedelta(seconds=3), "Looking.", stop="tool_use"),
               t_reply(t + timedelta(seconds=9), "DONE: 41 passed"))
    assert not jobs.tick(env.conn, env.cfg, t + timedelta(seconds=10)).get("done")     # turn not over yet
    transcript(env, j, t_turn_done(t + timedelta(seconds=10)))
    out = jobs.tick(env.conn, env.cfg, t + timedelta(seconds=20))
    assert out["done"] == [j["id"]]
    j = jobs.get(env.conn, j["id"])
    assert j["status"] == "done" and j["result"] == "DONE: 41 passed" and j["finished_at"] == t + timedelta(seconds=20)
    assert env.fake.stops == []                             # keep_alive: the session stays for follow-ups
    a = [x for x in alerts.list_alerts(env.conn) if x["kind"] == "job_done"]
    assert a and not a[0]["needs_user"] and "Checks" in a[0]["title"] and "41 passed" in a[0]["detail"]
    assert out["alerts"][0]["kind"] == "job_done"


def test_stop_hook_finishes_at_once_and_keep_alive_false_stops(env):
    j = new(env, keep_alive=False)
    jobs.tick(env.conn, env.cfg, NOW)
    j = jobs.get(env.conn, j["id"])
    t = NOW + timedelta(seconds=30)
    hook(env, "personal", {"hook_event_name": "UserPromptSubmit", "session_id": j["session_id"]}, NOW + timedelta(seconds=1))
    assert jobs.get(env.conn, j["id"])["status"] == "running"
    hook(env, "personal", {"hook_event_name": "Stop", "session_id": j["session_id"],
                           "last_assistant_message": "Report written to out.md"}, t)
    j = jobs.get(env.conn, j["id"])
    assert j["status"] == "done" and j["result"] == "Report written to out.md" and j["finished_at"] == t
    assert env.fake.stops == [("personal", j["bg_id"], None)] and j["stopped_at"] == t


def test_headless_session_exit(env):
    env.fake.mode = "headless"
    ok, bad = new(env, folder="ok"), new(env, folder="bad")
    jobs.tick(env.conn, env.cfg, NOW)
    ok, bad = jobs.get(env.conn, ok["id"]), jobs.get(env.conn, bad["id"])
    assert ok["mode"] == "headless" and ok["pid"] == DEAD_PID and ok["bg_id"] is None
    t = NOW + timedelta(seconds=5)
    transcript(env, ok, t_user(t, "run the checks"), t_reply(t + timedelta(seconds=2), "DONE"))   # no turn_duration
    transcript(env, bad, t_user(t, "run the checks"))
    out = jobs.tick(env.conn, env.cfg, t + timedelta(seconds=30))
    assert out["done"] == [ok["id"]] and jobs.get(env.conn, ok["id"])["result"] == "DONE"
    b = jobs.get(env.conn, bad["id"])
    assert b["status"] == "failed" and "process exited" in b["error"]
    # a live headless process is still running
    env.fake.pid = os.getpid()
    live = new(env, folder="live")
    jobs.tick(env.conn, env.cfg, t + timedelta(seconds=40))
    assert not jobs.tick(env.conn, env.cfg, t + timedelta(seconds=70)).get("failed")
    assert jobs.get(env.conn, live["id"])["status"] == "running"


def test_retries_with_exponential_backoff_then_failed(env):
    j = new(env, retries=2, title="Flaky")
    jobs.tick(env.conn, env.cfg, NOW)
    first = jobs.get(env.conn, j["id"])
    t1 = NOW + timedelta(minutes=1)
    hook(env, "personal", {"hook_event_name": "StopFailure", "session_id": first["session_id"],
                           "error": "server_error", "last_assistant_message": "API Error: Server error mid-response."},
         t1)
    r = jobs.get(env.conn, j["id"])
    assert r["status"] == "queued" and r["not_before"] == t1 + timedelta(seconds=60)
    assert "attempt 1" in r["error"] and "Server error" in r["error"] and r["waiting_reason"].startswith("retry 1 of 2")
    assert not claims_of(env.conn, first["session_id"])
    assert not jobs.tick(env.conn, env.cfg, t1 + timedelta(seconds=59)).get("started")
    assert jobs.tick(env.conn, env.cfg, t1 + timedelta(seconds=61))["started"] == [j["id"]]
    second = jobs.get(env.conn, j["id"])
    assert second["attempts"] == 2 and second["session_id"] != first["session_id"] and second["error"]
    # attempt 2: the launch itself is refused -> backoff doubles
    t2 = t1 + timedelta(minutes=2)
    transcript(env, second, t_user(t2, "go"), {"type": "assistant", "timestamp": iso(t2 + timedelta(seconds=1)),
                                               "isApiErrorMessage": True, "error": "invalid_request",
                                               "message": {"role": "assistant", "content": [
                                                   {"type": "text", "text": "API Error: safeguards flagged"}]}})
    jobs.tick(env.conn, env.cfg, t2 + timedelta(seconds=5))
    r = jobs.get(env.conn, j["id"])
    assert r["status"] == "queued" and r["not_before"] == t2 + timedelta(seconds=5 + 120)
    env.fake.fail_next = [dispatch.DispatchError("the team account's Claude CLI is not signed in")]
    jobs.tick(env.conn, env.cfg, t2 + timedelta(minutes=3))
    r = jobs.get(env.conn, j["id"])
    assert r["status"] == "failed" and r["attempts"] == 3 and "not signed in" in r["error"]
    a = [x for x in alerts.list_alerts(env.conn) if x["kind"] == "job_failed"]
    assert len(a) == 1 and a[0]["needs_user"] and a[0]["session_id"] == "job:%d" % j["id"] and "Flaky" in a[0]["title"]
    # NEEDS YOU: the open alert already shows it; acked, it's gone from both
    assert not [i for i in jobs.needs_you(env.conn) if i["kind"] == "job_failed"]
    assert [i["job_id"] for i in jobs.needs_you(env.conn, include_alerted=True) if i["kind"] == "job_failed"] == [j["id"]]
    alerts.ack(env.conn, a[0]["id"])
    assert not [i for i in jobs.needs_you(env.conn, include_alerted=True) if i["kind"] == "job_failed"]


def test_max_runtime_stops_the_session(env):
    j = new(env, max_runtime_min=10)
    jobs.tick(env.conn, env.cfg, NOW)
    j = jobs.get(env.conn, j["id"])
    assert not jobs.tick(env.conn, env.cfg, NOW + timedelta(minutes=9)).get("timed_out")
    out = jobs.tick(env.conn, env.cfg, NOW + timedelta(minutes=11))
    assert out["timed_out"] == [j["id"]] and env.fake.stops == [("personal", j["bg_id"], None)]
    r = jobs.get(env.conn, j["id"])
    assert r["status"] == "failed" and "max_runtime_min (10 min)" in r["error"] and r["stopped_at"]


def test_starting_job_that_never_reported_back(env):
    j = new(env)
    env.conn.execute("UPDATE jobs SET status = 'starting', started_at = ?, attempts = 1 WHERE id = ?",
                     [NOW - timedelta(minutes=6), j["id"]])
    jobs.tick(env.conn, env.cfg, NOW)
    r = jobs.get(env.conn, j["id"])
    assert r["status"] == "failed" and "never reported back" in r["error"]


# ------------------------------------------------------------------------------- recurrence
def test_recurring_series_and_cancel(env):
    j = new(env, recurrence="every 30m", title="Poll")
    jobs.tick(env.conn, env.cfg, NOW)
    j = jobs.get(env.conn, j["id"])
    t = NOW + timedelta(minutes=4)
    transcript(env, j, t_user(t, "poll"), t_reply(t, "nothing new"), t_turn_done(t))
    out = jobs.tick(env.conn, env.cfg, t + timedelta(seconds=10))
    nxt = jobs.get(env.conn, out["scheduled"][0])
    assert nxt["series_id"] == j["id"] and nxt["status"] == "queued" and nxt["recurrence"] == "every 30m"
    assert nxt["not_before"] == NOW + timedelta(minutes=30) and nxt["title"] == "Poll"
    assert not jobs.tick(env.conn, env.cfg, NOW + timedelta(minutes=29)).get("started")
    assert jobs.tick(env.conn, env.cfg, NOW + timedelta(minutes=30))["started"] == [nxt["id"]]
    # a failed run still schedules the next one; a cancelled run ends the series
    nxt = jobs.get(env.conn, nxt["id"])
    hook(env, "personal", {"hook_event_name": "SessionEnd", "session_id": nxt["session_id"], "reason": "other"},
         NOW + timedelta(minutes=31))
    r = jobs.get(env.conn, nxt["id"])
    assert r["status"] == "failed" and "session ended" in r["error"]
    third = [x for x in jobs.list_jobs(env.conn, status="queued")]
    assert len(third) == 1 and third[0]["series_id"] == j["id"] and third[0]["not_before"] == NOW + timedelta(hours=1)
    c = jobs.cancel(env.conn, third[0]["id"], now=NOW + timedelta(minutes=40))
    assert c["status"] == "cancelled"
    jobs.tick(env.conn, env.cfg, NOW + timedelta(hours=2))
    assert jobs.list_jobs(env.conn, status="open") == []
    with pytest.raises(jobs.JobError, match="already cancelled"):
        jobs.cancel(env.conn, third[0]["id"])


def test_cancel_running_with_stop(env):
    j = new(env)
    jobs.tick(env.conn, env.cfg, NOW)
    j = jobs.get(env.conn, j["id"])
    c = jobs.cancel(env.conn, j["id"], stop_session=True, cfg=env.cfg, now=NOW + timedelta(minutes=1))
    assert c["status"] == "cancelled" and c["stop"]["ok"] and c["stopped_at"] == NOW + timedelta(minutes=1)
    assert env.fake.stops == [("personal", j["bg_id"], None)] and not claims_of(env.conn, j["session_id"])
    with pytest.raises(jobs.JobError, match="no job"):
        jobs.cancel(env.conn, 12345)


# ------------------------------------------------------------------------------- usage limits
def test_usage_limit_hook_pauses_the_account(env, tmp_path):
    text, resets_at, rec_ts = LIMIT_MESSAGES[0]
    seen = jobs._ts(rec_ts)
    until = jobs._ts(resets_at)
    tpath = tmp_path / "duet-session.jsonl"                 # any session of the account, not a job's
    tpath.write_text(json.dumps(t_limit(seen, text, resets_at)) + "\n", encoding="utf-8")
    payload = {"hook_event_name": "StopFailure", "session_id": "0f0f0f0f-1111-4222-8333-444444444444",
               "error": "rate_limit", "last_assistant_message": text, "transcript_path": str(tpath)}
    hook(env, "team", payload, seen)
    p = jobs.pauses(env.conn, seen)
    assert [(x["profile"], x["until_ts"], x["source"]) for x in p] == [("team", until, "usage_limit")]
    a = [x for x in alerts.list_alerts(env.conn) if x["kind"] == "usage_limit"]
    assert len(a) == 1 and a[0]["needs_user"] and a[0]["profile"] == "team" and "session limit" in a[0]["detail"]
    hook(env, "team", payload, seen + timedelta(seconds=5))             # the same limit again: one alert
    assert len([x for x in alerts.list_alerts(env.conn) if x["kind"] == "usage_limit"]) == 1
    w, pj = new(env, profile="team", folder="w", now=seen), new(env, profile="personal", folder="p", now=seen)
    out = jobs.tick(env.conn, env.cfg, seen + timedelta(minutes=1))
    assert out["started"] == [pj["id"]] and "team paused until" in out["waiting"][w["id"]]
    assert [i["profile"] for i in jobs.needs_you(env.conn, seen, include_alerted=True)
            if i["kind"] == "account_paused"] == ["team"]
    out = jobs.tick(env.conn, env.cfg, until + timedelta(seconds=1))
    assert out["unpaused"] == ["team"] and out["started"] == [w["id"]]
    assert all(x["resolved"] for x in alerts.list_alerts(env.conn) if x["kind"] == "usage_limit")


def test_limit_without_reset_time_and_reset_notification(env):
    t = NOW
    hook(env, "client", {"hook_event_name": "StopFailure", "session_id": "s1", "error": "rate_limit",
                        "last_assistant_message": "You've reached your Fable limit. Run /usage-credits to continue "
                                                  "or switch models with /model."}, t)
    assert jobs.pauses(env.conn, t)[0]["until_ts"] == t + jobs.DEFAULT_PAUSE
    hook(env, "client", {"hook_event_name": "Notification", "session_id": "s1",
                        "notification_type": "quota_auto_resume_fired",
                        "message": "Usage limit available again · continuing now"}, t + timedelta(minutes=5))
    assert jobs.pauses(env.conn, t + timedelta(minutes=5)) == []
    assert all(x["resolved"] for x in alerts.list_alerts(env.conn) if x["kind"] == "usage_limit")
    # a quota notification pauses too; a permission prompt mentioning "rate limit" doesn't
    hook(env, "client", {"hook_event_name": "Notification", "session_id": "s1", "notification_type": "permission_prompt",
                        "message": "Claude needs your permission to use" + " Grep (check the rate limit)"}, t)
    assert jobs.pauses(env.conn, t) == []
    hook(env, "client", {"hook_event_name": "Notification", "session_id": "s1",
                        "notification_type": "quota_auto_resume_armed",
                        "message": "Usage limit reached · set to continue automatically at 5:20pm"},
         t + timedelta(minutes=6))
    assert jobs.pauses(env.conn, t + timedelta(minutes=6))[0]["profile"] == "client"
    # an account the hub does not dispatch under, an unknown one and non-limit failures never pause
    hook(env, "viewer", {"hook_event_name": "StopFailure", "session_id": "s2", "error": "rate_limit"}, t)
    hook(env, "nobody", {"hook_event_name": "StopFailure", "session_id": "s4", "error": "rate_limit"}, t)
    hook(env, "team", {"hook_event_name": "StopFailure", "session_id": "s3", "error": "authentication_failed",
                       "last_assistant_message": "Login expired · Please run /login"}, t)
    assert [p["profile"] for p in jobs.pauses(env.conn, t + timedelta(minutes=6))] == ["client"]
    jobs.unpause(env.conn, "client", now=t + timedelta(minutes=7))
    assert jobs.pauses(env.conn, t + timedelta(minutes=7)) == []


def test_running_job_waits_out_a_limit_then_is_continued(env):
    j = new(env, max_runtime_min=10)
    jobs.tick(env.conn, env.cfg, NOW)
    j = jobs.get(env.conn, j["id"])
    t = NOW + timedelta(minutes=2)
    reset = t + timedelta(hours=1)
    text = "You've hit your session limit · resets 6:40pm (Etc/GMT+5)"
    transcript(env, j, t_user(NOW + timedelta(seconds=2), "run the checks"),
               t_reply(t - timedelta(seconds=30), "Working on it.", stop="tool_use"),
               t_limit(t, text, int(reset.replace(tzinfo=timezone.utc).timestamp())), t_turn_done(t))
    out = jobs.tick(env.conn, env.cfg, t + timedelta(seconds=10))
    r = jobs.get(env.conn, j["id"])
    assert r["status"] == "running" and r["limited_at"] == t and "usage limit until" in r["waiting_reason"]
    assert out["paused"] == ["personal"] and jobs.pauses(env.conn, t)[0]["until_ts"] == reset
    # an unpause by hand sticks (new jobs may try); its runtime clock stops while it waits
    jobs.unpause(env.conn, "personal", now=t + timedelta(minutes=1))
    assert not jobs.tick(env.conn, env.cfg, t + timedelta(minutes=40)).get("timed_out")
    assert jobs.get(env.conn, j["id"])["status"] == "running" and jobs.pauses(env.conn, t) == []
    assert env.fake.resumes == []
    # the limit resets; Claude Code didn't go on by itself within the grace: the hub resumes it
    assert not jobs.tick(env.conn, env.cfg, reset + timedelta(minutes=1)).get("continued")
    out = jobs.tick(env.conn, env.cfg, reset + timedelta(minutes=3))
    assert out["continued"] == [j["id"]] and env.fake.resumes == [("personal", j["session_id"], jobs.CONTINUE_TEXT)]
    r = jobs.get(env.conn, j["id"])
    assert r["continues"] == 1 and r["continued_at"] == reset + timedelta(minutes=3)
    assert not jobs.tick(env.conn, env.cfg, reset + timedelta(minutes=5)).get("continued")   # waits for it
    t2 = reset + timedelta(minutes=6)
    transcript(env, j, t_user(t2, jobs.CONTINUE_TEXT), t_reply(t2 + timedelta(seconds=20), "DONE after the reset"),
               t_turn_done(t2 + timedelta(seconds=21)))
    out = jobs.tick(env.conn, env.cfg, t2 + timedelta(seconds=30))
    r = jobs.get(env.conn, j["id"])
    assert out["done"] == [j["id"]] and r["result"] == "DONE after the reset" and r["limited_at"] is None


def test_limit_auto_continued_by_claude_code(env):
    """Claude Code's own auto-continue (activity after the limit) means the hub doesn't step in."""
    j = new(env)
    jobs.tick(env.conn, env.cfg, NOW)
    j = jobs.get(env.conn, j["id"])
    t = NOW + timedelta(minutes=1)
    transcript(env, j, t_user(t, "go"), t_limit(t + timedelta(seconds=5), "You've hit your session limit",
                                                int((t + timedelta(minutes=30)).replace(tzinfo=timezone.utc).timestamp())))
    jobs.tick(env.conn, env.cfg, t + timedelta(seconds=10))
    assert jobs.get(env.conn, j["id"])["limited_at"]
    t2 = t + timedelta(minutes=31)
    transcript(env, j, t_user(t2, "Continue from where you left off."))
    jobs.tick(env.conn, env.cfg, t2 + timedelta(minutes=5))
    r = jobs.get(env.conn, j["id"])
    assert r["limited_at"] is None and r["waiting_reason"] is None and env.fake.resumes == []


def test_daily_token_budget(env):
    env.cfg.dispatch_daily_token_budget = {"team": 1000}
    midnight = jobs._from_local(jobs._local(NOW).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0))
    today = midnight + (NOW - midnight) / 2
    rows = [(1, today, 400, 300, 50_000, 200), (2, midnight - timedelta(minutes=1), 9000, 0, 0, 0),
            (3, NOW, 100, 100, 0, 0)]
    for i, ts, tin, tout, cread, cwrite in rows:
        env.conn.execute("INSERT INTO usage(id, profile, session_id, response_id, ts, input_tokens, output_tokens, "
                         "cache_read_tokens, cache_write_tokens) VALUES (?, 'team', 's', ?, ?, ?, ?, ?, ?)",
                         [i, "r%d" % i, ts, tin, tout, cread, cwrite])
    st = jobs.budget_status(env.conn, env.cfg, NOW)["team"]
    assert st == {"budget": 1000, "used": 1100, "since": midnight}         # cache reads and yesterday don't count
    w = new(env, profile="team")
    out = jobs.tick(env.conn, env.cfg, NOW)
    p = jobs.pauses(env.conn, NOW)
    assert out["paused"] == ["team"] and p[0]["source"] == "budget" and p[0]["until_ts"] == midnight + timedelta(days=1)
    assert "daily budget" in out["waiting"][w["id"]]
    assert [x["kind"] for x in alerts.list_alerts(env.conn)] == ["token_budget"]
    env.cfg.dispatch_daily_token_budget = {"team": 5000}                   # raised: lifted on the next pass
    out = jobs.tick(env.conn, env.cfg, NOW + timedelta(seconds=30))
    assert out["started"] == [w["id"]] and jobs.pauses(env.conn, NOW) == []


def test_manual_pause(env):
    p = jobs.pause(env.conn, "team", NOW + timedelta(hours=2), reason="maintenance", now=NOW, cfg=env.cfg)
    assert p["source"] == "manual" and p["until_ts"] == NOW + timedelta(hours=2)
    assert jobs.pause(env.conn, "team", minutes=30, now=NOW, cfg=env.cfg)["until_ts"] == NOW + timedelta(minutes=30)
    assert len([a for a in alerts.list_alerts(env.conn) if not a["resolved"]]) == 1
    for bad in ("viewer", "nobody"):
        with pytest.raises(jobs.JobError):
            jobs.pause(env.conn, bad, minutes=5, cfg=env.cfg)
    jobs.unpause(env.conn, "team", now=NOW)
    assert jobs.pauses(env.conn, NOW) == [] and all(a["resolved"] for a in alerts.list_alerts(env.conn))


# ------------------------------------------------------------------------------- digest, NEEDS YOU, runner
def test_digest_section_and_needs_you(env):
    assert jobs.digest_section(env.conn, NOW - timedelta(hours=1)) == ""
    a = new(env, folder="a", title="Alpha")
    b = new(env, folder="b", title="Beta", recurrence="daily 06:00")
    jobs.tick(env.conn, env.cfg, NOW)
    ja = jobs.get(env.conn, a["id"])
    hook(env, "personal", {"hook_event_name": "Notification", "session_id": ja["session_id"],
                           "notification_type": "elicitation_dialog", "message": "Which database should I use?"},
         NOW + timedelta(seconds=30))
    r = jobs.get(env.conn, a["id"])
    assert r["status"] == "running" and r["waiting_reason"] == "Which database should I use?"
    items = jobs.needs_you(env.conn)
    assert [(i["kind"], i["job_id"]) for i in items] == [("job_waiting", a["id"])]
    assert items[0]["needs"] == "Which database should I use?" and items[0]["cwd"] == r["cwd"]
    text = jobs.digest_section(env.conn, NOW - timedelta(hours=1))
    assert text.startswith("== Dispatcher") and "1 running, 1 queued (0 ready, 1 scheduled)" in text
    assert '"Alpha"' in text and "waiting: Which database" in text and "(daily 06:00)" in text
    jobs.pause(env.conn, "team", minutes=60, reason="by hand", now=NOW, cfg=env.cfg)
    assert "PAUSED team" in jobs.digest_section(env.conn, "1h")


def test_run_forever_survives_errors_and_wakes(env, monkeypatch):
    calls = []

    def fake_tick(conn, cfg, now=None):
        calls.append(time.monotonic())
        if len(calls) == 1:
            raise RuntimeError("a pass that fails")
        return {"started": [1], "alerts": [{"id": 9}]}
    monkeypatch.setattr(jobs, "tick", fake_tick)
    stop = threading.Event()
    published = []
    th = threading.Thread(target=jobs.run_forever, args=(lambda: env.conn, stop, lambda: env.cfg),
                          kwargs={"interval_s": 0.2, "publish": lambda k, v: published.append(k)}, daemon=True)
    th.start()
    deadline = time.time() + 5
    while len(calls) < 3 and time.time() < deadline:
        time.sleep(0.05)
    assert len(calls) >= 3 and "alert" in published and "jobs" in published
    stop.set()
    th.join(5)
    assert not th.is_alive()
    # a long interval is cut short by wake()
    calls.clear()
    jobs._WAKE.clear()
    stop2 = threading.Event()
    th = threading.Thread(target=jobs.run_forever, args=(lambda: env.conn, stop2, env.cfg), kwargs={"interval_s": 30},
                          daemon=True)
    th.start()
    while not calls and time.time() < deadline + 5:
        time.sleep(0.05)
    t0 = time.monotonic()
    jobs.wake()
    while len(calls) < 2 and time.monotonic() - t0 < 5:
        time.sleep(0.05)
    assert len(calls) == 2 and calls[1] - t0 < 3
    stop2.set()
    th.join(5)


def test_on_hook_event_never_raises(env, monkeypatch):
    jobs.on_hook_event(env.conn, "team", None, cfg=env.cfg)
    jobs.on_hook_event(env.conn, "team", {"hook_event_name": "Stop"}, cfg=env.cfg)
    monkeypatch.setattr(jobs, "_fetch", lambda *a, **k: 1 / 0)
    jobs.on_hook_event(env.conn, "team", {"hook_event_name": "Stop", "session_id": "x"}, cfg=env.cfg)


# ------------------------------------------------------------------------------- accounts come from the config
def test_only_dispatch_profiles_take_jobs(env):
    """Which accounts a job may run under is the config's `dispatch` flag, nothing else."""
    assert [p["id"] for p in (new(env, profile=x) for x in ("personal", "team", "client"))]
    env.cfg.profile("viewer").dispatch = True                      # switched on: accepted from now on
    assert new(env, profile="viewer", folder="v")["profile"] == "viewer"
    env.cfg.profile("team").dispatch = False                       # switched off: refused from now on
    with pytest.raises(jobs.JobError, match="'team' is not set up for dispatch"):
        new(env, profile="team", folder="w2")
    # without cfg the queue uses the runner's last config (here: none yet, so config.json's single default profile)
    with pytest.raises(jobs.JobError, match="unknown account 'personal': use one of default"):
        jobs.create(env.conn, profile="personal", cwd=env.folder("p3"), prompt="x")
    jobs.tick(env.conn, env.cfg, NOW)                              # the runner ran once: its config is used
    assert jobs.create(env.conn, profile="personal", cwd=env.folder("p3"), prompt="x")["profile"] == "personal"


def test_single_default_profile_runs_jobs(tmp_path, monkeypatch):
    """A PC with one account: config.json lists no profiles, so jobs run under "default"."""
    cfg = config.load(tmp_path / "data")
    assert cfg.profile_ids(dispatch_only=True) == ["default"]
    conn = db.open_db(tmp_path / "hub.duckdb")
    fake = FakeDispatch()
    for name in ("launch", "stop_session", "resume", "resolve_session_id"):
        monkeypatch.setattr(dispatch, name, getattr(fake, name))
    monkeypatch.setattr(jobs.capacity, "recommend",
                        lambda use_cache=True: {"level": "ok", "recommended_additional_sessions": 10})
    monkeypatch.setattr(jobs, "_last_cfg", None)
    work = tmp_path / "proj"
    work.mkdir()
    try:
        j = jobs.create(conn, profile="default", cwd=str(work), prompt="tidy up", now=NOW, cfg=cfg)
        out = jobs.tick(conn, cfg, NOW)
        assert out["started"] == [j["id"]] and fake.launches[0]["profile"] == "default"
        # a usage limit on that account pauses it like any other dispatch account
        jobs.on_hook_event(conn, "default", {"hook_event_name": "StopFailure", "session_id": "s9",
                                             "error": "rate_limit"}, cfg=cfg, now=NOW)
        assert [p["profile"] for p in jobs.pauses(conn, NOW)] == ["default"]
        with pytest.raises(jobs.JobError, match="unknown account 'team': use one of default"):
            jobs.create(conn, profile="team", cwd=str(work), prompt="x", cfg=cfg)
    finally:
        conn.close()


def test_budget_follows_the_configs_profiles(env):
    """Budgets are checked for whatever profiles the config lists, by id."""
    env.cfg.profiles.append(config.Profile(id="side-project", config_dir=env.tmp / "cfg-side"))
    env.cfg.dispatch_daily_token_budget = {"side-project": 10}
    env.conn.execute("INSERT INTO usage(id, profile, session_id, response_id, ts, input_tokens, output_tokens, "
                     "cache_read_tokens, cache_write_tokens) VALUES (1, 'side-project', 's', 'r1', ?, 50, 0, 0, 0)", [NOW])
    out = jobs.tick(env.conn, env.cfg, NOW)
    assert out["paused"] == ["side-project"]
    env.cfg.dispatch_daily_token_budget = {}                               # budget removed: lifted on the next pass
    jobs.tick(env.conn, env.cfg, NOW + timedelta(seconds=30))
    assert jobs.pauses(env.conn, NOW + timedelta(seconds=30)) == []
