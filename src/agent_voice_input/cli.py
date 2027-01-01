"""CLI entrypoint for agent-voice-input (init, auth, integrate, hotkey, daemon, start, restart, stop, status, toggle, cancel, once, retry, copy-last, transcribe, hotwords, doctor, diagnose, key-test, install-service, uninstall-service, service-status, session-hook)."""
from __future__ import annotations

import argparse, json, locale, math, os, shlex, socket, sys
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import FAST_IPC_TIMEOUTS, __version__

if TYPE_CHECKING:
    from .config import Config, ProviderCredentials


_COMMON_OVERRIDE_SPECS: tuple[tuple[str, str, str], ...] = (
    ("hotkey", "hotkey.key", "--hotkey"),
    ("asr", "asr.provider", "--asr"),
    ("asr_model", "asr.model", "--asr-model"),
    ("asr_api", "asr.api", "--asr-api"),
    ("asr_effort", "asr.effort", "--asr-effort"),
    ("refiner", "refiner.provider", "--refiner"),
    ("refiner_model", "refiner.model", "--refiner-model"),
    ("refiner_api", "refiner.api", "--refiner-api"),
    ("effort", "refiner.effort", "--refiner-effort"),
)


def _add_common_flags(p: argparse.ArgumentParser, *, is_sub: bool = False) -> None:
    kw: dict[str, Any] = {"default": argparse.SUPPRESS} if is_sub else {}
    p.add_argument("--config", help="Path to config.toml or config.json", **kw)
    p.add_argument(
        "--hotkey",
        dest="hotkey",
        help="Override global hotkey on macOS & Windows/WSL2 (e.g. RCommand, RControl, ROption, F18; native Linux uses 'hotkey setup')",
        **kw,
    )
    p.add_argument(
        "--asr",
        "--asr-provider",
        dest="asr",
        help="Override Stage 1 ASR provider (auto|dashscope|doubao|openrouter|gemini|openai|deepseek|groq|siliconflow|openai-compatible|codex-cli|agy)",
        **kw,
    )
    p.add_argument("--asr-model", dest="asr_model", help="Override Stage 1 ASR model", **kw)
    p.add_argument(
        "--asr-api",
        dest="asr_api",
        help="Override Stage 1 ASR API protocol (auto|audio-transcriptions|chat-completions)",
        **kw,
    )
    p.add_argument(
        "--asr-effort",
        dest="asr_effort",
        help="Override Stage 1 reasoning/thinking effort (default|none|minimal|low|medium|high|xhigh|max; empty '' uses recommended default)",
        **kw,
    )
    p.add_argument(
        "--refiner",
        "--refiner-provider",
        dest="refiner",
        help="Override Stage 2 refiner provider (auto|chatgpt|codex-cli|agy|deepseek|dashscope|volcengine|openrouter|gemini|openai|groq|siliconflow|openai-compatible|off)",
        **kw,
    )
    p.add_argument("--refiner-model", dest="refiner_model", help="Override Stage 2 refiner model", **kw)
    p.add_argument(
        "--refiner-api",
        dest="refiner_api",
        help="Override Stage 2 refiner API protocol (auto|chat-completions|responses)",
        **kw,
    )
    p.add_argument(
        "--refiner-effort",
        "--effort",
        dest="effort",
        help="Override Stage 2 reasoning/thinking effort (default|none|minimal|low|medium|high|xhigh|max; empty '' uses recommended default)",
        **kw,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-voice-input",
        description="Context-aware voice input for CLI coding agents and desktop apps.",
    )
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    _add_common_flags(parser)
    sub = parser.add_subparsers(dest="subcmd", required=True)
    p_init = sub.add_parser(
        "init",
        help="Initialize app home (default: ~/.agent-voice-input/, override via AGENT_VOICE_INPUT_HOME) with 0600 config.toml, commented .env, and whitelist .gitignore",
    )
    p_init.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help="Target config.toml path (default: ~/.agent-voice-input/config.toml; override via AGENT_VOICE_INPUT_CONFIG / AGENT_VOICE_INPUT_HOME)",
    )
    p_init.add_argument(
        "--asr",
        "--asr-provider",
        dest="asr",
        default=argparse.SUPPRESS,
        help="Initial Stage 1 ASR provider to write into config.toml (default: auto)",
    )
    p_init.add_argument(
        "--refiner",
        "--refiner-provider",
        dest="refiner",
        default=argparse.SUPPRESS,
        help="Initial Stage 2 refiner provider to write into config.toml (default: auto)",
    )
    p_init.add_argument(
        "--hotkey",
        dest="hotkey",
        default=argparse.SUPPRESS,
        help="Initial global hotkey for macOS & Windows/WSL2 in config.toml (auto-selects RCommand on MacBook, else RControl; native Linux desktop uses 'hotkey setup', default F9)",
    )
    p_init.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="Atomically overwrite existing config.toml (preserves existing .env and .gitignore)",
    )
    p_init_hk = p_init.add_mutually_exclusive_group()
    p_init_hk.add_argument(
        "--setup-hotkey",
        action="store_true",
        dest="setup_hotkey",
        default=None,
        help="On native Linux GNOME / KDE Plasma, register desktop global shortcuts without prompting",
    )
    p_init_hk.add_argument(
        "--no-setup-hotkey",
        action="store_false",
        dest="setup_hotkey",
        help="Skip native Linux GNOME/KDE/tmux shortcut setup prompts during init",
    )
    p_auth = sub.add_parser(
        "auth",
        help="Manage ChatGPT subscription OAuth sign-in (login, status, logout)",
    )
    p_auth.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help="Path to config.toml or config.json",
    )
    auth_sub = p_auth.add_subparsers(dest="auth_action", required=True)
    p_auth_login = auth_sub.add_parser(
        "login",
        help="Sign in with ChatGPT for Stage 2 voice transcript refinement",
    )
    p_auth_login.add_argument(
        "provider",
        nargs="?",
        default=None,
        help="OAuth provider (default: chatgpt; alias: codex)",
    )
    p_auth_login.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help="Path to config.toml or config.json",
    )
    p_auth_login.add_argument(
        "--profile",
        default="default",
        help="Auth profile name (default: default)",
    )
    p_auth_login.add_argument(
        "--new-account",
        action="store_true",
        default=False,
        help="Register a fresh OAuth client for a new account or workspace",
    )
    p_auth_login.add_argument(
        "--no-browser",
        action="store_true",
        default=False,
        help="Do not open a browser automatically; print the sign-in URL and accept pasted callback URLs",
    )
    p_auth_login.add_argument(
        "--port",
        type=int,
        default=0,
        help="Local 127.0.0.1 callback port (default: 0 for auto; or 1024-65535)",
    )
    p_auth_login.add_argument(
        "--timeout",
        type=float,
        default=300.0,
        help="Maximum seconds to wait for authorization callback (default: 300)",
    )
    p_auth_status = auth_sub.add_parser(
        "status",
        help="Show offline redacted authentication status (zero network calls)",
    )
    p_auth_status.add_argument(
        "provider",
        nargs="?",
        default=None,
        help="OAuth provider (default: chatgpt; alias: codex)",
    )
    p_auth_status.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help="Path to config.toml or config.json",
    )
    p_auth_status.add_argument(
        "--profile",
        default=None,
        help="Specific profile to inspect (default: active profile)",
    )
    p_auth_status.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit redacted machine-readable JSON output",
    )
    p_auth_logout = auth_sub.add_parser(
        "logout",
        help="Sign out locally and best-effort revoke remote tokens",
    )
    p_auth_logout.add_argument(
        "provider",
        nargs="?",
        default=None,
        help="OAuth provider (default: chatgpt; alias: codex)",
    )
    p_auth_logout.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help="Path to config.toml or config.json",
    )
    p_auth_logout.add_argument(
        "--profile",
        default=None,
        help="Specific profile to sign out (default: active profile)",
    )
    p_auth_logout.add_argument(
        "--forget-client",
        action="store_true",
        default=False,
        help="Also delete the stored OAuth client registration for this profile",
    )
    p_auth_logout.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit redacted machine-readable JSON output",
    )
    p_hk = sub.add_parser(
        "hotkey",
        help="Manage native Linux desktop global shortcuts (GNOME gsettings & KDE Plasma kglobalaccel)",
    )
    hk_sub = p_hk.add_subparsers(dest="hotkey_action", required=True)
    p_hk_setup = hk_sub.add_parser(
        "setup",
        help="Register GNOME or KDE Plasma global shortcuts (default F9 shadows in-app F9 e.g. Dolphin sidebar)",
    )
    p_hk_setup.add_argument(
        "--binding",
        default=None,
        help="Desktop toggle accelerator (default: F9; note: shadows Dolphin in-app F9 on KDE)",
    )
    p_hk_setup.add_argument(
        "--cancel-binding",
        default=None,
        help="Desktop cancel accelerator (default: <Shift>F9 on GNOME / Shift+F9 on KDE)",
    )
    p_hk_setup.add_argument(
        "--no-cancel",
        action="store_true",
        default=False,
        help="Register only the toggle shortcut without a separate cancel shortcut",
    )
    p_hk_setup.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Register GNOME shortcuts even if a conflict is detected (KDE always refuses external conflicts)",
    )
    p_hk_setup.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output",
    )
    p_hk_status = hk_sub.add_parser(
        "status",
        help="Inspect current native Linux desktop shortcut registration and conflicts",
    )
    p_hk_status.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output",
    )
    p_hk_remove = hk_sub.add_parser(
        "remove",
        help="Remove only agent-voice-input GNOME/KDE shortcuts (preserves user shortcuts)",
    )
    p_hk_remove.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output",
    )
    p_int = sub.add_parser(
        "integrate",
        help="Safely inspect, install, or uninstall optional Claude Code / Codex / AGY session hooks",
    )
    p_int.add_argument(
        "--status",
        action="store_true",
        help="Read-only check of detected CLIs, current hook state, and platform necessity",
    )
    p_int.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview exact changes without modifying any files",
    )
    p_int.add_argument(
        "--cli",
        action="append",
        default=None,
        help="Target CLI(s): all, or claude/codex/agy/powershell (comma-separated or repeatable; default: all)",
    )
    p_int.add_argument(
        "--uninstall",
        action="store_true",
        help="Idempotently remove only agent-voice-input managed hooks",
    )
    p_int.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output",
    )
    for name, help_text in (
        ("daemon", "Run the voice input daemon in the foreground"),
        ("start", "Start the background daemon (idempotent if already running)"),
    ):
        _add_common_flags(sub.add_parser(name, help=help_text), is_sub=True)
    p_restart = sub.add_parser(
        "restart",
        help="Stop and restart the background daemon (waits for in-flight work; refuses while recording unless --force)",
    )
    _add_common_flags(p_restart, is_sub=True)
    p_restart.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Skip recording/in-flight busy checks and restart immediately",
    )
    _add_common_flags(
        sub.add_parser("stop", help="Stop the background daemon"),
        is_sub=True,
    )
    p_toggle = sub.add_parser("toggle", help="Toggle recording start/stop on the running daemon")
    _add_common_flags(p_toggle, is_sub=True)
    p_toggle.add_argument(
        "--desktop-hotkey",
        action="store_true",
        default=False,
        help="Mark trigger as coming from a desktop global shortcut (enables debounce & hotkey preflight)",
    )
    p_toggle.add_argument(
        "--tmux-socket",
        default="",
        help="Explicit tmux server socket path for targeted pane context and delivery",
    )
    p_toggle.add_argument(
        "--tmux-pane",
        default="",
        help="Explicit tmux pane ID (e.g. %%1) for targeted pane context and delivery",
    )
    p_toggle.add_argument(
        "--tmux-client-tty",
        default="",
        help="Explicit tmux client TTY path paired with --tmux-pane",
    )
    p_toggle.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output",
    )
    p_doc = sub.add_parser("doctor", help="Check audio bridge, native shim, credentials, and session binding")
    _add_common_flags(p_doc, is_sub=True)
    p_doc.add_argument(
        "--ping",
        action="store_true",
        help="Run online connectivity, auth, and short live-inference checks for active endpoints (30s timeout; pass --no-infer to skip live inference)",
    )
    p_doc.add_argument(
        "--no-infer",
        action="store_true",
        dest="no_infer",
        help="With --ping, verify connectivity/credentials only without sending a live inference probe",
    )
    p_doc.add_argument(
        "--remote",
        action="store_true",
        dest="remote_ping",
        help="Probe SSH connectivity and python3 readiness for configured [remote] hosts",
    )
    p_doc.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit redacted diagnostic report as JSON",
    )
    p_diag = sub.add_parser(
        "diagnose",
        help="Run read-only live diagnostics on daemon health, latency, cache hits, and logs",
    )
    _add_common_flags(p_diag, is_sub=True)
    p_diag.add_argument(
        "--last",
        type=int,
        default=None,
        help="Number of recent utterances to inspect (default: 10, or 100 with --hours)",
    )
    p_diag.add_argument(
        "--hours",
        type=_parse_diagnose_hours,
        default=None,
        help="Only include utterances from the last N hours (positive finite number; bounded to latest 500 diag records)",
    )
    p_diag.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable redacted JSON instead of Markdown",
    )
    p_diag.add_argument(
        "--runtime-dir",
        default="",
        help="Override runtime directory path",
    )
    p_diag.add_argument(
        "--window-title",
        default="",
        help="Optional window title hint for session matching check",
    )
    p_cancel = sub.add_parser("cancel", help="Cancel active recording or in-flight voice tasks")
    _add_common_flags(p_cancel, is_sub=True)
    p_cancel.add_argument(
        "--seq",
        dest="seq_id",
        type=int,
        default=None,
        help="Cancel only the task matching seq_id",
    )
    p_cancel.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output",
    )
    p_status = sub.add_parser(
        "status",
        help="Show running daemon status, active pipeline, and optional recent history",
    )
    _add_common_flags(p_status, is_sub=True)
    p_status.add_argument(
        "--history",
        nargs="?",
        const=10,
        type=int,
        default=None,
        help="Include last N redacted numeric records (default: 10)",
    )
    p_status.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output",
    )
    p_once = sub.add_parser(
        "once",
        help="Run a single recording or audio file through the transcription pipeline",
    )
    _add_common_flags(p_once, is_sub=True)
    p_once.add_argument("--file", "--wav", dest="wav_file", help="Input audio/WAV file instead of live mic")
    p_once.add_argument("--duration", type=float, default=4.0, help="Live capture seconds when --file is omitted")
    p_once.add_argument("--dry-run", action="store_true", help="Print Stage 1 & Stage 2 output without clipboard/paste")
    p_once.add_argument("--title", help="Optional window title override for session matching")
    p_retry = sub.add_parser(
        "retry",
        help="List or re-run saved failed voice recordings (default: copy to clipboard without auto-pasting; use --paste to auto-paste)",
        description=(
            "List or re-run saved failed voice recordings. By default, re-running a clip calls your "
            "configured cloud provider and copies recovered text persistently to the clipboard without "
            "auto-pasting into the foreground window; pass --paste to auto-paste, --print to also print "
            "to stdout when auto-pasted, or --dry-run to view without clipboard/paste."
        ),
    )
    _add_common_flags(p_retry, is_sub=True)
    p_retry.add_argument("target", nargs="?", default="", help="Optional 1-based index (1=newest), filename, substring, or path")
    p_retry.add_argument("-l", "--list", action="store_true", dest="list_only", help="List saved failed recordings without running")
    p_retry.add_argument("--dry-run", action="store_true", help="Print Stage 1 & Stage 2 output without clipboard/paste")
    p_retry.add_argument(
        "--paste",
        action="store_true",
        dest="paste",
        default=False,
        help="Automatically paste recovered text into the current foreground window (default: copy persistently to clipboard only)",
    )
    p_retry.add_argument(
        "--no-paste",
        action="store_false",
        dest="paste",
        help="Copy recovered text persistently to clipboard without auto-pasting (default; overrides an earlier --paste)",
    )
    p_retry.add_argument(
        "--print",
        action="store_true",
        dest="print_stdout",
        help="Print recovered text to stdout even when automatically pasted",
    )
    p_retry.add_argument("--title", help="Optional window title override for session matching")
    p_copy_last = sub.add_parser(
        "copy-last",
        help="Copy or inspect recent completed deliveries from daemon memory (up to 5 slots, never written to disk)",
        description=(
            "Copy a recent completed dictation from the running daemon's in-memory 5-slot ring buffer "
            "back to the system clipboard (default: latest #1, without printing text). "
            "Use --list to inspect safe metadata, or --print to write the text to stdout."
        ),
    )
    p_copy_last.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help="Path to config.toml or config.json",
    )
    p_copy_last.add_argument(
        "index",
        nargs="?",
        type=int,
        default=None,
        metavar="N",
        help="1-based index of recent delivery (1 = newest, default: 1)",
    )
    p_copy_last.add_argument(
        "-n",
        "--index",
        dest="index_opt",
        type=int,
        default=None,
        metavar="N",
        help="1-based index of recent delivery (1 = newest, same as positional N)",
    )
    p_copy_last_mode = p_copy_last.add_mutually_exclusive_group()
    p_copy_last_mode.add_argument(
        "-l",
        "--list",
        action="store_true",
        dest="list_only",
        help="List metadata of recent in-memory deliveries (zero text output)",
    )
    p_copy_last_mode.add_argument(
        "--print",
        action="store_true",
        dest="print_text",
        help="Print the selected recent delivery text to stdout without changing the clipboard",
    )
    p_hw = sub.add_parser(
        "hotwords",
        help="Manage personal hotwords & '<-' mishearing aliases (path, list, add [--pin] [--top] [--alias], remove [--pin] [--alias], check) and inspect Stage 1/2 budgets",
        description=(
            "Manage flat personal hotwords (default: ~/.agent-voice-input/hotwords/personal.txt; "
            "override via AGENT_VOICE_INPUT_HOME) with optional "
            "'!' pinning and 'CanonicalTerm <- mishearing1, mishearing2' aliases (add/remove --pin --alias), "
            "strict validation & lookup (check), and Stage 1/2 budget inspection. "
            "During Stage 2 text refinement, you can also add/remove terms & aliases or update casing by voice "
            "(e.g. 'add KestrelDB to hotwords', 'change FooBar to lowercase in hotwords')."
        ),
    )
    _add_common_flags(p_hw, is_sub=True)
    hw_sub = p_hw.add_subparsers(dest="hotwords_action", required=True)
    p_hw_path = hw_sub.add_parser(
        "path",
        help="Print personal.txt absolute path and hotwords/ symlink realpath info",
    )
    _add_common_flags(p_hw_path, is_sub=True)
    p_hw_path.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON output",
    )
    p_hw_list = hw_sub.add_parser(
        "list",
        help="Show personal hotwords (with '!' pins and '<-' aliases), Stage 1/2 budgets, and diagnostics",
    )
    _add_common_flags(p_hw_list, is_sub=True)
    p_hw_list.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON output",
    )
    p_hw_add = hw_sub.add_parser(
        "add",
        help="Add or update personal hotword(s), optionally pinned (--pin), top-inserted (--top), or with '<-' mishearing aliases (--alias)",
    )
    _add_common_flags(p_hw_add, is_sub=True)
    p_hw_add.add_argument(
        "terms",
        nargs="+",
        help="One or more canonical hotwords or phrases to add (pass a single term when using --alias)",
    )
    p_hw_add.add_argument(
        "--pin",
        action="store_true",
        default=False,
        help="Pin hotword(s) with '!' prefix for top Stage 1/2 priority (upgrades existing entries in place)",
    )
    p_hw_add.add_argument(
        "--top",
        action="store_true",
        default=False,
        help="Insert newly added hotword(s) at the top of their priority tier (existing entries are not moved)",
    )
    p_hw_add.add_argument(
        "--alias",
        action="append",
        default=[],
        help="Comma-separated ASR mishearing alias(es) for a single canonical term (repeatable, max 5 total; e.g. --alias '哈尼斯,哈尼思')",
    )
    p_hw_add.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON output",
    )
    p_hw_rm = hw_sub.add_parser(
        "remove",
        help="Remove hotword(s), or use --pin / --alias to unpin or delete specific aliases in place",
        description=(
            "Remove personal hotwords or modify pins/aliases in place:\n"
            "  - Whole-entry removal:   agent-voice-input hotwords remove TERM...\n"
            "  - Unpin only:            agent-voice-input hotwords remove TERM... --pin\n"
            "  - Remove alias(es) only: agent-voice-input hotwords remove TERM --alias a1,a2 [--pin]"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_common_flags(p_hw_rm, is_sub=True)
    p_hw_rm.add_argument("terms", nargs="+", help="One or more hotwords or phrases to remove (single term when using --alias)")
    p_hw_rm.add_argument(
        "--pin",
        action="store_true",
        default=False,
        help="Keep the hotword entry and remove only its leading '!' pin prefix",
    )
    p_hw_rm.add_argument(
        "--alias",
        action="append",
        default=[],
        help="Keep the hotword entry and remove only the specified comma-separated alias(es) (single term only; repeatable)",
    )
    p_hw_rm.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON output",
    )
    p_hw_check = hw_sub.add_parser(
        "check",
        help="Strictly validate personal.txt (non-zero exit on parser/write errors or warnings), or look up term(s)/alias(es)",
    )
    _add_common_flags(p_hw_check, is_sub=True)
    p_hw_check.add_argument(
        "terms",
        nargs="*",
        default=[],
        help="Optional canonical term(s) or mishearing alias(es) to inspect (line numbers, conflicts, and Stage 1/2 rank)",
    )
    p_hw_check.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON output",
    )
    p_kt = sub.add_parser(
        "key-test",
        help="Test global hotkey capture and display raw key/modifier events",
    )
    _add_common_flags(p_kt, is_sub=True)
    p_kt.add_argument("--seconds", type=int, default=10, help="Probe duration in seconds (Esc exits early)")
    p_kt.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output (native Linux)",
    )
    p_svc_inst = sub.add_parser(
        "install-service",
        help="Register zero-UAC Windows login autostart (HKCU\\...\\Run)",
    )
    p_svc_inst.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help="Path to config.toml or config.json to bind into the autostart command",
    )
    p_svc_inst.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output",
    )
    p_svc_uninst = sub.add_parser(
        "uninstall-service",
        help="Remove zero-UAC Windows login autostart (HKCU\\...\\Run)",
    )
    p_svc_uninst.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output",
    )
    p_svc_st = sub.add_parser(
        "service-status",
        help="Inspect zero-UAC Windows login autostart registration (HKCU\\...\\Run)",
    )
    p_svc_st.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help="Optional config path to compare against the registered autostart command",
    )
    p_svc_st.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output",
    )
    p_hook = sub.add_parser("session-hook", help="Update terminal OSC 2 title and session registry from Agent hook stdin")
    p_hook.add_argument("--cli", choices=("auto", "claude", "agy", "gemini"), default="auto", help="Source Agent CLI type")
    p_hook.add_argument("--quiet", action="store_true", help="Suppress JSON '{}' stdout (e.g. when called from statusline)")
    p_rctx = sub.add_parser("remote-ctx", help="Execute local read-only remote session probe from stdin JSON")
    p_rctx.add_argument("--raw-json", action="store_true", help="Emit plain UTF-8 JSON instead of framed gzip")
    p_tr = sub.add_parser(
        "transcribe",
        help="Stateless programmatic audio transcription from stdin JSON (zero desktop state)",
    )
    p_tr.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help="Path to config.toml or config.json",
    )
    p_tr.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Read one JSON request from stdin and emit one JSON response to stdout",
    )
    return parser


