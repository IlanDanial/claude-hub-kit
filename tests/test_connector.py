"""Tests for the claude.ai connector (hub/connector).

Everything runs against REAL local connector instances (uvicorn on a free port, the real OAuth,
store, IP filter and MCP code) with a TEST hub config and passcode in a temp dir: the user's
passcode, connector.db and logs are never touched.

The hub side:
* the routes the connector's dispatching tools use (GET /api/profiles, GET and POST /api/dispatch,
  GET /api/jobs, POST /api/jobs/{id}/cancel, .../resume, .../restart-bypass, GET /api/pauses) and
  POST /api/alerts are served here by a SYNTHETIC stub hub with hub/server.py's request and answer
  shapes. Its accounts are example profiles (default has dispatch off); nothing is started anywhere;
* the read tools run against a real hub server over the runner's own sessions, opt-in
  (tests/test_connector_live.py, CLAUDE_HUB_LIVE=1).

Requests "from Anthropic" and "from the user's browser" are simulated the way Tailscale Funnel
delivers them: from 127.0.0.1 (tailscaled) with X-Forwarded-For set to the public client IP.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
import socket
import threading
import time
import types
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from hub import config as hubconfig
from hub.connector import config as ccfg
from hub.connector import netfilter
from hub.connector.app import create_app
from hub.connector.tools import TOOL_NAMES

# Built at run time so that nothing in the repository is shaped like a real key.
FAKE_KEY = "sk-" + "ant-" + "api03-" + "x" * 24

PASSCODE = "connector-test-passcode-7f3a"      # TEST passcode, only ever in a temp config
ANTHROPIC_IP = "160.79.104.20"                  # inside 160.79.104.0/21
ANTHROPIC_IP2 = "153.61.210.5"                  # inside 153.61.208.0/20
BROWSER_IP = "203.0.113.7"                      # the user's phone (TEST-NET-3)
CALLBACK = "https://claude.ai/api/mcp/auth_callback"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    """uvicorn in a daemon thread, like tests/conftest.py's board_server."""

    def __init__(self, app, port: int):
        self.port = port
        self.srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                                 lifespan="on", proxy_headers=False))
        self.t = threading.Thread(target=self.srv.run, daemon=True)
        self.t.start()
        deadline = time.time() + 20
        while not self.srv.started and time.time() < deadline:
            time.sleep(0.02)
        if not self.srv.started:
            raise RuntimeError("server did not start")

    def stop(self):
        self.srv.should_exit = True
        self.t.join(10)


# --------------------------------------------------------------------------- SYNTHETIC stub hub

TEAM_ALIAS = "hubteam"      # the alias the stub hub's `team` profile has in its config


def stub_profiles() -> list:
    """What GET /api/profiles of a hub with four example profiles answers (default: dispatch off)."""
    return [{"id": pid, "account": "%s@example.com" % pid, "label": pid, "alias": alias, "dispatch": dispatch,
             "chrome": False, "remote_control": False, "logged_in": True,
             "config_dir": "C:\\Users\\alex\\.claude" + ("" if pid == "default" else "-" + pid)}
            for pid, dispatch, alias in (("default", False, None), ("personal", True, None),
                                         ("team", True, TEAM_ALIAS), ("client", True, None))]


