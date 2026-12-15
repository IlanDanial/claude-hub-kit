"""Single-user OAuth 2.1 authorization server for the connector, gated by the hub passcode.

Built on the `mcp` package's auth support: its handlers (authorize, token, register, revoke,
metadata) do the protocol checks (PKCE S256, redirect URI binding, client authentication,
grant types); this module is the `OAuthAuthorizationServerProvider` behind them plus the one
screen a person sees, the passcode form.

Flow (claude.ai custom connector, DCR):
 1. Claude's servers: POST /mcp -> 401 + WWW-Authenticate resource_metadata -> GET
    /.well-known/oauth-protected-resource/mcp -> GET /.well-known/oauth-authorization-server
    -> POST /register (redirect URI must be https://claude.ai/api/mcp/auth_callback).
 2. The user's browser: GET /authorize?...&code_challenge=..&resource=.. -> 302 to
    /authorize/passcode?req=<one-time id> -> the form -> POST the hub passcode (lockout + rate
    limit) -> a new *grant* and a 5-minute single-use code -> 302 to claude.ai's callback.
 3. Claude's servers: POST /token (code + PKCE verifier) -> opaque access token (1 h) and
    refresh token (30 days sliding, rotated on every use, grant capped at 180 days).
Each new grant raises a hub alert; `python -m hub.connector tokens|revoke|revoke-all` manage them.
"""
from __future__ import annotations

import asyncio
import html
import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from .audit import Audit
from .config import ConnectorConfig, _canon_url
from .netfilter import client_ip_var
from .store import Store

SCOPE = "hub"
ALL_SCOPES = ["hub", "offline_access"]


class HubAuthCode(AuthorizationCode):
    code_hash: str


class HubRefreshToken(RefreshToken):
    token_hash: str
    rotated_at: float | None = None


def read_passcode_hash(path: Path) -> str | None:
    """The hub's scrypt passcode hash, read-only from its config.json (hub.config.load() would
    write missing keys back; the connector never writes the hub's config)."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    h = raw.get("passcode_hash") if isinstance(raw, dict) else None
    return h if isinstance(h, str) and h else None


def check_passcode(pw: str, path: Path) -> bool | None:
    """True/False, or None when the hub has no passcode set. Uses the hub's own scrypt check."""
    from hub.config import verify_passcode  # the hub's implementation, imported read-only

    stored = read_passcode_hash(path)
    if not stored:
        return None
    return bool(verify_passcode(pw, stored))


