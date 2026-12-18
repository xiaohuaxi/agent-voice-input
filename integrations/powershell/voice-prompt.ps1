# agent-voice-input PowerShell prompt title helper (Windows PowerShell 5.1 & PowerShell 7+)
# Refreshes the terminal OSC 2 title on return to the shell prompt so exited CLI
# session tags (e.g. [#id8] or Codex thread-id UUIDs) do not linger across tabs.
# Safe to dot-source or reload $PROFILE multiple times (including under Set-StrictMode).

# >>> agent-voice-input >>>
$__aviCurPrompt = Get-Item -Path Function:\prompt -ErrorAction SilentlyContinue
if ($null -eq $__aviCurPrompt -or ($__aviCurPrompt.ScriptBlock.ToString() -notmatch '__AviWriteOsc2Title')) {
    if ($null -ne $__aviCurPrompt) {
        $global:__AviOrigPromptFn = $__aviCurPrompt.ScriptBlock
    } else {
        $global:__AviOrigPromptFn = $null
    }
    function global:__AviWriteOsc2Title {
        try {
            if (-not [Environment]::UserInteractive) { return }
            if ([Console]::IsOutputRedirected) { return }
            if ($env:TERM_PROGRAM -eq 'tmux') { return }
            $loc = ''
            $fsLoc = $executionContext.SessionState.Path.CurrentFileSystemLocation
            if ($null -ne $fsLoc -and $fsLoc.ProviderPath) { $loc = [string]$fsLoc.ProviderPath }
            if (-not $loc) {
                $gl = Get-Location -ErrorAction SilentlyContinue
                if ($null -ne $gl -and $gl.ProviderPath) { $loc = [string]$gl.ProviderPath }
            }
            if (-not $loc) { return }
            if ($loc -match '^[/\\]{2}') {
                $title = 'pwsh | \\unc'
            } else {
                $title = 'pwsh | -'
                $clean = $loc.TrimEnd('\', '/')
                if ($clean -match '^[A-Za-z]:$') { $clean = $clean + '\' }
                $homeDir = ''
                if ($env:USERPROFILE) { $homeDir = $env:USERPROFILE.TrimEnd('\', '/') }
                $display = $clean.Replace('\', '/')
                if ($homeDir -and ($clean.ToLowerInvariant() -eq $homeDir.ToLowerInvariant())) {
                    $display = '~'
                } elseif ($homeDir -and $clean.ToLowerInvariant().StartsWith($homeDir.ToLowerInvariant() + '\')) {
                    $rel = $clean.Substring($homeDir.Length + 1).Replace('\', '/')
                    $display = '~/' + $rel
                }
                if ($display.Length -gt 64) {
                    $segs = $display.Split('/')
                    $leaf = $segs[$segs.Length - 1]
                    if ($leaf) { $display = '.../' + $leaf }
                    if ($display.Length -gt 64) { $display = $display.Substring(0, 64) }
                }
                $safeDisplay = [regex]::Replace($display, '[\x00-\x1f\x7f-\x9f]', '')
                if ($safeDisplay) { $title = 'pwsh | ' + $safeDisplay }
            }
            $esc = [char]27
            $bel = [char]7
            [Console]::Out.Write("$esc]2;$title$bel")
        } catch {}
    }
    function global:prompt {
        $__aviPrevOk = $?
        $__aviExitVar = Get-Variable -Scope Global -Name LASTEXITCODE -ErrorAction SilentlyContinue
        $__aviPrevExit = if ($null -ne $__aviExitVar) { $__aviExitVar.Value } else { $null }
        __AviWriteOsc2Title
        $origVar = Get-Variable -Scope Global -Name __AviOrigPromptFn -ErrorAction SilentlyContinue
        if ($null -ne $__aviPrevExit) { $global:LASTEXITCODE = $__aviPrevExit }
        if ($null -ne $origVar -and $null -ne $origVar.Value) {
            if (-not $__aviPrevOk) { Write-Error '' -ErrorAction Ignore }
            & $origVar.Value
        } else {
            $lvl = 0
            $lvlVar = Get-Variable -Name nestedPromptLevel -ErrorAction SilentlyContinue
            if ($null -ne $lvlVar -and $null -ne $lvlVar.Value) { $lvl = [int]$lvlVar.Value }
            "PS $($executionContext.SessionState.Path.CurrentLocation)$('>' * ($lvl + 1)) "
        }
        if ($null -ne $__aviPrevExit) { $global:LASTEXITCODE = $__aviPrevExit }
    }
}
# <<< agent-voice-input <<<
