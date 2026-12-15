"""Who is calling, and may they?

Behind Tailscale Funnel every request reaches the connector from tailscaled on 127.0.0.1.
tailscaled's reverse proxy SETS (never appends) `X-Forwarded-For` to the real public client
address, sets `Tailscale-Funnel-Request: ?1` on Funnel traffic, and deletes any client-sent
`Tailscale-*` headers first (tailscale ipn/ipnlocal/serve.go: addProxyForwardedHeaders,
addTailscaleIdentityHeaders). So:

* peer is a trusted proxy (127.0.0.1 / ::1) and X-Forwarded-For is present -> the client IP is
  the right-most X-Forwarded-For entry (the only one tailscaled writes);
* peer is loopback with no X-Forwarded-For -> a direct local caller on this PC (tests, the
  supervisor's health check, Claude Code on the PC): allowed when `allow_loopback` is true;
* anything else -> the peer address itself.

Which requests come from where (claude.com/docs/connectors/building/authentication.md,
troubleshooting.md, support.claude.com 11175166):
* Anthropic's servers (outbound ranges 160.79.104.0/21, 153.61.208.0/20): every MCP request,
  OAuth discovery (/.well-known/*), dynamic client registration (/register), the token
  exchange and refreshes (/token), revocation (/revoke). -> IP-filtered.
* the user's browser: /authorize (Claude opens it in a popup) and our passcode form under
  /authorize/passcode. -> NOT IP-filtered (the user's phone/PC IP is arbitrary); protected by
  the passcode, lockout and a per-IP rate limit instead.
"""
from __future__ import annotations

import contextvars
import ipaddress

from starlette.datastructures import Headers

BROWSER_PATHS = ("/authorize", "/authorize/passcode")

client_ip_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("connector_client_ip", default=None)


def _norm_ip(s: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not s:
        return None
    s = s.strip().strip('"')
    if s.startswith("[") and "]" in s:           # [v6]:port
        s = s[1:s.index("]")]
    elif s.count(":") == 1 and "." in s:         # v4:port
        s = s.split(":", 1)[0]
    try:
        ip = ipaddress.ip_address(s)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        return ip.ipv4_mapped
    return ip


def resolve(scope, trusted_proxies: list[str]) -> dict:
    """{ip, peer, forwarded, funnel} for an ASGI http scope."""
    peer = (scope.get("client") or ("", 0))[0] or ""
    headers = Headers(scope=scope)
    xff = headers.get("x-forwarded-for")
    funnel = headers.get("tailscale-funnel-request", "").strip() == "?1"
    peer_ip = _norm_ip(peer)
    trusted = {str(_norm_ip(p)) for p in trusted_proxies if _norm_ip(p)}
    if xff and peer_ip is not None and str(peer_ip) in trusted:
        last = xff.split(",")[-1]
        ip = _norm_ip(last)
        return {"ip": str(ip) if ip else (last.strip()[:64] or "?"), "peer": peer, "forwarded": True,
                "funnel": funnel, "valid": ip is not None}
    return {"ip": str(peer_ip) if peer_ip else (peer or "?"), "peer": peer, "forwarded": False,
            "funnel": funnel, "valid": peer_ip is not None}


def is_browser_path(path: str) -> bool:
    return path in BROWSER_PATHS


def path_group(path: str) -> str:
    if path == "/mcp" or path.startswith("/mcp/"):
        return "mcp"
    if path.startswith("/.well-known/"):
        return "discovery"
    if path in ("/token", "/register", "/revoke"):
        return "oauth"
    return "other"


def allowed(who: dict, networks, allow_loopback: bool) -> bool:
    """May this caller reach a server-side endpoint (MCP, discovery, register, token, revoke)?"""
    if not who.get("valid"):
        return False
    ip = ipaddress.ip_address(who["ip"])
    if not who["forwarded"] and ip.is_loopback:
        return bool(allow_loopback)
    if ip.is_loopback or ip.is_private or ip.is_link_local:
        return False          # a forwarded "local" address is never Anthropic
    return any(ip in net for net in networks)
