"""Fakes of DATA's library for the server tests (no tests in here).

`make_hub()` builds a Hub around fake config/roster/alerts/search/messaging/ingest modules,
so the HTTP layer can be tested without a real DB or the user's Claude profiles.

`make_cfg()` is a real hub.config.Config with four example profiles that cover every kind:

    default    the standard folder (env_unset), dispatch=False: the hub watches it only
    personal   dispatchable, chrome
    team       dispatchable, with an alias ("hubteam": the command its owner types)
    client     dispatchable, nothing else set

`single_cfg()` is the config of a PC with one account: the lone "default" profile, dispatchable.
"""
from __future__ import annotations

import socket
import types
from pathlib import Path

from fastapi.testclient import TestClient

from hub import server

API_TOKEN = "test-api-token-0123456789abcdef"
HOOK_SECRET = "test-hook-secret-0123456789abcdef"
PASSCODE = "correct horse"
LEAKY_TOKEN = "msg-token-SHOULD-NEVER-LEAK-42424242"
HOME = Path(r"C:\Users\alex")
TEAM_ALIAS = "hubteam"


def _dead_port() -> int:
    """A port nothing listens on (bound once and released): the fake config's port, so a test
    that forgets to set its own can never reach a hub that really runs on this PC."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


DEAD_PORT = _dead_port()


def _profile(pid, d, acct, unset=False, **kw):
    from hub.config import Profile
    return Profile(id=pid, config_dir=HOME / d, account=acct, env_unset=unset, **kw)


def make_cfg(passcode_hash="scrypt$fake", *, permission_mode="auto", profiles=None):
    from hub.config import Config
    if profiles is None:
        profiles = [_profile("default", ".claude", "a@example.com", True, dispatch=False),
                    _profile("personal", ".claude-personal", "a@example.com", chrome=True),
                    _profile("team", ".claude-team", "t@example.com", alias=TEAM_ALIAS),
                    _profile("client", ".claude-client", "c@example.com")]
    return Config(profiles=profiles, data_dir=HOME / ".claude-hub", db_path=":memory:", port=DEAD_PORT,
                  api_token=API_TOKEN, hook_secret=HOOK_SECRET, passcode_hash=passcode_hash,
                  permission_mode=permission_mode, pc_name="my-pc")


def single_cfg(**kw):
    """One account on the PC: what config.load() gives when config.json lists no profiles."""
    return make_cfg(profiles=[_profile("default", ".claude", "", True)], **kw)


class FakeConfig:
    def __init__(self, cfg):
        self.cfg = cfg

    def load(self):
        return self.cfg

    def check_passcode(self, pw):
        return pw == PASSCODE

    def set_passcode(self, pw):
        self.cfg.passcode_hash = "scrypt$" + pw


class FakeRoster:
    def __init__(self):
        self.registered = []
        self.refreshed = 0
        self.rows = [
            {"profile": "team", "session_id": "11111111-aaaa-bbbb-cccc-000000000001", "pid": 4242, "live": True,
             "kind": "interactive", "status": "busy", "state": None, "cwd": r"C:\Users\alex\fixture-a",
             "name": "fixture session A", "title": "fixture session A", "started_at": "2026-12-11T09:00:00",
             "last_activity": "2026-12-11T10:00:00",
             "last_text": "ran env: CLAUDE_CODE_MESSAGING_TOKEN=" + LEAKY_TOKEN,
             "needs_attention": False, "can_send": True, "send_via": "pipe",
             # things that must never reach a client:
             "token": LEAKY_TOKEN, "socket_path": r"\\.\pipe\LOCAL\cc-msg-abc",
             "endpoint": {"token": LEAKY_TOKEN, "pid": 4242}},
            {"profile": "default", "session_id": "22222222-aaaa-bbbb-cccc-000000000002", "pid": None, "live": False,
             "kind": "interactive", "status": None, "state": None, "cwd": r"C:\tmp", "name": None, "title": None,
             "started_at": None, "last_activity": "2026-12-10T10:00:00", "last_text": "done",
             "needs_attention": False, "can_send": False, "send_via": None},
        ]

    def refresh(self, conn, profiles):
        self.refreshed += 1
        return [dict(r) for r in self.rows if r["live"]]

    def list_sessions(self, conn, include_inactive_days=7):
        return [dict(r) for r in self.rows]

    def register_endpoint(self, conn, profile, session_id, pid, socket_path, token):
        self.registered.append((profile, session_id, pid, socket_path, token))


class FakeAlerts:
    def __init__(self):
        self.events = []
        self.acked = []
        self.calls = []
        self.alerts = [
            {"id": 1, "ts": "2026-12-11T10:00:00", "profile": "team", "session_id": "s1", "kind": "permission_prompt",
             "needs_user": True, "title": "fixture session A", "detail": "Claude needs your permission to use" + " Edit",
             "cwd": r"C:\fixture", "acked_at": None},
            {"id": 2, "ts": "2026-12-11T09:00:00", "profile": "default", "session_id": "s2", "kind": "stop_failure",
             "needs_user": False, "title": "t", "detail": "d", "cwd": None, "acked_at": None},
        ]

    def record_event(self, conn, profile, hook):
        self.events.append((profile, hook))
        if hook.get("hook_event_name") == "Notification":
            return {"id": 99, "profile": profile, "session_id": hook.get("session_id"), "kind": "permission_prompt",
                    "title": "needs you", "detail": hook.get("message")}
        return None

    def list_alerts(self, conn, since=None, unread_only=False, limit=200):
        self.calls.append({"since": since, "unread_only": unread_only, "limit": limit})
        rows = [a for a in self.alerts if not (unread_only and (a["acked_at"] or a["id"] in self.acked))]
        return rows[:limit]

    def ack(self, conn, alert_id):
        self.acked.append(alert_id)

    # Same signature as hub.alerts.add_alert (a mismatch here once hid a TypeError in the server).
    def add_alert(self, conn, profile, session_id, kind, needs_user, title, detail, cwd=None, event_id=None,
                  *, dedupe=True):
        a = {"id": 500 + len(self.alerts), "kind": kind, "title": title, "detail": detail, "profile": profile,
             "session_id": session_id, "needs_user": needs_user, "acked_at": None}
        self.alerts.append(a)
        return a

    def digest(self, conn, since="1h", profiles=None):
        self.digest_profiles = profiles
        return f"digest fixture (since {since})\n"


class FakeSearch:
    def __init__(self):
        self.fail = False
        self.calls = []

    def search(self, conn, q, profile=None, limit=50):
        self.calls.append((q, profile, limit))
        if self.fail:
            raise RuntimeError("index rebuilding")
        return [{"profile": "team", "session_id": "s1", "uuid": "u1", "ts": "2026-12-11T10:00:00", "role": "assistant",
                 "snippet": f"found {q}", "cwd": r"C:\fixture", "title": "t", "score": 1.5}]

    def ensure_index(self, conn, force=False):
        pass


class FakeMessaging:
    def __init__(self):
        self.sent = []
        self.started = []

    def send(self, conn, profile, session_id, text):
        self.sent.append((profile, session_id, text))
        return {"ok": True, "via": "pipe", "detail": "wrote to pipe with token " + LEAKY_TOKEN}

    def start(self, profile, cwd, prompt, permission_mode="auto"):
        self.started.append((profile, cwd, prompt, permission_mode))
        return {"ok": True, "session_id": "33333333-aaaa-bbbb-cccc-000000000003"}


class FakeIngest:
    def __init__(self):
        self.calls = 0

    def ingest_all(self, conn, profiles, max_seconds=None):
        self.calls += 1
        return {"files_pending": 0, "bytes_pending": 0, "complete": True, "seconds": 0.01}


class FakeCapacity:
    def __init__(self):
        self.level = "ok"
        self.calls = 0

    def recommend(self, use_cache=True):
        self.calls += 1
        n = {"ok": 9, "tight": 2, "critical": 0}[self.level]
        return {"level": self.level, "recommended_additional_sessions": n, "advice": f"{self.level} advice",
                "available_gb": 6.0, "total_gb": 16.0, "reserve_gb": 1.6, "per_session_mb": 250,
                "measured_from_sessions": 3, "running_sessions": 3, "claude_processes": {}}


class FakeConn:
    """Stands in for a DuckDB connection when the fakes never touch it."""

    def cursor(self):
        return self

    def execute(self, *a, **k):
        return self

    def fetchall(self):
        return []

    def fetchone(self):
        return None

    def rollback(self):
        pass

    def close(self):
        pass


def make_hub(conn=None, cfg=None, **kw):
    cfg = cfg or make_cfg()
    lib = types.SimpleNamespace(config=FakeConfig(cfg), roster=FakeRoster(), alerts=FakeAlerts(),
                                search=FakeSearch(), messaging=FakeMessaging(), ingest=FakeIngest(),
                                capacity=FakeCapacity(),
                                db=types.SimpleNamespace())
    hub = server.Hub(cfg, conn if conn is not None else FakeConn(), lib, ingest=False, roster=False, **kw)
    return hub


def client(hub, host="127.0.0.1", **kw):
    app = server.create_app(hub, background=False)
    return TestClient(app, client=(host, 50000), **kw)


def bearer():
    return {"Authorization": f"Bearer {API_TOKEN}"}


def hook_headers(**extra):
    h = {"X-Hub-Secret": HOOK_SECRET, "Content-Type": "application/json"}
    h.update(extra)
    return h
