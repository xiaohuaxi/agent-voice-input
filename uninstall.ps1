# Zero-UAC uninstaller for agent-voice-input on native Windows (PowerShell 5.1+).
# Gracefully stops the daemon, removes HKCU\...\Run autostart, and uninstalls the package.
# Preserves user data by default; pass -Purge to delete canonical default AVI directories only.
[CmdletBinding()]
param(
    [switch]$Purge,
    [switch]$DryRun,
    [switch]$Json,
    [switch]$Help
)

$ErrorActionPreference = "Stop"

$PkgName = "agent-voice-input"
$RunKeyPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
$RunValueName = "AgentVoiceInput"

function Write-Info([string]$Message) {
    if (-not $Json) { Write-Host $Message }
}

function Get-UsageText {
    return @"
Usage: uninstall.ps1 [-Purge] [-DryRun] [-Json] [-Help]

Options:
  -Purge   Also remove default AVI data directories (%LOCALAPPDATA%\agent-voice-input,
           %LOCALAPPDATA%\agent-voice-input\runtime, or %USERPROFILE%\.agent-voice-input)
           after removing external Claude/AGY/PowerShell hooks. Refuses custom
           AGENT_VOICE_INPUT_HOME / AGENT_VOICE_INPUT_RUNTIME_DIR paths, and blocks
           package uninstall and data purge if hook uninstall fails or a managed
           hooks\session-hook.ps1 remains on disk (e.g. still referenced by legacy AGY
           configs or missing CLI).
  -DryRun  Preview actions without stopping processes or deleting files/registry entries.
  -Json    Emit a single structured JSON result to stdout.
  -Help    Show this help message and exit.
"@
}

function Emit-Result([System.Collections.IDictionary]$Payload, [int]$ExitCode) {
    if ($Json) { Write-Output ($Payload | ConvertTo-Json -Depth 6) }
    exit $ExitCode
}

function Fail-Result([System.Collections.IDictionary]$Payload, [string]$ErrorMessage) {
    $Payload.ok = $false
    $Payload.error = $ErrorMessage
    if (-not $Json) { [Console]::Error.WriteLine("error: " + $ErrorMessage) }
    Emit-Result -Payload $Payload -ExitCode 1
}

if ($Help) {
    $usageText = Get-UsageText
    if ($Json) {
        Emit-Result -Payload ([ordered]@{ ok = $true; help = $true; usage = $usageText }) -ExitCode 0
    }
    Write-Host $usageText
    exit 0
}

function Protect-RedactedText([string]$Text) {
    if ([string]::IsNullOrEmpty($Text)) { return "" }
    $clean = [regex]::Replace($Text, '([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s@?#]+)@', '$1[REDACTED]@')
    $clean = [regex]::Replace(
        $clean,
        '([?&#][A-Za-z0-9_.-]*(?:token|sig|signature|key|secret|password|passwd|auth|credential)[A-Za-z0-9_.-]*=)([^&#\s''"]+)',
        '$1[REDACTED]',
        [System.Text.RegularExpressions.RegexOptions]::IgnoreCase
    )
    $clean = [regex]::Replace($clean, '\b(Bearer\s+)[^\s''"]+', '$1[REDACTED]', [System.Text.RegularExpressions.RegexOptions]::IgnoreCase)
    return [regex]::Replace($clean, '\b(?:sk-[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]{12,}|AIza[0-9A-Za-z_-]{16,})\b', '[REDACTED]')
}

function Invoke-NativeCapture {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string[]]$Arguments = @(),
        [int]$TimeoutSec = 30
    )
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $proc = $null
    try {
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $FilePath
        $escapedArgs = @()
        foreach ($arg in $Arguments) {
            if ($null -eq $arg -or $arg.Length -eq 0) {
                $escapedArgs += '""'
            } elseif ($arg -match '[\s"]') {
                $esc = ($arg -replace '(\\*)"', '$1$1\"') -replace '(\\+)$', '$1$1'
                $escapedArgs += ('"' + $esc + '"')
            } else {
                $escapedArgs += $arg
            }
        }
        $psi.Arguments = ($escapedArgs -join " ")
        $psi.UseShellExecute = $false
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $psi.RedirectStandardInput = $true
        $psi.CreateNoWindow = $true
        $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
        $psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8
        $psi.EnvironmentVariables["PYTHONUTF8"] = "1"
        $psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8"

        $proc = New-Object System.Diagnostics.Process
        $proc.StartInfo = $psi
        [void]$proc.Start()
        $proc.StandardInput.Close()
        $outTask = $proc.StandardOutput.ReadToEndAsync()
        $errTask = $proc.StandardError.ReadToEndAsync()
        if (-not $proc.WaitForExit([Math]::Max(1000, $TimeoutSec * 1000))) {
            try { $proc.Kill() } catch { }
            try { [void]$proc.WaitForExit(2000) } catch { }
            return [ordered]@{ exit_code = 124; timed_out = $true; stdout = ""; stderr = ("command timed out after " + $TimeoutSec + "s") }
        }
        $proc.WaitForExit()
        $stdoutText = if ($outTask.Wait(5000)) { $outTask.Result } else { "" }
        $stderrText = if ($errTask.Wait(5000)) { $errTask.Result } else { "" }
        return [ordered]@{ exit_code = $proc.ExitCode; timed_out = $false; stdout = $stdoutText; stderr = $stderrText }
    } finally {
        if ($null -ne $proc) { try { $proc.Dispose() } catch { } }
        $ErrorActionPreference = $prevPref
    }
}

