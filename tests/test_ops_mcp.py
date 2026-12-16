"""hub/mcp_server.py: every tool calls the right HTTP endpoint with the bearer token,
formats the answer, and fails with a friendly message when the hub is down. The account
wording of the tool descriptions and the server instructions comes from config.json, read
when the server starts (generic wording when it can't be read)."""

import asyncio
import json
import os
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from hub import mcp_server as ms  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

TOKEN = "test-api-token"

# /api/sessions rows (SYNTHETIC): s-live and s-attn carry the canonical ui_state/ui_reason; s-old is
# an older hub's row without it (its state is derived from live/needs_attention).
SESSIONS = [
    {"profile": "team", "session_id": "s-old", "live": False, "title": "Old thing", "cwd": "C:\\a",
     "last_activity": "2026-12-10T10:00:00Z", "needs_attention": False},
    {"profile": "personal", "session_id": "s-live", "live": True, "title": "Live one", "cwd": "C:\\b",
     "last_activity": "2026-12-11T09:00:00Z", "needs_attention": False, "state": "working",
     "ui_state": "working", "can_send": True, "send_via": "pipe", "last_text": "running tests"},
    {"profile": "client", "session_id": "s-attn", "live": True, "title": "Needs you", "cwd": "C:\\c",
     "last_activity": "2026-12-11T08:00:00Z", "needs_attention": True, "status": "waiting",
     "ui_state": "needs_you", "ui_reason": "permission_prompt", "attention_reason": "permission_prompt"},
]
ALERTS = [{"id": 7, "ts": "2026-12-11T09:01:00Z", "profile": "client", "kind": "permission_prompt",
           "message": "Claude needs your permission to use" + " Edit", "session_id": "s-attn"}]


class FakeHub:
    def __init__(self, require_token=TOKEN):
        self.calls = []
        hub = self

        class H(BaseHTTPRequestHandler):
            def _go(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"null") if n else None
                u = urlsplit(self.path)
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                hub.calls.append({"method": self.command, "path": u.path, "query": q, "body": body,
                                  "auth": self.headers.get("Authorization")})
                if self.headers.get("Authorization") != f"Bearer {require_token}":
                    return self._send(401, {"error": "unauthorized"})
                p = u.path
                if p == "/api/digest":
                    return self._send(200, f"Digest since {q.get('since')}: 3 sessions, 1 needs you.", text=True)
                if p == "/api/alerts":
                    return self._send(200, ALERTS)
                if p == "/api/sessions":
                    return self._send(200, SESSIONS)
                if p == "/api/search":
                    return self._send(200, [{"profile": "team", "session_id": "s-old", "ts": "2026-12-10T10:00:00Z",
                                             "role": "user", "snippet": "tailscale serve setup", "cwd": "C:\\a",
                                             "title": "Old thing", "score": 3.2}])
                if p.endswith("/transcript"):
                    if "missing" in p:
                        return self._send(404, {"error": "no such session"})
                    return self._send(200, {"messages": [
                        {"ts": "2026-12-11T09:00:00Z", "role": "user", "text": "run the tests"},
                        {"ts": "2026-12-11T09:00:05Z", "role": "assistant", "text": "All 12 passed."}],
                        "has_more": True})
                if p == "/api/sessions/new":
                    return self._send(200, {"ok": True, "session_id": "new-123"})
                if p.endswith("/send"):
                    if "s-dead" in p:
                        return self._send(502, {"ok": False, "via": "resume", "detail": "resume failed"})
                    return self._send(200, {"ok": True, "via": "pipe", "detail": "delivered"})
                if p == "/api/alerts/ack-all":
                    return self._send(200, {"ok": True, "acked": 3})
                if p.startswith("/api/alerts/") and p.endswith("/ack"):
                    return self._send(200, {"ok": True})
                return self._send(404, {"error": "unknown route"})

            do_GET = do_POST = _go

            def _send(self, code, obj, text=False):
                data = obj.encode() if text else json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "text/plain" if text else "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def hub(tmp_path, monkeypatch):
    fake = FakeHub()
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"api_token": TOKEN, "port": fake.port, "hook_secret": "h"}), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_HUB_CONFIG", str(cfg))
    monkeypatch.delenv("CLAUDE_HUB_URL", raising=False)
    monkeypatch.delenv("CLAUDE_HUB_TOKEN", raising=False)
    yield fake
    fake.close()


def call(name, args=None):
    """Call a tool through the MCP server object, like a client would."""
    res = asyncio.run(ms.mcp.call_tool(name, args or {}))
    return "\n".join(c.text for c in res.content if getattr(c, "text", None))


