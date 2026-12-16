"""Every consumer of the roster says the same thing about every session.

The consumers: the phone app's API (GET /api/sessions), the session list tool (hub_sessions in
the stdio MCP server and in the connector), the digest, and the NEEDS YOU report. The rules:

* a session's state is one of four words: working, needs you (reason), idle, ended, and every
  consumer takes it from the same field (ui_state on the /api/sessions rows);
* a filtered or cut-off list says what it left out, and its counts add up over all accounts;
* a turn that ended is "turn ended", never "finished": only a session whose process is gone
  is "ended";
* NEEDS YOU lists exactly the sessions whose state is "needs you".

Two kinds of tests:

1. Unit tests of the wording functions with a few literal rows (always run).
2. With CLAUDE_HUB_LIVE=1: the same rules checked on the sessions of whoever runs the tests,
   read-only: conftest.live_hub fills a temp hub from their own Claude folders, this file puts
   the real server on a spare port over it and asks every consumer. There is no captured or
   invented dataset here; on a PC without Claude sessions these tests skip.
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import threading
import time
import types
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from hub import alerts, db, drive_reports as dr, state_words as sw  # noqa: E402
from hub import mcp_server as ms  # noqa: E402

STATE_FIELD = re.compile(r"^(working|idle|ended|needs you(?: \([^)]+\))?)$")
HEADER = re.compile(r"^(\d+) session\(s\) in the last (\d+) day\(s\), all accounts: (\d+) working, (\d+) needs? you, "
                    r"(\d+) idle, (\d+) ended \((\d+) with a running process\)\.$")
LEFT_OUT = re.compile(r"(\d+) (needs you|need you|working|idle|ended)")


def app_state(r):
    """hub/static/app.js stateOf(r): r.ui_state || (needs_attention ? needs_you : live ? idle : ended)."""
    return r.get("ui_state") or ("needs_you" if r.get("needs_attention") else "idle" if r.get("live") else "ended")


def session_lines(text):
    """{session id: its '- [...]' line} of a hub_sessions answer."""
    out = {}
    for ln in text.splitlines():
        m = re.search(r"\| session (\S+)$", ln)
        if ln.startswith("- [") and m:
            out[m.group(1)] = ln
    return out


def state_field(line):
    """The state part of a session line: '- [profile] title | STATE | process ...'."""
    return line.split(" | ")[1]


def own_words(text):
    """A tool answer without the lines that quote what a session wrote."""
    return "\n".join(ln for ln in text.splitlines() if not ln.startswith(("    last:", "    needs ")))


# --------------------------------------------------------------------------- a fake hub for the tools
class _Hub:
    def __init__(self, rows, alerts_rows=()):
        self.rows, self.alerts = rows, list(alerts_rows)

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/sessions":
            return httpx.Response(200, json=self.rows)
        if request.url.path == "/api/alerts":
            return httpx.Response(200, json=self.alerts)
        return httpx.Response(404, json={"error": "unknown"})


@pytest.fixture
def serve(tmp_path, monkeypatch):
    """Serve literal rows to hub/mcp_server.py over its real HTTP path (MockTransport)."""
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"api_token": "t", "port": 9}), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_HUB_CONFIG", str(cfg))
    monkeypatch.delenv("CLAUDE_HUB_URL", raising=False)
    monkeypatch.delenv("CLAUDE_HUB_TOKEN", raising=False)
    state = {}
    real_client = httpx.AsyncClient

    def client(*a, **kw):
        kw["transport"] = httpx.MockTransport(state["hub"].handler)
        return real_client(*a, **kw)

    monkeypatch.setattr(ms.httpx, "AsyncClient", client)

    def use(rows, alerts_rows=()):
        state["hub"] = _Hub(rows, alerts_rows)
    return use


def mcp_call(name, args):
    res = asyncio.run(ms.mcp.call_tool(name, args))
    return "\n".join(c.text for c in res.content if getattr(c, "text", None))


def _connector(tmp_path, hub_api):
    from hub.connector import tools as ct
    from hub.connector.audit import Audit
    from hub.connector.config import ConnectorConfig
    from hub.connector.store import Store
    cfg = ConnectorConfig(data_dir=tmp_path, db_path=tmp_path / "c.db", audit_log=tmp_path / "a.jsonl")
    return ct.build(cfg, Store(tmp_path / "c.db"), Audit(tmp_path / "a.jsonl"), hub_api)


def connector_call(tmp_path, rows, name, args, alerts_rows=()):
    from hub.connector.hubapi import HubAPI
    (tmp_path / "hubcfg.json").write_text(json.dumps({"api_token": "t"}), encoding="utf-8")
    hub = HubAPI("http://hub.test", tmp_path / "hubcfg.json",
                 transport=httpx.MockTransport(_Hub(rows, alerts_rows).handler))
    res = asyncio.run(_connector(tmp_path, hub).call_tool(name, args))
    return "\n".join(c.text for c in res.content if getattr(c, "text", None))


# =========================================================================== 1. unit tests, literal rows
def _row(profile, n, state=None, **kw):
    """One /api/sessions row with just the fields the wording reads."""
    r = {"profile": profile, "session_id": "%08d-0000-4000-8000-000000000000" % n, "title": "session %d" % n,
         "cwd": r"C:\work\demo", "live": state in ("working", "idle", "needs_you"),
         "last_activity": "2026-01-0%dT10:00:00Z" % n}
    if state:
        r["ui_state"] = state
    r.update(kw)
    return r


ROWS = [
    _row("team", 1, "working"),
    _row("team", 2, "needs_you", ui_reason="permission_prompt", attention_detail="wants to run a command"),
    _row("personal", 3, "idle"),
    _row("personal", 4, "ended"),
    _row("team", 5, "needs_you", live=False, parked=True, ui_reason="blocked"),    # a parked background job
]


def test_state_words_for_single_rows():
    assert [sw.state_text(r) for r in ROWS] == ["working", "needs you (permission prompt)", "idle", "ended",
                                                "needs you (job blocked on you)"]
    assert [sw.process_text(r) for r in ROWS] == ["process running", "process running", "process running",
                                                  "process gone (resumable)", "parked, no process (resumes when you reply)"]
    assert sw.reason_of(ROWS[0]) is None and sw.reason_of(ROWS[1]) == "permission prompt"
    # a row from a hub that has no ui_state yet: derived, never invented
    assert sw.state_of({"live": True, "status": "busy"}) == "working"
    assert sw.state_of({"live": True, "status": "idle", "needs_attention": True}) == "needs_you"
    assert sw.state_of({"live": False, "status": "busy"}) == "ended"          # no process: ended, whatever it said
    # the canonical field wins over everything else on the row
    assert sw.state_of({"ui_state": "working", "live": True, "needs_attention": True, "status": "waiting"}) == "working"
    assert all(sw.state_of(r) == app_state(r) for r in ROWS)                  # the app's rule is the same


def test_a_turn_that_ended_is_not_a_session_that_finished():
    assert sw.alert_title("long_turn_done", "Finished after 23 min") == "Long turn ended after 23 min"
    assert sw.alert_title("long_turn_done", "") == "Long turn ended"
    assert sw.alert_title("stop_failure", "Turn failed") == "Turn failed"      # other kinds are left alone
    assert "turn that ended is not a session" in sw.LEGEND and "finished" not in sw.LEGEND.lower()


def test_session_list_accounts_for_every_row():
    text = sw.format_session_list(ROWS, 7, profiles=["default", "personal", "team"])
    head = text.splitlines()
    assert head[0] == "5 session(s) in the last 7 day(s), all accounts: 1 working, 2 need you, 1 idle, 1 ended " \
                      "(3 with a running process)."
    assert head[1] == "Open (not ended) per account: default 0, personal 1, team 3."     # configured ids, zeros too
    assert sw.format_session_list(ROWS, 7).splitlines()[1] == "Open (not ended) per account: personal 1, team 3."
    order = [state_field(ln) for ln in session_lines(text).values()]      # needs you first (newest first), then ...
    assert order == ["needs you (job blocked on you)", "needs you (permission prompt)", "working", "idle", "ended"]
    # a filter keeps the all-account header and says what it left out, open ones by id
    text = sw.format_session_list(ROWS, 7, live_only=True)
    assert text.splitlines()[0] == head[0]
    assert "Filter live_only (process running): 3 match. Not shown because of the filter: 2 " \
           "(1 needs you (team 00000005), 1 ended)." in text
    assert len(session_lines(text)) == 3
    text = sw.format_session_list(ROWS, 7, profile="personal", needs_attention_only=True)
    assert "Filter account personal + needs_attention_only (needs you): 0 match." in text
    assert text.endswith("Nothing matches the filter.") and "5 (2 need you (team 00000005, team 00000002)" in text
    # so does a limit, and so does the size cap
    text = sw.format_session_list(ROWS, 7, limit=2)
    assert len(session_lines(text)) == 2
    assert text.endswith("… 3 more not shown (raise `limit` or filter): 1 working (team 00000001), 1 idle "
                         "(personal 00000003), 1 ended.")
    text = sw.format_session_list(ROWS, 7, limit=50, max_chars=700)
    shown = len(session_lines(text))
    more = re.search(r"… (\d+) more not shown", text)
    assert 1 <= shown < 5 and more and shown + int(more.group(1)) == 5
    assert sw.format_session_list([], 7) == "No sessions in the last 7 day(s), on any account."


def test_both_session_list_tools_print_the_same_state(serve, tmp_path):
    serve(ROWS)
    mcp = session_lines(mcp_call("hub_sessions", {"days": 7, "limit": 50}))
    con = session_lines(connector_call(tmp_path, ROWS, "hub_sessions", {"days": 7, "limit": 50}))
    assert len(mcp) == len(con) == len(ROWS)
    for r in ROWS:
        assert state_field(mcp[r["session_id"]]) == state_field(con[r["session_id"]]) == sw.state_text(r)
        assert STATE_FIELD.match(state_field(mcp[r["session_id"]]))
        if not r["live"]:
            assert "process running" not in mcp[r["session_id"]]
    out = mcp_call("hub_sessions", {"needs_attention_only": True})
    assert set(session_lines(out)) == {r["session_id"] for r in ROWS if app_state(r) == "needs_you"}
    own = own_words(mcp_call("hub_sessions", {"live_only": True}))
    assert "exited" not in own and "finished" not in own.lower()


def test_alert_tools_say_turn_ended_not_finished(serve, tmp_path):
    al = [{"id": 73, "ts": "2026-01-02T10:25:00Z", "profile": "team", "session_id": ROWS[0]["session_id"],
           "kind": "long_turn_done", "needs_user": False, "title": "Finished after 23 min", "detail": "all steps ran"}]
    serve(ROWS, al)
    out = mcp_call("hub_alerts", {"unread_only": False, "limit": 100})
    con = connector_call(tmp_path, ROWS, "hub_alerts", {"unread_only": False, "limit": 100}, al)
    for text in (out, con):
        line = [ln for ln in text.splitlines() if ln.startswith("- #73 ")][0]
        assert "long_turn_done" in line and "Long turn ended after 23 min - all steps ran" in line
        assert "Finished after" not in text


def test_digest_and_reports_say_turn_ended(tmp_path):
    """One live session with a long turn that ended: the digest and both report files call it a turn."""
    from datetime import datetime, timezone
    conn = db.open_db(tmp_path / "hub.duckdb")
    sid = ROWS[0]["session_id"]
    conn.execute("INSERT INTO roster(profile, session_id, pid, live, kind, status, source, seen_at) "
                 "VALUES ('team', ?, 4242, TRUE, 'interactive', 'busy', 'file', (now() AT TIME ZONE 'UTC'))", [sid])
    alerts.add_alert(conn, "team", sid, "long_turn_done", False, "Finished after 23 min", "all steps ran")
    text = alerts.digest(conn, since="1h", profiles=["team"])
    assert "turn ended" in text and "Long turn ended after 23 min - all steps ran" in text
    assert "Finished after" not in text and "\n    finished " not in text
    assert "[working]" in text                               # the session itself is still open
    tz = datetime.now().astimezone().tzinfo                  # the PC's own zone
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    to_local = lambda d: d.replace(tzinfo=timezone.utc).astimezone(tz) if d else d  # noqa: E731
    items, _ = dr.needs_you_items(conn, now)
    assert items == []                                       # a turn that ended needs nobody
    hourly = dr.hourly_report(conn, now, to_local(now), to_local, items)
    daily = dr.daily_report(conn, now, to_local(now), to_local, items)
    assert "- Turns ended:" in hourly and "Sessions ended (process exited): 0" in hourly
    assert "- Long turns ended:" in daily
    for text in (hourly, daily):
        assert "Finished after" not in text and "long task" not in text and "\n    finished " not in text
    conn.close()


def test_app_uses_the_same_state_and_reason_words():
    js = (ROOT / "hub" / "static" / "app.js").read_text(encoding="utf-8")
    m = re.search(r"const REASON = \{(.*?)\};", js, re.S)
    pairs = dict(re.findall(r"(\w+): '([^']*)'", m.group(1)))
    for k, v in pairs.items():
        assert sw.REASONS[k] == v, k
    for k in ("permission_prompt", "elicitation_dialog", "agent_needs_input", "question", "blocked", "waiting",
              "stop_failure", "desktop_blocked"):
        assert k in pairs and k in sw.REASONS
    assert "stateOf = (r) => r.ui_state ||" in js
    assert "long_turn_done: 'Long turn ended'" in js and "Finished a long turn" not in js
    # an idle row's note ("holds task #49") on the list card and in the session header
    assert "esc(r.ui_note)" in js and "esc(s.ui_note)" in js


# =========================================================================== 2. CLAUDE_HUB_LIVE=1
# The same rules on the sessions of whoever runs the tests. Nothing below knows what those
# sessions are: every check is a rule that has to hold for any data.

PROCESS_TEXTS = ("process running", "parked, no process (resumes when you reply)", "process gone (resumable)",
                 "process gone")


@pytest.fixture(scope="module")
def live(live_hub, tmp_path_factory):
    """The real server (uvicorn in a thread) on a spare port over conftest.live_hub: a temp hub DB
    filled read-only from the runner's own Claude folders, then left alone. Every consumer is asked
    the way its real user asks: the app over HTTP with the token, the tools through their own HTTP
    clients. No route that acts on a session is called."""
    import uvicorn
    from conftest import free_port
    from test_server_fakes import FakeCapacity, FakeConfig, FakeIngest, FakeMessaging

    from hub import board, roster, search, server
    cfg = live_hub.cfg
    lib = types.SimpleNamespace(config=FakeConfig(cfg), roster=roster, alerts=alerts, board=board, search=search,
                                capacity=FakeCapacity(), messaging=FakeMessaging(), ingest=FakeIngest(),
                                db=types.SimpleNamespace())
    hub = server.Hub(cfg, live_hub.conn.cursor(), lib, ingest=False, roster=False, drive=False, jobs=False)
    port = free_port()
    srv = uvicorn.Server(uvicorn.Config(server.create_app(hub, background=False), host="127.0.0.1", port=port,
                                        log_level="warning", lifespan="on"))
    t = threading.Thread(target=srv.run, name="live-consumers-hub", daemon=True)
    t.start()
    deadline = time.time() + 20
    while not srv.started and time.time() < deadline:
        time.sleep(0.05)
    if not srv.started:
        pytest.fail("the temp hub did not start")
    d = tmp_path_factory.mktemp("live-consumers")
    cfg_file = d / "config.json"        # what the MCP server and the connector read: token, port, the profiles
    cfg_file.write_text(json.dumps({"api_token": cfg.api_token, "port": port, "permission_mode": cfg.permission_mode,
                                    "profiles": [p.to_json() for p in cfg.profiles]}), encoding="utf-8")
    url = "http://127.0.0.1:%d" % port
    http = httpx.Client(base_url=url, headers={"Authorization": "Bearer " + cfg.api_token}, timeout=120,
                        trust_env=False)
    yield types.SimpleNamespace(url=url, cfg=cfg, cfg_file=cfg_file, http=http, conn=live_hub.conn, dir=d)
    http.close()
    srv.should_exit = True
    t.join(15)


@pytest.fixture
def live_tools(live, monkeypatch):
    """Point hub/mcp_server.py at the temp hub (its config.json), and give a connector over it."""
    from hub.connector.hubapi import HubAPI
    monkeypatch.setenv("CLAUDE_HUB_CONFIG", str(live.cfg_file))
    monkeypatch.delenv("CLAUDE_HUB_URL", raising=False)
    monkeypatch.delenv("CLAUDE_HUB_TOKEN", raising=False)
    made = {}

    def connector(name, args):
        if "mcp" not in made:
            sub = live.dir / ("connector-%d" % time.monotonic_ns())
            sub.mkdir()
            made["mcp"] = _connector(sub, HubAPI(live.url, live.cfg_file))
        # the connector's tools name the account argument `account` (the stdio server's: `profile`);
        # an argument a tool doesn't have is dropped silently, so pass the connector its own name
        args = {("account" if k == "profile" else k): v for k, v in args.items()}
        res = asyncio.run(made["mcp"].call_tool(name, args))
        return "\n".join(c.text for c in res.content if getattr(c, "text", None))
    return types.SimpleNamespace(mcp=mcp_call, connector=connector)


def _api_rows(live, days=7):
    r = live.http.get("/api/sessions", params={"days": days})
    assert r.status_code == 200, r.text
    return r.json()


def _more(text):
    """(how many rows the limit / size cap left out, the per-state text) of a session list."""
    m = re.search(r"^… (\d+) more not shown \(raise `limit` or filter\): ([^\n]*)\.$", text, re.M)
    return (int(m.group(1)), m.group(2)) if m else (0, "")


def _state_numbers(text):
    """Sum of the per-state numbers in a 'not shown' text ('3 need you (ids), 82 ended' -> 85)."""
    return sum(int(n) for n, _ in LEFT_OUT.findall(re.sub(r"\([^()]*\)", "", text)))


def test_live_states_are_the_four_words(live, live_tools):
    rows = _api_rows(live)
    assert rows                                              # live_hub skips when the PC has no sessions
    for r in rows:
        assert r.get("ui_state") in sw.STATES, r.get("session_id")       # the app never has to guess
        assert app_state(r) == sw.state_of(r) and STATE_FIELD.match(sw.state_text(r))
        if r["ui_state"] in ("working", "idle"):
            assert r.get("live"), r.get("session_id")        # those two need a running process
        if not r.get("live"):                                # no process: ended, or a parked job that waits
            assert r["ui_state"] == "ended" or (r["ui_state"] == "needs_you" and r.get("parked")), r.get("session_id")
        if r["ui_state"] != "needs_you":
            assert sw.reason_of(r) is None
    for call in (live_tools.mcp, live_tools.connector):
        text = call("hub_sessions", {"days": 7, "limit": 100000})
        lines = session_lines(text)
        assert lines
        for sid, line in lines.items():
            fields = line.split(" | ")
            assert STATE_FIELD.match(fields[1]), line
            assert fields[2] in PROCESS_TEXTS, line
        # the tool's own lines (header, legend, filters) never call a session exited or finished
        own = [ln for ln in text.splitlines() if not ln.startswith(("- [", "    "))]
        assert own and not any("exited" in ln or "finished" in ln.lower() for ln in own)


def test_live_every_consumer_reports_the_same_state(live, live_tools):
    rows = _api_rows(live)
    by = {(r["profile"], r["session_id"]): r for r in rows}
    assert len(by) == len(rows)
    # the two session list tools, line by line
    for call in (live_tools.mcp, live_tools.connector):
        lines = session_lines(call("hub_sessions", {"days": 7, "limit": 100000}))
        assert lines
        for sid, line in lines.items():
            prof = line[3:line.index("]")]
            r = by[(prof, sid)]
            assert state_field(line) == sw.state_text(r), line
            assert line.split(" | ")[2] == sw.process_text(r), line
    # the NEEDS YOU report: the same state text for each session it lists
    items, _ = dr.needs_you_items(live.conn.cursor(), labels=dr.profile_labels(live.cfg))
    for i in items:
        if i["key"].startswith("session:"):
            _, prof, sid = i["key"].split(":", 2)
            r = by[(prof, sid)]
            assert i["state"] == "%s, %s" % (sw.state_text(r), sw.process_text(r)), i
    # the digest: its counts are the list's counts, and each session it shows carries the same word
    wide = _api_rows(live, days=8)                           # a 7-day digest looks at 8 days of sessions
    text = live.http.get("/api/digest", params={"since": "7d"}).text
    now_line = [ln for ln in text.splitlines() if ln.startswith("SESSIONS NOW, all accounts:")]
    if now_line:
        c = sw.counts(wide)
        assert sw.counts_text(c) in now_line[0]
        assert sw.open_by_profile_text(c, [p.id for p in live.cfg.profiles]) in now_line[0]
    names: dict = {}
    for r in wide:
        name = alerts._line(r.get("title") or r.get("name") or (r["session_id"] or "?")[:8], 90)
        names.setdefault((r["profile"], name), []).append(r)
    prof, checked = None, 0
    for ln in text.splitlines():
        m = re.match(r"^== (.+) ==$", ln)
        if m:
            prof = m.group(1)
            continue
        m = re.match(r"^\* (.*) \[([^\[\]]+)\]$", ln)
        if m and prof:
            assert STATE_FIELD.match(m.group(2)), ln
            same = names.get((prof, m.group(1))) or []
            if len(same) == 1:                               # a title that names one session only
                assert m.group(2) == sw.state_text(same[0]), ln
                checked += 1
    assert checked or not now_line or not any(ln.startswith("* ") for ln in text.splitlines())


def test_live_filtered_and_cut_off_lists_add_up(live, live_tools):
    rows = _api_rows(live)
    n = len(rows)
    c = sw.counts(rows)
    ids = [p.id for p in live.cfg.profiles]

    def check_header(text):
        m = HEADER.match(text.splitlines()[0])
        assert m, text.splitlines()[0]
        total, _, working, needs, idle, ended, running = map(int, m.groups())
        assert total == n == working + needs + idle + ended           # all accounts, whatever the filter
        assert (working, needs, idle, ended) == tuple(c["by_state"][s] for s in ("working", "needs_you", "idle", "ended"))
        assert running == sum(1 for r in rows if r.get("live"))
        per = text.splitlines()[1]
        assert per.startswith("Open (not ended) per account: ") and per.endswith(".")
        pairs = dict(re.findall(r"(?:: |, )(\S+) (\d+)", per))
        assert sum(int(v) for v in pairs.values()) == n - ended
        for p in ids:                                                 # every configured account, zeros too
            assert int(pairs[p]) == c["open_by_profile"].get(p, 0), (p, per)

    def keep(r, args):
        return ((not args.get("profile") or r["profile"] == args["profile"])
                and (not args.get("live_only") or bool(r.get("live")))
                and (not args.get("needs_attention_only") or app_state(r) == "needs_you"))

    filters = [{}, {"live_only": True}, {"needs_attention_only": True}] + [{"profile": p} for p in ids] \
        + [{"profile": ids[0], "live_only": True}]
    for call in (live_tools.mcp, live_tools.connector):
        for args in filters:
            text = call("hub_sessions", {"days": 7, "limit": 100000, **args})
            check_header(text)
            match = [r for r in rows if keep(r, args)]
            lines = session_lines(text)
            assert set(lines) <= {r["session_id"] for r in match}, args
            m = re.search(r"^Filter [^\n]*?: (\d+) match\.(?: Not shown because of the filter: (\d+) \(([^\n]*)\)\.)?$",
                          text, re.M)
            if args:
                assert m and int(m.group(1)) == len(match), (args, m)
                left = [r for r in rows if not keep(r, args)]
                if left:
                    assert int(m.group(2)) == len(left) and _state_numbers(m.group(3)) == len(left), args
                    for st in ("working", "needs_you", "idle"):          # open ones are named, up to 12 a state
                        for r in [x for x in sw.sort_rows(left) if app_state(x) == st][:12]:
                            assert "%s %s" % (r["profile"], r["session_id"][:8]) in m.group(3), (args, r["session_id"])
                else:
                    assert m.group(2) is None
            else:
                assert m is None
            rest, per_state = _more(text)
            assert len(lines) + rest == len(match), args                 # nothing dropped silently
            if rest:
                assert _state_numbers(per_state) == rest
        # an explicit limit
        text = call("hub_sessions", {"days": 7, "limit": 1})
        check_header(text)
        rest, per_state = _more(text)
        assert len(session_lines(text)) == 1 and rest == n - 1 and _state_numbers(per_state) == rest
    # both tools print the same two header lines
    a = live_tools.mcp("hub_sessions", {"days": 7, "limit": 1}).splitlines()[:2]
    b = live_tools.connector("hub_sessions", {"days": 7, "limit": 1}).splitlines()[:2]
    assert a == b


def test_live_a_turn_that_ended_is_never_called_finished(live, live_tools):
    conn = live.conn.cursor()
    from datetime import datetime, timezone
    tz = datetime.now().astimezone().tzinfo                  # the PC's own zone
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    to_local = lambda d: d.replace(tzinfo=timezone.utc).astimezone(tz) if d else d  # noqa: E731
    items, notes = dr.needs_you_items(conn)
    texts = {
        "digest 1h": live.http.get("/api/digest", params={"since": "1h"}).text,
        "digest 7d": live.http.get("/api/digest", params={"since": "7d"}).text,
        "hourly": dr.hourly_report(conn, now, to_local(now), to_local, items),
        "daily": dr.daily_report(conn, now, to_local(now), to_local, items),
        "alerts tool": live_tools.mcp("hub_alerts", {"unread_only": False, "limit": 500}),
        "alerts connector": live_tools.connector("hub_alerts", {"unread_only": False, "limit": 500}),
    }
    for name, text in texts.items():
        for ln in text.splitlines():
            # the hub's own event lines (not the lines that quote a session's title or last words)
            if re.match(r"^\s+(turn ended|note|finished) \d\d:\d\d", ln) or ln.startswith("- #"):
                assert not re.search(r"(?i)\bfinished after\b", ln), (name, ln)
            assert not ln.startswith("    finished "), (name, ln)
    assert "- Finished:" not in texts["hourly"] and "- Long tasks finished:" not in texts["daily"]
    assert "- Turns ended:" in texts["hourly"] and "Sessions ended (process exited):" in texts["hourly"]


def test_live_needs_you_lists_exactly_the_needs_you_sessions(live, live_tools):
    rows = _api_rows(live)
    want = {(r["profile"], r["session_id"]) for r in rows if app_state(r) == "needs_you"}
    # the tools' filter
    for call in (live_tools.mcp, live_tools.connector):
        text = call("hub_sessions", {"days": 7, "needs_attention_only": True, "limit": 100000})
        lines = session_lines(text)
        got = {(line[3:line.index("]")], sid) for sid, line in lines.items()}
        assert got <= want and len(got) + _more(text)[0] == len(want)
        assert all(state_field(line).startswith("needs you") for line in lines.values())
    # the NEEDS YOU report (a temp hub has no alerts of its own, so every session item is one of these)
    items, _ = dr.needs_you_items(live.conn.cursor(), labels=dr.profile_labels(live.cfg))
    listed = {tuple(i["key"].split(":", 2)[1:]) for i in items if i["key"].startswith("session:")}
    assert listed == want
    for i in items:
        if i["group"] == "session":
            assert i["state"].startswith("needs you"), i
            assert i["account"] and i["session"] and i["needs"]
    # the app's API is the list both come from: its own count is the same
    assert sum(1 for r in rows if r.get("ui_state") == "needs_you") == len(want)
    # the digest counts as many things that need the user as its own window has needs-you sessions
    wide = _api_rows(live, days=8)
    text = live.http.get("/api/digest", params={"since": "7d"}).text
    m = re.search(r"^NEEDS YOU: (\d+) item", text, re.M)
    assert (int(m.group(1)) if m else 0) == sum(1 for r in wide if app_state(r) == "needs_you")


def test_live_the_app_gets_every_account_from_the_api(live):
    """The app groups sessions by GET /api/profiles and offers GET /api/dispatch's accounts."""
    profs = live.http.get("/api/profiles").json()
    assert [p["id"] for p in profs] == [p.id for p in live.cfg.profiles]
    for p in profs:
        assert set(p) >= {"id", "account", "label", "alias", "config_dir", "dispatch", "chrome", "logged_in"}
    rows = _api_rows(live)
    assert {r["profile"] for r in rows} <= {p["id"] for p in profs}
    info = live.http.get("/api/dispatch").json()
    assert [p["id"] for p in info["profiles"]] == [p["id"] for p in profs if p["dispatch"]]
    assert info["permission_mode"] in ("auto", "bypassPermissions")
