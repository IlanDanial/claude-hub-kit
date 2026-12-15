"""hub/board.py: tasks and claims semantics on a private temp hub DB (see conftest.real_hub).

Holders are literal session ids (with CLAUDE_HUB_LIVE=1: the user's own live sessions, so the
board shows their titles). Folders are under the test's tmp_path (nothing real is claimed)."""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest

from conftest import real_holders
from hub import alerts, board

NOW = datetime.now(timezone.utc).replace(tzinfo=None)


@pytest.fixture
def two(board_db):
    (pa, a, ta), (pb, b, tb) = real_holders(board_db, 2)
    return board_db.conn, dict(profile=pa, session_id=a, title=ta), dict(profile=pb, session_id=b, title=tb)


def who(x):
    return dict(profile=x["profile"], session_id=x["session_id"])


# ---------------------------------------------------------------------------- resource keys
def test_normalize_resource_forms(tmp_path):
    home = board.HOME                      # the test run's fake home (conftest)
    drive = home[0].lower()
    k = "path:" + board.norm_path(home + r"\Code\Project-Alpha")
    assert k == "path:" + board.norm_path(home) + "/code/project-alpha" and k.startswith("path:%s:/" % drive)
    for form in [home + "\\Code\\Project-Alpha\\", home + "/code/project-alpha", "~/Code/Project-Alpha",
                 "~\\code\\Project-Alpha", "path:" + home.upper() + "\\CODE\\project-alpha",
                 "$env:USERPROFILE\\Code\\Project-Alpha", "%USERPROFILE%\\Code\\Project-Alpha",
                 "/" + drive + home[2:].replace("\\", "/") + "/Code/Project-Alpha",
                 home + "\\Code\\x\\..\\Project-Alpha"]:
        assert board.normalize_resource(form) == (k, "path"), form
    assert board.normalize_resource("rel/dir", cwd=str(tmp_path))[0] == "path:" + board.norm_path(str(tmp_path / "rel" / "dir"))
    for name, key in [("chrome", "chrome"), ("Browser", "chrome"), ("claude-in-chrome", "chrome"),
                      ("heavy-job", "heavy-job"), ("heavy", "heavy-job")]:
        assert board.normalize_resource(name) == (key, key)
    assert board.normalize_resource("Port:8081") == ("port:8081", "other")
    assert board.display(k) == "~/code/project-alpha"


@pytest.mark.parametrize("bad", ["", "project-alpha", "rel\\path", "C:\\", "C:", "~", "~/Code", "C:\\Users",
                                 "~/Downloads", "~/AppData", "has space"])
def test_normalize_resource_rejects(bad):
    with pytest.raises(board.BoardError):
        board.normalize_resource(bad)


def test_8dot3_and_junction_resolve_to_one_key(tmp_path):
    import ctypes
    import os
    import subprocess
    real = tmp_path / "LongFolderName"
    real.mkdir()
    buf = ctypes.create_unicode_buffer(1024)
    n = ctypes.windll.kernel32.GetShortPathNameW(str(real), buf, 1024)
    if 0 < n < 1024 and "~" in buf.value:
        assert board.norm_path(buf.value) == board.norm_path(str(real))
    link = tmp_path / "jn"
    r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(real)], capture_output=True, text=True)
    if r.returncode == 0:
        try:
            assert board.norm_path(str(link / "sub")) == board.norm_path(str(real / "sub"))
        finally:
            os.rmdir(link)


def test_overlap_rules():
    p = "path:c:/users/alex/code/"
    assert board.overlaps(p + "proj", p + "proj/src")          # parent vs child
    assert board.overlaps(p + "proj/src", p + "proj")          # child vs parent
    assert board.overlaps(p + "proj", p + "proj")
    assert not board.overlaps(p + "proj", p + "proj2")         # sibling with a shared prefix
    assert not board.overlaps(p + "proj/a", p + "proj/b")
    assert not board.overlaps("heavy-job", "chrome") and board.overlaps("chrome", "chrome")
    assert board.covers(p + "proj", p + "proj/src") and not board.covers(p + "proj/src", p + "proj")