class HubOAuthProvider:
    """OAuthAuthorizationServerProvider over the connector's SQLite store."""

    def __init__(self, cfg: ConnectorConfig, store: Store, audit: Audit, alert=None):
        self.cfg, self.store, self.audit = cfg, store, audit
        self.alert = alert            # async (kind, title, detail, needs_user) -> None

    # ------------------------------------------------------------------ clients (DCR)
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        info = self.store.get_client(client_id) if client_id and len(client_id) <= 200 else None
        return OAuthClientInformationFull.model_validate(info) if info else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        ip = client_ip_var.get()
        uris = [str(u) for u in (client_info.redirect_uris or [])]
        bad = [u for u in uris if u not in self.cfg.redirect_uris]
        if not uris or bad:
            self.audit.write("register_refused", ip=ip, redirect_uris=uris[:5])
            raise RegistrationError("invalid_redirect_uri",
                                    "this server only accepts claude.ai's callback: " + ", ".join(self.cfg.redirect_uris))
        if self.store.count_clients() >= self.cfg.max_clients:
            self.store.prune_clients(self.cfg.max_clients - 1)
            if self.store.count_clients() >= self.cfg.max_clients:
                raise RegistrationError("invalid_client_metadata", "too many registered clients")
        client_info.scope = " ".join(ALL_SCOPES)     # single resource, single user: one scope set
        info = client_info.model_dump(mode="json", exclude_none=True)
        self.store.add_client(client_info.client_id, info, client_info.client_name, ip)
        self.audit.write("client_registered", client_id=client_info.client_id, client_name=client_info.client_name,
                         auth_method=client_info.token_endpoint_auth_method, ip=ip)

    # ------------------------------------------------------------------ /authorize
    def _resource_ok(self, resource: str | None) -> bool:
        if not resource:
            return True
        try:
            r = _canon_url(resource)
        except ValueError:
            return False
        return r in (self.cfg.resource_url, self.cfg.issuer)

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        ip = client_ip_var.get()
        if str(params.redirect_uri) not in self.cfg.redirect_uris:
            raise AuthorizeError("invalid_request", "redirect_uri not allowed")
        if not self._resource_ok(params.resource):
            self.audit.write("authorize_refused", client_id=client.client_id, ip=ip, reason="resource",
                             resource=params.resource)
            raise AuthorizeError("invalid_target", f"this server is {self.cfg.resource_url}")
        scopes = sorted(set(params.scopes or []) | {SCOPE})
        pending = {
            "client_id": client.client_id, "client_name": client.client_name,
            "redirect_uri": str(params.redirect_uri),
            "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
            "state": params.state, "scopes": scopes, "code_challenge": params.code_challenge,
            "resource": self.cfg.resource_url,
        }
        raw = self.store.add_pending(client.client_id, pending, ip, self.cfg.pending_ttl_s)
        self.audit.write("authorize_started", client_id=client.client_id, ip=ip)
        return f"/authorize/passcode?req={raw}"

    # ------------------------------------------------------------------ codes
    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str):
        row = self.store.get_code(authorization_code) if authorization_code else None
        if not row or row["client_id"] != client.client_id:
            return None
        d = row["data"]
        return HubAuthCode(code=authorization_code, scopes=d["scopes"], expires_at=row["expires_at"],
                           client_id=row["client_id"], code_challenge=d["code_challenge"],
                           redirect_uri=d["redirect_uri"],
                           redirect_uri_provided_explicitly=d["redirect_uri_provided_explicitly"],
                           resource=d.get("resource"), subject=row["grant_id"], code_hash=row["code_hash"])

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: HubAuthCode) -> OAuthToken:
        ip = client_ip_var.get()
        gid = authorization_code.subject
        if not self.store.consume_code(authorization_code.code_hash):
            raise TokenError("invalid_grant", "authorization code already used")
        g = self.store.get_grant(gid)
        if not self.store.grant_live(g):
            raise TokenError("invalid_grant", "this sign-in was revoked")
        t = self.store.issue_tokens(gid, client.client_id, authorization_code.scopes,
                                    authorization_code.resource or self.cfg.resource_url,
                                    self.cfg.access_ttl_s, self.cfg.refresh_ttl_days * 86400)
        self.audit.write("token_issued", grant=gid, client_id=client.client_id, ip=ip)
        return self._token_response(t)

    def _token_response(self, t: dict) -> OAuthToken:
        return OAuthToken(access_token=t["access_token"], token_type="Bearer",
                          expires_in=max(1, int(t["access_expires_at"] - time.time())),
                          scope=" ".join(t["scopes"]), refresh_token=t["refresh_token"])

    # ------------------------------------------------------------------ refresh
    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str):
        ip = client_ip_var.get()
        row = self.store.get_token(refresh_token, "refresh")
        if not row or row["client_id"] != client.client_id:
            return None
        now = time.time()
        if row["revoked_at"] or row["grant_revoked_at"] or (row["grant_expires_at"] and row["grant_expires_at"] <= now):
            return None
        if row["rotated_at"] and now - row["rotated_at"] > self.cfg.refresh_reuse_grace_s:
            # An old refresh token came back long after it was rotated: treat it as stolen.
            self.store.revoke_grant(row["grant_id"], "refresh token reuse")
            self.audit.write("refresh_reuse_revoked", grant=row["grant_id"], client_id=client.client_id, ip=ip)
            await self._alert("connector_grant_revoked", "Connector sign-in revoked (refresh token reuse)",
                              f"Grant {row['grant_id']} ({row['client_name'] or 'Claude'}) presented a refresh token "
                              f"that was already rotated, from {ip}. All its tokens are revoked; reconnect in "
                              "claude.ai if this was you.")
            return None
        return HubRefreshToken(token=refresh_token, client_id=row["client_id"], scopes=(row["scopes"] or "").split(),
                               expires_at=int(row["expires_at"]), resource=row["resource"], subject=row["grant_id"],
                               token_hash=row["token_hash"], rotated_at=row["rotated_at"])

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: HubRefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        ip = client_ip_var.get()
        gid = refresh_token.subject
        if not self.store.grant_live(self.store.get_grant(gid)):
            raise TokenError("invalid_grant", "this sign-in was revoked")
        retried = refresh_token.rotated_at is not None or not self.store.mark_rotated(refresh_token.token_hash)
        t = self.store.issue_tokens(gid, client.client_id, scopes or refresh_token.scopes,
                                    refresh_token.resource or self.cfg.resource_url, self.cfg.access_ttl_s,
                                    self.cfg.refresh_ttl_days * 86400, parent_hash=refresh_token.token_hash)
        self.audit.write("token_refreshed", grant=gid, client_id=client.client_id, ip=ip,
                         retried=True if retried else None)
        return self._token_response(t)

    # ------------------------------------------------------------------ access tokens, revocation
    async def load_access_token(self, token: str) -> AccessToken | None:
        row = self.store.get_token(token, "access")
        now = time.time()
        if (not row or row["revoked_at"] or row["grant_revoked_at"] or row["expires_at"] <= now
                or (row["grant_expires_at"] and row["grant_expires_at"] <= now)):
            return None
        return AccessToken(token=token, client_id=row["client_id"], scopes=(row["scopes"] or "").split(),
                           expires_at=int(row["expires_at"]), resource=row["resource"], subject=row["grant_id"],
                           claims={"grant_id": row["grant_id"], "iss": self.cfg.issuer})

    async def revoke_token(self, token) -> None:
        gid = getattr(token, "subject", None)
        if gid and self.store.revoke_grant(gid, "revoked by the client"):
            self.audit.write("grant_revoked", grant=gid, by="client", ip=client_ip_var.get())

    async def exchange_identity_assertion(self, client, params):
        raise TokenError("unsupported_grant_type", "not supported")

    # ------------------------------------------------------------------ alerts
    async def _alert(self, kind: str, title: str, detail: str, needs_user: bool = True) -> None:
        if self.alert is not None:
            await self.alert(kind, title, detail, needs_user)


