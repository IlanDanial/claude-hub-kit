"""Shared test setup: every test runs on a fake home and a temp data dir.

At import, before any `hub` module is loaded, this file

* points USERPROFILE (and HOMEDRIVE/HOMEPATH), APPDATA and LOCALAPPDATA at fresh folders under one
  temp folder for the run, CLAUDE_HUB_DATA_DIR at a temp data dir and CLAUDE_HUB_GUARD_SETTINGS at
  a file that does not exist: no test reads the real home, a real hub's data or a guard that
  happens to be installed on this PC;
* removes inherited CLAUDE*/ANTHROPIC_* variables (a run started from inside a Claude Code
  session would otherwise carry that session's identity), except the switches below.

It also stops DuckDB from downloading its fts extension: `db.load_fts` is replaced by a loader that
never installs. The hub keeps the extension in <a database's folder>\\duckdb-extensions, which is
empty for a test's database, so the loader gives False and search uses its scan (the default run
needs no network). With CLAUDE_HUB_LIVE=1 the copy this PC already has is put into FTS_SEED once
and loaded from there.

Opt-in switches (environment variables; everything they enable is skipped otherwise):

  CLAUDE_HUB_LIVE=1   read-only tests on the data of whoever runs them: their own Claude folders
                      (<home>\\.claude and <home>\\.claude-*), read directly or through `live_hub`.
                      They skip when the PC has no Claude data.
  CLAUDE_HUB_E2E=1    tests that start real throwaway Claude sessions (tests/test_*_e2e.py):
      CLAUDE_HUB_E2E_CONFIG   a config.json whose `profiles` are the accounts to use (required)
      CLAUDE_HUB_E2E_SCRATCH  a folder that is trusted for those accounts; live sessions run in
                              a new subfolder of it, removed afterwards
      CLAUDE_HUB_E2E_MODEL    the model to use (default: haiku)

Helpers: LIVE, E2E, REAL_HOME, REAL_ENV, FTS_SEED, free_port(), real_profiles(), real_environment(),
fts_available(), ingest_sample(), real_holders().

Fixtures:
  real_env      (function) the real home variables back for one test: needed where code runs the
                claude program for a real account.
  live_hub      (session, LIVE) a temp hub DB filled read-only from the user's own Claude folders
                by ONE roster refresh and ONE bounded ingest pass, then left alone.
  real_hub      (session) a private temp hub DB with the current schema. Empty by default; with
                CLAUDE_HUB_LIVE=1 it also holds the user's own roster and session rows.
  board_db      real_hub with an empty board (tasks and claims cleared around each test).
  board_server  the real hub server (uvicorn in a thread, the real board/alerts/roster code) on
                a free port over real_hub, with its own token in a temp config.json.
  e2e_cfg       (session, E2E) the Config built from CLAUDE_HUB_E2E_CONFIG in a temp data dir.
"""
from __future__ import annotations

import atexit
import contextlib
import json
import os
import re
import secrets
import shutil
import socket
import tempfile
import threading
import time
import types
from pathlib import Path

import pytest

LIVE = os.environ.get("CLAUDE_HUB_LIVE") == "1"
E2E = os.environ.get("CLAUDE_HUB_E2E") == "1"

_HOME_VARS = ("USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA")
REAL_ENV = {k: os.environ.get(k) for k in _HOME_VARS}
REAL_HOME = Path(REAL_ENV["USERPROFILE"] or Path.home())

SESSION_TMP = Path(os.path.realpath(tempfile.mkdtemp(prefix="claude-hub-tests-")))
FAKE_HOME = SESSION_TMP / "home"
_FAKE_ENV = {
    "USERPROFILE": str(FAKE_HOME),
    "HOMEDRIVE": os.path.splitdrive(str(FAKE_HOME))[0],
    "HOMEPATH": os.path.splitdrive(str(FAKE_HOME))[1],
    "APPDATA": str(FAKE_HOME / "AppData" / "Roaming"),
    "LOCALAPPDATA": str(FAKE_HOME / "AppData" / "Local"),
    "CLAUDE_HUB_DATA_DIR": str(SESSION_TMP / "hub-data"),
    "CLAUDE_HUB_GUARD_SETTINGS": str(SESSION_TMP / "no-guard" / "duet-settings.json"),
}
_KEEP_PREFIXES = ("CLAUDE_HUB_LIVE", "CLAUDE_HUB_E2E", "CLAUDE_HUB_CLAUDE_EXE")