def test_tool_list():
    tools = asyncio.run(ms.mcp.list_tools())
    names = {t.name for t in tools}
    assert names == set(ms.TOOL_NAMES)
    by = {t.name: t for t in tools}
    assert "MAIN TOOL" in by["hub_digest"].description
    for t in tools:
        assert len(t.description) > 80
    assert by["hub_digest"].annotations.read_only_hint is True
    assert by["hub_send"].annotations.read_only_hint is False


def test_digest(hub):
    out = call("hub_digest", {"since": "1d"})
    assert "Digest since 1d" in out
    c = hub.calls[-1]
    assert (c["method"], c["path"], c["query"], c["auth"]) == ("GET", "/api/digest", {"since": "1d"}, f"Bearer {TOKEN}")


def test_digest_default_window(hub):
    call("hub_digest")
    assert hub.calls[-1]["query"] == {"since": "1h"}


def test_alerts(hub):
    out = call("hub_alerts", {})
    assert "#7" in out and "permission_prompt" in out and "s-attn" in out
    assert hub.calls[-1]["query"] == {"unread": "1"}
    call("hub_alerts", {"since": "2h", "unread_only": False})
    assert hub.calls[-1]["query"] == {"since": "2h"}


def test_sessions_sorted_and_filtered(hub):
    out = call("hub_sessions", {"days": 3})
    assert hub.calls[-1]["query"] == {"days": "3"}
    lines = [l for l in out.splitlines() if l.startswith("- ")]
    assert "s-attn" in lines[0] and "| needs you (permission prompt) | process running |" in lines[0]
    assert "s-live" in lines[1] and "| working | process running |" in lines[1]
    assert "s-old" in lines[2] and "| ended | process gone (resumable) |" in lines[2]
    assert out.startswith("3 session(s) in the last 3 day(s), all accounts: 1 working, 1 needs you, 0 idle, "
                          "1 ended (2 with a running process).")
    # the per-account line: first the profiles of config.json (this one lists none, so the one
    # standard profile "default"), then every other account that has a session
    assert "Open (not ended) per account: default 0, client 1, personal 1, team 0." in out
    assert "running tests" in out
    # filters keep the all-account counts and say what they left out
    out = call("hub_sessions", {"profile": "team"})
    assert "session s-old" in out and "session s-live" not in out
    assert "Filter account team: 1 match. Not shown because of the filter: 2 (1 needs you (client s-attn), " \
           "1 working (personal s-live))." in out
    out = call("hub_sessions", {"live_only": True, "limit": 1})
    assert "s-attn" in out and "… 1 more not shown (raise `limit` or filter): 1 working (personal s-live)." in out
    assert "1 ended" in out.splitlines()[3]


def test_search(hub):
    out = call("hub_search", {"query": "tailscale", "profile": "team", "limit": 5})
    assert "tailscale serve setup" in out
    assert hub.calls[-1]["query"] == {"q": "tailscale", "profile": "team", "limit": "5"}


def test_transcript(hub):
    out = call("hub_transcript", {"profile": "personal", "session_id": "s-live", "limit": 2})
    c = hub.calls[-1]
    assert c["path"] == "/api/sessions/personal/s-live/transcript" and c["query"] == {"limit": "2"}
    assert out.index("run the tests") < out.index("All 12 passed.")
    assert 'before="2026-12-11T09:00:00Z"' in out


def test_transcript_escapes_path(hub):
    call("hub_transcript", {"profile": "team", "session_id": "../x y"})
    assert hub.calls[-1]["path"].startswith("/api/sessions/team/..%2Fx%20y/")


def test_send(hub, monkeypatch):
    monkeypatch.setattr(ms, "_claude_ancestor", lambda: None)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)     # who is calling: test_send_resume.py
    out = call("hub_send", {"profile": "personal", "session_id": "s-live", "text": "run the tests"})
    c = hub.calls[-1]
    assert (c["method"], c["path"], c["body"]) == ("POST", "/api/sessions/personal/s-live/send", {"text": "run the tests"})
    assert "via pipe" in out


def test_send_failure_is_an_error(hub):
    with pytest.raises(ToolError, match="resume failed"):
        call("hub_send", {"profile": "team", "session_id": "s-dead", "text": "hi"})


def test_send_rejects_empty_text(hub):
    with pytest.raises(ToolError, match="empty"):
        call("hub_send", {"profile": "team", "session_id": "x", "text": "  "})
    assert hub.calls == []


def test_start_session(hub):
    out = call("hub_start_session", {"profile": "client", "cwd": "C:\\Users\\alex\\Code", "prompt": "hello"})
    c = hub.calls[-1]
    assert (c["method"], c["path"]) == ("POST", "/api/sessions/new")
    assert c["body"] == {"profile": "client", "cwd": "C:\\Users\\alex\\Code", "prompt": "hello"}
    assert "new-123" in out


