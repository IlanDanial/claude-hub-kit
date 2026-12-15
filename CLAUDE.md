# Claude Hub: notes for Claude sessions working in this repository

## What this is

Claude Hub is a local program for Windows that watches and dispatches Claude Code sessions across
the user's Claude accounts ("profiles": one Claude Code config folder each).

- One server, `python -m hub serve`, listens on 127.0.0.1 only and owns a DuckDB file.
- Hooks in each profile's `settings.json` report session events to it. It also reads the
  transcripts and the list of running sessions.
- On top sit a web app (phone), a command line (`python -m hub ...`) and an MCP server
  (`claude-hub`) that gives any session the hub's tools.
- A dispatcher starts sessions, runs a job queue and resumes sessions. A coordination board keeps
  sessions out of each other's folders.
- Optional parts connect it to Claude Duet: Remote Control servers, a briefing for Duet's
  sessions, report files in Google Drive, a guard for bypass mode, and a public connector.

Read [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) before you change code. The user's view is in
[README.md](README.md); risks are in [docs/SECURITY.md](docs/SECURITY.md).

| Path | What |
|---|---|
| `hub\` | the server, data layer, dispatcher, command line, MCP server, web app (`static\`), setup (`setup.py`), connector (`connector\`) |
| `hooks\forward.py` | the hook forwarder (standard library only) |
| `ops\` | supervisors, scheduled tasks, Tailscale helpers, the guard (`duet-guard\`), the helpers of `setup.ps1` and `uninstall.ps1` (`setup-common.ps1`) |
| `templates\` | the Duet briefing and the standing instructions for Duet |
| `tests\` | the test suite (it ships no captured data: tests that need session data run opt-in on the user's own) |
| `setup.ps1`, `uninstall.ps1` | what a user runs |

## Run and test

- Windows only. Scripts target Windows PowerShell 5.1: no `&&`, no `||`, no ternary, and
  `$PSScriptRoot` is empty inside `param()` defaults.
- Use the checkout's Python, `.venv\Scripts\python.exe`, from the repository root. The package is
  not installed; it runs from this folder.
- The whole suite (the first line once, to add pytest):

  ```powershell
  .venv\Scripts\python.exe -m pip install -r requirements-dev.txt
  .venv\Scripts\python.exe -m pytest -q
  ```

  One file: `.venv\Scripts\python.exe -m pytest -q tests\test_board.py`.
- **Tests are hermetic.** The default run uses no network, no `claude` program and nothing from
  the real home folder. Give a test its own data folder (`CLAUDE_HUB_DATA_DIR`), a fake home
  (`USERPROFILE`) and a free port. No test may depend on a hub that is already running.
- Opt-in only: `CLAUDE_HUB_LIVE=1` (read-only tests on the user's own Claude folders and on a
  hub the test starts itself, and one trial install and uninstall on a fake home, which starts
  a hub on port 18811 and stops it again) and `CLAUDE_HUB_E2E=1` (tests that start real
  throwaway sessions and use the user's plan; they also need `CLAUDE_HUB_E2E_CONFIG` and
  `CLAUDE_HUB_E2E_SCRATCH`, and take `CLAUDE_HUB_E2E_MODEL`, see `tests\conftest.py`). Do not
  set these unless the user asks.
- Try setup code against a fake home and a temporary data folder: every `python -m hub.setup`
  command takes `--home <folder>` and `--data-dir <folder>`, and each one that changes something
  takes `--dry-run`. `plan`, `export`, `status` and `doctor` never change anything; with
  `--no-probe`, `status` and `doctor` also leave Task Scheduler and the hub's port alone.
  `setup.ps1` and `uninstall.ps1` take `-HomeDir <folder>`, `-DataDir <folder>` and `-DryRun`
  the same way. A run whose home folder is not the user's own is a trial run: it registers no
  scheduled tasks and never asks for administrator rights. Give it `-Port` too, or it uses 8787.

## Rules

1. **Secrets.** Never read `.credentials.json` or `*.key` files. Never print the contents of
   `%USERPROFILE%\.claude-hub\config.json`: it holds the hub's tokens. To see or change settings,
   use `python -m hub.setup status` and `python -m hub.setup init ...`. Never print, log, commit
   or paste a token, passcode or key. Refer to a secret by its file and key name.
2. **No secret-shaped text in the repository**, not even in tests of redaction. Build fake
   tokens at run time (`"sk-" + "ant-" + "x" * 40`).
3. **No personal data in the repository.** Examples use `alex`, `alex@example.com`, `my-pc`,
   paths under `C:\Users\alex\...` and `project-alpha`.
4. **Leave the user's live install alone** unless they ask: their running hub, its data folder,
   their Claude settings, scheduled tasks and sessions. Test install and uninstall code only with
   `--dry-run` or a fake home.
5. **Nothing about one machine in code.** Profiles, folders and names come from `config.json` or
   from Windows.
6. **Keep names stable.** Do not rename tools, routes, commands, config keys or tables without a
   reason. A database change is a new migration in `hub\db.py`; applied migrations are never
   edited.
7. **Keep the safe defaults**: the `careful` preset, the server on 127.0.0.1 only, the connector
   and Duet off until the user turns them on. Do not weaken the guard's lists.
8. **Windows only.** Do not add half-working code for other systems.
9. **Keep the docs true.** When you change a command, option, route, tool or config key, update
   `docs\ARCHITECTURE.md` and `README.md` in the same change.

## If the user asks you to set this up

Walk them through it; the choices are theirs.

1. **Check where you are running.** If this session runs inside the Claude desktop app, or in a
   terminal started as administrator, stop and ask the user to open a normal PowerShell window in
   this folder and run the commands there (or to start `claude` there). Setup run from inside the
   desktop app can write settings where the rest of the PC does not see them. `setup.ps1` and
   `uninstall.ps1` check both themselves and stop with a message: they refuse an administrator
   window, and a real run started from a session inside the desktop app. A dry run (`-DryRun`)
   works anywhere.
2. **Check what is needed**, read-only: `python -m hub.setup doctor --prereq` in this folder
   (Python 3.12 or newer, Windows PowerShell, Claude Code 2.1.295 or newer, Tailscale if they
   want phone access). It runs before anything is installed.
3. **Preview.** Run setup in dry-run mode and show the user the list of changes:

   ```powershell
   powershell -ExecutionPolicy Bypass -File .\setup.ps1 -DryRun
   ```

   A command that you run has no console, so setup does not ask for the preset or for Duet
   there: it plans for the choices as they are now (the first time: `careful`, no Duet). Add
   `-Preset`, `-Duet` and the other options to preview what the user chose.
   `python -m hub.setup plan` with the same choices (`--preset`, `--duet`, ...) prints the same
   list and changes nothing either.

4. **Ask, do not assume:**
   - Which Claude accounts to include, and under which ones the hub may start sessions.
   - The preset. Recommend `careful`. Before `full`, tell them in plain words what it turns on
     (sessions without permission prompts, the guard with one administrator prompt, sessions
     accepting messages from their other sessions) and point them to `docs\SECURITY.md`.
   - Whether to connect Claude Duet, and for which accounts (`docs\DUET.md`).
   - Whether to write report files to Google Drive, and into which folder.
5. **Have the user run setup** with their answers, in their own PowerShell window, for example
   `powershell -ExecutionPolicy Bypass -File .\setup.ps1 -Preset careful -Duet none`. The
   options are listed in `README.md` ("Install"). Setup shows the plan again and asks "Make
   these changes?" before it changes anything; the user answers. A command that you run has no
   console: setup then shows the plan and stops with exit code 1. Do not add `-Yes` yourself.
6. **Things only the user does:**
   - The passcode: they run `.venv\Scripts\python.exe -m hub passcode` themselves and type it
     there. Never ask them to tell you the passcode and never put one on a command line.
   - The administrator prompt for the guard.
   - Trust prompts and Remote Control's first-run question (`docs\DUET.md`, "Set it up").
7. **Check the result:** `.venv\Scripts\python.exe -m hub.setup doctor`, then
   `.venv\Scripts\python.exe -m hub status`, then have them open <http://127.0.0.1:8787>.
8. **Tell them what is next:** `.venv\Scripts\python.exe -m hub.setup next-steps` lists what is
   left for them to do by hand. Sessions that were already open need `/mcp` to get the tools;
   phone access is `ops\tailscale-serve.ps1`; uninstalling is `uninstall.ps1`.

Never choose `full`, connect Duet, publish the connector or turn on Tailscale Funnel on your own
initiative, and never answer a permission or trust prompt for the user.