def _isolate() -> None:
    for sub in ("home/AppData/Roaming", "home/AppData/Local", "hub-data"):
        (SESSION_TMP / sub).mkdir(parents=True, exist_ok=True)
    for key in list(os.environ):
        up = key.upper()
        if up.startswith(("CLAUDE", "ANTHROPIC_")) and not up.startswith(_KEEP_PREFIXES):
            del os.environ[key]
    os.environ.update(_FAKE_ENV)


_isolate()
atexit.register(shutil.rmtree, str(SESSION_TMP), True)


def pytest_report_header(config):
    return ["claude-hub tests: fake home %s; live=%s e2e=%s" % (FAKE_HOME, LIVE, E2E)]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# --------------------------------------------------------------------------------------
# DuckDB's fts extension (the hub keeps it in <a database's folder>\duckdb-extensions; installing
# it needs the network)
# --------------------------------------------------------------------------------------
# CLAUDE_HUB_LIVE=1 only: a copy of the fts extension this PC already has, laid out like the hub's
# own extension folder (<DuckDB version>\<platform>\fts.duckdb_extension), so that it can also be
# copied into a trial hub's data folder as its duckdb-extensions. Not there in the default run.
FTS_SEED = SESSION_TMP / "duckdb-extensions"
REAL_LOAD_FTS = None        # hub.db.load_fts as the hub has it (set while the loader below replaces it)


def _load_fts_offline(conn) -> bool:
    """LOAD only, never INSTALL: from the connection's own extension folder, else from the seeded
    copy (by its file name). No network either way."""
    try:
        conn.execute("LOAD fts")
        return True
    except Exception:  # noqa: BLE001 - not there: a test's database has its own, empty folder
        pass
    for file in sorted(FTS_SEED.glob("*/*/fts.duckdb_extension")):
        try:
            conn.execute("LOAD '%s'" % str(file).replace("'", "''"))
            return True
        except Exception:  # noqa: BLE001 - a copy made for another DuckDB version or platform
            continue
    return False


def _seed_fts_from_real_home() -> None:
    """LIVE only: copy the fts extension this PC already has into FTS_SEED. It is looked for where
    DuckDB keeps it by default (<home>\\.duckdb\\extensions: the hub's place before) and in the
    standard data folder (<home>\\.claude-hub\\duckdb-extensions: the hub's place now). No other
    file of the real home is read."""
    for folder in (REAL_HOME / ".duckdb" / "extensions", REAL_HOME / ".claude-hub" / "duckdb-extensions"):
        for src in folder.glob("*/*/fts.duckdb_extension*"):
            dst = FTS_SEED / src.parent.parent.name / src.parent.name / src.name
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)
            except OSError:
                pass


@pytest.fixture(scope="session", autouse=True)
def _fts_without_network():
    global REAL_LOAD_FTS
    from hub import db
    if LIVE:
        _seed_fts_from_real_home()
    real = REAL_LOAD_FTS = db.load_fts
    db.load_fts = _load_fts_offline
    yield
    db.load_fts = real


def fts_available() -> bool:
    """Can DuckDB's fts extension be loaded in this run (without the network)?"""
    import duckdb
    conn = duckdb.connect(":memory:")
    try:
        return _load_fts_offline(conn)
    finally:
        conn.close()


# --------------------------------------------------------------------------------------
# the data of whoever runs the tests (CLAUDE_HUB_LIVE=1), read-only
# --------------------------------------------------------------------------------------
@contextlib.contextmanager
def real_environment():
    """The real home variables for the duration of the block (the data dir stays the temp one)."""
    saved = {k: os.environ.get(k) for k in _HOME_VARS}
    try:
        for k in _HOME_VARS:
            if REAL_ENV[k] is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = REAL_ENV[k]
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@pytest.fixture
def real_env():
    with real_environment():
        yield REAL_HOME


