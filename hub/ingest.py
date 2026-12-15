"""Incremental ingest of Claude Code transcripts from every profile into the hub DB.

Files (per profile, keyed by absolute path):

    <config>/projects/<project>/<session-uuid>.jsonl                      a session
    <config>/projects/<project>/<session-uuid>/subagents/**/agent-<id>.jsonl  a subagent
        (+ agent-<id>.meta.json: agentType, description, model)  session_id = <id>,
        parent_session = <session-uuid>; workflow agents live under
        subagents/workflows/<wf>/.

Anything else under projects/ (memory/*.md, tool-results/, files a user saved there) is
ignored.

Each line is one JSON object with a `type`. What is kept:

    user        string content or blocks.  Typed text -> role user/text (system
                reminders stripped; a slash command becomes "/name args", type command);
                a message that arrived through the session's messaging socket
                (origin.kind "peer", e.g. the hub's send()) -> user/peer, unwrapped;
                other isMeta lines are skipped; isCompactSummary -> system/compact_summary;
                task notifications and non-human origins -> system/notification;
                <local-command-...> -> system/local_command;
                tool_result blocks -> role tool/tool_result (head+tail ~4 KB).
    assistant   one line per content block of an API response (message.id):
                text -> assistant/text, thinking -> assistant/thinking (when it has
                text), tool_use -> assistant/tool_use (tool_name, a one-line summary of
                the input). message.usage -> `usage`, once per response (max-merged).
                A "<synthetic>" model line -> system/synthetic (API errors and the like).
    system      lines with string content -> system/<subtype>.
    ai-title, custom-title, agent-name, summary -> columns of `sessions`.
    everything else (attachments, api-request*, file-history*, queue-operation, ...)
                is skipped without being parsed (a regex on the raw bytes decides).

Reading is incremental and resumable: `transcripts.bytes_done` is the offset just past
the last complete line. An incomplete last line (no newline yet) is left for the next
run. Malformed lines are counted and skipped. Lines above MAX_LINE bytes are skipped
without being held in memory. Rows are written in batches, each batch in one
transaction together with the new offset, so a stopped ingest loses nothing.
Message rows are keyed by hash(profile, line uuid[#block]) with ON CONFLICT DO
NOTHING, so re-reading a file adds nothing.
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from . import db as hubdb
from .config import long_path, plain_path

WANTED = re.compile(
    rb'"type":\s?"(user|assistant|system|summary|ai-title|custom-title|agent-name)"')
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>\s*", re.DOTALL)
COMMAND = re.compile(r"<command-name>(.*?)</command-name>", re.DOTALL)
COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)
PEER_WRAP = re.compile(r"^\s*Another Claude session sent a message:\n(.*?)"
                       r"(?:\n\nThis came from another Claude session\b.*)?$", re.DOTALL)

# Non-human `origin.kind` values of user lines that are still the user's own words
# (e.g. a message injected by the hub through the session's messaging pipe).
USER_ORIGINS: set[str] = set()

MAX_LINE = 32 * 1024 * 1024     # longer lines are skipped, never held in memory
BATCH_ROWS = 2000               # message rows per transaction
BATCH_LINES = 5000              # lines read per transaction
BATCH_BYTES = 24 * 1024 * 1024  # text held per transaction
TEXT_MAX = 16000                # typed prompts and replies
TOOL_MAX = 4000                 # tool results, thinking
SYSTEM_MAX = 2000
SUMMARY_MAX = 600               # tool_use input summary
LAST_TEXT_MAX = 400
FIRST_PROMPT_MAX = 2000

# US dollars per million tokens: (input, output, cache read). List API prices; a cache
# write is billed at 1.25x (5 min) or 2x (1 h) the input price. Unknown model -> no cost.
# This is an estimate: subscription use is not billed this way.
PRICES = {
    "claude-fable-5-2": (8.00, 40.00, 0.20),
    "claude-fable-5-1": (10.00, 50.00, None),
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-opus-5": (5.00, 25.00, None),
    "claude-opus-4-8": (5.00, 25.00, None),
    "claude-opus-4-7": (5.00, 25.00, None),
    "claude-opus-4-6": (5.00, 25.00, None),
    "claude-opus-4-5": (5.00, 25.00, None),
    "claude-opus-4-1": (15.00, 75.00, None),
    "claude-opus-4": (15.00, 75.00, None),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-sonnet-4-6": (3.00, 15.00, None),
    "claude-sonnet-4-5": (3.00, 15.00, None),
    "claude-sonnet-4": (3.00, 15.00, None),
    "claude-haiku-5-5": (0.10, 0.50, None),
    "claude-haiku-4-5": (1.00, 5.00, None),
}
CACHE_WRITE_5M, CACHE_WRITE_1H = 1.25, 2.0
_TOKENS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
           "cache_write_1h_tokens")
_PRICE_CACHE: dict = {}


def _price(model: str | None):
    if not model:
        return None
    if model in _PRICE_CACHE:
        return _PRICE_CACHE[model]
    base = model.split("[")[0]
    found = None
    for name in sorted(PRICES, key=len, reverse=True):     # longest prefix first
        if base == name or base.startswith(name + "-"):
            p = PRICES[name]
            found = (p[0], p[1], p[0] / 10 if p[2] is None else p[2])
            break
    _PRICE_CACHE[model] = found
    return found


def cost(model: str | None, t: dict) -> float | None:
    price = _price(model)
    if price is None:
        return None
    w1 = t["cache_write_1h_tokens"]
    w5 = max(t["cache_write_tokens"] - w1, 0)
    dollars = (t["input_tokens"] * price[0] + t["output_tokens"] * price[1]
               + t["cache_read_tokens"] * price[2]
               + (w5 * CACHE_WRITE_5M + w1 * CACHE_WRITE_1H) * price[0])
    return round(dollars / 1e6, 6)


# --------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------
def _ts(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    if stamp.tzinfo is not None:
        stamp = stamp.astimezone(timezone.utc).replace(tzinfo=None)
    return stamp


def _ms(value):
    """Epoch milliseconds -> naive UTC datetime."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        try:
            return datetime.fromtimestamp(value / 1000.0, tz=timezone.utc).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            return None
    return None


