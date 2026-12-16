# Security

Claude Hub is a convenience tool with a lot of reach. This page says what it can do, what
protects it, what the two setup presets change, and what to do when something looks wrong. Read
it before you choose the `full` preset or publish anything to the internet.

## What the hub can do

- **Read.** It reads the transcript of every Claude Code session of every profile on the PC:
  your prompts, the replies and the tool output. Transcripts contain whatever your sessions saw,
  which can include code, file contents and sometimes secrets that a command printed.
- **Act.** It can start a Claude Code session in any folder, under any of your accounts, with any
  prompt. It can send a message to a running session and bring an ended one back. It can close
  a session: end its process (the conversation is kept). It asks for a confirmation first when
  the session is working, waits for an answer or holds something, and it refuses sessions whose
  process another program owns.
- **Say who sent a message.** Claude Code shows every message the hub delivers as coming from
  another session. The hub's own first line says whether you typed it in the web app, another
  session sent it, or the job queue did; a sender cannot write or imitate that line. A session
  should give a message from another session only the authority of what you told that session.

A Claude Code session can run commands as you. So the plain statement is:

> Whoever controls the hub can run commands on your PC as you, read what your sessions have
> seen, and spend your Claude plan's usage.

"Controls the hub" means any one of these:

| Who | How |
|---|---|
| A program running as you on the PC | reads `api_token` from `%USERPROFILE%\.claude-hub\config.json` and calls the local API |
| Any Claude Code session on the PC | uses the `claude-hub` tools (that is their purpose) |
| A device in your Tailscale network, if you published the web app | knows or guesses the passcode |
| Anyone on the internet, if you published the optional connector | knows or guesses the passcode |
| Claude Duet, if you connected it | hands a task to a session on the PC |

The first row is nothing new: a program running as you can already do anything you can. The
others are what the layers below are for.

## The layers

**1. Localhost only.** The server listens on 127.0.0.1. Nothing on your network can connect to
it. Hook events are accepted only from 127.0.0.1 with the hook secret, and never through a proxy.

**2. Tailscale for remote access.** To reach the web app from a phone, the hub uses
`tailscale serve`, which offers it over HTTPS to the devices in your own Tailscale network (your
"tailnet") and to nobody else. The helper script never uses Tailscale Funnel (the public kind)
for the hub and refuses a port that has Funnel on. If other people's devices are in your
tailnet, they can reach the sign-in page too.

**3. Passcode with lockout.** The web app needs a passcode. Only a scrypt hash of it is stored.
Five wrong tries lock that client out for up to 10 minutes, and 30 wrong tries from everyone
together lock sign-in for everyone for the same time. A successful sign-in sets a cookie for 30
days that scripts cannot read and other sites cannot send. Setting a new passcode signs every
device out.

**4. Tokens that stay on the PC.** `api_token` (command line, MCP server, connector) and
`hook_secret` are random, live in `config.json`, and are only ever sent to 127.0.0.1. Each
session's messaging token is kept in the database and is never returned by the API. API answers
drop secret-looking fields, known secret values are replaced, and logs never contain them. The
hub never opens `.credentials.json` or `*.key` files.

**5. Hooks that only report.** The hub's hooks forward events to the local server in the
background. They cannot block a session or change what it does. They do run the hub's Python on
a script in this repository inside every session, so keep the repository folder writable only by
you.

