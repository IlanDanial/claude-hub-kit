<#
.SYNOPSIS
  Publish the Claude Hub on this PC's tailnet name with `tailscale serve` (HTTPS,
  tailnet-only), or take it down again with -Off. NEVER uses `tailscale funnel`.

.DESCRIPTION
  Runs `tailscale serve --bg --https=<port> http://127.0.0.1:<hub port>` (the hub port comes
  from config.json; the PC's name is asked from Tailscale).
  It reads `tailscale serve status --json` first and never clobbers an existing config:
  if HTTPS 443 is already used by something else it uses 8443 (then 10443), and if the hub
  is already served it changes nothing. Refuses to touch a port that has Funnel enabled.

  It prints the address to open on the phone: https://<this PC's tailnet name>[:port]

.PARAMETER DryRun
  Print the tailscale command that would run; run nothing (tailscale is not even asked).

.EXAMPLE
  .\tailscale-serve.ps1          # publish (443, or the first free fallback port)
  .\tailscale-serve.ps1 -Status
  .\tailscale-serve.ps1 -Off     # remove only the hub's serve entry
#>
[CmdletBinding()]
param(
    [string]$Target = '',   # default: http://127.0.0.1:<port from config.json>
    [int[]]$Ports = @(443, 8443, 10443),
    [string]$HubDir = '',
    [switch]$Off,
    [switch]$Status,
    [switch]$Force,   # publish even if the hub is not answering yet
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'hub-common.ps1')
$hub = Get-HubSettings -DataDir $HubDir
if (-not $Target) { $Target = $hub.HubUrl }

if ($DryRun) {
    if ($Off) { Write-Output "DRY RUN: would run  tailscale serve --https=<port> off  for the port that serves $Target (if any)." }
    elseif ($Status) { Write-Output 'DRY RUN: would run  tailscale serve status' }
    else {
        Write-Output "DRY RUN: would run  tailscale serve --bg --yes --https=$($Ports[0]) $Target"
        Write-Output "  (tailnet only, never Funnel; the next free port of $($Ports -join ', ') if $($Ports[0]) is taken; nothing if the hub is already served)"
    }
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
            $port = [int]($hp.Name.Split(':')[-1])
            $targets = @()
            foreach ($h in $hp.Value.Handlers.PSObject.Properties) { if ($h.Value.Proxy) { $targets += $h.Value.Proxy } }
            $map[$port] = $targets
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
function Test-Funnel($cfg, [int]$port) {
    if (-not $cfg -or -not $cfg.AllowFunnel) { return $false }
    foreach ($p in $cfg.AllowFunnel.PSObject.Properties) { if ($p.Value -and $p.Name.EndsWith(":$port")) { return $true } }
    return $false
}
function Test-Hub {
    try { Invoke-RestMethod -Uri "$Target/api/health" -TimeoutSec 3 | Out-Null; return $true } catch { return $false }
}

$cfg = Get-ServeConfig
$web = Get-WebTargets $cfg
$norm = $Target.TrimEnd('/')
$ours = @($web.Keys | Where-Object { $web[$_] | Where-Object { $_.TrimEnd('/') -eq $norm } })
$dns = Get-DnsName

if ($Status) {
    & $ts serve status
    if ($ours.Count) { foreach ($p in $ours) { Write-Output ("Hub is served at https://{0}{1}" -f $dns, $(if ($p -eq 443) { '' } else { ":$p" })) } }
    else { Write-Output 'Hub is not served.' }
    return
}

if ($Off) {
    if (-not $ours.Count) { Write-Output 'Hub is not served; nothing to remove.'; return }
    foreach ($p in $ours) {
        & $ts serve --https=$p off
        if ($LASTEXITCODE -ne 0) { throw "tailscale serve --https=$p off failed ($LASTEXITCODE)" }
        Write-Output "Removed the hub from HTTPS port $p."
    }
    return
}

if ($ours.Count) {
    foreach ($p in $ours) {
        if (Test-Funnel $cfg $p) { Write-Warning "Funnel is ON for port $p (public internet). Turn it off: tailscale funnel --https=$p off" }
        Write-Output ("Already served: https://{0}{1} -> {2}" -f $dns, $(if ($p -eq 443) { '' } else { ":$p" }), $Target)
    }
    return
}

if (-not $Force -and -not (Test-Hub)) {
    throw "The hub is not answering at $Target/api/health. Start it first (Start-ScheduledTask $($hub.TaskName)) or pass -Force."
}

$used = Get-UsedPorts $cfg
$port = $Ports | Where-Object { -not $used.ContainsKey($_) } | Select-Object -First 1
if (-not $port) { throw "All candidate HTTPS ports ($($Ports -join ', ')) are already used by other serve configs." }
if ($port -ne 443) { Write-Output "HTTPS 443 is already in use by another serve config; using $port." }

# serve (tailnet only). Never `funnel`.
& $ts serve --bg --yes "--https=$port" $Target
if ($LASTEXITCODE -ne 0) { throw "tailscale serve failed ($LASTEXITCODE)" }
$after = Get-ServeConfig
if (Test-Funnel $after $port) { Write-Warning "Funnel is ON for port $port; this should never happen. Run: tailscale funnel --https=$port off" }
Write-Output ("Serving https://{0}{1} -> {2} (tailnet only)" -f $dns, $(if ($port -eq 443) { '' } else { ":$port" }), $Target)