def _int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def clip(text: str, limit: int) -> str:
    """At most about `limit` characters: head and tail with a marker between."""
    if text is None:
        return ""
    if len(text) <= limit:
        return text
    head = text[: int(limit * 0.75)]
    tail = text[-int(limit * 0.25):]
    return "%s\n...[%d chars omitted]...\n%s" % (head, len(text) - len(head) - len(tail), tail)


def safe(text):
    """`text` as something DuckDB can store: lone surrogates (from JSON escapes of half
    an emoji in a transcript) cannot be encoded as UTF-8 and are replaced."""
    if not isinstance(text, str) or text.isascii():
        return text
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return text.encode("utf-8", "replace").decode("utf-8")


def _block_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                if isinstance(block.get("text"), str):
                    parts.append(block["text"])
                elif isinstance(block.get("content"), str):
                    parts.append(block["content"])
                else:
                    parts.append("[%s]" % block.get("type", "block"))
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False)[:TOOL_MAX * 2]


_PATH_TOOLS = {"Read": "file_path", "Write": "file_path", "Edit": "file_path",
               "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}


def tool_summary(tool: str, inp) -> str:
    if not isinstance(inp, dict):
        return "" if inp is None else clip(str(inp), SUMMARY_MAX)
    if tool in ("Bash", "PowerShell") and isinstance(inp.get("command"), str):
        return clip(inp["command"], SUMMARY_MAX)
    key = _PATH_TOOLS.get(tool)
    if key and isinstance(inp.get(key), str):
        return inp[key]
    if tool in ("Grep", "Glob") and isinstance(inp.get("pattern"), str):
        where = inp.get("path") if isinstance(inp.get("path"), str) else ""
        return clip(("%s  %s" % (inp["pattern"], where)).strip(), SUMMARY_MAX)
    if tool == "WebFetch" and isinstance(inp.get("url"), str):
        return clip(inp["url"], SUMMARY_MAX)
    if tool == "WebSearch" and isinstance(inp.get("query"), str):
        return clip(inp["query"], SUMMARY_MAX)
    if tool in ("Agent", "Task"):
        parts = [inp.get("subagent_type"), inp.get("description")]
        text = " ".join(p for p in parts if isinstance(p, str))
        if text:
            return clip(text, SUMMARY_MAX)
    try:
        return clip(json.dumps(inp, ensure_ascii=False), SUMMARY_MAX)
    except (TypeError, ValueError):
        return ""


# --------------------------------------------------------------------------------------
# discovery
# --------------------------------------------------------------------------------------
class FileInfo:
    __slots__ = ("path", "size", "mtime", "session_id", "parent", "is_subagent", "profile")

    def __init__(self, profile, path, size, mtime, session_id, parent, is_subagent):
        self.profile, self.path, self.size, self.mtime = profile, path, size, mtime
        self.session_id, self.parent, self.is_subagent = session_id, parent, is_subagent


def _walk_subagents(profile, directory, parent, depth, out):
    try:
        it = os.scandir(long_path(directory))
    except OSError:
        return
    with it:
        for e in it:
            try:
                if e.is_file(follow_symlinks=False):
                    if e.name.startswith("agent-") and e.name.endswith(".jsonl"):
                        st = e.stat()
                        out.append(FileInfo(profile, plain_path(e.path), st.st_size, st.st_mtime,
                                            e.name[len("agent-"):-len(".jsonl")], parent,
                                            True))
                elif depth < 3 and e.is_dir(follow_symlinks=False):
                    _walk_subagents(profile, plain_path(e.path), parent, depth + 1, out)
            except OSError:
                continue


def discover(profile) -> list[FileInfo]:
    """Every transcript file of a profile, with size and mtime (one scandir pass). Paths are
    plain (they are keys); a session in a deep folder is read through config.long_path."""
    out: list[FileInfo] = []
    root = Path(profile.config_dir) / "projects"
    try:
        projects = list(os.scandir(root))
    except OSError:
        return out
    for proj in projects:
        try:
            if not proj.is_dir(follow_symlinks=False):
                continue
            entries = list(os.scandir(long_path(os.path.abspath(proj.path))))
        except OSError:
            continue
        for e in entries:
            try:
                path = plain_path(e.path)
                if e.name.endswith(".jsonl") and UUID_RE.match(e.name[:-6]) \
                        and e.is_file(follow_symlinks=False):
                    st = e.stat()
                    out.append(FileInfo(profile.id, os.path.abspath(path), st.st_size,
                                        st.st_mtime, e.name[:-6], None, False))
                elif UUID_RE.match(e.name) and e.is_dir(follow_symlinks=False):
                    sub = os.path.abspath(os.path.join(path, "subagents"))
                    if os.path.isdir(long_path(sub)):
                        _walk_subagents(profile.id, sub, e.name, 0, out)
            except OSError:
                continue
    return out


# --------------------------------------------------------------------------------------
# reading one file
# --------------------------------------------------------------------------------------
_MSG_COLS = ("id", "profile", "session_id", "uuid", "ts", "role", "type", "text", "chars",
             "tool_name", "tool_use_id", "is_sidechain", "is_error")
_MSG_TYPES = ("UBIGINT", "VARCHAR", "VARCHAR", "VARCHAR", "TIMESTAMP", "VARCHAR", "VARCHAR",
              "VARCHAR", "INTEGER", "VARCHAR", "VARCHAR", "BOOLEAN", "BOOLEAN")
_USE_COLS = ("id", "profile", "session_id", "response_id", "ts", "model") + _TOKENS + (
    "cost_usd",)
_USE_TYPES = ("UBIGINT", "VARCHAR", "VARCHAR", "VARCHAR", "TIMESTAMP", "VARCHAR",
              "BIGINT", "BIGINT", "BIGINT", "BIGINT", "BIGINT", "DOUBLE")


def _unnest_insert(conn, table, cols, types, rows, conflict, returning=None):
    if not rows:
        return []
    lists = [list(c) for c in zip(*rows)]
    sel = ", ".join("unnest(?::%s[]) AS %s" % (t, c) for c, t in zip(cols, types))
    sql = "INSERT INTO %s(%s) SELECT %s FROM (SELECT %s) %s" % (
        table, ", ".join(cols), ", ".join(cols), sel, conflict)
    if returning:
        sql += " RETURNING " + returning
        return conn.execute(sql, lists).fetchall()
    conn.execute(sql, lists)
    return []

class _Session:
    __slots__ = ("cwd", "git_branch", "version", "entrypoint", "first_prompt", "ai_title",
                 "custom_title", "summary", "first_ts", "last_ts", "model", "last_text",
                 "last_role", "last_text_ts", "is_subagent", "parent", "agent_type",
                 "description", "path")

    def __init__(self):
        for s in self.__slots__:
            setattr(self, s, None)


_SESS_COLS = ("profile", "session_id", "is_subagent", "parent_session", "agent_type",
              "description", "cwd", "git_branch", "version", "entrypoint", "first_prompt",
              "ai_title", "custom_title", "summary", "first_ts", "last_ts", "model",
              "last_text", "last_role", "n_messages", "n_prompts", "path")
_SESS_TYPES = ("VARCHAR", "VARCHAR", "BOOLEAN", "VARCHAR", "VARCHAR", "VARCHAR", "VARCHAR",
               "VARCHAR", "VARCHAR", "VARCHAR", "VARCHAR", "VARCHAR", "VARCHAR", "VARCHAR",
               "TIMESTAMP", "TIMESTAMP", "VARCHAR", "VARCHAR", "VARCHAR", "BIGINT", "BIGINT",
               "VARCHAR")
_SESS_UPDATE = (
    "ON CONFLICT (profile, session_id) DO UPDATE SET "
    "agent_type = coalesce(sessions.agent_type, excluded.agent_type), "
    "description = coalesce(sessions.description, excluded.description), "
    "cwd = coalesce(sessions.cwd, excluded.cwd), "
    "git_branch = coalesce(excluded.git_branch, sessions.git_branch), "
    "version = coalesce(excluded.version, sessions.version), "
    "entrypoint = coalesce(sessions.entrypoint, excluded.entrypoint), "
    "first_prompt = coalesce(sessions.first_prompt, excluded.first_prompt), "
    "ai_title = coalesce(excluded.ai_title, sessions.ai_title), "
    "custom_title = coalesce(excluded.custom_title, sessions.custom_title), "
    "summary = coalesce(excluded.summary, sessions.summary), "
    "first_ts = least(sessions.first_ts, excluded.first_ts), "
    "last_ts = greatest(sessions.last_ts, excluded.last_ts), "
    "model = coalesce(excluded.model, sessions.model), "
    "last_text = CASE WHEN excluded.last_text IS NOT NULL AND (sessions.last_ts IS NULL "
    "OR excluded.last_ts >= sessions.last_ts) THEN excluded.last_text "
    "ELSE sessions.last_text END, "
    "last_role = CASE WHEN excluded.last_text IS NOT NULL AND (sessions.last_ts IS NULL "
    "OR excluded.last_ts >= sessions.last_ts) THEN excluded.last_role "
    "ELSE sessions.last_role END, "
    "n_messages = sessions.n_messages + excluded.n_messages, "
    "n_prompts = sessions.n_prompts + excluded.n_prompts, "
    "path = coalesce(sessions.path, excluded.path), "
    "updated_at = (now() AT TIME ZONE 'UTC')")
_TR_COLS = ("path", "profile", "session_id", "parent_session", "is_subagent", "bytes_done",
            "lines_done", "size", "mtime", "bad_lines")
_TR_TYPES = ("VARCHAR", "VARCHAR", "VARCHAR", "VARCHAR", "BOOLEAN", "BIGINT", "BIGINT",
             "BIGINT", "DOUBLE", "BIGINT")
_TR_UPDATE = (
    "ON CONFLICT (path) DO UPDATE SET bytes_done = excluded.bytes_done, "
    "lines_done = excluded.lines_done, size = excluded.size, mtime = excluded.mtime, "
    "bad_lines = transcripts.bad_lines + excluded.bad_lines, "
    "ingested_at = (now() AT TIME ZONE 'UTC')")


class _Batch:
    """Rows of one transaction, gathered from one or more files. Committing many small
    files together keeps the per-file cost low (thousands of small subagent files)."""

    def __init__(self, conn):
        self.conn = conn
        self.counts = {"messages": 0, "usage": 0}
        self._new()

    def _new(self):
        self.rows: dict[int, tuple] = {}
        self.responses: dict[tuple, dict] = {}      # (profile, response id) -> tokens
        self.sessions: dict[tuple, _Session] = {}   # (profile, session id) -> deltas
        self.offsets: dict[str, list] = {}          # path -> transcripts row
        self.unresolved: dict[int, tuple] = {}      # row id -> (profile, tool_use_id)
        self.lines = 0
        self.bytes = 0

    def full(self) -> bool:
        return (len(self.rows) >= BATCH_ROWS or self.lines >= BATCH_LINES
                or self.bytes >= BATCH_BYTES)

    def session(self, info: FileInfo) -> _Session:
        key = (info.profile, info.session_id)
        s = self.sessions.get(key)
        if s is None:
            s = self.sessions[key] = _Session()
            s.is_subagent, s.parent, s.path = info.is_subagent, info.parent, info.path
        return s

    def flush(self) -> None:
        if not (self.rows or self.responses or self.sessions or self.offsets):
            return
        conn = self.conn
        with hubdb.transaction(conn):
            if self.unresolved:
                self._resolve_tool_names()
            inserted = _unnest_insert(conn, "messages", _MSG_COLS, _MSG_TYPES,
                                      list(self.rows.values()), "ON CONFLICT DO NOTHING",
                                      returning="profile, session_id, role")
            per: dict[tuple, list] = {}
            for profile, sid, role in inserted:
                c = per.setdefault((profile, sid), [0, 0])
                c[0] += 1
                c[1] += role == "user"
            self.counts["messages"] += len(inserted)
            if self.responses:
                urows = []
                for (profile, rid), r in self.responses.items():
                    urows.append((hubdb.key64(profile, rid), profile, r["session_id"], rid,
                                  r["ts"], r["model"], *[r[k] for k in _TOKENS],
                                  cost(r["model"], r)))
                _unnest_insert(
                    conn, "usage", _USE_COLS, _USE_TYPES, urows,
                    "ON CONFLICT (id) DO UPDATE SET " + ", ".join(
                        "%s = greatest(usage.%s, excluded.%s)" % (k, k, k)
                        for k in _TOKENS + ("cost_usd",)))
                self.counts["usage"] += len(urows)
            srows = []
            for (profile, sid), s in self.sessions.items():
                n = per.get((profile, sid), (0, 0))
                srows.append((profile, sid, bool(s.is_subagent), s.parent, s.agent_type,
                              s.description, s.cwd, s.git_branch, s.version, s.entrypoint,
                              s.first_prompt, s.ai_title, s.custom_title, s.summary,
                              s.first_ts, s.last_ts, s.model, s.last_text, s.last_role,
                              n[0], n[1], s.path))
            _unnest_insert(conn, "sessions", _SESS_COLS, _SESS_TYPES, srows, _SESS_UPDATE)
            _unnest_insert(conn, "transcripts", _TR_COLS, _TR_TYPES,
                           [tuple(v) for v in self.offsets.values()], _TR_UPDATE)
            if inserted:
                hubdb.meta_set(conn, "fts_dirty", "1")
        self._new()

    def _resolve_tool_names(self):
        ids = sorted({tid for _, tid in self.unresolved.values()})
        found = {}
        for profile, tid, name in self.conn.execute(
                "SELECT profile, tool_use_id, any_value(tool_name) FROM messages "
                "WHERE type = 'tool_use' AND tool_use_id IN (SELECT unnest(?::VARCHAR[])) "
                "GROUP BY ALL", [ids]).fetchall():
            found[(profile, tid)] = name
        for key, pt in self.unresolved.items():
            name = found.get(pt)
            if name and key in self.rows:
                row = list(self.rows[key])
                row[9] = name
                self.rows[key] = tuple(row)


class _Reader:
    """One transcript file being read into a shared _Batch."""

    def __init__(self, batch: _Batch, info: FileInfo, offset: int, lines_done: int,
                 meta: dict | None):
        self.batch, self.info = batch, info
        self.profile, self.session_id = info.profile, info.session_id
        self.offset, self.line_no = offset, lines_done
        self.meta = meta or {}
        self.counts = {"lines": 0, "rows": 0, "bad_lines": 0, "oversized": 0, "bytes": 0}
        self.tool_names: dict[str, str] = {}
        self.bad_pending = 0
        self.sess = batch.session(info)
        self._apply_meta()

    def _apply_meta(self):
        if self.meta:
            self.sess.agent_type = self.meta.get("agentType")
            self.sess.description = self.meta.get("description")

    def checkpoint(self, final: bool):
        """Record where reading stands in the batch (written at its next flush). Only a
        final checkpoint (the end of the file was reached) stores the size and mtime that
        let the next run skip an unchanged file."""
        size, mtime = (self.info.size, self.info.mtime) if final else (None, None)
        prev = self.batch.offsets.get(self.info.path)
        bad = self.bad_pending + (prev[9] if prev else 0)
        self.batch.offsets[self.info.path] = [
            self.info.path, self.profile, self.session_id, self.info.parent,
            self.info.is_subagent, self.offset, self.line_no, size, mtime, bad]
        self.bad_pending = 0

    def flush(self, final: bool):
        self.checkpoint(final)
        self.batch.flush()
        # the batch forgot this file's session deltas: start a fresh one
        self.sess = self.batch.session(self.info)

    # -- rows -------------------------------------------------------------------------
    def add(self, uuid, ts, role, kind, text, tool_name=None, tool_use_id=None,
            is_error=None, limit=TEXT_MAX):
        key = hubdb.key64(self.profile, uuid)
        rows = self.batch.rows
        if key in rows:
            return key
        chars = len(text) if text is not None else 0
        text = safe(clip(text, limit)) if text else (text or "")
        rows[key] = (key, self.profile, self.session_id, uuid, ts, role, kind, text,
                     chars, tool_name, tool_use_id, self.info.is_subagent, is_error)
        self.batch.bytes += len(text)
        self.counts["rows"] += 1
        s = self.sess
        if ts is not None:
            if s.first_ts is None or ts < s.first_ts:
                s.first_ts = ts
            if s.last_ts is None or ts > s.last_ts:
                s.last_ts = ts
        if kind == "text" and role in ("user", "assistant") and text:
            if s.last_text_ts is None or ts is None or ts >= s.last_text_ts:
                s.last_text, s.last_role, s.last_text_ts = clip(text, LAST_TEXT_MAX), role, ts
        if role == "user" and kind == "text" and text and s.first_prompt is None:
            s.first_prompt = clip(text, FIRST_PROMPT_MAX)
        return key

    def common(self, d):
        s = self.sess
        if s.cwd is None and isinstance(d.get("cwd"), str):
            s.cwd = safe(d["cwd"])
        if isinstance(d.get("gitBranch"), str) and d["gitBranch"]:
            s.git_branch = safe(d["gitBranch"])
        if isinstance(d.get("version"), str):
            s.version = d["version"]
        if s.entrypoint is None and isinstance(d.get("entrypoint"), str):
            s.entrypoint = d["entrypoint"]

    # -- one line ---------------------------------------------------------------------
    def line(self, d):
        kind = d.get("type")
        if kind == "user":
            self.common(d)
            self._user(d)
        elif kind == "assistant":
            self.common(d)
            self._assistant(d)
        elif kind == "system":
            content = d.get("content")
            if isinstance(content, str) and content.strip():
                uuid = d.get("uuid") or "%s:%d" % (self.info.path, self.line_no)
                self.add(uuid, _ts(d.get("timestamp")), "system",
                         str(d.get("subtype") or "system"), content, limit=SYSTEM_MAX)
        elif kind == "ai-title" and isinstance(d.get("aiTitle"), str):
            self.sess.ai_title = safe(d["aiTitle"][:300])
        elif kind == "custom-title" and isinstance(d.get("customTitle"), str):
            self.sess.custom_title = safe(d["customTitle"][:300])
        elif kind == "agent-name":
            name = d.get("agentName") or d.get("name")
            if isinstance(name, str) and self.sess.custom_title is None:
                self.sess.custom_title = safe(name[:300])
        elif kind == "summary" and isinstance(d.get("summary"), str):
            self.sess.summary = safe(d["summary"][:1000])

    def _user(self, d):
        uuid = d.get("uuid") or "%s:%d" % (self.info.path, self.line_no)
        ts = _ts(d.get("timestamp"))
        message = d.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) \
            else content if isinstance(content, list) else []
        texts = []
        n = 0
        for block in blocks:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "tool_result":
                tid = block.get("tool_use_id") if isinstance(block.get("tool_use_id"), str) \
                    else None
                text = _block_text(block.get("content"))
                rid = uuid if n == 0 else "%s#%d" % (uuid, n)
                n += 1
                name = self.tool_names.get(tid) if tid else None
                key = self.add(rid, ts, "tool", "tool_result", text, name, tid,
                               bool(block.get("is_error", False)), limit=TOOL_MAX)
                if name is None and tid:
                    self.batch.unresolved[key] = (self.profile, tid)
            elif btype == "text" and isinstance(block.get("text"), str):
                texts.append(block["text"])
            elif btype in ("image", "document"):
                texts.append("[%s]" % btype)
        text = "\n".join(texts)
        if not text.strip():
            return
        rid = uuid if n == 0 else "%s#%d" % (uuid, n)
        origin = d.get("origin")
        origin = origin.get("kind") if isinstance(origin, dict) else None
        if origin == "peer":
            # a message that arrived through the session's messaging socket (the hub's
            # send(), or another session): keep the words that were sent
            found = PEER_WRAP.search(text)
            self.add(rid, ts, "user", "peer", (found.group(1) if found else text).strip())
            return
        if d.get("isMeta"):
            return
        stripped = text.lstrip()
        if d.get("isCompactSummary"):
            self.add(rid, ts, "system", "compact_summary", text, limit=TOOL_MAX)
            return
        if stripped.startswith("<task-notification>") or (
                origin not in (None, "human") and origin not in USER_ORIGINS
                and not self.info.is_subagent):
            self.add(rid, ts, "system", "notification", text, limit=SYSTEM_MAX)
            return
        if stripped.startswith("<local-command-"):
            self.add(rid, ts, "system", "local_command", text, limit=SYSTEM_MAX)
            return
        text = REMINDER.sub("", text)
        kind = "text"
        command = COMMAND.search(text)
        if command:
            args = COMMAND_ARGS.search(text)
            name = command.group(1).strip()
            if not name.startswith("/"):
                name = "/" + name
            text = (name + " " + (args.group(1).strip() if args else "")).strip()
            kind = "command"
        text = text.strip()
        if text:
            self.add(rid, ts, "user", kind, text)

    def _assistant(self, d):
        uuid = d.get("uuid") or "%s:%d" % (self.info.path, self.line_no)
        ts = _ts(d.get("timestamp"))
        message = d.get("message") if isinstance(d.get("message"), dict) else {}
        rid = message.get("id") if isinstance(message.get("id"), str) else uuid
        model = message.get("model") if isinstance(message.get("model"), str) else None
        synthetic = bool(model and model.startswith("<"))
        content = message.get("content")
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        for i, block in enumerate(content if isinstance(content, list) else []):
            if not isinstance(block, dict):
                continue
            bid = uuid if i == 0 else "%s#%d" % (uuid, i)
            btype = block.get("type")
            if btype == "text":
                text = block.get("text") or ""
                if synthetic:
                    self.add(bid, ts, "system", "synthetic", text, limit=SYSTEM_MAX,
                             is_error=bool(d.get("isApiErrorMessage")))
                elif text.strip():
                    self.add(bid, ts, "assistant", "text", text)
            elif btype == "thinking":
                text = block.get("thinking") or ""
                if text.strip():
                    self.add(bid, ts, "assistant", "thinking", text, limit=TOOL_MAX)
            elif btype in ("tool_use", "server_tool_use") and isinstance(block.get("id"), str):
                name = safe(str(block.get("name") or "unknown"))
                self.tool_names[block["id"]] = name
                self.add(bid, ts, "assistant", "tool_use",
                         tool_summary(name, block.get("input")), name, block["id"],
                         limit=SUMMARY_MAX * 2)
        if model and not synthetic:
            self.sess.model = model
        use = message.get("usage")
        if isinstance(use, dict) and not synthetic:
            creation = use.get("cache_creation")
            new = {"input_tokens": _int(use.get("input_tokens")),
                   "output_tokens": _int(use.get("output_tokens")),
                   "cache_read_tokens": _int(use.get("cache_read_input_tokens")),
                   "cache_write_tokens": _int(use.get("cache_creation_input_tokens")),
                   "cache_write_1h_tokens": _int(creation.get("ephemeral_1h_input_tokens"))
                   if isinstance(creation, dict) else 0}
            key = (self.profile, rid)
            old = self.batch.responses.get(key)
            if old:
                for k in _TOKENS:
                    old[k] = max(old[k], new[k])
                old["model"] = old["model"] or model
            else:
                self.batch.responses[key] = {**new, "model": model, "ts": ts,
                                             "session_id": self.session_id}