function Find-UvExe {
    $cmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -and (Test-Path -LiteralPath $cmd.Source)) { return $cmd.Source }
    $cands = @()
    if (-not [string]::IsNullOrWhiteSpace($env:UV_INSTALL_DIR)) { $cands += (Join-Path $env:UV_INSTALL_DIR "uv.exe") }
    if (-not [string]::IsNullOrWhiteSpace($env:USERPROFILE)) {
        $cands += (Join-Path $env:USERPROFILE ".local\bin\uv.exe")
        $cands += (Join-Path $env:USERPROFILE ".cargo\bin\uv.exe")
    }
    if (-not [string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
        $cands += (Join-Path $env:LOCALAPPDATA "uv\uv.exe")
        $cands += (Join-Path $env:LOCALAPPDATA "Programs\uv\uv.exe")
    }
    foreach ($c in $cands) {
        if (-not [string]::IsNullOrWhiteSpace($c) -and (Test-Path -LiteralPath $c)) { return $c }
    }
    return ""
}

function Find-AviExe([string]$UvBin) {
    # Only trust PATH (Get-Command) and uv tool dir --bin; never enumerate random Python user sites.
    $cmd = Get-Command $PkgName -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -and (Test-Path -LiteralPath $cmd.Source)) {
        return [ordered]@{ path = $cmd.Source; source = "path" }
    }
    if (-not [string]::IsNullOrWhiteSpace($UvBin)) {
        try {
            $dirRes = Invoke-NativeCapture -FilePath $UvBin -Arguments @("tool", "dir", "--bin") -TimeoutSec 15
            if (-not $dirRes.timed_out -and $dirRes.exit_code -eq 0 -and -not [string]::IsNullOrWhiteSpace($dirRes.stdout)) {
                $uvBinDir = ($dirRes.stdout -split "`r?`n" | Where-Object { $_.Trim() -ne "" } | Select-Object -Last 1).Trim()
                if (-not [string]::IsNullOrWhiteSpace($uvBinDir)) {
                    $uvAvi = Join-Path $uvBinDir ($PkgName + ".exe")
                    if (Test-Path -LiteralPath $uvAvi) {
                        return [ordered]@{ path = $uvAvi; source = "uv_bin" }
                    }
                }
            }
        } catch { }
    }
    return [ordered]@{ path = ""; source = "" }
}

function Find-Python310Candidates {
    # Never swallows startup exceptions, timeouts, or non-zero exits; surfaces probe_failed instead.
    $probes = @()
    $pyCmd = Get-Command python -ErrorAction SilentlyContinue
    if ($pyCmd -and $pyCmd.Source) { $probes += ,@($pyCmd.Source, @(), "python") }
    $pyLauncher = Get-Command py -ErrorAction SilentlyContinue
    if ($pyLauncher -and $pyLauncher.Source) { $probes += ,@($pyLauncher.Source, @("-3"), "py -3") }

    $found = New-Object System.Collections.Generic.List[string]
    $seen = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
    $errors = New-Object System.Collections.Generic.List[string]
    foreach ($entry in $probes) {
        $checkArgs = @() + $entry[1] + @("-c", "import sys; print('OK:' + sys.executable) if sys.version_info >= (3, 10) else print('OLD')")
        try {
            $res = Invoke-NativeCapture -FilePath $entry[0] -Arguments $checkArgs -TimeoutSec 15
        } catch {
            $errors.Add("python interpreter probe failed for " + $entry[2] + ": " + (Protect-RedactedText $_.Exception.Message))
            continue
        }
        if ($res.timed_out -or $res.exit_code -ne 0) {
            $detail = Protect-RedactedText (($res.stderr + " " + $res.stdout).Trim())
            $errors.Add("python interpreter probe failed for " + $entry[2] + " (rc=" + $res.exit_code + "): " + $detail)
            continue
        }
        $line = ($res.stdout -split "`r?`n" | Where-Object { $_.Trim() -ne "" } | Select-Object -Last 1)
        if ($null -eq $line) {
            $errors.Add("python interpreter probe returned empty output for " + $entry[2])
            continue
        }
        $trimmed = $line.Trim()
        if ($trimmed -eq "OLD") { continue }
        if ($trimmed.StartsWith("OK:")) {
            $clean = $trimmed.Substring(3).Trim()
            if (-not [string]::IsNullOrWhiteSpace($clean) -and (Test-Path -LiteralPath $clean)) {
                if ($seen.Add($clean)) { $found.Add($clean) }
                continue
            }
        }
        $errors.Add("python interpreter probe returned unparseable path for " + $entry[2])
    }
    return [ordered]@{ candidates = $found; probe_failed = ($errors.Count -gt 0); probe_errors = $errors }
}

function Test-UvToolInstall([string]$UvExe) {
    $uvList = Invoke-NativeCapture -FilePath $UvExe -Arguments @("tool", "list") -TimeoutSec 15
    if ($uvList.timed_out -or $uvList.exit_code -ne 0) {
        $detail = Protect-RedactedText (($uvList.stderr + " " + $uvList.stdout).Trim())
        return [ordered]@{ status = "probe_failed"; detail = ("uv tool list failed (rc=" + $uvList.exit_code + "): " + $detail) }
    }
    if ($uvList.stdout -match "(?m)^agent-voice-input\b") {
        return [ordered]@{ status = "installed"; detail = "found in uv tool list" }
    }
    return [ordered]@{ status = "not_installed"; detail = "not in uv tool list" }
}

