"""Safe, idempotent CLI integration manager for Claude Code, Codex CLI, and Antigravity CLI.

Pure Python 3.10+ standard library implementation (depends only on ``.config``).
Preserves dotfiles symlinks by atomically replacing the resolved target file in-place,
writes pre-edit backups under ``<cache_dir>/integrate-backups/<timestamp>/`` (0700/0600),
and edits Codex ``config.toml`` via targeted section-level patching validated by ``parse_toml``.
"""
from __future__ import annotations

import dataclasses, json, os, re, shutil, stat, sys, time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import _os_compat
from ._remote_probe import _is_unc_or_device_path_str
from .config import ConfigError, ensure_secure_dir, expand_user_path, parse_toml, resolve_app_home_dir

CLIS: tuple[str, ...] = ("claude", "codex", "agy")
WINDOWS_CLIS: tuple[str, ...] = ("claude", "codex", "agy", "powershell")
ALL_CLIS: tuple[str, ...] = WINDOWS_CLIS
CLAUDE_HOOK_EVENTS: tuple[str, ...] = ("SessionStart", "UserPromptSubmit", "Stop")
_LEGACY_WINDOWS_CLAUDE_INLINE_HOOK_COMMAND = (
    'powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command '
    '"$raw = [Console]::In.ReadToEnd(); '
    '$b = Get-Command agent-voice-input -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -First 1; '
    'if (-not $b) { foreach ($c in @('
    "(Join-Path $env:LOCALAPPDATA 'agent-voice-input\\bin\\agent-voice-input.exe'), "
    "(Join-Path $env:USERPROFILE '.local\\bin\\agent-voice-input.exe'))) "
    '{ if ($c -and (Test-Path -LiteralPath $c)) { $b = $c; break } } }; '
    'if ($b) { try { $raw | & $b session-hook --cli claude --quiet *> $null } catch {} } '
    'else { $py = Get-Command python.exe -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -First 1; '
    'if ($py) { try { $raw | & $py -m agent_voice_input session-hook --cli claude --quiet *> $null } catch {} } }; '
    'exit 0"'
)
_LEGACY_CLAUDE_HOOK_COMMANDS: frozenset[str] = frozenset(
    {
        (
            'sh -c \'b=$(command -v agent-voice-input 2>/dev/null || true); '
            '[ -x "$b" ] || b="$HOME/.local/bin/agent-voice-input"; '
            '[ -x "$b" ] || b="/opt/homebrew/bin/agent-voice-input"; '
            '[ -x "$b" ] && "$b" session-hook --cli claude --quiet >/dev/null 2>&1 || true\''
        ),
        _LEGACY_WINDOWS_CLAUDE_INLINE_HOOK_COMMAND,
    }
)
CLAUDE_HOOK_COMMAND = (
    'sh -c \'b=$(command -v agent-voice-input 2>/dev/null || true); '
    '[ -x "$b" ] || b="$HOME/.local/bin/agent-voice-input"; '
    '[ -x "$b" ] || b="/opt/homebrew/bin/agent-voice-input"; '
    '[ -x "$b" ] || b="/usr/local/bin/agent-voice-input"; '
    '[ -x "$b" ] && "$b" session-hook --cli claude --quiet >/dev/null 2>&1 || true\''
)
AGY_HOOK_EVENTS: tuple[str, ...] = ("SessionStart", "PreInvocation", "Stop")
AGY_NAMESPACE_KEY = "voice-session-title"
_LEGACY_WINDOWS_AGY_INLINE_HOOK_COMMAND = (
    'powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command '
    '"$raw = [Console]::In.ReadToEnd(); '
    '$b = Get-Command agent-voice-input -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -First 1; '
    'if (-not $b) { foreach ($c in @('
    "(Join-Path $env:LOCALAPPDATA 'agent-voice-input\\bin\\agent-voice-input.exe'), "
    "(Join-Path $env:USERPROFILE '.local\\bin\\agent-voice-input.exe'))) "
    '{ if ($c -and (Test-Path -LiteralPath $c)) { $b = $c; break } } }; '
    'if ($b) { try { $raw | & $b session-hook --cli agy --quiet *> $null } catch {} } '
    'else { $py = Get-Command python.exe -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -First 1; '
    'if ($py) { try { $raw | & $py -m agent_voice_input session-hook --cli agy --quiet *> $null } catch {} } }; '
    "[Console]::Out.WriteLine('{}'); exit 0\""
)
_LEGACY_AGY_HOOK_COMMANDS: frozenset[str] = frozenset(
    {
        (
            'sh -c \'b=$(command -v agent-voice-input 2>/dev/null || true); '
            '[ -x "$b" ] || b="$HOME/.local/bin/agent-voice-input"; '
            '[ -x "$b" ] || b="/opt/homebrew/bin/agent-voice-input"; '
            'if [ -x "$b" ]; then "$b" session-hook --cli agy --quiet >/dev/null 2>&1 || true; fi; printf "{}\\n"\''
        ),
        _LEGACY_WINDOWS_AGY_INLINE_HOOK_COMMAND,
    }
)
AGY_HOOK_COMMAND = (
    'sh -c \'b=$(command -v agent-voice-input 2>/dev/null || true); '
    '[ -x "$b" ] || b="$HOME/.local/bin/agent-voice-input"; '
    '[ -x "$b" ] || b="/opt/homebrew/bin/agent-voice-input"; '
    '[ -x "$b" ] || b="/usr/local/bin/agent-voice-input"; '
    'if [ -x "$b" ]; then "$b" session-hook --cli agy --quiet >/dev/null 2>&1 || true; fi; printf "{}\\n"\''
)
WINDOWS_SESSION_HOOK_MANAGED_HEADER = "# agent-voice-input managed session-hook"
WINDOWS_SESSION_HOOK_SCRIPT = "\n".join(
    [
        WINDOWS_SESSION_HOOK_MANAGED_HEADER,
        "# Windows CLI hook runner (Windows PowerShell 5.1 & PowerShell 7+)",
        "# Invoked via `-File` with zero `$` variables in the outer command line so Git Bash,",
        "# cmd.exe, and PowerShell never expand variables before this script runs.",
        "# Preserves raw UTF-8 stdin bytes (including Chinese/Unicode paths), never loads modules",
        "# from CWD (`python.exe -I -X utf8 -m agent_voice_input._entry`), and always emits exact",
        "# LF-terminated `{}\\n` bytes (0x7B 0x7D 0x0A) in `agy` mode.",
        "param(",
        "    [ValidateSet('claude', 'agy', 'auto')]",
        "    [string]$Mode = 'auto'",
        ")",
        "",
        "$ErrorActionPreference = 'SilentlyContinue'",
        "",
        "function Write-AviAgyEmptyJson {",
        "    try {",
        "        $stdout = [Console]::OpenStandardOutput()",
        "        $bytes = [byte[]](0x7B, 0x7D, 0x0A)",
        "        $stdout.Write($bytes, 0, $bytes.Length)",
        "        $stdout.Flush()",
        "    } catch {}",
        "}",
        "",
        "function Resolve-AviExecutable {",
        "    $cmd = Get-Command -Name 'agent-voice-input.exe' -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1",
        "    if ($null -ne $cmd -and $cmd.Source -and (Test-Path -LiteralPath $cmd.Source -PathType Leaf)) {",
        "        return [string]$cmd.Source",
        "    }",
        "    $cands = @()",
        "    if ($env:LOCALAPPDATA) {",
        "        $cands += (Join-Path $env:LOCALAPPDATA 'agent-voice-input\\bin\\agent-voice-input.exe')",
        "    }",
        "    if ($env:USERPROFILE) {",
        "        $cands += (Join-Path $env:USERPROFILE '.local\\bin\\agent-voice-input.exe')",
        "    }",
        "    foreach ($c in $cands) {",
        "        if ($c -and (Test-Path -LiteralPath $c -PathType Leaf)) {",
        "            return [string]$c",
        "        }",
        "    }",
        "    return ''",
        "}",
        "",
        "try {",
        "    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)",
        "    $OutputEncoding = $utf8NoBom",
        "    try { [Console]::InputEncoding = $utf8NoBom } catch {}",
        "",
        "    $stdinBytes = [byte[]]@()",
        "    try {",
        "        $inStream = [Console]::OpenStandardInput()",
        "        $ms = New-Object System.IO.MemoryStream",
        "        $buf = New-Object byte[] 4096",
        "        $maxStdin = 4194304",
        "        while ($ms.Length -lt $maxStdin) {",
        "            $toRead = [Math]::Min($buf.Length, [int]($maxStdin - $ms.Length))",
        "            $n = $inStream.Read($buf, 0, $toRead)",
        "            if ($n -le 0) { break }",
        "            $ms.Write($buf, 0, $n)",
        "        }",
        "        $stdinBytes = $ms.ToArray()",
        "        $ms.Dispose()",
        "    } catch {",
        "        $stdinBytes = [byte[]]@()",
        "    }",
        "",
        "    $exe = Resolve-AviExecutable",
        "    $argsStr = ''",
        "    if ($exe) {",
        '        $argsStr = "session-hook --cli $Mode --quiet"',
        "    } else {",
        "        $pyCmd = Get-Command -Name 'python.exe' -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1",
        "        if ($null -ne $pyCmd -and $pyCmd.Source -and (Test-Path -LiteralPath $pyCmd.Source -PathType Leaf)) {",
        "            $exe = [string]$pyCmd.Source",
        '            $argsStr = "-I -X utf8 -m agent_voice_input._entry session-hook --cli $Mode --quiet"',
        "        }",
        "    }",
        "",
        "    if ($exe) {",
        "        $psi = New-Object System.Diagnostics.ProcessStartInfo",
        "        $psi.FileName = $exe",
        "        $psi.Arguments = $argsStr",
        "        $psi.UseShellExecute = $false",
        "        $psi.RedirectStandardInput = $true",
        "        $psi.RedirectStandardOutput = $true",
        "        $psi.RedirectStandardError = $true",
        "        $psi.CreateNoWindow = $false",
        "        $psi.EnvironmentVariables['PYTHONUTF8'] = '1'",
        "        $psi.EnvironmentVariables['PYTHONIOENCODING'] = 'utf-8'",
        "",
        "        $proc = New-Object System.Diagnostics.Process",
        "        $proc.StartInfo = $psi",
        "        if ($proc.Start()) {",
        "            $sw = [System.Diagnostics.Stopwatch]::StartNew()",
        "            $budgetMs = 4000",
        "            $outTask = $proc.StandardOutput.ReadToEndAsync()",
        "            $errTask = $proc.StandardError.ReadToEndAsync()",
        "            $baseIn = $null",
        "            try {",
        "                $baseIn = $proc.StandardInput.BaseStream",
        "                if ($stdinBytes.Length -gt 0) {",
        "                    $writeTask = $baseIn.WriteAsync($stdinBytes, 0, $stdinBytes.Length)",
        "                    $remWrite = [Math]::Max(1, $budgetMs - [int]$sw.ElapsedMilliseconds)",
        "                    if ($writeTask.Wait($remWrite)) {",
        "                        try { $baseIn.Flush() } catch {}",
        "                    } else {",
        "                        try { $proc.Kill() } catch {}",
        "                    }",
        "                }",
        "            } catch {} finally {",
        "                if ($null -ne $baseIn) {",
        "                    try { $baseIn.Close() } catch {}",
        "                }",
        "            }",
        "            $remExit = [Math]::Max(0, $budgetMs - [int]$sw.ElapsedMilliseconds)",
        "            if ($remExit -le 0 -or (-not $proc.WaitForExit($remExit))) {",
        "                try { $proc.Kill() } catch {}",
        "            }",
        "            try { [void]$outTask.Wait(200) } catch {}",
        "            try { [void]$errTask.Wait(200) } catch {}",
        "            $proc.Dispose()",
        "        }",
        "    }",
        "} catch {} finally {",
        "    if ($Mode -eq 'agy') {",
        "        Write-AviAgyEmptyJson",
        "    }",
        "}",
        "",
        "exit 0",
        "",
    ]
)
_WINDOWS_HOOK_FILE_CMD_RE = re.compile(
    r'^powershell(?:\.exe)?\s+-NoProfile\s+-NonInteractive(?:\s+-InputFormat\s+None)?\s+-ExecutionPolicy\s+Bypass\s+'
    r'-File\s+"(?P<path>[^"\r\n$;|`&<>()]+)"\s+'
    r'-Mode\s+(?:claude|agy|auto)$',
    re.IGNORECASE,
)
_MANAGED_WINDOWS_HOOK_FILE_RE = re.compile(
    r'^powershell(?:\.exe)?\s+-NoProfile\s+-NonInteractive(?:\s+-InputFormat\s+None)?\s+-ExecutionPolicy\s+Bypass\s+'
    r'-File\s+"[^"\r\n$;|`&<>()]*[/\\]\.?agent-voice-input[/\\]hooks[/\\]session-hook\.ps1"\s+'
    r'-Mode\s+(?:claude|agy|auto)$',
    re.IGNORECASE,
)
_MANAGED_EXACT_COMMANDS: frozenset[str] = frozenset(
    {
        CLAUDE_HOOK_COMMAND,
        AGY_HOOK_COMMAND,
        *_LEGACY_CLAUDE_HOOK_COMMANDS,
        *_LEGACY_AGY_HOOK_COMMANDS,
    }
)

