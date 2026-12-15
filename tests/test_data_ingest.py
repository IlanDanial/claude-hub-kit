"""hub.ingest: incremental, idempotent, robust to partial/malformed/oversized lines,
subagents, peer messages, usage and cost. And hub.search over what was ingested: the scan
that works without DuckDB's fts extension, and the indexed tiers where the extension is there."""
import json
import os
import shutil

import pytest

import conftest
from hub import config, db, dispatch, ingest, search
from test_data_support import (SID, assistant, jl, open_db, profile, project_dir, text,
                               tool_result, tool_use, user)


def _ingest(conn, prof, **kw):
    return ingest.ingest_all(conn, [prof], desktop_dirs=[], **kw)


def _count(conn, where="TRUE"):
    return conn.execute("SELECT count(*) FROM messages WHERE " + where).fetchone()[0]


def _basic_session():
    return jl(
        {"type": "permission-mode", "permissionMode": "default", "sessionId": SID},
        user("u1", "Please refactor the scraper module"),
        assistant("a1", "msg_1", [text("Looking at it now.")]),
        assistant("a2", "msg_1", [tool_use("toolu_1", "Bash", {"command": "ls -la"})],
                  usage={"input_tokens": 10, "output_tokens": 50,
                         "cache_read_input_tokens": 100, "cache_creation_input_tokens": 0}),
        tool_result("u2", "toolu_1", "file_a.py\nfile_b.py"),
        assistant("a3", "msg_2", [text("Done: the scraper is refactored.")],
                  ts="2026-12-01T10:00:05.000Z"),
        {"type": "ai-title", "aiTitle": "Scraper refactor", "sessionId": SID},
    )


def test_ingest_basic_and_idempotent(tmp_path):
    prof = profile(tmp_path)
    (project_dir(prof) / (SID + ".jsonl")).write_bytes(_basic_session())
    conn = open_db(tmp_path)
    st = _ingest(conn, prof)
    assert st["complete"] and st["files_read"] == 1 and not st["errors"]
    rows = conn.execute("SELECT role, type, text, tool_name FROM messages ORDER BY ts, seq"
                        ).fetchall()
    assert ("user", "text", "Please refactor the scraper module", None) in rows
    assert ("assistant", "tool_use", "ls -la", "Bash") in rows
    assert ("tool", "tool_result", "file_a.py\nfile_b.py", "Bash") in rows   # name resolved
    n = _count(conn)
    s = conn.execute("SELECT first_prompt, ai_title, model, n_messages, n_prompts, cwd, "
                     "last_text, last_role FROM sessions WHERE session_id = ?", [SID]).fetchone()
    assert s[0] == "Please refactor the scraper module" and s[1] == "Scraper refactor"
    assert s[2] == "claude-opus-5-5" and s[3] == n and s[4] == 1 and s[5] == "C:\\work\\demo"
    assert s[6] == "Done: the scraper is refactored." and s[7] == "assistant"
    # usage: one row per response, max-merged across its lines, with a cost
    u = dict(conn.execute("SELECT response_id, output_tokens FROM usage").fetchall())
    assert u == {"msg_1": 50, "msg_2": 5}
    assert conn.execute("SELECT count(*) FROM usage WHERE cost_usd > 0").fetchone()[0] == 2
    # second run: nothing new, nothing duplicated
    st2 = _ingest(conn, prof)
    assert st2["files_read"] == 0 and _count(conn) == n
    # forget the offset: re-reading the whole file adds nothing (keys are line uuids)
    conn.execute("DELETE FROM transcripts")
    st3 = _ingest(conn, prof)
    assert st3["files_read"] == 1 and st3["messages"] == 0 and _count(conn) == n
    assert conn.execute("SELECT n_messages FROM sessions WHERE session_id = ?",
                        [SID]).fetchone()[0] == n