function New-PipProbeResult([string]$Status, [bool]$Owned, [string]$Reason, [string]$ScriptsDir, [string]$PyExe) {
    return [ordered]@{ status = $Status; owned_user_site = $Owned; reason = $Reason; scripts_dir = $ScriptsDir; py_exe = $PyExe }
}

function Test-UserSitePipInstall([string]$PyExe) {
    $probeCode = @'
import json, os, site, subprocess, sys, sysconfig
in_venv = os.path.normcase(os.path.abspath(sys.prefix)) != os.path.normcase(os.path.abspath(sys.base_prefix))
us = site.getusersitepackages()
user_sites = [os.path.normcase(os.path.abspath(p)) for p in (us if isinstance(us, list) else ([us] if us else [])) if p]
scripts_dir = sysconfig.get_path('scripts', 'nt_user') or ''
try:
    p = subprocess.run([sys.executable, '-m', 'pip', 'show', 'agent-voice-input'], capture_output=True, text=True, timeout=15)
except Exception as exc:
    print(json.dumps({'status': 'probe_failed', 'owned_user_site': False, 'reason': 'pip_error:' + type(exc).__name__, 'scripts_dir': scripts_dir}))
    raise SystemExit(0)
if p.returncode != 0:
    comb = ((p.stderr or '') + '\n' + (p.stdout or '')).lower()
    st = 'not_installed' if 'package(s) not found' in comb else 'probe_failed'
    rsn = 'not_installed' if st == 'not_installed' else ('pip_show_failed_rc_' + str(p.returncode))
    print(json.dumps({'status': st, 'owned_user_site': False, 'reason': rsn, 'scripts_dir': scripts_dir}))
    raise SystemExit(0)
loc = next((ln.split(':', 1)[1].strip() for ln in (p.stdout or '').splitlines() if ln.lower().startswith('location:')), '')
if not loc:
    print(json.dumps({'status': 'probe_failed', 'owned_user_site': False, 'reason': 'missing_location', 'scripts_dir': scripts_dir}))
    raise SystemExit(0)
norm_loc = os.path.normcase(os.path.abspath(loc))
in_user = (not in_venv) and any(norm_loc == u or norm_loc.startswith(u + os.sep) for u in user_sites)
reason = 'user_site' if in_user else ('active_venv' if in_venv else 'non_user_site')
print(json.dumps({'status': 'installed', 'owned_user_site': in_user, 'reason': reason, 'scripts_dir': scripts_dir}))
'@
    try {
        $res = Invoke-NativeCapture -FilePath $PyExe -Arguments @("-c", $probeCode) -TimeoutSec 20
    } catch {
        return New-PipProbeResult "probe_failed" $false ("probe_exception: " + (Protect-RedactedText $_.Exception.Message)) "" $PyExe
    }
    if ($res.timed_out -or $res.exit_code -ne 0 -or [string]::IsNullOrWhiteSpace($res.stdout)) {
        $detail = Protect-RedactedText (($res.stderr + " " + $res.stdout).Trim())
        return New-PipProbeResult "probe_failed" $false ("probe_failed (rc=" + $res.exit_code + "): " + $detail) "" $PyExe
    }
    try {
        $obj = ($res.stdout | ConvertFrom-Json)
        $st = [string]$obj.status
        if ($st -ne "installed" -and $st -ne "not_installed" -and $st -ne "probe_failed") {
            return New-PipProbeResult "probe_failed" $false "invalid_probe_status" "" $PyExe
        }
        return New-PipProbeResult $st ([bool]$obj.owned_user_site) ([string]$obj.reason) ([string]$obj.scripts_dir) $PyExe
    } catch {
        return New-PipProbeResult "probe_failed" $false "parse_failed" "" $PyExe
    }
}