PS_PROFILE_BEGIN_MARKER = "# >>> agent-voice-input >>>"
PS_PROFILE_END_MARKER = "# <<< agent-voice-input <<<"
PS_PROFILE_MANAGED_BLOCK = "\n".join(
    [
        PS_PROFILE_BEGIN_MARKER,
        "$__aviCurPrompt = Get-Item -Path Function:\\prompt -ErrorAction SilentlyContinue",
        "if ($null -eq $__aviCurPrompt -or ($__aviCurPrompt.ScriptBlock.ToString() -notmatch '__AviWriteOsc2Title')) {",
        "    if ($null -ne $__aviCurPrompt) {",
        "        $global:__AviOrigPromptFn = $__aviCurPrompt.ScriptBlock",
        "    } else {",
        "        $global:__AviOrigPromptFn = $null",
        "    }",
        "    function global:__AviWriteOsc2Title {",
        "        try {",
        "            if (-not [Environment]::UserInteractive) { return }",
        "            if ([Console]::IsOutputRedirected) { return }",
        "            if ($env:TERM_PROGRAM -eq 'tmux') { return }",
        "            $loc = ''",
        "            $fsLoc = $executionContext.SessionState.Path.CurrentFileSystemLocation",
        "            if ($null -ne $fsLoc -and $fsLoc.ProviderPath) { $loc = [string]$fsLoc.ProviderPath }",
        "            if (-not $loc) {",
        "                $gl = Get-Location -ErrorAction SilentlyContinue",
        "                if ($null -ne $gl -and $gl.ProviderPath) { $loc = [string]$gl.ProviderPath }",
        "            }",
        "            if (-not $loc) { return }",
        "            if ($loc -match '^[/\\\\]{2}') {",
        "                $title = 'pwsh | \\\\unc'",
        "            } else {",
        "                $title = 'pwsh | -'",
        "                $clean = $loc.TrimEnd('\\', '/')",
        "                if ($clean -match '^[A-Za-z]:$') { $clean = $clean + '\\' }",
        "                $homeDir = ''",
        "                if ($env:USERPROFILE) { $homeDir = $env:USERPROFILE.TrimEnd('\\', '/') }",
        "                $display = $clean.Replace('\\', '/')",
        "                if ($homeDir -and ($clean.ToLowerInvariant() -eq $homeDir.ToLowerInvariant())) {",
        "                    $display = '~'",
        "                } elseif ($homeDir -and $clean.ToLowerInvariant().StartsWith($homeDir.ToLowerInvariant() + '\\')) {",
        "                    $rel = $clean.Substring($homeDir.Length + 1).Replace('\\', '/')",
        "                    $display = '~/' + $rel",
        "                }",
        "                if ($display.Length -gt 64) {",
        "                    $segs = $display.Split('/')",
        "                    $leaf = $segs[$segs.Length - 1]",
        "                    if ($leaf) { $display = '.../' + $leaf }",
        "                    if ($display.Length -gt 64) { $display = $display.Substring(0, 64) }",
        "                }",
        "                $safeDisplay = [regex]::Replace($display, '[\\x00-\\x1f\\x7f-\\x9f]', '')",
        "                if ($safeDisplay) { $title = 'pwsh | ' + $safeDisplay }",
        "            }",
        "            $esc = [char]27",
        "            $bel = [char]7",
        '            [Console]::Out.Write("$esc]2;$title$bel")',
        "        } catch {}",
        "    }",
        "    function global:prompt {",
        "        $__aviPrevOk = $?",
        "        $__aviExitVar = Get-Variable -Scope Global -Name LASTEXITCODE -ErrorAction SilentlyContinue",
        "        $__aviPrevExit = if ($null -ne $__aviExitVar) { $__aviExitVar.Value } else { $null }",
        "        __AviWriteOsc2Title",
        "        $origVar = Get-Variable -Scope Global -Name __AviOrigPromptFn -ErrorAction SilentlyContinue",
        "        if ($null -ne $__aviPrevExit) { $global:LASTEXITCODE = $__aviPrevExit }",
        "        if ($null -ne $origVar -and $null -ne $origVar.Value) {",
        "            if (-not $__aviPrevOk) { Write-Error '' -ErrorAction Ignore }",
        "            & $origVar.Value",
        "        } else {",
        "            $lvl = 0",
        "            $lvlVar = Get-Variable -Name nestedPromptLevel -ErrorAction SilentlyContinue",
        "            if ($null -ne $lvlVar -and $null -ne $lvlVar.Value) { $lvl = [int]$lvlVar.Value }",
        "            \"PS $($executionContext.SessionState.Path.CurrentLocation)$('>' * ($lvl + 1)) \"",
        "        }",
        "        if ($null -ne $__aviPrevExit) { $global:LASTEXITCODE = $__aviPrevExit }",
        "    }",
        "}",
        PS_PROFILE_END_MARKER,
    ]
)
_STANDALONE_SESSION_HOOK_RE = re.compile(
    r'^(?:(?:"[^"\n;|&`$()]+"|\'[^\'\n;|&`$()]+\'|[^\s;|&`$()"\']+)/)?'
    r'(?:"[^"\n;|&`$()]*/agent-voice-input"|\'[^\'\n;|&`$()]*/agent-voice-input\'|agent-voice-input)'
    r'\s+session-hook'
    r'(?:\s+(?:--cli(?:=|\s+)(?:auto|claude|agy|gemini)|--quiet))*'
    r'(?:\s*(?:>/dev/null|2>/dev/null|2>&1))*'
    r'(?:\s*\|\|\s*true)?$'
)
CODEX_THREAD_ID_TOKEN = "thread-id"
CODEX_DEFAULT_TERMINAL_TITLE: tuple[str, ...] = ("spinner", "project-name", "thread-title", CODEX_THREAD_ID_TOKEN)
_CODEX_DEFAULT_LINE = 'terminal_title = ["spinner", "project-name", "thread-title", "thread-id"]'

_KNOWN_HOOK_EVENTS: frozenset[str] = frozenset(
    {
        "SessionStart", "SessionEnd", "UserPromptSubmit", "PreInvocation", "PostInvocation",
        "PreToolUse", "PostToolUse", "PostToolUseFailure", "PermissionRequest", "Notification",
        "Stop", "SubagentStart", "SubagentStop", "PreCompact", "BeforeAgent", "AfterAgent",
        "BeforeModel", "AfterModel", "BeforeTool", "AfterTool", "BeforeToolSelection", "PreCompress",
    }
)
_TOML_TUI_HEADER_RE = re.compile(r"^\s*\[\s*tui\s*\]\s*(?:#.*)?$")
_TOML_ANY_HEADER_RE = re.compile(r"^\s*\[")
_TOML_TITLE_RE = re.compile(r"^(\s*terminal_title\s*=\s*)(.*)$")


@dataclass(frozen=True)
class IntegrationStatus:
    cli: str
    installed: bool
    configured: bool
    config_path: str
    resolved_path: str
    is_symlink: bool
    necessity: str
    note: str
    detected_via: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass(frozen=True)
class IntegrationAction:
    cli: str
    action: str
    config_path: str
    resolved_path: str
    is_symlink: bool
    backup_path: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def _norm_win_hook_path_key(raw_path: str | Path) -> str:
    s = str(raw_path).strip().replace("\\", "/")
    while "//" in s and not s.startswith("//"):
        s = s.replace("//", "/")
    return s.rstrip("/").casefold()


def _is_managed_windows_hook_file_cmd(cmd: str, *, managed_script_path: Path | None = None) -> bool:
    if _MANAGED_WINDOWS_HOOK_FILE_RE.match(cmd):
        return True
    if managed_script_path is not None:
        m = _WINDOWS_HOOK_FILE_CMD_RE.match(cmd)
        if m and _norm_win_hook_path_key(m.group("path")) == _norm_win_hook_path_key(managed_script_path):
            return True
    return False