# ---------------------------------------------------------------------------- claims
def test_claim_conflict_returns_the_holder(two, tmp_path):
    conn, a, b = two
    proj = str(tmp_path / "proj")
    r = board.claim(conn, [proj], purpose="refactor", **who(a))
    assert r["ok"] and len(r["claims"]) == 1 and r["claims"][0]["holder_session"] == a["session_id"]
    r = board.claim(conn, [proj], purpose="tests", **who(b))
    assert not r["ok"] and "claims" not in r
    c = r["conflicts"][0]
    assert (c["holder_session"], c["holder_profile"], c["purpose"]) == (a["session_id"], a["profile"], "refactor")
    assert c["session_title"] == a["title"]          # the holder's title (None for a literal id)
    assert c["expires_at"] > NOW and c["active"]
    assert [x["holder_session"] for x in board.active_claims(conn)] == [a["session_id"]]


def test_subpath_overlap_both_ways_and_siblings(two, tmp_path):
    conn, a, b = two
    parent, child, sibling = str(tmp_path / "proj"), str(tmp_path / "proj" / "src" / "deep"), str(tmp_path / "proj2")
    assert board.claim(conn, [child], **who(a))["ok"]
    assert not board.claim(conn, [parent], **who(b))["ok"]       # parent blocked by a held child
    assert board.claim(conn, [sibling], **who(b))["ok"]          # shared name prefix, different folder
    board.release(conn, session_id=a["session_id"])
    assert board.claim(conn, [parent], **who(a))["ok"]
    assert not board.claim(conn, [child], **who(b))["ok"]        # child blocked by a held parent


def test_own_claims_renew_instead_of_conflicting(two, tmp_path):
    conn, a, _ = two
    proj = str(tmp_path / "proj")
    first = board.claim(conn, [proj], ttl_minutes=10, now=NOW, **who(a))["claims"][0]
    again = board.claim(conn, [proj, str(tmp_path / "proj" / "sub")], ttl_minutes=30, now=NOW + timedelta(minutes=1), **who(a))
    assert again["ok"] and len(again["claims"]) == 1                  # the sub folder is covered
    c = again["claims"][0]
    assert c["id"] == first["id"] and c["renewed"] and c["expires_at"] == NOW + timedelta(minutes=31)


def test_all_or_nothing(two, tmp_path):
    conn, a, b = two
    assert board.claim(conn, ["heavy-job"], **who(a))["ok"]
    r = board.claim(conn, [str(tmp_path / "free"), "heavy-job", "chrome"], **who(b))
    assert not r["ok"] and [c["resource"] for c in r["conflicts"]] == ["heavy-job"]
    assert {c["resource"] for c in board.active_claims(conn)} == {"heavy-job"}    # nothing of b's got in


def test_ttl_expiry_frees_the_lease(two, tmp_path):
    conn, a, b = two
    proj = str(tmp_path / "proj")
    assert board.claim(conn, [proj], ttl_minutes=30, now=NOW, **who(a))["ok"]
    assert not board.claim(conn, [proj], now=NOW + timedelta(minutes=29), **who(b))["ok"]
    assert board.check(conn, [proj + "\\f.py"], session_id=b["session_id"], now=NOW + timedelta(minutes=29))["allowed"] is False
    assert board.check(conn, [proj + "\\f.py"], session_id=b["session_id"], now=NOW + timedelta(minutes=31))["allowed"]
    r = board.claim(conn, [proj], now=NOW + timedelta(minutes=31), **who(b))
    assert r["ok"] and r["claims"][0]["holder_session"] == b["session_id"]
    old = conn.execute("SELECT release_reason, released_at FROM claims WHERE holder_session = ?",
                       [a["session_id"]]).fetchone()
    assert old == ("expired", NOW + timedelta(minutes=30))
    assert not board.renew(conn, now=NOW + timedelta(minutes=32), session_id=a["session_id"])["ok"]


