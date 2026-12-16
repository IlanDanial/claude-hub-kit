"""Command line for Claude Hub.

    python -m hub serve [--port N] [--no-ingest]   run the server (foreground)
    python -m hub stop                             ask a running server to shut down gracefully
    python -m hub passcode                         set the UI passcode (prompted twice)
    python -m hub status | sessions | alerts [--since 2h] [--unread]
    python -m hub digest [--since 1h] | search <q> | send <profile> <session_id> <text>
    python -m hub ingest --once --max-seconds N    one ingest pass (only while the server is down)
    python -m hub capacity [--json]                RAM-based room for more sessions (no server needed)
    python -m hub board [--recent 12]              coordination board: tasks and claims, all accounts
    python -m hub claim <resource>... [--purpose P] [--ttl 30] [--as NAME]
    python -m hub release [<resource>...] [--id N] [--force] [--as NAME]

Dispatcher (live background sessions under the accounts config.json marks for dispatch, in its
`permission_mode`: auto or bypassPermissions; `python -m hub status` lists both):
    python -m hub dispatch <profile> <cwd> <prompt...> [--title T] [--when W] [--repeat R]
                           [--priority N] [--max-runtime MIN] [--retries N] [--model M] [--file F]
    python -m hub jobs [--status active|queued|running|done|failed|cancelled] [--profile P]
    python -m hub cancel <job_id> [--stop-session]
    python -m hub resume <profile> <session_id> [message...]
    python -m hub restart <profile> <session_id>      restart an idle live session under the hub's control
    python -m hub pauses [--unpause PROFILE]           accounts paused by a usage limit

Client commands talk to the running server over HTTP with the api_token from config.json.
When it is not running they print "hub not running" and exit 2.
"""
from __future__ import annotations

import argparse
import getpass
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

EXIT_DOWN = 2


class HubDown(Exception):
    pass


class HubError(Exception):
    pass


def _cfg():
    from hub import config
    return config.load()


def _request(cfg, method: str, path: str, body=None, timeout: float = 60.0, port: int | None = None):
    """-> (status, content_type, bytes). Raises HubDown when nothing listens on the port."""
    url = f"http://127.0.0.1:{port or getattr(cfg, 'port', 8787) or 8787}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {cfg.api_token}")
    req.add_header("Accept", "application/json, text/plain")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never via a proxy
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, r.headers.get("Content-Type", ""), r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type", ""), e.read()
    except urllib.error.URLError as e:
        reason = e.reason
        if isinstance(reason, (ConnectionRefusedError, ConnectionResetError)) or "refused" in str(reason).lower() \
                or "10061" in str(reason):
            raise HubDown() from e
        raise HubError(f"cannot reach the hub: {reason}") from e
    except ConnectionError as e:
        raise HubDown() from e
    except TimeoutError as e:
        raise HubError("the hub did not answer in time") from e


def _api(cfg, method: str, path: str, body=None, timeout: float = 60.0):
    status, ctype, raw = _request(cfg, method, path, body, timeout)
    if "json" in ctype:
        payload = json.loads(raw or b"null")
    else:
        payload = raw.decode("utf-8", "replace")
    if status >= 400:
        msg = payload.get("error") if isinstance(payload, dict) else str(payload)
        raise HubError(f"HTTP {status}: {msg}")
    return payload


def is_running(cfg, port: int | None = None) -> bool:
    try:
        status, _, _ = _request(cfg, "GET", "/api/health", timeout=3.0, port=port)
        return True
    except HubDown:
        return False
    except HubError:
        return True  # something answers on the port


# --------------------------------------------------------------------------- formatting

def _ago(ts) -> str:
    if not ts:
        return "-"
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return str(ts)[:16]
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    secs = (datetime.now(timezone.utc) - dt).total_seconds()
    if secs < 60:
        return "now"
    if secs < 3600:
        return f"{int(secs // 60)}m"
    if secs < 86400:
        return f"{int(secs // 3600)}h"
    return f"{int(secs // 86400)}d"


def _short(s, n: int) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 3] + "..."  # ASCII: Windows consoles mangle U+2026


def _home(p: str | None) -> str:
    import os
    p = p or ""
    home = os.path.expanduser("~")
    return "~" + p[len(home):] if p.lower().startswith(home.lower()) else p


