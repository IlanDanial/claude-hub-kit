<#
.SYNOPSIS
  Take Claude Hub off this PC again: stop it and undo what setup.ps1 did.

.DESCRIPTION
  Run it in a normal PowerShell window, in this folder:

      powershell -ExecutionPolicy Bypass -File .\uninstall.ps1

  It shows what it will do and asks before it does it. Then it stops the hub and the Remote
  Control servers of this data folder, removes the scheduled tasks setup registered, the Duet
  briefings setup wrote (and their folders, when nothing else is in them), the claude-hub tools
  and the hub's hooks. Each settings.json gets back exactly the bytes it had before setup, unless
  something else changed the file since; then only the hub's entries are taken out, after a new
  backup. If the guard was installed for this hub, it asks whether to remove it too (one
  administrator prompt).

  The steps themselves are `python -m hub.setup <command>` (hub\setup.py) and the scripts in
  ops\. What stays behind is listed at the end.

.PARAMETER Purge
  Also delete the data folder (settings, tokens, the database, logs). It is not deleted, and
  uninstall ends with exit code 1, when it is not a hub's data folder (no setup-state.json, no
  hub.duckdb, no config.json of a hub), when it also holds things that are not the hub's, when
  it is the home folder or holds the home folder or this checkout, or while a file in it is in use.
.PARAMETER DryRun
  Show what uninstall would do; change nothing.
.PARAMETER Yes
  Do not ask for confirmation.
.PARAMETER HomeDir
  The home folder setup used, if not your own (a trial run). Its data folder is
  <that folder>\.claude-hub unless -DataDir names another.
.PARAMETER DataDir
  The data folder setup used, if not <home>\.claude-hub.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\uninstall.ps1
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\uninstall.ps1 -DryRun
#>
[CmdletBinding(PositionalBinding = $false)]
param(
    [Alias('Home')]
    [string]$HomeDir = '',
    [string]$DataDir = '',
    [switch]$Purge,
    [switch]$DryRun,
    [switch]$Yes
)

Set-StrictMode -Off          # a profile may have turned it on; these scripts read optional JSON values
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
. (Join-Path $Root 'ops\setup-common.ps1')

$script:ExitCode = 0
$HomeDir = Repair-SetupFolderWord $HomeDir
$DataDir = Repair-SetupFolderWord $DataDir
if (-not (Test-SetupFolderWords @($HomeDir, $DataDir))) { exit 1 }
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

