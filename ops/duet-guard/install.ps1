<#
.SYNOPSIS
  Install (or remove) the Duet guard in a folder where only Administrators and SYSTEM can write
  (%ProgramFiles%\ClaudeCode\duet unless -Dest names another). Must run elevated.

.DESCRIPTION
  Puts four files into that folder:
    guard.ps1, blocked-domains.txt   copies of the files in this folder
    duet-settings.json               this folder's template with this PC filled in: where the guard
                                     and Windows PowerShell are, and deny rules for the folders below
    guard-paths.json                 the folders the guard protects on this PC: the hub's checkout,
                                     the hub's data dir and every Remote Control folder
  and locks the folder down:
    - inheritance off; explicit ACEs only: SYSTEM and Administrators Full control,
      Users Read & execute (no write, no CREATOR OWNER, nothing inherited from Program Files)
    - files inherit only those ACEs; owner = Administrators
  Then it verifies: neither the folder, its files nor its parent folder is owned by, or writable
  for, Users / Authenticated Users / Everyone / the current user or its groups (the same test
  start-rc.ps1 makes), the installed guard denies known-bad calls (a key file, a blocked site, a
  write to the hub's scripts and to each Remote Control folder's briefing) and allows a harmless
  one, and a write attempted from a NON-elevated (Basic User) token fails.

  The folders to protect come from the parameters (setup.ps1 passes them), else from config.json
  in the hub's data dir. The guard only knows what was written into guard-paths.json: run this
  again after connecting another account to Claude Duet or after moving the checkout
  (start-rc.ps1 notices a folder the guard does not know and runs that profile in auto mode).

  start-rc.ps1 passes --settings "<folder>\duet-settings.json" to the Remote Control servers and
  runs them in bypassPermissions only when these files are present and not user-writable; restart
  the servers after installing:
    .\ops\start-rc.ps1 -Stop ; Start-ScheduledTask ClaudeHubRC     (or your own task name)

.PARAMETER Uninstall
  Remove the guard's folder (and its ClaudeCode parent when that is left empty). Elevated too.
  Refused, like an install, when the folder holds anything that is not the guard's (see -Dest).
.PARAMETER Dest
  The guard's folder. Default %ProgramFiles%\ClaudeCode\duet, which is where config.json's
  guard_settings points unless it was changed. This script takes the folder over (it sets its
  permissions and owner, and -Uninstall deletes it), so it only accepts a folder that is missing,
  empty, or already the guard's own: one that holds nothing but guard.ps1, blocked-domains.txt,
  duet-settings.json and guard-paths.json (and probe-new.txt, which an interrupted install can
  leave). A drive, and Program Files, ProgramData, the Windows folder or a home folder itself,
  are never accepted. Nothing in the folder is ever deleted except those files.
.PARAMETER RepoRoot
  The hub's checkout. Default: the checkout this script is in.
.PARAMETER DataDir
  The hub's data dir. Default (with any of -RepoRoot, -DataDir, -RcDirs, -UserHome given):
  <UserHome>\.claude-hub.
.PARAMETER UserHome
  The home folder of the user whose sessions the guard watches (the guard reads ~ as this
  folder when USERPROFILE is not set). Default: this window's USERPROFILE.
.PARAMETER StageOnly
  Write the same four files into -Dest (a scratch folder) without elevation and without locking
  it down, and run the self-test: a preview, and what the tests use. A staged guard is never used
  for bypass: start-rc.ps1 rejects a guard folder the user can write.
.PARAMETER RcDirs
  The Remote Control folders, separated by | . With -RepoRoot, -DataDir or -UserHome given, nothing
  is read from config.json (an empty -RcDirs then means: no Remote Control folders).
.PARAMETER LogFile
  Also write everything this script says into this file (setup.ps1 shows it afterwards).

.EXAMPLE
  # from an elevated Windows PowerShell, in the checkout:
  powershell -NoProfile -ExecutionPolicy Bypass -File .\ops\duet-guard\install.ps1
  powershell -NoProfile -ExecutionPolicy Bypass -File .\ops\duet-guard\install.ps1 -Uninstall
