# Troubleshooting

Problems that came up while this project was built and used, and what fixed them.

## Start here

Run these from the repository folder, in a normal PowerShell window:

```powershell
.venv\Scripts\python.exe -m hub.setup doctor     # checks the install and says what is wrong
.venv\Scripts\python.exe -m hub status           # is the server up, is ingest running
```

Logs are in `%USERPROFILE%\.claude-hub\logs`:

| File | Written by |
|---|---|
| `hub.log` | the hub server |
| `supervisor.log` | the script that keeps the server running |
| `rc-<profile>.log`, `rc-supervisor.log` | the Remote Control servers (Duet) |
| `duet-guard.log` | the guard: one line for every tool call it refused |
| `connector.log`, `connector-supervisor.log`, `connector.jsonl` | the optional connector, the script that keeps it running, and its audit log |
| `forward.log` | the hook forwarder, only when `CLAUDE_HUB_HOOK_DEBUG=1` is set |

## The hub is not running

The command line says "hub not running"; the tools say "Claude Hub is not running".

- Start it: `Start-ScheduledTask ClaudeHub` (or the name in `task_name`, if you chose another).
  The task runs only while you are signed in to Windows at the PC (or over Remote Desktop); from
  a remote shell it does nothing. There, start the hub with
  `powershell -ExecutionPolicy Bypass -File ops\start-hub.ps1`.
- If it stops again right away, read the end of `supervisor.log` and `hub.log`.
- "cannot open the DB: it is locked by another process" means a second hub was started while one
  is running. Stop everything with `ops\stop-hub.ps1`, then start the task again.
- `config.json is not valid JSON` means the file was damaged by a hand edit. Fix the JSON. The hub
  does not replace a damaged file, because that would silently create new tokens.

## The hub does not come back after a restart

The scheduled tasks start when **you sign in to Windows**, not when the PC boots. They run as
you, in your session. After a restart (a Windows update at night, a power cut) nothing runs until
someone signs in. Locking the screen afterwards is fine.

- If the PC is in another room, sign in once after every restart.
- With the Drive reports on, you can see this from anywhere: the `Updated:` line stops moving.
- Setting Windows' active hours keeps updates from restarting the PC while you rely on it.

## A session shows as view-only

In the web app the session is tagged "View-only", and messages cannot be sent to it.

The hub can message a running session only after one of that session's hooks has reported the
session's messaging pipe. A session has not done that yet when:

- it started while the hub was not running, or
- it was already open when you installed the hub.

What to do:

1. Type any prompt in that session, or wait for its current turn to end. The next hook event
   registers it, and it becomes reachable within seconds.
2. If it stays view-only, the session was started before the hooks were installed and has not
   loaded them. Close it and resume it (`claude --resume`), or use **Restart under the hub** in
   the web app while it is idle.

A session that is not running is never view-only: a message resumes it.

## "Workspace not trusted", or a job ran headless

Claude Code keeps a list of trusted folders for each account. Background sessions, which the hub
uses, refuse to start in a folder the account has not trusted. A git repository needs its own
trust even when its parent folder is trusted.

- **Dispatched work.** The hub falls back to a one-off headless run. The prompt is done, but the
  session exits when it finishes, so you cannot message it or attach to it. The job's detail
  says that it ran headless and why.
- **The fix.** Open `claude` once in that folder under that account and accept the trust prompt.
  For an account that is not your standard one, set its config folder first:

  ```powershell
  $env:CLAUDE_CONFIG_DIR = "$env:USERPROFILE\.claude-team"
  Set-Location C:\Users\alex\projects\project-alpha
  claude
  ```