_ASCII_STREAM_ENCODINGS = frozenset({"ascii", "ansi-x3.4-1968", "us-ascii", "646", "c", "posix"})


def _normalize_enc_name(raw: str | None) -> str:
    return str(raw or "").strip().lower().replace("_", "-")


def _load_env_for_redaction(
    env: Mapping[str, str] | None,
    *,
    load_env_files_fn: Any,
    config_error_cls: type[Exception],
) -> Mapping[str, str]:
    """Return an env mapping for error redaction without re-raising ConfigError/OSError."""
    if env is not None:
        return env
    try:
        return load_env_files_fn()
    except (OSError, config_error_cls):
        return dict(os.environ)


def _configure_posix_ascii_stdio(env: Mapping[str, str] | None = None) -> None:
    """Upgrade stdio to UTF-8 only under POSIX ASCII locales when ``PYTHONIOENCODING`` is unset."""
    eff_env = os.environ if env is None else env
    if (eff_env.get("PYTHONIOENCODING") or "").strip():
        return
    if _normalize_enc_name(locale.getpreferredencoding(False)) not in _ASCII_STREAM_ENCODINGS:
        return
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if _normalize_enc_name(getattr(stream, "encoding", "")) in _ASCII_STREAM_ENCODINGS and callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except (AttributeError, OSError, ValueError):
                pass