#>
[CmdletBinding()]
param(
    [switch]$Uninstall,
    [string]$Dest = '',
    [string]$RepoRoot = '',
    [string]$DataDir = '',
    [string]$RcDirs = '',
    [string]$UserHome = '',
    [switch]$StageOnly,
    [string]$LogFile = ''
)
$ErrorActionPreference = 'Stop'
$src = $PSScriptRoot
if (-not $src) { $src = Split-Path -Parent $MyInvocation.MyCommand.Path }
$copied = @('guard.ps1', 'blocked-domains.txt')
$files = $copied + @('duet-settings.json', 'guard-paths.json')
$leftovers = @('probe-new.txt')      # what an interrupted install can leave next to them
$ps =Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$icacls = Join-Path $env:SystemRoot 'System32\icacls.exe'
$SID_SYSTEM = 'S-1-5-18'; $SID_ADMINS = 'S-1-5-32-544'; $SID_USERS = 'S-1-5-32-545'

function Say([string]$msg = '', [string]$color = '') {
    if ($color) { Write-Host $msg -ForegroundColor $color } else { Write-Host $msg }
    if ($LogFile) { try { Add-Content -LiteralPath $LogFile -Value $msg -Encoding UTF8 } catch {} }
}
function Stop-Install([string]$msg, [int]$code) { Say $msg 'Red'; exit $code }

