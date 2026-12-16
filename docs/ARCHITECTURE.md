# Architecture

How Claude Hub is put together, for people who want to change it or to understand what it does
on their PC. Start with the [README](../README.md) if you only want to use it.

## The pieces

```
 Claude Code sessions (every profile)                 phone or laptop browser
   | hooks: SessionStart, SessionEnd, Notification,      | https://my-pc.<tailnet>.ts.net
   |        Stop, StopFailure, UserPromptSubmit          | (tailscale serve: your own devices only)
   v                                                     v
 hooks\forward.py --POST /api/hook--------------->  python -m hub serve  <--- python -m hub ... (CLI)
   (in the background, 2 s timeout,                 web server on 127.0.0.1:8787
    never fails the session)                         |- owns hub.duckdb (the only writer)
                                                     |- threads: hooks, roster, ingest,
 transcripts  <config dir>\projects\**\*.jsonl ----->|           dispatcher, Drive reports
 live files   <config dir>\sessions\*.json --------->|
 `claude agents --json` ---------------------------->|
                                                     ^
 any Claude Code session --> MCP server "claude-hub" (hub\mcp_server.py, one per session)
                             its tools call the HTTP API with the hub's token

 Claude Duet (cloud) --> Remote Control server on this PC --> a session with the same MCP tools
```

A **profile** is one Claude Code config folder, which is one Claude account. Most people have
one (`%USERPROFILE%\.claude`). People who use several accounts keep one folder per account and
choose between them with the `CLAUDE_CONFIG_DIR` environment variable. The hub reads its list of
profiles from `config.json` and assumes nothing about their names or number.

An **MCP server** is a small program that gives Claude extra tools (MCP is the Model Context
Protocol). The hub has one, named `claude-hub`.

## One server, one database

`python -m hub serve` is the whole hub: a web server (FastAPI) that listens on 127.0.0.1 only
(port 8787 unless you change it) and owns one DuckDB file, `hub.duckdb`, in the data folder.
DuckDB allows one writing process, so everything else (hooks, command line, MCP server, web app,
connector) talks to the server over HTTP and never opens the file.

