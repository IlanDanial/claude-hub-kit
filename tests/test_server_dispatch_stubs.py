"""Stand-ins for hub/jobs.py and hub/dispatch.py with the same functions and arguments as the real
modules (docs/ARCHITECTURE.md describes them). No tests here.

They let the dispatcher's HTTP routes, MCP tools, CLI and UI be tested without starting or stopping
any real Claude session: `StubDispatch` never runs `claude`, `StubJobs` keeps SYNTHETIC job rows in
memory. The real modules are exercised (with their actuators blocked, or on far-future jobs that
never start) in test_server_dispatch_real.py.

`dispatch_server`: a real hub server (uvicorn in a thread, the real routes) over these stubs on a
free port, with its own token and passcode, for the MCP, CLI and headless-browser tests.
"""
from __future__ import annotations

import json
import secrets
import threading
import time
import types
from datetime import datetime, timedelta, timezone

import pytest

from hub import server

STUB_SID = "5e551000-0000-4000-8000-00000000d15a"      # SYNTHETIC session id the stubs hand out
STUB_BG = "5e551000"
BUSY_SID = "b0b0b0b0-0000-4000-8000-000000000b50"
BROKEN_SID = "dead0000-0000-4000-8000-000000000000"


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class StubJobs:
    """In-memory jobs queue with the contract's functions. SYNTHETIC rows only."""

    def __init__(self):
        self.rows: dict[int, dict] = {}
        self.next_id = 1
        self.ticks = 0
        self.hooks: list = []
        self.paused: dict[str, dict] = {}
        self.created: list[dict] = []
        self.cfgs: list = []                # the cfg each create() was given (the hub's live config)
        self.cancels: list = []
        self.forever: list = []
        self.start_on_tick = True
        self.tick_waiting_reason = None     # set to leave "now" jobs queued with a reason

    # -- contract
    def create(self, conn, *, profile, cwd, prompt, title=None, priority=0, when=None, recurrence=None,
               max_runtime_min=None, retries=0, model=None, created_by=None, cfg=None):
        if when == "bogus" or recurrence == "bogus":
            raise ValueError("can't read %r: use now, an ISO time, tonight, 'in 2h' or HH:MM" % (when or recurrence))
        self.cfgs.append(cfg)
        self.created.append(dict(profile=profile, cwd=cwd, prompt=prompt, title=title, priority=priority, when=when,
                                 recurrence=recurrence, max_runtime_min=max_runtime_min, retries=retries,
                                 model=model, created_by=created_by))
        now = _utcnow()
        not_before = None
        if when:
            not_before = now + timedelta(hours=2)
        elif recurrence:
            not_before = now + timedelta(days=1)
        jid = self.next_id
        self.next_id += 1
        row = {"id": jid, "series_id": jid if recurrence else None, "created_at": now, "updated_at": now,
               "created_by": created_by, "title": title, "prompt": prompt, "profile": profile, "cwd": cwd,
               "model": model, "priority": priority, "not_before": not_before, "recurrence": recurrence,
               "max_runtime_min": max_runtime_min, "retries": retries, "attempts": 0, "status": "queued",
               "mode": None, "session_id": None, "bg_id": None, "pid": None, "started_at": None,
               "finished_at": None, "result": None, "error": None, "waiting_reason": None}
        self.rows[jid] = row
        return dict(row)

    def get(self, conn, job_id):
        r = self.rows.get(int(job_id))
        return dict(r) if r else None

    def list_jobs(self, conn, status=None, profile=None, limit=100):
        rows = [dict(r) for r in self.rows.values()
                if (status is None or r["status"] == status) and (profile is None or r["profile"] == profile)]
        return sorted(rows, key=lambda r: -r["id"])[:limit]

    def cancel(self, conn, job_id, *, stop_session=False):
        r = self.rows.get(int(job_id))
        if r is None:
            raise LookupError("no job #%s" % job_id)
        if r["status"] not in ("queued", "starting", "running"):
            raise ValueError("job #%s is already %s" % (job_id, r["status"]))
        self.cancels.append((int(job_id), stop_session))
        r.update(status="cancelled", finished_at=_utcnow())
        return {"ok": True, "job": dict(r), "detail": "session stopped" if stop_session else "session left running"}

    def tick(self, conn, cfg, now=None):
        self.ticks += 1
        started = []
        for r in self.rows.values():
            if r["status"] != "queued" or (r["not_before"] and r["not_before"] > _utcnow()):
                continue
            if self.tick_waiting_reason:
                r["waiting_reason"] = self.tick_waiting_reason
                continue
            if self.start_on_tick:
                r.update(status="running", mode="live", session_id=STUB_SID, bg_id=STUB_BG, started_at=_utcnow(),
                         attempts=r["attempts"] + 1)
                started.append(r["id"])
        return {"started": started}

    def run_forever(self, get_conn, stop_event, cfg, interval_s=30):
        self.forever.append({"stop_event": stop_event, "cfg": cfg, "interval_s": interval_s})
        while not stop_event.is_set():
            self.tick(get_conn(), cfg)
            stop_event.wait(interval_s)

    def on_hook_event(self, conn, profile, hook):
        self.hooks.append((profile, hook.get("hook_event_name"), hook.get("session_id")))

    def pauses(self, conn):
        return [dict(p) for p in self.paused.values()]

    def unpause(self, conn, profile):
        self.paused.pop(profile, None)

    def digest_section(self, conn, since):
        return "== Dispatcher ==\n  stub: %d job(s) since %s" % (len(self.rows), since)

    def needs_you(self, conn):
        return [{"job_id": r["id"], "kind": "job_failed", "profile": r["profile"], "title": r["title"],
                 "cwd": r["cwd"], "error": r["error"], "finished_at": r["finished_at"]}
                for r in self.rows.values() if r["status"] == "failed"]

    # -- helpers for tests (SYNTHETIC)
    def add_pause(self, profile, minutes=60, reason="usage limit reached (synthetic)"):
        self.paused[profile] = {"profile": profile, "until_ts": _utcnow() + timedelta(minutes=minutes),
                                "reason": reason, "source": "usage_limit", "created_at": _utcnow()}


