"""End-to-end tests of hub.dispatch with real, throwaway Claude Code sessions.

Skipped unless CLAUDE_HUB_E2E=1. They start real sessions (the cheapest model, one-word answers),
so they use a little of the plan and take a few minutes. Nothing here names an account:

  CLAUDE_HUB_E2E_CONFIG   a config.json whose `profiles` are the accounts to use (the ones with
                          dispatch true; the first is used for most tests, the first two for the
                          launch test). Its permission_mode is the mode under test; the second
                          profile is run in the other mode, so one run covers auto and bypass.
  CLAUDE_HUB_E2E_SCRATCH  a folder that is trusted for those accounts and not inside a git
                          repository; live sessions run in a new subfolder of it. Where it is
                          not trusted, every test that needs a live session skips.
  CLAUDE_HUB_E2E_MODEL    default haiku.

What is checked:
  * launch per account: listed by `claude agents` as a background session, started with exactly
    the flags the config asks for (permission mode, guard file, Chrome), the mode in its own
    transcript, an answer; stop; resume under the same id;
  * restart_bypass of an idle session started in default mode: a copy in the hub's mode;
  * restart_bypass refused for a session showing a permission prompt and for a busy one;
  * a session started with `claude -p` resumed live under the same id;
  * the headless fallback in a folder that is not trusted;
  * a message through the session's pipe, when the session's hooks can be pointed at this test.

No hub has to run and none is contacted. Every session started here is stopped and removed from
the background list, the scratch folders and the sessions' transcript folders are deleted, and no
claude.exe of theirs may be left running.
"""
from __future__ import annotations

import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import pytest

import conftest
from hub import config, db, dispatch, messaging, roster

pytestmark = pytest.mark.skipif(not conftest.E2E, reason="real sessions: set CLAUDE_HUB_E2E=1 to run")

MODEL = conftest.E2E_MODEL
TAG = uuid.uuid4().hex[:6]
ONE_WORD = "Answer with only this one word: %s"
BYPASS = "bypassPermissions"


def claude_processes() -> list[tuple[int, str]]:
    """(pid, command line) of every running claude.exe."""
    import subprocess
    out = subprocess.run(["powershell", "-NoProfile", "-Command",
                          "Get-CimInstance Win32_Process -Filter \"Name='claude.exe'\" | "
                          "ForEach-Object { \"$($_.ProcessId) $($_.CommandLine)\" }"],
                         capture_output=True, text=True, timeout=60).stdout
    rows = []
    for line in out.splitlines():
        head = line.split(" ", 1)
        if head and head[0].isdigit():
            rows.append((int(head[0]), line))
    return rows


def wait_for(fn, timeout=120.0, interval=1.0, what="condition"):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = fn()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError("timed out after %ss waiting for %s (last: %r)" % (timeout, what, last))


def other_mode(mode):
    return "auto" if mode == BYPASS else BYPASS


