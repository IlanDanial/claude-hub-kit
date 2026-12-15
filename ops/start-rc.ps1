<#
.SYNOPSIS
  Run one Claude Code Remote Control server for every profile that config.json marks with
  "remote_control": true, hidden, and keep them running, so Claude Duet / claude.ai / the Claude
  app can reach sessions on this PC under each of those accounts.

.DESCRIPTION
  For each such profile it runs, in that profile's rc_dir and with CLAUDE_CONFIG_DIR set to the
  profile's config folder (not set at all for the standard folder):
    claude remote-control --name "<profile> hub" --remote-control-session-name-prefix "<profile>-"
                          --permission-mode <mode> --spawn same-dir --capacity <n>
                          [--settings "<guard folder>\duet-settings.json"] [--chrome]
  Everything comes from config.json in the hub's data dir: which profiles (remote_control), their
  folders (config_dir, rc_dir), --chrome (chrome), <mode> (permission_mode), the guard
  (guard_settings) and <n> (rc_capacity, 32 unless set: the CLI maximum).

  bypassPermissions is only ever used together with the Duet guard (ops\duet-guard: a fixed
  block list installed admin-only by ops\duet-guard\install.ps1, passed with --settings). Before
  each server start the guard is checked: its files are there, this user can't write them, its
  self-test passes and it protects this profile's folder. If it isn't usable the profile runs in
  auto mode instead and a WARNING goes to the logs. Bypass never runs without the guard.

  One supervisor loop (this script) polls every 30 s and restarts a server that exited, with
  per-profile backoff (30 s doubling to 15 min). Started at logon by the Remote Control scheduled
  task (ops\register-tasks.ps1) through `conhost.exe --headless`, so no window shows.

  Each CLAUDE_CONFIG_DIR has its own login, so each server (and every session it spawns,
  which inherits the variable) stays on its own account.

  The folder must be trusted, and Remote Control enabled, once per profile, by you: if a log
  says "Workspace not trusted", run `claude remote-control` once in that profile's rc_dir with
  its CLAUDE_CONFIG_DIR, answer the questions and press Ctrl+C
  (`python -m hub.setup next-steps` prints the exact lines).

  Logs: <data dir>\logs\rc-<profile>.log and rc-supervisor.log.

  -Stop ends the supervisor and every server it started for this data dir, with their sessions.
  The servers are found by the rc-<profile>.log of this data dir that they write to, so the
  server of a profile that config.json no longer connects to Duet (or no longer has) is ended
  too, and a server of another data dir never is. With -Profiles only the named profiles'
  servers are ended.

.EXAMPLE
  .\start-rc.ps1                      # supervise every remote_control profile (what the task runs)
  .\start-rc.ps1 -Profiles team       # only this one (an id from config.json)
  .\start-rc.ps1 -Status
  .\start-rc.ps1 -ShowArgs            # print each server's mode and command line; starts nothing
  .\start-rc.ps1 -Stop                # stop the supervisor, the servers and their sessions
#>
[CmdletBinding()]
param(
    # Profile ids from config.json; default: every profile with "remote_control": true.
    [string[]]$Profiles = @(),
    # Sessions per server; default: rc_capacity from config.json, else 32 (the CLI maximum). How
    # many actually fit is a RAM question; see `python -m hub capacity`.
    [int]$Capacity = 0,
    # Default: permission_mode from config.json. bypassPermissions needs the guard, else auto.
    [ValidateSet('', 'auto', 'bypassPermissions')]
    [string]$PermissionMode = '',
    # Default: guard_settings from config.json (the admin-only install folder).
    [string]$DuetSettings = '',
    [string]$HubDir = '',
    [int]$PollSeconds = 30,
    [switch]$DebugLog,
    [switch]$Stop,
    [switch]$Status,
    [switch]$ShowArgs,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'hub-common.ps1')