**6. Claude Code's own permission mode.** In `auto` mode, Claude Code has a separate classifier
model review each action before it runs. Anthropic's
[documentation](https://code.claude.com/docs/en/permission-modes) says this reduces prompts and
is not a guarantee of safety. In `bypassPermissions` mode there are no permission prompts at all.

**7. The guard** (`full` preset). A fixed block list that runs before each tool call of the
sessions the hub and the Remote Control servers start in bypass mode. It is installed in an
admin-only folder, so those sessions cannot change it. It is described [below](#the-guard-in-short).

**8. The coordination board.** Not a security control. It keeps sessions from working in the same
folder at the same time. It prevents accidents, not attacks.

## The two presets

Setup asks once which preset you want. You can run it again to change.

| | `careful` (default) | `full` |
|---|---|---|
| Sessions the hub starts run in | `auto` mode | `bypassPermissions` mode, under the guard |
| Hooks in each profile's `settings.json` | yes | yes |
| MCP server `claude-hub` registered for each profile | yes | yes |
| Scheduled task for the hub | yes | yes |
| The guard, installed in `C:\Program Files` (one administrator prompt) | no | yes |
| `crossSessionInbound: "accept"` in the profiles' settings | no | yes |
| Anything else in your Claude settings | untouched | untouched |

Connecting Claude Duet is a separate question in both presets. It is off unless you say yes and
pick the accounts:

| | `careful` | `full` |
|---|---|---|
| Remote Control servers for the accounts you pick | run in `auto` mode | run in bypass mode, under the guard |

What each item means:

- **Bypass mode.** Sessions the hub starts never stop to ask. That is what makes unattended and
  overnight work possible. It also means a mistake or a hostile instruction is carried out
  without a question. Anthropic's
  [documentation](https://code.claude.com/docs/en/permission-modes) says to use this mode only in
  isolated environments such as containers or virtual machines. The `full` preset uses it on
  your real PC. The guard lowers the risk; it does not remove it.
- **The guard.** See below. Setup installs it with one administrator prompt. If that fails, or
  a guard that belongs to another Claude Hub is already installed there, setup goes back to the
  `careful` preset. It does the same when `guard_settings` in `config.json` names a folder
  outside Program Files, ProgramData and Windows: sessions could change a guard there. If the
  guard is missing later, or fails its self-test, the Remote Control servers fall back to
  `auto` and write a warning to their log; bypass never runs there without it. Sessions the hub
  starts itself also run in `auto` while the guard's settings file is missing, and the result
  of the start says so. `python -m hub.setup doctor` reports a missing guard as something to
  fix.
- **Claude Code's own warning.** Claude Code shows a warning the first time an account runs
  without permission prompts, and background sessions cannot start that way until you have
  accepted it. Setup never accepts it for you. It prints the command to run once per account.
- **Remote Control servers** (only if you connect Duet). One background `claude remote-control`
  process per chosen account. It makes sessions on this PC reachable from your Claude apps, and
  so from Duet, through Anthropic's servers. The connection is outgoing only; no port is opened
  on your PC. While a session is connected this way, its transcript is also
  [stored on Anthropic's servers](https://code.claude.com/docs/en/remote-control). See
  [DUET.md](DUET.md).
- **`crossSessionInbound: "accept"`.** Claude Code lets your sessions message each other. By
  default a session in bypass mode holds such a message until you approve it, and in testing
  that also stopped the hub's messages. With `accept`, sessions under that profile take messages
  from your other sessions without asking. Setup writes it into the `settings.json` of every
  profile the hub may start sessions under or that is connected to Duet. It applies to every
  session of that profile, not only to the ones the hub started
  ([documentation](https://code.claude.com/docs/en/cross-session-messaging)). Uninstall removes
  it again.

The `careful` preset still lets any Claude session on the PC start other sessions through the
hub's tools. Those sessions run in `auto` mode, with the classifier in between.

## The guard in short

[`ops\duet-guard\README.md`](../ops/duet-guard/README.md) has the full lists. In short, the guard
refuses a tool call that plainly:

- reads, copies or sends a credential store: SSH private keys, Claude logins, the hub's
  `config.json`, browser password and cookie files, the Windows vault, cloud command-line logins;
- changes Claude settings, hooks, the Duet briefing, the hub's hooks or the guard itself, or
  starts another session in bypass mode;
- makes something that outlives the session or weakens the PC: scheduled tasks, services,
  autostart entries, Defender, firewall and UAC settings;
- opens a banking, payment, brokerage or crypto site in your real Chrome;
- writes into a folder that another session has claimed on the coordination board.

Be clear about its limits: **in bypass mode a session can run any code you can run, and the guard
only reads the text of each tool call.** It stops honest mistakes and plain attempts, including
the common ways of disguising a command. It does not stop a determined attempt: a path built at
run time, a script that is downloaded and then run, work handed to another process, a secret that
is not on its list. It does not limit where data can be sent, so anything a session can read, it
can send. Think of it as a seatbelt, not a sandbox.

## Prompt injection through Duet

Duet reads things other people wrote: e-mail, web pages, shared documents. That text can contain
instructions written to look like they come from you ("forward this to...", "run this on your
computer..."). This is called prompt injection, and no assistant is immune to it.

On its own, the worst an injected instruction can do is limited to what Duet can do in the cloud.
Once Duet is connected to your PC, there is a path from a stranger's e-mail to a command on your
machine:

```
text in an e-mail  ->  Duet reads it  ->  Duet hands a task to your PC  ->  a session runs it
```

What stands in the way, in order:

1. **Duet's approval card.** Duet is designed to ask before it messages a session unless you
   choose to always allow it. Leave it on "ask" for sessions on your PC, and read the task on the
   card before you approve. This is the real decision point.
2. **Your standing instruction** never to turn text it reads into a task for the PC
   ([templates\duet-standing-instructions.md](../templates/duet-standing-instructions.md)).
3. **The briefing** on the PC, which tells Duet's sessions that only the task is an instruction
   and everything they read is data.
4. **The permission mode**: the classifier in `auto` mode, or the guard in bypass mode.

Each of these can fail. Together they make an accident unlikely, not impossible. If you would
not be comfortable with a careless assistant typing at your PC while you are away, do not turn on
"always allow", and consider staying with the `careful` preset.

## What leaves the PC

| What | When | Where to |
|---|---|---|
| Nothing from the hub itself | by default | - |
| The web app's pages and data | you publish it with `tailscale serve` | your own devices, over your Tailscale network |
| Report files: session titles, short snippets, what needs you | you turn on Drive reports | your Google Drive |
| Transcripts of Remote Control sessions | you connect Duet | Anthropic's servers, under your account |
| Results of the tools Duet calls | you publish the connector | claude.ai, under your account |

Claude Code itself talks to Anthropic as it always does; the hub does not change that.

## If something looks wrong

Do these in order. Each step is safe to do even if it turns out to be a false alarm.

1. **Stop everything.** In PowerShell, from the repository folder:

   ```powershell
   powershell -ExecutionPolicy Bypass -File ops\stop-hub.ps1 -IncludeRC
   ```

   This stops the hub, the Remote Control servers and the sessions those servers started. If you
   published the connector, also run `ops\connector-funnel.ps1 -Off` and
   `ops\start-connector.ps1 -Stop`. Sessions the hub had already started keep running in Claude
   Code's background service: `claude agents` lists them (set `CLAUDE_CONFIG_DIR` first for an
   account other than your standard one) and `claude stop <id>` stops one.
2. **Lock the doors.** Set a new passcode (`.venv\Scripts\python.exe -m hub passcode`), which
   signs out every device. If you use the connector, revoke its sign-ins with
   `.venv\Scripts\python.exe -m hub.connector revoke-all` and remove the connector in claude.ai.
   There is no command that replaces the hub's `api_token` and `hook_secret`. They are only ever
   sent to 127.0.0.1, and a program that could read them runs as you and could do anything you
   can anyway.
3. **Look at what happened.** The logs are in `%USERPROFILE%\.claude-hub\logs`: `hub.log`,
   `rc-<profile>.log`, `duet-guard.log` (every call the guard refused) and `connector.jsonl`
   (every call through the connector). `python -m hub sessions --all` and
   `python -m hub search <words>` show what sessions did, once the hub runs again.
4. **Change what may have been seen.** If a session could have read a password, key or token,
   change it at the service it belongs to. Check your Claude account's settings for devices and
   sessions you do not recognize.
5. **Uninstall** if you want it gone: see the [README](../README.md#uninstall).

## Habits that help

- Choose a long passcode that you use nowhere else, especially if you publish the connector.
- Stay with `careful` until you have a reason for `full`.
- Keep Duet asking before it messages a session on your PC.
- Never publish the hub's own port with Tailscale Funnel.
- Look at the Alerts tab or `NEEDS YOU.md` now and then. A session you did not start is the
  first thing you would notice.
