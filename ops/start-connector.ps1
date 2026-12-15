<#
.SYNOPSIS
  Supervise the Claude Hub connector for claude.ai: run `python -m hub.connector serve` hidden on
  127.0.0.1:<connector port>, restart it if it exits, with exponential backoff (5 s doubling to
  5 min; reset after 10 min of uptime). Modelled on ops\start-hub.ps1.

.DESCRIPTION
  The connector is a separate process from the hub. It talks to the hub only through the hub's
  HTTP API and keeps its own state in <data dir>\connector.db. Its port comes from
  <data dir>\connector.json (8790 unless set). Only one supervisor runs per data dir (named
  mutex). BelowNormal priority, like the hub.

  Logs (<data dir>\logs):
    connector.log             stdout/stderr of the connector (rotated at 10 MB)
    connector-supervisor.log  starts, exits, backoff
    connector.jsonl           the audit log (written by the connector itself)

  This script never publishes anything: making it reachable from claude.ai is
  ops\connector-funnel.ps1 -On (Tailscale Funnel), a separate, deliberate step.

.PARAMETER Once
  Run the connector once in the foreground of this supervisor, without the restart loop.
.PARAMETER Config
  Another connector.json (e.g. a test config); passed as --config. Default: <data dir>\connector.json
  (created with the defaults on first start).
.PARAMETER Stop
  Stop the connector: drop the stop flag, end this data dir's connector process and supervisor.
.PARAMETER Register
  Register the connector's scheduled task (at logon +45 s, hidden via conhost --headless,
  priority 7, no time limit), the same way ops\register-tasks.ps1 registers the hub's. Its name
  is connector_task_name in config.json (ClaudeHubConnector unless set).
.PARAMETER Unregister
  Remove that scheduled task (stop the running connector with -Stop).
.PARAMETER DryRun
  With -Register, -Unregister or -Stop: only say what would be done.

.EXAMPLE
  .\start-connector.ps1 -Once          # foreground, one run (Ctrl+C or -Stop from another shell)
  .\start-connector.ps1                # supervised loop (what the scheduled task runs)
  .\start-connector.ps1 -Stop
  .\start-connector.ps1 -Register
#>
[CmdletBinding()]
param(
    [string]$Root = '',   # default: the folder above this script
    [string]$HubDir = '',
    [int]$Port = 0,       # default: port from connector.json, else 8790
    [int]$MaxBackoffSeconds = 300,
    [string]$Config = '',
    [switch]$Once,
    [switch]$Stop,
    [switch]$Register,
    [switch]$Unregister,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'hub-common.ps1')
$hub = Get-HubSettings -DataDir $HubDir -Root $Root
$Root = $hub.Root
$conn = Get-HubConnectorSettings $hub $Config
if (-not $Port) { $Port = $conn.Port }
$python = $hub.Python
$logDir = $hub.LogDir
$appLog = Join-Path $logDir 'connector.log'
$supLog = Join-Path $logDir 'connector-supervisor.log'
$stopFlag = Join-Path $hub.DataDir 'connector.stop'
$taskName = $hub.ConnectorTaskName
$mutexName = Get-HubMutexName $hub 'Connector'

function Write-Sup([string]$msg) { Write-HubLog $supLog $msg }

function Get-PortOwner([int]$p) {
    # The `python -m hub.connector ... serve` process listening on the port, if that is what listens there.
    try {
        $c = Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction Stop | Select-Object -First 1
        if (-not $c) { return $null }
        $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$($c.OwningProcess)"
        if ($proc -and $proc.CommandLine -match '-m\s+hub\.connector\b.*\bserve\b') { return $proc }
    } catch {}
    return $null
}