def test_ack(hub):
    out = call("hub_ack_alerts", {"alert_ids": [7, "#8"]})
    paths = [c["path"] for c in hub.calls[-2:]]
    assert paths == ["/api/alerts/7/ack", "/api/alerts/8/ack"]
    assert "Marked 2" in out
    out = call("hub_ack_alerts", {"ack_all": True})
    assert hub.calls[-1]["path"] == "/api/alerts/ack-all" and "All alerts" in out
    with pytest.raises(ToolError):
        call("hub_ack_alerts", {})


def test_404_is_friendly(hub):
    with pytest.raises(ToolError, match="no such session"):
        call("hub_transcript", {"profile": "team", "session_id": "missing"})


def test_hub_not_running(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"api_token": TOKEN, "port": free_port()}), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_HUB_CONFIG", str(cfg))
    monkeypatch.delenv("CLAUDE_HUB_URL", raising=False)
    monkeypatch.delenv("CLAUDE_HUB_TOKEN", raising=False)
    for name, args in [("hub_digest", {}), ("hub_sessions", {}), ("hub_alerts", {})]:
        with pytest.raises(ToolError, match="Claude Hub is not running"):
            call(name, args)


def test_not_set_up(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_HUB_CONFIG", str(tmp_path / "missing.json"))
    monkeypatch.delenv("CLAUDE_HUB_TOKEN", raising=False)
    with pytest.raises(ToolError, match="not set up"):
        call("hub_digest")


def test_bad_token(hub, monkeypatch):
    monkeypatch.setenv("CLAUDE_HUB_TOKEN", "wrong")
    with pytest.raises(ToolError, match="rejected"):
        call("hub_digest")


def test_error_reaches_client_as_is_error(tmp_path, monkeypatch):
    """Through a real MCP client session (in-process), a hub-down error is an is_error result."""
    from mcp import Client

    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"api_token": TOKEN, "port": free_port()}), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_HUB_CONFIG", str(cfg))
    monkeypatch.delenv("CLAUDE_HUB_URL", raising=False)

    async def go():
        async with Client(ms.mcp) as c:
            return await c.call_tool("hub_digest", {"since": "1h"})

    res = asyncio.run(go())
    assert res.is_error
    assert "not running" in res.content[0].text


def test_stdio_launch_from_any_folder(tmp_path, hub):
    """Launch exactly like the registration does (-m hub.mcp_server, PYTHONPATH, foreign cwd)."""
    from mcp import Client, StdioServerParameters

    params = StdioServerParameters(
        command=sys.executable, args=["-m", "hub.mcp_server"], cwd=str(tmp_path),
        env={"PYTHONPATH": str(ROOT), "CLAUDE_HUB_CONFIG": os.environ["CLAUDE_HUB_CONFIG"]})

    async def go():
        async with Client(params) as c:
            tools = await c.list_tools()
            res = await c.call_tool("hub_digest", {"since": "6h"})
            return tools, res

    tools, res = asyncio.run(go())
    assert {t.name for t in tools.tools} == set(ms.TOOL_NAMES)
    assert not res.is_error and "Digest since 6h" in res.content[0].text


# --------------------------------------------------------------------------- coordination board tools
# Against a REAL local hub (conftest.board_server: the real server + board code over the real-hub
# copy), not the FakeHub above. Holders are real session ids from that copy.

from conftest import real_holders  # noqa: E402
from hub import board as hboard  # noqa: E402

BOARD_TOOLS = {"hub_board", "hub_task_start", "hub_task_update", "hub_task_done", "hub_claim", "hub_renew",
               "hub_release"}


@pytest.fixture
def bhub(board_server, board_db, monkeypatch):
    monkeypatch.setenv("CLAUDE_HUB_CONFIG", str(board_server.config_path))
    monkeypatch.delenv("CLAUDE_HUB_URL", raising=False)
    monkeypatch.delenv("CLAUDE_HUB_TOKEN", raising=False)
    monkeypatch.setattr(ms, "_claude_ancestor", lambda: None)   # identity from the env in-process
    (pa, a, ta), (pb, b, tb) = real_holders(board_db, 2)
    dirs = {"personal": r"C:\Users\alex\.claude-personal", "team": r"C:\Users\alex\.claude-team",
            "client": r"C:\Users\alex\.claude-client", "default": ""}

    def as_session(which):
        prof, sid = (pa, a) if which == "a" else (pb, b)
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", dirs.get(prof, ""))
    import types as _t
    return _t.SimpleNamespace(server=board_server, conn=board_db.conn, a=a, b=b, pa=pa, pb=pb, ta=ta, as_session=as_session)