def _recover_parsed_text_args(args: argparse.Namespace) -> None:
    """Recover UTF-8 text business arguments without mutating OS filesystem path arguments."""
    if getattr(args, "subcmd", None) == "hotwords":
        from .cli_common import _recover_utf8_surrogates

        if isinstance(getattr(args, "terms", None), list):
            args.terms = [_recover_utf8_surrogates(str(tok)) for tok in args.terms]
        if isinstance(getattr(args, "alias", None), list):
            args.alias = [_recover_utf8_surrogates(str(tok)) for tok in args.alias]
    for attr in ("window_title", "title"):
        val = getattr(args, attr, None)
        if isinstance(val, str) and val:
            from .cli_common import _recover_utf8_surrogates

            setattr(args, attr, _recover_utf8_surrogates(val))


def _parse_diagnose_hours(raw: str) -> float:
    from .diagnose import argparse_positive_hours

    return argparse_positive_hours(raw)


def _nonneg_int_metric(val: Any) -> int:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
        return max(0, int(round(val)))
    return 0


def _format_last_result_brief(rec: Mapping[str, Any]) -> str:
    """Render a strictly text-free, single-line numeric/status summary for a local diagnostic record."""
    from .cli_common import _format_safe_refiner_warning
    from .daemon_pipeline import sanitize_model_display
    from .inline_hotwords import cap_inline_hotword_reasons
    from .llm_common import cap_asr_retry_reasons

    seq = rec.get("seq_id")
    prefix = f"#{seq}" if seq is not None else "#-"
    ok_lbl = (
        "ok"
        if rec.get("ok")
        else (str(rec.get("skipped_reason") or rec.get("paste_reason") or "failed").strip() or "failed")
    )
    deliv = str(rec.get("delivery_status") or "").strip()
    if not deliv and rec.get("ok"):
        if rec.get("pasted"):
            deliv = "pasted"
        elif rec.get("clipboard"):
            deliv = "copied"
    parts: list[str] = [prefix, ok_lbl]
    if deliv:
        parts.append(deliv)
    tot_ms = rec.get("total_ms")
    if isinstance(tot_ms, (int, float)) and not isinstance(tot_ms, bool) and math.isfinite(tot_ms):
        parts.append(f"{int(round(tot_ms))}ms")
    fb = str(rec.get("refiner_fallback") or "").strip()
    raw_warn = str(rec.get("refiner_warning") or "").strip()
    if (fb and fb != "single_hop_passthrough") or raw_warn:
        if fb and fb != "single_hop_passthrough":
            parts.append(f"fallback={fb}")
        safe_mod = sanitize_model_display(rec.get("refiner_model"))
        if safe_mod:
            parts.append(f"model={safe_mod}")
        if safe_rsn := _format_safe_refiner_warning(raw_warn):
            parts.append(f"reason={safe_rsn}")
    q_wait = _nonneg_int_metric(rec.get("queue_wait_ms"))
    if q_wait > 0:
        parts.append(f"queue={q_wait}ms")
    lock_wait = _nonneg_int_metric(rec.get("refiner_lock_wait_ms"))
    if lock_wait > 0:
        parts.append(f"lock={lock_wait}ms")
    raw_retry_reasons = rec.get("asr_retry_reasons")
    retry_reasons = (
        cap_asr_retry_reasons(raw_retry_reasons)
        if isinstance(raw_retry_reasons, (list, tuple))
        else ()
    )
    asr_retries = _nonneg_int_metric(rec.get("asr_retries"))
    eff_retries = asr_retries if asr_retries > 0 else len(retry_reasons)
    if eff_retries > 0:
        if retry_reasons:
            rsn_csv = ",".join(retry_reasons)
            if eff_retries > len(retry_reasons):
                rsn_csv = f"{rsn_csv},+{eff_retries - len(retry_reasons)}"
            parts.append(f"asr_retries={eff_retries}({rsn_csv})")
        else:
            parts.append(f"asr_retries={eff_retries}")
    raw_hw_reasons = rec.get("inline_hotword_reasons")
    hw_reasons = (
        cap_inline_hotword_reasons(raw_hw_reasons)
        if isinstance(raw_hw_reasons, (list, tuple))
        else ()
    )
    if hw_reasons:
        parts.append(f"hw_reasons={','.join(hw_reasons)}")
    elif rec.get("inline_hotwords_error") is True:
        parts.append("hw_error")
    return " ".join(parts)


