<#
.SYNOPSIS
  Clean-install test of the README's install and uninstall, as a new standard Windows user (CI).

.DESCRIPTION
  Runs in the CI job (the runner's own account, an administrator) after Python has been
  installed for all users:

    1. creates a standard (not administrator) local user with a random password made here, kept
       in memory only and masked in the log;
    2. as that user (as-user.ps1): installs the stand-in for Claude Code, copies the kit into the
       user's home and runs setup.ps1 as the README writes it, with -Preset careful -Duet none -Yes
       (no console in CI);
    3. checks from outside: setup's exit code, `hub.setup doctor` (nothing missing; hooks, the
       scheduled task and the hub are ok), `hub status`, the web app's page and /api/health on
       the hub's port, the scheduled task registered for that user, the hub process running as
       that user, the hub's hooks in the user's settings.json, the stub's `claude mcp add`;
    4. as that user: uninstall.ps1 -Yes, then checks that the task, the hub, its hooks and the
       MCP registration are gone and the data folder stays (the README says it stays);
    5. as that user: uninstall.ps1 -Yes -Purge, then checks that the data folder is gone too.

  Exit code 0 only when every check passed. Logs and reports go to C:\ci-clean-install.
  It never prints the password.
#>
param(
    [string]$User = 'hubtester'
)

Set-StrictMode -Off
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$repo = (Resolve-Path (Join-Path $here '..\..')).Path
$report = 'C:\ci-clean-install'
$ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$script:Failed = @()

function Write-Check([bool]$Ok, [string]$What) {
    if ($Ok) { Write-Host "[pass] $What" -ForegroundColor Green }
    else { Write-Host "[FAIL] $What" -ForegroundColor Red; $script:Failed += $What }
}

function Read-Report([string]$Name) {
    $p = Join-Path $report $Name
    if (Test-Path -LiteralPath $p) { return [IO.File]::ReadAllText($p).Trim() }
    return $null
}

function Test-Port([int]$Port) {
    $c = New-Object Net.Sockets.TcpClient
    try { $c.Connect('127.0.0.1', $Port); return $true } catch { return $false } finally { $c.Close() }
}

# ---------------------------------------------------------------- 1. the user
New-Item -ItemType Directory -Force -Path $report | Out-Null
$alphabet = @((97..122) + (65..90) + (50..57) | ForEach-Object { [char]$_ })   # a-z, A-Z, 2-9
$bytes = New-Object byte[] 28
[Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
$plain = (-join ($bytes | ForEach-Object { $alphabet[$_ % $alphabet.Length] })) + '#7a'
Write-Host ('::add-mask::' + $plain)
$secure = ConvertTo-SecureString $plain -AsPlainText -Force
$plain = $null
New-LocalUser -Name $User -Password $secure -PasswordNeverExpires -AccountNeverExpires `
    -Description 'Claude Hub clean-install test' | Out-Null
if (-not (Get-LocalGroupMember -Group 'Users' -ErrorAction SilentlyContinue | Where-Object { $_.Name -like "*\$User" })) {
    Add-LocalGroupMember -Group 'Users' -Member $User
}
$admins = @(Get-LocalGroupMember -Group 'Administrators' | Where-Object { $_.Name -like "*\$User" })
Write-Check ($admins.Count -eq 0) "the test user $User is a standard user (not in Administrators)"
$cred = New-Object Management.Automation.PSCredential(".\$User", $secure)

# The kit as checked out, for the user to copy into its home (.git left out), and this script's
# partner where the user can read it. The report folder is the user's to write into.
& robocopy.exe $repo (Join-Path $report 'source') /MIR /XD .git /NFL /NDL /NJH /NJS /NP | Out-Null
Copy-Item -LiteralPath (Join-Path $here 'as-user.ps1') -Destination $report -Force
& icacls.exe $report /grant "${User}:(OI)(CI)M" | Out-Null

function Invoke-AsUser([string]$Phase) {
    $out = Join-Path $report "$Phase.out.txt"
    $err = Join-Path $report "$Phase.err.txt"
    $args = @('-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File',
              (Join-Path $report 'as-user.ps1'), '-Phase', $Phase, '-Report', $report)
    # Not -Wait: in Windows PowerShell 5.1 it also waits for every process the script started,
    # and the hub that setup starts keeps running. WaitForExit waits for this process only.
    $p = Start-Process -FilePath $ps -ArgumentList $args -Credential $cred -LoadUserProfile -PassThru `
        -WorkingDirectory $report -RedirectStandardOutput $out -RedirectStandardError $err
    $null = $p.Handle                    # keeps ExitCode readable after the wait
    if (-not $p.WaitForExit(900000)) { Write-Host "phase $Phase did not finish within 15 minutes"; return 99 }
    Write-Host "=== as $User, phase ${Phase}: exit code $($p.ExitCode)"
    if (Test-Path -LiteralPath $out) { Get-Content -LiteralPath $out | ForEach-Object { Write-Host "  $_" } }
    if (Test-Path -LiteralPath $err) { Get-Content -LiteralPath $err | ForEach-Object { Write-Host "  (stderr) $_" } }
    return $p.ExitCode
}