def make_stub_hub(token: str):
    """SYNTHETIC: the routes the connector uses, with hub/server.py's shapes; every call is recorded.
    `st.profiles` and `st.mode` are the stub's config: tests change them to play another hub."""
    st = types.SimpleNamespace(calls=[], jobs=[], alerts=[], alerts_enabled=True, profiles=stub_profiles(),
                               mode="auto", profiles_route=True)

    def authed(request: Request) -> bool:
        return request.headers.get("authorization") == f"Bearer {token}"

    def usable() -> list:
        return [p["id"] for p in st.profiles if p["dispatch"]]

    async def profiles(request: Request):
        if not st.profiles_route:
            return JSONResponse({"detail": "Not Found"}, 404)
        if not authed(request):
            return JSONResponse({"error": "unauthorized"}, 401)
        st.calls.append(("profiles",))
        return JSONResponse(st.profiles)

    async def dispatch_info(request: Request):
        if not authed(request):
            return JSONResponse({"error": "unauthorized"}, 401)
        return JSONResponse({"available": True, "enabled": True, "permission_mode": st.mode,
                             "profiles": [p for p in st.profiles if p["dispatch"]], "pauses": []})

    async def dispatch(request: Request):
        if not authed(request):
            return JSONResponse({"error": "unauthorized"}, 401)
        body = await request.json()
        st.calls.append(("dispatch", body))
        if body.get("profile") not in [p["id"] for p in st.profiles]:
            return JSONResponse({"error": "unknown account '%s': use one of %s" % (body.get("profile"),
                                                                                   ", ".join(usable()))}, 400)
        if body.get("profile") not in usable():
            return JSONResponse({"error": "account '%s' is not set up for dispatch (dispatch=false in config.json)"
                                          % body.get("profile")}, 409)
        job = {"id": len(st.jobs) + 1, "profile": body["profile"], "cwd": body["cwd"], "prompt": body["prompt"],
               "title": body.get("title"), "priority": body.get("priority", 0), "recurrence": body.get("recurrence"),
               "status": "running" if not body.get("when") else "queued",
               "session_id": "0d0c0a11-1111-4222-8333-%012d" % (len(st.jobs) + 1), "bg_id": "bg%06d" % len(st.jobs),
               "created_by": body.get("created_by")}
        st.jobs.append(job)
        word = "bypass" if st.mode == "bypassPermissions" else "auto"
        return JSONResponse({"ok": True, "job": job, "started": job["status"] == "running", "runner": "runner",
                             "permission_mode": st.mode,
                             "detail": "started: session %s on %s in %s mode" % (job["session_id"], job["profile"], word)
                             if job["status"] == "running" else "queued for " + str(body.get("when"))})

    async def jobs(request: Request):
        if not authed(request):
            return JSONResponse({"error": "unauthorized"}, 401)
        st.calls.append(("jobs", dict(request.query_params)))
        return JSONResponse(list(reversed(st.jobs)))

    async def cancel(request: Request):
        if not authed(request):
            return JSONResponse({"error": "unauthorized"}, 401)
        jid = int(request.path_params["jid"])
        st.calls.append(("cancel", jid, await request.json()))
        for j in st.jobs:
            if j["id"] == jid:
                j["status"] = "cancelled"
                return JSONResponse({"ok": True, "job": j})
        return JSONResponse({"error": f"no job #{jid}"}, 404)

    async def pauses(request: Request):
        if not authed(request):
            return JSONResponse({"error": "unauthorized"}, 401)
        return JSONResponse([{"profile": "team", "until_ts": "2026-12-12T03:00:00", "reason": "usage limit"}])

    async def resume(request: Request):
        if not authed(request):
            return JSONResponse({"error": "unauthorized"}, 401)
        p, sid = request.path_params["p"], request.path_params["sid"]
        st.calls.append(("resume", p, sid, await request.json()))
        prof = next((x for x in st.profiles if x["id"] == p), {})
        alias, cfg_dir = prof.get("alias"), prof.get("config_dir") or ""
        plain = "claude attach ab12cd34"
        # as hub/server.py attach_hint: the alias form, else the plain command for the standard
        # config dir, else a PowerShell line that sets CLAUDE_CONFIG_DIR first
        full = ("%s attach ab12cd34" % alias if alias else
                plain if cfg_dir.endswith("\\.claude") else
                "$env:CLAUDE_CONFIG_DIR = '%s'; %s" % (cfg_dir, plain))
        return JSONResponse({"ok": True, "session_id": sid, "same_id": True, "bg_id": "ab12cd34",
                             "permission_mode": st.mode,
                             "attach": {"id": "ab12cd34", "command": plain,
                                        "alias_command": "%s attach ab12cd34" % alias if alias else None,
                                        "full_command": full}})

    async def restart(request: Request):
        if not authed(request):
            return JSONResponse({"error": "unauthorized"}, 401)
        p, sid = request.path_params["p"], request.path_params["sid"]
        st.calls.append(("restart", p, sid))
        return JSONResponse({"ok": True, "session_id": sid + "-new", "bg_id": "ef56ab78",
                             "permission_mode": st.mode})

    async def alerts(request: Request):
        if not st.alerts_enabled:
            return JSONResponse({"detail": "Method Not Allowed"}, 405)
        if not authed(request):
            return JSONResponse({"error": "unauthorized"}, 401)
        st.alerts.append(await request.json())
        return JSONResponse({"ok": True, "id": len(st.alerts)})

    async def capacity(request: Request):
        return JSONResponse({"level": "ok", "advice": "Room for about 9 more sessions.",
                             "recommended_additional_sessions": 9, "running_sessions": 4, "per_session_mb": 210,
                             "available_gb": 6.0, "total_gb": 32.0, "reserve_gb": 3.2})

    app = Starlette(routes=[
        Route("/api/profiles", profiles, methods=["GET"]),
        Route("/api/dispatch", dispatch_info, methods=["GET"]),
        Route("/api/dispatch", dispatch, methods=["POST"]),
        Route("/api/jobs", jobs, methods=["GET"]),
        Route("/api/jobs/{jid}/cancel", cancel, methods=["POST"]),
        Route("/api/pauses", pauses, methods=["GET"]),
        Route("/api/sessions/{p}/{sid}/resume", resume, methods=["POST"]),
        Route("/api/sessions/{p}/{sid}/restart-bypass", restart, methods=["POST"]),
        Route("/api/alerts", alerts, methods=["POST"]),
        Route("/api/capacity", capacity, methods=["GET"]),
    ])
    return app, st


# --------------------------------------------------------------------------- fixtures

@pytest.fixture(scope="module")
def test_hub_dir(tmp_path_factory):
    """A TEST hub data dir: config.json with a random api_token and the TEST passcode's hash."""
    d = tmp_path_factory.mktemp("conn-hubcfg")
    hubconfig.set_passcode(PASSCODE, data_dir_path=d)
    raw = json.loads((d / "config.json").read_text(encoding="utf-8"))
    assert raw["passcode_hash"].startswith("scrypt$")
    return d


@pytest.fixture(scope="module")
def stub(test_hub_dir):
    token = json.loads((test_hub_dir / "config.json").read_text(encoding="utf-8"))["api_token"]
    app, st = make_stub_hub(token)
    port = free_port()
    srv = Server(app, port)
    st.url = f"http://127.0.0.1:{port}"
    yield st
    srv.stop()


class Conn:
    def __init__(self, base: str, cfg, connector, server: Server):
        self.base, self.cfg, self.c, self.server = base, cfg, connector, server
        self.http = httpx.Client(base_url=base, timeout=30, trust_env=False, follow_redirects=False)

    def stop(self):
        self.http.close()
        self.server.stop()
        self.c.store.close()


@pytest.fixture
def start(tmp_path, test_hub_dir, stub):
    """start(**overrides) -> a running connector on a free port over the stub hub."""
    made = []

    def go(hub_url: str | None = "stub", hub_config_path: str | None = None, **over) -> Conn:
        port = free_port()
        d = tmp_path / f"conn-{port}"
        d.mkdir()
        raw = {"port": port, "public_url": f"http://127.0.0.1:{port}",
               "hub_url": stub.url if hub_url == "stub" else hub_url,
               "hub_config_path": hub_config_path or str(test_hub_dir / "config.json"),
               "passcode_config_path": str(test_hub_dir / "config.json"),
               "db_path": str(d / "connector.db"), "audit_log": str(d / "logs" / "connector.jsonl")}
        for k, v in over.items():
            if isinstance(v, dict):
                raw.setdefault(k, {}).update(v)
            else:
                raw[k] = v
        (d / "connector.json").write_text(json.dumps(raw), encoding="utf-8")
        cfg = ccfg.load(d / "connector.json")
        app, connector = create_app(cfg)
        srv = Server(app, port)
        conn = Conn(f"http://127.0.0.1:{port}", cfg, connector, srv)
        made.append(conn)
        return conn

    yield go
    for c in made:
        c.stop()


