# Claude Hub

[![clean install](https://github.com/IlanDanial/claude-hub-kit/actions/workflows/clean-install.yml/badge.svg)](https://github.com/IlanDanial/claude-hub-kit/actions/workflows/clean-install.yml)

One place to see and steer every Claude Code session on your Windows PC, across all your Claude
accounts.

![Claude Hub's web app on a phone and at desktop width: sessions by account with their states, a "needs you" row with the question it asks, closing a session, and the coordination board](docs/demo.gif)

*The demo runs a throwaway hub with made-up sessions. The clean-install badge is explained under
[Tested on a clean Windows](#tested-on-a-clean-windows).*

- **It sees every session.** Terminal sessions, background sessions and desktop-app sessions, of
  every account on the PC: what each one is doing, which ones wait for you, and the full
  transcripts, searchable.
- **It has a phone app.** A small web app that you open on your phone to read sessions, answer
  them and start new work.
- **It is a dispatcher.** It starts sessions, queues work for later or on a schedule, and brings
  ended sessions back.
- **It gives every session tools.** Any Claude Code session on the PC can ask the hub what the
  other sessions are doing, message them and start new ones.
- **It can connect to Claude Duet** (optional), so that Duet can get work done on your PC.

**Windows only** (Windows 10 or 11). Everything runs on your own PC; there is no cloud service
behind it. This is a personal project, not an Anthropic product, and it relies on details of
Claude Code that can change with an update.

## Requirements

- Windows 10 or 11. The scripts use Windows PowerShell 5.1, which is built in.
- Python 3.12 or newer (tested with 3.12, 3.13 and 3.14; newer ones should work). Setup uses a
  Python that is installed already; it never installs one.
- Claude Code 2.1.295 or newer, installed and signed in (`claude` works in a terminal).
- Optional: [Tailscale](https://tailscale.com) to reach the phone app from outside your PC,
  Google Drive for desktop for the reports Duet reads, and Claude Duet itself.

To check these before you install, run `python -m hub.setup doctor --prereq` in this folder. It
needs nothing installed besides Python.

## Install

1. Put this folder where it can stay, for example `C:\Users\alex\claude-hub`. The install points
   at it. To move it later, uninstall first, move the folder and run setup again; your data
   folder stays.
2. Open a normal PowerShell window in that folder. Not "Run as administrator", and not a session
   inside the Claude desktop app
   ([why](docs/TROUBLESHOOTING.md#commands-run-inside-the-claude-desktop-app)). Setup stops
   with a message in both cases.
3. Run setup:

   ```powershell
   powershell -ExecutionPolicy Bypass -File .\setup.ps1
   ```

   Setup checks what the hub needs, finds your Claude accounts and asks two questions: which
   preset, and whether to connect Claude Duet. Then it lists the changes it is about to make
   and asks "Make these changes?". Nothing is changed before you answer yes. The presets:

   | Preset | What it means |
   |---|---|
   | `careful` (default) | Sessions the hub starts run in Claude Code's `auto` mode, where a safety check reviews each action. |
   | `full` | Sessions the hub starts run without permission prompts, under a fixed block list ("the guard"). Needs one administrator prompt. Read [docs/SECURITY.md](docs/SECURITY.md) first. |

   Connecting Claude Duet is a separate question in both presets, and off unless you say yes.
   If the guard cannot be installed, setup goes back to `careful`.

   After your yes, setup creates the Python environment (`.venv`) and downloads the packages
   the hub needs, writes the hub's settings, adds its hooks and tools to your Claude accounts,
   registers the scheduled tasks and starts the hub. At the end it lists what is left for you
   to do by hand (see [First steps](#first-steps)).

4. When setup finishes, the hub is running and starts by itself each time you sign in to
   Windows.

You can give the answers as options instead. Setup's options:

| Option | What it does |
|---|---|
| `-Preset careful` or `-Preset full` | the preset |
| `-Duet <profiles>`, `all` or `none` | connect Claude Duet for exactly these profiles ([docs/DUET.md](docs/DUET.md)) |
| `-Profiles <profiles>` | use only these Claude accounts; an account the hub used before and that you leave out leaves the hub (its hooks, tools and briefing are taken off) |
| `-Chrome <profiles>`, `all` or `none` | accounts whose sessions start with Claude in Chrome |
| `-DriveReports auto`, `off` or a folder | report files in Google Drive, for Duet's check-ins |
| `-Port <number>` | another port for the hub (default 8787) |
| `-DryRun` | show what setup would do; change nothing |
| `-Yes` | do not ask; the preset and Duet stay as they are unless you name them (the first time: `careful`, no Duet) |
| `-NoTasks` | register no scheduled tasks: the hub then does not start by itself when you sign in (start it with `ops\start-hub.ps1`) |
| `-NoStart` | start nothing now, and stop nothing either, except the Remote Control servers when an account is disconnected from Duet |
| `-HomeDir <folder>` | another home folder: a [trial run](#a-trial-run) |
| `-DataDir <folder>` | another data folder for the hub (default `<home>\.claude-hub`) |

`<profiles>` is a comma-separated list of profile names; `python -m hub.setup detect` shows the
names. `-DataDir` alone does not make a trial run: it is a real install that keeps the hub's
data in another folder. Both folders must be on a drive of this PC; a network path
(`\\server\share\...`) is refused.

Setup is safe to run again, for example to change the preset or after you sign in to another
Claude account: it replaces its own entries instead of adding them twice. A run restarts the
hub and the Remote Control servers, which ends the sessions Duet started through those
servers; the list of changes says so. Add `-NoStart` to leave them running; the new settings
then apply from the next start.

Where nobody can answer a question (no console, for example when a Claude session runs the
command for you), setup does not ask for the preset or for Duet. It shows the list of changes
and stops there, with exit code 1, unless you add `-Yes`.

### A trial run

A trial run is for trying setup without changing your own Claude settings. Give setup another
home folder, and a port of its own:

```powershell
powershell -ExecutionPolicy Bypass -File .\setup.ps1 -HomeDir C:\Users\alex\hub-trial -Port 8797
```

Setup then uses that folder in place of your home folder. It works on the Claude config
folders it finds there (`.claude`, `.claude-<name>`) and keeps the hub's data in
`.claude-hub` there. The folder needs at least one Claude config folder; an empty
`.claude\projects` is enough for a look. A trial run differs from a real install:

- It registers no scheduled tasks. The hub it starts runs until you take the trial off again
  or sign out of Windows.
- It never asks for administrator rights. With `-Preset full` the guard is not installed, so
  setup goes back to `careful`. The one exception: when the guard's folder (`guard_settings` in
  the trial's `config.json`) is outside the protected Windows folders, setup puts an
  unprotected copy of the guard there.
- It does not ask Claude Code who is signed in. It takes the Claude config folders in that home
  folder as they are.
- It refuses `-DriveReports auto`, which would find your own Google Drive folder. Name a folder
  for the trial's report files instead, or leave the option out.
- Without `-Port` the trial hub would use port 8787. If your own hub (or anything else) already
  listens there, setup says so and stops before it changes anything.
- It still creates `.venv` in this folder when that is missing.

Take the trial off again with the same home folder:

```powershell
powershell -ExecutionPolicy Bypass -File .\uninstall.ps1 -HomeDir C:\Users\alex\hub-trial -Purge
```

### Tested on a clean Windows

A GitHub Actions workflow ([.github/workflows/clean-install.yml](.github/workflows/clean-install.yml))
follows this README on a fresh GitHub-hosted Windows machine at every change to `main`. It
creates a new standard Windows user (not an administrator, a random password made in the job)
and, as that user:

1. copies this folder into the user's home ([Install](#install), step 1);
2. runs `powershell -ExecutionPolicy Bypass -File .\setup.ps1 -Preset careful -Duet none -Yes`
   (`-Yes` because nobody can answer in CI);
3. checks that `hub.setup doctor` finds nothing missing, `hub status` answers, the web app's page
   and `/api/health` answer on port 8787, the `ClaudeHub` task is registered for that user to
   start at sign-in, the hub runs as that user, and the hub's hooks are in the user's
   `settings.json`;
4. runs `uninstall.ps1 -Yes` and checks that the task, the hub and its hooks are gone and the
   data folder stays, then `uninstall.ps1 -Yes -Purge` and checks that the data folder is gone.

What it does not prove:

- **Claude Code is not installed.** CI cannot sign in to Claude, so a stand-in for the `claude`
  command is put where Claude Code's installer puts it. It answers `--version`, `auth status`
  (signed in) and `agents` (no sessions) and does nothing else. So the test does not show that
  real sessions report to the hub, that the `claude-hub` tools work in a session, or that
  `claude mcp add` succeeds for real; it only checks that setup and uninstall call it.
- **Nobody signs in to Windows at the desktop**, so the task never runs at sign-in. Setup sees
  that the task did not start and starts the hub itself, as it does over a remote shell.
- **Windows Server**, not Windows 10 or 11: the runners are Windows Server 2025 and 2022 with the
  Python the runner image has installed for all users (3.12 and newer).
- Not tested there: the `full` preset (the guard and its administrator prompt), Claude Duet,
  Google Drive reports, Tailscale and the phone.

## First steps

1. **Set a passcode** for the web app. Do this yourself, at the PC:

   ```powershell
   .venv\Scripts\python.exe -m hub passcode
   ```

2. **Open the app** on the PC: <http://127.0.0.1:8787>. Sign in with the passcode.

3. **Put it on your phone** (optional, needs Tailscale):
   - Install Tailscale on the PC and on the phone, and sign in to the same Tailscale account on
     both.
   - On the PC, publish the hub to your own devices:

     ```powershell
     powershell -ExecutionPolicy Bypass -File ops\tailscale-serve.ps1
     ```

     It prints an address like `https://my-pc.example-tailnet.ts.net`. Only devices signed in to your
     Tailscale account can open it.
   - Open that address on the phone, sign in with the passcode, and use the browser's
     "Add to Home Screen". It then opens like an app.

The first start reads your whole Claude Code history. Search fills in as that goes;
`.venv\Scripts\python.exe -m hub status` shows the progress.

## Everyday use

### The phone app

| Tab | What you do there |
|---|---|
| Sessions | See every session by account, with its state: working, needs you (with what it asks), idle or ended. Open one to read it, send it a message, or bring an ended one back. Close the ones you are done with, one by one or several at once with Select; the hub asks first when one is still working or waiting for an answer, and a closed session can be resumed later. |
| Dispatch | Start work: pick an account and a folder, type the prompt, and run it now, later or on a schedule. See the queue and the results. |
| Search | Find where something was discussed, across all sessions and accounts. |
| Alerts | Everything that waits for you: permission prompts, questions, failed turns, failed jobs. |
| Stats | How far the hub has read your history, free memory, and tokens with an estimated cost per account per day. |

### The command line

Run these from this folder:

```powershell
.venv\Scripts\python.exe -m hub status                       # is it running
.venv\Scripts\python.exe -m hub digest --since 1h            # what happened, what needs me
.venv\Scripts\python.exe -m hub sessions                     # sessions by account
.venv\Scripts\python.exe -m hub alerts --unread              # what is waiting
.venv\Scripts\python.exe -m hub search tailscale serve       # find where something was discussed
.venv\Scripts\python.exe -m hub send default <session_id> "run the tests again"
.venv\Scripts\python.exe -m hub close default <session_id>     # end a session you are done with
.venv\Scripts\python.exe -m hub dispatch default C:\Users\alex\projects\project-alpha "update the changelog" --when tonight
.venv\Scripts\python.exe -m hub jobs                         # the queue and its results
.venv\Scripts\python.exe -m hub capacity                     # how many more sessions fit in memory
```

`default` is the name of your account's profile; setup shows the names it found. The full list
of commands is in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#command-line).

A message you send to a session that is no longer running brings it back as a live background
session with your message, in the mode the hub starts sessions in. Every message the hub delivers
starts with one line that says who sent it (you in the app, another session, or the job queue),
because Claude Code itself shows all of them as coming from another session.

### From any Claude session

Setup registers the hub's tools in Claude Code under the name `claude-hub`. In any session on
the PC you can simply ask:

- "What are my other sessions doing? Does anything need me?"
- "Find the session where I fixed the login bug and tell me what the fix was."
- "Start a session in C:\Users\alex\projects\project-alpha that updates the dependencies, tonight
  at 23:00."
- "Tell the session working on project-alpha to run the tests again."

Sessions that were already open when you installed need `/mcp` (reconnect `claude-hub`) or a
restart before they have the tools.

## Connect Claude Duet

Optional. Duet runs in Anthropic's cloud and reaches your PC through Claude Code's Remote
Control feature: you ask Duet, Duet hands the task to a session on your PC, and that session does
the work with the hub's tools. Setup asks whether you want this and for which accounts.

It works well for tasks you ask for. It has limits (Duet's own scheduled work cannot reach the
PC) and it has risks that you should understand first. Everything is in
[docs/DUET.md](docs/DUET.md).

## Uninstall

In a normal PowerShell window, in this folder:

```powershell
powershell -ExecutionPolicy Bypass -File .\uninstall.ps1
```

Like setup, it stops with a message in an administrator window and in a session inside the
Claude desktop app. It shows what it will do and asks "Take Claude Hub off this PC?". If
nothing is set up, it says so; it then only looks for a scheduled task that this folder left
behind, in case the data folder was deleted by hand. After your yes it works in this order:

1. It stops the hub and its Remote Control servers, with the sessions those servers started.
2. It removes the scheduled tasks setup registered.
3. It deletes the Duet briefings setup wrote, and their folders when setup created them and
   nothing else is in them.
4. It removes the `claude-hub` tools from each Claude account.
5. It takes the hub's hooks, and the one setting of the `full` preset, out of each
   `settings.json`. A file gets back exactly the bytes it had before setup, unless something
   else changed it since; then only the hub's entries are taken out, after a new backup. A file
   that setup created, and that holds nothing else, is deleted.
6. The guard, only if it was installed for this hub: uninstall asks whether to remove it too,
   because that needs one administrator prompt. If you say no, the guard stays, and uninstall
   prints the command that removes it later.
7. Only with `-Purge`: it deletes the data folder.

At the end it lists what stays behind.

| Option | What it does |
|---|---|
| `-DryRun` | show what uninstall would do; change nothing |
| `-Yes` | do not ask, also not about the guard (Windows still shows its administrator prompt) |
| `-Purge` | also delete the data folder (settings, tokens, the database, logs) |
| `-HomeDir <folder>`, `-DataDir <folder>` | the home folder or data folder setup used, if not the standard ones |

`-Purge` deletes a folder only when it is a hub's data folder and holds nothing else. It never
deletes a whole drive, your home folder, a folder that holds your home folder or this folder,
a folder without the hub's own files (`setup-state.json`, `hub.duckdb`, or a `config.json` with
the hub's tokens), or a folder that also holds things that are not the hub's. It does not
delete while a program still has a file in the folder open. In each of these cases uninstall
says why, leaves the folder alone and ends with exit code 1. If nothing of the hub is recorded
in such a folder, it stops right there and changes nothing.

Where nobody can answer a question (no console), uninstall shows its list and stops with exit
code 1 unless you add `-Yes`. After a [trial run](#a-trial-run), give uninstall the same
`-HomeDir` (and `-DataDir`, if you used it). A guard in `C:\Program Files` is left alone then;
an unprotected trial copy of the guard is removed without a question.

What stays behind:

- The data folder, unless you use `-Purge`. Delete it by hand, or run uninstall again with
  `-Purge`. While it is there it keeps your choices: if you set the hub up again, the preset
  and the Duet accounts are as they were, unless you name others with `-Preset` and `-Duet`.
- This folder with its `.venv`.
- Backups named `settings.json.bak-hub-<time>` where a settings file had been changed by
  something else since setup, and `CLAUDE.md.bak-hub-<time>` of briefings you had edited.
- A briefing you edited by hand, and Duet folders that hold other files.
- What you turned on yourself: the connector and its scheduled task
  ([docs/CONNECTOR.md](docs/CONNECTOR.md#turning-it-off)) and the Tailscale entries
  (`ops\tailscale-serve.ps1 -Off`, `ops\connector-funnel.ps1 -Off`).
- Claude Code's own records: trusted folders, Remote Control turned on, the accepted warning
  about running without permission prompts.

Claude sessions that are open still list the `claude-hub` tools until they restart.

The same steps one by one, from this folder:

```powershell
powershell -ExecutionPolicy Bypass -File ops\stop-hub.ps1 -IncludeRC
.venv\Scripts\python.exe -m hub.setup tasks uninstall
.venv\Scripts\python.exe -m hub.setup briefing --remove
.venv\Scripts\python.exe -m hub.setup mcp uninstall
.venv\Scripts\python.exe -m hub.setup hooks uninstall
```

The guard is removed from an elevated window; see
[ops/duet-guard/README.md](ops/duet-guard/README.md#uninstall).

## Where things live

| What | Where |
|---|---|
| The program | this folder (with its own Python environment in `.venv`) |
| Settings and tokens | `%USERPROFILE%\.claude-hub\config.json` |
| What setup changed (paths and checksums, no secrets) | `%USERPROFILE%\.claude-hub\setup-state.json` |
| The database (transcript index, alerts, jobs) | `%USERPROFILE%\.claude-hub\hub.duckdb` |
| Logs | `%USERPROFILE%\.claude-hub\logs` |
| Folders for Duet's sessions (only if connected) | `%USERPROFILE%\claude-hub-rc\<profile>` |
| The guard (only with `full`) | `C:\Program Files\ClaudeCode\duet` |

Your Claude Code transcripts stay where Claude Code keeps them. The hub only reads them. To
remove the hub's own folders after uninstalling, delete `%USERPROFILE%\.claude-hub` (uninstall
with `-Purge` does that) and, if present, `%USERPROFILE%\claude-hub-rc`. [Uninstall](#uninstall)
lists what else stays behind.

## What it changes on your PC

Setup shows this list with the real paths before it does anything.

- Creates `.venv` in this folder and installs the Python packages there.
- Creates the data folder `%USERPROFILE%\.claude-hub`, with `config.json` (random tokens) and
  `setup-state.json` (what setup changed, so that uninstall can undo it).
- Adds the hub's hooks to each Claude account's `settings.json`, after making a backup copy next
  to it. The hooks only report session events to the hub. Every other key and hook in the file
  stays as it is.
- Registers the `claude-hub` tools for each Claude account.
- Adds a scheduled task, `ClaudeHub`, that starts the hub when you sign in to Windows.
- Only if you connect Duet: creates a folder with a briefing for each chosen account and adds a
  second scheduled task, `ClaudeHubRC`.
- Only with the `full` preset: installs the guard in `C:\Program Files\ClaudeCode\duet` (one
  administrator prompt), switches the hub's sessions to run without permission prompts, and lets
  sessions of the affected accounts accept messages from your other sessions without asking.
- Only if you run it: `ops\tailscale-serve.ps1` adds one entry to your Tailscale configuration.

Nothing is opened to your network or the internet by setup. The hub listens on this PC only.
The hub itself downloads one thing: on its first start its database engine (DuckDB) fetches
its search extension (about 47 MB) into `duckdb-extensions` in the data folder.

## Known limits

- Windows only, for one Windows user on one PC.
- It was built and tested with Claude Code 2.1.341 and needs 2.1.295 or newer
  (`python -m hub.setup doctor` checks). It uses young Claude Code features
  (background sessions, messages between sessions, Remote Control). An update can change them,
  and then parts of the hub stop working until the code is adapted.
- The hub starts when you sign in to Windows, not when the PC boots.
- Token and cost figures are estimates at API list prices. A subscription is not billed that
  way.
- Sessions the hub starts use your Claude plan like any other session.

## More documentation

- [docs/DUET.md](docs/DUET.md): connecting Claude Duet, honestly.
- [docs/SECURITY.md](docs/SECURITY.md): what the hub can do, what protects it, the two presets.
- [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md): problems that came up, and their fixes.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): how it works; settings, routes, tools, commands.
- [docs/CONNECTOR.md](docs/CONNECTOR.md): the optional public connector for claude.ai.
- [ops/duet-guard/README.md](ops/duet-guard/README.md): the guard in detail.

## License and use at your own risk

MIT: see [LICENSE](LICENSE). This is a personal project shared as is. It is not an Anthropic
product and is not supported by Anthropic.

The hub starts, resumes and messages Claude Code sessions on your PC, and with the `full` preset
those sessions run without permission prompts (only the Duet guard stands in the way). Read
[docs/SECURITY.md](docs/SECURITY.md) before you choose `full`, and start with `careful` if you are
unsure. You are responsible for what sessions started through the hub do on your machine and with
your accounts.