def test_board_tools_are_listed_with_guidance():
    by = {t.name: t for t in asyncio.run(ms.mcp.list_tools())}
    assert BOARD_TOOLS <= set(by)
    assert by["hub_board"].annotations.read_only_hint is True
    assert "FIRST" in by["hub_board"].description
    for name in ("hub_task_start", "hub_claim"):
        d = by[name].description
        assert "queued" in d.lower() and "chrome" in d and "heavy-job" in d and "name:value" in d
        assert "gui" not in d.lower() and "mouse" not in d.lower()       # desktop control is not part of the kit
    assert "renew" in by["hub_claim"].description.lower() and "release" in by["hub_claim"].description.lower()
    # another session's claim is only broken with force, when the user says so
    assert "`force`=true" in by["hub_release"].description and "user tells" in by["hub_release"].description
    assert "Coordination board" in ms.INSTRUCTIONS
    for d in [t.description for t in by.values()] + [ms.INSTRUCTIONS]:
        assert "explicitly" not in d.lower() and "only when asked" not in d.lower()


def test_board_tools_two_sessions_end_to_end(bhub, tmp_path):
    proj = str(tmp_path / "proj")
    bhub.as_session("a")
    out = call("hub_task_start", {"title": "Refactor ingest", "scope": [proj], "detail": "step 1"})
    assert "is active" in out and "proj" in out
    tid_a = hboard.list_tasks(bhub.conn)[0]["id"]
    bhub.as_session("b")
    out = call("hub_task_start", {"title": "Run the tests", "scope": proj + "\\tests"})
    assert "QUEUED" in out and bhub.a[:8] in out and "Refactor ingest" in out and "QUEUED behind that session" in out
    tid_b = [t for t in hboard.list_tasks(bhub.conn) if t["title"] == "Run the tests"][0]["id"]
    out = call("hub_claim", {"resources": [proj], "purpose": "sneak in"})
    assert out.startswith("REFUSED") and "Don't force it" in out
    out = call("hub_board", {})
    assert "Refactor ingest" in out and "QUEUED" in out and f"You are session {bhub.b[:8]}" in out
    out = call("hub_release", {"claim_ids": [hboard.active_claims(bhub.conn)[0]["id"]]})
    assert "Not released, held by another session" in out
    with pytest.raises(ToolError, match="belongs to"):
        call("hub_task_done", {"task_id": tid_a, "result": "x"})
    bhub.as_session("a")
    out = call("hub_task_done", {"task_id": tid_a, "result": "merged"})
    assert "is done" in out and "Released" in out
    bhub.as_session("b")
    out = call("hub_task_update", {"task_id": tid_b, "status": "active"})
    assert "is active" in out and "Holding" in out
    assert "Renewed" in call("hub_renew", {"ttl_minutes": 60})
    out = call("hub_claim", {"resources": "chrome", "purpose": "check a page"})
    assert "Claimed" in out and f"task #{tid_b}" in out
    out = call("hub_release", {})
    assert out.startswith("Released") and "chrome" in out.lower()
    assert hboard.active_claims(bhub.conn) == []


