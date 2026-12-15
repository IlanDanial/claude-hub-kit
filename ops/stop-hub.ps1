<#
.SYNOPSIS
  Stop the Claude Hub: graceful shutdown through the local API, then make sure this hub's
  supervisor (start-hub.ps1) and server process are gone.

.DESCRIPTION
  1. Drops a stop flag so the supervisor won't restart the hub.
  2. Asks what listens on the hub's port what it is (GET /api/health, which needs no token). Only
     a Claude Hub then gets POST /api/admin/shutdown with the bearer api_token (lets DuckDB close
     cleanly). Another program on that port is left alone and never sees the token.
  3. After up to 15 s, ends what is left: the processes this data dir's supervisor started
     (found by the log file they write to), and a `python -m hub serve` on this hub's port that
     accepted the shutdown request (it knew this data dir's token) but did not exit. A hub that
     refuses the token belongs to another data dir and is never touched.
  4. Waits for the supervisor to leave.
  Only this hub is touched (the one of -HubDir / %CLAUDE_HUB_DATA_DIR% / %USERPROFILE%\.claude-hub);
  another checkout or a trial hub with its own data dir keeps running.
  A data dir without config.json has no hub: then no port is asked at all (not the standard one
  either, which may be another hub's), and only steps 1, 3 (by log file) and 4 run.
  The hub's scheduled task stays registered; it starts the hub again at next logon
  (or now: Start-ScheduledTask <its name>, ClaudeHub unless config.json names another).

.PARAMETER IncludeRC
  Also stop the Remote Control servers (same as ops\start-rc.ps1 -Stop).
.PARAMETER DryRun
  Only say what would be stopped.
#>
[CmdletBinding()]
param(
    [string]$HubDir = '',
    [int]$Port = 0,
    [switch]$IncludeRC,
    [switch]$DryRun
)

$ErrorActionPreference = 'Continue'
. (Join-Path $PSScriptRoot 'hub-common.ps1')
$hub = Get-HubSettings -DataDir $HubDir
if (-not $Port) { $Port = $hub.Port }
$hubLog = Join-Path $hub.LogDir 'hub.log'
$stopFlag = Join-Path $hub.DataDir 'hub.stop'
$mutexName = Get-HubMutexName $hub 'Hub'
# Without config.json no hub was set up for this data dir: no port is its own, so none is asked.
$haveConfig = Test-Path -LiteralPath $hub.ConfigPath -PathType Leaf
$noConfig = "config.json in $($hub.DataDir): no hub is set up for this data dir, so there is nothing to stop on any port."

if ($DryRun) {
    if ($haveConfig) {
        Write-Output "DRY RUN: would stop the hub on 127.0.0.1:$Port (data dir $($hub.DataDir)):"
        Write-Output '  ask it to shut down, end what is left of it, wait for its supervisor (ops\start-hub.ps1) to leave.'
        Write-Output "  The scheduled task $($hub.TaskName) stays registered."
    } else {
        Write-Output "DRY RUN: no $noConfig"
    }
    if ($IncludeRC) { & (Join-Path $PSScriptRoot 'start-rc.ps1') -Stop -DryRun -HubDir $hub.DataDir }
    return
}

function Test-HubHealth([int]$p) {
    # True when what listens on the port answers GET /api/health as a Claude Hub does. The
    # request carries no token.
    try {
        $h = Invoke-RestMethod -Method Get -Uri "http://127.0.0.1:$p/api/health" -TimeoutSec 5
        return [bool]($h -and $h.ok -eq $true -and $h.service -eq 'claude-hub')
    } catch {}
    return $false
}

function Get-PortOwner([int]$p) {
    # The `python -m hub serve` process listening on the port, if that is what listens there.
    try {
        $conn = Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction Stop | Select-Object -First 1
        if (-not $conn) { return $null }
        $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$($conn.OwningProcess)"
        if ($proc -and $proc.CommandLine -match '-m\s+hub\s+serve') { return $proc }
    } catch {}
    return $null
}

if (Test-Path -LiteralPath $hub.DataDir) { New-Item -ItemType File -Force -Path $stopFlag | Out-Null }

# 1) graceful. The request carries this data dir's api_token, so it only goes to a Claude Hub
#    (asked first, without the token). A hub that accepts it is this hub; one that refuses it
#    (401/403) belongs to another data dir and is left alone, like any other program on the port.
$accepted = $false
$foreign = $false
$listening = [bool]($haveConfig -and (Test-HubPort $Port))
$notHub = [bool]($listening -and -not (Test-HubHealth $Port))
if ($notHub) {
    Write-Output "What listens on 127.0.0.1:$Port is not a Claude Hub (it does not answer /api/health as one): it is left alone, and this data dir's token was not sent to it."
} elseif ($listening -and $hub.ApiToken) {
    try {
        Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:$Port/api/admin/shutdown" `
            -Headers @{ Authorization = "Bearer $($hub.ApiToken)" } -TimeoutSec 5 | Out-Null
        $accepted = $true
        Write-Output 'Asked the hub to shut down.'
    } catch {
        $code = 0
        try { $code = [int]$_.Exception.Response.StatusCode } catch {}
        if ($code -eq 401 -or $code -eq 403) {
            $foreign = $true
            Write-Output "The hub on 127.0.0.1:$Port did not accept this data dir's token: it is another hub, left alone."
        } else {
            Write-Output "Graceful shutdown request failed ($($_.Exception.Message)); ending the process instead."
        }
    }
    if ($accepted) {
        $deadline = (Get-Date).AddSeconds(15)
        while ((Get-Date) -lt $deadline -and (Test-HubPort $Port)) { Start-Sleep -Milliseconds 500 }
    }
}

# 2) end whatever is left of this hub: what this data dir's supervisor started (found by the log
#    file it writes to), and a hub that accepted this data dir's token but did not exit.
$left = @(Get-HubWrapperProcs $hubLog)
foreach ($p in $left) { Stop-HubTree $p.ProcessId }
$owner = $null
if ($accepted) { $owner = Get-PortOwner $Port }
if ($owner) { Stop-Process -Id $owner.ProcessId -Force -ErrorAction SilentlyContinue }
$n = $left.Count
if ($owner) { $n++ }
if ($n) { Write-Output "Ended $n leftover hub process(es)." }

# 3) the supervisor sees the stop flag as soon as the hub is gone
if (-not (Wait-HubMutexFree $mutexName 10)) {
    $sup = @(Get-HubScriptProcs (Join-Path $PSScriptRoot 'start-hub.ps1') $hub)
    foreach ($p in $sup) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
    if ($sup.Count) { Write-Output "Stopped $($sup.Count) supervisor process(es)." }
    if (-not (Wait-HubMutexFree $mutexName 3)) { Write-Output 'WARNING: a hub supervisor for this data dir is still running.' }
}
Remove-Item -LiteralPath $stopFlag -ErrorAction SilentlyContinue

if ($IncludeRC) { & (Join-Path $PSScriptRoot 'start-rc.ps1') -Stop -HubDir $hub.DataDir }

if (-not $haveConfig) { Write-Output "No $noConfig Nothing was contacted." }
elseif ($foreign) { Write-Output "Nothing of this data dir's hub is running; 127.0.0.1:$Port belongs to another hub." }
elseif (-not (Test-HubPort $Port)) { Write-Output 'Claude Hub is stopped.' }
elseif ($notHub) { Write-Output "Nothing of this data dir's hub is running; 127.0.0.1:$Port belongs to another program." }
else { Write-Output "WARNING: something still listens on 127.0.0.1:$Port." }
