# Zero-UAC installer for agent-voice-input on native Windows (PowerShell 5.1+).
# Uses uv for an isolated Python >= 3.10 tool install (with user-pip fallback);
# never requests elevation (UAC) and never modifies system-wide Machine PATH.
[CmdletBinding()]
param(
    [string]$Version = "",
    [string]$SourceDir = "",
    [switch]$NoService,
    [switch]$SkipDoctor,
    [switch]$DryRun,
    [switch]$Json,
    [switch]$Help
)

$ErrorActionPreference = "Stop"

$PkgName = "agent-voice-input"

function Write-Info([string]$Message) {
    if (-not $Json) {
        Write-Host $Message
    }
}

function Get-UsageText {
    return @"
Usage: install.ps1 [-Version VER] [-SourceDir PATH] [-NoService] [-SkipDoctor] [-DryRun] [-Json] [-Help]

Options:
  -Version VER     Install a specific PyPI version (e.g. 0.26.4).
  -SourceDir PATH  Install from a local repository directory or .whl file.
  -NoService       Skip registering HKCU\...\Run zero-UAC login autostart.
  -SkipDoctor      Skip running post-install 'agent-voice-input doctor --json'.
  -DryRun          Print planned actions without installing or modifying settings.
  -Json            Emit a single structured JSON result to stdout.
  -Help            Show this help message and exit.
"@
}

function Emit-Result([System.Collections.IDictionary]$Payload, [int]$ExitCode) {
    if ($Json) {
        Write-Output ($Payload | ConvertTo-Json -Depth 8)
    }
    exit $ExitCode
}

if ($Help) {
    $usageText = Get-UsageText
    if ($Json) {
        Emit-Result -Payload ([ordered]@{
            ok = $true
            help = $true
            usage = $usageText
        }) -ExitCode 0
    }
    Write-Host $usageText
    exit 0
}

function Protect-RedactedText([string]$Text) {
    if ([string]::IsNullOrEmpty($Text)) {
        return ""
    }
    $clean = [regex]::Replace($Text, '([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s@?#]+)@', '$1[REDACTED]@')
    $clean = [regex]::Replace(
        $clean,
        '([?&#][A-Za-z0-9_.-]*(?:token|sig|signature|key|secret|password|passwd|auth|credential)[A-Za-z0-9_.-]*=)([^&#\s''"]+)',
        '$1[REDACTED]',
        [System.Text.RegularExpressions.RegexOptions]::IgnoreCase
    )
    $clean = [regex]::Replace($clean, '\b(Bearer\s+)[^\s''"]+', '$1[REDACTED]', [System.Text.RegularExpressions.RegexOptions]::IgnoreCase)
    $clean = [regex]::Replace($clean, '\b(?:sk-[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]{12,}|AIza[0-9A-Za-z_-]{16,})\b', '[REDACTED]')
    return $clean
}

function Format-RedactedSourceSpec([string]$Spec) {
    if ([string]::IsNullOrEmpty($Spec)) {
        return ""
    }
    $evaluator = [System.Text.RegularExpressions.MatchEvaluator]{
        param($m)
        $scheme = $m.Groups[1].Value
        $hasUser = $m.Groups[2].Success -and $m.Groups[2].Length -gt 0
        $hostPath = $m.Groups[3].Value
        $hasQuery = $m.Groups[4].Success -and $m.Groups[4].Length -gt 0
        $out = $scheme
        if ($hasUser) {
            $out += "[REDACTED]@"
        }
        $out += $hostPath
        if ($hasQuery) {
            $out += "?[REDACTED]"
        }
        return $out
    }
    $clean = [regex]::Replace(
        $Spec,
        '([a-zA-Z][a-zA-Z0-9+.-]*://)(?:([^/\s@?#]+)@)?([^\s?#''"]+)(\?[^#\s''"]*)?(#[^\s''"]*)?',
        $evaluator
    )
    return Protect-RedactedText $clean
}

function Quote-PsLiteral([string]$Value) {
    if ($null -eq $Value) {
        return "''"
    }
    return "'" + ($Value -replace "'", "''") + "'"
}