def _read_meta(path: str) -> dict:
    meta_path = path[:-len(".jsonl")] + ".meta.json"
    try:
        with open(long_path(meta_path), encoding="utf-8") as fh:
            meta = json.load(fh)
    except (OSError, ValueError):
        return {}
    if not isinstance(meta, dict):
        return {}
    out = {}
    for k in ("agentType", "description", "model"):
        if isinstance(meta.get(k), str):
            out[k] = safe(meta[k][:500])
    return out


def read_file(batch: _Batch, info: FileInfo, state: tuple | None,
              deadline: float | None) -> dict:
    """Read what is new in one transcript into `batch`, flushing whenever the batch is
    full. Stops after a flush once `deadline` (time.monotonic) has passed; the offset is
    saved, so the next call resumes there. The caller flushes the batch at the end.
    Returns counts plus `done` (reached the last complete line)."""
    offset, lines_done = state or (0, 0)
    if info.size < offset:              # replaced or truncated: start over
        offset, lines_done = 0, 0
    meta = _read_meta(info.path) if (info.is_subagent and state is None) else None
    reader = _Reader(batch, info, offset, lines_done, meta)
    counts = reader.counts
    try:
        fh = open(long_path(info.path), "rb")       # a session in a deep folder: past MAX_PATH
    except OSError:
        return {**counts, "done": True, "missing": True}
    with fh:
        fh.seek(offset)
        while True:
            raw = fh.readline(MAX_LINE)
            if not raw:
                break
            if not raw.endswith(b"\n"):
                if len(raw) < MAX_LINE:
                    break                   # incomplete last line: leave it for later
                # an oversized line: skip to its end without holding it
                skipped = len(raw)
                raw = None
                complete = False
                while True:
                    chunk = fh.readline(1024 * 1024)
                    if not chunk:
                        break
                    skipped += len(chunk)
                    if chunk.endswith(b"\n"):
                        complete = True
                        break
                if not complete:
                    break                   # still being written
                reader.offset += skipped
                reader.line_no += 1
                counts["oversized"] += 1
                counts["lines"] += 1
                counts["bytes"] += skipped
                batch.lines += 1
                continue
            reader.offset += len(raw)
            reader.line_no += 1
            counts["lines"] += 1
            counts["bytes"] += len(raw)
            batch.lines += 1
            if WANTED.search(raw):
                try:
                    entry = json.loads(raw)
                except ValueError:
                    entry = None
                if isinstance(entry, dict):
                    try:
                        reader.line(entry)
                    except (TypeError, AttributeError, KeyError, ValueError):
                        counts["bad_lines"] += 1
                        reader.bad_pending += 1
                else:
                    counts["bad_lines"] += 1
                    reader.bad_pending += 1
            elif not raw.lstrip().startswith(b"{") and raw.strip():
                counts["bad_lines"] += 1
                reader.bad_pending += 1
            if batch.full():
                reader.flush(final=False)
                if deadline is not None and time.monotonic() >= deadline:
                    return {**counts, "done": False}
    reader.checkpoint(final=True)
    return {**counts, "done": True}


