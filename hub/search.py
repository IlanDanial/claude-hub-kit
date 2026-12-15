"""Full-text search over message text with DuckDB FTS (BM25).

Measured on a development PC (2 threads, memory_limit 1 GB): one FTS build over ~400k
messages / ~400 MB of text takes ~20 s and peaks at the 1 GB limit; twice that takes
~45-60 s. Rebuilding everything every 10 minutes would keep a core and 1 GB busy ~10% of
the time, so the index is two-tier, plus a scan for the newest rows:

    base    PRAGMA create_fts_index over `messages` itself (no copy of the text): every
            row with seq <= fts_base_seq. Rebuilt rarely: when the delta outgrows
            max(DELTA_MIN_DOCS, DELTA_FRACTION x base docs), and never while the initial
            backfill is still running.
    delta   a small table `fts_delta(id, text)` holding the rows after the base
            (seq in (fts_base_seq, fts_delta_seq]) with its own FTS index. Rebuilt when
            there are new rows, at most every REBUILD_EVERY_S (10 min) unless forced.
    fresh   rows after the delta (seq > fts_delta_seq, at most ~10 minutes of activity,
            or everything while no index exists yet): matched with ILIKE on every
            query term and scored with a simple tf measure.

Every build runs inside one transaction, so searches on other cursors keep using the
old index until the new one commits (verified: no errors while rebuilding). Results of
the three tiers are merged by score; BM25 scores of base and delta use their own corpus
statistics, which is close enough for ranking a personal history.
"""
from __future__ import annotations

import json
import math
import re
import time
from datetime import datetime, timezone

import duckdb

from . import db as hubdb

REBUILD_EVERY_S = 600
DELTA_MIN_DOCS = 50_000
DELTA_FRACTION = 0.2
FRESH_SCAN_LIMIT = 2000
FTS_OPTS = "stemmer='porter', stopwords='english', strip_accents=1, lower=1, overwrite=1"
SNIPPET = 220
# What people wrote ranks above what tools printed, at equal BM25.
BOOST = {("user", "text"): 1.6, ("user", "peer"): 1.6, ("user", "command"): 1.2,
         ("assistant", "text"): 1.4, ("assistant", "tool_use"): 1.0,
         ("assistant", "thinking"): 0.9, "tool": 0.8, "system": 0.8}
_WORD = re.compile(r"[\w][\w.\-/]*", re.UNICODE)


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _has_schema(conn, schema: str) -> bool:
    return bool(conn.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_schema = ? "
        "AND table_name = 'docs'", [schema]).fetchone()[0])


def _meta_int(conn, key):
    v = hubdb.meta_get(conn, key)
    try:
        return int(v) if v is not None else None
    except ValueError:
        return None


def _ingest_complete(conn) -> bool:
    raw = hubdb.meta_get(conn, "ingest_last")
    if not raw:
        return True
    try:
        return bool(json.loads(raw).get("complete", True))
    except ValueError:
        return True


def status(conn) -> dict:
    """Index state for /api/stats."""
    out = {k: hubdb.meta_get(conn, k) for k in (
        "fts_base_seq", "fts_base_docs", "fts_base_at", "fts_base_seconds",
        "fts_delta_seq", "fts_delta_docs", "fts_delta_at", "fts_delta_seconds")}
    out["base"] = _has_schema(conn, "fts_main_messages")
    out["delta"] = _has_schema(conn, "fts_main_fts_delta")
    return out


def _build_base(conn, max_seq) -> None:
    t = time.monotonic()
    with hubdb.transaction(conn):
        seq = conn.execute("SELECT max(seq) FROM messages").fetchone()[0] or 0
        docs = conn.execute("SELECT count(*) FROM messages").fetchone()[0]
        conn.execute("PRAGMA create_fts_index('messages', 'id', 'text', %s)" % FTS_OPTS)
        conn.execute("DROP TABLE IF EXISTS fts_delta")
        conn.execute("DROP SCHEMA IF EXISTS fts_main_fts_delta CASCADE")
        for k, v in (("fts_base_seq", seq), ("fts_base_docs", docs),
                     ("fts_base_at", _now().isoformat()),
                     ("fts_base_seconds", round(time.monotonic() - t, 1)),
                     ("fts_delta_seq", seq), ("fts_delta_docs", 0),
                     ("fts_delta_at", _now().isoformat()), ("fts_dirty", "0")):
            hubdb.meta_set(conn, k, v)


