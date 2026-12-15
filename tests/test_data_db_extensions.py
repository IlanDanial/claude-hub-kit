"""hub.db: what DuckDB downloads stays next to the database, never in <home>\\.duckdb.

DuckDB keeps downloaded extensions (the hub needs one: full-text search, about 47 MB) in
<home>\\.duckdb\\extensions unless it is told otherwise. hub.db tells every connection it opens to
use <the database's folder>\\duckdb-extensions, so the hub writes nothing into the home folder and
`uninstall.ps1 -Purge` takes the download along with the data folder.

Nothing here installs or downloads anything. The tests ask a connection which folder it would
use (`current_setting('extension_directory')`, and the path a LOAD of an extension that does not
exist complains about); the download step runs against a stand-in connection that only records
what it is asked to do.
"""
from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

import conftest
from hub import config, db

NO_SUCH = "hub_test_no_such_extension"


def setting(conn) -> str:
    return conn.execute("SELECT current_setting('extension_directory')").fetchone()[0]


def looked_for(conn) -> str:
    """The file a LOAD of an extension that does not exist looks for (LOAD never downloads)."""
    with pytest.raises(duckdb.Error) as e:
        conn.execute("LOAD %s" % NO_SUCH)
    text = str(e.value)
    assert NO_SUCH + ".duckdb_extension" in text, text
    return text.split('"')[1]


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A home folder of this test's own, with nothing in it."""
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("USERPROFILE", str(h))
    monkeypatch.delenv("CLAUDE_HUB_DATA_DIR", raising=False)
    return h


def test_a_database_in_the_data_folder_keeps_its_extensions_there(home, tmp_path):
    data = tmp_path / "data"
    path = data / "hub.duckdb"
    want = data / "duckdb-extensions"
    assert db.extensions_dir(path) == want and db.EXTENSIONS_DIR == "duckdb-extensions"
    conn = db.open_db(path)
    try:
        assert Path(setting(conn)) == want
        assert Path(looked_for(conn)).is_relative_to(want)           # ...\<version>\<platform>\<name>
        cur = conn.cursor()                                          # the hub's threads work on cursors
        assert Path(setting(cur)) == want and Path(looked_for(cur)).is_relative_to(want)
        cur.close()
        again = db.open_db(path)                                     # a second connection in this process
        assert Path(setting(again)) == want
        again.close()
    finally:
        conn.close()
    ro = db.open_db(path, read_only=True)                            # a read-only one: set as well
    try:
        assert Path(setting(ro)) == want and Path(looked_for(ro)).is_relative_to(want)
        with pytest.raises(duckdb.Error):
            ro.execute("CREATE TABLE z(a INT)")
    finally:
        ro.close()
    # nothing went into the home folder, and nothing was downloaded: the folder comes with a download
    assert list(home.iterdir()) == [] and not want.exists()
    assert {p.name for p in data.iterdir()} <= {"hub.duckdb", "hub.duckdb.wal", "tmp"}


def test_without_hub_db_duckdb_would_use_the_home_folder(home):
    """Why hub.db sets it: a connection it did not open looks in <home>\\.duckdb\\extensions. (DuckDB
    reads the home folder once per process, so here it is the fake home of this run or of an
    earlier test: never the real one, and not a data folder.)"""
    raw = duckdb.connect(":memory:")
    try:
        assert setting(raw) == ""
        found = Path(looked_for(raw))
        assert found.parts[-5:-3] == (".duckdb", "extensions")       # <home>\.duckdb\extensions\<version>\<platform>\
        assert not found.is_relative_to(conftest.REAL_HOME / ".duckdb")
    finally:
        raw.close()
    assert list(home.iterdir()) == []                                # (looking creates nothing)


def test_an_in_memory_database_uses_the_data_folders(home, tmp_path, monkeypatch):
    assert db.extensions_dir(":memory:") == home / ".claude-hub" / "duckdb-extensions"
    data = tmp_path / "elsewhere"
    monkeypatch.setenv("CLAUDE_HUB_DATA_DIR", str(data))
    assert db.extensions_dir(":memory:") == data / "duckdb-extensions"
    conn = db.open_db(":memory:")
    try:
        assert Path(setting(conn)) == data / "duckdb-extensions"
        assert Path(looked_for(conn)).is_relative_to(data / "duckdb-extensions")
        assert db.schema_version(conn) == len(db.MIGRATIONS)
    finally:
        conn.close()
    assert not data.exists() and list(home.iterdir()) == []         # nothing is created for it


