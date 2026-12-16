"""The hub's DuckDB file: connection (memory and thread limits, lock retry) and the
versioned schema.

Conventions
- Every row carries `profile` (the profile id from config).
- Timestamps are naive UTC (`TIMESTAMP`); the API layer adds the `Z`.
- `messages.id` and `usage.id` are 64-bit keys hashed from (profile, uuid) and
  (profile, API response id): a small integer primary key keeps DuckDB's in-memory ART
  index far smaller than a (VARCHAR, VARCHAR) key would over millions of rows. It is
  also the FTS document id.
- The server is the single writer. Threads must use `conn.cursor()` (one per thread).
- No connection may sit idle with a result open: see `Conn`. `open_db` returns one, and its
  cursors are ones too. Never hand a raw `duckdb.connect()` connection to a long-lived thread.
- What DuckDB writes besides the database stays next to it: its temp files (`tmp`) and the
  extension it downloads for full-text search (`duckdb-extensions`, about 47 MB, once). Never
  <home>\\.duckdb, DuckDB's own default: the hub writes nothing into the home folder.
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import threading
import time
from pathlib import Path

import duckdb

MEMORY_LIMIT = "1GB"
THREADS = 2
LOCK_WAIT_S = 15.0
EXTENSIONS_DIR = "duckdb-extensions"      # next to the database file (see extensions_dir)

_fts_loaded = threading.local()


def key64(*parts: str) -> int:
    """A stable unsigned 64-bit key for a tuple of strings (blake2b)."""
    h = hashlib.blake2b(digest_size=8)
    for i, part in enumerate(parts):
        if i:
            h.update(b"\x1f")
        h.update((part or "").encode("utf-8", "surrogatepass"))
    return int.from_bytes(h.digest(), "big")


# --------------------------------------------------------------------------------------
# Schema. Append a new list to MIGRATIONS for every change; never edit an applied one.
# --------------------------------------------------------------------------------------
_V1 = [
    """CREATE TABLE meta(
        key VARCHAR PRIMARY KEY,
        value VARCHAR,
        updated_at TIMESTAMP)""",
    # One row per transcript file: where reading stopped (byte offset of the end of the
    # last complete line) and the size/mtime seen then, so unchanged files are skipped
    # with a stat and no open.
    """CREATE TABLE transcripts(
        path VARCHAR PRIMARY KEY,
        profile VARCHAR NOT NULL,
        session_id VARCHAR,
        parent_session VARCHAR,
        is_subagent BOOLEAN NOT NULL DEFAULT false,
        bytes_done BIGINT NOT NULL DEFAULT 0,
        lines_done BIGINT NOT NULL DEFAULT 0,
        size BIGINT,
        mtime DOUBLE,
        bad_lines BIGINT NOT NULL DEFAULT 0,
        ingested_at TIMESTAMP)""",
    # A Claude Code session, or a subagent (session_id = agent id, parent_session = the
    # session that started it).
    """CREATE TABLE sessions(
        profile VARCHAR NOT NULL,
        session_id VARCHAR NOT NULL,
        is_subagent BOOLEAN NOT NULL DEFAULT false,
        parent_session VARCHAR,
        agent_type VARCHAR,
        description VARCHAR,
        cwd VARCHAR,
        git_branch VARCHAR,
        version VARCHAR,
        entrypoint VARCHAR,
        first_prompt VARCHAR,
        ai_title VARCHAR,
        custom_title VARCHAR,
        summary VARCHAR,
        first_ts TIMESTAMP,
        last_ts TIMESTAMP,
        model VARCHAR,
        last_text VARCHAR,
        last_role VARCHAR,
        n_messages BIGINT NOT NULL DEFAULT 0,
        n_prompts BIGINT NOT NULL DEFAULT 0,
        path VARCHAR,
        updated_at TIMESTAMP,
        PRIMARY KEY (profile, session_id))""",
    "CREATE SEQUENCE msg_seq START 1",
    # role: user | assistant | tool | system.  type: text, tool_use, tool_result,
    # thinking, command, compact_summary, notification, or a system line's subtype.
    # text is truncated (tool results ~4 KB head+tail; prompts/replies 16 KB);
    # chars is the original length.
    """CREATE TABLE messages(
        id UBIGINT PRIMARY KEY,
        seq BIGINT NOT NULL DEFAULT nextval('msg_seq'),
        profile VARCHAR NOT NULL,
        session_id VARCHAR NOT NULL,
        uuid VARCHAR NOT NULL,
        ts TIMESTAMP,
        role VARCHAR NOT NULL,
        type VARCHAR NOT NULL,
        text VARCHAR,
        chars INTEGER,
        tool_name VARCHAR,
        tool_use_id VARCHAR,
        is_sidechain BOOLEAN NOT NULL DEFAULT false,
        is_error BOOLEAN)""",
    # One row per API response (several transcript lines share one); tokens counted once.
    """CREATE TABLE usage(
        id UBIGINT PRIMARY KEY,
        profile VARCHAR NOT NULL,
        session_id VARCHAR,
        response_id VARCHAR NOT NULL,
        ts TIMESTAMP,
        model VARCHAR,
        input_tokens BIGINT NOT NULL DEFAULT 0,
        output_tokens BIGINT NOT NULL DEFAULT 0,
        cache_read_tokens BIGINT NOT NULL DEFAULT 0,
        cache_write_tokens BIGINT NOT NULL DEFAULT 0,
        cache_write_1h_tokens BIGINT NOT NULL DEFAULT 0,
        cost_usd DOUBLE)""",
    "CREATE SEQUENCE hook_seq START 1",
    """CREATE TABLE hook_events(
        id BIGINT PRIMARY KEY DEFAULT nextval('hook_seq'),
        ts TIMESTAMP NOT NULL,
        profile VARCHAR,
        session_id VARCHAR,
        event VARCHAR,
        notification_type VARCHAR,
        cwd VARCHAR,
        message VARCHAR,
        data VARCHAR)""",
    "CREATE SEQUENCE alert_seq START 1",
    """CREATE TABLE alerts(
        id BIGINT PRIMARY KEY DEFAULT nextval('alert_seq'),
        ts TIMESTAMP NOT NULL,
        profile VARCHAR,
        session_id VARCHAR,
        kind VARCHAR NOT NULL,
        needs_user BOOLEAN NOT NULL DEFAULT false,
        title VARCHAR,
        detail VARCHAR,
        cwd VARCHAR,
        event_id BIGINT,
        acked_at TIMESTAMP,
        resolved_at TIMESTAMP)""",
    # Messaging endpoints registered by the SessionStart hook. The token never leaves
    # the DB through any API.
    """CREATE TABLE endpoints(
        profile VARCHAR NOT NULL,
        session_id VARCHAR NOT NULL,
        pid BIGINT,
        socket_path VARCHAR,
        token VARCHAR,
        registered_at TIMESTAMP,
        PRIMARY KEY (profile, session_id))""",
    # The last roster refresh: live sessions from `claude agents --json --all` and
    # sessions/*.json.
    """CREATE TABLE roster(
        profile VARCHAR NOT NULL,
        session_id VARCHAR NOT NULL,
        pid BIGINT,
        live BOOLEAN NOT NULL DEFAULT false,
        kind VARCHAR,
        status VARCHAR,
        state VARCHAR,
        bg_id VARCHAR,
        cwd VARCHAR,
        name VARCHAR,
        started_at TIMESTAMP,
        status_at TIMESTAMP,
        socket_path VARCHAR,
        entrypoint VARCHAR,
        source VARCHAR,
        seen_at TIMESTAMP,
        PRIMARY KEY (profile, session_id))""",
    # Optional read-only source: the desktop app's Code-tab session metadata (no
    # transcripts there; those are in the standard config dir's projects folder).
    """CREATE TABLE desktop_sessions(
        cli_session_id VARCHAR PRIMARY KEY,
        local_id VARCHAR,
        title VARCHAR,
        title_source VARCHAR,
        cwd VARCHAR,
        model VARCHAR,
        permission_mode VARCHAR,
        created_at TIMESTAMP,
        last_activity_at TIMESTAMP,
        archived BOOLEAN,
        completed_turns INTEGER,
        status_category VARCHAR,
        status_detail VARCHAR,
        needs_action VARCHAR,
        file_mtime DOUBLE,
        updated_at TIMESTAMP)""",
]

# v2: a session's first prompt is its first typed text, never a slash command (titles
# like "/model" are useless); recompute it for rows ingested before that rule.
_V2 = [
    """UPDATE sessions SET first_prompt = f.t FROM (
        SELECT profile, session_id,
               left(arg_min(text, coalesce(ts, TIMESTAMP '1970-01-01')), 2000) AS t
        FROM messages WHERE role = 'user' AND type = 'text' GROUP BY ALL) f
       WHERE sessions.profile = f.profile AND sessions.session_id = f.session_id
         AND (sessions.first_prompt IS NULL OR sessions.first_prompt LIKE '/%')""",
    "UPDATE sessions SET first_prompt = NULL WHERE first_prompt LIKE '/%'",
]

# v3: reserved, unused: this table stays only so schema versions keep their numbers.
_V3 = [
    """CREATE TABLE engine_items(
        event_id BIGINT NOT NULL,
        event_at VARCHAR NOT NULL,
        alert_id BIGINT,
        severity VARCHAR,
        count INTEGER,
        last_at VARCHAR,
        delivered_at TIMESTAMP NOT NULL,
        closed_at TIMESTAMP,
        engine_acked_at VARCHAR,
        PRIMARY KEY (event_id, event_at))""",
]

# v4: the coordination board (hub/board.py). Sessions of several accounts (and the Duets that
# drive them) work on this one PC and can't talk to each other; tasks say who is doing what,
# claims are leases on shared resources (a folder and everything under it, `chrome`,
# `heavy-job`, or a `name:value` key). One active holder per resource: released_at IS NULL and
# expires_at > now. scope holds normalized resource keys (`path:c:/code/project`).
_V4 = [
    "CREATE SEQUENCE task_seq START 1",
    """CREATE TABLE tasks(
        id BIGINT PRIMARY KEY DEFAULT nextval('task_seq'),
        created_at TIMESTAMP NOT NULL,
        updated_at TIMESTAMP NOT NULL,
        profile VARCHAR,
        session_id VARCHAR,
        title VARCHAR NOT NULL,
        detail VARCHAR,
        scope VARCHAR[],
        status VARCHAR NOT NULL,
        result VARCHAR,
        finished_at TIMESTAMP)""",
    "CREATE SEQUENCE claim_seq START 1",
    """CREATE TABLE claims(
        id BIGINT PRIMARY KEY DEFAULT nextval('claim_seq'),
        resource VARCHAR NOT NULL,
        kind VARCHAR NOT NULL,
        holder_profile VARCHAR,
        holder_session VARCHAR NOT NULL,
        task_id BIGINT,
        purpose VARCHAR,
        acquired_at TIMESTAMP NOT NULL,
        renewed_at TIMESTAMP,
        expires_at TIMESTAMP NOT NULL,
        released_at TIMESTAMP,
        release_reason VARCHAR)""",
]

# v5: the dispatcher (hub/jobs.py, hub/dispatch.py). A job is one run of a prompt in a live
# background session under one account: queued -> starting -> running -> done |
# failed | cancelled. Recurring runs share series_id (the first run's id); each run is its own row.
# not_before is naive UTC. account_pauses: no new job starts on that account until until_ts (a
# usage limit hit, or the optional daily token budget), with the alert that surfaces it.
_V5 = [
    "CREATE SEQUENCE job_seq START 1",
    """CREATE TABLE jobs(
        id BIGINT PRIMARY KEY DEFAULT nextval('job_seq'),
        series_id BIGINT,
        created_at TIMESTAMP NOT NULL,
        updated_at TIMESTAMP NOT NULL,
        created_by VARCHAR,
        title VARCHAR,
        prompt VARCHAR NOT NULL,
        profile VARCHAR NOT NULL,
        cwd VARCHAR NOT NULL,
        model VARCHAR,
        priority INTEGER NOT NULL DEFAULT 0,
        not_before TIMESTAMP,
        recurrence VARCHAR,
        max_runtime_min INTEGER,
        retries INTEGER NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0,
        keep_alive BOOLEAN NOT NULL DEFAULT true,
        notify BOOLEAN NOT NULL DEFAULT true,
        status VARCHAR NOT NULL,
        mode VARCHAR,
        session_id VARCHAR,
        bg_id VARCHAR,
        pid BIGINT,
        task_id BIGINT,
        started_at TIMESTAMP,
        finished_at TIMESTAMP,
        stopped_at TIMESTAMP,
        continued_at TIMESTAMP,
        result VARCHAR,
        error VARCHAR,
        waiting_reason VARCHAR)""",
    """CREATE TABLE account_pauses(
        profile VARCHAR PRIMARY KEY,
        until_ts TIMESTAMP NOT NULL,
        reason VARCHAR,
        source VARCHAR,
        alert_id BIGINT,
        created_at TIMESTAMP NOT NULL)""",
]

# v6: the dispatcher's usage-limit bookkeeping (hub/jobs.py). A running job whose session hits a
# usage limit waits instead of failing: limited_at is when the limit hit (its turn stopped there),
# continues counts how often the hub continued it after the limit reset (capped).
_V6 = [
    "ALTER TABLE jobs ADD COLUMN limited_at TIMESTAMP",
    "ALTER TABLE jobs ADD COLUMN continues INTEGER DEFAULT 0",
]

MIGRATIONS: list[list[str]] = [_V1, _V2, _V3, _V4, _V5, _V6]


def schema_version(conn) -> int:
    try:
        row = conn.execute("SELECT max(version) FROM schema_version").fetchone()
    except duckdb.CatalogException:
        return 0
    return int(row[0] or 0)


def migrate(conn) -> int:
    """Apply the migrations that are not applied yet. Returns the schema version."""
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version("
                 "version INTEGER PRIMARY KEY, applied_at TIMESTAMP)")
    current = schema_version(conn)
    for number, statements in enumerate(MIGRATIONS, start=1):
        if number <= current:
            continue
        with transaction(conn):
            for sql in statements:
                conn.execute(sql)
            conn.execute("INSERT INTO schema_version VALUES (?, (now() AT TIME ZONE 'UTC'))", [number])
        current = number
    return current


# --------------------------------------------------------------------------------------
# Connections
# --------------------------------------------------------------------------------------
class Locked(RuntimeError):
    pass


def extensions_dir(path) -> Path:
    """Where DuckDB keeps the extensions it downloads for a database (the full-text search one):
    the folder `duckdb-extensions` next to the database file, so in the hub's data folder unless
    config.json's db_path names another place. An in-memory database has no folder of its own and
    uses the data folder's. Nothing is created here: the folder appears with the first download."""
    if str(path) == ":memory:":
        from . import config
        return Path(os.path.abspath(config.data_dir())) / EXTENSIONS_DIR
    return Path(os.path.abspath(str(path))).parent / EXTENSIONS_DIR