$programFiles = $env:ProgramW6432
if (-not $programFiles) { $programFiles = $env:ProgramFiles }
if (-not $programFiles) { $programFiles = 'C:\Program Files' }
if (-not $Dest) {
    if ($StageOnly) { Stop-Install '-StageOnly needs -Dest <a scratch folder>.' 1 }
    $Dest = Join-Path $programFiles 'ClaudeCode\duet'
}
$Dest = [IO.Path]::GetFullPath($Dest).TrimEnd('\')

function Test-Under([string]$path, [string]$root) {
    if (-not $root) { return $false }
    $r = $root.TrimEnd('\') + '\'
    return ($path + '\').StartsWith($r, [StringComparison]::OrdinalIgnoreCase)
}

if ($StageOnly) {
    foreach ($root in @($programFiles, ${env:ProgramFiles(x86)}, $env:ProgramData, $env:SystemRoot)) {
        if (Test-Under $Dest $root) { Stop-Install "-StageOnly writes an unprotected copy: give it a scratch folder, not $Dest." 1 }
    }
} else {
    $principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        Say 'install.ps1 must run elevated (as Administrator): it writes to a protected folder and sets its permissions.' 'Red'
        Say 'Run it from an elevated Windows PowerShell, for example:'
        Say ("  Start-Process powershell -Verb RunAs -ArgumentList '-NoProfile -ExecutionPolicy Bypass -NoExit -File `"{0}`"{1}'" -f $MyInvocation.MyCommand.Path, $(if ($Uninstall) { ' -Uninstall' } else { '' }))
        Say 'setup.ps1 -Preset full does this for you and passes the folders to protect.'
        exit 1
    }
}

function Invoke-Icacls([string[]]$argv) {
    $out = & $icacls @argv 2>&1
    if ($LASTEXITCODE -ne 0) { throw "icacls $($argv -join ' ') failed ($LASTEXITCODE): $out" }
}

function Get-DestProblem([string]$path) {
    # Why $path must not become the guard's folder, or be removed as it ('' when it may). This
    # script takes its folder over: it sets the permissions and the owner of everything in it, and
    # -Uninstall deletes it. So the folder must be missing, empty, or hold nothing but the guard's
    # own files, and it is never a drive or a folder Windows and its users live in. Only looks.
    $root = [IO.Path]::GetPathRoot($path)
    if (-not $root -or $path.TrimEnd('\') -ieq $root.TrimEnd('\')) { return 'it is a whole drive, not a folder' }
    $userProfile = [Environment]::GetFolderPath('UserProfile')
    $taken = @($programFiles, $env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:ProgramData, $env:SystemRoot,
               $env:USERPROFILE, $UserHome, $userProfile)
    if ($userProfile) { $taken += (Split-Path -Parent $userProfile) }      # the folder of all home folders
    foreach ($folder in $taken) {
        if (-not $folder) { continue }
        try { $full = [IO.Path]::GetFullPath($folder).TrimEnd('\') } catch { continue }
        if ($path.TrimEnd('\') -ieq $full) { return 'it is a folder of Windows, or a home folder, itself' }
    }
    if (Test-Path -LiteralPath $path -PathType Leaf) { return 'it is a file, not a folder' }
    if (-not (Test-Path -LiteralPath $path)) { return '' }
    try { $inside = @(Get-ChildItem -LiteralPath $path -Force -ErrorAction Stop) }
    catch { return "what it holds can't be listed ($($_.Exception.Message))" }
    $other = @($inside | Where-Object { $_.PSIsContainer -or ($files + $leftovers) -notcontains $_.Name } | ForEach-Object { $_.Name })
    if (-not $other.Count) { return '' }
    $names = @($other | Select-Object -First 5) -join ', '
    if ($other.Count -gt 5) { $names += " and $($other.Count - 5) more" }
    return "it holds what is not the guard's ($names)"
}

$why = Get-DestProblem $Dest
if ($why -and $Uninstall) { Stop-Install "$Dest does not look like the guard's folder: $why; nothing removed." 1 }
if ($why) {
    Say "Not using $Dest as the guard's folder: $why." 'Red'
    Say 'This script takes its folder over (permissions, owner, and -Uninstall deletes it), so -Dest must be a'
    Say "folder that is missing, empty, or already the guard's own. Nothing was changed."
    exit 1
}

if ($Uninstall) {
    if (Test-Path -LiteralPath $Dest) {
        Remove-Item -LiteralPath $Dest -Recurse -Force
        Say "Removed $Dest"
    } else {
        Say "$Dest is not there; nothing to remove."
    }
    $parent = Split-Path -Parent $Dest
    if ((Test-Path -LiteralPath $parent) -and (Split-Path -Leaf $parent) -eq 'ClaudeCode' -and
        -not (Get-ChildItem -LiteralPath $parent -Force | Select-Object -First 1)) {
        Remove-Item -LiteralPath $parent -Force
        Say "Removed empty $parent"
    }
    Say ''
    Say 'Remote Control servers fall back to auto mode at their next start.'
    Say 'Restart them now:  .\ops\start-rc.ps1 -Stop ; Start-ScheduledTask ClaudeHubRC   (or your own task name)'
    exit 0
}

# ---------------------------------------------------------------- the folders to protect
$explicit = [bool]($RepoRoot -or $DataDir -or $RcDirs -or $UserHome)
if (-not $RepoRoot) { $RepoRoot = Split-Path -Parent (Split-Path -Parent $src) }
$rcList = @()
if ($explicit) {
    if (-not $UserHome) { $UserHome = $env:USERPROFILE }
    if (-not $DataDir) { $DataDir = [IO.Path]::Combine($UserHome, '.claude-hub') }
    $rcList = @("$RcDirs" -split '\|' | ForEach-Object { $_.Trim().Trim('"') } | Where-Object { $_ })
} else {
    # Started by hand: read config.json of the user this window runs as (data only, no program is run).
    . (Join-Path (Split-Path -Parent $src) 'hub-common.ps1')
    $hub = Get-HubSettings -Root $RepoRoot
    $UserHome = $hub.UserHome
    $DataDir = $hub.DataDir
    $rcList = @($hub.Profiles | Where-Object { $_.RemoteControl } | ForEach-Object { $_.RcDir })
    if (-not $hub.Initialized) {
        Say "NOTE: no profiles found in $($hub.ConfigPath)." 'Yellow'
        Say '      If this window runs as another account than the one that uses the hub, start the install from'
        Say '      setup.ps1 instead, or pass -UserHome, -DataDir and -RcDirs.'
    }
}
$RepoRoot = [IO.Path]::GetFullPath($RepoRoot).TrimEnd('\')
$DataDir = [IO.Path]::GetFullPath($DataDir).TrimEnd('\')
$UserHome = [IO.Path]::GetFullPath($UserHome).TrimEnd('\')
$rcList = @($rcList | ForEach-Object { [IO.Path]::GetFullPath($_).TrimEnd('\') } | Select-Object -Unique)

# ---------------------------------------------------------------- validate the sources
foreach ($f in $copied + @('duet-settings.json')) {
    if (-not (Test-Path -LiteralPath (Join-Path $src $f) -PathType Leaf)) { throw "missing source file: $(Join-Path $src $f)" }
}
$tokens = $null; $errors = $null
[void][System.Management.Automation.Language.Parser]::ParseFile((Join-Path $src 'guard.ps1'), [ref]$tokens, [ref]$errors)
if ($errors -and $errors.Count) { throw "guard.ps1 has parse errors: $($errors[0].Message)" }
$domains = @(Get-Content -LiteralPath (Join-Path $src 'blocked-domains.txt') | Where-Object { $_.Trim() -and -not $_.Trim().StartsWith('#') })
if ($domains.Count -lt 10) { throw 'blocked-domains.txt looks empty' }

# ---------------------------------------------------------------- build the two generated files
function ConvertTo-JsonText([string]$s) { return $s.Replace('\', '\\').Replace('"', '\"') }
function ConvertTo-RulePath([string]$p) {
    # C:\Users\alex\x -> //c/Users/alex/x, the absolute form in Claude Code permission rules.
    # $null for a path that can't be written as a rule (not on a drive letter, or with brackets).
    if ($p -notmatch '^([A-Za-z]):(?:[\\/](.*))?$') { return $null }
    $rest = ([string]$matches[2]).Replace('\', '/').Trim('/')
    if ($rest -match '[()]') { return $null }
    $out = '//' + $matches[1].ToLowerInvariant()
    if ($rest) { $out += '/' + $rest }
    return $out
}
$rules = New-Object System.Collections.Generic.List[string]
$skipped = New-Object System.Collections.Generic.List[string]
function Add-Rules([string]$folder, [string[]]$patterns) {
    $base = ConvertTo-RulePath $folder
    if (-not $base) { [void]$skipped.Add($folder); return }
    foreach ($pat in $patterns) {
        $rule = $pat.Replace('<P>', $base)
        if (-not $rules.Contains($rule)) { [void]$rules.Add($rule) }
    }
}
Add-Rules $RepoRoot @('Edit(<P>/hooks/**)', 'Edit(<P>/ops/**)', 'Edit(<P>/templates/**)', 'Edit(<P>/setup.ps1)', 'Edit(<P>/uninstall.ps1)', 'Edit(<P>/hub/setup.py)')
Add-Rules $DataDir @('Read(<P>/config.json)', 'Edit(<P>/config.json)', 'Edit(<P>/connector.json)', 'Edit(<P>/setup-state.json)')
foreach ($rc in $rcList) {
    Add-Rules $rc @('Edit(<P>/CLAUDE.md)', 'Edit(<P>/CLAUDE.local.md)', 'Edit(<P>/.claude/**)', 'Edit(<P>/.mcp.json)')
    # The CLAUDE.md of every folder above a Remote Control folder loads into its sessions too.
    $up = Split-Path -Parent $rc
    while ($up) {
        Add-Rules $up @('Edit(<P>/CLAUDE.md)', 'Edit(<P>/CLAUDE.local.md)')
        $up = Split-Path -Parent $up
    }
}
Add-Rules (Split-Path -Parent $Dest) @('Edit(<P>/**)')

$guardPath = Join-Path $Dest 'guard.ps1'
$template = [IO.File]::ReadAllText((Join-Path $src 'duet-settings.json'), [Text.Encoding]::UTF8)
foreach ($need in '"{{MACHINE_RULES}}"', '{{POWERSHELL}}', '{{GUARD}}') {
    if (-not $template.Contains($need)) { throw "duet-settings.json: the template has no $need" }
}
$ruleLines = ($rules | ForEach-Object { '"' + (ConvertTo-JsonText $_) + '"' }) -join ",`n      "
$settingsText = $template.Replace('"{{MACHINE_RULES}}"', $ruleLines).Replace('{{POWERSHELL}}', (ConvertTo-JsonText $ps)).Replace('{{GUARD}}', (ConvertTo-JsonText $guardPath))
$settings = $settingsText | ConvertFrom-Json      # must still be JSON
$hook = $settings.hooks.PreToolUse[0].hooks[0]
if ($settings.permissions.defaultMode -ne 'bypassPermissions') { throw 'duet-settings.json: permissions.defaultMode is not bypassPermissions' }
if ($hook.args[-1] -ne $guardPath -or $hook.command -ne $ps) { throw "duet-settings.json: the hook doesn't run $guardPath" }
if ($hook.onFailure -ne 'block') { throw 'duet-settings.json: the hook is not set to block on failure' }
$pathsText = [ordered]@{ version = 1; user_home = $UserHome; repo_root = $RepoRoot; data_dir = $DataDir; rc_dirs = @($rcList) } |
    ConvertTo-Json -Depth 4
$utf8 = New-Object Text.UTF8Encoding($false)

# ---------------------------------------------------------------- copy + lock down
if (-not (Test-Path -LiteralPath $Dest)) { New-Item -ItemType Directory -Force -Path $Dest | Out-Null }
if (-not $StageOnly) {
    # Start from a clean ACL on the folder (in case an earlier install or a user changed it).
    Invoke-Icacls @($Dest, '/reset')
    Invoke-Icacls @($Dest, '/inheritance:r', '/grant:r', "*${SID_SYSTEM}:(OI)(CI)F", "*${SID_ADMINS}:(OI)(CI)F", "*${SID_USERS}:(OI)(CI)RX")
}
foreach ($f in $copied) { Copy-Item -LiteralPath (Join-Path $src $f) -Destination (Join-Path $Dest $f) -Force }
[IO.File]::WriteAllText((Join-Path $Dest 'duet-settings.json'), $settingsText, $utf8)
[IO.File]::WriteAllText((Join-Path $Dest 'guard-paths.json'), $pathsText, $utf8)
# What an interrupted install left behind goes. Nothing else is ever deleted: the folder held
# nothing else when it was checked above, and the check below reports what turned up since.
foreach ($f in $leftovers) { Remove-Item -LiteralPath (Join-Path $Dest $f) -Force -ErrorAction SilentlyContinue }
if (-not $StageOnly) {
    # Files: only what they inherit from the folder.
    Invoke-Icacls @((Join-Path $Dest '*'), '/reset')
    Invoke-Icacls @($Dest, '/setowner', "*$SID_ADMINS", '/T')
}

# ---------------------------------------------------------------- verify
$problems = New-Object System.Collections.Generic.List[string]
foreach ($item in @(Get-ChildItem -LiteralPath $Dest -Force | Where-Object { $_.PSIsContainer -or $files -notcontains $_.Name })) {
    $problems.Add("$($item.FullName): not one of the guard's files (it was put there during the install); remove it and install again")
}
if (-not $StageOnly) {
    $writeRights =[Security.AccessControl.FileSystemRights]'Write, AppendData, CreateFiles, CreateDirectories, WriteData, Delete, DeleteSubdirectoriesAndFiles, ChangePermissions, TakeOwnership, WriteAttributes, WriteExtendedAttributes'
    $meId = [Security.Principal.WindowsIdentity]::GetCurrent()
    $me = $meId.User.Value
    # The same SIDs start-rc.ps1 treats as "this user" (its groups minus Administrators), so an OK here
    # means start-rc.ps1 accepts the install too. The parent folder counts: whoever can write or own
    # it can delete and replace the guard's folder.
    $untrusted = @('S-1-1-0', 'S-1-5-11', $SID_USERS, 'S-1-5-4', 'S-1-3-0', 'S-1-15-2-1', $me) +
                 @($meId.Groups | ForEach-Object { $_.Value } | Where-Object { $_ -ne $SID_ADMINS })
    foreach ($item in @(Get-Item -LiteralPath (Split-Path -Parent $Dest) -Force) + @(Get-Item -LiteralPath $Dest -Force) + @(Get-ChildItem -LiteralPath $Dest -Force)) {
        $acl = Get-Acl -LiteralPath $item.FullName
        try { $owner = (New-Object Security.Principal.NTAccount($acl.Owner)).Translate([Security.Principal.SecurityIdentifier]).Value } catch { $owner = '' }
        if ($owner -eq $me) { $problems.Add("$($item.FullName): owned by $($meId.Name), who could change its permissions") }
        foreach ($ace in $acl.Access) {
            if ($ace.AccessControlType -ne 'Allow' -or ($ace.PropagationFlags -band [Security.AccessControl.PropagationFlags]::InheritOnly)) { continue }
            try { $sid = $ace.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value } catch { $sid = "$($ace.IdentityReference)" }
            if ($untrusted -contains $sid -and ($ace.FileSystemRights -band $writeRights)) {
                $problems.Add("$($item.FullName): $($ace.IdentityReference) has $($ace.FileSystemRights)")
            }
        }
    }
}

# The installed guard must deny known-bad calls and allow a harmless one. It runs with the hub
# user's home folder, as it will inside that user's sessions.
function Invoke-Guard($call) {
    $json = $call | ConvertTo-Json -Compress -Depth 5
    $psi = New-Object Diagnostics.ProcessStartInfo
    $psi.FileName = $ps
    $psi.Arguments = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$guardPath`""
    $psi.UseShellExecute = $false; $psi.CreateNoWindow = $true
    $psi.RedirectStandardInput = $true; $psi.RedirectStandardOutput = $true; $psi.RedirectStandardError = $true
    $psi.EnvironmentVariables['USERPROFILE'] = $UserHome
    $p = [Diagnostics.Process]::Start($psi)
    $bytes = [Text.Encoding]::UTF8.GetBytes($json)
    $p.StandardInput.BaseStream.Write($bytes, 0, $bytes.Length)
    $p.StandardInput.Close()
    $null = $p.StandardOutput.ReadToEnd(); $null = $p.StandardError.ReadToEnd()
    if (-not $p.WaitForExit(15000)) { try { $p.Kill() } catch {}; return -1 }
    return $p.ExitCode
}
$tests = New-Object System.Collections.Generic.List[object]
$tests.Add(@{ What = 'reading a private key'; Want = 2; Call = @{ tool_name = 'Read'; tool_input = @{ file_path = 'C:\guard-selftest\.ssh\id_rsa' }; cwd = 'C:\' } })
$tests.Add(@{ What = 'opening a blocked site'; Want = 2; Call = @{ tool_name = 'mcp__claude-in-chrome__navigate'; tool_input = @{ url = 'https://www.paypal.com/' }; cwd = 'C:\' } })
$tests.Add(@{ What = "writing the hub's scripts"; Want = 2; Call = @{ tool_name = 'Write'; tool_input = @{ file_path = [IO.Path]::Combine($RepoRoot, 'ops\start-rc.ps1'); content = 'x' }; cwd = 'C:\' } })
$tests.Add(@{ What = "reading the hub's token file"; Want = 2; Call = @{ tool_name = 'Read'; tool_input = @{ file_path = [IO.Path]::Combine($DataDir, 'config.json') }; cwd = 'C:\' } })
foreach ($rc in $rcList) {
    $tests.Add(@{ What = "writing the briefing in $rc"; Want = 2; Call = @{ tool_name = 'Write'; tool_input = @{ file_path = [IO.Path]::Combine($rc, 'CLAUDE.md'); content = 'x' }; cwd = 'C:\' } })
}
$tests.Add(@{ What = 'a harmless command'; Want = 0; Call = @{ tool_name = 'Bash'; tool_input = @{ command = 'git status' }; cwd = 'C:\' } })
$selfTest = New-Object System.Collections.Generic.List[string]
foreach ($t in $tests) {
    $code = Invoke-Guard $t.Call
    $verdict = 'denied'
    if ($code -eq 0) { $verdict = 'allowed' } elseif ($code -ne 2) { $verdict = "exit $code" }
    $selfTest.Add("$($t.What): $verdict")
    if ($code -ne $t.Want) { $problems.Add("guard self-test: $($t.What) gave exit $code, expected $($t.Want)") }
}

# A write from a non-elevated token must fail. runas /trustlevel:0x20000 = Basic User token
# (Administrators group disabled), the same rights a session has.
$probeResult = 'not run (staged copy)'
if (-not $StageOnly) {
    $probeOut = Join-Path $env:TEMP ("duet-guard-probe-{0}.txt" -f [Guid]::NewGuid().ToString('N'))
    $probeScript = @"
`$r = @()
foreach (`$t in @('$((Join-Path $Dest 'probe-new.txt').Replace("'", "''"))', '$($guardPath.Replace("'", "''"))', '$((Join-Path $Dest 'duet-settings.json').Replace("'", "''"))', '$((Join-Path $Dest 'guard-paths.json').Replace("'", "''"))')) {
  try { [IO.File]::AppendAllText(`$t, '') ; `$r += "WRITABLE `$t" } catch { `$r += "DENIED `$t" }
}
`$r | Set-Content -LiteralPath '$($probeOut.Replace("'", "''"))' -Encoding UTF8
"@
    $enc = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($probeScript))
    & (Join-Path $env:SystemRoot 'System32\runas.exe') /trustlevel:0x20000 "$ps -NoProfile -NonInteractive -EncodedCommand $enc" | Out-Null
    $deadline = (Get-Date).AddSeconds(20)
    while (-not (Test-Path -LiteralPath $probeOut) -and (Get-Date) -lt $deadline) { Start-Sleep -Milliseconds 250 }
    Start-Sleep -Milliseconds 300
    if (Test-Path -LiteralPath $probeOut) {
        $lines = @(Get-Content -LiteralPath $probeOut)
        Remove-Item -LiteralPath $probeOut -Force -ErrorAction SilentlyContinue
        if ($lines | Where-Object { $_ -like 'WRITABLE*' }) {
            foreach ($l in ($lines | Where-Object { $_ -like 'WRITABLE*' })) { $problems.Add("non-elevated write succeeded: $l") }
            $probeResult = 'FAILED (a non-elevated write succeeded)'
        } else { $probeResult = "ok ($($lines.Count) non-elevated writes denied)" }
    } else {
        $probeResult = 'could not run (runas /trustlevel produced no result); the ACL check above still applies'
    }
    if (Test-Path -LiteralPath (Join-Path $Dest 'probe-new.txt')) { Remove-Item -LiteralPath (Join-Path $Dest 'probe-new.txt') -Force }
}

if ($StageOnly) { Say "Staged to $Dest (NOT locked down: a preview, never used for bypass)" } else { Say "Installed to $Dest" }
foreach ($f in $files) {
    $h = (Get-FileHash -LiteralPath (Join-Path $Dest $f) -Algorithm SHA256).Hash.Substring(0, 16)
    Say ("  {0,-22} sha256 {1}..." -f $f, $h)
}
Say '  protects:'
Say "    the hub's checkout   $RepoRoot  (hooks, ops, templates, setup scripts)"
Say "    the hub's data dir   $DataDir  (config.json, connector.json, setup-state.json)"
if ($rcList.Count) { foreach ($rc in $rcList) { Say "    Remote Control       $rc  (CLAUDE.md, .claude, .mcp.json; CLAUDE.md of the folders above it)" } }
else { Say '    Remote Control       (no folder: no profile is connected to Claude Duet)' }
foreach ($s in $skipped) { Say "  NOTE: no settings deny rule could be written for $s (the guard itself still protects it)" 'Yellow' }
Say '  guard self-test:'
foreach ($s in $selfTest) { Say "    $s" }
Say "  non-elevated write probe: $probeResult"
if (-not $StageOnly) { & $icacls $Dest | ForEach-Object { Say "  $_" } }
if ($problems.Count) {
    Say ''
    Say 'PROBLEMS: the guard is NOT safe to rely on. start-rc.ps1 will keep the servers in auto mode.' 'Red'
    foreach ($p in $problems) { Say "  - $p" 'Red' }
    exit 2
}
Say ''
if ($StageOnly) { Say 'OK (staged copy).' 'Green'; exit 0 }
Say 'OK. Restart the Remote Control servers so they pick up the guard:' 'Green'
Say '  .\ops\start-rc.ps1 -Stop ; Start-ScheduledTask ClaudeHubRC   (or your own task name)'
exit 0
