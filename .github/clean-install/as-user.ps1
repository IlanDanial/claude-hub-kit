<#
.SYNOPSIS
  The part of the clean-install test that runs as the new standard Windows user (CI only).

.DESCRIPTION
  run.ps1 starts this script as that user, once per phase:

    install    put Claude Code's stand-in on the user's PATH (see below), copy the kit into the
               user's home (README, Install step 1), run setup.ps1 the way the README writes it
               (step 3), then ask `hub.setup doctor` and `hub status` as that user
    uninstall  uninstall.ps1 as the README writes it
    purge      uninstall.ps1 -Purge (the README's way to delete the data folder too)

  Claude Code itself cannot be installed and signed in on a CI machine. A stub stands in for
  the `claude` command, in the place Claude Code's own installer uses (<home>\.local\bin, added
  to the user's PATH). It answers `--version` (2.1.400), `auth status` (signed in) and `agents`
  (no sessions), does nothing else, and writes every call to <home>\claude-stub-calls.log.

  Everything this script prints goes to the job's log. It prints no secret: the user's password
  never reaches it.
#>
param(
    [string]$Phase = '',
    [string]$Report = ''
)

Set-StrictMode -Off
$ErrorActionPreference = 'Stop'
$ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$kit = Join-Path $env:USERPROFILE 'claude-hub'

$me = [Security.Principal.WindowsIdentity]::GetCurrent()
$isAdmin = (New-Object Security.Principal.WindowsPrincipal($me)).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
Write-Host ('as-user ' + $Phase + ': running as ' + $me.Name + ', administrator: ' + $isAdmin + ', home: ' + $env:USERPROFILE)

function Save-Lines([string]$Name, $Lines) {
    $text = (@($Lines) | ForEach-Object { "$_" }) -join "`r`n"
    [IO.File]::WriteAllText((Join-Path $Report $Name), $text + "`r`n", (New-Object Text.UTF8Encoding($false)))
}

if ($Phase -eq 'install') {
    # Claude Code, as its installer leaves it: `claude` on the user's PATH and a config folder.
    $bin = Join-Path $env:USERPROFILE '.local\bin'
    New-Item -ItemType Directory -Force -Path $bin | Out-Null
    $stub = @(
        '@echo off',
        'echo %*>>"%USERPROFILE%\claude-stub-calls.log"',
        'if "%~1"=="--version" echo 2.1.400 (Claude Code)',
        'if "%~1"=="auth" echo {"loggedIn": true, "authMethod": "claude.ai", "email": "ci-user@example.com"}',
        'if "%~1"=="agents" echo []',
        'exit /b 0'
    ) -join "`r`n"
    [IO.File]::WriteAllText((Join-Path $bin 'claude.cmd'), $stub + "`r`n", (New-Object Text.ASCIIEncoding))
    $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
    if (-not $userPath) { $userPath = '' }
    [Environment]::SetEnvironmentVariable('Path', ($bin + ';' + $userPath).TrimEnd(';'), 'User')
    $env:Path = $bin + ';' + $env:Path
    New-Item -ItemType Directory -Force -Path (Join-Path $env:USERPROFILE '.claude\projects') | Out-Null

    # README, Install step 1: put this folder where it can stay.
    Copy-Item -LiteralPath (Join-Path $Report 'source') -Destination $kit -Recurse
    Set-Location -LiteralPath $kit

    # README, Install step 3, with the answers given as options (nobody can answer here).
    Write-Host '--- powershell -ExecutionPolicy Bypass -File .\setup.ps1 -Preset careful -Duet none -Yes'
    & $ps -ExecutionPolicy Bypass -File .\setup.ps1 -Preset careful -Duet none -Yes
    $code = $LASTEXITCODE
    Write-Host "setup.ps1 exit code: $code"
    Save-Lines 'setup-exit.txt' @($code)

    $py = Join-Path $kit '.venv\Scripts\python.exe'
    if (Test-Path -LiteralPath $py) {
        Write-Host '--- .venv\Scripts\python.exe -m hub.setup doctor'
        & $py -m hub.setup doctor
        Save-Lines 'doctor-exit.txt' @($LASTEXITCODE)
        $json = & $py -m hub.setup doctor --json
        Save-Lines 'doctor.json' $json
        Write-Host '--- .venv\Scripts\python.exe -m hub status'
        & $py -m hub status
        Save-Lines 'status-exit.txt' @($LASTEXITCODE)
        $export = & $py -m hub.setup export
        Save-Lines 'export.json' $export
    }
    exit $code
}

if ($Phase -eq 'uninstall' -or $Phase -eq 'purge') {
    Set-Location -LiteralPath $kit
    if ($Phase -eq 'purge') {
        Write-Host '--- powershell -ExecutionPolicy Bypass -File .\uninstall.ps1 -Yes -Purge'
        & $ps -ExecutionPolicy Bypass -File .\uninstall.ps1 -Yes -Purge
    } else {
        Write-Host '--- powershell -ExecutionPolicy Bypass -File .\uninstall.ps1 -Yes'
        & $ps -ExecutionPolicy Bypass -File .\uninstall.ps1 -Yes
    }
    $code = $LASTEXITCODE
    Write-Host "uninstall.ps1 exit code: $code"
    Save-Lines ($Phase + '-exit.txt') @($code)
    exit $code
}

Write-Host "Unknown phase: $Phase"
exit 2
