# The connector (optional)

A second, small server that gives claude.ai, and so Claude Duet, the hub's tools directly, as a
[custom connector](https://claude.com/docs/connectors/custom/remote-mcp). It is off unless you
start it and publish it yourself.

Most people do not need it. The normal way to connect Duet is Remote Control, described in
[DUET.md](DUET.md). Read this page only if you want Duet to read the hub's state or queue work
without going through a session on the PC, and you accept that one endpoint on your PC becomes
reachable from the internet. Read [SECURITY.md](SECURITY.md) first.

## What you take on

- The connector is **public**. claude.ai reaches custom connectors from Anthropic's servers over
  the internet, and only on port 443.
- Its tools can start sessions on your PC. A session can run commands as you.
- The only secret between the internet and those tools is **the hub's passcode**. Choose a long
  one that you use nowhere else before you publish.

## How it works

```
 claude.ai (Anthropic's servers)                         your browser (sign-in window)
        |  MCP calls, discovery, /register, /token              |  /authorize, the passcode form
        v                                                       v
   Tailscale Funnel   https://my-pc.<tailnet>.ts.net   (port 443, public)
        |
        v
   hub.connector   127.0.0.1:8790   (its own process; ops\start-connector.ps1)
        |  own state: connector.db; audit log: logs\connector.jsonl
        |  HTTP only, with the hub's api_token
        v
   Claude Hub   127.0.0.1:8787
```

- `hub\connector\` is separate from the hub. It never opens the hub's database. It calls the
  hub's HTTP API like the command line does, and reads `config.json` only for the token, the
  port and the passcode hash.
- It speaks MCP (Model Context Protocol, the standard way to give Claude tools) over HTTP at
  `/mcp`.
- Behind Funnel, every request arrives from Tailscale on 127.0.0.1 with the real client address
  in a header. The connector uses that address for its checks.

## Who may call what

| Request | Sent by | Protection |
|---|---|---|
| MCP calls (`/mcp`) | Anthropic's servers | address filter, then a valid access token |
| Discovery (`/.well-known/...`) | Anthropic's servers | address filter |
| Client registration (`/register`) | Anthropic's servers | address filter; only claude.ai's callback address is accepted; 30 registrations an hour |
| Sign-in (`/authorize`, the passcode form) | your browser | the hub's passcode; lockouts; 30 requests a minute per address |
| Token exchange and refresh (`/token`), revocation (`/revoke`) | Anthropic's servers | address filter; one-time code that lasts 5 minutes |

- **Address filter.** Only
  [Anthropic's published outgoing ranges](https://platform.claude.com/docs/en/api/ip-addresses)
  are let through (160.79.104.0/21 and 153.61.208.0/20 when this was written). All Anthropic
  customers share those ranges, so the filter keeps scanners out but does not tell your account
  from anyone else's. The passcode does that.
- **Lockouts.** 5 wrong passcodes from one address in 15 minutes lock that address for 15
  minutes. 10 wrong passcodes in an hour lock sign-in for everyone for an hour.
- **Sign-ins ("grants").** One passcode sign-in is one grant. Its access token lasts 1 hour. Its
  refresh token lasts 30 days, is replaced on every use, and the grant ends after 180 days. A
  refresh token that is used twice, more than 2 minutes apart, revokes the whole grant.
- Tokens are random strings and only their hashes are stored. Every new grant, lockout and
  revocation raises an alert in the hub.

## Tools

The same tools a session on the PC has, minus a few: see
[ARCHITECTURE.md](ARCHITECTURE.md#mcp-tools) for what each one does.

- **Dispatch:** `hub_dispatch`, `hub_jobs`, `hub_job_cancel`, `hub_resume`, `hub_restart_bypass`.
- **Read:** `hub_digest`, `hub_alerts`, `hub_sessions`, `hub_search`, `hub_transcript`,
  `hub_board`, `hub_capacity`.
- **Act:** `hub_send`, `hub_ack_alerts`, `hub_task_start`, `hub_task_update`, `hub_task_done`,
  `hub_claim`, `hub_release`.

Not offered here: `hub_start_session` (use `hub_dispatch`), `hub_pauses` and `hub_renew`. Where
a session's tools take `profile`, the connector's take `account`.

The accounts it may start sessions under are those the hub allows (`dispatch: true`), asked
from the hub and kept for 60 seconds; `dispatch_profiles` in `connector.json` can narrow them.
On the coordination board, calls from the connector appear as profile `duet`.

**Limits per grant:** 60 tool calls a minute and 20 dispatches an hour.

**Audit log:** every call is one line in `logs\connector.jsonl`: the grant, the tool, a summary
of the arguments (long text cut, secret-looking values masked), the result or error, the caller's
address and the duration.

## Set it up

You need Tailscale on the PC with Funnel allowed for it. Tailscale's
[Funnel page](https://tailscale.com/kb/1223/funnel) lists what that takes (MagicDNS, HTTPS
certificates and permission in the policy of your tailnet, which is Tailscale's word for your
private network of devices).

1. **Set a strong passcode** if you have not: `.venv\Scripts\python.exe -m hub passcode`.

2. **Start the connector.** The first line registers a scheduled task that runs it when you sign
   in; the second starts it now:

   ```powershell
   powershell -ExecutionPolicy Bypass -File ops\start-connector.ps1 -Register
   Start-ScheduledTask ClaudeHubConnector
   ```

3. **Check its public address.** The first start creates
   `%USERPROFILE%\.claude-hub\connector.json` and fills in `public_url` with your PC's Tailscale
   address, for example `https://my-pc.example-tailnet.ts.net`. See what it found:

   ```powershell
   .venv\Scripts\python.exe -m hub.connector status
   ```

   If Tailscale could not be asked, `public_url` stays empty and the connector refuses to start.
   Then set it by hand in `connector.json` (`tailscale status` shows the name) and start the
   connector again:

   ```powershell
   powershell -ExecutionPolicy Bypass -File ops\start-connector.ps1 -Stop
   Start-ScheduledTask ClaudeHubConnector
   ```

4. **Publish it on port 443.** One Tailscale port is either private to your tailnet or public,
   never both. If the hub's web app already uses port 443 on your tailnet, move it out of the
   way first; it then lives on port 8443:

   ```powershell
   powershell -ExecutionPolicy Bypass -File ops\tailscale-serve.ps1 -Off     # web app off port 443
   powershell -ExecutionPolicy Bypass -File ops\connector-funnel.ps1 -On     # connector public on 443
   powershell -ExecutionPolicy Bypass -File ops\tailscale-serve.ps1          # web app back, now on 8443
   ```

   Add the web app to your phone's home screen again with the new address. `connector-funnel.ps1
   -On` refuses to run if the port serves something else, if the connector does not answer, or if
   `public_url` is not the address the port gives. It never touches other entries.

5. **Add it in claude.ai.** Open the Connectors page, choose **Add**, then **Add custom
   connector**. Enter the address with `/mcp` at the end, for example
   `https://my-pc.example-tailnet.ts.net/mcp`. Keep the sign-in settings it detects. Click **Add**,
   then **Connect**.

6. **Sign in.** A window shows the connector's page. Enter the hub's passcode and allow. The
   window returns to claude.ai and the connector shows as connected.

7. **Check the alert.** The hub shows a "New Claude connector sign-in" alert. Make sure it was
   you.

In a chat or in Duet, turn the connector on from the **+** menu. On the connector's page in
claude.ai you can decide for each tool whether Claude must ask first. Leave the tools that act
(`hub_dispatch`, `hub_send`, ...) on "ask".

## Day to day

```powershell
.venv\Scripts\python.exe -m hub.connector status        # running? sign-ins, lockouts, refused callers, recent calls
.venv\Scripts\python.exe -m hub.connector tokens        # list sign-ins (add --all for ended ones)
.venv\Scripts\python.exe -m hub.connector revoke <id>   # end one sign-in at once
.venv\Scripts\python.exe -m hub.connector revoke-all    # end all of them
.venv\Scripts\python.exe -m hub.connector unlock        # clear passcode lockouts
.venv\Scripts\python.exe -m hub.connector config        # print the settings in use
powershell -ExecutionPolicy Bypass -File ops\connector-funnel.ps1 -Status
```

## Settings

`%USERPROFILE%\.claude-hub\connector.json` is created with defaults on the first start. Edit it
and restart the connector to change something.

| Key | Default | Meaning |
|---|---|---|
| `public_url` | your PC's Tailscale address, found on first start | the public address claude.ai uses, without `/mcp`; the connector does not start without it |
| `port` | `8790` | local port (127.0.0.1 only) |
| `hub_url` | `http://127.0.0.1:<the hub's port>` | where the hub is (the port comes from the hub's `config.json`) |
| `dispatch_profiles` | all the hub allows | narrow the accounts the connector may start sessions under (a list of profile ids) |
| `allowed_ip_ranges` | Anthropic's outgoing ranges | who may reach the tool and token endpoints |
| `allow_loopback` | `true` | let programs on this PC call it directly |
| `redirect_uris` | claude.ai's callback | where a sign-in may return to |
| `tokens` | 1 h access, 30 d refresh, 180 d grant | token lifetimes |
| `rate_limits` | 60 calls a minute, 20 dispatches an hour | per sign-in limits |
| `lockout` | 5 per address in 15 min, 10 overall in 1 h | passcode lockouts |

If Anthropic changes its ranges, update `allowed_ip_ranges` from the page linked above.

## Turning it off

```powershell
powershell -ExecutionPolicy Bypass -File ops\connector-funnel.ps1 -Off        # no longer public
powershell -ExecutionPolicy Bypass -File ops\start-connector.ps1 -Stop        # stop the process
powershell -ExecutionPolicy Bypass -File ops\start-connector.ps1 -Unregister  # remove the scheduled task
.venv\Scripts\python.exe -m hub.connector revoke-all                          # end every sign-in
```

Then remove the connector in claude.ai. To move the web app back to port 443, run
`ops\tailscale-serve.ps1 -Off` and `ops\tailscale-serve.ps1` once more.

## If claude.ai cannot reach it

Work through these:

1. `python -m hub.connector status`: is it running, and does it list refused callers? Refused
   callers from Anthropic would mean the ranges changed.
2. `ops\connector-funnel.ps1 -Status`: is it public, and on port 443? claude.ai does not connect
   on any other port.
3. Is `public_url` exactly the address you entered in claude.ai, without `/mcp`?
4. `logs\connector.jsonl` and `logs\connector.log` for the reason of a refused request.
5. A new Funnel address can take up to 10 minutes to become known on the internet.
