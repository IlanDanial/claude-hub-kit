"""The connector's read tools against a real hub server, opt-in (CLAUDE_HUB_LIVE=1), read-only.

The hub is a TEMP one that these tests start themselves: test_consumers_state.py's `live`
fixture puts the real server (uvicorn in a thread, the real roster/alerts/board/search code) on
a spare port over conftest.live_hub, a temp hub DB filled read-only from the Claude folders of
whoever runs the tests. No hub that happens to be running on this PC is asked, and nothing is
read from the real hub data dir.

The connector is a real local one (test_connector.py's `start`: TEST passcode config, temp
connector.db and log) whose hub client finds the temp hub the way it finds a real one: the
api_token and port in the hub's config.json (hub_url left empty). Only read tools run, plus a
dispatch that the connector itself refuses (the temp hub's profiles all have dispatch=false);
connector alerts are not sent, so the temp hub DB stays as the other live tests expect it.
Skipped without CLAUDE_HUB_LIVE=1 or when the PC has no Claude sessions.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from test_connector import (  # noqa: F401 - fixtures
    ANTHROPIC_IP, call, list_tools, login, start, stub, test_hub_dir, xff,
)
from test_consumers_state import live  # noqa: F401 - fixture: the temp hub on a spare port

from hub.connector.tools import TOOL_NAMES


@pytest.fixture
def conn_live(live, start):  # noqa: F811 - pytest fixtures
    conn = start(hub_url=None, hub_config_path=str(live.cfg_file))
    assert conn.c.hub.base_url == live.url               # the port came from the hub's config.json

    async def no_alert(*a, **k):        # keep the shared temp hub DB free of connector alerts
        return False
    conn.c.hub.post_alert = no_alert
    s = login(conn)
    rows = live.http.get("/api/sessions", params={"days": 7}).json()
    return conn, s, rows, live


def test_live_accounts_come_from_the_hub(conn_live):
    conn, s, _, live = conn_live
    ids = [p.id for p in live.cfg.profiles]
    assert conn.c.accounts.known == ids
    assert conn.c.accounts.allowed == [p.id for p in live.cfg.profiles if p.dispatch]   # none in the temp hub
    tools = list_tools(conn, s["access"])
    assert set(tools) == set(TOOL_NAMES)
    assert ("profile: " if len(ids) == 1 else "profiles: ") + ", ".join(ids) in tools["hub_sessions"].description
    assert "none yet: no account has dispatch enabled" in tools["hub_dispatch"].description
    # refused by the connector itself, with the generic text; nothing is posted to the hub
    res, text = call(conn, s["access"], "hub_dispatch", {"account": ids[0], "cwd": r"C:\Users\alex\Code\x",
                                                         "prompt": "p"})
    assert res.is_error and f"account '{ids[0]}' is not set up for dispatch" in text
    assert "No account is set up for dispatch right now" in text


def test_live_read_tools(conn_live):
    conn, s, rows, live = conn_live
    tok = s["access"]
    res, text = call(conn, tok, "hub_digest", {"since": "6h"})
    assert not res.is_error and text.strip(), text
    res, text = call(conn, tok, "hub_sessions", {"days": 7, "limit": 5})
    assert not res.is_error and "session(s)" in text, text
    if rows:
        assert any(r["session_id"] in text for r in rows)
    res, text = call(conn, tok, "hub_alerts", {"unread_only": False, "limit": 5})
    assert not res.is_error and ("alert(s)" in text or "No alerts" in text), text
    res, text = call(conn, tok, "hub_search", {"query": "test", "limit": 3})
    assert not res.is_error and ("match(es)" in text or "No matches" in text), text
    res, text = call(conn, tok, "hub_board", {})
    assert not res.is_error and "Coordination board" in text and f"duet label:duet-{s['grant']}" in text, text
    res, text = call(conn, tok, "hub_capacity", {})
    assert not res.is_error and text.startswith("Capacity: "), text
    with_text = [r for r in rows if r.get("has_transcript", True)]
    if with_text:
        r = with_text[0]
        res, text = call(conn, tok, "hub_transcript", {"account": r["profile"], "session_id": r["session_id"],
                                                       "limit": 3})
        assert not res.is_error and r["session_id"] in text, text
    res, text = call(conn, tok, "hub_jobs", {"limit": 3})        # the temp hub runs no queue: an answer or a reason
    assert not res.is_error or "queue" in text, text
    calls = [json.loads(x) for x in Path(conn.cfg.audit_log).read_text(encoding="utf-8").splitlines()]
    calls = [c for c in calls if c["event"] == "tool_call"]
    assert len(calls) >= 7 and all(c["grant"] == s["grant"] and c["ip"] == ANTHROPIC_IP for c in calls)


def test_live_legacy_initialize_handshake(conn_live):
    """claude.ai may use the classic initialize handshake: the stateless JSON server answers it."""
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client

    conn, s, _, _ = conn_live

    async def go():
        headers = {**xff(ANTHROPIC_IP), "Authorization": f"Bearer {s['access']}"}
        async with create_mcp_http_client(headers=headers) as http:
            async with Client(streamable_http_client(conn.base + "/mcp", http_client=http), mode="legacy") as c:
                tools = await c.list_tools()
                res = await c.call_tool("hub_capacity", {})
                return c.session.protocol_version, tools, res

    version, tools, res = asyncio.run(go())
    assert version and len(tools.tools) == len(TOOL_NAMES)
    assert not res.is_error and res.content[0].text.startswith("Capacity: ")
