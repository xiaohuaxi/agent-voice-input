# agent-voice-input managed session-hook
# Windows CLI hook runner (Windows PowerShell 5.1 & PowerShell 7+)
# Invoked via `-File` with zero `$` variables in the outer command line so Git Bash,
# cmd.exe, and PowerShell never expand variables before this script runs.
# Preserves raw UTF-8 stdin bytes (including Chinese/Unicode paths), never loads modules
# from CWD (`python.exe -I -X utf8 -m agent_voice_input._entry`), and always emits exact
# LF-terminated `{}\n` bytes (0x7B 0x7D 0x0A) in `agy` mode.
param(
    [ValidateSet('claude', 'agy', 'auto')]
    [string]$Mode = 'auto'
)

$ErrorActionPreference = 'SilentlyContinue'

function Write-AviAgyEmptyJson {
    try {
        $stdout = [Console]::OpenStandardOutput()
        $bytes = [byte[]](0x7B, 0x7D, 0x0A)
        $stdout.Write($bytes, 0, $bytes.Length)
        $stdout.Flush()
    } catch {}
}

function Resolve-AviExecutable {
    $cmd = Get-Command -Name 'agent-voice-input.exe' -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -ne $cmd -and $cmd.Source -and (Test-Path -LiteralPath $cmd.Source -PathType Leaf)) {
        return [string]$cmd.Source
    }
    $cands = @()
    if ($env:LOCALAPPDATA) {
        $cands += (Join-Path $env:LOCALAPPDATA 'agent-voice-input\bin\agent-voice-input.exe')
    }
    if ($env:USERPROFILE) {
        $cands += (Join-Path $env:USERPROFILE '.local\bin\agent-voice-input.exe')
    }
    foreach ($c in $cands) {
        if ($c -and (Test-Path -LiteralPath $c -PathType Leaf)) {
            return [string]$c
        }
    }
    return ''
}

try {
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $OutputEncoding = $utf8NoBom
    try { [Console]::InputEncoding = $utf8NoBom } catch {}

    $stdinBytes = [byte[]]@()
    try {
        $inStream = [Console]::OpenStandardInput()
        $ms = New-Object System.IO.MemoryStream
        $buf = New-Object byte[] 4096
        $maxStdin = 4194304
        while ($ms.Length -lt $maxStdin) {
            $toRead = [Math]::Min($buf.Length, [int]($maxStdin - $ms.Length))
            $n = $inStream.Read($buf, 0, $toRead)
            if ($n -le 0) { break }
            $ms.Write($buf, 0, $n)
        }
        $stdinBytes = $ms.ToArray()
        $ms.Dispose()
    } catch {
        $stdinBytes = [byte[]]@()
    }

    $exe = Resolve-AviExecutable
    $argsStr = ''
    if ($exe) {
        $argsStr = "session-hook --cli $Mode --quiet"
    } else {
        $pyCmd = Get-Command -Name 'python.exe' -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($null -ne $pyCmd -and $pyCmd.Source -and (Test-Path -LiteralPath $pyCmd.Source -PathType Leaf)) {
            $exe = [string]$pyCmd.Source
            $argsStr = "-I -X utf8 -m agent_voice_input._entry session-hook --cli $Mode --quiet"
        }
    }

    if ($exe) {
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $exe
        $psi.Arguments = $argsStr
        $psi.UseShellExecute = $false
        $psi.RedirectStandardInput = $true
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $psi.CreateNoWindow = $false
        $psi.EnvironmentVariables['PYTHONUTF8'] = '1'
        $psi.EnvironmentVariables['PYTHONIOENCODING'] = 'utf-8'

        $proc = New-Object System.Diagnostics.Process
        $proc.StartInfo = $psi
        if ($proc.Start()) {
            $sw = [System.Diagnostics.Stopwatch]::StartNew()
            $budgetMs = 4000
            $outTask = $proc.StandardOutput.ReadToEndAsync()
            $errTask = $proc.StandardError.ReadToEndAsync()
            $baseIn = $null
            try {
                $baseIn = $proc.StandardInput.BaseStream
                if ($stdinBytes.Length -gt 0) {
                    $writeTask = $baseIn.WriteAsync($stdinBytes, 0, $stdinBytes.Length)
                    $remWrite = [Math]::Max(1, $budgetMs - [int]$sw.ElapsedMilliseconds)
                    if ($writeTask.Wait($remWrite)) {
                        try { $baseIn.Flush() } catch {}
                    } else {
                        try { $proc.Kill() } catch {}
                    }
                }
            } catch {} finally {
                if ($null -ne $baseIn) {
                    try { $baseIn.Close() } catch {}
                }
            }
            $remExit = [Math]::Max(0, $budgetMs - [int]$sw.ElapsedMilliseconds)
            if ($remExit -le 0 -or (-not $proc.WaitForExit($remExit))) {
                try { $proc.Kill() } catch {}
            }
            try { [void]$outTask.Wait(200) } catch {}
            try { [void]$errTask.Wait(200) } catch {}
            $proc.Dispose()
        }
    }
} catch {} finally {
    if ($Mode -eq 'agy') {
        Write-AviAgyEmptyJson
    }
}

exit 0