class E2E:
    def __init__(self, cfg, scratch: Path):
        self.cfg = cfg
        self.scratch = scratch
        self.untrusted = Path(tempfile.mkdtemp(prefix="hub-e2e-untrusted-%s-" % TAG))
        self.profiles = cfg.dispatch_profiles()
        self.started: list[dict] = []          # {profile, session_id, bg_id, pid}

    def prof(self, pid):
        return self.cfg.profile(pid)

    def with_mode(self, mode):
        """The same config in another permission mode."""
        c = config.Config(**{k: getattr(self.cfg, k) for k in self.cfg.__dataclass_fields__})
        c.permission_mode = mode
        return c

    def track(self, profile, res=None, **kw):
        rec = {"profile": profile, "session_id": None, "bg_id": None, "pid": None, "proc_start": None}
        rec.update({k: (res or {}).get(k) for k in ("session_id", "bg_id", "pid", "proc_start")})
        rec.update(kw)
        if rec["pid"] and not rec["proc_start"]:
            rec["proc_start"] = dispatch.process_start(rec["pid"])     # pid reuse can't fool the checks
        self.started.append(rec)
        return rec

    def folder(self, name, untrusted=False):
        f = (self.untrusted if untrusted else self.scratch) / ("%s-%s" % (name, TAG))
        f.mkdir(parents=True, exist_ok=True)
        return str(f)

    # ---- what Claude Code shows
    def agent(self, profile, session_id):
        rows, err = roster.run_agents(self.prof(profile))
        assert err is None, err
        return next((a for a in rows if a.get("sessionId") == session_id), None)

    def answers(self, profile, session_id):
        path = dispatch.find_transcript(self.prof(profile), session_id)
        out = []
        if not path:
            return out
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d.get("type") == "assistant":
                    for b in (d.get("message") or {}).get("content") or []:
                        if isinstance(b, dict) and b.get("type") == "text":
                            out.append(b.get("text") or "")
        return out

    def answered(self, profile, session_id, token, timeout=150):
        try:
            return wait_for(lambda: any(token in t for t in self.answers(profile, session_id)), timeout,
                            what="%s to answer %s" % (session_id, token))
        except AssertionError as e:            # say what the session did answer (it is deleted afterwards)
            found = dispatch.find_transcript(self.prof(profile), session_id) is not None
            last = [" ".join(t.split())[:80] for t in self.answers(profile, session_id)][-3:]
            raise AssertionError("%s; transcript %s; its last answers: %r"
                                 % (e, "found" if found else "missing", last)) from None

    def transcript_bytes(self, profile, session_id) -> bytes:
        path = dispatch.find_transcript(self.prof(profile), session_id)
        return path.read_bytes() if path else b""

    def user_modes(self, profile, session_id):
        path = dispatch.find_transcript(self.prof(profile), session_id)
        modes = []
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                d = json.loads(line)
                if d.get("type") in ("user", "permission-mode") and d.get("permissionMode"):
                    modes.append(d["permissionMode"])
        return modes

    def job_state(self, profile, bg_id):
        return dispatch.job_state(self.prof(profile), bg_id) or {}

    def temp_conn(self, profiles):
        """A private hub DB with a fresh roster of those accounts."""
        d = Path(tempfile.mkdtemp(prefix="hub-e2e-db-"))
        conn = db.open_db(d / "hub.duckdb")
        roster.refresh(conn, [self.prof(p) for p in profiles])
        return conn, d

    # ---- cleanup
    def cleanup(self):
        problems = []
        ids = {r["session_id"] for r in self.started if r.get("session_id")}
        for r in self.started:
            prof = self.prof(r["profile"])
            bg = r.get("bg_id")
            if not bg and r.get("session_id"):
                st = dispatch.job_state(prof, r["session_id"][:8])
                bg = r["session_id"][:8] if st and st.get("sessionId") == r["session_id"] else None
            if bg:
                dispatch.run_cli(prof, ["stop", bg])
                dispatch.run_cli(prof, ["rm", bg])
            if r.get("pid") and roster.pid_alive(r["pid"], r.get("proc_start")):
                dispatch.terminate_pid(r["pid"], r.get("proc_start"), tree=True)
        for r in self.started:
            prof = self.prof(r["profile"])
            if r.get("pid") and not dispatch.wait_gone(r["pid"], 20, r.get("proc_start")):
                problems.append("pid %s still running" % r["pid"])
            if r.get("session_id"):
                f = dispatch.live_session_file(prof, r["session_id"])
                if f and not dispatch.wait_gone(f["pid"], 20, f.get("procStart")):
                    problems.append("session %s still running (pid %s)" % (r["session_id"], f["pid"]))
        # nothing of ours may be left in any claude.exe command line. A background service started
        # by these tests exits by itself a few seconds after its last session (measured: 6 s).
        deadline = time.monotonic() + 60
        strays = ours = []
        while True:
            ours = [(pid, line) for pid, line in claude_processes() if TAG in line or any(i and i in line for i in ids)]
            strays = [(pid, line) for pid, line in ours if "daemon run" not in line]
            if not ours or time.monotonic() > deadline:
                break
            time.sleep(2)
        for pid, line in strays:
            dispatch.terminate_pid(pid, tree=True)
            problems.append("stray claude.exe: %s" % line[:200])
        for pid, line in ours:
            if "daemon run" in line:
                if dispatch.descendants(pid):
                    problems.append("background service %s started by these tests still hosts sessions" % pid)
                else:
                    dispatch.terminate_pid(pid)
                    problems.append("background service %s started by these tests did not exit by itself" % pid)
        # the sessions' transcript folders (named after their scratch folders) and job folders
        for prof in self.profiles:
            for d in (Path(prof.config_dir) / "projects").glob("*%s*" % TAG):
                shutil.rmtree(config.long_path(d, always=True), ignore_errors=True)   # files past MAX_PATH
                if os.path.exists(config.long_path(d, always=True)):
                    problems.append("could not delete %s" % d)
            for r in self.started:
                if r["profile"] == prof.id and r.get("session_id"):
                    for d in (Path(prof.config_dir) / "jobs").glob(r["session_id"][:8]):
                        shutil.rmtree(d, ignore_errors=True)
        shutil.rmtree(self.untrusted, ignore_errors=True)
        for d in list(self.scratch.glob("*-%s" % TAG)):
            shutil.rmtree(d, ignore_errors=True)
            if d.exists():
                problems.append("could not delete %s" % d)
        return problems


