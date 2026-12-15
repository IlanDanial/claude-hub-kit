<#
.SYNOPSIS
  Publish the Claude Hub connector (127.0.0.1:<connector port>) to the internet with Tailscale
  Funnel so claude.ai can reach it (-On), take it down (-Off), or show the state (-Status).

.DESCRIPTION
  claude.ai connects to custom connectors from Anthropic's servers over the public internet and
  ONLY on port 443 ("Claude can't connect to a URL that specifies another port (for example,
  https://example.com:8443/mcp)": support.claude.com/en/articles/11175166). Tailscale Funnel can
  listen on 443, 8443 or 10000, and one port is either tailnet-only (serve) or public (funnel),
  never both. So the connector needs 443, and HTTPS 443 may already carry the hub's tailnet-only
  web page (ops\tailscale-serve.ps1).

  This script NEVER touches another serve/funnel entry: -On refuses a port that serves anything
  else, and -Off removes only the port that proxies to the connector. To give 443 to the connector
  and keep the hub's page tailnet-only on 8443:
      ops\tailscale-serve.ps1 -Off              # hub page off 443
      ops\connector-funnel.ps1 -On              # connector public on 443
      ops\tailscale-serve.ps1                   # hub page back, tailnet-only, picks 8443
  The hub's page is then https://<this PC's tailnet name>:8443 (re-add the phone shortcut).

  -On also checks that the connector answers and that connector.json's public_url is the URL the
  port gives (OAuth discovery advertises it; it must equal the URL entered in claude.ai).

  The connector's port and public_url come from <data dir>\connector.json, the hub's port and
  the task name from config.json, the PC's name from Tailscale.

.EXAMPLE
  .\connector-funnel.ps1 -Status
  .\connector-funnel.ps1 -On                 # Funnel 443 -> the connector
  .\connector-funnel.ps1 -On -Port 8443 -Force   # possible, but claude.ai won't connect on 8443
  .\connector-funnel.ps1 -Off
#>
[CmdletBinding()]
param(
    [switch]$On,
    [switch]$Off,
    [switch]$Status,
    [int]$Port = 443,
    [string]$Target = '',            # default: http://127.0.0.1:<port from connector.json, 8790 unless set>
    [string]$ConnectorConfig = '',   # default: <data dir>\connector.json
    [string]$HubDir = '',
    [switch]$Force,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'hub-common.ps1')
$hub = Get-HubSettings -DataDir $HubDir
$conn = Get-HubConnectorSettings $hub $ConnectorConfig
$ConnectorConfig = $conn.ConfigPath
if (-not $Target) { $Target = $conn.Target }
if (-not ($On -or $Off -or $Status)) { $Status = $true }

if ($DryRun) {
    if ($On) { Write-Output "DRY RUN: would run  tailscale funnel --bg --yes --https=$Port $Target  (PUBLIC: reachable from the internet)" }
    elseif ($Off) { Write-Output "DRY RUN: would run  tailscale funnel --https=<port> off  for the port that proxies to $Target (if any)." }
    else { Write-Output 'DRY RUN: would run  tailscale funnel status' }
    return
}

$ts = Find-HubTailscale

function Get-ServeConfig {
    $raw = (& $ts serve status --json 2>$null) -join "`n"
    if (-not $raw -or -not $raw.Trim()) { return $null }
    return $raw | ConvertFrom-Json
}
function Get-DnsName {
    $st = (& $ts status --json 2>$null) -join "`n" | ConvertFrom-Json
    return ($st.Self.DNSName).TrimEnd('.')
}
# Map: https port -> list of proxy targets, from the serve config's Web section ("host:port" keys).
function Get-WebTargets($cfg) {
    $map = @{}
    if ($cfg -and $cfg.Web) {
        foreach ($hp in $cfg.Web.PSObject.Properties) {
            $p = [int]($hp.Name.Split(':')[-1])
            $targets = @()
            foreach ($h in $hp.Value.Handlers.PSObject.Properties) { if ($h.Value.Proxy) { $targets += $h.Value.Proxy } else { $targets += '(non-proxy handler)' } }
            $map[$p] = $targets
        }
    }
    return $map
}
function Get-UsedPorts($cfg) {
    $used = @{}
    if ($cfg -and $cfg.TCP) { foreach ($p in $cfg.TCP.PSObject.Properties) { $used[[int]$p.Name] = $true } }
    if ($cfg -and $cfg.Web) { foreach ($hp in $cfg.Web.PSObject.Properties) { $used[[int]($hp.Name.Split(':')[-1])] = $true } }
    return $used
}
function Test-Funnel($cfg, [int]$p) {
    if (-not $cfg -or -not $cfg.AllowFunnel) { return $false }
    foreach ($f in $cfg.AllowFunnel.PSObject.Properties) { if ($f.Value -and $f.Name.EndsWith(":$p")) { return $true } }
    return $false
}
function Get-Fingerprint($cfg, [int]$except) {
    # Everything in the serve config except the connector's own port, to prove we left it alone.
    $parts = @()
    $web = Get-WebTargets $cfg
    foreach ($k in ($web.Keys | Sort-Object)) { if ($k -ne $except) { $parts += "$k=$($web[$k] -join ',')|funnel=$(Test-Funnel $cfg $k)" } }
    if ($cfg -and $cfg.TCP) { foreach ($p in $cfg.TCP.PSObject.Properties) { if ([int]$p.Name -ne $except) { $parts += "tcp$($p.Name)" } } }
    return ($parts -join ';')
}
function Get-PublicUrl([string]$dns, [int]$p) { if ($p -eq 443) { "https://$dns" } else { "https://${dns}:$p" } }
function Test-Connector {
    try { $h = Invoke-RestMethod -Uri "$Target/healthz" -TimeoutSec 3; return $h } catch { return $null }
}

$cfg = Get-ServeConfig
$web = Get-WebTargets $cfg
$norm = $Target.TrimEnd('/')
$ours = @($web.Keys | Where-Object { $web[$_] | Where-Object { $_.TrimEnd('/') -eq $norm } })
$dns = Get-DnsName
$startHint = "Start-ScheduledTask $($hub.ConnectorTaskName), or ops\start-connector.ps1"

if ($Status) {
    & $ts funnel status
    if ($ours.Count) {
        foreach ($p in $ours) {
            $pub = Test-Funnel $cfg $p
            Write-Output ("Connector is published on port {0} ({1}): MCP URL {2}/mcp" -f $p, $(if ($pub) { 'PUBLIC via Funnel' } else { 'tailnet only, NOT reachable by claude.ai' }), (Get-PublicUrl $dns $p))
            if ($p -ne 443) { Write-Warning "claude.ai only connects on port 443; port $p will not work as a custom connector." }
        }
    } else { Write-Output 'Connector is not published.' }
    $h = Test-Connector
    Write-Output ("Connector process: {0}" -f $(if ($h) { "running, public_url $($h.public_url)" } else { "not answering at $Target" }))
    foreach ($k in ($web.Keys | Sort-Object)) {
        if ($ours -notcontains $k) { Write-Output ("Port {0}: {1} ({2})" -f $k, ($web[$k] -join ', '), $(if (Test-Funnel $cfg $k) { 'public' } else { 'tailnet only' })) }
    }
    return
}

if ($Off) {
    if (-not $ours.Count) { Write-Output 'Connector is not published; nothing to remove.'; return }
    $before = Get-Fingerprint $cfg -1
    foreach ($p in $ours) {
        $others = @($web[$p] | Where-Object { $_.TrimEnd('/') -ne $norm })
        if ($others.Count) { throw "Port $p also serves $($others -join ', '); remove the connector's handler by hand (tailscale serve status)." }
        & $ts funnel "--https=$p" off
        if ($LASTEXITCODE -ne 0) { throw "tailscale funnel --https=$p off failed ($LASTEXITCODE)" }
        Write-Output "Removed the connector from HTTPS port $p (Funnel off)."
    }
    $after = Get-ServeConfig
    $keep = ($before -split ';' | Where-Object { $_ -and ($ours -notcontains [int]($_.Split('=')[0])) }) -join ';'
    if ((Get-Fingerprint $after -1) -ne $keep) { Write-Warning 'Other serve entries changed unexpectedly; check: tailscale serve status' }
    return
}

# -On
if (@(443, 8443, 10000) -notcontains $Port) { throw "Funnel only listens on 443, 8443 or 10000." }
if ($Port -ne 443 -and -not $Force) {
    throw "claude.ai only connects to custom connectors on port 443 (support.claude.com/en/articles/11175166); port $Port would publish the connector without claude.ai being able to use it. Pass -Force to do it anyway."
}
if ($ours.Count) {
    foreach ($p in $ours) {
        Write-Output ("Already published on port {0} ({1}): {2}/mcp" -f $p, $(if (Test-Funnel $cfg $p) { 'Funnel on' } else { 'tailnet only' }), (Get-PublicUrl $dns $p))
    }
    return
}
$used = Get-UsedPorts $cfg
if ($used.ContainsKey($Port)) {
    $what = if ($web.ContainsKey($Port)) { $web[$Port] -join ', ' } else { 'a TCP forwarder' }
    $msg = "HTTPS port $Port is already used by $what$(if (Test-Funnel $cfg $Port) { ' (public)' } else { ' (tailnet only)' }); refusing to touch it."
    if ($Port -eq 443 -and $web.ContainsKey(443) -and ($web[443] -join ',') -match [regex]::Escape("127.0.0.1:$($hub.Port)")) {
        $msg += " That is the hub's web page. To move it to 8443 and give 443 to the connector: ops\tailscale-serve.ps1 -Off; ops\connector-funnel.ps1 -On; ops\tailscale-serve.ps1"
    }
    throw $msg
}
$want = Get-PublicUrl $dns $Port
$have = $conn.PublicUrl
if ($have -ne $want) {
    $now = "is '$have'"
    if (-not $have) { $now = 'is not set' }
    throw "connector.json public_url $now but this would publish '$want'. Set public_url to '$want' in $ConnectorConfig and restart the connector (ops\start-connector.ps1 -Stop; $startHint), then run -On again."
}
$h = Test-Connector
if (-not $h -and -not $Force) { throw "The connector is not answering at $Target/healthz. Start it first ($startHint) or pass -Force." }
if ($h -and $h.public_url -ne $want) { throw "The running connector advertises $($h.public_url), not $want. Restart it after editing connector.json." }

$before = Get-Fingerprint $cfg $Port
& $ts funnel --bg --yes "--https=$Port" $Target
if ($LASTEXITCODE -ne 0) { throw "tailscale funnel failed ($LASTEXITCODE)" }
$after = Get-ServeConfig
if (-not (Test-Funnel $after $Port)) { Write-Warning "Funnel does not show as on for port $Port; check: tailscale funnel status" }
if ((Get-Fingerprint $after $Port) -ne $before) { Write-Warning 'Other serve entries changed unexpectedly; check: tailscale serve status' }
Write-Output "Published (PUBLIC via Funnel): $want -> $Target"
Write-Output "In claude.ai add the custom connector URL: $want/mcp"