def test_partial_last_line_waits_and_resumes(tmp_path):
    prof = profile(tmp_path)
    path = project_dir(prof) / (SID + ".jsonl")
    whole = jl(user("u1", "first prompt"), assistant("a1", "m1", [text("reply one")]))
    third = json.dumps(user("u3", "second prompt", ts="2026-12-01T10:01:00.000Z")).encode()
    path.write_bytes(whole + third[:25])             # the writer is mid-line
    conn = open_db(tmp_path)
    _ingest(conn, prof)
    assert _count(conn) == 2
    done = conn.execute("SELECT bytes_done FROM transcripts").fetchone()[0]
    assert done == len(whole)                         # not past the incomplete line
    _ingest(conn, prof)                               # unchanged file: skipped
    assert _count(conn) == 2
    with open(path, "ab") as fh:
        fh.write(third[25:] + b"\n")
    st = _ingest(conn, prof)
    assert st["messages"] == 1 and _count(conn, "text = 'second prompt'") == 1
    assert conn.execute("SELECT bytes_done FROM transcripts").fetchone()[0] == path.stat().st_size


def test_malformed_lines_are_skipped(tmp_path):
    prof = profile(tmp_path)
    good = jl(user("u1", "before the junk"))
    bad = b'{"type":"user","message": {"role":"user","content":"truncated...\n' \
          b"not json at all\n"
    after = jl(user("u2", "after the junk", ts="2026-12-01T10:02:00.000Z"))
    (project_dir(prof) / (SID + ".jsonl")).write_bytes(good + bad + after)
    conn = open_db(tmp_path)
    st = _ingest(conn, prof)
    assert st["bad_lines"] == 2
    assert {r[0] for r in conn.execute("SELECT text FROM messages").fetchall()} == {
        "before the junk", "after the junk"}
    assert conn.execute("SELECT bad_lines FROM transcripts").fetchone()[0] == 2


def test_oversized_line_is_skipped_without_loading(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "MAX_LINE", 4096)
    prof = profile(tmp_path)
    big = jl(tool_result("u2", "toolu_x", "x" * 20000))
    data = jl(user("u1", "small one")) + big + jl(user("u3", "after big",
                                                       ts="2026-12-01T10:05:00.000Z"))
    (project_dir(prof) / (SID + ".jsonl")).write_bytes(data)
    conn = open_db(tmp_path)
    st = _ingest(conn, prof)
    assert st["oversized"] == 1
    assert _count(conn) == 2
    assert conn.execute("SELECT bytes_done FROM transcripts").fetchone()[0] == len(data)


def test_subagents_and_workflows(tmp_path):
    prof = profile(tmp_path)
    proj = project_dir(prof)
    (proj / (SID + ".jsonl")).write_bytes(jl(user("u1", "parent prompt")))
    sub = proj / SID / "subagents"
    (sub / "workflows" / "wf_abc").mkdir(parents=True)
    (sub / "agent-aaa111.jsonl").write_bytes(jl(
        user("s1", "Research the topic", sid=SID, isSidechain=True, agentId="aaa111"),
        assistant("s2", "msg_s", [text("Findings: ...")], sid=SID)))
    (sub / "agent-aaa111.meta.json").write_text(json.dumps(
        {"agentType": "general-purpose", "description": "Research topic",
         "toolUseId": "toolu_9"}))
    (sub / "workflows" / "wf_abc" / "agent-bbb222.jsonl").write_bytes(jl(
        user("w1", "[Workflow harness] resolve step", sid=SID)))
    (sub / "workflows" / "wf_abc" / "agent-bbb222.meta.json").write_text(json.dumps(
        {"agentType": "workflow-subagent", "description": "resolve"}))
    # files that are not transcripts are ignored
    (proj / "notes chunk_01.jsonl").write_bytes(jl({"type": "user"}))
    (proj / SID / "tool-results").mkdir()
    (proj / SID / "tool-results" / "x.jsonl").write_bytes(jl(user("zz", "ignored")))
    conn = open_db(tmp_path)
    st = _ingest(conn, prof)
    assert st["files_total"] == 3
    rows = {r[0]: r[1:] for r in conn.execute(
        "SELECT session_id, is_subagent, parent_session, agent_type, description "
        "FROM sessions").fetchall()}
    assert rows[SID] == (False, None, None, None)
    assert rows["aaa111"] == (True, SID, "general-purpose", "Research topic")
    assert rows["bbb222"] == (True, SID, "workflow-subagent", "resolve")
    assert conn.execute("SELECT count(*) FROM messages WHERE session_id = 'aaa111' AND "
                        "is_sidechain").fetchone()[0] == 2
    assert _count(conn, "text = 'ignored'") == 0