def _mode(cfg) -> str:
    """The permission mode a session would start in: the config's, like hub.dispatch."""
    return "bypassPermissions" if getattr(cfg, "permission_mode", None) == "bypassPermissions" else "auto"


class StubDispatch:
    """hub.dispatch's API without running claude. Records every call. Like the real module it
    takes everything about accounts and the permission mode from the cfg it is handed."""

    def __init__(self):
        self.calls: list = []
        self.launch_result = None

    def launch(self, profile_id, cwd, prompt, *, name=None, model=None, allow_headless=True, cfg=None):
        self.calls.append(("launch", profile_id, cwd, prompt, name, model, cfg))
        if prompt == "refuse me":
            raise ValueError("folder refused (stub)")
        mode = _mode(cfg)
        return self.launch_result or {"ok": True, "mode": "live", "session_id": STUB_SID, "bg_id": STUB_BG,
                                      "pid": None, "command": "claude --bg ...", "permission_mode": mode,
                                      "detail": "live background session %s started in %s mode"
                                                % (STUB_BG, "bypass" if mode == "bypassPermissions" else "auto")}

    def resume(self, conn, profile_id, session_id, prompt=None, *, cfg=None):
        self.calls.append(("resume", profile_id, session_id, prompt, cfg))
        if session_id == BUSY_SID:
            raise ValueError("that session is already running; restart it instead")
        if session_id == BROKEN_SID:
            return {"ok": False, "detail": "claude --bg --resume failed (exit 1): crash"}
        return {"ok": True, "mode": "live", "session_id": STUB_SID, "same_id": False,
                "previous_session_id": session_id, "bg_id": STUB_BG, "detail": "resumed (stub)"}

    def restart_bypass(self, conn, profile_id, session_id, *, cfg=None):
        self.calls.append(("restart_bypass", profile_id, session_id, cfg))
        if session_id == BUSY_SID:
            raise ValueError("not restarting: it is busy (busy). Try again when it is idle.")
        return {"ok": True, "mode": "live", "session_id": session_id, "same_id": True, "bg_id": session_id[:8],
                "restarted": True, "detail": "restarted: resumed (stub)"}

    def control_info(self, conn, profile_id, session_id, cfg=None):
        self.calls.append(("control_info", profile_id, session_id, cfg))
        prof = cfg.profile(profile_id) if cfg is not None else None
        return {"profile": profile_id, "session_id": session_id, "live": True, "controllable": False,
                "permission_mode": "auto", "can_resume": False, "can_restart": True, "reason": None,
                "dispatchable": bool(prof is not None and getattr(prof, "dispatch", True))}


def stub_hub(cfg=None, *, jobs=True, roster_rows=None, **kw):
    """A fake-library Hub (test_server_fakes) plus StubJobs/StubDispatch."""
    from test_server_fakes import make_hub
    hub = make_hub(cfg=cfg, jobs=jobs, **kw)
    hub.lib.jobs = StubJobs()
    hub.lib.dispatch = StubDispatch()
    if roster_rows is not None:
        hub.lib.roster.rows = roster_rows
    return hub


@pytest.fixture
def dispatch_server(tmp_path, monkeypatch):
    """A real hub server over the stubs (fake config/roster/alerts), on a free port."""
    import uvicorn
    from conftest import free_port
    from test_server_fakes import PASSCODE, make_cfg

    port = free_port()
    cfg = make_cfg()
    cfg.api_token = "dispatch-test-" + secrets.token_hex(16)
    cfg.hook_secret = "dispatch-hook-" + secrets.token_hex(16)
    cfg.port = port
    cfg.data_dir = tmp_path
    # what the hub's config.json would hold: the MCP server and the CLI read the accounts from it
    (tmp_path / "config.json").write_text(json.dumps({
        "api_token": cfg.api_token, "hook_secret": cfg.hook_secret, "port": port,
        "permission_mode": cfg.permission_mode, "profiles": [p.to_json() for p in cfg.profiles]}), encoding="utf-8")
    hub = stub_hub(cfg)
    app = server.create_app(hub, background=False)
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on"))
    t = threading.Thread(target=srv.run, name="dispatch-test-hub", daemon=True)
    t.start()
    deadline = time.time() + 20
    while not srv.started and time.time() < deadline:
        time.sleep(0.05)
    if not srv.started:
        pytest.fail("test hub did not start")
    yield types.SimpleNamespace(hub=hub, cfg=cfg, port=port, token=cfg.api_token, passcode=PASSCODE,
                                config_path=tmp_path / "config.json", url="http://127.0.0.1:%d" % port,
                                jobs=hub.lib.jobs, dispatch=hub.lib.dispatch)
    srv.should_exit = True
    t.join(15)