def test_renew_extends_and_reports_missing(two, tmp_path):
    conn, a, _ = two
    proj = str(tmp_path / "proj")
    board.claim(conn, [proj, "heavy-job"], ttl_minutes=5, now=NOW, **who(a))
    r = board.renew(conn, session_id=a["session_id"], ttl_minutes=60, now=NOW + timedelta(minutes=4))
    assert r["ok"] and {c["expires_at"] for c in r["renewed"]} == {NOW + timedelta(minutes=64)}
    r = board.renew(conn, session_id=a["session_id"], resources=["chrome"], now=NOW + timedelta(minutes=5))
    assert not r["ok"] and r["missing"] == ["chrome"]
    with pytest.raises(board.BoardError):
        board.renew(conn, session_id=a["session_id"], ttl_minutes=100000)


def test_release_rules(two, tmp_path):
    conn, a, b = two
    proj, other = str(tmp_path / "proj"), str(tmp_path / "other")
    board.claim(conn, [proj + "\\src", "heavy-job"], **who(a))
    board.claim(conn, [other], **who(b))
    r = board.release(conn, session_id=a["session_id"], resources=[proj])         # releases what's under it
    assert [c["display"] for c in r["released"]] == [board.display("path:" + board.norm_path(proj + "\\src"))]
    r = board.release(conn, session_id=a["session_id"], resources=[other])        # not a's
    assert not r["released"] and r["not_yours"][0]["holder_session"] == b["session_id"]
    cid = r["not_yours"][0]["id"]
    r = board.release(conn, session_id=a["session_id"], claim_ids=[cid], force=True)
    assert r["released"][0]["release_reason"] == "forced"
    r = board.release(conn, session_id=a["session_id"])                           # all of a's
    assert [c["resource"] for c in r["released"]] == ["heavy-job"]
    assert board.active_claims(conn) == []


def test_concurrent_claims_are_atomic(board_db, tmp_path):
    """16 threads (own cursors, like the server's request threads) race. Same folder: exactly one
    wins. A parent and its (sibling) children: no two winners overlap, and a winning parent wins
    alone. The holders are 16 distinct literal ids."""
    conn = board_db.conn
    base = tmp_path / "race"
    for rnd in range(8):
        conn.execute("DELETE FROM claims")
        if rnd % 2 == 0:
            paths = [str(base / "same")] * 16
        else:
            paths = [str(base / "p") if i % 2 else str(base / "p" / ("c%d" % i)) for i in range(16)]
        wins, errors = [], []
        go = threading.Barrier(16)

        def worker(i):
            cur = conn.cursor()
            try:
                go.wait()
                r = board.claim(cur, [paths[i]], profile="team", session_id="racer-%d-%d" % (rnd, i))
                if r["ok"]:
                    wins.append(i)
            except Exception as e:  # noqa: BLE001
                errors.append(repr(e))
            finally:
                cur.close()
        ts = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(30)
        assert not errors, errors
        held = [r[0] for r in conn.execute("SELECT resource FROM claims WHERE released_at IS NULL").fetchall()]
        assert len(held) == len(wins) >= 1
        assert not any(board.overlaps(x, y) for i, x in enumerate(held) for y in held[i + 1:]), (rnd, held)
        if rnd % 2 == 0 or any(w % 2 for w in wins):
            assert len(wins) == 1, (rnd, wins)


# ---------------------------------------------------------------------------- check (guard)
def test_check(two, tmp_path):
    conn, a, b = two
    proj = tmp_path / "proj"
    board.claim(conn, [str(proj)], **who(a))
    assert board.check(conn, [str(proj / "src" / "x.py")], session_id=b["session_id"])["allowed"] is False
    res = board.check(conn, [str(proj / "x.py")], session_id=b["session_id"])
    assert res["conflict"]["holder_session"] == a["session_id"] and res["path"].endswith("/proj/x.py")
    assert board.check(conn, [str(proj / "x.py")], session_id=a["session_id"])["allowed"]          # own claim
    assert board.check(conn, [str(tmp_path / "proj2" / "x.py")], session_id=b["session_id"])["allowed"]
    assert board.check(conn, [str(tmp_path)], session_id=b["session_id"])["allowed"]            # parent of a claim: allowed
    assert board.check(conn, [str(proj / "*.py")], session_id=b["session_id"])["allowed"] is False   # wildcard cut
    assert board.check(conn, ["not a path", ""], session_id=b["session_id"])["allowed"]
    assert board.check(conn, ["x.py"], session_id=b["session_id"], cwd=str(proj))["allowed"] is False