def test_a_session_in_a_deep_folder_is_read(tmp_path):
    """Claude Code names a transcript's folder after the session's folder (up to 200 characters),
    so a session in a deep folder has transcript paths past MAX_PATH (260). Windows opens those
    only in the extended-length form where long paths are not enabled: ingest still finds and
    reads the session and its subagent (and keeps plain paths as keys), and dispatch finds it."""
    prof = profile(tmp_path, "deep")
    proj = os.path.join(str(prof.config_dir), "projects", ("C--" + "deep-folder-" * 17)[:200])
    main = os.path.join(proj, SID + ".jsonl")
    sub = os.path.join(proj, SID, "subagents", "agent-ccc333.jsonl")
    assert len(sub) > 260
    os.makedirs(config.long_path(os.path.dirname(sub), always=True))
    try:
        with open(config.long_path(main), "wb") as fh:
            fh.write(jl(user("u1", "prompt from a deep folder"), assistant("a1", "msg_d", [text("reply")])))
        with open(config.long_path(sub), "wb") as fh:
            fh.write(jl(user("s1", "subagent task", sid=SID, isSidechain=True, agentId="ccc333")))
        with open(config.long_path(sub[:-len(".jsonl")] + ".meta.json"), "w", encoding="utf-8") as fh:
            json.dump({"agentType": "general-purpose", "description": "deep task"}, fh)
        found = {(f.session_id, f.is_subagent): f.path for f in ingest.discover(prof)}
        assert set(found) == {(SID, False), ("ccc333", True)}
        assert found[(SID, False)] == main and found[("ccc333", True)] == sub       # plain keys
        conn = open_db(tmp_path)
        st = _ingest(conn, prof)
        assert st["complete"] and not st["errors"] and st["files_read"] == 2
        assert _count(conn, "text = 'prompt from a deep folder'") == 1
        assert conn.execute("SELECT description FROM sessions WHERE session_id = 'ccc333'").fetchone()[0] == "deep task"
        assert _ingest(conn, prof)["files_read"] == 0
        # dispatch's own lookups (resume, permission mode, the job queue's reply) find it too
        tpath = dispatch.find_transcript(prof, SID)
        assert tpath is not None and config.plain_path(tpath) == main
        assert dispatch.transcript_cwd(tpath) == "C:\\work\\demo"
    finally:
        shutil.rmtree(config.long_path(proj, always=True), ignore_errors=True)


def test_long_path_form():
    short = os.path.join(os.path.abspath(os.sep), "work", "x.jsonl")
    assert config.long_path(short) == short and config.plain_path(short) == short
    deep = os.path.join(os.path.abspath(os.sep), "work", "d" * 250, "x.jsonl")
    if os.name == "nt":
        assert config.long_path(deep) == "\\\\?\\" + deep and config.plain_path(config.long_path(deep)) == deep
        assert config.long_path(short, always=True) == "\\\\?\\" + short
        assert config.long_path(config.long_path(deep)) == config.long_path(deep)       # never twice
        assert config.long_path("\\\\server\\share\\" + "d" * 250) == "\\\\server\\share\\" + "d" * 250
    else:
        assert config.long_path(deep) == deep and config.long_path(short, always=True) == short


def test_line_kinds(tmp_path):
    prof = profile(tmp_path)
    peer = ("Another Claude session sent a message:\nReply with the single word PONG.\n\n"
            "This came from another Claude session \u2014 not typed by your user.")
    data = jl(
        user("c1", "<command-name>/model</command-name>\n<command-args>opus</command-args>"),
        user("m1", "skill text", isMeta=True),
        user("r1", "<system-reminder>internal</system-reminder>\nreal question here"),
        user("p1", peer, isMeta=True, origin={"kind": "peer", "from": "unknown"},
             ts="2026-12-01T10:03:00.000Z"),
        user("n1", "<task-notification>done</task-notification>", origin={"kind": "task"}),
        user("k1", "summary of the earlier conversation", isCompactSummary=True),
        assistant("e1", "msg_e", [text("API Error: overloaded")], model="<synthetic>"),
        assistant("t1", "msg_t", [{"type": "thinking", "thinking": "let me think",
                                   "signature": "x"}]),
        {"type": "system", "subtype": "away_summary", "content": "While you were away",
         "uuid": "y1", "timestamp": "2026-12-01T10:04:00.000Z"},
        {"type": "custom-title", "customTitle": "My named session", "sessionId": SID},
        user("s1", "half an emoji \ud83d here", ts="2026-12-01T10:05:00.000Z"),
    )
    (project_dir(prof) / (SID + ".jsonl")).write_bytes(data)
    conn = open_db(tmp_path)
    st = _ingest(conn, prof)
    assert not st["errors"], st["errors"]
    got = {r[0]: r[1:] for r in conn.execute(
        "SELECT uuid, role, type, text FROM messages").fetchall()}
    assert got["c1"] == ("user", "command", "/model opus")
    assert "m1" not in got
    assert got["r1"] == ("user", "text", "real question here")
    assert got["p1"] == ("user", "peer", "Reply with the single word PONG.")
    assert got["n1"][:2] == ("system", "notification")
    assert got["k1"][:2] == ("system", "compact_summary")
    assert got["e1"][:2] == ("system", "synthetic")
    assert got["t1"] == ("assistant", "thinking", "let me think")
    assert got["y1"] == ("system", "away_summary", "While you were away")
    assert got["s1"][0] == "user" and got["s1"][2].startswith("half an emoji")
    s = conn.execute("SELECT first_prompt, custom_title, n_prompts FROM sessions").fetchone()
    assert s[0] == "real question here"           # a slash command is never the title
    assert s[1] == "My named session"