$hub = Get-HubSettings -DataDir $HubDir
if (-not $Capacity) { $Capacity = $hub.RcCapacity }
if (-not $PermissionMode) { $PermissionMode = $hub.PermissionMode }
if (-not $DuetSettings) { $DuetSettings = $hub.GuardSettings }
$logDir = $hub.LogDir
$supLog = Join-Path $logDir 'rc-supervisor.log'
$stopFlag = Join-Path $hub.DataDir 'rc.stop'
$mutexName = Get-HubMutexName $hub 'RC'

# ---------------------------------------------------------------- which profiles
$wanted = @($Profiles | ForEach-Object { "$_" -split ',' } | ForEach-Object { $_.Trim() } | Where-Object { $_ })
$byId = @{}
foreach ($p in $hub.Profiles) { $byId[$p.Id] = $p }
if ($wanted.Count) {
    foreach ($id in $wanted) {
        if (-not $byId.ContainsKey($id)) {
            throw "No profile '$id' in $($hub.ConfigPath) (profiles: $(($hub.Profiles | ForEach-Object { $_.Id }) -join ', '))."
        }
    }
    $serve = @($wanted | ForEach-Object { $byId[$_] })
} else {
    $serve = @($hub.Profiles | Where-Object { $_.RemoteControl })
}
$ids = @($serve | ForEach-Object { $_.Id })
$none = 'No profile has a Remote Control server ("remote_control" is false for all in config.json). Connect Claude Duet with setup.ps1 -Duet <profile ids>.'

function Write-Sup([string]$msg) { Write-HubLog $supLog $msg }

function Get-RcProcs([string]$profileId) {
    # Every Remote Control server on this PC that carries this profile's name prefix, whoever started it.
    Get-CimInstance Win32_Process -Filter "Name='claude.exe' OR Name='node.exe' OR Name='cmd.exe'" |
        Where-Object { $_.CommandLine -and $_.CommandLine -match 'remote-control' -and
                       $_.CommandLine -match ('--remote-control-session-name-prefix\s+"?' + [regex]::Escape("$profileId-")) }
}

function Get-Descendants([int[]]$rootPids) {
    # Process ids below the given ones (the wrappers this data dir's supervisor started).
    $out = @{}
    if (-not $rootPids -or -not $rootPids.Count) { return $out }
    $children = @{}
    foreach ($proc in (Get-CimInstance Win32_Process -Property ProcessId, ParentProcessId)) {
        $parent = [int]$proc.ParentProcessId
        if (-not $children.ContainsKey($parent)) { $children[$parent] = New-Object System.Collections.Generic.List[int] }
        $children[$parent].Add([int]$proc.ProcessId)
    }
    $queue = New-Object System.Collections.Generic.Queue[int]
    foreach ($r in $rootPids) { $out[$r] = $true; $queue.Enqueue($r) }
    while ($queue.Count) {
        $cur = $queue.Dequeue()
        if ($children.ContainsKey($cur)) {
            foreach ($c in $children[$cur]) { if (-not $out.ContainsKey($c)) { $out[$c] = $true; $queue.Enqueue($c) } }
        }
    }
    return $out
}