def _append_status_failed_audio(lines: list[str], resp: Mapping[str, Any]) -> None:
    failed_cnt = _nonneg_int_metric(resp.get("failed_audio_count"))
    if failed_cnt > 0:
        from .cli_common import _kv_line

        lines.append(
            _kv_line(
                "Failed",
                f"{failed_cnt} recoverable recording(s) (run 'agent-voice-input retry -l')",
            )
        )


def _append_status_recent_deliveries(lines: list[str], resp: Mapping[str, Any]) -> None:
    rec_cnt = _nonneg_int_metric(resp.get("recent_deliveries_count"))
    if rec_cnt > 0:
        from .cli_common import _kv_line

        lines.append(
            _kv_line(
                "Recovery",
                f"{rec_cnt} recent delivery(s) in memory (run 'agent-voice-input copy-last')",
            )
        )


def _append_status_history(
    lines: list[str],
    resp: Mapping[str, Any],
    *,
    show_history: bool,
) -> None:
    if not show_history:
        return
    recs = resp.get("recent_results")
    if not isinstance(recs, list):
        return
    from .cli_common import _KV_LABEL_WIDTH, _kv_line

    if not recs:
        lines.append(_kv_line("History", "0 recent records"))
        return
    lines.append(_kv_line("History", f"{len(recs)} record(s) (latest {len(recs)}):"))
    pad = " " * _KV_LABEL_WIDTH
    for rec in recs:
        if isinstance(rec, Mapping):
            lines.append(f"{pad}{_format_last_result_brief(rec)}")


