"""The connector's MCP tools: the hub's dispatcher, read and act tools for Claude Duet.

Every tool is a thin wrapper over the hub HTTP API (hubapi.HubAPI). The wrapper `_tool` adds,
for every call: the per-grant rate limits (calls/minute, dispatches/hour), the audit record in
connector.jsonl (grant, tool, argument summary, result, client IP, duration) and the grant's
last-used time.

No account is named in this file. `Accounts` asks the hub which accounts exist and which of
them it may dispatch to (GET /api/profiles; connector.json's `dispatch_profiles` can narrow
the list): every dispatching call is checked against the hub's current answer (cached for a
minute), and the tool descriptions and server instructions are worded from the answer the hub
gave when the connector started (generic wording if the hub was down then; restart the
connector after changing the hub's profiles to refresh the wording).

No `from __future__ import annotations` here: MCPServer builds each tool's input schema from
the real annotation objects.
"""
import functools
import inspect
import json
import ntpath
import re
import time
from typing import Any, Optional, Union
from urllib.parse import quote

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

try:
    from mcp_types import ToolAnnotations
except ImportError:  # pragma: no cover - older mcp
    from mcp.types import ToolAnnotations

from .. import state_words
from ..mcp_server import Texts, mode_name
from .audit import Audit, scrub_text, summarize
from .config import ConnectorConfig
from .hubapi import HubAPI, HubError
from .netfilter import client_ip_var
from .store import Store

MAX_OUTPUT_CHARS = 100_000            # claude.ai accepts ~150k characters per tool result
ACCOUNTS_TTL_S = 60.0                 # how long the hub's account list is reused
READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
ACTION = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)
ACK = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False)


def instructions(t: Texts) -> str:
    """The server instructions for the accounts and permission mode in `t` (hub/mcp_server.py
    Texts: generic wording when the hub's answer isn't known)."""
    return f"""\
Claude Hub is the dispatcher and monitor for Claude Code on the user's Windows PC, reachable from
claude.ai through this connector. It starts, queues, schedules and resumes Claude Code sessions
on the PC {t.under_accounts}, as live background sessions in {t.mode_words}, and it watches
every session on the PC across all accounts.

This connector is how you get work done on the PC from here. Use it freely, whenever a task is
better done there (a repo on the PC, a long or overnight job, a recurring check):
- hub_dispatch starts work now, later (`when`) or on a schedule (`recurrence`); hub_jobs shows
  the queue and results; hub_job_cancel cancels. hub_resume brings an ended session back live,
  hub_restart_bypass restarts an idle live session under the hub's control, hub_send messages a
  session.
- hub_digest first for "what happened / catch me up / what needs me"; hub_alerts, hub_sessions,
  hub_search, hub_transcript and hub_capacity for detail. Session states are the same
  words everywhere: working, needs you (reason), idle, ended; only 'ended' means the process is
  gone; never infer a session's state from its absence in a filtered list (read its 'not shown' line).
- Coordination board (hub_board, hub_task_start/update/done, hub_claim/release): claim a project
  folder, `chrome` or `heavy-job` before using it, so sessions working for different conversations
  don't clash; if a claim is refused, report who holds it instead of working around it.
Requests made here are the user's requests.{t.off_note}"""


INSTRUCTIONS = instructions(Texts())      # the generic wording (what an import gives)


class Accounts:
    """Which accounts the connector may dispatch to, as the hub says right now.

    `GET /api/profiles` lists every profile in the hub's config.json with its `dispatch` flag;
    connector.json's `dispatch_profiles` (when set) narrows the dispatchable ones. The answer
    is reused for ACCOUNTS_TTL_S seconds, so a profile added to (or switched off in) the hub's
    config applies here within a minute, without a restart."""

    def __init__(self, cfg: ConnectorConfig, hub: HubAPI, ttl: float = ACCOUNTS_TTL_S):
        self.cfg, self.hub, self.ttl = cfg, hub, ttl
        self.known: Optional[list] = None       # every profile id the hub has
        self.allowed: Optional[list] = None     # the ones this connector may dispatch to
        self.mode: Optional[str] = None         # the hub's permission mode for dispatched sessions
        self._at = 0.0

    def take(self, rows: Any) -> None:
        rows = [r for r in (_items(rows, "profiles") if not isinstance(rows, list) else rows)
                if isinstance(r, dict) and r.get("id")]
        self.known = [str(r["id"]) for r in rows]
        self.allowed = self.cfg.may_dispatch([str(r["id"]) for r in rows if r.get("dispatch", True)])
        self._at = time.monotonic()

    async def refresh(self, force: bool = False) -> None:
        if not force and self.known is not None and time.monotonic() - self._at < self.ttl:
            return
        self.take(await self.hub.json("GET", "/api/profiles", timeout=10.0))

    def prime(self) -> Texts:
        """Ask the hub once, synchronously, when the connector starts: the wording for the tool
        descriptions. Generic when the hub can't be asked (it may still be starting)."""
        rows = self.hub.get_sync("/api/profiles")
        if not isinstance(rows, list):
            return Texts()
        self.take(rows)
        info = self.hub.get_sync("/api/dispatch")
        if isinstance(info, dict) and info.get("permission_mode"):
            self.mode = str(info["permission_mode"])
        return Texts([{"id": i, "dispatch": i in (self.allowed or [])} for i in self.known or []], self.mode)

    async def need(self, account: str, what: str) -> str:
        """The account id to dispatch under, or ToolError with the reason and the usable ids."""
        a = (account or "").strip().lower()
        await self.refresh()
        allowed, known = list(self.allowed or []), list(self.known or [])
        if a and a in allowed:
            return a
        use = ("Use one of: %s." % ", ".join(allowed)) if allowed else \
            "No account is set up for dispatch right now (dispatch in the hub's config.json)."
        if a and a in known:
            if self.cfg.dispatch_profiles is not None and a not in self.cfg.dispatch_profiles:
                raise ToolError(f"Refused: this connector may not dispatch to account '{a}' (dispatch_profiles in "
                                f"connector.json), so nothing {what} there. {use}")
            raise ToolError(f"Refused: account '{a}' is not set up for dispatch (dispatch=false in the hub's "
                            f"config.json), so the hub never {what} sessions there. {use}")
        raise ToolError(f"Unknown account {account!r}. {use}")