def real_profiles() -> list:
    """The Claude config dirs of whoever runs the tests, as hub.config.Profile objects with
    dispatch=False: <home>\\.claude (id "default", env_unset) and every <home>\\.claude-<name>
    (id from the name) that holds a `projects` folder. Nothing is read from them here."""
    from hub import config
    out, seen = [], set()
    named = sorted((p for p in REAL_HOME.glob(".claude-*") if p.is_dir()), key=lambda p: p.name.lower())
    for d in [REAL_HOME / ".claude"] + named:
        if not (d / "projects").is_dir():
            continue
        if d.name == ".claude":
            pid, unset = "default", True
        else:
            pid = re.sub(r"[^a-z0-9_-]+", "-", d.name[len(".claude-"):].lower()).strip("-_")[:24]
            unset = False
        if not config.valid_profile_id(pid) or pid in seen:
            continue
        seen.add(pid)
        out.append(config.Profile(id=pid, config_dir=d, env_unset=unset, dispatch=False))
    return out


INGEST_MAX_FILE = 32 * 1024 * 1024       # one transcript
INGEST_MAX_TOTAL = 200 * 1024 * 1024     # the whole sample
INGEST_MAX_SECONDS = 90
INGEST_RECENT = 5                        # besides the roster's sessions: the newest few per profile


def ingest_sample(conn, profiles) -> dict:
    """One bounded ingest pass, read-only: the transcripts of the sessions on the roster, plus the
    few most recent other sessions of each profile. Subagent files are left out."""
    from hub import ingest
    on_roster = {(p, s) for p, s in conn.execute("SELECT profile, session_id FROM roster").fetchall()}
    picked = []
    for prof in profiles:
        files = [f for f in ingest.discover(prof) if not f.is_subagent and 0 < f.size <= INGEST_MAX_FILE]
        files.sort(key=lambda f: f.mtime, reverse=True)
        mine = [f for f in files if (prof.id, f.session_id) in on_roster]
        recent = [f for f in files if (prof.id, f.session_id) not in on_roster and f.size <= 2 * 1024 * 1024]
        picked += mine + recent[:INGEST_RECENT]
    stats = {"files": 0, "bytes": 0, "skipped": 0, "errors": []}
    deadline = time.monotonic() + INGEST_MAX_SECONDS
    for info in sorted(picked, key=lambda f: f.mtime, reverse=True):
        if stats["bytes"] + info.size > INGEST_MAX_TOTAL or time.monotonic() >= deadline:
            stats["skipped"] += 1
            continue
        try:
            ingest.ingest_file(conn, info, None, deadline)
            stats["files"] += 1
            stats["bytes"] += info.size
        except Exception as e:  # noqa: BLE001 - one unreadable file must not hide the rest
            stats["errors"].append("%s: %s" % (type(e).__name__, str(e)[:120]))
    return stats


@pytest.fixture(scope="session")
def live_hub(tmp_path_factory):
    """A temp hub over the user's own Claude data, read-only: .conn, .cfg, .profiles, .data_dir,
    .rows (roster.list_sessions(conn, 7) right after the refresh), .errors, .ingested."""
    if not LIVE:
        pytest.skip("set CLAUDE_HUB_LIVE=1 to run the read-only tests on this PC's own Claude data")
    profiles = real_profiles()
    if not profiles:
        pytest.skip("no Claude data on this PC (no .claude folder with projects in the home folder)")
    from hub import config, db, roster
    data = tmp_path_factory.mktemp("live-hub")
    conn = db.open_db(data / "hub.duckdb")
    with real_environment():
        roster.refresh(conn, profiles)      # `claude agents --json --all` + sessions/*.json + job cards
    errors = json.loads(db.meta_get(conn, "roster_errors") or "{}")
    ingested = ingest_sample(conn, profiles)
    rows = roster.list_sessions(conn, 7)
    if not rows:
        conn.close()
        pytest.skip("this PC's Claude folders hold no session from the last 7 days")
    cfg = config.Config(profiles=profiles, data_dir=data, db_path=data / "hub.duckdb", port=free_port(),
                        api_token="live-test-" + secrets.token_hex(16),
                        hook_secret="live-hook-" + secrets.token_hex(16),
                        path=data / "config.json", dispatch_enabled=False, pc_name="test-pc")
    yield types.SimpleNamespace(conn=conn, cfg=cfg, profiles=profiles, data_dir=data, rows=rows,
                                errors=errors, ingested=ingested)
    try:
        conn.close()
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------------------
# a hub DB for the board and server tests
# --------------------------------------------------------------------------------------
def _copy_rows(src, dst) -> int:
    """The roster and the (non-subagent) session rows of one hub DB into another."""
    n = 0
    for table, where in (("roster", "TRUE"), ("sessions", "NOT is_subagent")):
        cols = [r[0] for r in src.execute("SELECT column_name FROM information_schema.columns WHERE table_name = ? "
                                          "ORDER BY ordinal_position", [table]).fetchall()]
        rows = src.execute("SELECT %s FROM %s WHERE %s" % (", ".join(cols), table, where)).fetchall()
        if rows:
            dst.executemany("INSERT INTO %s(%s) VALUES (%s) ON CONFLICT DO NOTHING"
                            % (table, ", ".join(cols), ", ".join("?" for _ in cols)), rows)
        n += len(rows) if table == "roster" else 0
    return n


