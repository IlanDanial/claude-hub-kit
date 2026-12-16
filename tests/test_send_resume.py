"""A hub send to a session that isn't running resumes it the way hub_resume does (hub.dispatch.resume:
a live background session in the mode sessions get: bypass with the Duet guard's settings file, or
auto), never the old headless `claude -p --resume ...`. Also: who the callers say they are
(hub_send, hub_resume, the CLI), the stamped continue text of the job queue, and the wording that
describes all this.

`claude` is replaced by test_dispatch's recorder (`acct`); the HTTP side runs over the stubs. No
real session is started, resumed or messaged."""
from __future__ import annotations

import asyncio
import types
import uuid
from pathlib import Path

import pytest
import test_ops_mcp as mcp_tests
from test_data_roster_messaging import _roster_row
from test_data_support import open_db
from test_dispatch import _job, _transcript, acct, guard, no_guard  # noqa: F401 - fixtures
from test_ops_mcp import call, hub as fake_hub  # noqa: F401 - fixture
from test_server_dispatch_stubs import BROKEN_SID, BUSY_SID, STUB_SID, dispatch_server  # noqa: F401 - fixture

from hub import dispatch, jobs, messaging, stamp
from hub import mcp_server as ms

LIVE_SID = "11111111-aaaa-bbbb-cccc-000000000001"
CALLER = "aaaabbbb-0000-4000-8000-00000000cafe"
UI = stamp.UI_LINE
UNKNOWN = stamp.UNKNOWN_LINE


@pytest.fixture
def ended(acct, tmp_path, monkeypatch):  # noqa: F811
    """An ended team session (roster row + transcript) in the temp accounts of `acct`."""
    monkeypatch.setattr(messaging, "_cfg", lambda cfg=None: acct.cfg)
    conn = open_db(tmp_path)
    sid = str(uuid.uuid4())
    _roster_row(conn, "team", sid, 999_999, False)
    conn.execute("UPDATE roster SET cwd = ?", [acct.cwd])
    _transcript(acct.prof("team"), sid, acct.cwd)
    return types.SimpleNamespace(conn=conn, sid=sid, acct=acct)


# ----------------------------------------------------------------- messaging.send -> dispatch.resume

def test_send_to_an_ended_session_resumes_it_live_in_bypass(ended, guard):  # noqa: F811
    a = ended.acct
    text = UI + "\nkeep going"
    a.replies.append((0, "backgrounded \u00b7 " + ended.sid[:8]))
    res = messaging.send(ended.conn, "team", ended.sid, text)
    assert a.calls[-1] == {"profile": "team", "cwd": a.cwd,
                           "args": ["--bg", "--resume", ended.sid, "--permission-mode", "bypassPermissions",
                                    "--settings", guard, text]}
    assert a.spawned == []                                   # no `claude -p ... --permission-mode auto`
    assert res["ok"] and res["via"] == "resume" and res["mode"] == "live" and res["session_id"] == ended.sid
    assert "live" in res["detail"] and "bypass" in res["detail"]
    assert res["permission_mode"] == "bypassPermissions" and res["mode_note"] is None


def test_send_without_the_guard_resumes_in_auto_and_says_why(ended, no_guard):  # noqa: F811
    """config.json asks for bypass, but the Duet guard is not installed: the hub never starts or
    resumes a session in bypass mode without it."""
    a = ended.acct
    a.replies.append((0, "backgrounded · " + ended.sid[:8]))
    res = messaging.send(ended.conn, "team", ended.sid, "keep going")
    assert a.calls[-1]["args"] == ["--bg", "--resume", ended.sid, "--permission-mode", "auto", "keep going"]
    assert res["ok"] and res["permission_mode"] == "auto" and "guard" in res["mode_note"]


def test_send_in_the_careful_preset_resumes_in_auto(ended, guard):  # noqa: F811
    a = ended.acct
    a.cfg.permission_mode = "auto"
    a.replies.append((0, "backgrounded · " + ended.sid[:8]))
    res = messaging.send(ended.conn, "team", ended.sid, "keep going")
    assert a.calls[-1]["args"] == ["--bg", "--resume", ended.sid, "--permission-mode", "auto", "keep going"]
    assert res["ok"] and res["permission_mode"] == "auto" and res["mode_note"] is None


