<#
.SYNOPSIS
  Helpers shared by setup.ps1 and uninstall.ps1 at the repository root (dot-source it).

.DESCRIPTION
  The two scripts only decide the order of the steps and talk to the person at the keyboard.
  The steps themselves are `python -m hub.setup <command>` (hub\setup.py) and the scripts in
  ops\. What is here: finding a usable Python, running a program and showing what it prints,
  asking a question when someone can answer it, and a few read-only checks.

  Nothing in this file changes the PC. Windows PowerShell 5.1.
#>

$script:SetupPython = @()        # the command that runs Python: the full path of a python.exe
$script:SetupGlobalArgs = @()    # --home / --data-dir, added to every hub.setup command
$script:SetupCanAsk = $true      # false once it is clear that nobody can answer a question
# The files of an installed guard, and what an interrupted install can leave next to them (the
# same lists as $files and $leftovers in ops\duet-guard\install.ps1).
$script:SetupGuardFiles = @('guard.ps1', 'blocked-domains.txt', 'duet-settings.json', 'guard-paths.json')
$script:SetupGuardLeftovers = @('probe-new.txt')

function Write-SetupStep([string]$Text) {
    Write-Host ''
    Write-Host $Text -ForegroundColor Cyan
}

function Write-SetupWarn([string]$Text) { Write-Host $Text -ForegroundColor Yellow }

function Write-SetupBad([string]$Text) { Write-Host $Text -ForegroundColor Red }

function Repair-SetupFolderWord([string]$Value) {
    # "C:\my folder\" as the last word of a command line arrives as  C:\my folder"  (the \ before
    # the closing quote makes the quote part of the name). Nothing else was swallowed then, so
    # the quote is simply taken off again.
    $text = "$Value"
    $trimmed = $text.TrimEnd()
    if ($trimmed.EndsWith('"') -and $trimmed.IndexOf('"') -eq ($trimmed.Length - 1)) {
        return $trimmed.Substring(0, $trimmed.Length - 1)
    }
    return $text
}

function Test-SetupFolderWords([string[]]$Values) {
    # False (with a message) when a folder given on the command line holds a quotation mark.
    # "C:\my folder\" in the middle of a command line does that: the \ before the closing quote
    # makes the quote part of the name, and the name then swallows the options that follow it
    # (-DryRun, -HomeDir ...).
    foreach ($value in @($Values)) {
        if ("$value".Contains('"')) {
            Write-SetupBad 'A folder name on the command line holds a quotation mark:'
            Write-Host "    $value"
            Write-Host 'A quoted folder must not end with a backslash ("C:\my folder", not "C:\my folder\"): the options'
            Write-Host 'after it are then read as part of the name. Nothing was changed.'
            return $false
        }
    }
    return $true
}

function Test-SetupLocalFolders([string[]]$Values) {
    # False (with a message) when a folder named with -HomeDir / -DataDir is a network path
    # (\\server\share\..., \\localhost\C$\..., or a \\?\ spelling). Setup compares folders with
    # the ones Windows reports, and its administrator step and scheduled tasks do not see network
    # paths, so it only works with a folder on a drive of this PC.
    foreach ($value in @($Values)) {
        if ("$value" -match '^\s*[\\/]{2}') {
            Write-SetupBad 'A folder given with -HomeDir or -DataDir is a network path:'
            Write-Host "    $value"
            Write-Host 'Name a folder on a drive of this PC instead (for example C:\trial). Nothing was changed.'
            return $false
        }
    }
    return $true
}