# ---------------------------------------------------------------- 2. install
$code = Invoke-AsUser 'install'
$userHome = (Get-CimInstance Win32_UserProfile | Where-Object { $_.LocalPath -like "*\$User" } | Select-Object -First 1).LocalPath
if (-not $userHome) { $userHome = Join-Path (Split-Path -Parent $env:USERPROFILE) $User }
Write-Host "the user's home: $userHome"
$dataDir = Join-Path $userHome '.claude-hub'
$settings = Join-Path $userHome '.claude\settings.json'
$stubLog = Join-Path $userHome 'claude-stub-calls.log'

# ---------------------------------------------------------------- 3. checks after setup
Write-Check ((Read-Report 'setup-exit.txt') -eq '0') 'setup.ps1 -Preset careful -Duet none -Yes exits with 0'
Write-Check ((Read-Report 'doctor-exit.txt') -eq '0') 'hub.setup doctor finds nothing missing (exit code 0)'
$doctor = @()
try {
    $parsed = (Read-Report 'doctor.json') | ConvertFrom-Json      # Windows PowerShell 5.1: one array object
    $doctor = @($parsed | ForEach-Object { $_ })
} catch { $doctor = @() }
$okText = @($doctor | Where-Object { $_.state -eq 'ok' } | ForEach-Object { "$($_.text)" })
Write-Check (@($doctor | Where-Object { $_.state -eq 'missing' }).Count -eq 0 -and $doctor.Count -gt 0) 'doctor: no check is missing'
Write-Check (@($okText | Where-Object { $_ -match '^profile default: hooks installed' }).Count -eq 1) 'doctor: the hooks are installed for the account'
Write-Check (@($okText | Where-Object { $_ -match '^profile default: signed in' }).Count -eq 1) 'doctor: the account counts as signed in (the stub)'
Write-Check (@($okText | Where-Object { $_ -match '^scheduled task .+: registered' }).Count -ge 1) 'doctor: the scheduled task is registered'
Write-Check (@($okText | Where-Object { $_ -match '^the hub answers on ' }).Count -eq 1) 'doctor: the hub answers'
Write-Check ((Read-Report 'status-exit.txt') -eq '0') 'hub status answers (exit code 0)'
$export = $null
try { $export = (Read-Report 'export.json') | ConvertFrom-Json } catch { $export = $null }
$port = 8787
if ($export -and $export.port) { $port = [int]$export.port }
Write-Check ($export -and "$($export.preset)" -eq 'careful') 'config.json names the careful preset'
try {
    $page = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:$port/" -TimeoutSec 20
    Write-Check ($page.StatusCode -eq 200 -and $page.Content -match '<html') "the web app's page is served on 127.0.0.1:$port"
} catch { Write-Check $false "the web app's page is served on 127.0.0.1:${port}: $($_.Exception.Message)" }
try {
    $health = Invoke-RestMethod -Uri "http://127.0.0.1:$port/api/health" -TimeoutSec 20
    Write-Check ($null -ne $health) '/api/health answers'
} catch { Write-Check $false "/api/health answers: $($_.Exception.Message)" }
$taskName = 'ClaudeHub'
if ($export -and $export.tasks -and $export.tasks.hub) { $taskName = "$($export.tasks.hub)" }
$task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
Write-Check ($null -ne $task) "the scheduled task $taskName exists"
if ($task) {
    Write-Check ("$($task.Principal.UserId)" -match [regex]::Escape($User)) "the task runs as $User ($($task.Principal.UserId), $($task.Principal.LogonType), $($task.Principal.RunLevel))"
    Write-Check (@($task.Triggers | Where-Object { $_.CimClass.CimClassName -eq 'MSFT_TaskLogonTrigger' }).Count -ge 1) 'the task starts at sign-in'
}
$hubProc = @(Get-CimInstance Win32_Process | Where-Object { "$($_.CommandLine)" -match '\-m hub serve' })
$owners = @($hubProc | ForEach-Object { (Invoke-CimMethod -InputObject $_ -MethodName GetOwner).User })
Write-Check ($hubProc.Count -ge 1 -and @($owners | Where-Object { $_ -ne $User }).Count -eq 0) "the hub process runs as $User"
$settingsText = ''
if (Test-Path -LiteralPath $settings) { $settingsText = [IO.File]::ReadAllText($settings) }
Write-Check ($settingsText -match 'forward\.py' -and $settingsText -match 'SessionStart') "the hub's hooks are in $settings"
$calls = ''
if (Test-Path -LiteralPath $stubLog) { $calls = [IO.File]::ReadAllText($stubLog) }
Write-Check ($calls -match 'mcp add -s user claude-hub') 'setup registered the claude-hub tools (claude mcp add, seen by the stub)'