def _format_status_human(
    resp: Mapping[str, Any],
    *,
    cfg: Config | None = None,
    creds: ProviderCredentials | None = None,
    env: Mapping[str, str] | None = None,
    show_history: bool = False,
    cfg_warn: str = "",
    cfg_flag: str = "",
    cfg_fix: str = "",
) -> list[str]:
    """Render ``status`` response as aligned human-readable rows (never emits spoken prose)."""
    from .cli_common import (
        _format_codex_cli_audio_quota_notice,
        _format_codex_cli_upgrade_tip,
        _format_pipeline_rows,
        _kv_line,
    )
    from .config import format_archive_summary

    lines: list[str] = []
    if resp.get("ok"):
        pid = resp.get("pid") or "-"
        state = str(resp.get("state") or "idle")
        ver = str(resp.get("version") or "").strip()
        pending = int(resp.get("pending_count") or 0)
        bits = [f"pid={pid}", f"state={state}"]
        if ver:
            bits.append(f"v{ver}")
        if pending > 0:
            bits.append(f"pending={pending}")
        lines.append(_kv_line("Daemon", f"running ({', '.join(bits)})"))

        pipe = resp.get("pipeline")
        if isinstance(pipe, Mapping) and pipe:
            lines.extend(_format_pipeline_rows(pipe, cfg=cfg, creds=creds, include_effort=True))
            if codex_quota := _format_codex_cli_audio_quota_notice(pipe):
                lines.append(_kv_line("Quota", codex_quota))

        live_hk = resp.get("hotkey")
        if isinstance(live_hk, Mapping) and live_hk.get("backend") == "linux_desktop":
            desktop = str(live_hk.get("desktop") or "").strip()
            desk_lbl = (
                "KDE Plasma"
                if desktop == "kde"
                else ("GNOME" if desktop == "gnome" else (desktop or "Linux desktop"))
            )
            scope = (
                str(live_hk.get("scope") or "").strip().lower()
                or ((cfg.hotkey.scope or "").strip().lower() if cfg is not None else "")
                or "all"
            )
            toggle_key = str(live_hk.get("key") or "").strip()
            cancel_key = str(live_hk.get("cancel_key") or "").strip()
            if live_hk.get("query_failed"):
                lines.append(
                    _kv_line(
                        "Hotkey",
                        f"query failed ({desk_lbl}, scope={scope}; run 'agent-voice-input hotkey status' to inspect)",
                    )
                )
            elif live_hk.get("configured") and toggle_key:
                cancel_part = f", cancel={cancel_key}" if cancel_key else ""
                if live_hk.get("command_valid") is False:
                    lines.append(
                        _kv_line(
                            "Hotkey",
                            f"{toggle_key} ({desk_lbl} shortcut{cancel_part}, command invalid — run 'agent-voice-input hotkey setup')",
                        )
                    )
                else:
                    lines.append(
                        _kv_line("Hotkey", f"{toggle_key} ({desk_lbl} shortcut{cancel_part}, scope={scope})")
                    )
            elif live_hk.get("manual_required") or desktop not in ("gnome", "kde"):
                lines.append(
                    _kv_line(
                        "Hotkey",
                        f"desktop shortcut / CLI 'toggle' ({desk_lbl}, scope={scope}; run 'agent-voice-input hotkey status' for commands)",
                    )
                )
            elif live_hk.get("live_queried") is False:
                lines.append(
                    _kv_line(
                        "Hotkey",
                        f"desktop shortcut ({desk_lbl}, scope={scope}; run 'agent-voice-input hotkey status' to inspect)",
                    )
                )
            else:
                lines.append(
                    _kv_line(
                        "Hotkey",
                        f"not configured ({desk_lbl}; run 'agent-voice-input hotkey setup')",
                    )
                )
        elif isinstance(live_hk, Mapping) and live_hk:
            hk = (
                str(live_hk.get("key") or "").strip()
                or ((cfg.hotkey.key or "").strip() if cfg is not None else "")
                or "RControl"
            )
            mode = (
                str(live_hk.get("trigger_mode") or "").strip().lower()
                or ((cfg.hotkey.trigger_mode or "").strip().lower() if cfg is not None else "")
                or "tap_toggle"
            )
            scope = (
                str(live_hk.get("scope") or "").strip().lower()
                or ((cfg.hotkey.scope or "").strip().lower() if cfg is not None else "")
                or "all"
            )
            lines.append(_kv_line("Hotkey", f"{hk} ({mode}, scope={scope})"))
        elif isinstance(live_hk, str) and live_hk.strip():
            hk = live_hk.strip()
            mode = ((cfg.hotkey.trigger_mode or "").strip().lower() if cfg is not None else "") or "tap_toggle"
            scope = ((cfg.hotkey.scope or "").strip().lower() if cfg is not None else "") or "all"
            lines.append(_kv_line("Hotkey", f"{hk} ({mode}, scope={scope})"))
        elif cfg is not None:
            hk = (cfg.hotkey.key or "RControl").strip() or "RControl"
            mode = (cfg.hotkey.trigger_mode or "tap_toggle").strip().lower()
            scope = (cfg.hotkey.scope or "all").strip().lower()
            lines.append(_kv_line("Hotkey", f"{hk} ({mode}, scope={scope})"))

        shim_ok = resp.get("shim_ok")
        if shim_ok is True:
            lines.append(_kv_line("Bridge", "OK"))
        elif shim_ok is False:
            se = str(resp.get("shim_error") or "unavailable").strip()
            lines.append(_kv_line("Bridge", f"degraded ({se})"))

        hw = resp.get("hotwords")
        if isinstance(hw, Mapping) and hw:
            total = hw.get("total", 0)
            kept = hw.get("kept", 0)
            dropped = hw.get("dropped_count", 0)
            warns = hw.get("warnings_count", 0)
            max_items = hw.get("max_items")
            hw_bits = [f"{kept}/{total} active"]
            if max_items is not None:
                hw_bits[0] += f" (cap {max_items})"
            if dropped:
                hw_bits.append(f"dropped={dropped}")
            if warns:
                hw_bits.append(f"warnings={warns}")
            lines.append(_kv_line("Hotwords", ", ".join(hw_bits)))

        arch = resp.get("archive")
        if isinstance(arch, Mapping):
            lines.append(_kv_line("Archive", format_archive_summary(arch)))
        elif cfg is not None:
            lines.append(_kv_line("Archive", format_archive_summary(cfg.archive)))

        _append_status_failed_audio(lines, resp)
        _append_status_recent_deliveries(lines, resp)

        last_res = resp.get("last_result")
        if isinstance(last_res, Mapping) and last_res:
            lines.append(_kv_line("Last", _format_last_result_brief(last_res)))

        _append_status_history(lines, resp, show_history=show_history)

        if codex_tip := _format_codex_cli_upgrade_tip(pipe, cfg=cfg, env=env):
            lines.append(_kv_line("Tip", codex_tip))

        drift_notices: list[str] = []
        if resp.get("code_drift"):
            drift_notices.append(
                str(resp.get("drift_warning") or "code or version drifted").strip()
            )
        if resp.get("config_drift"):
            cfg_rsn = str(
                resp.get("config_drift_reason") or "config.toml/.env changed since daemon start"
            ).strip()
            drift_notices.append(cfg_rsn)
        if drift_notices:
            lines.append(_kv_line("Notice", "; ".join(drift_notices)))
            mac_hint = (
                " (from a local macOS GUI terminal)"
                if (resp.get("config_drift") and sys.platform == "darwin")
                else ""
            )
            lines.append(_kv_line("Fix:", f"run 'agent-voice-input restart{cfg_flag}'{mac_hint}"))
        return lines

    state = str(resp.get("state") or "stopped").strip() or "stopped"
    pid = resp.get("pid")
    err = str(resp.get("error") or "").strip()
    if state == "stopped":
        lines.append(_kv_line("Daemon", "not running (stopped)"))
        if cfg_warn:
            lines.append(_kv_line("Config", f"WARN ({cfg_warn})"))
            fix_msg = cfg_fix or (
                f"fix the config error above (or run 'agent-voice-input init{cfg_flag} --force' to reset config.toml; .env and hotwords/personal.txt are preserved), then run 'agent-voice-input start'"
            )
            lines.append(_kv_line("Fix:", fix_msg))
        else:
            lines.append(_kv_line("Fix:", "run 'agent-voice-input start'"))
    elif state == "unresponsive":
        lines.append(_kv_line("Daemon", f"unresponsive (pid={pid or '-'})"))
        if err:
            lines.append(_kv_line("Detail", err))
        if cfg_warn:
            lines.append(_kv_line("Config", f"WARN ({cfg_warn})"))
        lines.append(_kv_line("Fix:", "run 'agent-voice-input diagnose' or 'agent-voice-input restart'"))
    else:
        lines.append(_kv_line("Daemon", f"error ({err or 'control socket error'})"))
        if cfg_warn:
            lines.append(_kv_line("Config", f"WARN ({cfg_warn})"))
        lines.append(_kv_line("Fix:", "run 'agent-voice-input doctor' or 'agent-voice-input restart'"))

    arch_off = resp.get("archive")
    if isinstance(arch_off, Mapping):
        lines.append(_kv_line("Archive", format_archive_summary(arch_off)))
    elif cfg is not None:
        lines.append(_kv_line("Archive", format_archive_summary(cfg.archive)))

    _append_status_failed_audio(lines, resp)
    _append_status_history(lines, resp, show_history=show_history)
    return lines


