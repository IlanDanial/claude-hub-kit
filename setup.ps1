<#
.SYNOPSIS
  Set up Claude Hub on this PC: the Python environment, config.json, the hub's hooks, the
  claude-hub tools, the scheduled tasks and, only if you choose them, Claude Duet and the guard.

.DESCRIPTION
  Run it in a normal PowerShell window, in this folder:

      powershell -ExecutionPolicy Bypass -File .\setup.ps1

  Setup shows every change first and asks "Make these changes?" before it makes any. The steps
  themselves are `python -m hub.setup <command>` (hub\setup.py) and the scripts in ops\; this
  script runs them in the right order. It is safe to run again: it replaces its own entries.

  Setup never answers one of Claude Code's own questions for you (folder trust, "Enable Remote
  Control?", the warning about running without permission prompts). At the end it prints the
  commands for those. uninstall.ps1 takes everything off again.

.PARAMETER Preset
  careful (the default the first time): sessions the hub starts run in Claude Code's auto mode.
  full: they run without permission prompts, under the guard (one administrator prompt).
.PARAMETER Duet
  Connect Claude Duet for these profiles: names separated by commas, all, or none.
.PARAMETER Profiles
  Use exactly these Claude accounts (the names `python -m hub.setup detect` shows), or all. An
  account that is not named leaves the hub (its hooks, tools and briefing are taken off) and
  stays out on later runs until it is named again; all takes every account again.
.PARAMETER Chrome
  Accounts whose sessions start with Claude in Chrome: names, all, or none.
.PARAMETER DriveReports
  Report files in Google Drive for Duet's check-ins: auto, off, or a folder.
.PARAMETER Port
  Another port for the hub (default 8787).
.PARAMETER DryRun
  Show what setup would do; change nothing.
.PARAMETER Yes
  Do not ask before making the changes (the preset and Duet stay as they are unless you name them).
.PARAMETER NoTasks
  Register no scheduled tasks (you start the hub yourself with ops\start-hub.ps1).
.PARAMETER NoStart
  Start nothing now, and stop nothing either, except the Remote Control servers when an account
  is disconnected from Duet.
.PARAMETER HomeDir
  Another home folder, for a trial run that leaves your own Claude settings alone. A trial run
  registers no scheduled tasks, never asks for administrator rights, and does not ask Claude
  Code who is signed in. Its data folder is <that folder>\.claude-hub unless -DataDir names another.
.PARAMETER DataDir
  Another data folder for the hub (default <home>\.claude-hub, or %CLAUDE_HUB_DATA_DIR% when no
  -HomeDir is given).

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\setup.ps1
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\setup.ps1 -Preset careful -Duet none -Yes
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\setup.ps1 -DryRun
#>
[CmdletBinding(PositionalBinding = $false)]
param(
    [ValidateSet('', 'careful', 'full')]
    [string]$Preset = '',
    [string[]]$Duet = @(),
    [string[]]$Profiles = @(),
    [string[]]$Chrome = @(),
    [string]$DriveReports = '',
    [int]$Port = 0,
    [Alias('Home')]
    [string]$HomeDir = '',
    [string]$DataDir = '',
    [switch]$DryRun,
    [switch]$Yes,
    [switch]$NoTasks,
    [switch]$NoStart
)

Set-StrictMode -Off          # a profile may have turned it on; these scripts read optional JSON values
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
. (Join-Path $Root 'ops\setup-common.ps1')

$script:ExitCode = 0
$HomeDir = Repair-SetupFolderWord $HomeDir
$DataDir = Repair-SetupFolderWord $DataDir
$DriveReports = Repair-SetupFolderWord $DriveReports
if (-not (Test-SetupFolderWords @($HomeDir, $DataDir, $DriveReports))) { exit 1 }
if (-not $HomeDir -and -not $DataDir -and $env:CLAUDE_HUB_DATA_DIR -and $env:CLAUDE_HUB_DATA_DIR -notmatch '^[A-Za-z]:[\\/]') {
    Write-SetupBad "The variable CLAUDE_HUB_DATA_DIR does not name a folder on a drive of this PC in full ($env:CLAUDE_HUB_DATA_DIR)."
    Write-Host 'Give it a full path such as D:\hub-data, or name the data folder with -DataDir. Nothing was changed.'
    exit 1
}
if (-not (Test-SetupLocalFolders @($HomeDir, $DataDir))) { exit 1 }
# Folders named on the command line are relative to where the person stands, so they are
# resolved before this script moves into the checkout.
$script:UseHome = ''
if ($HomeDir) { $script:UseHome = Resolve-SetupPath $HomeDir }
$script:UseData = ''
if ($DataDir) { $script:UseData = Resolve-SetupPath $DataDir }
if (-not (Test-SetupLocalFolders @($script:UseHome, $script:UseData))) { exit 1 }
$script:UseDrive = "$DriveReports".Trim()
if ($script:UseDrive -and $script:UseDrive -notmatch '^(auto|off)$' -and $script:UseDrive -notmatch '%') {
    $script:UseDrive = Resolve-SetupPath $script:UseDrive
}

