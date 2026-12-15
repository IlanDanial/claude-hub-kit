<#
.SYNOPSIS
  Supervise the Claude Hub server: run `python -m hub serve` hidden, restart it if it
  exits, with exponential backoff (5 s doubling to 5 min; reset after 10 min of uptime).

.DESCRIPTION
  Started at logon by the hub's scheduled task (see ops\register-tasks.ps1) through
  `conhost.exe --headless`, so no window ever shows. Runs itself and the hub at
  BelowNormal priority. Only one supervisor runs per data dir (named mutex).

  The port comes from config.json in the data dir (default 8787); the data dir is -HubDir,
  else %CLAUDE_HUB_DATA_DIR%, else %USERPROFILE%\.claude-hub.

  Logs (<data dir>\logs):
    hub.log         stdout/stderr of the hub (rotated at 10 MB to hub.log.1)
    supervisor.log  starts, exits, backoff

  Stop with ops\stop-hub.ps1.

.PARAMETER Once
  Run the hub once, without the restart loop.
.PARAMETER Port
  Listen on this port instead of the one in config.json.
#>
[CmdletBinding()]
param(
    [string]$Root = '',   # default: the folder above this script
    [string]$HubDir = '',
    [int]$Port = 0,
    [int]$MaxBackoffSeconds = 300,
    [switch]$Once
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'hub-common.ps1')
$hub = Get-HubSettings -DataDir $HubDir -Root $Root
$Root = $hub.Root
$python = $hub.Python
$serveArgs = '-m hub serve'
if ($Port) { $serveArgs = "-m hub serve --port $Port" } else { $Port = $hub.Port }
$logDir = $hub.LogDir
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$hubLog = Join-Path $logDir 'hub.log'
$supLog = Join-Path $logDir 'supervisor.log'
$stopFlag = Join-Path $hub.DataDir 'hub.stop'

function Write-Sup([string]$msg) { Write-HubLog $supLog $msg }

if (-not (Test-Path -LiteralPath $python)) { Write-Sup "venv python not found at $python; exiting (run setup.ps1)"; exit 1 }

$created = $false
$mutex = New-Object System.Threading.Mutex($true, (Get-HubMutexName $hub 'Hub'), [ref]$created)
if (-not $created) { Write-Sup 'another supervisor is already running; exiting'; exit 0 }

try { (Get-Process -Id $PID).PriorityClass = 'BelowNormal' } catch {}   # children inherit it
Remove-Item -LiteralPath $stopFlag -ErrorAction SilentlyContinue
Write-Sup "supervisor started (root $Root, data dir $($hub.DataDir), port $Port)"

$backoff = 5
try {
    while ($true) {
        if (Test-Path -LiteralPath $stopFlag) { Write-Sup 'stop flag found; exiting'; break }
        Invoke-HubRotate $hubLog; Invoke-HubRotate $supLog
        if (Test-HubPort $Port) {
            # Something (a hub started by hand?) already owns the port: don't crash-loop, just wait.
            Write-Sup "port $Port already in use; checking again in 60 s"
            if ($Once) { break }
            for ($i = 0; $i -lt 60 -and -not (Test-Path -LiteralPath $stopFlag); $i++) { Start-Sleep -Seconds 1 }
            continue
        }
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = Join-Path $env:SystemRoot 'System32\cmd.exe'
        $psi.Arguments = "/d /s /c `"`"$python`" $serveArgs >> `"$hubLog`" 2>&1`""
        $psi.WorkingDirectory = $Root
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        # The hub starts `claude` itself, so it must not carry a parent session's variables.
        Clear-HubChildEnv $psi.EnvironmentVariables
        $psi.EnvironmentVariables['CLAUDE_HUB_DATA_DIR'] = $hub.DataDir
        $psi.EnvironmentVariables['PYTHONUNBUFFERED'] = '1'
        $psi.EnvironmentVariables['PYTHONIOENCODING'] = 'utf-8'
        $started = Get-Date
        $proc = [System.Diagnostics.Process]::Start($psi)
        Write-Sup "hub started (cmd pid $($proc.Id))"
        $proc.WaitForExit()
        $ran = [int]((Get-Date) - $started).TotalSeconds
        Write-Sup "hub exited with code $($proc.ExitCode) after $ran s"
        if ($Once) { break }
        if (Test-Path -LiteralPath $stopFlag) { Write-Sup 'stop flag found; exiting'; break }
        if ($ran -ge 600) { $backoff = 5 }
        Write-Sup "restarting in $backoff s"
        for ($i = 0; $i -lt $backoff -and -not (Test-Path -LiteralPath $stopFlag); $i++) { Start-Sleep -Seconds 1 }
        $backoff = [Math]::Min($backoff * 2, $MaxBackoffSeconds)
    }
} finally {
    Remove-Item -LiteralPath $stopFlag -ErrorAction SilentlyContinue
    try { $mutex.ReleaseMutex() } catch {}
    Write-Sup 'supervisor stopped'
}