- **Remote Control servers** exit with "Workspace not trusted" in `rc-<profile>.log` until their
  folder is trusted for their account. See [DUET.md](DUET.md#set-it-up), step 2.

The hub never accepts a trust prompt for you.

## An account shows as not signed in

The hub checks each profile with `claude auth status`. If you have only ever used an account
inside the Claude desktop app, the command-line `claude` for that config folder may not be
signed in, and the hub cannot start sessions under it.

- Sign in: open a terminal, set `CLAUDE_CONFIG_DIR` if the profile needs it, run `claude`, then
  `/login`.
- Or tell the hub not to use that account for new sessions: set `"dispatch": false` for the
  profile in `config.json`. The hub still shows its sessions.

## Administrator (elevated) terminals

Run setup, the scripts in `ops\` and your Claude sessions from a normal PowerShell window, not
from one started with "Run as administrator". The one step that needs administrator rights,
installing the guard, asks for them by itself.

- `setup.ps1` and `uninstall.ps1` stop with "This window runs as administrator." when they are
  started that way: the hub, and every Claude session it starts, would otherwise run with
  administrator rights. Open a normal window and run them again. A dry run (`-DryRun`) works in
  any window.
- The Remote Control servers refuse bypass mode when they are started elevated, because their
  sessions could then change the guard. They fall back to `auto` and write a warning to their
  log. Start them through the scheduled task, which runs without elevation.
- The hub itself runs without administrator rights. It lists a Claude session that runs in an
  elevated terminal, but it cannot stop or restart that session.
- Messaging a session that runs elevated has not been tested. If you want the hub to steer a
  session, run it in a normal terminal.

## Commands run inside the Claude desktop app

The Claude desktop app is a packaged Windows app. Windows gives such apps private copies of
parts of your profile: what the app, or a program started inside it, writes under `AppData` or
to your user registry can land in the app's private storage, where other programs do not see it.
A Claude Code session in the desktop app's Code tab is such a program.

- **Run setup, uninstall and the `ops\` scripts from a normal terminal**, not by asking a session
  inside the desktop app to run them. Otherwise a setting can be written where the rest of the
  PC never finds it, and the install looks done but does not work.
- `setup.ps1` and `uninstall.ps1` check this themselves. Started from a session inside the
  desktop app, they stop with a message before they change anything. A dry run (`-DryRun`) and
  a trial run (`-HomeDir`) are allowed there.
- This is why the hub's data folder is `%USERPROFILE%\.claude-hub` and not under `AppData`.
- Asking a session in a normal terminal (`claude` in PowerShell) to run setup is fine. Such a
  session has no console for setup's questions, so setup shows its list of changes and stops
  unless the command has `-Yes` (see the next section).

## Setup or uninstall stops with a message

Both scripts say what is wrong and what to do. The common cases:

- **"Nobody can be asked here (no console)."** Setup and uninstall ask before they change
  anything. Where nobody can answer (a Claude session runs the command, or its input comes from
  a file), they show their list and stop. Read the list, then run the command again with
  `-Yes`. With `-Yes`, setup keeps the preset and Duet as they are unless you name them
  (`-Preset`, `-Duet`).
- **"Something already listens on 127.0.0.1:8787."** Another program has the port, or another
  Claude Hub: a second copy, or a trial run. Setup checks this before it changes anything. Run
  it again with `-Port <number>`.
- **"... is not valid JSON ... fix it or move it away."** `config.json` in the data folder was
  damaged by a hand edit. Fix the JSON in a text editor. Do not move the file away before an
  uninstall: the list of your accounts is in it. Without it, uninstall still takes the hub's
  hooks out of every settings file it recorded, but it removes the `claude-hub` tools and the
  Duet briefings only for the standard account.
- **"The hub did not answer ... within 90 seconds."** Setup prints the end of `hub.log`. See
  [The hub is not running](#the-hub-is-not-running), then run setup again.
- **"A task could not be registered."** A scheduled task of the same name starts another copy of
  the hub, so setup leaves it alone. If that copy is gone (you moved or deleted its folder),
  replace the task with `.venv\Scripts\python.exe -m hub.setup tasks install --force`. If you
  want to keep both, give this hub other task names with
  `.venv\Scripts\python.exe -m hub.setup init --task-name <name> --rc-task-name <name>` and run
  setup again.
- **"The guard is not in place, so this hub goes back to the careful preset."** Either the
  administrator prompt was not allowed (run `setup.ps1 -Preset full` again and allow it), or a
  guard of another Claude Hub is already installed in that folder (setup does not replace it),
  or this is a trial run (it never asks for administrator rights).
- **"... was NOT deleted"** (uninstall with `-Purge`). The folder is not a hub's data folder,
  it holds other things too, a program still uses a file in it, or it is one that must never be
  deleted. The README lists the cases under "Uninstall".
- **"A folder given with -HomeDir or -DataDir is a network path."** Both scripts only work with
  folders on a drive of this PC: the administrator step and the scheduled tasks do not see
  network paths.
- **"A folder name on the command line holds a quotation mark."** See the pitfall about quoted
  folders below.

## Windows PowerShell 5.1 pitfalls

The kit targets Windows PowerShell 5.1, which every Windows PC has. It differs from newer
PowerShell and from other shells:

- **Scripts are blocked by default.** Run them as
  `powershell -ExecutionPolicy Bypass -File .\setup.ps1`. If you downloaded the kit as a zip
  file, also run `Get-ChildItem -Recurse | Unblock-File` once in its folder.
- **No `&&` and no `||`.** Use `;`, or `if ($?) { ... }` to continue only after success.
- **No `? :` and no `??`.** Use `if`/`else`.
- **`>` writes UTF-16.** Never create or change `config.json` with `>` or `Out-File`. Edit it in
  Notepad, or use `Set-Content -Encoding utf8`.
- **Paths with spaces** need quotes, and a quoted program needs the call operator:
  `& "C:\Program Files\...\tool.exe" args`.
- **A quoted folder must not end with a backslash.** In `-DataDir "C:\my folder\" -DryRun` the
  backslash makes the closing quote part of the name, and `-DryRun` with it. Write
  `"C:\my folder"`. Setup and uninstall stop with a message when they see such a name.
- If you edit the scripts: `$PSScriptRoot` is empty inside `param()` defaults.

## You chose `full`, but sessions still stop to ask

Three things can cause this. `.venv\Scripts\python.exe -m hub.setup doctor` tells them apart.

- **Claude Code's warning was never accepted for that account.** Claude Code shows a warning the
  first time an account runs without permission prompts. Until you have accepted it, background
  sessions cannot start that way. `doctor` names the accounts and prints one line to run for
  each; it starts `claude` in that mode. Accept the warning, then type `/exit`.
- **The guard is not installed.** The Remote Control servers, and the sessions the hub starts,
  then run in `auto`. Run `setup.ps1 -Preset full` again and allow the administrator prompt.
- **An app changed the mode of a session.** See
  [DUET.md](DUET.md#check-which-mode-a-session-really-ran-in).

## Google Drive shows an empty report file

Right after the hub writes a report, Google Drive uploads the new version. For up to a minute a
read through Drive can return an empty file. Read it again a minute later. The standing
instructions for Duet say the same.

If the `Updated:` line is old instead:

- The PC is off, asleep, or nobody has signed in since a restart.
- Google Drive for desktop is not running or not signed in.
- The Drive letter was not there yet when the hub started. The hub retries every few minutes;
  `hub.log` says "is not available" and later "is available again".

## The hub's tools are missing in a session

Claude Code loads its tool servers (MCP servers) when a session starts. A session that was
already open when you installed the hub does not have the `claude-hub` tools yet.

- In that session, run `/mcp` and reconnect `claude-hub`, or close and resume the session.
- If a tool answers that the hub "rejected this server's API token", the tokens in `config.json`
  were replaced. `/mcp` and reconnect fixes that as well.
- If `claude-hub` is not in the `/mcp` list at all, run
  `.venv\Scripts\python.exe -m hub.setup mcp install` in a normal terminal.

## A change in config.json does not take effect

The hub re-reads `config.json` about every 15 seconds, but not everything follows at once:

- `port`, `db_path`, and turning `dispatch_enabled` back on need a restart of the hub:
  `powershell -ExecutionPolicy Bypass -File ops\stop-hub.ps1`, then `Start-ScheduledTask ClaudeHub`.
- New or renamed profiles, or another permission mode: open sessions see the old names in the
  hub's tool descriptions until you run `/mcp` and reconnect `claude-hub`.
- `remote_control`, `rc_dir` or `chrome` for the Remote Control servers: stop and start the
  servers (`ops\start-rc.ps1 -Stop`, then `Start-ScheduledTask ClaudeHubRC`).
- `connector.json`: restart the connector (`ops\start-connector.ps1 -Stop`, then
  `Start-ScheduledTask ClaudeHubConnector`).
- A hub you started by hand with `python -m hub serve --no-roster` re-reads the file only when
  someone signs in to the web app.

## A usage limit paused an account

When a session reports that an account has hit its usage limit, the hub pauses that account:
jobs for it stay queued, and an alert says until when. Jobs that were running wait and continue
after the reset.

```powershell
.venv\Scripts\python.exe -m hub pauses                  # which accounts are paused, until when
.venv\Scripts\python.exe -m hub pauses --unpause team   # lift a pause now
```

Lift a pause by hand only when the limit has really reset; otherwise the next job fails and
pauses the account again. Queued jobs can also wait for memory or for a folder that another
session has claimed; `python -m hub jobs --status queued` shows the reason for each.

## Cannot sign in to the web app

- "no passcode set": run `.venv\Scripts\python.exe -m hub passcode` on the PC.
- "too many attempts": five wrong tries lock that device out for up to 10 minutes. Wait, or set a
  new passcode on the PC.
- Signed out on every device: that happens when the passcode or the hub's tokens change.

## The phone cannot open the web app

- The phone must be signed in to the same Tailscale network as the PC, and Tailscale must be
  connected on both.
- `powershell -ExecutionPolicy Bypass -File ops\tailscale-serve.ps1 -Status` shows the address
  and the port. If port 443 was taken by something else, the address ends in `:8443`.
- The hub must be running on the PC (see above).

## Search finds nothing yet

The first run reads your whole transcript history, which can take a while on a large history.
`python -m hub status` shows the progress. Search works on what has been read so far.

## The database file keeps growing, or the disk is busy

`hub.duckdb.wal` in the data folder is DuckDB's write-ahead log. DuckDB folds it into
`hub.duckdb` (a checkpoint) on its own once it passes 16 MB, so it should stay small. If it grows
to hundreds of MB or more, something is holding a database transaction open: DuckDB can then
neither checkpoint nor free old row versions, and once those fill its 1 GB memory limit it moves
them to the `tmp` folder and reads them back on every query, which keeps the disk busy and makes
the web app slow. Versions of the hub before this was fixed did that after every start.

- The hub checks the WAL every 15 seconds and checkpoints it when it passes 64 MB. `hub.log`
  says when it did, and warns ("CHECKPOINT is blocked") when DuckDB keeps refusing.
  `GET /api/stats` shows the same under `db` (`wal_bytes`, `wal_blocked_since`).
- Restarting the hub ends whatever holds the transaction. On a clean stop the hub checkpoints
  the WAL and closes the database; on the next start DuckDB replays a WAL that is left over.

## Still stuck

- `.venv\Scripts\python.exe -m hub.setup status` shows what is installed.
- Run setup again. It is safe to repeat: it lists each change first and replaces its own entries
  instead of adding duplicates.