- The database is limited to 1 GB of memory and 2 threads. Timestamps are stored in UTC.
- Each server thread has its own cursor, and every query is read to its end as it runs
  (`hub.db.Conn`). DuckDB keeps a result that was not read to the end, and the transaction it
  reads in, open; an idle connection holding one would stop DuckDB from checkpointing its
  write-ahead log (`hub.duckdb.wal`), which then grows without end while old row versions fill
  the memory limit and spill to the `tmp` folder. As a safety net the roster thread checkpoints
  a WAL past 64 MB itself and logs a warning when DuckDB refuses (see
  [Troubleshooting](TROUBLESHOOTING.md#the-database-file-keeps-growing-or-the-disk-is-busy)).
- If the server is down, hooks drop their events without an error, and the command line and the
  MCP tools say that the hub is not running.
- The data folder is `%USERPROFILE%\.claude-hub` (the `CLAUDE_HUB_DATA_DIR` environment variable
  overrides it). It is deliberately not under `AppData`; see
  [Troubleshooting](TROUBLESHOOTING.md#commands-run-inside-the-claude-desktop-app).
- "The standard data folder" below means `.claude-hub` in the home folder Windows gives your
  account. Only that folder is found without being named. Any other data folder, and every
  data folder of a trial run with another home folder, is named explicitly: `--data-dir` in
  the hook command, `CLAUDE_HUB_DATA_DIR` for the tools, `-HubDir` for the `ops\` scripts and
  the scheduled tasks.

Background threads in the server:

| Thread | What it does | How often |
|---|---|---|
| hooks | takes hook events off a queue, registers messaging endpoints, records events, makes alerts | as events arrive |
| roster | refreshes the list of running sessions, sweeps the coordination board, re-reads `config.json`, checks free memory and the size of the database's WAL | every 15 s |
| ingest | reads new transcript lines into the database, then updates the search index | a full pass every 60 s, plus a short pass a few seconds after a hook event |
| dispatcher | runs the job queue | every 30 s, and at once when a job is queued |
| Drive reports | writes the report files (when turned on) | checks every 10 s |

## How the hub learns what sessions do

### Hooks

Setup adds one hook command to each profile's `settings.json`, for six events: SessionStart,
SessionEnd, Notification, Stop, StopFailure and UserPromptSubmit. The command runs
`hooks\forward.py` with the checkout's `.venv\Scripts\pythonw.exe` (no console window), in the
background (`async`, 3 second hook timeout), so a session never waits for the hub. The script
uses only the standard library, has a 2 second network timeout, prints nothing and always exits
0. Setup marks its hook commands with `--hub-hook`, which is how it finds and removes exactly its
own entries later, and adds `--data-dir <folder>` when the data folder is not the standard one.

It posts the event, unchanged, to `POST /api/hook` with these headers:

| Header | Value |
|---|---|
| `X-Hub-Secret` | `hook_secret` from `config.json` |
| `X-Hub-Profile` | the session's `CLAUDE_CONFIG_DIR` (empty for the standard `.claude` folder) |
| `X-Msg-Socket`, `X-Msg-Token` | the session's messaging pipe and its token, when Claude Code provides them |

The server accepts hook posts only from 127.0.0.1, only with the right secret, and never through
a proxy. It maps the config folder to a profile id, queues the event and answers at once.

Why a command hook and not an `http` hook: Claude Code does not run `http` hooks on
SessionStart, and in testing on Claude Code 2.1.341 an `http` hook could not pass the messaging
token. The token is what lets the hub message a session later, so a command hook is needed.

### Transcript ingest

Claude Code writes every session to a `.jsonl` file under `<config dir>\projects\`. The ingest
thread reads those files for every profile, subagents included:

- It is incremental. For each file the database remembers the byte offset of the last complete
  line, so unchanged files cost one `stat` call and a stopped ingest loses nothing.
- It keeps typed prompts, replies, tool calls (a one-line summary), tool results (cut to about
  4 KB), system lines and token usage. Attachments and other bulky records are skipped without
  being parsed.
- Re-reading a file adds nothing: rows are keyed by a hash of the profile and the line's id.
- The first run over a large history takes a while. `python -m hub status` shows the progress.

The hub never opens `.credentials.json` or `*.key` files.

### Roster and the single session state

The roster is the list of sessions that are running now or were active recently. Every 15
seconds the roster thread merges, for each profile:

- `claude agents --json --all` (interactive and background sessions),
- the files in `<config dir>\sessions\` (process id, folder, status),
- whether each process is still alive.

`GET /api/sessions` joins that with the ingested transcripts, the latest hook events, open
alerts and the registered messaging endpoints, and gives every session **one state**. Every
surface (web app, tools, digest, Drive reports) uses the same four words:

| State | Meaning |
|---|---|
| working | its process is running a turn |
| needs you (reason) | it waits on you: a permission prompt, a question, a failed turn, a blocked background job |
| idle | its process is running and nothing is asked |
| ended | its process is gone; the conversation can be resumed |

Only "ended" means the process is gone. A reply that finished is a turn that ended, not a session
that ended. A few details sharpen the four words:

- A process waiting on a tool approval (its session file's `waitingFor`, or a background job card
  that asks "approve ...") is "needs you (permission prompt)".
- When a background job's card says what it needs, that text is the session's `ask` and is shown
  in full on its "needs you" row (and in the digest and the Drive reports) instead of its last
  message.
- A parked job (a background session with no process whose card still waits on you) stops
  counting as "needs you" once the conversation was opened under another account after the
  card, or its transcript has a newer prompt. A housekeeping line written when the worker is
  retired is not a prompt.
- An idle session that holds active board tasks or leases says so (`ui_note`, "holds task #3").
- A session closed through the hub shows as ended with `closed_at` set (see
  [Closing a session](#closing-a-session-hubclosingpy)).

Each session also says how the hub can reach it:

| `send_via` | Meaning |
|---|---|
| `pipe` | running, and a hook has registered its messaging pipe: messages arrive at once |
| `resume` | not running: a message resumes it |
| `none` | running, but no pipe is registered yet: view only (see [Troubleshooting](TROUBLESHOOTING.md#a-session-shows-as-view-only)) |

## Alerts and the digest

Hook events become alerts (`hub\alerts.py`):

| Event | Alert |
|---|---|
| Notification: permission prompt, idle prompt, question, agent needs input | needs you (one open alert per session and kind) |
| StopFailure | needs you: the turn failed |
| SessionEnd with an error | needs you |
| Stop after a turn of 5 minutes or more | for information: a long turn ended |

Needs-you alerts close by themselves when the session moves on (a new prompt, or the session
ends). Marking an alert as read ("ack") only records that you have seen it. The dispatcher adds
its own alerts (a failed job, an account paused by a usage limit), and so does the capacity check
when free memory becomes critical. Anything else can add one with `POST /api/alerts`.

The **digest** (`GET /api/digest?since=1h`) is a plain-text summary built from the same data:
what each session worked on and its state now, turns that ended or failed, what is waiting on
you, the dispatcher's jobs, the coordination board and token totals.

## Search

`hub\search.py` uses DuckDB's full-text search (BM25 ranking) over every message. The index has
two parts so that it stays cheap: a large base index that is rebuilt rarely, and a small index of
recent rows that is rebuilt at most every 10 minutes. Rows newer than both are matched with a
plain scan, so search always covers the last few minutes too. DuckDB downloads its full-text
search extension once (about 47 MB) into `duckdb-extensions` in the data folder; while it is
missing, search scans the messages instead.

## Messaging a session

`hub\messaging.py` sends text to a session in one of two ways:

- **Running session with a registered pipe.** Claude Code gives every session a named pipe and a
  token. The hub connects, writes one line that carries the token and one line that carries the
  message, and closes. The session receives the text as a message from another of your sessions,
  not as typed input, and acts on it under its own permission mode.
- **Session that is not running.** The hub brings it back the way **Resume** does (see
  [Dispatcher](#dispatcher)), with the message as its first prompt: a live background session in
  the hub's permission mode (`auto`, or `bypassPermissions` with the guard). Claude Code sometimes
  continues it as a copy with a new id; the answer (`session_id`) says which. In a folder the
  account has not trusted it falls back to a one-off headless run, like any dispatch. A profile
  with `dispatch: false` is not resumed.

Pipe tokens are stored in the database and are never returned by the API or written to a log.

**Who sent it.** Claude Code labels every message that arrives through a pipe as coming from
another session, whoever sent it. So the hub writes the first line of every message it delivers
to an existing session (a send, or a resume with a message), in `hub\stamp.py`:

| First line | When |
|---|---|
| `[Claude Hub] From the user, typed in the hub's own interface.` | the web app (its login cookie) |
| `[Claude Hub] From another session, not typed in the hub's interface: <profile> <id8> ("<title>").` | a caller with the API token that names itself (`sender`: `{session_id, config_dir}` or `{session_id, profile}`); the MCP tools and the command line do this |
| `[Claude Hub] From an unknown session, not typed in the hub's interface.` | the API token without a `sender` it can check |
| `[Claude Hub] Automatic message from the hub's job queue.` | the queue's "the usage limit has reset, continue" message |

No sender can choose that line. A line in the sender's own text that imitates it (any case,
spacing, brackets, invisible characters or look-alike letters) is prefixed with
`(sender's text, not a hub stamp)`. The first prompt of a session or job the hub starts gets no
stamp; an imitation in it is marked the same way.

A session in bypass mode can hold such a message for your approval instead of acting on it. See
[SECURITY.md](SECURITY.md#the-two-presets) for the setting that changes this.

## Dispatcher

### Starting sessions (`hub\dispatch.py`)

The hub starts a session with Claude Code's own background mode:

```
claude --bg --permission-mode <mode> [--settings <guard file>] [--chrome] [-n <title>] [--model <model>] "<prompt>"
```

- It runs in the folder you name, under the profile you name, with an environment cleaned of the
  variables a parent Claude session would pass down.
- `<mode>` is `permission_mode` from `config.json`: `auto` or `bypassPermissions`. Bypass mode
  always comes with the guard's settings file. While that file is missing, the hub starts the
  session in `auto` instead, and the result of the start says so. (The Remote Control servers
  fall back to `auto` in the same case, and make more checks of the guard.)
- `--bg` hands the session to Claude Code's background service and returns in about a second.
  The session is a normal one: it shows in `claude agents`, fires hooks, and
  `claude attach <id>` opens it in a terminal.
- A prompt too long for a command line is written to `<data dir>\dispatch\prompts\` and the
  session is told to read that file.
- **Folder trust.** `claude --bg` refuses a folder the account has not trusted, and a git
  repository needs its own trust even when its parent folder is trusted. In that case the hub
  falls back to a one-off headless run (`claude -p`), which does the prompt and exits. The hub
  never accepts a trust prompt for you.
- A profile with `dispatch: false` is refused, and so is a profile whose command-line login has
  expired.

**Resume** brings an ended session back with `claude --bg --resume <id>`. Claude Code sometimes
continues the conversation as a copy with a new id; the answer says which id to use.

**Restart** is for a running session that the hub cannot message, or that does not run in the
hub's permission mode. It stops the session while it is idle and resumes it as above. It is
refused while the session is busy or shows a prompt, in a folder the account has not trusted,
and for sessions that another program hosts (a Remote Control server, the desktop app, a program
built on the Agent SDK).

### Closing a session (`hub\closing.py`)

**Close** ends a session you are done with: the app's Close button (one session, or several with
Select), `POST /api/sessions/close`, `hub_close_session` and `python -m hub close`. Nothing is
deleted: the transcript and the background job's files stay, and Resume brings it back.

- **What is ended.** A background session: `claude stop <id8>`. A terminal session: exactly its
  `claude.exe` (pid and start time checked against its session file right before), not its
  terminal window, which stays open at the shell prompt. A parked background job has no process:
  only the marker below. Sessions whose process another program owns (the desktop app, a Remote
  Control server, an SDK program, another `claude.exe`) are refused.
- **Confirmation.** Without `confirm`, a session that is working, has just been sent a message,
  has background tasks pending, waits for an answer (its ask is shown), holds board claims or
  tasks, or runs a job is not closed: the answer lists why. `check` only reports what closing
  would do. With `seen` (the fingerprint `check` returned), a confirmation covers only what was
  shown: anything new asks again. A session can never close itself.
- **Afterwards.** Its open needs-you alerts are resolved, its board claims released, its open
  tasks cancelled and its running job cancelled (a repeating job stops repeating). A marker in
  the database (`closed_sessions`) shows it as ended, with the tag "closed", until something
  newer happens in it: a new prompt, a newer job card or a process started later brings it back
  with its real state.

### Job queue (`hub\jobs.py`)

A job is one run of a prompt in its own session:

```
queued -> starting -> running -> done | failed | cancelled
```

One pass of the queue runner:

1. Lifts pauses that have run out.
2. Looks at the starting and running jobs: finished, failed, timed out, to be retried.
3. Starts the jobs that are ready, by priority and then age, as long as there is free memory
   for one more session, the account is not paused, and the job's folder can be claimed on the
   coordination board. A job that cannot start says why (`waiting_reason`).

Details:

- **When.** `when` accepts `now`, an ISO time, `tonight`, `tomorrow 09:00`, `in 2h`, or `HH:MM`
  (the next one). Times without a zone are PC local time.
- **Repeating.** `recurrence` accepts `every 30m`, `every 2h`, `hourly`, `daily 06:00`,
  `weekdays 09:00`, `weekends 10:00`, or a 5-field cron expression. Each run is its own job;
  cancelling one run ends the series.
- **Done.** The first finished turn after the job's prompt makes it done, and the last reply is
  its result. The session stays open for follow-up messages.
- **Failure.** A failed turn, a session that ended early or a run longer than `max_runtime_min`
  fails the attempt. It is retried with a growing delay while retries remain, then the job fails
  and raises a needs-you alert.

### Usage limits and pauses

When any session of an account reports a usage limit, the dispatcher pauses new starts on that
account until the reset time and raises an alert. A running job that hits the limit waits
instead of failing; after the reset the hub sends it a "continue" message if Claude Code has not
continued by itself. `dispatch_daily_token_budget` in `config.json` can also pause an account for
the rest of the day once it has used a number of tokens you set (off by default).

## Coordination board

Several sessions can work on one PC at the same time without knowing about each other: your own
terminals, dispatched jobs, and Duet's sessions (one Duet per account, and they cannot talk to
each other). The board (`hub\board.py`) is how they stay out of each other's way.

- **Tasks** say who is doing what: `queued`, `active`, `blocked`, `done`, `failed`, `cancelled`.
- **Claims** are leases on something shared, with one holder at a time:
  - an absolute folder (the claim covers everything under it, so a parent and a child clash and
    siblings do not),
  - `chrome` (Claude in Chrome, your real browser),
  - `heavy-job` (one memory-hungry job at a time),
  - or any `name:value` you choose, such as `port:8081`.
- A lease lasts 30 minutes by default (8 hours at most) and can be renewed. An expired lease is
  free.
- Starting a task claims its whole scope or nothing. If something is held, the task is queued,
  holds nothing, and the answer names the holder.
- Claims are released by their holder, when their task finishes, when the holder's session ends,
  and when the roster sees that the holder's process is gone.
- The board is cooperative: sessions follow it because the tools and the briefing tell them to.
  The one hard check is in the Duet guard, which refuses a write into a folder that another
  session has claimed (see [DUET.md](DUET.md#the-guard)).

To know who is asking, the MCP server reads the session id that Claude Code puts in its
environment and the session's file under `<config dir>\sessions\`. If neither is available, the
tools take a `session_label`.

## Capacity

`hub\capacity.py` answers "how many more sessions fit right now" from live numbers: free memory,
minus a reserve of 3 GB or 10 % of the total (whichever is larger), divided by what the running
sessions actually use (the 75th percentile). The answer is `ok`, `tight` (fewer than 3 more) or
`critical` (below the reserve). It is advice, not a cap: nothing stops you from starting more.
The job queue waits when there is no room, and the hub raises an alert when the level turns
critical. `python -m hub capacity` works even when the server is down.

## Drive reports

Off by default. When `drive_reports_enabled` is true and `drive_reports_dir` points into a
folder that Google Drive for desktop syncs, the server writes four plain files there
(`hub\drive_reports.py`). No Claude session runs for this, so it costs no usage on the PC.

| File | Written |
|---|---|
| `NEEDS YOU.md` | everything waiting on you, newest first; within about a minute of a change and at least every 15 minutes |
| `Hourly digest.md` | at the top of every hour: a short summary, then the digest of the last hour |
| `Daily digest.md` | once a day at `daily_report_time` (PC local time): top things, then the digest of the last 24 hours |
| `About these files.md` | what the files are, for whoever reads them |

- Every file starts with `Updated: <local time> (PC: <name>)`.
- Reports quote session titles and short snippets, never long transcript text. Known secrets and
  anything shaped like a key or token are removed, and each file is capped at about 30 KB.
- Writes are atomic (a temporary file, then a replace).
- If the folder is missing (the drive is not mounted yet after a restart), the writer retries
  every few minutes.
- The schedule state is in `<data dir>\drive-reports.json`, so a restart does not repeat a
  digest, and a PC that slept through the daily time writes the daily report on waking.

[DUET.md](DUET.md#check-ins-through-google-drive) explains how Duet reads them.

## MCP server

`hub\mcp_server.py` is a small program that Claude Code starts for each session and talks to
over stdio. Setup registers it for every profile at user scope under the name `claude-hub`
(`claude mcp add -s user claude-hub ...` under each profile's config folder), as
`<checkout>\.venv\Scripts\python.exe -m hub.mcp_server` with `PYTHONPATH` set to the checkout
and `CLAUDE_HUB_DATA_DIR` set when the data folder is not the standard one.

- Each tool is a thin wrapper over one HTTP call to the local server, using `api_token` from
  `config.json`, which it re-reads on every call.
- When it starts, it reads the profiles and the permission mode from `config.json` and writes
  them into the tool descriptions, so that Claude knows your account names. After you change
  profiles or the preset, reconnect it in open sessions with `/mcp`.

The tools are listed [below](#mcp-tools).

## Connector (optional)

`hub\connector\` is a second, separate server (127.0.0.1:8790) that offers the same kind of
tools to claude.ai as a custom connector. It is off unless you start and publish it. It talks to
the hub only over the hub's HTTP API and keeps its own state in `connector.db`. See
[CONNECTOR.md](CONNECTOR.md).

## Web app

`hub\static\` is a small web app with no build step and no outside resources. It has five tabs:
Sessions, Dispatch, Search, Alerts and Stats. It signs in with the passcode, then uses a cookie.
Live updates arrive over server-sent events (`GET /api/events`). On a phone it can be added to
the home screen and then opens like an app.

## Supervisors and scheduled tasks

Small PowerShell scripts in `ops\` keep things running. Each one restarts its program when it
exits, with a growing delay, and runs hidden at below-normal priority. Only one copy runs per
data folder, and each script stops only the processes of its own data folder.

| Script | Scheduled task | Runs |
|---|---|---|
| `ops\start-hub.ps1` | `ClaudeHub`, 30 s after sign-in | the hub server |
| `ops\start-rc.ps1` | `ClaudeHubRC`, 90 s after sign-in | one Remote Control server per profile with `remote_control: true` (the task exists only while a profile has it) |
| `ops\start-connector.ps1` | `ClaudeHubConnector`, 45 s after sign-in | the connector (only if you register it with `-Register`) |

The tasks start when you sign in to Windows and run as you, not elevated, through
`conhost.exe --headless` so that no window shows. Their names come from `task_name`,
`rc_task_name` and `connector_task_name` in `config.json`. `python -m hub.setup tasks install`
registers the first two (through `ops\register-tasks.ps1`) and leaves alone a task of the same
name that starts another checkout or another data folder, unless you add `--force`.

Every script reads the profiles and folders from `config.json` (through `ops\hub-common.ps1`) and
takes `-HubDir <data folder>` for a data folder other than the standard one. The others:

| Script | What it does |
|---|---|
| `ops\stop-hub.ps1 [-IncludeRC] [-DryRun]` | stops this data folder's hub (a clean shutdown with its token); `-IncludeRC` also stops the Remote Control servers |
| `ops\start-rc.ps1 -Stop`, `-Status`, `-ShowArgs` | stop the servers and their sessions; show their state; print each server's mode and command line |
| `ops\register-tasks.ps1 [-HubOnly] [-RCOnly] [-Unregister] [-DryRun]` | the scheduled tasks (setup runs it) |
| `ops\tailscale-serve.ps1 [-Off] [-Status] [-Force] [-DryRun]` | the web app for your own devices with `tailscale serve`; never Funnel |
| `ops\connector-funnel.ps1 [-On] [-Off] [-Status] [-Force] [-DryRun]` | the connector on the internet with Tailscale Funnel ([CONNECTOR.md](CONNECTOR.md)) |
| `ops\start-connector.ps1 -Stop`, `-Register`, `-Unregister` | stop the connector; add or remove its scheduled task |
| `ops\duet-guard\install.ps1` | installs or removes the guard (elevated; see [its README](../ops/duet-guard/README.md)) |
| `ops\setup-common.ps1` | helpers that `setup.ps1` and `uninstall.ps1` share: finding a usable Python, running a step and showing what it prints, asking a question when someone can answer; it changes nothing by itself and takes no `-HubDir` |
| `ops\roster-check.py` | compares the roster with what Claude Code reports (a diagnostic) |
| `ops\install_hooks.py` | a shortcut for `python -m hub.setup hooks install` / `uninstall` |

## config.json

`<data dir>\config.json` is created by setup (or by the hub's first start, with random tokens
and no profiles). To change it, run `python -m hub.setup init` with new options, or edit it in a
text editor; never write it with PowerShell's `>` (see
[Troubleshooting](TROUBLESHOOTING.md#windows-powershell-51-pitfalls)).

When changes apply:

- **About every 15 seconds**, in the roster thread, and at once on every sign-in attempt in the
  web app: `profiles` (ids, `dispatch`, `alias`, `chrome`, `account`), `permission_mode`,
  `passcode_hash`, `api_token`, `hook_secret`, the Drive report keys, `daily_report_time`,
  `pc_name`, `dispatch_daily_token_budget`, and `dispatch_enabled: false` (queued jobs then wait,
  and say so). A server started with `serve --no-roster` re-reads the file only on a sign-in.
- **After a restart of the hub:** `port`, `db_path`, and `dispatch_enabled` turned back on (the
  queue thread starts only with the server; until then a job for "now" still runs once, but
  scheduled and repeating jobs wait).
- **After a restart of the program that reads them:** the MCP server reads the profiles and the
  permission mode once, for its tool descriptions (reconnect with `/mcp`); `ops\start-rc.ps1`
  reads `remote_control`, `rc_dir`, `chrome` and the mode when it starts the servers. The
  `api_token` is read on every call.

There is no command that replaces `api_token` and `hook_secret`. `python -m hub passcode` sets a
new passcode.

| Key | Default | Meaning |
|---|---|---|
| `profiles` | one profile, `default` | the list of profiles, see below |
| `port` | `8787` | the port the server listens on (127.0.0.1 only) |
| `api_token` | random | bearer token for the command line, the MCP server and the connector |
| `hook_secret` | random | what the hook forwarder must present |
| `passcode_hash` | none | scrypt hash of the web app's passcode (`python -m hub passcode`) |
| `permission_mode` | `auto` | mode of dispatched sessions and Remote Control servers: `auto` or `bypassPermissions` |
| `guard_settings` | `%ProgramFiles%\ClaudeCode\duet\duet-settings.json` | the guard's settings file, used with `bypassPermissions`; the guard's folder is its parent |
| `pc_name` | the computer name | shown in reports and in the Duet briefing |
| `dispatch_enabled` | `true` | the job queue runner on or off |
| `dispatch_daily_token_budget` | `{}` | optional daily token budget per profile id |
| `drive_reports_enabled` | `false` | write the Drive reports |
| `drive_reports_dir` | none | the folder to write them into |
| `daily_report_time` | `07:30` | PC local time of the daily report |
| `desktop_sessions_dirs` | the Claude desktop app's folders | where the desktop app keeps session titles (read only) |
| `db_path` | `<data dir>\hub.duckdb` | another place for the database |

Keys that only setup and the `ops\` scripts read:

| Key | Default | Meaning |
|---|---|---|
| `preset` | `careful` | the preset chosen at setup (`careful` or `full`), kept for reference; `status` and `doctor` go by `permission_mode` |
| `task_name`, `rc_task_name`, `connector_task_name` | `ClaudeHub`, `ClaudeHubRC`, `ClaudeHubConnector` | names of the scheduled tasks |
| `rc_capacity` | `32` | how many sessions one Remote Control server may run at once (1 to 32) |

Keys of one entry in `profiles`:

| Key | Default | Meaning |
|---|---|---|
| `id` | required | short name: lower-case letters, digits, `-` and `_`, at most 24 characters |
| `config_dir` | required | the Claude Code config folder |
| `account` | `""` | a label, usually the e-mail address |
| `env_unset` | `false` | true for the standard `.claude` folder: run `claude` with `CLAUDE_CONFIG_DIR` unset |
| `dispatch` | `true` | the hub may start and resume sessions under this profile |
| `chrome` | `false` | start its dispatched and Remote Control sessions with `--chrome` |
| `remote_control` | `false` | `ops\start-rc.ps1` runs a Remote Control server for it |
| `rc_dir` | `%USERPROFILE%\claude-hub-rc\<id>` | that server's folder |
| `alias` | `""` | the command you type for this account, used only in hints |

Unknown keys are ignored and missing keys take the defaults. Paths may use `%VAR%` and `~`. A
file without `profiles` means one profile: `default`, the standard `.claude` folder.

## Environment variables

| Variable | Used by | Meaning |
|---|---|---|
| `CLAUDE_HUB_DATA_DIR` | everything except the guard | another data folder |
| `CLAUDE_HUB_CONFIG` | MCP server, hook forwarder | another `config.json` |
| `CLAUDE_HUB_URL`, `CLAUDE_HUB_TOKEN` | MCP server | another server address or token (tests) |
| `CLAUDE_HUB_PORT` | hook forwarder | another port (tests) |
| `CLAUDE_HUB_CLAUDE_EXE` | server, setup, `ops\` scripts | the `claude` program to run |
| `CLAUDE_HUB_GUARD_SETTINGS` | server, setup, `ops\` scripts | another guard settings file, instead of `guard_settings` (tests) |
| `CLAUDE_HUB_CONNECTOR_CONFIG` | connector, `ops\` scripts | another `connector.json` |
| `CLAUDE_HUB_HOOK_DEBUG=1` | hook forwarder | append error types (never values) to `logs\forward.log` |
| `CLAUDE_HUB_LIVE=1`, `CLAUDE_HUB_E2E=1` | tests | opt in to live and end-to-end tests (see [Tests](#tests)) |

The guard never reads `CLAUDE_HUB_DATA_DIR`: the folders it protects are written into its own
`guard-paths.json` when it is installed.

## HTTP API

Everything under `/api/` needs one of:

- `Authorization: Bearer <api_token>` (command line, MCP server, connector), or
- the cookie set by `POST /api/login` (web app). Cookie requests that change something must also
  send the header `X-Hub-UI: 1`.

Exceptions: `/api/health`, `/api/login` and `/api/logout` are public, and `/api/hook` takes the
hook secret instead and only from this PC. Responses never contain tokens: secret-looking keys
are dropped and known secret values are replaced.

| Route | What it does |
|---|---|
| `GET /api/health` | is the hub up, is a passcode set, is this caller signed in |
| `POST /api/login` `{passcode}` | sign in to the web app (5 wrong tries lock a client for up to 10 minutes) |
| `POST /api/logout` | sign out |
| `POST /api/hook` | hook intake (see [Hooks](#hooks)) |
| `GET /api/profiles` | the profiles and whether each is signed in |
| `GET /api/sessions?days=7` | the roster |
| `GET /api/sessions/{profile}/{id}/transcript?limit=&before=` | the messages of one session |
| `GET /api/sessions/{profile}/{id}/control` | what the hub can do with this session, and its permission mode |
| `POST /api/sessions/{profile}/{id}/send` `{text, sender?}` | message a session (stamped with who sent it; an ended one is resumed with it) |
| `POST /api/sessions/{profile}/{id}/resume` `{prompt?, sender?}` | bring an ended session back |
| `POST /api/sessions/{profile}/{id}/restart-bypass` | restart an idle running session so the hub can message it |
| `POST /api/sessions/close` `{sessions: [{profile, session_id, seen?}], confirm?, check?, sender?}` | close up to 100 sessions, each reported on its own (see [Closing a session](#closing-a-session-hubclosingpy)) |
| `POST /api/sessions/{profile}/{id}/close` `{confirm?, check?, seen?, sender?}` | close one session; 409 when it needs `confirm` or is refused |
| `POST /api/sessions/new` `{profile, cwd, prompt, title?, model?}` | start a session now |
| `GET /api/dispatch` | what the Dispatch screen needs: accounts, pauses, capacity |
| `POST /api/dispatch` `{profile, cwd, prompt, title?, when?, recurrence?, priority?, max_runtime_min?, retries?, model?}` | queue a job |
| `GET /api/jobs?status=&profile=&limit=`, `GET /api/jobs/{id}` | the jobs |
| `POST /api/jobs/{id}/cancel` `{stop_session?}` | cancel a job |
| `GET /api/pauses`, `POST /api/pauses` `{profile, action}` | paused accounts; `unpause` or `pause` one |
| `GET /api/cwds?profile=` | folders used recently (for the Dispatch screen) |
| `GET /api/search?q=&profile=&limit=` | full-text search |
| `GET /api/alerts?since=&unread=1` | the alerts |
| `POST /api/alerts` `{title, detail?, kind?, profile?, needs_user?}` | add an alert |
| `POST /api/alerts/{id}/ack`, `POST /api/alerts/ack-all` | mark as read |
| `GET /api/digest?since=1h` | the digest (plain text) |
| `GET /api/stats` | counts, ingest progress, tokens per profile per day, the WAL's size and checkpoints (`db`) |
| `GET /api/capacity` | the memory recommendation |
| `GET /api/board?recent_hours=12&format=text` | the coordination board |
| `GET /api/tasks`, `POST /api/tasks`, `POST /api/tasks/{id}` | board tasks: list, start, update |
| `GET /api/claims`, `POST /api/claims` | active claims; claim resources (409 and the holder when refused) |
| `POST /api/claims/renew`, `POST /api/claims/release` | renew or release claims |
| `GET /api/claims/check?path=&session_id=` | would a write here touch another session's claim (asked by the guard) |
| `GET /api/events` | live updates for the web app (server-sent events) |
| `POST /api/admin/shutdown` | stop the server; bearer token and this PC only |
| `POST /api/admin/board/delete` | delete board rows; bearer token and this PC only |

## MCP tools

Server name: `claude-hub`. In a session the tools appear as `mcp__claude-hub__<name>`.

| Tool | What it does |
|---|---|
| `hub_digest(since)` | the digest; the place to start for "what happened" and "what needs me" |
| `hub_alerts(since, unread_only, limit)` | things waiting on you, with ids |
| `hub_sessions(days, profile, live_only, needs_attention_only, limit)` | the roster |
| `hub_search(query, profile, limit)` | find where something was discussed |
| `hub_transcript(profile, session_id, limit, before)` | read one session |
| `hub_capacity()` | how many more sessions fit in memory |
| `hub_send(profile, session_id, text)` | message a session |
| `hub_start_session(profile, cwd, prompt, title, model)` | start a session now |
| `hub_dispatch(profile, cwd, prompt, title, when, recurrence, priority, max_runtime_min, retries, model)` | queue a job: now, later or repeating |
| `hub_jobs(status, profile, limit)` | the queue and its results |
| `hub_job_cancel(job_id, stop_session)` | cancel a job |
| `hub_resume(profile, session_id, prompt)` | bring an ended session back |
| `hub_restart_bypass(profile, session_id)` | restart an idle running session so the hub can message it |
| `hub_close_session(profile, session_id, sessions, confirm)` | close sessions the user is done with (they stay resumable) |
| `hub_pauses(unpause)` | accounts paused by a usage limit; lift a pause |
| `hub_ack_alerts(alert_ids, ack_all)` | mark alerts as read |
| `hub_board(recent_hours)` | the coordination board |
| `hub_task_start(title, scope, detail, ttl_minutes)` | start a board task and claim its scope |
| `hub_task_update(task_id, status, detail, result, ttl_minutes, force)` | update a task; also renews its claims |
| `hub_task_done(task_id, result, status, force)` | finish a task and release its claims |
| `hub_claim(resources, purpose, task_id, ttl_minutes)` | claim shared resources |
| `hub_renew(resources, ttl_minutes)` | renew this session's claims |
| `hub_release(resources, claim_ids, force)` | release claims |

The board tools also take `session_label`, for the rare case where the server cannot tell which
session is calling.

## Command line

Run from the repository folder: `.venv\Scripts\python.exe -m hub <command>`.

| Command | What it does |
|---|---|
| `serve [--port N] [--db PATH] [--no-ingest] [--no-roster] [--log-level L]` | run the server in the foreground (normally the scheduled task runs it) |
| `stop` | ask the running server to stop (the supervisor starts it again) |
| `passcode` | set the web app's passcode |
| `status [--json]` | server, ingest and hook status, the profiles and the permission mode |
| `sessions [--days 7] [--all] [--json]` | sessions by account |
| `alerts [--since 2h] [--unread] [--limit N] [--json]` | the alerts |
| `digest [--since 1h]` | the digest |
| `search <words> [--profile P] [--limit N] [--json]` | full-text search |
| `send <profile> <session_id> <text>` | message a session |
| `dispatch <profile> <cwd> <prompt> [--file F] [--title T] [--when W] [--repeat R] [--priority N] [--max-runtime MIN] [--retries N] [--model M] [--no-wait]` | queue a job |
| `jobs [--status S] [--profile P] [--limit N] [--json]` | the jobs |
| `cancel <job_id> [--stop-session]` | cancel a job |
| `resume <profile> <session_id> [message]` | bring an ended session back |
| `restart <profile> <session_id>` | restart an idle running session so the hub can message it |
| `close <profile>/<session_id>... [--confirm] [--json]` (or `close <profile> <session_id>`) | close sessions: end the process, show them as ended (they stay resumable); `--confirm` also closes those that work, wait for an answer or hold claims |
| `pauses [--unpause PROFILE]` | paused accounts |
| `board [--recent 12] [--json]` | the coordination board |
| `claim <resource>... [--purpose P] [--ttl 30] [--as NAME]` | claim resources by hand |
| `release [<resource>...] [--id N] [--force] [--as NAME]` | release claims |
| `capacity [--json]` | the memory recommendation |
| `ingest --once [--max-seconds N]` | one ingest pass without the server |

The connector has its own commands (`python -m hub.connector ...`), listed in
[CONNECTOR.md](CONNECTOR.md).

### Setup commands

`setup.ps1` and `uninstall.ps1` run these in the right order
([below](#what-setupps1-and-uninstallps1-do)). You can also run one by hand:
`.venv\Scripts\python.exe -m hub.setup <command>`. The module needs only the standard library,
so it also runs before `.venv` exists. It never asks a question: every command that changes
something takes `--dry-run` and then only prints what it would do, and it never answers one of
Claude Code's own prompts (folder trust, "Enable Remote Control?", the warning about running
without permission prompts); `next-steps` prints the commands for those.

Every command also takes `--home FOLDER` (instead of `%USERPROFILE%`) and `--data-dir FOLDER`
(instead of `<home>\.claude-hub` or `CLAUDE_HUB_DATA_DIR`), for a trial run that leaves the real
ones alone. Exit codes: 0 done, 1 something failed (`doctor`: something is missing), 2 setup
cannot go on (a wrong option, no Claude config folder, a `config.json` that is not valid JSON).

| Command | What it does |
|---|---|
| `detect [--json] [--no-auth] [--add ID=FOLDER]` | list the Claude config folders on this PC and who is signed in (`<home>\.claude` is profile `default`; `<home>\.claude-<name>` with a `.claude.json` or a `projects` folder is profile `<name>`) |
| `plan [init options] [--no-tasks] [--no-start]` | list every change setup would make; changes nothing |
| `init [init options] [--dry-run]` | write `config.json`: profiles, preset, options; merges with what is there and keeps the tokens |
| `hooks install` / `hooks uninstall` `[--dry-run] [--diff] [--profiles IDS] [--settings FILE ...]` | the hub's hooks (and, with `full`, `crossSessionInbound`) in each profile's `settings.json` |
| `mcp install` / `mcp uninstall` `[--dry-run] [--profiles IDS]` | register or remove the `claude-hub` MCP server for each profile |
| `tasks install` / `tasks uninstall` `[--dry-run] [--hub-only] [--rc-only] [--force]` | the scheduled tasks, through `ops\register-tasks.ps1`; `install` also removes the Remote Control task when no profile has `remote_control` |
| `briefing [--dry-run] [--remove] [--profiles IDS]` | write `CLAUDE.md` into each Remote Control folder (for Duet); `--remove` deletes the briefings setup wrote and then the folders it created, when they are empty |
| `status [--json] [--no-probe]` | what is installed right now, per profile |
| `doctor [--json] [--prereq] [--no-auth] [--no-probe]` | check what the hub needs, one `[ok]`, `[MISSING]`, `[optional]` or `[to do]` line each, with the fix; `--prereq` only what must be on the PC before setup |
| `next-steps` | what is left for you to do by hand, with the exact commands |
| `export` | the settings the PowerShell scripts need, as JSON without tokens or the passcode hash |

`--no-auth` skips `claude auth status`; `--no-probe` asks neither Task Scheduler nor the hub's
port.

Options of `init` and `plan`:

| Option | Meaning |
|---|---|
| `--preset careful` or `full` | the permission mode of sessions the hub starts (see [SECURITY.md](SECURITY.md#the-two-presets)); `careful` the first time, unchanged later when not given |
| `--duet IDS` | connect Claude Duet for exactly these profiles (`all`, `none` or a comma list); unchanged when not given |
| `--profiles IDS` | use only these profiles |
| `--add ID=FOLDER` | add a Claude config folder that is not in your home folder (repeatable) |
| `--all` | also take config folders that are not signed in |
| `--no-dispatch IDS` | profiles the hub must not start sessions under |
| `--chrome IDS` | profiles whose sessions start with Claude in Chrome (`all`, `none` or a comma list) |
| `--drive-reports auto`, `off` or a folder | turn the Drive reports on or off; `auto` uses `<My Drive>\Claude Hub` when it finds Google Drive's My Drive folder, and leaves them off otherwise |
| `--port N`, `--pc-name NAME` | the hub's port; the PC's name in reports |
| `--task-name NAME`, `--rc-task-name NAME` | other names for the scheduled tasks |
| `--rc-root FOLDER` | the parent of new Remote Control folders (default `<home>\claude-hub-rc`) |
| `--no-auth` | do not ask `claude auth status` who is signed in |

How the steps treat your files:

- **settings.json.** Before the first change, a backup `settings.json.bak-hub-<yyyymmdd-hhmmss>`
  is made next to the file. Its style (indent, line ends, byte-order mark) is kept, and every
  other key and hook stays untouched. `hooks uninstall` puts the original bytes back when
  nothing else has changed the file since (a file that setup created is deleted); otherwise it
  takes out only the hub's hooks and the keys setup added, after a new backup.
- **Briefings.** The first line of each `CLAUDE.md` setup writes is a comment with a checksum. A
  briefing edited by hand is backed up (`CLAUDE.md.bak-hub-<time>`) before it is replaced, and
  `--remove` leaves it alone.
- **Scheduled tasks.** Before it registers or removes one, `tasks` asks Task Scheduler (read
  only) whose task that name is, and leaves alone a task that starts another checkout's script
  or another data folder (exit 1), unless `--force`.
- **`<data dir>\setup-state.json`** records the settings files (paths, checksums, backup
  paths), the tasks setup registered and the folders it created. No secrets.

`ops\install_hooks.py [--uninstall] [--dry-run] [--diff] [--settings F ...] [--profiles IDS]
[--home H] [--data-dir D]` is the same as `python -m hub.setup hooks install|uninstall`.

### What setup.ps1 and uninstall.ps1 do

The two scripts at the repository root decide the order of the steps and talk to the person at
the keyboard. The steps themselves are the commands above and the scripts in `ops\`; the
helpers both scripts share are in `ops\setup-common.ps1`. Their options are listed in the
[README](../README.md#install).

`-HomeDir` and `-DataDir` are handed on as `--home` and `--data-dir`. Without `-DataDir` the
data folder is `<home>\.claude-hub`, or the folder `CLAUDE_HUB_DATA_DIR` names. With `-HomeDir`
and no `-DataDir` it is always `<that home>\.claude-hub`: the variable is not used then. Both
scripts stop at once (exit code 1) when one of these folders is a network path, or when its
name on the command line holds a quotation mark (a quoted folder that ends with a backslash).

`setup.ps1`:

1. It refuses to run in an administrator window, and it refuses a real install that was
   started from a session inside the Claude desktop app. A dry run skips both checks.
2. It finds a Python 3.12 or newer that is installed already: the checkout's `.venv`, else one
   from the registry list of installed Pythons, from the launcher's list (`py -0p`) or from the
   Microsoft Store packages, 3.14, 3.13 and 3.12 first, else `python.exe` or `python3.exe` on
   the path. Each is started by its own path. The launcher is never asked to run a version, so
   nothing gets installed.
3. `doctor --prereq`. A real run stops when something is missing.
4. It asks for the preset and for Duet, when they were not given, `-Yes` is not set and
   someone can answer.
5. It shows the list of changes: what happens to `.venv`, the accounts that leave the hub
   (`-Profiles` on a later run), what is stopped and started again, then `plan` with the
   options. `-DryRun` ends here.
6. It stops when another program listens on the hub's port (not with `-NoStart`; a hub of this
   data folder on its own port is fine, setup starts it again).
7. It asks "Make these changes?" unless `-Yes` is set. Where nobody can answer, it stops here.
8. `.venv`: kept when its Python is new enough, the hub's packages import and they were
   installed from `requirements.txt` as it is now (setup notes that file's checksum in
   `.venv\hub-requirements.sha256`). Otherwise `.venv` is created with `python -m venv` where
   needed, and `pip install -r requirements.txt` runs.
9. `ops\start-rc.ps1 -Stop`, when profiles were connected to Duet: the servers are stopped
   while `config.json` still lists them. With `-NoStart` only when an account is disconnected.
10. For accounts that leave the hub: `briefing --remove`, `mcp uninstall` and
    `hooks uninstall`, each with `--profiles`.
11. `init` with the options. When `full` is wanted and the guard is not in place yet, this
    `init` writes `careful`: a running hub reads `config.json` again within seconds, and it
    must not start sessions without permission prompts before the guard is there.
12. Only with `full`, the guard: `ops\duet-guard\install.ps1` runs elevated (one administrator
    prompt) with the folders from `export`, unless the guard is already installed for this hub,
    protects the right folders and cannot be changed from a normal window. A guard of another
    hub is not replaced, and the installer only gets a folder of the guard's own below Program
    Files. When the installer reports "OK.", `init --preset full` follows; otherwise the hub
    stays on `careful`.
13. `hooks install`, `mcp install`, `briefing --remove` for the profiles that are no longer
    connected to Duet, and `briefing`.
14. `tasks install`, unless `-NoTasks` is set or this is a trial run.
15. Unless `-NoStart` is set: `ops\stop-hub.ps1` stops this data folder's hub if it runs. Then
    the hub and the Remote Control servers are started through the scheduled tasks this run
    registered, or hidden with `ops\start-hub.ps1` and `ops\start-rc.ps1` when there are none.
    A task that does not run within 15 seconds (it runs only in a signed-in desktop session, so
    not over a remote shell) counts as none: setup says so and starts the script itself. Then
    setup waits up to 90 seconds for `GET /api/health`.
16. `next-steps`. After `-HomeDir` or `-DataDir` it adds the line that makes the printed
    commands mean those folders.

From step 9 on, a step that fails does not stop the rest, except `init`. Setup names the failed
steps at the end.

A **trial run** is a run whose home folder (`-HomeDir`, else `%USERPROFILE%`) is not the home
folder Windows gives the account. It passes `--no-auth` to the commands, registers no scheduled
tasks, starts no elevated process and refuses `-DriveReports auto`. With `full` it only stages
an unprotected copy of the guard (`install.ps1 -StageOnly`), and only when the guard's folder
is outside Program Files, ProgramData and Windows and holds nothing else; otherwise it goes
back to `careful`.

`uninstall.ps1`:

1. It refuses an administrator window and, for a real install, a session inside the Claude
   desktop app, as setup does. A dry run skips both checks.
2. It finds Python as above and reads `export`. If nothing is recorded for this data folder,
   it says so and ends. One exception: for the standard data folder of a real install it goes
   on and looks for a scheduled task of this checkout, in case the folder was deleted by hand.
3. With `-Purge` it checks now whether the data folder may be deleted: not a whole drive, not
   the home folder or a folder that holds it or the checkout, only a folder with
   `setup-state.json`, `hub.duckdb` or a `config.json` that has the hub's tokens, and only when
   nothing else is in it besides the hub's and the connector's files. If nothing is recorded
   there and the folder may not be deleted, it ends with exit code 1.
4. It shows what it will do, with the dry runs of the `hub.setup` commands below. `-DryRun`
   ends here.
5. It asks "Take Claude Hub off this PC?" unless `-Yes` is set. Where nobody can answer, it
   stops here.
6. `ops\stop-hub.ps1`, then `ops\start-rc.ps1 -Stop`, which ends every Remote Control server
   that this data folder's supervisor started.
7. `tasks uninstall`, only when `setup-state.json` records tasks, and never in a trial run.
8. `briefing --remove`, `mcp uninstall`, `hooks uninstall`.
9. The guard, when it is installed for this hub (its `guard-paths.json` names this data
   folder): it asks, then runs `ops\duet-guard\install.ps1 -Uninstall` elevated. With `-Yes` it
   does not ask. A trial run leaves a guard in a protected folder alone, and removes an
   unprotected copy without a question when its folder holds nothing else.
10. Only with `-Purge`: it deletes the data folder, after the check of step 3 once more and
    only when no program has a file in it open. A folder that may not be deleted stays, and
    the exit code is 1.

Exit codes of both scripts: 0 when everything was done, also after a dry run or a "no"; 1 when
the script refused to run, nobody could be asked, or a step failed. `setup.ps1` passes on a 2
from `plan` or `init` (a wrong option, no Claude config folder).

## Inside the code

For people who change the code. Each module's docstring is the reference; this is the map.

| Module | Main functions |
|---|---|
| `hub.config` | `load()` reads `config.json` and creates it with random tokens on first run; `update(patch)` merges keys into the file atomically; `set_passcode()`, `check_passcode()` |
| `hub.db` | `open_db(path)` opens the database with its limits and applies the migrations |
| `hub.ingest` | `ingest_all(conn, profiles, max_seconds)`: one pass that can be stopped and continued |
| `hub.search` | `search(conn, q, profile, limit)`, `ensure_index(conn)` |
| `hub.roster` | `refresh(conn, profiles)`, `list_sessions(conn, include_inactive_days)`, `get_session()`, `register_endpoint()` |
| `hub.alerts` | `record_event(conn, profile, hook)`, `add_alert()`, `list_alerts()`, `ack()`, `digest(conn, since)` |
| `hub.messaging` | `send(conn, profile, session_id, text)` |
| `hub.dispatch` | `launch(profile_id, cwd, prompt, name=, model=)`, `resume(conn, profile_id, session_id, prompt)`, `restart_bypass(conn, profile_id, session_id)`, `control_info(conn, profile_id, session_id)`, `stop_session()`; a refusal raises `DispatchError` with a readable reason |
| `hub.jobs` | `create()`, `get()`, `list_jobs()`, `cancel()`, `tick(conn, cfg)` (one runner pass), `run_forever()` (the thread), `on_hook_event(conn, profile, hook)`, `pauses()`, `pause()`, `unpause()` |
| `hub.board` | `start_task()`, `update_task()`, `finish_task()`, `claim()`, `renew()`, `release()`, `check()`, `release_session()`, `sweep()`, `board()` |
| `hub.capacity` | `recommend()`, `summary()` |

The messaging pipe takes two lines of JSON, each ending with a newline. The first carries the
session's token, the second the message:

```
{"type":"auth","token":"<the session's messaging token>"}
{"type":"user","message":{"role":"user","content":"<text>"}}
```

`restart_bypass` keeps its name from the time when bypass was the only mode. Today it restarts a
session into the hub's configured permission mode.

## Database tables

| Table | Holds |
|---|---|
| `transcripts` | one row per transcript file: how far it has been read |
| `sessions` | one row per session: title, folder, last activity |
| `messages` | every kept message; also the search index's documents |
| `usage` | token counts per API response |
| `hook_events` | every hook event, without secrets |
| `alerts` | the alert feed |
| `endpoints` | messaging pipe and token per running session |
| `roster` | the sessions seen running at the last refresh |
| `desktop_sessions` | titles the Claude desktop app keeps for its own sessions (read only) |
| `tasks`, `claims` | the coordination board |
| `jobs`, `account_pauses` | the dispatcher |
| `meta`, `schema_version` | bookkeeping |
| `engine_items` | reserved, unused |

The schema is versioned (version 6 today; `schema_version` records each applied migration).
Changes are added as new migrations in `hub\db.py`; applied ones are never edited.

## Source layout

| Path | What |
|---|---|
| `hub\config.py`, `db.py` | configuration, the database and its schema |
| `hub\ingest.py`, `search.py`, `roster.py` | transcripts, search, running sessions and their state |
| `hub\alerts.py`, `state_words.py` | hook events, alerts, the digest, the shared state words |
| `hub\messaging.py`, `stamp.py`, `dispatch.py`, `jobs.py`, `closing.py` | messaging and its sender stamp, starting sessions, the job queue, closing sessions |
| `hub\board.py`, `capacity.py` | coordination board, memory recommendation |
| `hub\drive_reports.py` | the report files |
| `hub\server.py`, `cli.py`, `mcp_server.py`, `static\` | HTTP server, command line, MCP server, web app |
| `hub\setup.py` | detection, install and uninstall steps |
| `setup.ps1`, `uninstall.ps1` | what a user runs: they run those steps and the `ops\` scripts in order |
| `hub\connector\` | the optional connector for claude.ai |
| `hooks\forward.py` | the hook forwarder |
| `ops\` | supervisors, scheduled tasks, Tailscale helpers, the Duet guard, the helpers of `setup.ps1` and `uninstall.ps1` |
| `templates\` | the Duet briefing and the standing instructions |
| `tests\` | the test suite |

## Tests

```powershell
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt   # once: adds pytest
.venv\Scripts\python.exe -m pytest -q
```

The default run needs no network, no `claude` program and nothing from your real home folder:
`tests\conftest.py` points every test at a fake home and a temporary data folder. Two switches
opt in to more:

- `CLAUDE_HUB_LIVE=1`: read-only tests on your own Claude folders (`<home>\.claude` and
  `<home>\.claude-*`) and on a hub that the test starts itself on a spare port. They check rules
  that must hold for any data, and skip when the PC has no Claude data. The switch also runs one
  whole trial install and uninstall (`tests\test_setup_ps.py`): `setup.ps1` on a fake home with
  a stand-in for the `claude` program, which starts a hub on port 18811, then
  `uninstall.ps1 -Purge`, which stops it and takes everything off again.
- `CLAUDE_HUB_E2E=1`: tests that start real, throwaway Claude sessions (these use your plan).
  They also need `CLAUDE_HUB_E2E_CONFIG` (a `config.json`; its profiles with `dispatch: true`
  are the accounts to use, and its `permission_mode` and `guard_settings` apply) and
  `CLAUDE_HUB_E2E_SCRATCH` (a folder those accounts already trust, not inside a git repository;
  the sessions run in a new subfolder of it, removed afterwards). `CLAUDE_HUB_E2E_MODEL` picks
  the model (default `haiku`). One of them,
  `test_restart_refused_while_prompting_or_busy`, always starts a session in
  `bypassPermissions` mode; deselect it if you do not want that.

No test depends on a hub that is already running.