def test_identity_sources(bhub, tmp_path, monkeypatch):
    # 1) env (what Claude Code gives every MCP server it starts; verified with real claude -p sessions)
    bhub.as_session("a")
    ident = ms.caller_identity()
    assert (ident["session_id"], ident["source"]) == (bhub.a, "env")
    # 2) the launching claude.exe's live session file wins (it follows /clear); SYNTHETIC pid + file
    cfg_dir = tmp_path / "profile"
    (cfg_dir / "sessions").mkdir(parents=True)
    (cfg_dir / "sessions" / "424242.json").write_text(json.dumps({"pid": 424242, "sessionId": bhub.b}), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(ms, "_claude_ancestor", lambda: 424242)
    assert ms.caller_identity()["session_id"] == bhub.b and ms.caller_identity()["source"] == "session-file"
    # 3) neither: an explicit label, else a clear error
    monkeypatch.setattr(ms, "_claude_ancestor", lambda: None)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    with pytest.raises(ToolError, match="session_label"):
        call("hub_claim", {"resources": ["heavy-job"], "purpose": "x"})
    out = call("hub_claim", {"resources": ["heavy-job"], "purpose": "x", "session_label": "Desk Helper"})
    assert "Claimed" in out
    assert hboard.active_claims(bhub.conn)[0]["holder_session"] == "label:desk-helper"


def test_ancestor_walk_stops_at_a_shell():
    """Run under pytest (python under a shell), the walk must not adopt an outer Claude session."""
    ms._claude_pid.clear()
    try:
        assert ms._claude_ancestor() is None
    finally:
        ms._claude_pid.clear()


def test_stdio_server_takes_identity_from_its_environment(bhub, tmp_path):
    """Launched like the registration does, with the env Claude Code passes (session id, config dir)."""
    from mcp import Client, StdioServerParameters

    params = StdioServerParameters(
        command=sys.executable, args=["-m", "hub.mcp_server"], cwd=str(tmp_path),
        env={"PYTHONPATH": str(ROOT), "CLAUDE_HUB_CONFIG": str(bhub.server.config_path),
             "CLAUDE_CODE_SESSION_ID": bhub.b, "CLAUDE_CONFIG_DIR": r"C:\Users\alex\.claude-team",
             "SystemRoot": os.environ.get("SystemRoot", r"C:\Windows")})

    async def go():
        async with Client(params) as c:
            return await c.call_tool("hub_claim", {"resources": [str(tmp_path / "w")], "purpose": "stdio"})

    res = asyncio.run(go())
    assert not res.is_error, res.content[0].text
    c = hboard.active_claims(bhub.conn)[0]
    assert (c["holder_session"], c["holder_profile"], c["purpose"]) == (bhub.b, "team", "stdio")


# --------------------------------------------------------------------------- dispatcher tools
# Through the REAL hub routes (test_server_dispatch_stubs.dispatch_server: the real server over
# contract-shaped jobs/dispatch stubs that never run claude), like a session calling them.

from test_server_dispatch_stubs import BUSY_SID, STUB_BG, STUB_SID, dispatch_server  # noqa: E402,F401
from test_server_fakes import make_cfg  # noqa: E402

DISPATCH_TOOLS = {"hub_dispatch", "hub_jobs", "hub_job_cancel", "hub_resume", "hub_restart_bypass", "hub_pauses"}
LIVE = "11111111-aaaa-bbbb-cccc-000000000001"


@pytest.fixture
def dhub(dispatch_server, monkeypatch):
    monkeypatch.setenv("CLAUDE_HUB_CONFIG", str(dispatch_server.config_path))
    monkeypatch.delenv("CLAUDE_HUB_URL", raising=False)
    monkeypatch.delenv("CLAUDE_HUB_TOKEN", raising=False)
    monkeypatch.setattr(ms, "_claude_ancestor", lambda: None)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "aaaabbbb-0000-4000-8000-00000000cafe")
    return dispatch_server


def test_dispatch_tools_are_listed_and_encourage_use():
    by = {t.name: t for t in asyncio.run(ms.mcp.list_tools())}
    assert DISPATCH_TOOLS <= set(by) and DISPATCH_TOOLS <= set(ms.TOOL_NAMES)
    assert by["hub_jobs"].annotations.read_only_hint is True
    for name in DISPATCH_TOOLS | {"hub_start_session"}:
        d = by[name].description.lower()
        assert "only when" not in d and "explicitly" not in d, name
    for name in ("hub_dispatch", "hub_start_session"):
        d = by[name].description
        assert "freely" in d and "claude attach" in d
        # an import knows no config: no account is named and no permission mode is promised
        assert "auto or bypass" in d and "as hub_sessions prints it" in d
        assert "personal" not in d and "client" not in d and "desktop app" not in d
    assert "when" in by["hub_dispatch"].description and "daily 06:00" in by["hub_dispatch"].description
    assert "idle" in by["hub_restart_bypass"].description
    ins = ms.INSTRUCTIONS
    assert "dispatcher" in ins and "freely" in ins and "hub_dispatch" in ins and "the user" in ins
    assert "auto or bypass" in ins and "always" not in ins
    assert "only use them when" not in ins and "explicitly asks" not in ins


def test_dispatch_tool_now_and_later(dhub, tmp_path):
    out = call("hub_dispatch", {"profile": "team", "cwd": str(tmp_path), "prompt": "run the tests",
                                "title": "Tests", "priority": 1, "retries": 2, "model": "sonnet"})
    assert out.startswith("Job #1 (team): started") and STUB_SID in out and "hub_send" in out
    assert f"claude attach {STUB_BG}" in out and "hub_job_cancel(job_id=1)" in out
    assert dhub.jobs.created[-1] == dict(profile="team", cwd=str(tmp_path), prompt="run the tests", title="Tests",
                                         priority=1, when=None, recurrence=None, max_runtime_min=None, retries=2,
                                         model="sonnet", created_by="mcp:aaaabbbb-0000-4000-8000-00000000cafe")
    out = call("hub_dispatch", {"profile": "personal", "cwd": str(tmp_path), "prompt": "nightly",
                                "recurrence": "daily 06:00"})
    assert "Job #2 (personal): queued for" in out and "repeats daily 06:00" in out
    # default has dispatch=false in this hub's config: refused with the generic text
    with pytest.raises(ToolError, match=r"account 'default' is not set up for dispatch \(dispatch=false in config.json\)"):
        call("hub_dispatch", {"profile": "default", "cwd": str(tmp_path), "prompt": "x"})
    with pytest.raises(ToolError, match="unknown account 'nobody': use one of personal, team, client"):
        call("hub_dispatch", {"profile": "nobody", "cwd": str(tmp_path), "prompt": "x"})
    with pytest.raises(ToolError, match="can't read"):
        call("hub_dispatch", {"profile": "team", "cwd": str(tmp_path), "prompt": "x", "when": "bogus"})
    with pytest.raises(ToolError, match="prompt"):
        call("hub_dispatch", {"profile": "team", "cwd": str(tmp_path), "prompt": " "})