@pytest.fixture(scope="session")
def real_hub(tmp_path_factory, request):
    from hub import db, search
    d = tmp_path_factory.mktemp("hubcopy")
    conn = db.open_db(d / "hub.duckdb")
    source = "an empty hub DB (CLAUDE_HUB_LIVE=1 fills it from this PC's own sessions)"
    if LIVE and real_profiles():
        try:
            n = _copy_rows(request.getfixturevalue("live_hub").conn, conn)
            source = "this PC's own sessions (%d roster rows), read-only" % n
        except pytest.skip.Exception:
            pass
    # a session's display title, the way every consumer shows it: the sessions table's title
    # (custom title, else the first typed prompt, else the AI title), else the roster name
    rows = conn.execute(
        "SELECT r.profile, r.session_id, r.live, r.kind, r.name, %s FROM roster r "
        "LEFT JOIN sessions s USING (profile, session_id) ORDER BY r.live DESC, r.profile"
        % search.title_sql("s")).fetchall()

    def one_line(t):
        return " ".join(str(t).replace("﻿", " ").split())

    ns = types.SimpleNamespace(conn=conn, source=source, dir=d, roster=[
        {"profile": p, "session_id": s, "live": lv, "kind": k, "name": nm,
         "title": one_line(t) if t else (one_line(nm) if nm else None)} for p, s, lv, k, nm, t in rows])
    yield ns
    try:
        conn.close()
    except Exception:  # noqa: BLE001
        pass
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def board_db(real_hub):
    """real_hub with an empty board (tasks and claims cleared before and after each test)."""
    c = real_hub.conn
    c.execute("DELETE FROM claims")
    c.execute("DELETE FROM tasks")
    yield real_hub
    c.execute("DELETE FROM claims")
    c.execute("DELETE FROM tasks")


def real_holders(real_hub, n: int = 2) -> list[tuple[str, str, str | None]]:
    """(profile, session_id, title) of n sessions to act as claim holders: sessions of the hub
    copy, live ones first (there are some with CLAUDE_HUB_LIVE=1); literal ids fill the rest."""
    out = []
    for r in sorted(real_hub.roster, key=lambda r: not r["live"]):
        if r["kind"] in ("background", "bg"):
            continue
        out.append((r["profile"], r["session_id"], r["title"]))
        if len(out) == n:
            return out
    while len(out) < n:
        out.append(("team" if len(out) % 2 else "personal", "holder-%d-0000-4000-8000-000000000000" % len(out), None))
    return out


