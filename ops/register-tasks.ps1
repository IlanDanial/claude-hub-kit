<#
.SYNOPSIS
  Register (or remove) the Claude Hub scheduled tasks for the current user.

.DESCRIPTION
  The hub task             at logon (+30 s): ops\start-hub.ps1, the hub server supervisor
  The Remote Control task  at logon (+90 s): ops\start-rc.ps1, one Remote Control server for each
                           profile that has "remote_control": true in config.json (Claude Duet)

  The task names come from config.json (task_name, rc_task_name; ClaudeHub and ClaudeHubRC unless
  it says otherwise). The Remote Control task is only registered when a profile asks for it; when
  none does any more, a leftover one is removed.

  Both run as the logged-on user (Interactive, not elevated) at BelowNormal priority
  (task priority 7), with no time limit, through `conhost.exe --headless` so no window
  ever appears. Re-running updates the tasks in place. No other task is touched.

.PARAMETER DryRun
  Print the tasks that would be registered or removed; change nothing and ask Windows nothing.

.EXAMPLE
  .\register-tasks.ps1                # the hub task, and the Remote Control task if config.json wants one
  .\register-tasks.ps1 -HubOnly
  .\register-tasks.ps1 -DryRun
  .\register-tasks.ps1 -Unregister    # remove both (stop the processes with stop-hub.ps1 -IncludeRC)
#>
[CmdletBinding()]
param(
    [string]$Root = '',   # default: the folder above this script
    [string]$HubDir = '',
    [switch]$HubOnly,
    [switch]$RCOnly,
    [switch]$Unregister,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'hub-common.ps1')
$hub = Get-HubSettings -DataDir $HubDir -Root $Root
$Root = $hub.Root
$user = "$env:USERDOMAIN\$env:USERNAME"
$conhost = Join-Path $env:SystemRoot 'System32\conhost.exe'
$powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$rcIds = @($hub.Profiles | Where-Object { $_.RemoteControl } | ForEach-Object { $_.Id })
# A data dir that is not the standard one has to be handed to the scripts the tasks start.
$dirArg = ''
if (-not $hub.DataDirIsDefault) { $dirArg = " -HubDir `"$($hub.DataDir)`"" }

$tasks = @()
if (-not $RCOnly) {
    $tasks += @{ Name = $hub.TaskName; Script = (Join-Path $Root 'ops\start-hub.ps1'); Delay = 'PT30S'; Remove = [bool]$Unregister
                 Desc = "Claude Hub server (python -m hub serve on 127.0.0.1:$($hub.Port)), supervised with restart/backoff. Logs: $($hub.LogDir)" }
}
if (-not $HubOnly) {
    $tasks += @{ Name = $hub.RcTaskName; Script = (Join-Path $Root 'ops\start-rc.ps1'); Delay = 'PT90S'
                 Remove = ([bool]$Unregister -or $rcIds.Count -eq 0)
                 Desc = "Claude Code Remote Control servers for Claude Duet (profiles: $($rcIds -join ', ')). Logs: $($hub.LogDir)" }
}

foreach ($t in $tasks) {
    $arg = "--headless `"$powershell`" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$($t.Script)`"$dirArg"
    if ($t.Remove) {
        $why = ''
        if (-not $Unregister) { $why = ' (no profile has a Remote Control server)' }
        if ($DryRun) { Write-Output "DRY RUN: would remove task $($t.Name) if it is registered$why."; continue }
        if (Get-ScheduledTask -TaskName $t.Name -ErrorAction SilentlyContinue) {
            Stop-ScheduledTask -TaskName $t.Name -ErrorAction SilentlyContinue
            Unregister-ScheduledTask -TaskName $t.Name -Confirm:$false
            Write-Output "Removed task $($t.Name)$why."
        } elseif ($Unregister) {
            Write-Output "Task $($t.Name) not registered."
        }
        continue
    }
    if ($DryRun) {
        Write-Output ("DRY RUN: would register task {0} (at logon of {1} +{2}, priority 7, not elevated, no window):" -f $t.Name, $user, $t.Delay)
        Write-Output "    $conhost $arg"
        continue
    }
    $action = New-ScheduledTaskAction -Execute $conhost -Argument $arg -WorkingDirectory $Root
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
    $trigger.Delay = $t.Delay
    $settings = New-ScheduledTaskSettingsSet -Priority 7 -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
        -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 5)
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName $t.Name -TaskPath '\' -Action $action -Trigger $trigger -Settings $settings `
        -Principal $principal -Description $t.Desc -Force | Out-Null
    $info = Get-ScheduledTask -TaskName $t.Name
    Write-Output ("Registered task {0} (state {1}, priority {2}, at logon of {3} +{4})" -f `
        $t.Name, $info.State, $info.Settings.Priority, $user, $t.Delay)
}