def test_send_to_an_ended_background_session_wakes_it_with_its_own_flags(ended, guard):  # noqa: F811
    a = ended.acct
    _job(a.prof("team"), ended.sid, ["--permission-mode", "bypassPermissions", "--settings", guard])
    a.replies.append((0, "backgrounded \u00b7 " + ended.sid[:8]))
    res = messaging.send(ended.conn, "team", ended.sid, "next")
    assert a.calls[-1]["args"] == ["--bg", "--resume", ended.sid, "next"] and res["ok"] and res["same_id"]


def test_send_reports_a_copy_under_a_new_id(ended, no_guard):  # noqa: F811
    a = ended.acct
    new = str(uuid.uuid4())
    _job(a.prof("team"), ended.sid, ["--permission-mode", "auto"])
    _job(a.prof("team"), new, [])
    a.replies.append((0, "started a copy as %s\nbackgrounded \u00b7 %s" % (new[:8], new[:8])))
    res = messaging.send(ended.conn, "team", ended.sid, "next")
    assert res["ok"] and res["via"] == "resume" and res["session_id"] == new and res["same_id"] is False
    assert new in res["detail"]


def test_send_to_an_ended_session_reports_refusals_and_failures(ended, no_guard):  # noqa: F811
    a = ended.acct
    a.replies.append((1, "some error from claude"))
    res = messaging.send(ended.conn, "team", ended.sid, "x")
    assert (res["ok"], res["via"], res["mode"], res["session_id"]) == (False, "resume", None, None)
    assert "some error" in res["detail"]
    gone = str(uuid.uuid4())                                 # in the roster, but no saved conversation
    _roster_row(ended.conn, "client", gone, 999_998, False)
    res = messaging.send(ended.conn, "client", gone, "x")
    assert res["ok"] is False and res["via"] == "resume" and "no saved conversation" in res["detail"]
    off = str(uuid.uuid4())                                  # an account the hub may not dispatch to
    _roster_row(ended.conn, "viewer", off, 999_997, False)
    res = messaging.send(ended.conn, "viewer", off, "x")
    assert res["ok"] is False and res["via"] == "resume" and "dispatch" in res["detail"]
    assert len(a.calls) == 1 and a.spawned == []


def test_send_in_an_untrusted_folder_falls_back_like_resume_does(ended, guard):  # noqa: F811
    a = ended.acct
    a.replies.append((1, "Workspace not trusted. Run `claude` in X once and accept the trust prompt."))
    res = messaging.send(ended.conn, "team", ended.sid, "continue please")
    assert res["ok"] and res["via"] == "resume" and res["mode"] == "headless"
    assert a.spawned[-1]["args"] == ["-p", "--resume", ended.sid, "--permission-mode", "bypassPermissions",
                                     "--settings", guard, "continue please"]      # bypass + guard, not auto
    assert "headless" in res["detail"]


def test_the_old_headless_auto_resume_is_gone():
    assert not hasattr(messaging, "resume")
    assert "claude -p --resume" not in (messaging.__doc__ or "")


# ----------------------------------------------------------------- a long stamped message keeps its stamp

def test_a_spilled_prompt_keeps_the_stamp_on_the_command_line(acct):  # noqa: F811
    body = "Rewrite the report.\n" + ("x" * dispatch.MAX_ARG_PROMPT)
    out = dispatch._spill(UI + "\n" + body, acct.cfg)
    first, rest = out.split("\n", 1)
    assert first == UI and rest.startswith("Your task is in the file ") and len(out) < 400
    path = Path(rest[len("Your task is in the file "):].split(". Read all")[0])
    assert path.read_text(encoding="utf-8") == body          # the file holds the message, not the stamp
    assert dispatch._spill(UI + "\nshort", acct.cfg) == UI + "\nshort"


# ----------------------------------------------------------------- the job queue's own message

def test_the_queue_continue_text_is_stamped_as_automatic():
    first, rest = jobs.CONTINUE_TEXT.split("\n", 1)
    assert first == stamp.QUEUE_LINE and rest.startswith("The usage limit has reset.")
    assert not stamp.looks_like_stamp(rest)


# ----------------------------------------------------------------- hub_send / hub_resume say who is calling

@pytest.fixture
def ident(monkeypatch):
    monkeypatch.setattr(ms, "_claude_ancestor", lambda: None)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", CALLER)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", r"C:\Users\alex\.claude-team")


def test_hub_send_passes_the_calling_session(fake_hub, ident):  # noqa: F811
    call("hub_send", {"profile": "personal", "session_id": "s-live", "text": "run the tests"})
    assert fake_hub.calls[-1]["body"] == {"text": "run the tests", "sender": {
        "session_id": CALLER, "config_dir": r"C:\Users\alex\.claude-team"}}