# --------------------------------------------------------------------------- OAuth helpers

def xff(ip: str) -> dict:
    return {"X-Forwarded-For": ip, "Tailscale-Funnel-Request": "?1"}


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def register(conn: Conn, ip: str = ANTHROPIC_IP, redirect: str = CALLBACK, method: str = "none") -> httpx.Response:
    return conn.http.post("/register", headers=xff(ip), json={
        "redirect_uris": [redirect], "token_endpoint_auth_method": method, "grant_types":
        ["authorization_code", "refresh_token"], "response_types": ["code"], "client_name": "Claude"})


def start_authorize(conn: Conn, client_id: str, challenge: str, state: str, ip: str = BROWSER_IP) -> str:
    q = {"response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK, "code_challenge": challenge,
         "code_challenge_method": "S256", "state": state, "scope": "hub offline_access",
         "resource": conn.cfg.resource_url}
    r = conn.http.get("/authorize?" + urlencode(q), headers=xff(ip))
    assert r.status_code == 302, r.text
    loc = r.headers["location"]
    assert loc.startswith("/authorize/passcode?req=")
    return parse_qs(urlsplit(loc).query)["req"][0]


def submit(conn: Conn, req: str, pw: str, ip: str = BROWSER_IP) -> httpx.Response:
    return conn.http.post("/authorize/passcode", headers=xff(ip), data={"req": req, "passcode": pw})


def exchange(conn: Conn, client_id: str, code: str, verifier: str, ip: str = ANTHROPIC_IP) -> httpx.Response:
    return conn.http.post("/token", headers=xff(ip), data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": CALLBACK, "client_id": client_id,
        "code_verifier": verifier, "resource": conn.cfg.resource_url})


def refresh(conn: Conn, client_id: str, rt: str, ip: str = ANTHROPIC_IP2) -> httpx.Response:
    return conn.http.post("/token", headers=xff(ip), data={
        "grant_type": "refresh_token", "refresh_token": rt, "client_id": client_id,
        "resource": conn.cfg.resource_url})


def login(conn: Conn) -> dict:
    r = register(conn)
    assert r.status_code == 201, r.text
    client_id = r.json()["client_id"]
    verifier, challenge = pkce()
    state = secrets.token_urlsafe(16)
    req = start_authorize(conn, client_id, challenge, state)
    r = submit(conn, req, PASSCODE)
    assert r.status_code == 302, r.text
    q = parse_qs(urlsplit(r.headers["location"]).query)
    assert r.headers["location"].startswith(CALLBACK + "?")
    assert q["state"] == [state]
    r = exchange(conn, client_id, q["code"][0], verifier)
    assert r.status_code == 200, r.text
    tok = r.json()
    grants = conn.c.store.list_grants()
    return {"client_id": client_id, "access": tok["access_token"], "refresh": tok["refresh_token"],
            "token": tok, "grant": grants[0]["id"], "code": q["code"][0], "verifier": verifier}


async def _mcp(conn: Conn, token: str | None, fn, ip: str = ANTHROPIC_IP):
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client

    headers = {**xff(ip)}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    async with create_mcp_http_client(headers=headers) as http:
        async with Client(streamable_http_client(conn.base + "/mcp", http_client=http)) as c:
            return await fn(c)


def call(conn: Conn, token: str, tool: str, args: dict | None = None, ip: str = ANTHROPIC_IP):
    async def fn(c):
        return await c.call_tool(tool, args or {})
    res = asyncio.run(_mcp(conn, token, fn, ip))
    return res, "\n".join(getattr(x, "text", "") for x in res.content)


def audit_lines(conn: Conn) -> list[dict]:
    p = Path(conn.cfg.audit_log)
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


# --------------------------------------------------------------------------- discovery

