param(
    [string]$Mode = "bridge", [string]$Hotkey = "RControl", [string]$TriggerMode = "tap_toggle",
    [int]$TapMaxMs = 500, [int]$DebounceMs = 180, [int]$Seconds = 10, [int]$Beep = 0,
    [Alias("AllowedTerminals")][string]$AllowedTerminalsCsv = "",
    [string]$CacheDir = "",
    [int]$HoldCancelMs = 800, [int]$HoldHintMs = 250,
    [ValidateSet("stdio", "tcp")][string]$Transport = "stdio",
    [int]$Port = 0,
    [switch]$RealClipboard
)
$ErrorActionPreference = "Stop"
[Console]::InputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$script:UseTcpTransport = $false
function Write-JsonLine($obj) {
    try {
        $json = ($obj | ConvertTo-Json -Compress -Depth 5)
        if ($script:UseTcpTransport) {
            [VoiceWinShim]::WriteTransportLine($json)
        } else {
            [Console]::Out.WriteLine($json)
            [Console]::Out.Flush()
        }
    } catch { }
}
function Write-InitFailureAndExit($errObj) {
    $msg = if ($null -ne $errObj -and $null -ne $errObj.Exception) { [string]$errObj.Exception.Message } else { [string]$errObj }
    if ($Mode -eq "bridge" -or $Mode -eq "probe" -or $Mode -eq "key-test") {
        Write-JsonLine @{ ok = $false; error = $msg }
    } else {
        [Console]::Error.WriteLine("win_shim init failed: " + $msg)
    }
    exit 1
}
if ($Transport -eq "tcp") {
    if ($Mode -ne "bridge") {
        Write-InitFailureAndExit ("-Transport tcp requires -Mode bridge (got " + $Mode + ")")
    }
    if ($Port -lt 1 -or $Port -gt 65535) {
        Write-InitFailureAndExit ("-Port must be between 1 and 65535 when -Transport tcp (got " + $Port + ")")
    }
}
try {
    Add-Type -AssemblyName System.Windows.Forms, System.Drawing
} catch {
    Write-InitFailureAndExit $_
}
$csCacheHit = $false
if (-not ('VoiceWinShim' -as [type])) {
    $csNames = $null
    $csSources = $null
    $csCompileSources = $null
    $csHash = ""
    try {
        $scriptDir = if (-not [string]::IsNullOrWhiteSpace($PSScriptRoot)) {
            $PSScriptRoot
        } elseif (-not [string]::IsNullOrWhiteSpace($PSCommandPath)) {
            Split-Path -Parent $PSCommandPath
        } else {
            (Get-Location).Path
        }
        $winShimDir = Join-Path $scriptDir "win_shim"
        if (-not (Test-Path -LiteralPath $winShimDir -PathType Container)) {
            throw ("win_shim C# source directory not found: " + $winShimDir)
        }
        $csRawPaths = @([System.IO.Directory]::GetFiles($winShimDir, "*.cs"))
        if ($csRawPaths.Count -eq 0) {
            throw ("no *.cs sources found in " + $winShimDir)
        }
        $csNames = New-Object string[] $csRawPaths.Count
        for ($i = 0; $i -lt $csRawPaths.Count; $i++) {
            $csNames[$i] = [System.IO.Path]::GetFileName($csRawPaths[$i])
        }
        [System.Array]::Sort($csNames, [System.StringComparer]::Ordinal)
        $csSources = New-Object string[] $csNames.Length
        $csCompileSources = New-Object string[] $csNames.Length
        $ms = New-Object System.IO.MemoryStream
        try {
            $hdrBytes = [System.Text.Encoding]::UTF8.GetBytes("v2|" + $PSVersionTable.PSVersion.ToString() + "|" + $PSVersionTable.CLRVersion.ToString() + "|" + [IntPtr]::Size + "|debug=0|")
            $ms.Write($hdrBytes, 0, $hdrBytes.Length)
            for ($i = 0; $i -lt $csNames.Length; $i++) {
                $fullPath = Join-Path $winShimDir $csNames[$i]
                $rawBytes = [System.IO.File]::ReadAllBytes($fullPath)
                $srcText = [System.IO.File]::ReadAllText($fullPath, [System.Text.Encoding]::ASCII)
                $csSources[$i] = $srcText
                $csCompileSources[$i] = "#line 1 `"win_shim/" + $csNames[$i] + "`"`n" + $srcText
                $nameBytes = [System.Text.Encoding]::UTF8.GetBytes("win_shim/" + $csNames[$i])
                $lenBytes = [System.Text.Encoding]::ASCII.GetBytes($rawBytes.Length.ToString([System.Globalization.CultureInfo]::InvariantCulture))
                $ms.Write($nameBytes, 0, $nameBytes.Length)
                $ms.WriteByte(0)
                $ms.Write($lenBytes, 0, $lenBytes.Length)
                $ms.WriteByte(0)
                if ($rawBytes.Length -gt 0) {
                    $ms.Write($rawBytes, 0, $rawBytes.Length)
                }
                $ms.WriteByte(0)
            }
            $sha = [System.Security.Cryptography.SHA256]::Create()
            try {
                $hashBytes = $sha.ComputeHash($ms.ToArray())
            } finally {
                $sha.Dispose()
            }
            $csHash = ([System.BitConverter]::ToString($hashBytes, 0, 8) -replace '-', '').ToLowerInvariant()
        } finally {
            $ms.Dispose()
        }
    } catch {
        Write-InitFailureAndExit $_
    }
    $csCompileError = ""
    try {
        $resolvedCacheDir = ""
        if (-not [string]::IsNullOrWhiteSpace($CacheDir)) {
            $resolvedCacheDir = $CacheDir.Trim()
        } elseif (-not [string]::IsNullOrWhiteSpace($env:AGENT_VOICE_INPUT_WIN_CACHE_DIR)) {
            $resolvedCacheDir = $env:AGENT_VOICE_INPUT_WIN_CACHE_DIR.Trim()
        } elseif (-not [string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
            $resolvedCacheDir = Join-Path $env:LOCALAPPDATA "agent-voice-input\cache"
        }
        if (-not [string]::IsNullOrWhiteSpace($resolvedCacheDir)) {
            $dllName = "VoiceWinShim_$csHash.dll"
            $dllPath = Join-Path $resolvedCacheDir $dllName
            if (Test-Path -LiteralPath $dllPath) {
                try {
                    Add-Type -LiteralPath $dllPath -ErrorAction Stop
                    if ('VoiceWinShim' -as [type]) { $csCacheHit = $true }
                } catch {
                    if (-not ('VoiceWinShim' -as [type])) {
                        try { [System.IO.File]::Move($dllPath, "$dllPath.bad.$PID") } catch { }
                    }
                }
            }
            if (-not ('VoiceWinShim' -as [type])) {
                try { [void][System.IO.Directory]::CreateDirectory($resolvedCacheDir) } catch { }
                $randHex = [Guid]::NewGuid().ToString("N").Substring(0, 8)
                $tmpDll = "$dllPath.$PID.$randHex.tmp.dll"
                $provider = New-Object Microsoft.CSharp.CSharpCodeProvider
                try {
                    $cp = New-Object System.CodeDom.Compiler.CompilerParameters
                    $cp.GenerateInMemory = $false
                    $cp.GenerateExecutable = $false
                    $cp.IncludeDebugInformation = $false
                    $cp.OutputAssembly = $tmpDll
                    $refLocs = @(
                        [System.Uri].Assembly.Location,
                        [System.Linq.Enumerable].Assembly.Location,
                        [System.Drawing.Bitmap].Assembly.Location,
                        [System.Windows.Forms.Form].Assembly.Location
                    )
                    foreach ($loc in $refLocs) {
                        if ((-not [string]::IsNullOrWhiteSpace($loc)) -and (-not $cp.ReferencedAssemblies.Contains($loc))) {
                            [void]$cp.ReferencedAssemblies.Add($loc)
                        }
                    }
                    $cr = $provider.CompileAssemblyFromSource($cp, [string[]]$csCompileSources)
                    if ($cr.Errors.HasErrors) {
                        $errMsgs = New-Object 'System.Collections.Generic.List[string]'
                        $hasNonWarningErr = $false
                        $onlyOutputWriteErr = $true
                        foreach ($ce in $cr.Errors) {
                            if (-not $ce.IsWarning) {
                                $hasNonWarningErr = $true
                                $isOutWriteErr = [string]::Equals($ce.ErrorNumber, "CS0016", [StringComparison]::OrdinalIgnoreCase) -or [string]::Equals($ce.ErrorNumber, "CS1567", [StringComparison]::OrdinalIgnoreCase)
                                if (-not $isOutWriteErr) {
                                    $onlyOutputWriteErr = $false
                                }
                                if ($errMsgs.Count -lt 8) {
                                    $errFile = if (-not [string]::IsNullOrWhiteSpace($ce.FileName)) { $ce.FileName } else { "win_shim/*.cs" }
                                    $errMsgs.Add(("{0}({1},{2}): error {3}: {4}" -f $errFile, $ce.Line, $ce.Column, $ce.ErrorNumber, $ce.ErrorText))
                                }
                            }
                        }
                        if ($hasNonWarningErr -and $onlyOutputWriteErr) {
                            [Console]::Error.WriteLine("win_shim cache write failed (CS0016/CS1567), falling back to uncached Add-Type: " + ($errMsgs.ToArray() -join "; "))
                        } else {
                            $csCompileError = ($errMsgs.ToArray() -join "; ")
                        }
                    } elseif (Test-Path -LiteralPath $tmpDll) {
                        try {
                            [System.IO.File]::Move($tmpDll, $dllPath)
                        } catch [System.IO.IOException] {
                            try { [System.IO.File]::Delete($tmpDll) } catch { }
                        }
                        if (Test-Path -LiteralPath $dllPath) {
                            Add-Type -LiteralPath $dllPath -ErrorAction Stop
                        }
                    }
                } finally {
                    $provider.Dispose()
                    if (Test-Path -LiteralPath $tmpDll) {
                        try { [System.IO.File]::Delete($tmpDll) } catch { }
                    }
                }
                try {
                    $staleCutoff = [DateTime]::UtcNow.AddMinutes(-5)
                    foreach ($f in [System.IO.Directory]::GetFiles($resolvedCacheDir, "VoiceWinShim_*")) {
                        $fn = [System.IO.Path]::GetFileName($f)
                        if ($fn.Equals($dllName, [StringComparison]::OrdinalIgnoreCase)) { continue }
                        if ($fn.EndsWith(".tmp.dll", [StringComparison]::OrdinalIgnoreCase)) {
                            try {
                                if ([System.IO.File]::GetLastWriteTimeUtc($f) -gt $staleCutoff) { continue }
                            } catch { continue }
                        }
                        try { [System.IO.File]::Delete($f) } catch { }
                    }
                } catch { }
            }
        }
    } catch { }
    if (-not ('VoiceWinShim' -as [type])) {
        if (-not [string]::IsNullOrWhiteSpace($csCompileError)) {
            Write-InitFailureAndExit ("C# compile failed: " + $csCompileError)
        }
        try {
            $usingSeen = @{}
            $usingLines = New-Object 'System.Collections.Generic.List[string]'
            $bodyParts = New-Object 'System.Collections.Generic.List[string]'
            for ($i = 0; $i -lt $csSources.Length; $i++) {
                $srcLines = $csSources[$i] -split "`r?`n"
                $bodyLines = New-Object 'System.Collections.Generic.List[string]'
                $inHeader = $true
                $bodyStartLine = 1
                for ($li = 0; $li -lt $srcLines.Length; $li++) {
                    $ln = $srcLines[$li]
                    if ($inHeader) {
                        $trimmed = $ln.Trim()
                        if ($trimmed -match '^using\s+[A-Za-z0-9_.]+\s*;$') {
                            if (-not $usingSeen.ContainsKey($trimmed)) {
                                $usingSeen[$trimmed] = $true
                                $usingLines.Add($trimmed)
                            }
                            continue
                        }
                        if ($trimmed -eq '') { continue }
                        $inHeader = $false
                        $bodyStartLine = $li + 1
                    }
                    $bodyLines.Add($ln)
                }
                $bodyParts.Add(("#line " + $bodyStartLine + " `"win_shim/" + $csNames[$i] + "`"`n" + ($bodyLines.ToArray() -join "`n")))
            }
            $mergedCsSource = ($usingLines.ToArray() -join "`n") + "`n`n" + ($bodyParts.ToArray() -join "`n`n")
            Add-Type -ReferencedAssemblies System.Windows.Forms, System.Drawing -TypeDefinition $mergedCsSource
        } catch {
            Write-InitFailureAndExit $_
        }
    }
} else {
    $csCacheHit = $true
}

function Invoke-Tone([string]$kind) { [VoiceWinShim]::PlayTone($kind, [bool]$Beep) }
function Get-ClipFailReason([long]$startTick, [int]$deadlineMs, [string]$lastReason = "") {
    if ($deadlineMs -gt 0 -and [VoiceWinShim]::IsDeadlineExceeded($startTick, $deadlineMs)) { return "paste_deadline_exceeded" }
    if ($lastReason -eq "clipboard_open_failed") { return "clipboard_open_failed" }
    return "clipboard_failed"
}
function Set-ClipboardText([string]$val, [bool]$transient, [long]$startTick = 0L, [int]$deadlineMs = 0, [bool]$requireOwnedTransient = $false, [uint32]$clearAfterPasteIfFallbackId = 0, [bool]$requireRestorableSnapshot = $false) {
    $lastAttemptReason = ""
    for ($i = 0; $i -lt 3; $i++) {
        if ($deadlineMs -gt 0 -and [VoiceWinShim]::IsDeadlineExceeded($startTick, $deadlineMs)) {
            return @{ ok = $false; reason = "paste_deadline_exceeded"; clipboard_seq = 0L }
        }
        $attemptReason = ""; $verifiedSeq = [uint32]0
        try {
            if ([VoiceWinShim]::WriteClipTextOnce($val, $transient, $startTick, $deadlineMs, $requireOwnedTransient, $clearAfterPasteIfFallbackId, $requireRestorableSnapshot, [ref]$verifiedSeq, [ref]$attemptReason)) {
                return @{ ok = $true; reason = ""; clipboard_seq = [int64]$verifiedSeq }
            }
        } catch { $attemptReason = "clipboard_failed" }
        $lastAttemptReason = $attemptReason
        if ($attemptReason -eq "clipboard_changed" -or $attemptReason -eq "unrestorable_snapshot" -or $attemptReason -eq "paste_deadline_exceeded") {
            return @{ ok = $false; reason = $attemptReason; clipboard_seq = 0L }
        }
        if ($attemptReason -eq "clipboard_set_failed" -or ($deadlineMs -gt 0 -and [VoiceWinShim]::IsDeadlineExceeded($startTick, $deadlineMs))) {
            return @{ ok = $false; reason = (Get-ClipFailReason $startTick $deadlineMs $attemptReason); clipboard_seq = 0L }
        }
        if ($i -lt 2) { Start-Sleep -Milliseconds 10 }
    }
    return @{ ok = $false; reason = (Get-ClipFailReason $startTick $deadlineMs $lastAttemptReason); clipboard_seq = 0L }
}
function Send-PasteFallbackReply([int]$seq, [string]$txt, [string]$reason, [string]$fgProc, [long]$startTick, [int]$deadlineMs, [bool]$noFallbackWrite, [bool]$fromTransient, [bool]$suppressBeep, [hashtable]$extra = $null) {
    $rObj = @{ type = "reply"; reply = "paste"; seq_id = $seq; ok = $true; pasted = $false; clipboard = $false; reason = $reason; fg_process = $fgProc }
    if ($null -ne $extra) { foreach ($k in $extra.Keys) { $rObj[$k] = $extra[$k] } }
    if ($noFallbackWrite) {
        if ($fromTransient) {
            if ($reason -eq "send_input_partial") { [VoiceWinShim]::ArmPendingClipRestore() }
            elseif ([VoiceWinShim]::IsCurrentTransientClipOwned()) { [VoiceWinShim]::FlushPendingClipRestore() }
            else { [VoiceWinShim]::CancelPendingClipRestore() }
        }
        $rObj.consumed_fallback_ids = [object[]]@([VoiceWinShim]::GetConsumedFallbackIdsSnapshot())
        Write-JsonLine $rObj
        return
    }
    $clipRes = Set-ClipboardText $txt $false $startTick $deadlineMs $fromTransient
    $clipOk = [bool]$clipRes.ok
    if ($fromTransient -and (-not $clipOk) -and $clipRes.reason -ne "clipboard_changed") { [VoiceWinShim]::FlushPendingClipRestore() }
    if ($clipOk -and (-not $suppressBeep)) { Invoke-Tone "focus" }
    $rObj.clipboard = $clipOk
    $rObj.reason = if ($clipOk) { $reason } else { [string]$clipRes.reason }
    $rObj.consumed_fallback_ids = [object[]]@([VoiceWinShim]::GetConsumedFallbackIdsSnapshot())
    if ($clipOk -and ([int64]$clipRes.clipboard_seq -gt 0L)) {
        $rObj.clipboard_seq = [int64]$clipRes.clipboard_seq
        $rObj.paste_shortcut_seq = [int64][VoiceWinShim]::PasteShortcutSeq
    }
    Write-JsonLine $rObj
}
function Get-TitleHostTag([string]$title) {
    if ([string]::IsNullOrWhiteSpace($title) -or (-not $title.Contains("[@"))) { return "" }
    $starts = [regex]::Matches($title, '\[@')
    $validRe = [regex]::new('\G\[@([A-Za-z0-9_][A-Za-z0-9._-]{0,63})\](?=$|[^0-9A-Za-z_])')
    $seen = @{}
    foreach ($s in $starts) {
        $m = $validRe.Match($title, $s.Index)
        if ((-not $m.Success) -or ($m.Index -ne $s.Index)) { return "__ambiguous__" }
        $seen[$m.Groups[1].Value.ToLowerInvariant().TrimEnd('.')] = $true
    }
    if ($seen.Count -ne 1) { return "__ambiguous__" }
    return [string]@($seen.Keys)[0]
}
function Test-SessionTokensMatch([string]$a, [string]$b) {
    $na = if ($null -eq $a) { "" } else { $a.Trim().ToLowerInvariant() }
    $nb = if ($null -eq $b) { "" } else { $b.Trim().ToLowerInvariant() }
    if ($na -eq "" -or $nb -eq "") { return $false }
    if ($na -eq $nb) { return $true }
    $uuidOrTruncRe = '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-(?:[0-9a-f]{1,4}|[0-9a-f]{4}-[0-9a-f]{1,12})$'
    if ([regex]::IsMatch($na, $uuidOrTruncRe) -and [regex]::IsMatch($nb, $uuidOrTruncRe)) {
        return ($na.StartsWith($nb, [System.StringComparison]::Ordinal) -or $nb.StartsWith($na, [System.StringComparison]::Ordinal))
    }
    return $false
}
function Test-Strict8Hex([string]$s) {
    $clean = if ($null -eq $s) { "" } else { $s.Trim().ToLowerInvariant() }
    return ($clean.Length -eq 8) -and [regex]::IsMatch($clean, '^[0-9a-f]{8}$')
}
function Test-Rfc4122UuidV4OrTrunc([string]$s) {
    $clean = if ($null -eq $s) { "" } else { $s.Trim().ToLowerInvariant() }
    if ($clean.Length -lt 20) { return $false }
    $uuidOrTruncRe = '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-(?:[0-9a-f]{1,4}|[0-9a-f]{4}-[0-9a-f]{1,12})$'
    if (-not [regex]::IsMatch($clean, $uuidOrTruncRe)) { return $false }
    return ($clean[14] -eq [char]'4') -and ("89ab".IndexOf($clean[19]) -ge 0)
}
function Test-UuidV4ShortPair([string]$a, [string]$b) {
    $na = if ($null -eq $a) { "" } else { $a.Trim().ToLowerInvariant() }
    $nb = if ($null -eq $b) { "" } else { $b.Trim().ToLowerInvariant() }
    if ($na -eq "" -or $nb -eq "") { return $false }
    if ((Test-Strict8Hex $na) -and (Test-Rfc4122UuidV4OrTrunc $nb) -and $nb.StartsWith($na, [System.StringComparison]::Ordinal)) { return $true }
    if ((Test-Strict8Hex $nb) -and (Test-Rfc4122UuidV4OrTrunc $na) -and $na.StartsWith($nb, [System.StringComparison]::Ordinal)) { return $true }
    return $false
}
function Test-SessionTokensEquivalent([string]$a, [string]$b) {
    return (Test-SessionTokensMatch $a $b) -or (Test-UuidV4ShortPair $a $b)
}
function Test-WinPasteTargetMatch(
    [long]$curHwnd, [int]$curPid, [string]$curProc, [string]$curTitle,
    [long]$targetHwnd, [int]$expectPid, [string]$expectProc, [bool]$expectTerm,
    [string]$expectTok, [bool]$hasExpectHostTag, [string]$expectHostTag,
    [string]$expectShell, [string]$expectTitle, [string]$expectDesktopTitle,
    [string[]]$allowedTerminals,
    [bool]$hasExpectCli = $false, [string]$expectCli = ""
) {
    if ($targetHwnd -gt 0 -and $curHwnd -ne $targetHwnd) { return $false }
    if ($expectPid -gt 0 -and $curPid -ne $expectPid) { return $false }
    $pNorm = ($curProc -replace '\.exe$','').ToLowerInvariant()
    if ($expectProc -ne "" -and $pNorm -ne $expectProc) { return $false }
    if ($expectTerm -and ($allowedTerminals -notcontains $pNorm)) { return $false }
    $isShortUuidAlias = $false
    if ($expectTok -ne "") {
        $curTok = Get-TitleSessionToken $curTitle
        if (-not (Test-SessionTokensEquivalent $curTok $expectTok)) { return $false }
        $isShortUuidAlias = (-not (Test-SessionTokensMatch $curTok $expectTok)) -and (Test-UuidV4ShortPair $curTok $expectTok)
    }
    if ($hasExpectHostTag -and (Get-TitleHostTag $curTitle) -ne $expectHostTag) { return $false }
    # Deliberate exception: bare UUID origins omit expect_cli (keeping zero new RPC fields on reverse
    # paths) and rely on window/PID identity plus RFC 4122 UUIDv4 2^-32 prefix randomness.
    if ($hasExpectCli) {
        if ($isShortUuidAlias) {
            $curExplicitCli = Get-TitleSessionCli $curTitle -NoUuidDefault
            if ($expectCli -ne "" -and $curExplicitCli -ne "" -and $curExplicitCli -ne $expectCli) { return $false }
        } elseif ((Get-TitleSessionCli $curTitle) -ne $expectCli) {
            return $false
        }
    }
    if ($expectShell -ne "" -and (Get-NormalizedWindowsShellTitle $curTitle) -ne $expectShell) { return $false }
    if ($expectTitle -ne "" -and (Get-NormalizedTerminalTitle $curTitle) -cne $expectTitle) { return $false }
    $asciiWs = [char[]]@(0x20, 0x09, 0x0D, 0x0A, 0x0B, 0x0C)
    if ($expectDesktopTitle -ne "" -and ([string]$curTitle).Trim($asciiWs) -cne $expectDesktopTitle) { return $false }
    return $true
}
function Get-NormalizedWindowsShellTitle([string]$title) {
    if (-not (Test-ExplicitWindowsShellTitle $title)) { return "" }
    return (Get-NormalizedTerminalTitle $title).Replace('\', '/').ToLowerInvariant()
}
function Remove-TitleHostTags([string]$title) {
    if ([string]::IsNullOrWhiteSpace($title)) { return "" }
    if (-not $title.Contains("[@")) { return $title.Trim() }
    $sb = New-Object 'System.Text.StringBuilder' $title.Length
    $pos = 0
    $len = $title.Length
    while ($pos -lt $len) {
        $lb = $title.IndexOf("[@", $pos, [System.StringComparison]::Ordinal)
        if ($lb -lt 0) {
            [void]$sb.Append($title, $pos, $len - $pos)
            break
        }
        $rb = $title.IndexOf("]", $lb + 2, [System.StringComparison]::Ordinal)
        if ($rb -lt 0) {
            [void]$sb.Append($title, $pos, $len - $pos)
            break
        }
        $cut = $lb
        while ($cut -gt $pos -and [char]::IsWhiteSpace($title[$cut - 1])) { $cut-- }
        if ($cut -gt $pos) {
            [void]$sb.Append($title, $pos, $cut - $pos)
        }
        $pos = $rb + 1
    }
    return $sb.ToString().Trim()
}
function Get-TitleSessionToken([string]$title) {
    if ([string]::IsNullOrWhiteSpace($title) -or (Test-ExplicitWindowsShellTitle $title)) { return "" }
    $clean = Remove-TitleHostTags $title
    if ([string]::IsNullOrWhiteSpace($clean)) { return "" }
    $m1 = [regex]::Matches($clean, '(?i)\[(agy|claude|codex):#?([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9a-f]{8,36})\]')
    if ($m1.Count -gt 0) { return $m1[$m1.Count - 1].Groups[2].Value.ToLowerInvariant() }
    $m2 = [regex]::Matches($clean, '(?i)\[[#\u00a7]([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9a-f]{6,36})\](?=$|[^0-9A-Za-z_])')
    if ($m2.Count -gt 0) { return $m2[$m2.Count - 1].Groups[1].Value.ToLowerInvariant() }
    $m3 = [regex]::Matches($clean, '(?i)(?:^|[^0-9a-z_/\\-])([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-(?:[0-9a-f]{4}-[0-9a-f]{12}(?=$|[^0-9a-z_/\\-])|(?:[0-9a-f]{4}-(?:[0-9a-f]{1,11})?|[0-9a-f]{1,4})(?=(?:\.{3}|\u2026)(?:$|[^0-9a-z_./\\-])|$)))')
    if ($m3.Count -gt 0) { return $m3[$m3.Count - 1].Groups[1].Value.TrimEnd('-').ToLowerInvariant() }
    return ""
}
function Get-TitleSessionCli([string]$title, [switch]$NoUuidDefault) {
    if ([string]::IsNullOrWhiteSpace($title) -or (Test-ExplicitWindowsShellTitle $title)) { return "" }
    $clean = Remove-TitleHostTags $title
    if ([string]::IsNullOrWhiteSpace($clean)) { return "" }
    $m1 = [regex]::Matches($clean, '(?i)\[(agy|claude|codex):#?([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9a-f]{8,36})\]')
    if ($m1.Count -gt 0) { return $m1[$m1.Count - 1].Groups[1].Value.ToLowerInvariant() }
    $m2 = [regex]::Matches($clean, '(?i)\[[#\u00a7]([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9a-f]{6,36})\](?=$|[^0-9A-Za-z_])')
    $isUuid = $false
    if ($m2.Count -eq 0) {
        $m3 = [regex]::Matches($clean, '(?i)(?:^|[^0-9a-z_/\\-])([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-(?:[0-9a-f]{4}-[0-9a-f]{12}(?=$|[^0-9a-z_/\\-])|(?:[0-9a-f]{4}-(?:[0-9a-f]{1,11})?|[0-9a-f]{1,4})(?=(?:\.{3}|\u2026)(?:$|[^0-9a-z_./\\-])|$)))')
        if ($m3.Count -eq 0) { return "" }
        $isUuid = $true
    }
    $cleanBody = Remove-TitleLeadPrefixes $clean
    $ms = [regex]::Match($cleanBody, '(?i)^(?:\[\d+/\d+\]\s*)?(?:[^\w\s]\s*)*(?:(claude\s+code)(?=$|\s*[\u00b7|:]|\s+[-\u2013\u2014]\s+|\s+\[)|(agy|antigravity|claude|codex)(?:\s*[\u00b7|:]|\s+[-\u2013\u2014]\s+|\s+\[))')
    if ($ms.Success) {
        if ($ms.Groups[1].Success) { return "claude" }
        $w = $ms.Groups[2].Value.ToLowerInvariant()
        return $(if ($w -eq "antigravity") { "agy" } else { $w })
    }
    $mw = [regex]::Match($clean, '(?i)(?:^|[\s\[\(\{\u00b7|:])(agy|antigravity|claude|codex)(?=$|[\s\]\)\}\u00b7|:])')
    if ($mw.Success) {
        $w2 = $mw.Groups[1].Value.ToLowerInvariant()
        return $(if ($w2 -eq "antigravity") { "agy" } else { $w2 })
    }
    if ($isUuid -and -not $NoUuidDefault) { return "codex" }
    return ""
}
function Remove-TitleLeadPrefixes([string]$title) {
    if ([string]::IsNullOrWhiteSpace($title)) { return "" }
    $body = $title.Trim()
    while ($body.Length -gt 0) {
        $next = [regex]::Replace($body, '^(?:\[\d+/\d+\]\s+|\[\d+:\d+(?:\.\d+)?\*?\]\s+|\d+:\d+(?:\.\d+)?\*?\s+|[\u25cf\u2022*]\s+)+', '').Trim()
        $next = [regex]::Replace($next, '(?i)^(?:Administrator:\s+|\u7ba1\u7406\u5458:\s*)', '').Trim()
        if ($next -eq $body) { break }
        $body = $next
    }
    return $body
}
function Test-ExplicitWindowsShellTitle([string]$title) {
    $body = Remove-TitleLeadPrefixes $title
    if ([string]::IsNullOrWhiteSpace($body)) { return $false }
    return [regex]::IsMatch($body, '(?i)^(?:(?:pwsh|powershell|cmd)\s*[\u00b7|]\s*|PS\s+(?:[A-Za-z]:[/\\]|~(?:[/\\]|$)|[/\\]{2})|[A-Za-z]:[/\\])')
}
function Get-NormalizedTerminalTitle([string]$title) {
    if ($null -eq $title) { return "" }
    $wsChars = [char[]]@(0x20, 0x09, 0x0D, 0x0A, 0x0B, 0x0C)
    $body = $title.Trim($wsChars)
    if ($body.Length -eq 0) { return "" }
    $preserved = New-Object 'System.Collections.Generic.List[string]'
    $blinkFallback = $null
    while ($body.Length -gt 0) {
        $mIdx = [regex]::Match($body, '^(\[[0-9]+/[0-9]+\]|\[[0-9]+:[0-9]+(?:\.[0-9]+)?\*?\]|[0-9]+:[0-9]+(?:\.[0-9]+)?\*?)(?:[ \t\r\n\x0b\x0c]+|$)')
        if ($mIdx.Success) {
            $preserved.Add($mIdx.Groups[1].Value)
            $blinkFallback = $null
            $body = $body.Substring($mIdx.Length).Trim($wsChars)
            continue
        }
        $next = [regex]::Replace($body, '(?i)^(?:Administrator:(?:[ \t\r\n\x0b\x0c]+|$)|\u7ba1\u7406\u5458:[ \t\r\n\x0b\x0c]*)', '').Trim($wsChars)
        if ($next -cne $body) {
            $body = $next
            continue
        }
        $next = [regex]::Replace($body, '^\[ (?:!|\.{1,3}|[\u00b7\u2022*]) \][ \t\r\n\x0b\x0c]+', '').Trim($wsChars)
        if ($next -cne $body -and $next.Length -gt 0) {
            if ($null -eq $blinkFallback) { $blinkFallback = $body }
            $body = $next
            continue
        }
        $next = [regex]::Replace($body, '^[\u2800-\u28ff\u25d0-\u25d3\u2733\u2734\u2722\u2736\u273b\u273d\u00b7\u2022\u25cf* \t\r\n\x0b\x0c]+', '').Trim($wsChars)
        if ($next -cne $body) {
            $body = $next
            continue
        }
        break
    }
    $body = [regex]::Replace($body, '[\u2800-\u28ff\u25d0-\u25d3\u2733\u2734\u2722\u2736\u273b\u273d]+[ \t\r\n\x0b\x0c]*', '')
    $body = [regex]::Replace($body, '[ \t\r\n\x0b\x0c]+', ' ').Trim($wsChars)
    if ($body.Length -eq 0 -and $null -ne $blinkFallback) {
        $body = [regex]::Replace($blinkFallback, '[\u2800-\u28ff\u25d0-\u25d3\u2733\u2734\u2722\u2736\u273b\u273d]+[ \t\r\n\x0b\x0c]*', '')
        $body = [regex]::Replace($body, '[ \t\r\n\x0b\x0c]+', ' ').Trim($wsChars)
    }
    if ($preserved.Count -gt 0) {
        $prefix = ($preserved.ToArray() -join ' ')
        if ($body.Length -gt 0) { return ($prefix + ' ' + $body) }
        return $prefix
    }
    return $body
}

try {
    [VoiceWinShim]::EnableDpiAwareness()
} catch {
    Write-InitFailureAndExit $_
}

if ($Mode -eq "self-check") {
    try {
        $parseErrors = $null
        if (-not [string]::IsNullOrWhiteSpace($PSCommandPath)) {
            [void][System.Management.Automation.Language.Parser]::ParseFile($PSCommandPath, [ref]$null, [ref]$parseErrors)
            if ($null -ne $parseErrors -and $parseErrors.Count -gt 0) {
                throw ("AST parse errors: " + $parseErrors.Count)
            }
        }
        $hotkeyFsmChecks = 0
        $hudLayoutCases = [VoiceWinShim]::RunHeadlessSelfCheck([ref]$hotkeyFsmChecks)
        $t1 = "agy " + ([char]0x00B7) + " ~/repo [#a1b2c3d4]"
        if ((Get-TitleSessionToken $t1) -ne "a1b2c3d4") { throw "Get-TitleSessionToken hash tag failed" }
        $tNewAgy = "agy [#a1b2c3d4] " + ([char]0x00B7) + " agent-voice-input " + ([char]0x00B7) + " " + ([char]0x4F1A) + ([char]0x8BDD) + ([char]0x6807) + ([char]0x9898)
        if ((Get-TitleSessionToken $tNewAgy) -ne "a1b2c3d4") { throw "Get-TitleSessionToken new agy title format failed" }
        if ((Get-TitleSessionCli $tNewAgy) -ne "agy") { throw "Get-TitleSessionCli new agy title format failed" }
        $tNewCl = "claude [#a1b2c3d4] " + ([char]0x00B7) + " agent-voice-input " + ([char]0x00B7) + " fix agy hook [@devbox]"
        if ((Get-TitleSessionToken $tNewCl) -ne "a1b2c3d4") { throw "Get-TitleSessionToken new claude title format failed" }
        if ((Get-TitleSessionCli $tNewCl) -ne "claude") { throw "Get-TitleSessionCli new claude title format failed" }
        if ((Get-TitleHostTag $tNewCl) -ne "devbox") { throw "Get-TitleHostTag new claude title format failed" }
        $tSec = "claude [" + ([char]0x00A7) + "AbCdEf] [@devbox]"
        if ((Get-TitleSessionToken $tSec) -ne "abcdef") { throw "Get-TitleSessionToken section 6-hex tag failed" }
        if ((Get-TitleSessionToken "codex [#1a2b3c][@devbox]") -ne "1a2b3c") { throw "Get-TitleSessionToken 6-hex host suffix failed" }
        if ((Get-TitleSessionToken "claude [claude:#DEADBEEF]") -ne "deadbeef") { throw "Get-TitleSessionToken prefixed tag failed" }
        if ((Get-TitleSessionToken "feat/codex-config") -ne "") { throw "Get-TitleSessionToken false positive" }
        if ((Get-TitleSessionToken "old [#11112222] new [#33334444]") -ne "33334444") { throw "Get-TitleSessionToken multi-tag tail failed" }
        if ((Get-TitleSessionToken "pwsh | C:/work/[#12345678]") -ne "") { throw "Get-TitleSessionToken pwsh shell veto failed" }
        if ((Get-TitleSessionToken "[1/2] Administrator: pwsh | C:/work/[#12345678]") -ne "") { throw "Get-TitleSessionToken admin pwsh shell veto failed" }
        if ((Get-TitleSessionToken "PS C:\work\[#12345678]") -ne "") { throw "Get-TitleSessionToken PS drive veto failed" }
        if ((Get-TitleSessionToken "C:\work\[#12345678]") -ne "") { throw "Get-TitleSessionToken bare drive backslash veto failed" }
        if ((Get-TitleSessionToken "C:/work/[#12345678]") -ne "") { throw "Get-TitleSessionToken bare drive slash veto failed" }
        if ((Get-TitleSessionToken "PS ~/work/12345678-1111-4222-8333-444444444444") -ne "") { throw "Get-TitleSessionToken PS tilde path UUID veto failed" }
        if ((Get-TitleSessionToken "[1/2] dev@box:/mnt/12345678-1111-4222-8333-444444444444") -ne "") { throw "Get-TitleSessionToken POSIX path UUID excluded failed" }
        if ((Get-TitleSessionToken "[2/2] root@box:/mnt/12345678-1111-4222-8333-444444444444") -ne "") { throw "Get-TitleSessionToken POSIX path UUID excluded tab2 failed" }
        if ((Get-TitleSessionToken "dev@win:C:\mnt\12345678-1111-4222-8333-444444444444") -ne "") { throw "Get-TitleSessionToken Windows path UUID excluded failed" }
        if ((Get-TitleSessionToken "C:\mnt\12345678-1111-4222-8333-444444444444") -ne "") { throw "Get-TitleSessionToken bare drive UUID excluded failed" }
        if ((Get-TitleSessionToken "~/12345678-1111-4222-8333-444444444444/sub") -ne "") { throw "Get-TitleSessionToken tilde subdir UUID excluded failed" }
        if ((Get-TitleSessionToken "codex 0196abcd-1111-4222-8333-444444444444") -ne "0196abcd-1111-4222-8333-444444444444") { throw "Get-TitleSessionToken standalone codex UUID failed" }
        if ((Get-TitleSessionToken "0196abcd-1111-4222-8333-444444444444 - codex") -ne "0196abcd-1111-4222-8333-444444444444") { throw "Get-TitleSessionToken leading standalone codex UUID failed" }
        if ((Get-TitleSessionToken "dev@box:/mnt/12345678-1111-4222-8333-444444444444 [codex:#a1b2c3d4]") -ne "a1b2c3d4") { throw "Get-TitleSessionToken explicit cli tag with path UUID failed" }
        $ell = [string]([char]0x2026)
        if ((Get-TitleSessionToken "proj | 0196abcd-1111-4222-8...") -ne "0196abcd-1111-4222-8") { throw "Get-TitleSessionToken 20-char trunc UUID failed" }
        if ((Get-TitleSessionToken ("proj | 0196abcd-1111-4222-8333" + $ell)) -ne "0196abcd-1111-4222-8333") { throw "Get-TitleSessionToken 23-char ellipsis trunc UUID failed" }
        if ((Get-TitleSessionToken "proj | 0196abcd-1111-4222-8333-...") -ne "0196abcd-1111-4222-8333") { throw "Get-TitleSessionToken 24-char trailing dash strip failed" }
        if ((Get-TitleSessionToken "proj | 0196abcd-1111-4222-8333-44444...") -ne "0196abcd-1111-4222-8333-44444") { throw "Get-TitleSessionToken 29-char trunc UUID failed" }
        if ((Get-TitleSessionToken "proj | 0196abcd-1111-4222-8333-44444 [@devbox]") -ne "0196abcd-1111-4222-8333-44444") { throw "Get-TitleSessionToken hard trunc UUID before host tag failed" }
        if ((Get-TitleSessionToken "proj | 0196abcd-1111-4222-8333-44444444444...") -ne "0196abcd-1111-4222-8333-44444444444") { throw "Get-TitleSessionToken 35-char trunc UUID failed" }
        if ((Get-TitleSessionToken "proj | 0196abcd-1111-4222-...") -ne "") { throw "Get-TitleSessionToken 19-char short prefix must be rejected" }
        if ((Get-TitleSessionToken "proj | 0196abcd-1111-4222-8333-4444....") -ne "") { throw "Get-TitleSessionToken 4-dot suffix must be rejected" }
        if ((Get-TitleSessionToken "proj | 0196abcd-1111-4222-8333-4444...foo") -ne "") { throw "Get-TitleSessionToken ellipsis word suffix must be rejected" }
        if ((Get-TitleSessionToken "foo-0196abcd-1111-4222-8333-44444...") -ne "") { throw "Get-TitleSessionToken hyphenated prefix must be rejected" }
        if ((Get-TitleSessionToken "ref 11111111-1111-4111-8111-111111111111 | 22222222-2222-4222-8222-22222...") -ne "22222222-2222-4222-8222-22222") { throw "Get-TitleSessionToken rightmost trunc UUID priority failed" }
        if ((Get-TitleSessionCli "proj | my-chat | 0196abcd-1111-4222-8333-44444...") -ne "codex") { throw "Get-TitleSessionCli trunc UUID default codex failed" }
        if (-not (Test-SessionTokensMatch "0196abcd-1111-4222-8333-444444444444" "0196abcd-1111-4222-8333-44444")) { throw "Test-SessionTokensMatch full vs trunc failed" }
        if (-not (Test-SessionTokensMatch "0196abcd-1111-4222-8333" "0196abcd-1111-4222-8333-44444")) { throw "Test-SessionTokensMatch trunc vs trunc failed" }
        if (Test-SessionTokensMatch "a1b2c3d4" "a1b2c3") { throw "Test-SessionTokensMatch must reject 8-hex vs 6-hex" }
        if (Test-SessionTokensMatch "0196abcd" "0196abcd-1111-4222-8333-444444444444") { throw "Test-SessionTokensMatch must reject 8-hex vs full UUID" }
        if (Test-SessionTokensMatch "0196abcd-1111-4222-8333-44444" "0196abcd-1111-4222-8333-55555") { throw "Test-SessionTokensMatch must reject diverging trunc UUIDs" }
        if (-not (Test-SessionTokensEquivalent "f1beb941" "f1beb941-1111-4222-8333-444444444444")) { throw "Test-SessionTokensEquivalent 8-hex vs UUIDv4 failed" }
        if (-not (Test-SessionTokensEquivalent "F1BEB941-1111-4222-9333-444444444444" "f1beb941")) { throw "Test-SessionTokensEquivalent UUIDv4 vs 8-hex failed" }
        if (-not (Test-SessionTokensEquivalent "f1beb941" "f1beb941-1111-4222-a")) { throw "Test-SessionTokensEquivalent 8-hex vs 20-char trunc UUIDv4 failed" }
        if (Test-SessionTokensEquivalent "f1beb941" "f1beb941-1111-4222-5333-444444444444") { throw "Test-SessionTokensEquivalent must reject non-RFC4122 variant 5" }
        if (Test-SessionTokensEquivalent "0196abcd" "0196abcd-1111-7222-8333-444444444444") { throw "Test-SessionTokensEquivalent must reject 8-hex vs UUIDv7" }
        if (Test-SessionTokensEquivalent "f1beb9" "f1beb941-1111-4222-8333-444444444444") { throw "Test-SessionTokensEquivalent must reject 6-hex vs UUIDv4" }
        if ((Get-TitleSessionCli "f1beb941-1111-4222-8333-444444444444" -NoUuidDefault) -ne "") { throw "Get-TitleSessionCli -NoUuidDefault bare UUID failed" }
        if ((Get-TitleSessionCli "agy --conversation=f1beb941-1111-4222-8333-444444444444" -NoUuidDefault) -ne "agy") { throw "Get-TitleSessionCli -NoUuidDefault agy failed" }
        if ((Get-TitleSessionCli "codex f1beb941-1111-4222-8333-444444444444" -NoUuidDefault) -ne "codex") { throw "Get-TitleSessionCli -NoUuidDefault codex failed" }
        if ((Get-NormalizedWindowsShellTitle "pwsh | C:/repoA") -ne "pwsh | c:/repoa") { throw "Get-NormalizedWindowsShellTitle pwsh failed" }
        if ((Get-NormalizedWindowsShellTitle "[1/2] Administrator: pwsh | C:\repoA") -ne "[1/2] pwsh | c:/repoa") { throw "Get-NormalizedWindowsShellTitle admin pwsh failed" }
        if ((Get-NormalizedWindowsShellTitle "[1/2] pwsh | C:\repoA") -eq (Get-NormalizedWindowsShellTitle "[2/2] pwsh | C:\repoA")) { throw "Get-NormalizedWindowsShellTitle distinct tab indices collided" }
        if ((Get-NormalizedWindowsShellTitle "0:0.0 PS C:\repoA") -eq (Get-NormalizedWindowsShellTitle "0:0.1 PS C:\repoA")) { throw "Get-NormalizedWindowsShellTitle distinct tmux pane indices collided" }
        if ((Get-NormalizedWindowsShellTitle "PS C:\repoA") -ne "ps c:/repoa") { throw "Get-NormalizedWindowsShellTitle PS drive failed" }
        if ((Get-NormalizedWindowsShellTitle "pwsh | C:/repoB") -eq (Get-NormalizedWindowsShellTitle "pwsh | C:/repoA")) { throw "Get-NormalizedWindowsShellTitle distinct dirs collided" }
        if ((Get-NormalizedWindowsShellTitle "claude [claude:#DEADBEEF]") -ne "") { throw "Get-NormalizedWindowsShellTitle cli title false positive" }
        $ntBraille1 = ([char]0x280B) + " repo"
        $ntBraille2 = ([char]0x2819) + " repo"
        if ((Get-NormalizedTerminalTitle $ntBraille1) -cne "repo") { throw "Get-NormalizedTerminalTitle braille spinner failed" }
        if ((Get-NormalizedTerminalTitle $ntBraille1) -cne (Get-NormalizedTerminalTitle $ntBraille2)) { throw "Get-NormalizedTerminalTitle braille spinner stability failed" }
        $ntSemi = ([char]0x25D0) + "   build   task  "
        if ((Get-NormalizedTerminalTitle $ntSemi) -cne "build task") { throw "Get-NormalizedTerminalTitle semicircle spinner failed" }
        $ntStar = ([char]0x2733) + " Claude Code"
        $ntMiddot = ([char]0x00B7) + " Claude Code"
        if ((Get-NormalizedTerminalTitle $ntStar) -cne "Claude Code") { throw "Get-NormalizedTerminalTitle star spinner failed" }
        if ((Get-NormalizedTerminalTitle $ntMiddot) -cne "Claude Code") { throw "Get-NormalizedTerminalTitle middot prefix failed" }
        $ntAdmin = "[1/2] Administrator: " + ([char]0x280B) + " repo"
        $ntAdminLead = "Administrator: [1/2] " + ([char]0x280B) + " zsh"
        $ntTab1Spin1 = "[1/2] " + ([char]0x280B) + " zsh"
        $ntTab1Spin2 = "[1/2] " + ([char]0x2819) + " zsh"
        $ntZhAdmin = "1:2* " + ([char]0x7BA1) + ([char]0x7406) + ([char]0x5458) + ": " + ([char]0x25CF) + " repo"
        $ntPlainAdmin = "Administrator: " + ([char]0x280B) + " repo"
        $ntPlainZhAdmin = ([char]0x7BA1) + ([char]0x7406) + ([char]0x5458) + ": " + ([char]0x25CF) + " repo"
        if ((Get-NormalizedTerminalTitle $ntAdmin) -cne "[1/2] repo") { throw "Get-NormalizedTerminalTitle admin tab prefix failed" }
        if ((Get-NormalizedTerminalTitle $ntAdminLead) -cne "[1/2] zsh") { throw "Get-NormalizedTerminalTitle leading admin tab prefix failed" }
        if ((Get-NormalizedTerminalTitle $ntTab1Spin1) -cne "[1/2] zsh") { throw "Get-NormalizedTerminalTitle tab spinner 1 failed" }
        if ((Get-NormalizedTerminalTitle $ntTab1Spin1) -cne (Get-NormalizedTerminalTitle $ntTab1Spin2)) { throw "Get-NormalizedTerminalTitle tab spinner stability failed" }
        if ((Get-NormalizedTerminalTitle "[1/2] zsh") -ceq (Get-NormalizedTerminalTitle "[2/2] zsh")) { throw "Get-NormalizedTerminalTitle distinct tab indices collided" }
        if ((Get-NormalizedTerminalTitle '0:0.0 "bash"') -ceq (Get-NormalizedTerminalTitle '0:0.1 "bash"')) { throw "Get-NormalizedTerminalTitle distinct tmux pane indices collided" }
        if ((Get-NormalizedTerminalTitle $ntZhAdmin) -cne "1:2* repo") { throw "Get-NormalizedTerminalTitle zh admin tmux prefix failed" }
        if ((Get-NormalizedTerminalTitle $ntPlainAdmin) -cne "repo") { throw "Get-NormalizedTerminalTitle plain admin prefix failed" }
        if ((Get-NormalizedTerminalTitle $ntPlainZhAdmin) -cne "repo") { throw "Get-NormalizedTerminalTitle plain zh admin prefix failed" }
        $ntOnlySpin = "  " + ([char]0x280B) + " " + ([char]0x25D1) + " " + ([char]0x2734) + "  "
        if ((Get-NormalizedTerminalTitle $ntOnlySpin) -cne "") { throw "Get-NormalizedTerminalTitle spinner-only failed" }
        if ((Get-NormalizedTerminalTitle ("Administrator: " + ([char]0x280B))) -cne "") { throw "Get-NormalizedTerminalTitle admin spinner-only failed" }
        if ((Get-NormalizedTerminalTitle "   ") -cne "") { throw "Get-NormalizedTerminalTitle whitespace-only failed" }
        $ntBlinkDot = "[ . ] Action Required | proj | title | 01a2a3"
        $ntBlinkBang = "[ ! ] Action Required | proj | title | 01a2a3"
        $ntBlinkTwo = "[ .. ] Action Required | proj | title | 01a2a3"
        $ntBlinkStar = "[ * ] Action Required | proj | title | 01a2a3"
        $ntBlinkMid = "[ " + ([char]0x00B7) + " ] Action Required | proj | title | 01a2a3"
        $ntBlinkBul = "[ " + ([char]0x2022) + " ] Action Required | proj | title | 01a2a3"
        $ntBlinkWant = "Action Required | proj | title | 01a2a3"
        if ((Get-NormalizedTerminalTitle $ntBlinkDot) -cne $ntBlinkWant) { throw "Get-NormalizedTerminalTitle bracket blink dot failed" }
        if ((Get-NormalizedTerminalTitle $ntBlinkDot) -cne (Get-NormalizedTerminalTitle $ntBlinkBang)) { throw "Get-NormalizedTerminalTitle bracket blink stability failed" }
        if ((Get-NormalizedTerminalTitle $ntBlinkTwo) -cne $ntBlinkWant) { throw "Get-NormalizedTerminalTitle bracket blink two dots failed" }
        if ((Get-NormalizedTerminalTitle $ntBlinkStar) -cne $ntBlinkWant) { throw "Get-NormalizedTerminalTitle bracket blink star failed" }
        if ((Get-NormalizedTerminalTitle $ntBlinkMid) -cne $ntBlinkWant) { throw "Get-NormalizedTerminalTitle bracket blink middot failed" }
        if ((Get-NormalizedTerminalTitle $ntBlinkBul) -cne $ntBlinkWant) { throw "Get-NormalizedTerminalTitle bracket blink bullet failed" }
        if ((Get-NormalizedTerminalTitle ("[1/2] [ ! ] " + ([char]0x280B) + " bash")) -cne "[1/2] bash") { throw "Get-NormalizedTerminalTitle tab + bracket blink failed" }
        if ((Get-NormalizedTerminalTitle "[0:1] [ . ] proj") -cne "[0:1] proj") { throw "Get-NormalizedTerminalTitle bracket tmux + blink dot failed" }
        if ((Get-NormalizedTerminalTitle "[0:1] [ ! ] proj") -cne "[0:1] proj") { throw "Get-NormalizedTerminalTitle bracket tmux + blink bang failed" }
        if ((Get-NormalizedTerminalTitle "[0:1.2] [ .. ] proj") -cne "[0:1.2] proj") { throw "Get-NormalizedTerminalTitle bracket tmux pane + blink failed" }
        if ((Get-NormalizedTerminalTitle "[0:1] proj") -ceq (Get-NormalizedTerminalTitle "[0:2] proj")) { throw "Get-NormalizedTerminalTitle distinct bracket tmux indices collided" }
        if ((Get-NormalizedTerminalTitle "[!] prod") -cne "[!] prod") { throw "Get-NormalizedTerminalTitle compact [!] preserved failed" }
        if ((Get-NormalizedTerminalTitle "[!!] prod") -cne "[!!] prod") { throw "Get-NormalizedTerminalTitle compact [!!] preserved failed" }
        if ((Get-NormalizedTerminalTitle "[!*] prod") -cne "[!*] prod") { throw "Get-NormalizedTerminalTitle compact [!*] preserved failed" }
        if ((Get-NormalizedTerminalTitle "[0:1] tmux") -cne "[0:1] tmux") { throw "Get-NormalizedTerminalTitle [0:1] preserved failed" }
        if ((Get-NormalizedTerminalTitle "[main] repo") -cne "[main] repo") { throw "Get-NormalizedTerminalTitle [main] preserved failed" }
        if ((Get-NormalizedTerminalTitle "[ ] repo") -cne "[ ] repo") { throw "Get-NormalizedTerminalTitle empty bracket preserved failed" }
        if ((Get-NormalizedTerminalTitle "[ . ]") -cne "[ . ]") { throw "Get-NormalizedTerminalTitle pure bracket blink preserved failed" }
        if ((Get-NormalizedTerminalTitle ("[ . ] " + ([char]0x280B))) -cne "[ . ]") { throw "Get-NormalizedTerminalTitle blink + braille spinner preserved failed" }
        if ((Get-NormalizedTerminalTitle "[ ! ] *") -cne "[ ! ] *") { throw "Get-NormalizedTerminalTitle blink + star preserved failed" }
        if ((Get-NormalizedTerminalTitle ("[ . ] " + ([char]0x280B) + " repo")) -cne "repo") { throw "Get-NormalizedTerminalTitle blink + braille + repo failed" }
        if ((Get-NormalizedTerminalTitle "[ . ] [1/2]") -cne "[1/2]") { throw "Get-NormalizedTerminalTitle blink + tab index no-dup failed" }
        if ((Get-NormalizedTerminalTitle ("[1/2] [ . ] " + ([char]0x280B))) -cne "[1/2] [ . ]") { throw "Get-NormalizedTerminalTitle tab + blink + spinner preserved failed" }
        $ntFullwidth = "[" + ([char]0xFF11) + "/" + ([char]0xFF12) + "] [ . ] proj"
        if ((Get-NormalizedTerminalTitle $ntFullwidth) -cne $ntFullwidth) { throw "Get-NormalizedTerminalTitle fullwidth digits parity failed" }
        $ntNbspTail = "proj" + ([char]0x00A0)
        $ntIdeogTail = "proj" + ([char]0x3000)
        if (-not (Test-WinPasteTargetMatch 100L 42 "WindowsTerminal" $ntNbspTail 100L 42 "windowsterminal" $true "" $false "" "" $ntNbspTail "" @("windowsterminal"))) { throw "Test-WinPasteTargetMatch trailing NBSP expect_title failed" }
        if (-not (Test-WinPasteTargetMatch 100L 42 "WindowsTerminal" $ntIdeogTail 100L 42 "windowsterminal" $true "" $false "" "" $ntIdeogTail "" @("windowsterminal"))) { throw "Test-WinPasteTargetMatch trailing ideographic space expect_title failed" }
        $protoSample = (@{ type = "reply"; reply = "ping"; seq_id = 1; ok = $true } | ConvertTo-Json -Compress) | ConvertFrom-Json
        if ((-not $protoSample.ok) -or ($protoSample.reply -ne "ping") -or ([int]$protoSample.seq_id -ne 1)) {
            throw "JSON roundtrip check failed"
        }
        if ((Get-TitleHostTag "codex [#a1b2c3d4]") -ne "") { throw "Get-TitleHostTag local empty failed" }
        if ((Get-TitleHostTag "codex [#a1b2c3d4] [@DevBox.]") -ne "devbox") { throw "Get-TitleHostTag single host failed" }
        if ((Get-TitleHostTag "codex [#a1b2c3d4] [@DevBox.] [@devbox]") -ne "devbox") { throw "Get-TitleHostTag duplicate same host failed" }
        if ((Get-TitleHostTag "codex [#a1b2c3d4] [@box1] [@box2]") -ne "__ambiguous__") { throw "Get-TitleHostTag ambiguous multi-host failed" }
        if ((Get-TitleHostTag "codex [@bad host]") -ne "__ambiguous__") { throw "Get-TitleHostTag malformed host failed" }
        if ((Get-TitleHostTag "codex [#a1b2c3d4] [@]") -ne "__ambiguous__") { throw "Get-TitleHostTag empty host failed" }
        if ((Get-TitleHostTag "codex [#a1b2c3d4] [@devbox") -ne "__ambiguous__") { throw "Get-TitleHostTag unclosed host failed" }
        if ((Get-TitleHostTag "codex [#a1b2c3d4] [@devbox] [@trunc") -ne "__ambiguous__") { throw "Get-TitleHostTag trailing unclosed host failed" }
        if ((Get-TitleSessionCli "codex [#a1b2c3d4]") -ne "codex") { throw "Get-TitleSessionCli codex failed" }
        if ((Get-TitleSessionCli "agy [#a1b2c3d4]") -ne "agy") { throw "Get-TitleSessionCli agy failed" }
        if ((Get-TitleSessionCli "antigravity - repo [#a1b2c3d4]") -ne "agy") { throw "Get-TitleSessionCli antigravity failed" }
        if ((Get-TitleSessionCli "Claude Code [#a1b2c3d4]") -ne "claude") { throw "Get-TitleSessionCli claude code failed" }
        if ((Get-TitleSessionCli "repo [#a1b2c3d4]") -ne "") { throw "Get-TitleSessionCli untyped hash failed" }
        if ((Get-TitleSessionCli "0196abcd-1111-4222-8333-444444444444") -ne "codex") { throw "Get-TitleSessionCli bare uuid default failed" }
        if ((Get-ClipFailReason 0L 0 "clipboard_open_failed") -ne "clipboard_open_failed") { throw "Get-ClipFailReason open_failed preservation failed" }
        if ((Get-ClipFailReason 0L 0 "clipboard_set_failed") -ne "clipboard_failed") { throw "Get-ClipFailReason set_failed fallback failed" }
        $scExpiredTick = [System.Diagnostics.Stopwatch]::GetTimestamp() - [System.Diagnostics.Stopwatch]::Frequency
        if ((Get-ClipFailReason $scExpiredTick 100 "clipboard_open_failed") -ne "paste_deadline_exceeded") { throw "Get-ClipFailReason deadline precedence failed" }
        $scAllowed = @("windowsterminal")
        if (-not (Test-WinPasteTargetMatch 100L 42 "WindowsTerminal" "codex [#a1b2c3d4] [@devbox]" 100L 42 "windowsterminal" $true "a1b2c3d4" $true "devbox" "" "" "" $scAllowed $true "codex")) {
            throw "Test-WinPasteTargetMatch valid remote token failed"
        }
        if (Test-WinPasteTargetMatch 100L 99 "WindowsTerminal" "codex [#a1b2c3d4] [@devbox]" 100L 42 "windowsterminal" $true "a1b2c3d4" $true "devbox" "" "" "" $scAllowed $true "codex") {
            throw "Test-WinPasteTargetMatch expect_pid guard failed"
        }
        if (Test-WinPasteTargetMatch 100L 42 "WindowsTerminal" "codex [#a1b2c3d4] [@otherbox]" 100L 42 "windowsterminal" $true "a1b2c3d4" $true "devbox" "" "" "" $scAllowed $true "codex") {
            throw "Test-WinPasteTargetMatch expect_host_tag mismatch guard failed"
        }
        if (Test-WinPasteTargetMatch 100L 42 "WindowsTerminal" "codex [#a1b2c3d4] [@devbox]" 100L 42 "windowsterminal" $true "a1b2c3d4" $true "" "" "" "" $scAllowed $true "codex") {
            throw "Test-WinPasteTargetMatch local vs remote host_tag guard failed"
        }
        if (Test-WinPasteTargetMatch 100L 42 "WindowsTerminal" "agy [#a1b2c3d4]" 100L 42 "windowsterminal" $true "a1b2c3d4" $true "" "" "" "" $scAllowed $true "codex") {
            throw "Test-WinPasteTargetMatch cross-CLI guard failed"
        }
        if (Test-WinPasteTargetMatch 100L 42 "WindowsTerminal" "codex [#a1b2c3d4]" 100L 42 "windowsterminal" $true "a1b2c3d4" $true "__ambiguous__" "" "" "" $scAllowed $true "codex") {
            throw "Test-WinPasteTargetMatch ambiguous host vs local guard failed"
        }
        if (Test-WinPasteTargetMatch 100L 42 "WindowsTerminal" "codex [#a1b2c3d4] [@]" 100L 42 "windowsterminal" $true "a1b2c3d4" $true "" "" "" "" $scAllowed $true "codex") {
            throw "Test-WinPasteTargetMatch empty host vs local guard failed"
        }
        if (Test-WinPasteTargetMatch 100L 42 "WindowsTerminal" "codex [#a1b2c3d4] [@devbox" 100L 42 "windowsterminal" $true "a1b2c3d4" $true "" "" "" "" $scAllowed $true "codex") {
            throw "Test-WinPasteTargetMatch unclosed host vs local guard failed"
        }
        if (Test-WinPasteTargetMatch 100L 42 "WindowsTerminal" "codex [#a1b2c3d4] [@devbox] [@trunc" 100L 42 "windowsterminal" $true "a1b2c3d4" $true "devbox" "" "" "" $scAllowed $true "codex") {
            throw "Test-WinPasteTargetMatch trailing unclosed host vs remote guard failed"
        }
        if (-not (Test-WinPasteTargetMatch 100L 42 "WindowsTerminal" "[ ! ] Action Required | proj | chat | 0196abcd-1111-4222-8333-44444..." 100L 42 "windowsterminal" $true "0196abcd-1111-4222-8333-444444444444" $true "" "" "" "" $scAllowed $true "codex")) {
            throw "Test-WinPasteTargetMatch Action Required truncated UUID transition failed"
        }
        if (-not (Test-WinPasteTargetMatch 100L 42 "WindowsTerminal" "proj | chat | 0196abcd-1111-4222-8333-444444444444" 100L 42 "windowsterminal" $true "0196abcd-1111-4222-8333-44444" $true "" "" "" "" $scAllowed $true "codex")) {
            throw "Test-WinPasteTargetMatch truncated-to-full UUID transition failed"
        }
        if (Test-WinPasteTargetMatch 100L 42 "WindowsTerminal" "codex [#a1b2c3]" 100L 42 "windowsterminal" $true "a1b2c3d4" $true "" "" "" "" $scAllowed $true "codex") {
            throw "Test-WinPasteTargetMatch must reject 8-hex vs 6-hex"
        }
        if (-not (Test-WinPasteTargetMatch 100L 42 "WindowsTerminal" "agy --conversation=f1beb941-1111-4222-8333-444444444444" 100L 42 "windowsterminal" $true "f1beb941" $true "" "" "" "" $scAllowed $true "agy")) {
            throw "Test-WinPasteTargetMatch agy 8-hex -> agy UUIDv4 failed"
        }
        if (-not (Test-WinPasteTargetMatch 100L 42 "WindowsTerminal" "f1beb941-1111-4222-8333-444444444444" 100L 42 "windowsterminal" $true "f1beb941" $true "" "" "" "" $scAllowed $true "agy")) {
            throw "Test-WinPasteTargetMatch agy 8-hex -> bare UUIDv4 failed"
        }
        if (Test-WinPasteTargetMatch 100L 42 "WindowsTerminal" "codex f1beb941-1111-4222-8333-444444444444" 100L 42 "windowsterminal" $true "f1beb941" $true "" "" "" "" $scAllowed $true "agy") {
            throw "Test-WinPasteTargetMatch must reject agy 8-hex -> explicit codex UUIDv4"
        }
        if (Test-WinPasteTargetMatch 100L 42 "WindowsTerminal" "claude --resume f1beb941-1111-4222-8333-444444444444" 100L 42 "windowsterminal" $true "f1beb941" $true "" "" "" "" $scAllowed $true "agy") {
            throw "Test-WinPasteTargetMatch must reject agy 8-hex -> explicit claude UUIDv4"
        }
        if (Test-WinPasteTargetMatch 100L 42 "WindowsTerminal" "codex 0196abcd-1111-7222-8333-444444444444" 100L 42 "windowsterminal" $true "0196abcd" $true "" "" "" "" $scAllowed $true "codex") {
            throw "Test-WinPasteTargetMatch must reject 8-hex -> UUIDv7"
        }
        if (-not (Test-WinPasteTargetMatch 100L 42 "WindowsTerminal" "agy [#f1beb941] - repo" 100L 42 "windowsterminal" $true "f1beb941-1111-4222-8333-444444444444" $true "" "" "" "" $scAllowed $false "")) {
            throw "Test-WinPasteTargetMatch bare UUIDv4 -> agy 8-hex reverse failed"
        }
        $realClipOk = $false
        if ($RealClipboard) {
            [VoiceWinShim]::RunRealWin32ClipStoreSelfCheck()
            $realClipOk = $true
        }
        Write-JsonLine @{ ok = $true; mode = "self-check"; ps_version = $PSVersionTable.PSVersion.ToString(); clr_version = $PSVersionTable.CLRVersion.ToString(); cache_hit = [bool]$csCacheHit; hud_layout_cases = [int]$hudLayoutCases; hotkey_fsm_checks = [int]$hotkeyFsmChecks; real_clipboard_ok = [bool]$realClipOk }
        exit 0
    } catch {
        [Console]::Error.WriteLine("win_shim self-check failed: " + [string]$_.Exception.Message)
        exit 1
    }
}
if ($Mode -eq "clip-self-check") {
    [VoiceWinShim]::RunClipStateSelfCheck()
    Write-JsonLine @{ ok = $true; mode = "clip-self-check" }
    exit 0
}
if ($Mode -eq "probe") {
    $hwnd = 0L; $fgPid = 0; $proc = ""; $title = ""; [VoiceWinShim]::QueryForeground([ref]$hwnd, [ref]$fgPid, [ref]$proc, [ref]$title)
    $wasapiState = ""; $wasapiOk = [VoiceWinShim]::ProbeDefaultWasapiCapture([ref]$wasapiState)
    Write-JsonLine @{ ok = $true; ps_version = $PSVersionTable.PSVersion.ToString(); wasapi_ok = [bool]$wasapiOk; wasapi_state = [string]$wasapiState; wave_in_devs = [VoiceWinShim]::waveInGetNumDevs(); hwnd = $hwnd; pid = $fgPid; process = $proc; title = $title; ui_culture = [VoiceWinShim]::GetHostUiCulture(); dpi = [VoiceWinShim]::GetTargetDpi([IntPtr]$hwnd) }
    exit 0
}

try {
    $targetVk = [VoiceWinShim]::ResolveKeyName($Hotkey)
} catch {
    Write-JsonLine @{ ok = $false; error = [string]$_.Exception.Message }
    exit 1
}
$isPtt = ($TriggerMode -eq "ptt" -or $TriggerMode -eq "push_to_talk")
$AllowedTerminals = @("windowsterminal", "openconsole", "mintty", "wezterm", "wezterm-gui", "alacritty", "ghostty", "conhost", "putty", "tabby", "hyper", "kitty", "rio", "warp")
if (-not [string]::IsNullOrWhiteSpace($AllowedTerminalsCsv)) {
    $AllowedTerminals = @($AllowedTerminalsCsv.Split(',') | ForEach-Object { $_.Trim().ToLowerInvariant() } | Where-Object { $_ -ne "" })
}
$bridgeReady = $false
try {
    if ($Mode -eq "key-test") {
        [VoiceWinShim]::StartHook($targetVk, $isPtt, $TapMaxMs, $DebounceMs, $true, ($Seconds * 1000), $HoldCancelMs, $HoldHintMs)
        Write-JsonLine @{ event = "key_test_ready"; hotkey = $Hotkey; target_vk = ("0x{0:X2}" -f $targetVk); mode = $TriggerMode; seconds = $Seconds; tap_max_ms = $TapMaxMs; hold_cancel_ms = $HoldCancelMs; hold_hint_ms = $HoldHintMs }
        $bridgeReady = $true
        while ([VoiceWinShim]::PumpOnce()) {
            $ev = New-Object ShimEvent
            while ([VoiceWinShim]::EvtQueue.TryDequeue([ref]$ev)) {
                $kname = try { ([System.Windows.Forms.Keys][int]$ev.Vk).ToString() } catch { "VK_$($ev.Vk)" }
                if ($ev.Kind -eq "hold_cancel") {
                    Write-JsonLine @{ event = $ev.Kind; hold_ms = [int]$ev.HoldMs; vk = ("0x{0:X2}" -f $ev.Vk); key_name = $kname; scan = $ev.Scan; extended = $ev.Extended; is_down = $ev.IsDown; tainted = $ev.Tainted }
                } else {
                    Write-JsonLine @{ event = $ev.Kind; vk = ("0x{0:X2}" -f $ev.Vk); key_name = $kname; scan = $ev.Scan; extended = $ev.Extended; is_down = $ev.IsDown; tainted = $ev.Tainted }
                }
            }
        }
        exit 0
    }
    if ($Transport -eq "tcp") {
        [VoiceWinShim]::ConnectTcpTransport($Port)
        $script:UseTcpTransport = $true
        [VoiceWinShim]::StartHook($targetVk, $isPtt, $TapMaxMs, $DebounceMs, $false, 0, $HoldCancelMs, $HoldHintMs)
        [VoiceWinShim]::StartTcpTransportReaders()
    } else {
        [VoiceWinShim]::StartHook($targetVk, $isPtt, $TapMaxMs, $DebounceMs, $false, 0, $HoldCancelMs, $HoldHintMs)
        [VoiceWinShim]::StartStdinReader()
    }
    Write-JsonLine @{ event = "ready"; target_vk = ("0x{0:X2}" -f $targetVk); mode = $TriggerMode; wave_in_devs = [VoiceWinShim]::waveInGetNumDevs(); ui_culture = [VoiceWinShim]::GetHostUiCulture(); caps = @("deferred_paste") }
    $bridgeReady = $true
    function Complete-PendingRecStart {
        $pSeq = 0; $pOk = $false; $pErr = ""; $pReopen = 0
        if ([VoiceWinShim]::TryCompletePendingStart([ref]$pSeq, [ref]$pOk, [ref]$pErr, [ref]$pReopen)) {
            $recReply = @{ type = "reply"; reply = "rec_start"; seq_id = $pSeq; ok = [bool]$pOk; rec_error = [string]$pErr }
            if ($pReopen -gt 0) { $recReply.startup_reopen_count = [int]$pReopen }
            Write-JsonLine $recReply
        }
    }
    :bridgeLoop while ([VoiceWinShim]::PumpOnce()) {
        try {
            Complete-PendingRecStart
        } catch { }
        try {
            $ev = New-Object ShimEvent
            while ([VoiceWinShim]::EvtQueue.TryDequeue([ref]$ev)) {
                if ($ev.Kind -eq "rec_lost") {
                    Write-JsonLine @{ event = "rec_lost"; reason = [string]$ev.Reason; rec_gen = [long]$ev.RecGen }
                } elseif ($ev.Kind -eq "rec_recovered") {
                    Write-JsonLine @{ event = "rec_recovered"; gap_ms = [int]$ev.GapMs; rec_gen = [long]$ev.RecGen }
                } elseif ($ev.Kind -eq "rec_silent") {
                    Write-JsonLine @{ event = "rec_silent"; reason = [string]$ev.Reason; rec_gen = [long]$ev.RecGen }
                } elseif ($ev.Kind -eq "rec_audio_active") {
                    Write-JsonLine @{ event = "rec_audio_active"; rec_gen = [long]$ev.RecGen }
                } elseif ($ev.Kind -eq "rec_max_duration") {
                    Write-JsonLine @{ event = "rec_max_duration"; rec_gen = [long]$ev.RecGen }
                } elseif ($ev.Kind -eq "hold_cancel") {
                    Write-JsonLine @{ event = "hold_cancel"; hold_ms = [int]$ev.HoldMs; hwnd = $ev.Hwnd; pid = [int]$ev.Pid; process = $ev.Process; title = $ev.Title; ts_ms = $ev.TsMs }
                } elseif ($ev.Kind -eq "power_resume") {
                    Write-JsonLine @{ event = "power_resume"; ts_ms = $ev.TsMs }
                } elseif ($ev.Kind -eq "session_inactive") {
                    Write-JsonLine @{ event = "session_inactive"; ts_ms = $ev.TsMs }
                } else {
                    Write-JsonLine @{ event = $ev.Kind; hwnd = $ev.Hwnd; pid = [int]$ev.Pid; process = $ev.Process; title = $ev.Title; ts_ms = $ev.TsMs }
                }
            }
        } catch { }
        $cmdItem = $null
        while ([VoiceWinShim]::CmdQueue.TryDequeue([ref]$cmdItem)) {
            $rawCmd = if ($null -ne $cmdItem) { [string]$cmdItem.Line } else { $null }
            $cmdEnqueuedTick = if ($null -ne $cmdItem) { [long]$cmdItem.EnqueuedTick } else { [System.Diagnostics.Stopwatch]::GetTimestamp() }
            if ([string]::IsNullOrWhiteSpace($rawCmd)) { continue }
            $seq = 0; $op = "unknown"
            try {
                $cmdObj = $rawCmd | ConvertFrom-Json; $op = [string]$cmdObj.cmd; $seq = if ($null -ne $cmdObj.seq_id) { [int]$cmdObj.seq_id } else { 0 }
                if ($op -eq "ping") {
                    $pingReply = @{ type = "reply"; reply = "ping"; seq_id = $seq; ok = $true; wave_in_devs = [VoiceWinShim]::waveInGetNumDevs() }
                    if ($null -ne $cmdObj.echo_b64) { $pingReply.echo_b64 = [string]$cmdObj.echo_b64 }
                    Write-JsonLine $pingReply
                }
                elseif ($op -eq "fg_window") { $h = 0L; $pidOut = 0; $p = ""; $t = ""; [VoiceWinShim]::QueryForeground([ref]$h, [ref]$pidOut, [ref]$p, [ref]$t); Write-JsonLine @{ type = "reply"; reply = "fg_window"; seq_id = $seq; ok = $true; hwnd = $h; pid = $pidOut; process = $p; title = $t } }
                elseif ($op -eq "deferred_probe") {
                    $wantList = New-Object 'System.Collections.Generic.List[long]'
                    if ($null -ne $cmdObj.want_hwnds) {
                        foreach ($wh in @($cmdObj.want_hwnds)) {
                            if ($null -ne $wh) {
                                $whVal = [long]$wh
                                if ($whVal -gt 0L) { $wantList.Add($whVal) }
                            }
                        }
                    }
                    $wantArr = if ($wantList.Count -gt 0) { $wantList.ToArray() } else { $null }
                    $dh = 0L; $dpid = 0; $dt = ""
                    [VoiceWinShim]::QueryDeferredProbe($wantArr, [ref]$dh, [ref]$dpid, [ref]$dt)
                    Write-JsonLine @{
                        type = "reply"; reply = "deferred_probe"; seq_id = $seq; ok = $true
                        hwnd = $dh; app_pid = $dpid; title = $dt
                        clipboard_seq = [int64][VoiceWinShim]::GetClipboardSeq()
                        current_fallback_id = [int64][VoiceWinShim]::GetActiveFallbackId()
                        consumed_fallback_ids = [object[]]@([VoiceWinShim]::GetConsumedFallbackIdsSnapshot())
                        restore_pending = [bool][VoiceWinShim]::IsClipRestorePending()
                        mouse_buttons_down = [bool][VoiceWinShim]::IsAnyMouseButtonDown()
                        modifiers_down = [bool][VoiceWinShim]::IsAnyPasteBlockingKeyDown()
                        key_down_count = [int64][VoiceWinShim]::PhysicalKeyDownCount
                        key_count_available = $true
                        paste_shortcut_seq = [int64][VoiceWinShim]::PasteShortcutSeq
                    }
                }
                elseif ($op -eq "key_state") { Write-JsonLine @{ type = "reply"; reply = "key_state"; seq_id = $seq; ok = $true; hotkey_held = [bool][VoiceWinShim]::IsAnyPasteBlockingKeyDown() } }
                elseif ($op -eq "beep") { Invoke-Tone ([string]$cmdObj.kind); Write-JsonLine @{ type = "reply"; reply = "beep"; seq_id = $seq; ok = $true } }
                elseif ($op -eq "hud") {
                    $dms = if ($null -ne $cmdObj.duration_ms) { [int]$cmdObj.duration_ms } else { 0 }
                    $maxDur = if ($null -ne $cmdObj.max_duration_sec) { [int]$cmdObj.max_duration_sec } else { 0 }
                    $warnRem = if ($null -ne $cmdObj.warn_remain_sec) { [int]$cmdObj.warn_remain_sec } else { 0 }
                    $lyr = if ($null -ne $cmdObj.layer) { [string]$cmdObj.layer } else { "" }
                    $clrMain = if ($null -ne $cmdObj.clear_main) { [bool]$cmdObj.clear_main } else { $null }
                    $clrToast = if ($null -ne $cmdObj.clear_toast) { [bool]$cmdObj.clear_toast } else { $null }
                    $bgCnt = if ($null -ne $cmdObj.bg_count) { [int]$cmdObj.bg_count } else { 0 }
                    [VoiceWinShim]::UpdateHud([string]$cmdObj.state, [string]$cmdObj.text, $dms, [string]$cmdObj.position, $maxDur, $warnRem, $lyr, $clrMain, $clrToast, $bgCnt)
                    Write-JsonLine @{ type = "reply"; reply = "hud"; seq_id = $seq; ok = $true }
                } elseif ($op -eq "hud_level") {
                    $lvl = if ($null -ne $cmdObj.level) { [float]$cmdObj.level } else { 0.0 }
                    [VoiceWinShim]::SetExternalAudioLevel($lvl)
                    if ($seq -gt 0) { Write-JsonLine @{ type = "reply"; reply = "hud_level"; seq_id = $seq; ok = $true } }
                } elseif ($op -eq "paste") {
                    $pasteDeadlineMs = if ($null -ne $cmdObj.deadline_ms) { [int]$cmdObj.deadline_ms } else { 0 }
                    if ($pasteDeadlineMs -gt 0 -and [VoiceWinShim]::IsDeadlineExceeded($cmdEnqueuedTick, $pasteDeadlineMs)) {
                        Write-JsonLine @{ type = "reply"; reply = "paste"; seq_id = $seq; ok = $true; pasted = $false; clipboard = $false; reason = "paste_deadline_exceeded"; fg_process = "" }
                    } else {
                        $txt = [string]$cmdObj.text
                        $forceClipOnly = if ($null -ne $cmdObj.force_clipboard_only) { [bool]$cmdObj.force_clipboard_only } else { $false }
                        $noFallbackWrite = if ($null -ne $cmdObj.no_fallback_write) { [bool]$cmdObj.no_fallback_write } else { $false }
                        $clearAfterFbId = if ($null -ne $cmdObj.clear_after_paste_if_fallback_id -and [int64]$cmdObj.clear_after_paste_if_fallback_id -gt 0L) { [uint32]([int64]$cmdObj.clear_after_paste_if_fallback_id) } else { [uint32]0 }
                        $hasExpKeyDown = ($null -ne $cmdObj.expected_key_down_count)
                        $expKeyDown = if ($hasExpKeyDown) { [long]$cmdObj.expected_key_down_count } else { 0L }
                        $hasExpPasteSeq = ($null -ne $cmdObj.expected_paste_shortcut_seq)
                        $expPasteSeq = if ($hasExpPasteSeq) { [long]$cmdObj.expected_paste_shortcut_seq } else { 0L }
                        $suppressBeep = if ($null -ne $cmdObj.suppress_beep) { [bool]$cmdObj.suppress_beep } else { $false }
                        $expectTerm = if ($null -ne $cmdObj.expect_terminal) { [bool]$cmdObj.expect_terminal } else { $true }
                        $expectProc = if ($null -ne $cmdObj.expect_process) { ([string]$cmdObj.expect_process -replace '\.exe$','').Trim().ToLowerInvariant() } else { "" }
                        $expectPid = if ($null -ne $cmdObj.expect_pid) { [int]$cmdObj.expect_pid } else { 0 }
                        $expectTok = if ($null -ne $cmdObj.expect_session_token) { ([string]$cmdObj.expect_session_token).Trim().ToLowerInvariant() } else { "" }
                        $hasExpectHostTag = ($null -ne $cmdObj.expect_host_tag)
                        $expectHostTag = if ($hasExpectHostTag) { ([string]$cmdObj.expect_host_tag).Trim().ToLowerInvariant().TrimEnd('.') } else { "" }
                        $hasExpectCli = ($null -ne $cmdObj.expect_cli)
                        $expectCli = if ($hasExpectCli) { ([string]$cmdObj.expect_cli).Trim().ToLowerInvariant() } else { "" }
                        $asciiWs = [char[]]@(0x20, 0x09, 0x0D, 0x0A, 0x0B, 0x0C)
                        $expectShell = if ($null -ne $cmdObj.expect_shell_title) { ([string]$cmdObj.expect_shell_title).Trim($asciiWs).ToLowerInvariant() } else { "" }
                        $expectTitle = if ($null -ne $cmdObj.expect_title) { ([string]$cmdObj.expect_title).Trim($asciiWs) } else { "" }
                        $expectDesktopTitle = if ($null -ne $cmdObj.expect_desktop_title) { ([string]$cmdObj.expect_desktop_title).Trim($asciiWs) } else { "" }
                        $pasteChord = if ($null -ne $cmdObj.paste_chord -and ([string]$cmdObj.paste_chord).Length -gt 0) { [string]$cmdObj.paste_chord } else { "ctrl_v" }
                        $thwnd = if ($null -ne $cmdObj.target_hwnd) { [long]$cmdObj.target_hwnd } else { 0L }
                        $h = 0L; $hPid = 0; $p = ""; $t = ""; [VoiceWinShim]::QueryForeground([ref]$h, [ref]$hPid, [ref]$p, [ref]$t)
                        $winMatch = Test-WinPasteTargetMatch $h $hPid $p $t $thwnd $expectPid $expectProc $expectTerm $expectTok $hasExpectHostTag $expectHostTag $expectShell $expectTitle $expectDesktopTitle $AllowedTerminals $hasExpectCli $expectCli
                        if ($winMatch -and (-not $forceClipOnly)) {
                            $preGateReason = ""
                            if ([VoiceWinShim]::IsAnyPasteBlockingKeyDown()) {
                                $preGateReason = if ($noFallbackWrite) { "input_held" } else { "hotkey_held" }
                            } elseif ($noFallbackWrite -and [VoiceWinShim]::IsAnyMouseButtonDown()) {
                                $preGateReason = "input_held"
                            } elseif ($noFallbackWrite -and $hasExpPasteSeq -and ([VoiceWinShim]::PasteShortcutSeq -ne $expPasteSeq)) {
                                $preGateReason = "paste_shortcut_activity"
                            } elseif ($noFallbackWrite -and $hasExpKeyDown -and ([VoiceWinShim]::PhysicalKeyDownCount -ne $expKeyDown)) {
                                $preGateReason = "key_activity"
                            }
                            if ($preGateReason -ne "") {
                                Send-PasteFallbackReply $seq $txt $preGateReason $p $cmdEnqueuedTick $pasteDeadlineMs $noFallbackWrite $false $suppressBeep
                            } else {
                                $transRes = Set-ClipboardText $txt $true $cmdEnqueuedTick $pasteDeadlineMs $false $clearAfterFbId $noFallbackWrite
                                if (-not [bool]$transRes.ok) {
                                    Write-JsonLine @{ type = "reply"; reply = "paste"; seq_id = $seq; ok = $true; pasted = $false; clipboard = $false; reason = [string]$transRes.reason; fg_process = $p }
                                } else {
                                    $h2 = 0L; $h2Pid = 0; $p2 = ""; $t2 = ""; [VoiceWinShim]::QueryForeground([ref]$h2, [ref]$h2Pid, [ref]$p2, [ref]$t2)
                                    $winMatch2 = Test-WinPasteTargetMatch $h2 $h2Pid $p2 $t2 $thwnd $expectPid $expectProc $expectTerm $expectTok $hasExpectHostTag $expectHostTag $expectShell $expectTitle $expectDesktopTitle $AllowedTerminals $hasExpectCli $expectCli
                                    $postGateReason = ""
                                    if (-not $winMatch2) {
                                        $postGateReason = "focus_changed"
                                    } elseif ([VoiceWinShim]::IsAnyPasteBlockingKeyDown()) {
                                        $postGateReason = if ($noFallbackWrite) { "input_held" } else { "hotkey_held" }
                                    } elseif ($noFallbackWrite -and [VoiceWinShim]::IsAnyMouseButtonDown()) {
                                        $postGateReason = "input_held"
                                    } elseif ($noFallbackWrite -and $hasExpPasteSeq -and ([VoiceWinShim]::PasteShortcutSeq -ne $expPasteSeq)) {
                                        $postGateReason = "paste_shortcut_activity"
                                    } elseif ($noFallbackWrite -and $hasExpKeyDown -and ([VoiceWinShim]::PhysicalKeyDownCount -ne $expKeyDown)) {
                                        $postGateReason = "key_activity"
                                    }
                                    if ($postGateReason -ne "") {
                                        Send-PasteFallbackReply $seq $txt $postGateReason $p2 $cmdEnqueuedTick $pasteDeadlineMs $noFallbackWrite $true $suppressBeep
                                    } elseif ($pasteDeadlineMs -gt 0 -and [VoiceWinShim]::IsDeadlineExceeded($cmdEnqueuedTick, $pasteDeadlineMs)) {
                                        [VoiceWinShim]::FlushPendingClipRestore()
                                        Write-JsonLine @{ type = "reply"; reply = "paste"; seq_id = $seq; ok = $true; pasted = $false; clipboard = $false; reason = "paste_deadline_exceeded"; fg_process = $p2 }
                                    } elseif (-not [VoiceWinShim]::IsCurrentTransientClipOwned()) {
                                        [VoiceWinShim]::CancelPendingClipRestore()
                                        Write-JsonLine @{ type = "reply"; reply = "paste"; seq_id = $seq; ok = $true; pasted = $false; clipboard = $false; reason = "clipboard_changed"; fg_process = $p2 }
                                    } else {
                                        $sentCount = [uint32]0; $expectedCount = [uint32]0; $sendErr = 0
                                        $sent = [VoiceWinShim]::SendPasteChord($pasteChord, [ref]$sentCount, [ref]$expectedCount, [ref]$sendErr)
                                        if ($sent) {
                                            if ($clearAfterFbId -gt 0) { [void][VoiceWinShim]::PromotePendingRestoreToClearOnly($clearAfterFbId) }
                                            [VoiceWinShim]::ArmPendingClipRestore()
                                            Write-JsonLine @{ type = "reply"; reply = "paste"; seq_id = $seq; ok = $true; pasted = $true; clipboard = $true; reason = "ok"; fg_process = $p2 }
                                        } else {
                                            $sendReason = [VoiceWinShim]::ClassifySendInputResult($sentCount, $expectedCount)
                                            $sendExtra = @{ send_input_sent = [int]$sentCount; send_input_expected = [int]$expectedCount; send_input_err = [int]$sendErr }
                                            Send-PasteFallbackReply $seq $txt $sendReason $p2 $cmdEnqueuedTick $pasteDeadlineMs $noFallbackWrite $true $suppressBeep $sendExtra
                                        }
                                    }
                                }
                            }
                        } else {
                            Send-PasteFallbackReply $seq $txt "focus_changed" $p $cmdEnqueuedTick $pasteDeadlineMs $noFallbackWrite $false $suppressBeep
                        }
                    }
                } elseif ($op -eq "rec_start") {
                    $loopback = if ($null -ne $cmdObj.loopback) { [bool]$cmdObj.loopback } else { $false }
                    $recGen = if ($null -ne $cmdObj.rec_gen) { [long]$cmdObj.rec_gen } else { 0L }
                    $silPeak = if ($null -ne $cmdObj.silence_peak_threshold) { [int]$cmdObj.silence_peak_threshold } elseif ($null -ne $cmdObj.floor_dbfs) { [VoiceWinShim]::ComputeSilencePeakThreshold([double]$cmdObj.floor_dbfs) } else { 104 }
                    $maxDurSec = if ($null -ne $cmdObj.max_duration_sec) { [double]$cmdObj.max_duration_sec } else { 0.0 }
                    $abortedPrev = $false; $abortedSeq = 0; $abortedErr = ""
                    [VoiceWinShim]::BeginStartRecording($loopback, $recGen, $seq, $silPeak, $maxDurSec, [ref]$abortedPrev, [ref]$abortedSeq, [ref]$abortedErr)
                    if ($abortedPrev) {
                        Write-JsonLine @{ type = "reply"; reply = "rec_start"; seq_id = $abortedSeq; ok = $false; rec_error = [string]$abortedErr }
                    }
                    Complete-PendingRecStart
                } elseif ($op -eq "rec_stop") {
                    $recGen = if ($null -ne $cmdObj.rec_gen) { [long]$cmdObj.rec_gen } else { 0L }
                    $discard = ($null -ne $cmdObj.discard -and [bool]$cmdObj.discard)
                    if ($discard) {
                        $abortedSeq = 0; $abortedErr = ""
                        if ([VoiceWinShim]::AbortPendingStartIfMatching($recGen, [ref]$abortedSeq, [ref]$abortedErr)) {
                            Write-JsonLine @{ type = "reply"; reply = "rec_start"; seq_id = $abortedSeq; ok = $false; rec_error = [string]$abortedErr }
                        }
                        [VoiceWinShim]::CancelRecording($recGen)
                        Write-JsonLine @{ type = "reply"; reply = "rec_stop"; seq_id = $seq; ok = $false; rec_gen = $recGen; pcm_bytes = 0; wav_b64 = ""; rec_error = "" }
                    } else {
                        Complete-PendingRecStart
                        $abortedSeq = 0; $abortedErr = ""
                        if ([VoiceWinShim]::AbortPendingStartIfMatching($recGen, [ref]$abortedSeq, [ref]$abortedErr)) {
                            Write-JsonLine @{ type = "reply"; reply = "rec_start"; seq_id = $abortedSeq; ok = $false; rec_error = [string]$abortedErr }
                        }
                        $pcmBytes = 0; $recErr = ""; $wavBytes = [VoiceWinShim]::StopRecording($recGen, [ref]$pcmBytes, [ref]$recErr, $true)
                        $b64 = if ($wavBytes -and $wavBytes.Length -gt 0) { [Convert]::ToBase64String($wavBytes) } else { "" }
                        $wavBytes = $null
                        $okStop = ($b64.Length -gt 0)
                        Write-JsonLine @{ type = "reply"; reply = "rec_stop"; seq_id = $seq; ok = $okStop; rec_gen = $recGen; pcm_bytes = $pcmBytes; wav_b64 = $b64; rec_error = [string]$recErr }
                        $b64 = $null
                    }
                } elseif ($op -eq "rec_release" -or $op -eq "rec_ack") {
                    $recGen = if ($null -ne $cmdObj.rec_gen) { [long]$cmdObj.rec_gen } else { 0L }
                    [VoiceWinShim]::ReleaseStoppedRecording($recGen)
                    if ($seq -gt 0) { Write-JsonLine @{ type = "reply"; reply = $op; seq_id = $seq; ok = $true; rec_gen = $recGen } }
                } elseif ($op -eq "rec_cancel") {
                    $recGen = if ($null -ne $cmdObj.rec_gen) { [long]$cmdObj.rec_gen } else { 0L }
                    $abortedSeq = 0; $abortedErr = ""
                    if ([VoiceWinShim]::AbortPendingStartIfMatching($recGen, [ref]$abortedSeq, [ref]$abortedErr)) {
                        Write-JsonLine @{ type = "reply"; reply = "rec_start"; seq_id = $abortedSeq; ok = $false; rec_error = [string]$abortedErr }
                    }
                    [VoiceWinShim]::CancelRecording($recGen)
                    Write-JsonLine @{ type = "reply"; reply = "rec_cancel"; seq_id = $seq; ok = $true; rec_gen = $recGen }
                } elseif ($op -eq "quit") {
                    $abortedSeq = 0; $abortedErr = ""
                    if ([VoiceWinShim]::AbortPendingStartIfMatching(0L, [ref]$abortedSeq, [ref]$abortedErr)) {
                        Write-JsonLine @{ type = "reply"; reply = "rec_start"; seq_id = $abortedSeq; ok = $false; rec_error = [string]$abortedErr }
                    }
                    break bridgeLoop
                }
                else { Write-JsonLine @{ type = "reply"; reply = $op; seq_id = $seq; ok = $false; error = "unknown_cmd:$op" } }
            } catch {
                if ($seq -gt 0 -or $op -ne "hud_level") { Write-JsonLine @{ type = "reply"; reply = $op; seq_id = $seq; ok = $false; error = [string]$_.Exception.Message } }
            }
        }
        try {
            Complete-PendingRecStart
        } catch { }
    }
} catch {
    if (-not $bridgeReady) {
        Write-JsonLine @{ ok = $false; error = [string]$_.Exception.Message }
    }
    exit 1
} finally {
    [VoiceWinShim]::StopHook()
}
