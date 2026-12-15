"""End to end: one job run by jobs.tick() with the real hub.dispatch, the real capacity check and
the real board, as a real (throwaway) Claude Code session.

Skipped unless CLAUDE_HUB_E2E=1. The account is the first dispatch profile of the config file
named by CLAUDE_HUB_E2E_CONFIG, the folder a new subfolder of CLAUDE_HUB_E2E_SCRATCH (trusted
for that account), so the job runs as a live background session in the config's permission
mode. The job row must end done with the session id and the reply, and because the job says
keep_alive=False the queue stops the session itself. The queue's DB is a fresh temp file; no hub
has to run. Cleanup: the session is stopped if it is still running and taken off the background
list, and the scratch folder and that session's transcript folder (named after the scratch
folder) are removed.
"""
from __future__ import annotations

import shutil
import time
import uuid

import pytest

import conftest
from hub import board, config, db, dispatch, jobs, messaging, roster

pytestmark = pytest.mark.skipif(not conftest.E2E, reason="real sessions: set CLAUDE_HUB_E2E=1 to run")


def test_real_job_runs_to_done(e2e_cfg, e2e_scratch, tmp_path):
    cfg = e2e_cfg
    prof = cfg.dispatch_profiles()[0]
    conftest.require_trusted(cfg, e2e_scratch)
    with conftest.real_environment():           # claude runs for a real account: it needs the real home
        ok, why = messaging.logged_in(prof)
        if not ok:
            pytest.skip("the %s account's CLI is not signed in (%s)" % (prof.id, why))
        folder = e2e_scratch / ("queue-" + uuid.uuid4().hex[:8])
        folder.mkdir(parents=True)
        conn = db.open_db(tmp_path / "hub.duckdb")
        job = None
        passes = []
        try:
            job = jobs.create(conn, profile=prof.id, cwd=str(folder), prompt="Answer with only this one word: FINISHED",
                              title="queue e2e", model=conftest.E2E_MODEL, max_runtime_min=10,
                              created_by="tests/test_jobs_e2e.py", keep_alive=False, cfg=cfg)
            deadline = time.monotonic() + 300
            while time.monotonic() < deadline:
                passes.append(jobs.tick(conn, cfg))
                job = jobs.get(conn, job["id"])
                if job["status"] in jobs.FINISHED or (job["status"] == "queued" and job["attempts"]):
                    break
                if job["status"] == "queued" and "memory" in (job["waiting_reason"] or ""):
                    pytest.skip("this PC has no free memory for another session right now")
                time.sleep(3)
            assert job["status"] == "done", (job, passes[-3:])
            assert job["session_id"] and dispatch._SID_RE.match(job["session_id"])
            assert job["mode"] == "live" and job["bg_id"] and job["attempts"] == 1
            assert "FINISHED" in (job["result"] or ""), job["result"]
            assert job["started_at"] <= job["finished_at"]
            assert job["stopped_at"] is not None                  # keep_alive=False: the queue stopped it
            tpath = dispatch.find_transcript(prof, job["session_id"])
            assert tpath is not None and tpath.is_file()
            assert dispatch.transcript_mode(tpath) == dispatch.target_mode(cfg)
            # its board task finished and the folder claim (handed to the session) is released
            task = conn.execute("SELECT status, session_id, result FROM tasks WHERE id = ?", [job["task_id"]]).fetchone()
            assert task[0] == "done" and task[1] == job["session_id"]
            assert not board.active_claims(conn)
            assert conn.execute("SELECT count(*) FROM claims WHERE holder_session = ? AND release_reason = 'task_done'",
                                [job["session_id"]]).fetchone()[0] == 1
            assert "done" in jobs.digest_section(conn, "1h")
        finally:
            sid = (job or {}).get("session_id")
            if job and job.get("bg_id"):
                dispatch.stop_session(prof.id, bg_id=job["bg_id"], remove=True, cfg=cfg)
            elif job and job.get("pid") and roster.pid_alive(job["pid"]):
                dispatch.stop_session(prof.id, pid=job["pid"], cfg=cfg)
                dispatch.wait_gone(job["pid"], 15)
            conn.close()
            tpath = dispatch.find_transcript(prof, sid) if sid else None
            if tpath is not None and folder.name in tpath.parent.name:
                shutil.rmtree(config.long_path(tpath.parent, always=True), ignore_errors=True)
            shutil.rmtree(folder, ignore_errors=True)
