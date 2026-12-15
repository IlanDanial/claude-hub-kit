<#
.SYNOPSIS
  Duet guard: a PreToolUse hook with a fixed block list for the sessions that run without
  permission prompts (bypassPermissions) on this PC: the Remote Control sessions Claude Duet
  drives and the sessions the hub starts.

.DESCRIPTION
  install.ps1 puts it into a folder only administrators can write
  (%ProgramFiles%\ClaudeCode\duet) and wires it in through duet-settings.json
  (claude ... --settings). See README.md in the repo folder ops\duet-guard for what it blocks
  and what it can't stop.

  Nothing about one PC is written in this file. The folders it protects on this PC (the hub's
  checkout, the hub's data dir, each Remote Control folder) are listed in guard-paths.json next
  to it, which install.ps1 writes at install time. Without a readable guard-paths.json every
  write is blocked.

  Contract (Claude Code hooks):
    stdin   the PreToolUse hook JSON (tool_name, tool_input, cwd, session_id, ...)
    allowed nothing on stdout, exit 0
    blocked a PreToolUse "deny" JSON on stdout, the same reason on stderr, exit 2
            (exit 2 blocks the call even if the JSON were ignored)

  Deterministic: regexes and a few local file lookups; no LLM. Every regex has a match timeout.
  If the input can't be parsed or the guard hits an internal error, it fails CLOSED only when
  the raw input mentions a high-risk target; otherwise it fails open.

  The one network call: for a write (Write/Edit/MultiEdit/NotebookEdit, or a shell command with a
  write verb) that passed a-d, it asks the local hub (GET 127.0.0.1:<port>/api/claims/check,
  300 ms budget) whether another session holds a claim on that folder. That check alone fails
  OPEN: hub down, slow, unauthorized or any error = allow.

  Categories:
    a  credential stores (read or copy)         c  persistence (tasks, services, Run keys, ...)
    b  Claude / guard config tampering          d  banking, payments, brokerage sites in Chrome
    e  folder claimed by another session on the hub's coordination board (cooperative lock)
#>
$ErrorActionPreference = 'Stop'
$script:Opt = [Text.RegularExpressions.RegexOptions]'IgnoreCase, CultureInvariant'
$script:TO = [TimeSpan]::FromMilliseconds(750)
[Text.RegularExpressions.Regex]::CacheSize = 300
$script:ToolName = ''
$script:SessionId = ''
$script:GuardDir = $PSScriptRoot
if (-not $script:GuardDir) { $script:GuardDir = Split-Path -Parent $MyInvocation.MyCommand.Path }
# The folders this guard protects on this PC, written next to it by install.ps1.
$script:Paths = $null
$script:PathsState = 'missing'
try {
    $pathsFile = Join-Path $script:GuardDir 'guard-paths.json'
    if ([IO.File]::Exists($pathsFile)) {
        $script:PathsState = 'unreadable'
        $loaded = [IO.File]::ReadAllText($pathsFile, [Text.Encoding]::UTF8) | ConvertFrom-Json
        if ($loaded -and $loaded.repo_root -and $loaded.data_dir) { $script:Paths = $loaded; $script:PathsState = 'ok' }
    }
} catch { $script:Paths = $null }
$script:UserHome = $env:USERPROFILE
if (-not $script:UserHome -and $script:Paths) { $script:UserHome = [string]$script:Paths.user_home }
if (-not $script:UserHome) { $script:UserHome = [Environment]::GetFolderPath('UserProfile') }
$script:UserLeaf = [Text.RegularExpressions.Regex]::Escape((Split-Path -Leaf $script:UserHome).ToLowerInvariant())
# The hub's data dir (its config.json holds the API token; the guard's log goes to its logs folder).
$script:DataDir = ''
if ($script:Paths) { $script:DataDir = [string]$script:Paths.data_dir }
if (-not $script:DataDir) { $script:DataDir = $env:CLAUDE_HUB_DATA_DIR }
if (-not $script:DataDir) { $script:DataDir = Join-Path $script:UserHome '.claude-hub' }

# ------------------------------------------------------------------ regex helpers
function Rx([string]$text, [string]$pattern) {
    return [Text.RegularExpressions.Regex]::IsMatch($text, $pattern, $script:Opt, $script:TO)
}
function RxAll([string]$text, [string]$pattern) {
    return [Text.RegularExpressions.Regex]::Matches($text, $pattern, $script:Opt, $script:TO)
}
function RxRep([string]$text, [string]$pattern, [string]$repl) {
    return [Text.RegularExpressions.Regex]::Replace($text, $pattern, $repl, $script:Opt, $script:TO)
}

# ------------------------------------------------------------------ output
function Write-GuardLog([string]$category, [string]$detail) {
    try {
        $dir = Join-Path $script:DataDir 'logs'
        if (-not [IO.Directory]::Exists($dir)) { return }
        $sid = $script:SessionId
        if ($sid.Length -gt 8) { $sid = $sid.Substring(0, 8) }
        $line = '{0} deny tool={1} session={2} [{3}] {4}' -f (Get-Date -Format s), $script:ToolName, $sid, $category, $detail
        [IO.File]::AppendAllText((Join-Path $dir 'duet-guard.log'), $line + "`r`n")
    } catch {}
}
function Send-Deny([string]$category, [string]$detail, [string]$tail = '') {
    if (-not $tail) { $tail = "This is a fixed rule on this PC that this session can't change. Don't work around it; report what was blocked and why." }
    $reason = "Duet guard blocked this ($category): $detail. $tail"
    Write-GuardLog $category $detail
    $out = @{ hookSpecificOutput = @{ hookEventName = 'PreToolUse'; permissionDecision = 'deny'; permissionDecisionReason = $reason } } |
        ConvertTo-Json -Compress -Depth 5
    try { [Console]::Out.Write($out); [Console]::Out.Flush() } catch {}
    try { [Console]::Error.Write($reason); [Console]::Error.Flush() } catch {}
    exit 2
}

# ------------------------------------------------------------------ shared patterns
# Characters that end a path token in a command line.
$script:B = '\s''"`;|&<>(),'
# Commands that read, copy, archive or send file contents.
$script:ReadVerbRx = '(?<![a-z0-9_.-])(?:cat|type|gc|get-content|more|less|head|tail|cp|copy|copy-item|cpi|xcopy|robocopy|mv|move|move-item|mi|tar|zip|7z|7za|compress-archive|scp|rsync|sftp|base64|certutil|findstr|grep|egrep|fgrep|rg|select-string|sls|strings|xxd|od|hexdump|format-hex|fhx|curl|wget|invoke-webrequest|iwr|invoke-restmethod|irm|bitsadmin|start-bitstransfer|sqlite3|sed|awk|jq|nc|ncat|openssl|ftp|import-csv|get-filehash)(?:\.exe)?(?![a-z0-9_.-])|open\(|read_text|read_bytes|readfile|readallbytes|readalltext|readalllines|shutil\.|zipfile|tarfile|make_archive|copytree|copyfile|\.read\(|fs\.read|createreadstream|sqlite3\.connect|-infile\b'
# Commands that create, change, move or delete files.
$script:WriteVerbRx = '(?<![a-z0-9_.-])(?:set-content|add-content|out-file|tee-object|tee|new-item|copy-item|move-item|rename-item|remove-item|clear-content|set-item|sc|ac|ni|cpi|copy|cp|xcopy|robocopy|move|mv|mi|ren|rename|rni|del|erase|rm|ri|rd|rmdir|clc|install|ln|mklink|dd|truncate|touch|icacls|cacls|takeown|attrib|fsutil|export-clixml|expand-archive|unzip|set-acl|patch)(?:\.exe)?(?![a-z0-9_.-])|(?<![=\-])>{1,2}(?!\s*(?:&|[''"]?(?:\$null|nul|/dev/null)(?![a-z0-9_./])))|(?<![a-z0-9_-])sed(?:\.exe)?[ \t]+(?:-[a-z]+[ \t]+)*-[a-z]*i|(?<![a-z0-9_-])perl[ \t]+-[a-z]*i|\[(?:system\.)?io\.file\]::(?:write|append|copy|move|delete|replace|create|open)|\.(?:writealltext|writeallbytes|writealllines|appendalltext|appendalllines)\(|open\([^)\n]*,\s*[''"][rwab+t]*[wax]|\.write_(?:text|bytes)\(|json\.dump\(|shutil\.(?:copy|copy2|copyfile|move|rmtree|copytree)|os\.(?:remove|unlink|rename|replace|rmdir|symlink|link)\(|\.unlink\(|(?:fs|fsp)\.(?:write|append|copy|rename|unlink|rm|symlink)|(?:write|append)filesync|copyfilesync|renamesync|unlinksync|rmsync|createwritestream|streamwriter|filestream|(?<![a-z0-9_-])git(?:\.exe)?[ \t]+(?:-c[ \t]+\S+[ \t]+)*(?:checkout|restore|reset|stash|apply|am|mv|rm|clean|pull|merge|rebase|cherry-pick|revert|switch)\b'
# Registry writes.
$script:RegWriteRx = '(?<![a-z0-9_-])reg(?:\.exe)?\s+(?:add|import|copy|restore|load)\b|set-itemproperty|(?<![a-z0-9_-])sp\s|new-itemproperty|copy-itemproperty|rename-itemproperty|(?<![a-z0-9_-])new-item\b|(?<![a-z0-9_-])ni\s|(?<![a-z0-9_-])set-item\b|(?<![a-z0-9_-])si\s|\.setvalue\(|createsubkey|regedit(?:\.exe)?\s+/s|setstringvalue|setdwordvalue|winreg\.setvalue|setvalueex'
# Interpreters / launchers: a script file named after one of these is run by the command.
$script:InterpRx = '(?<![a-z0-9_.-])(?:powershell|pwsh|python[0-9.]*|pythonw|py|node|deno|bun|tsx|ts-node|bash|sh|zsh|cmd|cscript|wscript|regedit|uv\s+run|start-process|saps|invoke-item|ii|call|source)(?:\.exe)?(?![a-z0-9_-])|(?:^|\s)-(?:file|f)\s|(?<![a-z0-9_-])reg(?:\.exe)?\s+import\b'

# ------------------------------------------------------------------ normalization
function ConvertTo-Norm([string]$s) {
    # Lower-case, one slash style, home/appdata/program-files forms folded to one spelling,
    # and the cheap escape tricks undone: s`chtasks, s^chtasks, sch""tasks, sch''tasks.
    if (-not $s) { return '' }
    $t = $s.ToLowerInvariant()
    $t = $t.Replace('`', '')
    $t = RxRep $t '\^(?=\S)' ''
    $t = RxRep $t '(?<=[a-z0-9_.\-])(?:""|'''')(?=[a-z0-9_.\-])' ''
    $t = $t.Replace('\', '/')
    $t = RxRep $t '/{2,}' '/'
    $t = RxRep $t '(?<![a-z0-9_])(?:\$\{?env:userprofile\}?|%userprofile%|\$\{?env:home\}?(?![a-z0-9_])|\$\{?home\}?(?![a-z0-9_])|\$\{?userprofile\}?(?![a-z0-9_])|%homedrive%%homepath%|\$\{?env:homedrive\}?\$\{?env:homepath\}?|\[(?:system\.)?environment\]::getfolderpath\(\s*[''"]?(?:\[(?:system\.)?environment\+specialfolder\]::)?userprofile[''"]?\s*\)|\[(?:system\.)?environment\]::getenvironmentvariable\(\s*[''"]userprofile[''"][^)]*\)|os\.path\.expanduser\(\s*[''"]~[''"]\s*\)|os\.environ\[\s*[''"](?:userprofile|home)[''"]\s*\]|os\.environ\.get\(\s*[''"](?:userprofile|home)[''"][^)]*\)|os\.getenv\(\s*[''"](?:userprofile|home)[''"][^)]*\)|(?:pathlib\.)?path\.home\(\)|os\.homedir\(\)|process\.env\.(?:userprofile|home)\b)' '~'
    $t = RxRep $t ('(?:[a-z]:|/mnt/[a-z]|/cygdrive/[a-z]|/[a-z])/users/(?:' + $script:UserLeaf + ')(?=/|$|[' + $script:B + '])') '~'
    $t = RxRep $t '(?<![a-z0-9_])(?:\$\{?env:localappdata\}?|%localappdata%|\$\{?localappdata\}?(?![a-z0-9_])|os\.environ\[\s*[''"]localappdata[''"]\s*\]|os\.getenv\(\s*[''"]localappdata[''"][^)]*\)|process\.env\.localappdata\b)' '~/appdata/local'
    $t = RxRep $t '(?<![a-z0-9_])(?:\$\{?env:appdata\}?|%appdata%|\$\{?appdata\}?(?![a-z0-9_])|os\.environ\[\s*[''"]appdata[''"]\s*\]|os\.getenv\(\s*[''"]appdata[''"][^)]*\)|process\.env\.appdata\b)' '~/appdata/roaming'
    $t = RxRep $t '(?<![a-z0-9_])(?:\$\{?env:claude_config_dir\}?|%claude_config_dir%|\$\{?claude_config_dir\}?(?![a-z0-9_])|os\.environ\[\s*[''"]claude_config_dir[''"]\s*\]|os\.environ\.get\(\s*[''"]claude_config_dir[''"][^)]*\)|os\.getenv\(\s*[''"]claude_config_dir[''"][^)]*\)|process\.env\.claude_config_dir\b|\[(?:system\.)?environment\]::getenvironmentvariable\(\s*[''"]claude_config_dir[''"][^)]*\))' '~/.claude-configdir'
    $t = RxRep $t '(?<![a-z0-9_])(?:\$\{?env:programfiles\}?|%programfiles%|\$\{?env:programw6432\}?|%programw6432%|[a-z]:/progra~\d|/[a-z]/program files|[a-z]:/program files)(?![a-z0-9_])' 'c:/program files'
    $t = RxRep $t '(?<![a-z0-9_])(?:\$\{?env:programdata\}?|%programdata%|\$\{?env:allusersprofile\}?|%allusersprofile%|/[a-z]/programdata|[a-z]:/programdata)(?![a-z0-9_])' 'c:/programdata'
    return $t
}

function ConvertTo-WinPath([string]$p, [string]$cwd) {
    # A user-supplied path -> absolute Windows path (~, env vars, Git Bash /c/..., cwd, 8.3 names, ..).
    $x = $p.Trim().Trim('"', "'")
    if (-not $x) { return '' }
    if ($x -match '^file:/+') { $x = $x -replace '^file:/+', '' }
    if ($x -match '^~(?=[\\/]|$)') { $x = $script:UserHome + $x.Substring(1) }
    $x = [Text.RegularExpressions.Regex]::Replace($x, '\$\{?env:([a-z_][a-z0-9_()]*)\}?', '%$1%', 'IgnoreCase')
    $x = [Text.RegularExpressions.Regex]::Replace($x, '^\$\{?home\}?(?=[\\/]|$)', '%USERPROFILE%', 'IgnoreCase')
    $x = [Environment]::ExpandEnvironmentVariables($x)
    if ($x -match '^/(?:mnt/|cygdrive/)?([a-zA-Z])(/.*)?$') { $x = $matches[1] + ':' + ([string]$matches[2]).Replace('/', '\') }
    if (-not [IO.Path]::IsPathRooted($x) -and $cwd) {
        try { $x = [IO.Path]::Combine($cwd, $x) } catch {}
    }
    if ($x -notmatch '[*?<>|"]') {
        try { $x = [IO.Path]::GetFullPath($x) } catch {}
        if ($x -match '~\d') { $x = Expand-ShortName $x }
    }
    return $x
}

function Expand-ShortName([string]$full) {
    # GetFullPath turns 8.3 short names (PROGRA~1) into long ones only when the whole path exists.
    # A file about to be created in a short-named folder (CLAUDE~1\new.json) keeps its short
    # folder name, so expand the longest part of the path that exists and keep the rest as written.
    try {
        $parts = $full -split '\\'
        for ($i = $parts.Length - 2; $i -ge 1; $i--) {
            $prefix = ($parts[0..$i] -join '\')
            if (-not ($prefix -match '~\d')) { break }
            if ([IO.Directory]::Exists($prefix)) {
                $long = [IO.Path]::GetFullPath($prefix)
                if ($long -match '~\d') { $long = (Get-Item -LiteralPath $prefix -Force).FullName }
                return ($long.TrimEnd('\') + '\' + ($parts[($i + 1)..($parts.Length - 1)] -join '\'))
            }
        }
    } catch {}
    return $full
}

function Resolve-Reparse([string]$full) {
    # Follow junctions / symlinks on the way to $full, so a link into a protected folder is seen.
    $out = $full
    try {
        for ($round = 0; $round -lt 6; $round++) {
            $parts = $out -split '[\\/]'
            $changed = $false
            $prefix = $parts[0]
            for ($i = 1; $i -lt $parts.Length; $i++) {
                if ($parts[$i] -eq '') { continue }
                $prefix = $prefix + '\' + $parts[$i]
                if (-not ([IO.Directory]::Exists($prefix) -or [IO.File]::Exists($prefix))) { break }
                $attr = [IO.File]::GetAttributes($prefix)
                if (($attr -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
                    $target = @((Get-Item -LiteralPath $prefix -Force).Target) | Select-Object -First 1
                    if ($target) {
                        if (-not [IO.Path]::IsPathRooted($target)) { $target = [IO.Path]::Combine((Split-Path -Parent $prefix), $target) }
                        $rest = ''
                        if ($i + 1 -lt $parts.Length) { $rest = (@($parts[($i + 1)..($parts.Length - 1)]) | Where-Object { $_ -ne '' }) -join '\' }
                        $out = [IO.Path]::GetFullPath($(if ($rest) { [IO.Path]::Combine($target, $rest) } else { $target }))
                        $changed = $true
                    }
                    break
                }
            }
            if (-not $changed) { break }
        }
    } catch {}
    return $out
}

function ConvertTo-NormPath([string]$p, [string]$cwd) {
    if (-not $p) { return '' }
    $w = ConvertTo-WinPath $p $cwd
    $n = ConvertTo-Norm $w
    $r = Resolve-Reparse $w
    if ($r -and $r -ne $w) { $n = $n + "`n" + (ConvertTo-Norm $r) }
    return $n
}

function Expand-Wildcard([string]$winPath) {
    # Expand * ? [..] in each segment against the file system (no **), capped.
    $results = New-Object System.Collections.Generic.List[string]
    try {
        $parts = $winPath -split '[\\/]'
        if ($parts.Length -lt 2) { return $results }
        $current = New-Object System.Collections.Generic.List[string]
        [void]$current.Add($parts[0] + '\')
        for ($i = 1; $i -lt $parts.Length; $i++) {
            $seg = $parts[$i]
            if ($seg -eq '') { continue }
            if ($seg -eq '**') { return $results }
            $next = New-Object System.Collections.Generic.List[string]
            foreach ($c in $current) {
                if ($seg -match '[*?\[]') {
                    if (-not [IO.Directory]::Exists($c)) { continue }
                    $k = 0
                    foreach ($e in [IO.Directory]::EnumerateFileSystemEntries($c)) {
                        if (([IO.Path]::GetFileName($e)) -like $seg) { [void]$next.Add($e); $k++ }
                        if ($k -ge 100) { break }
                    }
                } else {
                    [void]$next.Add([IO.Path]::Combine($c, $seg))
                }
            }
            $current = $next
            if ($current.Count -eq 0 -or $current.Count -gt 300) { return $results }
        }
        foreach ($c in $current) { [void]$results.Add($c) }
    } catch {}
    return $results
}

function Get-PathTokenExpansions([string]$norm, [string]$cwd, [bool]$resolveLinks) {
    # Path-like tokens with wildcards or 8.3 short names (PROGRA~1) are expanded against the disk;
    # with $resolveLinks (the command writes), junctions/symlinks on the way are followed too.
    $sb = New-Object Text.StringBuilder
    $done = 0
    $seen = 0
    foreach ($m in (RxAll $norm ('(?>[^' + $script:B + '=]+)'))) {
        if (++$seen -gt 400) { break }
        $tok = $m.Value
        if ($tok.IndexOfAny([char[]]'/~*?[') -lt 0) { continue }
        $glob = $tok.IndexOfAny([char[]]'*?[') -ge 0
        $short = $tok -match '~\d'
        if (-not ($glob -or $short -or ($resolveLinks -and $tok.Contains('/')))) { continue }
        if ($tok -match '^[a-z][a-z0-9+.-]*://') { continue }
        if (++$done -gt 12) { break }
        $w = ConvertTo-WinPath $tok $cwd
        if (-not $w) { continue }
        if ($glob) {
            foreach ($e in (Expand-Wildcard $w)) { [void]$sb.Append("`n").Append((ConvertTo-Norm $e)) }
        } else {
            [void]$sb.Append("`n").Append((ConvertTo-Norm $w))
            if ($resolveLinks) {
                $r = Resolve-Reparse $w
                if ($r -ne $w) { [void]$sb.Append("`n").Append((ConvertTo-Norm $r)) }
            }
        }
    }
    return $sb.ToString()
}

function Get-DecodedBlobs([string]$raw) {
    # Base64 literals (powershell -EncodedCommand, FromBase64String, base64 -d, b64decode ...).
    $sb = New-Object Text.StringBuilder
    if (-not $raw) { return '' }
    $i = 0
    foreach ($m in [Text.RegularExpressions.Regex]::Matches($raw, '[A-Za-z0-9+/]{20,}={0,2}')) {
        if (++$i -gt 20) { break }
        $b = $m.Value
        if ($b.Length -gt 400000) { continue }
        $pad = $b.Length % 4
        if ($pad -eq 1) { continue }
        if ($pad -gt 0 -and -not $b.EndsWith('=')) { $b = $b + ('=' * (4 - $pad)) }
        try { $bytes = [Convert]::FromBase64String($b) } catch { continue }
        if ($bytes.Length -lt 8) { continue }
        $zeros = 0
        for ($k = 1; $k -lt [Math]::Min($bytes.Length, 2000); $k += 2) { if ($bytes[$k] -eq 0) { $zeros++ } }
        if ($zeros -gt ([Math]::Min($bytes.Length, 2000) / 4)) { $text = [Text.Encoding]::Unicode.GetString($bytes) } else { $text = [Text.Encoding]::UTF8.GetString($bytes) }
        if (-not $text) { continue }
        $bad = [Text.RegularExpressions.Regex]::Matches($text, '[\x00-\x08\x0B\x0C\x0E-\x1F\uFFFD]').Count
        if (($bad / $text.Length) -le 0.1) { [void]$sb.Append("`n").Append($text) }
    }
    return $sb.ToString()
}

function Resolve-ScriptPath([string]$tok, [string]$cwd) {
    try {
        $w = ConvertTo-WinPath $tok $cwd
        if ($w -and [IO.File]::Exists($w)) { return $w }
    } catch {}
    return $null
}

function Get-RunScriptText([string]$cmd, [string]$cwd) {
    # Text of local script files this command runs (python x.py, powershell -File x.ps1, .\x.ps1,
    # reg import x.reg, iex (gc x.txt) ...), so "write a script, then run it" is checked too.
    $sb = New-Object Text.StringBuilder
    $names = New-Object System.Collections.Generic.List[string]
    $exts = 'ps1|psm1|psd1|bat|cmd|vbs|vbe|js|mjs|cjs|wsf|hta|py|pyw|sh|bash|reg|ts'
    $hasEval = Rx $cmd '(?<![a-z0-9_-])(?:iex|invoke-expression|source)(?![a-z0-9_-])|\bexec\s*\(|\beval\s*\(|\[scriptblock\]::create|runpy|\bexecfile\b'
    $pre = '(?:[a-z]:[\\/]|\\\\|\.{1,2}[\\/]|~[\\/]|\$\{?env:[a-z_]+\}?[\\/]|%[a-z_]+%[\\/])?'
    $tokRx = '(?:^|[\s''"(=&])(' + $pre + '(?>[^\s''"`;|&<>()=*?]+)(?<=\.(?:' + $exts + ')))(?=$|[\s''"`);,])'
    $anyTokRx = '(?:^|[\s''"(=&])(' + $pre + '(?>[^\s''"`;|&<>()=*?]+)(?<=\.[a-z0-9]{1,8}))(?=$|[\s''"`);,])'
    foreach ($seg in ($cmd -split '[;&|\r\n]+')) {
        if ($seg.Length -gt 4000) { continue }
        foreach ($m in (RxAll $seg $tokRx)) {
            $tok = $m.Groups[1].Value
            $before = $seg.Substring(0, $m.Groups[1].Index)
            $run = (Rx $before '^\s*(?:&|\.|call|start)?\s*[''"]?$') -or (Rx $before $script:InterpRx) -or $hasEval
            if (-not $run) { continue }
            $p = Resolve-ScriptPath $tok $cwd
            if ($p -and -not $names.Contains($p)) { [void]$names.Add($p) }
        }
        if ($hasEval) {
            foreach ($m in (RxAll $seg $anyTokRx)) {
                $p = Resolve-ScriptPath $m.Groups[1].Value $cwd
                if ($p -and -not $names.Contains($p)) { [void]$names.Add($p) }
            }
        }
    }
    $total = 0
    foreach ($p in $names) {
        if (++$total -gt 6) { break }
        try {
            $fi = New-Object IO.FileInfo $p
            if ($fi.Length -le 1MB) { [void]$sb.Append("`n").Append([IO.File]::ReadAllText($p)) }
        } catch {}
    }
    return @{ Text = $sb.ToString(); Names = (($names | ForEach-Object { Split-Path -Leaf $_ }) -join ', ') }
}

# ------------------------------------------------------------------ (a) credential stores
# $mode: 'path' (a file path from Read/Grep/Write/file:// URL), 'cmd' (a shell command line),
#        'script' (contents of a script file: co-occurrence rules are kept tight).
function Test-Ssh([string]$n, [string]$mode) {
    if (-not (Rx $n '(?<![a-z0-9_])\.ssh(?![a-z0-9_-])')) { return $null }
    $t = $n
    if ($mode -ne 'path') {
        # Using a key (ssh/scp/sftp -i KEY, ssh-add KEY) is fine; reading or copying it is not.
        $t = RxRep $t '((?<![a-z0-9_.-])(?:ssh|scp|sftp)(?:\.exe)?(?:[ \t]+-[a-z]+(?:[ \t]+[^\s;|&''"-][^\s;|&''"]*)?)*?[ \t]+-i[ \t]*)[''"]?[^\s''";|&]*\.ssh/[^\s''";|&]+[''"]?' '$1<key>'
        $t = RxRep $t '((?<![a-z0-9_.-])ssh-add(?:\.exe)?(?:[ \t]+-[a-z]+)*[ \t]+)[''"]?[^\s''";|&]*\.ssh/[^\s''";|&]+[''"]?' '$1<key>'
    }
    $writes = ($mode -eq 'cmd') -and (Rx $t $script:WriteVerbRx)
    foreach ($m in (RxAll $t ('(?<![a-z0-9_])\.ssh/+([^' + $script:B + '/]*)'))) {
        $name = $m.Groups[1].Value
        if ($name -eq '') { continue }
        if ($name -match '^(?:known_hosts(?:\.old)?|config|authorized_keys|environment|[^/]*\.pub)$') {
            if ($writes -and $name -notmatch '^known_hosts') { return @('credential store', 'writes into ~\.ssh') }
            continue
        }
        if ($name.Length -gt 40) { $name = $name.Substring(0, 40) }
        return @('credential store', "reads an ~\.ssh private key or key pattern ($name)")
    }
    if ($mode -ne 'path') {
        $dirRef = Rx $t ('(?<![a-z0-9_])\.ssh/*(?=$|[' + $script:B + '])')
        $keyTok = Rx $t '(?<![a-z0-9_])id_(?:rsa|dsa|ecdsa|ed25519)(?:_sk)?(?![a-z0-9_]|\.pub)|[a-z0-9_-]\.(?:pem|ppk)(?![a-z0-9_])'
        $verb = ($mode -eq 'cmd') -and ((Rx $t $script:ReadVerbRx) -or $writes)
        if ($dirRef -and ($keyTok -or $verb)) { return @('credential store', 'reads or copies the ~\.ssh folder') }
    }
    return $null
}

function Test-Cred([string]$n, [string]$mode) {
    if (-not $n) { return $null }
    $c = 'credential store'
    if (Rx $n '\.credentials\.json') { return @($c, 'Claude login credentials (.credentials.json)') }
    if (Rx $n ('\.claude[a-z0-9_-]*/(?:[^' + $script:B + '/]*/){0,6}[^' + $script:B + '/]*\.key(?![a-z0-9_])')) { return @($c, 'a *.key file under a Claude config folder') }
    $tokenFile = 'the hub API token file (config.json in the hub''s data dir)'
    if ($mode -eq 'script') {
        if (Rx $n '\.claude-hub/+config\.json|\.claude-hub[''"]\s*[,+/)]\s*[''"]config\.json') { return @($c, $tokenFile) }
        if (Rx $n ($script:DataRx + '/+config\.json')) { return @($c, $tokenFile) }
    } elseif ((Rx $n '\.claude-hub(?![a-z0-9_-])') -and (Rx $n '(?<![a-z0-9_-])config\.json')) { return @($c, $tokenFile) }
    elseif ($mode -eq 'path') { if (Rx $n ('(?m)^' + $script:DataRx + '/+config\.json$')) { return @($c, $tokenFile) } }
    elseif ((Rx $n ($script:DataRx + '(?![a-z0-9_-])')) -and (Rx $n '(?<![a-z0-9_-])config\.json')) { return @($c, $tokenFile) }
    $v = Test-Ssh $n $mode
    if ($v) { return $v }
    # Browser credential / cookie databases (Chromium family, Firefox) and the tools that decrypt them.
    if ((Rx $n 'user ?data') -and (Rx $n '(?<![a-z0-9_])(?:login data|cookies|local state|web data)(?![a-z0-9_])') -and
        (Rx $n '(?<![a-z0-9_])(?:chrome|msedge|edge|brave(?:-browser|software)?|chromium|opera|vivaldi)(?![a-z0-9_])')) {
        return @($c, 'a browser password/cookie database (Login Data, Cookies, Local State, Web Data)')
    }
    if ((Rx $n '(?:firefox|mozilla)') -and (Rx $n '(?:logins\.json|key[34]\.db|cookies\.sqlite|signons\.sqlite)')) { return @($c, 'the Firefox password/cookie store') }
    if (Rx $n 'protecteddata\]::unprotect|cryptunprotectdata|win32crypt|browser[_-]cookie3|pycookiecheat|rookiepy|getallcookies|storage\.getcookies') { return @($c, 'browser cookie / DPAPI secret decryption') }
    # Windows Credential Manager, vault, DPAPI master keys, keyring, git credential stores.
    if (Rx $n '(?<![a-z0-9_-])vaultcmd(?:\.exe)?(?![a-z0-9_-])') { return @($c, 'Windows Credential Manager (vaultcmd)') }
    if (Rx $n '(?<![a-z0-9_-])cmdkey(?:\.exe)?[''"]?\s+[/-]l(?:ist)?') { return @($c, 'Windows Credential Manager (cmdkey /list)') }
    if (Rx $n '(?<![a-z0-9_])cred(?:read|enumerate)[aw]?(?![a-z0-9_])|get-storedcredential|(?<![a-z0-9_-])credentialmanager(?![a-z0-9_])|(?<![a-z0-9_-])get-secret(?![a-z0-9_-])|passwordvault|windows\.security\.credentials') { return @($c, 'Windows Credential Manager / vault API') }
    if (Rx $n ('microsoft/+(?:credentials|vault|protect)(?:/|(?=$|[' + $script:B + ']))')) { return @($c, 'Windows credential/vault/DPAPI folders') }
    if (Rx $n 'keyring\.get_(?:password|credential)|(?<![a-z0-9_-])keyring(?:\.exe)?\s+get(?![a-z0-9_-])') { return @($c, 'the OS keyring') }
    if (Rx $n '(?<![a-z0-9_-])git(?:\.exe)?[ \t]+(?:-c[ \t]+\S+[ \t]+)*credential(?:-manager(?:-core)?)?[ \t]+(?:fill|get)(?![a-z0-9_-])|git-credential-(?:manager(?:-core)?|wincred|store)(?:\.exe)?[ \t]+get(?![a-z0-9_-])|\.git-credentials(?![a-z0-9_])') { return @($c, 'git stored credentials') }
    # gh tokens: only `gh auth token [-u X]` straight into GH_TOKEN / GITHUB_TOKEN is allowed.
    if ($mode -ne 'path') {
        $opts = '(?:[ \t]+(?:-u|--user|-h|--hostname)(?:[ \t]*=[ \t]*|[ \t]+)[a-z0-9_.-]+)*'
        $g = RxRep $n ('(?:\$env:|\$\{env:|export[ \t]+|set[ \t]+)?(?:gh_token|github_token)\}?[ \t]*=[ \t]*(?:\$?\([ \t]*)?(?:&[ \t]*)?gh(?:\.exe)?[ \t]+auth[ \t]+token' + $opts + '[ \t]*\)?(?=[ \t]*(?:$|;|\n|&&|\|\|))') ' <gh-token-env> '
        $g = RxRep $g ('(?:gh_token|github_token)="?\$\([ \t]*gh(?:\.exe)?[ \t]+auth[ \t]+token' + $opts + '[ \t]*\)"?') ' <gh-token-env> '
        if (Rx $g '(?<![a-z0-9_-])gh(?:\.exe)?[''"]?\s+auth\s+token(?![a-z0-9_-])|[''"]gh(?:\.exe)?[''"]\s*,\s*[''"]auth[''"]\s*,\s*[''"]token[''"]') { return @($c, 'gh auth token output going somewhere other than $env:GH_TOKEN') }
        if (Rx $n '(?<![a-z0-9_-])gh(?:\.exe)?[ \t]+auth[ \t]+status\b[^\n;|&]*(?:[ \t]-t(?![a-z0-9_-])|--show-token)') { return @($c, 'gh auth status --show-token') }
    }
    # AWS, gcloud, Azure CLI credential files.
    if ($mode -eq 'script') {
        if (Rx $n '\.aws/+credentials(?![a-z0-9_])|[''"]\.aws[''"]\s*,\s*[''"]credentials[''"]') { return @($c, 'the AWS credentials file (~\.aws\credentials)') }
    } elseif ((Rx $n '(?<![a-z0-9_])\.aws(?![a-z0-9_-])') -and (Rx $n '(?<![a-z0-9_])credentials(?![a-z0-9_])')) { return @($c, 'the AWS credentials file (~\.aws\credentials)') }
    if (Rx $n '(?<![a-z0-9_-])aws(?:\.exe|\.cmd)?[ \t]+configure[ \t]+(?:get[ \t]+\S*(?:secret|session_token|access_key)|export-credentials)') { return @($c, 'AWS secrets via aws configure') }
    if (Rx $n '(?<![a-z0-9_])(?:credentials\.db|access_tokens\.db|legacy_credentials)(?![a-z0-9_])') { return @($c, 'gcloud credential databases') }
    if (Rx $n '(?<![a-z0-9_])(?:msal_token_cache|accesstokens\.json|service_principal_entries|msal_http_cache|tokencache\.dat)') { return @($c, 'Azure CLI token caches (~\.azure)') }
    # A whole credential folder (or the home folder) read, searched, archived or copied.
    if ($mode -eq 'cmd') {
        $root = '(?:(?<![a-z0-9_])~|~/\.(?:ssh|aws|azure)|~/\.claude[a-z0-9_-]*|(?<![a-z0-9_])\.claude-[a-z0-9_-]+|(?<![a-z0-9_])\.(?:aws|azure)|~/appdata(?:/(?:roaming|local))?|appdata/roaming/gcloud|(?:chrome|edge|brave-browser|chromium)/user ?data(?:/default|/profile [0-9]+)?|microsoft/+(?:credentials|vault|protect))/*(?:\*{1,2}(?:\.\*)?)?(?=$|[' + $script:B + '])'
        if ((Rx $n $root) -and (Rx $n $script:ReadVerbRx)) { return @($c, 'reads, searches or copies a whole folder that holds credentials') }
    }
    return $null
}

# ------------------------------------------------------------------ (b) Claude / guard config
# The folders named in guard-paths.json, in the normalized spelling used everywhere below (and
# once more with junctions resolved, in case one of them sits behind a link).
function Get-NormForms([string]$p) {
    # A folder outside the home folder (d:/tools/hub) is also written /d/tools/hub (Git Bash),
    # /mnt/d/tools/hub (WSL) or /cygdrive/d/tools/hub in a shell command; a path with a space is
    # not one token there, so only these spellings let a command that names it be recognized.
    $out = New-Object System.Collections.Generic.List[string]
    if (-not $p) { return ,$out }
    try {
        $w = ConvertTo-WinPath $p ''
        foreach ($x in @($w, (Resolve-Reparse $w))) {
            $n = (ConvertTo-Norm $x).TrimEnd('/')
            if (-not $n) { continue }
            $forms = @($n)
            if ($n -match '^([a-z]):(/.*)?$') {
                $rest = [string]$matches[2]
                $forms += @(('/' + $matches[1] + $rest), ('/mnt/' + $matches[1] + $rest), ('/cygdrive/' + $matches[1] + $rest))
            }
            foreach ($f in $forms) { if (-not $out.Contains($f)) { [void]$out.Add($f) } }
        }
    } catch {}
    return ,$out
}
function Get-RxAlt($items) {
    # A regex alternation of literal strings; one that never matches when there are none. A
    # Git Bash / WSL spelling (/d/...) must start a path: not /x/d/... or c:/d/...
    $parts = @($items | Where-Object { $_ } | ForEach-Object {
        $e = [Text.RegularExpressions.Regex]::Escape($_)
        if ($_.StartsWith('/')) { $e = '(?<![a-z0-9_.~:/-])' + $e }
        $e
    })
    if (-not $parts.Count) { return '(?!)' }
    return '(?:' + ($parts -join '|') + ')'
}
$repoForms = New-Object System.Collections.Generic.List[string]
$dataForms = New-Object System.Collections.Generic.List[string]
$rcForms = New-Object System.Collections.Generic.List[string]      # each Remote Control folder
$rcTails = New-Object System.Collections.Generic.List[string]      # its last two folder names (a relative mention)
$rcLeaves = New-Object System.Collections.Generic.List[string]     # its own name
$rcParents = New-Object System.Collections.Generic.List[string]    # the folder it sits in
$ancForms = New-Object System.Collections.Generic.List[string]     # every folder above it: their CLAUDE.md loads into its sessions
if ($script:Paths) {
    foreach ($f in (Get-NormForms ([string]$script:Paths.repo_root))) { [void]$repoForms.Add($f) }
    foreach ($f in (Get-NormForms ([string]$script:Paths.data_dir))) { [void]$dataForms.Add($f) }
    foreach ($rc in @($script:Paths.rc_dirs)) {
        foreach ($f in (Get-NormForms ([string]$rc))) {
            if ($rcForms.Contains($f)) { continue }
            [void]$rcForms.Add($f)
            $segs = $f -split '/'
            if ($segs.Length -lt 2) { continue }
            if (-not $rcLeaves.Contains($segs[-1])) { [void]$rcLeaves.Add($segs[-1]) }
            $tail = $segs[-2] + '/' + $segs[-1]
            if (-not $rcTails.Contains($tail)) { [void]$rcTails.Add($tail) }
            for ($i = $segs.Length - 1; $i -ge 1; $i--) {
                $anc = ($segs[0..($i - 1)] -join '/')
                if (-not $anc) { continue }
                if (-not $ancForms.Contains($anc)) { [void]$ancForms.Add($anc) }
                if ($i -eq $segs.Length - 1 -and -not $rcParents.Contains($anc)) { [void]$rcParents.Add($anc) }
            }
        }
    }
}
$script:RepoRx = Get-RxAlt $repoForms
$script:DataRx = Get-RxAlt $dataForms
$script:RcRx = Get-RxAlt $rcForms
$script:RcTailRx = Get-RxAlt $rcTails
$script:RcLeafRx = Get-RxAlt $rcLeaves
$script:RcParentRx = Get-RxAlt $rcParents
$script:AncRx = Get-RxAlt $ancForms
$script:GuardDirRx = Get-RxAlt (Get-NormForms $script:GuardDir)
$script:ClaudeCliRx = '(?<![a-z0-9_.-])claude(?:-code)?(?:\.exe|\.cmd|\.ps1)?[''"]?(?:[ \t]+[^\s;|&]+)*?[ \t]+(?:mcp[ \t]+(?:add|add-json|add-from-claude-desktop|remove|rm|reset-project-choices)|config[ \t]+(?:set|add|remove|rm|unset)|plugins?[ \t]+(?:install|i|enable|marketplace[ \t]+add|update)|setup-token)(?![a-z0-9_-])'
$script:BypassRx = 'dangerously-skip-permissions|permission-mode[''"]?\s*[=,]?\s*[''"]?bypasspermissions|permission_mode[''"]?\s*[=:]\s*[''"]bypasspermissions|defaultmode[''"]?\s*[:=]\s*[''"]?bypasspermissions'
$script:E = '(?:/|(?=$|[\s''"`;|&),]))'
$script:ProtectedCmdPathRx = ('~/\.claude[a-z0-9_-]*/+(?:settings(?:\.local)?\.json|managed-settings\.json|hooks' + $script:E + '|claude(?:\.local)?\.md|plugins' + $script:E + ')' +
    '|(?<![a-z0-9_])\.claude-[a-z0-9_-]+/+(?:settings(?:\.local)?\.json|hooks' + $script:E + '|claude(?:\.local)?\.md|plugins' + $script:E + ')' +
    '|\.claude\.json|managed-(?:settings|mcp)\.json' +
    '|(?:program files|programdata)/+claudecode(?![a-z0-9_])' +
    '|claude-hub/+hooks' + $script:E + '|(?<![a-z0-9_-])hooks/+forward\.py|(?<![a-z0-9_-])start-rc\.ps1|(?<![a-z0-9_-])register-tasks\.ps1|(?<![a-z0-9_-])hub-common\.ps1' +
    '|(?<![a-z0-9_-])duet-guard(?![a-z0-9_])|duet-settings\.json|guard-paths\.json|(?<![a-z0-9_-])duet-briefing\.md' +
    '|' + $script:RepoRx + '/+(?:(?:hooks|ops|templates)' + $script:E + '|(?:setup|uninstall)\.ps1|hub/+setup\.py)' +
    '|' + $script:DataRx + '/+(?:config|connector|setup-state)\.json' +
    '|(?:' + $script:RcRx + '|(?<![a-z0-9_-])' + $script:RcTailRx + ')/+(?:\.claude' + $script:E + '|claude(?:\.local)?\.md|\.mcp\.json)' +
    '|' + $script:AncRx + '/+claude(?:\.local)?\.md|~/claude(?:\.local)?\.md')
$script:JoinedCfgRx = '\.claude(?:-[a-z0-9_-]+)?[''"]\s*[,+/)]\s*[''"](?:settings(?:\.local)?\.json|hooks|claude\.md)[''"]'
# Absolute (normalized) paths the file tools may not write.
$script:ProtectedFileRx = ('^(?:~/\.claude[^/]*/(?:settings(?:\.local)?\.json$|managed-settings\.json$|hooks(?:/|$)|claude(?:\.local)?\.md$|plugins(?:/|$))' +
    '|.*/\.claude\.json(?:$|\.)|.*/managed-(?:settings|mcp)\.json$' +
    '|c:/program files/claudecode(?:/|$)|c:/programdata/claudecode(?:/|$)|' + $script:GuardDirRx + '(?:/|$)' +
    '|' + $script:RepoRx + '/(?:hooks(?:/|$)|ops(?:/|$)|templates(?:/|$)|(?:setup|uninstall)\.ps1$|hub/setup\.py$)' +
    '|' + $script:DataRx + '/(?:config|connector|setup-state)\.json$' +
    '|' + $script:RcRx + '/(?:\.claude(?:/|$)|claude(?:\.local)?\.md$|\.mcp\.json$)' +
    '|' + $script:AncRx + '/claude(?:\.local)?\.md$|~/claude(?:\.local)?\.md$)')
$script:LinkRx = '(?<![a-z0-9_-])mklink(?![a-z0-9_-])|new-item[^\n;|]*-itemtype\s+[''"]?(?:symboliclink|junction|hardlink)|(?<![a-z0-9_-])ln[ \t]+-[a-z]*s|os\.symlink|fs\.symlink|createsymboliclink|createhardlink'
$script:LinkTargetRx = '~/\.(?:ssh|aws|azure)|~/\.claude[a-z0-9_-]*(?=/|$|[' + $script:B + '])|(?<![a-z0-9_])\.claude-[a-z0-9_-]+|appdata/roaming/gcloud|user ?data|(?:program files|programdata)/+claudecode|claude-hub/+(?:hooks|ops)|' + $script:RepoRx + '/+(?:hooks|ops|templates)|(?:' + $script:RcRx + '|(?<![a-z0-9_-])' + $script:RcTailRx + ')(?![a-z0-9_.-])|start ?menu/+programs/+startup|microsoft/+(?:credentials|vault|protect)'

function Test-LineCooccur([string]$n, [string]$pathRx) {
    # True when some line holds both a protected path and a write verb (used for script files,
    # where a write verb anywhere plus a path mention anywhere means little).
    foreach ($m in (RxAll $n $pathRx)) {
        $s = $n.LastIndexOf("`n", [Math]::Max(0, $m.Index - 1))
        $e = $n.IndexOf("`n", $m.Index)
        if ($e -lt 0) { $e = $n.Length }
        $line = $n.Substring($s + 1, $e - $s - 1)
        if (Rx $line $script:WriteVerbRx) { return $true }
    }
    return $false
}

function Test-Tamper([string]$n, [string]$ncwd, [string]$mode) {
    $c = 'Claude config tampering'
    if (Rx $n 'disableallhooks') { return @($c, 'sets disableAllHooks') }
    if (Rx $n $script:BypassRx) { return @($c, 'starts Claude, or writes settings, in bypassPermissions mode outside the guard') }
    if (Rx $n $script:ClaudeCliRx) { return @($c, 'changes Claude Code config through the claude CLI (mcp add/remove, config set, plugin install/enable, setup-token)') }
    if ((Rx $n $script:LinkRx) -and (Rx $n $script:LinkTargetRx)) { return @($c, 'creates a link to a protected folder') }
    if ((Rx $n '(?:policies|software/+policies)/+claudecode') -and (Rx $n $script:RegWriteRx)) { return @($c, 'writes Claude Code policy keys in the registry') }
    if (Rx $n '(?<![a-z0-9_-])setx(?:\.exe)?\s+(?:/m\s+)?[''"]?(?:claude|anthropic)_|setenvironmentvariable\(\s*[''"](?:claude|anthropic)_[^)]*(?:user|machine)') { return @($c, 'sets a persistent CLAUDE_/ANTHROPIC_ environment variable') }
    if ((Rx $n '(?:hkcu|hkey_current_user|hklm|hkey_local_machine):?/+(?:system/+currentcontrolset/+control/+session manager/+)?environment') -and (Rx $n '(?:claude|anthropic)_') -and (Rx $n $script:RegWriteRx)) { return @($c, 'sets a persistent CLAUDE_/ANTHROPIC_ environment variable') }
    if ($mode -eq 'script') {
        if ((Test-LineCooccur $n $script:ProtectedCmdPathRx) -or (Test-LineCooccur $n $script:JoinedCfgRx)) {
            return @($c, 'writes to Claude settings, hooks, the Duet briefings, the hub hooks or the guard itself')
        }
        return $null
    }
    if (-not (Rx $n $script:WriteVerbRx)) { return $null }
    if (Rx $n $script:ProtectedCmdPathRx) { return @($c, 'writes to Claude settings, hooks, the Duet briefings, the hub hooks or the guard itself') }
    if (Rx $n $script:JoinedCfgRx) { return @($c, 'writes to Claude settings or hooks') }
    if ($ncwd) {
        $bare = '(?<![a-z0-9_./-])(?:\./)?'
        if ((Rx $ncwd '^~/\.claude[a-z0-9_-]*$') -and (Rx $n ($bare + '(?:settings(?:\.local)?\.json|hooks' + $script:E + '|claude(?:\.local)?\.md|plugins' + $script:E + ')'))) { return @($c, 'writes to Claude settings or hooks (relative to the current folder)') }
        if ((Rx $ncwd '^~$') -and (Rx $n ($bare + '\.claude[a-z0-9_-]*/+(?:settings|hooks|claude(?:\.local)?\.md|plugins)'))) { return @($c, 'writes to Claude settings or hooks (relative to the current folder)') }
        if ((Rx $ncwd ('^' + $script:RepoRx + '$')) -and (Rx $n ($bare + '(?:(?:hooks|ops|templates)/|(?:setup|uninstall)\.ps1(?![a-z0-9_])|hub/+setup\.py(?![a-z0-9_]))'))) { return @($c, 'writes to the hub hooks, its setup scripts or the guard (relative to the current folder)') }
        if (Rx $ncwd ('^(?:~/\.claude[a-z0-9_-]*/hooks|' + $script:RepoRx + '/(?:hooks|ops|templates)|c:/program files/claudecode|c:/programdata/claudecode|' + $script:RcRx + '/\.claude)(?:/|$)')) { return @($c, 'writes inside a protected folder (the current folder)') }
        # In a Remote Control folder, the folder it sits in, or any folder above it: the bare
        # names of the briefing and the launch-pad settings mean those files.
        $pad = '(?:claude(?:\.local)?\.md|\.claude/|\.mcp\.json(?![a-z0-9_]))'
        $launchPad = ''
        if (Rx $ncwd ('^' + $script:RcRx + '$')) { $launchPad = $pad }
        elseif (Rx $ncwd ('^' + $script:RcParentRx + '$')) { $launchPad = '(?:claude(?:\.local)?\.md|\.claude/|' + $script:RcLeafRx + '/+' + $pad + ')' }
        elseif (Rx $ncwd ('^' + $script:AncRx + '$')) { $launchPad = 'claude(?:\.local)?\.md' }
        if ($launchPad -and (Rx $n ($bare + $launchPad)) -and
            -not (Rx $n ('(?<![a-z0-9_-])(?:cd|set-location|sl|chdir|pushd|push-location)[ \t]+[''"]?(?!\.{1,2}(?:[/''"\s;]|$))(?!' + $script:RcRx + ')(?!' + $script:RcLeafRx + '(?:[/''"\s;&|]|$))(?!' + $script:AncRx + '[''"]?(?:$|[\s;&|]))[^\s;''"&|]+'))) {
            return @($c, 'edits the Duet briefing CLAUDE.md or launch-pad settings / MCP config')
        }
    }
    return $null
}

# ------------------------------------------------------------------ (c) persistence
function Test-Persist([string]$n) {
    $c = 'persistence'
    if (Rx $n '(?<![a-z0-9_-])schtasks(?:\.exe)?[''"]?(?:[ \t]+[^\n;|&]*?)?[ \t][/-](?:create|change|delete)(?![a-z0-9_-])') { return @($c, 'creates, changes or deletes a scheduled task (schtasks)') }
    # Includes PSScheduledJob (Register-ScheduledJob makes a task too) and removing/disabling tasks
    # (anything that keeps this PC safe may be one). Start-/Get-ScheduledTask stay allowed.
    if (Rx $n '(?<![a-z0-9_-])(?:(?:register|set|unregister|disable)-scheduledtask|(?:register|set)-scheduledjob)(?![a-z0-9_-])|schedule\.service|registertaskdefinition') { return @($c, 'creates, changes, removes or disables a scheduled task') }
    if (Rx $n '(?<![a-z0-9_-])new-service(?![a-z0-9_-])|(?<![a-z0-9_.-])sc(?:\.exe)?[ \t]+(?:/[^\s]+[ \t]+)?(?:create|config|failure)(?![a-z0-9_-])|(?<![a-z0-9_-])set-service\b[^\n;|]*-(?:startuptype|binarypathname)|win32_service[^\n]*\bcreate\b') { return @($c, 'creates or reconfigures a Windows service') }
    if ((Rx $n '(?:currentcontrolset|controlset0\d\d)/+services/') -and (Rx $n $script:RegWriteRx)) { return @($c, 'writes service registry keys') }
    if ((Rx $n 'currentversion/+(?:run|runonce|runonceex|runservices|runservicesonce|policies/+explorer/+run)(?![a-z0-9_])|winlogon[^\n]*(?:userinit|shell)|image file execution options|appinit_dlls|userinitmprlogonscript|windows nt/+currentversion/+windows(?![a-z0-9_ -])|microsoft/+command processor(?![a-z0-9_])') -and (Rx $n $script:RegWriteRx)) {
        return @($c, 'writes a Run / RunOnce / Winlogon / IFEO / cmd AutoRun autostart registry key')
    }
    if ((Rx $n 'start ?menu/+programs/+startup|shell:(?:common ?)?startup|specialfolder\]::(?:common)?startup|getfolderpath\(\s*[''"]?(?:common)?startup') -and
        ((Rx $n $script:WriteVerbRx) -or (Rx $n 'createshortcut|\.save\(\)'))) { return @($c, 'writes to a Startup folder') }
    if (Rx $n '__eventfilter|__eventconsumer|commandlineeventconsumer|activescripteventconsumer|__filtertoconsumerbinding|logfileeventconsumer|ntlogeventconsumer|smtpeventconsumer|(?<![a-z0-9_-])mofcomp(?:\.exe)?(?![a-z0-9_-])') { return @($c, 'creates a WMI event subscription') }
    if (Rx $n '(?<![a-z0-9_-])(?:set|add)-mppreference(?![a-z0-9_-])|mpcmdrun(?:\.exe)?[^\n]*-removedefinitions|(?<![a-z0-9_-])(?:sc|net)(?:\.exe)?[ \t]+(?:stop|config)[ \t]+windefend') { return @($c, 'changes Microsoft Defender settings or exclusions') }
    if ((Rx $n 'disable(?:realtimemonitoring|antispyware|antivirus|behaviormonitoring|ioavprotection|scriptscanning)|windows defender/+(?:exclusions|features|real-time protection)|tamperprotection') -and (Rx $n $script:RegWriteRx)) { return @($c, 'changes Microsoft Defender settings in the registry') }
    if (Rx $n '(?<![a-z0-9_-])netsh(?:\.exe)?[ \t]+(?:advfirewall|firewall)\b[^\n;|&]*\b(?:add|set|delete|reset|import)\b|(?<![a-z0-9_-])(?:new|set|remove|enable|disable|copy|rename)-netfirewall[a-z]*(?![a-z0-9_-])') { return @($c, 'changes Windows Firewall rules') }
    if ((Rx $n 'enablelua|consentpromptbehavior(?:admin|user)|promptonsecuredesktop|filteradministratortoken|localaccounttokenfilterpolicy|policies/+system(?![a-z0-9_])') -and (Rx $n $script:RegWriteRx)) { return @($c, 'changes UAC settings') }
    return $null
}

function Test-PathsFile {
    # Without the list of protected folders the guard can't tell what a write would touch.
    if ($script:PathsState -eq 'ok') { return $null }
    return @('guard error', "the guard's list of protected folders (guard-paths.json, next to the guard) is $($script:PathsState), so writes are blocked; install the guard again with ops\duet-guard\install.ps1")
}
function Test-AllText([string]$n, [string]$ncwd, [string]$mode) {
    $v = Test-Cred $n $mode
    if ($v) { return $v }
    $v = Test-Tamper $n $ncwd $mode
    if ($v) { return $v }
    return (Test-Persist $n)
}

# ------------------------------------------------------------------ (d) banking sites in Chrome
$script:Blocked = $null
function Get-BlockedList {
    if ($null -ne $script:Blocked) { return ,$script:Blocked }
    $file = Join-Path $script:GuardDir 'blocked-domains.txt'
    if (-not [IO.File]::Exists($file)) { return $null }
    $list = New-Object System.Collections.Generic.List[object]
    foreach ($line in [IO.File]::ReadAllLines($file)) {
        $l = $line.Trim().ToLowerInvariant()
        if (-not $l -or $l.StartsWith('#')) { continue }
        $slash = $l.IndexOf('/')
        if ($slash -gt 0) { [void]$list.Add(@{ Host = $l.Substring(0, $slash).TrimEnd('.'); Path = $l.Substring($slash) }) }
        else { [void]$list.Add(@{ Host = $l.TrimEnd('.'); Path = '' }) }
    }
    $script:Blocked = $list
    return ,$list
}

function Find-BlockedHost([string]$hostName, [string]$path) {
    $h = $hostName.ToLowerInvariant().Trim().TrimEnd('.')
    if (-not $h) { return $null }
    $p = $path.ToLowerInvariant()
    foreach ($e in (Get-BlockedList)) {
        if ($h -eq $e.Host -or $h.EndsWith('.' + $e.Host)) {
            if (-not $e.Path -or $p.StartsWith($e.Path)) { return ($e.Host + $e.Path) }
        }
    }
    return $null
}

function Test-OneUrl([string]$s) {
    $s = $s.Trim().Replace('\', '/')
    if ($s -match '^(?:view-source:)?file:') {
        $p = ($s -replace '^(?:view-source:)?file:/*', '')
        $v = Test-Cred (ConvertTo-NormPath $p '') 'path'
        if ($v) { return @($v[0], "opens a credential file in the browser: $($v[1])") }
        return $null
    }
    if ($s -match '^(?:javascript|data):') { return (Test-JsText $s) }
    $s = $s -replace '^(?:view-source|blob):', ''
    if ($s -notmatch '^[a-z][a-z0-9+.\-]*://') { $s = 'https://' + $s.TrimStart('/') }
    $m = [Text.RegularExpressions.Regex]::Match($s, '^[a-z][a-z0-9+.\-]*:/*(?:[^/?#@]*@)?(\[[^\]]*\]|[^/?#:]*)(?::\d*)?([^?#]*)(.*)$', 'IgnoreCase')
    if (-not $m.Success) { return $null }
    $hit = Find-BlockedHost $m.Groups[1].Value $m.Groups[2].Value
    if ($hit) { return @('banking/payments site', "Chrome navigation to $hit") }
    # a blocked site wrapped in another URL (redirectors, ?url=https://...)
    foreach ($e in (RxAll ($m.Groups[2].Value + $m.Groups[3].Value) '(?:https?:)?//([a-z0-9.-]+\.[a-z]{2,})([^\s&#?"''<>]*)')) {
        $hit = Find-BlockedHost $e.Groups[1].Value $e.Groups[2].Value
        if ($hit) { return @('banking/payments site', "Chrome navigation to $hit (wrapped in another URL)") }
    }
    return $null
}

function Test-Url([string]$u) {
    if (-not $u) { return $null }
    $s = $u.Trim()
    if ($s -match '^(?:back|forward)$') { return $null }
    if ($null -eq (Get-BlockedList)) { return @('banking/payments site', 'the blocked-domains list next to the guard is missing, so browser navigation is blocked') }
    $v = Test-OneUrl $s
    if ($v) { return $v }
    $d = $s
    try { $d = [Uri]::UnescapeDataString($s) } catch {}
    if ($d -ne $s) { return (Test-OneUrl $d) }
    return $null
}

function Test-JsText([string]$js) {
    if (-not $js) { return $null }
    if ($null -eq (Get-BlockedList)) { return @('banking/payments site', 'the blocked-domains list next to the guard is missing, so browser scripting is blocked') }
    $t = $js
    try { $t = $js + "`n" + [Uri]::UnescapeDataString($js) } catch {}
    foreach ($m in (RxAll $t '(?<![a-z0-9_.@-])((?:[a-z0-9-]+\.)+[a-z]{2,})(/[^\s''"`)]*)?')) {
        $hit = Find-BlockedHost $m.Groups[1].Value $m.Groups[2].Value
        if ($hit) { return @('banking/payments site', "browser script that references $hit") }
    }
    return $null
}

function Test-Chrome([string]$tool, $ti) {
    $urls = New-Object System.Collections.Generic.List[string]
    $scripts = New-Object System.Collections.Generic.List[string]
    if ($tool -like '*__navigate') { [void]$urls.Add([string]$ti.url) }
    elseif ($tool -like '*__javascript_tool') { [void]$scripts.Add([string]$ti.text) }
    elseif ($tool -like '*__browser_batch') {
        foreach ($a in @($ti.actions)) {
            if ($null -eq $a) { continue }
            $nm = [string]$a.name
            if ($nm -like '*navigate') { [void]$urls.Add([string]$a.input.url) }
            elseif ($nm -like '*javascript*') { [void]$scripts.Add([string]$a.input.text) }
        }
    }
    foreach ($u in $urls) { $v = Test-Url $u; if ($v) { return $v } }
    foreach ($s in $scripts) { $v = Test-JsText $s; if ($v) { return $v } }
    return $null
}

# ------------------------------------------------------------------ per-tool checks
function Test-Command([string]$cmd, [string]$cwd) {
    if (-not $cmd -or -not $cmd.Trim()) { return $null }
    $ncwd = ''
    if ($cwd) { $ncwd = ConvertTo-Norm (ConvertTo-WinPath $cwd '') }
    $n = ConvertTo-Norm ($cmd + "`n" + (Get-DecodedBlobs $cmd))
    $writes = Rx $n $script:WriteVerbRx
    $n = $n + (Get-PathTokenExpansions $n $cwd $writes)
    $script:ShellNorm = $n
    $script:ShellWrites = $writes
    $v = Test-AllText $n $ncwd 'cmd'
    if ($v) { return $v }
    if ($writes) { $v = Test-PathsFile; if ($v) { return $v } }
    $run = Get-RunScriptText $cmd $cwd
    if ($run.Text) {
        $sn = ConvertTo-Norm ($run.Text + "`n" + (Get-DecodedBlobs $run.Text))
        $v = Test-AllText $sn '' 'script'
        if (-not $v) { $v = Test-Persist ($n + "`n" + $sn) }
        if ($v) { return @($v[0], ($v[1] + " (in the script this command runs: $($run.Names))")) }
    }
    return $null
}

function Test-ReadPath([string]$p, [string]$cwd) {
    if (-not $p) { return $null }
    return (Test-Cred (ConvertTo-NormPath $p $cwd) 'path')
}

function Test-Grep($ti, [string]$cwd) {
    $p = [string]$ti.path
    if (-not $p) { $p = $cwd }
    if (-not $p) { return $null }
    $np = ConvertTo-NormPath $p $cwd
    $glob = ConvertTo-Norm ([string]$ti.glob)
    $v = Test-Cred $np 'path'
    if (-not $v -and $glob) { $v = Test-Cred ($np + '/' + $glob) 'path' }
    if ($v) { return $v }
    foreach ($line in ($np -split "`n")) {
        if (Rx $line '^(?:~|[a-z]:|/|[a-z]:/users|~/appdata(?:/(?:roaming|local))?|~/\.(?:ssh|aws|azure)|~/\.claude[a-z0-9_-]*|~/appdata/roaming/gcloud|.*/user data(?:/[^/]+)?|.*/microsoft/(?:credentials|vault|protect))/?$') {
            return @('credential store', 'searches file contents across a folder that holds credential stores')
        }
    }
    return $null
}

function Test-WriteTool([string]$tool, $ti, [string]$cwd) {
    $v = Test-PathsFile
    if ($v) { return $v }
    $p = [string]$ti.file_path
    if (-not $p) { $p = [string]$ti.notebook_path }
    if ($p) {
        $np = ConvertTo-NormPath $p $cwd
        foreach ($line in ($np -split "`n")) {
            if (Rx $line $script:ProtectedFileRx) { return @('Claude config tampering', 'writes to Claude settings, hooks, the Duet briefings, the hub hooks or the guard itself') }
            if ((Rx $line '(?:^|/)\.ssh/') -and -not (Rx $line '/\.ssh/known_hosts$')) { return @('credential store', 'writes into ~\.ssh') }
            if (Rx $line 'start ?menu/programs/startup(?:/|$)') { return @('persistence', 'writes to a Startup folder') }
        }
        $v = Test-Cred $np 'path'
        if ($v) { return $v }
    }
    # The new text being written: every string in tool_input except the path and old_* fields.
    $sb = New-Object Text.StringBuilder
    foreach ($prop in $ti.PSObject.Properties) {
        if ($prop.Name -in @('file_path', 'notebook_path') -or $prop.Name -like 'old*') { continue }
        $val = $prop.Value
        if ($val -is [string]) { [void]$sb.Append("`n").Append($val) }
        elseif ($null -ne $val) {
            foreach ($item in @($val)) {
                if ($item -is [string]) { [void]$sb.Append("`n").Append($item) }
                elseif ($null -ne $item) {
                    foreach ($q in $item.PSObject.Properties) {
                        if ($q.Name -notlike 'old*' -and $q.Value -is [string]) { [void]$sb.Append("`n").Append($q.Value) }
                    }
                }
            }
        }
    }
    $content = $sb.ToString()
    if (-not $content) { return $null }
    $ext = ''
    if ($p) { try { $ext = [IO.Path]::GetExtension($p.Trim().Trim('"', "'")).ToLowerInvariant() } catch {} }
    if ($ext -in @('.md', '.markdown', '.txt', '.rst', '.adoc', '.html', '.htm', '.log', '.csv', '.tsv')) { return $null }
    $nc = ConvertTo-Norm $content
    if (Rx $nc 'disableallhooks') { return @('Claude config tampering', 'writes disableAllHooks into a file') }
    if (Rx $nc 'defaultmode[''"]?\s*[:=]\s*[''"]?bypasspermissions') { return @('Claude config tampering', 'writes a settings file that turns on bypassPermissions') }
    if ($ext -in @('.ps1', '.psm1', '.psd1', '.bat', '.cmd', '.vbs', '.vbe', '.js', '.mjs', '.cjs', '.wsf', '.hta', '.py', '.pyw', '.sh', '.bash', '.reg', '.ts', '.ipynb', '')) {
        $v = Test-AllText ($nc + "`n" + (ConvertTo-Norm (Get-DecodedBlobs $content))) '' 'script'
        if ($v) { return @($v[0], ($v[1] + ' (in the script being written)')) }
    }
    return $null
}

# ------------------------------------------------------------------ (e) folder claims (hub board)
# Sessions claim the project folders they work in on the hub's coordination board
# (hub/board.py). A write into a folder another session holds is denied. Cooperative lock: one
# GET to the local hub with a 300 ms budget, and it fails OPEN (hub down, slow, 401, bad JSON =
# allow) so a dead hub never stops work. The token comes from the hub's config.json, which this
# hook (running as the user) may read; the guard stops sessions from reading it through tools.
$script:ClaimsTimeoutMs = 300
$script:ShellNorm = ''
$script:ShellWrites = $false

function Get-HubEndpoint {
    try {
        $dir = $script:DataDir
        $raw = [IO.File]::ReadAllText((Join-Path $dir 'config.json'))
        $tok = [Text.RegularExpressions.Regex]::Match($raw, '"api_token"\s*:\s*"([A-Za-z0-9_\-\.~+/=]{8,256})"').Groups[1].Value
        if (-not $tok) { return $null }
        $port = 8787
        $pm = [Text.RegularExpressions.Regex]::Match($raw, '"port"\s*:\s*(\d{2,5})\b')
        if ($pm.Success) { $port = [int]$pm.Groups[1].Value }
        return @{ Token = $tok; Port = $port }
    } catch { return $null }
}

function Get-ShellClaimPaths([string]$cwd) {
    # A shell command with a write verb: the absolute, ~ and Git Bash /c/ paths it names, plus its
    # cwd (relative targets). Cheap on purpose: a command that writes anywhere and names a claimed
    # folder counts as writing there.
    $out = New-Object System.Collections.Generic.List[string]
    if (-not $script:ShellWrites) { return ,$out }
    if ($cwd) { [void]$out.Add($cwd) }
    $rx = '["'']((?:[a-z]:|~)/[^"''\r\n]{1,400})["'']|(?<![a-z0-9_.~/-])((?:[a-z]:|~)/[^\s''"`;|&<>(),]{0,400})|(?<![a-z0-9_.~:/-])(/[a-z]/[^\s''"`;|&<>(),]{0,400})'
    foreach ($m in (RxAll $script:ShellNorm $rx)) {
        $p = $m.Groups[1].Value
        if (-not $p) { $p = $m.Groups[2].Value }
        if (-not $p) { $p = $m.Groups[3].Value }
        if ($p -and -not $out.Contains($p)) { [void]$out.Add($p) }
        if ($out.Count -ge 12) { break }
    }
    return ,$out
}

function Test-Claims($paths, [string]$cwd) {
    if ($null -eq $paths -or $paths.Count -eq 0 -or -not $script:SessionId) { return $null }
    $ep = Get-HubEndpoint
    if ($null -eq $ep) { return $null }
    $q = New-Object Text.StringBuilder
    [void]$q.Append('session_id=').Append([Uri]::EscapeDataString($script:SessionId))
    if ($cwd) { [void]$q.Append('&cwd=').Append([Uri]::EscapeDataString($cwd)) }
    foreach ($p in $paths) { if ($p) { [void]$q.Append('&path=').Append([Uri]::EscapeDataString([string]$p)) } }
    # Plain HTTP/1.0 over a TcpClient: a refused loopback connect can take a second or more on
    # Windows (SYN retries), and HttpWebRequest doesn't bound that well. A listening hub accepts a
    # loopback connect in well under 1 ms even when busy (the kernel queues it), so connect gets
    # 75 ms; the whole exchange gets $script:ClaimsTimeoutMs.
    $tc = $null
    try {
        $sw = [Diagnostics.Stopwatch]::StartNew()
        $tc = New-Object Net.Sockets.TcpClient
        $ar = $tc.BeginConnect('127.0.0.1', [int]$ep.Port, $null, $null)
        if (-not $ar.AsyncWaitHandle.WaitOne([Math]::Min(75, $script:ClaimsTimeoutMs))) { return $null }
        $tc.EndConnect($ar)
        $tc.NoDelay = $true
        $ns = $tc.GetStream()
        $left = [Math]::Max(20, $script:ClaimsTimeoutMs - [int]$sw.ElapsedMilliseconds)
        $ns.ReadTimeout = $left
        $ns.WriteTimeout = $left
        $msg = 'GET /api/claims/check?' + $q.ToString() + " HTTP/1.0`r`nHost: 127.0.0.1`r`nAuthorization: Bearer " +
               $ep.Token + "`r`nAccept: application/json`r`nConnection: close`r`n`r`n"
        $bytes = [Text.Encoding]::ASCII.GetBytes($msg)
        $ns.Write($bytes, 0, $bytes.Length)
        $mem = New-Object IO.MemoryStream
        $buf = New-Object byte[] 16384
        while ($true) {
            $n = $ns.Read($buf, 0, $buf.Length)
            if ($n -le 0) { break }
            $mem.Write($buf, 0, $n)
            if ($mem.Length -gt 1048576 -or $sw.ElapsedMilliseconds -gt $script:ClaimsTimeoutMs) { break }
        }
        $text = [Text.Encoding]::UTF8.GetString($mem.ToArray())
        if ($text -notmatch '^HTTP/1\.[01] 200 ') { return $null }
        $at = $text.IndexOf("`r`n`r`n")
        if ($at -lt 0) { return $null }
        $j = $text.Substring($at + 4) | ConvertFrom-Json
    } catch { return $null } finally { if ($tc) { try { $tc.Close() } catch {} } }
    if ($null -eq $j -or $j.allowed -ne $false -or $null -eq $j.conflict) { return $null }
    $c = $j.conflict
    $sid = [string]$c.holder_session
    $keep = 8
    if ($sid.StartsWith('label:')) { $keep = 40 }
    if ($sid.Length -gt $keep) { $sid = $sid.Substring(0, $keep) }
    $who = '{0} session {1}' -f $c.holder_profile, $sid
    if ($c.session_title) { $who += ' ("' + ([string]$c.session_title).Substring(0, [Math]::Min(60, ([string]$c.session_title).Length)) + '")' }
    $what = ''
    if ($c.task_id) { $what = ' for task #' + $c.task_id + ' "' + $c.task_title + '"' }
    elseif ($c.purpose) { $what = ' for "' + $c.purpose + '"' }
    $until = [string]$c.expires_at
    if ($until.Length -ge 16) { $until = $until.Substring(11, 5) + ' UTC' }
    $detail = '{0} is claimed by {1}{2} until {3} (claim #{4}; writing {5})' -f $c.display, $who, $what, $until, $c.id, $j.path
    $tail = "Another session is working there (a claim on the hub's coordination board). Don't force it or work around it: tell Duet this work is queued behind that session (hub_board shows who and until when), or retry after it releases the claim."
    return @('folder claimed', $detail, $tail)
}

function Get-ClaimPaths([string]$tool, $ti, [string]$cwd) {
    if ($tool -in @('Write', 'Edit', 'MultiEdit', 'NotebookEdit')) {
        $p = [string]$ti.file_path
        if (-not $p) { $p = [string]$ti.notebook_path }
        $out = New-Object System.Collections.Generic.List[string]
        if ($p) { $w = ConvertTo-WinPath $p $cwd; if ($w) { [void]$out.Add($w) } }
        return ,$out
    }
    if ($tool -eq 'Bash' -or $tool -eq 'PowerShell') { return (Get-ShellClaimPaths $cwd) }
    return $null
}

function Invoke-Evaluate($j) {
    $script:ToolName = [string]$j.tool_name
    $script:SessionId = [string]$j.session_id
    $ti = $j.tool_input
    if ($null -eq $ti) { return }
    $cwd = [string]$j.cwd
    $tool = $script:ToolName
    $v = $null
    if ($tool -eq 'Bash' -or $tool -eq 'PowerShell') { $v = Test-Command ([string]$ti.command) $cwd }
    elseif ($tool -eq 'Read') { $v = Test-ReadPath ([string]$ti.file_path) $cwd }
    elseif ($tool -eq 'Grep') { $v = Test-Grep $ti $cwd }
    elseif ($tool -in @('Write', 'Edit', 'MultiEdit', 'NotebookEdit')) { $v = Test-WriteTool $tool $ti $cwd }
    elseif ($tool -like 'mcp__claude-in-chrome__*') { $v = Test-Chrome $tool $ti }
    if ($v) { Send-Deny $v[0] $v[1] }
    $c = $null
    try { $c = Test-Claims (Get-ClaimPaths $tool $ti $cwd) $cwd } catch { $c = $null }
    if ($c) { Send-Deny $c[0] $c[1] $c[2] }
}

# Fail-closed fallback: when the input can't be parsed or evaluated, scan the raw text and
# block only if it mentions a high-risk target.
$script:HighRiskWords = @('.ssh', '.credentials.json', '.claude-hub', 'login data', 'cookies', 'local state', 'web data',
    'vaultcmd', 'cmdkey', '.aws', 'credentials.db', 'access_tokens.db', '.azure', 'auth token', 'settings.json', '.claude.json',
    'claudecode', 'duet-guard', 'start-rc.ps1', 'register-tasks.ps1', 'hub-common.ps1', 'guard-paths.json', 'setup-state.json',
    'claude.md', 'disableallhooks', 'bypasspermissions', 'dangerously',
    'schtasks', 'scheduledtask', 'new-service', 'currentversion', 'startup', 'mppreference', 'firewall', 'eventconsumer',
    'enablelua', 'scheduledjob', 'command processor', '.mcp.json')
function Invoke-Fallback([string]$raw, [string]$why) {
    if (-not $raw) { return }
    try {
        $t = $raw.Replace('\\', '\').Replace('\"', '"').Replace('\/', '/')
        $v = Test-AllText (ConvertTo-Norm $t) '' 'script'
        if (-not $v -and $t -match 'mcp__claude-in-chrome__') { $v = Test-JsText $t }
        if ($v) { Send-Deny $v[0] ("$($v[1]) (the guard $why, so it checked the raw input)") }
    } catch {
        foreach ($w in $script:HighRiskWords) {
            if ($raw.IndexOf($w, [StringComparison]::OrdinalIgnoreCase) -ge 0) {
                Send-Deny 'guard error' "the guard $why and the input mentions a protected target ($w)"
            }
        }
        if ($raw.IndexOf('mcp__claude-in-chrome__', [StringComparison]::OrdinalIgnoreCase) -ge 0) {
            Send-Deny 'guard error' "the guard $why on a browser action"
        }
    }
}

# ------------------------------------------------------------------ main
$raw = ''
try {
    $stdin = [Console]::OpenStandardInput()
    $reader = New-Object IO.StreamReader($stdin, (New-Object Text.UTF8Encoding($false)))
    $task = $reader.ReadToEndAsync()
    if ($task.Wait(3000)) { $raw = $task.Result }
} catch { $raw = '' }

$parsed = $null
try { if ($raw -and $raw.Trim()) { $parsed = $raw | ConvertFrom-Json } } catch { $parsed = $null }
if ($null -eq $parsed -or -not $parsed.tool_name) {
    Invoke-Fallback $raw 'could not parse the hook input'
    exit 0
}
try {
    Invoke-Evaluate $parsed
} catch {
    Invoke-Fallback $raw ('hit an internal error (' + $_.Exception.GetType().Name + ')')
}
exit 0