_BADGE = {"needs_you": "NEEDS YOU", "working": "working", "idle": "idle", "ended": "ended"}
_ORDER = {"needs_you": 0, "working": 1, "idle": 2, "ended": 3}


def _print_json(obj) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False, default=str))


# --------------------------------------------------------------------------- commands

def cmd_serve(args) -> int:
    cfg = _cfg()
    port = args.port or getattr(cfg, "port", 8787)
    if is_running(cfg, port):
        print(f"hub already running on 127.0.0.1:{port}")
        return 1
    from hub import server
    return server.serve(port=port, db_path=args.db, ingest=not args.no_ingest, roster=not args.no_roster,
                        log_level=args.log_level)


def cmd_stop(args) -> int:
    cfg = _cfg()
    _api(cfg, "POST", "/api/admin/shutdown")
    print("hub stopping")
    return 0


def cmd_passcode(args) -> int:
    from hub import config
    pw1 = getpass.getpass("New UI passcode: ")
    pw2 = getpass.getpass("Repeat passcode: ")
    if pw1 != pw2:
        print("passcodes do not match; nothing changed")
        return 1
    if len(pw1) < 6:
        print("too short: use at least 6 characters; nothing changed")
        return 1
    config.set_passcode(pw1)
    print("Passcode set. Devices signed in with the old passcode are signed out.")
    return 0