function Remove-SetupGuard($State, [bool]$Trial) {
    # Removes this hub's guard. Returns 'removed', 'kept' or 'failed'.
    $installer = Join-Path $Root 'ops\duet-guard\install.ps1'
    $dest = "$($State.guard.dir)".TrimEnd('\', '/')
    if (-not (Test-SetupProtectedDir $dest)) {
        # An unprotected copy: only a trial run of setup puts one there, into a folder of its own.
        if (-not $Trial) {
            Write-Host "  The guard's files in $dest are an unprotected copy, not one setup installs: left alone."
            return 'kept'
        }
        if (-not (Test-SetupGuardFolder $dest)) {
            Write-Host "  $dest holds other files besides the guard's, so the folder is left alone."
            return 'kept'
        }
        # Quiet: the installer's closing words (about restarting Remote Control) are for a hub that stays.
        $r = Invoke-SetupScript -Script $installer -ScriptArgs @('-Uninstall', '-StageOnly', '-Dest', $dest) -Quiet
        if ($r.Code -ne 0) { foreach ($line in $r.Lines) { Write-Host ('    ' + $line) } }
    } else {
        if ($Trial) {
            Write-Host "  Trial run: the guard in $dest is left alone."
            return 'kept'
        }
        if (-not (Test-SetupGuardDest $dest)) {
            # The installer deletes the whole folder, so it only gets a folder that is the guard's alone.
            Write-Host "  $dest is not a folder of the guard alone below Program Files, so uninstall does not run the"
            Write-Host '  installer on it. Remove the guard''s files there by hand, in an administrator window.'
            return 'kept'
        }
        $remove = [bool]$Yes
        if (-not $Yes) {
            $answer = Confirm-Setup "  Remove the guard from $dest too? Windows asks for administrator rights once."
            $remove = ($answer -eq $true)
        }
        if (-not $remove) {
            Write-Host "  The guard stays in $dest. To remove it later, in an administrator PowerShell window:"
            Write-Host "    powershell -ExecutionPolicy Bypass -File `"$installer`" -Uninstall"
            return 'kept'
        }
        $logDir = "$($State.log_dir)"
        $log = ''
        if (Test-Path -LiteralPath "$($State.data_dir)" -PathType Container) {
            New-Item -ItemType Directory -Force -Path $logDir | Out-Null
            $log = Join-Path $logDir 'guard-uninstall.log'
            Remove-Item -LiteralPath $log -ErrorAction SilentlyContinue
        }
        $text = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{0}" -Uninstall -Dest "{1}"' -f $installer, $dest
        if ($log) { $text += ' -LogFile "{0}"' -f $log }
        try {
            $null = Start-Process -FilePath (Get-SetupPowerShell) -ArgumentList $text -Verb RunAs -WindowStyle Hidden -Wait -PassThru
        } catch {
            Write-SetupWarn '  The administrator prompt was not allowed, so the guard stays where it is.'
            return 'kept'
        }
        if ($log -and (Test-Path -LiteralPath $log -PathType Leaf)) {
            # Without the installer's closing words about restarting Remote Control: this hub goes.
            foreach ($line in @(Get-Content -LiteralPath $log -ErrorAction SilentlyContinue)) {
                if ("$line" -notmatch 'Remote Control servers fall back|Restart them now') { Write-Host ('    ' + $line) }
            }
        }
    }
    $now = Get-HubSetupExport
    if ($now.guard.installed) {
        Write-SetupBad "  The guard is still in $dest."
        return 'failed'
    }
    Write-Host "  The guard is removed from $dest."
    return 'removed'
}

function Get-SetupPurgeProblem([string]$Dir, [string]$UseHome) {
    # Why a folder must not be deleted as the hub's data folder ('' when it may be). Asked before
    # anything is stopped or removed, and once more just before the folder is deleted.
    if ("$Dir" -notmatch '^([A-Za-z]:[\\/]|\\\\)') { return 'its path is not a full one' }
    try { $full = Get-SetupPlainPath $Dir } catch { return 'its path is not valid' }
    if ($full.Length -lt 4) { return 'it is a whole drive' }
    foreach ($folder in @($UseHome, (Get-SetupRealHome))) {
        if (-not $folder) { continue }
        if (Test-SetupSamePath $full $folder) { return 'it is the home folder' }
        if (Test-SetupInside $folder $full) { return 'the home folder is inside it' }
    }
    if (Test-SetupInside $Root $full) { return 'this checkout is inside it' }
    # Only a hub writes these. A file named config.json counts when it holds the hub's own keys.
    $hubs = $false
    foreach ($name in @('setup-state.json', 'hub.duckdb')) {
        if (Test-Path -LiteralPath (Join-Path $full $name) -PathType Leaf) { $hubs = $true }
    }
    $config = Join-Path $full 'config.json'
    if (-not $hubs -and (Test-Path -LiteralPath $config -PathType Leaf)) {
        try {
            if ([IO.File]::ReadAllText($config) -match '"(api_token|hook_secret)"\s*:') { $hubs = $true }
        } catch {}
    }
    if (-not $hubs) {
        return 'it does not look like a Claude Hub data folder (no setup-state.json, no hub.duckdb, no config.json of a hub)'
    }
    # What a hub and its connector keep at the top of their data folder (duckdb-extensions is
    # hub.db.EXTENSIONS_DIR: the search extension the database engine downloads). Anything else
    # means the folder was not the hub's alone, and deleting it would take that along.
    $names = @('config.json', '.config.lock', 'setup-state.json', 'hub.duckdb', 'drive-reports.json',
               'connector.json', 'connector.db', 'logs', 'tmp', 'dispatch', 'duckdb-extensions')
    $patterns = @('hub.duckdb.*', 'connector.db-*', '*.stop', '.config-*.tmp', '.setup-state.json.*.tmp')
    $other = @()
    foreach ($item in @(Get-ChildItem -LiteralPath $full -Force -ErrorAction SilentlyContinue)) {
        $name = $item.Name
        if ($names -contains $name) { continue }
        if (@($patterns | Where-Object { $name -like $_ }).Count -gt 0) { continue }
        $other += $name
    }
    if ($other.Count -gt 0) {
        $shown = (@($other | Select-Object -First 5)) -join ', '
        if ($other.Count -gt 5) { $shown += ', ...' }
        return "it also holds things that are not the hub's ($shown): move them away first, or delete the hub's files there by hand"
    }
    return ''
}

function Get-SetupBusyFile([string]$Dir) {
    # The first file below a folder that a program holds open ('' when there is none).
    foreach ($file in @(Get-ChildItem -LiteralPath $Dir -Recurse -Force -File -ErrorAction SilentlyContinue)) {
        $stream = $null
        try {
            $stream = [IO.File]::Open($file.FullName, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::None)
        } catch [IO.FileNotFoundException] {
            continue
        } catch [IO.IOException] {
            return $file.FullName
        } catch {
            continue
        }
        $stream.Close()
    }
    return ''
}

function Remove-SetupDataDir([string]$Dir, [string]$UseHome) {
    # Deletes the hub's data folder, after making sure once more that it is one and that no
    # program still uses a file in it (a delete that stops half-way helps nobody). $true when it is gone.
    if (-not (Test-Path -LiteralPath $Dir -PathType Container)) {
        Write-Host "  $Dir is not there."
        return $true
    }
    $problem = Get-SetupPurgeProblem $Dir $UseHome
    if ($problem) {
        Write-SetupBad "  $Dir was NOT deleted: $problem."
        return $false
    }
    $full = Get-SetupPlainPath $Dir
    $busy = Get-SetupBusyFile $full
    if ($busy) {
        Write-SetupBad "  $full was NOT deleted: $busy is in use."
        Write-Host '  Stop the program that uses it and run uninstall.ps1 -Purge again. If the connector runs from this'
        Write-Host '  folder, turn it off first (docs\CONNECTOR.md, "Turning it off").'
        return $false
    }
    try {
        Remove-Item -LiteralPath $full -Recurse -Force -ErrorAction Stop
    } catch {
        Write-SetupBad "  $full could not be deleted: $($_.Exception.Message)"
        return $false
    }
    Write-Host "  Deleted $full"
    return $true
}

function Invoke-UninstallMain {
    Write-Host 'Claude Hub uninstall' -ForegroundColor Cyan

    # ------------------------------------------------------------------ where this runs
    $realHome = Get-SetupRealHome
    $useHome = $script:UseHome
    if (-not $useHome -and $env:USERPROFILE) { $useHome = $env:USERPROFILE.TrimEnd('\', '/') }
    if (-not $useHome) { $useHome = $realHome }
    $trial = -not (Test-SetupSamePath $useHome $realHome)
    # What has to follow uninstall.ps1 in a hint so that it means these folders again.
    $again = Get-SetupFolderArgs $script:UseHome $script:UseData
    $script:SetupGlobalArgs = @()
    if ($script:UseHome) {
        $script:SetupGlobalArgs += @('--home', $script:UseHome)
        $env:USERPROFILE = $script:UseHome          # the ops scripts read it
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
            Write-Host 'Uninstall must run in a normal PowerShell window, as setup did: open one in this folder and run'
            Write-Host 'uninstall.ps1 again. (It asks for administrator rights itself, once, and only to remove the guard.)'
            $script:ExitCode = 1
            return
        }
        if (-not $trial -and $env:CLAUDE_CODE_ENTRYPOINT -eq 'claude-desktop') {
            Write-SetupBad 'This command was started from a session inside the Claude desktop app.'
            Write-Host 'Programs started there can change settings where the rest of the PC does not see them. Open a'
            Write-Host 'normal PowerShell window in this folder and run uninstall.ps1 there (docs\TROUBLESHOOTING.md,'
            Write-Host '"Commands run inside the Claude desktop app").'
            $script:ExitCode = 1
            return
        }
    }
    if ($trial) { Write-SetupWarn "Trial run: the home folder is $useHome, not your own." }

    $py = Find-SetupPython $Root
    if (-not $py) {
        Write-SetupBad 'Python 3.12 or newer was not found (neither .venv in this folder nor an installed one).'
        Write-Host 'Uninstall needs it to put the Claude settings back. Install Python from'
        Write-Host 'https://www.python.org/downloads/ and run uninstall.ps1 again.'
        $script:ExitCode = 1
        return
    }
    $script:SetupPython = @($py.Command)

    # ------------------------------------------------------------------ what is installed
    $state = Get-HubSetupExport
    $dataDir = Resolve-SetupPath "$($state.data_dir)"
    $files = Get-SetupList $state.installed.settings_files
    $created = Get-SetupList $state.installed.created_dirs
    $rcIds = Get-SetupList $state.rc_profiles
    # A trial run registers no scheduled task, so it has none to remove: task names in its state
    # file (a copied data folder) would be those of the real install.
    $taskNames = @()
    if (-not $trial -and $state.installed.tasks) {
        $taskNames = @($state.installed.tasks.PSObject.Properties | ForEach-Object { "$($_.Value)" } | Where-Object { $_ })
    }
    $guardHere = [bool]($state.guard.installed -and $state.guard.owner -eq 'this')
    $dataExists = Test-Path -LiteralPath $dataDir -PathType Container
    $known = [bool]($state.initialized -or $files.Count -gt 0)
    # Whether -Purge may delete the folder is settled now, before anything is stopped or removed.
    $purgeProblem = ''
    if ($Purge -and $dataExists) { $purgeProblem = Get-SetupPurgeProblem $dataDir $useHome }
    $recorded = [bool]($known -or $taskNames.Count -gt 0 -or $created.Count -gt 0 -or $guardHere)
    $lookForTasks = $false
    if (-not $recorded) {
        Write-Host "Claude Hub is not set up here: nothing of it is recorded in $dataDir."
        if ($purgeProblem) {
            # Not a hub's folder: nothing is stopped there either, and nothing is asked.
            if ($DryRun) { Write-SetupBad "$dataDir would NOT be deleted: $purgeProblem." }
            else { Write-SetupBad "$dataDir was NOT deleted: $purgeProblem. Nothing was changed." }
            $script:ExitCode = 1
            return
        }
        if (-not $trial -and $state.data_dir_is_default) {
            # The standard data folder may have been deleted by hand. A scheduled task of this
            # checkout would then bring the hub back at the next sign-in.
            $lookForTasks = $true
            Write-Host 'In case its data folder was deleted by hand, uninstall still looks for a scheduled task of this'
            Write-Host 'checkout.'
        } elseif (-not ($Purge -and $dataExists)) {
            return
        }
    }
    $doStop = [bool]($recorded -or $dataExists)
    $doTasks = [bool]((-not $trial) -and ($taskNames.Count -gt 0 -or $lookForTasks))
    # The scripts find a hub by its data folder: named explicitly unless it is the standard one.
    $dirArgs = @()
    if ($trial -or -not $state.data_dir_is_default) { $dirArgs = @('-HubDir', $dataDir) }

    # ------------------------------------------------------------------ the plan
    Write-SetupStep 'What uninstall will do'
    Write-Host "  The hub's data folder: $dataDir"
    if ($doStop) {
        $rcText = ''
        if ($rcIds.Count -gt 0) { $rcText = ' (' + ($rcIds -join ', ') + ')' }
        Write-Host "  1. Stop this hub ($($state.hub_url)) and its Remote Control servers$rcText, with their sessions"
    }
    Write-Host '  2. Scheduled tasks'
    if ($doTasks) { $null = Invoke-HubSetup -EngineArgs @('tasks', 'uninstall', '--dry-run') -Indent '       ' }
    elseif ($trial) { Write-Host '       none: a trial run registers no scheduled task and removes none' }
    else { Write-Host '       none were registered by setup' }
    if ($known) {
        Write-Host '  3. Claude Duet briefings setup wrote'
        $null = Invoke-HubSetup -EngineArgs @('briefing', '--remove', '--dry-run') -Indent '       '
        Write-Host '  4. The claude-hub tools for Claude Code'
        $null = Invoke-HubSetup -EngineArgs @('mcp', 'uninstall', '--dry-run') -Indent '       '
        Write-Host '  5. The hub''s hooks in the Claude settings'
        $null = Invoke-HubSetup -EngineArgs @('hooks', 'uninstall', '--dry-run') -Indent '       '
    }
    if ($guardHere) {
        if (Test-SetupProtectedDir "$($state.guard.dir)") {
            Write-Host "  6. The guard in $($state.guard.dir): asked separately (one administrator prompt)"
        } else {
            Write-Host "  6. The unprotected trial copy of the guard in $($state.guard.dir)"
        }
    }
    if ($Purge) {
        if ($purgeProblem) {
            Write-SetupWarn "  7. The data folder $dataDir will NOT be deleted: $purgeProblem."
        } elseif ($dataExists) {
            Write-Host "  7. Delete the data folder $dataDir (settings, tokens, the database, logs)"
            if (Test-Path -LiteralPath (Join-Path $dataDir 'connector.json') -PathType Leaf) {
                Write-SetupWarn '       The connector keeps its files in this folder too. Turn it off first (docs\CONNECTOR.md,'
                Write-SetupWarn '       "Turning it off"): its scheduled task would start it again on a folder that is gone.'
            }
        } else {
            Write-Host "  7. The data folder $dataDir is not there."
        }
    } else {
        Write-Host "  The data folder $dataDir stays (delete it with -Purge)."
    }

    if ($DryRun) {
        Write-Host ''
        Write-Host 'Dry run: nothing was changed.'
        return
    }
    if (-not $Yes) {
        Write-Host ''
        $ok = Confirm-Setup 'Take Claude Hub off this PC?'
        if ($null -eq $ok) {
            Write-SetupBad 'Nobody can be asked here (no console). Run uninstall.ps1 again with -Yes.'
            $script:ExitCode = 1
            return
        }
        if (-not $ok) {
            Write-Host 'Nothing was changed.'
            return
        }
    }

    # ------------------------------------------------------------------ do it
    $failed = @()
    if ($doStop) {
        Write-SetupStep 'Stopping the hub and its Remote Control servers'
        $r = Invoke-SetupScript -Script (Join-Path $Root 'ops\stop-hub.ps1') -ScriptArgs $dirArgs -Indent '  '
        if ($r.Code -ne 0) { $failed += 'stopping the hub' }
        # Without -Profiles, -Stop ends every server this data folder's supervisor started (found by
        # the log file it writes to): also one that still runs for an account that is no longer
        # connected to Duet, or that config.json no longer has.
        $rcArgs = @('-Stop') + $dirArgs
        $r = Invoke-SetupScript -Script (Join-Path $Root 'ops\start-rc.ps1') -ScriptArgs $rcArgs -Indent '  '
        if ($r.Code -ne 0) { $failed += 'stopping the Remote Control servers' }
    }

    if ($doTasks) {
        Write-SetupStep 'Scheduled tasks'
        $r = Invoke-HubSetup -EngineArgs @('tasks', 'uninstall') -Indent '  '
        # Looking for a task that may be there: one that belongs to another hub is left alone, which is no failure.
        if ($r.Code -ne 0 -and -not $lookForTasks) { $failed += 'the scheduled tasks' }
    }
    if ($known) {
        Write-SetupStep 'Claude Duet briefings'
        $r = Invoke-HubSetup -EngineArgs @('briefing', '--remove') -Indent '  '
        if ($r.Code -ne 0) { $failed += 'the Duet briefings' }

        Write-SetupStep 'The claude-hub tools for Claude Code'
        $r = Invoke-HubSetup -EngineArgs @('mcp', 'uninstall') -Indent '  '
        if ($r.Code -ne 0) { $failed += 'the claude-hub tools' }

        Write-SetupStep 'The hub''s hooks in the Claude settings'
        $r = Invoke-HubSetup -EngineArgs @('hooks', 'uninstall') -Indent '  '
        if ($r.Code -ne 0) { $failed += 'the hooks' }
    }

    $guardResult = ''
    if ($guardHere) {
        Write-SetupStep 'The guard'
        $guardResult = Remove-SetupGuard $state $trial
        if ($guardResult -eq 'failed') { $failed += 'the guard' }
    }

    $purged = $false
    if ($Purge) {
        Write-SetupStep 'The data folder'
        $purged = Remove-SetupDataDir $dataDir $useHome
        if (-not $purged) { $failed += 'deleting the data folder' }
    }

    # ------------------------------------------------------------------ what stays behind
    Write-Host ''
    Write-Host 'What stays behind:'
    if (-not $purged -and (Test-Path -LiteralPath $dataDir -PathType Container)) {
        Write-Host "  - The data folder $dataDir (settings, tokens, the database, logs). Delete it by hand, or run"
        Write-Host "    uninstall.ps1$again -Purge"
    }
    Write-Host '  - This folder with its .venv.'
    Write-Host '  - Backups named settings.json.bak-hub-<time> where a settings file had been changed by something'
    Write-Host '    else since setup, and CLAUDE.md.bak-hub-<time> of briefings you had edited.'
    Write-Host '  - A briefing you edited by hand, and Duet folders that hold other files.'
    if ($guardResult -eq 'kept') { Write-Host "  - The guard in $($state.guard.dir)." }
    $duckDir = Join-Path $useHome '.duckdb'
    if (Test-Path -LiteralPath $duckDir -PathType Container) {
        Write-Host "  - ${duckDir}: an earlier version of the hub kept DuckDB's search extension there (this version"
        Write-Host '    keeps it in its data folder). Other programs that use DuckDB share that folder; delete it by hand'
        Write-Host '    if nothing else needs it.'
    }
    Write-Host '  - What you turned on yourself: the connector and its scheduled task (docs\CONNECTOR.md) and the'
    Write-Host '    Tailscale entries (ops\tailscale-serve.ps1 -Off, ops\connector-funnel.ps1 -Off).'
    Write-Host '  - Claude Code''s own records: trusted folders, Remote Control turned on, the accepted warning'
    Write-Host '    about running without permission prompts.'
    if ($lookForTasks) {
        Write-Host '  - If the data folder was deleted by hand: the hub''s hooks and the claude-hub tools in your Claude'
        Write-Host '    settings. Run setup.ps1 and then uninstall.ps1 to take them off.'
    }
    Write-Host '  Sessions that are open still list the claude-hub tools until they restart.'
    Write-Host ''
    if ($failed.Count -gt 0) {
        Write-SetupWarn ('Uninstall finished, but with problems: ' + ($failed -join ', ') + '. See the messages above.')
        $script:ExitCode = 1
    } else {
        Write-Host 'Claude Hub is taken off this PC.' -ForegroundColor Green
    }
}

$savedHome = $env:USERPROFILE
$savedData = $env:CLAUDE_HUB_DATA_DIR
Push-Location -LiteralPath $Root
try {
    Invoke-UninstallMain | Out-Null
} catch {
    Write-SetupBad ('uninstall.ps1 stopped: ' + $_.Exception.Message)
    $script:ExitCode = 1
} finally {
    Pop-Location
    $env:USERPROFILE = $savedHome
    $env:CLAUDE_HUB_DATA_DIR = $savedData
}
exit $script:ExitCode
