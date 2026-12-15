"""The connector's ASGI app and `serve()`.

Routes (all on 127.0.0.1, port 8790 unless connector.json says otherwise; public through
Tailscale Funnel at connector.json's `public_url`):
    /mcp                                         MCP, Streamable HTTP (stateless, JSON), bearer token
    /.well-known/oauth-protected-resource[/mcp]  RFC 9728 protected resource metadata
    /.well-known/oauth-authorization-server      RFC 8414 authorization server metadata
    /register /token /revoke                     DCR, token (PKCE, refresh), revocation
    /authorize, /authorize/passcode              the browser part: the hub-passcode form
    /healthz                                     local health check (loopback only)

The gate (outermost middleware) resolves the real client IP (netfilter), refuses a foreign
Host header, applies the Anthropic-range IP filter to everything except the two browser paths,
rate-limits the browser paths per IP and registration globally, and adds security headers.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time

from mcp.server.auth.handlers.authorize import AuthorizationHandler
from mcp.server.auth.handlers.register import RegistrationHandler
from mcp.server.auth.handlers.token import TokenHandler
from mcp.server.auth.middleware.auth_context import AuthContextMiddleware
from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend, RequireAuthMiddleware
from mcp.server.auth.middleware.client_auth import ClientAuthenticator
from mcp.server.auth.provider import ProviderTokenVerifier
from mcp.server.auth.settings import ClientRegistrationOptions
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE, RequestBodyLimitMiddleware
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, request_response

from . import VERSION, netfilter
from .audit import Audit
from .config import ConnectorConfig
from .hubapi import HubAPI
from .oauth import ALL_SCOPES, SCOPE, HubOAuthProvider, PasscodeForm, as_metadata, prm_metadata
from .store import Store
from .tools import Accounts
from .tools import build as build_tools

log = logging.getLogger("hub.connector")
_SEC_HEADERS = ((b"x-content-type-options", b"nosniff"), (b"referrer-policy", b"no-referrer"),
                (b"x-frame-options", b"DENY"))


class Connector:
    """Everything one connector process holds: config, store, audit log, hub client, OAuth."""

    def __init__(self, cfg: ConnectorConfig, *, hub: HubAPI | None = None):
        cfg.require_public_url()        # OAuth discovery advertises it: no address, no connector
        self.cfg = cfg
        self.store = Store(cfg.db_path)
        self.audit = Audit(cfg.audit_log)
        self.hub = hub or HubAPI(cfg.hub_base_url(), cfg.hub_config_path)
        self.provider = HubOAuthProvider(cfg, self.store, self.audit, alert=self.alert)
        self.form = PasscodeForm(cfg, self.store, self.audit, self.provider)
        # The accounts come from the hub (GET /api/profiles); asked once now for the wording of the
        # tool descriptions, then again (cached) on every dispatching call.
        self.accounts = Accounts(cfg, self.hub)
        self.mcp = build_tools(cfg, self.store, self.audit, self.hub, self.accounts)
        self._tasks: set[asyncio.Task] = set()
        self._refused_logged: dict[tuple[str, str], float] = {}

    # ------------------------------------------------------------------ alerts
    async def alert(self, kind: str, title: str, detail: str, needs_user: bool = True) -> None:
        """Fire-and-forget: never delays the response that triggered it."""
        async def deliver():
            ok = await self.hub.post_alert(kind, title, detail, needs_user=needs_user)
            self.audit.write("alert" if ok else "alert_local", kind=kind, title=title, detail=detail,
                             needs_user=needs_user, delivered=ok)
        t = asyncio.get_running_loop().create_task(deliver())
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def maintenance_once(self) -> None:
        self.store.prune()
        cfg = self.cfg
        if cfg.refused_alert_interval_s <= 0:
            return
        summ = self.store.refused_summary()
        last_total = self.store.meta_get("refused_alerted_total", 0)
        last_ts = self.store.meta_get("refused_alert_ts", 0)
        new = summ["total"] - last_total
        if new > 0 and time.time() - last_ts >= cfg.refused_alert_interval_s:
            recent = self.store.refused_summary(since=last_ts or None)
            top = ", ".join(f"{r['ip']} ({r['path_group']}, {r['count']})" for r in recent["rows"][:5])
            await self.alert("connector_refused", f"Connector refused {new} request(s) from outside Anthropic",
                             f"{new} request(s) from {recent['ips']} address(es) outside Anthropic's published ranges "
                             f"were refused by the Claude Hub connector since the last report. Top: {top}. Nothing "
                             "to do unless claude.ai stops connecting (then check the ranges in connector.json).",
                             needs_user=False)
            self.store.meta_set("refused_alerted_total", summ["total"])
            self.store.meta_set("refused_alert_ts", time.time())

    async def _maintenance(self) -> None:
        while True:
            try:
                await self.maintenance_once()
            except Exception as e:  # noqa: BLE001 - never let housekeeping kill the server
                log.warning("maintenance failed: %s: %s", type(e).__name__, e)
            await asyncio.sleep(300)

    # ------------------------------------------------------------------ refused requests
    def refused(self, who: dict, scope) -> None:
        group = netfilter.path_group(scope["path"])
        ip = who["ip"]
        self.store.add_refused(ip, group)
        key, now = (ip, group), time.time()
        if now - self._refused_logged.get(key, 0) >= 600:      # log a given (ip, group) at most every 10 min
            self._refused_logged[key] = now
            if len(self._refused_logged) > 5000:
                self._refused_logged.clear()
            ua = Headers(scope=scope).get("user-agent", "")
            self.audit.write("ip_refused", ip=ip, path=scope["path"][:200], method=scope.get("method"), group=group,
                             forwarded=who["forwarded"], funnel=who["funnel"], user_agent=ua[:120])

    # ------------------------------------------------------------------ app
    def build_app(self) -> Starlette:
        cfg = self.cfg
        mcp = self.mcp
        mcp.streamable_http_app(streamable_http_path="/mcp", json_response=True, stateless_http=True,
                                transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
        mcp_asgi = StreamableHTTPASGIApp(mcp.session_manager)
        prm_url = AnyHttpUrl(cfg.issuer + "/.well-known/oauth-protected-resource/mcp")
        authn = ClientAuthenticator(self.provider)

        def limited(handler):
            return RequestBodyLimitMiddleware(request_response(handler), 64 * 1024)

        def json_doc(doc: dict):
            body = {k: v for k, v in doc.items() if v is not None}

            async def handler(request: Request) -> Response:
                return JSONResponse(body, headers={"Cache-Control": "public, max-age=300"})
            return handler

        async def revoke(request: Request) -> Response:
            """RFC 7009. (The SDK's RevocationHandler requires a client_secret field even for
            public clients, which DCR-registered Claude is.)"""
            from mcp.server.auth.middleware.client_auth import AuthenticationError

            try:
                client = await authn.authenticate_request(request)
            except AuthenticationError as e:
                return JSONResponse({"error": "invalid_client", "error_description": e.message}, 401)
            form = await request.form()
            raw = form.get("token")
            if not isinstance(raw, str) or not raw:
                return JSONResponse({"error": "invalid_request", "error_description": "token is required"}, 400)
            tok = await self.provider.load_access_token(raw) or await self.provider.load_refresh_token(client, raw)
            if tok is not None and tok.client_id == client.client_id:
                await self.provider.revoke_token(tok)
            return Response(status_code=200, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})

        async def health(request: Request) -> Response:
            return JSONResponse({"ok": True, "service": "claude-hub-connector", "version": VERSION,
                                 "public_url": cfg.public_url, "resource": cfg.resource_url,
                                 "grants": len(self.store.list_grants())})

        routes = [
            Route("/.well-known/oauth-protected-resource/mcp", json_doc(prm_metadata(cfg)), methods=["GET"]),
            Route("/.well-known/oauth-protected-resource", json_doc(prm_metadata(cfg)), methods=["GET"]),
            Route("/.well-known/oauth-authorization-server", json_doc(as_metadata(cfg)), methods=["GET"]),
            Route("/authorize", endpoint=limited(AuthorizationHandler(self.provider).handle), methods=["GET", "POST"]),
            Route("/authorize/passcode", endpoint=limited(self.form.__call__), methods=["GET", "POST"]),
            Route("/token", endpoint=limited(TokenHandler(self.provider, authn).handle), methods=["POST"]),
            Route("/register", endpoint=limited(RegistrationHandler(self.provider, options=ClientRegistrationOptions(
                enabled=True, valid_scopes=ALL_SCOPES, default_scopes=ALL_SCOPES)).handle), methods=["POST"]),
            Route("/revoke", endpoint=limited(revoke), methods=["POST"]),
            Route("/healthz", health, methods=["GET"]),
            Route("/mcp", endpoint=RequireHub(mcp_asgi, [SCOPE], prm_url)),
        ]

        @contextlib.asynccontextmanager
        async def lifespan(app):
            async with mcp.session_manager.run():
                task = asyncio.get_running_loop().create_task(self._maintenance())
                self.audit.write("started", version=VERSION, public_url=cfg.public_url, port=cfg.port,
                                 ranges=cfg.allowed_ip_ranges, allow_loopback=cfg.allow_loopback,
                                 accounts=self.accounts.allowed, hub_answered=self.accounts.known is not None)
                try:
                    yield
                finally:
                    task.cancel()
                    for t in list(self._tasks):
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(t, 5)
                    self.audit.write("stopped")

        middleware = [
            Middleware(Gate, connector=self),
            Middleware(AuthenticationMiddleware, backend=BearerAuthBackend(
                ProviderTokenVerifier(self.provider), resource_server_url=AnyHttpUrl(cfg.resource_url))),
            Middleware(AuthContextMiddleware),
        ]
        return Starlette(routes=routes, middleware=middleware, lifespan=lifespan)


class RequireHub(RequireAuthMiddleware):
    """RequireAuthMiddleware whose 401 also names the scope (Claude then asks for exactly it)."""

    async def _send_auth_error(self, send, status_code: int, error: str, description: str) -> None:
        parts = [f'error="{error}"', f'error_description="{description}"']
        if self.resource_metadata_url:
            parts.append(f'resource_metadata="{self.resource_metadata_url}"')
        parts.append(f'scope="{SCOPE}"')
        body = json.dumps({"error": error, "error_description": description}).encode()
        await send({"type": "http.response.start", "status": status_code, "headers": [
            (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
            (b"www-authenticate", ("Bearer " + ", ".join(parts)).encode()), (b"cache-control", b"no-store")]})
        await send({"type": "http.response.body", "body": body})


class Gate:
    def __init__(self, app, connector: Connector):
        self.app, self.c = app, connector
        self.hosts = connector.cfg.allowed_hosts()

    async def _reply(self, scope, receive, send, status: int, error: str, extra: dict | None = None):
        resp = JSONResponse({"error": error}, status_code=status,
                            headers={"Cache-Control": "no-store", **(extra or {})})
        await resp(scope, receive, send)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":          # no websockets here
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        cfg, store = self.c.cfg, self.c.store
        who = netfilter.resolve(scope, cfg.trusted_proxies)
        ctx_token = netfilter.client_ip_var.set(who["ip"])
        scope.setdefault("state", {})["who"] = who

        async def send_wrapped(message):
            if message["type"] == "http.response.start":
                hs = list(message.get("headers", []))
                names = {k.lower() for k, _ in hs}
                for k, v in _SEC_HEADERS:
                    if k not in names:
                        hs.append((k, v))
                if b"cache-control" not in names:
                    hs.append((b"cache-control", b"no-store"))
                message = {**message, "headers": hs}
            await send(message)

        try:
            host = (Headers(scope=scope).get("host") or "").strip().lower()
            path = scope["path"]
            if host not in self.hosts:
                return await self._reply(scope, receive, send_wrapped, 421, "misdirected request")
            if netfilter.is_browser_path(path):
                if store.count("authorize", who["ip"], 60) >= cfg.authorize_per_minute_per_ip:
                    self.c.audit.write("authorize_rate_limited", ip=who["ip"], path=path)
                    return await self._reply(scope, receive, send_wrapped, 429, "too many requests",
                                             {"Retry-After": "60"})
                store.record("authorize", who["ip"])
            else:
                if not netfilter.allowed(who, cfg.networks, cfg.allow_loopback):
                    self.c.refused(who, scope)
                    return await self._reply(scope, receive, send_wrapped, 403, "forbidden")
                if path == "/register" and scope.get("method") == "POST":
                    if store.count("register", "all", 3600) >= cfg.registrations_per_hour:
                        self.c.audit.write("register_rate_limited", ip=who["ip"])
                        return await self._reply(scope, receive, send_wrapped, 429, "too many registrations",
                                                 {"Retry-After": "600"})
                    store.record("register", "all")
            return await self.app(scope, receive, send_wrapped)
        finally:
            netfilter.client_ip_var.reset(ctx_token)


def create_app(cfg: ConnectorConfig, *, hub: HubAPI | None = None) -> tuple[Starlette, Connector]:
    c = Connector(cfg, hub=hub)
    return c.build_app(), c


def serve(cfg: ConnectorConfig) -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app, _ = create_app(cfg)
    # proxy_headers=False: the gate reads X-Forwarded-For itself, and only from tailscaled.
    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="info", proxy_headers=False, server_header=False,
                limit_concurrency=64, timeout_keep_alive=30)


__all__ = ["Connector", "create_app", "serve", "DEFAULT_MAX_REQUEST_BODY_SIZE"]