def test_tool_name_resolved_across_runs_and_truncation(tmp_path):
    prof = profile(tmp_path)
    path = project_dir(prof) / (SID + ".jsonl")
    path.write_bytes(jl(assistant("a1", "m1", [tool_use("toolu_7", "Read",
                                                        {"file_path": "C:\\x\\y.py"})])))
    conn = open_db(tmp_path)
    _ingest(conn, prof)
    big = "line\n" * 5000
    with open(path, "ab") as fh:
        fh.write(jl(tool_result("u9", "toolu_7", big)))
    _ingest(conn, prof)
    name, t, chars = conn.execute("SELECT tool_name, text, chars FROM messages WHERE uuid = 'u9'"
                                  ).fetchone()
    assert name == "Read" and chars == len(big)
    assert len(t) < ingest.TOOL_MAX + 100 and "chars omitted" in t


def test_time_budget_resumes(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "BATCH_LINES", 5)
    prof = profile(tmp_path)
    proj = project_dir(prof)
    for i in range(6):
        sid = "11111111-2222-4333-8444-%012d" % i
        (proj / (sid + ".jsonl")).write_bytes(jl(*[
            user("u%d-%d" % (i, j), "prompt %d %d" % (i, j), sid=sid) for j in range(12)]))
    conn = open_db(tmp_path)
    st = _ingest(conn, prof, max_seconds=0)          # stops after the first flush
    assert not st["complete"]
    first = _count(conn)
    assert 0 < first < 72
    for _ in range(50):
        st = _ingest(conn, prof, max_seconds=0)
        if st["complete"]:
            break
    assert st["complete"] and _count(conn) == 72
    assert _ingest(conn, prof)["files_read"] == 0


def test_replaced_file_is_read_again(tmp_path):
    prof = profile(tmp_path)
    path = project_dir(prof) / (SID + ".jsonl")
    path.write_bytes(jl(user("u1", "one"), user("u2", "two"), user("u3", "three")))
    conn = open_db(tmp_path)
    _ingest(conn, prof)
    path.write_bytes(jl(user("u4", "new")))           # shorter than the old offset
    os.utime(path, None)
    _ingest(conn, prof)
    assert _count(conn) == 4


def test_cost_table():
    t = {"input_tokens": 1_000_000, "output_tokens": 0, "cache_read_tokens": 0,
         "cache_write_tokens": 0, "cache_write_1h_tokens": 0}
    assert ingest.cost("claude-opus-5-5", t) == pytest.approx(4.0)
    assert ingest.cost("claude-haiku-4-5-20251001", t) == pytest.approx(1.0)
    assert ingest.cost("claude-opus-4-6[1m]", t) == pytest.approx(5.0)
    assert ingest.cost("some-unknown-model", t) is None


# ---------------------------------------------------------------------------- search
SID2 = SID[:-1] + "6"