def test_jobs_and_cancel_tools(dhub, tmp_path):
    call("hub_dispatch", {"profile": "team", "cwd": str(tmp_path), "prompt": "a"})
    call("hub_dispatch", {"profile": "client", "cwd": str(tmp_path), "prompt": "b", "title": "Later one", "when": "in 2h"})
    out = call("hub_jobs", {})
    assert out.startswith("2 job(s): 1 queued, 1 running")
    lines = out.splitlines()
    assert lines[1].startswith('- #2 [client] QUEUED "Later one"') and "not before" in lines[1]
    assert lines[2].startswith("- #1 [team] RUNNING") and f"session {STUB_SID} (claude attach {STUB_BG})" in lines[2]
    assert "1 job(s)" in call("hub_jobs", {"status": "queued"})
    assert call("hub_jobs", {"status": "failed"}) == "No jobs with status failed."
    with pytest.raises(ToolError, match="status must be"):
        call("hub_jobs", {"status": "weird"})
    out = call("hub_job_cancel", {"job_id": 2})
    assert out.startswith("Job #2 cancelled.") and "CANCELLED" in out
    out = call("hub_job_cancel", {"job_id": 1, "stop_session": True})
    assert "session stopped" in out and dhub.jobs.cancels == [(2, False), (1, True)]
    with pytest.raises(ToolError, match="already cancelled"):
        call("hub_job_cancel", {"job_id": 2})
    with pytest.raises(ToolError, match="no job #9"):
        call("hub_job_cancel", {"job_id": 9})


def test_resume_restart_and_start_tools(dhub, tmp_path):
    team_alias = make_cfg().profile("team").alias      # the example "team" account has an alias
    assert team_alias
    out = call("hub_resume", {"profile": "team", "session_id": LIVE, "prompt": "carry on"})
    # the mode in the answers is the hub's configured one (this hub: auto), and the attach hint is
    # the account's alias command when config.json has one ...
    assert f"Resumed team session {STUB_SID} live in auto mode." in out and "new id" in out
    assert f"`{team_alias} attach {STUB_BG}`" in out
    prompt = dhub.dispatch.calls[-1][3]
    assert dhub.dispatch.calls[-1][:3] == ("resume", "team", LIVE)
    assert prompt.startswith("[Claude Hub] From another session, ") and prompt.endswith("\ncarry on")
    with pytest.raises(ToolError, match="already running"):
        call("hub_resume", {"profile": "team", "session_id": BUSY_SID})
    out = call("hub_restart_bypass", {"profile": "team", "session_id": LIVE})
    assert out.startswith(f"Restarted team session in auto mode: now live as {LIVE}.")
    assert f"`{team_alias} attach 11111111`" in out
    with pytest.raises(ToolError, match="idle"):
        call("hub_restart_bypass", {"profile": "team", "session_id": BUSY_SID})
    out = call("hub_start_session", {"profile": "client", "cwd": str(tmp_path), "prompt": "hello", "title": "Hi",
                                     "model": "haiku"})
    assert out.startswith(f"Started a live client session in {tmp_path} in auto mode: session {STUB_SID}.")
    # ... and a command that works as typed when it has none (client: its config folder, then attach)
    client_dir = str(make_cfg().profile("client").config_dir)
    assert f"`$env:CLAUDE_CONFIG_DIR = '{client_dir}'; claude attach {STUB_BG}`" in out
    assert dhub.dispatch.calls[-1][:6] == ("launch", "client", str(tmp_path), "hello", "Hi", "haiku")
    with pytest.raises(ToolError, match="account 'default' is not set up for dispatch"):
        call("hub_start_session", {"profile": "default", "cwd": str(tmp_path), "prompt": "hello"})
    with pytest.raises(ToolError, match="account 'default' is not set up for dispatch"):
        call("hub_resume", {"profile": "default", "session_id": LIVE})