# ---------------------------------------------------------------------- the passcode form

_CSS = """
:root{color-scheme:light dark;--bg:#f6f4ef;--fg:#1d1b18;--muted:#6b665e;--card:#fff;--line:#ddd6ca;--accent:#b4502c;--warn:#8a5a00}
@media (prefers-color-scheme:dark){:root{--bg:#191714;--fg:#eeeae3;--muted:#a59e93;--card:#24211d;--line:#3a352f;--accent:#e2805a;--warn:#e0b35a}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,-apple-system,Segoe UI,sans-serif}
main{max-width:440px;margin:0 auto;padding:32px 16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:22px}
h1{font-size:20px;margin:0 0 6px}p{margin:8px 0}.muted{color:var(--muted);font-size:14px}
.host{font-weight:600;font-family:ui-monospace,Consolas,monospace}
ul{margin:8px 0 8px 18px;padding:0;font-size:14px}
.warn{border-left:3px solid var(--warn);padding:6px 10px;font-size:14px;margin:14px 0}
.err{border-left:3px solid var(--accent);padding:6px 10px;margin:12px 0;font-weight:600}
label{display:block;font-weight:600;margin:16px 0 6px}
input[type=password]{width:100%;font-size:17px;padding:10px 12px;border:1px solid var(--line);border-radius:10px;background:transparent;color:inherit}
button{margin-top:14px;width:100%;font-size:16px;font-weight:600;padding:11px;border:0;border-radius:10px;background:var(--accent);color:#fff;cursor:pointer}
"""


def _page(title: str, body: str, status: int, cfg: ConnectorConfig) -> HTMLResponse:
    origins = sorted({f"{urlsplit(u).scheme}://{urlsplit(u).netloc}" for u in cfg.redirect_uris})
    csp = ("default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'; "
           "form-action 'self' " + " ".join(origins))
    doc = (f"<!doctype html><html lang=en><head><meta charset=utf-8>"
           f"<meta name=viewport content='width=device-width,initial-scale=1'><meta name=robots content=noindex>"
           f"<title>{html.escape(title)}</title><style>{_CSS}</style></head><body><main><div class=card>"
           f"{body}</div></main></body></html>")
    return HTMLResponse(doc, status_code=status, headers={
        "Cache-Control": "no-store", "Pragma": "no-cache", "Content-Security-Policy": csp,
        "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"})


