"""The WAL must stay bounded and no cursor may hold a transaction open between calls.

What went wrong before this was fixed: the hub's WAL grew for hours and never shrank (it can
reach gigabytes), DuckDB spilled to its temp folder and the disk was read and written at hundreds
of MB/s. Cause: DuckDB 2.0's Python client keeps a query's result, and the transaction it reads
in, open until a fetch returns no rows. A `.fetchone()` therefore left the transaction open for
as long as that connection sat idle: forever on the main connection (`open_db` ends on
`schema_version()`'s fetchone), between ticks on the roster/ingest threads, and forever on the
cursor of a finished thread-pool worker. While any such snapshot is open DuckDB can't clean up
the transactions committed after it, so it never checkpoints (the WAL only grows) and it keeps
their undo buffers (memory, then temp files).

These tests pin: `open_db` and `Hub.cursor()` hand out connections that never leave a result
open, the WAL stays bounded under the real roster + ingest loop, and the safety net (a
checkpoint when the WAL is far past DuckDB's own threshold, with a log line) works.
"""
from __future__ import annotations

import logging
import os
import threading
import types

import duckdb
import pytest

from hub import alerts, board, capacity, config, db, ingest, messaging, roster, search, server
from test_data_support import jl, user

MB = 1024 * 1024


def wal_size(path) -> int:
    try:
        return os.path.getsize(str(path) + ".wal")
    except OSError:
        return 0


def can_checkpoint(conn) -> bool:
    """True when nothing holds a transaction open: an UPDATE commits, then CHECKPOINT works.
    (DuckDB refuses with 'Cannot CHECKPOINT: there are other write transactions active' while
    an older snapshot still needs the versions that UPDATE replaced.)"""
    cur = conn.cursor()
    try:
        db.meta_set(cur, "probe", "a")
        db.meta_set(cur, "probe", os.urandom(4).hex())     # an UPDATE of an existing row
        cur.execute("CHECKPOINT").fetchall()
        return True
    except duckdb.TransactionException:
        return False
    finally:
        cur.close()


def _hub(conn, **kw):
    """A Hub with no background threads (each test runs the steps it needs itself)."""
    cfg = kw.pop("cfg", None) or types.SimpleNamespace(profiles=[], api_token="t", hook_secret="s")
    return server.Hub(cfg, conn, kw.pop("lib", None), ingest=False, roster=False, drive=False,
                      jobs=False, **kw)


@pytest.fixture
def path(tmp_path):
    p = tmp_path / "hub.duckdb"
    db.open_db(p).close()          # first start creates the schema; the tests are "restarts"
    return p


# ---------------------------------------------------------------- the connection layer

def test_open_db_leaves_no_transaction_open(path):
    conn = db.open_db(path)
    try:
        assert can_checkpoint(conn), "open_db left a result (and its transaction) open on the main connection"
    finally:
        conn.close()


@pytest.mark.parametrize("sql", [
    "SELECT value FROM meta WHERE key = 'roster_at'",       # hubdb.meta_get
    "SELECT max(version) FROM schema_version",              # one row, still open after fetchone in raw DuckDB
    "SELECT * FROM range(100000)",                          # many rows, one read
])
def test_fetchone_does_not_hold_the_transaction(path, sql):
    conn = db.open_db(path)
    try:
        db.meta_set(conn, "roster_at", "2026-12-16T10:00:00")
        cur = conn.cursor()
        assert cur.execute(sql).fetchone() is not None
        assert can_checkpoint(conn), "a fetchone() left the cursor's transaction open"
        cur.execute(sql)                                    # executed and never fetched at all
        assert can_checkpoint(conn), "an unread result left the cursor's transaction open"
    finally:
        conn.close()


