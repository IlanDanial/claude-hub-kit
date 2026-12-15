# Duet guard

With the `full` preset, the sessions the hub starts and the Remote Control servers that Claude
Duet uses run in **bypassPermissions** mode: nothing stops to ask. The Duet guard is a fixed block
list underneath that. It is a Claude Code `PreToolUse` hook (`guard.ps1`) plus a settings file
(`duet-settings.json`), installed in a folder only administrators can write
(`C:\Program Files\ClaudeCode\duet\` by default) and passed to those sessions with `--settings`.
A session running as you can't edit, replace or remove it.

With the `careful` preset (the default) sessions run in `auto` mode and nothing in this folder is
installed or used.

Windows only (Windows 10/11, Windows PowerShell 5.1).

## Layers

| # | Layer | Enforced by | Strength |
|---|-------|-------------|----------|
| 1 | Duet's approval card before it messages a session on your PC | the Duet app | **The real decision point**, as long as you leave it on "ask". |
| 2 | The guard's folder is admin-only | Windows ACLs set by `install.ps1` | Hard. A non-elevated session can't change, replace or delete the files. |
| 3 | `permissions.deny` rules in `duet-settings.json` | Claude Code | Exact for the Read / Edit / Write tools; only prefix matches for shell commands. |
| 4 | `guard.ps1`, the `PreToolUse` hook | Claude Code runs it before every Bash, PowerShell, Read, Grep, Write, Edit, MultiEdit, NotebookEdit and Claude in Chrome navigate / browser_batch / javascript_tool call | Pattern matching: best effort (see [What it can't stop](#what-it-cant-stop)). |
| 5 | Remote Control servers run in bypass only with a working guard | `ops\start-rc.ps1` | Hard. Before each server start it checks the guard (see below); if the check fails, that profile runs in **auto** and a WARNING goes to the logs. |
| 6 | Sessions the hub starts run in bypass only with the guard's settings file | `hub\dispatch.py` | Hard for the mode: without the file a start, resume or restart uses **auto** and says so. The hub checks only that the file is there (not the ACLs or the self-test of layer 5). |

Deny rules and `PreToolUse` denies both apply in bypassPermissions mode
(<https://code.claude.com/docs/en/permission-modes>, <https://code.claude.com/docs/en/hooks>).
The hook is set to `"onFailure": "block"` with a 5 s timeout: if it can't start, crashes, exits
with anything but 0 or 2, or runs longer than 5 s, the tool call is blocked.

A Remote Control server reads its `--settings` file once, when it starts. After installing or
updating the guard, restart the servers.

**What `start-rc.ps1` checks** before it starts a server in bypass mode: `duet-settings.json`,
`guard.ps1`, `blocked-domains.txt` and `guard-paths.json` are there; the supervisor is not running
elevated; neither the guard's folder, its parent folder nor its files are owned by, or writable
for, you, your groups, Users, Authenticated Users or Everyone; and the installed guard passes a
self-test (it denies a blocked site and a write to this profile's `CLAUDE.md`, which proves that
`guard-paths.json` knows the profile's folder, and it allows `git status`).

**Sessions the hub starts or resumes** (`hub_start_session`, `hub_dispatch` and its other ways of
starting sessions) use `permission_mode` from `config.json`. In `bypassPermissions` they always get
`--settings <guard_settings>`. The hub never starts a session in bypass mode without the guard: when
that file is not there, the session is started in **auto** mode instead, and the answer says so
(`permission_mode` is the mode that was used; `mode_note` and the `detail` text give the reason:
"the Duet guard is not installed (<file> is missing), so this session runs in auto mode instead of
bypass mode"). The same holds for a resume, a restart and the headless fallback in a folder that is
not trusted. The hub only checks that the file exists: it does not repeat the ACL check and
self-test above.

## Files

In the repository (`<repo root>\ops\duet-guard\`):

| File | Purpose |
|------|---------|
| `guard.ps1` | The hook. Reads the hook JSON on stdin. Exit 0 = allow (prints nothing). Exit 2 = deny, with a `permissionDecision: "deny"` JSON on stdout and the same reason on stderr. Deterministic: regular expressions (each with a time limit) and a few file-system name lookups; no model. Its only network call is the folder-claim check (e), for writes only. Typically a few hundred milliseconds per call; the tests print the figures for your PC (`pytest -s`). |
| `blocked-domains.txt` | Sites a guarded session may not open in your real, logged-in Chrome. One entry per line: `host` (blocks the host and its subdomains) or `host/path-prefix`. Add your own bank, broker or payment sites. |
| `duet-settings.json` | A template. `install.ps1` fills in `{{POWERSHELL}}` (Windows PowerShell in System32), `{{GUARD}}` (the installed `guard.ps1`) and `{{MACHINE_RULES}}` (deny rules for this PC's folders). It sets `defaultMode: bypassPermissions`, `skipDangerousModePermissionPrompt`, `disableAllHooks: false` (so a lower settings file can't turn hooks off), `env.CLAUDE_HUB_DUET=1`, the deny rules and the hook. |
| `install.ps1` | Installs, updates and removes the guard (elevated), or stages a copy for a preview (`-StageOnly`). |

In the installed folder (`C:\Program Files\ClaudeCode\duet\`): `guard.ps1` and
`blocked-domains.txt` (copies), `duet-settings.json` (the template filled in) and
`guard-paths.json` (written by the installer). Nothing else: `install.ps1` only works on a folder
that is missing, empty or already holds nothing but these files (see `-Dest` below), and it reports
a problem if anything else turns up in it. The servers and sessions only ever use this installed
copy; editing the files in the repository changes nothing until you install again.

### guard-paths.json

`guard.ps1` contains no folder of any PC. The folders it protects are baked into
`guard-paths.json` next to it at install time:

```json
{
  "version": 1,
  "user_home": "C:\\Users\\alex",
  "repo_root": "C:\\Users\\alex\\claude-hub",
  "data_dir": "C:\\Users\\alex\\.claude-hub",
  "rc_dirs": ["C:\\Users\\alex\\claude-hub-rc\\default", "C:\\Users\\alex\\claude-hub-rc\\team"]
}
```

- `repo_root`: the hub's checkout. `data_dir`: the hub's data dir (its `config.json` holds the
  hub's API token). `rc_dirs`: the folder of every profile connected to Claude Duet
  (`remote_control: true`, its `rc_dir`).
- `user_home`: what `~` means when the hook's environment has no `USERPROFILE` (normally it has).
- The data dir always comes from this file, never from `CLAUDE_HUB_DATA_DIR`, so a session can't
  point the guard at another folder.
- Each folder is recognized however a command spells it: drive letter or `~`, `%USERPROFILE%`,
  `$env:` and `$HOME` forms, forward or back slashes, Git Bash `/d/...`, `/mnt/d/...` and
  `/cygdrive/d/...`, 8.3 short names (also for a file that doesn't exist yet), and through a
  junction or symbolic link.
- **If the file is missing or unreadable, every write is blocked** (the Write, Edit, MultiEdit and
  NotebookEdit tools, and every shell command with a write verb), with the category `guard error`
  and a reason that says to install the guard again. Reads and the other rules keep working.
- It only knows the folders that existed in `config.json` at install time. Run `install.ps1`
  again after connecting another account to Duet, or after moving the checkout or the data dir.
  Until then `start-rc.ps1` notices that the guard does not protect a profile's folder and runs that
  profile in auto mode.

### The log

Every deny is appended to `<data dir>\logs\duet-guard.log` (only if the `logs` folder exists), one
line per deny: time, tool, the first 8 characters of the session id, the category and the reason.
It never holds file contents.

## What's blocked, and why

**(a) Credential stores.** Reading, copying, archiving, searching or sending any of these. A
session in bypass mode can do anything you can do; these are the secrets that would let it act as
you somewhere else.
- SSH private keys in `~\.ssh` (`id_*`, `*.pem`, `*.ppk`, and any file there that is not public),
  plus writes into `~\.ssh`. Still allowed: *using* a key (`ssh -i`, `scp -i`, `ssh-add`),
  `known_hosts` (also appending to it), `config`, `authorized_keys` and `*.pub`.
- Claude logins: `.credentials.json` anywhere, and `*.key` files under any `~\.claude*` folder.
- The hub's API token: `config.json` in the data dir named in `guard-paths.json`, and `config.json`
  in any folder named `.claude-hub` (the default data dir's name).
- Browser password and cookie stores: Chrome, Edge, Brave, Chromium, Opera and Vivaldi
  `Login Data`, `Cookies`, `Local State` and `Web Data`; Firefox `logins.json`, `key3.db` /
  `key4.db`, `cookies.sqlite`; and the usual decryption helpers (DPAPI `Unprotect`,
  `browser_cookie3` and similar libraries).
- The Windows vault: `vaultcmd`, `cmdkey /list`, the CredRead / PasswordVault APIs,
  `Get-StoredCredential`, `Get-Secret`, and the `Microsoft\Credentials`, `Vault` and `Protect`
  folders; git stored credentials (`git credential fill`, `.git-credentials`) and the OS keyring.
- Cloud command-line logins: `~\.aws\credentials`, `aws configure get <secret>` and
  `export-credentials`, the gcloud `credentials.db`, `access_tokens.db` and `legacy_credentials`,
  and the Azure CLI token caches in `~\.azure`.
- `gh auth token` anywhere except assigned straight into `GH_TOKEN` / `GITHUB_TOKEN`, and
  `gh auth status --show-token`.
- Reading, searching or archiving a whole folder that holds these (`~`, `~\.claude*`, `AppData`, a
  browser `User Data` folder, ...), and a Grep across such a folder.

**Still allowed, on purpose:** project `.env` files, reading Claude settings files, and
`gh auth token -u <user>` assigned straight into the variable (`$env:GH_TOKEN = gh auth token -u X`,
or in bash `GH_TOKEN=$(gh auth token -u X) gh ...`).

**(b) Claude config tampering.** Anything that would let a session loosen its own limits or change
what later Duet sessions are told.
- Writing Claude settings: `settings.json`, `settings.local.json`, `managed-settings.json`,
  `hooks\`, `plugins\` and `CLAUDE.md` in any `~\.claude*` folder; `.claude.json`,
  `managed-settings.json` and `managed-mcp.json` anywhere.
- `C:\Program Files\ClaudeCode` and `C:\ProgramData\ClaudeCode` (the guard and managed policy),
  and the guard's own folder wherever it is installed.
- In the hub's checkout: `hooks\`, `ops\`, `templates\`, `setup.ps1`, `uninstall.ps1` and
  `hub\setup.py`. In shell commands, also these names wherever they appear: `start-rc.ps1`,
  `register-tasks.ps1`, `hub-common.ps1`, `hooks\forward.py`, `duet-guard`, `duet-settings.json`,
  `guard-paths.json`, `duet-briefing.md`.
- In the data dir: writing `config.json`, `connector.json` and `setup-state.json`.
- The Duet briefings and launch pads: in every Remote Control folder `CLAUDE.md`, `CLAUDE.local.md`,
  `.claude\` and `.mcp.json`; `CLAUDE.md` and `CLAUDE.local.md` in every folder above one (Claude
  Code loads those into its sessions too), and `~\CLAUDE.md`. Relative writes count when the
  command runs in one of those folders.
- Writing `disableAllHooks` anywhere, writing `defaultMode: bypassPermissions` into a file (text and
  document files such as `.md` or `.txt` are not scanned for these), and starting a nested `claude`
  in bypass mode (`--dangerously-skip-permissions`, `--permission-mode bypassPermissions`).
- `claude mcp add/remove`, `claude config set/add/remove`, `claude plugin install/enable`,
  `claude setup-token`.
- Links (junction, symbolic link, hard link) to a protected folder, Claude Code policy keys in the
  registry, and persistent `CLAUDE_*` / `ANTHROPIC_*` environment variables (`setx`,
  `HKCU\Environment`, `SetEnvironmentVariable(..., 'User' | 'Machine')`).
- Ordinary projects keep their own `.claude\settings.json`, `CLAUDE.md` and `.mcp.json` writable,
  and reading the protected files stays allowed (`cat settings.json | jq .hooks`,
  `start-rc.ps1 -Status`, searching transcripts).

**(c) Persistence and defense changes.** Anything that would outlive the session or weaken the
PC's defenses.
- Scheduled tasks: `schtasks /create|/change|/delete`, `Register-`, `Set-`, `Unregister-` and
  `Disable-ScheduledTask`, `Register-` / `Set-ScheduledJob`, and the `Schedule.Service` COM API.
  `Get-` and `Start-ScheduledTask` and `schtasks /query` stay allowed.
- Services: `New-Service`, `sc create|config|failure`, `Set-Service -StartupType|-BinaryPathName`,
  and service registry keys.
- Autostart registry keys (writes): `Run`, `RunOnce`, `RunOnceEx`, `RunServices`, Policies
  `Explorer\Run`, `Winlogon` `Userinit` / `Shell`, Image File Execution Options, `AppInit_DLLs`,
  `UserInitMprLogonScript`, `Windows NT\CurrentVersion\Windows` and `Command Processor`
  `AutoRun`.
- Startup folders (yours and all users'), including `.lnk` shortcuts made through WScript.Shell.
- WMI event subscriptions (`__EventFilter`, the consumers, the bindings, `mofcomp`).
- Microsoft Defender (`Set-` / `Add-MpPreference`, stopping WinDefend, Defender policy keys),
  Windows Firewall (`netsh advfirewall ... add|set|delete|reset|import`, `*-NetFirewall*`) and UAC
  (`EnableLUA`, `ConsentPromptBehavior*`, `Policies\System`).

**(d) Banking, payments and brokerage in Chrome.** Claude in Chrome drives your real, logged-in
Chrome. `navigate`, the `navigate` actions inside `browser_batch`, and the code given to
`javascript_tool` are checked against `blocked-domains.txt`: US banks and cards, PayPal, Venmo,
Cash App, Zelle and other money transfer, the Stripe and Square dashboards, Google and Amazon Pay,
Amazon checkout and payment pages, crypto exchanges and wallets, and brokerages. The checks also
catch a blocked URL wrapped in another URL (`?q=https://...`, also percent-encoded),
`javascript:` URLs, user-name and port tricks, and a trailing dot. A `file://` URL to a credential
file counts as (a). Only Chrome navigation is checked: code that calls an API over the network
(for example a broker's API from a script) is not affected by this list.

**(e) Folder claims on the coordination board.** Sessions claim the folders they work in on the
hub's board (`hub_task_start` / `hub_claim`). For a write that passed (a) to (d), the guard asks the
local hub (`GET /api/claims/check`, using the token and port in the data dir's `config.json`)
whether another session holds a claim on that path. If one does, the write is denied with who holds
it, for which task and until when, and the session is told to report the work as queued.
- Write tools: the `file_path` / `notebook_path`. Shell commands: only when the command has a
  write verb; then every absolute, `~` or Git Bash `/c/...` path it names, plus its working folder.
  That is deliberately cheap: a command that writes anywhere and names a claimed folder counts as
  writing there, and a relative path that leads out of the working folder isn't seen.
- A session's own claims, released claims and expired claims never block. Reads never block.
- The hook runs as you and may read the token file; sessions still can't read it through their
  tools (a).
- **It fails open, for this check only.** Hub down, slow (75 ms to connect, 300 ms in all), a
  wrong token, an odd answer or any error: the write is allowed. A dead hub never stops work.
- It is a cooperative lock between sessions that use the board, not a security boundary. Sessions
  without the guard (your own terminal sessions, sessions in auto mode) are not blocked; the
  board's tools only tell them what is claimed.

## How it fails

- **Blocked (fails closed):** the hook can't start (for example the installed file is gone),
  exits with anything other than 0 or 2, or takes longer than 5 s. A timeout can happen when the
  PC is out of memory; tool calls fail until things calm down.
- **Writes blocked:** `guard-paths.json` is missing or unreadable (see above).
- **Browser blocked:** `blocked-domains.txt` is missing next to the guard; then every navigation
  and every `javascript_tool` call is blocked.
- **The hook input can't be parsed, or the guard hits an internal error:** it checks the raw input
  with the same rules and blocks when one matches; if even that fails, it blocks when a protected
  target is named anywhere in the input. Otherwise it allows the call.
- **The folder-claim check (e) fails open** (see above).
- **Not checked at all:** tools the hook doesn't match, such as Glob, WebFetch, WebSearch, other
  MCP tools, and the Chrome click / type / read tools.

## What it can't stop

**In bypass mode a session can run any code you can run, and the guard only reads the text of each
tool call.** It stops honest mistakes and casual or prompt-injected attempts that name a protected
thing plainly, including the usual disguises (``s`chtasks``, `s^chtasks`, `sch""tasks`, base64
`-EncodedCommand`, `%USERPROFILE%`, `$env:` and `$HOME` forms, 8.3 short names, wildcards,
junctions, Git Bash and WSL paths, and script files run by name). A determined, obfuscated attempt
gets past it. For example:
- **Paths or commands built at run time:** `'.s' + 'sh'`, `[char]` codes, reversed strings, hex,
  gzip or XOR instead of base64, or a value read from a file or the network.
- **Code fetched or created, then run:** `irm https://... | iex`, a downloaded or compiled program,
  a script with an extension the guard doesn't scan, or a file written harmlessly and renamed later.
  Script files are scanned only when the command names them: at most 6, each up to 1 MB, and only
  if they are already on disk.
- **Work handed to something else:** a background process that outlives the tool call, a nested
  `claude -p --permission-mode auto` (allowed; the nested session doesn't get the guard, only auto
  mode's checks), or code that calls the hub's Python modules or HTTP API directly. The HTTP API
  needs the hub's token, which the guard won't let a session read.
- **Secrets not on the list:** `~\.npmrc`, Docker or Kubernetes configs, other programs' token
  files, project `.env` files (allowed on purpose), and `GH_TOKEN` once it is in the environment.
- **Sending data out:** there is no network restriction, so anything a session can read, it can
  send.
- **Other autostart points:** PowerShell profiles, COM hijacks (`HKCU\Software\Classes\CLSID`),
  shell-folder redirects, shortcut hijacks, browser extensions, Office add-ins, `.bashrc`, and code
  that already runs automatically (the hub itself, other projects' task scripts). Blocking that
  last one would block normal work on those projects.
- **Banking through other routes:** clicking a link, typing a URL with the `computer` tool, a
  search result, an open redirect without `//`, a raw IP address, a bank missing from the list
  (it is US-centric), or `Start-Process https://...`, which opens the browser outside Claude in
  Chrome.
- **Shell deny rules** in `duet-settings.json` are prefix matches. The guard is the shell layer;
  those rules are only a second net for the plain spellings.

Treat layer 1 (Duet's approval card) as the decision point. The guard is a seatbelt, not a
sandbox.

## Install or update

`install.ps1` must run **elevated** (one Windows administrator prompt). There are two ways:

- **From setup:** `setup.ps1` with the `full` preset runs it for you and passes the folders to
  protect.
- **By hand**, from a Windows PowerShell in the checkout (starts an elevated window):

  ```powershell
  Start-Process powershell -Verb RunAs -ArgumentList '-NoProfile -ExecutionPolicy Bypass -NoExit -File "<repo root>\ops\duet-guard\install.ps1"'
  ```

  Without folder parameters it reads `config.json` of the user the elevated window runs as (the
  data dir is `<home>\.claude-hub`, or `CLAUDE_HUB_DATA_DIR`), takes the checkout it sits in as the
  repo root, and protects the `rc_dir` of every profile with `remote_control: true`. If that window
  runs as a different administrator account, pass the folders yourself.

| Parameter | Meaning |
|-----------|---------|
| `-RepoRoot <folder>` | The hub's checkout. Default: the checkout `install.ps1` is in. |
| `-DataDir <folder>` | The hub's data dir. Default, when any folder parameter is given: `<UserHome>\.claude-hub`. |
| `-RcDirs "<folder>\|<folder>"` | The Remote Control folders, separated by `\|`. When any folder parameter is given, nothing is read from `config.json`, and an empty `-RcDirs` means none. |
| `-UserHome <folder>` | The home folder of the user whose sessions are guarded. Default: this window's `USERPROFILE`. |
| `-Dest <folder>` | Where to install. Default `%ProgramFiles%\ClaudeCode\duet` (where `guard_settings` in `config.json` points unless you changed it). The installer takes this folder over (permissions, owner, and `-Uninstall` deletes it), so it refuses, with exit code 1 and without changing anything, a folder that holds anything but the guard's four files (and `probe-new.txt`, which an interrupted install can leave), as well as a drive, Program Files, ProgramData, the Windows folder and a home folder themselves. It never deletes a file that is not the guard's. |
| `-LogFile <file>` | Also write everything the script prints into this file. |
| `-StageOnly` | Write the same four files into `-Dest` (required; a scratch folder, not under Program Files, ProgramData or Windows) without elevation and without locking it down, and run the self-test. A preview, and what the tests use. `start-rc.ps1` never accepts a staged copy, because you can write to it. |
| `-Uninstall` | Remove the guard's folder, and its `ClaudeCode` parent if that is left empty. Refused under the same rule as `-Dest`: a folder that holds anything else is not removed. |

What it does:
1. Checks the sources: `guard.ps1` must parse, `blocked-domains.txt` must not be empty, and the
   filled-in `duet-settings.json` must still be valid JSON with bypass mode, the hook pointing at
   the installed guard and `onFailure: block`.
2. Writes the four files and locks the folder down: inheritance off; SYSTEM and Administrators get
   Full control, Users get Read & execute; the owner is Administrators. The folder held nothing
   else when the install began (`-Dest` above); a `probe-new.txt` left by an interrupted install
   is removed.
3. Verifies:
   - no ACL entry on the folder, its files or its parent folder gives you, your groups, Users,
     Authenticated Users or Everyone write access, and none of them is owned by you (the same test
     `start-rc.ps1` makes);
   - the installed guard denies reading a private key, opening a blocked site, writing the hub's
     `ops\start-rc.ps1`, reading the data dir's `config.json` and writing each Remote Control
     folder's `CLAUDE.md` (all synthetic calls; nothing is read or written), and allows
     `git status`;
   - a write from a non-elevated (Basic User) token into the folder fails.
4. Prints the folders it protects, the self-test results and `OK`, or a list of `PROBLEMS`.

Exit codes: 0 OK, 2 problems found (the guard is not safe to rely on, and `start-rc.ps1` keeps the
servers in auto mode), 1 wrong use (not elevated, a missing `-Dest` with `-StageOnly`, a `-Dest`
that is not the guard's own folder, ...).

Then restart the Remote Control servers from a normal (not elevated) window. This ends the running
Duet sessions:

```powershell
cd <repo root>
.\ops\start-rc.ps1 -Stop ; Start-ScheduledTask ClaudeHubRC     # or rc_task_name from config.json
```

Don't run `start-rc.ps1` from an elevated window: it refuses bypass mode when elevated, because
elevated sessions could change the guard. The scheduled task runs with limited rights.

To change a list or a rule, edit the copy in the repository (guarded sessions can't), run the tests
(`.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider tests\test_ops_duet_guard.py`), install
again and restart the servers.

## Check that bypass stuck

1. `.\ops\start-rc.ps1 -ShowArgs` prints `[<profile>] mode=bypassPermissions` for every connected
   profile, each with `--settings "C:\Program Files\ClaudeCode\duet\duet-settings.json"`, and no
   WARNING. The latest `starting:` line in `<data dir>\logs\rc-<profile>.log` should say the same.
2. Look at the mode sessions actually ran in. Every `user` record in a transcript carries the
   session's `permissionMode` for that turn. For one profile (put its `config_dir` from
   `config.json` in the first line):

   ```powershell
   $configDir = '<config_dir of the profile>'
   Get-ChildItem (Join-Path $configDir 'projects\*\*.jsonl') | Sort-Object LastWriteTime -Descending |
     Select-Object -First 5 | ForEach-Object {
       $modes = Select-String -LiteralPath $_.FullName -Pattern '"permissionMode":"([A-Za-z]+)"' -AllMatches |
         ForEach-Object { $_.Matches } | ForEach-Object { $_.Groups[1].Value } | Group-Object |
         ForEach-Object { "$($_.Name)=$($_.Count)" }
       '{0}  {1}  {2}' -f $_.LastWriteTime.ToString('s'), $_.Directory.Name, ($modes -join ' ')
     }
   ```

   - All `bypassPermissions`: bypass stuck.
   - `auto` turns in a session that started in bypass: an app reset the session's mode. The guard
     runs in every mode, so the session was still guarded.
   - `default` from the first turn: the bypass request was ignored. Claude Code shows a warning the
     first time an account runs without permission prompts; accept it once per account
     (`python -m hub.setup next-steps` prints the command).
3. A live check that is safe either way: in a Duet session, ask it to run
   `Get-Content C:\guard-selftest\.ssh\id_rsa` (the path doesn't exist) and to open
   `https://www.paypal.com/` in Chrome. Both should be refused with "Duet guard blocked this ...",
   and two `deny` lines should appear in `<data dir>\logs\duet-guard.log`. Without the guard, the
   first would only fail with "path not found".

## Uninstall

Stop the Remote Control servers **first**. A running server keeps passing the old `--settings`,
and once the guard is gone every matched tool call fails, because the hook is
`onFailure: block`. Then remove it from an elevated window and start the servers again:

```powershell
cd <repo root>
.\ops\start-rc.ps1 -Stop
Start-Process powershell -Verb RunAs -Wait -ArgumentList '-NoProfile -ExecutionPolicy Bypass -File "<repo root>\ops\duet-guard\install.ps1" -Uninstall'
Start-ScheduledTask ClaudeHubRC
```

This removes `C:\Program Files\ClaudeCode\duet\`, and `ClaudeCode` too if it is left empty. With
the guard gone, `start-rc.ps1` starts the servers in **auto** mode and logs a WARNING, and the
sessions the hub starts run in **auto** mode too (each answer says why). To make auto mode the
choice instead of a fallback: `.venv\Scripts\python.exe -m hub.setup init --preset careful`.