def _settings(conn, temp_dir: Path | None, ext_dir: Path | None = None) -> None:
    conn.execute("SET memory_limit='%s'" % MEMORY_LIMIT)
    conn.execute("SET threads=%d" % THREADS)
    conn.execute("SET preserve_insertion_order=false")
    if temp_dir is not None:
        conn.execute("SET temp_directory=?", [str(temp_dir)])
    if ext_dir is not None:
        # Before any LOAD or INSTALL: DuckDB's default is <home>\.duckdb\extensions.
        conn.execute("SET extension_directory=?", [str(ext_dir)])


def load_fts(conn) -> bool:
    """Load DuckDB's full-text search extension; when it is not there yet, download it first
    (install_fts). False when neither works: search then scans instead."""
    try:
        conn.execute("LOAD fts")
        return True
    except duckdb.Error:
        return install_fts(conn)


def install_fts(conn) -> bool:
    """Download the full-text search extension into the connection's extension folder (the one
    open_db set: extensions_dir) and load it. A connection that open_db did not make gets the
    data folder's first, so that no download ever goes to <home>\\.duckdb."""
    try:
        folder = conn.execute("SELECT current_setting('extension_directory')").fetchone()[0]
        if not folder:
            folder = str(extensions_dir(":memory:"))
            conn.execute("SET extension_directory=?", [folder])
        Path(folder).mkdir(parents=True, exist_ok=True)
        conn.execute("INSTALL fts")
        conn.execute("LOAD fts")
        return True
    except (duckdb.Error, OSError):
        return False