function Get-UserDataEntries {
    $entries = New-Object System.Collections.Generic.List[object]
    if (-not [string]::IsNullOrWhiteSpace($env:AGENT_VOICE_INPUT_HOME)) {
        $entries.Add([ordered]@{ path = $env:AGENT_VOICE_INPUT_HOME.Trim(); source = "AGENT_VOICE_INPUT_HOME" })
    } elseif (-not [string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
        $entries.Add([ordered]@{ path = (Join-Path $env:LOCALAPPDATA "agent-voice-input"); source = "default_localappdata" })
    } elseif (-not [string]::IsNullOrWhiteSpace($env:USERPROFILE)) {
        $entries.Add([ordered]@{ path = (Join-Path $env:USERPROFILE ".agent-voice-input"); source = "default_userprofile" })
    }
    if (-not [string]::IsNullOrWhiteSpace($env:AGENT_VOICE_INPUT_RUNTIME_DIR)) {
        $rt = $env:AGENT_VOICE_INPUT_RUNTIME_DIR.Trim()
        if (-not ($entries | Where-Object { $_.path -ieq $rt })) {
            $entries.Add([ordered]@{ path = $rt; source = "AGENT_VOICE_INPUT_RUNTIME_DIR" })
        }
    }
    return ,$entries
}

function Get-DefaultAviDirectorySet {
    $set = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
    $rawDefaults = @()
    if (-not [string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
        $rawDefaults += (Join-Path $env:LOCALAPPDATA "agent-voice-input")
        $rawDefaults += (Join-Path $env:LOCALAPPDATA "agent-voice-input\runtime")
    }
    if (-not [string]::IsNullOrWhiteSpace($env:USERPROFILE)) {
        $rawDefaults += (Join-Path $env:USERPROFILE ".agent-voice-input")
    }
    foreach ($p in $rawDefaults) {
        try {
            $norm = [System.IO.Path]::GetFullPath($p).TrimEnd("\")
            if ($norm.Length -gt 3 -and ($norm -match '^[A-Za-z]:\\')) { [void]$set.Add($norm) }
        } catch { }
    }
    return ,$set
}

function Test-RegularLeafFile([string]$FilePath) {
    if (-not (Test-Path -LiteralPath $FilePath -PathType Leaf)) { return $false }
    try {
        $it = Get-Item -LiteralPath $FilePath -Force -ErrorAction Stop
        return (($it.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -eq 0) -and (-not $it.PSIsContainer)
    } catch { return $false }
}

function Find-ManagedHookScripts([System.Collections.IList]$PurgeSnapshot) {
    $found = New-Object System.Collections.Generic.List[string]
    foreach ($snap in $PurgeSnapshot) {
        if (-not $snap.should_delete -or [string]::IsNullOrWhiteSpace($snap.resolved_path)) { continue }
        $hookPath = Join-Path $snap.resolved_path "hooks\session-hook.ps1"
        if (Test-RegularLeafFile $hookPath) {
            try {
                $firstLine = (Get-Content -LiteralPath $hookPath -TotalCount 1 -ErrorAction Stop)
                $trimmed = if ($null -eq $firstLine) { "" } else { ([string]$firstLine).Trim() }
                if ($trimmed -eq "# agent-voice-input managed session-hook" -or $trimmed.StartsWith("# agent-voice-input managed Windows CLI hook runner")) {
                    $found.Add($hookPath)
                }
            } catch {
                # Fail-closed: cannot inspect hook script; assume external configs may still reference it.
                $found.Add($hookPath)
            }
        }
    }
    return ,$found
}

function Find-DaemonRunningTraces([System.Collections.IList]$Entries) {
    $traces = New-Object System.Collections.Generic.List[string]
    $candDirs = New-Object System.Collections.Generic.List[string]
    $seenDirs = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
    $rawDirs = @()
    foreach ($entry in $Entries) {
        if (-not [string]::IsNullOrWhiteSpace($entry.path)) {
            $rawDirs += $entry.path
            $rawDirs += (Join-Path $entry.path "runtime")
        }
    }
    if (-not [string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
        $rawDirs += (Join-Path $env:LOCALAPPDATA "agent-voice-input\runtime")
    }
    foreach ($d in $rawDirs) {
        try {
            $norm = [System.IO.Path]::GetFullPath($d).TrimEnd("\")
            if (-not [string]::IsNullOrWhiteSpace($norm) -and $seenDirs.Add($norm)) { $candDirs.Add($norm) }
        } catch { }
    }
    foreach ($dir in $candDirs) {
        if (-not (Test-Path -LiteralPath $dir -PathType Container)) { continue }
        try {
            $dirItem = Get-Item -LiteralPath $dir -Force -ErrorAction Stop
            if (($dirItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) { continue }
        } catch { continue }

        $pidPath = Join-Path $dir "daemon.pid"
        if (Test-RegularLeafFile $pidPath) {
            $note = "daemon.pid at " + $pidPath
            try {
                $pidInt = 0
                $rawPid = (Get-Content -LiteralPath $pidPath -TotalCount 1 -ErrorAction Stop).Trim()
                if ([int]::TryParse($rawPid, [ref]$pidInt) -and $pidInt -gt 0 -and ($null -ne (Get-Process -Id $pidInt -ErrorAction SilentlyContinue))) {
                    $note = "live daemon.pid (pid=" + $pidInt + ") at " + $pidPath
                }
            } catch { }
            $traces.Add($note)
        }
        $ctrlPath = Join-Path $dir "control.json"
        if (Test-RegularLeafFile $ctrlPath) {
            $note = "control.json at " + $ctrlPath
            try {
                $ctrlObj = (Get-Content -LiteralPath $ctrlPath -Raw -ErrorAction Stop | ConvertFrom-Json)
                if ($null -ne $ctrlObj -and $null -ne $ctrlObj.pid) {
                    $cpid = [int]$ctrlObj.pid
                    if ($cpid -gt 0 -and ($null -ne (Get-Process -Id $cpid -ErrorAction SilentlyContinue))) {
                        $note = "live control.json (pid=" + $cpid + ") at " + $ctrlPath
                    }
                }
            } catch { }
            $traces.Add($note)
        }
    }
    return ,$traces
}

function New-PurgeDecision([bool]$Safe, [string]$ResolvedPath, [bool]$ShouldDelete, [string]$Reason) {
    return [ordered]@{ safe = $Safe; resolved_path = $ResolvedPath; should_delete = $ShouldDelete; reason = $Reason }
}

function Test-DirectoryTreeHasNoReparsePoints([string]$RootPath) {
    # Non-recursive stack walk inspecting every descendant directory/file for ReparsePoint.
    # Never traverses inside a reparse point; any enumeration/permission error fails closed.
    $stack = New-Object 'System.Collections.Generic.Stack[string]'
    $stack.Push($RootPath)
    while ($stack.Count -gt 0) {
        $cur = $stack.Pop()
        try {
            $curInfo = New-Object System.IO.DirectoryInfo($cur)
            if (($curInfo.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
                return [ordered]@{ safe = $false; reason = ("contains reparse point (symlink/junction): " + $cur) }
            }
            foreach ($subDir in $curInfo.EnumerateDirectories()) {
                if (($subDir.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
                    return [ordered]@{ safe = $false; reason = ("contains child reparse point (symlink/junction): " + $subDir.FullName) }
                }
                $stack.Push($subDir.FullName)
            }
            foreach ($fileItem in $curInfo.EnumerateFiles()) {
                if (($fileItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
                    return [ordered]@{ safe = $false; reason = ("contains file reparse point (symlink): " + $fileItem.FullName) }
                }
            }
        } catch {
            return [ordered]@{ safe = $false; reason = ("cannot inspect subdirectory '" + $cur + "': " + (Protect-RedactedText $_.Exception.Message)) }
        }
    }
    return [ordered]@{ safe = $true; reason = "ok" }
}

function Resolve-SafePurgeTarget([string]$PathStr) {
    # -Purge ONLY permits recursive deletion of canonical default AVI directories
    # (%LOCALAPPDATA%\agent-voice-input, %LOCALAPPDATA%\agent-voice-input\runtime,
    #  or %USERPROFILE%\.agent-voice-input) with zero reparse points.
    if ([string]::IsNullOrWhiteSpace($PathStr)) {
        return New-PurgeDecision $false "" $false "empty path"
    }
    $trimmed = $PathStr.Trim()
    if ($trimmed.StartsWith("\\") -or ($trimmed -notmatch '^[A-Za-z]:[\\/]')) {
        return New-PurgeDecision $false "" $false "non-local or relative path is refused for -Purge; remove manually if desired"
    }
    try {
        $full = [System.IO.Path]::GetFullPath($trimmed).TrimEnd("\")
    } catch {
        return New-PurgeDecision $false "" $false "cannot normalize path"
    }
    if ($full.StartsWith("\\") -or $full.Length -le 3 -or ($full -match '^[A-Za-z]:\\?$')) {
        return New-PurgeDecision $false $full $false "drive root or non-local path is refused for -Purge"
    }
    $defaultDirs = Get-DefaultAviDirectorySet
    if (-not $defaultDirs.Contains($full)) {
        return New-PurgeDecision $false $full $false "custom directory is not a default AVI path; -Purge only deletes default AVI directories (remove this directory manually)"
    }
    try {
        $anc = [System.IO.Directory]::GetParent($full)
        while ($null -ne $anc -and $anc.FullName.Length -gt 3) {
            if (Test-Path -LiteralPath $anc.FullName) {
                $ancItem = Get-Item -LiteralPath $anc.FullName -Force -ErrorAction Stop
                if (($ancItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
                    return New-PurgeDecision $false $full $false "ancestor directory is a reparse point (symlink/junction)"
                }
            }
            $anc = $anc.Parent
        }
    } catch {
        return New-PurgeDecision $false $full $false "cannot inspect ancestor directories"
    }
    if (-not (Test-Path -LiteralPath $full)) {
        return New-PurgeDecision $true $full $false "absent"
    }
    try {
        $item = Get-Item -LiteralPath $full -Force -ErrorAction Stop
    } catch {
        return New-PurgeDecision $false $full $false "cannot inspect target directory"
    }
    if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
        return New-PurgeDecision $false $full $false "reparse point (symlink/junction) is refused for -Purge"
    }
    if (-not $item.PSIsContainer) {
        return New-PurgeDecision $false $full $false "target path is not a directory"
    }
    $treeCheck = Test-DirectoryTreeHasNoReparsePoints $full
    if (-not $treeCheck.safe) {
        return New-PurgeDecision $false $full $false $treeCheck.reason
    }
    return New-PurgeDecision $true $full $true "default_avi_dir"
}

$result = [ordered]@{
    ok = $false
    dry_run = [bool]$DryRun
    purge = [bool]$Purge
    bin_path = ""
    daemon_stopped = $false
    service_removed = $false
    uninstalled_via = New-Object System.Collections.Generic.List[string]
    purged_paths = New-Object System.Collections.Generic.List[string]
    refused_purge_paths = New-Object System.Collections.Generic.List[string]
    preserved_paths = New-Object System.Collections.Generic.List[string]
    warnings = New-Object System.Collections.Generic.List[string]
    error = ""
}

try {
    $dataEntries = Get-UserDataEntries

    # Pure read-only -Purge preflight BEFORE any side effects (stop, autostart removal, package uninstall).
    $purgeSnapshot = New-Object System.Collections.Generic.List[object]
    if ($Purge) {
        $preflightErrors = New-Object System.Collections.Generic.List[string]
        foreach ($entry in $dataEntries) {
            $check = Resolve-SafePurgeTarget $entry.path
            $purgeSnapshot.Add([ordered]@{
                path = $entry.path
                safe = [bool]$check.safe
                resolved_path = [string]$check.resolved_path
                should_delete = [bool]$check.should_delete
                reason = [string]$check.reason
            })
            if (-not $check.safe) {
                $msg = "Refused to purge " + $entry.path + " (" + $check.reason + ")"
                $result.refused_purge_paths.Add($entry.path)
                $result.warnings.Add($msg)
                $preflightErrors.Add($msg)
            }
        }
        if ($preflightErrors.Count -gt 0) {
            if ($DryRun) { $result["planned_steps"] = New-Object System.Collections.Generic.List[string] }
            Fail-Result -Payload $result -ErrorMessage ($preflightErrors -join "; ")
        }
    }

    $uvBin = Find-UvExe
    $aviInfo = Find-AviExe -UvBin $uvBin
    $aviBin = [string]$aviInfo.path
    $aviSource = [string]$aviInfo.source
    $result.bin_path = $aviBin

    if ($DryRun) {
        $plan = New-Object System.Collections.Generic.List[string]
        $dryErrors = New-Object System.Collections.Generic.List[string]
        if (-not [string]::IsNullOrWhiteSpace($aviBin)) {
            $plan.Add($aviBin + " stop")
        } else {
            $dryTraces = Find-DaemonRunningTraces $dataEntries
            if ($dryTraces.Count -gt 0) {
                $msg = "Cannot safely confirm daemon stopped without agent-voice-input CLI (found runtime traces: " + ($dryTraces -join ", ") + ")"
                $result.warnings.Add($msg)
                $dryErrors.Add($msg)
            }
        }
        $plan.Add("Remove HKCU\Software\Microsoft\Windows\CurrentVersion\Run\" + $RunValueName)
        if ($Purge) {
            if (-not [string]::IsNullOrWhiteSpace($aviBin)) {
                foreach ($hookCli in @("claude", "agy", "powershell")) {
                    $plan.Add($aviBin + " integrate --uninstall --cli " + $hookCli + " --json (required before package uninstall and -Purge)")
                }
                $plan.Add("Verify no managed hooks\session-hook.ps1 remains on disk before package uninstall and -Purge")
            } else {
                $dryManagedHooks = Find-ManagedHookScripts $purgeSnapshot
                if ($dryManagedHooks.Count -gt 0) {
                    $msg = "Cannot safely -Purge without agent-voice-input CLI while managed hook script exists (" + ($dryManagedHooks -join ", ") + "); manually remove external Claude/AGY/PowerShell hooks before deleting data directories"
                    $result.warnings.Add($msg)
                    $dryErrors.Add($msg)
                }
            }
        }
        if (-not [string]::IsNullOrWhiteSpace($uvBin)) {
            $plan.Add($uvBin + " tool uninstall " + $PkgName + " (if installed via uv)")
        }
        $plan.Add("Check user-site pip install if uv is absent or reports not_installed")
        if ($Purge) {
            foreach ($snap in $purgeSnapshot) {
                if ($snap.should_delete) { $plan.Add("Purge default AVI data directory: " + $snap.resolved_path) }
                else { $plan.Add("Skip absent default directory: " + $snap.resolved_path) }
            }
        } else {
            foreach ($entry in $dataEntries) { $result.preserved_paths.Add($entry.path) }
        }
        $result["planned_steps"] = $plan
        if ($dryErrors.Count -gt 0) { Fail-Result -Payload $result -ErrorMessage ($dryErrors -join "; ") }

        $result.ok = $true
        if (-not $Json) {
            Write-Host "[dry-run] Planned uninstall steps:"
            foreach ($step in $plan) { Write-Host ("  - " + $step) }
            if (-not $Purge -and $result.preserved_paths.Count -gt 0) {
                Write-Host ("User data preserved (pass -Purge to delete default directories): " + ($result.preserved_paths -join ", "))
            }
        }
        Emit-Result -Payload $result -ExitCode 0
    }

    $hadFailure = $false
    $failureReasons = New-Object System.Collections.Generic.List[string]

    # 1. Gracefully stop running daemon (fail-closed if state cannot be confirmed stopped)
    if (-not [string]::IsNullOrWhiteSpace($aviBin)) {
        Write-Info "Stopping agent-voice-input daemon..."
        $stopRes = Invoke-NativeCapture -FilePath $aviBin -Arguments @("stop") -TimeoutSec 30
        if ($stopRes.exit_code -eq 0) {
            $result.daemon_stopped = $true
        } else {
            $stopErr = Protect-RedactedText (($stopRes.stderr + " " + $stopRes.stdout).Trim())
            $msg = "daemon stop failed (rc=" + $stopRes.exit_code + "): " + $stopErr
            $result.warnings.Add($msg)
            Fail-Result -Payload $result -ErrorMessage ("Aborted uninstall because daemon could not be confirmed stopped: " + $msg)
        }
    } else {
        $runningTraces = Find-DaemonRunningTraces $dataEntries
        if ($runningTraces.Count -gt 0) {
            $msg = "Aborted uninstall because agent-voice-input CLI was not found while runtime traces exist (cannot confirm daemon stopped): " + ($runningTraces -join ", ")
            $result.warnings.Add($msg)
            foreach ($entry in $dataEntries) {
                if (Test-Path -LiteralPath $entry.path) { $result.preserved_paths.Add($entry.path) }
            }
            Fail-Result -Payload $result -ErrorMessage $msg
        }
    }

    # 2. Remove HKCU\...\Run autostart entry (CLI + direct registry cleanup)
    if (-not [string]::IsNullOrWhiteSpace($aviBin)) {
        $svcRes = Invoke-NativeCapture -FilePath $aviBin -Arguments @("uninstall-service", "--json") -TimeoutSec 30
        if ($svcRes.exit_code -eq 0 -and -not [string]::IsNullOrWhiteSpace($svcRes.stdout)) {
            try {
                $svcObj = $svcRes.stdout | ConvertFrom-Json
                if ($svcObj.removed) { $result.service_removed = $true }
            } catch { }
        }
    }
    if (Test-Path -LiteralPath $RunKeyPath) {
        $regProps = Get-ItemProperty -LiteralPath $RunKeyPath -Name $RunValueName -ErrorAction SilentlyContinue
        if ($null -ne $regProps) {
            Remove-ItemProperty -LiteralPath $RunKeyPath -Name $RunValueName -ErrorAction Stop
            $result.service_removed = $true
        }
    }
    if ($result.service_removed) {
        Write-Info ("Removed autostart entry: " + $RunKeyPath + "\" + $RunValueName)
    }

    # 2b. When -Purge is requested, remove external managed hooks before package uninstall
    #     and default data directory deletion (which owns hooks\session-hook.ps1).
    #     Fail closed if any external hook uninstall fails/times out, if CLI is missing while
    #     a managed hooks\session-hook.ps1 exists, or if a managed hooks\session-hook.ps1
    #     still remains on disk after integrate --uninstall (e.g. legacy AGY configs still
    #     reference it). Blocking package uninstall too keeps the CLI available to retry.
    $hookUninstallFailed = $false
    if ($Purge) {
        if (-not [string]::IsNullOrWhiteSpace($aviBin)) {
            foreach ($hookCli in @("claude", "agy", "powershell")) {
                Write-Info ("Removing managed " + $hookCli + " integration before -Purge...")
                $hookRes = Invoke-NativeCapture -FilePath $aviBin -Arguments @("integrate", "--uninstall", "--cli", $hookCli, "--json") -TimeoutSec 30
                if ($hookRes.timed_out -or $hookRes.exit_code -ne 0) {
                    $hookUninstallFailed = $true
                    $hadFailure = $true
                    $hookErr = Protect-RedactedText (($hookRes.stderr + " " + $hookRes.stdout).Trim())
                    $msg = "integrate --uninstall --cli " + $hookCli + " failed (rc=" + $hookRes.exit_code + ", timed_out=" + $hookRes.timed_out + "): " + $hookErr
                    $result.warnings.Add($msg)
                    $failureReasons.Add($msg)
                }
            }
            if (-not $hookUninstallFailed) {
                $remainingManagedHooks = Find-ManagedHookScripts $purgeSnapshot
                if ($remainingManagedHooks.Count -gt 0) {
                    $hookUninstallFailed = $true
                    $hadFailure = $true
                    $msg = "Refused -Purge because managed hook script still exists after hook uninstall (" + ($remainingManagedHooks -join ", ") + "); external or legacy Claude/AGY configs (such as ~/.gemini/hooks.json or ~/.gemini/settings.json) may still reference it; remove those references and retry"
                    $result.warnings.Add($msg)
                    $failureReasons.Add($msg)
                }
            }
        } else {
            $managedHooks = Find-ManagedHookScripts $purgeSnapshot
            if ($managedHooks.Count -gt 0) {
                $hookUninstallFailed = $true
                $hadFailure = $true
                $msg = "Refused -Purge because agent-voice-input CLI was not found while managed hook script exists (" + ($managedHooks -join ", ") + "); manually remove external Claude/AGY/PowerShell hooks before deleting data directories"
                $result.warnings.Add($msg)
                $failureReasons.Add($msg)
            }
        }
    }

    # 3. Uninstall package with strict three-state probing and unambiguous ownership
    #    Skip package uninstall when -Purge hook removal failed or left managed scripts on disk.
    $pkgUninstallFailed = $false
    $checkPipUser = $true
    if ($hookUninstallFailed) {
        $checkPipUser = $false
        $msg = "Skipped package uninstall because external hook uninstall failed or managed hook scripts still remain"
        $result.warnings.Add($msg)
        $failureReasons.Add($msg)
    } elseif (-not [string]::IsNullOrWhiteSpace($uvBin)) {
        $uvProbe = Test-UvToolInstall $uvBin
        if ($uvProbe.status -eq "probe_failed") {
            $pkgUninstallFailed = $true
            $hadFailure = $true
            $checkPipUser = $false
            $result.warnings.Add($uvProbe.detail)
            $failureReasons.Add($uvProbe.detail)
        } elseif ($uvProbe.status -eq "installed") {
            $checkPipUser = $false
            Write-Info ("Uninstalling " + $PkgName + " via uv...")
            $uvRm = Invoke-NativeCapture -FilePath $uvBin -Arguments @("tool", "uninstall", $PkgName) -TimeoutSec 120
            if ($uvRm.exit_code -eq 0) {
                $result.uninstalled_via.Add("uv")
            } else {
                $pkgUninstallFailed = $true
                $hadFailure = $true
                $msg = "uv tool uninstall failed (rc=" + $uvRm.exit_code + "): " + (Protect-RedactedText $uvRm.stderr.Trim())
                $result.warnings.Add($msg)
                $failureReasons.Add($msg)
            }
        }
    }

    if ($checkPipUser) {
        $pyDiscovery = Find-Python310Candidates
        $ownedPipCandidates = New-Object System.Collections.Generic.List[object]
        $pipProbeFailures = New-Object System.Collections.Generic.List[string]
        if ($pyDiscovery.probe_failed) {
            foreach ($pe in $pyDiscovery.probe_errors) { $pipProbeFailures.Add($pe) }
        }
        foreach ($pyExe in $pyDiscovery.candidates) {
            $pipInfo = Test-UserSitePipInstall $pyExe
            if ($pipInfo.status -eq "probe_failed") {
                $pipProbeFailures.Add("pip probe failed for " + $pyExe + " (" + $pipInfo.reason + ")")
            } elseif ($pipInfo.status -eq "installed") {
                if ($pipInfo.owned_user_site) { $ownedPipCandidates.Add($pipInfo) }
                else { $result.warnings.Add("Skipped pip uninstall for " + $pyExe + " (" + $pipInfo.reason + "; not user site-packages)") }
            }
        }

        if ($pipProbeFailures.Count -gt 0) {
            $pkgUninstallFailed = $true
            $hadFailure = $true
            foreach ($pf in $pipProbeFailures) {
                $result.warnings.Add($pf)
                $failureReasons.Add($pf)
            }
        } elseif ($ownedPipCandidates.Count -gt 0) {
            $selectedPip = $null
            if ($ownedPipCandidates.Count -eq 1) {
                $selectedPip = $ownedPipCandidates[0]
            } elseif ($aviSource -eq "path" -and -not [string]::IsNullOrWhiteSpace($aviBin)) {
                $aviBinDir = ""
                try { $aviBinDir = [System.IO.Path]::GetFullPath((Split-Path -Parent $aviBin)).TrimEnd("\") } catch { $aviBinDir = "" }
                $matched = New-Object System.Collections.Generic.List[object]
                if (-not [string]::IsNullOrWhiteSpace($aviBinDir)) {
                    foreach ($cand in $ownedPipCandidates) {
                        if (-not [string]::IsNullOrWhiteSpace($cand.scripts_dir)) {
                            try {
                                if ([System.IO.Path]::GetFullPath($cand.scripts_dir).TrimEnd("\") -ieq $aviBinDir) {
                                    $matched.Add($cand)
                                }
                            } catch { }
                        }
                    }
                }
                if ($matched.Count -eq 1) {
                    $selectedPip = $matched[0]
                    $others = @($ownedPipCandidates | Where-Object { $_.py_exe -ine $selectedPip.py_exe } | ForEach-Object { $_.py_exe })
                    if ($others.Count -gt 0) {
                        $result.warnings.Add("Left other independent user-site pip installs untouched: " + ($others -join ", "))
                    }
                }
            }

            if ($null -eq $selectedPip) {
                $pkgUninstallFailed = $true
                $hadFailure = $true
                $candList = @($ownedPipCandidates | ForEach-Object { $_.py_exe })
                $msg = "Multiple independent user-site pip installs found with ambiguous ownership; refusing indiscriminate uninstall: " + ($candList -join ", ")
                $result.warnings.Add($msg)
                $failureReasons.Add($msg)
            } else {
                Write-Info ("Uninstalling " + $PkgName + " from user site-packages via " + $selectedPip.py_exe + "...")
                $pipRm = Invoke-NativeCapture -FilePath $selectedPip.py_exe -Arguments @("-m", "pip", "uninstall", "-y", $PkgName) -TimeoutSec 120
                if ($pipRm.exit_code -eq 0) {
                    $result.uninstalled_via.Add("pip-user")
                } else {
                    $pkgUninstallFailed = $true
                    $hadFailure = $true
                    $msg = "pip uninstall failed for " + $selectedPip.py_exe + " (rc=" + $pipRm.exit_code + "): " + (Protect-RedactedText $pipRm.stderr.Trim())
                    $result.warnings.Add($msg)
                    $failureReasons.Add($msg)
                }
            }
        }
    }

    # 4. Preserve or purge verified default AVI directories (never purge if package or hook uninstall failed)
    if ($Purge -and ($pkgUninstallFailed -or $hookUninstallFailed)) {
        $skipReasons = New-Object System.Collections.Generic.List[string]
        if ($pkgUninstallFailed) { $skipReasons.Add("package probe or uninstall failed") }
        if ($hookUninstallFailed) { $skipReasons.Add("external hook uninstall failed or could not be verified") }
        $msg = "Skipped -Purge because " + ($skipReasons -join " and ")
        $result.warnings.Add($msg)
        $failureReasons.Add($msg)
        foreach ($entry in $dataEntries) {
            if (Test-Path -LiteralPath $entry.path) { $result.preserved_paths.Add($entry.path) }
        }
    } elseif ($Purge) {
        foreach ($snap in $purgeSnapshot) {
            if (-not $snap.should_delete) { continue }
            $safeFull = $snap.resolved_path
            if (-not (Test-Path -LiteralPath $safeFull)) { continue }
            $finalItem = Get-Item -LiteralPath $safeFull -Force -ErrorAction Stop
            if (($finalItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0 -or (-not $finalItem.PSIsContainer)) {
                $hadFailure = $true
                $msg = "Refused to purge '" + $snap.path + "': target changed to reparse point or non-directory"
                $result.refused_purge_paths.Add($snap.path)
                $result.warnings.Add($msg)
                $failureReasons.Add($msg)
                continue
            }
            $finalTree = Test-DirectoryTreeHasNoReparsePoints $safeFull
            if (-not $finalTree.safe) {
                $hadFailure = $true
                $msg = "Refused to purge '" + $snap.path + "': " + $finalTree.reason
                $result.refused_purge_paths.Add($snap.path)
                $result.warnings.Add($msg)
                $failureReasons.Add($msg)
                continue
            }
            Write-Info ("Purging default AVI data directory: " + $safeFull)
            Remove-Item -LiteralPath $safeFull -Recurse -Force -ErrorAction Stop
            $result.purged_paths.Add($safeFull)
        }
    } else {
        foreach ($entry in $dataEntries) {
            if (Test-Path -LiteralPath $entry.path) { $result.preserved_paths.Add($entry.path) }
        }
    }

    if ($hadFailure) { Fail-Result -Payload $result -ErrorMessage ($failureReasons -join "; ") }

    $result.ok = $true
    if (-not $Json) {
        Write-Host "agent-voice-input uninstall complete."
        if ($result.preserved_paths.Count -gt 0) {
            Write-Host ("Preserved user data (pass -Purge to delete default directories): " + ($result.preserved_paths -join ", "))
        }
    }
    Emit-Result -Payload $result -ExitCode 0
} catch {
    Fail-Result -Payload $result -ErrorMessage (Protect-RedactedText $_.Exception.Message)
}