function Invoke-GuardSelfTest([string]$guard, [string]$json) {
    # Run the installed guard on one synthetic tool call; returns its exit code (-1: timed out).
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $psi.Arguments = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$guard`""
    $psi.UseShellExecute = $false; $psi.CreateNoWindow = $true
    $psi.RedirectStandardInput = $true; $psi.RedirectStandardOutput = $true; $psi.RedirectStandardError = $true
    $proc = [System.Diagnostics.Process]::Start($psi)
    $bytes = [Text.Encoding]::UTF8.GetBytes($json)
    $proc.StandardInput.BaseStream.Write($bytes, 0, $bytes.Length)
    $proc.StandardInput.Close()
    $null = $proc.StandardOutput.ReadToEnd(); $null = $proc.StandardError.ReadToEnd()
    if (-not $proc.WaitForExit(20000)) { try { $proc.Kill() } catch {}; return -1 }
    return $proc.ExitCode
}

function Test-DuetGuard([string]$rcDir) {
    # $null when the Duet guard is installed, not writable by this (non-elevated) user, working,
    # and protecting this profile's Remote Control folder; otherwise the reason it can't be relied on.
    try {
        $dir = Split-Path -Parent $DuetSettings
        $guard = Join-Path $dir 'guard.ps1'
        $items = @($DuetSettings, $guard, (Join-Path $dir 'blocked-domains.txt'), (Join-Path $dir 'guard-paths.json'))
        foreach ($f in $items) { if (-not (Test-Path -LiteralPath $f -PathType Leaf)) { return "$f not found" } }
        $me = [Security.Principal.WindowsIdentity]::GetCurrent()
        if ((New-Object Security.Principal.WindowsPrincipal($me)).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
            return 'this supervisor runs elevated, so its sessions could change the guard'
        }
        $mine = @($me.User.Value, 'S-1-1-0', 'S-1-5-11', 'S-1-5-32-545', 'S-1-5-4', 'S-1-3-0', 'S-1-15-2-1') +
                @($me.Groups | ForEach-Object { $_.Value } | Where-Object { $_ -ne 'S-1-5-32-544' })
        $writeRights = [Security.AccessControl.FileSystemRights]'WriteData, AppendData, WriteExtendedAttributes, WriteAttributes, DeleteSubdirectoriesAndFiles, Delete, ChangePermissions, TakeOwnership'
        foreach ($item in @((Split-Path -Parent $dir), $dir) + $items) {
            $acl = Get-Acl -LiteralPath $item
            try { $owner = (New-Object Security.Principal.NTAccount($acl.Owner)).Translate([Security.Principal.SecurityIdentifier]).Value } catch { $owner = '' }
            if ($owner -eq $me.User.Value) { return "$item is owned by $($me.Name)" }
            foreach ($ace in $acl.Access) {
                if ($ace.AccessControlType -ne 'Allow' -or ($ace.PropagationFlags -band [Security.AccessControl.PropagationFlags]::InheritOnly)) { continue }
                try { $sid = $ace.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value } catch { continue }
                if ($mine -contains $sid -and ($ace.FileSystemRights -band $writeRights)) { return "$item is writable by $($ace.IdentityReference)" }
            }
        }
        # Self-test: the installed guard must block a known-bad call (a blocked banking site, which
        # also proves the domain list loads), block a write to this profile's briefing (which
        # proves its baked paths cover the folder) and allow a harmless call.
        $briefing = @{ tool_name = 'Write'; tool_input = @{ file_path = (Join-Path $rcDir 'CLAUDE.md'); content = 'x' }; cwd = 'C:\' } |
            ConvertTo-Json -Compress -Depth 4
        $cases = @(
            @{ Json = '{"tool_name":"mcp__claude-in-chrome__navigate","tool_input":{"url":"https://www.paypal.com/"},"cwd":"C:\\"}'; Want = 2; What = 'a blocked site' },
            @{ Json = $briefing; Want = 2; What = "a write to this profile's briefing (run ops\duet-guard\install.ps1 again: the guard does not know $rcDir)" },
            @{ Json = '{"tool_name":"Bash","tool_input":{"command":"git status"},"cwd":"C:\\"}'; Want = 0; What = 'a harmless call' })
        foreach ($c in $cases) {
            $code = Invoke-GuardSelfTest $guard $c.Json
            if ($code -eq -1) { return 'guard self-test timed out' }
            if ($code -ne $c.Want) { return "guard self-test failed on $($c.What) (exit $code, expected $($c.Want))" }
        }
    } catch {
        return "guard check failed: $($_.Exception.Message)"
    }
    return $null
}

function Get-RcArgs($p) {
    # The remote-control arguments for one profile, plus a warning when bypass had to be dropped.
    $mode = $PermissionMode
    $settingsArgs = @()
    $warn = $null
    if ($mode -eq 'bypassPermissions') {
        $why = Test-DuetGuard $p.RcDir
        if ($why) {
            # Never run bypass without the guard.
            $mode = 'auto'
            $warn = "WARNING: Duet guard not usable ($why); bypassPermissions needs the Duet guard; running $($p.Id) in auto mode instead"
        } else {
            $settingsArgs = @('--settings', "`"$DuetSettings`"")
        }
    }
    $rcArgs = @('remote-control', '--name', "`"$($p.Id) hub`"", '--remote-control-session-name-prefix', "`"$($p.Id)-`"",
                '--permission-mode', $mode, '--spawn', 'same-dir', '--capacity', "$Capacity") + $settingsArgs
    if ($p.Chrome) { $rcArgs += '--chrome' }
    if ($DebugLog) { $rcArgs += @('--debug-file', "`"$(Join-Path $logDir "rc-$($p.Id).debug.log")`"") }
    return @{ Args = $rcArgs; Mode = $mode; Warning = $warn }
}

if ($ShowArgs) {
    if (-not $serve.Count) { Write-Output $none; return }
    foreach ($p in $serve) {
        $a = Get-RcArgs $p
        Write-Output "[$($p.Id)] mode=$($a.Mode)"
        Write-Output "    claude $($a.Args -join ' ')"
        Write-Output "    folder: $($p.RcDir)"
        if ($p.EnvUnset) { Write-Output '    account: CLAUDE_CONFIG_DIR not set (the standard folder)' }
        else { Write-Output "    account: CLAUDE_CONFIG_DIR=$($p.ConfigDir)" }
        if ($a.Warning) { Write-Output "    $($a.Warning)" }
    }
    return
}

if ($Status) {
    if (-not $serve.Count) { Write-Output $none; return }
    foreach ($p in $serve) {
        $log = Join-Path $logDir "rc-$($p.Id).log"
        $wrappers = @(Get-HubWrapperProcs $log)
        $mine = Get-Descendants @($wrappers | ForEach-Object { [int]$_.ProcessId })
        $all = @(Get-RcProcs $p.Id | Where-Object { $_.Name -ne 'cmd.exe' })
        $ours = @($all | Where-Object { $mine.ContainsKey([int]$_.ProcessId) })
        $others = @($all | Where-Object { -not $mine.ContainsKey([int]$_.ProcessId) })
        if ($ours.Count) { $state = "running (pid $(($ours | ForEach-Object { $_.ProcessId }) -join ','))" }
        elseif ($wrappers.Count) { $state = 'starting' }
        else { $state = 'not running' }
        Write-Output "[$($p.Id)] $state"
        if ($others.Count) {
            Write-Output "    a Remote Control server named `"$($p.Id) hub`" that this supervisor did not start is running (pid $(($others | ForEach-Object { $_.ProcessId }) -join ','))"
        }
        if (Test-Path -LiteralPath $log) { Get-Content -LiteralPath $log -Tail 3 | ForEach-Object { Write-Output "    $_" } }
    }
    $sup = 'not running'
    if (Test-HubMutexHeld $mutexName) { $sup = 'running' }
    Write-Output "supervisor: $sup"
    return
}