def _build_delta(conn, base_seq) -> None:
    t = time.monotonic()
    with hubdb.transaction(conn):
        seq = conn.execute("SELECT max(seq) FROM messages").fetchone()[0] or 0
        conn.execute("CREATE OR REPLACE TABLE fts_delta AS SELECT id, text FROM messages "
                     "WHERE seq > ? AND seq <= ?", [base_seq, seq])
        docs = conn.execute("SELECT count(*) FROM fts_delta").fetchone()[0]
        if docs:
            conn.execute("PRAGMA create_fts_index('fts_delta', 'id', 'text', %s)" % FTS_OPTS)
        else:
            conn.execute("DROP SCHEMA IF EXISTS fts_main_fts_delta CASCADE")
        for k, v in (("fts_delta_seq", seq), ("fts_delta_docs", docs),
                     ("fts_delta_at", _now().isoformat()),
                     ("fts_delta_seconds", round(time.monotonic() - t, 1)),
                     ("fts_dirty", "0")):
            hubdb.meta_set(conn, k, v)


def ensure_index(conn, force: bool = False) -> None:
    """Bring the index up to date if it is stale and the last build was at least
    REBUILD_EVERY_S ago (`force`: rebuild the base now). Never raises for a missing
    FTS extension; search then falls back to ILIKE."""
    if not hubdb.load_fts(conn):
        return
    max_seq = conn.execute("SELECT max(seq) FROM messages").fetchone()[0]
    if max_seq is None:
        return
    base_seq = _meta_int(conn, "fts_base_seq")
    has_base = base_seq is not None and _has_schema(conn, "fts_main_messages")
    if force:
        _build_base(conn, max_seq)
        return
    if not has_base:
        # Wait for the backfill: building now would be redone at once.
        if _ingest_complete(conn):
            _build_base(conn, max_seq)
        return
    delta_seq = _meta_int(conn, "fts_delta_seq") or base_seq
    if max_seq <= delta_seq:
        return
    last = hubdb.meta_get(conn, "fts_delta_at") or hubdb.meta_get(conn, "fts_base_at")
    try:
        age = (_now() - datetime.fromisoformat(last)).total_seconds() if last else 1e9
    except ValueError:
        age = 1e9
    if age < REBUILD_EVERY_S:
        return
    base_docs = _meta_int(conn, "fts_base_docs") or 0
    pending = conn.execute("SELECT count(*) FROM messages WHERE seq > ?",
                           [base_seq]).fetchone()[0]
    if pending > max(DELTA_MIN_DOCS, DELTA_FRACTION * base_docs) and _ingest_complete(conn):
        _build_base(conn, max_seq)
    else:
        _build_delta(conn, base_seq)


# --------------------------------------------------------------------------------------
# querying
# --------------------------------------------------------------------------------------
def _terms(q: str) -> list[str]:
    out = []
    for w in _WORD.findall(q.lower()):
        w = w.strip(".-/")
        if len(w) >= 2 and w not in out:
            out.append(w)
    return out[:8]


_COLS = ("m.id, m.profile, m.session_id, m.uuid, m.ts, m.role, m.type, m.tool_name, "
         "m.text, m.seq")


def _bm25(conn, schema, q, profile, limit, conjunctive):
    sql = ("WITH s AS (SELECT name AS id, %s.match_bm25(name, ?, conjunctive := %d) AS score "
           "FROM %s.docs) SELECT %s, s.score FROM s JOIN messages m ON m.id = s.id "
           "WHERE s.score IS NOT NULL %s ORDER BY s.score DESC LIMIT ?" % (
               schema, 1 if conjunctive else 0, schema, _COLS,
               "AND m.profile = ?" if profile else ""))
    params = [q] + ([profile] if profile else []) + [limit]
    return conn.execute(sql, params).fetchall()


def _fresh(conn, terms, after_seq, profile, limit):
    if not terms:
        return []
    where = " AND ".join("m.text ILIKE ?" for _ in terms)
    params = [after_seq] + ["%" + t.replace("\\", "\\\\").replace("%", "\\%")
                            .replace("_", "\\_") + "%" for t in terms]
    sql = ("SELECT %s FROM messages m WHERE m.seq > ? AND %s %s ORDER BY m.ts DESC NULLS LAST "
           "LIMIT ?" % (_COLS, where.replace("ILIKE ?", "ILIKE ? ESCAPE '\\'"),
                        "AND m.profile = ?" if profile else ""))
    if profile:
        params.append(profile)
    params.append(min(limit * 4, FRESH_SCAN_LIMIT))
    rows = conn.execute(sql, params).fetchall()
    out = []
    for r in rows:
        text = (r[8] or "").lower()
        tf = sum(text.count(t) for t in terms)
        score = sum(math.log(1 + text.count(t)) for t in terms) * 2.0 / (
            1 + math.log(1 + len(text) / 500))
        out.append(tuple(r) + (round(score, 4) if tf else 0.0,))
    return out