def test_discovery_metadata_and_401_challenge(start):
    conn = start()
    r = conn.http.post("/mcp", headers={**xff(ANTHROPIC_IP), "Content-Type": "application/json",
                                        "Accept": "application/json, text/event-stream"},
                       json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401
    www = r.headers["www-authenticate"]
    assert www.startswith("Bearer ")
    assert f'resource_metadata="{conn.base}/.well-known/oauth-protected-resource/mcp"' in www
    assert 'scope="hub"' in www

    for path in ("/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"):
        prm = conn.http.get(path, headers=xff(ANTHROPIC_IP)).json()
        assert prm["resource"] == conn.base + "/mcp"           # equals the URL the user enters
        assert prm["authorization_servers"] == [conn.base]
        assert prm["scopes_supported"] == ["hub"]
    asm = conn.http.get("/.well-known/oauth-authorization-server", headers=xff(ANTHROPIC_IP2)).json()
    assert asm["issuer"] == conn.base
    assert asm["authorization_endpoint"] == conn.base + "/authorize"
    assert asm["token_endpoint"] == conn.base + "/token"
    assert asm["registration_endpoint"] == conn.base + "/register"
    assert asm["code_challenge_methods_supported"] == ["S256"]
    assert "none" in asm["token_endpoint_auth_methods_supported"]   # DCR public clients (Claude)
    assert set(asm["grant_types_supported"]) == {"authorization_code", "refresh_token"}
    assert "client_id_metadata_document_supported" not in asm       # DCR, not CIMD


def test_public_url_comes_from_the_connectors_own_config(tmp_path, capsys):
    """No host name is built in: without public_url there is no public address, and no serving."""
    cfg = ccfg.from_dict({}, data_dir=Path("C:/nowhere"))
    assert cfg.public_url == "" and cfg.dispatch_profiles is None
    with pytest.raises(ccfg.ConnectorConfigError, match="public_url is not set"):
        cfg.require_public_url()
    with pytest.raises(ccfg.ConnectorConfigError):
        create_app(ccfg.from_dict({}, data_dir=tmp_path))
    assert cfg.allowed_hosts() == {"127.0.0.1:8790", "localhost:8790", "[::1]:8790"}    # loopback only
    # a URL from the file is canonical: lower case, no default port, no trailing slash
    given = ccfg.from_dict({"public_url": "HTTPS://My-PC.Example-Tailnet.ts.net:443/"})
    assert given.public_url == "https://my-pc.example-tailnet.ts.net" == given.require_public_url()
    assert given.resource_url == "https://my-pc.example-tailnet.ts.net/mcp"
    assert {"my-pc.example-tailnet.ts.net", "my-pc.example-tailnet.ts.net:443"} <= given.allowed_hosts()
    assert ccfg.from_dict({"public_url": "https://x.ts.net:8443"}).resource_url == "https://x.ts.net:8443/mcp"
    assert cfg.allowed_ip_ranges == ["160.79.104.0/21", "153.61.208.0/20"]
    assert cfg.redirect_uris == [CALLBACK]
    # first start: the file is created with what Tailscale says this PC is called ...
    p = tmp_path / "a" / "connector.json"
    made = ccfg.load(p, create=True, detect=lambda: "https://my-pc.example-tailnet.ts.net")
    assert made.public_url == "https://my-pc.example-tailnet.ts.net"
    saved = json.loads(p.read_text(encoding="utf-8"))
    assert saved["public_url"] == "https://my-pc.example-tailnet.ts.net" and saved["dispatch_profiles"] is None
    assert ccfg.load(p, create=True, detect=lambda: "https://other.example").public_url == made.public_url   # never overwritten
    # ... or empty when it can't be asked, and then `serve` refuses with the reason instead of starting
    q = tmp_path / "b" / "connector.json"
    assert ccfg.load(q, create=True, detect=lambda: "").public_url == ""
    from hub.connector.__main__ import main
    assert main(["--config", str(q), "serve"]) == 2
    assert "public_url is not set" in capsys.readouterr().err
    assert main(["--config", str(q), "config"]) == 0          # the other commands still work
    assert '"public_url": ""' in capsys.readouterr().out


def test_detect_public_url_asks_tailscale(monkeypatch):
    calls = []

    def fake_run(argv, **kw):
        calls.append(argv)
        return types.SimpleNamespace(stdout=fake_run.out, returncode=0)
    monkeypatch.setattr(ccfg, "tailscale_exe", lambda: "tailscale.exe")
    monkeypatch.setattr("subprocess.run", fake_run)
    fake_run.out = json.dumps({"Self": {"DNSName": "My-PC.Example-Tailnet.ts.net.", "HostName": "my-pc"}}).encode()
    assert ccfg.detect_public_url() == "https://my-pc.example-tailnet.ts.net"
    assert calls == [["tailscale.exe", "status", "--json"]]
    for out in (b"", b"not json", json.dumps({"Self": {}}).encode(), json.dumps({"Self": {"DNSName": "nodots"}}).encode(),
                json.dumps({"Self": {"DNSName": "bad host/x.ts.net"}}).encode()):
        fake_run.out = out
        assert ccfg.detect_public_url() == ""
    monkeypatch.setattr(ccfg, "tailscale_exe", lambda: None)          # Tailscale is not installed
    assert ccfg.detect_public_url() == ""


# --------------------------------------------------------------------------- the full flow with the SDK client

def test_full_oauth_flow_with_mcp_sdk_client(start, stub):
    """Discovery from the 401, DCR, PKCE, the passcode form (as the browser), the token exchange
    and MCP tool calls over Streamable HTTP: all driven by the mcp package's own OAuth client."""
    from mcp import Client
    from mcp.client.auth import OAuthClientProvider
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client
    from mcp.shared.auth import AuthorizationCodeResult, OAuthClientMetadata

    conn = start()
    stub.calls.clear()
    seen: dict = {}

    class Mem:
        def __init__(self):
            self.tokens = self.info = None

        async def get_tokens(self):
            return self.tokens

        async def set_tokens(self, t):
            self.tokens = t

        async def get_client_info(self):
            return self.info

        async def set_client_info(self, i):
            self.info = i

    async def redirect_handler(url: str):
        # The user's browser: open /authorize, follow to the passcode form, submit the passcode.
        async with httpx.AsyncClient(timeout=30, trust_env=False, follow_redirects=False) as b:
            r = await b.get(url, headers=xff(BROWSER_IP))
            assert r.status_code == 302
            form_url = conn.base + r.headers["location"]
            r = await b.get(form_url, headers=xff(BROWSER_IP))
            assert r.status_code == 200 and "Hub passcode" in r.text and "claude.ai" in r.text
            assert "form-action 'self' https://claude.ai" in r.headers["content-security-policy"]
            req = parse_qs(urlsplit(form_url).query)["req"][0]
            r = await b.post(conn.base + "/authorize/passcode", headers=xff(BROWSER_IP),
                             data={"req": req, "passcode": PASSCODE})
            assert r.status_code == 302
            seen["callback"] = r.headers["location"]

    async def callback_handler():
        q = parse_qs(urlsplit(seen["callback"]).query)
        return AuthorizationCodeResult(code=q["code"][0], state=q["state"][0])

    storage = Mem()
    auth = OAuthClientProvider(
        server_url=conn.base + "/mcp",
        client_metadata=OAuthClientMetadata(redirect_uris=[CALLBACK], client_name="Claude", grant_types=[
            "authorization_code", "refresh_token"], response_types=["code"], token_endpoint_auth_method="none"),
        storage=storage, redirect_handler=redirect_handler, callback_handler=callback_handler)

    async def go():
        async with create_mcp_http_client(headers=xff(ANTHROPIC_IP), auth=auth) as http:
            async with Client(streamable_http_client(conn.base + "/mcp", http_client=http)) as c:
                tools = await c.list_tools()
                res = await c.call_tool("hub_dispatch", {"account": "client", "cwd": r"C:\Users\alex\Code\x",
                                                         "prompt": "run the tests", "title": "tests"})
                jobs = await c.call_tool("hub_jobs", {})
                return tools, res, jobs

    tools, res, jobs = asyncio.run(go())
    assert {t.name for t in tools.tools} == set(TOOL_NAMES)
    assert not res.is_error, res.content[0].text
    assert "Job #" in res.content[0].text and "client" in res.content[0].text
    assert not jobs.is_error and "RUNNING" in jobs.content[0].text and "paused" in jobs.content[0].text
    kind, body = stub.calls[0]
    assert kind == "dispatch" and body["profile"] == "client" and body["prompt"] == "run the tests"
    grant = conn.c.store.list_grants()[0]
    assert body["created_by"] == f"duet-connector:{grant['id']}"
    assert storage.tokens.refresh_token and storage.info.client_id
    ev = [e["event"] for e in audit_lines(conn)]
    for want in ("client_registered", "authorize_started", "grant_created", "token_issued", "tool_call"):
        assert want in ev
    calls = [e for e in audit_lines(conn) if e["event"] == "tool_call"]
    assert calls[0]["grant"] == grant["id"] and calls[0]["ip"] == ANTHROPIC_IP and calls[0]["ok"]
    # A hub alert for the new grant (the stub has POST /api/alerts; the real hub doesn't yet).
    deadline = time.time() + 5
    while not any(a["kind"] == "connector_grant" for a in stub.alerts) and time.time() < deadline:
        time.sleep(0.05)
    a = next(a for a in stub.alerts if a["kind"] == "connector_grant")
    assert grant["id"] in a["detail"] and BROWSER_IP in a["detail"] and a["needs_user"] is True


# --------------------------------------------------------------------------- passcode, lockout

def test_register_only_accepts_claude_callback(start):
    conn = start()
    r = register(conn, redirect="https://evil.example/cb")
    assert r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri"
    r = register(conn, redirect="http://localhost:3118/callback")
    assert r.status_code == 400
    assert register(conn).status_code == 201


def test_wrong_passcode_then_ip_lockout_then_unlock(start, stub):
    conn = start(lockout={"per_ip_failures": 3, "global_failures": 50})
    stub.alerts.clear()
    cid = register(conn).json()["client_id"]
    _, challenge = pkce()
    req = start_authorize(conn, cid, challenge, "s1")
    form = conn.http.get(f"/authorize/passcode?req={req}", headers=xff(BROWSER_IP))
    assert form.status_code == 200 and "Only continue if" in form.text
    r = submit(conn, req, "wrong-1")
    assert r.status_code == 401 and "2 attempts left" in r.text
    assert submit(conn, req, "wrong-2").status_code == 401
    r = submit(conn, req, "wrong-3")
    assert r.status_code == 429 and "locked" in r.text
    # Locked: even the right passcode is refused, and nothing is issued.
    r = submit(conn, req, PASSCODE)
    assert r.status_code == 429
    assert conn.c.store.list_grants() == []
    # Another address is not locked by this one.
    assert submit(conn, req, "wrong-other", ip="198.51.100.9").status_code == 401
    ev = audit_lines(conn)
    assert sum(e["event"] == "passcode_failed" for e in ev) == 4
    assert any(e["event"] == "lockout" and e["scope"] == "ip" for e in ev)
    assert not any(PASSCODE in json.dumps(e) or "wrong-1" in json.dumps(e) for e in ev)   # never logged
    deadline = time.time() + 5
    while not any(a["kind"] == "connector_lockout" for a in stub.alerts) and time.time() < deadline:
        time.sleep(0.05)
    assert any(a["kind"] == "connector_lockout" for a in stub.alerts)
    # The CLI clears it; the pending sign-in still works.
    from hub.connector.__main__ import main
    assert main(["--config", str(conn.cfg.path), "unlock"]) == 0
    r = submit(conn, req, PASSCODE)
    assert r.status_code == 302 and r.headers["location"].startswith(CALLBACK)


def test_global_lockout_across_addresses(start):
    conn = start(lockout={"per_ip_failures": 100, "global_failures": 4})
    cid = register(conn).json()["client_id"]
    _, challenge = pkce()
    req = start_authorize(conn, cid, challenge, "s")
    for i in range(3):
        assert submit(conn, req, f"bad{i}", ip=f"198.51.100.{i + 1}").status_code == 401
    assert submit(conn, req, "bad4", ip="198.51.100.77").status_code == 429
    # Global: a fresh address with the right passcode is refused too.
    assert submit(conn, req, PASSCODE, ip="192.0.2.200").status_code == 429
    assert conn.c.store.lock_until("global")


def test_expired_or_reused_pending_and_form_rate_limit(start):
    conn = start(rate_limits={"authorize_per_minute_per_ip": 6})
    r = conn.http.get("/authorize/passcode?req=nonsense", headers=xff(BROWSER_IP))
    assert r.status_code == 400 and "expired" in r.text
    cid = register(conn).json()["client_id"]
    _, challenge = pkce()
    req = start_authorize(conn, cid, challenge, "s")                  # 1 browser request
    assert submit(conn, req, PASSCODE).status_code == 302            # 2
    assert submit(conn, req, PASSCODE).status_code == 400            # 3: single use
    for _ in range(3):                                                # 4..6
        conn.http.get("/authorize/passcode?req=x", headers=xff(BROWSER_IP))
    r = conn.http.get("/authorize/passcode?req=x", headers=xff(BROWSER_IP))
    assert r.status_code == 429


# --------------------------------------------------------------------------- tokens

def test_token_pkce_code_reuse_refresh_and_revoke(start):
    conn = start(tokens={"refresh_reuse_grace_s": 1})
    s = login(conn)
    assert s["token"]["token_type"] == "Bearer" and 3500 <= s["token"]["expires_in"] <= 3600
    assert s["token"]["scope"].split() == ["hub", "offline_access"]
    # The code is single use.
    r = exchange(conn, s["client_id"], s["code"], s["verifier"])
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    # PKCE: a wrong verifier fails.
    cid = register(conn).json()["client_id"]
    _, challenge = pkce()
    req = start_authorize(conn, cid, challenge, "s2")
    code = parse_qs(urlsplit(submit(conn, req, PASSCODE).headers["location"]).query)["code"][0]
    r = exchange(conn, cid, code, "x" * 50)
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"

    # Tokens are stored hashed only.
    raw_db = Path(conn.cfg.db_path).read_bytes()
    assert s["access"].encode() not in raw_db and s["refresh"].encode() not in raw_db

    res, text = call(conn, s["access"], "hub_capacity")
    assert not res.is_error and "Capacity: OK" in text

    # Refresh rotates both tokens; the new access token works.
    r = refresh(conn, s["client_id"], s["refresh"])
    assert r.status_code == 200, r.text
    t2 = r.json()
    assert t2["refresh_token"] != s["refresh"] and t2["access_token"] != s["access"]
    assert not call(conn, t2["access_token"], "hub_capacity")[0].is_error
    # A retried refresh with the old token inside the grace window still works (lost response).
    assert refresh(conn, s["client_id"], s["refresh"]).status_code == 200
    # After the grace window, reuse of a rotated refresh token revokes the whole grant.
    time.sleep(1.3)
    r = refresh(conn, s["client_id"], s["refresh"])
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    assert conn.c.store.get_grant(s["grant"])["revoke_reason"] == "refresh token reuse"
    r = conn.http.post("/mcp", headers={**xff(ANTHROPIC_IP), "Authorization": f"Bearer {t2['access_token']}",
                                        "Content-Type": "application/json",
                                        "Accept": "application/json, text/event-stream"},
                       json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401
    # Refresh with another client's id is refused.
    s2 = login(conn)
    assert refresh(conn, cid, s2["refresh"]).status_code in (400, 401)


def test_cli_tokens_revoke_and_revoke_all(start, capsys):
    from hub.connector.__main__ import main

    conn = start()
    a, b = login(conn), login(conn)
    assert main(["--config", str(conn.cfg.path), "tokens"]) == 0
    out = capsys.readouterr().out
    assert a["grant"] in out and b["grant"] in out and "active" in out
    assert not call(conn, a["access"], "hub_capacity")[0].is_error
    assert main(["--config", str(conn.cfg.path), "revoke", a["grant"]]) == 0
    r = conn.http.post("/mcp", headers={**xff(ANTHROPIC_IP), "Authorization": f"Bearer {a['access']}",
                                        "Content-Type": "application/json",
                                        "Accept": "application/json, text/event-stream"},
                       json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401
    assert refresh(conn, a["client_id"], a["refresh"]).json()["error"] == "invalid_grant"
    assert not call(conn, b["access"], "hub_capacity")[0].is_error          # the other grant still works
    assert main(["--config", str(conn.cfg.path), "revoke-all"]) == 0
    assert conn.c.store.list_grants() == []
    assert main(["--config", str(conn.cfg.path), "revoke", "g_nope"]) == 1
    capsys.readouterr()
    assert main(["--config", str(conn.cfg.path), "status"]) == 0
    st = capsys.readouterr().out
    assert "running     yes" in st and "grants      0 active" in st


def test_revocation_endpoint(start):
    conn = start()
    s = login(conn)
    r = conn.http.post("/revoke", headers=xff(ANTHROPIC_IP),
                       data={"token": s["refresh"], "token_type_hint": "refresh_token", "client_id": s["client_id"]})
    assert r.status_code == 200
    assert conn.c.store.get_grant(s["grant"])["revoked_at"]


# --------------------------------------------------------------------------- IP filter

def test_resolve_client_ip_behind_tailscale():
    def scope(peer, headers):
        return {"type": "http", "client": (peer, 5555),
                "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]}
    trusted = ["127.0.0.1", "::1"]
    w = netfilter.resolve(scope("127.0.0.1", xff(ANTHROPIC_IP)), trusted)
    assert w == {"ip": ANTHROPIC_IP, "peer": "127.0.0.1", "forwarded": True, "funnel": True, "valid": True}
    # Right-most entry (tailscaled SETs a single value; anything before it came from the client).
    assert netfilter.resolve(scope("127.0.0.1", {"X-Forwarded-For": f"8.8.8.8, {ANTHROPIC_IP}"}), trusted)["ip"] \
        == ANTHROPIC_IP
    assert netfilter.resolve(scope("::1", {"X-Forwarded-For": "::ffff:160.79.104.9"}), trusted)["ip"] == "160.79.104.9"
    # X-Forwarded-For from an untrusted peer is ignored.
    w = netfilter.resolve(scope("100.64.0.2", {"X-Forwarded-For": ANTHROPIC_IP}), trusted)
    assert w["ip"] == "100.64.0.2" and not w["forwarded"]
    cfg = ccfg.from_dict({})
    ok = lambda w: netfilter.allowed(w, cfg.networks, True)  # noqa: E731
    assert ok(netfilter.resolve(scope("127.0.0.1", xff("153.61.223.254")), trusted))
    assert not ok(netfilter.resolve(scope("127.0.0.1", xff("153.61.224.1")), trusted))    # just outside /20
    assert not ok(netfilter.resolve(scope("127.0.0.1", xff("160.79.112.0")), trusted))    # just outside /21
    assert not ok(netfilter.resolve(scope("127.0.0.1", xff("127.0.0.1")), trusted))       # forwarded "local"
    assert not ok(netfilter.resolve(scope("127.0.0.1", xff("garbage")), trusted))
    assert ok(netfilter.resolve(scope("127.0.0.1", {}), trusted))                          # direct local
    assert not netfilter.allowed(netfilter.resolve(scope("127.0.0.1", {}), trusted), cfg.networks, False)


def test_ip_filter_on_server_endpoints_only(start):
    conn = start()
    h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    # Server-side endpoints: Anthropic -> through to auth (401); anyone else -> 403.
    assert conn.http.post("/mcp", headers={**h, **xff(ANTHROPIC_IP)}, json=body).status_code == 401
    for ip in ("8.8.8.8", "100.64.0.3", BROWSER_IP):
        assert conn.http.post("/mcp", headers={**h, **xff(ip)}, json=body).status_code == 403
        assert conn.http.get("/.well-known/oauth-authorization-server", headers=xff(ip)).status_code == 403
        assert conn.http.post("/token", headers=xff(ip), data={"grant_type": "x"}).status_code == 403
        assert register(conn, ip=ip).status_code == 403
    assert conn.http.get("/healthz", headers=xff("8.8.8.8")).status_code == 403
    assert conn.http.get("/healthz").status_code == 200                     # direct local caller
    # Browser endpoints are not IP-filtered (the user's own address): passcode-protected instead.
    assert conn.http.get("/authorize/passcode?req=x", headers=xff("8.8.8.8")).status_code == 400
    r = conn.http.get("/authorize?client_id=nope&response_type=code&code_challenge=x", headers=xff("8.8.8.8"))
    assert r.status_code == 400 and r.json()["error"] == "invalid_request"
    # Refusals are counted and logged (each address/path group logged at most every 10 min).
    summ = conn.c.store.refused_summary()
    assert summ["total"] == 13 and summ["ips"] == 3
    logged = [e for e in audit_lines(conn) if e["event"] == "ip_refused"]
    assert {e["ip"] for e in logged} == {"8.8.8.8", "100.64.0.3", BROWSER_IP}
    assert all(e["funnel"] and e["forwarded"] for e in logged)
    # A foreign Host header (DNS rebinding) is refused before anything else.
    assert conn.http.get("/.well-known/oauth-authorization-server", headers={"Host": "evil.example"}).status_code == 421


def test_refused_summary_alert(start, stub):
    conn = start(refused_alert_interval_s=1)
    stub.alerts.clear()
    for ip in ("8.8.8.8", "8.8.4.4"):
        conn.http.get("/.well-known/oauth-protected-resource", headers=xff(ip))

    async def tick():
        await conn.c.maintenance_once()
        await asyncio.sleep(0.5)            # let the fire-and-forget delivery finish
    asyncio.run(tick())
    a = next(a for a in stub.alerts if a["kind"] == "connector_refused")
    assert a["needs_user"] is False and "2 request(s)" in a["title"]


def test_alert_falls_back_to_local_log_when_hub_has_no_endpoint(start, stub):
    conn = start()
    stub.alerts_enabled = False
    try:
        login(conn)
        deadline = time.time() + 5
        while not any(e["event"] == "alert_local" for e in audit_lines(conn)) and time.time() < deadline:
            time.sleep(0.05)
        rec = next(e for e in audit_lines(conn) if e["event"] == "alert_local")
        assert rec["kind"] == "connector_grant" and rec["delivered"] is False
    finally:
        stub.alerts_enabled = True


# --------------------------------------------------------------------------- rate limits

def test_rate_limits_per_grant(start, stub):
    conn = start(rate_limits={"calls_per_minute": 5, "dispatches_per_hour": 2})
    a, b = login(conn), login(conn)
    for _ in range(5):
        assert not call(conn, a["access"], "hub_capacity")[0].is_error
    res, text = call(conn, a["access"], "hub_capacity")
    assert res.is_error and "Rate limit: 5 tool calls per minute" in text
    assert not call(conn, b["access"], "hub_capacity")[0].is_error         # per grant
    args = {"account": "team", "cwd": r"C:\Users\alex\Code\x", "prompt": "p"}
    assert not call(conn, b["access"], "hub_dispatch", args)[0].is_error
    assert not call(conn, b["access"], "hub_dispatch", args)[0].is_error
    res, text = call(conn, b["access"], "hub_dispatch", args)
    assert res.is_error and "2 dispatches per hour" in text
    limited = [e for e in audit_lines(conn) if e["event"] == "tool_call" and not e["ok"]]
    assert any(e.get("rate_limited") and e["grant"] == a["grant"] for e in limited)
    assert any("dispatches per hour" in e["error"] and e["grant"] == b["grant"] for e in limited)


# --------------------------------------------------------------------------- dispatcher tools

OFF = "is not set up for dispatch (dispatch=false in the hub's config.json)"


def test_dispatch_validation_and_generic_refusals(start, stub):
    """The stub hub has `default` with dispatch=false: it is refused like any such account, with
    the generic text and the usable ids; nothing invalid or refused reaches the hub."""
    conn = start()
    s = login(conn)
    stub.calls.clear()
    base = {"cwd": r"C:\Users\alex\Code\x", "prompt": "check the build"}
    res, text = call(conn, s["access"], "hub_dispatch", {**base, "account": "default"})
    assert res.is_error and f"account 'default' {OFF}" in text and "Use one of: personal, team, client." in text
    assert "desktop app" not in text
    res, text = call(conn, s["access"], "hub_dispatch", {**base, "account": "bogus"})
    assert res.is_error and "Unknown account 'bogus'. Use one of: personal, team, client." in text
    for bad in ({"cwd": "relative\\path"}, {"cwd": "/usr/src"}, {"prompt": "   "}, {"priority": 500},
                {"retries": 11}, {"max_runtime_min": 0}):
        res, _ = call(conn, s["access"], "hub_dispatch", {**base, "account": "team", **bad})
        assert res.is_error, bad
    assert stub.calls == []                                   # nothing invalid reached the hub
    res, text = call(conn, s["access"], "hub_dispatch", {**base, "account": "client", "when": "tonight",
                                                         "recurrence": "daily 06:00", "priority": 5})
    assert not res.is_error, text
    assert "queued" in text and "repeats daily 06:00" in text
    kind, body = stub.calls[-1]
    assert body["profile"] == "client" and body["when"] == "tonight" and body["recurrence"] == "daily 06:00"
    assert body["priority"] == 5 and body["cwd"] == base["cwd"]

    sid = "0d0c0a11-1111-4222-8333-000000000001"
    n = len(stub.calls)
    res, text = call(conn, s["access"], "hub_resume", {"account": "default", "session_id": sid})
    assert res.is_error and f"account 'default' {OFF}" in text and "never resumes" in text
    res, text = call(conn, s["access"], "hub_restart_bypass", {"account": "default", "session_id": sid})
    assert res.is_error and f"account 'default' {OFF}" in text
    assert len(stub.calls) == n                               # refused before the hub was asked
    # attach hints come from the hub's answer: the profile's alias when it has one ...
    res, text = call(conn, s["access"], "hub_resume", {"account": "team", "session_id": sid})
    assert not res.is_error and f"`{TEAM_ALIAS} attach ab12cd34`" in text and "in auto mode" in text
    # ... otherwise a line that points CLAUDE_CONFIG_DIR at the profile's folder first
    res, text = call(conn, s["access"], "hub_resume", {"account": "client", "session_id": sid, "prompt": "go on"})
    assert not res.is_error
    assert "`$env:CLAUDE_CONFIG_DIR = 'C:\\Users\\alex\\.claude-client'; claude attach ab12cd34`" in text
    assert stub.calls[-1] == ("resume", "client", sid, {"prompt": "go on"})
    res, text = call(conn, s["access"], "hub_resume", {"account": "client", "session_id": "../../etc"})
    assert res.is_error
    res, text = call(conn, s["access"], "hub_restart_bypass", {"account": "personal", "session_id": sid})
    assert not res.is_error and sid + "-new" in text
    res, text = call(conn, s["access"], "hub_job_cancel", {"job_id": 1, "stop_session": True})
    assert not res.is_error and "cancelled" in text
    assert stub.calls[-1] == ("cancel", 1, {"stop_session": True})
    res, text = call(conn, s["access"], "hub_jobs", {"status": "active", "account": "client"})
    assert not res.is_error and "job(s)" in text and "team: until" in text
    assert ("jobs", {"status": "active", "profile": "client", "limit": "30"}) in stub.calls


def list_tools(conn: Conn, token: str) -> dict:
    async def fn(c):
        return await c.list_tools()
    return {t.name: t for t in asyncio.run(_mcp(conn, token, fn)).tools}


def test_lone_default_profile_dispatches(start, stub):
    """A one-account PC: the hub's only profile is `default` (the standard config dir) with
    dispatch on. It must work like any other account, and the wording names it."""
    saved, saved_mode = stub.profiles, stub.mode
    stub.profiles = [{"id": "default", "account": "alex@example.com", "label": "default", "alias": None,
                      "dispatch": True, "chrome": False, "remote_control": False, "logged_in": True,
                      "config_dir": "C:\\Users\\alex\\.claude"}]
    stub.mode = "bypassPermissions"
    try:
        conn = start()                  # asks the stub hub now: the descriptions are worded from its answer
        assert conn.c.accounts.known == ["default"] and conn.c.accounts.allowed == ["default"]
        s = login(conn)
        tools = list_tools(conn, s["access"])
        desc = tools["hub_dispatch"].description
        assert "(`account`: default)" in desc and "bypass permission mode" in desc and "dispatch is off" not in desc
        assert "profile: default" in tools["hub_sessions"].description
        stub.calls.clear()
        res, text = call(conn, s["access"], "hub_dispatch", {"account": "Default", "cwd": r"C:\Users\alex\Code\x",
                                                             "prompt": "run the tests"})
        assert not res.is_error, text
        assert "(default)" in text and "live in bypass mode" in text
        assert stub.calls[-1][0] == "dispatch" and stub.calls[-1][1]["profile"] == "default"
        sid = "0d0c0a11-1111-4222-8333-000000000002"
        res, text = call(conn, s["access"], "hub_resume", {"account": "default", "session_id": sid})
        assert not res.is_error and "`claude attach ab12cd34`" in text and "CLAUDE_CONFIG_DIR" not in text
        res, text = call(conn, s["access"], "hub_restart_bypass", {"account": "default", "session_id": sid})
        assert not res.is_error and "in bypass mode" in text
        res, text = call(conn, s["access"], "hub_dispatch", {"account": "team", "cwd": r"C:\Users\alex\Code\x",
                                                             "prompt": "p"})
        assert res.is_error and "Unknown account 'team'. Use one of: default." in text
    finally:
        stub.profiles, stub.mode = saved, saved_mode


def test_dispatch_narrowed_by_connector_config_and_hub_without_profiles(start, stub):
    # connector.json's dispatch_profiles narrows what the hub allows (it can't widen it)
    conn = start(dispatch_profiles=["team", "default"])
    s = login(conn)
    assert conn.c.accounts.allowed == ["team"]
    stub.calls.clear()
    res, text = call(conn, s["access"], "hub_dispatch", {"account": "personal", "cwd": r"C:\Users\alex\Code\x",
                                                         "prompt": "p"})
    assert res.is_error and "dispatch_profiles in connector.json" in text and "Use one of: team." in text
    res, text = call(conn, s["access"], "hub_dispatch", {"account": "default", "cwd": r"C:\Users\alex\Code\x",
                                                         "prompt": "p"})
    assert res.is_error and f"account 'default' {OFF}" in text
    assert stub.calls == []
    # a hub that can't say which accounts it has (an older version): generic wording, no dispatch
    stub.profiles_route = False
    try:
        old = start()
        assert old.c.accounts.known is None
        s2 = login(old)
        assert "as hub_sessions prints it" in list_tools(old, s2["access"])["hub_dispatch"].description
        res, text = call(old, s2["access"], "hub_dispatch", {"account": "team", "cwd": r"C:\Users\alex\Code\x",
                                                             "prompt": "p"})
        assert res.is_error and "no GET /api/profiles" in text
        assert not any(c[0] == "dispatch" for c in stub.calls)
    finally:
        stub.profiles_route = True


def test_audit_log_has_summaries_not_secrets(start, stub):
    conn = start()
    s = login(conn)
    long_prompt = "do it " * 200 + " " + FAKE_KEY + ""
    call(conn, s["access"], "hub_dispatch", {"account": "personal", "cwd": r"C:\Users\alex\Code\x",
                                             "prompt": long_prompt})
    text = Path(conn.cfg.audit_log).read_text(encoding="utf-8")
    assert s["access"] not in text and s["refresh"] not in text and s["code"] not in text
    assert PASSCODE not in text and "SECRETSECRET" not in text
    rec = [e for e in audit_lines(conn) if e["event"] == "tool_call" and e["tool"] == "hub_dispatch"][-1]
    assert rec["grant"] == s["grant"] and rec["ip"] == ANTHROPIC_IP and rec["ok"] is True
    assert rec["args"]["account"] == "personal"
    assert rec["args"]["prompt"].endswith(" chars)") and len(rec["args"]["prompt"]) < 200
    assert isinstance(rec["ms"], int) and rec["result"].startswith("Job #")