@pytest.fixture(scope="module")
def e2e(e2e_cfg, e2e_scratch):
    with conftest.real_environment():           # claude runs for real accounts: it needs the real home
        env = E2E(e2e_cfg, e2e_scratch)
        yield env
        problems = env.cleanup()
    assert not problems, problems


def _signed_in(e2e, prof, trusted=True):
    """Skip unless the account's CLI is signed in and (for live sessions) the scratch folder is
    trusted for the accounts."""
    ok, why = messaging.logged_in(prof)
    if not ok:
        pytest.skip("the %s account's CLI is not signed in (%s)" % (prof.id, why))
    if trusted:
        conftest.require_trusted(e2e.cfg, e2e.scratch)


def _expect_flags(e2e, cfg, prof, flags):
    """The saved flags of a session the dispatcher started are exactly what the config asks for."""
    mode = dispatch.target_mode(cfg)
    assert dispatch.flags_mode(flags) == mode, flags
    assert ("--chrome" in flags) == bool(prof.chrome), flags
    guard = dispatch.guard_settings(cfg)
    if mode == BYPASS and guard:
        assert guard in dispatch._flag_values(flags, "--settings"), flags
    else:
        assert guard is None or guard not in dispatch._flag_values(flags, "--settings"), flags


# --------------------------------------------------------------------------------------
def test_live_launch_stop_resume(e2e):
    """The first account in the config's mode, the second (if there is one) in the other mode."""
    for n, prof in enumerate(e2e.profiles[:2]):
        _signed_in(e2e, prof)
        profile = prof.id
        cfg = e2e.cfg if n == 0 else e2e.with_mode(other_mode(e2e.cfg.permission_mode))
        mode = dispatch.target_mode(cfg)
        folder = e2e.folder("live-%d" % n)
        t1, t3 = ("%s-%d-%s" % (w, n, TAG) for w in ("ALPHA", "GAMMA"))
        res = dispatch.launch(profile, folder, ONE_WORD % t1, name="hub-e2e %d" % n, model=MODEL, cfg=cfg)
        e2e.track(profile, res)
        assert res["ok"] and res["mode"] == "live" and not res["untrusted"], res
        assert res["permission_mode"] == mode
        sid, bg = res["session_id"], res["bg_id"]
        assert sid and sid.startswith(bg) and isinstance(res["pid"], int)
        # Claude Code lists it as a running background session
        a = wait_for(lambda: e2e.agent(profile, sid), 30, what="claude agents")
        assert a["kind"] == "background" and a["id"] == bg and a.get("pid") == res["pid"]
        # started with exactly the dispatcher's flags, in the account's own environment
        _expect_flags(e2e, cfg, prof, e2e.job_state(profile, bg)["respawnFlags"])
        e2e.answered(profile, sid, t1)
        # the mode in its own transcript
        modes = e2e.user_modes(profile, sid)
        assert modes and set(modes) == {mode}, modes
        assert dispatch.permission_mode(prof, sid) == mode
        info = dispatch.control_info(None, profile, sid, cfg)
        assert info["live"] and info["mode_ok"] and info["target_mode"] == mode and info["bypass"] == (mode == BYPASS)
        # stop -> resume: the saved flags already fit, so the same id wakes
        wait_for(lambda: e2e.job_state(profile, bg).get("state") == "done", 60, what="turn done")
        st = dispatch.stop_session(profile, bg_id=bg, cfg=cfg)
        assert st["ok"], st
        assert dispatch.wait_gone(res["pid"], 20, res["proc_start"])
        with pytest.raises(dispatch.DispatchError):           # no transcript -> refused, never an empty session
            dispatch.resume(None, profile, str(uuid.uuid4()), "x", cfg=cfg)
        back = dispatch.resume(None, profile, sid, ONE_WORD % t3, cfg=cfg)
        e2e.track(profile, back)
        assert back["ok"] and back["mode"] == "live" and back["same_id"] and back["session_id"] == sid, back
        assert back["bg_id"] == bg and "--permission-mode" not in back["command"]
        e2e.answered(profile, sid, t3)
        assert e2e.agent(profile, sid).get("pid")
        assert set(e2e.user_modes(profile, sid)) == {mode}
        with pytest.raises(dispatch.DispatchError, match="already running"):
            dispatch.resume(None, profile, sid, "again", cfg=cfg)
        assert dispatch.stop_session(profile, session_id=sid, cfg=cfg)["ok"]