function Register-ConnectorTask {
    $user = "$env:USERDOMAIN\$env:USERNAME"
    $conhost = Join-Path $env:SystemRoot 'System32\conhost.exe'
    $powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $script = Join-Path $Root 'ops\start-connector.ps1'
    $dirArg = ''
    if (-not $hub.DataDirIsDefault) { $dirArg = " -HubDir `"$($hub.DataDir)`"" }
    $arg = "--headless `"$powershell`" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$script`"$dirArg"
    if ($DryRun) {
        Write-Output "DRY RUN: would register task $taskName (at logon of $user +PT45S, priority 7, not elevated, no window):"
        Write-Output "    $conhost $arg"
        return
    }
    $existing = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    if ($existing -and -not (Test-HubTaskIsOurs $existing $script $hub)) {
        Write-Output "Task $taskName starts another Claude Hub connector (another checkout or data dir): left alone. Pick another name with connector_task_name in config.json."
        exit 3
    }
    $action = New-ScheduledTaskAction -Execute $conhost -Argument $arg -WorkingDirectory $Root
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
    $trigger.Delay = 'PT45S'
    $settings = New-ScheduledTaskSettingsSet -Priority 7 -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
        -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 5)
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
    $desc = "Claude Hub connector for claude.ai (python -m hub.connector serve on 127.0.0.1:$Port), supervised with restart/backoff. Logs: $logDir"
    Register-ScheduledTask -TaskName $taskName -TaskPath '\' -Action $action -Trigger $trigger -Settings $settings `
        -Principal $principal -Description $desc -Force | Out-Null
    $info = Get-ScheduledTask -TaskName $taskName
    Write-Output ("Registered task {0} (state {1}, priority {2}, at logon of {3} +45s). Start it now: Start-ScheduledTask {0}" -f `
        $taskName, $info.State, $info.Settings.Priority, $user)
}

function Unregister-ConnectorTask {
    if ($DryRun) { Write-Output "DRY RUN: would remove task $taskName if it is registered for this checkout and data dir."; return }
    $existing = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    if ($existing -and -not (Test-HubTaskIsOurs $existing (Join-Path $Root 'ops\start-connector.ps1') $hub)) {
        Write-Output "Task $taskName starts another Claude Hub connector (another checkout or data dir): left alone."
    } elseif ($existing) {
        Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
        Write-Output "Removed task $taskName."
    } else { Write-Output "Task $taskName not registered." }
}

function Stop-Connector {
    if ($DryRun) { Write-Output "DRY RUN: would stop the connector on 127.0.0.1:$Port (data dir $($hub.DataDir)) and its supervisor."; return }
    if (Test-Path -LiteralPath $hub.DataDir) { New-Item -ItemType File -Force -Path $stopFlag | Out-Null }
    # Only this data dir's connector: the processes its supervisor started (found by the log file
    # they write to). A connector on the port that this supervisor did not start is only named.
    $left = @(Get-HubWrapperProcs $appLog)
    foreach ($p in $left) { Stop-HubTree $p.ProcessId }
    if ($left.Count) { Write-Output "Stopped $($left.Count) connector process(es)." }
    if (-not (Wait-HubMutexFree $mutexName 10)) {
        $sup = @(Get-HubScriptProcs $PSCommandPath $hub | Where-Object { $_.CommandLine -notmatch '-(Stop|Register|Unregister)\b' })
        foreach ($p in $sup) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
        if ($sup.Count) { Write-Output "Stopped $($sup.Count) connector supervisor(s)." }
    }
    Remove-Item -LiteralPath $stopFlag -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 500
    $owner = Get-PortOwner $Port
    if ($owner) {
        Write-Output "WARNING: a connector this supervisor did not start listens on 127.0.0.1:$Port (pid $($owner.ProcessId)). If it is this hub's, end it: taskkill /T /F /PID $($owner.ProcessId)"
    } elseif (Test-HubPort $Port) { Write-Output "WARNING: something still listens on 127.0.0.1:$Port." }
    else { Write-Output 'Claude Hub connector is stopped.' }
}

if ($Register) { Register-ConnectorTask; return }
if ($Unregister) { Unregister-ConnectorTask; return }
if ($Stop) { Stop-Connector; return }

New-Item -ItemType Directory -Force -Path $logDir | Out-Null
if (-not (Test-Path -LiteralPath $python)) { Write-Sup "venv python not found at $python; exiting (run setup.ps1)"; exit 1 }

$created = $false
$mutex = New-Object System.Threading.Mutex($true, $mutexName, [ref]$created)
if (-not $created) { Write-Sup 'another connector supervisor is already running; exiting'; Write-Output 'A connector supervisor is already running.'; exit 0 }

try { (Get-Process -Id $PID).PriorityClass = 'BelowNormal' } catch {}   # children inherit it
Remove-Item -LiteralPath $stopFlag -ErrorAction SilentlyContinue
$cfgArg = ''
if ($Config) { $cfgArg = "--config `"$((Resolve-Path -LiteralPath $Config).Path)`" " }
Write-Sup "supervisor started (root $Root$(if ($Config) { ", config $Config" }))"

$backoff = 5
try {
    while ($true) {
        if (Test-Path -LiteralPath $stopFlag) { Write-Sup 'stop flag found; exiting'; break }
        Invoke-HubRotate $appLog; Invoke-HubRotate $supLog
        if (Test-HubPort $Port) {
            Write-Sup "port $Port already in use; checking again in 60 s"
            if ($Once) { Write-Output "Port $Port is already in use; not starting."; break }
            for ($i = 0; $i -lt 60 -and -not (Test-Path -LiteralPath $stopFlag); $i++) { Start-Sleep -Seconds 1 }
            continue
        }
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = Join-Path $env:SystemRoot 'System32\cmd.exe'
        $psi.Arguments = "/d /s /c `"`"$python`" -m hub.connector $($cfgArg)serve >> `"$appLog`" 2>&1`""
        $psi.WorkingDirectory = $Root
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        Clear-HubChildEnv $psi.EnvironmentVariables
        $psi.EnvironmentVariables['CLAUDE_HUB_DATA_DIR'] = $hub.DataDir
        $psi.EnvironmentVariables['PYTHONUNBUFFERED'] = '1'
        $psi.EnvironmentVariables['PYTHONIOENCODING'] = 'utf-8'
        $started = Get-Date
        $proc = [System.Diagnostics.Process]::Start($psi)
        Write-Sup "connector started (cmd pid $($proc.Id))"
        if ($Once) { Write-Output "Connector started on 127.0.0.1:$Port (cmd pid $($proc.Id)); log: $appLog" }
        $proc.WaitForExit()
        $ran = [int]((Get-Date) - $started).TotalSeconds
        Write-Sup "connector exited with code $($proc.ExitCode) after $ran s"
        if ($Once) { Write-Output "Connector exited (code $($proc.ExitCode)) after $ran s."; break }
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