# ---------------------------------------------------------------- 4. uninstall (data folder stays)
$code = Invoke-AsUser 'uninstall'
Write-Check ((Read-Report 'uninstall-exit.txt') -eq '0') 'uninstall.ps1 -Yes exits with 0'
Write-Check ($null -eq (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue)) "the scheduled task $taskName is gone"
Start-Sleep -Seconds 3
Write-Check (-not (Test-Port $port)) "nothing listens on 127.0.0.1:$port any more"
Write-Check (@(Get-CimInstance Win32_Process | Where-Object { "$($_.CommandLine)" -match '\-m hub serve' }).Count -eq 0) 'no hub process is left'
$after = ''
if (Test-Path -LiteralPath $settings) { $after = [IO.File]::ReadAllText($settings) }
Write-Check ($after -notmatch 'forward\.py') "the hub's hooks are out of $settings (the file setup created is deleted: $(-not (Test-Path -LiteralPath $settings)))"
$calls = ''
if (Test-Path -LiteralPath $stubLog) { $calls = [IO.File]::ReadAllText($stubLog) }
Write-Check ($calls -match 'mcp remove claude-hub') 'uninstall removed the claude-hub tools (claude mcp remove, seen by the stub)'
Write-Check (Test-Path -LiteralPath $dataDir) "the data folder $dataDir stays without -Purge, as the README says"

# ---------------------------------------------------------------- 5. -Purge
$code = Invoke-AsUser 'purge'
Write-Check ((Read-Report 'purge-exit.txt') -eq '0') 'uninstall.ps1 -Yes -Purge exits with 0'
Write-Check (-not (Test-Path -LiteralPath $dataDir)) "the data folder $dataDir is gone after -Purge"
$left = @(Get-ScheduledTask -ErrorAction SilentlyContinue | Where-Object { "$($_.Principal.UserId)" -match [regex]::Escape($User) })
Write-Check ($left.Count -eq 0) "no scheduled task of $User is left"

# ---------------------------------------------------------------- the result
if (Test-Path -LiteralPath $stubLog) { Copy-Item -LiteralPath $stubLog -Destination $report -Force }
Write-Host ''
if ($script:Failed.Count -gt 0) {
    Write-Host ("{0} check(s) failed:" -f $script:Failed.Count) -ForegroundColor Red
    $script:Failed | ForEach-Object { Write-Host "  - $_" }
    exit 1
}
Write-Host 'Every check passed.' -ForegroundColor Green
exit 0