def test_results_read_like_a_duckdb_cursor(path):
    conn = db.open_db(path)
    try:
        cur = conn.cursor()
        res = cur.execute("SELECT range AS n, range * 2 AS d FROM range(5) ORDER BY 1")
        assert [d[0] for d in res.description] == ["n", "d"]
        assert res.fetchone() == (0, 0)
        assert res.fetchmany(2) == [(1, 2), (2, 4)]
        assert res.fetchall() == [(3, 6), (4, 8)]
        assert res.fetchone() is None and res.fetchall() == []
        assert cur.execute("SELECT ?::INTEGER + 1", [41]).fetchone()[0] == 42
        cur.execute("CREATE TABLE t(i INTEGER PRIMARY KEY, s VARCHAR)")
        assert cur.execute("INSERT INTO t VALUES (1, 'a'), (2, 'b') RETURNING i").fetchall() == [(1,), (2,)]
        assert len(cur.execute("DELETE FROM t WHERE i = 2 RETURNING i").fetchall()) == 1
        with db.transaction(cur):                           # explicit transactions still work
            cur.execute("INSERT INTO t VALUES (3, 'c')")
            assert cur.execute("SELECT count(*) FROM t").fetchone()[0] == 2
        with pytest.raises(duckdb.ConstraintException):     # DuckDB's errors pass through
            cur.execute("INSERT INTO t VALUES (1, 'dup')")
        with pytest.raises(duckdb.Error):
            with db.transaction(cur):
                cur.execute("INSERT INTO t VALUES (4, 'd')")
                cur.execute("SELECT * FROM no_such_table")
        assert cur.execute("SELECT count(*) FROM t").fetchone()[0] == 2    # rolled back
        assert isinstance(conn.cursor(), db.Conn) and isinstance(cur.cursor(), db.Conn)
        assert db.wrap(cur) is cur
        # a fetch that fails half way (a TIMESTAMPTZ needs pytz when it is not installed) must
        # not leave the unread rest open either; with pytz installed the read simply succeeds
        try:
            cur.execute("SELECT now() FROM range(5000)")
        except duckdb.Error:
            pass
        assert can_checkpoint(conn)
    finally:
        conn.close()


def test_hub_cursors_never_hold_a_transaction_even_on_a_raw_connection(path):
    """Hub.cursor() guards whatever connection the Hub was given (tests pass raw DuckDB ones)."""
    raw = duckdb.connect(str(path))
    try:
        hub = _hub(raw)
        hub.cursor().execute("SELECT value FROM meta WHERE key = 'x'").fetchone()
        t = threading.Thread(target=lambda: hub.cursor().execute("SELECT count(*) FROM meta").fetchone())
        t.start()
        t.join()
        assert can_checkpoint(raw)
    finally:
        raw.close()


def test_cursors_of_finished_threads_are_closed(path):
    """Thread-pool workers come and go (anyio retires idle ones after 10 s); their cursors
    must not pile up for the life of the server."""
    conn = db.open_db(path)
    try:
        hub = _hub(conn)
        for _ in range(30):
            t = threading.Thread(target=lambda: hub.cursor().execute("SELECT 1").fetchone())
            t.start()
            t.join()
        hub.cursor()
        assert len(hub._cursors) <= 3, "cursors of dead threads are kept: %d" % len(hub._cursors)
    finally:
        conn.close()


# ---------------------------------------------------------------- the real loops