def ingest_file(conn, info: FileInfo, state: tuple | None = None,
                deadline: float | None = None) -> dict:
    """Read one file and commit (a batch of its own)."""
    batch = _Batch(conn)
    got = read_file(batch, info, state, deadline)
    batch.flush()
    return {**got, "messages": batch.counts["messages"], "usage": batch.counts["usage"]}

# --------------------------------------------------------------------------------------
# desktop app metadata (optional, read-only)
# --------------------------------------------------------------------------------------
def ingest_desktop(conn, dirs) -> int:
    """Upsert the Claude desktop app's Code-tab session metadata (title, post-turn
    summary) keyed by the CLI session id. Reads only named keys; never writes there."""
    seen = 0
    for base in dirs or []:
        base = Path(base)
        if not base.is_dir():
            continue
        for path in base.glob("*/*/local_*.json"):
            try:
                mtime = path.stat().st_mtime
                row = conn.execute("SELECT file_mtime FROM desktop_sessions WHERE local_id = ?",
                                   [path.stem]).fetchone()
                if row and row[0] == mtime:
                    continue
                with open(path, encoding="utf-8") as fh:
                    d = json.load(fh)
            except (OSError, ValueError):
                continue
            if not isinstance(d, dict) or not isinstance(d.get("cliSessionId"), str):
                continue
            summary = d.get("postTurnSummary") if isinstance(d.get("postTurnSummary"),
                                                              dict) else {}

            def s(v, n=500):
                return v[:n] if isinstance(v, str) else None
            conn.execute(
                "INSERT INTO desktop_sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "?, ?, (now() AT TIME ZONE 'UTC')) ON CONFLICT (cli_session_id) DO UPDATE SET "
                "local_id = excluded.local_id, title = excluded.title, "
                "title_source = excluded.title_source, cwd = excluded.cwd, "
                "model = excluded.model, permission_mode = excluded.permission_mode, "
                "created_at = excluded.created_at, "
                "last_activity_at = excluded.last_activity_at, archived = excluded.archived, "
                "completed_turns = excluded.completed_turns, "
                "status_category = excluded.status_category, "
                "status_detail = excluded.status_detail, "
                "needs_action = excluded.needs_action, file_mtime = excluded.file_mtime, "
                "updated_at = excluded.updated_at",
                [d["cliSessionId"], path.stem, s(d.get("title"), 300), s(d.get("titleSource")),
                 s(d.get("cwd")), s(d.get("model")), s(d.get("permissionMode")),
                 _ms(d.get("createdAt")), _ms(d.get("lastActivityAt")),
                 bool(d.get("isArchived")), _int(d.get("completedTurns")),
                 s(summary.get("status_category")), s(summary.get("status_detail")),
                 s(summary.get("needs_action"), 1000), mtime])
            seen += 1
    return seen