class Conn:
    """A DuckDB connection or cursor that never leaves a result open.

    DuckDB 2.0's Python client streams results: after `execute()` the result, and the
    transaction it reads in, stay open until a fetch returns no rows. `execute(q).fetchone()`
    (or an `execute()` nobody fetches) therefore keeps that transaction open for as long as
    the connection sits idle: until its thread's next statement, or forever for the main
    connection and for the cursor of a thread that has ended. While such a snapshot is open
    DuckDB cannot clean up any transaction committed after it: those that updated rows, ran
    DDL or used a sequence keep the checkpoint lock, so the WAL is never checkpointed and only
    grows, and all of them keep their undo buffers, which fill memory_limit and spill to the
    temp folder (the WAL can reach gigabytes, and the temp folder is then read and written
    at hundreds of MB/s).

    So every statement is read to its end inside `execute()`: the rows are kept here and
    fetchone/fetchmany/fetchall serve them. Outside an explicit BEGIN the transaction is over
    when `execute()` returns. Everything else (rollback, close, interrupt ...) goes to the
    wrapped connection. One thread per Conn, like the cursor it wraps."""

    __slots__ = ("_conn", "_rows", "_pos", "description")

    def __init__(self, conn):
        self._conn = conn
        self._rows: list = []
        self._pos = 0
        self.description = None

    def execute(self, query, parameters=None):
        self._rows, self._pos, self.description = [], 0, None
        if parameters is None:
            self._conn.execute(query)
        else:
            self._conn.execute(query, parameters)
        self.description = getattr(self._conn, "description", None)
        try:
            self._rows = self._conn.fetchall() or []    # to the end: closes the result
        except BaseException:
            try:                                        # a fetch that failed half way (a value
                self._conn.abort()                      # that can't be converted, an interrupt)
            except Exception:                           # must not leave the rest open either:
                pass                                    # cancel it
            raise
        return self

    def fetchone(self):
        if self._pos >= len(self._rows):
            return None
        self._pos += 1
        return self._rows[self._pos - 1]

    def fetchmany(self, size: int = 1) -> list:
        rows = self._rows[self._pos:self._pos + max(int(size), 0)]
        self._pos += len(rows)
        return rows

    def fetchall(self) -> list:
        rows = self._rows[self._pos:] if self._pos else self._rows
        self._rows, self._pos = [], 0
        return rows

    def cursor(self) -> "Conn":
        return Conn(self._conn.cursor())

    def close(self) -> None:
        self._rows, self._pos = [], 0
        self._conn.close()

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._conn, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def wrap(conn) -> Conn:
    """`conn` as a Conn (itself if it already is one)."""
    return conn if isinstance(conn, Conn) else Conn(conn)


