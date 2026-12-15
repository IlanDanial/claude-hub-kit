"""python -m hub.connector <command>

    serve [--config PATH]   run the connector (127.0.0.1, port 8790 by default); ops\\start-connector.ps1
                            supervises it. Needs `public_url` in connector.json (the first run fills it
                            in from Tailscale when it can).
    status                  config, health, grants, lockouts, refused IPs, recent calls
    tokens [--all]          list grants (sign-ins) with their token expiry and last use
    revoke <grant-id>       revoke one grant: its access and refresh tokens stop working at once
    revoke-all              revoke every grant (everyone must sign in again)
    unlock                  clear passcode lockouts and failure counters
    config                  print the effective configuration (no secrets in it)

--config PATH (or CLAUDE_HUB_CONNECTOR_CONFIG) selects another connector.json.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime

from . import config as cfgmod


def _t(ts) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")


def _left(ts) -> str:
    if not ts:
        return "-"
    s = float(ts) - time.time()
    if s <= 0:
        return "expired"
    if s < 3600:
        return f"{int(s // 60)}m"
    if s < 2 * 86400:
        return f"{s / 3600:.1f}h"
    return f"{s / 86400:.0f}d"


def _store(cfg):
    from .store import Store
    return Store(cfg.db_path)


def _audit(cfg):
    from .audit import Audit
    return Audit(cfg.audit_log)


def cmd_tokens(cfg, show_all: bool) -> int:
    rows = _store(cfg).list_grants(include_revoked=show_all)
    if not rows:
        print("No active grants." if not show_all else "No grants.")
        return 0
    print(f"{'grant':<11} {'client':<18} {'signed in':<16} {'from':<16} {'last used':<16} {'calls':>5} "
          f"{'access':>7} {'refresh':>7}  state")
    for g in rows:
        state = f"revoked ({g['revoke_reason']})" if g["revoked_at"] else "active"
        print(f"{g['id']:<11} {(g['client_name'] or '?')[:18]:<18} {_t(g['created_at']):<16} "
              f"{(g['created_ip'] or '-')[:16]:<16} {_t(g['last_used_at']):<16} {g['calls']:>5} "
              f"{_left(g['access_expires_at']):>7} {_left(g['refresh_expires_at']):>7}  {state}")
    return 0


def cmd_revoke(cfg, grant_id: str) -> int:
    st = _store(cfg)
    if not st.get_grant(grant_id):
        print(f"No grant {grant_id}. See: python -m hub.connector tokens --all")
        return 1
    if st.revoke_grant(grant_id, "revoked on the PC"):
        _audit(cfg).write("grant_revoked", grant=grant_id, by="cli")
        print(f"Revoked {grant_id}: its tokens no longer work. claude.ai will ask to reconnect.")
    else:
        print(f"{grant_id} was already revoked.")
    return 0


def cmd_revoke_all(cfg) -> int:
    ids = _store(cfg).revoke_all("revoked on the PC (all)")
    for gid in ids:
        _audit(cfg).write("grant_revoked", grant=gid, by="cli-all")
    print(f"Revoked {len(ids)} grant(s)." if ids else "No active grants.")
    return 0


def cmd_unlock(cfg) -> int:
    n = _store(cfg).clear_locks()
    _audit(cfg).write("unlocked", by="cli", locks=n)
    print(f"Cleared {n} lockout(s) and the failure counters.")
    return 0


def cmd_status(cfg) -> int:
    import httpx

    print(f"config      {cfg.path}")
    if cfg.public_url:
        print(f"listening   http://{cfg.host}:{cfg.port}  public {cfg.public_url}  (MCP URL {cfg.resource_url})")
    else:
        print(f"listening   http://{cfg.host}:{cfg.port}  public URL NOT SET (set public_url in connector.json)")
    try:
        r = httpx.get(f"http://127.0.0.1:{cfg.port}/healthz", timeout=3, trust_env=False)
        print(f"running     {'yes' if r.status_code == 200 else 'answers HTTP %d' % r.status_code}")
    except httpx.HTTPError:
        print("running     no (nothing on the port)")
    print(f"hub         {cfg.hub_base_url()}")
    print(f"ip filter   {', '.join(cfg.allowed_ip_ranges)}{' + loopback' if cfg.allow_loopback else ''}")
    st = _store(cfg)
    grants = st.list_grants()
    print(f"grants      {len(grants)} active" + (": " + ", ".join(g["id"] for g in grants[:10]) if grants else ""))
    locks = st.active_locks()
    print("lockouts    " + (", ".join(f"{lk['key']} until {_t(lk['until'])}" for lk in locks) if locks else "none"))
    ref = st.refused_summary()
    print(f"refused     {ref['total']} request(s) from outside Anthropic's ranges"
          + ("; top: " + ", ".join(f"{r['ip']} {r['path_group']} x{r['count']}" for r in ref["rows"][:5])
             if ref["rows"] else ""))
    recent = _audit(cfg).tail(8, "tool_call")
    if recent:
        print("recent calls:")
        for rec in recent:
            print(f"  {rec.get('ts')} {rec.get('grant')} {rec.get('tool')} {'ok' if rec.get('ok') else 'ERR'} "
                  f"{rec.get('ip') or ''}")
    undelivered = _audit(cfg).tail(5, "alert_local")
    if undelivered:
        print("alerts the hub could not take (no POST /api/alerts yet):")
        for rec in undelivered:
            print(f"  {rec.get('ts')} {rec.get('title')}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m hub.connector", description="Claude Hub connector for claude.ai")
    ap.add_argument("--config", help="connector.json to use")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    sub.add_parser("status")
    t = sub.add_parser("tokens")
    t.add_argument("--all", action="store_true", help="include revoked and expired grants")
    r = sub.add_parser("revoke")
    r.add_argument("grant_id")
    sub.add_parser("revoke-all")
    sub.add_parser("unlock")
    sub.add_parser("config")
    a = ap.parse_args(argv)

    cfg = cfgmod.load(a.config, create=(a.cmd == "serve"))
    if a.cmd == "serve":
        try:
            cfg.require_public_url()
        except cfgmod.ConnectorConfigError as e:
            print(str(e), file=sys.stderr)
            return 2
        from .app import serve
        serve(cfg)
        return 0
    if a.cmd == "status":
        return cmd_status(cfg)
    if a.cmd == "tokens":
        return cmd_tokens(cfg, a.all)
    if a.cmd == "revoke":
        return cmd_revoke(cfg, a.grant_id)
    if a.cmd == "revoke-all":
        return cmd_revoke_all(cfg)
    if a.cmd == "unlock":
        return cmd_unlock(cfg)
    if a.cmd == "config":
        print(json.dumps({"path": str(cfg.path), **cfg.to_json()}, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
