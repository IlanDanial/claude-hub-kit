"""Helpers for the data tests (no tests here).

The transcript-line builders write lines in Claude Code's format (2.1.x); tests use them for
single cases (partial/malformed/oversized lines, subagent layout, peer messages).
`copy_real_samples` (CLAUDE_HUB_LIVE=1 only) copies a few transcripts, read-only, from the
Claude folders of whoever runs the tests into a temp profile, so ingest/search/digest are also
checked on real content.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import conftest
from hub import config, db

SID = "11111111-2222-4333-8444-555555555555"


def profile(tmp_path, pid="p1") -> config.Profile:
    d = Path(tmp_path) / pid
    (d / "projects").mkdir(parents=True, exist_ok=True)
    return config.Profile(id=pid, config_dir=d)


def open_db(tmp_path):
    return db.open_db(Path(tmp_path) / "hub.duckdb")


def project_dir(prof, name="C--work-demo") -> Path:
    d = Path(prof.config_dir) / "projects" / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def _line(o) -> bytes:
    try:
        return json.dumps(o, ensure_ascii=False).encode("utf-8") + b"\n"
    except UnicodeEncodeError:          # a lone surrogate: written as a \\uXXXX escape
        return json.dumps(o).encode("ascii") + b"\n"


def jl(*objs) -> bytes:
    return b"".join(_line(o) for o in objs)


def user(uuid, text, ts="2026-12-01T10:00:00.000Z", sid=SID, **extra):
    d = {"parentUuid": None, "isSidechain": False, "type": "user",
         "message": {"role": "user", "content": text}, "uuid": uuid, "timestamp": ts,
         "origin": {"kind": "human"}, "cwd": "C:\\work\\demo", "sessionId": sid,
         "version": "2.1.341", "gitBranch": "main", "entrypoint": "cli"}
    d.update(extra)
    return d


def tool_result(uuid, tool_use_id, content, ts="2026-12-01T10:00:02.000Z", sid=SID):
    return {"type": "user", "uuid": uuid, "timestamp": ts, "sessionId": sid,
            "cwd": "C:\\work\\demo", "isSidechain": False,
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tool_use_id, "content": content}]}}


def assistant(uuid, rid, blocks, ts="2026-12-01T10:00:01.000Z", sid=SID,
              model="claude-opus-5-5", usage=None):
    return {"type": "assistant", "uuid": uuid, "timestamp": ts, "sessionId": sid,
            "cwd": "C:\\work\\demo", "isSidechain": False, "requestId": "req_1",
            "message": {"model": model, "id": rid, "type": "message", "role": "assistant",
                        "content": blocks,
                        "usage": usage or {"input_tokens": 10, "output_tokens": 5,
                                           "cache_read_input_tokens": 100,
                                           "cache_creation_input_tokens": 0}}}


def text(t):
    return {"type": "text", "text": t}


def tool_use(tid, name, inp):
    return {"type": "tool_use", "id": tid, "name": name, "input": inp}


def _has_user_text(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            for raw in fh:
                if (b'"type":"user"' in raw and b'"role":"user","content":"' in raw
                        and b'"isMeta":true' not in raw and b"<command-name>" not in raw):
                    return True
    except OSError:
        return False
    return False


def copy_real_samples(dest_profile, n_main=3, max_bytes=1_500_000, max_sub=4):
    """Copy up to `n_main` small session transcripts (and a few of their subagent files with
    .meta.json) from the user's own Claude folders into `dest_profile`. Returns the copied main
    paths; empty if this machine has no transcripts. Only with CLAUDE_HUB_LIVE=1."""
    picked = []
    for root in ([Path(p.config_dir) for p in conftest.real_profiles()] if conftest.LIVE else []):
        proj_root = root / "projects"
        if not proj_root.is_dir():
            continue
        cands = []
        for proj in proj_root.iterdir():
            if not proj.is_dir() or "-hub-e2e-" in proj.name:        # not the e2e tests' own throwaway sessions
                continue
            for f in proj.glob("*.jsonl"):
                try:
                    size = f.stat().st_size
                except OSError:
                    continue
                if 20_000 <= size <= max_bytes:
                    cands.append((f.stat().st_mtime, f))
        cands.sort(reverse=True)
        for _, f in cands:
            if len(picked) >= n_main:
                break
            if _has_user_text(f):
                picked.append(f)
        if len(picked) >= n_main:
            break
    out = []
    for i, src in enumerate(picked):
        dst_dir = project_dir(dest_profile, "P%d" % i)     # short: keep under MAX_PATH
        dst = dst_dir / src.name
        shutil.copyfile(src, dst)
        out.append(dst)
        sub = src.with_suffix("") / "subagents"
        if sub.is_dir():
            n = 0
            for a in sorted(sub.rglob("agent-*.jsonl")):
                if n >= max_sub or a.stat().st_size > max_bytes:
                    continue
                rel = a.relative_to(src.with_suffix(""))
                target = dst.with_suffix("") / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(a, target)
                meta = a.with_suffix(".meta.json")
                if meta.is_file():
                    shutil.copyfile(meta, target.with_suffix(".meta.json"))
                n += 1
    return out


def first_user_words(conn, n=2):
    """Two distinctive words from an ingested user prompt (for search tests)."""
    import re
    for (t,) in conn.execute("SELECT text FROM messages WHERE role = 'user' AND type = 'text' "
                             "AND length(text) > 40 ORDER BY ts").fetchall():
        words = [w for w in re.findall(r"[A-Za-z]{6,}", t) if w.lower() not in {
            "please", "should", "would", "because", "through", "before", "something"}]
        if len(words) >= n:
            return words[:n], t
    return None, None
