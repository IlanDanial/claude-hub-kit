"""Claude Hub remote MCP connector for claude.ai (Claude Duet).

A separate process (127.0.0.1, port 8790 by default, supervised by ops/start-connector.ps1)
that exposes the hub's tools to claude.ai as a *custom connector*: remote MCP over Streamable
HTTP with single-user OAuth gated by the hub passcode. It talks to the hub ONLY through the
hub's HTTP API (127.0.0.1, bearer api_token and port from the hub's config.json) and keeps its
own state in SQLite (connector.db in the hub's data dir), never in the hub's DuckDB.

Optional and off by default: nothing starts or publishes it unless the user sets it up. It
has no built-in address or account names: its public URL comes from connector.json (filled
in from Tailscale when the file is first created) and the accounts it may dispatch to come
from the hub.

Modules:
    config     connector.json (ports, public URL, Anthropic IP ranges, limits)
    store      SQLite: OAuth clients, pending authorizations, grants, hashed tokens, lockouts,
               refused-IP counters, per-grant call counters
    oauth      the OAuth authorization server provider + the passcode form
    netfilter  real client IP behind Tailscale Funnel, Anthropic-range filter, Host check
    hubapi     the hub HTTP API client
    tools      the MCP tools (dispatcher, read, act)
    audit      connector.jsonl audit log
    app        the ASGI app and `serve()`

CLI: python -m hub.connector serve | status | tokens | revoke <grant> | revoke-all | unlock
"""

VERSION = "0.1.0"