# --------------------------------------------------------------------------------------
# all profiles
# --------------------------------------------------------------------------------------
def _flush_safely(batch: _Batch, stats: dict) -> None:
    """Flush; on failure retry once with every string sanitized, then give up on the
    rows but keep the offsets, so one poisoned line cannot stall the loop forever."""
    try:
        batch.flush()
        return
    except Exception as exc:   # noqa: BLE001
        stats["errors"].append("flush: %s" % str(exc).splitlines()[0][:200])
    batch.rows = {k: tuple(safe(v) for v in row) for k, row in batch.rows.items()}
    for sess in batch.sessions.values():
        for name in _Session.__slots__:
            setattr(sess, name, safe(getattr(sess, name)))
    try:
        batch.flush()
        return
    except Exception as exc:   # noqa: BLE001
        stats["errors"].append("flush retry: %s" % str(exc).splitlines()[0][:200])
    stats["dropped_rows"] = stats.get("dropped_rows", 0) + len(batch.rows)
    batch.rows, batch.responses, batch.unresolved = {}, {}, {}
    try:
        batch.flush()
    except Exception as exc:   # noqa: BLE001
        stats["errors"].append("flush offsets: %s" % str(exc).splitlines()[0][:200])
        batch._new()


def pending(conn, profiles, with_total: bool = False):
    """Files with something new to read, most recently modified first."""
    known = {}
    for path, done, lines, size, mtime in conn.execute(
            "SELECT path, bytes_done, lines_done, size, mtime FROM transcripts").fetchall():
        known[path] = (done, lines, size, mtime)
    work = []
    total = 0
    for profile in profiles:
        for info in discover(profile):
            total += 1
            row = known.get(info.path)
            if row is None:
                if info.size > 0:
                    work.append((info, None))
                continue
            done, lines, size, mtime = row
            if info.size == size and info.mtime == mtime:
                continue                    # unchanged since the last read
            if info.size != done:
                work.append((info, (done, lines)))
            elif info.mtime != mtime:
                work.append((info, (done, lines)))
    work.sort(key=lambda w: w[0].mtime, reverse=True)
    return (work, total) if with_total else work