def test_pauses_tool(dhub):
    assert call("hub_pauses", {}).startswith("No account is paused")
    dhub.jobs.add_pause("team", reason="usage limit reached until 3pm (synthetic)")
    out = call("hub_pauses", {})
    assert "1 paused account(s)" in out and "- team: until" in out and "usage limit" in out
    out = call("hub_pauses", {"unpause": "team"})
    assert out.startswith("Lifted the pause on team.") and "No account is paused" in out
    with pytest.raises(ToolError, match="one of personal, team, client"):
        call("hub_pauses", {"unpause": "default"})


def test_dispatch_tools_when_hub_is_down(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"api_token": TOKEN, "port": free_port()}), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_HUB_CONFIG", str(cfg))
    monkeypatch.delenv("CLAUDE_HUB_URL", raising=False)
    monkeypatch.delenv("CLAUDE_HUB_TOKEN", raising=False)
    for name, args in [("hub_jobs", {}), ("hub_pauses", {}), ("hub_job_cancel", {"job_id": 1}),
                       ("hub_dispatch", {"profile": "team", "cwd": "C:\\", "prompt": "x"}),
                       ("hub_resume", {"profile": "team", "session_id": LIVE})]:
        with pytest.raises(ToolError, match="Claude Hub is not running"):
            call(name, args)


# --------------------------------------------------------------------------- wording from config.json
# The profile ids, which of them the hub dispatches to and the permission mode are read from
# config.json when the server starts; nothing in the tool text is fixed in code.

def _descriptions(server):
    return {t.name: t.description for t in asyncio.run(server.list_tools())}


def test_setup_is_read_by_the_hubs_own_rules(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"api_token": TOKEN, "port": free_port(), "hook_secret": "h"}), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_HUB_CONFIG", str(cfg))
    # no profiles listed: the one standard profile "default", dispatchable; the mode defaults to auto
    assert ms.read_setup() == {"profiles": [{"id": "default", "dispatch": True}], "permission_mode": "auto"}
    assert ms.configured_ids() == ["default"]
    # profiles as the file lists them: order kept, dispatch flags read, unusable entries skipped
    listed = {"permission_mode": "bypassPermissions", "profiles": [
        {"id": "home", "config_dir": r"C:\Users\alex\.claude", "env_unset": True, "dispatch": False},
        {"id": "team", "config_dir": r"C:\Users\alex\.claude-team", "account": "alex@example.com"},
        {"id": "Bad Id!", "config_dir": "x"}, {"id": "team", "config_dir": "listed twice"}, "junk"]}
    assert ms.read_setup(listed) == {"profiles": [{"id": "home", "dispatch": False}, {"id": "team", "dispatch": True}],
                                     "permission_mode": "bypassPermissions"}
    # no file, or a file that is not JSON: not known, and the wording stays generic
    monkeypatch.setenv("CLAUDE_HUB_CONFIG", str(tmp_path / "missing.json"))
    assert ms.read_setup() is None and ms.configured_ids() is None
    (tmp_path / "broken.json").write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_HUB_CONFIG", str(tmp_path / "broken.json"))
    assert ms.read_setup() is None
    t = ms.Texts.from_config()
    assert t.known is False and t.ids == [] and t.mode is None
    assert ms.instructions(t) == ms.INSTRUCTIONS


def test_one_default_profile_in_the_tool_text():
    """A PC with one account: config.json lists no profiles, so the only profile is "default" and
    the hub dispatches to it. The tool text says exactly that."""
    t = ms.Texts.from_config({"api_token": "x"})
    assert (t.ids, t.dispatch_ids, t.off_ids, t.mode) == (["default"], ["default"], [], "auto")
    srv = ms.build_server(t)
    by, ins = _descriptions(srv), srv.instructions
    assert set(by) == set(ms.TOOL_NAMES)
    assert "under the user's Claude account (default)" in ins and "(profile: default)" in ins
    assert "auto permission mode" in ins and "bypass permission mode" not in ins
    assert "never starts" not in ins                   # no account the hub avoids, so none is mentioned
    for name in ("hub_start_session", "hub_dispatch", "hub_resume", "hub_restart_bypass"):
        assert "`profile`: default" in by[name] and "auto permission mode" in by[name], name
    assert "(default)" in by["hub_pauses"] and "`profile` (default)" in by["hub_sessions"]
    assert "can still stop on a permission prompt" in by["hub_start_session"]
    for text in list(by.values()) + [ins]:
        for word in ("personal", "client", "desktop app"):
            assert word not in text, word