def cmd_status(args) -> int:
    cfg = _cfg()
    health = _api(cfg, "GET", "/api/health")
    stats = _api(cfg, "GET", "/api/stats")
    if args.json:
        _print_json({"health": health, "stats": stats})
        return 0
    up = int(health.get("uptime_s") or 0)
    print(f"hub {health.get('version')} running on 127.0.0.1:{getattr(cfg, 'port', 8787)} "
          f"(up {up // 3600}h{(up % 3600) // 60:02d}m)"
          + ("" if health.get("login_configured") else "  [no UI passcode set: python -m hub passcode]"))
    ing = stats.get("ingest") or {}
    if ing.get("last_seconds") is not None:
        line = f"ingest: {ing.get('passes', 0)} passes, last took {ing['last_seconds']}s, at {ing.get('last_finished')}"
    else:
        line = "ingest: no pass yet" + (f" (previous run finished {ing['last_finished']})" if ing.get("last_finished") else "")
        if ing.get("enabled") is False:
            line += " [disabled: serve --no-ingest]"
    if ing.get("last_error"):
        line += f"  ERROR {ing['last_error']}"
    print(line)
    prog = stats.get("progress")
    if isinstance(prog, dict) and prog:
        pct = prog.get("percent")
        print("backfill: " + (f"{pct:.1f}% " if isinstance(pct, (int, float)) else "")
              + ", ".join(f"{k}={v}" for k, v in prog.items() if k != "percent"))
    counts = stats.get("counts") or {}
    if counts:
        print("counts: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    ro = stats.get("roster") or {}
    if ro.get("last_error"):
        print(f"roster: ERROR {ro['last_error']}")
    hk = stats.get("hooks") or {}
    print(f"hooks: {hk.get('received', 0)} received, {hk.get('errors', 0)} errors")
    line = _profiles_line(cfg)
    if line:
        print(line)
    dr = stats.get("drive") or {}
    if dr.get("enabled"):
        print(f"drive reports: on, {dr.get('dir')}" + (f"  ERROR {dr['last_error']}" if dr.get("last_error") else ""))
    elif dr.get("last_error"):
        print(f"drive reports: off  ({dr['last_error']})")
    jb = stats.get("jobs") or {}
    if jb:
        line = "dispatcher: " + ("running" if jb.get("running") else
                                 "off (dispatch_enabled=false)" if jb.get("enabled") is False else "not running")
        if jb.get("last_error"):
            line += f"  ERROR {jb['last_error']}"
        print(line)
    return 0


def _profiles_line(cfg) -> str:
    """'profiles: default, team (watch only); dispatched sessions run in auto mode', from
    config.json: the accounts the hub knows and which of them it may start sessions under."""
    profs = list(getattr(cfg, "profiles", None) or [])
    if not profs:
        return ""
    names = ", ".join(str(p.id) + ("" if getattr(p, "dispatch", True) else " (watch only)") for p in profs)
    mode = "bypass" if getattr(cfg, "permission_mode", "auto") == "bypassPermissions" else "auto"
    return f"profiles: {names}; dispatched sessions run in {mode} mode"


def cmd_sessions(args) -> int:
    cfg = _cfg()
    rows = _api(cfg, "GET", f"/api/sessions?days={args.days}")
    if args.json:
        _print_json(rows)
        return 0
    if not rows:
        print("no sessions")
        return 0
    by: dict[str, list] = {}
    for r in rows:
        by.setdefault(r.get("profile") or "?", []).append(r)
    accounts = {p.id: getattr(p, "account", "") for p in getattr(cfg, "profiles", [])}
    for prof, items in by.items():
        if not args.all:
            items = [r for r in items if r.get("ui_state") != "ended"] or []
        print(f"\n{prof}  {accounts.get(prof, '')}  ({len(items)})")
        items.sort(key=lambda r: str(r.get("last_activity") or ""), reverse=True)
        items.sort(key=lambda r: _ORDER.get(r.get("ui_state"), 9))  # stable: state first, newest first
        for r in items:
            title = r.get("title") or r.get("name") or (r.get("session_id") or "")[:8]
            flags = "" if r.get("can_send") else "  [view-only]"
            print(f"  {_BADGE.get(r.get('ui_state'), '?'):9} {_ago(r.get('last_activity')):>4}  "
                  f"{_short(title, 48):48}  {_short(_home(r.get('cwd')), 40)}{flags}")
            print(f"            {r.get('session_id')}")
    if not args.all:
        n_ended = sum(1 for r in rows if r.get("ui_state") == "ended")
        if n_ended:
            print(f"\n({n_ended} ended sessions hidden; --all to show)")
    return 0


def cmd_alerts(args) -> int:
    cfg = _cfg()
    q = {"limit": str(args.limit)}
    if args.since:
        q["since"] = args.since
    if args.unread:
        q["unread"] = "1"
    rows = _api(cfg, "GET", "/api/alerts?" + urllib.parse.urlencode(q))
    if args.json:
        _print_json(rows)
        return 0
    if not rows:
        print("no alerts")
        return 0
    for a in rows:
        mark = " " if a.get("acked") or a.get("acked_at") or a.get("read") else "*"
        what = a.get("message") or a.get("text") or a.get("title") or ""
        print(f"{mark} {str(a.get('id', '')):>5} {_ago(a.get('ts') or a.get('created_at')):>4}  "
              f"{(a.get('profile') or ''):9} {(a.get('kind') or a.get('type') or ''):18} {_short(what, 80)}")
    return 0


def cmd_digest(args) -> int:
    cfg = _cfg()
    text = _api(cfg, "GET", "/api/digest?" + urllib.parse.urlencode({"since": args.since}))
    print(text if isinstance(text, str) else json.dumps(text, indent=2))
    return 0



def cmd_search(args) -> int:
    cfg = _cfg()
    q = {"q": " ".join(args.q), "limit": str(args.limit)}
    if args.profile:
        q["profile"] = args.profile
    rows = _api(cfg, "GET", "/api/search?" + urllib.parse.urlencode(q))
    if args.json:
        _print_json(rows)
        return 0
    if not rows:
        print("no matches")
        return 0
    for r in rows:
        print(f"{(r.get('profile') or ''):9} {_ago(r.get('ts')):>4}  {_short(r.get('title') or r.get('session_id'), 50)}"
              f"  [{r.get('session_id')}]")
        print(f"     {_short(r.get('snippet'), 140)}")
    return 0


def _sender() -> dict:
    """{"sender": the Claude session running this command} for the hub's first line on a message;
    {} outside a session."""
    import os
    sid = (os.environ.get("CLAUDE_CODE_SESSION_ID") or "").strip()
    return {"sender": {"session_id": sid, "config_dir": os.environ.get("CLAUDE_CONFIG_DIR", "")}} if sid else {}


def cmd_send(args) -> int:
    cfg = _cfg()
    text = " ".join(args.text)
    res = _api(cfg, "POST", f"/api/sessions/{urllib.parse.quote(args.profile)}/{urllib.parse.quote(args.session_id)}/send",
               {"text": text, **_sender()}, timeout=120)
    print(f"sent via {res.get('via')}" + (f": {res.get('detail')}" if res.get("detail") else ""))
    return 0 if res.get("ok") else 1


def _board_identity(args) -> dict:
    """Who is claiming: the Claude session running this command (CLAUDE_CODE_SESSION_ID, as the MCP
    tools use), else `--as NAME`, else the label "cli" (you, at the PC)."""
    import os
    label = getattr(args, "as_", None)
    sid = None if label else (os.environ.get("CLAUDE_CODE_SESSION_ID") or "").strip()
    if sid:
        return {"session_id": sid, "config_dir": os.environ.get("CLAUDE_CONFIG_DIR", "")}
    slug = "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in (label or "cli").lower()).strip("-") or "cli"
    return {"session_id": "label:" + slug[:60], "profile": "cli"}


def _claim_text(c: dict) -> str:
    sid = str(c.get("holder_session") or "?")
    who = f"{c.get('holder_profile') or '?'} {sid[:40] if sid.startswith('label:') else sid[:8]}"
    if c.get("session_title"):
        who += f' "{_short(c["session_title"], 40)}"'
    task = f' task #{c["task_id"]} "{_short(c.get("task_title"), 40)}"' if c.get("task_id") else ""
    exp = str(c.get("expires_at") or "")[11:16]
    return f"#{c.get('id')} {c.get('display') or c.get('resource')}  held by {who}{task}, until {exp} UTC"


def cmd_board(args) -> int:
    cfg = _cfg()
    if args.json:
        _print_json(_api(cfg, "GET", "/api/board?" + urllib.parse.urlencode({"recent_hours": args.recent})))
        return 0
    text = _api(cfg, "GET", "/api/board?" + urllib.parse.urlencode({"recent_hours": args.recent, "format": "text"}))
    print(text.rstrip() if isinstance(text, str) else json.dumps(text, indent=2))
    return 0


def cmd_claim(args) -> int:
    cfg = _cfg()
    body = {**_board_identity(args), "resources": args.resources, "purpose": args.purpose or "claimed from the CLI",
            "ttl_minutes": args.ttl}
    status, ctype, raw = _request(cfg, "POST", "/api/claims", body)
    res = json.loads(raw or b"null") if "json" in ctype else {"error": raw.decode("utf-8", "replace")}
    if args.json:
        _print_json(res)
        return 0 if status == 200 else 1
    if status == 409:
        print("REFUSED, nothing claimed:")
        for c in res.get("conflicts") or []:
            print("  " + _claim_text(c))
        return 1
    if status >= 400:
        raise HubError(f"HTTP {status}: {res.get('error') if isinstance(res, dict) else res}")
    for c in res.get("claims") or []:
        print(("renewed " if c.get("renewed") else "claimed ") + _claim_text(c))
    return 0


def cmd_release(args) -> int:
    cfg = _cfg()
    body = {**_board_identity(args), "resources": args.resources or None, "claim_ids": args.id or None,
            "force": args.force}
    res = _api(cfg, "POST", "/api/claims/release", body)
    if args.json:
        _print_json(res)
        return 0
    for c in res.get("released") or []:
        print("released " + _claim_text(c))
    for c in res.get("not_yours") or []:
        print("NOT released (another session's; add --force to break it): " + _claim_text(c))
    if not res.get("released") and not res.get("not_yours"):
        print("nothing to release")
    return 0 if res.get("released") or not res.get("not_yours") else 1


# --------------------------------------------------------------------------- dispatcher

def _q(path: str, **params) -> str:
    params = {k: v for k, v in params.items() if v not in (None, "")}
    return path + ("?" + urllib.parse.urlencode(params) if params else "")


def _sess_path(profile: str, session_id: str, action: str) -> str:
    return (f"/api/sessions/{urllib.parse.quote(profile, safe='')}/{urllib.parse.quote(session_id, safe='')}"
            f"/{action}")


def _attach(res: dict) -> str:
    """The hub's attach hint for the session's account: its alias command when config.json has
    one, else a command that works as typed."""
    a = res.get("attach") if isinstance(res, dict) else None
    if isinstance(a, dict) and a.get("command"):
        return f"  attach: {a.get('alias_command') or a.get('full_command') or a['command']}"
    return ""


def _job_lines(j: dict) -> list[str]:
    title = j.get("title") or j.get("prompt") or ""
    when = j.get("finished_at") or j.get("started_at") or j.get("created_at")
    sid = str(j.get("session_id") or "")
    first = (f"#{str(j.get('id')):<5} {str(j.get('status') or '?'):9} {str(j.get('profile') or ''):8} "
             f"{_ago(when):>4}  {_short(title, 52):52}" + (f"  {sid[:8]}" if sid else ""))
    more = []
    if j.get("recurrence"):
        more.append(f"repeats {j['recurrence']}")
    if j.get("status") == "queued" and j.get("not_before"):
        more.append(f"not before {str(j['not_before'])[:16].replace('T', ' ')} UTC")
    if j.get("priority"):
        more.append(f"priority {j['priority']}")
    if j.get("waiting_reason") and j.get("status") in ("queued", "starting"):
        more.append(f"waiting: {_short(j['waiting_reason'], 80)}")
    if j.get("bg_id") and j.get("status") in ("running", "starting"):
        more.append(f"claude attach {j['bg_id']}")
    if j.get("error"):
        more.append(f"error: {_short(j['error'], 100)}")
    elif j.get("result"):
        more.append(f"result: {_short(j['result'], 100)}")
    out = [first]
    if more:
        out.append("       " + " | ".join(more))
    out.append(f"       {_short(_home(j.get('cwd')), 90)}")
    return out


def _created_by() -> str:
    import os
    sid = (os.environ.get("CLAUDE_CODE_SESSION_ID") or "").strip()
    return f"cli:{sid}" if sid else "cli"


def cmd_dispatch(args) -> int:
    import os
    cfg = _cfg()
    if args.file:
        with open(args.file, encoding="utf-8") as fh:
            prompt = fh.read()
    else:
        prompt = " ".join(args.prompt or [])
    if not prompt.strip():
        raise HubError("a prompt is required (words after the folder, or --file)")
    body = {"profile": args.profile, "cwd": os.path.abspath(args.cwd), "prompt": prompt, "title": args.title,
            "when": args.when, "recurrence": args.repeat, "priority": args.priority,
            "max_runtime_min": args.max_runtime, "retries": args.retries, "model": args.model,
            "created_by": _created_by()}
    if args.no_wait:
        body["wait_s"] = 0
    res = _api(cfg, "POST", "/api/dispatch", {k: v for k, v in body.items() if v is not None}, timeout=120)
    if args.json:
        _print_json(res)
        return 0
    job = res.get("job") or {}
    print(f"job #{job.get('id')}: {res.get('detail') or job.get('status')}")
    for line in _job_lines(job)[1:]:
        print(line)
    return 0 if job.get("status") != "failed" else 1


def cmd_jobs(args) -> int:
    cfg = _cfg()
    rows = _api(cfg, "GET", _q("/api/jobs", status=args.status, profile=args.profile, limit=args.limit))
    if args.json:
        _print_json(rows)
        return 0
    if not rows:
        print("no jobs" + (f" ({args.status})" if args.status else ""))
        return 0
    for j in rows:
        for line in _job_lines(j):
            print(line)
    return 0


def cmd_cancel(args) -> int:
    cfg = _cfg()
    jid = str(args.job_id).lstrip("#")
    res = _api(cfg, "POST", f"/api/jobs/{urllib.parse.quote(jid, safe='')}/cancel",
               {"stop_session": bool(args.stop_session)})
    if args.json:
        _print_json(res)
        return 0
    print(f"job #{jid} cancelled" + (f": {res.get('detail')}" if res.get("detail") else ""))
    return 0


def cmd_resume(args) -> int:
    cfg = _cfg()
    text = " ".join(args.message or []).strip()
    res = _api(cfg, "POST", _sess_path(args.profile, args.session_id, "resume"),
               {"prompt": text, **_sender()} if text else {}, timeout=120)
    if args.json:
        _print_json(res)
        return 0
    sid = res.get("session_id") or args.session_id
    print(f"resumed {args.profile} {sid} ({res.get('mode') or 'live'}): {res.get('detail') or ''}".rstrip())
    if _attach(res):
        print(_attach(res))
    return 0 if res.get("ok") else 1


def cmd_restart(args) -> int:
    cfg = _cfg()
    res = _api(cfg, "POST", _sess_path(args.profile, args.session_id, "restart-bypass"), {}, timeout=150)
    if args.json:
        _print_json(res)
        return 0
    print(f"restarted {args.profile} as {res.get('session_id') or args.session_id}: {res.get('detail') or ''}".rstrip())
    if _attach(res):
        print(_attach(res))
    return 0 if res.get("ok") else 1


def cmd_close(args) -> int:
    from hub import state_words
    refs = [a.partition("/")[::2] for a in args.sessions]
    if len(args.sessions) == 2 and "/" not in "".join(args.sessions):
        refs = [tuple(args.sessions)]               # `close work <id>`, like resume and send
    res = _api(_cfg(), "POST", "/api/sessions/close", {
        "sessions": [{"profile": p, "session_id": s} for p, s in refs], "confirm": bool(args.confirm), **_sender()},
        timeout=60 + 30 * len(refs))
    rows = res.get("results") or []
    if args.json:
        _print_json(res)
    else:
        for r in rows:
            print(state_words.close_line(r))
        if any(r.get("result") == "needs_confirm" for r in rows):
            print("(add --confirm to close those anyway)")
    return 0 if all(r.get("ok") for r in rows) else 1


def cmd_pauses(args) -> int:
    cfg = _cfg()
    if args.unpause:
        res = _api(cfg, "POST", "/api/pauses", {"profile": args.unpause, "action": "unpause"})
        rows = res.get("pauses") or []
        if not args.json:
            print(f"lifted the pause on {args.unpause}")
    else:
        rows = _api(cfg, "GET", "/api/pauses")
    if args.json:
        _print_json(rows)
        return 0
    if not rows:
        print("no account is paused")
    for p in rows:
        until = str(p.get("until_ts") or p.get("until") or "")[:16].replace("T", " ")
        print(f"{str(p.get('profile')):9} paused until {until} UTC  {_short(p.get('reason'), 80)}")
    return 0


def cmd_capacity(args) -> int:
    """RAM-based recommendation for more sessions (no server needed; never a cap)."""
    from hub import capacity
    rec = capacity.recommend(use_cache=False)
    if args.json:
        _print_json(rec)
    else:
        print(capacity.summary(rec))
    return 0


def cmd_ingest(args) -> int:
    cfg = _cfg()
    if is_running(cfg):
        print("hub is running and owns the DB (it ingests in the background); refusing to open the DB")
        return 1
    from hub import db, ingest
    try:
        conn = db.open_db(getattr(cfg, "db_path", None))
    except Exception as e:
        if "lock" in str(e).lower():
            print("the DB is locked by another process (is the hub running?); refusing to ingest")
            return 1
        raise
    try:
        stats = ingest.ingest_all(conn, cfg.profiles, max_seconds=args.max_seconds)
        _print_json(stats)
    finally:
        try:
            conn.execute("CHECKPOINT")
        except Exception:
            pass
        conn.close()
    return 0


# --------------------------------------------------------------------------- main

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m hub", description="Claude Hub: one place for all Claude Code sessions")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="command")

    s = sub.add_parser("serve", help="run the hub server (127.0.0.1 only)")
    s.add_argument("--port", type=int, help="default: port from config.json (8787)")
    s.add_argument("--db", help="DuckDB path (default: from config.json)")
    s.add_argument("--no-ingest", action="store_true", help="do not run the background ingest loop")
    s.add_argument("--no-roster", action="store_true", help="do not run the roster refresh loop")
    s.add_argument("--log-level", default="info", choices=["debug", "info", "warning", "error"])
    s.set_defaults(fn=cmd_serve)

    sub.add_parser("stop", help="gracefully stop a running hub").set_defaults(fn=cmd_stop)
    sub.add_parser("passcode", help="set the UI passcode").set_defaults(fn=cmd_passcode)

    s = sub.add_parser("status", help="server, ingest and hook status")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("sessions", help="sessions grouped by account")
    s.add_argument("--days", type=int, default=7)
    s.add_argument("--all", action="store_true", help="include ended sessions")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_sessions)

    s = sub.add_parser("alerts", help="alert feed")
    s.add_argument("--since", help="15m, 2h, 3d or ISO timestamp")
    s.add_argument("--unread", action="store_true")
    s.add_argument("--limit", type=int, default=50)
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_alerts)

    s = sub.add_parser("digest", help="plain-text summary of recent activity")
    s.add_argument("--since", default="1h")
    s.set_defaults(fn=cmd_digest)


    s = sub.add_parser("search", help="full-text search over all transcripts")
    s.add_argument("q", nargs="+")
    s.add_argument("--profile")
    s.add_argument("--limit", type=int, default=20)
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_search)

    s = sub.add_parser("send", help="send a message to a session")
    s.add_argument("profile")
    s.add_argument("session_id")
    s.add_argument("text", nargs="+")
    s.set_defaults(fn=cmd_send)

    s = sub.add_parser("board", help="coordination board: tasks and claims across accounts")
    s.add_argument("--recent", type=float, default=12, help="also show tasks finished in the last N hours")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_board)

    s = sub.add_parser("claim", help="claim folders / chrome / heavy-job on the board")
    s.add_argument("resources", nargs="+", help="absolute folder paths, chrome, heavy-job or name:value")
    s.add_argument("--purpose")
    s.add_argument("--ttl", type=float, default=30, help="lease in minutes (default 30)")
    s.add_argument("--as", dest="as_", metavar="NAME", help="hold it as NAME (default: this Claude session, else 'cli')")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_claim)

    s = sub.add_parser("release", help="release claims (default: all held by you)")
    s.add_argument("resources", nargs="*")
    s.add_argument("--id", type=int, action="append", help="a claim id (repeatable)")
    s.add_argument("--force", action="store_true", help="also release another session's claim (by --id)")
    s.add_argument("--as", dest="as_", metavar="NAME")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_release)

    s = sub.add_parser("dispatch", help="queue work for a live background session: now, later or repeating")
    s.add_argument("profile", help="an account id the hub may dispatch to (python -m hub status lists them)")
    s.add_argument("cwd", help="the folder to run in")
    s.add_argument("prompt", nargs="*", help="the prompt (or --file)")
    s.add_argument("--file", help="read the prompt from this file")
    s.add_argument("--title")
    s.add_argument("--when", help="now (default), an ISO time, tonight, 'in 2h' or HH:MM")
    s.add_argument("--repeat", help="'every 30m', 'every 2h', 'daily 06:00', 'weekdays 09:00' or a cron")
    s.add_argument("--priority", type=int, help="higher starts first (default 0)")
    s.add_argument("--max-runtime", type=int, metavar="MIN", help="stop the run after this many minutes")
    s.add_argument("--retries", type=int, help="retries on failure (default 0)")
    s.add_argument("--model", help="opus, sonnet, haiku or a full model name")
    s.add_argument("--no-wait", action="store_true", help="don't wait for a job for now to start")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_dispatch)

    s = sub.add_parser("jobs", help="dispatcher jobs, newest first")
    s.add_argument("--status", help="active, queued, starting, running, done, failed or cancelled (comma list ok)")
    s.add_argument("--profile")
    s.add_argument("--limit", type=int, default=30)
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_jobs)

    s = sub.add_parser("cancel", help="cancel a dispatcher job")
    s.add_argument("job_id")
    s.add_argument("--stop-session", action="store_true", help="also stop a running job's session")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_cancel)

    s = sub.add_parser("resume", help="resume an ended session as a live background session")
    s.add_argument("profile")
    s.add_argument("session_id")
    s.add_argument("message", nargs="*", help="optional first message")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_resume)

    s = sub.add_parser("restart", help="restart an idle live session under the hub's control "
                                       "(in the configured permission mode)")
    s.add_argument("profile")
    s.add_argument("session_id")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_restart)

    s = sub.add_parser("close", help="close sessions: end the process, show them as ended (they stay resumable)")
    s.add_argument("sessions", nargs="+", metavar="PROFILE/SESSION_ID", help="one or more (or: PROFILE SESSION_ID)")
    s.add_argument("--confirm", action="store_true", help="also close those that work, wait for an answer or hold claims")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_close)

    s = sub.add_parser("pauses", help="accounts paused by a usage limit (no new jobs start there)")
    s.add_argument("--unpause", metavar="PROFILE", help="lift the pause on this account")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_pauses)

    s = sub.add_parser("capacity", help="how many more sessions fit in RAM right now (a recommendation)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_capacity)

    s = sub.add_parser("ingest", help="one ingest pass without the server")
    s.add_argument("--once", action="store_true", help="run a single pass (the only mode; the server runs the loop)")
    s.add_argument("--max-seconds", type=float, default=None)
    s.set_defaults(fn=cmd_ingest)
    return p


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    args = build_parser().parse_args(argv)
    try:
        return int(args.fn(args) or 0)
    except HubDown:
        print("hub not running")
        return EXIT_DOWN
    except HubError as e:
        print(str(e), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
