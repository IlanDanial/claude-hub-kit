"""Ingest, search and digest on a few transcripts of whoever runs the tests, copied (read-only)
from their own Claude folders into a temp profile. Only with CLAUDE_HUB_LIVE=1; skipped where
there are none. The same code runs on single literal cases in tests/test_data_ingest.py."""
import pytest

import conftest
from hub import alerts, ingest, search
from test_data_support import copy_real_samples, first_user_words, open_db, profile

pytestmark = pytest.mark.skipif(not conftest.LIVE, reason="set CLAUDE_HUB_LIVE=1 to run on this PC's own transcripts")


@pytest.fixture()
def real(tmp_path):
    prof = profile(tmp_path, "real")
    copied = copy_real_samples(prof, n_main=3)
    if not copied:
        pytest.skip("no transcripts on this machine")
    conn = open_db(tmp_path)
    return prof, conn, copied


def test_real_ingest_is_complete_and_idempotent(real):
    prof, conn, copied = real
    st = ingest.ingest_all(conn, [prof], desktop_dirs=[])
    assert st["complete"] and not st["errors"], st["errors"]
    assert st["bad_lines"] == 0
    n = conn.execute("SELECT count(*) FROM messages").fetchone()[0]
    assert n > 0
    mains = conn.execute("SELECT session_id, first_prompt, %s, first_ts, last_ts, n_prompts "
                         "FROM sessions s WHERE NOT is_subagent" % search.title_sql("s")
                         ).fetchall()
    assert len(mains) == len(copied)
    for sid, first, title, t0, t1, prompts in mains:
        assert prompts >= 1 and t0 <= t1
        assert first is None or not first.startswith("/")   # a command is never the title
    assert any(m[2] for m in mains)
    # every assistant API response is counted once
    dup = conn.execute("SELECT count(*) - count(DISTINCT response_id) FROM usage").fetchone()[0]
    assert dup == 0
    # a second pass and a full re-read add nothing
    assert ingest.ingest_all(conn, [prof], desktop_dirs=[])["files_read"] == 0
    conn.execute("DELETE FROM transcripts")
    st = ingest.ingest_all(conn, [prof], desktop_dirs=[])
    assert st["messages"] == 0
    assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == n


def test_real_search_tiers(real, monkeypatch):
    if not conftest.fts_available():
        pytest.skip("DuckDB's fts extension is not installed on this PC (the hub installs it on first start)")
    prof, conn, copied = real
    # first two sessions -> base index; the third arrives later -> scan, then delta
    third = copied[-1]
    hidden = third.with_name(third.name + ".hold")
    third.rename(hidden)
    ingest.ingest_all(conn, [prof], desktop_dirs=[])
    search.ensure_index(conn, force=True)
    st = search.status(conn)
    assert st["base"] and int(st["fts_base_docs"]) > 0
    words, source_text = first_user_words(conn)
    assert words, "no user prompt with two long words"
    hits = search.search(conn, " ".join(words), limit=20)
    assert hits and hits[0]["source"] == "base"
    assert any(set(w.lower() for w in words) <= set(h["snippet"].lower().replace(".", " ")
                                                     .split()) or h["role"] == "user"
               for h in hits)
    assert {"profile", "session_id", "uuid", "ts", "role", "snippet", "cwd", "title",
            "score"} <= set(hits[0])
    # new session after the base build: found by the ILIKE scan of fresh rows
    hidden.rename(third)
    before = conn.execute("SELECT max(seq) FROM messages").fetchone()[0]
    ingest.ingest_all(conn, [prof], desktop_dirs=[])
    new_words = None
    # FTS drops stopwords (search.FTS_OPTS: stopwords='english', e.g. "exactly"): never probe with one
    stop = {r[0] for r in conn.execute("SELECT sw FROM fts_main_messages.stopwords").fetchall()}
    for (t,) in conn.execute("SELECT text FROM messages WHERE seq > ? AND role = 'user' "
                             "AND type = 'text' AND length(text) > 30", [before]).fetchall():
        ws = [w for w in t.split() if len(w) >= 6 and w.isalpha() and w.lower() not in stop]
        if ws:
            new_words = ws[:1]
            break
    if new_words:
        hits = search.search(conn, new_words[0], limit=200)
        assert any(h["source"] == "scan" for h in hits)
        monkeypatch.setattr(search, "REBUILD_EVERY_S", 0)
        search.ensure_index(conn)
        st = search.status(conn)
        assert st["delta"] and int(st["fts_delta_docs"]) > 0
        hits = search.search(conn, new_words[0], limit=200)
        assert any(h["source"] == "delta" for h in hits)
    # profile filter and nonsense
    assert all(h["profile"] == "real" for h in search.search(conn, words[0], profile="real"))
    assert search.search(conn, words[0], profile="nope") == []
    assert search.search(conn, "qqzxqqzx") == []
    assert search.search(conn, "  ") == []


def test_real_digest(real):
    prof, conn, copied = real
    ingest.ingest_all(conn, [prof], desktop_dirs=[])
    t0 = conn.execute("SELECT min(first_ts) FROM sessions").fetchone()[0]
    text = alerts.digest(conn, since=t0.isoformat())
    assert text.startswith("Claude Hub digest")
    assert "== real ==" in text and "ALL PROFILES" in text
    titles = [r[0] for r in conn.execute(
        "SELECT first_prompt FROM sessions WHERE NOT is_subagent").fetchall()]
    assert any(" ".join(t.split())[:40] in text for t in titles if t)
    assert "tokens:" in text