function Read-SetupPreset([string]$Current) {
    Write-Host ''
    Write-Host 'Which preset?'
    Write-Host '  1  careful  Sessions the hub starts run in Claude Code''s auto mode, where a safety check'
    Write-Host '              reviews each action.'
    Write-Host '  2  full     Sessions the hub starts run without permission prompts, under a fixed block'
    Write-Host '              list ("the guard"). Needs one administrator prompt. Read docs\SECURITY.md first.'
    $answer = Read-SetupAnswer "Type 1 or 2, or press Enter for $Current"
    if ($null -eq $answer -or $answer -eq '') { return '' }
    if ($answer -match '^(1|c|careful)$') { return 'careful' }
    if ($answer -match '^(2|f|full)$') { return 'full' }
    Write-SetupWarn "Not understood: it stays $Current."
    return ''
}

function Read-SetupDuet([string]$Current, [string[]]$Ids) {
    Write-Host ''
    Write-Host 'Claude Duet (optional): which accounts get a Remote Control server on this PC, so that Duet can'
    Write-Host 'hand tasks to a session here? Read docs\DUET.md first.'
    if ($Ids.Count -gt 0) { Write-Host ('  Accounts: ' + ($Ids -join ', ')) }
    $answer = Read-SetupAnswer "Type account names separated by commas, all or none, or press Enter for $Current"
    if ($null -eq $answer -or $answer -eq '') { return '' }
    $choice = ConvertTo-SetupDuetChoice $answer $Ids
    if ($null -eq $choice) {
        Write-SetupWarn "Not understood (type account names, all or none): it stays $Current."
        return ''
    }
    return $choice
}