def _format_control_action_human(cmd: str, resp: Mapping[str, Any]) -> str:
    """Render ``toggle`` or ``cancel`` control response as a concise single-line summary."""
    from .cli_common import _kv_line

    state = str(resp.get("state") or "").strip()
    if cmd == "toggle":
        if resp.get("ok"):
            seq = resp.get("seq_id")
            st_lbl = state or "ok"
            return _kv_line("Daemon", f"{st_lbl} (seq={seq})" if seq is not None else st_lbl)
        ignored = str(resp.get("ignored") or "").strip()
        if ignored == "queue_full" and not resp.get("error"):
            return _kv_line("Daemon", "ignored (queue_full; wait for pending utterances to finish)")
        if ignored and not resp.get("error"):
            return _kv_line("Daemon", f"ignored ({ignored})")
        err = str(resp.get("error") or resp.get("skipped_reason") or "failed").strip()
        return _kv_line("Daemon", f"toggle failed ({err})")

    if resp.get("ok"):
        ids = resp.get("cancelled_ids")
        if isinstance(ids, list) and ids:
            id_csv = ",".join(str(x) for x in ids)
            st_sfx = f", state={state}" if state else ""
            return _kv_line("Daemon", f"cancelled (seq={id_csv}{st_sfx})")
        if resp.get("dismissed_toast"):
            st_sfx = f" (state={state})" if state else ""
            return _kv_line("Daemon", f"dismissed active alert{st_sfx}")
        reason = str(resp.get("reason") or "nothing active").strip()
        st_sfx = f", state={state}" if state else ""
        return _kv_line("Daemon", f"not cancelled ({reason}{st_sfx})")
    ignored = str(resp.get("ignored") or "").strip()
    if ignored and not resp.get("error"):
        return _kv_line("Daemon", f"cancel ignored ({ignored})")
    err = str(resp.get("error") or resp.get("skipped_reason") or "failed").strip()
    return _kv_line("Daemon", f"cancel failed ({err})")


def _format_python_version_error() -> str:
    ver = "{0}.{1}.{2}".format(
        sys.version_info[0], sys.version_info[1], sys.version_info[2]
    )
    return (
        "agent-voice-input requires Python 3.10+ (found {0} at {1}).\n"
        "Fix: install Python 3.10+ (macOS: 'brew install python'), "
        "or install with uv (auto-manages Python): 'uv tool install agent-voice-input'.\n".format(
            ver, sys.executable
        )
    )


def _format_config_error_recovery_hint(
    exc: Any,
    *,
    config_arg: str = "",
    env: Mapping[str, str] | None = None,
    for_offline_status: bool = False,
) -> str:
    """Build a targeted recovery hint for ConfigError without suggesting unsafe init --force resets."""
    from .cli_common import _is_personal_hotwords_target
    from .config import expand_user_path

    raw_err = str(exc)
    src_kind = str(getattr(exc, "source_kind", "") or "").strip()
    src_path_str = str(getattr(exc, "source_path", "") or "").strip()
    src_env = os.environ if env is None else env

    if raw_err.startswith(("AGENT_VOICE_INPUT_HOME ", "AGENT_VOICE_INPUT_RUNTIME_DIR ")):
        return (
            "fix the environment path error above, then run 'agent-voice-input start'"
            if for_offline_status
            else ""
        )

    if src_kind == "env_encoding" or raw_err.startswith("cannot decode env file "):
        env_lbl = src_path_str or ".env"
        if for_offline_status:
            return f"re-save {env_lbl} as UTF-8, then run 'agent-voice-input start'"
        return f"Hint: re-save {env_lbl} as UTF-8 (plain UTF-8 encoding) and retry."

    eff_cfg_str = config_arg.strip() or str(src_env.get("AGENT_VOICE_INPUT_CONFIG") or "").strip()
    target_path: Path | None = None
    if src_path_str:
        target_path = Path(src_path_str)
    elif eff_cfg_str:
        target_path = expand_user_path(eff_cfg_str, env=src_env)

    if _is_personal_hotwords_target(target_path, src_env):
        if for_offline_status:
            return (
                "pass a config.toml path (or omit --config) instead of hotwords/personal.txt, "
                "then run 'agent-voice-input start'"
            )
        return (
            "Hint: hotwords/personal.txt is your personal hotwords file, not a config file; "
            "pass a config.toml path or omit --config."
        )

    if src_kind == "json" or (target_path is not None and target_path.suffix.lower() == ".json"):
        json_lbl = src_path_str or eff_cfg_str or "the JSON config file"
        if for_offline_status:
            return f"fix the JSON syntax/values in {json_lbl}, then run 'agent-voice-input start'"
        return (
            f"Hint: fix the JSON syntax/values in {json_lbl} and retry "
            "('init' only generates TOML configs)."
        )

    if target_path is not None and target_path.name.lower() in (".env", ".gitignore"):
        if for_offline_status:
            return (
                f"pass a config.toml path (or omit --config) instead of {target_path.name}, "
                "then run 'agent-voice-input start'"
            )
        return (
            f"Hint: {target_path.name} is not a TOML config file; "
            "pass a config.toml path or omit --config."
        )

    is_explicit_toml = (
        src_kind == "toml"
        and (target_path is None or target_path.suffix.lower() == ".toml")
    )
    if is_explicit_toml:
        cfg_flag = f" --config {shlex.quote(config_arg.strip())}" if config_arg.strip() else ""
        if for_offline_status:
            return (
                f"fix the config error above (or run 'agent-voice-input init{cfg_flag} --force' "
                "to reset config.toml; .env and hotwords/personal.txt are preserved), "
                "then run 'agent-voice-input start'"
            )
        return (
            f"Hint: check your config file syntax/values above, or run "
            f"'agent-voice-input init{cfg_flag} --force' to reset config.toml "
            "(.env and hotwords/personal.txt are preserved)."
        )

    if src_kind == "other" or (
        target_path is not None and target_path.suffix.lower() not in ("", ".toml", ".json")
    ):
        other_lbl = src_path_str or eff_cfg_str or "the target file"
        if for_offline_status:
            return (
                f"check your --config path ({other_lbl}) or fix the file directly, "
                "then run 'agent-voice-input start'"
            )
        return (
            f"Hint: check your --config path ({other_lbl}) or fix the file directly "
            "(pass a .toml config file or omit --config)."
        )

    return (
        "fix the config error above, then run 'agent-voice-input start'"
        if for_offline_status
        else ""
    )