def ingest_all(conn, profiles, max_seconds: float | None = None,
               desktop_dirs=None) -> dict:
    """Read what is new in every profile's transcripts, newest files first, for at most
    `max_seconds` (None: until done). Safe to call repeatedly: each call resumes where
    the last stopped. Returns stats; `complete` is True when nothing is left."""
    start = time.monotonic()
    deadline = None if max_seconds is None else start + max_seconds
    stats = {"files_total": 0, "files_pending": 0, "files_read": 0, "files_finished": 0,
             "bytes_read": 0, "bytes_pending": 0, "lines": 0, "messages": 0, "usage": 0,
             "bad_lines": 0, "oversized": 0, "desktop_sessions": 0, "errors": [],
             "profiles": {}}
    if desktop_dirs is None:
        try:
            from . import config
            desktop_dirs = config.load().desktop_dirs
        except Exception:      # noqa: BLE001 - optional source, never fatal
            desktop_dirs = []
    try:
        stats["desktop_sessions"] = ingest_desktop(conn, desktop_dirs)
    except Exception as exc:   # noqa: BLE001
        stats["errors"].append("desktop: %s" % exc)
    work, total = pending(conn, profiles, with_total=True)
    stats["files_total"] = total
    stats["files_pending"] = len(work)
    stats["bytes_pending"] = sum(i.size - (s[0] if s else 0) for i, s in work)
    batch = _Batch(conn)
    for info, state in work:
        # always make some progress, however small the budget
        if deadline is not None and stats["files_read"] and time.monotonic() >= deadline:
            break
        try:
            got = read_file(batch, info, state, deadline)
        except Exception as exc:   # noqa: BLE001 - one bad file must not stop the loop
            stats["errors"].append("%s: %s" % (info.path, str(exc).splitlines()[0][:200]))
            got = None
        if got is not None:
            stats["files_read"] += 1
            stats["files_finished"] += 1 if got.get("done") else 0
            p = stats["profiles"].setdefault(info.profile, {"files": 0, "bytes": 0})
            p["files"] += 1
            p["bytes"] += got["bytes"]
            for k in ("lines", "bad_lines", "oversized"):
                stats[k] += got[k]
            stats["bytes_read"] += got["bytes"]
        if batch.full() or got is None:
            _flush_safely(batch, stats)
    _flush_safely(batch, stats)
    stats["messages"] = batch.counts["messages"]
    stats["usage"] = batch.counts["usage"]
    stats["files_pending"] -= stats["files_finished"]
    stats["bytes_pending"] = max(stats["bytes_pending"] - stats["bytes_read"], 0)
    stats["complete"] = stats["files_pending"] <= 0
    stats["seconds"] = round(time.monotonic() - start, 2)
    stats["errors"] = stats["errors"][:20]
    try:
        hubdb.meta_set(conn, "ingest_last", json.dumps(
            {k: v for k, v in stats.items() if k != "errors"}, default=str))
        hubdb.meta_set(conn, "ingest_last_at", datetime.now(timezone.utc).replace(
            tzinfo=None).isoformat())
    except Exception:          # noqa: BLE001
        pass
    return stats