function Test-SetupGuardInPlace($Guard, [bool]$Trial) {
    # True when this hub's guard is where config.json looks for it, protects the folders it
    # should protect today, and can be relied on as it is: in a protected folder its files cannot
    # be changed from this window; anywhere else only a trial run accepts it (an unprotected
    # copy, which nothing ever uses for real).
    if (-not ($Guard.installed -and $Guard.owner -eq 'this' -and $Guard.up_to_date)) { return $false }
    $dir = "$($Guard.dir)".TrimEnd('\', '/')
    if (Test-SetupProtectedDir $dir) { return (Test-SetupGuardLocked $dir) }
    return $Trial
}

function Install-SetupGuard($State, [bool]$Trial) {
    # Puts the guard where config.json looks for it. $true only when this hub's guard is in place
    # afterwards and its installer found nothing wrong with it.
    $guard = $State.guard
    $dest = "$($guard.dir)".TrimEnd('\', '/')
    $protected = Test-SetupProtectedDir $dest
    if ($guard.owner -eq 'other') {
        Write-SetupWarn "  A guard that protects another Claude Hub (or an older one) is installed in $dest."
        Write-Host '  Setup does not replace it.'
        return $false
    }
    if (Test-SetupGuardInPlace $guard $Trial) {
        if ($protected) { Write-Host "  The guard is installed in $dest and protects the right folders." }
        else { Write-Host "  Trial run: the unprotected copy of the guard in $dest is up to date." }
        return $true
    }
    if ($protected -and $guard.installed -and $guard.owner -eq 'this' -and $guard.up_to_date) {
        Write-SetupWarn "  The guard's files in $dest can be changed without administrator rights: it is installed again."
    }
    $installer = Join-Path $Root 'ops\duet-guard\install.ps1'
    $repoRoot = "$($guard.protect.repo_root)".TrimEnd('\', '/')
    $dataDir = "$($guard.protect.data_dir)".TrimEnd('\', '/')
    $userHome = "$($guard.protect.user_home)".TrimEnd('\', '/')
    $rcDirs = ((Get-SetupList $guard.protect.rc_dirs) | ForEach-Object { "$_".TrimEnd('\', '/') }) -join '|'
    if ($protected) {
        if ($Trial) {
            Write-SetupWarn '  Trial run: the guard is not installed. That needs administrator rights, and its folder'
            Write-Host "  ($dest) is shared by the whole PC."
            return $false
        }
        if (-not (Test-SetupGuardDest $dest)) {
            # The installer resets the folder's permissions and removes what is not the guard's.
            Write-SetupWarn "  The guard's folder ($dest) is not a folder of its own below Program Files, or it holds"
            Write-Host '  other files. Setup does not run the installer on it. Remove guard_settings from config.json to use'
            Write-Host '  the standard folder, then run setup.ps1 -Preset full again.'
            return $false
        }
        $logDir = "$($State.log_dir)"
        New-Item -ItemType Directory -Force -Path $logDir | Out-Null
        $log = Join-Path $logDir 'guard-install.log'
        Remove-Item -LiteralPath $log -ErrorAction SilentlyContinue
        Write-Host "  Windows now asks for administrator rights once, to install the guard into $dest."
        $text = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{0}" -Dest "{1}" -RepoRoot "{2}" -DataDir "{3}" -UserHome "{4}" -LogFile "{5}"' -f `
            $installer, $dest, $repoRoot, $dataDir, $userHome, $log
        if ($rcDirs) { $text += ' -RcDirs "{0}"' -f $rcDirs }
        try {
            $proc = Start-Process -FilePath (Get-SetupPowerShell) -ArgumentList $text -Verb RunAs -WindowStyle Hidden -Wait -PassThru
        } catch {
            Write-SetupWarn '  The administrator prompt was not allowed, so the guard was not installed.'
            return $false
        }
        # What the installer wrote, without its closing hint to restart the Remote Control servers
        # (setup starts them below). It ends with a line "OK." only when its checks of the
        # installed guard passed.
        $said = @()
        if (Test-Path -LiteralPath $log -PathType Leaf) { $said = @(Get-Content -LiteralPath $log -ErrorAction SilentlyContinue) }
        foreach ($line in $said) {
            if ("$line" -match 'start-rc\.ps1 -Stop') { continue }
            Write-Host ('    ' + ("$line" -replace '^OK\. Restart the Remote Control servers.*$', 'OK.'))
        }
        $okLine = @($said | Where-Object { "$_" -match '^OK\.' }).Count -gt 0
        $code = $proc.ExitCode
        if (-not $okLine -or ($null -ne $code -and $code -ne 0)) {
            Write-SetupWarn "  The guard installer reported a problem (exit code $code), so the guard is not relied on."
            $drive = Get-SetupNetworkDrive @($installer, $repoRoot, $dataDir, $userHome)
            if ($drive) {
                Write-Host "  This checkout, the data folder or the home folder is on the network drive $drive. An administrator"
                Write-Host '  window does not see mapped network drives, which is the likely reason: keep them on a local drive.'
            }
            return $false
        }
    } else {
        if (-not $Trial) {
            Write-SetupWarn "  The guard's folder ($dest) is not one that only administrators can write to,"
            Write-Host '  so a guard there would protect nothing. Remove guard_settings from config.json to use the'
            Write-Host '  standard folder, then run setup.ps1 -Preset full again.'
            return $false
        }
        if (-not (Test-SetupGuardFolder $dest)) {
            Write-SetupWarn "  Trial run: $dest holds other files, so no copy of the guard is put there."
            return $false
        }
        Write-Host "  Trial run: an unprotected copy of the guard goes into $dest."
        $stageArgs = @('-StageOnly', '-Dest', $dest, '-RepoRoot', $repoRoot, '-DataDir', $dataDir, '-UserHome', $userHome)
        if ($rcDirs) { $stageArgs += @('-RcDirs', $rcDirs) }
        $r = Invoke-SetupScript -Script $installer -ScriptArgs $stageArgs -Indent '    '
        if ($r.Code -ne 0) {
            Write-SetupWarn "  The guard installer reported a problem (exit code $($r.Code))."
            return $false
        }
    }
    $now = Get-HubSetupExport
    return [bool]($now.guard.installed -and $now.guard.owner -eq 'this')
}

function Invoke-SetupMain {
    Write-Host 'Claude Hub setup' -ForegroundColor Cyan

    # ------------------------------------------------------------------ where this runs
    $realHome = Get-SetupRealHome
    $useHome = $script:UseHome
    if (-not $useHome -and $env:USERPROFILE) { $useHome = $env:USERPROFILE.TrimEnd('\', '/') }
    if (-not $useHome) { $useHome = $realHome }
    $trial = -not (Test-SetupSamePath $useHome $realHome)
    # What has to follow setup.ps1 / uninstall.ps1 in a hint so that it means these folders again.
    $again = Get-SetupFolderArgs $script:UseHome $script:UseData
    $script:SetupGlobalArgs = @()
    if ($script:UseHome) {
        $script:SetupGlobalArgs += @('--home', $script:UseHome)
        $env:USERPROFILE = $script:UseHome          # the ops scripts and the hub read it
    }
    if ($script:UseData) {
        $script:SetupGlobalArgs += @('--data-dir', $script:UseData)
        $env:CLAUDE_HUB_DATA_DIR = $script:UseData
    } elseif ($script:UseHome) {
        # A home folder was named: its own .claude-hub is meant, whatever the variable says.
        Remove-Item Env:CLAUDE_HUB_DATA_DIR -ErrorAction SilentlyContinue
    }

    if (-not $DryRun) {
        if (Test-SetupElevated) {
            Write-SetupBad 'This window runs as administrator.'
            Write-Host 'Setup must run in a normal PowerShell window: the hub, and every Claude session it starts,'
            Write-Host 'would otherwise run with administrator rights. Open a normal PowerShell window in this'
            Write-Host 'folder and run setup.ps1 again. (Setup asks for administrator rights itself, once, and'
            Write-Host 'only for the guard of the full preset.)'
            Write-Host 'If every window on this PC runs as administrator (User Account Control is turned off, or this'
            Write-Host 'is the built-in Administrator account), use a standard Windows account for Claude Hub.'
            $script:ExitCode = 1
            return
        }
        if (-not $trial -and $env:CLAUDE_CODE_ENTRYPOINT -eq 'claude-desktop') {
            Write-SetupBad 'This command was started from a session inside the Claude desktop app.'
            Write-Host 'Programs started there can write settings where the rest of the PC does not see them, and'
            Write-Host 'a hub started there would run inside the app. Open a normal PowerShell window in this folder'
            Write-Host 'and run setup.ps1 there (docs\TROUBLESHOOTING.md, "Commands run inside the Claude desktop app").'
            $script:ExitCode = 1
            return
        }
    }
    if ($trial -and $script:UseDrive -eq 'auto') {
        Write-SetupBad '-DriveReports auto looks for your own Google Drive folder, and a trial run must not write there.'
        Write-Host 'Name a folder for the trial (-DriveReports <folder>) or leave the option out. Nothing was changed.'
        $script:ExitCode = 1
        return
    }
    # A trial home holds no sign-in, so Claude Code is not asked who is signed in there.
    $authArgs = @()
    if ($trial) {
        $authArgs = @('--no-auth')
        Write-SetupWarn "Trial run: the home folder is $useHome, not your own."
        Write-Host 'A trial run registers no scheduled tasks, never asks for administrator rights, and takes the'
        Write-Host 'Claude accounts in that folder as they are, without asking Claude Code who is signed in.'
    }
    $skipTasks = ([bool]$NoTasks) -or $trial

    # ------------------------------------------------------------------ Python
    $py = Find-SetupPython $Root
    if (-not $py) {
        Write-SetupBad 'Python 3.12 or newer was not found.'
        Write-Host 'Install it from https://www.python.org/downloads/ , open a new PowerShell window and run'
        Write-Host 'setup.ps1 again.'
        $script:ExitCode = 1
        return
    }
    $script:SetupPython = @($py.Command)

    Write-SetupStep 'Checking what the hub needs'
    $r = Invoke-HubSetup -EngineArgs @('doctor', '--prereq') -Indent '  '
    if ($r.Code -ne 0) {
        if (-not $DryRun) {
            $script:ExitCode = 1
            return
        }
        Write-SetupWarn '  Something is missing (see above). A real run stops here.'
    }

    # ------------------------------------------------------------------ the choices
    $before = Get-HubSetupExport
    $rcBefore = Get-SetupList $before.rc_profiles
    # No config.json yet: then the port that export names is only the standard one, not a hub's.
    $hadConfig = Test-Path -LiteralPath "$($before.config_path)" -PathType Leaf
    # The scripts in ops\ find a hub by its data folder: named explicitly unless it is the standard one.
    $hubDir = ''
    if ($trial -or -not $before.data_dir_is_default) { $hubDir = Resolve-SetupPath "$($before.data_dir)" }
    $dirArgs = @()
    if ($hubDir) { $dirArgs = @('-HubDir', $hubDir) }
    $wantPreset = "$Preset".ToLowerInvariant()
    $wantDuet = Join-SetupIds $Duet
    if (-not $Yes -and (Test-SetupCanAsk)) {
        if (-not $wantPreset) {
            $current = 'careful'
            if ($before.initialized) { $current = "$($before.preset) (as it is now)" }
            $wantPreset = Read-SetupPreset $current
        }
        if (-not $wantDuet) {
            $ids = @()
            $found = Invoke-HubSetup -EngineArgs @('detect', '--json', '--no-auth') -Quiet
            if ($found.Code -eq 0) {
                try { $ids = @((($found.Out -join "`n") | ConvertFrom-Json).profiles | ForEach-Object { "$($_.id)" }) } catch { $ids = @() }
            }
            $current = 'none'
            if ($rcBefore.Count -gt 0) { $current = ($rcBefore -join ', ') + ' (as it is now)' }
            $wantDuet = Read-SetupDuet $current $ids
        }
    }

    # Every `init` of this run gets the same options ($base); only the preset differs between them.
    $base = @()
    if ($wantDuet) { $base += @('--duet', $wantDuet) }
    $onlyProfiles = Join-SetupIds $Profiles
    if ($onlyProfiles) { $base += @('--profiles', $onlyProfiles) }
    $chromeIds = Join-SetupIds $Chrome
    if ($chromeIds) { $base += @('--chrome', $chromeIds) }
    if ($script:UseDrive) { $base += @('--drive-reports', $script:UseDrive) }
    if ($Port) { $base += @('--port', "$Port") }
    $base += $authArgs
    $presetArgs = @()
    if ($wantPreset) { $presetArgs = @('--preset', $wantPreset) }
    # The full preset is wanted when it is named now, or was chosen before and is not changed now.
    $fullWanted = ($wantPreset -eq 'full') -or (-not $wantPreset -and $before.initialized -and "$($before.preset)" -eq 'full')
    # Accounts the hub uses now and -Profiles leaves out: they leave the hub. (-Profiles all takes
    # every account, so nobody leaves; "all" is a word of hub.setup, not an account.)
    $dropped = @()
    if ($onlyProfiles -and $onlyProfiles -ne 'all' -and $before.initialized) {
        $keep = @($onlyProfiles -split ',')
        $dropped = @(@($before.profiles) | ForEach-Object { "$($_.id)" } | Where-Object { $_ -and $keep -notcontains $_ })
    }
    # Accounts whose Remote Control server has to go: disconnected with -Duet, or leaving the hub.
    $plannedRc = $rcBefore
    if ($wantDuet -eq 'none') { $plannedRc = @() }
    elseif ($wantDuet -and $wantDuet -ne 'all') { $plannedRc = @($wantDuet -split ',') }
    $leaving = @($rcBefore | Where-Object { $plannedRc -notcontains $_ -or $dropped -contains $_ })
    $stopRc = ($rcBefore.Count -gt 0) -and ((-not $NoStart) -or $leaving.Count -gt 0)

    # ------------------------------------------------------------------ the plan
    Write-SetupStep 'What setup will do'
    $venvOk = Test-SetupVenvCurrent $Root
    if ($venvOk) {
        Write-Host '  Python environment: .venv in this folder is in place.'
    } elseif ($py.IsVenv) {
        Write-Host '  Python environment: pip checks the hub''s packages in .venv against requirements.txt and downloads'
        Write-Host '  what is missing.'
    } else {
        Write-Host "  Python environment: creates .venv in this folder with Python $($py.Version); pip downloads the hub's"
        Write-Host '  packages (requirements.txt) into it.'
    }
    if ($dropped.Count -gt 0) {
        Write-Host ('  Accounts that leave the hub: ' + ($dropped -join ', ') + '. The hub''s hooks, the claude-hub tools and the')
        Write-Host '  Duet briefing are taken off them.'
    }
    if ($hadConfig -and -not $NoStart) {
        Write-Host '  Restart: a hub that runs from this data folder is stopped and started again.'
    }
    if ($stopRc) {
        $names = $rcBefore -join ', '
        if ($NoStart) {
            Write-Host "  Remote Control: the servers of $names are stopped (an account is disconnected), which ends the"
            Write-Host '  sessions they started. Nothing is started again (-NoStart).'
        } else {
            Write-Host "  Remote Control: the servers of $names are stopped, which ends the sessions they started, and"
            Write-Host '  started again where Duet stays connected.'
        }
    }
    Write-Host ''
    $planArgs = @('plan') + $presetArgs + $base
    if ($skipTasks) { $planArgs += '--no-tasks' }
    if ($NoStart) { $planArgs += '--no-start' }
    $r = Invoke-HubSetup -EngineArgs $planArgs -Indent '  '
    if ($r.Code -ne 0) {
        Write-SetupBad 'Setup cannot go on (see above). Nothing was changed.'
        $script:ExitCode = [Math]::Max(1, $r.Code)
        return
    }
    if ($trial) {
        Write-Host ''
        if ($NoStart) {
            Write-SetupWarn '  Trial run: no scheduled task is registered, and nothing is installed with administrator rights.'
        } else {
            Write-SetupWarn '  Trial run: no scheduled task is registered (setup starts the hub itself), and nothing is'
            Write-SetupWarn '  installed with administrator rights.'
        }
        if ($fullWanted -and $before.guard.owner -ne 'other') {
            $guardDir = "$($before.guard.dir)"
            if (Test-SetupProtectedDir $guardDir) {
                Write-SetupWarn "  So the guard is left out (its folder is $guardDir) and the preset goes back to careful."
            } else {
                Write-SetupWarn "  So an unprotected copy of the guard goes into $guardDir instead."
            }
        }
    }
    $shownPort = $Port
    if (-not $shownPort) { $shownPort = [int]$before.port }
    if ($DryRun) {
        Write-Host ''
        Write-Host "Dry run: nothing was changed. The hub's address would be http://127.0.0.1:$shownPort"
        return
    }
    # A port that another program listens on is said now, before anything is changed. The port in
    # this data folder's own config.json may be busy: that is this hub, which setup starts again.
    $ownPort = ($hadConfig -and $shownPort -eq [int]$before.port)
    if (-not $NoStart -and -not $ownPort -and (Test-SetupPort $shownPort)) {
        Write-Host ''
        Write-SetupBad "Something already listens on 127.0.0.1:$shownPort (another Claude Hub, or another program)."
        Write-Host 'Nothing was changed. Choose another port: run setup.ps1 again with -Port <number>.'
        $script:ExitCode = 1
        return
    }
    if (-not $Yes) {
        Write-Host ''
        $ok = Confirm-Setup 'Make these changes?'
        if ($null -eq $ok) {
            Write-SetupBad 'Nobody can be asked here (no console). Run setup.ps1 again with -Yes to make these changes.'
            $script:ExitCode = 1
            return
        }
        if (-not $ok) {
            Write-Host 'Nothing was changed.'
            return
        }
    }

    # ------------------------------------------------------------------ the Python environment
    Write-SetupStep 'Python environment (.venv)'
    $venvDir = Join-Path $Root '.venv'
    $venvPy = Join-Path $venvDir 'Scripts\python.exe'
    if ($venvOk) {
        Write-Host '  .venv is in place and has what the hub needs.'
    } else {
        if (-not $py.IsVenv) {
            $venvArgs = @('-m', 'venv')
            if (Test-Path -LiteralPath $venvDir) { $venvArgs += '--clear' }
            $venvArgs += $venvDir
            Write-Host "  Creating .venv with Python $($py.Version) ..."
            $r = Invoke-SetupPython -Command $py.Command -Arguments $venvArgs -Indent '    '
            if ($r.Code -ne 0 -or -not (Test-Path -LiteralPath $venvPy -PathType Leaf)) {
                Write-SetupBad '  .venv could not be created (see above).'
                $script:ExitCode = 1
                return
            }
        }
        Write-Host '  Installing what the hub needs (this can take a few minutes) ...'
        $pipArgs = @('-m', 'pip', 'install', '--disable-pip-version-check', '-q', '-r', (Join-Path $Root 'requirements.txt'))
        $r = Invoke-SetupNative -Exe $venvPy -Arguments $pipArgs -Indent '    '
        if ($r.Code -ne 0 -or -not (Test-SetupVenv $Root)) {
            if ($r.Code -eq 0) {
                # pip was content, yet the packages do not load: show why.
                $null = Invoke-SetupNative -Exe $venvPy -Arguments @('-c', 'import duckdb, fastapi, uvicorn, mcp, httpx') -Indent '    '
            }
            Write-SetupBad '  The packages could not be installed (see above). Check the internet connection and run'
            Write-Host '  setup.ps1 again. If a file was in use: stop the hub (ops\stop-hub.ps1), close the Claude sessions'
            Write-Host '  that use the claude-hub tools, and run setup.ps1 again.'
            $script:ExitCode = 1
            return
        }
        try {
            [IO.File]::WriteAllText((Join-Path $venvDir 'hub-requirements.sha256'), (Get-SetupRequirementsMark $Root))
        } catch {}
        Write-Host '  .venv is ready.'
    }
    $script:SetupPython = @($venvPy)
    $failed = @()

    # ------------------------------------------------------------------ what the old settings started
    # The Remote Control servers are stopped while config.json still lists them. Afterwards
    # ops\start-rc.ps1 would not find the server of an account that was disconnected from Duet,
    # and a server's folder cannot be removed while the server runs in it.
    $rcStopped = $false
    if ($stopRc) {
        Write-SetupStep 'Remote Control servers: stopping them'
        $r = Invoke-SetupScript -Script (Join-Path $Root 'ops\start-rc.ps1') -ScriptArgs (@('-Stop') + $dirArgs) -Indent '  '
        if ($r.Code -ne 0) { $failed += 'stopping the Remote Control servers' }
        $rcStopped = $true
    }
    if ($dropped.Count -gt 0) {
        # Done while config.json still lists these accounts: afterwards hub.setup does not know them.
        Write-SetupStep ('Accounts that leave the hub: ' + ($dropped -join ', '))
        $list = $dropped -join ','
        if (@($dropped | Where-Object { $rcBefore -contains $_ }).Count -gt 0) {
            $r = Invoke-HubSetup -EngineArgs @('briefing', '--remove', '--profiles', $list) -Indent '  '
            if ($r.Code -ne 0) { $failed += 'the Duet briefing of an account that leaves' }
        }
        $r = Invoke-HubSetup -EngineArgs @('mcp', 'uninstall', '--profiles', $list) -Indent '  '
        if ($r.Code -ne 0) { $failed += 'the claude-hub tools of an account that leaves' }
        $r = Invoke-HubSetup -EngineArgs @('hooks', 'uninstall', '--profiles', $list) -Indent '  '
        if ($r.Code -ne 0) { $failed += 'the hooks of an account that leaves' }
    }

    # ------------------------------------------------------------------ config.json
    Write-SetupStep 'Settings (config.json)'
    # config.json names the full preset only once this hub's guard is in place: a hub that is
    # running reads the file again within seconds, and would start sessions without permission
    # prompts and without the guard while the administrator prompt is still open.
    # -Duet and -Profiles can change the folders the guard has to protect: then it is looked at
    # again after config.json is written, and the full preset waits for that.
    $guardReady = (Test-SetupGuardInPlace $before.guard $trial) -and -not $wantDuet -and -not $onlyProfiles
    $firstPreset = $presetArgs
    if ($fullWanted -and -not $guardReady) {
        $firstPreset = @('--preset', 'careful')
        Write-Host '  The full preset is written once the guard is in place (next step). Until then:'
    }
    $r = Invoke-HubSetup -EngineArgs (@('init') + $firstPreset + $base) -Indent '  '
    if ($r.Code -ne 0) {
        Write-SetupBad 'Setup stopped: config.json could not be written (see above).'
        if ($rcStopped) { Write-Host 'The Remote Control servers stay stopped until setup.ps1 has run to its end.' }
        $script:ExitCode = [Math]::Max(1, $r.Code)
        return
    }
    $state = Get-HubSetupExport

    # ------------------------------------------------------------------ the guard (full preset)
    if ($fullWanted) {
        Write-SetupStep 'The guard (for sessions without permission prompts)'
        $guardOk = Install-SetupGuard $state $trial
        $endPreset = 'careful'
        if ($guardOk) { $endPreset = 'full' }
        else { Write-SetupWarn '  The guard is not in place, so this hub uses the careful preset (auto mode).' }
        if ("$($state.preset)" -ne $endPreset) {
            $r = Invoke-HubSetup -EngineArgs (@('init', '--preset', $endPreset) + $base) -Quiet
            if ($r.Code -ne 0) {
                foreach ($line in $r.Lines) { Write-Host ('  ' + $line) }
                Write-SetupBad 'Setup stopped: the preset could not be written to config.json (see above).'
                $script:ExitCode = 1
                return
            }
            if ($guardOk) { Write-Host '  The guard is in place: config.json now names the full preset.' }
        }
        $state = Get-HubSetupExport
    }
    $rcNow = Get-SetupList $state.rc_profiles

    # ------------------------------------------------------------------ hooks, tools, briefing, tasks
    Write-SetupStep 'Claude settings: the hub''s hooks'
    $r = Invoke-HubSetup -EngineArgs @('hooks', 'install') -Indent '  '
    if ($r.Code -ne 0) { $failed += 'the hooks' }

    Write-SetupStep 'The claude-hub tools for Claude Code'
    $r = Invoke-HubSetup -EngineArgs @('mcp', 'install') -Indent '  '
    if ($r.Code -ne 0) { $failed += 'the claude-hub tools' }

    $gone = @($rcBefore | Where-Object { $rcNow -notcontains $_ -and $dropped -notcontains $_ })
    if ($gone.Count -gt 0) {
        Write-SetupStep 'Claude Duet: accounts that are not connected any more'
        $r = Invoke-HubSetup -EngineArgs @('briefing', '--remove', '--profiles', ($gone -join ',')) -Indent '  '
        if ($r.Code -ne 0) { $failed += 'removing old Duet briefings' }
    }
    if ($rcNow.Count -gt 0) {
        Write-SetupStep 'Claude Duet: the briefing for its sessions'
        $r = Invoke-HubSetup -EngineArgs @('briefing') -Indent '  '
        if ($r.Code -ne 0) { $failed += 'the Duet briefing' }
    }

    Write-SetupStep 'Scheduled tasks (start at sign-in)'
    # Only tasks this run registered (or confirmed) are started below: a name noted by an earlier
    # run may by now belong to another checkout.
    $tasksOk = $false
    if ($skipTasks) {
        if ($trial) { Write-Host '  None: this is a trial run.' }
        else { Write-Host '  None (-NoTasks). Start the hub yourself with ops\start-hub.ps1.' }
    } else {
        $r = Invoke-HubSetup -EngineArgs @('tasks', 'install') -Indent '  '
        $tasksOk = ($r.Code -eq 0)
        if (-not $tasksOk) {
            Write-SetupWarn '  A task could not be registered (see above), so the hub will not start by itself at sign-in.'
            $failed += 'the scheduled tasks'
        }
    }
    $state = Get-HubSetupExport

    # ------------------------------------------------------------------ start
    Write-SetupStep 'Starting'
    if ($NoStart) {
        Write-Host '  Nothing is started (-NoStart). A hub that is running keeps its old settings until it is started'
        Write-Host '  again; so does a Remote Control server that was not stopped above.'
    } else {
        $hubPort = [int]$state.port
        # An earlier setup may have left this hub running with the old settings: stop it first (and
        # Remote Control servers that were not stopped above). Only this data folder's processes
        # are touched.
        if ($rcNow.Count -gt 0 -and -not $rcStopped) {
            $null = Invoke-SetupScript -Script (Join-Path $Root 'ops\start-rc.ps1') -ScriptArgs (@('-Stop') + $dirArgs) -Quiet
        }
        $stopArgs = $dirArgs
        # A hub that is running listens where the old settings said.
        if ($hadConfig -and [int]$before.port -ne $hubPort) { $stopArgs = $dirArgs + @('-Port', "$([int]$before.port)") }
        $null = Invoke-SetupScript -Script (Join-Path $Root 'ops\stop-hub.ps1') -ScriptArgs $stopArgs -Quiet
        if (Test-SetupPort $hubPort) {
            Write-SetupBad "  Something else already listens on 127.0.0.1:$hubPort (another Claude Hub, or another program)."
            Write-Host '  Choose another port: run setup.ps1 again with -Port <number>.'
            $failed += 'starting the hub'
        } else {
            $taskName = ''
            if ($tasksOk -and $state.installed.tasks) { $taskName = "$($state.installed.tasks.hub)" }
            $viaTask = $false
            if ($taskName) {
                $viaTask = Start-SetupTask $taskName
                if (-not $viaTask) {
                    Write-SetupWarn "  The scheduled task $taskName did not start (Windows runs it only in a signed-in desktop"
                    Write-SetupWarn '  session). Setup starts the hub itself now; the task starts it from your next sign-in on.'
                }
            }
            if (-not $viaTask) { Start-SetupHidden (Join-Path $Root 'ops\start-hub.ps1') $hubDir }
            Write-Host '  Waiting for the hub ...'
            if (Wait-SetupHub $hubPort 90) {
                Write-Host "  The hub is running: http://127.0.0.1:$hubPort" -ForegroundColor Green
            } else {
                Write-SetupBad "  The hub did not answer on http://127.0.0.1:$hubPort within 90 seconds."
                $hubLog = Join-Path "$($state.log_dir)" 'hub.log'
                Write-Host "  The last lines of ${hubLog}:"
                Show-SetupFile $hubLog '    ' 15
                $failed += 'starting the hub'
            }
        }
        if ($rcNow.Count -gt 0) {
            $rcTask = ''
            if ($tasksOk -and $state.installed.tasks) { $rcTask = "$($state.installed.tasks.rc)" }
            $viaTask = $false
            if ($rcTask) { $viaTask = Start-SetupTask $rcTask }
            if (-not $viaTask) { Start-SetupHidden (Join-Path $Root 'ops\start-rc.ps1') $hubDir }
            Write-Host ('  The Remote Control servers are starting for: ' + ($rcNow -join ', '))
            Write-Host '  They connect once you have done the Claude Duet step below.'
        }
    }

    # ------------------------------------------------------------------ what is left for the person
    Write-Host ''
    # hub.setup writes each command of these steps for this run's folders (--home, --data-dir, -HubDir).
    $null = Invoke-HubSetup -EngineArgs @('next-steps')
    Write-Host ''
    if ($failed.Count -gt 0) {
        Write-SetupWarn ('Setup finished, but with problems: ' + ($failed -join ', ') + '. See the messages above.')
        $script:ExitCode = 1
    } else {
        Write-Host ('Claude Hub is set up. To take it off again: uninstall.ps1' + $again) -ForegroundColor Green
    }
}

$savedHome = $env:USERPROFILE
$savedData = $env:CLAUDE_HUB_DATA_DIR
Push-Location -LiteralPath $Root
try {
    Invoke-SetupMain | Out-Null
} catch {
    Write-SetupBad ('setup.ps1 stopped: ' + $_.Exception.Message)
    $script:ExitCode = 1
} finally {
    Pop-Location
    $env:USERPROFILE = $savedHome
    $env:CLAUDE_HUB_DATA_DIR = $savedData
}
exit $script:ExitCode