@pytest.fixture(scope="session")
def board_server(real_hub, tmp_path_factory):
    import uvicorn

    from hub import alerts, board, capacity, roster, search, server
    from test_server_fakes import FakeConfig, FakeIngest, FakeMessaging, make_cfg

    data = tmp_path_factory.mktemp("board-hub-data")
    port = free_port()
    cfg = make_cfg()
    cfg.api_token = "board-test-" + secrets.token_hex(16)
    cfg.hook_secret = "board-hook-" + secrets.token_hex(16)
    cfg.port = port
    cfg.data_dir = data
    (data / "config.json").write_text(json.dumps({"api_token": cfg.api_token, "hook_secret": cfg.hook_secret,
                                                  "port": port}), encoding="utf-8")
    lib = types.SimpleNamespace(config=FakeConfig(cfg), board=board, alerts=alerts, roster=roster,
                                capacity=capacity, search=search, messaging=FakeMessaging(), ingest=FakeIngest(),
                                db=types.SimpleNamespace())
    hub = server.Hub(cfg, real_hub.conn.cursor(), lib, ingest=False, roster=False)
    app = server.create_app(hub, background=False)
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on"))
    t = threading.Thread(target=srv.run, name="board-test-hub", daemon=True)
    t.start()
    deadline = time.time() + 20
    while not srv.started and time.time() < deadline:
        time.sleep(0.05)
    if not srv.started:
        pytest.fail("test hub did not start")
    yield types.SimpleNamespace(hub=hub, cfg=cfg, port=port, token=cfg.api_token, data_dir=data,
                                config_path=data / "config.json", url="http://127.0.0.1:%d" % port, real=real_hub)
    srv.should_exit = True
    t.join(15)


# --------------------------------------------------------------------------------------
# real throwaway sessions (CLAUDE_HUB_E2E=1)
# --------------------------------------------------------------------------------------
E2E_MODEL = os.environ.get("CLAUDE_HUB_E2E_MODEL") or "haiku"


@pytest.fixture(scope="session")
def e2e_cfg(tmp_path_factory):
    """The accounts to start real sessions under: the `profiles` (and permission_mode,
    guard_settings) of the config.json named by CLAUDE_HUB_E2E_CONFIG, loaded into a temp data dir."""
    if not E2E:
        pytest.skip("set CLAUDE_HUB_E2E=1 to run the tests that start real Claude sessions")
    src = os.environ.get("CLAUDE_HUB_E2E_CONFIG")
    if not src or not Path(src).is_file():
        pytest.skip("CLAUDE_HUB_E2E_CONFIG must name a config.json that lists the profiles to use")
    from hub import config
    raw = json.loads(Path(src).read_text(encoding="utf-8-sig"))
    data = tmp_path_factory.mktemp("e2e-hub-data")
    cfg = config.update({k: raw[k] for k in ("profiles", "permission_mode", "guard_settings") if k in raw}, data)
    if not cfg.dispatch_profiles():
        pytest.skip("the config named by CLAUDE_HUB_E2E_CONFIG has no profile with dispatch=true")
    return cfg


def require_trusted(cfg, folder) -> None:
    """Skip, before any session is started, unless `folder` is trusted for every dispatch profile
    of `cfg` (`claude --bg` needs a trusted folder). Read-only: trust is never recorded here."""
    from hub import dispatch
    with real_environment():
        untrusted = [p.id for p in cfg.dispatch_profiles() if dispatch.is_trusted(p, str(folder)) is not True]
    if untrusted:
        pytest.skip("CLAUDE_HUB_E2E_SCRATCH is not a trusted folder for %s: start Claude Code there once under "
                    "that account and accept the folder-trust prompt" % ", ".join(untrusted))


@pytest.fixture(scope="session")
def e2e_scratch():
    """A new folder under CLAUDE_HUB_E2E_SCRATCH (a parent that is trusted for the accounts, and
    not inside a git repository), removed after the run. Tests that need live sessions call
    require_trusted() first."""
    if not E2E:
        pytest.skip("set CLAUDE_HUB_E2E=1 to run the tests that start real Claude sessions")
    parent = os.environ.get("CLAUDE_HUB_E2E_SCRATCH")
    if not parent or not Path(parent).is_dir():
        pytest.skip("CLAUDE_HUB_E2E_SCRATCH must name a folder that is trusted for the accounts")
    d = Path(parent) / ("_hub-e2e-" + secrets.token_hex(4))
    d.mkdir()
    yield d
    shutil.rmtree(d, ignore_errors=True)