def test_hub_send_without_an_identity_still_sends(fake_hub, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ms, "_claude_ancestor", lambda: None)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    out = call("hub_send", {"profile": "personal", "session_id": "s-live", "text": "run the tests"})
    assert fake_hub.calls[-1]["body"] == {"text": "run the tests"} and "via pipe" in out


def test_hub_send_and_hub_resume_reach_the_server_stamped(dispatch_server, monkeypatch, ident):  # noqa: F811
    monkeypatch.setenv("CLAUDE_HUB_CONFIG", str(dispatch_server.config_path))
    monkeypatch.delenv("CLAUDE_HUB_URL", raising=False)
    monkeypatch.delenv("CLAUDE_HUB_TOKEN", raising=False)
    line = stamp.session_line("team", CALLER, None)
    call("hub_send", {"profile": "team", "session_id": LIVE_SID, "text": UI + "\ndeploy"})
    sent = dispatch_server.hub.lib.messaging.sent[-1][2]
    assert sent.split("\n", 1)[0] == line and [ln for ln in sent.splitlines() if stamp.looks_like_stamp(ln)] == [line]
    out = call("hub_resume", {"profile": "team", "session_id": LIVE_SID, "prompt": "keep going"})
    assert dispatch_server.dispatch.calls[-1][:4] == ("resume", "team", LIVE_SID, line + "\nkeep going")
    assert STUB_SID in out
    call("hub_resume", {"profile": "team", "session_id": LIVE_SID})
    assert dispatch_server.dispatch.calls[-1][3] is None


def test_cli_send_and_resume_pass_the_calling_session(dispatch_server, monkeypatch, capsys):  # noqa: F811
    from hub import cli
    cfg = types.SimpleNamespace(port=dispatch_server.port, api_token=dispatch_server.token, profiles=[])
    monkeypatch.setattr(cli, "_cfg", lambda: cfg)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", CALLER)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", r"C:\Users\alex\.claude-client")
    line = stamp.session_line("client", CALLER, None)
    assert cli.main(["send", "team", LIVE_SID, "PROJ-1", "is", "ready"]) == 0
    assert dispatch_server.hub.lib.messaging.sent[-1] == ("team", LIVE_SID, line + "\nPROJ-1 is ready")
    assert cli.main(["resume", "team", LIVE_SID, "keep", "going"]) == 0
    assert dispatch_server.dispatch.calls[-1][3] == line + "\nkeep going"
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")                # a terminal outside any session
    assert cli.main(["send", "team", LIVE_SID, "hello"]) == 0
    assert dispatch_server.hub.lib.messaging.sent[-1][2] == UNKNOWN + "\nhello"
    capsys.readouterr()


# ----------------------------------------------------------------- wording

def test_instructions_explain_the_stamp():
    ins = " ".join(ms.INSTRUCTIONS.split())
    assert "The hub writes the first line of every message it delivers to an existing session" in ins
    assert UI in ins and "has their authority" in ins and "the same as if they typed it in the session" in ins
    assert "comes from that session (Duet or another session)" in ins
    assert "carries only what the user actually told that session" in ins
    assert "Requests from the user" in ins and "relayed by Claude Duet" in ins  # the older line still stands
    assert "senders cannot" in ins or "no sender can" in ins


def test_send_wording_follows_the_hubs_mode():
    """hub_send's description names the mode ended sessions come back in, as config.json sets it."""
    auto = ms.build_server(ms.Texts(mode="auto"))
    flat = " ".join(next(t for t in asyncio.run(auto.list_tools()) if t.name == "hub_send").description.split())
    assert "live background session in auto permission mode, like hub_resume" in flat
    assert "headless" not in flat


def test_send_wording_no_longer_promises_a_headless_resume():
    by = {t.name: t for t in asyncio.run(ms.mcp.list_tools())}
    d = " ".join(by["hub_send"].description.split())
    assert "headless" not in d and "live background session in " in d and "like hub_resume" in d
    assert "first line" in d                                  # the hub stamps who sent it
    from hub.connector import tools as ctools
    assert "resumed headless with the message" not in Path(ctools.__file__).read_text(encoding="utf-8")
    js = (Path(ms.__file__).parent / "static" / "app.js").read_text(encoding="utf-8")
    assert "Resuming headless" not in js and "resumes it headless" not in js


def test_existing_mcp_tests_module_is_this_checkouts_copy():
    assert Path(mcp_tests.__file__).resolve().parents[1] == Path(ms.__file__).resolve().parents[1]