def _is_managed_voice_hook(val: Any, *, managed_script_path: Path | None = None) -> bool:
    """Match only standalone managed ``agent-voice-input`` hook commands (never chained user commands)."""
    if not isinstance(val, str):
        return False
    cmd = val.strip()
    if not cmd:
        return False
    if cmd in _MANAGED_EXACT_COMMANDS:
        return True
    if "\n" in cmd or "\r" in cmd:
        return False
    if _is_managed_windows_hook_file_cmd(cmd, managed_script_path=managed_script_path):
        return True
    return bool(_STANDALONE_SESSION_HOOK_RE.match(cmd))


def _is_managed_windows_hook_script_bytes(raw: bytes) -> bool:
    if not raw:
        return False
    try:
        first_line = raw.splitlines()[0].decode("ascii").strip()
    except (IndexError, UnicodeDecodeError):
        return False
    return first_line == WINDOWS_SESSION_HOOK_MANAGED_HEADER or first_line.startswith(
        "# agent-voice-input managed Windows CLI hook runner"
    )


def _windows_hook_script_path(
    home: Path, env: Mapping[str, str] | None, *, home_explicit: bool
) -> Path:
    if home_explicit and env is None:
        app_home = home / ".agent-voice-input"
    else:
        src_env = os.environ if env is None else env
        resolved = resolve_app_home_dir(src_env)
        app_home = resolved if resolved is not None else (home / ".agent-voice-input")
    return app_home / "hooks" / "session-hook.ps1"


def _build_windows_hook_command(script_path: Path, mode: str) -> tuple[str | None, str]:
    raw_str = str(script_path)
    if _is_unc_or_device_path_str(raw_str):
        return None, f"refusing UNC/device Windows hook script path: {script_path}"
    norm_path = raw_str.replace("\\", "/")
    if any(ch in norm_path for ch in ('"', "$", "`", "\r", "\n", ";", "|", "&", "<", ">", "(", ")")):
        return None, f"unsafe characters in Windows hook script path: {script_path}"
    cmd = (
        "powershell.exe -NoProfile -NonInteractive -InputFormat None -ExecutionPolicy Bypass "
        f'-File "{norm_path}" -Mode {mode}'
    )
    return cmd, ""


def _ensure_windows_hook_script(script_path: Path) -> None:
    if _is_unc_or_device_path_str(str(script_path)):
        raise ConfigError(f"refusing UNC/device Windows hook script path: {script_path}")
    ensure_secure_dir(script_path.parent.parent)
    ensure_secure_dir(script_path.parent)
    real, is_link, exists, err = _resolve_target_file(script_path, for_write=True, allow_symlink=False)
    if err:
        raise ConfigError(err)
    if is_link:
        raise ConfigError(f"refusing symlink/reparse Windows hook script: {script_path}")
    desired = WINDOWS_SESSION_HOOK_SCRIPT.encode("ascii")
    if exists:
        try:
            current = real.read_bytes()
        except OSError as exc:
            raise ConfigError(f"unreadable existing Windows hook script {real}: {exc}") from exc
        if current == desired:
            return
        if not _is_managed_windows_hook_script_bytes(current):
            raise ConfigError(
                f"refusing to overwrite non-managed Windows hook script {real}: "
                f"missing managed header '{WINDOWS_SESSION_HOOK_MANAGED_HEADER}'"
            )
    _atomic_write_bytes(real, desired, mode=0o600, private_acl=True)


def _cleanup_windows_hook_script_if_unused(
    script_path: Path,
    *,
    home: Path,
    env: Mapping[str, str] | None,
    home_explicit: bool,
) -> None:
    """Best-effort delete managed ``session-hook.ps1`` once both Claude and AGY configs are verified reference-free."""
    if _is_unc_or_device_path_str(str(script_path)):
        return
    for cli in ("claude", "agy"):
        _, primary, legacy_files = _cli_paths(cli, home, env, home_explicit)
        for cfg_path in (primary, *legacy_files):
            real, _, exists, err = _resolve_target_file(cfg_path, for_write=False)
            if err:
                return
            if not exists:
                continue
            parsed, jerr = _read_json_dict(real)
            if parsed is None or jerr:
                return
            if _hook_map_has_voice_hook(
                parsed, managed_script_path=script_path
            ) or _hook_map_has_voice_hook(parsed.get("hooks"), managed_script_path=script_path):
                return
    try:
        lst = os.lstat(script_path)
    except OSError:
        return
    if (
        not _os_compat.is_reparse_link(lst)
        and stat.S_ISREG(lst.st_mode)
        and _os_compat.is_owned_by_current_user(lst, path=script_path)
    ):
        try:
            current = script_path.read_bytes()
        except OSError:
            return
        if not _is_managed_windows_hook_script_bytes(current):
            return
        try:
            script_path.unlink()
        except OSError:
            pass


def _is_any_voice_hook(val: Any, *, managed_script_path: Path | None = None) -> bool:
    if _is_managed_voice_hook(val, managed_script_path=managed_script_path):
        return True
    return isinstance(val, str) and (
        ("agent-voice-input" in val and "session-hook" in val) or "voice-title.sh" in val
    )


def _event_entries_have_voice_hook(
    entries: Any, *, managed_script_path: Path | None = None, managed_only: bool = False
) -> bool:
    if not isinstance(entries, list):
        return False
    matcher = _is_managed_voice_hook if managed_only else _is_any_voice_hook
    for item in entries:
        if not isinstance(item, Mapping):
            continue
        if matcher(item.get("command"), managed_script_path=managed_script_path):
            return True
        nested = item.get("hooks")
        if isinstance(nested, list) and any(
            isinstance(sub, Mapping)
            and matcher(sub.get("command"), managed_script_path=managed_script_path)
            for sub in nested
        ):
            return True
    return False


def _hook_map_has_voice_hook(
    obj: Any, *, managed_script_path: Path | None = None, managed_only: bool = False
) -> bool:
    if not isinstance(obj, Mapping):
        return False
    for key, val in obj.items():
        if key in _KNOWN_HOOK_EVENTS and _event_entries_have_voice_hook(
            val, managed_script_path=managed_script_path, managed_only=managed_only
        ):
            return True
        if isinstance(val, Mapping) and any(
            sk in _KNOWN_HOOK_EVENTS
            and _event_entries_have_voice_hook(
                sv, managed_script_path=managed_script_path, managed_only=managed_only
            )
            for sk, sv in val.items()
        ):
            return True
    return False


def _hook_map_has_event_voice_hook(
    obj: Any, event: str, *, managed_script_path: Path | None = None
) -> bool:
    if not isinstance(obj, Mapping):
        return False
    if _event_entries_have_voice_hook(obj.get(event), managed_script_path=managed_script_path):
        return True
    return any(
        isinstance(val, Mapping)
        and _event_entries_have_voice_hook(val.get(event), managed_script_path=managed_script_path)
        for val in obj.values()
    )


def _agy_has_event_voice_hook(
    data: Mapping[str, Any], event: str, *, managed_script_path: Path | None = None
) -> bool:
    return _hook_map_has_event_voice_hook(
        data, event, managed_script_path=managed_script_path
    ) or _hook_map_has_event_voice_hook(
        data.get("hooks"), event, managed_script_path=managed_script_path
    )


def has_codex_voice_title(parsed_toml: Mapping[str, Any]) -> bool:
    """Return True if parsed Codex ``config.toml`` has ``[tui].terminal_title`` thread-id or legacy ``notify``."""
    if not isinstance(parsed_toml, Mapping):
        return False
    tui = parsed_toml.get("tui")
    if isinstance(tui, Mapping):
        tt = tui.get("terminal_title")
        if isinstance(tt, list) and any(x == CODEX_THREAD_ID_TOKEN for x in tt if isinstance(x, str)):
            return True
    notify = parsed_toml.get("notify")
    if isinstance(notify, str):
        return _is_any_voice_hook(notify) or "agent-voice-input" in notify
    if isinstance(notify, list):
        return any(isinstance(t, str) and (_is_any_voice_hook(t) or "agent-voice-input" in t) for t in notify)
    return False


def _resolve_home(home_dir: str | Path | None, env: Mapping[str, str] | None) -> Path:
    if home_dir is not None:
        return Path(home_dir)
    if env is not None and (raw := _os_compat.resolve_env_home(env)):
        return Path(raw)
    return Path.home()


def _resolve_cache_dir(
    cache_dir: str | Path | None,
    home: Path,
    env: Mapping[str, str] | None,
    *,
    home_explicit: bool = False,
) -> Path:
    if cache_dir is not None:
        return Path(cache_dir)
    src_env = None if (home_explicit and env is None) else (os.environ if env is None else env)
    if src_env is not None:
        return _os_compat.default_cache_dir(
            src_env, expand_fn=lambda p: expand_user_path(p, env=src_env, home_dir=home)
        )
    if not _os_compat.is_wsl_or_posix_host():
        return home / ".agent-voice-input" / "cache"
    return home / ".cache" / "agent-voice-input"


def _detect_platform(platform: str | None, env: Mapping[str, str] | None) -> str:
    if platform is not None:
        low = platform.strip().lower()
        if low in ("darwin", "macos"):
            return "darwin"
        if "wsl" in low:
            return "wsl"
        if low in ("windows", "win32", "win", "nt"):
            return "windows"
        return low or "linux"
    if _os_compat.host_platform_tag(env) == "windows":
        return "windows"
    if sys.platform == "darwin":
        return "darwin"
    src_env = os.environ if env is None else env
    return "wsl" if (src_env.get("WSL_DISTRO_NAME") or src_env.get("WSL_INTEROP")) else sys.platform


def _platform_necessity(plat: str) -> tuple[str, str]:
    if plat == "darwin":
        return (
            "optional",
            "Optional on macOS: Ghostty, Terminal.app, iTerm2, and tmux work without hooks; "
            "useful for other terminals (WezTerm/Kitty/Alacritty/Warp) with same-dir multi-windows.",
        )
    if plat == "windows":
        return (
            "recommended",
            "Recommended on native Windows: terminal routing relies on OSC 2 title fingerprints, "
            "the session registry, and PowerShell $PROFILE prompt titles without ConPTY process scanning.",
        )
    if plat == "wsl":
        return (
            "recommended",
            "Recommended on WSL2 for multiple same-dir Windows Terminal tabs without tmux; inside tmux hooks are optional.",
        )
    return ("optional", "Optional: inside tmux works without hooks; useful for multi-window terminals sharing the same directory.")


def _powershell_profile_targets(
    home: Path, env: Mapping[str, str] | None, home_explicit: bool
) -> tuple[tuple[str, Path], ...]:
    docs = _os_compat.windows_documents_dir(home, env, home_explicit=home_explicit)
    return (
        ("ps5.1", docs / "WindowsPowerShell" / "Microsoft.PowerShell_profile.ps1"),
        ("ps7", docs / "PowerShell" / "Microsoft.PowerShell_profile.ps1"),
    )