def test_restart_idle_default_mode_session_into_the_hubs_mode(e2e):
    prof = e2e.profiles[0]
    _signed_in(e2e, prof)
    profile, cfg = prof.id, e2e.cfg
    mode = dispatch.target_mode(cfg)
    folder = e2e.folder("restart")
    t1 = "DELTA-%s" % TAG
    rc, out = dispatch.run_cli(prof, ["--bg", "--permission-mode", "default", "-n", "hub-e2e default", "--model", MODEL,
                                      ONE_WORD % t1], folder)
    bg = dispatch._BG_RE.search(out).group(1) if rc == 0 and dispatch._BG_RE.search(out) else None
    assert bg, out
    sid = dispatch.resolve_session_id(prof, bg)
    rec = e2e.track(profile, session_id=sid, bg_id=bg, pid=dispatch.bg_pid(prof, bg, 15))
    e2e.answered(profile, sid, t1)
    wait_for(lambda: e2e.job_state(profile, bg).get("state") == "done", 60, what="turn done")
    assert set(e2e.user_modes(profile, sid)) == {"default"}
    conn, d = e2e.temp_conn([profile])
    try:
        row = roster.get_session(conn, profile, sid)
        assert row["live"] and row["kind"] == "background" and dispatch.busy_reason(row) is None, row
        info = dispatch.control_info(conn, profile, sid, cfg)
        assert info["mode"] == "default" and info["can_restart"] and not info["busy"] and not info["mode_ok"], info
        res = dispatch.restart_bypass(conn, profile, sid, cfg=cfg)
    finally:
        conn.close()
        shutil.rmtree(d, ignore_errors=True)
    e2e.track(profile, res)
    assert res["ok"] and res["restarted"] and res["previous_mode"] == "default", res
    # a background session started with other flags comes back as a copy (documented)
    assert not res["same_id"] and res["session_id"] and res["session_id"] != sid
    assert dispatch.wait_gone(rec["pid"], 20, rec["proc_start"])
    new, nbg = res["session_id"], res["bg_id"]
    flags = e2e.job_state(profile, nbg)["respawnFlags"]
    _expect_flags(e2e, cfg, prof, flags)
    assert dispatch._flag_values(flags, "--model") == [MODEL] and dispatch._flag_values(flags, "-n") == ["hub-e2e default"]
    assert wait_for(lambda: e2e.agent(profile, new) and e2e.agent(profile, new).get("pid"), 30, what="copy live")
    wait_for(lambda: dispatch.permission_mode(prof, new) == mode, 60, what="the copy in the hub's mode")
    assert any(t1 in t for t in e2e.answers(profile, new))           # the conversation carried over
    assert dispatch.stop_session(profile, bg_id=nbg, cfg=cfg)["ok"]