def test_the_folder_is_next_to_the_database_file(home, tmp_path, monkeypatch):
    cfg = config.load(tmp_path / "data")                             # the standard place: the data folder
    assert db.extensions_dir(cfg.db_path) == tmp_path / "data" / "duckdb-extensions"
    config.update({"db_path": str(tmp_path / "big disk" / "hub.duckdb")}, tmp_path / "data")
    cfg = config.load(tmp_path / "data")                             # db_path names another place
    assert db.extensions_dir(cfg.db_path) == tmp_path / "big disk" / "duckdb-extensions"
    monkeypatch.chdir(tmp_path)                                      # a relative name: made absolute
    assert db.extensions_dir("rel.duckdb") == tmp_path / "duckdb-extensions"
    conn = db.open_db(tmp_path / "big disk" / "hub.duckdb")          # a space in the path is fine
    try:
        assert Path(setting(conn)) == tmp_path / "big disk" / "duckdb-extensions"
    finally:
        conn.close()


class StandIn:
    """Stands in for a connection where the extension is not there yet. Nothing is downloaded:
    INSTALL only notes the folder it would have gone into."""

    def __init__(self, folder: str = "", offline: bool = False):
        self.folder, self.offline = folder, offline
        self.sql: list[str] = []
        self.installed_into = None

    def execute(self, sql, params=None):
        self.sql.append(sql.split("=")[0].split("(")[0].strip())
        if sql.startswith("SET extension_directory"):
            self.folder = params[0]
        elif sql == "INSTALL fts":
            if self.offline:
                raise duckdb.IOException("Failed to download extension")
            assert Path(self.folder).is_dir()                        # it is there before the download
            self.installed_into = self.folder
        elif sql.startswith("LOAD") and self.installed_into is None:
            raise duckdb.IOException("Extension not found")
        return self

    def fetchone(self):
        return (self.folder,)


def test_the_download_goes_into_the_extension_folder(home, tmp_path, monkeypatch):
    folder = tmp_path / "data" / "duckdb-extensions"
    conn = StandIn(str(folder))
    assert conftest.REAL_LOAD_FTS(conn) is True                      # the hub's own load_fts
    assert conn.sql == ["LOAD fts", "SELECT current_setting", "INSTALL fts", "LOAD fts"]
    assert conn.installed_into == str(folder) and folder.is_dir()
    # a connection that hub.db did not open (no folder set): the data folder's, never the home's
    monkeypatch.setenv("CLAUDE_HUB_DATA_DIR", str(tmp_path / "other"))
    conn = StandIn()
    assert db.install_fts(conn) is True
    assert conn.sql == ["SELECT current_setting", "SET extension_directory", "INSTALL fts", "LOAD fts"]
    assert conn.installed_into == str(tmp_path / "other" / "duckdb-extensions")
    assert list(home.iterdir()) == []


def test_no_download_possible_means_no_full_text_search_not_an_error(home, tmp_path):
    conn = StandIn(str(tmp_path / "data" / "duckdb-extensions"), offline=True)
    assert conftest.REAL_LOAD_FTS(conn) is False and conn.installed_into is None
    blocked = tmp_path / "a-file"
    blocked.write_text("x", encoding="utf-8")                        # the folder can't be made
    assert db.install_fts(StandIn(str(blocked / "duckdb-extensions"))) is False


def test_the_test_run_never_installs(tmp_path):
    """Every test's hub.db uses conftest's loader, which only ever LOADs."""
    assert db.load_fts is conftest._load_fts_offline and conftest.REAL_LOAD_FTS is not db.load_fts

    class Refuses(StandIn):
        def execute(self, sql, params=None):
            self.sql.append(sql)
            raise duckdb.IOException("Extension not found")

    conn = Refuses(str(tmp_path / "duckdb-extensions"))
    assert conftest._load_fts_offline(conn) is False
    assert conn.sql and all(s.startswith("LOAD ") for s in conn.sql)
    if not conftest.LIVE:
        assert not conftest.FTS_SEED.exists() and conn.sql == ["LOAD fts"]


@pytest.mark.skipif(not conftest.LIVE, reason="set CLAUDE_HUB_LIVE=1: needs the copy of the fts extension this PC has")
def test_live_the_seeded_copy_loads_without_a_download(home, tmp_path):
    if not any(conftest.FTS_SEED.glob("*/*/fts.duckdb_extension")):
        pytest.skip("this PC has no fts extension to copy (no hub has run here)")
    assert conftest.fts_available()
    conn = db.open_db(tmp_path / "data" / "hub.duckdb")
    try:
        assert conn.execute("SELECT loaded FROM duckdb_extensions() WHERE extension_name = 'fts'").fetchone()[0] is True
    finally:
        conn.close()
    assert not (tmp_path / "data" / "duckdb-extensions").exists() and list(home.iterdir()) == []