def _two_sessions(tmp_path):
    prof = profile(tmp_path, "p1")
    (project_dir(prof) / (SID + ".jsonl")).write_bytes(_basic_session())
    (project_dir(prof, "C--work-other") / (SID2 + ".jsonl")).write_bytes(jl(
        user("v1", "Compare the quarterly invoices with the ledger", ts="2026-12-02T09:00:00.000Z", sid=SID2),
        assistant("b1", "msg_9", [text("The ledger and the invoices agree except for March.")],
                  ts="2026-12-02T09:00:04.000Z", sid=SID2)))
    conn = open_db(tmp_path)
    _ingest(conn, prof)
    return prof, conn


def test_search_scan_without_the_fts_extension(tmp_path, monkeypatch):
    """No index (the extension is missing, or nothing was built yet): every query term is matched
    with ILIKE over the messages, what people wrote ranks above tool output."""
    prof, conn = _two_sessions(tmp_path)
    monkeypatch.setattr(db, "load_fts", lambda c: False)
    search.ensure_index(conn, force=True)                       # never raises without the extension
    assert search.status(conn)["base"] is False
    hits = search.search(conn, "scraper refactor")
    assert hits and all(h["source"] == "scan" and h["session_id"] == SID for h in hits)
    assert hits[0]["role"] in ("user", "assistant") and "scraper" in hits[0]["snippet"].lower()
    assert {"profile", "session_id", "uuid", "ts", "role", "type", "tool_name", "snippet", "cwd", "title",
            "score", "is_subagent", "parent_session", "source"} <= set(hits[0])
    assert hits[0]["title"] == "Please refactor the scraper module" and hits[0]["cwd"] == "C:\\work\\demo"
    assert [h["session_id"] for h in search.search(conn, "ledger invoices")] == [SID2, SID2]
    assert search.search(conn, "ledger", profile="p1") and search.search(conn, "ledger", profile="nope") == []
    assert search.search(conn, "qqzxqqzx") == [] and search.search(conn, "  ") == [] and search.search(conn, "%") == []
    assert len(search.search(conn, "the", limit=1)) == 1
    assert search._terms("Fix the  Fix /api/v2-route.") == ["fix", "the", "api/v2-route"]


def test_search_snippet_and_title_sql(tmp_path):
    long = "intro " * 80 + "the needle is here " + "outro " * 80
    snip = search.snippet(long, ["needle"])
    assert "needle" in snip and snip.startswith("...") and snip.endswith("...") and len(snip) < 260
    assert search.snippet("", ["x"]) == "" and search.snippet("short text", ["absent"]) == "short text"
    prof, conn = _two_sessions(tmp_path)
    titles = dict(conn.execute("SELECT session_id, %s FROM sessions s" % search.title_sql("s")).fetchall())
    assert titles == {SID: "Please refactor the scraper module",
                      SID2: "Compare the quarterly invoices with the ledger"}
    conn.execute("UPDATE sessions SET custom_title = 'Ledger check' WHERE session_id = ?", [SID2])
    assert conn.execute("SELECT %s FROM sessions s WHERE session_id = ?" % search.title_sql("s"),
                        [SID2]).fetchone()[0] == "Ledger check"


def test_search_indexed_tiers(tmp_path, monkeypatch):
    """With the fts extension: a base index, then rows that arrive later are found by the scan and,
    after the next build, through the delta index."""
    if not conftest.fts_available():
        pytest.skip("DuckDB's fts extension is not installed here (the hub installs it on first start; "
                    "CLAUDE_HUB_LIVE=1 uses the one this PC already has)")
    prof, conn = _two_sessions(tmp_path)
    search.ensure_index(conn, force=True)
    st = search.status(conn)
    assert st["base"] and int(st["fts_base_docs"]) > 0
    hits = search.search(conn, "scraper refactor")
    assert hits and hits[0]["source"] == "base" and hits[0]["session_id"] == SID
    sid3 = SID[:-1] + "7"
    (project_dir(prof) / (sid3 + ".jsonl")).write_bytes(jl(
        user("w1", "Draft the changelog for the telescope firmware", ts="2026-12-03T08:00:00.000Z", sid=sid3)))
    _ingest(conn, prof)
    assert [h["source"] for h in search.search(conn, "telescope")] == ["scan"]
    monkeypatch.setattr(search, "REBUILD_EVERY_S", 0)
    search.ensure_index(conn)
    st = search.status(conn)
    assert st["delta"] and int(st["fts_delta_docs"]) > 0
    assert [h["source"] for h in search.search(conn, "telescope")] == ["delta"]
    assert search.search(conn, "scraper")[0]["source"] == "base"