def test_restart_refused_while_prompting_or_busy(e2e):
    prof = e2e.profiles[0]
    _signed_in(e2e, prof)
    profile = prof.id
    cfg = e2e.with_mode(BYPASS)                 # the busy session must run its command without asking
    folder = e2e.folder("refusals")
    # a default-mode session asked to run a command stops at a permission prompt
    rc, out = dispatch.run_cli(prof, ["--bg", "--permission-mode", "default", "-n", "hub-e2e prompt", "--model", MODEL,
                                      "Run this exact shell command with your shell tool: echo checking > prompt-check.txt"],
                               folder)
    m = dispatch._BG_RE.search(out)
    assert rc == 0 and m, out
    pbg = m.group(1)
    psid = dispatch.resolve_session_id(prof, pbg)
    e2e.track(profile, session_id=psid, bg_id=pbg, pid=dispatch.bg_pid(prof, pbg, 15))
    # (state.json keeps state "working"; tempo turns "blocked", the sessions file says "waiting")
    wait_for(lambda: e2e.job_state(profile, pbg).get("tempo") == "blocked", 150, 2, "the permission prompt")
    assert (dispatch.live_session_file(prof, psid) or {}).get("status") == "waiting"
    # a bypass session running a 60 s command is busy
    busy = dispatch.launch(profile, folder, "Run this exact shell command and wait until it has finished: "
                                            "ping -n 60 127.0.0.1 (then say FINISHED).",
                           name="hub-e2e busy", model=MODEL, cfg=cfg)
    e2e.track(profile, busy)
    assert busy["ok"] and busy["mode"] == "live", busy
    wait_for(lambda: b"ping -n 60" in e2e.transcript_bytes(profile, busy["session_id"]), 120, 2,
             "the busy session to start its command")
    time.sleep(3)
    conn, d = e2e.temp_conn([profile])
    try:
        prow = roster.get_session(conn, profile, psid)
        assert prow["live"], prow
        with pytest.raises(dispatch.DispatchError, match="waiting|prompt"):
            dispatch.restart_bypass(conn, profile, psid, cfg=cfg)
        pinfo = dispatch.control_info(conn, profile, psid, cfg)
        assert pinfo["busy"] and not pinfo["can_restart"], pinfo
        with pytest.raises(dispatch.DispatchError, match="busy|progress"):
            dispatch.restart_bypass(conn, profile, busy["session_id"], cfg=cfg)
        binfo = dispatch.control_info(conn, profile, busy["session_id"], cfg)
        assert binfo["busy"] and not binfo["can_restart"], binfo
    finally:
        conn.close()
        shutil.rmtree(d, ignore_errors=True)
    # both are still the same running processes
    assert e2e.agent(profile, psid).get("pid") and e2e.agent(profile, busy["session_id"]).get("pid")
    assert not os.path.exists(os.path.join(folder, "prompt-check.txt"))
    assert dispatch.stop_session(profile, bg_id=pbg, cfg=cfg)["ok"]
    assert dispatch.stop_session(profile, bg_id=busy["bg_id"], cfg=cfg)["ok"]


def test_headless_session_resumes_live_under_same_id(e2e):
    prof = e2e.profiles[0]
    _signed_in(e2e, prof)
    profile, cfg = prof.id, e2e.cfg
    mode = dispatch.target_mode(cfg)
    folder = e2e.folder("from-headless")
    t1, t2 = ("%s-%s" % (w, TAG) for w in ("ETA", "THETA"))
    res = dispatch.launch_headless(prof, folder, ONE_WORD % t1, model=MODEL, cfg=cfg)
    e2e.track(profile, res)
    assert res["ok"] and res["mode"] == "headless"
    sid = res["session_id"]
    assert dispatch.wait_gone(res["pid"], 150, res["proc_start"]), "claude -p did not finish"
    e2e.answered(profile, sid, t1, timeout=10)
    back = dispatch.resume(None, profile, sid, ONE_WORD % t2, cfg=cfg)
    e2e.track(profile, back)
    assert back["ok"] and back["mode"] == "live" and back["same_id"] and back["session_id"] == sid, back
    assert "--permission-mode %s" % mode in back["command"]
    a = wait_for(lambda: e2e.agent(profile, sid), 30, what="claude agents")
    assert a["kind"] == "background"
    e2e.answered(profile, sid, t2)
    assert e2e.user_modes(profile, sid)[-1] == mode
    assert dispatch.stop_session(profile, session_id=sid, cfg=cfg)["ok"]


def test_headless_fallback_in_untrusted_folder(e2e):
    prof = e2e.profiles[0]
    _signed_in(e2e, prof, trusted=False)        # its folder is a new temp folder, outside the scratch
    profile, cfg = prof.id, e2e.cfg
    mode = dispatch.target_mode(cfg)
    folder = e2e.folder("untrusted", untrusted=True)
    if dispatch.is_trusted(prof, folder) is not False:
        pytest.skip("the temp folder is trusted for this account")
    t1, t2 = ("%s-%s" % (w, TAG) for w in ("ZETA", "IOTA"))
    res = dispatch.launch(profile, folder, ONE_WORD % t1, name="hub-e2e headless", model=MODEL, cfg=cfg)
    e2e.track(profile, res)
    assert res["ok"] and res["mode"] == "headless" and res["untrusted"] and res["bg_id"] is None, res
    assert "Ran headless because" in res["detail"] and " -p --session-id " in res["command"]
    assert dispatch.run_hint(prof) in res["detail"]              # how to get that folder trusted
    assert dispatch.wait_gone(res["pid"], 150, res["proc_start"]), "claude -p did not finish"
    sid = res["session_id"]
    e2e.answered(profile, sid, t1, timeout=10)
    assert set(e2e.user_modes(profile, sid)) == {mode}
    assert e2e.agent(profile, sid) is None or not e2e.agent(profile, sid).get("pid")
    # live is refused there, so a resume WITH a message runs headless under the same id
    back = dispatch.resume(None, profile, sid, ONE_WORD % t2, cfg=cfg)
    e2e.track(profile, back)
    assert back["ok"] and back["mode"] == "headless" and back["same_id"] and back["untrusted"], back
    assert dispatch.wait_gone(back["pid"], 150, back["proc_start"])
    e2e.answered(profile, sid, t2, timeout=10)
    nothing = dispatch.resume(None, profile, sid, cfg=cfg)
    assert not nothing["ok"] and nothing["untrusted"]