def _form(cfg: ConnectorConfig, req: str, pending: dict, error: str | None = None, status: int = 200) -> HTMLResponse:
    host = urlsplit(pending["redirect_uri"]).hostname or "?"
    name = pending.get("client_name") or "an OAuth client"
    err = f"<div class=err>{html.escape(error)}</div>" if error else ""
    body = f"""
<h1>Connect Claude Hub</h1>
<p><span class=host>{html.escape(host)}</span> wants to use your Claude Hub tools on this PC.
<span class=muted>(It calls itself &ldquo;{html.escape(name)}&rdquo;.)</span></p>
<ul>
<li>start, queue and schedule Claude Code sessions on this PC, under the accounts the hub may dispatch to</li>
<li>resume, restart and message sessions; cancel jobs</li>
<li>read sessions, transcripts, alerts and the coordination board</li>
</ul>
<div class=warn>Only continue if <b>you</b> just clicked Connect in claude.ai. If someone sent you this link, close this page.</div>
{err}
<form method=post action="/authorize/passcode" autocomplete=off>
<input type=hidden name=req value="{html.escape(req)}">
<label for=pc>Hub passcode</label>
<input id=pc name=passcode type=password autocomplete=current-password autofocus required maxlength=256>
<button type=submit>Allow</button>
</form>
<p class=muted>After you allow it, you go back to {html.escape(host)}. Every sign-in shows up as a hub alert;
revoke one on the PC with <code>python -m hub.connector revoke &lt;id&gt;</code>.</p>"""
    return _page("Connect Claude Hub", body, status, cfg)


def _message(cfg: ConnectorConfig, title: str, text: str, status: int) -> HTMLResponse:
    return _page(title, f"<h1>{html.escape(title)}</h1><p>{html.escape(text)}</p>", status, cfg)


def _mins(secs: float) -> str:
    m = max(1, int(round(secs / 60)))
    return f"{m} minute{'s' if m != 1 else ''}"