def _cli_paths(cli: str, home: Path, env: Mapping[str, str] | None, home_explicit: bool) -> tuple[Path, Path, tuple[Path, ...]]:
    if cli == "claude":
        d = home / ".claude"
        return d, d / "settings.json", ()
    if cli == "codex":
        src_env = None if home_explicit else (os.environ if env is None else env)
        ch = "" if src_env is None else (src_env.get("CODEX_HOME") or "").strip()
        d = expand_user_path(ch, env=src_env, home_dir=home) if ch else (home / ".codex")
        return d, d / "config.toml", ()
    if cli == "powershell":
        profiles = _powershell_profile_targets(home, env, home_explicit)
        primary = profiles[1][1]
        return primary.parent.parent, primary, tuple(p for _, p in profiles)
    d = home / ".gemini"
    return d, d / "config" / "hooks.json", (d / "hooks.json", d / "settings.json")


def _check_safe_ps_profile_ancestors(target: Path, stop_at: Path) -> str:
    """Reject UNC paths or symlink/reparse directories top-down from ``stop_at`` (or root) to ``target.parent``."""
    t_str = str(target)
    if _is_unc_or_device_path_str(t_str):
        return f"refusing UNC/device PowerShell profile path: {target}"
    if ".." in target.parts:
        return f"refusing parent-traversal PowerShell profile path: {target}"
    chain: list[Path] = []
    cur = target.parent
    while len(chain) < 64:
        chain.append(cur)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    else:
        return f"PowerShell profile path too deep: {target}"
    chain.reverse()
    stop_norm = str(stop_at).replace("\\", "/").rstrip("/").lower()
    start_idx = 0
    for idx, anc in enumerate(chain):
        if str(anc).replace("\\", "/").rstrip("/").lower() == stop_norm:
            start_idx = idx
            break
    for anc in chain[start_idx:]:
        c_str = str(anc)
        if _is_unc_or_device_path_str(c_str):
            return f"refusing UNC/device parent directory: {anc}"
        if _os_compat.is_posix_system_symlink_root(c_str):
            continue
        try:
            st = os.lstat(anc)
        except FileNotFoundError:
            # Non-existent directory: descendants cannot exist either; stop without probing children.
            break
        except OSError as exc:
            return f"cannot inspect directory {anc}: {exc}"
        if _os_compat.is_reparse_link(st):
            return f"refusing symlink/reparse parent directory: {anc}"
        if not stat.S_ISDIR(st.st_mode):
            return f"parent path is not a directory: {anc}"
    return ""


def _resolve_target_file(
    target: Path, *, for_write: bool, allow_symlink: bool = True
) -> tuple[Path, bool, bool, str]:
    if _is_unc_or_device_path_str(str(target)):
        return target, False, False, f"refusing UNC/device path: {target}"
    try:
        lst = os.lstat(target)
    except FileNotFoundError:
        return target, False, False, ""
    except OSError as exc:
        return target, False, False, f"cannot inspect {target}: {exc}"
    is_link = _os_compat.is_reparse_link(lst)
    if is_link:
        if not allow_symlink:
            return target, True, True, f"refusing symlink/reparse file: {target}"
        try:
            st, real = os.stat(target), target.resolve(strict=True)
        except FileNotFoundError:
            return target, True, False, f"dangling symlink: {target}"
        except OSError as exc:
            return target, True, False, f"cannot resolve symlink {target}: {exc}"
    else:
        st, real = lst, target
    if not stat.S_ISREG(st.st_mode):
        return real, is_link, True, f"target is not a regular file: {real}"
    if for_write and not _os_compat.is_owned_by_current_user(st, path=real):
        uid_label = (
            f"uid={st.st_uid}"
            if _os_compat.current_posix_uid() is not None
            else "another user"
        )
        return real, is_link, True, f"refusing to modify file owned by {uid_label}: {real}"
    return real, is_link, True, ""


def _backup_existing_file(real_path: Path, *, cli: str, cache_dir: Path) -> Path:
    ensure_secure_dir(cache_dir)
    backups_root = ensure_secure_dir(cache_dir / "integrate-backups")
    stamp_dir = ensure_secure_dir(backups_root / time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()))
    raw_bytes = real_path.read_bytes()
    idx = 0
    while True:
        dst = stamp_dir / (f"{cli}-{real_path.name}" if idx == 0 else f"{cli}-{real_path.name}.{idx}")
        try:
            fd = _os_compat.create_private_exclusive_fd(dst, 0o600)
            break
        except FileExistsError:
            idx += 1
    try:
        with os.fdopen(fd, "wb") as f:
            fd = -1
            f.write(raw_bytes)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            dst.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return dst


def _atomic_write_bytes(
    real_path: Path, raw_bytes: bytes, *, mode: int, private_acl: bool = False
) -> None:
    del private_acl
    real_path.parent.mkdir(parents=True, exist_ok=True)
    _os_compat.atomic_write_private_bytes(
        real_path,
        raw_bytes,
        mode=mode,
        ensure_parent=False,
        dir_sync=False,
    )


def _atomic_write_text(
    real_path: Path, content: str, *, mode: int, private_acl: bool | None = None
) -> None:
    eff_private = (mode == 0o600) if private_acl is None else bool(private_acl)
    _atomic_write_bytes(
        real_path,
        content.encode("utf-8"),
        mode=mode,
        private_acl=eff_private,
    )


def _read_ps_profile_with_encoding(real_path: Path) -> tuple[str | None, str, str]:
    """Read PowerShell profile bytes and detect original encoding (UTF-16LE/BE BOM, UTF-8 BOM, or UTF-8)."""
    try:
        raw = real_path.read_bytes()
    except OSError as exc:
        return None, "utf-8", f"unreadable PowerShell profile {real_path}: {exc}"
    if raw.startswith(b"\xff\xfe"):
        try:
            return raw[2:].decode("utf-16-le"), "utf-16-le-bom", ""
        except UnicodeDecodeError as exc:
            return None, "utf-16-le-bom", f"invalid UTF-16LE PowerShell profile {real_path}: {exc}"
    if raw.startswith(b"\xfe\xff"):
        try:
            return raw[2:].decode("utf-16-be"), "utf-16-be-bom", ""
        except UnicodeDecodeError as exc:
            return None, "utf-16-be-bom", f"invalid UTF-16BE PowerShell profile {real_path}: {exc}"
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return raw[3:].decode("utf-8"), "utf-8-sig", ""
        except UnicodeDecodeError as exc:
            return None, "utf-8-sig", f"invalid UTF-8 PowerShell profile {real_path}: {exc}"
    try:
        return raw.decode("utf-8"), "utf-8", ""
    except UnicodeDecodeError as exc:
        return None, "utf-8", f"unsupported non-UTF-8 encoding in {real_path}: {exc}"


def _encode_ps_profile_text(text: str, enc_tag: str) -> bytes:
    if enc_tag == "utf-16-le-bom":
        return b"\xff\xfe" + text.encode("utf-16-le")
    if enc_tag == "utf-16-be-bom":
        return b"\xfe\xff" + text.encode("utf-16-be")
    if enc_tag == "utf-8-sig":
        return b"\xef\xbb\xbf" + text.encode("utf-8")
    return text.encode("utf-8")


def _ps_profile_has_managed_block(raw_text: str) -> tuple[bool, str]:
    """Return ``(has_block, error_msg)``; malformed single-sided markers return an error."""
    lines = raw_text.splitlines()
    starts = [i for i, ln in enumerate(lines) if ln.strip() == PS_PROFILE_BEGIN_MARKER]
    ends = [i for i, ln in enumerate(lines) if ln.strip() == PS_PROFILE_END_MARKER]
    if not starts and not ends:
        return False, ""
    if len(starts) != 1 or len(ends) != 1 or starts[0] >= ends[0]:
        return False, "malformed agent-voice-input managed block markers in PowerShell profile"
    return True, ""


def _patch_ps_profile_text(
    raw_text: str, *, uninstall: bool, default_nl: str = "\r\n"
) -> tuple[str | None, bool, str]:
    """Idempotently install, upgrade, or uninstall the managed PowerShell prompt block, preserving surrounding bytes verbatim."""
    nl = "\r\n" if "\r\n" in raw_text else ("\n" if "\n" in raw_text else default_nl)
    lines = raw_text.splitlines(keepends=True)
    starts = [i for i, ln in enumerate(lines) if ln.strip() == PS_PROFILE_BEGIN_MARKER]
    ends = [i for i, ln in enumerate(lines) if ln.strip() == PS_PROFILE_END_MARKER]
    if (starts or ends) and (len(starts) != 1 or len(ends) != 1 or starts[0] >= ends[0]):
        return None, False, "malformed agent-voice-input managed block markers in PowerShell profile"

    block_lines = PS_PROFILE_MANAGED_BLOCK.splitlines()
    if uninstall:
        if not starts:
            return raw_text, False, ""
        s_idx, e_idx = starts[0], ends[0]
        before = list(lines[:s_idx])
        after = list(lines[e_idx + 1 :])
        if before:
            if before[-1] in ("\r\n", "\n"):
                before.pop()
            elif not after:
                if before[-1].endswith("\r\n"):
                    before[-1] = before[-1][:-2]
                elif before[-1].endswith("\n"):
                    before[-1] = before[-1][:-1]
        elif after and after[0] in ("\r\n", "\n"):
            after.pop(0)
        return "".join(before) + "".join(after), True, ""

    if starts:
        s_idx, e_idx = starts[0], ends[0]
        current_block = [ln.rstrip("\r\n") for ln in lines[s_idx : e_idx + 1]]
        if current_block == block_lines:
            return raw_text, False, ""
        end_line = lines[e_idx]
        end_nl = "\r\n" if end_line.endswith("\r\n") else ("\n" if end_line.endswith("\n") else "")
        replacement = nl.join(block_lines) + (end_nl or (nl if e_idx + 1 < len(lines) else nl))
        return "".join(lines[:s_idx]) + replacement + "".join(lines[e_idx + 1 :]), True, ""

    if not raw_text:
        return nl.join(block_lines) + nl, True, ""
    return raw_text + nl + nl.join(block_lines) + nl, True, ""