function Invoke-NativeCapture {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string[]]$Arguments = @(),
        [int]$TimeoutSec = 60
    )
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $proc = $null
    try {
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $FilePath
        $escapedArgs = @()
        foreach ($arg in $Arguments) {
            if ($null -eq $arg) {
                $escapedArgs += '""'
            } elseif ($arg -match '[\s"]') {
                $escaped = $arg -replace '(\\*)"', '$1$1\"'
                $escaped = $escaped -replace '(\\+)$', '$1$1'
                $escapedArgs += ('"' + $escaped + '"')
            } elseif ($arg.Length -eq 0) {
                $escapedArgs += '""'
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
        $timeoutMs = [Math]::Max(1000, $TimeoutSec * 1000)
        if (-not $proc.WaitForExit($timeoutMs)) {
            try { $proc.Kill() } catch { }
            try { [void]$proc.WaitForExit(2000) } catch { }
            return [ordered]@{
                exit_code = 124
                timed_out = $true
                stdout = ""
                stderr = ("command timed out after " + $TimeoutSec + "s")
            }
        }
        # Flush async stream readers after exit.
        $proc.WaitForExit()
        $stdoutText = if ($outTask.Wait(5000)) { $outTask.Result } else { "" }
        $stderrText = if ($errTask.Wait(5000)) { $errTask.Result } else { "" }
        $exitCode = $proc.ExitCode
        return [ordered]@{
            exit_code = $exitCode
            timed_out = $false
            stdout = $stdoutText
            stderr = $stderrText
        }
    } finally {
        if ($null -ne $proc) {
            try { $proc.Dispose() } catch { }
        }
        $ErrorActionPreference = $prevPref
    }
}

function Find-UvExe {
    $cmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -and (Test-Path -LiteralPath $cmd.Source)) {
        return $cmd.Source
    }
    $candidates = @()
    if (-not [string]::IsNullOrWhiteSpace($env:UV_INSTALL_DIR)) {
        $candidates += (Join-Path $env:UV_INSTALL_DIR "uv.exe")
    }
    if (-not [string]::IsNullOrWhiteSpace($env:USERPROFILE)) {
        $candidates += (Join-Path $env:USERPROFILE ".local\bin\uv.exe")
        $candidates += (Join-Path $env:USERPROFILE ".cargo\bin\uv.exe")
    }
    if (-not [string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
        $candidates += (Join-Path $env:LOCALAPPDATA "uv\uv.exe")
        $candidates += (Join-Path $env:LOCALAPPDATA "Programs\uv\uv.exe")
    }
    foreach ($cand in $candidates) {
        if (-not [string]::IsNullOrWhiteSpace($cand) -and (Test-Path -LiteralPath $cand)) {
            return $cand
        }
    }
    return ""
}

function Find-Python310 {
    $probes = @()
    $pyCmd = Get-Command python -ErrorAction SilentlyContinue
    if ($pyCmd -and $pyCmd.Source) {
        $probes += ,@($pyCmd.Source, @())
    }
    $pyLauncher = Get-Command py -ErrorAction SilentlyContinue
    if ($pyLauncher -and $pyLauncher.Source) {
        $probes += ,@($pyLauncher.Source, @("-3"))
    }
    foreach ($entry in $probes) {
        $exe = $entry[0]
        $prefixArgs = $entry[1]
        try {
            $checkArgs = @()
            $checkArgs += $prefixArgs
            $checkArgs += @("-c", "import sys; print(sys.executable) if sys.version_info >= (3, 10) else sys.exit(1)")
            $res = Invoke-NativeCapture -FilePath $exe -Arguments $checkArgs -TimeoutSec 15
            if ($res.exit_code -eq 0) {
                $resolved = ($res.stdout -split "`r?`n" | Where-Object { $_.Trim() -ne "" } | Select-Object -Last 1)
                if ($resolved -and (Test-Path -LiteralPath $resolved.Trim())) {
                    return $resolved.Trim()
                }
            }
        } catch {
            continue
        }
    }
    return ""
}

function Test-DirInPath([string]$TargetDir) {
    if ([string]::IsNullOrWhiteSpace($TargetDir)) {
        return $false
    }
    $normTarget = $TargetDir.Trim().TrimEnd("\").ToLowerInvariant()
    $pathSources = @($env:PATH)
    try {
        $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
        if (-not [string]::IsNullOrWhiteSpace($userPath)) {
            $pathSources += $userPath
        }
    } catch {
        # Ignore registry read errors
    }
    foreach ($rawPath in $pathSources) {
        if ([string]::IsNullOrWhiteSpace($rawPath)) {
            continue
        }
        foreach ($part in ($rawPath -split ";")) {
            $clean = $part.Trim().Trim('"').TrimEnd("\").ToLowerInvariant()
            if ($clean -and $clean -eq $normTarget) {
                return $true
            }
        }
    }
    return $false
}

function Resolve-AppHome {
    if (-not [string]::IsNullOrWhiteSpace($env:AGENT_VOICE_INPUT_HOME)) {
        return $env:AGENT_VOICE_INPUT_HOME.Trim()
    }
    if (-not [string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
        return (Join-Path $env:LOCALAPPDATA "agent-voice-input")
    }
    if (-not [string]::IsNullOrWhiteSpace($env:USERPROFILE)) {
        return (Join-Path $env:USERPROFILE ".agent-voice-input")
    }
    return ""
}

$result = [ordered]@{
    ok = $false
    dry_run = [bool]$DryRun
    installer = ""
    uv_path = ""
    python_path = ""
    package_spec = ""
    bin_path = ""
    bin_dir = ""
    in_path = $false
    version = ""
    app_home = (Resolve-AppHome)
    service = $null
    doctor_exit_code = $null
    doctor = $null
    warnings = New-Object System.Collections.Generic.List[string]
    next_steps = New-Object System.Collections.Generic.List[string]
    error = ""
}

try {
    # 1. Resolve package spec (keep display value redacted from credentials)
    $installSpec = $PkgName
    if (-not [string]::IsNullOrWhiteSpace($SourceDir)) {
        if (-not (Test-Path -LiteralPath $SourceDir)) {
            throw ("SourceDir not found: " + $SourceDir)
        }
        $installSpec = (Resolve-Path -LiteralPath $SourceDir).Path
    } elseif (-not [string]::IsNullOrWhiteSpace($Version)) {
        $installSpec = ($PkgName + "==" + $Version.Trim())
    } elseif (-not [string]::IsNullOrWhiteSpace($env:AVI_FROM)) {
        $installSpec = $env:AVI_FROM.Trim()
    } elseif (-not [string]::IsNullOrWhiteSpace($env:AVI_VERSION)) {
        $installSpec = ($PkgName + "==" + $env:AVI_VERSION.Trim())
    }
    $displaySpec = Format-RedactedSourceSpec $installSpec
    $result.package_spec = $displaySpec

    # 2. Detect existing uv and Python 3.10+
    $uvBin = Find-UvExe
    $py310 = Find-Python310
    $result.uv_path = $uvBin
    $result.python_path = $py310

    if ($DryRun) {
        $plan = New-Object System.Collections.Generic.List[string]
        if ([string]::IsNullOrWhiteSpace($uvBin)) {
            $plan.Add("Install uv (user-level, zero UAC, UV_NO_MODIFY_PATH=1) from https://astral.sh/uv/install.ps1")
            $result.installer = "uv"
            $plan.Add("uv tool install --upgrade --python >=3.10 " + $displaySpec)
        } else {
            $result.installer = "uv"
            $plan.Add($uvBin + " tool install --upgrade --python >=3.10 " + $displaySpec)
        }
        if (-not $NoService) {
            $plan.Add("agent-voice-input install-service --json")
        }
        if (-not $SkipDoctor) {
            $plan.Add("agent-voice-input doctor --json")
        }
        $result.ok = $true
        $result["planned_steps"] = $plan
        if (-not $Json) {
            Write-Host "[dry-run] Planned steps:"
            foreach ($step in $plan) {
                Write-Host ("  - " + $step)
            }
        }
        Emit-Result -Payload $result -ExitCode 0
    }

    # 3. Ensure uv (user-level, zero UAC) or fall back to Python 3.10+ pip --user
    $usePipFallback = $false
    if ([string]::IsNullOrWhiteSpace($uvBin)) {
        Write-Info "uv not found; installing uv to user directory (zero UAC, no system PATH edits)..."
        $tmpUvScript = Join-Path ([System.IO.Path]::GetTempPath()) ("avi-uv-install-" + [Guid]::NewGuid().ToString("N") + ".ps1")
        $prevNoModify = $env:UV_NO_MODIFY_PATH
        try {
            [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
            Invoke-WebRequest -UseBasicParsing -TimeoutSec 60 -Uri "https://astral.sh/uv/install.ps1" -OutFile $tmpUvScript
            $env:UV_NO_MODIFY_PATH = "1"
            $uvInst = Invoke-NativeCapture -FilePath "powershell.exe" -Arguments @(
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                $tmpUvScript
            ) -TimeoutSec 180
            if ($uvInst.exit_code -ne 0) {
                $uvStderr = Protect-RedactedText $uvInst.stderr.Trim()
                throw ("uv installer exited with code " + $uvInst.exit_code + ": " + $uvStderr)
            }
            $uvBin = Find-UvExe
            $result.uv_path = $uvBin
        } catch {
            $uvErr = Protect-RedactedText $_.Exception.Message
            if (-not [string]::IsNullOrWhiteSpace($py310)) {
                $usePipFallback = $true
                $warnMsg = "uv install unavailable (" + $uvErr + "); falling back to user-level pip with " + $py310
                $result.warnings.Add($warnMsg)
                Write-Info ("WARN: " + $warnMsg)
            } else {
                throw ("Failed to install uv and no Python 3.10+ found. Check network/proxy (HTTPS_PROXY) or install uv/Python 3.10+ first. Detail: " + $uvErr)
            }
        } finally {
            if ($null -eq $prevNoModify) {
                Remove-Item Env:UV_NO_MODIFY_PATH -ErrorAction SilentlyContinue
            } else {
                $env:UV_NO_MODIFY_PATH = $prevNoModify
            }
            Remove-Item -LiteralPath $tmpUvScript -Force -ErrorAction SilentlyContinue
        }
    }

    if ((-not $usePipFallback) -and [string]::IsNullOrWhiteSpace($uvBin)) {
        if (-not [string]::IsNullOrWhiteSpace($py310)) {
            $usePipFallback = $true
            $result.warnings.Add("uv binary not found after install; falling back to user-level pip")
        } else {
            throw "uv binary not found after installation and no Python 3.10+ fallback is available."
        }
    }

    # 4. Install agent-voice-input
    $binDir = ""
    $aviBin = ""
    if (-not $usePipFallback) {
        $result.installer = "uv"
        Write-Info ("Installing " + $displaySpec + " via uv (Python >= 3.10)...")
        $instRes = Invoke-NativeCapture -FilePath $uvBin -Arguments @(
            "tool",
            "install",
            "--upgrade",
            "--python",
            ">=3.10",
            $installSpec
        ) -TimeoutSec 300
        if ($instRes.exit_code -ne 0) {
            $errDetail = Protect-RedactedText (($instRes.stderr + "`n" + $instRes.stdout).Trim())
            throw ("uv tool install failed (rc=" + $instRes.exit_code + "). If PyPI/GitHub is slow, set HTTPS_PROXY or UV_DEFAULT_INDEX and retry. " + $errDetail)
        }
        $dirRes = Invoke-NativeCapture -FilePath $uvBin -Arguments @("tool", "dir", "--bin") -TimeoutSec 15
        if ($dirRes.exit_code -eq 0 -and -not [string]::IsNullOrWhiteSpace($dirRes.stdout)) {
            $binDir = ($dirRes.stdout -split "`r?`n" | Where-Object { $_.Trim() -ne "" } | Select-Object -Last 1).Trim()
        } elseif (-not [string]::IsNullOrWhiteSpace($env:UV_TOOL_BIN_DIR)) {
            $binDir = $env:UV_TOOL_BIN_DIR.Trim()
        } else {
            $binDir = Join-Path $env:USERPROFILE ".local\bin"
        }
        $aviBin = Join-Path $binDir ($PkgName + ".exe")
    } else {
        $result.installer = "pip-user"
        Write-Info ("Installing " + $displaySpec + " via user-level pip (" + $py310 + ")...")
        $pipRes = Invoke-NativeCapture -FilePath $py310 -Arguments @(
            "-m",
            "pip",
            "install",
            "--user",
            "--upgrade",
            $installSpec
        ) -TimeoutSec 300
        if ($pipRes.exit_code -ne 0) {
            $errDetail = Protect-RedactedText (($pipRes.stderr + "`n" + $pipRes.stdout).Trim())
            throw ("pip install --user failed (rc=" + $pipRes.exit_code + "): " + $errDetail)
        }
        $scriptsRes = Invoke-NativeCapture -FilePath $py310 -Arguments @(
            "-c",
            "import sysconfig; print(sysconfig.get_path('scripts', 'nt_user') or '')"
        ) -TimeoutSec 15
        if ($scriptsRes.exit_code -eq 0 -and -not [string]::IsNullOrWhiteSpace($scriptsRes.stdout)) {
            $binDir = ($scriptsRes.stdout -split "`r?`n" | Where-Object { $_.Trim() -ne "" } | Select-Object -Last 1).Trim()
            $aviBin = Join-Path $binDir ($PkgName + ".exe")
        }
    }

    if ([string]::IsNullOrWhiteSpace($aviBin) -or -not (Test-Path -LiteralPath $aviBin)) {
        throw ("Installed CLI executable not found: " + $aviBin)
    }
    $result.bin_dir = $binDir
    $result.bin_path = $aviBin
    $result.in_path = Test-DirInPath $binDir

    $verRes = Invoke-NativeCapture -FilePath $aviBin -Arguments @("--version") -TimeoutSec 15
    if ($verRes.exit_code -ne 0) {
        $verErr = Protect-RedactedText $verRes.stderr.Trim()
        throw ("Installed CLI '--version' failed (rc=" + $verRes.exit_code + "): " + $verErr)
    }
    $result.version = ($verRes.stdout -split "`r?`n" | Where-Object { $_.Trim() -ne "" } | Select-Object -Last 1).Trim()
    Write-Info ("Installed: " + $aviBin + " (" + $result.version + ")")

    # 5. Register zero-UAC HKCU\...\Run autostart unless -NoService
    $serviceFailed = $false
    $serviceErr = ""
    if (-not $NoService) {
        $svcRes = Invoke-NativeCapture -FilePath $aviBin -Arguments @("install-service", "--json") -TimeoutSec 30
        if ($svcRes.exit_code -eq 0 -and -not [string]::IsNullOrWhiteSpace($svcRes.stdout)) {
            try {
                $svcObj = ($svcRes.stdout | ConvertFrom-Json)
                if ($null -ne $svcObj -and ($svcObj.ok -eq $true)) {
                    $result.service = $svcObj
                    Write-Info "Autostart: registered HKCU\Software\Microsoft\Windows\CurrentVersion\Run\AgentVoiceInput (zero UAC)"
                } else {
                    $serviceFailed = $true
                    $serviceErr = "install-service --json reported ok=false"
                    $result.service = [ordered]@{ ok = $false; exit_code = $svcRes.exit_code; error = $serviceErr }
                }
            } catch {
                $serviceFailed = $true
                $serviceErr = "install-service --json returned unparseable output"
                $result.service = [ordered]@{ ok = $false; exit_code = $svcRes.exit_code; error = $serviceErr }
            }
        } else {
            $serviceFailed = $true
            $svcRawErr = Protect-RedactedText (($svcRes.stderr + " " + $svcRes.stdout).Trim())
            $serviceErr = "Failed to register HKCU autostart (rc=" + $svcRes.exit_code + "): " + $svcRawErr
            $result.service = [ordered]@{ ok = $false; exit_code = $svcRes.exit_code; error = $serviceErr }
        }
        if ($serviceFailed) {
            $result.warnings.Add($serviceErr)
            Write-Info ("WARN: " + $serviceErr)
        }
    }

    # 6. Run optional doctor --json (soft check; missing API keys are expected on fresh install)
    if (-not $SkipDoctor) {
        $docRes = Invoke-NativeCapture -FilePath $aviBin -Arguments @("doctor", "--json") -TimeoutSec 200
        $result.doctor_exit_code = $docRes.exit_code
        if (-not [string]::IsNullOrWhiteSpace($docRes.stdout)) {
            try {
                $result.doctor = ($docRes.stdout | ConvertFrom-Json)
            } catch {
                $result.warnings.Add("doctor --json returned non-JSON output")
            }
        }
    }

    # 7. Compose next steps
    $runCmd = if ($result.in_path) { $PkgName } else { "& " + (Quote-PsLiteral $aviBin) }
    $uvUpdateShellCmd = ""
    if ($result.installer -eq "uv") {
        $uvInSessionPath = $null -ne (Get-Command uv -ErrorAction SilentlyContinue)
        $uvRunCmd = if ($uvInSessionPath) {
            "uv"
        } elseif (-not [string]::IsNullOrWhiteSpace($uvBin)) {
            "& " + (Quote-PsLiteral $uvBin)
        } else {
            '& "$env:USERPROFILE\.local\bin\uv.exe"'
        }
        $uvUpdateShellCmd = $uvRunCmd + " tool update-shell"
    }
    $cfgFile = if (-not [string]::IsNullOrWhiteSpace($result.app_home)) { Join-Path $result.app_home "config.toml" } else { "" }
    if (-not $result.in_path) {
        if (-not [string]::IsNullOrWhiteSpace($uvUpdateShellCmd)) {
            $result.next_steps.Add("Add " + $binDir + " to your user PATH (e.g. run: " + $uvUpdateShellCmd + ") and open a new terminal")
        } else {
            $result.next_steps.Add("Add " + $binDir + " to your user PATH and open a new terminal")
        }
    }
    if ($cfgFile -and (Test-Path -LiteralPath $cfgFile)) {
        $result.next_steps.Add($runCmd + " restart")
    } else {
        $result.next_steps.Add($runCmd + " init")
        if (-not [string]::IsNullOrWhiteSpace($result.app_home)) {
            $result.next_steps.Add("Edit " + (Join-Path $result.app_home ".env") + ": uncomment and add 1 Stage 1 ASR API key")
        }
        $result.next_steps.Add("Optional (ChatGPT subscribers): " + $runCmd + " auth login")
        $result.next_steps.Add($runCmd + ' doctor --ping; if ($LASTEXITCODE -eq 0) { ' + $runCmd + ' start }')
    }

    if ($serviceFailed) {
        $result.ok = $false
        $result.error = $serviceErr
        if (-not $Json) {
            [Console]::Error.WriteLine("error: " + $serviceErr)
        }
        Emit-Result -Payload $result -ExitCode 1
    }

    $result.ok = $true
    if (-not $Json) {
        if (-not $result.in_path) {
            Write-Host ""
            Write-Host ("PATH note: " + $binDir + " is not yet in your user PATH.")
            Write-Host ("  Session PATH: `$env:PATH = " + (Quote-PsLiteral ($binDir + ";")) + " + `$env:PATH")
            if (-not [string]::IsNullOrWhiteSpace($uvUpdateShellCmd)) {
                Write-Host ("  Persist user PATH (no UAC): " + $uvUpdateShellCmd)
            }
        }
        Write-Host ""
        Write-Host "Next steps:"
        $idx = 1
        foreach ($step in $result.next_steps) {
            Write-Host ("  " + $idx + ". " + $step)
            $idx += 1
        }
    }
    Emit-Result -Payload $result -ExitCode 0
} catch {
    $result.ok = $false
    $result.error = Protect-RedactedText $_.Exception.Message
    if (-not $Json) {
        [Console]::Error.WriteLine("error: " + $result.error)
    }
    Emit-Result -Payload $result -ExitCode 1
}