function Get-RcWrappers {
    # Every server this data dir's supervisor started, as @{ <profile id> = its cmd.exe wrappers }:
    # the wrappers whose command line redirects into <this data dir>\logs\rc-<id>.log. That also
    # finds the server of a profile that config.json no longer connects to Duet, or no longer has.
    # A wrapper that writes into another data dir's logs never matches.
    $found = @{}
    $pattern = '>> "' + [regex]::Escape((Join-Path $logDir 'rc-')) + '([a-z0-9][a-z0-9_-]{0,23})\.log"'
    foreach ($proc in @(Get-CimInstance Win32_Process -Filter "Name='cmd.exe'")) {
        if (-not $proc.CommandLine) { continue }
        $m = [regex]::Match($proc.CommandLine, $pattern, [Text.RegularExpressions.RegexOptions]::IgnoreCase)
        if (-not $m.Success) { continue }
        $id = $m.Groups[1].Value.ToLowerInvariant()
        if (-not $found.ContainsKey($id)) { $found[$id] = @() }
        $found[$id] += $proc
    }
    return $found
}

function Get-RcOtherWrappers {
    # Get-RcWrappers without the profiles served here: what still runs for a profile that
    # config.json no longer connects. Nothing with -Profiles (then only the named ones are meant).
    $found = @{}
    if ($wanted.Count) { return $found }
    $found = Get-RcWrappers
    foreach ($id in $ids) { $found.Remove($id) }
    return $found
}

