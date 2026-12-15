<#
.SYNOPSIS
  Shared helpers for the scripts in ops\ (dot-source it): where the hub lives on this PC and
  what its config.json says.

.DESCRIPTION
  No script in ops\ names a user, a profile, a PC or a folder. They get all of that from here:

    Get-HubSettings    the repository root (this file's parent folder), the home folder
                       (%USERPROFILE%), the data dir (-DataDir, else %CLAUDE_HUB_DATA_DIR%, else
                       <home>\.claude-hub) and the values of <data dir>\config.json, with the same
                       defaults hub\config.py uses (tests\test_setup_ps.py compares the two).

  config.json is only parsed here, never written, and no Python runs, so these scripts start
  fast, work when the .venv is broken, and the guard installer can use them elevated.

  One PC can hold more than one hub (a second checkout, a trial run with another data dir).
  Supervisors therefore take a mutex named after their data dir, and the stop scripts only end
  processes started for their own data dir (they are found by the log file they write to).

  A script is started without -HubDir only for the data dir it finds by itself when Windows
  starts it (a scheduled task): <home>\.claude-hub of the home folder Windows gives the account
  (Get-HubRealHome). That is what DataDirIsDefault means. A trial run points %USERPROFILE% at
  another home folder: its data dir is never the default one, so its scripts always get -HubDir,
  and a task or a supervisor without -HubDir (the real install's) is never taken for its own.

  Windows PowerShell 5.1.
#>

function Get-HubHome {
    if ($env:USERPROFILE) { return $env:USERPROFILE }
    return [Environment]::GetFolderPath('UserProfile')
}

function Get-HubRealHome {
    # The home folder Windows itself gives this account, whatever %USERPROFILE% says in this
    # window ('' when Windows does not say).
    try { return [Environment]::GetFolderPath('UserProfile') } catch { return '' }
}

function Expand-HubPath([string]$Value) {
    # A path from config.json: %VAR% and a leading ~ are expanded, as hub\config.py does.
    $v = "$Value".Trim().Trim('"')
    if ($v -match '^~(?=[\\/]|$)') { $v = (Get-HubHome) + $v.Substring(1) }
    return [Environment]::ExpandEnvironmentVariables($v)
}

function ConvertTo-HubBool($Value, [bool]$Default) {
    if ($Value -is [bool]) { return $Value }
    if ($Value -is [int] -or $Value -is [long] -or $Value -is [double] -or $Value -is [decimal]) { return ($Value -ne 0) }
    if ($Value -is [string]) {
        $low = $Value.Trim().ToLowerInvariant()
        if (@('true', 'yes', 'on', '1') -contains $low) { return $true }
        if (@('false', 'no', 'off', '0') -contains $low) { return $false }
    }
    return $Default
}

function Get-HubText($Object, [string]$Name) {
    # A non-empty string value of a JSON object, else ''.
    if ($null -eq $Object) { return '' }
    $p = $Object.PSObject.Properties[$Name]
    if ($null -eq $p -or -not ($p.Value -is [string])) { return '' }
    return $p.Value.Trim()
}

function Get-HubValue($Object, [string]$Name) {
    if ($null -eq $Object) { return $null }
    $p = $Object.PSObject.Properties[$Name]
    if ($null -eq $p) { return $null }
    return $p.Value
}

function Get-HubHash8([string]$Text) {
    $sha = [Security.Cryptography.SHA1]::Create()
    try {
        $bytes = $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($Text))
        return (-join ($bytes | ForEach-Object { $_.ToString('x2') })).Substring(0, 8)
    } finally { $sha.Dispose() }
}

function Get-HubSettings {
    # Everything the ops scripts need to know, read from config.json. Throws when the file exists
    # but is not valid JSON (a damaged config must be fixed, not guessed around).
    param([string]$DataDir = '', [string]$Root = '')

    if (-not $Root) { $Root = Split-Path -Parent $PSScriptRoot }
    $userHome = Get-HubHome
    if ($DataDir) { $dir = [IO.Path]::GetFullPath($DataDir) }
    elseif ($env:CLAUDE_HUB_DATA_DIR) { $dir = [IO.Path]::GetFullPath($env:CLAUDE_HUB_DATA_DIR) }
    else { $dir = Join-Path $userHome '.claude-hub' }
    $dir = $dir.TrimEnd('\', '/')
    # The data dir of a script that Windows starts without -HubDir: the real home folder's, not
    # the one of a home folder that only this window's %USERPROFILE% names (a trial run).
    $standardDir = ''
    $realHome = Get-HubRealHome
    if ($realHome) { $standardDir = (Join-Path $realHome '.claude-hub').TrimEnd('\', '/') }
    $configPath = Join-Path $dir 'config.json'

    $raw = $null
    if (Test-Path -LiteralPath $configPath -PathType Leaf) {
        $text = [IO.File]::ReadAllText($configPath, [Text.Encoding]::UTF8)
        if ($text.Trim()) {
            try { $raw = $text | ConvertFrom-Json } catch { throw "$configPath is not valid JSON: $($_.Exception.Message)" }
            if ($raw -isnot [Management.Automation.PSCustomObject]) { throw "$configPath must hold a JSON object" }
        }
    }

    $port = 8787
    $rawPort = Get-HubValue $raw 'port'
    if ($rawPort -is [int] -or $rawPort -is [long]) { $port = [int]$rawPort }

    $mode = 'auto'
    $rawMode = (Get-HubText $raw 'permission_mode').ToLowerInvariant()
    if ($rawMode -eq 'bypasspermissions' -or $rawMode -eq 'bypass') { $mode = 'bypassPermissions' }

    $guard = $env:CLAUDE_HUB_GUARD_SETTINGS
    if (-not $guard) { $guard = Get-HubText $raw 'guard_settings'; if ($guard) { $guard = Expand-HubPath $guard } }
    if (-not $guard) {
        $pf = $env:ProgramW6432
        if (-not $pf) { $pf = $env:ProgramFiles }
        if (-not $pf) { $pf = 'C:\Program Files' }
        $guard = Join-Path $pf 'ClaudeCode\duet\duet-settings.json'
    }

    $pcName = Get-HubText $raw 'pc_name'
    if (-not $pcName) { $pcName = Get-HubText $raw 'drive_reports_pc_name' }
    if (-not $pcName) { try { $pcName = [Net.Dns]::GetHostName() } catch { $pcName = $env:COMPUTERNAME } }
    if (-not $pcName) { $pcName = 'this-pc' }

    $names = @{ task_name = 'ClaudeHub'; rc_task_name = 'ClaudeHubRC'; connector_task_name = 'ClaudeHubConnector' }
    foreach ($k in @($names.Keys)) { $v = Get-HubText $raw $k; if ($v) { $names[$k] = $v } }

    $capacity = 32
    $rawCap = Get-HubValue $raw 'rc_capacity'
    if (($rawCap -is [int] -or $rawCap -is [long]) -and $rawCap -ge 1 -and $rawCap -le 32) { $capacity = [int]$rawCap }

    # Profiles: an entry needs a valid id and a config_dir; a file that lists none gives one profile,
    # the standard Claude Code folder.
    $profiles = New-Object System.Collections.Generic.List[object]
    $seen = @{}
    foreach ($entry in @(Get-HubValue $raw 'profiles')) {
        if ($null -eq $entry -or $entry -isnot [Management.Automation.PSCustomObject]) { continue }
        $id = Get-HubValue $entry 'id'
        if (-not ($id -is [string]) -or $id -cnotmatch '^[a-z0-9][a-z0-9_-]{0,23}$' -or $seen.ContainsKey($id)) { continue }
        $cdir = Get-HubText $entry 'config_dir'
        if (-not $cdir) { continue }
        $seen[$id] = $true
        $rc = Get-HubText $entry 'rc_dir'
        if ($rc) { $rc = Expand-HubPath $rc } else { $rc = Join-Path (Join-Path $userHome 'claude-hub-rc') $id }
        $profiles.Add([pscustomobject]@{
            Id            = $id
            ConfigDir     = Expand-HubPath $cdir
            Account       = Get-HubText $entry 'account'
            EnvUnset      = ConvertTo-HubBool (Get-HubValue $entry 'env_unset') $false
            Dispatch      = ConvertTo-HubBool (Get-HubValue $entry 'dispatch') $true
            Chrome        = ConvertTo-HubBool (Get-HubValue $entry 'chrome') $false
            RemoteControl = ConvertTo-HubBool (Get-HubValue $entry 'remote_control') $false
            RcDir         = $rc
        })
    }
    $initialized = $profiles.Count -gt 0
    if (-not $initialized) {
        $profiles.Add([pscustomobject]@{
            Id = 'default'; ConfigDir = (Join-Path $userHome '.claude'); Account = ''; EnvUnset = $true
            Dispatch = $true; Chrome = $false; RemoteControl = $false
            RcDir = (Join-Path (Join-Path $userHome 'claude-hub-rc') 'default')
        })
    }

    return [pscustomobject]@{
        Root              = $Root
        UserHome          = $userHome
        DataDir           = $dir
        DataDirIsDefault  = [bool]($standardDir -and ($dir -ieq $standardDir))
        ConfigPath        = $configPath
        Initialized       = $initialized
        LogDir            = (Join-Path $dir 'logs')
        Python            = (Join-Path $Root '.venv\Scripts\python.exe')
        Port              = $port
        HubUrl            = "http://127.0.0.1:$port"
        PermissionMode    = $mode
        GuardSettings     = $guard
        GuardDir          = (Split-Path -Parent $guard)
        PcName            = $pcName
        TaskName          = $names['task_name']
        RcTaskName        = $names['rc_task_name']
        ConnectorTaskName = $names['connector_task_name']
        RcCapacity        = $capacity
        Profiles          = $profiles.ToArray()
        ApiToken          = (Get-HubText $raw 'api_token')
        Key               = (Get-HubHash8 $dir.ToLowerInvariant())
    }
}

function Get-HubConnectorSettings($Hub, [string]$ConfigPath = '') {
    # The optional claude.ai connector: <data dir>\connector.json (port, public_url).
    if (-not $ConfigPath) { $ConfigPath = $env:CLAUDE_HUB_CONNECTOR_CONFIG }
    if (-not $ConfigPath) { $ConfigPath = Join-Path $Hub.DataDir 'connector.json' }
    $port = 8790
    $public = ''
    if (Test-Path -LiteralPath $ConfigPath -PathType Leaf) {
        try {
            $c = [IO.File]::ReadAllText($ConfigPath, [Text.Encoding]::UTF8) | ConvertFrom-Json
            $p = Get-HubValue $c 'port'
            if ($p -is [int] -or $p -is [long]) { $port = [int]$p }
            $public = (Get-HubText $c 'public_url').TrimEnd('/') -replace ':443$', ''
        } catch { throw "$ConfigPath is not valid JSON: $($_.Exception.Message)" }
    }
    return [pscustomobject]@{ ConfigPath = $ConfigPath; Port = $port; PublicUrl = $public; Target = "http://127.0.0.1:$port" }
}

function Get-HubMutexName($Hub, [string]$Kind) {
    # One supervisor of each kind per data dir.
    return "Local\ClaudeHub${Kind}Supervisor-$($Hub.Key)"
}

function Test-HubMutexHeld([string]$Name) {
    # True while some process (a supervisor) holds the named mutex. Does not take it.
    $m = $null
    try {
        if ([Threading.Mutex]::TryOpenExisting($Name, [ref]$m)) { $m.Dispose(); return $true }
    } catch {}
    return $false
}

function Wait-HubMutexFree([string]$Name, [int]$Seconds) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    while (Test-HubMutexHeld $Name) {
        if ((Get-Date) -ge $deadline) { return $false }
        Start-Sleep -Milliseconds 250
    }
    return $true
}

function Write-HubLog([string]$Path, [string]$Message) {
    try { Add-Content -LiteralPath $Path -Value ("{0} [{1}] {2}" -f (Get-Date -Format s), $PID, $Message) -Encoding UTF8 } catch {}
}

function Invoke-HubRotate([string]$Path, [long]$MaxBytes = 10MB) {
    try {
        if ((Test-Path -LiteralPath $Path) -and (Get-Item -LiteralPath $Path).Length -gt $MaxBytes) { Move-Item -Force -LiteralPath $Path "$Path.1" }
    } catch {}
}

function Test-HubPort([int]$Port) {
    $c = New-Object Net.Sockets.TcpClient
    try { return $c.ConnectAsync('127.0.0.1', $Port).Wait(500) -and $c.Connected } catch { return $false } finally { $c.Dispose() }
}

function Clear-HubChildEnv([Collections.Specialized.StringDictionary]$Env) {
    # Drop the variables a parent Claude Code session passes down (when a script is started by hand
    # from inside one); keep the ones the user set persistently, and the hub's own CLAUDE_HUB_*
    # settings (data dir, claude program, guard file), which the hub needs to see.
    $persist = @{}
    foreach ($scope in 'Machine', 'User') {
        foreach ($k in [Environment]::GetEnvironmentVariables($scope).Keys) { $persist[$k.ToUpperInvariant()] = $true }
    }
    foreach ($k in @($Env.Keys)) {
        if ($k -match '^CLAUDE_HUB_') { continue }
        if ($k -match '^(CLAUDE|ANTHROPIC_)' -and -not $persist.ContainsKey($k.ToUpperInvariant())) { $Env.Remove($k) }
    }
}

function Get-HubDirArg([string]$CommandLine) {
    # The value of -HubDir on a command line ('' when there is none).
    if ($CommandLine -match '(?i)(?:^|\s)-HubDir\s+(?:"([^"]*)"|(\S+))') {
        if ($matches[1]) { return $matches[1] }
        return $matches[2]
    }
    return ''
}

function Test-HubDataDirArg([string]$CommandLine, $Hub) {
    # True when a script command line is meant for this hub's data dir: its -HubDir names it, or
    # it has no -HubDir and this hub's data dir is the one such a script finds by itself (the
    # real home folder's .claude-hub: see DataDirIsDefault).
    $arg = Get-HubDirArg $CommandLine
    if (-not $arg) { return [bool]$Hub.DataDirIsDefault }
    try { $full = [IO.Path]::GetFullPath($arg.Trim()).TrimEnd('\', '/') } catch { return $false }
    return ($full -ieq $Hub.DataDir.TrimEnd('\', '/'))
}

function Get-HubWrapperProcs([string]$LogPath) {
    # The cmd.exe wrappers a supervisor of THIS data dir started: their command line redirects
    # into this log file. Ending such a wrapper's process tree ends the program it runs.
    $needle = '>> "' + $LogPath + '"'
    Get-CimInstance Win32_Process -Filter "Name='cmd.exe'" |
        Where-Object { $_.CommandLine -and $_.CommandLine.IndexOf($needle, [StringComparison]::OrdinalIgnoreCase) -ge 0 }
}

function Stop-HubTree([int]$ProcessId) {
    # /T: the children too. Through cmd so taskkill's stderr ("process not found" when the tree
    # is already gone) can't become a terminating error under $ErrorActionPreference = 'Stop'.
    & cmd.exe /d /c "taskkill /T /F /PID $ProcessId >nul 2>&1"
}

function Get-HubScriptProcs([string]$ScriptPath, $Hub = $null) {
    # PowerShell processes running this very script file (by its full path), except this one;
    # with -Hub only those started for that hub's data dir (see Test-HubDataDirArg).
    Get-CimInstance Win32_Process -Filter "Name='powershell.exe' OR Name='pwsh.exe'" |
        Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -and
                       $_.CommandLine.IndexOf($ScriptPath, [StringComparison]::OrdinalIgnoreCase) -ge 0 -and
                       ($null -eq $Hub -or (Test-HubDataDirArg $_.CommandLine $Hub)) }
}

function Test-HubTaskIsOurs($Task, [string]$ScriptPath, $Hub) {
    # True when a scheduled task starts this checkout's script for this hub's data dir.
    $text = (@($Task.Actions) | ForEach-Object { "$($_.Execute) $($_.Arguments)" }) -join ' '
    if ($text.IndexOf($ScriptPath, [StringComparison]::OrdinalIgnoreCase) -lt 0) { return $false }
    return (Test-HubDataDirArg $text $Hub)
}

function Find-HubClaude {
    $candidates = @()
    if ($env:CLAUDE_HUB_CLAUDE_EXE) { $candidates += $env:CLAUDE_HUB_CLAUDE_EXE }
    if ($env:APPDATA) { $candidates += (Join-Path $env:APPDATA 'npm\node_modules\@anthropic-ai\claude-code\bin\claude.exe') }
    $candidates += (Join-Path (Get-HubHome) '.local\bin\claude.exe')
    foreach ($c in $candidates) { if (Test-Path -LiteralPath $c -PathType Leaf) { return $c } }
    $cmd = Get-Command claude.exe, claude.cmd -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cmd) { return $cmd.Source }
    throw 'The claude program was not found. Install Claude Code and sign in, then try again.'
}

function Find-HubTailscale {
    $ts = (Get-Command tailscale.exe -ErrorAction SilentlyContinue).Source
    if (-not $ts -and $env:ProgramFiles) { $ts = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe' }
    if (-not $ts -or -not (Test-Path -LiteralPath $ts)) {
        throw 'tailscale.exe was not found. Install Tailscale (https://tailscale.com/download) and sign in first.'
    }
    return $ts
}