class PasscodeForm:
    """GET/POST /authorize/passcode: the only page a person sees."""

    def __init__(self, cfg: ConnectorConfig, store: Store, audit: Audit, provider: HubOAuthProvider):
        self.cfg, self.store, self.audit, self.provider = cfg, store, audit, provider

    def _locked(self, ip: str) -> float:
        until = max(self.store.lock_until("global") or 0, self.store.lock_until(f"ip:{ip}") or 0)
        return max(0.0, until - time.time())

    async def __call__(self, request: Request) -> Response:
        ip = client_ip_var.get() or "?"
        if request.method == "GET":
            req = request.query_params.get("req", "")
            pending = self.store.get_pending(req)
            if not pending:
                return _message(self.cfg, "Sign-in expired",
                                "This sign-in link has expired or was already used. Go back to claude.ai and click "
                                "Connect again.", 400)
            wait = self._locked(ip)
            if wait:
                return _message(self.cfg, "Too many attempts",
                                f"Sign-in is locked after too many wrong passcodes. Try again in {_mins(wait)}.", 429)
            return _form(self.cfg, req, pending["params"])

        form = await request.form()
        req = str(form.get("req") or "")
        pw = form.get("passcode")
        pending = self.store.get_pending(req)
        if not pending:
            return _message(self.cfg, "Sign-in expired",
                            "This sign-in link has expired or was already used. Go back to claude.ai and click "
                            "Connect again.", 400)
        wait = self._locked(ip)
        if wait:
            self.audit.write("passcode_locked_out", ip=ip, client_id=pending["client_id"])
            return _message(self.cfg, "Too many attempts",
                            f"Sign-in is locked after too many wrong passcodes. Try again in {_mins(wait)}.", 429)
        ok = None
        if isinstance(pw, str) and 0 < len(pw) <= 256:
            ok = await asyncio.to_thread(check_passcode, pw, self.cfg.passcode_config_path)
            if ok is None:
                return _message(self.cfg, "No passcode set",
                                "The hub has no passcode yet. On the PC run: python -m hub passcode", 503)
        if not ok:
            return await self._failed(ip, req, pending)

        taken = self.store.take_pending(req)
        if not taken:
            return _message(self.cfg, "Sign-in expired", "This sign-in link was already used.", 400)
        self.store.clear_failures(ip)
        p = taken["params"]
        gid = self.store.create_grant(p["client_id"], p.get("client_name"), p["scopes"], p.get("resource"), ip,
                                      request.headers.get("user-agent"), self.cfg.grant_max_days)
        code = self.store.add_code(gid, p["client_id"], {
            "scopes": p["scopes"], "code_challenge": p["code_challenge"], "redirect_uri": p["redirect_uri"],
            "redirect_uri_provided_explicitly": p["redirect_uri_provided_explicitly"], "resource": p.get("resource"),
        }, self.cfg.auth_code_ttl_s)
        self.audit.write("grant_created", grant=gid, client_id=p["client_id"], client_name=p.get("client_name"), ip=ip)
        await self.provider._alert(
            "connector_grant", "New Claude connector sign-in",
            f"Grant {gid}: {p.get('client_name') or 'Claude'} signed in to the Claude Hub connector with the hub "
            f"passcode from {ip}. If this wasn't you, revoke it on the PC: python -m hub.connector revoke {gid} "
            "(and change the passcode).", needs_user=True)
        url = construct_redirect_uri(p["redirect_uri"], code=code, state=p.get("state"))
        return RedirectResponse(url, status_code=302, headers={"Cache-Control": "no-store", "Pragma": "no-cache",
                                                               "Referrer-Policy": "no-referrer"})

    async def _failed(self, ip: str, req: str, pending: dict) -> Response:
        cfg = self.cfg
        self.store.add_failure(ip)
        n_ip = self.store.failures(cfg.per_ip_window_s, ip)
        n_all = self.store.failures(cfg.global_window_s)
        self.audit.write("passcode_failed", ip=ip, client_id=pending["client_id"], ip_failures=n_ip,
                         all_failures=n_all)
        locked = None
        if n_all >= cfg.global_failures:
            self.store.set_lock("global", time.time() + cfg.global_lock_s, f"{n_all} wrong passcodes")
            locked = cfg.global_lock_s
            self.audit.write("lockout", scope="global", seconds=cfg.global_lock_s, failures=n_all, ip=ip)
            await self.provider._alert(
                "connector_lockout", "Connector sign-in locked (wrong passcodes)",
                f"{n_all} wrong hub passcodes in {_mins(cfg.global_window_s)} on the Claude Hub connector's sign-in "
                f"page (last from {ip}). Sign-in is locked for everyone for {_mins(cfg.global_lock_s)}. Unlock early "
                "on the PC: python -m hub.connector unlock")
        elif n_ip >= cfg.per_ip_failures:
            self.store.set_lock(f"ip:{ip}", time.time() + cfg.per_ip_lock_s, f"{n_ip} wrong passcodes")
            locked = cfg.per_ip_lock_s
            self.audit.write("lockout", scope="ip", seconds=cfg.per_ip_lock_s, failures=n_ip, ip=ip)
            await self.provider._alert(
                "connector_lockout", "Connector sign-in locked for one address",
                f"{n_ip} wrong hub passcodes from {ip} on the Claude Hub connector's sign-in page; that address "
                f"is locked out for {_mins(cfg.per_ip_lock_s)}.")
        if locked:
            return _message(cfg, "Too many attempts",
                            f"Wrong passcode. Sign-in is now locked for {_mins(locked)}.", 429)
        left = max(0, min(cfg.per_ip_failures - n_ip, cfg.global_failures - n_all))
        return _form(cfg, req, pending["params"],
                     f"Wrong passcode. {left} attempt{'s' if left != 1 else ''} left before a lockout.", 401)


def as_metadata(cfg: ConnectorConfig) -> dict[str, Any]:
    """RFC 8414 authorization server metadata (DCR, PKCE S256, public clients allowed)."""
    base = cfg.issuer
    return {
        "issuer": base,
        "authorization_endpoint": base + "/authorize",
        "token_endpoint": base + "/token",
        "registration_endpoint": base + "/register",
        "revocation_endpoint": base + "/revoke",
        "scopes_supported": ALL_SCOPES,
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
        "revocation_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
        "code_challenge_methods_supported": ["S256"],
        "service_documentation": None,
    }


def prm_metadata(cfg: ConnectorConfig) -> dict[str, Any]:
    """RFC 9728 protected resource metadata for /mcp."""
    return {
        "resource": cfg.resource_url,
        "authorization_servers": [cfg.issuer],
        "scopes_supported": [SCOPE],
        "bearer_methods_supported": ["header"],
        "resource_name": "Claude Hub",
    }