def raw(conn):
    """The DuckDB connection under a Conn (for DuckDB calls that need the real object)."""
    return conn._conn if isinstance(conn, Conn) else conn


def open_db(path=None, read_only: bool = False) -> Conn:
    """Open the hub DB (default: config's db_path), retrying for LOCK_WAIT_S while
    another process holds the file. Applies memory/thread limits, points DuckDB's temp and
    extension folders next to the database (extensions_dir), loads FTS and runs pending
    migrations (not on a read-only connection). Returns a `Conn`: neither it nor its cursors
    ever leave a result (and its transaction) open."""
    if path is None:
        from . import config
        path = config.load().db_path
    path = str(path)
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    temp_dir = None if path == ":memory:" else Path(path).parent / "tmp"
    if temp_dir is not None:
        temp_dir.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + LOCK_WAIT_S
    cfg = {"memory_limit": MEMORY_LIMIT, "threads": str(THREADS)}
    while True:
        try:
            conn = duckdb.connect(path, read_only=read_only, config=cfg)
            break
        except duckdb.IOException as exc:
            text = str(exc).lower()
            if "lock" not in text and "being used by another process" not in text:
                raise
            if time.monotonic() >= deadline:
                raise Locked("database %s is locked by another process (waited %gs)"
                             % (path, LOCK_WAIT_S)) from exc
            time.sleep(0.2)
        except duckdb.ConnectionException:
            # same file already open in this process with a different config
            conn = duckdb.connect(path, read_only=read_only)
            break
    conn = Conn(conn)       # before the first query: schema_version() below reads with fetchone
    try:
        _settings(conn, temp_dir, extensions_dir(path))
        load_fts(conn)
        if not read_only:
            migrate(conn)
    except BaseException:
        conn.close()
        raise
    return conn


@contextlib.contextmanager
def transaction(conn):
    conn.execute("BEGIN TRANSACTION")
    try:
        yield conn
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except duckdb.Error:
            pass
        raise
    conn.execute("COMMIT")


def meta_get(conn, key: str, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key = ?", [key]).fetchone()
    return row[0] if row else default


def meta_set(conn, key: str, value) -> None:
    conn.execute("INSERT INTO meta VALUES (?, ?, (now() AT TIME ZONE 'UTC')) ON CONFLICT (key) DO "
                 "UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                 [key, None if value is None else str(value)])