def test_several_profiles_and_bypass_in_the_tool_text():
    t = ms.Texts([{"id": "home", "dispatch": False}, {"id": "personal", "dispatch": True},
                  {"id": "team", "dispatch": True}], "bypassPermissions")
    srv = ms.build_server(t)
    by, ins = _descriptions(srv), srv.instructions
    assert "under the user's Claude accounts (personal, team)" in ins and "(profiles: home, personal, team)" in ins
    assert "bypass permission mode" in ins and "auto permission mode" not in ins
    # the profile with dispatch=false is watched, never dispatched to, and the text says why
    assert ("The hub watches home too but never starts or resumes sessions there (dispatch is off for it in "
            "its config.json).") in ins
    want = "`profile`: personal or team (not home: dispatch is off there in the hub's config.json)"
    for name in ("hub_start_session", "hub_dispatch", "hub_restart_bypass"):
        assert want in by[name], name
    assert "works without stopping for permission prompts" in by["hub_start_session"]
    assert "`profile` (home, personal or team)" in by["hub_sessions"]       # reading takes any profile
    assert "Requests from the user" in ins                                   # nobody is named


def test_no_dispatchable_account_in_the_tool_text():
    t = ms.Texts([{"id": "default", "dispatch": False}], "auto")
    srv = ms.build_server(t)
    by, ins = _descriptions(srv), srv.instructions
    assert "none has dispatch enabled in the hub's config.json yet" in ins
    assert "none yet: no account has dispatch enabled in the hub's config.json" in by["hub_dispatch"]


def test_stdio_server_words_its_tools_from_config_json(tmp_path):
    """Started the way Claude Code starts it, the server reads config.json once. A config that lists
    no profiles gives the lone "default" profile in the tool text and the instructions, and a call
    for that profile goes through to the hub. A second server, on a config with two profiles and
    bypass, words itself from that one."""
    from mcp import Client, StdioServerParameters

    fake = FakeHub()
    one = tmp_path / "one"
    two = tmp_path / "two"
    for d in (one, two):
        d.mkdir()
    base = {"api_token": TOKEN, "port": fake.port, "hook_secret": "h"}
    (one / "config.json").write_text(json.dumps(base), encoding="utf-8")
    (two / "config.json").write_text(json.dumps({**base, "permission_mode": "bypassPermissions", "profiles": [
        {"id": "home", "config_dir": r"C:\Users\alex\.claude", "env_unset": True, "dispatch": False},
        {"id": "team", "config_dir": r"C:\Users\alex\.claude-team", "alias": "hubteam"}]}), encoding="utf-8")

    async def go(folder, profile):
        params = StdioServerParameters(command=sys.executable, args=["-m", "hub.mcp_server"], cwd=str(tmp_path),
                                       env={"PYTHONPATH": str(ROOT), "CLAUDE_HUB_CONFIG": str(folder / "config.json")})
        async with Client(params) as c:
            tools = await c.list_tools()
            res = await c.call_tool("hub_start_session", {"profile": profile, "cwd": "C:\\Users\\alex\\Code",
                                                          "prompt": "hello"})
            return {t.name: t.description for t in tools.tools}, c.instructions, res

    try:
        by, ins, res = asyncio.run(go(one, "default"))
        assert set(by) == set(ms.TOOL_NAMES)
        assert "`profile`: default" in by["hub_start_session"] and "auto permission mode" in by["hub_start_session"]
        assert "under the user's Claude account (default)" in ins and "(profile: default)" in ins
        assert not res.is_error and "new-123" in res.content[0].text
        assert fake.calls[-1]["path"] == "/api/sessions/new" and fake.calls[-1]["body"]["profile"] == "default"
        by, ins, res = asyncio.run(go(two, "team"))
        assert "`profile`: team (not home: dispatch is off there in the hub's config.json)" in by["hub_dispatch"]
        assert "bypass permission mode" in ins and "(profiles: home, team)" in ins
        assert not res.is_error and fake.calls[-1]["body"]["profile"] == "team"
    finally:
        fake.close()


def test_engine_tool_is_gone():
    names = {t.name for t in asyncio.run(ms.mcp.list_tools())}
    assert "hub_engine" not in names and "hub_engine" not in ms.TOOL_NAMES and not hasattr(ms, "hub_engine")
    assert len(names) == len(ms.TOOL_NAMES) == 23
    for name, d in _descriptions(ms.mcp).items():
        assert "engine" not in d.lower(), name
    assert "engine" not in ms.INSTRUCTIONS.lower()
    with pytest.raises(Exception):
        call("hub_engine", {})


def test_not_running_message_names_this_checkout_and_data_dir(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"api_token": TOKEN, "port": free_port()}), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_HUB_CONFIG", str(cfg))
    monkeypatch.setenv("CLAUDE_HUB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("CLAUDE_HUB_URL", raising=False)
    monkeypatch.delenv("CLAUDE_HUB_TOKEN", raising=False)
    with pytest.raises(ToolError) as e:
        call("hub_digest")
    msg = str(e.value)
    assert str(ROOT / "ops" / "start-hub.ps1") in msg          # the start script of this checkout
    assert str(tmp_path / "data" / "logs") in msg              # the logs of this hub's data dir