# ---------------------------------------------------------------------------- tasks
def test_task_start_queue_and_handover(two, tmp_path):
    conn, a, b = two
    proj = str(tmp_path / "proj")
    ra = board.start_task(conn, title="Refactor ingest", scope=[proj], detail="step 1", **who(a))
    assert ra["ok"] and ra["task"]["status"] == "active" and ra["claims"][0]["task_id"] == ra["task"]["id"]
    rb = board.start_task(conn, title="Run the test suite", scope=[proj + "\\tests", "heavy-job"], **who(b))
    assert not rb["ok"] and rb["task"]["status"] == "queued"
    assert rb["conflicts"][0]["task_title"] == "Refactor ingest"
    assert {c["holder_session"] for c in board.active_claims(conn)} == {a["session_id"]}   # queued holds nothing
    snap = board.board(conn)
    q = next(t for t in snap["open"] if t["id"] == rb["task"]["id"])
    assert q["waiting_for"] and not q["ready"]
    # retry while still held: stays queued
    r = board.update_task(conn, rb["task"]["id"], session_id=b["session_id"], status="active")
    assert not r["ok"] and r["task"]["status"] == "queued"
    # a finishes: its claims go, b becomes READY, then active
    done = board.finish_task(conn, ra["task"]["id"], session_id=a["session_id"], result="merged")
    assert done["task"]["status"] == "done" and [c["release_reason"] for c in done["released"]] == ["task_done"]
    assert next(t for t in board.board(conn)["open"] if t["id"] == rb["task"]["id"])["ready"]
    r = board.update_task(conn, rb["task"]["id"], session_id=b["session_id"], status="active")
    assert r["ok"] and r["task"]["status"] == "active" and len(r["claims"]) == 2


def test_task_ownership_and_validation(two):
    conn, a, b = two
    t = board.start_task(conn, title="mine", **who(a))["task"]
    with pytest.raises(board.BoardError, match="belongs to"):
        board.update_task(conn, t["id"], session_id=b["session_id"], detail="x")
    with pytest.raises(board.BoardError, match="belongs to"):
        board.finish_task(conn, t["id"], session_id=b["session_id"])
    assert board.update_task(conn, t["id"], session_id=b["session_id"], detail="noted", force=True)["task"]["detail"] == "noted"
    with pytest.raises(board.BoardError):
        board.update_task(conn, t["id"], session_id=a["session_id"], status="bogus")
    with pytest.raises(board.BoardError):
        board.update_task(conn, 999999, session_id=a["session_id"], detail="x")
    with pytest.raises(board.BoardError):
        board.start_task(conn, title="  ", **who(a))
    board.finish_task(conn, t["id"], session_id=a["session_id"], status="failed", result="nope")
    with pytest.raises(board.BoardError, match="already failed"):
        board.update_task(conn, t["id"], session_id=a["session_id"], status="active")


def test_claims_attach_to_the_one_active_task(two, tmp_path):
    conn, a, _ = two
    t = board.start_task(conn, title="Browser work", **who(a))["task"]
    c = board.claim(conn, ["chrome"], **who(a))["claims"][0]
    assert c["task_id"] == t["id"]
    assert [x["resource"] for x in board.finish_task(conn, t["id"], session_id=a["session_id"])["released"]] == ["chrome"]


def test_active_task_that_lost_its_lease_goes_back_to_the_queue(two, tmp_path):
    conn, a, b = two
    proj = str(tmp_path / "proj")
    t = board.start_task(conn, title="long job", scope=[proj, "chrome"], ttl_minutes=5, now=NOW, **who(a))["task"]
    assert board.claim(conn, [proj], now=NOW + timedelta(minutes=6), **who(b))["ok"]       # a's lease ran out
    r = board.update_task(conn, t["id"], session_id=a["session_id"], detail="still going",
                          now=NOW + timedelta(minutes=6))
    assert not r["ok"] and r["task"]["status"] == "queued" and r["claims"] == []