if ($Stop) {
    if ($DryRun) {
        Write-Output "DRY RUN: would stop the Remote Control supervisor of data dir $($hub.DataDir)"
        if ($ids.Count) { Write-Output "  and the Remote Control servers (with their sessions) of: $($ids -join ', ')" }
        $otherIds = @()
        try { $otherIds = @((Get-RcOtherWrappers).Keys | Sort-Object) } catch {}
        if ($otherIds.Count) { Write-Output "  and the servers that still run for profiles config.json no longer connects: $($otherIds -join ', ')" }
        return
    }
    # The supervisor leaves when it sees the flag (it looks every second); then nothing restarts
    # the servers while they are ended.
    if (Test-Path -LiteralPath $hub.DataDir) { New-Item -ItemType File -Force -Path $stopFlag | Out-Null }
    if (-not (Wait-HubMutexFree $mutexName 10)) {
        foreach ($s in @(Get-HubScriptProcs $PSCommandPath $hub | Where-Object { $_.CommandLine -notmatch '-(Stop|Status|ShowArgs)\b' })) {
            Stop-Process -Id $s.ProcessId -Force -ErrorAction SilentlyContinue
        }
        if (-not (Wait-HubMutexFree $mutexName 3)) { Write-Output 'WARNING: a Remote Control supervisor for this data dir is still running.' }
    }
    foreach ($p in $serve) {
        # Only the servers this data dir's supervisor started (found by their log file). Ending the
        # wrapper's process tree also ends the sessions the server spawned.
        $wrappers = @(Get-HubWrapperProcs (Join-Path $logDir "rc-$($p.Id).log"))
        foreach ($w in $wrappers) { Stop-HubTree $w.ProcessId }
        if ($wrappers.Count) { Write-Output "[$($p.Id)] stopped" } else { Write-Output "[$($p.Id)] was not running" }
        $left = @(Get-RcProcs $p.Id | Where-Object { $_.Name -ne 'cmd.exe' })
        foreach ($l in $left) {
            Write-Output "    WARNING: a Remote Control server named `"$($p.Id) hub`" is still running (pid $($l.ProcessId)). This supervisor did not start it; if it is yours, end it: taskkill /T /F /PID $($l.ProcessId)"
        }
    }
    # Without -Profiles everything this data dir's supervisor started goes: also the server of a
    # profile that config.json no longer connects to Duet or no longer has (looked for now, with
    # the supervisor gone, so that nothing can start one again).
    $others = Get-RcOtherWrappers
    $otherIds = @($others.Keys | Sort-Object)
    foreach ($id in $otherIds) {
        foreach ($w in @($others[$id])) { Stop-HubTree $w.ProcessId }
        Write-Output "[$id] stopped (config.json no longer has a Remote Control server for this profile, but one was still running)"
    }
    Remove-Item -LiteralPath $stopFlag -ErrorAction SilentlyContinue
    Write-Sup "stopped by start-rc.ps1 -Stop ($(($ids + $otherIds) -join ','))"
    return
}

# ---------------------------------------------------------------- supervisor
if (-not $serve.Count) { Write-Output $none; exit 0 }
if ($DryRun) {
    Write-Output "DRY RUN: would supervise the Remote Control servers of: $($ids -join ', ') (see -ShowArgs for their command lines)"
    return
}
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$created = $false
$mutex = New-Object System.Threading.Mutex($true, $mutexName, [ref]$created)
if (-not $created) { Write-Output 'RC supervisor already running.'; Write-Sup 'another RC supervisor is already running; exiting'; exit 0 }
try { (Get-Process -Id $PID).PriorityClass = 'BelowNormal' } catch {}
Remove-Item -LiteralPath $stopFlag -ErrorAction SilentlyContinue

$claude = Find-HubClaude
Write-Sup "RC supervisor started: profiles=$($ids -join ',') capacity=$Capacity mode=$PermissionMode claude=$claude"

$state = @{}
foreach ($p in $serve) { $state[$p.Id] = @{ Proc = $null; Backoff = 30; NextStart = Get-Date; Started = $null } }

function Start-Rc($p) {
    $log = Join-Path $logDir "rc-$($p.Id).log"
    Invoke-HubRotate $log 5MB
    $launch = Get-RcArgs $p
    $rcArgs = $launch.Args
    if ($launch.Warning) {
        Write-Sup "[$($p.Id)] $($launch.Warning)"
        Add-Content -LiteralPath $log -Value ("===== {0} {1}" -f (Get-Date -Format s), $launch.Warning) -Encoding UTF8
    }
    Add-Content -LiteralPath $log -Value ("===== {0} starting: claude {1}" -f (Get-Date -Format s), ($rcArgs -join ' ')) -Encoding UTF8
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = Join-Path $env:SystemRoot 'System32\cmd.exe'
    $psi.Arguments = "/d /s /c `"`"$claude`" $($rcArgs -join ' ') < NUL >> `"$log`" 2>&1`""
    if (-not (Test-Path -LiteralPath $p.RcDir)) { New-Item -ItemType Directory -Force -Path $p.RcDir | Out-Null }
    $psi.WorkingDirectory = $p.RcDir
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    Clear-HubChildEnv $psi.EnvironmentVariables
    # Each account is one config folder; the standard folder is the one without the variable.
    if ($p.EnvUnset) { $psi.EnvironmentVariables.Remove('CLAUDE_CONFIG_DIR') }
    else { $psi.EnvironmentVariables['CLAUDE_CONFIG_DIR'] = $p.ConfigDir }
    return [System.Diagnostics.Process]::Start($psi)
}

try {
    while ($true) {
        if (Test-Path -LiteralPath $stopFlag) { Write-Sup 'stop flag found; exiting'; break }
        foreach ($p in $serve) {
            $s = $state[$p.Id]
            if ($s.Proc -and -not $s.Proc.HasExited) { continue }
            if ($s.Proc) {
                $ran = [int]((Get-Date) - $s.Started).TotalSeconds
                Write-Sup "[$($p.Id)] remote-control exited with code $($s.Proc.ExitCode) after $ran s"
                if ($ran -ge 600) { $s.Backoff = 30 }
                $s.NextStart = (Get-Date).AddSeconds($s.Backoff)
                Write-Sup "[$($p.Id)] restarting in $($s.Backoff) s"
                $s.Backoff = [Math]::Min($s.Backoff * 2, 900)
                $s.Proc = $null
            }
            if ((Get-Date) -lt $s.NextStart) { continue }
            if (@(Get-RcProcs $p.Id | Where-Object { $_.Name -ne 'cmd.exe' }).Count) {
                # started outside this supervisor; leave it alone and look again later
                $s.NextStart = (Get-Date).AddSeconds(300)
                continue
            }
            try {
                $s.Proc = Start-Rc $p
                $s.Started = Get-Date
                Write-Sup "[$($p.Id)] remote-control started (cmd pid $($s.Proc.Id))"
            } catch {
                Write-Sup "[$($p.Id)] failed to start: $($_.Exception.Message)"
                $s.NextStart = (Get-Date).AddSeconds($s.Backoff)
                $s.Backoff = [Math]::Min($s.Backoff * 2, 900)
            }
        }
        for ($i = 0; $i -lt $PollSeconds -and -not (Test-Path -LiteralPath $stopFlag); $i++) { Start-Sleep -Seconds 1 }
    }
} finally {
    Remove-Item -LiteralPath $stopFlag -ErrorAction SilentlyContinue
    try { $mutex.ReleaseMutex() } catch {}
    Write-Sup 'RC supervisor stopped'
}