def snippet(text: str, terms: list[str], width: int = SNIPPET) -> str:
    if not text:
        return ""
    low = text.lower()
    pos = -1
    for t in terms:
        stem = t[:max(4, len(t) - 2)] if len(t) > 5 else t
        i = low.find(t)
        if i < 0:
            i = low.find(stem)
        if i >= 0 and (pos < 0 or i < pos):
            pos = i
    if pos < 0:
        pos = 0
    start = max(0, pos - width // 3)
    end = min(len(text), start + width)
    out = " ".join(text[start:end].split())
    return ("..." if start > 0 else "") + out + ("..." if end < len(text) else "")


def search(conn, q: str, profile: str | None = None, limit: int = 50) -> list[dict]:
    """Messages matching `q`, best first: {profile, session_id, uuid, ts, role, type,
    tool_name, snippet, cwd, title, score, is_subagent, parent_session, source}."""
    q = (q or "").strip()
    terms = _terms(q)
    if not q or not terms:
        return []
    limit = max(1, min(int(limit or 50), 500))
    fts = hubdb.load_fts(conn)
    rows: dict[int, tuple] = {}
    source: dict[int, str] = {}
    base_seq = _meta_int(conn, "fts_base_seq")
    delta_seq = _meta_int(conn, "fts_delta_seq")
    indexed = 0
    tiers = []
    if fts and base_seq is not None and _has_schema(conn, "fts_main_messages"):
        tiers.append(("base", "fts_main_messages"))
        indexed = base_seq
        if delta_seq and delta_seq > base_seq and _has_schema(conn, "fts_main_fts_delta"):
            tiers.append(("delta", "fts_main_fts_delta"))
            indexed = delta_seq
    query = " ".join(terms)
    for name, schema in tiers:
        try:
            want = min(limit * 3, 600)
            got = _bm25(conn, schema, query, profile, want, conjunctive=len(terms) > 1)
            if not got and len(terms) > 1:
                got = _bm25(conn, schema, query, profile, want, conjunctive=False)
        except duckdb.Error:
            # index missing or mid-rebuild elsewhere: scan what it should have covered
            indexed = 0 if name == "base" else (base_seq or 0)
            break
        for r in got:
            if r[0] not in rows or r[-1] > rows[r[0]][-1]:
                rows[r[0]], source[r[0]] = r, name
    for r in _fresh(conn, terms, indexed, profile, limit):
        if r[0] not in rows:
            rows[r[0]], source[r[0]] = r, "scan"
    def boosted(r):
        return (r[-1] or 0.0) * BOOST.get((r[5], r[6]), BOOST.get(r[5], 1.0))
    ranked = sorted(rows.values(), key=boosted, reverse=True)[:limit]
    if not ranked:
        return []
    keys = list({(r[1], r[2]) for r in ranked})
    sess = {}
    for prof, sid, cwd, title, is_sub, parent in conn.execute(
            "SELECT s.profile, s.session_id, s.cwd, " + title_sql("s") + ", s.is_subagent, "
            "s.parent_session FROM sessions s JOIN (SELECT unnest(?::VARCHAR[]) AS p, "
            "unnest(?::VARCHAR[]) AS sid) k ON s.profile = k.p AND s.session_id = k.sid",
            [[k[0] for k in keys], [k[1] for k in keys]]).fetchall():
        sess[(prof, sid)] = (cwd, title, is_sub, parent)
    out = []
    for r in ranked:
        cwd, title, is_sub, parent = sess.get((r[1], r[2]), (None, None, False, None))
        out.append({"profile": r[1], "session_id": r[2], "uuid": r[3], "ts": r[4],
                    "role": r[5], "type": r[6], "tool_name": r[7],
                    "snippet": snippet(r[8] or "", terms), "cwd": cwd, "title": title,
                    "score": round(float(boosted(r)), 4), "is_subagent": bool(is_sub),
                    "parent_session": parent, "seq": r[9], "source": source.get(r[0])})
    return out


def title_sql(alias: str = "s", width: int = 100) -> str:
    """SQL for a session's display title: custom title, else the first typed prompt (one
    line, truncated), else the AI title or summary. A subagent: its description (the
    task its parent gave it), else its brief."""
    a = alias
    first = ("nullif(trim(left(regexp_replace(%s.first_prompt, '\\s+', ' ', 'g'), %d)), '')"
             % (a, width))
    return ("CASE WHEN %s.is_subagent THEN coalesce(nullif(%s.description, ''), %s) "
            "ELSE coalesce(nullif(%s.custom_title, ''), %s, nullif(%s.ai_title, ''), "
            "nullif(%s.summary, '')) END" % (a, a, first, a, first, a, a))