def _line(i: int, sid: str) -> bytes:
    return jl(user("%08d-0000-4000-8000-000000000000" % i, "message %d %s" % (i, "lorem ipsum " * 300),
                   ts="2026-12-16T10:%02d:%02d.000Z" % (i // 60 % 60, i % 60), sid=sid))


def _make_hub(tmp_path, path, monkeypatch):
    sid = "11111111-2222-4333-8444-555555555555"
    home = tmp_path / "profile"
    proj = home / "projects" / "C--work-demo"
    proj.mkdir(parents=True)
    (home / "sessions").mkdir()
    transcript = proj / (sid + ".jsonl")
    transcript.write_bytes(_line(0, sid))
    prof = config.Profile(id="team", config_dir=home, account="alex@example.com", env_unset=False)
    cfg = types.SimpleNamespace(profiles=[prof], api_token="t", hook_secret="s", desktop_dirs=[],
                                data_dir=tmp_path, db_path=path)
    # `claude agents` is the only thing faked: 40 background sessions with long names, so every
    # roster refresh rewrites ~0.8 MB (the real one rewrites the whole roster every 15 s too)
    agents = [{"sessionId": "%08d-aaaa-4bbb-8ccc-dddddddddddd" % i, "kind": "bg", "status": "idle",
               "state": "working", "id": "%08d" % i, "cwd": "C:\\work\\demo", "name": "n" * 20000}
              for i in range(40)]
    monkeypatch.setattr(roster, "run_agents", lambda profile, timeout=0: (agents, None))
    monkeypatch.setattr(messaging, "logged_in", lambda p: (True, "logged in"))
    monkeypatch.setattr(config, "load", lambda *a, **k: cfg)
    lib = types.SimpleNamespace(config=config, db=db, roster=roster, ingest=ingest, search=search,
                                alerts=alerts, board=board, capacity=capacity, messaging=messaging)
    conn = db.open_db(path)
    hub = server.Hub(cfg, conn, lib, drive=False, jobs=False)
    return hub, conn, transcript, sid, prof


def _run_loops(hub, conn, path, transcript, sid, prof, rounds: int) -> int:
    """`rounds` passes of what the server's threads do, each on its own thread like the server:
    roster refresh + board sweep, an ingest pass + search index check, a hook event, and API
    reads on short-lived workers. Returns the largest WAL seen."""
    peak = 0
    errors: list[BaseException] = []
    gate = [threading.Semaphore(0) for _ in range(3)]
    done = threading.Semaphore(0)
    stop = threading.Event()

    def loop(i, step):
        while True:
            gate[i].acquire()
            if stop.is_set():
                return
            try:
                step()
            except BaseException as e:    # noqa: BLE001 - reported by the test
                errors.append(e)
            done.release()

    n = [0]

    def roster_step():
        hub.roster_tick()
        hub.board_sweep()

    def ingest_step():
        n[0] += 1
        with open(transcript, "ab") as fh:
            fh.write(_line(n[0], sid))
        assert hub.ingest_pass(max_seconds=5) is not None, hub.ingest_status["last_error"]
        search.ensure_index(hub.cursor())

    def hook_step():
        hub._process_hook((prof.id, {"hook_event_name": "UserPromptSubmit", "session_id": sid,
                                     "cwd": "C:\\work\\demo"}, None, None, None))

    def api_read():
        roster.list_sessions(hub.cursor(), include_inactive_days=7)
        hub.stats()
        alerts.list_alerts(hub.cursor(), unread_only=True, limit=10)

    threads = [threading.Thread(target=loop, args=(i, s), daemon=True)
               for i, s in enumerate((roster_step, ingest_step, hook_step))]
    for t in threads:
        t.start()
    try:
        for _ in range(rounds):
            for g in gate:
                g.release()
            for _ in gate:
                assert done.acquire(timeout=120)
            w = threading.Thread(target=api_read)     # a thread-pool worker that then goes away
            w.start()
            w.join(120)
            assert not errors, errors
            peak = max(peak, wal_size(path))
    finally:
        stop.set()
        for g in gate:
            g.release()
        for t in threads:
            t.join(10)
    return peak


def test_wal_stays_bounded_under_the_roster_and_ingest_loops(tmp_path, path, monkeypatch):
    hub, conn, transcript, sid, prof = _make_hub(tmp_path, path, monkeypatch)
    try:
        peak = _run_loops(hub, conn, path, transcript, sid, prof, rounds=70)
        # ~60 MB is written in these rounds. DuckDB checkpoints at 16 MiB (checkpoint_threshold);
        # one more commit can land on top of that. Unfixed, the WAL just keeps all 60 MB.
        assert peak < 32 * MB, "WAL grew to %.1f MB: automatic checkpoints are blocked" % (peak / MB)
        assert can_checkpoint(conn), "a transaction is still open after the loops went idle"
    finally:
        conn.close()


# ---------------------------------------------------------------- the safety net

def test_wal_check_checkpoints_a_big_wal_and_logs(tmp_path, path, monkeypatch, caplog):
    hub, conn, *_ = _make_hub(tmp_path, path, monkeypatch)
    try:
        cur = conn.cursor()
        cur.execute("CREATE TABLE filler AS SELECT range AS i, repeat('x', 1000) AS s FROM range(0)")
        cur.execute("INSERT INTO filler SELECT range, repeat('x', 1000) FROM range(6000)")
        before = wal_size(path)
        assert 4 * MB < before < 16 * MB                   # below DuckDB's own threshold
        assert hub.wal_check() is None                     # and below the hub's limit: nothing to do
        assert wal_size(path) == before
        monkeypatch.setattr(server, "WAL_CHECKPOINT_BYTES", 2 * MB)
        with caplog.at_level(logging.INFO, logger="hub.server"):
            res = hub.wal_check()
        assert res and res["checkpointed"] and wal_size(path) < MB
        assert any("checkpoint" in r.getMessage().lower() and "wal" in r.getMessage().lower() for r in caplog.records)
        assert hub.wal_status["checkpoints"] == 1 and hub.wal_status["blocked_since"] is None
    finally:
        conn.close()


def test_wal_check_reports_a_blocked_checkpoint_and_never_raises(tmp_path, path, monkeypatch, caplog):
    """If something does hold a transaction open again (new code, a raw connection), the hub
    says so in the log and in /api/stats instead of silently growing the WAL."""
    hub, conn, *_ = _make_hub(tmp_path, path, monkeypatch)
    try:
        raw = db.raw(conn).cursor()                        # a raw DuckDB cursor, as before the fix
        assert raw.execute("SELECT version FROM schema_version").fetchone()   # leaves its transaction open
        cur = conn.cursor()
        cur.execute("CREATE TABLE filler(i BIGINT, s VARCHAR)")
        for _ in range(3):
            with db.transaction(cur):
                cur.execute("INSERT INTO filler SELECT range, repeat('x', 1000) FROM range(1500)")
                db.meta_set(cur, "filler", "x")
        monkeypatch.setattr(server, "WAL_CHECKPOINT_BYTES", 2 * MB)
        with caplog.at_level(logging.WARNING, logger="hub.server"):
            res = hub.wal_check()                          # refused: noted, no warning yet (a commit
            assert res and not res["checkpointed"]         # in flight on another thread looks the same)
            assert not [r for r in caplog.records if "blocked" in r.getMessage().lower()]
            monkeypatch.setattr(server, "WAL_BLOCKED_WARN_AFTER", 0.0)
            hub.wal_check()                                # still refused after the grace time: warn
            hub.wal_check()                                # ... once, not on every tick
        assert wal_size(path) > 2 * MB
        warnings = [r for r in caplog.records if "blocked" in r.getMessage().lower()]
        assert len(warnings) == 1 and "WAL is" in warnings[0].getMessage()
        assert hub.wal_status["blocked_since"] and hub.stats()["db"]["wal_blocked_since"]
        raw.fetchall()                                     # the holder lets go: the next check recovers
        res = hub.wal_check()
        assert res and res["checkpointed"] and wal_size(path) < MB and hub.wal_status["blocked_since"] is None
    finally:
        conn.close()


# ---------------------------------------------------------------- shutdown

def test_stop_interrupts_a_query_that_outlasts_its_wait_and_closes_the_db_cleanly(path):
    """A thread still inside a statement when the hub stops used to make stop() give up and
    leave the DB to WAL recovery on the next start. Now its query is cancelled and the DB is
    checkpointed and closed."""
    conn = db.open_db(path)
    hub = _hub(conn)
    db.meta_set(hub.cursor(), "k", "v")
    assert wal_size(path) > 0
    started, seen = threading.Event(), {}

    def slow():
        cur = hub.cursor()
        started.set()
        try:
            cur.execute("SELECT count(*) FROM range(100000000) a, range(100000000) b")   # days
        except Exception as e:      # noqa: BLE001
            seen["error"] = type(e).__name__

    t = threading.Thread(target=slow, daemon=True)
    hub._threads["slow"] = t
    t.start()
    assert started.wait(10)
    hub.stop()
    assert not t.is_alive() and seen.get("error") == "InterruptException"
    assert wal_size(path) == 0, "the DB was not checkpointed and closed"
    again = db.open_db(path)
    try:
        assert db.meta_get(again, "k") == "v"
    finally:
        again.close()