function Get-SetupNetworkDrive([string[]]$Paths) {
    # The first drive among these folders that is a mapped network drive, as 'X:' ('' when none is).
    foreach ($path in @($Paths)) {
        if ("$path" -match '^([A-Za-z]):') {
            $letter = $matches[1].ToUpperInvariant()
            try {
                if ((New-Object IO.DriveInfo("${letter}:\")).DriveType -eq [IO.DriveType]::Network) { return "${letter}:" }
            } catch {}
        }
    }
    return ''
}

function Resolve-SetupPath([string]$Path) {
    # The full path of a folder named on the command line, relative to where the person stands.
    $full = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Path)
    $full = $full.TrimEnd('\', '/')
    if ($full -match '^[A-Za-z]:$') { $full += '\' }
    return $full
}

function Get-SetupPlainPath([string]$Path) {
    # A full path without the \\?\ prefix and without a slash at its end (throws for a bad path).
    $text = "$Path" -replace '^\\\\\?\\(?!UNC\\)', ''
    return [IO.Path]::GetFullPath($text).TrimEnd('\', '/')
}

function Test-SetupSamePath([string]$First, [string]$Second) {
    if (-not $First -or -not $Second) { return $false }
    try {
        $one = Get-SetupPlainPath $First
        $two = Get-SetupPlainPath $Second
    } catch { return $false }
    return ($one -ieq $two)
}

function Test-SetupInside([string]$Path, [string]$Folder) {
    # True when $Path is $Folder or lies below it.
    if (-not $Path -or -not $Folder) { return $false }
    try {
        $one = (Get-SetupPlainPath $Path) + '\'
        $two = (Get-SetupPlainPath $Folder) + '\'
    } catch { return $false }
    return $one.StartsWith($two, [StringComparison]::OrdinalIgnoreCase)
}

function Get-SetupRealHome {
    # The home folder Windows gives this account, whatever %USERPROFILE% says right now.
    return [Environment]::GetFolderPath('UserProfile')
}

function Get-SetupFolderArgs([string]$UseHome, [string]$UseData) {
    # ' -HomeDir "..." -DataDir "..."' as the person gave them ('' for a standard run): what has
    # to follow setup.ps1 / uninstall.ps1 in a hint so that it means the same folders again.
    $text = ''
    if ($UseHome) { $text += ' -HomeDir "{0}"' -f $UseHome }
    if ($UseData) { $text += ' -DataDir "{0}"' -f $UseData }
    return $text
}

function Test-SetupElevated {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($id)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Test-SetupProtectedDir([string]$Path) {
    # True for a folder below Program Files, ProgramData or Windows: a normal window cannot (or
    # should not) write there, so the guard is only put there with administrator rights.
    try { $full = (Get-SetupPlainPath $Path) + '\' } catch { return $false }
    foreach ($root in @($env:ProgramW6432, $env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:ProgramData, $env:SystemRoot)) {
        if (-not $root) { continue }
        $prefix = $root.TrimEnd('\', '/') + '\'
        if ($full.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) { return $true }
    }
    return $false
}

function Test-SetupGuardFolder([string]$Dir) {
    # True when a folder can take the guard, or give it up, without anything else being lost: it
    # is not there, it is empty, or it holds nothing but the guard's own files.
    if (-not (Test-Path -LiteralPath $Dir)) { return $true }
    if (-not (Test-Path -LiteralPath $Dir -PathType Container)) { return $false }
    $own = $script:SetupGuardFiles + $script:SetupGuardLeftovers
    try {
        foreach ($item in @(Get-ChildItem -LiteralPath $Dir -Force -ErrorAction Stop)) {
            if ($item.PSIsContainer -or $own -notcontains $item.Name) { return $false }
        }
    } catch { return $false }
    return $true
}

function Test-SetupGuardDest([string]$Dir) {
    # True when the guard installer may run with administrator rights on this folder. It resets
    # the folder's permissions and removes what is not the guard's, so the folder must be one of
    # its own below Program Files, never a folder that something else uses.
    if ("$Dir" -notmatch '^[A-Za-z]:\\') { return $false }
    $below = $false
    foreach ($root in @($env:ProgramW6432, $env:ProgramFiles, ${env:ProgramFiles(x86)})) {
        if (-not $root) { continue }
        if ((Test-SetupInside $Dir $root) -and -not (Test-SetupSamePath $Dir $root)) { $below = $true }
    }
    if (-not $below) { return $false }
    return (Test-SetupGuardFolder $Dir)
}

function Test-SetupGuardLocked([string]$Dir) {
    # True when this window (not elevated) cannot open any of the guard's files for writing.
    # Nothing is written: a file that does open is closed again unchanged.
    foreach ($name in $script:SetupGuardFiles) {
        $file = Join-Path $Dir $name
        if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { return $false }
        $stream = $null
        try {
            $stream = [IO.File]::Open($file, [IO.FileMode]::Open, [IO.FileAccess]::Write, [IO.FileShare]::ReadWrite)
        } catch {
            continue
        }
        $stream.Close()
        return $false
    }
    return $true
}

function Invoke-SetupNative {
    # Run a program, show what it prints (unless -Quiet) and return @{ Code; Lines; Out }: Lines is
    # everything it printed, Out only its standard output (what a script parses). Its error
    # output is read as plain text, so a warning from the program never stops the script.
    param([string]$Exe, [string[]]$Arguments = @(), [switch]$Quiet, [string]$Indent = '')
    $lines = New-Object System.Collections.Generic.List[string]
    $out = New-Object System.Collections.Generic.List[string]
    # Windows PowerShell 5.1 puts quotes around an argument with a space but does not double a
    # backslash at its end, so "C:\my folder\" would swallow the arguments after it.
    $fixed = @()
    foreach ($a in @($Arguments)) {
        $word = "$a"
        if ($PSVersionTable.PSVersion.Major -lt 6 -and $word -match '\s' -and $word -match '(\\+)$') { $word += $matches[1] }
        $fixed += $word
    }
    $ErrorActionPreference = 'Continue'
    $code = 0
    try {
        & $Exe @fixed 2>&1 | ForEach-Object {
            $text = "$_"
            [void]$lines.Add($text)
            if ($_ -isnot [System.Management.Automation.ErrorRecord]) { [void]$out.Add($text) }
            if (-not $Quiet) { Write-Host ($Indent + $text) }
        }
        $code = $LASTEXITCODE
        if ($null -eq $code) { $code = 0 }
    } catch {
        $text = $_.Exception.Message
        [void]$lines.Add($text)
        if (-not $Quiet) { Write-Host ($Indent + $text) }
        $code = 127
    }
    return @{ Code = [int]$code; Lines = $lines.ToArray(); Out = $out.ToArray() }
}

function Get-SetupPythonVersion([string[]]$Command) {
    # The version of the Python a command runs, or $null when it runs none.
    if (-not $Command -or $Command.Count -eq 0) { return $null }
    $rest = @()
    if ($Command.Count -gt 1) { $rest = @($Command[1..($Command.Count - 1)]) }
    $code = 'import sys; print(sys.version_info[0], sys.version_info[1], sys.version_info[2])'
    $r = Invoke-SetupNative -Exe $Command[0] -Arguments ($rest + @('-c', $code)) -Quiet
    if ($r.Code -ne 0) { return $null }
    foreach ($line in $r.Lines) {
        if ("$line" -match '^\s*(\d+) (\d+) (\d+)\s*$') {
            return (New-Object Version([int]$matches[1], [int]$matches[2], [int]$matches[3]))
        }
    }
    return $null
}

function Get-SetupPythonList {
    # Every python.exe this PC lists as installed, as @{ Tag; Exe; Major; Minor; Plain }: the
    # registry entries the installers write (PEP 514), and the launcher's own list (`py -0p`,
    # which the old launcher and the Python install manager both answer without installing
    # anything). The launcher is never asked to RUN a version (`py -3.14 ...`): where no Python is
    # installed yet, the install manager answers that by downloading and installing one.
    $raw = @()
    foreach ($hive in @('HKCU:', 'HKLM:')) {
        foreach ($sub in @('Software\Python\PythonCore', 'Software\WOW6432Node\Python\PythonCore')) {
            $base = Join-Path $hive $sub
            if (-not (Test-Path -LiteralPath $base)) { continue }
            foreach ($key in @(Get-ChildItem -LiteralPath $base -ErrorAction SilentlyContinue)) {
                try {
                    $props = Get-ItemProperty -LiteralPath (Join-Path $key.PSPath 'InstallPath') -ErrorAction Stop
                } catch { continue }
                $exe = "$($props.ExecutablePath)"
                $folder = "$($props.'(default)')"
                if (-not $exe -and $folder) { $exe = Join-Path $folder 'python.exe' }
                if ($exe) { $raw += ,@("$($key.PSChildName)", $exe) }
            }
        }
    }
    $r = Invoke-SetupNative -Exe 'py' -Arguments @('-0p') -Quiet
    if ($r.Code -eq 0) {
        foreach ($line in $r.Out) {
            if ("$line" -match '^\s*-(?:V:)?(\S+)\s+(?:\*\s+)?(\S.*?\.exe)\s*\*?\s*$') { $raw += ,@($matches[1], $matches[2]) }
        }
    }
    # A Python from the Microsoft Store keeps its registry entries to itself and brings no
    # launcher: it is found by its package, and started through the package's own alias folder.
    try {
        foreach ($pkg in @(Get-AppxPackage -Name 'PythonSoftwareFoundation.Python.3.*' -ErrorAction Stop)) {
            if ("$($pkg.Name)" -match '\.Python\.(\d+\.\d+)$' -and $env:LOCALAPPDATA) {
                $raw += ,@($matches[1], (Join-Path $env:LOCALAPPDATA ('Microsoft\WindowsApps\{0}\python.exe' -f $pkg.PackageFamilyName)))
            }
        }
    } catch {}
    $list = @()
    $seen = @{}
    foreach ($pair in $raw) {
        $tag = "$($pair[0])" -replace '^.*/', ''
        $exe = "$($pair[1])".Trim()
        if (-not $exe -or -not (Test-Path -LiteralPath $exe -PathType Leaf)) { continue }
        $key = $exe.ToLowerInvariant()
        if ($seen.ContainsKey($key)) { continue }
        $seen[$key] = $true
        $major = 0
        $minor = 0
        if ($tag -match '^(\d+)\.(\d+)') { $major = [int]$matches[1]; $minor = [int]$matches[2] }
        $list += [pscustomobject]@{ Tag = $tag; Exe = $exe; Major = $major; Minor = $minor; Plain = ($tag -match '^\d+\.\d+$') }
    }
    return ,$list
}

function Find-SetupPython([string]$Root) {
    # The checkout's .venv when it runs, else an installed Python 3.12 or newer (the tested
    # versions first). $null when there is none. Looking never installs a Python: only programs
    # that are on this PC already are started, each by its own path.
    $min = New-Object Version(3, 12, 0)
    $venv = Join-Path $Root '.venv\Scripts\python.exe'
    $candidates = New-Object System.Collections.Generic.List[string]
    if (Test-Path -LiteralPath $venv -PathType Leaf) { $candidates.Add($venv) }
    $savedAuto = $env:PYTHON_MANAGER_AUTOMATIC_INSTALL
    $savedAllow = $env:PYLAUNCHER_ALLOW_INSTALL
    try {
        # Said to both launchers for as long as this looks around: install nothing on demand.
        $env:PYTHON_MANAGER_AUTOMATIC_INSTALL = 'false'
        $env:PYLAUNCHER_ALLOW_INSTALL = $null
        $installed = Get-SetupPythonList
        foreach ($v in @('3.14', '3.13', '3.12')) {
            foreach ($p in $installed) { if ($p.Plain -and $p.Tag -eq $v) { $candidates.Add($p.Exe) } }
        }
        foreach ($name in @('python.exe', 'python3.exe')) {
            $cmd = Get-Command $name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
            # A bare python.exe in WindowsApps is a pointer: to the Store (no Python yet), to a Store
            # Python (listed above by its package), or to the install manager, which can answer by
            # installing a Python. It is not started.
            if ($cmd -and "$($cmd.Source)" -and "$($cmd.Source)" -notmatch '\\WindowsApps\\') { $candidates.Add("$($cmd.Source)") }
        }
        foreach ($p in @($installed | Sort-Object -Property Major, Minor -Descending)) { $candidates.Add($p.Exe) }
        $tried = @{}
        foreach ($exe in $candidates) {
            $key = $exe.ToLowerInvariant()
            if ($tried.ContainsKey($key)) { continue }
            $tried[$key] = $true
            $ver = Get-SetupPythonVersion @($exe)
            if ($ver -and $ver -ge $min) {
                return [pscustomobject]@{ Command = @($exe); Version = $ver; IsVenv = ($exe -eq $venv) }
            }
        }
    } finally {
        $env:PYTHON_MANAGER_AUTOMATIC_INSTALL = $savedAuto
        $env:PYLAUNCHER_ALLOW_INSTALL = $savedAllow
    }
    return $null
}

function Test-SetupVenv([string]$Root) {
    # True when .venv has a Python that is new enough and the hub's packages import.
    $venv = Join-Path $Root '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $venv -PathType Leaf)) { return $false }
    $ver = Get-SetupPythonVersion @($venv)
    if (-not $ver -or $ver -lt (New-Object Version(3, 12, 0))) { return $false }
    $r = Invoke-SetupNative -Exe $venv -Arguments @('-c', 'import duckdb, fastapi, uvicorn, mcp, httpx') -Quiet
    return ($r.Code -eq 0)
}

function Get-SetupRequirementsMark([string]$Root) {
    # What tells one requirements.txt from another: its checksum.
    return (Get-FileHash -LiteralPath (Join-Path $Root 'requirements.txt') -Algorithm SHA256).Hash
}

function Test-SetupVenvCurrent([string]$Root) {
    # True when .venv is healthy and setup installed its packages from requirements.txt as it is
    # now (setup.ps1 notes the file's checksum in .venv\hub-requirements.sha256 after pip ran).
    if (-not (Test-SetupVenv $Root)) { return $false }
    $note = Join-Path $Root '.venv\hub-requirements.sha256'
    if (-not (Test-Path -LiteralPath $note -PathType Leaf)) { return $false }
    try {
        $have = "$(Get-Content -LiteralPath $note -TotalCount 1 -ErrorAction Stop)".Trim()
        return ($have -eq (Get-SetupRequirementsMark $Root))
    } catch { return $false }
}

function Invoke-SetupPython {
    # Run a Python command such as @('py', '-3.13') with more arguments. Returns @{ Code; Lines; Out }.
    param([string[]]$Command, [string[]]$Arguments = @(), [switch]$Quiet, [string]$Indent = '')
    $rest = @()
    if ($Command.Count -gt 1) { $rest = @($Command[1..($Command.Count - 1)]) }
    return (Invoke-SetupNative -Exe $Command[0] -Arguments ($rest + $Arguments) -Quiet:$Quiet -Indent $Indent)
}

function Get-SetupList($Value) {
    # A JSON list as a PowerShell array without empty entries (also for a missing or null value).
    return ,@(@($Value) | Where-Object { $null -ne $_ -and "$_" -ne '' })
}

function Invoke-HubSetup {
    # python -m hub.setup <arguments>, with --home / --data-dir added. Returns @{ Code; Lines; Out }.
    param([string[]]$EngineArgs, [switch]$Quiet, [string]$Indent = '')
    $command = @($script:SetupPython)
    if ($command.Count -eq 0) { throw 'no Python was chosen yet' }
    $rest = @()
    if ($command.Count -gt 1) { $rest = @($command[1..($command.Count - 1)]) }
    $all = $rest + @('-m', 'hub.setup') + $EngineArgs + $script:SetupGlobalArgs
    return (Invoke-SetupNative -Exe $command[0] -Arguments $all -Quiet:$Quiet -Indent $Indent)
}

function Get-HubSetupExport {
    # What hub.setup knows about this install, as an object (no tokens are part of it). Only the
    # command's standard output is read: a warning it writes next to the JSON is not part of it.
    $r = Invoke-HubSetup -EngineArgs @('export') -Quiet
    if ($r.Code -ne 0) { throw ('python -m hub.setup export failed: ' + ($r.Lines -join ' ')) }
    try { return (($r.Out -join "`n") | ConvertFrom-Json) }
    catch { throw ('python -m hub.setup export did not print JSON: ' + ($r.Lines -join ' ')) }
}

function Test-SetupCanAsk {
    # False when nobody can answer a question: no console, input comes from a file or a pipe,
    # or PowerShell was started with -NonInteractive.
    if (-not $script:SetupCanAsk) { return $false }
    try {
        if (-not [Environment]::UserInteractive -or [Console]::IsInputRedirected) { $script:SetupCanAsk = $false }
    } catch { $script:SetupCanAsk = $false }
    if ($script:SetupCanAsk) {
        foreach ($word in [Environment]::GetCommandLineArgs()) {
            if ("$word" -match '^-noni') { $script:SetupCanAsk = $false }
        }
    }
    return $script:SetupCanAsk
}

function Read-SetupAnswer([string]$Prompt) {
    # What the person typed (trimmed), or $null when nobody can be asked.
    if (-not (Test-SetupCanAsk)) { return $null }
    try {
        $answer = Read-Host -Prompt $Prompt
    } catch {
        $script:SetupCanAsk = $false
        return $null
    }
    if ($null -eq $answer) { return '' }
    return "$answer".Trim()
}

function Confirm-Setup([string]$Question) {
    # $true for a typed yes, $false for anything else, $null when nobody can be asked.
    $answer = Read-SetupAnswer ($Question + ' [y/N]')
    if ($null -eq $answer) { return $null }
    return ($answer -match '^(y|yes)$')
}

function ConvertTo-SetupDuetChoice([string]$Answer, [string[]]$Ids) {
    # What a typed answer to the Duet question means: 'none', 'all', or account names as 'a,b'.
    # $null when it is not understood (yes, a name that is no account here, nothing).
    $text = "$Answer".Trim().ToLowerInvariant()
    if ($text -match '^(n|no|none)$') { return 'none' }
    if ($text -eq 'all') { return 'all' }
    $names = @((Join-SetupIds @($text)) -split ',' | Where-Object { $_ })
    if ($names.Count -eq 0) { return $null }
    $known = @($Ids | Where-Object { $_ })
    foreach ($name in $names) {
        if ($known.Count -gt 0 -and $known -notcontains $name) { return $null }
    }
    return ($names -join ',')
}

function Test-SetupPort([int]$Port) {
    $client = New-Object Net.Sockets.TcpClient
    try { return ($client.ConnectAsync('127.0.0.1', $Port).Wait(500) -and $client.Connected) }
    catch { return $false }
    finally { $client.Dispose() }
}

function Wait-SetupHub([int]$Port, [int]$Seconds) {
    # True once GET /api/health on 127.0.0.1 answers 200.
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        try {
            $request = [Net.HttpWebRequest]::Create("http://127.0.0.1:$Port/api/health")
            $request.Proxy = $null
            $request.Timeout = 3000
            $response = $request.GetResponse()
            $status = [int]$response.StatusCode
            $response.Close()
            if ($status -eq 200) { return $true }
        } catch {}
        Start-Sleep -Milliseconds 1000
    }
    return $false
}

function Get-SetupPowerShell {
    return (Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe')
}

function Invoke-SetupScript {
    # Run one of the ops scripts in its own PowerShell and show what it prints.
    param([string]$Script, [string[]]$ScriptArgs = @(), [string]$Indent = '   ', [switch]$Quiet)
    $all = @('-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', $Script) + $ScriptArgs
    return (Invoke-SetupNative -Exe (Get-SetupPowerShell) -Arguments $all -Indent $Indent -Quiet:$Quiet)
}

function Start-SetupTask([string]$Name, [int]$Seconds = 15) {
    # Start a scheduled task and wait until Windows really runs it. $false when it does not start
    # within $Seconds: a task that runs only while you are signed in (setup registers them that
    # way) does not run where there is no signed-in desktop session, for example over a remote
    # shell, and Start-ScheduledTask says nothing about that. The caller then starts the script
    # itself.
    try { Start-ScheduledTask -TaskName $Name -ErrorAction Stop } catch { return $false }
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        $task = Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue
        if ($task -and "$($task.State)" -eq 'Running') { return $true }
        Start-Sleep -Milliseconds 500
    }
    return $false
}

function Start-SetupHidden([string]$Script, [string]$HubDir = '') {
    # Start a supervisor script (ops\start-hub.ps1, ops\start-rc.ps1) with no window, the way its
    # scheduled task does. It keeps running after this window closes.
    $text = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{0}"' -f $Script
    if ($HubDir) { $text += ' -HubDir "{0}"' -f $HubDir.TrimEnd('\', '/') }
    Start-Process -FilePath (Get-SetupPowerShell) -ArgumentList $text -WindowStyle Hidden | Out-Null
}

function Show-SetupFile([string]$Path, [string]$Indent = '   ', [int]$Last = 0) {
    # Print a text file (the last $Last lines when given).
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return }
    $lines = @(Get-Content -LiteralPath $Path -ErrorAction SilentlyContinue)
    if ($Last -gt 0 -and $lines.Count -gt $Last) { $lines = $lines[($lines.Count - $Last)..($lines.Count - 1)] }
    foreach ($line in $lines) { Write-Host ($Indent + $line) }
}

function Join-SetupIds([string[]]$Values) {
    # 'a,b' from -Duet a,b (PowerShell hands that over as two values) or from -Duet "a, b".
    # Profile ids, all and none are lower-case words, so -Duet All means all.
    $parts = @()
    foreach ($v in @($Values)) {
        foreach ($piece in ("$v" -split ',')) {
            $name = $piece.Trim().ToLowerInvariant()
            if ($name) { $parts += $name }
        }
    }
    return ($parts -join ',')
}