# ---------------------------------------------------------------------------- session end / sweep
def test_release_session_frees_claims_and_cancels_open_tasks(two, tmp_path):
    conn, a, b = two
    board.start_task(conn, title="A job", scope=[str(tmp_path / "proj")], **who(a))
    board.claim(conn, ["chrome"], **who(a))
    board.start_task(conn, title="B job", scope=[str(tmp_path / "proj")], **who(b))       # queued
    r = board.release_session(conn, a["profile"], a["session_id"])
    assert r["released"] == 2 and r["cancelled"] == 1
    assert board.active_claims(conn) == []
    t = board.list_tasks(conn, profile=a["profile"])[0]
    assert t["status"] == "cancelled" and "session ended" in t["result"]
    assert board.list_tasks(conn, statuses=["queued"])[0]["title"] == "B job"


def test_sweep_releases_claims_of_sessions_the_roster_shows_ended(board_db, tmp_path):
    conn = board_db.conn
    # two roster rows with literal ids: an interactive session whose process is gone, and a live one
    ended = {"profile": "team", "session_id": "ended-0-0000-4000-8000-000000000000"}
    live = {"profile": "team", "session_id": "alive-0-0000-4000-8000-000000000000"}
    for row, is_live in ((ended, False), (live, True)):
        conn.execute("INSERT INTO roster(profile, session_id, live, kind, status, source, seen_at) VALUES "
                     "(?, ?, ?, 'interactive', ?, 'test-sweep', ?)",
                     [row["profile"], row["session_id"], is_live, "idle" if is_live else "ended", NOW])
    try:
        board.claim(conn, [str(tmp_path / "dead")], profile=ended["profile"], session_id=ended["session_id"])
        board.claim(conn, [str(tmp_path / "alive")], profile=live["profile"], session_id=live["session_id"])
        board.claim(conn, [str(tmp_path / "unknown")], profile="cli", session_id="label:someone")   # not in the roster
        board.claim(conn, ["chrome"], profile="team", session_id="holder-expired", ttl_minutes=1,
                    now=NOW - timedelta(minutes=5))
        r = board.sweep(conn)
        assert r["released"] == 1 and r["expired"] == 1 and r["sessions"] == [ended["session_id"]]
        held = {c["holder_session"] for c in board.active_claims(conn)}
        assert held == {live["session_id"], "label:someone"}
    finally:
        conn.execute("DELETE FROM roster WHERE source = 'test-sweep'")


# ---------------------------------------------------------------------------- views
def test_board_text_and_digest_section(two, tmp_path):
    conn, a, b = two
    board.start_task(conn, title="Refactor ingest", scope=[str(tmp_path / "proj")], **who(a))
    board.start_task(conn, title="Run the test suite", scope=[str(tmp_path / "proj")], **who(b))
    t = board.start_task(conn, title="Quick fix", **who(b))["task"]
    board.finish_task(conn, t["id"], session_id=b["session_id"], result="shipped")
    text = board.board_text(conn, capacity={"level": "ok", "recommended_additional_sessions": 5, "advice": "room"})
    assert "Refactor ingest" in text and "QUEUED" in text and "waiting for" in text and "Quick fix" in text
    assert "Capacity: ok" in text
    if a["title"]:
        assert " ".join(a["title"].split())[:30] in text
    dg = alerts.digest(conn, since="1h")
    assert "== Board (all accounts" in dg
    i = dg.index("== Board")
    assert "Refactor ingest" in dg[i:] and "Queued/blocked:" in dg[i:] and "#%d done" % t["id"] in dg[i:]
    # an empty board still says so
    conn.execute("DELETE FROM claims")
    conn.execute("DELETE FROM tasks")
    assert "nothing claimed and no open tasks" in alerts.digest(conn, since="1h")