def main(argv: list[str] | None = None) -> int:
    if sys.version_info < (3, 10):
        sys.stderr.write(_format_python_version_error())
        return 1
    _configure_posix_ascii_stdio()
    args = _build_parser().parse_args(argv)
    _recover_parsed_text_args(args)
    if args.subcmd == "session-hook":
        from .session_title import run_session_hook

        return run_session_hook(cli_mode=args.cli, quiet_stdout=args.quiet)
    if args.subcmd == "remote-ctx":
        from ._remote_probe import pack_probe_stdout, run_probe

        raw_in = sys.stdin.buffer.read(131072)
        req_obj = json.loads(raw_in.decode("utf-8")) if raw_in.strip() else {}
        resp_obj = run_probe(req_obj if isinstance(req_obj, Mapping) else {})
        if args.raw_json or (isinstance(req_obj, Mapping) and req_obj.get("raw_json")):
            sys.stdout.buffer.write(
                json.dumps(resp_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
            )
        else:
            sys.stdout.buffer.write(pack_probe_stdout(resp_obj))
        sys.stdout.buffer.flush()
        return 0
    if args.subcmd == "transcribe":
        from .transcribe import cmd_transcribe

        unsupported_flags = tuple(
            flag
            for attr, _cfg_key, flag in _COMMON_OVERRIDE_SPECS
            if getattr(args, attr, None) is not None
        )
        return cmd_transcribe(
            as_json=bool(getattr(args, "as_json", False)),
            config_path=getattr(args, "config", None),
            unsupported_flags=unsupported_flags,
        )

    from contextlib import ExitStack
    from .config import (
        ConfigError,
        get_runtime_dir,
        load_config,
        load_env_files,
        redact_secrets,
    )
    from .control_ipc import DaemonAlreadyRunningError, managed_daemon_log_context

    if args.subcmd == "auth":
        from .cli_auth import _cmd_auth

        return _cmd_auth(args, env=dict(os.environ))
    if args.subcmd == "integrate":
        from .cli_setup import _cmd_integrate

        return _cmd_integrate(
            status=bool(getattr(args, "status", False)),
            dry_run=bool(getattr(args, "dry_run", False)),
            cli_targets=getattr(args, "cli", None),
            uninstall=bool(getattr(args, "uninstall", False)),
            as_json=bool(getattr(args, "as_json", False)),
            env=dict(os.environ),
        )
    if args.subcmd == "hotkey":
        from .cli_setup import _cmd_hotkey

        return _cmd_hotkey(
            action=str(getattr(args, "hotkey_action", "") or ""),
            binding=getattr(args, "binding", None),
            cancel_binding=getattr(args, "cancel_binding", None),
            no_cancel=bool(getattr(args, "no_cancel", False)),
            force=bool(getattr(args, "force", False)),
            as_json=bool(getattr(args, "as_json", False)),
            env=dict(os.environ),
        )
    if args.subcmd == "install-service":
        from .cli_service import _cmd_install_service

        return _cmd_install_service(args, env=dict(os.environ))
    if args.subcmd == "uninstall-service":
        from .cli_service import _cmd_uninstall_service

        return _cmd_uninstall_service(args, env=dict(os.environ))
    if args.subcmd == "service-status":
        from .cli_service import _cmd_service_status

        return _cmd_service_status(args, env=dict(os.environ))
    if args.subcmd == "init":
        from .cli_setup import _cmd_init

        try:
            return _cmd_init(
                config_path=getattr(args, "config", None),
                force=bool(args.force),
                asr_provider=getattr(args, "asr", None),
                refiner_provider=getattr(args, "refiner", None),
                hotkey=getattr(args, "hotkey", None),
                setup_hotkey=getattr(args, "setup_hotkey", None),
            )
        except ConfigError as exc:
            eff_env = _load_env_for_redaction(None, load_env_files_fn=load_env_files, config_error_cls=ConfigError)
            print(f"config error: {redact_secrets(str(exc), eff_env)}", file=sys.stderr)
            return 2
        except Exception as exc:
            eff_env = _load_env_for_redaction(None, load_env_files_fn=load_env_files, config_error_cls=ConfigError)
            print(f"error: {redact_secrets(str(exc), eff_env)}", file=sys.stderr)
            return 1
    ov = {
        cfg_key: getattr(args, attr)
        for attr, cfg_key, _flag in _COMMON_OVERRIDE_SPECS
        if getattr(args, attr, None)
    }
    cfg: Config | None = None
    env: dict[str, str] | None = None
    log_stack = ExitStack()
    if args.subcmd == "daemon":
        try:
            try:
                log_env = load_env_files(None, config_path=getattr(args, "config", None))
            except (OSError, ConfigError):
                log_env = dict(os.environ)
            rt_for_log = get_runtime_dir(log_env, create=False)
            log_stack.enter_context(managed_daemon_log_context(rt_for_log, env=log_env))
        except Exception:
            pass
    try:
        if args.subcmd == "stop":
            from .cli_run import _cmd_stop

            try:
                env = load_env_files(None)
            except (OSError, ConfigError):
                env = dict(os.environ)
            return _cmd_stop(env)
        if args.subcmd == "copy-last":
            from .cli_run import _cmd_copy_last

            try:
                env = load_env_files(None, config_path=getattr(args, "config", None))
            except (OSError, ConfigError):
                env = dict(os.environ)
            return _cmd_copy_last(args, env)
        if args.subcmd == "status":
            from .audio_proc import list_failed_audios
            from .cli_common import (
                _format_cli_config_flag,
                _is_macbook_laptop,
                _json_dumps_stdout,
                _kv_line,
            )
            from .config import format_archive_status_dict, resolve_credentials
            from .control_ipc import (
                describe_daemon_drift,
                probe_daemon_status,
                read_diag_history,
            )

            try:
                env = load_env_files(None, config_path=getattr(args, "config", None))
            except (OSError, ConfigError):
                env = dict(os.environ)
            rt_dir_st = get_runtime_dir(env, create=False)
            cfg_warn = ""
            cfg_exc: ConfigError | None = None
            try:
                cfg, env = load_config(
                    config_path=getattr(args, "config", None),
                    cli_overrides=ov,
                    is_macbook=_is_macbook_laptop(),
                )
            except ConfigError as exc:
                cfg = None
                cfg_exc = exc
                cfg_warn = str(exc)

            as_json = bool(getattr(args, "as_json", False))
            raw_hist = getattr(args, "history", None)
            hist_limit = max(0, min(500, int(raw_hist))) if raw_hist is not None else None
            resp = probe_daemon_status(rt_dir_st, timeout_sec=8.0, history=hist_limit)
            resp["failed_audio_count"] = len(list_failed_audios(rt_dir_st))
            if resp.get("ok"):
                from .config import compute_config_signature, resolve_config_source_path

                if "archive" not in resp and cfg is not None:
                    resp["archive"] = format_archive_status_dict(cfg.archive)
                cfg_arg_st = getattr(args, "config", None)
                cfg_arg_for_sig = cfg_arg_st or (
                    cfg.config_path if cfg is not None and cfg.config_path else None
                )
                cur_cfg_sig = compute_config_signature(cfg_arg_for_sig, env)
                cur_cfg_path = resolve_config_source_path(cfg_arg_for_sig, env)
                cfg_flag_st = _format_cli_config_flag(cfg_arg_st, env)
                drift = describe_daemon_drift(
                    resp,
                    current_config_sig=cur_cfg_sig,
                    current_config_path=cur_cfg_path,
                )
                resp["code_drift"] = bool(drift["drifted"])
                resp["config_drift"] = bool(drift["config_drift"])
                resp["config_drift_reason"] = str(drift["config_drift_reason"] or "")
                if drift["drifted"]:
                    resp["current_version"] = drift["current_version"]
                    resp["current_build_id"] = drift["current_build_id"]
                    resp["drift_warning"] = f"{drift['reason']}; run 'agent-voice-input restart{cfg_flag_st}'"
                if as_json:
                    print(_json_dumps_stdout(resp, indent=2))
                else:
                    status_view: dict[str, Any] = dict(resp)
                    live_hk = status_view.get("hotkey")
                    if (
                        isinstance(live_hk, Mapping)
                        and live_hk.get("backend") == "linux_desktop"
                        and live_hk.get("live_queried") is False
                    ):
                        from .linux_hotkeys import describe_linux_hotkey_status

                        hk_scope = (
                            str(live_hk.get("scope") or "").strip().lower()
                            or ((cfg.hotkey.scope or "").strip().lower() if cfg is not None else "")
                            or "all"
                        )
                        status_view["hotkey"] = describe_linux_hotkey_status(env, scope=hk_scope)
                    creds_st = resolve_credentials(cfg, env) if cfg is not None else None
                    for line in _format_status_human(
                        status_view,
                        cfg=cfg,
                        creds=creds_st,
                        env=env,
                        show_history=(hist_limit is not None),
                        cfg_flag=cfg_flag_st,
                    ):
                        print(line)
                    if cfg_warn:
                        print(_kv_line("Config", f"WARN ({redact_secrets(cfg_warn, env)})"))
                return 0
            if resp.get("error"):
                resp["error"] = redact_secrets(str(resp["error"]), env, cfg=cfg)
            if "archive" not in resp and cfg is not None:
                resp["archive"] = format_archive_status_dict(cfg.archive)
            if hist_limit is not None:
                disk_hist = read_diag_history(rt_dir_st, limit=hist_limit)
                resp["last_result"] = dict(disk_hist[-1]) if disk_hist else {}
                resp["recent_results"] = disk_hist
            if as_json:
                print(_json_dumps_stdout(resp, indent=2))
            else:
                cfg_arg_st = str(getattr(args, "config", "") or "").strip()
                cfg_flag_st = f" --config {shlex.quote(cfg_arg_st)}" if cfg_arg_st else ""
                cfg_fix_st = (
                    redact_secrets(
                        _format_config_error_recovery_hint(
                            cfg_exc,
                            config_arg=cfg_arg_st,
                            env=env,
                            for_offline_status=True,
                        ),
                        env,
                    )
                    if cfg_exc is not None
                    else ""
                )
                for line in _format_status_human(
                    resp,
                    cfg=cfg,
                    creds=None,
                    show_history=(hist_limit is not None),
                    cfg_warn=(redact_secrets(cfg_warn, env) if cfg_warn else ""),
                    cfg_flag=cfg_flag_st,
                    cfg_fix=cfg_fix_st,
                ):
                    print(line)
            return 1

        raw_cfg_arg = getattr(args, "config", None)
        pre_load_cfg_sig = ""
        pre_load_cfg_source = ""
        if args.subcmd == "daemon":
            from .config import compute_config_signature, resolve_config_source_path

            pre_load_cfg_sig = compute_config_signature(raw_cfg_arg, os.environ)
            pre_load_cfg_source = resolve_config_source_path(raw_cfg_arg, os.environ)
        from .cli_common import _is_macbook_laptop, _json_dumps_stdout

        cfg, env = load_config(
            config_path=raw_cfg_arg,
            cli_overrides=ov,
            is_macbook=_is_macbook_laptop(),
        )
        if args.subcmd == "daemon":
            from .cli_run import _sanitize_daemon_tmux_env
            from .config import validate_local_cli_refiner_config
            from .daemon import VoiceInputDaemon

            daemon_env = _sanitize_daemon_tmux_env(env)
            validate_local_cli_refiner_config(cfg, daemon_env)
            VoiceInputDaemon(
                cfg,
                env=daemon_env,
                config_sig=pre_load_cfg_sig,
                config_path=pre_load_cfg_source,
            ).serve_forever()
            return 0
        if args.subcmd == "start":
            from .cli_run import _cmd_start

            return _cmd_start(args, env, cfg=cfg)
        if args.subcmd == "restart":
            from .cli_run import (
                _build_daemon_child_env,
                _cmd_start,
                _cmd_stop,
                _guard_restart_if_busy,
                _linux_desktop_preflight,
                _macos_gui_preflight,
                _probe_pid_liveness,
                _read_pid_file,
                _wait_daemon_lock_free,
            )
            from .config import validate_local_cli_refiner_config

            validate_local_cli_refiner_config(cfg, env)
            mac_preflight = _macos_gui_preflight(cfg, env, _build_daemon_child_env(os.environ))
            if mac_preflight.blocked_non_gui:
                print(mac_preflight.block_error, file=sys.stderr, flush=True)
                return 1
            if linux_err := _linux_desktop_preflight(env, require_verified_x11=True):
                print(linux_err, file=sys.stderr, flush=True)
                return 1
            rt_dir_rst = get_runtime_dir(env, create=False)
            locked = False
            prev_pid: int | None = None
            has_running_sign = False
            if rt_dir_rst.is_dir():
                from .control_ipc import _inspect_daemon_lock_holder, has_control_endpoint

                locked, holder_pid = _inspect_daemon_lock_holder(rt_dir_rst)
                if locked and holder_pid is not None and holder_pid > 0:
                    prev_pid = holder_pid
                else:
                    cand_pid = _read_pid_file(rt_dir_rst / "daemon.pid")
                    if cand_pid > 0 and _probe_pid_liveness(cand_pid) == "alive":
                        prev_pid = cand_pid
                has_running_sign = (
                    prev_pid is not None
                    or locked
                    or has_control_endpoint(rt_dir_rst)
                )
            observed_pids: list[int] = []
            if not bool(getattr(args, "force", False)) and has_running_sign:
                rc_busy = _guard_restart_if_busy(
                    rt_dir_rst,
                    expected_pid=prev_pid,
                    observed_pid_out=observed_pids,
                )
                if rc_busy != 0:
                    return rc_busy
            target_stop_pid = prev_pid if prev_pid is not None else (observed_pids[-1] if observed_pids else None)
            rc_stop = _cmd_stop(env, quiet=True, expected_pid=target_stop_pid)
            if rc_stop != 0:
                return rc_stop
            if not _wait_daemon_lock_free(rt_dir_rst, timeout_sec=2.0):
                print(
                    "error: previous daemon still holds daemon.lock; run 'agent-voice-input stop' and retry",
                    file=sys.stderr,
                )
                return 1
            return _cmd_start(
                args,
                env,
                cfg=cfg,
                restarted_from_pid=target_stop_pid,
                macos_preflight=mac_preflight,
            )
        if args.subcmd in ("toggle", "cancel"):
            from .control_ipc import send_control_command

            as_json = bool(getattr(args, "as_json", False))
            ctrl_timeout = FAST_IPC_TIMEOUTS[args.subcmd]
            rt_dir_st = get_runtime_dir(env, create=False)
            ctrl_req: dict[str, Any] = {"cmd": args.subcmd}
            if args.subcmd == "toggle":
                if bool(getattr(args, "desktop_hotkey", False)):
                    ctrl_req["desktop_hotkey"] = True
                if tmux_sock := str(getattr(args, "tmux_socket", "") or "").strip():
                    ctrl_req["tmux_socket"] = tmux_sock
                if tmux_pane := str(getattr(args, "tmux_pane", "") or "").strip():
                    ctrl_req["tmux_pane"] = tmux_pane
                if tmux_tty := str(getattr(args, "tmux_client_tty", "") or "").strip():
                    ctrl_req["tmux_client_tty"] = tmux_tty
            elif getattr(args, "seq_id", None) is not None:
                ctrl_req["seq_id"] = int(args.seq_id)
            try:
                resp = send_control_command(
                    rt_dir_st,
                    ctrl_req,
                    timeout_sec=ctrl_timeout,
                )
                if as_json:
                    print(_json_dumps_stdout(resp, indent=2))
                else:
                    print(_format_control_action_human(args.subcmd, resp))
                return 0 if resp.get("ok") else 1
            except Exception as exc:
                msg = (
                    "agent-voice-input daemon control request timed out"
                    if isinstance(exc, (TimeoutError, socket.timeout))
                    else "agent-voice-input daemon is not running (run 'agent-voice-input start' first)"
                )
                print(msg, file=sys.stderr)
                return 1
        if args.subcmd == "once":
            from .cli_run import _cmd_once

            return _cmd_once(args, cfg, env)
        if args.subcmd == "retry":
            from .cli_run import _cmd_retry

            return _cmd_retry(args, cfg, env)
        if args.subcmd == "hotwords":
            from .cli_hotwords import _cmd_hotwords

            return _cmd_hotwords(args, cfg, env)
        if args.subcmd == "doctor":
            from .cli_doctor import _cmd_doctor

            return _cmd_doctor(
                cfg,
                env,
                ping=bool(getattr(args, "ping", False)),
                remote_ping=bool(getattr(args, "remote_ping", False)),
                no_infer=bool(getattr(args, "no_infer", False)),
                as_json=bool(getattr(args, "as_json", False)),
                config_arg=getattr(args, "config", None),
            )
        if args.subcmd == "diagnose":
            from .diagnose import run_diagnose_command

            return run_diagnose_command(
                cfg,
                env,
                runtime_dir=str(getattr(args, "runtime_dir", "") or ""),
                window_title=str(getattr(args, "window_title", "") or ""),
                last=getattr(args, "last", None),
                hours=getattr(args, "hours", None),
                config_arg=getattr(args, "config", None),
                as_json=bool(getattr(args, "as_json", False)),
            )
        if args.subcmd == "key-test":
            if sys.platform == "darwin":
                from .platform_macos import run_macos_key_test

                return run_macos_key_test(cfg, seconds=args.seconds, env=env)
            from .platform_windows import is_native_windows

            if is_native_windows():
                from .platform_windows import run_windows_key_test

                return run_windows_key_test(cfg, seconds=args.seconds, env=env)
            from .platform_wsl import is_wsl

            if is_wsl(env):
                from .platform_wsl import run_key_test

                return run_key_test(cfg, seconds=args.seconds)
            from .cli_run import _cmd_linux_key_test

            return _cmd_linux_key_test(env, as_json=bool(getattr(args, "as_json", False)))
    except DaemonAlreadyRunningError as exc:
        pid_tag = f" (pid={exc.pid})" if exc.pid else ""
        print(
            f"agent-voice-input daemon is already running{pid_tag}; "
            "run 'agent-voice-input restart' or 'agent-voice-input stop'",
            file=sys.stderr,
        )
        return 1
    except ConfigError as exc:
        eff_env = _load_env_for_redaction(env, load_env_files_fn=load_env_files, config_error_cls=ConfigError)
        raw_err = str(exc)
        print(f"config error: {redact_secrets(raw_err, eff_env, cfg=cfg)}", file=sys.stderr)
        if cfg is None and getattr(args, "subcmd", None) != "init":
            cfg_arg = str(getattr(args, "config", "") or "").strip()
            hint = _format_config_error_recovery_hint(
                exc,
                config_arg=cfg_arg,
                env=eff_env,
                for_offline_status=False,
            )
            if hint:
                print(redact_secrets(hint, eff_env, cfg=cfg), file=sys.stderr)
        return 2
    except Exception as exc:
        eff_env = _load_env_for_redaction(env, load_env_files_fn=load_env_files, config_error_cls=ConfigError)
        print(f"error: {redact_secrets(str(exc), eff_env, cfg=cfg)}", file=sys.stderr)
        return 1
    finally:
        log_stack.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