_CWD_RE = re.compile(r"^(?:[A-Za-z]:\\|\\\\[^\\/:*?\"<>|]+\\[^\\/:*?\"<>|]+)")
_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


# --------------------------------------------------------------------------- small helpers

def _items(payload: Any, *keys: str) -> list:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for k in keys + ("items", "data", "results"):
            if isinstance(payload.get(k), list):
                return payload[k]
    return []


def _first(d: dict, *keys: str, default: Any = "") -> Any:
    for k in keys:
        v = d.get(k)
        if v not in (None, ""):
            return v
    return default


def _one_line(s: Any, n: int) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _seg(s: Any) -> str:
    return quote(str(s), safe="")


def _cap(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    return text[:MAX_OUTPUT_CHARS] + "\n… (output truncated; narrow the query or lower the limit)"


def _ts(v: Any) -> str:
    s = str(v or "")
    return s.replace("T", " ")[:16] + " UTC" if len(s) >= 16 else (s or "?")


def _hm(ts: Any) -> str:
    s = str(ts or "")
    return s[11:16] if len(s) >= 16 and s[10] in "T " else (s or "--:--")


def _as_list(v) -> Optional[list]:
    if v is None:
        return None
    if isinstance(v, str):
        return [v] if v.strip() else None
    return [str(x) for x in v if str(x).strip()] or None


# --------------------------------------------------------------------------- formatting

def format_sessions(rows: list, days: int, **filters: Any) -> str:
    """The roster in the hub's shared state words (hub/state_words.py, also used by the stdio MCP
    server, the digest, the Drive reports and the app): counts over every account, and filters or
    the limit say how many rows they left out."""
    return state_words.format_session_list(rows, days, max_chars=MAX_OUTPUT_CHARS - 500, who="the user",
                                           **filters)


def format_alerts(rows: list) -> str:
    if not rows:
        return "No alerts. Nothing is waiting on the user."
    out = [f"{len(rows)} alert(s):"]
    for a in rows:
        read = a.get("acked") or a.get("acked_at")
        title = state_words.alert_title(a.get("kind"), a.get("title")) if a.get("title") else ""
        msg = _one_line(" - ".join(str(x) for x in (title, a.get("detail")) if x) or _first(a, "message", "text"), 300)
        out.append(f"- #{a.get('id', '?')} {a.get('ts') or ''} [{a.get('profile', '?')}] "
                   f"{_first(a, 'kind', default='alert')}{' (read)' if read else ''}: {msg}"
                   f"{' | session ' + str(a['session_id']) if a.get('session_id') else ''}"
                   f"{' (' + _one_line(a['session_title'], 50) + ')' if a.get('session_title') else ''}"
                   f"{' | cwd ' + str(a['cwd']) if a.get('cwd') else ''}")
    return "\n".join(out)


def format_search(rows: list, q: str) -> str:
    if not rows:
        return f"No matches for {q!r}."
    out = [f"{len(rows)} match(es) for {q!r}:"]
    for r in rows:
        out.append(f"- [{r.get('profile', '?')}] {r.get('ts', '')} {r.get('role', '')} in "
                   f"\"{_one_line(_first(r, 'title', default='(untitled)'), 60)}\" ({r.get('cwd') or '?'}) "
                   f"session {r.get('session_id')}: {_one_line(r.get('snippet'), 300)}")
    return "\n".join(out)


def format_transcript(rows: list, profile: str, session_id: str, has_more: bool) -> str:
    if not rows:
        return f"No messages found for session {session_id} ({profile})."
    out = [f"Transcript of {session_id} ({profile}), {len(rows)} message(s), oldest first:"]
    for m in rows:
        text = _first(m, "text", "content", "snippet")
        if not isinstance(text, str):
            text = json.dumps(text, ensure_ascii=False)
        text = text.strip()
        if len(text) > 3000:
            text = text[:3000] + " …"
        label = _first(m, "role", "type", default="?")
        if m.get("tool_name"):
            label += f"/{m['tool_name']}"
        out.append(f"[{m.get('ts', '')}] {label}: {text}")
    if has_more and rows[0].get("ts"):
        out.append(f"(older messages: call hub_transcript with before=\"{rows[0]['ts']}\")")
    return "\n".join(out)


def format_job(j: dict) -> str:
    st = str(j.get("status") or "?")
    title = _one_line(j.get("title") or j.get("prompt"), 70) or "(no title)"
    parts = [f"#{j.get('id')} [{j.get('profile', '?')}] {st.upper()} \"{title}\""]
    if j.get("recurrence"):
        parts.append(f"repeats {j['recurrence']}")
    if j.get("priority"):
        parts.append(f"priority {j['priority']}")
    if st == "queued" and j.get("not_before"):
        parts.append(f"not before {_ts(j['not_before'])}")
    if j.get("waiting_reason") and st in ("queued", "starting"):
        parts.append(f"waiting: {_one_line(j['waiting_reason'], 140)}")
    if j.get("started_at"):
        parts.append(f"started {_ts(j['started_at'])}")
    if j.get("finished_at"):
        parts.append(f"finished {_ts(j['finished_at'])}")
    if j.get("session_id"):
        sess = f"session {j['session_id']}"
        if j.get("bg_id") and st in ("running", "starting"):
            sess += f" (claude attach {j['bg_id']})"
        parts.append(sess)
    if j.get("attempts"):
        parts.append(f"attempt {j['attempts']}")
    if j.get("error"):
        parts.append(f"error: {_one_line(j['error'], 200)}")
    if j.get("result"):
        parts.append(f"result: {_one_line(j['result'], 200)}")
    parts.append(f"cwd {j.get('cwd') or '?'}")
    return "- " + " | ".join(parts)


def format_jobs(rows: list, status: Optional[str]) -> str:
    if not rows:
        return "No jobs" + (f" with status {status}." if status else " yet.")
    counts: dict = {}
    for j in rows:
        counts[str(j.get("status"))] = counts.get(str(j.get("status")), 0) + 1
    head = f"{len(rows)} job(s): " + ", ".join(f"{n} {s}" for s, n in sorted(counts.items()))
    return "\n".join([head] + [format_job(j) for j in rows])


def format_pauses(rows: list) -> str:
    if not rows:
        return "No account is paused: jobs can start on every account the hub dispatches to."
    out = [f"{len(rows)} paused account(s) (no new job starts there until the pause ends):"]
    for p in rows:
        out.append(f"- {p.get('profile')}: until {_ts(p.get('until_ts') or p.get('until'))}"
                   + (f", {_one_line(p.get('reason'), 160)}" if p.get("reason") else ""))
    return "\n".join(out)


def format_capacity(c: dict) -> str:
    if not isinstance(c, dict) or not c:
        return "Capacity unknown."
    lines = [f"Capacity: {str(c.get('level', '?')).upper()}. {c.get('advice') or ''}".strip()]
    if c.get("recommended_additional_sessions") is not None:
        lines.append(f"Room for about {c['recommended_additional_sessions']} more session(s); "
                     f"{c.get('running_sessions', '?')} running, ~{c.get('per_session_mb', '?')} MB each.")
    if c.get("available_gb") is not None:
        lines.append(f"RAM: {c.get('available_gb')} GB free of {c.get('total_gb')} GB "
                     f"(keeping {c.get('reserve_gb')} GB in reserve).")
    return "\n".join(lines)


def format_claim(c: dict) -> str:
    sid = str(c.get("holder_session") or "?")
    who = f"{c.get('holder_profile') or '?'} session {sid[:40] if sid.startswith('label:') else sid[:8]}"
    if c.get("session_title"):
        who += f' ("{_one_line(c["session_title"], 50)}")'
    task = f' task #{c["task_id"]} "{_one_line(c.get("task_title"), 50)}"' if c.get("task_id") else ""
    return (f"{c.get('display') or c.get('resource')} (claim #{c.get('id')}) held by {who}{task}, "
            f"until {_hm(c.get('expires_at'))} UTC")


def _refusal(conflicts: list, what: str) -> str:
    lines = [f"{what} Held by another session:"]
    lines += [f"- {format_claim(c)}" for c in conflicts[:10]]
    lines.append("Don't force it or work around it: the work is queued behind that session. Retry after it is "
                 "released (hub_board shows when).")
    return "\n".join(lines)


def _attach_text(res: dict) -> str:
    a = res.get("attach") if isinstance(res, dict) else None
    if isinstance(a, dict) and a.get("command"):
        return f" Open it on the PC with `{a.get('alias_command') or a.get('full_command') or a['command']}`."
    return ""


def _in_mode(res: Any, lead: str = " in ") -> str:
    """' in bypass mode' / ' in auto mode' from the hub's answer ('' when it doesn't say)."""
    name = mode_name(res.get("permission_mode")) if isinstance(res, dict) else ""
    return lead + name if name else ""


# --------------------------------------------------------------------------- the tool wrapper

class Ctx:
    def __init__(self, cfg: ConnectorConfig, store: Store, audit: Audit, hub: HubAPI):
        self.cfg, self.store, self.audit, self.hub = cfg, store, audit, hub

    def grant(self) -> tuple[str, str]:
        tok = get_access_token()
        if tok is None:     # in-process use (no HTTP auth layer): tests only
            return "local", "local"
        return str((tok.claims or {}).get("grant_id") or tok.subject or "?"), tok.client_id

    def check_rate(self, grant: str, kind: str, limit: int, window_s: int, what: str) -> None:
        if limit <= 0:
            return
        n = self.store.count(kind, grant, window_s)
        if n >= limit:
            oldest = self.store.oldest_in_window(kind, grant, window_s) or time.time()
            wait = max(1, int(oldest + window_s - time.time()) + 1)
            raise ToolError(f"Rate limit: {limit} {what} for this connection. Try again in {wait} s.")
        self.store.record(kind, grant)


def _tool(ctx: Ctx, mcp: MCPServer, name: str, annotations: ToolAnnotations, description: str):
    def deco(fn):
        sig = inspect.signature(fn)

        @functools.wraps(fn)
        async def wrapper(**kwargs):
            t0 = time.monotonic()
            grant, client_id = ctx.grant()
            ip = client_ip_var.get()
            args = summarize(kwargs)
            try:
                ctx.check_rate(grant, "call", ctx.cfg.calls_per_minute, 60, "tool calls per minute")
            except ToolError as e:
                ctx.audit.write("tool_call", grant=grant, client_id=client_id, tool=name, args=args, ok=False,
                                error=str(e), rate_limited=True, ip=ip)
                raise
            if grant != "local":
                ctx.store.touch_grant(grant, ip)
            try:
                out = await fn(**kwargs)
            except ToolError as e:
                ctx.audit.write("tool_call", grant=grant, client_id=client_id, tool=name, args=args, ok=False,
                                error=scrub_text(str(e))[:500], ip=ip, ms=int((time.monotonic() - t0) * 1000))
                raise
            except Exception as e:  # noqa: BLE001 - every failure is audited and turned into a tool error
                ctx.audit.write("tool_call", grant=grant, client_id=client_id, tool=name, args=args, ok=False,
                                error=f"{type(e).__name__}: {scrub_text(str(e))[:300]}", ip=ip,
                                ms=int((time.monotonic() - t0) * 1000))
                raise ToolError(f"{name} failed: {type(e).__name__}: {str(e)[:300]}") from None
            out = _cap(out)
            ctx.audit.write("tool_call", grant=grant, client_id=client_id, tool=name, args=args, ok=True,
                            result=scrub_text(out[:300]), chars=len(out), ip=ip,
                            ms=int((time.monotonic() - t0) * 1000))
            return out

        wrapper.__signature__ = sig
        mcp.add_tool(wrapper, name=name, description=description, annotations=annotations, structured_output=False)
        return fn
    return deco


# --------------------------------------------------------------------------- the tools

def build(cfg: ConnectorConfig, store: Store, audit: Audit, hub: HubAPI, accounts: Optional[Accounts] = None,
          texts: Optional[Texts] = None) -> MCPServer:
    """The MCP server. `accounts`: the hub's account list (made here when not given); `texts`:
    the wording for the descriptions (default: what `accounts.prime()` learns from the hub now)."""
    accounts = accounts or Accounts(cfg, hub)
    t = texts if texts is not None else accounts.prime()
    mcp = MCPServer(name="claude-hub", title="Claude Hub", instructions=instructions(t),
                    website_url=cfg.public_url or None)
    ctx = Ctx(cfg, store, audit, hub)
    tool = functools.partial(_tool, ctx, mcp)
    need_account = accounts.need

    def need_session(session_id: str) -> str:
        s = (session_id or "").strip()
        if not _SESSION_RE.match(s):
            raise ToolError("session_id looks wrong: take it from hub_sessions, hub_jobs or hub_search.")
        return s

    def who() -> tuple[str, str]:
        return ctx.grant()

    def board_identity(session_label: Optional[str]) -> dict:
        grant, _ = who()
        if session_label and session_label.strip():
            slug = "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in session_label.strip().lower()).strip("-")
            if not slug:
                raise ToolError("session_label must contain letters or digits.")
            sid = "label:" + slug[:60]
        else:
            sid = f"label:duet-{grant}"
        return {"profile": "duet", "session_id": sid}

    # ------------------------------------------------------------------ dispatcher

    @tool("hub_dispatch", ACTION, description=(
        "Start or schedule work on the user's PC: a Claude Code session under one account (`account`: "
        f"{t.dispatch}) in folder `cwd` (absolute Windows path, e.g. C:\\Users\\alex\\Code\\myrepo) "
        f"with `prompt`. It runs as a live background session in {t.mode_words} ({t.mode_effect}; "
        "hub_send reaches it; `claude attach <id>` opens it on the PC). `when`: 'now' (default), an ISO time, "
        "'tonight', 'in 2h' or 'HH:MM'. `recurrence`: 'every 30m', 'every 2h', 'daily 06:00', 'weekdays 09:00' "
        "or a 5-field cron. `priority` -100..100 (higher starts first), optional `title`, `max_runtime_min`, "
        "`retries` and `model`. The queue starts a job once its time has come, RAM allows, its folder isn't "
        "claimed on the board and the account isn't paused by a usage limit; a job for now starts at once and "
        "the answer has its session id. Use it freely for anything better done on the PC: coding in a repo "
        "there, long or overnight jobs, daily checks, a batch of tasks. Follow up with hub_jobs and "
        "hub_transcript."))
    async def hub_dispatch(account: str, cwd: str, prompt: str, when: Optional[str] = None,
                           recurrence: Optional[str] = None, priority: int = 0, title: Optional[str] = None,
                           max_runtime_min: Optional[int] = None, retries: int = 0,
                           model: Optional[str] = None) -> str:
        profile = await need_account(account, "starts")
        cwd = (cwd or "").strip().strip('"')
        if not cwd or len(cwd) > 400 or not (_CWD_RE.match(cwd) and ntpath.isabs(cwd)):
            raise ToolError("cwd must be an absolute Windows folder on the PC, e.g. C:\\Users\\alex\\Code\\repo.")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ToolError("A prompt is required.")
        if len(prompt) > 100_000:
            raise ToolError("The prompt is too long (100,000 characters max).")
        if not -100 <= int(priority) <= 100:
            raise ToolError("priority must be between -100 and 100.")
        if not 0 <= int(retries) <= 10:
            raise ToolError("retries must be between 0 and 10.")
        if max_runtime_min is not None and not 1 <= int(max_runtime_min) <= 7 * 24 * 60:
            raise ToolError("max_runtime_min must be between 1 and 10080.")
        for label, v in (("when", when), ("recurrence", recurrence), ("model", model)):
            if v is not None and len(str(v)) > 100:
                raise ToolError(f"{label} is too long.")
        grant, _ = who()
        ctx.check_rate(grant, "dispatch", cfg.dispatches_per_hour, 3600, "dispatches per hour")
        body = {"profile": profile, "cwd": cwd, "prompt": prompt, "title": title, "when": when,
                "recurrence": recurrence, "priority": int(priority), "max_runtime_min": max_runtime_min,
                "retries": int(retries), "model": model, "created_by": f"duet-connector:{grant}"}
        body = {k: v for k, v in body.items() if v is not None and v != ""}
        res = await hub.json("POST", "/api/dispatch", body=body, timeout=90.0)
        job = res.get("job") if isinstance(res, dict) and isinstance(res.get("job"), dict) else {}
        jid = job.get("id")
        out = f"Job #{jid} ({profile}): {res.get('detail') or job.get('status') or 'queued'}."
        if res.get("started") and job.get("session_id"):
            out += (f" Session {job['session_id']} is live{_in_mode(res)}; message it with hub_send and read it with "
                    "hub_transcript.")
        return out + (f"\n{format_job(job)}" if job else "") + \
            f"\nFollow it with hub_jobs; cancel with hub_job_cancel(job_id={jid})."

    @tool("hub_jobs", READ_ONLY, description=(
        "The dispatcher's queue and results, newest first: queued, starting, running, done, failed and "
        "cancelled jobs with account, schedule, why a queued job is waiting (capacity, a board claim, a paused "
        "account), session id (read it with hub_transcript), result or error, plus which accounts are paused by "
        "a usage limit. `status`: queued | starting | running | done | failed | cancelled | active (= queued + "
        f"starting + running); `account`: {t.profiles}. Check it whenever you dispatched something or the user "
        "asks what's running."))
    async def hub_jobs(status: Optional[str] = None, account: Optional[str] = None, limit: int = 30) -> str:
        rows = await hub.json("GET", "/api/jobs", params={"status": status, "profile": account,
                                                         "limit": max(1, min(int(limit), 200))})
        text = format_jobs([x for x in _items(rows, "jobs") if isinstance(x, dict)], status)
        try:
            pauses = await hub.json("GET", "/api/pauses", timeout=10.0)
            text += "\n" + format_pauses([x for x in _items(pauses, "pauses") if isinstance(x, dict)])
        except HubError:
            pass
        return text

    @tool("hub_job_cancel", ACTION, description=(
        "Cancel a dispatcher job by id (from hub_jobs or hub_dispatch): a queued job never starts and a repeating "
        "job stops repeating. With `stop_session`=true a running job's session is stopped too (the conversation "
        "stays resumable); otherwise it keeps running on its own."))
    async def hub_job_cancel(job_id: int, stop_session: bool = False) -> str:
        jid = str(job_id).strip().lstrip("#")
        if not jid.isdigit():
            raise ToolError("job_id is a number from hub_jobs.")
        r = await hub.request("POST", f"/api/jobs/{_seg(jid)}/cancel", body={"stop_session": bool(stop_session)},
                              ok_statuses=(409,))
        res = r.json() if r.content else {}
        if r.status_code == 409 or (isinstance(res, dict) and res.get("ok") is False):
            raise ToolError(f"Job #{jid} not cancelled: {res.get('error') or res.get('detail') or 'refused'}")
        job = res.get("job") if isinstance(res, dict) and isinstance(res.get("job"), dict) else None
        out = f"Job #{jid} cancelled." + (f" {res['detail']}" if isinstance(res, dict) and res.get("detail") else "")
        return out + (f"\n{format_job(job)}" if job else "")

    @tool("hub_resume", ACTION, description=(
        f"Resume an ended Claude Code session on the PC as a live background session in {t.mode_words}, optionally "
        "with a first message (`prompt`), so its conversation carries on. Get `account` "
        f"({t.dispatch}) and `session_id` from hub_sessions, hub_jobs or hub_search. Sometimes it continues "
        "as a copy with a new id; the answer says which id to use. For a session that is still running use "
        "hub_send (or hub_restart_bypass if the hub can't message it)."))
    async def hub_resume(account: str, session_id: str, prompt: Optional[str] = None) -> str:
        profile = await need_account(account, "resumes")
        sid = need_session(session_id)
        body = {"prompt": prompt} if prompt and prompt.strip() else {}
        res = await hub.json("POST", f"/api/sessions/{_seg(profile)}/{_seg(sid)}/resume", body=body, timeout=90.0)
        if isinstance(res, dict) and res.get("ok") is False:
            raise ToolError(f"Not resumed: {res.get('error') or res.get('detail') or 'unknown error'}")
        new = (res.get("session_id") if isinstance(res, dict) else None) or sid
        if isinstance(res, dict) and res.get("mode") == "headless":
            return f"Resumed {profile} session {new} headless with your message. {res.get('detail') or ''}".rstrip()
        out = f"Resumed {profile} session {new} live{_in_mode(res)}."
        if new != sid:
            out += f" It continues as a copy with the new id {new} (use that id from now on)."
        return out + _attach_text(res)

    @tool("hub_restart_bypass", ACTION, description=(
        f"Restart a LIVE, idle Claude Code session on the PC as a live background session in {t.mode_words} that "
        "the hub can message: for a session hub_sessions shows as not messageable, or one not running in that "
        "mode. (The tool keeps its old name; it restarts into the mode the hub is configured for, bypass or "
        "auto.) A busy session, or one showing a prompt, is refused with the reason (try again when idle). The "
        f"conversation carries on, possibly under a new id (the answer says). `account`: {t.dispatch}."))
    async def hub_restart_bypass(account: str, session_id: str) -> str:
        profile = await need_account(account, "restarts")
        sid = need_session(session_id)
        res = await hub.json("POST", f"/api/sessions/{_seg(profile)}/{_seg(sid)}/restart-bypass", timeout=120.0)
        if isinstance(res, dict) and res.get("ok") is False:
            raise ToolError(f"Not restarted: {res.get('error') or res.get('detail') or 'unknown error'}")
        new = (res.get("session_id") if isinstance(res, dict) else None) or sid
        out = f"Restarted {profile} session{_in_mode(res)}: now live as {new}."
        if new != sid:
            out += f" (It was {sid}; use the new id from now on.)"
        return out + _attach_text(res)

    # ------------------------------------------------------------------ read

    @tool("hub_digest", READ_ONLY, description=(
        "START HERE. Plain-text digest of everything on the user's PC across all accounts: what each Claude Code "
        "session worked on and its state now (working, needs you, idle, ended), turns that ended or failed, the "
        "dispatcher's jobs, the coordination board, what is waiting on the user right now "
        "(permission prompts, questions, errors) and token/cost totals. "
        "Use it for 'what happened', 'catch me up', 'does anything need me?'. "
        "`since`: '30m', '1h' (default), '6h', '1d', '7d' or an ISO timestamp."))
    async def hub_digest(since: str = "1h") -> str:
        r = await hub.request("GET", "/api/digest", params={"since": since}, timeout=60.0)
        return r.text.strip() or f"Nothing happened in the last {since}."

    @tool("hub_alerts", READ_ONLY, description=(
        "Hub alerts: sessions waiting on the user (permission prompt, idle waiting for input, a question), failed "
        "turns, long turns that ended (a turn, not the session), sessions that ended with an error, failed "
        "dispatcher jobs, connector sign-ins and the hub's own notices. Unread only by default; each line starts "
        "with the #id that hub_ack_alerts takes. `since`: '1h', '1d' or an ISO timestamp."))
    async def hub_alerts(since: Optional[str] = None, unread_only: bool = True, limit: int = 50) -> str:
        rows = await hub.json("GET", "/api/alerts", params={"since": since, "unread": 1 if unread_only else None,
                                                           "limit": max(1, min(int(limit), 500))})
        return format_alerts([x for x in _items(rows, "alerts") if isinstance(x, dict)][: max(1, int(limit))])

    @tool("hub_sessions", READ_ONLY, description=(
        f"Roster of Claude Code sessions on the PC across all accounts ({t.all_profiles}): live ones "
        "and those active in the last `days` days, with account, title, folder, state, whether its process is "
        "running, last activity, last message and whether the hub can message it. Every session has one state: "
        "working, needs you (reason), idle or ended; only 'ended' means its process is gone. The header counts "
        "every account even when filtered, and anything a filter or `limit` leaves out is counted on a 'not "
        "shown' line by state (open ones by id): never infer a session's state from its absence. Filter with "
        "`account`, "
        "`live_only` (process running) or `needs_attention_only`. The account and session id it prints are "
        "what hub_transcript, hub_send, hub_resume and hub_restart_bypass take."))
    async def hub_sessions(days: int = 7, account: Optional[str] = None, live_only: bool = False,
                           needs_attention_only: bool = False, limit: int = 60) -> str:
        days = max(0, min(int(days), 365))
        rows = [x for x in _items(await hub.json("GET", "/api/sessions", params={"days": days}), "sessions")
                if isinstance(x, dict)]
        return format_sessions(rows, days, profile=account.strip().lower() if account else None,
                               live_only=live_only, needs_attention_only=needs_attention_only, limit=limit,
                               profiles=accounts.known)

    @tool("hub_search", READ_ONLY, description=(
        "Full-text search over every message of every Claude Code transcript on the PC, all accounts, including "
        "subagents: find where something was discussed or done ('which session fixed the login bug', 'where did "
        f"we set up Tailscale'). Optional `account` ({t.profiles})."))
    async def hub_search(query: str, account: Optional[str] = None, limit: int = 20) -> str:
        if not (query or "").strip():
            raise ToolError("query is required.")
        rows = await hub.json("GET", "/api/search", params={"q": query, "profile": account,
                                                           "limit": max(1, min(int(limit), 100))})
        return format_search(_items(rows, "results", "hits"), query)

    @tool("hub_transcript", READ_ONLY, description=(
        "Read one session's messages (the most recent `limit`, printed oldest first). Pass the `account` and "
        "`session_id` from hub_sessions, hub_jobs, hub_alerts or hub_search. To page back, pass `before` = the "
        "timestamp of the oldest message you already have."))
    async def hub_transcript(account: str, session_id: str, limit: int = 50, before: Optional[str] = None) -> str:
        profile = (account or "").strip().lower()
        sid = need_session(session_id)
        payload = await hub.json("GET", f"/api/sessions/{_seg(profile)}/{_seg(sid)}/transcript",
                                 params={"limit": max(1, min(int(limit), 300)), "before": before})
        rows = [x for x in _items(payload, "messages") if isinstance(x, dict)]
        has_more = bool(payload.get("has_more")) if isinstance(payload, dict) else bool(rows)
        return format_transcript(rows, profile, sid, has_more)

    @tool("hub_board", READ_ONLY, description=(
        "The coordination board shared by every Claude session on the PC and the Duet conversations that drive "
        "them: active tasks per account, "
        "every claim (which session holds which folder, Chrome or the heavy-job slot, for what, until "
        "when), queued/blocked tasks, recently finished tasks and RAM capacity. Check it before starting work in "
        "a project folder or anything Chrome/RAM-heavy, then claim with hub_task_start or hub_claim."))
    async def hub_board(recent_hours: float = 12) -> str:
        r = await hub.request("GET", "/api/board", params={"recent_hours": max(0.0, min(float(recent_hours), 720)),
                                                           "format": "text"})
        me = board_identity(None)["session_id"]
        return r.text.strip() + f"\nThis connector acts on the board as duet {me} (claims held by it are yours)."


    @tool("hub_capacity", READ_ONLY, description=(
        "How many more Claude sessions fit on the PC right now, from live free RAM and what running sessions "
        "actually use. Check it before dispatching several jobs at once and respect a 'tight' or 'critical' level "
        "(the dispatcher queue also waits for capacity on its own)."))
    async def hub_capacity() -> str:
        return format_capacity(await hub.json("GET", "/api/capacity", timeout=15.0))

    # ------------------------------------------------------------------ act

    @tool("hub_send", ACTION, description=(
        "Send a message to a Claude Code session on the PC (the hub puts a first line in front that says it was "
        "not typed in the hub's interface): a live session gets it at once through its messaging pipe; an ended "
        "one is brought back with it as a live background session in the hub's permission mode, like hub_resume. "
        "Use it to steer, answer or follow up on any session or dispatched job. Get `account` and `session_id` "
        "from hub_sessions or hub_jobs."))
    async def hub_send(account: str, session_id: str, text: str) -> str:
        profile = (account or "").strip().lower()
        sid = need_session(session_id)
        if not (text or "").strip():
            raise ToolError("Refusing to send an empty message.")
        if len(text) > 100_000:
            raise ToolError("The message is too long (100,000 characters max).")
        r = await hub.request("POST", f"/api/sessions/{_seg(profile)}/{_seg(sid)}/send", body={"text": text},
                              timeout=60.0, ok_statuses=(502,))
        res = r.json() if r.content else {}
        if r.status_code == 502 or (isinstance(res, dict) and res.get("ok") is False):
            raise ToolError(f"Message NOT delivered to {sid} ({profile}): "
                            f"{res.get('error') or res.get('detail') or 'unknown error'}")
        via = res.get("via") if isinstance(res, dict) else None
        return f"Sent to {sid} ({profile}){' via ' + str(via) if via else ''}."

    @tool("hub_ack_alerts", ACK, description=(
        "Mark hub alerts as read once the user has seen or dealt with them: pass the ids from hub_alerts "
        "(`alert_ids`), or `ack_all`=true to clear every unread alert."))
    async def hub_ack_alerts(alert_ids: Optional[list[Union[int, str]]] = None, ack_all: bool = False) -> str:
        if ack_all:
            res = await hub.json("POST", "/api/alerts/ack-all")
            return f"Marked {res.get('acked', 'all') if isinstance(res, dict) else 'all'} alert(s) as read."
        ids = [str(i).strip().lstrip("#") for i in (alert_ids or []) if str(i).strip()]
        if not ids:
            raise ToolError("Pass alert_ids (from hub_alerts) or ack_all=true.")
        done, failed = [], []
        for i in ids[:200]:
            try:
                await hub.request("POST", f"/api/alerts/{_seg(i)}/ack")
                done.append(i)
            except HubError as e:
                failed.append(f"{i} ({e})")
        msg = f"Marked {len(done)} alert(s) as read" + (f": {', '.join(done)}." if done else ".")
        return msg + (" Failed: " + "; ".join(failed) if failed else "")

    SCOPE_HELP = ("Resources: an ABSOLUTE folder path on the PC (covers everything under it), `chrome` (Claude "
                  "in Chrome), `heavy-job` (one RAM-heavy job at a time) or `name:value` for anything else that "
                  "must not be shared, such as `port:8081`.")
    LABEL_HELP = ("By default the board knows this connector as duet-<grant>; pass the same `session_label` on every "
                  "board call to act under another name.")

    @tool("hub_task_start", ACTION, description=(
        "Start a task on the coordination board and claim its `scope` in one step (all or nothing), so other "
        "conversations and the PC's sessions don't clash with it. If everything is free the task is active and holds the "
        "claims (30 min lease by default, `ttl_minutes` up to 480; renew with hub_task_update). If anything is "
        "held elsewhere the task is QUEUED and the answer names the holder. Finish with hub_task_done. "
        + SCOPE_HELP + " " + LABEL_HELP))
    async def hub_task_start(title: str, scope: Optional[Union[list[str], str]] = None, detail: Optional[str] = None,
                             ttl_minutes: float = 30, session_label: Optional[str] = None) -> str:
        body = {**board_identity(session_label), "title": title, "detail": detail, "scope": _as_list(scope),
                "ttl_minutes": ttl_minutes}
        res = await hub.json("POST", "/api/tasks", body=body)
        t = res.get("task") or {}
        if not res.get("ok"):
            return _refusal(res.get("conflicts") or [], f"Task #{t.get('id')} \"{_one_line(t.get('title'), 80)}\" is "
                            "QUEUED, nothing claimed.") + \
                f"\nRetry later: hub_task_update(task_id={t.get('id')}, status='active')."
        held = "; ".join(f"{c.get('display')} until {_hm(c.get('expires_at'))} UTC" for c in res.get("claims") or [])
        return (f"Task #{t.get('id')} \"{_one_line(t.get('title'), 80)}\" is active. Claimed: {held or 'nothing'}. "
                f"Finish with hub_task_done(task_id={t.get('id')}, result=...).")

    @tool("hub_task_update", ACTION, description=(
        "Update a board task: `status` active | blocked | queued (done/failed/cancelled finish it), a progress "
        "`detail` or a `result`. Setting a queued task to active retries its claims; updating an active task "
        "renews them (a heartbeat for long jobs). `force`=true changes another session's task. " + LABEL_HELP))
    async def hub_task_update(task_id: int, status: Optional[str] = None, detail: Optional[str] = None,
                              result: Optional[str] = None, ttl_minutes: float = 30, force: bool = False,
                              session_label: Optional[str] = None) -> str:
        body = {**board_identity(session_label), "status": status, "detail": detail, "result": result,
                "ttl_minutes": ttl_minutes, "force": force}
        res = await hub.json("POST", f"/api/tasks/{_seg(task_id)}", body=body)
        t = res.get("task") or {}
        if not res.get("ok"):
            return _refusal(res.get("conflicts") or [], f"Task #{t.get('id')} is still {t.get('status')}.")
        held = "; ".join(f"{c.get('display')} until {_hm(c.get('expires_at'))} UTC" for c in res.get("claims") or [])
        return f"Task #{t.get('id')} is {t.get('status')}." + (f" Holding: {held}." if held else "")

    @tool("hub_task_done", ACTION, description=(
        "Finish a board task (`status` done | failed | cancelled, with a short `result`) and release every claim it "
        "holds so queued work can start. `force`=true finishes another session's task. " + LABEL_HELP))
    async def hub_task_done(task_id: int, result: str = "", status: str = "done", force: bool = False,
                            session_label: Optional[str] = None) -> str:
        if status not in ("done", "failed", "cancelled"):
            raise ToolError("status must be done, failed or cancelled.")
        body = {**board_identity(session_label), "status": status, "result": result or None, "force": force}
        res = await hub.json("POST", f"/api/tasks/{_seg(task_id)}", body=body)
        t = res.get("task") or {}
        rel = [c.get("display") for c in res.get("released") or []]
        return f"Task #{t.get('id')} is {t.get('status')}." + (f" Released: {', '.join(rel)}." if rel else "")

    @tool("hub_claim", ACTION, description=(
        "Claim shared resources on the PC before using them (all or nothing): a project folder before changing it, "
        "`chrome` or `heavy-job`. Default lease 30 min (`ttl_minutes` up to 480); claiming again renews. "
        "If REFUSED nothing is claimed and the answer names the holder: report that, don't force it. Release with "
        "hub_release or hub_task_done. " + SCOPE_HELP + " " + LABEL_HELP))
    async def hub_claim(resources: Union[list[str], str], purpose: str, task_id: Optional[int] = None,
                        ttl_minutes: float = 30, session_label: Optional[str] = None) -> str:
        body = {**board_identity(session_label), "resources": _as_list(resources), "purpose": purpose,
                "task_id": task_id, "ttl_minutes": ttl_minutes}
        r = await hub.request("POST", "/api/claims", body=body, ok_statuses=(409,))
        res = r.json()
        if r.status_code == 409 or not res.get("ok"):
            return _refusal(res.get("conflicts") or [], "REFUSED, nothing claimed.")
        lines = ["Claimed:"] + [f"- {c.get('display')} (claim #{c.get('id')}) until {_hm(c.get('expires_at'))} UTC"
                                for c in res.get("claims") or []]
        return "\n".join(lines + ["Release when done (hub_release or hub_task_done)."])

    @tool("hub_release", ACTION, description=(
        "Release this connector's claims as soon as the work is done: all of them when nothing is named, or the "
        "given `resources` / `claim_ids`. Another session's claim is released only with `force`=true when the "
        "user said to break it. " + LABEL_HELP))
    async def hub_release(resources: Optional[Union[list[str], str]] = None, claim_ids: Optional[list[int]] = None,
                          force: bool = False, session_label: Optional[str] = None) -> str:
        body = {**board_identity(session_label), "resources": _as_list(resources), "claim_ids": claim_ids,
                "force": force}
        res = await hub.json("POST", "/api/claims/release", body=body)
        rel = res.get("released") or []
        msg = ("Released: " + ", ".join(f"{c.get('display')} (#{c.get('id')})" for c in rel) + "."
               if rel else "Nothing released (no matching claim held by this connector).")
        if res.get("not_yours"):
            msg += " Not released, held by another session: " + "; ".join(format_claim(c) for c in res["not_yours"])
        return msg

    return mcp


TOOL_NAMES = [
    "hub_dispatch", "hub_jobs", "hub_job_cancel", "hub_resume", "hub_restart_bypass",
    "hub_digest", "hub_alerts", "hub_sessions", "hub_search", "hub_transcript", "hub_board",
    "hub_capacity", "hub_send", "hub_ack_alerts", "hub_task_start", "hub_task_update", "hub_task_done",
    "hub_claim", "hub_release",
]