# --------------------------------------------------------------------------------------
# a message through the session's pipe
# --------------------------------------------------------------------------------------
class _HookSink(http.server.BaseHTTPRequestHandler):
    """Stands in for a hub's /api/hook: keeps the pipe and its token per session id."""
    seen: dict = {}

    def do_POST(self):   # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            sid = json.loads(body or b"{}").get("session_id")
        except ValueError:
            sid = None
        if sid and self.headers.get("X-Msg-Socket") and self.headers.get("X-Msg-Token"):
            self.seen[sid] = (self.headers["X-Msg-Socket"], self.headers["X-Msg-Token"])
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


def test_message_through_the_pipe(e2e, tmp_path):
    """The pipe's token reaches a hub only through the session's hooks. This session's folder
    carries its own hook (the kit's forwarder, pointed at a listener of this test), so the test
    learns the token the way a hub does, registers the endpoint and sends through the pipe."""
    prof = e2e.profiles[0]
    _signed_in(e2e, prof)
    profile, cfg = prof.id, e2e.cfg
    port = conftest.free_port()
    data = tmp_path / "sink-data"
    data.mkdir()
    (data / "config.json").write_text(json.dumps({"hook_secret": "e2e-" + uuid.uuid4().hex, "port": port}),
                                      encoding="utf-8")
    _HookSink.seen = {}
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), _HookSink)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    folder = Path(e2e.folder("pipe"))
    forwarder = Path(__file__).resolve().parents[1] / "hooks" / "forward.py"
    command = '"%s" "%s" --hub-hook --data-dir "%s"' % (sys.executable, forwarder, data)
    hook = [{"hooks": [{"type": "command", "command": command}]}]
    (folder / ".claude").mkdir()
    (folder / ".claude" / "settings.local.json").write_text(json.dumps(
        {"hooks": {"SessionStart": hook, "UserPromptSubmit": hook, "Stop": hook}}), encoding="utf-8")
    t1, t2 = ("%s-%s" % (w, TAG) for w in ("KAPPA", "LAMBDA"))
    conn = None
    try:
        res = dispatch.launch(profile, str(folder), ONE_WORD % t1, name="hub-e2e pipe", model=MODEL, cfg=cfg,
                              allow_headless=False)
        e2e.track(profile, res)
        if not res["ok"]:
            pytest.skip("a folder with its own hooks did not start live here: %s" % res["detail"])
        sid = res["session_id"]
        e2e.answered(profile, sid, t1)
        wait_for(lambda: e2e.job_state(profile, res["bg_id"]).get("state") == "done", 60, what="turn done")
        if sid not in _HookSink.seen:
            dispatch.stop_session(profile, bg_id=res["bg_id"], cfg=cfg)
            pytest.skip("this session's folder hooks did not reach the test (Claude Code did not run them), so "
                        "the pipe token is not known here")
        sock, token = _HookSink.seen[sid]
        conn = db.open_db(tmp_path / "hub.duckdb")
        roster.refresh(conn, [prof])
        roster.register_endpoint(conn, profile, sid, res["pid"], sock, token)
        row = roster.get_session(conn, profile, sid)
        assert row["live"] and row["send_via"] == "pipe" and row["kind"] == "background", row
        assert dispatch.control_info(conn, profile, sid, cfg)["controllable"]
        sent = messaging.send(conn, profile, sid, ONE_WORD % t2, cfg=cfg)
        assert sent["ok"] and sent["via"] == "pipe", sent
        e2e.answered(profile, sid, t2)
        assert token not in json.dumps(roster.list_sessions(conn, 1), default=str)
        assert dispatch.stop_session(profile, bg_id=res["bg_id"], cfg=cfg)["ok"]
    finally:
        if conn is not None:
            conn.close()
        srv.shutdown()
        srv.server_close()