def _read_json_dict(real_path: Path) -> tuple[dict[str, Any] | None, str]:
    try:
        parsed = json.loads(real_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"invalid or unreadable JSON in {real_path}: {exc}"
    return (parsed, "") if isinstance(parsed, dict) else (None, f"expected JSON object at root of {real_path}")


def _should_upgrade_managed_cmd(
    cmd: Any,
    legacy_cmds: frozenset[str],
    target_cmd: str,
    *,
    managed_script_path: Path | None = None,
) -> bool:
    if not isinstance(cmd, str):
        return False
    stripped = cmd.strip()
    if not stripped or stripped == target_cmd:
        return False
    if stripped in legacy_cmds:
        return True
    if _is_managed_windows_hook_file_cmd(
        stripped, managed_script_path=managed_script_path
    ) and _is_managed_windows_hook_file_cmd(
        target_cmd, managed_script_path=managed_script_path
    ):
        return True
    return False


def _upgrade_legacy_hook_entries(
    entries: list[Any],
    legacy_cmds: frozenset[str],
    target_cmd: str,
    *,
    managed_script_path: Path | None = None,
) -> bool:
    """Upgrade exact legacy managed hook commands in-place while preserving sibling fields and custom commands."""
    upgraded = False
    for item in entries:
        if not isinstance(item, dict):
            continue
        if _should_upgrade_managed_cmd(
            item.get("command"),
            legacy_cmds,
            target_cmd,
            managed_script_path=managed_script_path,
        ):
            item["command"] = target_cmd
            upgraded = True
        nested = item.get("hooks")
        if isinstance(nested, list):
            for sub in nested:
                if not isinstance(sub, dict):
                    continue
                if _should_upgrade_managed_cmd(
                    sub.get("command"),
                    legacy_cmds,
                    target_cmd,
                    managed_script_path=managed_script_path,
                ):
                    sub["command"] = target_cmd
                    upgraded = True
    return upgraded


def _upgrade_legacy_hook_map(
    obj: Any,
    legacy_cmds: frozenset[str],
    target_cmd: str,
    *,
    managed_script_path: Path | None = None,
) -> bool:
    if not isinstance(obj, dict):
        return False
    upgraded = False
    for key, val in obj.items():
        if key in _KNOWN_HOOK_EVENTS and isinstance(val, list):
            if _upgrade_legacy_hook_entries(
                val, legacy_cmds, target_cmd, managed_script_path=managed_script_path
            ):
                upgraded = True
        elif isinstance(val, dict):
            for sk, sv in val.items():
                if sk in _KNOWN_HOOK_EVENTS and isinstance(sv, list):
                    if _upgrade_legacy_hook_entries(
                        sv, legacy_cmds, target_cmd, managed_script_path=managed_script_path
                    ):
                        upgraded = True
    return upgraded


def _claude_merge(
    data: dict[str, Any],
    *,
    hook_command: str = CLAUDE_HOOK_COMMAND,
    legacy_commands: frozenset[str] = _LEGACY_CLAUDE_HOOK_COMMANDS,
    managed_script_path: Path | None = None,
) -> tuple[dict[str, Any] | None, bool, str]:
    out = json.loads(json.dumps(data))
    hooks = out.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        return None, False, "'hooks' in settings.json must be a JSON object"
    changed = False
    for event in CLAUDE_HOOK_EVENTS:
        entries = hooks.get(event)
        if entries is None:
            hooks[event] = [{"hooks": [{"type": "command", "command": hook_command}]}]
            changed = True
        elif not isinstance(entries, list):
            return None, False, f"'hooks.{event}' in settings.json must be a JSON array"
        else:
            if _upgrade_legacy_hook_entries(
                entries, legacy_commands, hook_command, managed_script_path=managed_script_path
            ):
                changed = True
            if not _event_entries_have_voice_hook(entries, managed_script_path=managed_script_path):
                entries.append({"hooks": [{"type": "command", "command": hook_command}]})
                changed = True
    return out, changed, ""


def _claude_uninstall(
    data: dict[str, Any], *, managed_script_path: Path | None = None
) -> tuple[dict[str, Any] | None, bool, str]:
    out = json.loads(json.dumps(data))
    hooks = out.get("hooks")
    if hooks is None:
        return out, False, ""
    if not isinstance(hooks, dict):
        return None, False, "'hooks' in settings.json must be a JSON object"
    removed = False
    for event in CLAUDE_HOOK_EVENTS:
        if event not in hooks:
            continue
        entries = hooks[event]
        if not isinstance(entries, list):
            continue
        new_entries: list[Any] = []
        ev_removed = False
        for item in entries:
            if isinstance(item, dict) and _is_managed_voice_hook(
                item.get("command"), managed_script_path=managed_script_path
            ):
                ev_removed = True
                continue
            if isinstance(item, dict) and isinstance(item.get("hooks"), list):
                kept = [
                    s
                    for s in item["hooks"]
                    if not (
                        isinstance(s, dict)
                        and _is_managed_voice_hook(
                            s.get("command"), managed_script_path=managed_script_path
                        )
                    )
                ]
                if len(kept) != len(item["hooks"]):
                    ev_removed = True
                    if kept:
                        item["hooks"] = kept
                        new_entries.append(item)
                    continue
            new_entries.append(item)
        if ev_removed:
            removed = True
            if new_entries:
                hooks[event] = new_entries
            else:
                del hooks[event]
    if removed and not hooks:
        del out["hooks"]
    return out, removed, ""


def _agy_namespace_entry(hook_command: str = AGY_HOOK_COMMAND) -> dict[str, Any]:
    return {
        ev: [{"type": "command", "command": hook_command, "timeout": 5}]
        for ev in AGY_HOOK_EVENTS
    }


def _agy_merge_into_namespace(
    ns_name: str,
    ns: dict[str, Any],
    *,
    root_data: Mapping[str, Any],
    hook_command: str,
    legacy_commands: frozenset[str],
    managed_script_path: Path | None,
) -> tuple[bool, str]:
    changed = False
    for event in AGY_HOOK_EVENTS:
        entries = ns.get(event)
        if entries is not None and not isinstance(entries, list):
            return False, f"'{ns_name}.{event}' in hooks.json must be a JSON array"
        if isinstance(entries, list) and _upgrade_legacy_hook_entries(
            entries, legacy_commands, hook_command, managed_script_path=managed_script_path
        ):
            changed = True
        if _agy_has_event_voice_hook(
            root_data, event, managed_script_path=managed_script_path
        ):
            continue
        new_entry = {"type": "command", "command": hook_command, "timeout": 5}
        if entries is None:
            ns[event] = [new_entry]
        else:
            entries.append(new_entry)
        changed = True
    return changed, ""


def _agy_merge(
    data: dict[str, Any],
    *,
    hook_command: str = AGY_HOOK_COMMAND,
    legacy_commands: frozenset[str] = _LEGACY_AGY_HOOK_COMMANDS,
    managed_script_path: Path | None = None,
) -> tuple[dict[str, Any] | None, bool, str, str]:
    out = json.loads(json.dumps(data))
    if AGY_NAMESPACE_KEY not in out:
        if _hook_map_has_voice_hook(
            out, managed_script_path=managed_script_path
        ) or _hook_map_has_voice_hook(out.get("hooks"), managed_script_path=managed_script_path):
            changed = _upgrade_legacy_hook_map(
                out, legacy_commands, hook_command, managed_script_path=managed_script_path
            )
            if _upgrade_legacy_hook_map(
                out.get("hooks"), legacy_commands, hook_command, managed_script_path=managed_script_path
            ):
                changed = True
            managed_ns = [
                (k, v)
                for k, v in out.items()
                if k != "hooks"
                and k not in _KNOWN_HOOK_EVENTS
                and isinstance(v, dict)
                and _hook_map_has_voice_hook(
                    v, managed_script_path=managed_script_path, managed_only=True
                )
            ]
            target_ns = ""
            if len(managed_ns) == 1:
                ns_key, ns_obj = managed_ns[0]
                target_ns = ns_key
                ns_changed, err = _agy_merge_into_namespace(
                    ns_key,
                    ns_obj,
                    root_data=out,
                    hook_command=hook_command,
                    legacy_commands=legacy_commands,
                    managed_script_path=managed_script_path,
                )
                if err:
                    return None, False, err, ""
                if ns_changed:
                    changed = True
            return out, changed, "", target_ns
        out[AGY_NAMESPACE_KEY] = _agy_namespace_entry(hook_command)
        return out, True, "", AGY_NAMESPACE_KEY
    ns = out[AGY_NAMESPACE_KEY]
    if not isinstance(ns, dict):
        return None, False, f"'{AGY_NAMESPACE_KEY}' in hooks.json must be a JSON object", ""
    if ns and not _hook_map_has_voice_hook(ns, managed_script_path=managed_script_path):
        return (
            None,
            False,
            f"conflict: '{AGY_NAMESPACE_KEY}' already exists with non-managed configuration; refusing to overwrite",
            "",
        )
    changed, err = _agy_merge_into_namespace(
        AGY_NAMESPACE_KEY,
        ns,
        root_data=out,
        hook_command=hook_command,
        legacy_commands=legacy_commands,
        managed_script_path=managed_script_path,
    )
    if err:
        return None, False, err, ""
    return out, changed, "", AGY_NAMESPACE_KEY


def _remove_managed_hooks_from_entries(
    entries: list[Any], *, managed_script_path: Path | None = None
) -> tuple[list[Any], bool]:
    new_entries: list[Any] = []
    ev_removed = False
    for item in entries:
        if isinstance(item, dict) and _is_managed_voice_hook(
            item.get("command"), managed_script_path=managed_script_path
        ):
            ev_removed = True
            continue
        if isinstance(item, dict) and isinstance(item.get("hooks"), list):
            kept = [
                s
                for s in item["hooks"]
                if not (
                    isinstance(s, dict)
                    and _is_managed_voice_hook(
                        s.get("command"), managed_script_path=managed_script_path
                    )
                )
            ]
            if len(kept) != len(item["hooks"]):
                ev_removed = True
                if kept:
                    item["hooks"] = kept
                    new_entries.append(item)
                continue
        new_entries.append(item)
    return new_entries, ev_removed


def _remove_managed_hooks_from_map(
    obj: Any, *, managed_script_path: Path | None = None
) -> bool:
    if not isinstance(obj, dict):
        return False
    removed = False
    for key in list(obj.keys()):
        val = obj[key]
        if key in _KNOWN_HOOK_EVENTS and isinstance(val, list):
            new_entries, ev_removed = _remove_managed_hooks_from_entries(
                val, managed_script_path=managed_script_path
            )
            if ev_removed:
                removed = True
                if new_entries:
                    obj[key] = new_entries
                else:
                    del obj[key]
        elif isinstance(val, dict):
            sub_removed = False
            for sk in list(val.keys()):
                sv = val[sk]
                if sk in _KNOWN_HOOK_EVENTS and isinstance(sv, list):
                    new_entries, ev_removed = _remove_managed_hooks_from_entries(
                        sv, managed_script_path=managed_script_path
                    )
                    if ev_removed:
                        sub_removed = True
                        if new_entries:
                            val[sk] = new_entries
                        else:
                            del val[sk]
            if sub_removed:
                removed = True
                if not val:
                    del obj[key]
    return removed


def _agy_uninstall(
    data: dict[str, Any], *, managed_script_path: Path | None = None
) -> tuple[dict[str, Any] | None, bool, str]:
    out = json.loads(json.dumps(data))
    if AGY_NAMESPACE_KEY in out and not isinstance(out[AGY_NAMESPACE_KEY], dict):
        return None, False, f"'{AGY_NAMESPACE_KEY}' in hooks.json must be a JSON object"
    removed = _remove_managed_hooks_from_map(out, managed_script_path=managed_script_path)
    hooks_val = out.get("hooks")
    if isinstance(hooks_val, dict):
        if _remove_managed_hooks_from_map(hooks_val, managed_script_path=managed_script_path):
            removed = True
            if not hooks_val:
                del out["hooks"]
    return out, removed, ""


def _find_legacy_agy_hook(
    legacy_files: tuple[Path, ...], *, managed_script_path: Path | None = None
) -> Path | None:
    for cand in legacy_files:
        real, _, exists, err = _resolve_target_file(cand, for_write=False)
        if err or not exists:
            continue
        parsed, jerr = _read_json_dict(real)
        if parsed is not None and not jerr and (
            _hook_map_has_voice_hook(parsed.get("hooks"), managed_script_path=managed_script_path)
            or (
                cand.name.lower() == "hooks.json"
                and _hook_map_has_voice_hook(parsed, managed_script_path=managed_script_path)
            )
        ):
            return cand
    return None


def _skip_toml_quoted(s: str, i: int) -> int:
    q, n = s[i], len(s)
    i += 1
    while i < n:
        if q == '"' and s[i] == "\\":
            i += 2
        elif s[i] == q:
            return i + 1
        else:
            i += 1
    return n


def _locate_tui_and_title(lines: list[str]) -> tuple[tuple[int, int] | None, int | None]:
    """Locate ``[tui]`` section ``(start, end)`` and ``terminal_title = ...`` line index outside multiline strings."""
    in_delim: str | None = None
    sec_start: int | None = None
    sec_end = len(lines)
    key_idx: int | None = None
    for idx, line in enumerate(lines):
        if in_delim is None:
            if sec_start is None:
                if _TOML_TUI_HEADER_RE.match(line):
                    sec_start = idx
            elif sec_end == len(lines):
                if _TOML_ANY_HEADER_RE.match(line):
                    sec_end = idx
                elif key_idx is None and _TOML_TITLE_RE.match(line):
                    key_idx = idx
        i, n = 0, len(line)
        while i < n:
            if in_delim is not None:
                if in_delim == '"""' and line[i] == "\\":
                    i += 2
                elif line.startswith(in_delim, i):
                    in_delim = None
                    i += 3
                else:
                    i += 1
            elif line[i] == "#":
                break
            elif line.startswith(('"""', "'''"), i):
                in_delim, i = line[i : i + 3], i + 3
            elif line[i] in ('"', "'"):
                i = _skip_toml_quoted(line, i)
            else:
                i += 1
    return ((sec_start, sec_end) if sec_start is not None else None), key_idx


def _split_single_line_toml_array(rhs: str) -> tuple[str, str] | None:
    s = rhs.lstrip()
    if not s.startswith("["):
        return None
    depth = i = 0
    while i < len(s):
        ch = s[i]
        if ch in ('"', "'"):
            i = _skip_toml_quoted(s, i)
            continue
        if ch == "#":
            return None
        if ch == "[":
            depth += 1
            if depth > 1:
                return None
        elif ch == "]":
            depth -= 1
            if depth == 0:
                tail = s[i + 1 :]
                return (s[1:i], tail) if (not tail.strip() or tail.strip().startswith("#")) else None
        i += 1
    return None


def _find_simple_multiline_end(lines: list[str], key_idx: int, end_idx: int) -> int | None:
    m = _TOML_TITLE_RE.match(lines[key_idx])
    if m is None or m.group(2).strip() != "[":
        return None
    for idx in range(key_idx + 1, end_idx):
        s = lines[idx].strip()
        if not s:
            continue
        if s.startswith("]"):
            after = s[1:].strip()
            return idx if (not after or after.startswith("#")) else None
        # Reject inline comments or non-string-literal items (fail-closed)
        i = 0
        while i < len(s):
            if s[i] in " \t,":
                i += 1
            elif s[i] in ('"', "'"):
                end = _skip_toml_quoted(s, i)
                if end - i < 2 or s[end - 1] != s[i]:
                    return None
                i = end
            else:
                return None
    return None


def _patch_codex_toml(raw_text: str, *, uninstall: bool) -> tuple[str | None, bool, str]:
    action_verb = "remove" if uninstall else "add"
    hint = f'please {action_verb} "thread-id" in [tui].terminal_title in ~/.codex/config.toml manually'
    try:
        parsed = parse_toml(raw_text) if raw_text.strip() else {}
    except ConfigError as exc:
        return None, False, f"invalid TOML in config.toml: {exc}"

    tui = parsed.get("tui")
    tt = tui.get("terminal_title") if isinstance(tui, Mapping) else None
    has_tid = isinstance(tt, list) and any(x == CODEX_THREAD_ID_TOKEN for x in tt if isinstance(x, str))
    if uninstall:
        if not has_tid:
            return raw_text, False, ""
    else:
        if has_tid:
            return raw_text, False, ""
        if tt is not None and not isinstance(tt, list):
            return None, False, f"[tui].terminal_title is not an array; {hint}"

    nl = "\r\n" if "\r\n" in raw_text else "\n"
    lines = raw_text.splitlines(keepends=True)
    sec, key_idx = _locate_tui_and_title(lines)
    new_lines = list(lines)

    if not uninstall:
        if sec is None:
            if "tui" in parsed:
                return None, False, f"cannot safely append [tui] because 'tui' is already defined without a [tui] header; {hint}"
            if not raw_text.strip():
                candidate = f"[tui]{nl}{_CODEX_DEFAULT_LINE}{nl}"
            else:
                prefix = raw_text if raw_text.endswith(("\n", "\r\n")) else raw_text + nl
                if not prefix.endswith((nl + nl, "\n\n")):
                    prefix += nl
                candidate = f"{prefix}[tui]{nl}{_CODEX_DEFAULT_LINE}{nl}"
        elif key_idx is None:
            start_idx = sec[0]
            if not new_lines[start_idx].endswith(("\n", "\r\n")):
                new_lines[start_idx] += nl
            new_lines.insert(start_idx + 1, f"{_CODEX_DEFAULT_LINE}{nl}")
            candidate = "".join(new_lines)
        else:
            line = lines[key_idx]
            line_nl = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
            m = _TOML_TITLE_RE.match(line[: -len(line_nl)] if line_nl else line)
            assert m is not None
            prefix_eq, rhs = m.group(1), m.group(2)
            single = _split_single_line_toml_array(rhs)
            if single is not None:
                inner, tail = single
                if not inner.strip():
                    new_inner = f'"{CODEX_THREAD_ID_TOKEN}"'
                elif inner.rstrip().endswith(","):
                    new_inner = f'{inner.rstrip()} "{CODEX_THREAD_ID_TOKEN}"'
                else:
                    new_inner = f'{inner.rstrip()}, "{CODEX_THREAD_ID_TOKEN}"'
                new_lines[key_idx] = f"{prefix_eq}[{new_inner}]{tail}{line_nl or nl}"
            else:
                close_idx = _find_simple_multiline_end(lines, key_idx, sec[1])
                if close_idx is None:
                    return None, False, f"cannot safely patch complex multiline/commented [tui].terminal_title; {hint}"
                prev_idx = close_idx - 1
                while prev_idx > key_idx and not new_lines[prev_idx].strip():
                    prev_idx -= 1
                indent = "  "
                if prev_idx > key_idx:
                    pl = new_lines[prev_idx]
                    indent = pl[: len(pl) - len(pl.lstrip(" \t"))] or "  "
                    pnl = "\r\n" if pl.endswith("\r\n") else ("\n" if pl.endswith("\n") else nl)
                    pbody = pl.rstrip("\r\n")
                    if not pbody.rstrip().endswith(","):
                        new_lines[prev_idx] = f"{pbody},{pnl}"
                new_lines.insert(close_idx, f'{indent}"{CODEX_THREAD_ID_TOKEN}",{nl}')
            candidate = "".join(new_lines)
    else:
        if sec is None or key_idx is None:
            return None, False, f"cannot locate [tui].terminal_title line; {hint}"
        start_idx, end_idx = sec
        line = lines[key_idx]
        line_nl = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
        m = _TOML_TITLE_RE.match(line[: -len(line_nl)] if line_nl else line)
        assert m is not None
        prefix_eq, rhs = m.group(1), m.group(2)
        single = _split_single_line_toml_array(rhs)
        if tuple(tt) == CODEX_DEFAULT_TERMINAL_TITLE:
            if single is not None:
                del new_lines[key_idx]
                sec_end = end_idx - 1
            else:
                close_idx = _find_simple_multiline_end(lines, key_idx, end_idx)
                if close_idx is None:
                    return None, False, f"cannot safely remove multiline terminal_title; {hint}"
                del new_lines[key_idx : close_idx + 1]
                sec_end = end_idx - (close_idx - key_idx + 1)
            if all(not ln.strip() for ln in new_lines[start_idx + 1 : sec_end]):
                del new_lines[start_idx:sec_end]
                if start_idx > 0 and not new_lines[start_idx - 1].strip() and (
                    start_idx == len(new_lines) or _TOML_ANY_HEADER_RE.match(new_lines[start_idx])
                ):
                    del new_lines[start_idx - 1]
        else:
            if single is None:
                return None, False, f"cannot safely edit complex multiline terminal_title; {hint}"
            kept = [x for x in tt if not (isinstance(x, str) and x == CODEX_THREAD_ID_TOKEN)]
            new_lines[key_idx] = f"{prefix_eq}{json.dumps(kept, ensure_ascii=False)}{single[1]}{line_nl}"
        candidate = "".join(new_lines)

    try:
        validated = parse_toml(candidate) if candidate.strip() else {}
    except ConfigError as exc:
        return None, False, f"patched TOML failed validation ({exc}); {hint}"
    vtui = validated.get("tui")
    vtt = vtui.get("terminal_title") if isinstance(vtui, Mapping) else None
    now_has = isinstance(vtt, list) and CODEX_THREAD_ID_TOKEN in vtt
    if now_has == uninstall:  # pragma: no cover - defensive post-check
        return None, False, f"post-patch validation mismatch; {hint}"
    return candidate, True, ""


def _default_clis_for_platform(plat: str) -> tuple[str, ...]:
    return WINDOWS_CLIS if plat == "windows" else CLIS


def _normalize_targets(
    targets: str | Sequence[str],
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[bool, tuple[str, ...]]:
    items = (targets.strip().lower(),) if isinstance(targets, str) else tuple(str(t).strip().lower() for t in targets)
    if items == ("all",):
        plat = _detect_platform(platform, env)
        return True, _default_clis_for_platform(plat)
    if not items:
        raise ValueError(f"targets must not be empty (expected 'all' or subset of {ALL_CLIS})")
    seen: list[str] = []
    for item in items:
        if item not in ALL_CLIS:
            raise ValueError(f"unsupported CLI target {item!r} (expected one of {ALL_CLIS} or 'all')")
        if item not in seen:
            seen.append(item)
    return False, tuple(seen)


def _inspect_powershell_status(
    *,
    home: Path,
    env: Mapping[str, str] | None,
    home_explicit: bool,
    plat: str,
    necessity: str,
    note: str,
    which: Callable[[str], str | None],
) -> IntegrationStatus:
    profiles = _powershell_profile_targets(home, env, home_explicit)
    ps5_path, ps7_path = profiles[0][1], profiles[1][1]
    path_summary = f"{ps5_path}, {ps7_path}"
    if plat != "windows":
        return IntegrationStatus(
            "powershell",
            False,
            False,
            path_summary,
            path_summary,
            False,
            necessity,
            note,
            "",
            "PowerShell $PROFILE integration is only supported on native Windows",
        )
    installed = bool(
        plat == "windows"
        or which("pwsh")
        or which("pwsh.exe")
        or which("powershell")
        or which("powershell.exe")
        or ps5_path.exists()
        or ps7_path.exists()
        or ps5_path.parent.is_dir()
        or ps7_path.parent.is_dir()
    )
    configured_labels: list[str] = []
    missing_labels: list[str] = []
    errors: list[str] = []
    any_link = False
    for label, ppath in profiles:
        anc_err = _check_safe_ps_profile_ancestors(ppath, home)
        if anc_err:
            errors.append(f"{label}: {anc_err}")
            continue
        real, is_link, exists, ferr = _resolve_target_file(ppath, for_write=False, allow_symlink=False)
        if is_link:
            any_link = True
        if ferr:
            errors.append(f"{label}: {ferr}")
            continue
        if not exists:
            missing_labels.append(label)
            continue
        txt, _enc, rerr = _read_ps_profile_with_encoding(real)
        if rerr or txt is None:
            errors.append(f"{label}: {rerr}")
            continue
        has_blk, berr = _ps_profile_has_managed_block(txt)
        if berr:
            errors.append(f"{label}: {berr}")
            continue
        if has_blk:
            configured_labels.append(label)
        else:
            missing_labels.append(label)
    err_str = "; ".join(errors)
    configured = bool(configured_labels) and not missing_labels and not err_str
    if err_str:
        detected_via = "invalid_config"
    elif configured_labels and missing_labels:
        detected_via = f"$PROFILE ({', '.join(configured_labels)}; partial: missing {', '.join(missing_labels)})"
    elif configured_labels:
        detected_via = f"$PROFILE ({', '.join(configured_labels)})"
    else:
        detected_via = ""
    path_summary = f"{ps5_path}, {ps7_path}"
    return IntegrationStatus(
        "powershell",
        installed,
        configured,
        path_summary,
        path_summary,
        any_link,
        necessity,
        note,
        detected_via,
        err_str,
    )


def inspect_integrations(
    *,
    home_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    targets: Sequence[str] | None = None,
) -> list[IntegrationStatus]:
    """Read-only inspection of Claude Code, Codex CLI, Antigravity CLI, and Windows PowerShell integration status."""
    home = _resolve_home(home_dir, env)
    home_explicit = home_dir is not None
    plat = _detect_platform(platform, env)
    necessity, note = _platform_necessity(plat)
    which = shutil.which if which_fn is None else which_fn
    selected_clis = tuple(targets) if targets is not None else _default_clis_for_platform(plat)
    win_hook_script: Path | None = None
    if plat == "windows":
        try:
            win_hook_script = _windows_hook_script_path(home, env, home_explicit=home_explicit)
        except ConfigError:
            win_hook_script = None
    results: list[IntegrationStatus] = []

    for cli in selected_clis:
        if cli == "powershell":
            results.append(
                _inspect_powershell_status(
                    home=home,
                    env=env,
                    home_explicit=home_explicit,
                    plat=plat,
                    necessity=necessity,
                    note=note,
                    which=which,
                )
            )
            continue
        cfg_dir, primary, legacy_files = _cli_paths(cli, home, env, home_explicit)
        installed = bool(which(cli)) or cfg_dir.exists() or cfg_dir.is_symlink()
        real, is_link, exists, err = _resolve_target_file(primary, for_write=False)
        configured, detected_via = False, ""
        if err:
            detected_via = "invalid_config"
        elif cli == "claude" and exists:
            parsed, jerr = _read_json_dict(real)
            if jerr or parsed is None:
                err, detected_via = jerr, "invalid_config"
            elif _hook_map_has_voice_hook(
                parsed.get("hooks"), managed_script_path=win_hook_script
            ):
                configured = True
                hooks = parsed.get("hooks", {})
                missing = [
                    ev
                    for ev in CLAUDE_HOOK_EVENTS
                    if not _event_entries_have_voice_hook(
                        hooks.get(ev), managed_script_path=win_hook_script
                    )
                ]
                detected_via = f"settings.json (partial: missing {', '.join(missing)})" if missing else "settings.json"
        elif cli == "agy":
            if exists:
                parsed, jerr = _read_json_dict(real)
                if jerr or parsed is None:
                    err, detected_via = jerr, "invalid_config"
                elif _hook_map_has_voice_hook(
                    parsed, managed_script_path=win_hook_script
                ) or _hook_map_has_voice_hook(
                    parsed.get("hooks"), managed_script_path=win_hook_script
                ):
                    configured = True
                    missing = [
                        ev
                        for ev in AGY_HOOK_EVENTS
                        if not _agy_has_event_voice_hook(
                            parsed, ev, managed_script_path=win_hook_script
                        )
                    ]
                    detected_via = (
                        f"config/hooks.json (partial: missing {', '.join(missing)})"
                        if missing
                        else "config/hooks.json"
                    )
            if not configured and not err and (
                hit := _find_legacy_agy_hook(legacy_files, managed_script_path=win_hook_script)
            ) is not None:
                configured, detected_via = True, f"legacy:{hit}"
        elif cli == "codex" and exists:
            try:
                raw = real.read_text(encoding="utf-8")
                parsed_toml = parse_toml(raw) if raw.strip() else {}
            except (OSError, ConfigError) as exc:
                err, detected_via = f"invalid TOML in {real}: {exc}", "invalid_config"
            else:
                if has_codex_voice_title(parsed_toml):
                    configured = True
                    tui = parsed_toml.get("tui")
                    tt = tui.get("terminal_title") if isinstance(tui, Mapping) else None
                    detected_via = "terminal_title" if (isinstance(tt, list) and CODEX_THREAD_ID_TOKEN in tt) else "legacy:notify"
        results.append(IntegrationStatus(cli, installed, configured, str(primary), str(real), is_link, necessity, note, detected_via, err))
    return results


def _apply_powershell_integration(
    *,
    is_all: bool,
    dry_run: bool,
    uninstall: bool,
    home: Path,
    eff_cache: Path,
    env: Mapping[str, str] | None,
    home_explicit: bool,
    plat: str,
    which: Callable[[str], str | None],
) -> IntegrationAction:
    profiles = _powershell_profile_targets(home, env, home_explicit)
    path_summary = f"{profiles[0][1]}, {profiles[1][1]}"
    if plat != "windows":
        return IntegrationAction(
            "powershell",
            "error",
            path_summary,
            path_summary,
            False,
            "",
            "PowerShell $PROFILE integration is only supported on native Windows",
        )
    installed = bool(
        plat == "windows"
        or which("pwsh")
        or which("pwsh.exe")
        or which("powershell")
        or which("powershell.exe")
        or profiles[0][1].exists()
        or profiles[1][1].exists()
        or profiles[0][1].parent.is_dir()
        or profiles[1][1].parent.is_dir()
    )
    if is_all and not installed:
        return IntegrationAction(
            "powershell",
            "not_installed",
            path_summary,
            path_summary,
            False,
            "",
            "PowerShell binary and profile directories not found; skipped",
        )

    plan: list[tuple[str, Path, bool, str, str, int]] = []
    for label, ppath in profiles:
        anc_err = _check_safe_ps_profile_ancestors(ppath, home)
        if anc_err:
            return IntegrationAction("powershell", "error", str(ppath), str(ppath), False, "", f"{label}: {anc_err}")
        real, is_link, exists, ferr = _resolve_target_file(
            ppath, for_write=not dry_run, allow_symlink=False
        )
        if ferr:
            return IntegrationAction("powershell", "error", str(ppath), str(real), is_link, "", f"{label}: {ferr}")
        if not exists:
            if uninstall:
                continue
            raw_txt, enc_tag, mode = "", "utf-8", 0o644
        else:
            raw_txt, enc_tag, rerr = _read_ps_profile_with_encoding(real)
            if rerr or raw_txt is None:
                return IntegrationAction("powershell", "error", str(ppath), str(real), False, "", f"{label}: {rerr}")
            mode = stat.S_IMODE(os.stat(real).st_mode)
        patched, changed, perr = _patch_ps_profile_text(raw_txt, uninstall=uninstall)
        if perr or patched is None:
            return IntegrationAction("powershell", "error", str(ppath), str(real), False, "", f"{label}: {perr}")
        if changed:
            plan.append((label, real, exists, patched, enc_tag, mode))

    if not plan:
        return IntegrationAction(
            "powershell",
            "not_configured" if uninstall else "already_configured",
            path_summary,
            path_summary,
            False,
        )

    labels_txt = ", ".join(item[0] for item in plan)
    detail = (
        f"removed managed prompt title block ({labels_txt})"
        if uninstall
        else f"ensured managed prompt title block ({labels_txt})"
    )
    if dry_run:
        return IntegrationAction(
            "powershell",
            "would_uninstall" if uninstall else "would_install",
            path_summary,
            path_summary,
            False,
            "",
            detail,
        )

    backups: list[str] = []
    written_labels: list[str] = []
    try:
        for label, real, exists, patched, enc_tag, mode in plan:
            if exists:
                backups.append(str(_backup_existing_file(real, cli=f"powershell-{label}", cache_dir=eff_cache)))
            encoded = _encode_ps_profile_text(patched, enc_tag)
            _atomic_write_bytes(real, encoded, mode=mode, private_acl=True)
            written_labels.append(label)
    except (OSError, ConfigError) as exc:
        partial_note = (
            f" (already updated: {', '.join(written_labels)})" if written_labels else ""
        )
        return IntegrationAction(
            "powershell",
            "error",
            path_summary,
            path_summary,
            False,
            ", ".join(backups),
            f"{exc}{partial_note}",
        )
    return IntegrationAction(
        "powershell",
        "uninstalled" if uninstall else "installed",
        path_summary,
        path_summary,
        False,
        ", ".join(backups),
        detail,
    )


def apply_integrations(
    targets: str | Sequence[str] = "all",
    *,
    dry_run: bool = False,
    uninstall: bool = False,
    home_dir: str | Path | None = None,
    cache_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    which_fn: Callable[[str], str | None] | None = None,
) -> list[IntegrationAction]:
    """Install or uninstall CLI integrations with symlink preservation, backup, and dry-run support."""
    plat = _detect_platform(platform, env)
    is_all, selected = _normalize_targets(targets, platform=plat, env=env)
    home = _resolve_home(home_dir, env)
    home_explicit = home_dir is not None
    eff_cache = _resolve_cache_dir(cache_dir, home, env, home_explicit=home_explicit)
    which = shutil.which if which_fn is None else which_fn
    win_hook_script: Path | None = None
    claude_cmd: str | None = CLAUDE_HOOK_COMMAND
    agy_cmd: str | None = AGY_HOOK_COMMAND
    claude_cmd_err = ""
    agy_cmd_err = ""
    if plat == "windows":
        try:
            win_hook_script = _windows_hook_script_path(home, env, home_explicit=home_explicit)
        except ConfigError as exc:
            claude_cmd = None
            agy_cmd = None
            claude_cmd_err = str(exc)
            agy_cmd_err = str(exc)
        else:
            claude_cmd, claude_cmd_err = _build_windows_hook_command(win_hook_script, "claude")
            agy_cmd, agy_cmd_err = _build_windows_hook_command(win_hook_script, "agy")
    claude_legacy = (
        frozenset({*_LEGACY_CLAUDE_HOOK_COMMANDS, CLAUDE_HOOK_COMMAND})
        if plat == "windows"
        else _LEGACY_CLAUDE_HOOK_COMMANDS
    )
    agy_legacy = (
        frozenset({*_LEGACY_AGY_HOOK_COMMANDS, AGY_HOOK_COMMAND})
        if plat == "windows"
        else _LEGACY_AGY_HOOK_COMMANDS
    )
    actions: list[IntegrationAction] = []

    for cli in selected:
        if cli == "powershell":
            actions.append(
                _apply_powershell_integration(
                    is_all=is_all,
                    dry_run=dry_run,
                    uninstall=uninstall,
                    home=home,
                    eff_cache=eff_cache,
                    env=env,
                    home_explicit=home_dir is not None,
                    plat=plat,
                    which=which,
                )
            )
            continue
        cfg_dir, primary, legacy_files = _cli_paths(cli, home, env, home_dir is not None)
        installed = bool(which(cli)) or cfg_dir.exists() or cfg_dir.is_symlink()
        real, is_link, exists, err = _resolve_target_file(primary, for_write=not dry_run)

        def _act(action: str, detail: str = "", backup: str = "") -> IntegrationAction:
            return IntegrationAction(cli, action, str(primary), str(real), is_link, backup, detail)

        def _commit(new_text: str, detail: str) -> IntegrationAction:
            if dry_run:
                return _act("would_uninstall" if uninstall else "would_install", detail)
            if not uninstall and plat == "windows" and cli in ("claude", "agy") and win_hook_script is not None:
                _ensure_windows_hook_script(win_hook_script)
            backup, mode = "", 0o600
            if exists:
                mode = stat.S_IMODE(os.stat(real).st_mode)
                backup = str(_backup_existing_file(real, cli=cli, cache_dir=eff_cache))
            _atomic_write_text(real, new_text, mode=mode, private_acl=True)
            return _act("uninstalled" if uninstall else "installed", detail, backup)

        if is_all and not installed:
            actions.append(_act("not_installed", "CLI binary and config directory not found; skipped"))
            continue
        if err:
            actions.append(_act("error", err))
            continue

        try:
            if cli == "claude":
                if not uninstall and (claude_cmd_err or claude_cmd is None):
                    actions.append(_act("error", claude_cmd_err or "unable to build Windows Claude hook command"))
                    continue
                if not exists and uninstall:
                    actions.append(_act("not_configured"))
                    continue
                data, jerr = _read_json_dict(real) if exists else ({}, "")
                if jerr or data is None:
                    actions.append(_act("error", jerr))
                    continue
                updated, changed, cerr = (
                    _claude_uninstall(data, managed_script_path=win_hook_script)
                    if uninstall
                    else _claude_merge(
                        data,
                        hook_command=claude_cmd or CLAUDE_HOOK_COMMAND,
                        legacy_commands=claude_legacy,
                        managed_script_path=win_hook_script,
                    )
                )
                if cerr or updated is None:
                    actions.append(_act("error", cerr))
                elif not changed:
                    if not uninstall and not dry_run and plat == "windows" and win_hook_script is not None:
                        _ensure_windows_hook_script(win_hook_script)
                    actions.append(_act("not_configured" if uninstall else "already_configured"))
                else:
                    detail = "removed managed SessionStart/UserPromptSubmit/Stop hooks" if uninstall else "ensured SessionStart, UserPromptSubmit, and Stop hooks"
                    actions.append(_commit(json.dumps(updated, indent=2, ensure_ascii=False) + "\n", detail))
            elif cli == "agy":
                if not uninstall and (agy_cmd_err or agy_cmd is None):
                    actions.append(_act("error", agy_cmd_err or "unable to build Windows AGY hook command"))
                    continue
                legacy_hit = _find_legacy_agy_hook(
                    legacy_files, managed_script_path=win_hook_script
                )
                legacy_rm = f"legacy hook present in {legacy_hit}; remove manually if desired" if legacy_hit else ""
                if not exists and uninstall:
                    actions.append(_act("not_configured", legacy_rm))
                    continue
                if not exists and legacy_hit is not None:
                    actions.append(_act("already_configured", f"already configured in legacy {legacy_hit}; not duplicating"))
                    continue
                data, jerr = _read_json_dict(real) if exists else ({}, "")
                if jerr or data is None:
                    actions.append(_act("error", jerr))
                    continue
                if uninstall:
                    updated, changed, aerr = _agy_uninstall(
                        data, managed_script_path=win_hook_script
                    )
                    if aerr or updated is None:
                        actions.append(_act("error", aerr))
                    elif not changed:
                        actions.append(_act("not_configured", legacy_rm))
                    else:
                        detail = (
                            f"removed '{AGY_NAMESPACE_KEY}' namespace"
                            if (AGY_NAMESPACE_KEY in data and AGY_NAMESPACE_KEY not in updated)
                            else "removed managed voice hooks"
                        )
                        actions.append(_commit(json.dumps(updated, indent=2, ensure_ascii=False) + "\n", detail))
                elif legacy_hit is not None and not (
                    _hook_map_has_voice_hook(data, managed_script_path=win_hook_script)
                    or _hook_map_has_voice_hook(
                        data.get("hooks"), managed_script_path=win_hook_script
                    )
                ):
                    actions.append(_act("already_configured", f"already configured in legacy {legacy_hit}; not duplicating"))
                else:
                    updated, changed, aerr, target_ns = _agy_merge(
                        data,
                        hook_command=agy_cmd or AGY_HOOK_COMMAND,
                        legacy_commands=agy_legacy,
                        managed_script_path=win_hook_script,
                    )
                    if aerr or updated is None:
                        actions.append(_act("error", aerr))
                    elif not changed:
                        if not dry_run and plat == "windows" and win_hook_script is not None:
                            _ensure_windows_hook_script(win_hook_script)
                        actions.append(_act("already_configured"))
                    else:
                        detail = (
                            f"ensured '{target_ns}' ({' + '.join(AGY_HOOK_EVENTS)})"
                            if target_ns
                            else "upgraded managed voice hooks"
                        )
                        actions.append(
                            _commit(
                                json.dumps(updated, indent=2, ensure_ascii=False) + "\n",
                                detail,
                            )
                        )
            else:  # codex
                if not exists and uninstall:
                    actions.append(_act("not_configured"))
                    continue
                raw_toml = real.read_text(encoding="utf-8") if exists else ""
                patched, changed, terr = _patch_codex_toml(raw_toml, uninstall=uninstall)
                if terr or patched is None:
                    actions.append(_act("error", terr))
                elif not changed:
                    note = "legacy 'notify' hook present; remove manually if desired" if (
                        uninstall and raw_toml.strip() and has_codex_voice_title(parse_toml(raw_toml))
                    ) else ""
                    actions.append(_act("not_configured" if uninstall else "already_configured", note))
                else:
                    detail = 'removed "thread-id" from [tui].terminal_title' if uninstall else 'ensured "thread-id" in [tui].terminal_title'
                    actions.append(_commit(patched, detail))
        except (OSError, ConfigError) as exc:
            actions.append(_act("error", str(exc)))
    if (
        uninstall
        and not dry_run
        and plat == "windows"
        and win_hook_script is not None
        and any(a.cli in ("claude", "agy") and a.action in ("uninstalled", "not_configured") for a in actions)
    ):
        _cleanup_windows_hook_script_if_unused(
            win_hook_script, home=home, env=env, home_explicit=home_explicit
        )
    return actions


def format_status_json(statuses: Sequence[IntegrationStatus]) -> list[dict[str, Any]]:
    return [s.to_dict() for s in statuses]


def format_actions_json(actions: Sequence[IntegrationAction]) -> list[dict[str, Any]]:
    return [a.to_dict() for a in actions]


def format_status_text(statuses: Sequence[IntegrationStatus]) -> str:
    lines = [f"Note ({statuses[0].necessity}): {statuses[0].note}"] if statuses else []
    for s in statuses:
        if s.error:
            state = f"error ({s.error})"
        elif s.configured:
            state = f"configured ({s.detected_via})" if s.detected_via else "configured"
        elif s.detected_via:
            state = f"partially configured ({s.detected_via})"
        else:
            state = "not configured" if s.installed else "not installed"
        path_txt = f"{s.config_path} -> {s.resolved_path}" if s.is_symlink else s.config_path
        lines.append(f"[{s.cli:<6}] {state} | {path_txt}")
    return "\n".join(lines)


def format_actions_text(actions: Sequence[IntegrationAction], *, dry_run: bool = False) -> str:
    prefix = "[dry-run] " if dry_run else ""
    lines: list[str] = []
    for a in actions:
        path_txt = f"{a.config_path} (symlink -> {a.resolved_path})" if a.is_symlink else a.config_path
        msg = f"{prefix}[{a.cli:<6}] {a.action}: {path_txt}"
        if a.detail:
            msg += f" — {a.detail}"
        lines.append(msg)
        if a.backup_path:
            lines.append(f"         backup: {a.backup_path}")
    return "\n".join(lines)
