"""macOS native bridge: AVFoundation capture, Ghostty split-aware input, and mac_shim hotkey/HUD."""
from __future__ import annotations

import contextlib
from dataclasses import dataclass, replace
import hashlib, json, os, platform as py_platform, re, selectors, shutil, signal, stat, subprocess, sys, threading, time, urllib.parse
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ._tmux import (
    TMUX_PROBE_SOCKET_TIMEOUT_SEC,
    TMUX_PROBE_TOTAL_TIMEOUT_SEC,
    TmuxBufferDeliveryResult,
    TmuxServerSnapshot,
    _TMUX_FIELD_SEP,
    _same_tmux_server,
    deliver_via_tmux_buffer,
    parse_tmux_socket_from_env,
    preferred_tmux_socket_arg,
    probe_tmux_snapshot,
    resolve_tmux_bin,
)
from .cancel import CancelToken, OperationCancelled, deadline_after, sleep_cooperative, step_timeout
from .app_scope import (
    APPLE_TERMINAL_BUNDLE_ID,
    GHOSTTY_BUNDLE_ID,
    GROKBOT_BUNDLE_ID,
    ITERM2_BUNDLE_ID,
    MACOS_TERMINAL_BUNDLE_IDS,
    MACOS_TERMINALS,
    is_claude_desktop_window,
    is_dedicated_ssh_client_window,
)
from .audio_proc import pack_pcm16_mono_wav, resolve_ffmpeg_bin
from .config import (
    Config,
    ConfigError,
    ensure_secure_dir,
    expand_user_path,
    get_runtime_dir,
    is_hermetic_env,
    redact_secrets,
    validate_hotkey_for_platform,
)
from .deferred_paste import (
    DesktopSessionAnchor,
    is_deferred_paste_eligible,
    is_deferred_target_multi_instance,
    macos_deferred_target_key,
)
from .ffmpeg_recorder import FfmpegWavRecorder, stream_key_test_proc
from .hud import resolve_ui_language
from .platform_common import (
    PASTE_KEY_STATE_UNAVAIL_TIMEOUT_SEC,
    DeferredProbeResult,
    ForegroundWindow,
    JsonlShimMixin,
    MicrophoneUnavailableError,
    NoMicrophoneError,
    PasteHoldDeadlineTracker,
    PasteOutcome,
    _ShimWriter,
    _ShimWriteTimeout,
    _extract_transient_shim_oserror,
    _is_transient_shim_oserror,
    effective_paste_hold_timeout_sec,
    foreground_identity_matches,
    idle_paste_hold_timeout_sec,
    is_uuid_v4_short_pair,
    session_tokens_equivalent_for_guard,
    session_tokens_match,
    invoke_recorder_lost_callback,
    invoke_recorder_recovered_callback,
    invoke_same_window_verifier,
    invoke_silence_alert_callback,
    is_terminal_title_drifted,
    make_once_commit_guard,
    _TITLE_ASCII_WS,
    normalize_terminal_title_for_drift,
    parse_consumed_fallback_ids,
    parse_deferred_probe_reply,
    parse_optional_int,
)
from .session_ctx import SessionTracker
from .session_discovery import (
    _tty_matches,
    collect_darwin_window_pty_tree,
    normalize_tty_path,
)
from .session_model import TitleHint, extract_effective_title_cli, parse_window_title_hint
from .session_registry import _collect_registry_tmux_sockets
from .workspace_claude import _parse_claude_desktop_page_url

MAC_SHIM_DIR = Path(__file__).resolve().with_name("mac_shim")
SHIM_SCHEMA_VERSION = 6
MAC_SHIM_COMPILE_TIMEOUT_SEC: int = 180
MAC_SHIM_SELF_CHECK_TIMEOUT_SEC: float = 15.0
MACOS_FFMPEG_STARTUP_TIMEOUT_SEC: float = 6.0
MACOS_STARTUP_NONZERO_TIMEOUT_SEC: float = 1.2
MACOS_STARTUP_HUD_DELAY_SEC: float = 1.0
MACOS_REC_BUSY_WAIT_TIMEOUT_SEC: float = 7.0
MACOS_STARTUP_REOPEN_GRACE_SEC: float = 0.4
MACOS_STARTUP_REOPEN_MIN_REMAIN_SEC: float = 2.5
MACOS_STARTUP_REOPEN_MAX: int = 1
MACOS_STARTUP_REOPEN_AUDIO_QUERY_TIMEOUT_SEC: float = 0.5
# Shared ceiling for one get_foreground_window() probe chain (strictly < 4.0s daemon origin timeout).
MACOS_FG_PROBE_BUDGET_SEC: float = 3.7
# Split Swift native paste validity (2.8s) from Python RPC confirmation window (5.0s).
MACOS_PASTE_CLIP_DEADLINE_MS: int = 2800
MACOS_PASTE_CLIP_RPC_TIMEOUT_SEC: float = 5.0
MACOS_DEFERRED_RPC_HEADROOM_SEC: float = 0.35
MACOS_DEFERRED_MIN_NATIVE_DEADLINE_MS: int = 300
MACOS_DEFERRED_VERIFIER_TIMEOUT_SEC: float = 1.0
# Post-release delivery work safety net (fg recheck soft cap 3.0s + paste RPC 5.0s = 8.0s).
MACOS_DELIVER_WORK_BUDGET_SEC: float = 8.0
MACOS_DELIVER_FG_RECHECK_BUDGET_SEC: float = 3.0
# Keep aligned with mac_shim/ClipboardGuard.swift defaultRestoreDelayMs (2500ms).
MACOS_CLIP_RESTORE_DELAY_SEC: float = 2.5


@dataclass(frozen=True)
class _FrontmostProbeResult:
    process: str = ""
    bundle_id: str = ""
    title: str = ""
    pid: int = 0
    hwnd: int = 0
    from_shim: bool = False
    ax_trusted: bool | None = None
    document: str = ""
    page_url: str = ""
    app_instances: int = 0
    raw_ax_title: str = ""


@dataclass(frozen=True)
class _GhosttyFocusResult:
    kind: str  # "surface" | "secondary" | "mismatch" | "unavailable"
    info: tuple[str, str, str, str, int] | None = None
    recheck_title: str = ""
    recheck_raw_ax_title: str = ""
    recheck_ax_trusted: bool | None = None
    recheck_app_instances: int = 0


def _is_ghostty_window_fallback(win: ForegroundWindow | None) -> bool:
    return bool(
        win is not None
        and win.ghostty_window_fallback
        and is_ghostty_app(win.process, win.bundle_id)
        and not win.surface_id
    )


def _is_multi_instance_terminal_without_surface(win: ForegroundWindow | None) -> bool:
    return bool(
        win is not None and win.app_instances >= 2 and not win.surface_id
        and (is_apple_terminal_app(win.process, win.bundle_id)
             or is_iterm2_app(win.process, win.bundle_id)
             or is_ghostty_app(win.process, win.bundle_id))
    )


def _requires_window_guard(origin: ForegroundWindow | None, current: ForegroundWindow | None) -> bool:
    return bool(
        _is_ghostty_window_fallback(origin) or _is_ghostty_window_fallback(current)
        or _is_multi_instance_terminal_without_surface(origin)
        or _is_multi_instance_terminal_without_surface(current)
    )


def _allow_unscoped_env_tmux_fallback(
    *, tty: str = "", app_instances: int = 0, tty_ambiguous: bool = False,
    ghostty_window_fallback: bool = False, surface_id: str = "",
) -> bool:
    return bool(
        not normalize_tty_path(tty) and app_instances < 2 and not tty_ambiguous
        and not ghostty_window_fallback and not (surface_id or "").strip()
    )


def _extract_session_hint_with_title(*titles: str | None) -> tuple[TitleHint, str] | None:
    for title in titles:
        if not title:
            continue
        if (hint := parse_window_title_hint(title)) is not None:
            return hint, title
    return None


def _extract_session_hint(*titles: str | None) -> TitleHint | None:
    pair = _extract_session_hint_with_title(*titles)
    return pair[0] if pair is not None else None


def _guard_session_hints_compatible(
    orig_hint: TitleHint, orig_title: str, cur_hint: TitleHint, cur_title: str
) -> bool:
    if session_tokens_match(cur_hint.session_token, orig_hint.session_token):
        return True
    if not is_uuid_v4_short_pair(cur_hint.session_token, orig_hint.session_token):
        return False
    o_cli = extract_effective_title_cli(orig_title)
    c_cli = extract_effective_title_cli(cur_title)
    return not (o_cli and c_cli and o_cli != c_cli)


def _has_conflicting_session_token(
    orig_titles: str | Sequence[str | None],
    cur_titles: str | Sequence[str | None],
) -> bool:
    orig_seq = (orig_titles,) if isinstance(orig_titles, str) else orig_titles
    cur_seq = (cur_titles,) if isinstance(cur_titles, str) else cur_titles
    orig_pair = _extract_session_hint_with_title(*orig_seq)
    if orig_pair is None:
        return False
    cur_pair = _extract_session_hint_with_title(*cur_seq)
    if cur_pair is None:
        return False
    return not _guard_session_hints_compatible(
        orig_pair[0], orig_pair[1], cur_pair[0], cur_pair[1]
    )


def _remaining_fg_timeout(
    cap_sec: float, deadline: float | None, *, min_sec: float = 0.05
) -> float | None:
    return step_timeout(cap_sec, deadline, min_sec=min_sec, clock=time.monotonic)


def list_mac_shim_sources(swift_source: Path = MAC_SHIM_DIR) -> list[Path]:
    if swift_source.is_dir():
        return sorted(p for p in swift_source.glob("*.swift") if p.is_file())
    if swift_source.is_file():
        return [swift_source]
    return []


def read_mac_shim_source(swift_source: Path = MAC_SHIM_DIR) -> str:
    sources = list_mac_shim_sources(swift_source)
    if not sources:
        raise FileNotFoundError(f"mac_shim Swift sources not found at {swift_source}")
    return "\n".join(p.read_text(encoding="utf-8") for p in sources)
SOUND_MAP = {"start": "Tink.aiff", "stop": "Pop.aiff", "focus": "Glass.aiff", "error": "Basso.aiff"}

_APPLE_SEP = "\x1f"
_AVF_AUDIO_DEV_RE = re.compile(r"\[(\d+)\]\s+(.+?)\s*$")
_OSA_CODE_RE = re.compile(r"\s\((-\d+)\)\s*\Z")

_FRONTMOST_APP_SCRIPT = """\
tell application "System Events"
    set p to first process whose frontmost is true
    set {appName, bundleId, appPid, winTitle, winDoc} to {"", "", 0, "", ""}
    try
        set appName to name of p
    end try
    try
        set bundleId to bundle identifier of p
    end try
    try
        set appPid to unix id of p
    end try
    if bundleId is not "com.mitchellh.ghostty" and appName is not "Ghostty" and appName is not "ghostty" then
        try
            set winTitle to value of attribute "AXTitle" of front window of p
        end try
        try
            set winDoc to value of attribute "AXDocument" of front window of p
        end try
    end if
    set sep to character id 31
    return appName & sep & bundleId & sep & (appPid as text) & sep & winTitle & sep & (winDoc as text)
end tell"""

_FRONTMOST_AXTITLE_SCRIPT = """\
tell application "System Events"
    set p to first process whose frontmost is true
    try
        return value of attribute "AXTitle" of front window of p
    end try
    return ""
end tell"""

_GHOSTTY_QUERY_SCRIPT = """\
tell application id "com.mitchellh.ghostty"
    if not running then return ""
    set isFront to ""
    try
        if frontmost then
            set isFront to "1"
        else
            set isFront to "0"
        end if
    end try
    if (count of windows) is 0 then
        if isFront is "0" then return "not_frontmost"
        return ""
    end if
    try
        set t to focused terminal of selected tab of front window
        set tid to id of t
    on error errMsg number errNum
        if errNum is -1743 then error errMsg number errNum
        if isFront is "0" then return "not_frontmost"
        return ""
    end try
    set {tname, ttty, tcwd, tpid} to {"", "", "", 0}
    try
        set tname to name of t
    end try
    try
        set ttty to tty of t
    end try
    try
        set tcwd to working directory of t
    end try
    try
        set tpid to pid of t
    end try
    set sep to character id 31
    return tid & sep & tname & sep & ttty & sep & tcwd & sep & (tpid as text) & sep & isFront
end tell"""

# Deliberate exception: keep Ghostty JXA argv at [surface_id, expected_token] with zero new CLI arg;
# physical surface_id identity and RFC 4122 UUIDv4 2^-32 prefix randomness bound same-surface alias risk.
_GHOSTTY_INPUT_SCRIPT = r"""ObjC.import("Foundation");
function readUtf8Stdin() {
    var data = $.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile;
    if (!data || Number(data.length) === 0) return "";
    var text = $.NSString.alloc.initWithDataEncoding(data, $.NSUTF8StringEncoding);
    if (!text || (typeof text.isNil === "function" && text.isNil())) return "";
    var unwrapped = ObjC.unwrap(text);
    return typeof unwrapped === "string" ? unwrapped : "";
}
function stripHostTags(s) {
    if (s.indexOf("[@") === -1) return s.trim();
    var parts = [];
    var pos = 0;
    while (true) {
        var lb = s.indexOf("[@", pos);
        if (lb === -1) { parts.push(s.slice(pos)); break; }
        var rb = s.indexOf("]", lb + 2);
        if (rb === -1) { parts.push(s.slice(pos)); break; }
        var cut = lb;
        while (cut > pos && /\s/.test(s.charAt(cut - 1))) cut--;
        parts.push(s.slice(pos, cut));
        pos = rb + 1;
    }
    return parts.join("").trim();
}
function extractTitleSessionToken(title) {
    if (typeof title !== "string") return "";
    var trimmed = title.trim();
    if (!trimmed) return "";
    var body = trimmed;
    while (body) {
        var nxt = body.replace(/^(?:\[\d+\/\d+\]\s+|\[\d+:\d+(?:\.\d+)?\*?\]\s+|\d+:\d+(?:\.\d+)?\*?\s+|[\u25cf\u2022*]\s+)+/, "").trim();
        nxt = nxt.replace(/^(?:Administrator:\s+|\u7ba1\u7406\u5458:\s*)/i, "").trim();
        if (nxt === body) break;
        body = nxt;
    }
    if (body && /^(?:(?:pwsh|powershell|cmd)\s*[\u00b7|]\s*|PS\s+(?:[A-Za-z]:[\/\\]|~(?:[\/\\]|$)|[\/\\]{2})|[A-Za-z]:[\/\\])/i.test(body)) {
        return "";
    }
    var clean = stripHostTags(trimmed);
    if (!clean) return "";
    var res = [
        /\[(?:agy|claude|codex):#?([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}|[0-9a-fA-F]{8,36})\]/gi,
        /\[[#\u00a7]([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}|[0-9a-fA-F]{6,36})\](?=$|[^0-9A-Za-z_])/g,
        /(?:^|[^0-9A-Za-z_\/\\-])([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-(?:[0-9a-fA-F]{4}-[0-9a-fA-F]{12}(?=$|[^0-9A-Za-z_\/\\-])|(?:[0-9a-fA-F]{4}-(?:[0-9a-fA-F]{1,11})?|[0-9a-fA-F]{1,4})(?=(?:\.{3}|\u2026)(?:$|[^0-9A-Za-z_.\/\\-])|$)))/g
    ];
    for (var i = 0; i < res.length; i++) {
        var re = res[i];
        var m = null;
        var lastTok = "";
        while ((m = re.exec(clean)) !== null) {
            lastTok = m[1];
        }
        if (lastTok) return lastTok.replace(/-+$/, "").toLowerCase();
    }
    return "";
}
function sessionTokensMatch(a, b) {
    var na = (typeof a === "string") ? a.trim().toLowerCase() : "";
    var nb = (typeof b === "string") ? b.trim().toLowerCase() : "";
    if (!na || !nb) return false;
    if (na === nb) return true;
    var re = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-(?:[0-9a-f]{1,4}|[0-9a-f]{4}-[0-9a-f]{1,12})$/;
    if (re.test(na) && re.test(nb)) {
        return na.indexOf(nb) === 0 || nb.indexOf(na) === 0;
    }
    return false;
}
function isStrict8Hex(s) {
    var ns = (typeof s === "string") ? s.trim().toLowerCase() : "";
    return /^[0-9a-f]{8}$/.test(ns);
}
function isRfc4122UuidV4OrTrunc(s) {
    var ns = (typeof s === "string") ? s.trim().toLowerCase() : "";
    var re = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-(?:[0-9a-f]{1,4}|[0-9a-f]{4}-[0-9a-f]{1,12})$/;
    return re.test(ns) && ns.length >= 20 && ns.charAt(14) === "4" && "89ab".indexOf(ns.charAt(19)) !== -1;
}
function isUuidV4ShortPair(a, b) {
    var na = (typeof a === "string") ? a.trim().toLowerCase() : "";
    var nb = (typeof b === "string") ? b.trim().toLowerCase() : "";
    if (!na || !nb) return false;
    return (isStrict8Hex(na) && isRfc4122UuidV4OrTrunc(nb) && nb.indexOf(na) === 0)
        || (isStrict8Hex(nb) && isRfc4122UuidV4OrTrunc(na) && na.indexOf(nb) === 0);
}
function sessionTokensEquivalentForGuard(a, b) {
    return sessionTokensMatch(a, b) || isUuidV4ShortPair(a, b);
}
function run(argv) {
    var targetId = (argv && argv.length > 0) ? String(argv[0]) : "";
    var expectedToken = (argv && argv.length > 1) ? String(argv[1]).trim().toLowerCase() : "";
    var pasteText = readUtf8Stdin();
    var app = Application("com.mitchellh.ghostty");
    if (!app.running() || !app.frontmost()) return "not_frontmost";
    if (app.windows.length === 0) return "focus_changed";
    var curTerm = null;
    var curId = "";
    try {
        curTerm = app.frontWindow().selectedTab().focusedTerminal();
        curId = curTerm.id();
    } catch (e) {
        if (e && (e.errorNumber === -1743 || String(e).indexOf("-1743") !== -1)) throw e;
        return "focus_changed";
    }
    if (!targetId || curId !== targetId) return "focus_changed";
    if (expectedToken) {
        var curName = "";
        try {
            var rawName = curTerm.name();
            if (rawName !== null && rawName !== undefined) curName = String(rawName);
        } catch (e) {
            if (e && (e.errorNumber === -1743 || String(e).indexOf("-1743") !== -1)) throw e;
            curName = "";
        }
        var curToken = extractTitleSessionToken(curName);
        if (curToken && !sessionTokensEquivalentForGuard(curToken, expectedToken)) return "session_conflict";
    }
    app.inputText(pasteText, { to: app.terminals.byId(targetId) });
    return "ok";
}"""

_TERMINAL_QUERY_SCRIPT = """\
tell application id "com.apple.Terminal"
    if not running then return ""
    set isFront to ""
    try
        if frontmost then
            set isFront to "1"
        else
            set isFront to "0"
        end if
    end try
    if (count of windows) is 0 then
        if isFront is "0" then return "not_frontmost"
        return ""
    end if
    set w to front window
    try
        if (miniaturized of w) or not (visible of w) then
            if isFront is "0" then return "not_frontmost"
            return ""
        end if
    end try
    set wid to 0
    set {wname, ttty, tcustom} to {"", "", ""}
    try
        set wid to id of w
    end try
    try
        set wname to name of w
    end try
    try
        set t to selected tab of w
        try
            set ttty to tty of t
        end try
        try
            set tcustom to custom title of t
        end try
    end try
    set sep to character id 31
    return "at1" & sep & (wid as text) & sep & ttty & sep & wname & sep & tcustom & sep & isFront
end tell"""

_ITERM2_QUERY_SCRIPT = """\
tell application id "com.googlecode.iterm2"
    if not running then return ""
    set isFront to ""
    try
        if frontmost then
            set isFront to "1"
        else
            set isFront to "0"
        end if
    end try
    if (count of windows) is 0 then
        if isFront is "0" then return "not_frontmost"
        return ""
    end if
    set w to current window
    try
        if (miniaturized of w) or not (visible of w) then
            if isFront is "0" then return "not_frontmost"
            return ""
        end if
    end try
    set wid to 0
    set {wname, stty, sname} to {"", "", ""}
    try
        set wid to id of w
    end try
    try
        set wname to name of w
    end try
    try
        set s to current session of current tab of w
        try
            set stty to tty of s
        end try
        try
            set sname to name of s
        end try
    end try
    set sep to character id 31
    return "it1" & sep & (wid as text) & sep & stty & sep & wname & sep & sname & sep & isFront
end tell"""

_CMD_V_SCRIPT = 'tell application "System Events" to keystroke "v" using command down'

MACOS_PERMISSIONS_HINT = (
    "Microphone -> terminal/daemon host (ffmpeg capture); "
    "Automation -> Ghostty (split lookup & direct input), Terminal.app, or iTerm2 (active tab TTY lookup); "
    "Input Monitoring -> global non-modifier hotkeys / key-test; "
    "Accessibility -> Cmd+V paste for GUI apps/non-Ghostty terminals outside tmux and window-title/session binding for third-party terminals & desktop apps"
)


def is_ghostty_app(app_name: str, bundle_id: str = "") -> bool:
    return bundle_id.strip().lower() == GHOSTTY_BUNDLE_ID or app_name.strip().lower() == "ghostty"


def is_apple_terminal_app(app_name: str, bundle_id: str = "") -> bool:
    bid = (bundle_id or "").strip().lower()
    if bid:
        return bid == APPLE_TERMINAL_BUNDLE_ID
    proc = (app_name or "").strip().lower()
    if proc.endswith(".app"):
        proc = proc[:-4]
    return proc in ("terminal", "终端")


def is_iterm2_app(app_name: str, bundle_id: str = "") -> bool:
    bid = (bundle_id or "").strip().lower()
    if bid:
        return bid == ITERM2_BUNDLE_ID
    proc = (app_name or "").strip().lower()
    if proc.endswith(".app"):
        proc = proc[:-4]
    return proc in ("iterm2", "iterm")


def _can_automate_bundle_without_prompt(bundle_id: str) -> bool:
    """Non-interactive TCC preflight via ``AEDeterminePermissionToAutomateTarget(..., askUserIfNeeded=False)``.

    Returns True only when Automation is already granted (status == 0), and False when sending
    AppleEvents would trigger a modal consent dialog (-1744), is denied (-1743), or is unavailable.
    """
    if sys.platform != "darwin" or not bundle_id:
        return False
    try:
        import ctypes

        ae_lib = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")

        class _AEDesc(ctypes.Structure):
            _fields_ = [("descriptorType", ctypes.c_uint32), ("dataHandle", ctypes.c_void_p)]

        create_fn = ae_lib.AECreateDesc
        create_fn.argtypes = [ctypes.c_uint32, ctypes.c_char_p, ctypes.c_long, ctypes.POINTER(_AEDesc)]
        create_fn.restype = ctypes.c_int16

        det_fn = getattr(ae_lib, "AEDeterminePermissionToAutomateTarget", None)
        if det_fn is None:
            return False
        det_fn.argtypes = [ctypes.POINTER(_AEDesc), ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint8]
        det_fn.restype = ctypes.c_int32

        dispose_fn = ae_lib.AEDisposeDesc
        dispose_fn.argtypes = [ctypes.POINTER(_AEDesc)]
        dispose_fn.restype = ctypes.c_int16

        raw = bundle_id.encode("utf-8")
        desc = _AEDesc()
        type_bundle = int.from_bytes(b"bund", "big")
        type_wildcard = int.from_bytes(b"****", "big")
        if create_fn(type_bundle, raw, len(raw), ctypes.byref(desc)) != 0:
            return False
        try:
            status = int(det_fn(ctypes.byref(desc), type_wildcard, type_wildcard, 0))
            return status == 0
        finally:
            dispose_fn(ctypes.byref(desc))
    except Exception:
        return False


def is_macos_terminal_window(process: str, bundle_id: str = "") -> bool:
    bid = (bundle_id or "").strip().lower()
    if bid and bid in MACOS_TERMINAL_BUNDLE_IDS:
        return True
    proc = (process or "").strip().lower()
    if proc.endswith(".app"):
        proc = proc[:-4]
    return bool(proc) and proc in MACOS_TERMINALS


def resolve_macos_audio_device(cfg: Config, env: Mapping[str, str] | None = None) -> str:
    del env
    raw = (cfg.audio.macos_device or "default").strip()
    if raw.startswith(":"):
        raw = raw[1:].strip()
    return raw or "default"


def parse_avfoundation_audio_devices(output: str) -> list[str]:
    devices: list[str] = []
    in_audio = False
    for raw_ln in output.splitlines():
        ln = raw_ln.strip()
        if "AVFoundation audio devices" in ln:
            in_audio = True
            continue
        if not in_audio:
            continue
        if "AVFoundation video devices" in ln or ln.startswith("Error opening"):
            break
        if m := _AVF_AUDIO_DEV_RE.search(ln):
            devices.append(f"[{m.group(1)}] {m.group(2)}")
    return devices


def get_macos_cache_dir(env: Mapping[str, str] | None = None, *, create: bool = False) -> Path:
    src_env = os.environ if env is None else env
    explicit = (src_env.get("AGENT_VOICE_INPUT_CACHE_DIR") or "").strip()
    if explicit:
        cdir = expand_user_path(explicit, env=src_env)
    elif xdg_cache := (src_env.get("XDG_CACHE_HOME") or "").strip():
        cdir = expand_user_path(xdg_cache, env=src_env) / "agent-voice-input"
    else:
        home = expand_user_path("~", env=src_env)
        lib_caches = home / "Library" / "Caches"
        cdir = (lib_caches if lib_caches.is_dir() else (home / ".cache")) / "agent-voice-input"
    if create:
        ensure_secure_dir(cdir)
    return cdir


def resolve_swiftc_bin(env: Mapping[str, str] | None = None) -> str | None:
    src_env = os.environ if env is None else env
    if (override := src_env.get("AGENT_VOICE_INPUT_SWIFTC")) is not None:
        ov = override.strip()
        if ov.lower() in ("", "none", "off", "0", "false"):
            return None
        return ov if (os.path.isfile(ov) and os.access(ov, os.X_OK)) else shutil.which(ov, path=src_env.get("PATH"))
    if os.path.isfile("/usr/bin/swiftc") and os.access("/usr/bin/swiftc", os.X_OK):
        return "/usr/bin/swiftc"
    return shutil.which("swiftc", path=src_env.get("PATH"))


def check_macos_clt_ready(
    env: Mapping[str, str] | None = None,
    *,
    propagate_transient_oserror: bool = False,
) -> tuple[bool, str]:
    """Verify Xcode Command Line Tools are installed without triggering Apple's GUI stub modal."""
    src_env = os.environ if env is None else env
    if dev_dir := (src_env.get("DEVELOPER_DIR") or "").strip():
        if os.path.isdir(dev_dir):
            return True, ""
        return (
            False,
            f"DEVELOPER_DIR={dev_dir!r} does not exist (unset DEVELOPER_DIR or run 'xcode-select --install')",
        )
    xs_bin = (
        "/usr/bin/xcode-select"
        if (os.path.isfile("/usr/bin/xcode-select") and os.access("/usr/bin/xcode-select", os.X_OK))
        else shutil.which("xcode-select", path=src_env.get("PATH"))
    )
    if not xs_bin:
        return True, ""
    try:
        proc = subprocess.run(
            [xs_bin, "-p"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=dict(src_env),
            timeout=3,
            check=False,
        )
    except Exception as exc:
        if propagate_transient_oserror and _is_transient_shim_oserror(exc):
            raise
        return False, f"xcode-select check failed ({exc}); install Xcode Command Line Tools via 'xcode-select --install'"
    dev_path = (proc.stdout or "").strip()
    if proc.returncode != 0 or not dev_path or not os.path.isdir(dev_path):
        return (
            False,
            "Xcode Command Line Tools not installed; run 'xcode-select --install', complete the macOS installer, "
            "then run 'agent-voice-input restart'",
        )
    return True, ""


_MAC_SHIM_COMPILE_LOCK = threading.Lock()


def _compute_mac_shim_bin_path(
    *,
    env: Mapping[str, str] | None = None,
    cache_dir: Path | None = None,
    swift_source: Path = MAC_SHIM_DIR,
    cfg: Config | None = None,
    create_dir: bool = False,
    propagate_transient_oserror: bool = False,
) -> tuple[Path | None, list[Path], str]:
    src_env = os.environ if env is None else env
    if propagate_transient_oserror and swift_source.is_dir():
        try:
            with os.scandir(swift_source) as it:
                source_files = sorted(
                    Path(e.path) for e in it if e.name.endswith(".swift") and e.is_file()
                )
        except OSError as exc:
            if _is_transient_shim_oserror(exc):
                raise
            return None, [], redact_secrets(f"cannot read {swift_source}: {exc}", src_env, cfg=cfg)
    else:
        source_files = list_mac_shim_sources(swift_source)
    if not source_files:
        return None, [], f"mac_shim Swift sources not found at {swift_source}"
    h = hashlib.sha256()
    h.update(f"schema={SHIM_SCHEMA_VERSION}\n".encode("utf-8"))
    is_dir_source = swift_source.is_dir()
    try:
        for src_path in source_files:
            rel_name = src_path.relative_to(swift_source).as_posix() if is_dir_source else src_path.name
            raw = src_path.read_bytes()
            h.update(rel_name.encode("utf-8"))
            h.update(b"\0")
            h.update(str(len(raw)).encode("ascii"))
            h.update(b"\0")
            h.update(raw)
            h.update(b"\0")
    except OSError as exc:
        if propagate_transient_oserror and _is_transient_shim_oserror(exc):
            raise
        return None, [], redact_secrets(f"cannot read {swift_source}: {exc}", src_env, cfg=cfg)

    arch = (py_platform.machine() or "unknown").lower()
    digest = h.hexdigest()[:16]
    base_dir = cache_dir if cache_dir is not None else get_macos_cache_dir(src_env, create=False)
    if create_dir:
        try:
            target_dir = ensure_secure_dir(base_dir)
        except Exception as exc:
            if (
                propagate_transient_oserror
                and (t_err := _extract_transient_shim_oserror(exc)) is not None
            ):
                raise t_err
            return None, [], redact_secrets(f"cannot prepare mac_shim cache dir: {exc}", src_env, cfg=cfg)
    else:
        target_dir = base_dir
    return target_dir / f"mac_shim-{arch}-{digest}", source_files, ""


def _find_cached_mac_shim_bin(
    *,
    env: Mapping[str, str] | None = None,
    cache_dir: Path | None = None,
    swift_source: Path = MAC_SHIM_DIR,
    cfg: Config | None = None,
) -> Path | None:
    """Return an already-compiled mac_shim binary without ever invoking swiftc."""
    bin_path, _sources, _err = _compute_mac_shim_bin_path(
        env=env, cache_dir=cache_dir, swift_source=swift_source, cfg=cfg, create_dir=False
    )
    if bin_path is None:
        return None
    owner_uid = os.getuid()
    try:
        dir_st = os.lstat(bin_path.parent)
        bin_st = os.lstat(bin_path)
    except OSError:
        return None
    if (
        stat.S_ISLNK(dir_st.st_mode)
        or not stat.S_ISDIR(dir_st.st_mode)
        or dir_st.st_uid != owner_uid
        or (dir_st.st_mode & 0o022) != 0
    ):
        return None
    if (
        stat.S_ISLNK(bin_st.st_mode)
        or not stat.S_ISREG(bin_st.st_mode)
        or bin_st.st_uid != owner_uid
        or (bin_st.st_mode & 0o022) != 0
    ):
        return None
    if not os.access(bin_path, os.X_OK):
        return None
    return bin_path


def _terminate_compile_proc(proc: subprocess.Popen[str]) -> None:
    def _signal_group(sig: int, fallback: Callable[[], None]) -> None:
        pid = getattr(proc, "pid", None)
        if isinstance(pid, int) and pid > 0 and hasattr(os, "killpg"):
            try:
                os.killpg(pid, sig)
                return
            except OSError:
                pass
        try:
            fallback()
        except OSError:
            pass

    try:
        if getattr(proc, "returncode", None) is None:
            _signal_group(signal.SIGTERM, proc.terminate)
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                _signal_group(signal.SIGKILL, proc.kill)
                try:
                    proc.wait(timeout=0.5)
                except Exception:
                    pass
            except Exception:
                pass
    finally:
        for stream in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


_MAC_SHIM_PRUNE_KEEP_MAX: int = 3
_MAC_SHIM_PS_TIMEOUT_SEC: float = 1.0


def _list_active_mac_shim_names(arch: str) -> set[str] | None:
    """Return live-process `mac_shim-<arch>-<hex>` basenames, or None on probe failure."""
    try:
        res = subprocess.run(
            ["ps", "-axo", "command="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_MAC_SHIM_PS_TIMEOUT_SEC,
            check=False,
        )
    except Exception:
        return None
    if res.returncode != 0:
        return None
    prefix = f"mac_shim-{arch}-"
    pattern = re.compile(rf"(?:^|[\s/])({re.escape(prefix)}[0-9a-fA-F]+)(?=$|\s)")
    active: set[str] = set()
    for line in (res.stdout or "").splitlines():
        for match in pattern.finditer(line):
            active.add(match.group(1))
    return active


def _prune_stale_mac_shim_binaries(
    target_dir: Path,
    *,
    arch: str,
    keep_name: str,
    max_keep: int = _MAC_SHIM_PRUNE_KEEP_MAX,
) -> None:
    # Unlinking a running mac_shim binary breaks macOS TCC on-disk code-signature validation
    # and immediately flips microphone authorization to `denied`; keep active and recent binaries.
    prefix = f"mac_shim-{arch}-"
    name_re = re.compile(rf"{re.escape(prefix)}[0-9a-fA-F]+")
    keep_older = max(0, max_keep - 1)
    try:
        candidates = [
            item
            for item in target_dir.iterdir()
            if item.name != keep_name and name_re.fullmatch(item.name)
        ]
    except OSError:
        return
    if len(candidates) <= keep_older:
        return

    active_names = _list_active_mac_shim_names(arch)
    if active_names is None:
        return

    inactive: list[tuple[int, str, Path]] = []
    for item in candidates:
        if item.name in active_names:
            continue
        try:
            st = item.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        inactive.append((st.st_mtime_ns, item.name, item))

    if len(inactive) <= keep_older:
        return

    inactive.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
    for _mtime_ns, _name, item in inactive[keep_older:]:
        try:
            item.unlink()
        except OSError:
            pass


def compile_mac_shim(
    *,
    env: Mapping[str, str] | None = None,
    cache_dir: Path | None = None,
    swift_source: Path = MAC_SHIM_DIR,
    swiftc_bin: str | None = None,
    cfg: Config | None = None,
    announce: bool = False,
    stop_evt: threading.Event | None = None,
    propagate_transient_oserror: bool = False,
) -> tuple[Path | None, str]:
    src_env = os.environ if env is None else env
    bin_path, source_files, err = _compute_mac_shim_bin_path(
        env=src_env,
        cache_dir=cache_dir,
        swift_source=swift_source,
        cfg=cfg,
        create_dir=True,
        propagate_transient_oserror=propagate_transient_oserror,
    )
    if bin_path is None:
        return None, err
    arch = (py_platform.machine() or "unknown").lower()
    target_dir = bin_path.parent
    bin_name = bin_path.name
    if bin_path.is_file() and not bin_path.is_symlink() and os.access(bin_path, os.X_OK):
        return bin_path, ""
    if stop_evt is not None and stop_evt.is_set():
        return None, "swiftc compile cancelled"

    with _MAC_SHIM_COMPILE_LOCK:
        if bin_path.is_file() and not bin_path.is_symlink() and os.access(bin_path, os.X_OK):
            return bin_path, ""
        if stop_evt is not None and stop_evt.is_set():
            return None, "swiftc compile cancelled"

        eff_swiftc = swiftc_bin if swiftc_bin is not None else resolve_swiftc_bin(src_env)
        if not eff_swiftc:
            return None, "swiftc not found (install Xcode Command Line Tools: xcode-select --install)"

        # On bare macOS, /usr/bin/swiftc is an xcrun stub that pops up a GUI install modal if CLT is missing.
        if eff_swiftc == "/usr/bin/swiftc":
            clt_ok, clt_err = check_macos_clt_ready(
                src_env,
                propagate_transient_oserror=propagate_transient_oserror,
            )
            if not clt_ok:
                return None, redact_secrets(clt_err, src_env, cfg=cfg)
            if stop_evt is not None and stop_evt.is_set():
                return None, "swiftc compile cancelled"

        tmp_path = target_dir / f".{bin_name}.{os.getpid()}.{threading.get_ident()}.{time.monotonic_ns()}.tmp"
        mod_cache = ensure_secure_dir(target_dir / "swift-modcache")
        cmd = [
            eff_swiftc, "-O", "-parse-as-library", "-module-cache-path", str(mod_cache),
            *(str(p) for p in source_files),
            "-framework", "AppKit", "-framework", "ApplicationServices", "-framework", "CoreAudio",
            "-framework", "AVFoundation", "-framework", "Security",
            "-o", str(tmp_path),
        ]
        t0 = time.monotonic()
        compile_deadline = t0 + MAC_SHIM_COMPILE_TIMEOUT_SEC
        if announce:
            print(
                "[agent-voice-input] Compiling native macOS helper (first run, may take 5-15s)...",
                file=sys.stderr,
                flush=True,
            )
        popen_proc: subprocess.Popen[str] | None = None
        out_s = ""
        err_s = ""
        try:
            popen_proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=dict(src_env),
                start_new_session=True,
            )
            while True:
                if stop_evt is not None and stop_evt.is_set():
                    _terminate_compile_proc(popen_proc)
                    tmp_path.unlink(missing_ok=True)
                    return None, "swiftc compile cancelled"
                rem = compile_deadline - time.monotonic()
                if rem <= 0.0:
                    _terminate_compile_proc(popen_proc)
                    tmp_path.unlink(missing_ok=True)
                    return None, redact_secrets(
                        f"swiftc invocation failed: Command '{eff_swiftc}' timed out after {MAC_SHIM_COMPILE_TIMEOUT_SEC} seconds",
                        src_env,
                        cfg=cfg,
                    )
                slice_to = min(0.05, rem) if stop_evt is not None else rem
                try:
                    out_s, err_s = popen_proc.communicate(timeout=slice_to)
                    break
                except subprocess.TimeoutExpired:
                    continue
        except Exception as exc:
            if popen_proc is not None:
                _terminate_compile_proc(popen_proc)
            tmp_path.unlink(missing_ok=True)
            if propagate_transient_oserror and _is_transient_shim_oserror(exc):
                raise
            return None, redact_secrets(f"swiftc invocation failed: {exc}", src_env, cfg=cfg)
        finally:
            if popen_proc is not None:
                for stream in (popen_proc.stdout, popen_proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass

        if stop_evt is not None and stop_evt.is_set():
            tmp_path.unlink(missing_ok=True)
            return None, "swiftc compile cancelled"

        rc = popen_proc.returncode
        if rc != 0 or not tmp_path.is_file():
            tmp_path.unlink(missing_ok=True)
            raw_out = (err_s or out_s or "").strip()
            err_lines = " ".join(raw_out.splitlines())[-280:]
            low = raw_out.lower()
            hint = ""
            if "license" in low and ("xcodebuild" in low or "agree" in low):
                hint = " — run 'sudo xcodebuild -license accept'"
            elif "xcode-select" in low or "no developer tools" in low or "unable to find utility" in low:
                hint = " — run 'xcode-select --install'"
            return None, redact_secrets(
                f"swiftc compile failed (rc={rc}): {err_lines or 'no output'}{hint}",
                src_env,
                cfg=cfg,
            )

        try:
            os.chmod(tmp_path, 0o700)
            os.replace(tmp_path, bin_path)
        except OSError as exc:
            tmp_path.unlink(missing_ok=True)
            return None, redact_secrets(f"atomic replace of mac_shim failed: {exc}", src_env, cfg=cfg)

        _prune_stale_mac_shim_binaries(target_dir, arch=arch, keep_name=bin_name)
        if announce:
            print(
                f"[agent-voice-input] Native macOS helper ready ({time.monotonic() - t0:.1f}s).",
                file=sys.stderr,
                flush=True,
            )
        return bin_path, ""


def run_macos_key_test(
    cfg: Config, seconds: int = 10, *, env: Mapping[str, str] | None = None, cache_dir: Path | None = None
) -> int:
    hk = validate_hotkey_for_platform(cfg.hotkey.key, "darwin")
    bin_path, err = compile_mac_shim(env=env, cache_dir=cache_dir, cfg=cfg, announce=True)
    if bin_path is None:
        raise RuntimeError(f"macOS key-test unavailable: {err}")
    cmd = [
        str(bin_path), "--mode", "key-test", "--hotkey", hk,
        "--trigger-mode", cfg.hotkey.trigger_mode, "--tap-max-ms", str(cfg.hotkey.tap_max_ms),
        "--hold-cancel-ms", str(cfg.hotkey.effective_hold_cancel_ms()),
        "--hold-hint-ms", str(cfg.hotkey.effective_hold_hint_ms()),
        "--debounce-ms", str(cfg.hotkey.debounce_ms), "--seconds", str(max(1, seconds)),
    ]
    return stream_key_test_proc(cmd, env=os.environ if env is None else env)


_normalize_title_for_drift = normalize_terminal_title_for_drift


def _strip_term_dim_tokens(text: str) -> str:
    """Linear-time O(N) equivalent of ``re.sub(r"\\s*(?:[—–-]|\\s)\\s*\\d+\\s*[×x]\\s*\\d+(?=\\s|$)", "", text)``."""
    if ("x" not in text and "×" not in text) or not any(ch.isdecimal() for ch in text):
        return text
    n = len(text)
    parts: list[str] | None = None
    bound = 0
    i = 0
    while i < n:
        ch = text[i]
        if ch != "x" and ch != "×":
            i += 1
            continue
        r = i + 1
        while r < n and text[r].isspace():
            r += 1
        d2_start = r
        while r < n and text[r].isdecimal():
            r += 1
        if r == d2_start or (r < n and not text[r].isspace()):
            i = r
            continue
        l = i
        while l > bound and text[l - 1].isspace():
            l -= 1
        d1_end = l
        while l > bound and text[l - 1].isdecimal():
            l -= 1
        if l == d1_end:
            i = r
            continue
        ws_right = l
        while l > bound and text[l - 1].isspace():
            l -= 1
        if l > bound and text[l - 1] in ("—", "–", "-"):
            l -= 1
            while l > bound and text[l - 1].isspace():
                l -= 1
        elif l == ws_right:
            i = r
            continue
        if parts is None:
            parts = []
        parts.append(text[bound:l])
        bound = r
        i = r
    if parts is None:
        return text
    parts.append(text[bound:])
    return "".join(parts)


def _normalize_tmux_title_for_drift(title: str) -> str:
    return _normalize_title_for_drift(_strip_term_dim_tokens(title))


_CLAUDE_DESKTOP_CLOUD_CHAT_RE = re.compile(r"^/chat/([^/\s]+)/?$", re.IGNORECASE)


def _parse_claude_desktop_cloud_chat_id(page_url: str) -> str:
    """Return canonical lowercase chat id for trusted Claude Desktop ``/chat/<id>`` URLs, or ``''``."""
    raw = (page_url or "").strip()
    if not raw or raw.lower() == "about:rejected":
        return ""
    if len(raw) > 512 or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return ""
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return ""
    scheme = parts.scheme.lower()
    netloc = (parts.netloc or "").lower()
    if not ((scheme == "app" and netloc == "localhost") or (scheme == "https" and netloc == "claude.ai")):
        return ""
    m = _CLAUDE_DESKTOP_CLOUD_CHAT_RE.match(parts.path or "")
    if not m:
        return ""
    chat_id = m.group(1).strip()
    if not chat_id or chat_id.lower() == "new":
        return ""
    return chat_id.lower()


def _is_claude_desktop_page_url_drifted(origin_url: str, current_url: str) -> bool:
    """Guard same-window Claude Desktop route switches (cloud ``/chat/<id>`` and canonical local routes)."""
    raw_orig = (origin_url or "").strip()
    if not raw_orig or raw_orig.lower() == "about:rejected":
        return False
    orig_chat_id = _parse_claude_desktop_cloud_chat_id(raw_orig)
    if orig_chat_id:
        cur_chat_id = _parse_claude_desktop_cloud_chat_id(current_url)
        return (not cur_chat_id) or (cur_chat_id != orig_chat_id)
    orig_kind, orig_local_sid = _parse_claude_desktop_page_url(raw_orig)
    if orig_kind in ("code", "cowork") and orig_local_sid:
        cur_kind, cur_local_sid = _parse_claude_desktop_page_url(current_url)
        return (
            cur_kind != orig_kind
            or not cur_local_sid
            or cur_local_sid.lower() != orig_local_sid.lower()
        )
    return False


def _outer_title_matches_hint(hint: ForegroundWindow | None, live_outer_title: str) -> bool:
    hint_title = (hint.title or "").strip(_TITLE_ASCII_WS) if hint is not None else ""
    if not hint_title:
        return True
    live_norm = _normalize_tmux_title_for_drift(live_outer_title)
    return bool(live_norm) and live_norm == _normalize_tmux_title_for_drift(hint_title)


def _summarize_osascript_error(stderr: str, *, kind: str) -> str:
    # Redline: NEVER echo raw stderr text (AppleScript/JXA errors can echo pasteText user speech!)
    low = stderr.lower()
    if any(tok in low for tok in ("not allowed assistive access", "not allowed to send keystrokes", "-1719", "-25211", "(1002)")):
        return "accessibility_denied (grant Accessibility permission for System Events Cmd+V, or use Ghostty)"
    if "-1743" in low or "not authorized to send apple events" in low:
        target = {"ghostty": "Ghostty", "terminal": "Terminal"}.get(kind, "System Events")
        return f"automation_denied (grant Automation permission for {target})"
    m = _OSA_CODE_RE.search(stderr)
    return f"{kind}_osascript_error({m.group(1)})" if m else f"{kind}_osascript_failed"


def classify_macos_mic_permission(
    st: Mapping[str, Any] | None,
    env: Mapping[str, str] | None = None,
) -> MicrophoneUnavailableError | None:
    mic_auth = str((st or {}).get("mic_auth") or "").strip().lower()
    if mic_auth == "authorized":
        return None
    if mic_auth == "denied":
        return MicrophoneUnavailableError(
            "macOS Microphone access is denied; enable your terminal app in System Settings -> Privacy & Security -> Microphone",
            reason_code="mic_permission",
            hud_state="mic_permission",
        )
    if mic_auth == "restricted":
        return MicrophoneUnavailableError(
            "macOS Microphone access is restricted by system or management policy",
            reason_code="mic_permission",
            hud_state="mic_permission",
        )
    if mic_auth == "not_determined":
        non_gui_msg = (
            "macOS daemon is running in a non-GUI/SSH session without Microphone TCC access; "
            "run 'agent-voice-input restart' inside a local macOS terminal (outside any SSH-started tmux server)"
        )
        has_graphic = (st or {}).get("has_graphic_session")
        is_remote = (st or {}).get("is_remote_session")
        eff_env = env if env is not None else {}
        has_ssh_env = any(
            str(eff_env.get(k) or "").strip() for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")
        )
        if has_graphic is False or is_remote is True or has_ssh_env:
            return MicrophoneUnavailableError(
                non_gui_msg,
                reason_code="mic_permission",
                hud_state="mic_permission",
            )
    return None


def _run_mac_shim_json_mode(
    shim_bin: Path,
    flag: str,
    label: str,
    env: Mapping[str, str],
    *,
    cfg: Config | None = None,
    timeout: float = MAC_SHIM_SELF_CHECK_TIMEOUT_SEC,
) -> tuple[bool, dict[str, Any], str]:
    try:
        sc = subprocess.run(
            [str(shim_bin), flag],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=dict(env),
            timeout=timeout,
            check=False,
        )
    except Exception as exc:
        return False, {}, redact_secrets(str(exc), env, cfg=cfg)
    if sc.returncode != 0:
        raw_err = (sc.stderr or sc.stdout or f"{label} rc={sc.returncode}").strip()
        return False, {}, redact_secrets(raw_err, env, cfg=cfg)
    out = (sc.stdout or "").strip()
    if not out:
        return False, {}, f"empty {label} output"
    try:
        parsed = json.loads(out.splitlines()[-1])
    except ValueError as exc:
        return False, {}, f"invalid {label} JSON: {redact_secrets(str(exc), env, cfg=cfg)}"
    if not isinstance(parsed, dict) or parsed.get("ok") is not True:
        return False, {}, f"unexpected {label} payload: {redact_secrets(repr(parsed), env, cfg=cfg)}"
    return True, parsed, ""


def run_mac_shim_self_check(
    shim_bin: Path,
    env: Mapping[str, str],
    *,
    cfg: Config | None = None,
    timeout: float = MAC_SHIM_SELF_CHECK_TIMEOUT_SEC,
) -> tuple[bool, dict[str, Any], str]:
    return _run_mac_shim_json_mode(shim_bin, "--self-check", "self-check", env, cfg=cfg, timeout=timeout)


def run_mac_shim_audio_status(
    shim_bin: Path,
    env: Mapping[str, str],
    *,
    cfg: Config | None = None,
    timeout: float = 2.0,
) -> tuple[bool, dict[str, Any], str]:
    return _run_mac_shim_json_mode(shim_bin, "--audio-status", "audio-status", env, cfg=cfg, timeout=timeout)


def probe_macos_host(
    cfg: Config,
    env: Mapping[str, str] | None = None,
    *,
    cache_dir: Path | None = None,
    announce_compile: bool = False,
) -> dict[str, Any]:
    eff_env = dict(os.environ if env is None else env)
    audio_dev = resolve_macos_audio_device(cfg, eff_env)
    info: dict[str, Any] = {
        "avfoundation_ok": False, "audio_devices": [], "configured_audio_device": f":{audio_dev}",
        "pbcopy_ok": bool(
            shutil.which("pbcopy", path=eff_env.get("PATH"))
            or (
                not is_hermetic_env(env)
                and os.path.isfile("/usr/bin/pbcopy")
                and os.access("/usr/bin/pbcopy", os.X_OK)
            )
        ),
        "tmux_active": bool(eff_env.get("TMUX")),
        "clt_ok": True, "clt_error": "",
        "swiftc_ok": False, "swiftc_bin": "", "mac_shim_ok": False, "mac_shim_bin": "", "mac_shim_error": "",
        "caller_mic_auth": "", "caller_has_graphic_session": None, "caller_is_remote_session": None, "caller_mic_warning": "",
        "fg_hwnd": 0, "fg_process": "", "fg_bundle_id": "", "fg_title": "", "fg_surface_id": "", "fg_tty": "", "fg_cwd": "", "fg_pid": 0,
        "permissions_hint": MACOS_PERMISSIONS_HINT,
    }
    try:
        p = subprocess.run(
            [resolve_ffmpeg_bin(), "-nostdin", "-hide_banner", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", env=eff_env, timeout=8, check=False,
        )
        combined = f"{p.stdout or ''}\n{p.stderr or ''}"
        devs = parse_avfoundation_audio_devices(combined)
        info["audio_devices"] = devs
        info["avfoundation_ok"] = ("AVFoundation audio devices" in combined) and bool(devs)
    except Exception as exc:
        info["av_error"] = redact_secrets(str(exc), eff_env, cfg=cfg)

    swiftc = resolve_swiftc_bin(eff_env)
    if swiftc == "/usr/bin/swiftc":
        clt_ok, clt_err = check_macos_clt_ready(eff_env)
        info["clt_ok"] = clt_ok
        if clt_err:
            info["clt_error"] = redact_secrets(clt_err, eff_env, cfg=cfg)
    else:
        clt_ok = True
    if swiftc:
        info["swiftc_bin"] = swiftc
        info["swiftc_ok"] = bool(clt_ok)
    shim_bin, shim_err = compile_mac_shim(
        env=eff_env, cache_dir=cache_dir, swiftc_bin=swiftc, cfg=cfg, announce=announce_compile
    )
    ui_cult = ""
    if shim_bin is not None:
        info["mac_shim_bin"] = str(shim_bin)
        sc_ok, sc_json, sc_err = run_mac_shim_self_check(shim_bin, eff_env, cfg=cfg)
        info["mac_shim_ok"] = sc_ok
        if sc_ok:
            ui_cult = str(sc_json.get("ui_culture") or "").strip()
            if isinstance(sc_json.get("ax_trusted"), bool):
                info["ax_trusted"] = sc_json["ax_trusted"]
            if isinstance(sc_json.get("listen_event_access"), bool):
                info["listen_event_access"] = sc_json["listen_event_access"]
            aud_st = sc_json.get("audio_status")
            if isinstance(aud_st, Mapping):
                info["caller_mic_auth"] = str(aud_st.get("mic_auth") or "").strip().lower()
                if isinstance(aud_st.get("has_graphic_session"), bool):
                    info["caller_has_graphic_session"] = aud_st["has_graphic_session"]
                if isinstance(aud_st.get("is_remote_session"), bool):
                    info["caller_is_remote_session"] = aud_st["is_remote_session"]
                if (perm_err := classify_macos_mic_permission(aud_st, eff_env)) is not None:
                    info["caller_mic_warning"] = redact_secrets(str(perm_err), eff_env, cfg=cfg)
        elif sc_err:
            info["mac_shim_error"] = sc_err
    else:
        info["mac_shim_error"] = shim_err
    info["ui_culture"] = ui_cult
    info["ui_lang"] = resolve_ui_language(cfg.ui.language, env=eff_env, win_ui_culture=ui_cult or None)

    try:
        fg = MacOSPlatform(cfg, env=eff_env, cache_dir=cache_dir).get_foreground_window()
        info.update(
            fg_hwnd=fg.hwnd, fg_process=fg.process, fg_bundle_id=fg.bundle_id, fg_title=fg.title,
            fg_surface_id=fg.surface_id, fg_tty=fg.tty, fg_cwd=fg.cwd, fg_pid=fg.pid,
        )
    except Exception as exc:
        info["fg_error"] = redact_secrets(str(exc), eff_env, cfg=cfg)
    return info


class _MacRecSession:
    """Per-recording state guarded exclusively by ``MacOSPlatform._rec_cond``.

    Flag invariants:
    - ``active``: True while capturing or attempting single-shot auto-recovery; cleared on
      normal ``stop_recording()``, disconnect loss, or hard abort.
    - ``aborted``: True only on hard cancel/close/preemption/busy-timeout (discard audio).
      Intentionally stays False during normal ``stop_recording()`` so an in-flight recovery
      or disconnect worker still salvages captured PCM into ``pcm``.
    - ``busy``: True while ``_on_ffmpeg_unexpected_exit``
      exclusively owns ``rec``; ``start``/``stop``/``cancel`` wait on ``_rec_cond`` until clear.
    - ``pending_exit`` / ``force_lost_reason``: Deferred signals recorded under ``_rec_cond``
      while ``busy`` is True, reconciled before the owning worker clears ``busy``.
    """

    def __init__(
        self,
        gen: int,
        rec: FfmpegWavRecorder,
        runtime_dir: Path,
        *,
        active_uid: str = "",
        active_name: str = "",
        active_name_unique: bool = False,
        daemon_seq_id: int | None = None,
        initial_mic_auth: str = "",
    ) -> None:
        self.gen = gen
        self.rec = rec
        self.initial_rec = rec
        self.runtime_dir = runtime_dir
        self.active_uid = active_uid
        self.active_name = active_name
        self.active_name_unique = active_name_unique
        self.daemon_seq_id = daemon_seq_id
        self.initial_mic_auth = initial_mic_auth
        self.pcm = bytearray()
        self.active: bool = True
        self.aborted: bool = False
        self.busy: bool = False
        self.pending_exit: bool = False
        self.force_lost_reason: str = ""
        self.respawn_used: bool = False
        self.startup_reopen_count: int = 0
        self.start_ts: float = time.monotonic()


def _is_unique_audio_device_name(st: Mapping[str, Any], uid: str, name: str) -> bool:
    if not uid or not name or ":" in name:
        return False
    if st.get("hal_ok") is False or st.get("list_complete") is False:
        return False
    raw_uid_names = st.get("uid_names")
    if isinstance(raw_uid_names, Mapping):
        if str(raw_uid_names.get(uid) or "").strip() != name:
            return False
        for other_uid, raw_other in raw_uid_names.items():
            if str(other_uid).strip() == uid:
                continue
            other_name = str(raw_other or "").strip()
            if not other_name or other_name == name or other_name.startswith(name) or name.startswith(other_name):
                return False
        return True
    if "default_name_unique" in st and str(st.get("default_uid") or "").strip() == uid and str(st.get("default_name") or "").strip() == name:
        return bool(st["default_name_unique"])
    raw_alive = st.get("alive_uids")
    alive_cnt = len([u for u in raw_alive if str(u).strip()]) if isinstance(raw_alive, (list, tuple, set, frozenset)) else 0
    try:
        cnt = int(st.get("input_count", alive_cnt))
    except (TypeError, ValueError):
        cnt = alive_cnt
    return (
        cnt == 1
        and str(st.get("default_uid") or "").strip() == uid
        and str(st.get("default_name") or "").strip() == name
    )


def _resolve_unique_named_input_uid(st: Mapping[str, Any], dev_spec: str) -> tuple[str, str, bool]:
    """Resolve an explicit non-default macOS device name to a unique CoreAudio UID.

    Numeric indices (e.g. ``"0"``) and duplicate/prefix-colliding names cannot be reliably
    bound to a CoreAudio UID across AVFoundation re-enumeration, so they return empty.
    """
    name = dev_spec.lstrip(":").strip()
    if not name or name.lower() == "default" or name.isdigit() or ":" in name:
        return "", "", False
    if st.get("hal_ok") is False or st.get("list_complete") is False:
        return "", "", False
    raw_uid_names = st.get("uid_names")
    if not isinstance(raw_uid_names, Mapping):
        return "", "", False
    raw_alive = st.get("alive_uids")
    alive_set = (
        {str(u).strip() for u in raw_alive if str(u).strip()}
        if isinstance(raw_alive, (list, tuple, set, frozenset))
        else None
    )
    matches: list[str] = []
    for raw_uid, raw_name in raw_uid_names.items():
        uid = str(raw_uid or "").strip()
        if not uid:
            continue
        if alive_set is not None and uid not in alive_set:
            continue
        if str(raw_name or "").strip() == name:
            matches.append(uid)
    if len(matches) != 1:
        return "", "", False
    matched_uid = matches[0]
    if not _is_unique_audio_device_name(st, matched_uid, name):
        return "", "", False
    return matched_uid, name, True


class MacOSPlatform(JsonlShimMixin):
    _shim_graceful = True
    _shim_ready_timeout = 10.0
    _shim_label = "mac_shim"
    _deferred_platform_kind = "macos"
    clipboard_paste_settle_sec: float = MACOS_CLIP_RESTORE_DELAY_SEC
    async_clipboard_restore_sec: float = MACOS_CLIP_RESTORE_DELAY_SEC
    startup_hud_delay_sec: float = MACOS_STARTUP_HUD_DELAY_SEC

    def __init__(
        self,
        cfg: Config,
        *,
        env: Mapping[str, str] | None = None,
        cache_dir: Path | None = None,
        shim_cmd_factory: Callable[[], list[str] | None] | None = None,
        tmux_probe_fn: Callable[[], TmuxServerSnapshot] | None = None,
        self_check_fn: Callable[[], Mapping[str, Any] | None] | None = None,
    ) -> None:
        self.cfg = cfg
        self._hermetic_env = is_hermetic_env(env)
        self.env = dict(os.environ if env is None else env)
        self.audio_dev = resolve_macos_audio_device(self.cfg, self.env)
        self._cache_dir = cache_dir
        self._shim_cmd_factory = shim_cmd_factory
        self._tmux_probe_fn = tmux_probe_fn
        self._self_check_fn = self_check_fn
        self._ff_rec = FfmpegWavRecorder()
        self._recorder_lost_cb: Callable[..., Any] | None = None
        self._recorder_recovered_cb: Callable[..., Any] | None = None
        self._silence_alert_cb: Callable[..., Any] | None = None
        self._audio_cache_lock = threading.Lock()
        self._audio_event_ver: int = 0
        self._audio_status_known: bool = False
        self._hal_ok: bool = True
        self._list_complete: bool = True
        self._has_audio_input: bool = True
        self._default_input_uid: str = ""
        self._default_input_name: str = ""
        self._default_input_name_unique: bool = False
        self._alive_input_uids: set[str] = set()
        self._input_uid_names: dict[str, str] | None = None
        self._mic_auth: str = ""
        self._has_graphic_session: bool | None = None
        self._is_remote_session: bool | None = None
        self._last_clipboard_paste_mono: float = 0.0
        # Recording lifecycle invariants:
        # - Lock order: NEVER nest _rec_cond and _audio_cache_lock (or run ffmpeg / shim RPC I/O
        #   under either lock). CoreAudio events mirror _audio_event_ver -> _rec_audio_event_ver
        #   under _rec_cond so start_recording() Phase 2 can re-verify without nesting locks.
        # - Table coverage (all guarded by _rec_cond):
        #   * _cur_session: set only after rec.start() verifies first audio frames, and cleared
        #     before stop_recording() runs lock-free tail_drain.
        #   * _spawning_recs[gen]: tracks recorders inside rec.start() (initial start or respawn)
        #     until committed to _cur_session or fully stopped on abort/error.
        #   * _stopping_recs[tok]: tracks recorders inside lock-free rec.stop() (incl. 0.45s
        #     tail_drain), removed only in finally via _finish_stopping(). close() aborts and
        #     drains _spawning_recs U _stopping_recs so no orphan ffmpeg survives.
        #   * _pending_stop_gen: bridges the _spawning_recs -> _cur_session handoff when
        #     stop_recording() arrives mid-start, skipping level-streamer startup on commit.
        self._rec_cond = threading.Condition()
        self._rec_gen: int = 0
        self._rec_audio_event_ver: int = 0
        self._cur_session: _MacRecSession | None = None
        self._spawning_recs: dict[int, Any] = {}
        self._stopping_recs: dict[int, Any] = {}
        self._stop_rec_seq: int = 0
        self._pending_stop_gen: int = 0
        self._busy_wait_timeout_sec: float = MACOS_REC_BUSY_WAIT_TIMEOUT_SEC
        self._paste_hold_timeout_sec: float | None = None
        self._iterm2_osa_retry_after: float = 0.0
        self.last_audio_error = ""
        self._last_stop_recorder_lost: bool = False
        self._last_startup_stats: dict[str, Any] = {}
        self._shutdown_cancel_token = CancelToken()
        self._init_shim_bridge()

    def _wait_session_idle_locked(self, session: _MacRecSession, timeout_sec: float) -> bool:
        deadline = time.monotonic() + timeout_sec
        while session.busy and (rem := deadline - time.monotonic()) > 0.0:
            self._rec_cond.wait(timeout=min(0.05, rem))
        return not session.busy

    def _new_recorder(self) -> Any:
        # Allocate a dedicated FfmpegWavRecorder per session/respawn so concurrent stop_recording()
        # and start_recording() never share a live subprocess or audio buffer. Non-FfmpegWavRecorder
        # test doubles assigned to self._ff_rec are preserved directly.
        tmpl = self._ff_rec
        if type(tmpl) is FfmpegWavRecorder:
            return FfmpegWavRecorder(cmd_factory=tmpl._cmd_factory)
        return tmpl

    @staticmethod
    def _abort_recorder(rec: Any) -> None:
        abort_fn = getattr(rec, "abort", None)
        if callable(abort_fn):
            abort_fn()
        else:
            rec.stop(drain_sec=0.0)

    def _register_stopping_locked(self, rec: Any) -> int:
        self._stop_rec_seq += 1
        tok = self._stop_rec_seq
        self._stopping_recs[tok] = rec
        return tok

    def _finish_stopping(self, tok: int) -> None:
        if tok <= 0:
            return
        with self._rec_cond:
            self._stopping_recs.pop(tok, None)
            self._rec_cond.notify_all()

    @property
    def is_recording(self) -> bool:
        with self._rec_cond:
            s = self._cur_session
            return s is not None and s.active and not s.aborted

    @property
    def _active_recording_uid(self) -> str:
        with self._rec_cond:
            s = self._cur_session
            return s.active_uid if (s is not None and s.active and not s.aborted) else ""

    @staticmethod
    def _read_recorder_startup_stats(rec: Any) -> dict[str, Any]:
        fn = getattr(rec, "startup_stats", None)
        if callable(fn):
            raw = fn()
            if isinstance(raw, Mapping):
                return dict(raw)
        return {}

    @classmethod
    def _read_session_startup_stats(cls, session: _MacRecSession) -> dict[str, Any]:
        stats = cls._read_recorder_startup_stats(session.initial_rec)
        if session.startup_reopen_count > 0:
            stats["reopen_count"] = session.startup_reopen_count
        return stats

    def startup_stats(self) -> dict[str, Any]:
        """Return a read-only startup timing/deadzone snapshot for the active or latest capture."""
        with self._rec_cond:
            s = self._cur_session
            rec = s.initial_rec if (s is not None and not s.aborted) else None
            reopen_cnt = s.startup_reopen_count if (s is not None and not s.aborted) else 0
            cached = dict(self._last_startup_stats)
        if rec is not None:
            live = self._read_recorder_startup_stats(rec)
            if reopen_cnt > 0:
                live["reopen_count"] = reopen_cnt
            if live:
                return live
        return cached

    def set_recorder_lost_callback(self, cb: Callable[..., Any] | None) -> None:
        self._recorder_lost_cb = cb

    def set_recorder_recovered_callback(self, cb: Callable[..., Any] | None) -> None:
        self._recorder_recovered_cb = cb

    def set_silence_alert_callback(self, cb: Callable[..., Any] | None) -> None:
        self._silence_alert_cb = cb

    def _on_recorder_silence_state(self, session: _MacRecSession, state: str) -> None:
        with self._rec_cond:
            if (
                self._closed
                or self._rec_gen != session.gen
                or not session.active
                or session.aborted
            ):
                return
            seq_id = session.daemon_seq_id
        invoke_silence_alert_callback(self._silence_alert_cb, seq_id, state)

    def _update_audio_status_cache(
        self,
        st: Mapping[str, Any],
        *,
        from_event: bool = False,
        expected_event_ver: int | None = None,
    ) -> tuple[bool, str, set[str]]:
        raw_alive = st.get("alive_uids")
        alive_uids = (
            {str(u).strip() for u in raw_alive if str(u).strip()}
            if isinstance(raw_alive, (list, tuple, set, frozenset))
            else set()
        )
        hal_ok = bool(st["hal_ok"]) if ("hal_ok" in st and st["hal_ok"] is not None) else True
        list_complete = (
            bool(st["list_complete"])
            if ("list_complete" in st and st["list_complete"] is not None)
            else True
        )
        if not hal_ok:
            list_complete = False
        has_input = bool(st["has_input"]) if "has_input" in st else bool(alive_uids)
        default_uid = str(st.get("default_uid") or "").strip()
        default_name = str(st.get("default_name") or "").strip()
        default_unique = _is_unique_audio_device_name(st, default_uid, default_name)
        raw_uid_names = st.get("uid_names")
        uid_names = (
            {
                str(u).strip(): str(n or "").strip()
                for u, n in raw_uid_names.items()
                if str(u).strip()
            }
            if isinstance(raw_uid_names, Mapping)
            else None
        )
        has_perm_fields = any(k in st for k in ("mic_auth", "has_graphic_session", "is_remote_session"))
        mic_auth = str(st.get("mic_auth") or "").strip().lower()
        raw_graphic = st.get("has_graphic_session")
        has_graphic = raw_graphic if isinstance(raw_graphic, bool) else None
        raw_remote = st.get("is_remote_session")
        is_remote = raw_remote if isinstance(raw_remote, bool) else None
        with self._audio_cache_lock:
            if not hal_ok:
                # Never overwrite a previously trusted cache with a HAL-error snapshot.
                return has_input, default_uid, alive_uids
            if from_event:
                self._audio_event_ver += 1
            elif expected_event_ver is not None and self._audio_event_ver != expected_event_ver:
                # A newer device change event landed while this probe was in flight; never clobber it.
                return has_input, default_uid, alive_uids
            self._audio_status_known = True
            self._hal_ok = hal_ok
            self._list_complete = list_complete
            self._has_audio_input = has_input
            self._default_input_uid = default_uid
            self._default_input_name = default_name
            self._default_input_name_unique = default_unique
            self._alive_input_uids = alive_uids
            if uid_names is not None:
                self._input_uid_names = uid_names
            elif self._input_uid_names is not None:
                self._input_uid_names = {
                    u: n for u, n in self._input_uid_names.items() if u in alive_uids
                }
            if has_perm_fields:
                self._mic_auth = mic_auth
                self._has_graphic_session = has_graphic
                self._is_remote_session = is_remote
        return has_input, default_uid, alive_uids

    def _normalize_and_cache_audio_status(
        self,
        st: Mapping[str, Any],
        *,
        expected_event_ver: int | None = None,
    ) -> dict[str, Any]:
        has_input, default_uid, alive_uids = self._update_audio_status_cache(
            st, expected_event_ver=expected_event_ver
        )
        default_name = str(st.get("default_name") or "").strip()
        hal_ok = bool(st["hal_ok"]) if ("hal_ok" in st and st["hal_ok"] is not None) else True
        list_complete = (
            bool(st["list_complete"])
            if ("list_complete" in st and st["list_complete"] is not None)
            else True
        )
        if not hal_ok:
            list_complete = False
        mic_auth = str(st.get("mic_auth") or "").strip().lower()
        raw_graphic = st.get("has_graphic_session")
        has_graphic = raw_graphic if isinstance(raw_graphic, bool) else None
        raw_remote = st.get("is_remote_session")
        is_remote = raw_remote if isinstance(raw_remote, bool) else None
        return {
            **st,
            "hal_ok": hal_ok,
            "list_complete": list_complete,
            "has_input": has_input,
            "default_uid": default_uid,
            "default_name": default_name,
            "default_name_unique": _is_unique_audio_device_name(st, default_uid, default_name),
            "alive_uids": sorted(alive_uids),
            "mic_auth": mic_auth,
            "has_graphic_session": has_graphic,
            "is_remote_session": is_remote,
        }

    def _probe_unmanaged_audio_status(self, timeout_sec: float = 1.5) -> dict[str, Any] | None:
        if self._closed or self._shim_disabled:
            return None
        with self._audio_cache_lock:
            ver_before = self._audio_event_ver
        raw_st: Any = None
        if self._self_check_fn is not None:
            try:
                raw_st = self._self_check_fn()
            except Exception:
                return None
            if (
                isinstance(raw_st, Mapping)
                and isinstance(raw_st.get("audio_status"), Mapping)
                and "has_input" not in raw_st
                and "mic_auth" not in raw_st
            ):
                raw_st = raw_st["audio_status"]
        elif (
            sys.platform == "darwin"
            and self._shim_cmd_factory is None
            and getattr(self._ff_rec, "_cmd_factory", None) is None
        ):
            # Never trigger synchronous swiftc compilation on hot paths; only use an already-cached binary.
            bin_path = _find_cached_mac_shim_bin(
                env=self.env, cache_dir=self._cache_dir, cfg=self.cfg
            )
            if bin_path is None:
                return None
            sc_ok, sc_json, _sc_err = run_mac_shim_audio_status(
                bin_path, self.env, cfg=self.cfg, timeout=max(0.05, float(timeout_sec))
            )
            if not sc_ok:
                return None
            raw_st = sc_json.get("audio_status")
        if not isinstance(raw_st, Mapping):
            return None
        return self._normalize_and_cache_audio_status(raw_st, expected_event_ver=ver_before)

    def _query_live_audio_status(
        self,
        timeout_sec: float = 0.8,
        *,
        cancel_token: CancelToken | None = None,
    ) -> dict[str, Any] | None:
        if cancel_token is not None:
            cancel_token.checkpoint()
        if not self._has_managed_shim():
            res_unmanaged = self._probe_unmanaged_audio_status(timeout_sec=timeout_sec)
            if cancel_token is not None:
                cancel_token.checkpoint()
            return res_unmanaged
        with self._audio_cache_lock:
            ver_before = self._audio_event_ver
        try:
            res = self._shim_rpc(
                {"cmd": "audio_status"},
                timeout_sec=timeout_sec,
                allow_retry=False,
                cancel_token=cancel_token,
            )
        except Exception:
            if cancel_token is not None:
                cancel_token.checkpoint()
            return None
        if cancel_token is not None:
            cancel_token.checkpoint()
        if not isinstance(res, dict):
            return None
        st = (
            res.get("audio_status")
            if isinstance(res.get("audio_status"), dict)
            else (res if ("has_input" in res or "alive_uids" in res or "mic_auth" in res) else None)
        )
        if not isinstance(st, dict):
            return None
        return self._normalize_and_cache_audio_status(st, expected_event_ver=ver_before)

    def _on_shim_internal_event(self, msg: dict[str, Any]) -> None:
        if str(msg.get("event") or "") != "audio_devices_changed":
            return
        if msg.get("hal_ok") is False:
            # CoreAudio HAL enumeration temporarily failed (e.g. right after macOS wake);
            # preserve the last trusted cache snapshot and never abort active recording.
            return
        has_input, _default_uid, alive_uids = self._update_audio_status_cache(msg, from_event=True)
        list_complete = msg.get("list_complete") is not False
        with self._audio_cache_lock:
            ev_ver = self._audio_event_ver
        notify_seq: int | None = None
        should_notify = False
        with self._rec_cond:
            if ev_ver > self._rec_audio_event_ver:
                self._rec_audio_event_ver = ev_ver
            if not list_complete:
                # Partial enumeration (e.g. ready.audio_status during bridge restart while one
                # peripheral transiently failed): keep recording check & unique-name protection
                # accurate in cache, but never treat an incomplete list as a device disconnect.
                return
            session = self._cur_session
            if (
                session is not None
                and session.active
                and not session.aborted
                and (not has_input or (session.active_uid and session.active_uid not in alive_uids))
            ):
                if session.busy:
                    session.force_lost_reason = "coreaudio_device_disconnected"
                    self._rec_cond.notify_all()
                    return
                session.active = False
                session.force_lost_reason = "coreaudio_device_disconnected"
                notify_seq = session.daemon_seq_id
                should_notify = not self._closed
                self._rec_cond.notify_all()
        if not should_notify:
            return
        self.last_audio_error = "coreaudio_device_disconnected"
        if (lost_cb := self._recorder_lost_cb) is not None:
            try:
                invoke_recorder_lost_callback(lost_cb, notify_seq)
            except Exception:
                pass

    def _which(self, name: str) -> str | None:
        if "PATH" in self.env:
            if found := shutil.which(name, path=self.env.get("PATH")):
                return found
            if not self._hermetic_env and name in ("osascript", "pbcopy", "afplay", "ps"):
                sys_p = "/bin/ps" if name == "ps" else f"/usr/bin/{name}"
                if os.path.isfile(sys_p) and os.access(sys_p, os.X_OK):
                    return sys_p
            return None
        return shutil.which(name)

    def _resolve_tmux_exe(self) -> str:
        if found := self._which("tmux"):
            return found if os.path.sep in found and Path(found).name == "tmux" else "tmux"
        return resolve_tmux_bin(self.env) if ("PATH" in self.env or not self._hermetic_env) else ""

    @contextlib.contextmanager
    def _allow_committed_shutdown_probe(self):
        # Deliberate exception: utterances that already crossed try_commit() must complete
        # fallback foreground rechecks (e.g. post-commit tmux failure or Ghostty not_frontmost)
        # even after begin_shutdown() cancels _shutdown_cancel_token. Safe because daemon.close()
        # sets _stop_evt before calling begin_shutdown(), blocking uncommitted callers earlier.
        prev = bool(getattr(self._rpc_tls, "ignore_shutdown_osascript", False))
        self._rpc_tls.ignore_shutdown_osascript = True
        try:
            yield
        finally:
            self._rpc_tls.ignore_shutdown_osascript = prev

    def _run_cancellable_osascript(
        self,
        cmd: list[str],
        *,
        timeout: float,
        cancel_token: CancelToken | None,
        eff_shutdown: CancelToken | None,
    ) -> subprocess.CompletedProcess[str] | None:
        # Isolated POSIX process group + 50ms bounded-slice selectors draining so pg_lock
        # strictly serializes killpg/kill and poll/waitpid without PID-reuse races.
        def _tokens_cancelled() -> bool:
            return bool(
                (cancel_token is not None and cancel_token.is_cancelled())
                or (eff_shutdown is not None and eff_shutdown.is_cancelled())
            )

        if _tokens_cancelled():
            return None
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self.env,
                start_new_session=True,
            )
        except (OSError, subprocess.SubprocessError):
            return None

        pg_lock = threading.Lock()
        reap_evt = threading.Event()
        reaped = False
        killed = False

        def _kill_pg_locked() -> None:
            nonlocal reaped
            if reaped or proc.returncode is not None:
                reaped = True
                return
            pid = proc.pid
            if isinstance(pid, int) and pid > 0:
                if hasattr(os, "killpg"):
                    try:
                        os.killpg(pid, signal.SIGKILL)
                        return
                    except OSError:
                        pass
                try:
                    os.kill(pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    pass

        def _kill_and_reap_locked() -> None:
            nonlocal reaped
            if reaped:
                return
            if proc.poll() is None:
                _kill_pg_locked()
                try:
                    proc.wait(timeout=0.5)
                except (OSError, subprocess.SubprocessError):
                    pass
            reaped = True

        def _kill_pg() -> None:
            nonlocal killed
            with pg_lock:
                killed = True
                _kill_pg_locked()
            reap_evt.set()

        def _is_aborted() -> bool:
            return killed or _tokens_cancelled()

        def _drain_pipes(
            sel: selectors.BaseSelector,
            chunks: dict[int, bytearray],
            deadline_ts: float,
            *,
            allow_cancel_cut: bool = False,
        ) -> tuple[bool, bool]:
            cancel_cut = False
            eff_dl = deadline_ts
            while sel.get_map():
                if allow_cancel_cut and not cancel_cut and _is_aborted():
                    cancel_cut = True
                    _kill_pg()
                    eff_dl = min(eff_dl, time.monotonic() + 0.5)
                rem = eff_dl - time.monotonic()
                if rem <= 0.0:
                    return False, cancel_cut
                wait_slice = min(rem, 0.05) if (allow_cancel_cut and not cancel_cut) else rem
                ready = sel.select(timeout=wait_slice)
                if not ready:
                    if allow_cancel_cut and not cancel_cut:
                        continue
                    return False, cancel_cut
                for key, _mask in ready:
                    fd = key.fd
                    try:
                        data = os.read(fd, 65536)
                    except InterruptedError:
                        continue
                    except OSError:
                        data = b""
                    if data:
                        chunks[fd].extend(data)
                    else:
                        sel.unregister(key.fileobj)
            return True, cancel_cut

        shut_hid = 0
        tok_hid = 0
        out_buf = bytearray()
        err_buf = bytearray()
        try:
            if eff_shutdown is not None:
                shut_hid = eff_shutdown.register_abort(_kill_pg)
            if cancel_token is not None and cancel_token is not eff_shutdown:
                tok_hid = cancel_token.register_abort(_kill_pg)

            read_dl = time.monotonic() + max(0.0, float(timeout))
            timed_out = False
            with selectors.DefaultSelector() as sel:
                chunks: dict[int, bytearray] = {}
                if proc.stdout is not None:
                    out_fd = proc.stdout.fileno()
                    chunks[out_fd] = out_buf
                    sel.register(proc.stdout, selectors.EVENT_READ)
                if proc.stderr is not None:
                    err_fd = proc.stderr.fileno()
                    chunks[err_fd] = err_buf
                    sel.register(proc.stderr, selectors.EVENT_READ)

                eof_ok, cancel_cut = _drain_pipes(sel, chunks, read_dl, allow_cancel_cut=True)
                if not eof_ok:
                    timed_out = True
                    if not cancel_cut:
                        _kill_pg()
                        # Bounded residual drain (<= 0.5s) prevents an orphaned descendant holding
                        # stdout/stderr open from blocking _deliver_lock indefinitely.
                        _drain_pipes(sel, chunks, time.monotonic() + 0.5)

            if timed_out:
                return None

            was_killed = False
            while True:
                with pg_lock:
                    if _is_aborted():
                        was_killed = True
                        _kill_and_reap_locked()
                        break
                    if reaped or proc.poll() is not None:
                        reaped = True
                        break
                    rem_wait = read_dl - time.monotonic()
                    if rem_wait <= 0.0:
                        was_killed = True
                        _kill_and_reap_locked()
                        break
                reap_evt.wait(timeout=min(0.005, rem_wait))

            if was_killed:
                return None
            rc = proc.returncode
            return subprocess.CompletedProcess(
                cmd,
                int(rc) if rc is not None else -1,
                out_buf.decode("utf-8", errors="replace"),
                err_buf.decode("utf-8", errors="replace"),
            )
        except (OSError, subprocess.SubprocessError, ValueError):
            _kill_pg()
            return None
        finally:
            if tok_hid and cancel_token is not None:
                cancel_token.unregister_abort(tok_hid)
            if shut_hid and eff_shutdown is not None:
                eff_shutdown.unregister_abort(shut_hid)
            with pg_lock:
                _kill_and_reap_locked()
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass

    def _run_osascript(
        self,
        args: list[str],
        *,
        timeout: float = 2.5,
        language: str | None = None,
        input_text: str | None = None,
        cancel_token: CancelToken | None = None,
        cancellable: bool = False,
    ) -> subprocess.CompletedProcess[str] | None:
        if cancellable and input_text is not None:
            raise ValueError("cancellable=True does not support input_text (read-only probes only)")
        eff_shutdown = (
            None
            if bool(getattr(self._rpc_tls, "ignore_shutdown_osascript", False))
            else self._shutdown_cancel_token
        )
        if cancellable and (
            (cancel_token is not None and cancel_token.is_cancelled())
            or (eff_shutdown is not None and eff_shutdown.is_cancelled())
        ):
            return None
        osa_bin = self._which("osascript")
        if not osa_bin:
            return None
        exe = osa_bin if os.path.sep in osa_bin and Path(osa_bin).name == "osascript" else "osascript"
        cmd = [exe]
        if language:
            cmd.extend(["-l", language])
        cmd.extend(args)
        if cancellable:
            return self._run_cancellable_osascript(
                cmd,
                timeout=timeout,
                cancel_token=cancel_token,
                eff_shutdown=eff_shutdown,
            )
        run_kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "env": self.env,
            "timeout": timeout,
            "check": False,
        }
        if input_text is None:
            run_kwargs["stdin"] = subprocess.DEVNULL
        else:
            run_kwargs["input"] = input_text
        try:
            return subprocess.run(cmd, **run_kwargs)
        except (OSError, subprocess.SubprocessError):
            return None

    def _build_shim_cmd(self, *, stop_evt: threading.Event | None = None) -> list[str] | None:
        if self._shim_cmd_factory is not None:
            return self._shim_cmd_factory()
        try:
            hk = validate_hotkey_for_platform(self.cfg.hotkey.key, "darwin")
        except ConfigError as exc:
            self.last_shim_error = redact_secrets(str(exc), self.env, cfg=self.cfg)
            return None
        eff_stop = stop_evt if stop_evt is not None else self._close_evt
        bin_path, err = compile_mac_shim(
            env=self.env,
            cache_dir=self._cache_dir,
            cfg=self.cfg,
            announce=True,
            stop_evt=eff_stop,
            propagate_transient_oserror=self._shim_ever_ready,
        )
        if bin_path is None:
            self.last_shim_error = redact_secrets(err, self.env, cfg=self.cfg)
            return None
        self.last_shim_error = ""
        return [
            str(bin_path), "--mode", "bridge", "--hotkey", hk,
            "--trigger-mode", self.cfg.hotkey.trigger_mode, "--tap-max-ms", str(self.cfg.hotkey.tap_max_ms),
            "--hold-cancel-ms", str(self.cfg.hotkey.effective_hold_cancel_ms()),
            "--hold-hint-ms", str(self.cfg.hotkey.effective_hold_hint_ms()),
            "--debounce-ms", str(self.cfg.hotkey.debounce_ms),
        ]

    def _query_ax_title(
        self,
        *,
        deadline: float | None = None,
        cancel_token: CancelToken | None = None,
    ) -> str:
        to = _remaining_fg_timeout(2.0, deadline)
        if to is None:
            return ""
        ax = self._run_osascript(
            ["-e", _FRONTMOST_AXTITLE_SCRIPT],
            timeout=to,
            cancel_token=cancel_token,
            cancellable=True,
        )
        return ax.stdout.strip(_TITLE_ASCII_WS) if (ax is not None and ax.returncode == 0) else ""

    def _query_frontmost_probe(
        self,
        *,
        deadline: float | None = None,
        cancel_token: CancelToken | None = None,
        shim_only: bool = False,
    ) -> _FrontmostProbeResult:
        if cancel_token is not None and cancel_token.is_cancelled():
            return _FrontmostProbeResult()
        if self._has_managed_shim():
            rpc_to = _remaining_fg_timeout(1.5, deadline)
            if rpc_to is None:
                return _FrontmostProbeResult()
            try:
                r = self._shim_rpc(
                    {"cmd": "fg_window"},
                    timeout_sec=rpc_to,
                    allow_retry=False,
                    deadline=deadline,
                    cancel_token=cancel_token,
                )
            except OperationCancelled:
                return _FrontmostProbeResult()
            if r is not None:
                app_name = str(r.get("process") or "").strip()
                bundle_id = str(r.get("bundle_id") or "").strip()
                app_pid = int(r.get("pid") or 0)
                app_hwnd = int(r.get("hwnd") or 0)
                raw_ax = r.get("ax_trusted")
                ax_trusted = raw_ax if isinstance(raw_ax, bool) else None
                raw_doc = str(r.get("document") or "").strip()
                doc = raw_doc if raw_doc.lower().startswith("file://") else ""
                page_url = str(r.get("page_url") or "").strip()
                shim_title = str(r.get("title") or "").strip(_TITLE_ASCII_WS)
                raw_inst = r.get("app_instances")
                if isinstance(raw_inst, bool):
                    app_instances = 0
                else:
                    try:
                        app_instances = max(0, int(raw_inst or 0))
                    except (TypeError, ValueError):
                        app_instances = 0
                if is_ghostty_app(app_name, bundle_id):
                    app_name = app_name or "Ghostty"
                    bundle_id = bundle_id or GHOSTTY_BUNDLE_ID
                elif is_apple_terminal_app(app_name, bundle_id):
                    app_name = app_name or "Terminal"
                    bundle_id = bundle_id or APPLE_TERMINAL_BUNDLE_ID
                raw_ax_title = str(r.get("ax_title") or "").strip(_TITLE_ASCII_WS)
                if (
                    not raw_ax_title
                    and "ax_title" not in r
                    and (
                        is_macos_terminal_window(app_name, bundle_id)
                        or is_dedicated_ssh_client_window(
                            ForegroundWindow(0, app_name, shim_title, bundle_id),
                            is_macos=True,
                        )
                    )
                    and (not is_ghostty_app(app_name, bundle_id) or app_instances >= 2)
                ):
                    raw_ax_title = shim_title
                return _FrontmostProbeResult(
                    process=app_name,
                    bundle_id=bundle_id,
                    title=shim_title,
                    pid=app_pid,
                    hwnd=app_hwnd,
                    from_shim=True,
                    ax_trusted=ax_trusted,
                    document=doc,
                    page_url=page_url,
                    app_instances=app_instances,
                    raw_ax_title=raw_ax_title,
                )
        if shim_only:
            return _FrontmostProbeResult()

        osa_to = _remaining_fg_timeout(2.5, deadline)
        if osa_to is None:
            return _FrontmostProbeResult()
        p = self._run_osascript(
            ["-e", _FRONTMOST_APP_SCRIPT],
            timeout=osa_to,
            cancel_token=cancel_token,
            cancellable=True,
        )
        if p is None or p.returncode != 0 or _APPLE_SEP not in p.stdout:
            return _FrontmostProbeResult()
        parts = p.stdout.rstrip("\r\n").split(_APPLE_SEP)
        try:
            app_pid = int(parts[2].strip()) if len(parts) > 2 and parts[2].strip() else 0
        except ValueError:
            app_pid = 0
        raw_osa_doc = parts[4].strip() if len(parts) > 4 else ""
        doc = raw_osa_doc if raw_osa_doc.lower().startswith("file://") else ""
        osa_proc = parts[0].strip() if len(parts) > 0 else ""
        osa_bid = parts[1].strip() if len(parts) > 1 else ""
        osa_title = parts[3].strip(_TITLE_ASCII_WS) if len(parts) > 3 else ""
        return _FrontmostProbeResult(
            process=osa_proc,
            bundle_id=osa_bid,
            title=osa_title,
            pid=app_pid,
            document=doc,
            raw_ax_title="" if is_ghostty_app(osa_proc, osa_bid) else osa_title,
        )

    def _query_frontmost_process_and_title(
        self, *, deadline: float | None = None
    ) -> tuple[str, str, str, int]:
        probe = self._query_frontmost_probe(deadline=deadline)
        return probe.process, probe.bundle_id, probe.title, probe.pid

    def _query_apple_terminal_ex(
        self,
        *,
        deadline: float | None = None,
        cancel_token: CancelToken | None = None,
    ) -> tuple[str, tuple[int, str, str, str] | None]:
        to = _remaining_fg_timeout(2.5, deadline)
        if to is None:
            return "err", None
        p = self._run_osascript(
            ["-e", _TERMINAL_QUERY_SCRIPT],
            timeout=to,
            cancel_token=cancel_token,
            cancellable=True,
        )
        if p is None or p.returncode != 0:
            return "err", None
        raw = p.stdout.rstrip("\r\n")
        stripped = raw.strip()
        if not stripped:
            return "err", None
        if stripped == "not_frontmost":
            return "not_frontmost", None
        parts = raw.split(_APPLE_SEP)
        if len(parts) < 4 or parts[0] != "at1":
            return "err", None
        front_flag = parts[5].strip() if len(parts) > 5 else ""
        try:
            win_id = max(0, int(parts[1].strip())) if parts[1].strip() else 0
        except ValueError:
            win_id = 0
        tab_tty = normalize_tty_path(parts[2].strip())
        if not tab_tty and win_id <= 0:
            return ("not_frontmost", None) if front_flag == "0" else ("err", None)
        wname = parts[3].strip(_TITLE_ASCII_WS)
        tcustom = parts[4].strip(_TITLE_ASCII_WS) if len(parts) > 4 else ""
        eff_title = (
            f"{wname} {tcustom}".strip(_TITLE_ASCII_WS)
            if (tcustom and tcustom not in wname)
            else (wname or tcustom)
        )
        info = (win_id, eff_title, tab_tty, wname)
        if front_flag == "1":
            return "ok_frontmost", info
        if front_flag == "0":
            return "not_frontmost", info
        return "ok_unknown", info

    def _query_iterm2_terminal_ex(
        self,
        *,
        deadline: float | None = None,
        cancel_token: CancelToken | None = None,
    ) -> tuple[str, tuple[int, str, str, str] | None]:
        if time.monotonic() < self._iterm2_osa_retry_after or not _can_automate_bundle_without_prompt(ITERM2_BUNDLE_ID):
            return "err", None
        to = _remaining_fg_timeout(1.5, deadline)
        if to is None:
            return "err", None
        p = self._run_osascript(
            ["-e", _ITERM2_QUERY_SCRIPT],
            timeout=to,
            cancel_token=cancel_token,
            cancellable=True,
        )
        if p is None:
            return "err", None
        if p.returncode != 0:
            err_low = (p.stderr or "").lower()
            if "-1743" in err_low or "(1743)" in err_low or "-1744" in err_low or "not authorized" in err_low:
                self._iterm2_osa_retry_after = time.monotonic() + 60.0
            return "err", None
        raw = p.stdout.rstrip("\r\n")
        stripped = raw.strip()
        if not stripped:
            return "err", None
        if stripped == "not_frontmost":
            return "not_frontmost", None
        parts = raw.split(_APPLE_SEP)
        if len(parts) < 4 or parts[0] != "it1":
            return "err", None
        front_flag = parts[5].strip() if len(parts) > 5 else ""
        try:
            win_id = max(0, int(parts[1].strip())) if parts[1].strip() else 0
        except ValueError:
            win_id = 0
        tab_tty = normalize_tty_path(parts[2].strip())
        if not tab_tty:
            return ("not_frontmost", None) if front_flag == "0" else ("err", None)
        wname = parts[3].strip(_TITLE_ASCII_WS)
        sname = parts[4].strip(_TITLE_ASCII_WS) if len(parts) > 4 else ""
        eff_title = (
            f"{wname} {sname}".strip(_TITLE_ASCII_WS)
            if (sname and sname not in wname)
            else (wname or sname)
        )
        info = (win_id, eff_title, tab_tty, wname)
        if front_flag == "1":
            return "ok_frontmost", info
        if front_flag == "0":
            return "not_frontmost", info
        return "ok_unknown", info

    def _query_ghostty_terminal_ex(
        self,
        *,
        deadline: float | None = None,
        cancel_token: CancelToken | None = None,
    ) -> tuple[str, tuple[str, str, str, str, int] | None]:
        """Query Ghostty focused terminal and return ``(verdict, info)``.

        Verdict values:
        - ``"ok_front"``: receiving Ghostty instance confirmed ``frontmost == true``.
        - ``"not_frontmost"``: receiving Ghostty instance confirmed ``frontmost == false``
          (``info`` may still be populated for single-instance zero-regression handling,
          but MUST be discarded when ``app_instances >= 2``).
        - ``"ok_unknown"``: legacy 5-field response without ``frontmost`` flag.
        - ``"unavailable"``: timeout, non-zero exit (incl. ``-1743``), no windows, or empty ID.
        """
        to = _remaining_fg_timeout(2.5, deadline)
        if to is None:
            return "unavailable", None
        p = self._run_osascript(
            ["-e", _GHOSTTY_QUERY_SCRIPT],
            timeout=to,
            cancel_token=cancel_token,
            cancellable=True,
        )
        if p is None or p.returncode != 0:
            return "unavailable", None
        raw = p.stdout.rstrip("\r\n")
        stripped = raw.strip()
        if not stripped:
            return "unavailable", None
        if stripped == "not_frontmost":
            return "not_frontmost", None
        parts = raw.split(_APPLE_SEP)
        surface_id = parts[0].strip() if len(parts) > 0 else ""
        if not surface_id or surface_id == "not_frontmost":
            return "unavailable", None
        try:
            t_pid = int(parts[4].strip()) if len(parts) > 4 and parts[4].strip() else 0
        except ValueError:
            t_pid = 0
        info = (
            surface_id,
            parts[1].strip(_TITLE_ASCII_WS) if len(parts) > 1 else "",
            parts[2].strip() if len(parts) > 2 else "",
            parts[3].strip() if len(parts) > 3 else "",
            t_pid,
        )
        front_flag = parts[5].strip() if len(parts) > 5 else ""
        if front_flag == "1":
            return "ok_front", info
        if front_flag == "0":
            return "not_frontmost", info
        return "ok_unknown", info

    def _resolve_ghostty_focus(
        self,
        *,
        app_pid: int,
        app_hwnd: int,
        app_instances: int,
        deadline: float | None = None,
        cancel_token: CancelToken | None = None,
    ) -> _GhosttyFocusResult:
        verdict, info = self._query_ghostty_terminal_ex(
            deadline=deadline, cancel_token=cancel_token
        )
        if cancel_token is not None and cancel_token.is_cancelled():
            return _GhosttyFocusResult("unavailable")
        if verdict == "unavailable":
            return _GhosttyFocusResult("unavailable")
        if app_instances == 1:
            if info is not None:
                return _GhosttyFocusResult("surface", info=info)
            return _GhosttyFocusResult("unavailable")
        if app_instances == 0:
            # Unknown instance count (e.g. no shim / System Events probe): fail closed
            # on not_frontmost or ok_unknown; on explicit ok_front, recheck the live
            # frontmost positive GUI PID before accepting the returned surface so a
            # P2 -> P1 focus switch before AppleScript cannot hijack the origin.
            if verdict != "ok_front" or info is None:
                return _GhosttyFocusResult("mismatch")
            recheck = self._query_frontmost_probe(deadline=deadline, cancel_token=cancel_token)
            if cancel_token is not None and cancel_token.is_cancelled():
                return _GhosttyFocusResult("unavailable")
            recheck_is_ghostty = is_ghostty_app(recheck.process, recheck.bundle_id)
            pid_ok = app_pid > 0 and recheck.pid == app_pid
            hwnd_ok = (app_hwnd <= 0) or (recheck.hwnd <= 0) or (recheck.hwnd == app_hwnd)
            if recheck_is_ghostty and pid_ok and hwnd_ok:
                return _GhosttyFocusResult(
                    "surface",
                    info=info,
                    recheck_title=recheck.title,
                    recheck_ax_trusted=recheck.ax_trusted,
                    recheck_app_instances=max(app_instances, recheck.app_instances),
                )
            return _GhosttyFocusResult("mismatch")
        if verdict == "ok_unknown":
            return _GhosttyFocusResult("mismatch")
        recheck = self._query_frontmost_probe(deadline=deadline, cancel_token=cancel_token)
        if cancel_token is not None and cancel_token.is_cancelled():
            return _GhosttyFocusResult("unavailable")
        recheck_is_ghostty = is_ghostty_app(recheck.process, recheck.bundle_id)
        if verdict == "ok_front":
            pid_ok = (app_pid <= 0) or (recheck.pid == app_pid)
            hwnd_ok = (app_hwnd <= 0) or (recheck.hwnd == app_hwnd)
            if info is not None and recheck_is_ghostty and pid_ok and hwnd_ok:
                return _GhosttyFocusResult(
                    "surface",
                    info=info,
                    recheck_title=recheck.title,
                    recheck_ax_trusted=recheck.ax_trusted,
                    recheck_app_instances=max(app_instances, recheck.app_instances),
                )
            return _GhosttyFocusResult("mismatch")
        if (
            recheck_is_ghostty
            and app_pid > 0
            and app_hwnd > 0
            and recheck.pid == app_pid
            and recheck.hwnd == app_hwnd
        ):
            return _GhosttyFocusResult(
                "secondary",
                recheck_title=recheck.title,
                recheck_raw_ax_title=recheck.raw_ax_title or recheck.title,
                recheck_ax_trusted=recheck.ax_trusted,
                recheck_app_instances=max(app_instances, recheck.app_instances),
            )
        return _GhosttyFocusResult("mismatch")

    def _resolve_ghostty_window(
        self,
        *,
        app_hwnd: int,
        app_name: str,
        win_title: str,
        bundle_id: str,
        app_pid: int,
        from_shim: bool,
        ax_trusted: bool | None,
        app_instances: int,
        hint: ForegroundWindow | None = None,
        deadline: float | None = None,
        cancel_token: CancelToken | None = None,
        lightweight_origin: bool = False,
        document: str = "",
        page_url: str = "",
        raw_ax_title: str = "",
    ) -> ForegroundWindow:
        """Unified Ghostty focus-to-window resolution shared by foreground probes and origin capture."""
        eff_name = app_name or "Ghostty"
        eff_bundle = bundle_id or GHOSTTY_BUNDLE_ID

        def _drifted(eff_inst: int) -> ForegroundWindow:
            if hint is not None:
                return replace(
                    hint,
                    origin_drifted=True,
                    app_instances=max(hint.app_instances, eff_inst),
                )
            return ForegroundWindow(
                app_hwnd,
                eff_name,
                win_title,
                eff_bundle,
                pid=app_pid,
                ax_trusted=ax_trusted,
                origin_drifted=True,
                app_instances=eff_inst,
            )

        if not (from_shim and app_hwnd <= 0):
            focus = self._resolve_ghostty_focus(
                app_pid=app_pid,
                app_hwnd=app_hwnd,
                app_instances=app_instances,
                deadline=deadline,
                cancel_token=cancel_token,
            )
            if cancel_token is not None and cancel_token.is_cancelled():
                return ForegroundWindow(origin_drifted=True)
            eff_inst = max(app_instances, focus.recheck_app_instances)
            if focus.kind == "surface" and focus.info is not None:
                surface_id, q_title, tty, cwd, q_pid = focus.info
                eff_raw_ax = raw_ax_title or (
                    hint.raw_ax_title.strip(_TITLE_ASCII_WS) if hint is not None else ""
                )
                if (
                    eff_raw_ax
                    and q_title
                    and (hint is not None or lightweight_origin)
                    and _has_conflicting_session_token((eff_raw_ax,), (q_title,))
                ):
                    return _drifted(eff_inst)
                if lightweight_origin:
                    return ForegroundWindow(
                        app_hwnd,
                        eff_name,
                        q_title or win_title,
                        eff_bundle,
                        surface_id=surface_id,
                        tty=tty,
                        cwd=cwd,
                        pid=q_pid if q_pid > 0 else app_pid,
                        document=document,
                        page_url=page_url,
                        ax_trusted=ax_trusted,
                        app_instances=eff_inst,
                        raw_ax_title=raw_ax_title,
                    )
                g_win = self._enrich_window_tmux_target(
                    ForegroundWindow(
                        app_hwnd,
                        eff_name,
                        q_title,
                        eff_bundle,
                        surface_id,
                        tty,
                        cwd,
                        q_pid,
                        ax_trusted=ax_trusted,
                        app_instances=eff_inst,
                        raw_ax_title=raw_ax_title,
                    ),
                    deadline=deadline,
                )
                if hint is not None and self.origin_resolution_conflicted(hint, g_win):
                    return replace(hint, origin_drifted=True)
                return g_win
            if focus.kind == "secondary" and app_hwnd > 0 and app_pid > 0:
                # Deliberate exception to the single-instance Ghostty surface lock:
                # a verified secondary Ghostty process (not_frontmost + live recheck
                # matching exact positive GUI PID & CGWindowNumber) can never obtain
                # an AppleScript surface_id; degrading to window-level Cmd+V avoids
                # permanent clipboard-only lockout. Query failures remain fail-closed.
                sec_win = self._build_ghostty_secondary_window(
                    hwnd=app_hwnd,
                    process=eff_name,
                    title=win_title or focus.recheck_title,
                    bundle_id=eff_bundle,
                    app_pid=app_pid,
                    ax_trusted=ax_trusted if ax_trusted is not None else focus.recheck_ax_trusted,
                    app_instances=eff_inst,
                    raw_ax_title=raw_ax_title or focus.recheck_raw_ax_title or win_title or focus.recheck_title,
                    deadline=deadline,
                    probe_ptys=not lightweight_origin,
                )
                if hint is not None and self.origin_resolution_conflicted(hint, sec_win):
                    return _drifted(eff_inst)
                return sec_win
            if focus.kind == "mismatch" or eff_inst != 1 or lightweight_origin:
                return _drifted(eff_inst)
        elif app_instances != 1 or lightweight_origin:
            return _drifted(app_instances)

        if not win_title and not from_shim and ax_trusted is not False:
            win_title = self._query_ax_title(deadline=deadline, cancel_token=cancel_token)
        windowless_shim = bool(from_shim and app_hwnd <= 0)
        will_enrich = not windowless_shim
        g_first_tok: list[str] = []
        g_first_cli: list[str] = []
        g_title_fb = self._append_tmux_pane_title(
            win_title,
            eff_name,
            eff_bundle,
            deadline=deadline,
            reserve_sec=0.4 if will_enrich else 0.0,
            app_instances=app_instances,
            tty_ambiguous=windowless_shim,
            token_out=g_first_tok,
            cli_out=g_first_cli,
        )
        g_win = ForegroundWindow(
            app_hwnd,
            eff_name,
            g_title_fb,
            eff_bundle,
            pid=app_pid,
            ax_trusted=ax_trusted,
            tty_ambiguous=windowless_shim,
            app_instances=app_instances,
            raw_ax_title=raw_ax_title,
        )
        return (
            self._enrich_window_tmux_target(
                g_win,
                deadline=deadline,
                first_tmux_token=g_first_tok[0] if g_first_tok else "",
                first_tmux_cli=g_first_cli[0] if g_first_cli else None,
            )
            if will_enrich
            else g_win
        )

    def _build_ghostty_secondary_window(
        self,
        *,
        hwnd: int,
        process: str,
        title: str,
        bundle_id: str,
        app_pid: int,
        ax_trusted: bool | None,
        app_instances: int,
        raw_ax_title: str = "",
        deadline: float | None = None,
        probe_ptys: bool = True,
    ) -> ForegroundWindow:
        eff_name = process or "Ghostty"
        eff_bundle = bundle_id or GHOSTTY_BUNDLE_ID
        tab_tty = ""
        tty_ambiguous = False
        if probe_ptys:
            tab_ttys: set[str] = set()
            if app_pid > 1:
                ps_to = _remaining_fg_timeout(1.0, deadline)
                if ps_to is not None:
                    try:
                        rows = SessionTracker(env=self.env)._list_darwin_user_ps_rows(timeout_sec=ps_to)
                    except Exception:
                        rows = None
                    if rows:
                        tab_ttys, _ = collect_darwin_window_pty_tree(
                            rows, app_pid, exclude_root_tty=True
                        )
            if len(tab_ttys) == 1:
                tab_tty = next(iter(tab_ttys))
            else:
                tty_ambiguous = True
        # Deliberately skip _append_tmux_pane_title and _enrich_window_tmux_target:
        # daemon $TMUX or background P1 tmux clients must never pollute P2's title or
        # promote a window-level fallback into tmux paste-buffer delivery.
        return ForegroundWindow(
            hwnd=hwnd,
            process=eff_name,
            title=title,
            bundle_id=eff_bundle,
            surface_id="",
            tty=tab_tty,
            cwd="",
            pid=app_pid,
            ax_trusted=ax_trusted,
            tmux_socket="",
            tmux_pane="",
            tty_ambiguous=tty_ambiguous,
            app_instances=app_instances,
            ghostty_window_fallback=True,
            raw_ax_title=(raw_ax_title or title).strip(_TITLE_ASCII_WS),
        )

    def _append_tmux_pane_title(
        self,
        win_title: str,
        app_name: str,
        bundle_id: str = "",
        *,
        deadline: float | None = None,
        reserve_sec: float = 0.0,
        app_instances: int = 0,
        tty_ambiguous: bool = False,
        client_tty: str = "",
        token_out: list[str] | None = None,
        cli_out: list[str] | None = None,
    ) -> str:
        if app_instances >= 2 or tty_ambiguous:
            return win_title
        tmux_exe = self._resolve_tmux_exe() if self.env.get("TMUX") else ""
        if tmux_exe and (
            not (app_name or bundle_id) or is_macos_terminal_window(app_name, bundle_id)
        ):
            eff_deadline = (
                deadline - max(0.0, float(reserve_sec)) if deadline is not None else None
            )
            pane_to = _remaining_fg_timeout(1.5, eff_deadline, min_sec=0.1)
            if pane_to is None:
                return win_title
            tmux_env = {k: v for k, v in self.env.items() if k != "TMUX_PANE"}
            norm_client_tty = normalize_tty_path(client_tty)
            if norm_client_tty and norm_client_tty.startswith("/dev/"):
                try:
                    tp = subprocess.run(
                        [tmux_exe, "list-clients", "-F", f"#{{client_tty}}{_TMUX_FIELD_SEP}#{{pane_title}}"],
                        stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", env=tmux_env, timeout=pane_to, check=False,
                    )
                except (OSError, subprocess.SubprocessError):
                    return win_title
                if tp.returncode != 0 or not tp.stdout:
                    return win_title
                matched_titles: list[str] = []
                for line in tp.stdout.splitlines():
                    if _TMUX_FIELD_SEP not in line:
                        continue
                    raw_tty, raw_pane_title = line.split(_TMUX_FIELD_SEP, 1)
                    if normalize_tty_path(raw_tty) == norm_client_tty:
                        matched_titles.append(raw_pane_title.strip(_TITLE_ASCII_WS))
                if len(matched_titles) == 1 and matched_titles[0]:
                    pane_t = matched_titles[0]
                    if token_out is not None or cli_out is not None:
                        pane_hint = _extract_session_hint(pane_t)
                        if pane_hint is not None:
                            if token_out is not None:
                                token_out.append(pane_hint.session_token)
                            if cli_out is not None:
                                cli_out.append(extract_effective_title_cli(pane_t))
                    return f"{win_title} {pane_t}".strip(_TITLE_ASCII_WS)
                return win_title
            try:
                tp = subprocess.run(
                    [tmux_exe, "display-message", "-p", "#{pane_title}"],
                    stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", env=tmux_env, timeout=pane_to, check=False,
                )
                if tp.returncode == 0 and tp.stdout.strip(_TITLE_ASCII_WS):
                    pane_t = tp.stdout.strip(_TITLE_ASCII_WS)
                    if token_out is not None or cli_out is not None:
                        pane_hint = _extract_session_hint(pane_t)
                        if pane_hint is not None:
                            if token_out is not None:
                                token_out.append(pane_hint.session_token)
                            if cli_out is not None:
                                cli_out.append(extract_effective_title_cli(pane_t))
                    return f"{win_title} {pane_t}".strip(_TITLE_ASCII_WS)
            except (OSError, subprocess.SubprocessError):
                pass
        return win_title

    def is_allowed_terminal(self, window: ForegroundWindow) -> bool:
        return is_macos_terminal_window(window.process, window.bundle_id)

    def capture_lightweight_origin(
        self, *, deadline: float | None = None, cancel_token: CancelToken | None = None,
    ) -> ForegroundWindow:
        """Capture lightweight foreground window identity synchronously before startup/reply."""
        if cancel_token is not None and cancel_token.is_cancelled():
            return ForegroundWindow(origin_drifted=True)
        probe = self._query_frontmost_probe(deadline=deadline, cancel_token=cancel_token)
        if cancel_token is not None and cancel_token.is_cancelled():
            return ForegroundWindow(origin_drifted=True)
        if is_ghostty_app(probe.process, probe.bundle_id):
            sampled = self._resolve_ghostty_window(
                app_hwnd=probe.hwnd, app_name=probe.process, win_title=probe.title,
                bundle_id=probe.bundle_id, app_pid=probe.pid, from_shim=probe.from_shim,
                ax_trusted=probe.ax_trusted, app_instances=probe.app_instances,
                deadline=deadline, cancel_token=cancel_token, lightweight_origin=True,
                document=probe.document, page_url=probe.page_url, raw_ax_title=probe.raw_ax_title,
            )
        else:
            windowless_shim = bool(probe.from_shim and probe.hwnd <= 0)
            is_multi_term = probe.app_instances >= 2 and (
                is_apple_terminal_app(probe.process, probe.bundle_id)
                or is_iterm2_app(probe.process, probe.bundle_id)
            )
            tty_ambiguous = bool(
                is_multi_term or (windowless_shim and is_macos_terminal_window(probe.process, probe.bundle_id))
            )
            sampled = ForegroundWindow(
                probe.hwnd, probe.process, probe.title, probe.bundle_id,
                pid=probe.pid, document=probe.document, page_url=probe.page_url,
                ax_trusted=probe.ax_trusted, tty_ambiguous=tty_ambiguous,
                app_instances=probe.app_instances, raw_ax_title=probe.raw_ax_title,
            )
        if sampled is None or sampled.origin_drifted:
            return ForegroundWindow(origin_drifted=True)
        if (
            is_ghostty_app(sampled.process, sampled.bundle_id)
            and not sampled.surface_id and not sampled.tmux_pane and not sampled.ghostty_window_fallback
        ):
            return replace(sampled, origin_drifted=True)
        return sampled

    def get_foreground_window(
        self,
        *,
        hint: ForegroundWindow | None = None,
        deadline: float | None = None,
        cancel_token: CancelToken | None = None,
    ) -> ForegroundWindow:
        if cancel_token is not None and cancel_token.is_cancelled():
            return ForegroundWindow(origin_drifted=True)
        eff_deadline = deadline_after(MACOS_FG_PROBE_BUDGET_SEC, clock=time.monotonic)
        if deadline is not None:
            eff_deadline = min(eff_deadline, float(deadline))
        return self._get_foreground_window_scoped(
            hint=hint, deadline=eff_deadline, cancel_token=cancel_token
        )

    get_foreground_window._accepts_cancel_token = True  # type: ignore[attr-defined]

    def _get_foreground_window_scoped(
        self,
        *,
        hint: ForegroundWindow | None = None,
        deadline: float | None = None,
        cancel_token: CancelToken | None = None,
    ) -> ForegroundWindow:
        if cancel_token is not None and cancel_token.is_cancelled():
            return ForegroundWindow(origin_drifted=True)
        if hint is not None and (hint.process or hint.bundle_id):
            app_name, bundle_id, win_title, app_pid, app_hwnd = (
                hint.process,
                hint.bundle_id,
                hint.title,
                hint.pid,
                hint.hwnd,
            )
            raw_hint_doc = (hint.document or "").strip()
            win_doc = raw_hint_doc if raw_hint_doc.lower().startswith("file://") else ""
            win_page_url = (hint.page_url or "").strip()
            from_shim = hint.ax_trusted is not None
            ax_trusted = hint.ax_trusted
            app_instances = hint.app_instances
            raw_ax_title = (hint.raw_ax_title or "").strip(_TITLE_ASCII_WS)
            if (
                not is_ghostty_app(app_name, bundle_id)
                and not is_apple_terminal_app(app_name, bundle_id)
                and not is_iterm2_app(app_name, bundle_id)
                and not win_title
                and not from_shim
                and ax_trusted is not False
            ):
                win_title = self._query_ax_title(deadline=deadline, cancel_token=cancel_token)
                if cancel_token is not None and cancel_token.is_cancelled():
                    return ForegroundWindow(origin_drifted=True)
                if not raw_ax_title:
                    raw_ax_title = win_title
        else:
            probe = self._query_frontmost_probe(deadline=deadline, cancel_token=cancel_token)
            if cancel_token is not None and cancel_token.is_cancelled():
                return ForegroundWindow(origin_drifted=True)
            app_name = probe.process
            bundle_id = probe.bundle_id
            win_title = probe.title
            app_pid = probe.pid
            app_hwnd = probe.hwnd
            from_shim = probe.from_shim
            ax_trusted = probe.ax_trusted
            win_doc = probe.document
            win_page_url = probe.page_url
            app_instances = probe.app_instances
            raw_ax_title = probe.raw_ax_title

        if is_ghostty_app(app_name, bundle_id):
            return self._resolve_ghostty_window(
                app_hwnd=app_hwnd,
                app_name=app_name,
                win_title=win_title,
                bundle_id=bundle_id,
                app_pid=app_pid,
                from_shim=from_shim,
                ax_trusted=ax_trusted,
                app_instances=app_instances,
                hint=hint,
                deadline=deadline,
                cancel_token=cancel_token,
                raw_ax_title=raw_ax_title,
            )

        if is_apple_terminal_app(app_name, bundle_id):
            eff_name = app_name or "Terminal"
            eff_bundle = bundle_id or APPLE_TERMINAL_BUNDLE_ID
            windowless_shim = bool(from_shim and app_hwnd <= 0)
            multi_instance = app_instances >= 2
            saw_other_panel = False
            if not windowless_shim and not multi_instance:
                t_verdict, t_info = self._query_apple_terminal_ex(
                    deadline=deadline, cancel_token=cancel_token
                )
                if cancel_token is not None and cancel_token.is_cancelled():
                    return ForegroundWindow(origin_drifted=True)
                if app_instances == 0 and t_verdict == "not_frontmost":
                    return ForegroundWindow(
                        app_hwnd,
                        eff_name,
                        win_title,
                        eff_bundle,
                        pid=app_pid,
                        ax_trusted=ax_trusted,
                        tty_ambiguous=True,
                        origin_drifted=True,
                        app_instances=app_instances,
                        raw_ax_title=raw_ax_title,
                    )
                if t_info is not None:
                    t_wid, t_title, t_tty, t_wname = t_info
                    is_other_panel = bool(
                        (
                            win_title
                            and t_wname
                            and _normalize_title_for_drift(win_title) != _normalize_title_for_drift(t_wname)
                            and (app_hwnd <= 0 or t_wid <= 0 or app_hwnd != t_wid)
                        )
                        or (
                            not win_title
                            and ax_trusted is False
                            and app_hwnd > 0
                            and t_wid > 0
                            and app_hwnd != t_wid
                        )
                    )
                    if not is_other_panel:
                        eff_hwnd = t_wid if t_wid > 0 else app_hwnd
                        merged_title = t_title or win_title
                        t_first_tok: list[str] = []
                        t_first_cli: list[str] = []
                        enriched_title = self._append_tmux_pane_title(
                            merged_title,
                            eff_name,
                            eff_bundle,
                            deadline=deadline,
                            reserve_sec=0.4,
                            app_instances=app_instances,
                            client_tty=t_tty,
                            token_out=t_first_tok,
                            cli_out=t_first_cli,
                        )
                        norm_t_tty = normalize_tty_path(t_tty)
                        tmux_title_appended = bool(
                            norm_t_tty
                            and norm_t_tty.startswith("/dev/")
                            and _outer_title_matches_hint(hint, t_wname)
                            and _extract_session_hint(merged_title) is None
                            and enriched_title != merged_title
                        )
                        return self._enrich_window_tmux_target(
                            ForegroundWindow(
                                eff_hwnd,
                                eff_name,
                                enriched_title,
                                eff_bundle,
                                tty=t_tty,
                                pid=app_pid,
                                ax_trusted=ax_trusted,
                                app_instances=app_instances,
                                raw_ax_title=raw_ax_title,
                                tmux_title_appended=tmux_title_appended,
                            ),
                            deadline=deadline,
                            first_tmux_token=t_first_tok[0] if t_first_tok else "",
                            first_tmux_cli=t_first_cli[0] if t_first_cli else None,
                        )
                    saw_other_panel = True
            if not win_title and not from_shim and ax_trusted is not False:
                win_title = self._query_ax_title(deadline=deadline, cancel_token=cancel_token)
                if cancel_token is not None and cancel_token.is_cancelled():
                    return ForegroundWindow(origin_drifted=True)
                if not raw_ax_title:
                    raw_ax_title = win_title
            tty_ambiguous = bool(multi_instance or saw_other_panel or windowless_shim)
            will_enrich = not tty_ambiguous
            term_first_tok: list[str] = []
            term_first_cli: list[str] = []
            term_enriched_title = self._append_tmux_pane_title(
                win_title,
                eff_name,
                eff_bundle,
                deadline=deadline,
                reserve_sec=0.4 if will_enrich else 0.0,
                app_instances=app_instances,
                tty_ambiguous=tty_ambiguous,
                token_out=term_first_tok,
                cli_out=term_first_cli,
            )
            term_win = ForegroundWindow(
                app_hwnd,
                eff_name,
                term_enriched_title,
                eff_bundle,
                pid=app_pid,
                ax_trusted=ax_trusted,
                tty_ambiguous=tty_ambiguous,
                app_instances=app_instances,
                raw_ax_title=raw_ax_title,
            )
            if will_enrich:
                return self._enrich_window_tmux_target(
                    term_win,
                    deadline=deadline,
                    first_tmux_token=term_first_tok[0] if term_first_tok else "",
                    first_tmux_cli=term_first_cli[0] if term_first_cli else None,
                )
            return term_win

        if is_iterm2_app(app_name, bundle_id):
            eff_name = app_name or "iTerm2"
            eff_bundle = bundle_id or ITERM2_BUNDLE_ID
            windowless_shim = bool(from_shim and app_hwnd <= 0)
            multi_instance = app_instances >= 2
            saw_other_iterm_panel = False
            if not windowless_shim and not multi_instance:
                it_verdict, it_info = self._query_iterm2_terminal_ex(
                    deadline=deadline, cancel_token=cancel_token
                )
                if cancel_token is not None and cancel_token.is_cancelled():
                    return ForegroundWindow(origin_drifted=True)
                if app_instances == 0 and it_verdict == "not_frontmost":
                    return ForegroundWindow(
                        app_hwnd,
                        eff_name,
                        win_title,
                        eff_bundle,
                        pid=app_pid,
                        ax_trusted=ax_trusted,
                        document=win_doc,
                        tty_ambiguous=True,
                        origin_drifted=True,
                        app_instances=app_instances,
                        raw_ax_title=raw_ax_title,
                    )
                if it_info is not None:
                    it_wid, it_title, it_tty, it_wname = it_info
                    is_other_iterm_panel = bool(
                        win_title
                        and it_wname
                        and _normalize_title_for_drift(win_title) != _normalize_title_for_drift(it_wname)
                        and (it_wname not in win_title and win_title not in it_wname)
                    )
                    if not is_other_iterm_panel:
                        eff_hwnd = app_hwnd if app_hwnd > 0 else it_wid
                        merged_it_title = win_title or it_title
                        if it_title and win_title and it_title not in win_title:
                            merged_it_title = f"{win_title} {it_title}".strip(_TITLE_ASCII_WS)
                        it_first_tok: list[str] = []
                        it_first_cli: list[str] = []
                        enriched_it_title = self._append_tmux_pane_title(
                            merged_it_title,
                            eff_name,
                            eff_bundle,
                            deadline=deadline,
                            reserve_sec=0.4,
                            app_instances=app_instances,
                            client_tty=it_tty,
                            token_out=it_first_tok,
                            cli_out=it_first_cli,
                        )
                        norm_it_tty = normalize_tty_path(it_tty)
                        tmux_title_appended = bool(
                            norm_it_tty
                            and norm_it_tty.startswith("/dev/")
                            and _outer_title_matches_hint(hint, it_wname)
                            and _extract_session_hint(merged_it_title) is None
                            and enriched_it_title != merged_it_title
                        )
                        return self._enrich_window_tmux_target(
                            ForegroundWindow(
                                eff_hwnd,
                                eff_name,
                                enriched_it_title,
                                eff_bundle,
                                tty=it_tty,
                                pid=app_pid,
                                ax_trusted=ax_trusted,
                                app_instances=app_instances,
                                raw_ax_title=raw_ax_title,
                                tmux_title_appended=tmux_title_appended,
                            ),
                            deadline=deadline,
                            first_tmux_token=it_first_tok[0] if it_first_tok else "",
                            first_tmux_cli=it_first_cli[0] if it_first_cli else None,
                        )
                    saw_other_iterm_panel = True
            if hint is not None and not win_title and not from_shim and ax_trusted is not False:
                win_title = self._query_ax_title(deadline=deadline, cancel_token=cancel_token)
                if cancel_token is not None and cancel_token.is_cancelled():
                    return ForegroundWindow(origin_drifted=True)
                if not raw_ax_title:
                    raw_ax_title = win_title
            tty_ambiguous = bool(multi_instance or saw_other_iterm_panel or windowless_shim)
            will_enrich = not tty_ambiguous
            iterm_first_tok: list[str] = []
            iterm_first_cli: list[str] = []
            iterm_enriched_title = self._append_tmux_pane_title(
                win_title,
                eff_name,
                eff_bundle,
                deadline=deadline,
                reserve_sec=0.4 if will_enrich else 0.0,
                app_instances=app_instances,
                tty_ambiguous=tty_ambiguous,
                token_out=iterm_first_tok,
                cli_out=iterm_first_cli,
            )
            iterm_win = ForegroundWindow(
                app_hwnd,
                eff_name,
                iterm_enriched_title,
                eff_bundle,
                pid=app_pid,
                ax_trusted=ax_trusted,
                document=win_doc,
                tty_ambiguous=tty_ambiguous,
                app_instances=app_instances,
                raw_ax_title=raw_ax_title,
            )
            if will_enrich:
                return self._enrich_window_tmux_target(
                    iterm_win,
                    deadline=deadline,
                    first_tmux_token=iterm_first_tok[0] if iterm_first_tok else "",
                    first_tmux_cli=iterm_first_cli[0] if iterm_first_cli else None,
                )
            return iterm_win

        windowless_shim = bool(from_shim and app_hwnd <= 0)
        other_tty_ambiguous = bool(
            windowless_shim and is_macos_terminal_window(app_name, bundle_id)
        )
        will_enrich = not windowless_shim
        other_first_tok: list[str] = []
        other_first_cli: list[str] = []
        other_enriched_title = self._append_tmux_pane_title(
            win_title,
            app_name,
            bundle_id,
            deadline=deadline,
            reserve_sec=0.4 if will_enrich else 0.0,
            app_instances=app_instances,
            tty_ambiguous=other_tty_ambiguous,
            token_out=other_first_tok,
            cli_out=other_first_cli,
        )
        other_win = ForegroundWindow(
            app_hwnd,
            app_name,
            other_enriched_title,
            bundle_id,
            pid=app_pid,
            ax_trusted=ax_trusted,
            document=win_doc,
            page_url=win_page_url,
            tty_ambiguous=other_tty_ambiguous,
            app_instances=app_instances,
            raw_ax_title=raw_ax_title,
        )
        return (
            self._enrich_window_tmux_target(
                other_win,
                deadline=deadline,
                first_tmux_token=other_first_tok[0] if other_first_tok else "",
                first_tmux_cli=other_first_cli[0] if other_first_cli else None,
            )
            if will_enrich
            else other_win
        )

    _concurrent_origin_resolve: bool = True
    _GENERIC_TERMINAL_TITLES: frozenset[str] = frozenset(
        {"ghostty", "terminal", "终端", "iterm2", "iterm", "alacritty", "wezterm", "kitty"}
    )

    def origin_resolution_conflicted(
        self, trigger_win: ForegroundWindow | None, resolved: ForegroundWindow
    ) -> bool:
        if trigger_win is None:
            return False
        if trigger_win.origin_drifted or resolved.origin_drifted:
            return True
        if trigger_win.bundle_id and resolved.bundle_id:
            if trigger_win.bundle_id.lower() != resolved.bundle_id.lower():
                return True
        elif trigger_win.process and resolved.process:
            if trigger_win.process.lower() != resolved.process.lower():
                return True
        if trigger_win.hwnd > 0 and resolved.hwnd > 0 and trigger_win.hwnd != resolved.hwnd:
            return True
        if trigger_win.surface_id and resolved.surface_id and trigger_win.surface_id != resolved.surface_id:
            return True
        # Non-surface Ghostty windows both carry GUI app_pid; surface windows carry terminal.pid.
        # NEVER compare pid when either side has surface_id!
        if (
            not trigger_win.surface_id
            and not resolved.surface_id
            and is_ghostty_app(trigger_win.process, trigger_win.bundle_id)
            and is_ghostty_app(resolved.process, resolved.bundle_id)
            and trigger_win.pid > 1
            and resolved.pid > 1
            and trigger_win.pid != resolved.pid
        ):
            return True
        if trigger_win.tmux_pane:
            if not resolved.tmux_pane or trigger_win.tmux_pane != resolved.tmux_pane:
                return True
            if (
                trigger_win.tmux_socket
                and resolved.tmux_socket
                and not _same_tmux_server(trigger_win.tmux_socket, resolved.tmux_socket)
            ):
                return True
        t_tty = normalize_tty_path(trigger_win.tty)
        r_tty = normalize_tty_path(resolved.tty)
        if t_tty and r_tty and t_tty != r_tty:
            return True
        # Multi-instance Ghostty shim events carry AXTitle (window title, may legitimately differ from
        # AppleScript focused terminal.name); when resolving an unsurfaced Ghostty hint to an
        # authoritative surface_id, still catch conflicting explicit session tokens on both sides
        # while exempting plain AXTitle vs terminal.name differences.
        skip_ghostty_surface_title = bool(
            not trigger_win.surface_id
            and resolved.surface_id
            and is_ghostty_app(resolved.process, resolved.bundle_id)
            and trigger_win.ax_trusted is not None
            and max(trigger_win.app_instances, resolved.app_instances) >= 2
        )
        t_title = (trigger_win.title or "").strip(_TITLE_ASCII_WS)
        r_title = (resolved.title or "").strip(_TITLE_ASCII_WS)
        if t_title and r_title and t_title.lower() not in self._GENERIC_TERMINAL_TITLES:
            if skip_ghostty_surface_title:
                if _has_conflicting_session_token((t_title,), (r_title,)):
                    return True
            else:
                t_hint = _extract_session_hint(t_title)
                r_hint = _extract_session_hint(r_title)
                if t_hint is not None and r_hint is not None:
                    if not _guard_session_hints_compatible(t_hint, t_title, r_hint, r_title):
                        return True
                elif t_hint is not None or r_hint is not None:
                    tmux_appended_tag = False
                    if (
                        t_hint is None
                        and r_hint is not None
                        and bool(getattr(resolved, "tmux_title_appended", False))
                        and bool(resolved.tmux_pane)
                        and not resolved.tty_ambiguous
                        and not resolved.surface_id
                        and _extract_session_hint(trigger_win.raw_ax_title) is None
                    ):
                        t_outer_norm = _normalize_tmux_title_for_drift(t_title)
                        r_title_norm = _normalize_tmux_title_for_drift(r_title)
                        r_raw_ax = (resolved.raw_ax_title or "").strip(_TITLE_ASCII_WS)
                        tmux_appended_tag = bool(
                            t_outer_norm
                            and r_title_norm.startswith(t_outer_norm + " ")
                            and (
                                not r_raw_ax
                                or (
                                    _extract_session_hint(r_raw_ax) is None
                                    and _normalize_tmux_title_for_drift(r_raw_ax) == t_outer_norm
                                )
                            )
                        )
                    if not tmux_appended_tag:
                        return True
                else:
                    norm_fn = (
                        _normalize_tmux_title_for_drift
                        if (trigger_win.tmux_pane or resolved.tmux_pane)
                        else _normalize_title_for_drift
                    )
                    t_norm = norm_fn(t_title)
                    r_norm = norm_fn(r_title)
                    if t_norm and r_norm and t_norm != r_norm:
                        if not (r_norm.startswith(t_norm + " ") or t_norm.startswith(r_norm + " ")):
                            return True
        return False

    def resolve_foreground_window(
        self,
        window: ForegroundWindow | None = None,
        *,
        cancel_token: CancelToken | None = None,
    ) -> ForegroundWindow:
        if cancel_token is not None and cancel_token.is_cancelled():
            return ForegroundWindow(origin_drifted=True)
        if window is None:
            return self.get_foreground_window(cancel_token=cancel_token)
        fg_dl = deadline_after(MACOS_FG_PROBE_BUDGET_SEC, clock=time.monotonic)
        if is_ghostty_app(window.process, window.bundle_id):
            if _is_ghostty_window_fallback(window):
                if not window.tty and not window.tty_ambiguous:
                    return self._build_ghostty_secondary_window(
                        hwnd=window.hwnd,
                        process=window.process,
                        title=window.title,
                        bundle_id=window.bundle_id,
                        app_pid=window.pid,
                        ax_trusted=window.ax_trusted,
                        app_instances=window.app_instances,
                        raw_ax_title=window.raw_ax_title or window.title,
                        deadline=fg_dl,
                        probe_ptys=True,
                    )
                return window
            if window.surface_id or (
                window.title and window.app_instances < 2 and not self._which("osascript")
            ):
                return self._enrich_window_tmux_target(window, deadline=fg_dl)
            return self.get_foreground_window(hint=window, cancel_token=cancel_token)
        if is_apple_terminal_app(window.process, window.bundle_id) or is_iterm2_app(window.process, window.bundle_id):
            if window.app_instances >= 2:
                if window.tty or window.tmux_pane or window.tmux_socket or not window.tty_ambiguous:
                    return replace(window, tty="", tmux_socket="", tmux_pane="", tty_ambiguous=True)
                return window
            if window.tty_ambiguous and not window.tty:
                return window
            if window.tty or (window.title and not self._which("osascript")):
                return self._enrich_window_tmux_target(window, deadline=fg_dl)
            return self.get_foreground_window(hint=window, cancel_token=cancel_token)
        if (
            window.surface_id
            or window.title
            or (window.ax_trusted is not None and not self.env.get("TMUX"))
            or (window.hwnd and not self._which("osascript"))
        ):
            return self._enrich_window_tmux_target(window, deadline=fg_dl)
        if window.title and not window.process and not window.bundle_id:
            return self._enrich_window_tmux_target(window, deadline=fg_dl)
        return self.get_foreground_window(hint=window, cancel_token=cancel_token)

    resolve_foreground_window._accepts_cancel_token = True  # type: ignore[attr-defined]

    def beep(self, kind: str) -> None:
        snd = f"/System/Library/Sounds/{SOUND_MAP.get(kind, 'Basso.aiff')}"
        af_bin = self._which("afplay") if self.cfg.audio.beep else None
        if af_bin and os.path.isfile(snd):
            exe = af_bin if os.path.sep in af_bin and Path(af_bin).name == "afplay" else "afplay"
            try:
                subprocess.Popen([exe, snd], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                pass

    def _read_trusted_default_input_cache(self) -> tuple[str, str, bool, bool]:
        """Return latest trusted default input ``(uid, name, unique, in_alive)`` outside ``_rec_cond``."""
        with self._audio_cache_lock:
            if not (self._audio_status_known and self._hal_ok and self._default_input_uid):
                return "", "", False, False
            uid = self._default_input_uid
            return (
                uid,
                self._default_input_name,
                bool(self._default_input_name_unique and self._list_complete),
                bool(uid in self._alive_input_uids),
            )

    def _check_selected_input_disconnected(
        self,
        *,
        locked_uid: str,
        had_locked_uid_in_alive: bool,
        has_known_input: bool | None,
    ) -> tuple[bool, bool, int]:
        """Inspect cached CoreAudio input state outside _rec_cond (never nest locks)."""
        with self._audio_cache_lock:
            cur_ver = self._audio_event_ver
            if (
                not (has_known_input or locked_uid)
                or not self._audio_status_known
                or not self._hal_ok
                or not self._list_complete
            ):
                return False, (bool(self._has_audio_input) if self._audio_status_known else True), cur_ver
            if not self._has_audio_input:
                return True, False, cur_ver
            if (
                locked_uid
                and (had_locked_uid_in_alive or bool(self._alive_input_uids))
                and locked_uid not in self._alive_input_uids
            ):
                return True, bool(self._has_audio_input), cur_ver
            return False, bool(self._has_audio_input), cur_ver

    def _snapshot_audio_gate_from_live(
        self,
        live_st: dict[str, Any] | None,
        *,
        allow_untrusted_hal_no_mic: bool = True,
    ) -> tuple[bool, dict[str, Any], str, str, bool, set[str]]:
        """Evaluate live or cached CoreAudio snapshot and enforce fail-fast input/permission gates.

        Must be called strictly outside ``_rec_cond`` and ``_audio_cache_lock``.
        """
        if live_st is not None:
            eff_st: dict[str, Any] = live_st
            known = True
            hal_ok = bool(live_st.get("hal_ok", True))
            has_in = bool(live_st.get("has_input", True))
            def_uid = str(live_st.get("default_uid") or "").strip()
            def_name = str(live_st.get("default_name") or "").strip()
            def_uniq = bool(live_st.get("default_name_unique", False))
            alive = {str(u).strip() for u in (live_st.get("alive_uids") or []) if str(u).strip()}
        else:
            with self._audio_cache_lock:
                known = self._audio_status_known
                hal_ok = self._hal_ok
                list_complete = self._list_complete
                has_in = self._has_audio_input
                def_uid = self._default_input_uid
                def_name = self._default_input_name
                def_uniq = self._default_input_name_unique and hal_ok and list_complete
                alive = set(self._alive_input_uids)
                eff_st = (
                    {
                        "hal_ok": hal_ok,
                        "list_complete": list_complete,
                        "has_input": has_in,
                        "alive_uids": sorted(alive),
                        "mic_auth": self._mic_auth,
                        "has_graphic_session": self._has_graphic_session,
                        "is_remote_session": self._is_remote_session,
                    }
                    if known
                    else {}
                )
                if known and self._input_uid_names is not None:
                    eff_st["uid_names"] = dict(self._input_uid_names)
        if known and hal_ok and not has_in:
            self.last_audio_error = "coreaudio_no_input_device"
            raise NoMicrophoneError("no microphone input device available on macOS")
        if (perm_err := classify_macos_mic_permission(eff_st, self.env)) is not None:
            self.last_audio_error = "macos_mic_permission"
            raise perm_err
        if known and not has_in and (hal_ok or allow_untrusted_hal_no_mic):
            self.last_audio_error = "coreaudio_no_input_device"
            raise NoMicrophoneError("no microphone input device available on macOS")
        return known, eff_st, def_uid, def_name, def_uniq, alive

    def _should_consider_startup_reopen(self, rec: Any) -> bool:
        stats = self._read_recorder_startup_stats(rec)
        if not (bool(stats.get("nonzero_timeout")) and stats.get("deadzone_ms") is None):
            return False
        if not getattr(rec, "is_running", False):
            return False
        last_ts = float(getattr(rec, "last_chunk_ts", 0.0) or 0.0)
        return last_ts > 0.0 and (time.monotonic() - last_ts) < 0.5

    def start_recording(
        self,
        runtime_dir: Path,
        *,
        loopback: bool = False,
        seq_id: int | None = None,
        cancel_token: CancelToken | None = None,
    ) -> None:
        is_loopback = bool(loopback)
        if cancel_token is not None:
            cancel_token.checkpoint()
        self._stop_level_streamer()
        old_session: _MacRecSession | None = None
        old_idle = True
        old_stop_tok = 0
        aborted_before_probe = False
        with self._rec_cond:
            self._rec_gen += 1
            start_gen = self._rec_gen
            old_session = self._cur_session
            self._cur_session = None
            if old_session is not None:
                old_session.active = False
                old_session.aborted = True
                self._rec_cond.notify_all()
                old_idle = self._wait_session_idle_locked(old_session, self._busy_wait_timeout_sec)
                if old_idle:
                    old_stop_tok = self._register_stopping_locked(old_session.rec)
            if self._closed or self._rec_gen != start_gen:
                aborted_before_probe = True
        if old_session is not None and old_idle:
            try:
                old_session.rec.stop(drain_sec=0.0)
            finally:
                self._finish_stopping(old_stop_tok)
        if cancel_token is not None:
            cancel_token.checkpoint()
        if aborted_before_probe:
            return

        self.last_audio_error = ""
        self._last_stop_recorder_lost = False
        has_known_input: bool | None = None
        locked_uid = ""
        locked_name = ""
        locked_name_unique = False
        had_locked_uid_in_alive = False
        initial_mic_auth = ""
        init_is_remote_session: bool | None = None
        init_has_graphic_session: bool | None = None
        is_default_dev = self.audio_dev.lstrip(":").strip().lower() in ("", "default")
        if not self._shim_disabled and not self._closed:
            live_st = self._query_live_audio_status(timeout_sec=0.8, cancel_token=cancel_token)
            if cancel_token is not None:
                cancel_token.checkpoint()
            with self._rec_cond:
                if self._closed or self._rec_gen != start_gen:
                    return
            known, eff_st, def_uid, def_name, def_uniq, init_alive = (
                self._snapshot_audio_gate_from_live(live_st)
            )
            if known:
                has_known_input = True
                initial_mic_auth = str(eff_st.get("mic_auth") or "").strip().lower()
                raw_remote = eff_st.get("is_remote_session")
                if isinstance(raw_remote, bool):
                    init_is_remote_session = raw_remote
                raw_gui = eff_st.get("has_graphic_session")
                if isinstance(raw_gui, bool):
                    init_has_graphic_session = raw_gui
                if is_default_dev:
                    locked_uid = def_uid
                    locked_name = def_name
                    locked_name_unique = def_uniq
                    had_locked_uid_in_alive = bool(locked_uid and locked_uid in init_alive)
                else:
                    locked_uid, locked_name, locked_name_unique = _resolve_unique_named_input_uid(
                        eff_st, self.audio_dev
                    )
                    had_locked_uid_in_alive = bool(locked_uid and locked_uid in init_alive)

        # Phase 1: check cached device state outside _rec_cond, then register in-flight spawn under _rec_cond.
        if cancel_token is not None:
            cancel_token.checkpoint()
        disc_pre, has_in_pre, _ = self._check_selected_input_disconnected(
            locked_uid=locked_uid,
            had_locked_uid_in_alive=had_locked_uid_in_alive,
            has_known_input=has_known_input,
        )
        if disc_pre:
            self.last_audio_error = "coreaudio_device_disconnected"
            if not has_in_pre:
                raise NoMicrophoneError("no microphone input device available on macOS")
            raise MicrophoneUnavailableError(
                "selected microphone disconnected before capture start",
                reason_code="mic_unavailable",
                hud_state="mic_unavailable",
            )

        with self._rec_cond:
            if cancel_token is not None and cancel_token.is_cancelled():
                cancel_token.checkpoint()
            if self._closed or self._rec_gen != start_gen:
                return
            rec_obj = self._new_recorder()
            session = _MacRecSession(
                start_gen,
                rec_obj,
                runtime_dir,
                active_uid=locked_uid,
                active_name=locked_name,
                active_name_unique=locked_name_unique,
                daemon_seq_id=seq_id,
                initial_mic_auth=initial_mic_auth,
            )
            self._spawning_recs[start_gen] = rec_obj

        # Race 1 guard: buffer Attempt 0 silence alerts (incl. burst all_zero) until rec_1 is kept or replaced.
        defer_silence = isinstance(rec_obj, FfmpegWavRecorder) and not is_loopback
        flushing_silence = False
        deferred_silence_state = ""

        def _make_silence_cb(target_rec: Any, *, gated: bool) -> Callable[[str], None]:
            def _cb(st: str, s: _MacRecSession = session, r: Any = target_rec) -> None:
                nonlocal deferred_silence_state
                with self._rec_cond:
                    if (
                        self._closed
                        or self._rec_gen != s.gen
                        or not s.active
                        or s.aborted
                        or s.rec is not r
                    ):
                        return
                    if gated and defer_silence:
                        if st == "active":
                            deferred_silence_state = "active" if flushing_silence else ""
                        else:
                            deferred_silence_state = st
                        return
                    seq_cb = s.daemon_seq_id
                invoke_silence_alert_callback(self._silence_alert_cb, seq_cb, st)

            return _cb

        def _flush_deferred_silence() -> None:
            nonlocal defer_silence, flushing_silence, deferred_silence_state
            while True:
                with self._rec_cond:
                    if (
                        self._closed
                        or self._rec_gen != start_gen
                        or not session.active
                        or session.aborted
                    ):
                        deferred_silence_state = ""
                        defer_silence = False
                        flushing_silence = False
                        return
                    pending_st = deferred_silence_state
                    deferred_silence_state = ""
                    if not pending_st:
                        defer_silence = False
                        flushing_silence = False
                        return
                    flushing_silence = True
                    seq_cb = session.daemon_seq_id
                invoke_silence_alert_callback(self._silence_alert_cb, seq_cb, pending_st)

        # Race 3 guard: dynamically target current session.rec on cancel instead of stale rec_1.
        def _abort_on_cancel(s: _MacRecSession = session) -> None:
            with self._rec_cond:
                cur_r = s.rec
                s.active = False
                s.aborted = True
                if self._cur_session is s:
                    self._cur_session = None
                self._rec_cond.notify_all()
            if cur_r is not None:
                try:
                    self._abort_recorder(cur_r)
                except Exception:
                    pass

        # Spawn and verify FFmpeg completely outside _rec_cond and _audio_cache_lock.
        startup_timeout = 15.0 if initial_mic_auth == "not_determined" else MACOS_FFMPEG_STARTUP_TIMEOUT_SEC
        overall_deadline = time.monotonic() + startup_timeout
        start_exc: BaseException | None = None
        cancel_ctx = (
            cancel_token.on_cancel(_abort_on_cancel)
            if cancel_token is not None
            else contextlib.nullcontext()
        )
        try:
            with cancel_ctx:
                if cancel_token is not None:
                    cancel_token.checkpoint()
                start_kw: dict[str, Any] = {
                    "verify_startup": True,
                    "startup_timeout_sec": startup_timeout,
                    "stall_timeout_sec": 1.2,
                    "has_known_input": has_known_input,
                    "on_unexpected_exit": lambda s=session, r=rec_obj: self._on_ffmpeg_unexpected_exit(s, r),
                    "on_level": self._on_recorder_level,
                }
                if isinstance(rec_obj, FfmpegWavRecorder) and not is_loopback:
                    start_kw["on_silence_state"] = _make_silence_cb(rec_obj, gated=True)
                    start_kw["silence_floor_dbfs"] = float(self.cfg.audio.floor_dbfs)
                    start_kw["startup_nonzero_timeout_sec"] = MACOS_STARTUP_NONZERO_TIMEOUT_SEC
                    start_kw["trim_leading_zeros"] = True
                rec_obj.start(
                    "avfoundation",
                    f":{self.audio_dev}",
                    runtime_dir,
                    self.env,
                    **start_kw,
                )

                # Single-shot soft reopen when Attempt 0 degrades on an active all-zero AVFoundation stream.
                # Non-default devices must resolve uniquely to a CoreAudio UID via uid_names so disconnect
                # gating can prevent silent mic switching (numeric indices / duplicate names skip reopen).
                can_eval_reopen = (
                    not is_loopback
                    and isinstance(rec_obj, FfmpegWavRecorder)
                    and (is_default_dev or bool(locked_uid))
                    and initial_mic_auth != "not_determined"
                    and init_is_remote_session is not True
                    and init_has_graphic_session is not False
                    and MACOS_STARTUP_REOPEN_MAX > 0
                    and self._should_consider_startup_reopen(rec_obj)
                    and (overall_deadline - time.monotonic()) >= MACOS_STARTUP_REOPEN_MIN_REMAIN_SEC
                )
                if can_eval_reopen:
                    now_eval = time.monotonic()
                    grace_deadline = min(
                        now_eval + MACOS_STARTUP_REOPEN_GRACE_SEC,
                        overall_deadline - MACOS_STARTUP_REOPEN_MIN_REMAIN_SEC,
                    )
                    new_locked_uid = ""
                    new_locked_name = ""
                    new_locked_name_unique = False
                    new_had_locked_uid_in_alive = False
                    keep_existing = False

                    if cancel_token is not None:
                        cancel_token.checkpoint()
                    with self._rec_cond:
                        keep_existing = (
                            (cancel_token is not None and cancel_token.is_cancelled())
                            or self._closed
                            or self._rec_gen != start_gen
                            or self._pending_stop_gen == start_gen
                            or session.aborted
                            or session.rec is not rec_obj
                        )
                    if cancel_token is not None:
                        cancel_token.checkpoint()
                    re_live_st: dict[str, Any] | None = None
                    if not keep_existing:
                        rpc_budget = min(
                            MACOS_STARTUP_REOPEN_AUDIO_QUERY_TIMEOUT_SEC,
                            max(0.05, overall_deadline - time.monotonic() - MACOS_STARTUP_REOPEN_MIN_REMAIN_SEC),
                        )
                        re_live_st = (
                            self._query_live_audio_status(timeout_sec=rpc_budget, cancel_token=cancel_token)
                            if (not self._shim_disabled and not self._closed)
                            else None
                        )
                        if cancel_token is not None:
                            cancel_token.checkpoint()
                        with self._rec_cond:
                            keep_existing = (
                                self._closed
                                or self._rec_gen != start_gen
                                or self._pending_stop_gen == start_gen
                                or session.aborted
                                or session.rec is not rec_obj
                            )
                    if not keep_existing:
                        re_known, re_eff_st, re_def_uid, re_def_name, re_def_uniq, re_alive = (
                            self._snapshot_audio_gate_from_live(
                                re_live_st,
                                allow_untrusted_hal_no_mic=False,
                            )
                        )
                        re_mic_auth = str(re_eff_st.get("mic_auth") or "").strip().lower()
                        if re_known and re_eff_st.get("hal_ok") is not False:
                            has_known_input = True
                        if re_mic_auth == "not_determined":
                            session.initial_mic_auth = "not_determined"
                        if (
                            (re_known and re_eff_st.get("hal_ok") is False)
                            or re_mic_auth == "not_determined"
                            or re_eff_st.get("is_remote_session") is True
                            or re_eff_st.get("has_graphic_session") is False
                        ):
                            keep_existing = True
                        else:
                            if is_default_dev:
                                if re_known and re_def_uid and re_def_uid != locked_uid:
                                    new_locked_uid = re_def_uid
                                    new_locked_name = re_def_name
                                    new_locked_name_unique = re_def_uniq
                                    new_had_locked_uid_in_alive = bool(re_def_uid in re_alive)
                                else:
                                    c_uid, c_name, c_uniq, c_in_alive = (
                                        self._read_trusted_default_input_cache()
                                    )
                                    if c_uid and c_uid != locked_uid:
                                        new_locked_uid = c_uid
                                        new_locked_name = c_name
                                        new_locked_name_unique = c_uniq
                                        new_had_locked_uid_in_alive = c_in_alive
                            if not new_locked_uid:
                                disc_re, has_in_re, _ = self._check_selected_input_disconnected(
                                    locked_uid=locked_uid,
                                    had_locked_uid_in_alive=had_locked_uid_in_alive,
                                    has_known_input=has_known_input,
                                )
                                if disc_re:
                                    self.last_audio_error = "coreaudio_device_disconnected"
                                    if not has_in_re:
                                        raise NoMicrophoneError("no microphone input device available on macOS")
                                    raise MicrophoneUnavailableError(
                                        "selected microphone disconnected before capture start",
                                        reason_code="mic_unavailable",
                                        hud_state="mic_unavailable",
                                    )
                                if not is_default_dev and re_known and (
                                    re_eff_st.get("list_complete") is False
                                    or (
                                        isinstance(re_eff_st.get("uid_names"), Mapping)
                                        and not _is_unique_audio_device_name(re_eff_st, locked_uid, locked_name)
                                    )
                                ):
                                    keep_existing = True

                    if not keep_existing:
                        with self._rec_cond:
                            burst_all_zero = deferred_silence_state == "all_zero"
                        if not burst_all_zero:
                            while True:
                                if not self._should_consider_startup_reopen(rec_obj):
                                    keep_existing = True
                                    break
                                rem_grace = grace_deadline - time.monotonic()
                                if rem_grace <= 0.0:
                                    break
                                with self._rec_cond:
                                    if (
                                        (cancel_token is not None and cancel_token.is_cancelled())
                                        or self._closed
                                        or self._rec_gen != start_gen
                                        or self._pending_stop_gen == start_gen
                                        or session.aborted
                                        or session.rec is not rec_obj
                                    ):
                                        keep_existing = True
                                        break
                                    self._rec_cond.wait(timeout=min(0.02, rem_grace))
                            if cancel_token is not None:
                                cancel_token.checkpoint()

                    if not keep_existing:
                        if (
                            not self._should_consider_startup_reopen(rec_obj)
                            or (overall_deadline - time.monotonic()) < MACOS_STARTUP_REOPEN_MIN_REMAIN_SEC
                        ):
                            keep_existing = True

                    rec_2: Any = None
                    if not keep_existing:
                        with self._rec_cond:
                            if (
                                (cancel_token is not None and cancel_token.is_cancelled())
                                or self._closed
                                or self._rec_gen != start_gen
                                or self._pending_stop_gen == start_gen
                                or session.aborted
                                or session.rec is not rec_obj
                            ):
                                keep_existing = True
                            else:
                                rec_2 = self._new_recorder()
                                if rec_2 is rec_obj:
                                    keep_existing = True
                        if cancel_token is not None:
                            cancel_token.checkpoint()

                    if not keep_existing:
                        # Order Y: stop rec_1 cleanly outside _rec_cond (never abort() first so
                        # _stopping=True and callbacks clear before termination), keeping
                        # _spawning_recs[start_gen] registered until single-point arbitration.
                        old_wav = rec_obj.stop(drain_sec=0.0)
                        rec1_stats = self._read_session_startup_stats(session)
                        if is_default_dev:
                            # Refresh latest trusted default-input identity outside _rec_cond so a
                            # default-device switch during grace/stop binds rec_2 to the new device.
                            c_uid, c_name, c_uniq, c_in_alive = (
                                self._read_trusted_default_input_cache()
                            )
                            if c_uid:
                                new_locked_uid = c_uid
                                new_locked_name = c_name
                                new_locked_name_unique = c_uniq
                                new_had_locked_uid_in_alive = c_in_alive
                        reopen_action = "start_rec2"
                        with self._rec_cond:
                            if cancel_token is not None and cancel_token.is_cancelled():
                                reopen_action = "cancelled"
                                session.active = False
                                session.aborted = True
                                deferred_silence_state = ""
                                defer_silence = False
                                self._spawning_recs.pop(start_gen, None)
                                self._rec_cond.notify_all()
                            elif self._closed or self._rec_gen != start_gen or session.aborted:
                                reopen_action = "aborted"
                                session.active = False
                                session.aborted = True
                                deferred_silence_state = ""
                                defer_silence = False
                                self._spawning_recs.pop(start_gen, None)
                                self._rec_cond.notify_all()
                            elif self._pending_stop_gen == start_gen:
                                reopen_action = "pending_stop"
                                if len(old_wav) > 44:
                                    session.pcm.extend(old_wav[44:])
                                session.active = False
                                self._cur_session = session
                                self._last_startup_stats = rec1_stats
                                deferred_silence_state = ""
                                defer_silence = False
                                self._spawning_recs.pop(start_gen, None)
                                self._rec_cond.notify_all()
                            else:
                                rem_after_stop = overall_deadline - time.monotonic()
                                if rem_after_stop < 0.02:
                                    reopen_action = "budget_exhausted"
                                    session.active = False
                                    session.aborted = True
                                    deferred_silence_state = ""
                                    defer_silence = False
                                    self._spawning_recs.pop(start_gen, None)
                                    self._rec_cond.notify_all()
                                else:
                                    session.rec = rec_2
                                    session.initial_rec = rec_2
                                    session.startup_reopen_count = 1
                                    if is_default_dev and new_locked_uid:
                                        locked_uid = new_locked_uid
                                        locked_name = new_locked_name
                                        locked_name_unique = new_locked_name_unique
                                        had_locked_uid_in_alive = new_had_locked_uid_in_alive
                                        session.active_uid = locked_uid
                                        session.active_name = locked_name
                                        session.active_name_unique = locked_name_unique
                                    deferred_silence_state = ""
                                    defer_silence = False
                                    self._spawning_recs[start_gen] = rec_2
                                    self._rec_cond.notify_all()

                        if reopen_action == "cancelled":
                            assert cancel_token is not None
                            cancel_token.checkpoint()
                            raise OperationCancelled("cancelled")  # pragma: no cover - defensive
                        if reopen_action in ("aborted", "pending_stop"):
                            return
                        if reopen_action == "budget_exhausted":
                            self.last_audio_error = "macos_startup_reopen_budget_exhausted"
                            raise MicrophoneUnavailableError(
                                "microphone startup budget exhausted during reopen",
                                reason_code="mic_no_stream",
                                hud_state="mic_no_stream",
                            )

                        if cancel_token is not None:
                            cancel_token.checkpoint()
                        start_kw_2: dict[str, Any] = {
                            "verify_startup": True,
                            "startup_timeout_sec": max(0.02, overall_deadline - time.monotonic()),
                            "stall_timeout_sec": 1.2,
                            "has_known_input": has_known_input,
                            "on_unexpected_exit": lambda s=session, r=rec_2: self._on_ffmpeg_unexpected_exit(s, r),
                            "on_level": self._on_recorder_level,
                        }
                        if isinstance(rec_2, FfmpegWavRecorder) and not is_loopback:
                            start_kw_2["on_silence_state"] = _make_silence_cb(rec_2, gated=False)
                            start_kw_2["silence_floor_dbfs"] = float(self.cfg.audio.floor_dbfs)
                            start_kw_2["startup_nonzero_timeout_sec"] = MACOS_STARTUP_NONZERO_TIMEOUT_SEC
                            start_kw_2["trim_leading_zeros"] = True
                        rec_2.start(
                            "avfoundation",
                            f":{self.audio_dev}",
                            runtime_dir,
                            self.env,
                            **start_kw_2,
                        )
        except BaseException as exc:
            start_exc = exc

        if start_exc is not None:
            is_token_cancel = (
                isinstance(start_exc, OperationCancelled)
                or (cancel_token is not None and cancel_token.is_cancelled())
            )
            with self._rec_cond:
                session.active = False
                session.aborted = True
                deferred_silence_state = ""
                defer_silence = False
                if self._cur_session is session:
                    self._cur_session = None
                aborted_or_closed = self._closed or self._rec_gen != start_gen
            # Always stop any live recorder outside _rec_cond BEFORE clearing _spawning_recs
            # (covers live rec_1 when CoreAudio/permission recheck fails after Attempt 0 returned).
            try:
                session.rec.stop(drain_sec=0.0)
            finally:
                with self._rec_cond:
                    self._spawning_recs.pop(start_gen, None)
                    self._rec_cond.notify_all()
            if is_token_cancel or aborted_or_closed:
                if is_token_cancel:
                    if isinstance(start_exc, OperationCancelled):
                        raise start_exc
                    assert cancel_token is not None
                    cancel_token.checkpoint()
                    raise OperationCancelled("cancelled")  # pragma: no cover - defensive
                return
            exc_to_raise: BaseException = start_exc
            if session.initial_mic_auth == "not_determined":
                post_st = self._query_live_audio_status(timeout_sec=0.6, cancel_token=cancel_token)
                if cancel_token is not None:
                    cancel_token.checkpoint()
                if (perm_err := classify_macos_mic_permission(post_st, self.env)) is not None:
                    self.last_audio_error = "macos_mic_permission"
                    exc_to_raise = perm_err
            if exc_to_raise is start_exc and not self.last_audio_error:
                self.last_audio_error = session.rec.diagnostic_summary()
            if session.startup_reopen_count > 0 and isinstance(exc_to_raise, Exception):
                setattr(exc_to_raise, "startup_reopen_count", session.startup_reopen_count)
            if exc_to_raise is not start_exc:
                raise exc_to_raise from None
            raise start_exc

        # Phase 2: re-check audio cache outside _rec_cond, then atomically commit or abort under _rec_cond.
        # If an audio_devices_changed event advanced _rec_audio_event_ver after our cache snapshot, re-read cache
        # outside _rec_cond before committing so _rec_cond and _audio_cache_lock are never nested.
        committed = False
        pending_stop = False
        stale_or_closed = False
        cancelled_post = False
        disc_post = False
        has_in_post = True
        init_startup_stats = self._read_session_startup_stats(session)
        while True:
            disc_post, has_in_post, ver_post = self._check_selected_input_disconnected(
                locked_uid=locked_uid,
                had_locked_uid_in_alive=had_locked_uid_in_alive,
                has_known_input=has_known_input,
            )
            with self._rec_cond:
                cancelled_post = cancel_token is not None and cancel_token.is_cancelled()
                stale_or_closed = self._closed or self._rec_gen != start_gen
                if cancelled_post or stale_or_closed or disc_post:
                    session.active = False
                    session.aborted = True
                    deferred_silence_state = ""
                    defer_silence = False
                    break
                if self._rec_audio_event_ver > ver_post:
                    continue
                self._cur_session = session
                self._last_startup_stats = init_startup_stats
                committed = True
                self._spawning_recs.pop(start_gen, None)
                pending_stop = self._pending_stop_gen == start_gen
                if pending_stop:
                    deferred_silence_state = ""
                    defer_silence = False
                self._rec_cond.notify_all()
                break

        if not committed:
            # Destroy the newly spawned FFmpeg outside _rec_cond BEFORE clearing _spawning_recs so
            # close() waiting on _spawning_recs never returns with a live orphan FFmpeg.
            try:
                session.rec.stop(drain_sec=0.0)
            finally:
                with self._rec_cond:
                    self._spawning_recs.pop(start_gen, None)
                    self._rec_cond.notify_all()
            if cancelled_post and cancel_token is not None:
                cancel_token.checkpoint()
            if disc_post and not stale_or_closed:
                self.last_audio_error = "coreaudio_device_disconnected"
                if not has_in_post:
                    err_disc: Exception = NoMicrophoneError("no microphone input device available on macOS")
                else:
                    err_disc = MicrophoneUnavailableError(
                        "selected microphone disconnected before capture start",
                        reason_code="mic_unavailable",
                        hud_state="mic_unavailable",
                    )
                if session.startup_reopen_count > 0:
                    setattr(err_disc, "startup_reopen_count", session.startup_reopen_count)
                raise err_disc
            return

        if not pending_stop:
            _flush_deferred_silence()
            self._start_level_streamer(lambda s=session: s.rec.current_level)
            with self._rec_cond:
                still_active = (
                    not self._closed
                    and self._cur_session is session
                    and session.active
                    and not session.aborted
                )
            if not still_active:
                self._stop_level_streamer()

    def _on_ffmpeg_unexpected_exit(
        self,
        session: _MacRecSession,
        expected_rec: Any = None,
    ) -> None:
        owns_busy = False
        with self._rec_cond:
            if expected_rec is not None and session.rec is not expected_rec:
                return
            if session.busy:
                if not session.aborted and session.active:
                    session.pending_exit = True
                    self._rec_cond.notify_all()
                return
            while (
                session.gen in self._spawning_recs
                and not session.aborted
                and not self._closed
                and (expected_rec is None or session.rec is expected_rec)
            ):
                self._rec_cond.wait(timeout=0.05)
            if (
                self._closed
                or session.aborted
                or not session.active
                or self._cur_session is not session
                or (expected_rec is not None and session.rec is not expected_rec)
            ):
                return
            session.pending_exit = False
            session.busy = True
            owns_busy = True
            exit_stop_tok = self._register_stopping_locked(session.rec)

        recovered_gap_ms: int | None = None
        should_notify_lost = False
        diag = "ffmpeg_unexpected_exit"
        try:
            last_audio_ts = session.rec.last_chunk_ts or session.start_ts or time.monotonic()
            self._stop_level_streamer()
            try:
                seg_wav = session.rec.stop(drain_sec=0.0)
            finally:
                self._finish_stopping(exit_stop_tok)
            diag = session.rec.diagnostic_summary() or "ffmpeg_unexpected_exit"
            with self._rec_cond:
                if not session.aborted and len(seg_wav) > 44:
                    session.pcm.extend(seg_wav[44:])
                has_captured_pcm = not session.aborted and len(session.pcm) >= 2
                still_active = session.active and not session.aborted
                forced_reason = session.force_lost_reason

            if not still_active:
                return
            if forced_reason:
                diag = forced_reason
            else:
                can_respawn = False
                if (
                    not session.respawn_used
                    and session.active_uid
                    and session.active_name
                    and session.active_name_unique
                    and has_captured_pcm
                ):
                    live_st = self._query_live_audio_status(timeout_sec=0.5)
                    if live_st is not None:
                        raw_alive = live_st.get("alive_uids") or []
                        alive_set = {str(u).strip() for u in raw_alive if str(u).strip()}
                        cur_def_uid = str(live_st.get("default_uid") or "").strip()
                        if (
                            classify_macos_mic_permission(live_st, self.env) is None
                            and bool(live_st.get("has_input", bool(alive_set)))
                            and session.active_uid in alive_set
                            and cur_def_uid == session.active_uid
                            and _is_unique_audio_device_name(live_st, session.active_uid, session.active_name)
                        ):
                            can_respawn = True

                if can_respawn:
                    respawn_rec: Any = None
                    with self._rec_cond:
                        if self._closed or not session.active or session.aborted or session.force_lost_reason:
                            can_respawn = False
                            if session.force_lost_reason:
                                diag = session.force_lost_reason
                        else:
                            session.respawn_used = True
                            session.pending_exit = False
                            respawn_rec = self._new_recorder()
                            self._spawning_recs[session.gen] = respawn_rec
                    if can_respawn and respawn_rec is not None:
                        try:
                            try:
                                respawn_rec.start(
                                    "avfoundation",
                                    f":{session.active_name}",
                                    session.runtime_dir,
                                    self.env,
                                    verify_startup=True,
                                    startup_timeout_sec=MACOS_FFMPEG_STARTUP_TIMEOUT_SEC,
                                    stall_timeout_sec=1.2,
                                    has_known_input=True,
                                    on_unexpected_exit=lambda s=session: self._on_ffmpeg_unexpected_exit(s),
                                    on_level=self._on_recorder_level,
                                )
                            except Exception:
                                diag = respawn_rec.diagnostic_summary() or diag
                            else:
                                with self._rec_cond:
                                    respawn_hard_aborted = (
                                        self._closed
                                        or session.aborted
                                        or bool(session.force_lost_reason)
                                    )
                                    if session.force_lost_reason:
                                        diag = session.force_lost_reason
                                    elif not respawn_hard_aborted:
                                        session.rec = respawn_rec
                                if respawn_hard_aborted:
                                    respawn_rec.stop(drain_sec=0.0)
                                    if self._closed or session.aborted:
                                        return
                                else:
                                    with self._rec_cond:
                                        self._rec_cond.wait_for(
                                            lambda: (
                                                self._closed
                                                or not session.active
                                                or session.aborted
                                                or session.pending_exit
                                                or bool(session.force_lost_reason)
                                            ),
                                            timeout=0.08,
                                        )
                                    post_st = self._query_live_audio_status(timeout_sec=0.5)
                                    post_alive = (
                                        {str(u).strip() for u in (post_st.get("alive_uids") or []) if str(u).strip()}
                                        if isinstance(post_st, dict)
                                        else set()
                                    )
                                    drifted = not (
                                        isinstance(post_st, dict)
                                        and bool(post_st.get("has_input", bool(post_alive)))
                                        and session.active_uid in post_alive
                                        and str(post_st.get("default_uid") or "").strip() == session.active_uid
                                        and _is_unique_audio_device_name(post_st, session.active_uid, session.active_name)
                                    )
                                    child_dead = not respawn_rec.is_running
                                    resume_ts = respawn_rec.first_chunk_ts or respawn_rec.last_chunk_ts or time.monotonic()
                                    raw_gap_ms = max(0, int(round((resume_ts - last_audio_ts) * 1000.0)))
                                    pad_bytes = (min(30000, raw_gap_ms) * 32) & ~1

                                    aborted_mid = False
                                    forced_after = ""
                                    with self._rec_cond:
                                        aborted_mid = self._closed or not session.active or session.aborted
                                        forced_after = session.force_lost_reason
                                        immediate_eof = session.pending_exit or child_dead
                                        if not aborted_mid and not forced_after and not immediate_eof and not drifted:
                                            if pad_bytes > 0:
                                                session.pcm.extend(b"\x00" * pad_bytes)
                                            recovered_gap_ms = raw_gap_ms
                                            self._spawning_recs.pop(session.gen, None)
                                            session.busy = False
                                            owns_busy = False
                                            self._rec_cond.notify_all()

                                    if recovered_gap_ms is None:
                                        seg_extra = respawn_rec.stop(drain_sec=0.0)
                                        if not self._closed and not session.aborted and not drifted and len(seg_extra) > 44:
                                            with self._rec_cond:
                                                if not self._closed and not session.aborted:
                                                    if pad_bytes > 0:
                                                        session.pcm.extend(b"\x00" * pad_bytes)
                                                    session.pcm.extend(seg_extra[44:])
                                        if aborted_mid:
                                            return
                                        if forced_after:
                                            diag = forced_after
                                        elif drifted:
                                            diag = "coreaudio_default_input_switched"
                                        else:
                                            diag = respawn_rec.diagnostic_summary() or diag
                        finally:
                            with self._rec_cond:
                                if self._spawning_recs.get(session.gen) is respawn_rec:
                                    self._spawning_recs.pop(session.gen, None)
                                    self._rec_cond.notify_all()

            if recovered_gap_ms is None:
                with self._rec_cond:
                    if not session.force_lost_reason:
                        session.force_lost_reason = diag
                    if session.active and not session.aborted:
                        session.active = False
                        should_notify_lost = True
                    session.pending_exit = False
                    session.busy = False
                    owns_busy = False
                    self._rec_cond.notify_all()
        finally:
            if owns_busy:
                with self._rec_cond:
                    session.pending_exit = False
                    session.busy = False
                    owns_busy = False
                    self._rec_cond.notify_all()

        if recovered_gap_ms is not None:
            with self._rec_cond:
                still_cur = session.active and not session.aborted and self._cur_session is session
            if not still_cur:
                return
            self._start_level_streamer(lambda s=session: s.rec.current_level)
            if (rec_cb := self._recorder_recovered_cb) is not None:
                try:
                    invoke_recorder_recovered_callback(rec_cb, recovered_gap_ms, session.daemon_seq_id)
                except Exception:
                    pass
            return

        if should_notify_lost:
            with self._rec_cond:
                still_cur_lost = not session.aborted and self._cur_session is session
            if not still_cur_lost:
                return
            self.last_audio_error = diag
            if (lost_cb := self._recorder_lost_cb) is not None:
                invoke_recorder_lost_callback(lost_cb, session.daemon_seq_id)

    def stop_recording(self, *, drain: bool = True) -> tuple[bytes, str]:
        self._stop_level_streamer()
        self._last_stop_recorder_lost = False
        timed_out_spawn_rec: Any = None
        stop_tok = 0
        preempted = False
        closed_at_stop = False
        with self._rec_cond:
            session = self._cur_session
            if (
                session is None
                and not self._closed
                and self._rec_gen > 0
                and self._rec_gen in self._spawning_recs
            ):
                target_gen = self._rec_gen
                self._pending_stop_gen = target_gen
                self._rec_cond.notify_all()
                wait_deadline = time.monotonic() + self._busy_wait_timeout_sec
                while (
                    not self._closed
                    and self._cur_session is None
                    and self._rec_gen == target_gen
                    and target_gen in self._spawning_recs
                ):
                    rem = wait_deadline - time.monotonic()
                    if rem <= 0.0:
                        break
                    self._rec_cond.wait(timeout=min(0.05, rem))
                if self._pending_stop_gen == target_gen:
                    self._pending_stop_gen = 0
                if self._closed or self._rec_gen != target_gen:
                    preempted = True
                else:
                    session = self._cur_session
                    if session is None and target_gen in self._spawning_recs:
                        timed_out_spawn_rec = self._spawning_recs.get(target_gen)
            if not preempted:
                self._rec_gen += 1
                stop_gen = self._rec_gen
                was_rec = session is not None and session.active and not session.aborted
                self._cur_session = None
                idle = True
                if session is not None:
                    session.active = False
                    self._rec_cond.notify_all()
                    idle = self._wait_session_idle_locked(session, self._busy_wait_timeout_sec)
                    if not idle:
                        session.aborted = True
                        self._rec_cond.notify_all()
                    else:
                        closed_at_stop = self._closed
                        stop_tok = self._register_stopping_locked(session.rec)
                lost_reason = (session.force_lost_reason if session is not None else "")

        if preempted:
            return b"", "avfoundation"

        if timed_out_spawn_rec is not None:
            try:
                self._abort_recorder(timed_out_spawn_rec)
            except Exception:
                pass
            if not self.last_audio_error:
                self.last_audio_error = "recorder_busy_timeout"
            return b"", "avfoundation"

        if session is None:
            wav = self._ff_rec.stop(drain_sec=0.0)
            if not self.last_audio_error:
                self.last_audio_error = "" if wav else self._ff_rec.diagnostic_summary()
            return wav, "avfoundation"

        if lost_reason:
            self.last_audio_error = lost_reason
            self._last_stop_recorder_lost = True

        if not idle:
            if not self.last_audio_error:
                self.last_audio_error = "recorder_busy_timeout"
            return b"", "avfoundation"

        drain_sec = (
            self.cfg.audio.effective_tail_drain_sec(macos=True)
            if (drain and was_rec and not closed_at_stop)
            else 0.0
        )
        try:
            if closed_at_stop:
                self._abort_recorder(session.rec)
            seg_wav = session.rec.stop(drain_sec=drain_sec)
        finally:
            self._finish_stopping(stop_tok)
        final_stats = self._read_session_startup_stats(session)
        if final_stats:
            with self._rec_cond:
                if self._rec_gen == stop_gen:
                    self._last_startup_stats = final_stats
        if session.pcm:
            pcm = bytearray(session.pcm)
            session.pcm.clear()
            if len(seg_wav) > 44:
                pcm.extend(seg_wav[44:])
            wav = pack_pcm16_mono_wav(bytes(pcm)) if pcm else b""
        else:
            wav = seg_wav
        if (
            session.initial_mic_auth == "not_determined"
            and self.last_audio_error != "coreaudio_device_disconnected"
        ):
            post_st = self._query_live_audio_status(timeout_sec=0.6)
            hw_gone = (
                isinstance(post_st, Mapping)
                and bool(post_st.get("hal_ok", True))
                and bool(post_st.get("list_complete", True))
                and not bool(post_st.get("has_input", True))
            )
            if not hw_gone and (perm_err := classify_macos_mic_permission(post_st, self.env)) is not None:
                self.last_audio_error = "macos_mic_permission"
                perm_err._raw_wav = wav  # type: ignore[attr-defined]
                perm_err._audio_source = "avfoundation"  # type: ignore[attr-defined]
                raise perm_err
        if not self.last_audio_error:
            self.last_audio_error = "" if wav else session.rec.diagnostic_summary()
        return wav, "avfoundation"

    def cancel_recording(self, *, deadline: float | None = None) -> None:
        self._stop_level_streamer()
        stop_tok = 0
        with self._rec_cond:
            self._rec_gen += 1
            session = self._cur_session
            self._cur_session = None
            spawning = list(self._spawning_recs.values())
            stopping = list(self._stopping_recs.values()) if self._closed else []
            idle = True
            if session is not None:
                session.active = False
                session.aborted = True
                self._rec_cond.notify_all()
                idle_wait = (
                    (step_timeout(1.5, deadline, min_sec=0.05) or 0.05)
                    if deadline is not None
                    else 1.5
                )
                idle = self._wait_session_idle_locked(session, idle_wait)
                if idle:
                    stop_tok = self._register_stopping_locked(session.rec)
            else:
                self._rec_cond.notify_all()
        aborted_ids: set[int] = set()
        for rec in (*spawning, *stopping):
            if id(rec) not in aborted_ids:
                aborted_ids.add(id(rec))
                try:
                    self._abort_recorder(rec)
                except Exception:
                    pass
        try:
            if session is None:
                if id(self._ff_rec) not in aborted_ids:
                    self._ff_rec.stop(drain_sec=0.0)
            elif idle:
                session.rec.stop(drain_sec=0.0)
                session.pcm.clear()
        finally:
            self._finish_stopping(stop_tok)

    def _cancel_recording_for_close(self, deadline: float | None) -> None:
        self.cancel_recording(deadline=deadline)

    def begin_shutdown(self) -> None:
        # Cancels only in-flight read-only osascript probes; side-effecting deliveries and
        # _allow_committed_shutdown_probe() fallback rechecks remain protected.
        self._shutdown_cancel_token.cancel("shutdown")
        super().begin_shutdown()

    def close(self, *, deadline: float | None = None) -> None:
        self._shutdown_cancel_token.cancel("shutdown")
        eff_deadline = deadline if deadline is not None else deadline_after(5.0)
        super().close(deadline=eff_deadline)
        aborted_ids: set[int] = set()
        while True:
            with self._rec_cond:
                self._rec_gen += 1
                in_flight = list(self._spawning_recs.values()) + list(self._stopping_recs.values())
                self._rec_cond.notify_all()
                if not in_flight:
                    break
            for rec in in_flight:
                if id(rec) not in aborted_ids:
                    aborted_ids.add(id(rec))
                    try:
                        self._abort_recorder(rec)
                    except Exception:
                        pass
            rem = eff_deadline - time.monotonic()
            if rem <= 0.0:
                break
            with self._rec_cond:
                if self._spawning_recs or self._stopping_recs:
                    self._rec_cond.wait(timeout=min(0.05, rem))

    def switch_to_fallback_audio(self) -> bool:
        return False

    def _copy_to_clipboard(self, text: str, *, deadline: float | None = None) -> bool:
        pb_bin = self._which("pbcopy")
        if not pb_bin:
            return False
        pb_timeout = 2.0
        if deadline is not None:
            rem = float(deadline) - time.monotonic()
            if rem <= 0.02:
                return False
            pb_timeout = min(2.0, rem)
        exe = pb_bin if os.path.sep in pb_bin and Path(pb_bin).name == "pbcopy" else "pbcopy"
        try:
            p = subprocess.run(
                [exe], input=text, text=True, encoding="utf-8", errors="replace", env=self.env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=pb_timeout, check=False,
            )
            return p.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def _classify_focus_drift(self, origin: ForegroundWindow | None, current: ForegroundWindow) -> str:
        """Return ``''`` when focus matches, ``'session_conflict'`` on verified same-TTY/pane token conflict, else ``'focus_changed'``."""
        if origin is None:
            return ""
        if origin.origin_drifted:
            return "focus_changed"
        if origin.bundle_id and current.bundle_id:
            if origin.bundle_id.lower() != current.bundle_id.lower():
                return "focus_changed"
        elif origin.process and current.process and origin.process.lower() != current.process.lower():
            return "focus_changed"
        if (origin.process or origin.bundle_id) and not (current.process or current.bundle_id):
            return "focus_changed"
        if origin.hwnd > 0 and current.hwnd > 0 and origin.hwnd != current.hwnd:
            return "focus_changed"
        if origin.surface_id and current.surface_id and origin.surface_id != current.surface_id:
            return "focus_changed"
        if origin.surface_id and current.ghostty_window_fallback:
            return "focus_changed"
        if origin.ghostty_window_fallback:
            if current.hwnd <= 0 or current.surface_id:
                return "focus_changed"
            if origin.pid > 1 and current.pid > 1 and origin.pid != current.pid:
                return "focus_changed"
            if current.ghostty_window_fallback:
                orig_tty_fb = normalize_tty_path(origin.tty)
                cur_tty_fb = normalize_tty_path(current.tty)
                if orig_tty_fb and cur_tty_fb and orig_tty_fb != cur_tty_fb:
                    return "focus_changed"
                o_hint_fb = _extract_session_hint(origin.title)
                c_hint_fb = _extract_session_hint(current.title)
                if is_terminal_title_drifted(
                    origin.title,
                    current.title,
                    origin_token=o_hint_fb.session_token if o_hint_fb is not None else "",
                    current_token=c_hint_fb.session_token if c_hint_fb is not None else "",
                ):
                    return "focus_changed"
                return ""
        if (not origin.surface_id and not current.surface_id
                and (_is_multi_instance_terminal_without_surface(origin)
                     or _is_multi_instance_terminal_without_surface(current))):
            if (origin.hwnd <= 0 or current.hwnd <= 0 or origin.hwnd != current.hwnd
                    or origin.pid <= 1 or current.pid <= 1 or origin.pid != current.pid):
                return "focus_changed"
        if (
            not self.is_allowed_terminal(origin)
            and not is_dedicated_ssh_client_window(origin, is_macos=True)
            and (origin.process or origin.bundle_id)
            and origin.hwnd > 0
            and current.hwnd > 0
        ):
            if (
                is_claude_desktop_window(origin)
                and _is_claude_desktop_page_url_drifted(origin.page_url, current.page_url)
            ):
                return "focus_changed"
            return ""
        if origin.tmux_pane:
            if not current.tmux_pane or origin.tmux_pane != current.tmux_pane:
                return "focus_changed"
            if (
                origin.tmux_socket
                and current.tmux_socket
                and not _same_tmux_server(origin.tmux_socket, current.tmux_socket)
            ):
                return "focus_changed"
        orig_tty = normalize_tty_path(origin.tty)
        cur_tty = normalize_tty_path(current.tty)
        if orig_tty and not cur_tty:
            return "focus_changed"
        if origin.hwnd > 0 and current.hwnd <= 0 and not cur_tty and (not current.title or current.ax_trusted is not None):
            return "focus_changed"
        if (
            self.env.get("TMUX")
            and not origin.tmux_pane
            and (not current.tmux_pane or origin.tty_ambiguous)
        ):
            if _has_conflicting_session_token((origin.raw_ax_title,), (current.raw_ax_title,)):
                if orig_tty and cur_tty and orig_tty == cur_tty and not origin.tty_ambiguous:
                    return "session_conflict"
                return "focus_changed"
        if orig_tty and cur_tty:
            if orig_tty != cur_tty:
                return "focus_changed"
            if _has_conflicting_session_token((origin.title,), (current.title,)):
                return "session_conflict"
            if not origin.tmux_pane and current.tmux_pane and origin.title and current.title:
                if _normalize_tmux_title_for_drift(origin.title) != _normalize_tmux_title_for_drift(current.title):
                    return "focus_changed"
            return ""
        has_term_identity = bool(
            (origin.surface_id and current.surface_id)
            or (origin.tmux_pane and current.tmux_pane)
            or (orig_tty and cur_tty)
        )
        if (
            not has_term_identity
            and (origin.process or origin.bundle_id)
            and (
                origin.ax_trusted is not None
                or not (
                    (origin.title or "").strip(_TITLE_ASCII_WS)
                    and (current.title or "").strip(_TITLE_ASCII_WS)
                )
            )
            and origin.hwnd <= 0
            and current.hwnd > 0
        ):
            return "focus_changed"
        if origin.process or origin.bundle_id:
            o_hint = _extract_session_hint(origin.title)
            c_hint = _extract_session_hint(current.title)
            if is_terminal_title_drifted(
                origin.title,
                current.title,
                origin_token=o_hint.session_token if o_hint is not None else "",
                current_token=c_hint.session_token if c_hint is not None else "",
            ):
                if origin.tmux_pane and current.tmux_pane and o_hint is not None and c_hint is not None:
                    return "session_conflict"
                return "focus_changed"
        return ""

    def _is_focus_drifted(self, origin: ForegroundWindow | None, current: ForegroundWindow) -> bool:
        return bool(self._classify_focus_drift(origin, current))

    def _deliver_via_tmux_buffer(
        self,
        tmux_cmd_prefix: list[str],
        text: str,
        *,
        seq_id: int,
        target_pane: str = "",
        tmux_env: Mapping[str, str],
        deadline: float | None = None,
        pre_paste_check: Callable[[], bool] | None = None,
    ) -> TmuxBufferDeliveryResult:
        return deliver_via_tmux_buffer(
            tmux_cmd_prefix,
            text,
            seq_id=seq_id,
            target_pane=target_pane,
            env=tmux_env,
            deadline=deadline,
            load_timeout_sec=2.0,
            paste_timeout_sec=2.0,
            cleanup_timeout_sec=1.0,
            run_fn=subprocess.run,
            pre_paste_check=pre_paste_check,
        )

    def _build_tmux_delivery_cmd_and_env(
        self, tmux_exe: str, *, socket_path: str = "", strip_tmux_env: bool = True,
    ) -> tuple[list[str], dict[str, str]]:
        cmd_prefix = [tmux_exe, "-S", preferred_tmux_socket_arg(socket_path)] if socket_path else [tmux_exe]
        drop_keys = ("TMUX", "TMUX_PANE") if (strip_tmux_env or socket_path) else ("TMUX_PANE",)
        return cmd_prefix, {k: v for k, v in self.env.items() if k not in drop_keys}

    def _invoke_tmux_buffer_delivery(
        self,
        tmux_cmd_prefix: list[str],
        text: str,
        *,
        seq_id: int,
        target_pane: str = "",
        tmux_env: Mapping[str, str],
        deadline: float | None = None,
        pre_paste_check: Callable[[], bool] | None = None,
    ) -> TmuxBufferDeliveryResult:
        raw: Any = self._deliver_via_tmux_buffer(
            tmux_cmd_prefix,
            text,
            seq_id=seq_id,
            target_pane=target_pane,
            tmux_env=tmux_env,
            deadline=deadline,
            pre_paste_check=pre_paste_check,
        )
        if isinstance(raw, TmuxBufferDeliveryResult):
            return raw
        return TmuxBufferDeliveryResult("ok" if bool(raw) else "paste_failed")

    def _probe_tmux_for_paste(self, *, deadline: float | None = None) -> TmuxServerSnapshot:
        total_to = _remaining_fg_timeout(TMUX_PROBE_TOTAL_TIMEOUT_SEC, deadline)
        if total_to is None:
            return TmuxServerSnapshot()
        if self._tmux_probe_fn is not None:
            try:
                return self._tmux_probe_fn()
            except Exception:
                return TmuxServerSnapshot()
        try:
            rt_dir = get_runtime_dir(self.env, create=False)
            extra_socks = _collect_registry_tmux_sockets([rt_dir])
        except Exception:
            extra_socks = []
        if (
            self._cache_dir is not None
            and not extra_socks
            and not any(self.env.get(k) for k in ("TMUX", "AGENT_VOICE_INPUT_TMUX_HINT", "TMUX_TMPDIR"))
        ):
            return TmuxServerSnapshot()
        probe_env = (
            {**self.env, "TMUX_TMPDIR": str(self._cache_dir)}
            if (self._cache_dir is not None and "TMUX_TMPDIR" not in self.env)
            else self.env
        )
        return probe_tmux_snapshot(
            env=probe_env,
            extra_sockets=extra_socks,
            timeout_sec=min(TMUX_PROBE_SOCKET_TIMEOUT_SEC, total_to),
            total_timeout_sec=total_to,
        )

    def _resolve_window_tmux_target(
        self,
        win: ForegroundWindow,
        *,
        allow_pid_single_tty: bool = True,
        strict_tty: bool = False,
        deadline: float | None = None,
        ambiguous_out: list[bool] | None = None,
        pane_title_out: list[str] | None = None,
    ) -> tuple[str, str]:
        if _is_ghostty_window_fallback(win) or _is_multi_instance_terminal_without_surface(win):
            return "", ""
        target_tty = normalize_tty_path(win.tty)
        if (win.tty_ambiguous or win.app_instances >= 2) and not target_tty:
            return "", ""
        if (win.process or win.bundle_id) and not is_macos_terminal_window(win.process, win.bundle_id):
            return "", ""
        if self._tmux_probe_fn is None and not self._resolve_tmux_exe():
            return "", ""
        snap = self._probe_tmux_for_paste(deadline=deadline)
        if not snap.clients or not snap.panes:
            return "", ""
        if not target_tty and allow_pid_single_tty and win.pid > 1:
            ps_to = _remaining_fg_timeout(1.5, deadline)
            if ps_to is not None:
                try:
                    rows = SessionTracker(env=self.env)._list_darwin_user_ps_rows(timeout_sec=ps_to)
                except Exception:
                    rows = None
            else:
                rows = None
            if rows:
                tab_ttys, desc_pids = collect_darwin_window_pty_tree(rows, win.pid)
                if len(tab_ttys) > 1:
                    if ambiguous_out is not None:
                        ambiguous_out.append(True)
                    return "", ""
                if len(tab_ttys) == 1:
                    target_tty = next(iter(tab_ttys))
                elif not tab_ttys and desc_pids:
                    desc_clients = [
                        c for c in snap.clients if c.client_pid > 1 and c.client_pid in desc_pids and c.client_tty
                    ]
                    if len(desc_clients) > 1:
                        if ambiguous_out is not None:
                            ambiguous_out.append(True)
                        return "", ""
                    if len(desc_clients) == 1:
                        target_tty = normalize_tty_path(desc_clients[0].client_tty)
        if target_tty:
            selected = SessionTracker._select_active_tmux_target(
                snap,
                win.title,
                window_tty=target_tty,
                window_pid=win.pid,
                allowed_client_ttys=(target_tty,),
            )
            if selected is not None:
                client, pane = selected
                if _tty_matches(client.client_tty, target_tty) and pane.pane_id:
                    if pane_title_out is not None:
                        pane_title_out.append(pane.pane_title or "")
                    return (pane.socket_path or client.socket_path), pane.pane_id
            return "", ""
        if (
            not strict_tty
            and _allow_unscoped_env_tmux_fallback(
                tty=target_tty,
                app_instances=win.app_instances,
                tty_ambiguous=win.tty_ambiguous,
                ghostty_window_fallback=_is_ghostty_window_fallback(win),
                surface_id=win.surface_id,
            )
            and (raw_tmux := (self.env.get("TMUX") or "").strip())
        ):
            env_sock = parse_tmux_socket_from_env(raw_tmux)
            scoped_snap = snap
            if env_sock:
                c_filt = tuple(
                    c for c in snap.clients if not c.socket_path or _same_tmux_server(c.socket_path, env_sock)
                )
                p_filt = tuple(
                    p for p in snap.panes if not p.socket_path or _same_tmux_server(p.socket_path, env_sock)
                )
                scoped_snap = TmuxServerSnapshot(clients=c_filt, panes=p_filt)
            selected = SessionTracker._select_active_tmux_target(
                scoped_snap,
                win.title,
                window_tty=target_tty,
                window_pid=win.pid,
            )
            if selected is not None:
                client, pane = selected
                if pane.pane_id:
                    if pane_title_out is not None:
                        pane_title_out.append(pane.pane_title or "")
                    return (pane.socket_path or client.socket_path or env_sock), pane.pane_id
        return "", ""

    def _enrich_window_tmux_target(
        self,
        win: ForegroundWindow,
        *,
        deadline: float | None = None,
        first_tmux_token: str = "",
        first_tmux_cli: str | None = None,
    ) -> ForegroundWindow:
        if (
            win.tmux_pane
            or _is_ghostty_window_fallback(win)
            or _is_multi_instance_terminal_without_surface(win)
            or (win.ax_trusted is not None and win.hwnd <= 0 and not win.tty)
        ):
            return win
        ambiguous_out: list[bool] = []
        pane_title_out: list[str] = []
        sock_path, pane_id = self._resolve_window_tmux_target(
            win, deadline=deadline, ambiguous_out=ambiguous_out, pane_title_out=pane_title_out
        )
        if not pane_id:
            return replace(win, tty_ambiguous=True) if ambiguous_out and not win.tty_ambiguous else win
        keep_appended = win.tmux_title_appended
        origin_drifted = win.origin_drifted
        expected_token = first_tmux_token
        if not expected_token and keep_appended:
            appended_hint = _extract_session_hint(win.title)
            expected_token = appended_hint.session_token if appended_hint is not None else ""
        if expected_token and pane_title_out:
            snap_hint = _extract_session_hint(pane_title_out[0])
            if snap_hint is None or not session_tokens_equivalent_for_guard(
                snap_hint.session_token, expected_token
            ):
                keep_appended = False
                origin_drifted = True
            elif is_uuid_v4_short_pair(snap_hint.session_token, expected_token):
                if first_tmux_cli is not None:
                    o_cli = first_tmux_cli.strip().lower()
                else:
                    raw_ax = (win.raw_ax_title or "").strip(_TITLE_ASCII_WS)
                    src_title = (
                        win.title[len(raw_ax):].strip(_TITLE_ASCII_WS)
                        if (keep_appended and raw_ax and win.title.startswith(raw_ax))
                        else win.title
                    )
                    src_hint = _extract_session_hint(src_title)
                    o_cli = (
                        extract_effective_title_cli(src_title)
                        if (src_hint is not None and session_tokens_match(src_hint.session_token, expected_token))
                        else ""
                    )
                c_cli = extract_effective_title_cli(pane_title_out[0])
                if o_cli and c_cli and o_cli != c_cli:
                    keep_appended = False
                    origin_drifted = True
        return replace(
            win,
            tmux_socket=sock_path,
            tmux_pane=pane_id,
            tmux_title_appended=keep_appended,
            origin_drifted=origin_drifted,
        )

    def _try_deliver_attached_tmux(
        self,
        text: str,
        *,
        seq_id: int,
        eff_tty: str,
        fg: ForegroundWindow,
        allow_pid_single_tty: bool = False,
        origin_window: ForegroundWindow | None = None,
        before_commit: Callable[[], bool] | None = None,
        deadline: float | None = None,
    ) -> str:
        orig_pane = (origin_window.tmux_pane or "").strip() if origin_window is not None else ""
        orig_sock = (origin_window.tmux_socket or "").strip() if origin_window is not None else ""
        tmux_bin = self._resolve_tmux_exe()
        if not tmux_bin:
            return "focus_changed" if orig_pane else ""
        probe_win = replace(fg, tty=eff_tty) if eff_tty != fg.tty else fg
        if origin_window is not None and origin_window.tty_ambiguous and not eff_tty and not probe_win.tty_ambiguous:
            probe_win = replace(probe_win, tty_ambiguous=True)
        sock_path, pane_id = self._resolve_window_tmux_target(
            probe_win,
            allow_pid_single_tty=allow_pid_single_tty,
            strict_tty=True,
            deadline=deadline,
        )
        if not pane_id:
            return "focus_changed" if orig_pane else ""
        if orig_pane:
            if pane_id != orig_pane or (
                orig_sock and sock_path and not _same_tmux_server(orig_sock, sock_path)
            ):
                return "focus_changed"
        if before_commit is not None and not before_commit():
            return "cancelled"
        cmd_prefix, tmux_env = self._build_tmux_delivery_cmd_and_env(
            tmux_bin,
            socket_path=sock_path,
            strip_tmux_env=True,
        )
        res = self._invoke_tmux_buffer_delivery(
            cmd_prefix,
            text,
            seq_id=seq_id,
            target_pane=pane_id,
            tmux_env=tmux_env,
            deadline=deadline,
        )
        if res.ok:
            return "tmux"
        if res.outcome_unknown:
            return "tmux_paste_unconfirmed"
        return "tmux_paste_failed" if orig_pane else ""

    _PASTE_KEY_STATE_UNAVAIL_TIMEOUT_SEC: float = PASTE_KEY_STATE_UNAVAIL_TIMEOUT_SEC

    def _idle_paste_hold_timeout_sec(self) -> float:
        return idle_paste_hold_timeout_sec(self.cfg)

    def _effective_paste_hold_timeout_sec(self) -> float:
        return effective_paste_hold_timeout_sec(self.cfg, self._paste_hold_timeout_sec)

    def _query_shim_key_state(
        self,
        *,
        immediate: bool = False,
        timeout_sec: float = 0.8,
        deadline: float | None = None,
    ) -> bool | None:
        if not self._has_managed_shim():
            return None
        req: dict[str, Any] = {"cmd": "key_state"}
        if immediate:
            req["immediate"] = True
        try:
            res = self._shim_rpc(
                req,
                timeout_sec=timeout_sec,
                allow_retry=False,
                deadline=deadline,
            )
        except Exception:
            return None
        if not isinstance(res, dict) or res.get("ok") is not True:
            return None
        return bool(res.get("hotkey_held"))

    def _query_paste_foreground_window(
        self,
        *,
        deadline: float | None = None,
        cancel_token: CancelToken | None = None,
    ) -> ForegroundWindow:
        get_fg = self.get_foreground_window
        if cancel_token is not None and getattr(get_fg, "_accepts_cancel_token", False) is True:
            return get_fg(deadline=deadline, cancel_token=cancel_token)
        return get_fg(deadline=deadline)

    _query_paste_foreground_window._accepts_cancel_token = True  # type: ignore[attr-defined]

    def _query_ghostty_fallback_delivery_window(
        self,
        *,
        deadline: float | None = None,
        cancel_token: CancelToken | None = None,
    ) -> ForegroundWindow:
        """Native-only foreground check for verified secondary Ghostty delivery.

        Reads GUI PID, CGWindowNumber, and native AXTitle directly from the shim so
        delivery never blocks on or fails closed due to an unresponsive background P1.
        """
        probe = self._query_frontmost_probe(
            deadline=deadline,
            shim_only=True,
            cancel_token=cancel_token,
        )
        if not (probe.process or probe.bundle_id):
            return ForegroundWindow(origin_drifted=True)
        if not is_ghostty_app(probe.process, probe.bundle_id):
            return ForegroundWindow(
                hwnd=probe.hwnd,
                process=probe.process,
                title=probe.title,
                bundle_id=probe.bundle_id,
                pid=probe.pid,
                ax_trusted=probe.ax_trusted,
                app_instances=probe.app_instances,
                raw_ax_title=probe.raw_ax_title,
            )
        eff_name = probe.process or "Ghostty"
        eff_bundle = probe.bundle_id or GHOSTTY_BUNDLE_ID
        if not probe.from_shim or probe.hwnd <= 0 or probe.pid <= 0:
            return ForegroundWindow(
                hwnd=probe.hwnd,
                process=eff_name,
                title=probe.title,
                bundle_id=eff_bundle,
                pid=probe.pid,
                ax_trusted=probe.ax_trusted,
                origin_drifted=True,
                app_instances=probe.app_instances,
                raw_ax_title=probe.raw_ax_title,
            )
        return ForegroundWindow(
            hwnd=probe.hwnd,
            process=eff_name,
            title=probe.title,
            bundle_id=eff_bundle,
            surface_id="",
            tty="",
            cwd="",
            pid=probe.pid,
            ax_trusted=probe.ax_trusted,
            app_instances=probe.app_instances,
            ghostty_window_fallback=True,
            raw_ax_title=(probe.raw_ax_title or probe.title).strip(_TITLE_ASCII_WS),
        )

    _query_ghostty_fallback_delivery_window._accepts_cancel_token = True  # type: ignore[attr-defined]

    def _deliver_to_ghostty_surface(
        self,
        text: str,
        surface_id: str,
        *,
        on_direct_success: Callable[[str, str], PasteOutcome],
        on_fallback: Callable[[str, str], PasteOutcome],
        deadline: float | None = None,
        origin_window: ForegroundWindow | None = None,
        is_cancelled: Callable[[], bool] | None = None,
        before_commit: Callable[[], bool] | None = None,
    ) -> PasteOutcome:
        def _query_not_frontmost_process() -> str:
            with self._allow_committed_shutdown_probe():
                return self._query_frontmost_process_and_title(deadline=deadline)[0]

        if is_cancelled is not None and is_cancelled():
            return PasteOutcome(False, False, "cancelled", "Ghostty")
        orig_hint = (
            _extract_session_hint(origin_window.title, origin_window.raw_ax_title)
            if origin_window is not None
            else None
        )
        osa_to = _remaining_fg_timeout(2.5, deadline)
        if osa_to is None:
            return on_fallback("osascript_unavailable", "Ghostty")
        if before_commit is not None and not before_commit():
            return PasteOutcome(False, False, "cancelled", "Ghostty")
        osa_args = ["-e", _GHOSTTY_INPUT_SCRIPT, "--", surface_id]
        if orig_hint is not None:
            osa_args.append(orig_hint.session_token.lower())
        p = self._run_osascript(
            osa_args,
            language="JavaScript",
            input_text=text,
            timeout=osa_to,
        )
        if p is None:
            return on_fallback("osascript_unavailable", "Ghostty")
        if p.returncode != 0:
            err_reason = _summarize_osascript_error(p.stderr or "", kind="ghostty")
            return on_fallback(err_reason, "Ghostty")
        verdict = p.stdout.strip()
        if verdict == "ok":
            return on_direct_success("ok", "Ghostty")
        if verdict == "session_conflict":
            return on_fallback("session_conflict", "Ghostty")
        cur_proc = _query_not_frontmost_process() if verdict == "not_frontmost" else "Ghostty"
        return on_fallback("focus_changed", cur_proc)

    def _shim_supports_paste_clip(self) -> bool:
        return self._has_managed_shim() and ("paste_clip" in self._shim_caps)

    def _shim_supports_key_state_immediate(self) -> bool:
        return self._has_managed_shim() and ("key_state_immediate" in self._shim_caps)

    def _shim_supports_deferred_paste_clip(self) -> bool:
        return self._has_managed_shim() and ("deferred_paste_clip" in self._shim_caps)

    def _populate_paste_expectations(
        self,
        req: dict[str, Any],
        *,
        origin_window: ForegroundWindow | None,
        expected_fg: ForegroundWindow | None,
    ) -> None:
        exp_bundle = (
            (origin_window.bundle_id if origin_window and origin_window.bundle_id else "")
            or (expected_fg.bundle_id if expected_fg and expected_fg.bundle_id else "")
        ).strip()
        exp_proc = (
            (origin_window.process if origin_window and origin_window.process else "")
            or (expected_fg.process if expected_fg and expected_fg.process else "")
        ).strip()
        exp_hwnd = (
            origin_window.hwnd
            if origin_window is not None and origin_window.hwnd > 0
            else (expected_fg.hwnd if expected_fg is not None and expected_fg.hwnd > 0 else 0)
        )
        if exp_bundle:
            req["expect_bundle_id"] = exp_bundle
        if exp_proc:
            req["expect_process"] = exp_proc
        if exp_hwnd > 0:
            req["expect_hwnd"] = exp_hwnd

        target_win = (
            origin_window
            if (origin_window is not None and (origin_window.process or origin_window.bundle_id))
            else expected_fg
        )
        is_ssh_client = target_win is not None and is_dedicated_ssh_client_window(
            target_win, is_macos=True
        )
        if target_win is None or not (self.is_allowed_terminal(target_win) or is_ssh_client):
            return
        has_surface = bool(
            (origin_window is not None and (origin_window.surface_id or "").strip())
            or (expected_fg is not None and (expected_fg.surface_id or "").strip())
        )
        is_ghostty_fb = (
            _is_ghostty_window_fallback(origin_window)
            or _is_ghostty_window_fallback(expected_fg)
        )
        has_tty = (not is_ghostty_fb) and bool(
            (origin_window is not None and normalize_tty_path(origin_window.tty))
            or (expected_fg is not None and normalize_tty_path(expected_fg.tty))
        )
        if has_surface or has_tty:
            return
        raw_ax = (
            (origin_window.raw_ax_title if origin_window is not None else "")
            or (expected_fg.raw_ax_title if expected_fg is not None else "")
        ).strip(_TITLE_ASCII_WS)
        if not raw_ax and is_ssh_client:
            raw_ax = (
                (origin_window.title if origin_window is not None else "")
                or (expected_fg.title if expected_fg is not None else "")
            ).strip(_TITLE_ASCII_WS)
        if not raw_ax:
            return
        ax_hint = parse_window_title_hint(raw_ax)
        if ax_hint is not None and ax_hint.session_token:
            req["expect_session_token"] = ax_hint.session_token.lower()
            return
        norm_ax = normalize_terminal_title_for_drift(raw_ax)
        if norm_ax:
            req["expect_title"] = norm_ax

    def _post_cmd_v(
        self,
        *,
        origin_window: ForegroundWindow | None = None,
        expected_fg: ForegroundWindow | None = None,
    ) -> tuple[bool, str, str]:
        cur_proc = expected_fg.process if expected_fg is not None else ""
        require_window_guard = _requires_window_guard(origin_window, expected_fg)
        if self._has_managed_shim():
            req: dict[str, Any] = {"cmd": "paste_cmd_v", "deadline_ms": 750}
            self._populate_paste_expectations(req, origin_window=origin_window, expected_fg=expected_fg)
            if require_window_guard and int(req.get("expect_hwnd") or 0) <= 0:
                return False, "focus_changed", cur_proc
            try:
                res = self._shim_rpc(req, timeout_sec=1.0, allow_retry=False, raise_not_sent=True)
            except _ShimWriteTimeout as exc:
                if exc.write_status == "not_sent":
                    return False, "paste_not_sent", cur_proc
                return False, "shim_paste_unconfirmed", cur_proc
            except BrokenPipeError:
                return False, "paste_not_sent", cur_proc
            except Exception:
                # Never fall back to osascript after an in-flight RPC error/timeout to prevent double paste.
                return False, "shim_paste_unconfirmed", cur_proc
            # _shim_graceful returns None on timeout/EOF/error; NEVER fall through to osascript!
            if isinstance(res, dict) and res.get("reason") == "key_held" and not res.get("posted"):
                res_proc = str(res.get("fg_process")) if "fg_process" in res else cur_proc
                return False, "key_held", res_proc
            if not isinstance(res, dict) or res.get("ok") is not True:
                return False, "shim_paste_unconfirmed", cur_proc
            if "posted" in res:
                res_proc = str(res.get("fg_process")) if "fg_process" in res else cur_proc
                if res.get("posted") is True:
                    return True, "ok", res_proc
                raw_reason = str(res.get("reason") or "cgevent_failed")
                if raw_reason == "accessibility_denied":
                    return (
                        False,
                        "accessibility_denied (grant Accessibility permission to your terminal app)",
                        res_proc,
                    )
                return False, raw_reason, res_proc
            if require_window_guard:
                return False, "shim_paste_unconfirmed", cur_proc

        if require_window_guard:
            # Verified secondary Ghostty and multi-instance Terminal.app/iTerm2 require native
            # expect_hwnd enforcement; NEVER fall back to unguarded System Events global Cmd+V.
            return False, "shim_unavailable", cur_proc
        p = self._run_osascript(["-e", _CMD_V_SCRIPT], timeout=2.5)
        if p is not None and p.returncode == 0:
            return True, "ok", cur_proc
        reason = (
            "osascript_unavailable"
            if p is None
            else _summarize_osascript_error(p.stderr or "", kind="system_events")
        )
        return False, reason, cur_proc

    @staticmethod
    def _bounded_paste_clip_budget(
        timeout_sec: float, deadline: float | None
    ) -> tuple[float, int] | None:
        if deadline is None:
            eff_timeout = float(timeout_sec)
        else:
            rem_sec = float(deadline) - time.monotonic()
            if rem_sec <= 0.4:
                return None
            eff_timeout = min(float(timeout_sec), rem_sec)
        deadline_ms = max(
            200,
            min(MACOS_PASTE_CLIP_DEADLINE_MS, int((eff_timeout - 0.35) * 1000)),
        )
        return eff_timeout, deadline_ms

    @staticmethod
    def _parse_optional_int(val: Any) -> int | None:
        return parse_optional_int(val)

    def _copy_via_shim_clip(
        self,
        text: str,
        *,
        timeout_sec: float = MACOS_PASTE_CLIP_RPC_TIMEOUT_SEC,
        deadline: float | None = None,
    ) -> tuple[bool, str, int | None, int, int | None, tuple[int, ...]]:
        budget = self._bounded_paste_clip_budget(timeout_sec, deadline)
        if budget is None:
            return False, "paste_not_sent", None, 0, None, ()
        eff_timeout, deadline_ms = budget
        req: dict[str, Any] = {
            "cmd": "paste_cmd_v",
            "text": text,
            "force_clipboard_only": True,
            "deadline_ms": deadline_ms,
        }
        self._rpc_tls.last_sent_shim_id = 0
        try:
            res = self._shim_rpc(
                req,
                timeout_sec=eff_timeout,
                allow_retry=False,
                deadline=deadline,
                raise_not_sent=True,
            )
        except _ShimWriteTimeout as exc:
            if exc.write_status == "not_sent":
                return False, "paste_not_sent", None, 0, None, ()
            return False, "shim_paste_unconfirmed", None, 0, None, ()
        except BrokenPipeError:
            return False, "paste_not_sent", None, 0, None, ()
        except Exception:
            return False, "shim_paste_unconfirmed", None, 0, None, ()
        sent_shim_id = int(getattr(self._rpc_tls, "last_sent_shim_id", 0) or 0)
        if isinstance(res, dict) and res.get("ok") is True and bool(res.get("clipboard")):
            cseq = parse_optional_int(res.get("clipboard_seq"))
            pseq = parse_optional_int(res.get("paste_shortcut_seq"))
            consumed = parse_consumed_fallback_ids(res.get("consumed_fallback_ids"))
            eff_sid = sent_shim_id if (sent_shim_id > 0) else 0
            eff_cseq = cseq if (eff_sid > 0 and cseq is not None and cseq > 0) else None
            eff_pseq = pseq if (eff_cseq is not None and pseq is not None and pseq >= 0) else None
            return True, str(res.get("reason") or "clipboard_only"), eff_cseq, (eff_sid if (eff_cseq is not None or consumed) else 0), eff_pseq, consumed
        if isinstance(res, dict) and res.get("reason"):
            return False, str(res.get("reason")), None, 0, None, ()
        if res is None:
            return False, "shim_paste_unconfirmed", None, 0, None, ()
        return False, "clipboard_failed", None, 0, None, ()

    def _deliver_cmd_v_via_shim_clip(
        self,
        text: str,
        *,
        origin_window: ForegroundWindow | None,
        expected_fg: ForegroundWindow,
        is_beep_suppressed: Callable[[], bool],
        deadline: float | None = None,
    ) -> PasteOutcome:
        cur_proc = expected_fg.process
        budget = self._bounded_paste_clip_budget(MACOS_PASTE_CLIP_RPC_TIMEOUT_SEC, deadline)
        if budget is None:
            return PasteOutcome(
                False,
                False,
                "paste_not_sent",
                cur_proc,
                used_clipboard_paste=False,
            )
        eff_timeout, deadline_ms = budget
        req: dict[str, Any] = {
            "cmd": "paste_cmd_v",
            "text": text,
            "deadline_ms": deadline_ms,
        }
        self._populate_paste_expectations(req, origin_window=origin_window, expected_fg=expected_fg)
        res: dict[str, Any] | None = None
        confirmed_not_sent = False
        self._rpc_tls.last_sent_shim_id = 0
        try:
            res = self._shim_rpc(
                req,
                timeout_sec=eff_timeout,
                allow_retry=False,
                deadline=deadline,
                raise_not_sent=True,
            )
        except _ShimWriteTimeout as exc:
            confirmed_not_sent = exc.write_status == "not_sent"
            res = None
        except BrokenPipeError:
            confirmed_not_sent = True
            res = None
        except Exception:
            res = None
        sent_shim_id = int(getattr(self._rpc_tls, "last_sent_shim_id", 0) or 0)
        if confirmed_not_sent:
            # Confirmed zero bytes sent to shim stdin: safe to attempt one bounded
            # persistent clipboard-only fallback without risking a duplicate Cmd+V.
            # Bound fallback by the shared post-hold deadline (and tighten Swift deadline_ms)
            # so Python never reports failure before Swift's native deadline expires.
            fb_ok, fb_reason, _, _, _, fb_consumed = self._copy_via_shim_clip(
                text, timeout_sec=MACOS_PASTE_CLIP_RPC_TIMEOUT_SEC, deadline=deadline
            )
            if fb_ok:
                if not is_beep_suppressed():
                    self.beep("focus")
                return PasteOutcome(
                    False,
                    True,
                    "paste_not_sent",
                    cur_proc,
                    used_clipboard_paste=False,
                    consumed_fallback_ids=fb_consumed,
                )
            return PasteOutcome(
                False,
                False,
                fb_reason or "paste_not_sent",
                cur_proc,
                used_clipboard_paste=False,
            )
        if isinstance(res, dict) and res.get("ok") is True and "clipboard" in res:
            posted_ok = bool(res.get("posted"))
            clip_ok = bool(res.get("clipboard"))
            eff_fg_proc = str(res.get("fg_process")) if "fg_process" in res else cur_proc
            if posted_ok:
                used_clip_paste = bool(posted_ok and clip_ok)
                if used_clip_paste:
                    self._last_clipboard_paste_mono = time.monotonic()
                    self.async_clipboard_restore_sec = MACOS_CLIP_RESTORE_DELAY_SEC
                return PasteOutcome(
                    True,
                    clip_ok,
                    "ok",
                    eff_fg_proc,
                    used_clipboard_paste=used_clip_paste,
                )
            if not clip_ok:
                raw_reason = str(res.get("reason") or "clipboard_failed")
                if raw_reason == "paste_deadline_exceeded":
                    # Swift confirmed deadline expired BEFORE writing clipboard or posting Cmd+V:
                    # safely persist fallback text via the single shim pasteboard owner so no text is lost.
                    fb_ok, fb_reason, _, _, _, fb_consumed = self._copy_via_shim_clip(
                        text, timeout_sec=MACOS_PASTE_CLIP_RPC_TIMEOUT_SEC, deadline=deadline
                    )
                    if fb_ok:
                        if not is_beep_suppressed():
                            self.beep("focus")
                        return PasteOutcome(
                            False,
                            True,
                            "paste_deadline_exceeded",
                            eff_fg_proc,
                            used_clipboard_paste=False,
                            consumed_fallback_ids=fb_consumed,
                        )
                    return PasteOutcome(
                        False,
                        False,
                        fb_reason or "paste_deadline_exceeded",
                        eff_fg_proc,
                        used_clipboard_paste=False,
                    )
                return PasteOutcome(False, False, raw_reason, eff_fg_proc, used_clipboard_paste=False)
            raw_reason = str(res.get("reason") or "cgevent_failed")
            post_reason = (
                "accessibility_denied (grant Accessibility permission to your terminal app)"
                if raw_reason == "accessibility_denied"
                else raw_reason
            )
            cseq = parse_optional_int(res.get("clipboard_seq"))
            pseq = parse_optional_int(res.get("paste_shortcut_seq"))
            consumed = parse_consumed_fallback_ids(res.get("consumed_fallback_ids"))
            eff_cseq = cseq if (sent_shim_id > 0 and cseq is not None and cseq > 0) else None
            eff_sid = sent_shim_id if (sent_shim_id > 0 and (eff_cseq is not None or consumed)) else 0
            eff_pseq = pseq if (eff_cseq is not None and pseq is not None and pseq >= 0) else None
            if not is_beep_suppressed():
                self.beep("focus")
            return PasteOutcome(
                False,
                True,
                post_reason,
                eff_fg_proc,
                used_clipboard_paste=False,
                clipboard_seq=eff_cseq,
                shim_instance_id=eff_sid,
                paste_shortcut_seq=eff_pseq,
                consumed_fallback_ids=consumed,
            )
        if isinstance(res, dict) and res.get("reason") == "key_held" and not res.get("posted"):
            eff_fg_proc = str(res.get("fg_process")) if "fg_process" in res else cur_proc
            clip_ok = bool(res.get("clipboard"))
            consumed = parse_consumed_fallback_ids(res.get("consumed_fallback_ids"))
            if clip_ok and not is_beep_suppressed():
                self.beep("focus")
            return PasteOutcome(
                False,
                clip_ok,
                "key_held",
                eff_fg_proc,
                used_clipboard_paste=False,
                shim_instance_id=sent_shim_id if consumed else 0,
                consumed_fallback_ids=consumed,
            )
        # RPC timed out or reply lost: NEVER send osascript Cmd+V and NEVER blind-overwrite clipboard via pbcopy;
        # return unconfirmed so daemon stashes WAV in failed/ for retry.
        return PasteOutcome(
            False,
            False,
            "shim_paste_unconfirmed",
            cur_proc,
            used_clipboard_paste=False,
        )

    def deliver_text(
        self,
        text: str,
        seq_id: int,
        target_hwnd: int = 0,
        *,
        origin_window: ForegroundWindow | None = None,
        suppress_beep: bool | Callable[[], bool] = False,
        is_cancelled: Callable[[], bool] | None = None,
        before_clipboard_write: Callable[[], None] | None = None,
        before_commit: Callable[[], bool] | None = None,
        same_window_verifier: Callable[[ForegroundWindow], bool] | None = None,
        clipboard_only: bool = False,
        cancel_token: CancelToken | None = None,
        deadline: float | None = None,
    ) -> PasteOutcome:
        del target_hwnd
        cancelled_fn = lambda: bool(
            (is_cancelled is not None and is_cancelled())
            or (cancel_token is not None and cancel_token.is_cancelled())
        )
        if cancelled_fn():
            return PasteOutcome(False, False, "cancelled", "")
        # Tracks whether delivery has crossed try_commit() so post-commit fallback probes
        # (e.g. tmux load-buffer failure) are exempted from shutdown/cancel hard-kills.
        committed_box = [before_commit is None]
        raw_confirm_commit = make_once_commit_guard(cancelled_fn, before_commit)

        def _confirm_commit() -> bool:
            ok = raw_confirm_commit()
            if ok:
                committed_box[0] = True
            return ok

        settled = False

        def _ensure_clipboard_settled() -> bool:
            nonlocal settled
            if settled or before_clipboard_write is None:
                return False
            settled = True
            t_settle0 = time.monotonic()
            settle_ret = before_clipboard_write()
            return bool(settle_ret) or (time.monotonic() - t_settle0) >= 0.001

        def _verify_same_window_ex(
            cur_fg: ForegroundWindow, *, deadline: float | None = None
        ) -> tuple[bool, bool]:
            return self._invoke_same_window_verifier_ex(
                same_window_verifier, cur_fg, deadline=deadline
            )

        def _is_beep_suppressed() -> bool:
            return bool(suppress_beep() if callable(suppress_beep) else suppress_beep)

        def _fallback_to_clipboard(
            reason_if_ok: str,
            fg_proc: str,
            *,
            silent_focus_beep: bool = False,
            fb_deadline: float | None = None,
        ) -> PasteOutcome:
            if fb_deadline is not None and not cancelled_fn() and time.monotonic() >= fb_deadline:
                return PasteOutcome(
                    False, False, "paste_deadline_exceeded", fg_proc, used_clipboard_paste=False
                )
            _ensure_clipboard_settled()
            if fb_deadline is not None and not cancelled_fn() and time.monotonic() >= fb_deadline:
                return PasteOutcome(
                    False, False, "paste_deadline_exceeded", fg_proc, used_clipboard_paste=False
                )
            if not _confirm_commit():
                return PasteOutcome(False, False, "cancelled", fg_proc)
            clip_seq: int | None = None
            clip_shim_id = 0
            clip_paste_seq: int | None = None
            clip_consumed: tuple[int, ...] = ()
            if self._shim_supports_paste_clip():
                if fb_deadline is not None:
                    clip_ok, clip_reason, clip_seq, clip_shim_id, clip_paste_seq, clip_consumed = (
                        self._copy_via_shim_clip(text, deadline=fb_deadline)
                    )
                else:
                    clip_ok, clip_reason, clip_seq, clip_shim_id, clip_paste_seq, clip_consumed = (
                        self._copy_via_shim_clip(text)
                    )
            else:
                if fb_deadline is not None:
                    clip_ok = self._copy_to_clipboard(text, deadline=fb_deadline)
                else:
                    clip_ok = self._copy_to_clipboard(text)
                clip_reason = (
                    "paste_deadline_exceeded"
                    if (not clip_ok and fb_deadline is not None and time.monotonic() >= fb_deadline)
                    else "clipboard_failed"
                )
            if clip_ok and not silent_focus_beep and not _is_beep_suppressed():
                self.beep("focus")
            return PasteOutcome(
                False,
                clip_ok,
                reason_if_ok if clip_ok else (clip_reason or "clipboard_failed"),
                fg_proc,
                used_clipboard_paste=False,
                clipboard_seq=clip_seq,
                shim_instance_id=clip_shim_id,
                paste_shortcut_seq=clip_paste_seq,
                consumed_fallback_ids=clip_consumed,
            )

        def _direct_success(reason_ok: str, fg_proc: str) -> PasteOutcome:
            return PasteOutcome(True, False, reason_ok, fg_proc, used_clipboard_paste=False)

        if clipboard_only:
            return _fallback_to_clipboard(
                "clipboard_only",
                origin_window.process if origin_window else "",
                silent_focus_beep=True,
                fb_deadline=deadline,
            )
        pre_hold_deadline = deadline_after(MACOS_DELIVER_WORK_BUDGET_SEC, clock=time.monotonic)
        if origin_window is not None and origin_window.origin_drifted:
            return _fallback_to_clipboard("focus_changed", origin_window.process or "")
        if origin_window is not None and origin_window.surface_id and not origin_window.tmux_pane:
            return self._deliver_to_ghostty_surface(
                text,
                origin_window.surface_id,
                on_direct_success=_direct_success,
                on_fallback=_fallback_to_clipboard,
                deadline=pre_hold_deadline,
                origin_window=origin_window,
                is_cancelled=cancelled_fn,
                before_commit=_confirm_commit,
            )
        unknown_origin = origin_window is None or not (
            origin_window.process
            or origin_window.bundle_id
            or origin_window.hwnd > 0
            or origin_window.surface_id
            or origin_window.tty
            or origin_window.tmux_pane
        )
        def _probe_delivery_fg(probe_deadline: float | None) -> ForegroundWindow:
            eff_tok = None if committed_box[0] else cancel_token
            if _is_ghostty_window_fallback(origin_window):
                g_fn = self._query_ghostty_fallback_delivery_window
                if eff_tok is not None and getattr(g_fn, "_accepts_cancel_token", False) is True:
                    return g_fn(deadline=probe_deadline, cancel_token=eff_tok)
                return g_fn(deadline=probe_deadline)
            p_fn = self._query_paste_foreground_window
            if committed_box[0]:
                with self._allow_committed_shutdown_probe():
                    return p_fn(deadline=probe_deadline)
            if eff_tok is not None and getattr(p_fn, "_accepts_cancel_token", False) is True:
                return p_fn(deadline=probe_deadline, cancel_token=eff_tok)
            return p_fn(deadline=probe_deadline)

        try:
            first_fg_dl = min(
                pre_hold_deadline,
                deadline_after(MACOS_FG_PROBE_BUDGET_SEC, clock=time.monotonic),
            )
            fg = _probe_delivery_fg(first_fg_dl)
        except Exception:
            if same_window_verifier is not None:
                return _fallback_to_clipboard("focus_changed", origin_window.process if origin_window else "")
            raise
        if cancelled_fn():
            return PasteOutcome(False, False, "cancelled", "")
        if (
            origin_window is None
            and fg.surface_id
            and not fg.tmux_pane
            and is_ghostty_app(fg.process, fg.bundle_id)
        ):
            if not _confirm_commit():
                return PasteOutcome(False, False, "cancelled", "Ghostty")
            return self._deliver_to_ghostty_surface(
                text,
                fg.surface_id,
                on_direct_success=_direct_success,
                on_fallback=_fallback_to_clipboard,
                deadline=pre_hold_deadline,
            )
        drift_reason = self._classify_focus_drift(origin_window, fg)
        if (
            fg.origin_drifted
            or drift_reason
            or (
                unknown_origin
                and (fg.process or fg.bundle_id)
                and not self.is_allowed_terminal(fg)
            )
        ):
            fb_reason = (
                "session_conflict"
                if (drift_reason == "session_conflict" and not fg.origin_drifted)
                else "focus_changed"
            )
            return _fallback_to_clipboard(fb_reason, fg.process)
        if same_window_verifier is not None:
            if time.monotonic() >= first_fg_dl:
                return _fallback_to_clipboard("focus_changed", fg.process)
            ver_ok, ver_raised = _verify_same_window_ex(fg, deadline=first_fg_dl)
            timed_out_post = time.monotonic() >= first_fg_dl
            if not ver_ok or timed_out_post:
                fb_reason = (
                    "session_conflict"
                    if (
                        not ver_ok
                        and not ver_raised
                        and not timed_out_post
                        and origin_window is not None
                        and origin_window.hwnd > 0
                        and fg.hwnd == origin_window.hwnd
                    )
                    else "focus_changed"
                )
                return _fallback_to_clipboard(fb_reason, fg.process)
        fg_is_term = self.is_allowed_terminal(fg)
        require_window_guard = _requires_window_guard(origin_window, fg)
        if (
            fg_is_term
            and not require_window_guard
            and self.env.get("TMUX")
            and (tmux_exe := self._resolve_tmux_exe())
        ):
            eff_sock = ""
            target_p = ""
            can_env_tmux_deliver = True
            if origin_window is not None and origin_window.tmux_pane:
                cur_sock, cur_pane = self._resolve_window_tmux_target(fg, deadline=pre_hold_deadline)
                if (
                    not cur_pane
                    or cur_pane != origin_window.tmux_pane
                    or (
                        origin_window.tmux_socket
                        and cur_sock
                        and not _same_tmux_server(origin_window.tmux_socket, cur_sock)
                    )
                ):
                    return _fallback_to_clipboard("focus_changed", fg.process)
                eff_sock = cur_sock or origin_window.tmux_socket
                target_p = origin_window.tmux_pane
            else:
                can_env_tmux_deliver = _allow_unscoped_env_tmux_fallback(
                    tty=normalize_tty_path(fg.tty) or (normalize_tty_path(origin_window.tty) if origin_window else ""),
                    app_instances=max(fg.app_instances, origin_window.app_instances if origin_window else 0),
                    tty_ambiguous=bool(fg.tty_ambiguous or (origin_window is not None and origin_window.tty_ambiguous)),
                    ghostty_window_fallback=require_window_guard,
                    surface_id=(fg.surface_id or "").strip() or ((origin_window.surface_id or "").strip() if origin_window else ""),
                )
            if can_env_tmux_deliver:
                if not _confirm_commit():
                    return PasteOutcome(False, False, "cancelled", fg.process)
                cmd_prefix, tmux_env = self._build_tmux_delivery_cmd_and_env(
                    tmux_exe, socket_path=eff_sock, strip_tmux_env=False,
                )
                tmux_res = self._invoke_tmux_buffer_delivery(
                    cmd_prefix,
                    text,
                    seq_id=seq_id,
                    target_pane=target_p,
                    tmux_env=tmux_env,
                    deadline=pre_hold_deadline,
                )
                if tmux_res.ok:
                    return _direct_success("tmux", fg.process)
                if tmux_res.outcome_unknown:
                    # paste-buffer timed out with unknown pane side effect: NEVER fall through to Cmd+V or clipboard!
                    return PasteOutcome(
                        False, False, "tmux_paste_unconfirmed", fg.process, used_clipboard_paste=False
                    )
                if target_p:
                    return _fallback_to_clipboard("tmux_paste_failed", fg.process)
        eff_tty = normalize_tty_path(fg.tty)
        if (
            fg_is_term
            and not require_window_guard
            and (eff_tty or fg.pid > 1 or (origin_window is not None and origin_window.tmux_pane))
        ):
            tmux_out = self._try_deliver_attached_tmux(
                text,
                seq_id=seq_id,
                eff_tty=eff_tty,
                fg=fg,
                allow_pid_single_tty=not bool(eff_tty),
                origin_window=origin_window,
                before_commit=_confirm_commit,
                deadline=pre_hold_deadline,
            )
            if tmux_out == "cancelled":
                return PasteOutcome(False, False, "cancelled", fg.process)
            if tmux_out == "tmux":
                return _direct_success("tmux", fg.process)
            if tmux_out == "tmux_paste_unconfirmed":
                return PasteOutcome(
                    False, False, "tmux_paste_unconfirmed", fg.process, used_clipboard_paste=False
                )
            if tmux_out in ("focus_changed", "tmux_paste_failed"):
                return _fallback_to_clipboard(tmux_out, fg.process)

        waited_for_settle = _ensure_clipboard_settled()
        if cancelled_fn():
            return PasteOutcome(False, False, "cancelled", fg.process)

        # Clock 1: Dual-mode key-release wait (completely separated from post-release delivery budget).
        waited_for_key = False
        if self._has_managed_shim():
            hold_timeout_sec = self._effective_paste_hold_timeout_sec()
            ptt_dynamic_idle = (
                self._paste_hold_timeout_sec is None
                and self.cfg.hotkey.trigger_mode == "ptt"
            )
            idle_timeout = self._idle_paste_hold_timeout_sec() if ptt_dynamic_idle else 0.0
            hold_tracker = PasteHoldDeadlineTracker(
                start_ts=time.monotonic(),
                hold_timeout_sec=hold_timeout_sec,
                ptt_dynamic_idle=ptt_dynamic_idle,
                idle_timeout_sec=idle_timeout,
                unavail_timeout_sec=self._PASTE_KEY_STATE_UNAVAIL_TIMEOUT_SEC,
            )

            while True:
                if cancelled_fn():
                    return PasteOutcome(False, False, "cancelled", fg.process)
                if not self._has_managed_shim():
                    return _fallback_to_clipboard("focus_changed", fg.process)
                poll_started = time.monotonic()
                eff_hold_dl = hold_tracker.effective_deadline(
                    poll_started, is_recording=self.is_recording
                )
                rem_before = eff_hold_dl - poll_started
                if waited_for_key and rem_before <= 0.0:
                    return _fallback_to_clipboard("hotkey_held", fg.process)
                single_zero_probe = (not waited_for_key) and (hold_timeout_sec <= 0.0)
                ks_timeout = 0.8 if single_zero_probe else min(0.8, max(0.05, rem_before))
                key_state = self._query_shim_key_state(
                    immediate=False,
                    timeout_sec=ks_timeout,
                    deadline=None if single_zero_probe else eff_hold_dl,
                )
                if cancelled_fn():
                    return PasteOutcome(False, False, "cancelled", fg.process)
                if not self._has_managed_shim():
                    return _fallback_to_clipboard("focus_changed", fg.process)
                if key_state is False:
                    needs_immediate = self._shim_supports_key_state_immediate()
                    if not needs_immediate:
                        hold_tracker.clear_key_state_unavailable()
                    now_flush = time.monotonic()
                    rem_flush = hold_tracker.remaining(now_flush, is_recording=self.is_recording)
                    if (waited_for_key or hold_timeout_sec > 0.0) and rem_flush <= 0.0:
                        return _fallback_to_clipboard("hotkey_held", fg.process)
                    flush_wait = min(0.05, max(0.005, rem_flush)) if rem_flush > 0.0 else 0.005
                    flushed = self._flush_shim_events(timeout_sec=flush_wait)
                    if cancelled_fn():
                        return PasteOutcome(False, False, "cancelled", fg.process)
                    if not flushed:
                        waited_for_key = True
                        now_after_flush = time.monotonic()
                        rem = hold_tracker.remaining(now_after_flush, is_recording=self.is_recording)
                        if rem <= 0.0:
                            return _fallback_to_clipboard("hotkey_held", fg.process)
                        if (now_after_flush - now_flush) < 0.005:
                            sleep_cooperative(min(0.05, rem), sleep_fn=time.sleep, is_cancelled=cancelled_fn)
                        continue
                    now_post_flush = time.monotonic()
                    eff_imm_dl = hold_tracker.effective_deadline(
                        now_post_flush, is_recording=self.is_recording
                    )
                    rem_post_flush = eff_imm_dl - now_post_flush
                    if (waited_for_key or hold_timeout_sec > 0.0) and rem_post_flush <= 0.0:
                        return _fallback_to_clipboard("hotkey_held", fg.process)
                    if needs_immediate:
                        imm_started = now_post_flush
                        imm_to = 0.8 if single_zero_probe else min(0.8, max(0.05, rem_post_flush))
                        imm_state = self._query_shim_key_state(
                            immediate=True,
                            timeout_sec=imm_to,
                            deadline=None if single_zero_probe else eff_imm_dl,
                        )
                        if cancelled_fn():
                            return PasteOutcome(False, False, "cancelled", fg.process)
                        if not self._has_managed_shim():
                            return _fallback_to_clipboard("focus_changed", fg.process)
                        if imm_state is False:
                            hold_tracker.clear_key_state_unavailable()
                            now_after_imm = time.monotonic()
                            if (
                                (waited_for_key or hold_timeout_sec > 0.0)
                                and hold_tracker.remaining(now_after_imm, is_recording=self.is_recording) <= 0.0
                            ):
                                return _fallback_to_clipboard("hotkey_held", fg.process)
                            break
                        now_imm_fail = time.monotonic()
                        if imm_state is None:
                            hold_tracker.mark_key_state_unavailable(imm_started)
                        else:
                            hold_tracker.clear_key_state_unavailable()
                        rem = hold_tracker.remaining(now_imm_fail, is_recording=self.is_recording)
                        if rem <= 0.0:
                            return _fallback_to_clipboard("hotkey_held", fg.process)
                        waited_for_key = True
                        sleep_cooperative(min(0.05, rem), sleep_fn=time.sleep, is_cancelled=cancelled_fn)
                        continue
                    break
                now_poll = time.monotonic()
                if key_state is None:
                    hold_tracker.mark_key_state_unavailable(poll_started)
                else:
                    hold_tracker.clear_key_state_unavailable()
                rem = hold_tracker.remaining(now_poll, is_recording=self.is_recording)
                if rem <= 0.0:
                    return _fallback_to_clipboard("hotkey_held", fg.process)
                waited_for_key = True
                sleep_cooperative(min(0.05, rem), sleep_fn=time.sleep, is_cancelled=cancelled_fn)

        if cancelled_fn():
            return PasteOutcome(False, False, "cancelled", fg.process)
        # Clock 2: Independent post-release delivery work safety net (never triggers hotkey_held!).
        post_hold_deadline = deadline_after(MACOS_DELIVER_WORK_BUDGET_SEC, clock=time.monotonic)
        if waited_for_settle or waited_for_key or same_window_verifier is not None:
            prev_fg_proc = fg.process
            fg_recheck_deadline = min(
                post_hold_deadline,
                deadline_after(MACOS_DELIVER_FG_RECHECK_BUDGET_SEC, clock=time.monotonic),
            )
            try:
                fg = _probe_delivery_fg(fg_recheck_deadline)
            except Exception:
                if same_window_verifier is not None:
                    return _fallback_to_clipboard("focus_changed", prev_fg_proc)
                raise
            if cancelled_fn():
                return PasteOutcome(False, False, "cancelled", prev_fg_proc)
            fg_recheck_timed_out = time.monotonic() >= fg_recheck_deadline
            drift_reason = self._classify_focus_drift(origin_window, fg)
            if (
                fg_recheck_timed_out
                or fg.origin_drifted
                or drift_reason
                or (
                    unknown_origin
                    and (fg.process or fg.bundle_id)
                    and not self.is_allowed_terminal(fg)
                )
            ):
                fb_reason = (
                    "session_conflict"
                    if (drift_reason == "session_conflict" and not fg_recheck_timed_out and not fg.origin_drifted)
                    else "focus_changed"
                )
                return _fallback_to_clipboard(fb_reason, fg.process or prev_fg_proc)
            if same_window_verifier is not None:
                if time.monotonic() >= fg_recheck_deadline:
                    return _fallback_to_clipboard("focus_changed", fg.process or prev_fg_proc)
                ver_ok, ver_raised = _verify_same_window_ex(fg, deadline=fg_recheck_deadline)
                timed_out_post = time.monotonic() >= fg_recheck_deadline
                if not ver_ok or timed_out_post:
                    fb_reason = (
                        "session_conflict"
                        if (
                            not ver_ok
                            and not ver_raised
                            and not timed_out_post
                            and origin_window is not None
                            and origin_window.hwnd > 0
                            and fg.hwnd == origin_window.hwnd
                        )
                        else "focus_changed"
                    )
                    return _fallback_to_clipboard(fb_reason, fg.process or prev_fg_proc)
            elif time.monotonic() >= fg_recheck_deadline:
                return _fallback_to_clipboard("focus_changed", fg.process or prev_fg_proc)
            if same_window_verifier is not None:
                # Single lightweight post-verifier foreground check: catches in-window
                # conversation switches (e.g. A -> B with unchanged window_id) that occurred
                # while the desktop verifier was querying disk/SQLite.
                try:
                    post_fg = _probe_delivery_fg(fg_recheck_deadline)
                except Exception:
                    return _fallback_to_clipboard("focus_changed", fg.process or prev_fg_proc)
                if cancelled_fn():
                    return PasteOutcome(False, False, "cancelled", fg.process or prev_fg_proc)
                if (
                    time.monotonic() >= fg_recheck_deadline
                    or not foreground_identity_matches(fg, post_fg)
                ):
                    return _fallback_to_clipboard(
                        "focus_changed", post_fg.process or fg.process or prev_fg_proc
                    )

        require_window_guard = _requires_window_guard(origin_window, fg)
        if require_window_guard:
            if not self._has_managed_shim():
                return _fallback_to_clipboard("shim_unavailable", fg.process)
            exp_hwnd = origin_window.hwnd if (origin_window is not None and origin_window.hwnd > 0) else fg.hwnd
            if exp_hwnd <= 0:
                return _fallback_to_clipboard("focus_changed", fg.process)
        if not _confirm_commit():
            return PasteOutcome(False, False, "cancelled", fg.process)
        if self._shim_supports_paste_clip():
            return self._deliver_cmd_v_via_shim_clip(
                text,
                origin_window=origin_window,
                expected_fg=fg,
                is_beep_suppressed=_is_beep_suppressed,
                deadline=post_hold_deadline,
            )
        clip_ok = self._copy_to_clipboard(text)
        if not clip_ok:
            return PasteOutcome(False, False, "clipboard_failed", fg.process)
        posted_ok, post_reason, eff_fg_proc = self._post_cmd_v(
            origin_window=origin_window,
            expected_fg=fg,
        )
        if posted_ok:
            # Synchronous pbcopy fallback has no mac_shim async restore timer.
            self._last_clipboard_paste_mono = 0.0
            self.async_clipboard_restore_sec = 0.0
            return PasteOutcome(True, True, "ok", eff_fg_proc, used_clipboard_paste=True)
        if post_reason in ("shim_paste_unconfirmed", "paste_deadline_exceeded"):
            # RPC timed out / reply lost / paste unconfirmed: NEVER perform a second pbcopy
            # overwrite, and return clipboard=False so daemon stashes WAV in failed/.
            return PasteOutcome(False, False, post_reason, eff_fg_proc, used_clipboard_paste=False)
        if not _is_beep_suppressed():
            self.beep("focus")
        return PasteOutcome(False, True, post_reason, eff_fg_proc, used_clipboard_paste=False)

    deliver_text._accepts_cancel_token = True  # type: ignore[attr-defined]
    deliver_text._accepts_deadline = True  # type: ignore[attr-defined]

    def deferred_paste_probe(
        self,
        shim_instance_id: int,
        *,
        want_bundle_id: str = "",
        want_bundle_ids: tuple[str, ...] | list[str] = (),
        want_title_for_hwnd: int = 0,
        want_title_for_hwnds: tuple[int, ...] | list[int] = (),
        timeout_sec: float = 0.35,
        cancel_token: CancelToken | None = None,
        **_: Any,
    ) -> DeferredProbeResult | None:
        bundles: list[str] = []
        for b in want_bundle_ids:
            clean_b = (b or "").strip()
            if clean_b and clean_b not in bundles:
                bundles.append(clean_b)
        if not bundles and (clean_single := (want_bundle_id or "").strip()):
            bundles.append(clean_single)
        title_hwnds: list[int] = []
        for h in want_title_for_hwnds:
            hi = int(h or 0)
            if hi > 0 and hi not in title_hwnds:
                title_hwnds.append(hi)
        if not title_hwnds and int(want_title_for_hwnd or 0) > 0:
            title_hwnds.append(int(want_title_for_hwnd))
        req: dict[str, Any] = {
            "cmd": "deferred_probe",
            "want_bundle_id": bundles[0] if len(bundles) == 1 else "",
            "want_bundle_ids": bundles,
            "want_title_for_hwnd": title_hwnds[0] if len(title_hwnds) == 1 else 0,
            "want_title_for_hwnds": title_hwnds,
        }
        res = self._shim_instance_rpc(
            shim_instance_id,
            req,
            timeout_sec=timeout_sec,
            cancel_token=cancel_token,
            transient_on_timeout=True,
        )
        if res is None:
            return None
        return parse_deferred_probe_reply(res)

    def deferred_paste_direct(
        self,
        text: str,
        origin_win: ForegroundWindow,
        *,
        seq_id: int,
        expected_fallback_id: int = 0,
        shim_instance_id: int = 0,
        expected_key_down_count: int | None = None,
        expected_paste_shortcut_seq: int | None = None,
        is_aborted: Callable[[], bool] | None = None,
        remaining_sec: float | None = None,
        pre_commit_check: Callable[[], bool] | None = None,
        on_consumed_fallback_ids: Callable[[tuple[int, ...]], None] | None = None,
        on_detail: Callable[[str], None] | None = None,
        cancel_token: CancelToken | None = None,
        deadline: float | None = None,
        **_: Any,
    ) -> str:
        del expected_paste_shortcut_seq

        def _record_detail(code: str) -> None:
            if code and on_detail is not None:
                try:
                    on_detail(code)
                except Exception:
                    pass

        def _ret(status: str, detail: str = "") -> str:
            if detail:
                _record_detail(detail)
            return status

        def _aborted() -> bool:
            if cancel_token is not None and cancel_token.is_cancelled():
                return True
            if is_aborted is not None and is_aborted():
                return True
            if pre_commit_check is not None and not pre_commit_check():
                return True
            return False

        eff_fb_id = max(0, int(expected_fallback_id or 0))

        orig_bundle = (origin_win.bundle_id or "").strip().lower()
        orig_surface, orig_pane, orig_sock = (origin_win.surface_id or "").strip(), (origin_win.tmux_pane or "").strip(), (origin_win.tmux_socket or "").strip()
        if not text:
            return _ret("aborted", "empty_text")
        if _aborted():
            return _ret("aborted", "pre_commit_aborted")
        if not is_deferred_paste_eligible(origin_win, platform_kind="macos"):
            return _ret("aborted", "ineligible_target")
        cap_sec = 2.5 if remaining_sec is None else min(2.5, float(remaining_sec))
        if cap_sec <= 0.0:
            return _ret("aborted", "deadline_exceeded")
        eff_dl = deadline_after(cap_sec, clock=time.monotonic)
        if deadline is not None:
            eff_dl = min(eff_dl, float(deadline))
        if time.monotonic() >= eff_dl:
            return _ret("aborted", "deadline_exceeded")
        is_ghostty_only = (not orig_pane) and is_ghostty_app(origin_win.process, orig_bundle)
        orig_titles = (origin_win.title, origin_win.raw_ax_title)
        orig_hint = _extract_session_hint(*orig_titles)

        def _final_probe_ok(
            *, want_title_for_hwnd: int = 0, check_ax_title_conflict: bool = False
        ) -> tuple[str, DeferredProbeResult | None]:
            if _aborted():
                return _ret("aborted", "pre_commit_aborted"), None
            if (rem := eff_dl - time.monotonic()) <= 0.05:
                return _ret("aborted", "deadline_exceeded"), None
            p = self.deferred_paste_probe(
                shim_instance_id, want_bundle_id=orig_bundle, want_title_for_hwnd=want_title_for_hwnd,
                timeout_sec=min(0.35, rem), cancel_token=cancel_token,
            )
            if p is None:
                return _ret("aborted", "probe_failed"), None
            if p.consumed_fallback_ids and on_consumed_fallback_ids is not None:
                try:
                    on_consumed_fallback_ids(p.consumed_fallback_ids)
                except Exception:
                    pass
            if eff_fb_id > 0 and eff_fb_id in p.consumed_fallback_ids:
                return _ret("aborted", "consumed_fallback"), None
            if p.transient_busy:
                return (_ret("aborted", "pre_commit_aborted"), None) if _aborted() else (_ret("retry_later", "transient_busy"), None)
            if not p.key_count_available or p.key_down_count is None:
                return _ret("aborted", "key_count_unavailable"), None
            if is_deferred_target_multi_instance(origin_win, current_bundle_id=p.bundle_id, current_app_instances=p.app_instances):
                return _ret("aborted", "multi_instance"), None
            if p.bundle_id.lower() != orig_bundle or p.hwnd != origin_win.hwnd:
                return (_ret("aborted", "pre_commit_aborted"), None) if _aborted() else (_ret("retry_later", "not_frontmost"), None)
            if check_ax_title_conflict and p.title and _has_conflicting_session_token(orig_titles, (p.title,)):
                return _ret("aborted", "session_conflict"), None
            if p.mouse_buttons_down or p.modifiers_down:
                return (_ret("aborted", "pre_commit_aborted"), None) if _aborted() else (_ret("retry_later", "input_held"), None)
            if expected_key_down_count is not None and p.key_down_count != expected_key_down_count:
                return (_ret("aborted", "pre_commit_aborted"), None) if _aborted() else (_ret("retry_later", "key_activity"), None)
            if _aborted():
                return _ret("aborted", "pre_commit_aborted"), None
            if time.monotonic() >= eff_dl:
                return _ret("aborted", "deadline_exceeded"), None
            return "ok", p

        def _maybe_clear_residual_clipboard() -> None:
            if eff_fb_id > 0 and shim_instance_id > 0:
                try:
                    self.clear_clip_if_fallback_id(
                        eff_fb_id,
                        shim_instance_id=shim_instance_id,
                        timeout_sec=0.35,
                        cancel_token=cancel_token,
                    )
                except Exception:
                    pass

        if orig_pane:
            if not (tmux_exe := self._resolve_tmux_exe()):
                return _ret("aborted", "tmux_missing")
            orig_tty = normalize_tty_path(origin_win.tty)

            def _verify_live_tmux_fg() -> tuple[str, str, str]:
                if _aborted():
                    return _ret("aborted", "pre_commit_aborted"), "", ""
                if time.monotonic() >= eff_dl:
                    return _ret("aborted", "deadline_exceeded"), "", ""
                try:
                    p_fn = self._query_paste_foreground_window
                    if cancel_token is not None and getattr(p_fn, "_accepts_cancel_token", False) is True:
                        fresh_fg = p_fn(deadline=eff_dl, cancel_token=cancel_token)
                    else:
                        fresh_fg = p_fn(deadline=eff_dl)
                except Exception:
                    return _ret("aborted", "fg_probe_failed"), "", ""
                if _aborted():
                    return _ret("aborted", "pre_commit_aborted"), "", ""
                if time.monotonic() >= eff_dl:
                    return _ret("aborted", "deadline_exceeded"), "", ""
                cur_bundle = (fresh_fg.bundle_id or "").strip().lower()
                if is_deferred_target_multi_instance(
                    origin_win, current_bundle_id=cur_bundle, current_app_instances=fresh_fg.app_instances
                ):
                    return _ret("aborted", "multi_instance"), "", ""
                if (cur_bundle and cur_bundle != orig_bundle) or (
                    origin_win.hwnd > 0 and fresh_fg.hwnd > 0 and fresh_fg.hwnd != origin_win.hwnd
                ):
                    return _ret("retry_later", "not_frontmost"), "", ""
                if fresh_fg.origin_drifted:
                    return _ret("aborted", "origin_drifted"), "", ""
                if cur_bundle != orig_bundle or fresh_fg.hwnd != origin_win.hwnd:
                    return _ret("retry_later", "not_frontmost"), "", ""
                if fresh_fg.tty_ambiguous or fresh_fg.ghostty_window_fallback:
                    return _ret("aborted", "target_ambiguous"), "", ""
                if orig_surface and fresh_fg.surface_id != orig_surface:
                    return "wrong_target", "", ""
                if orig_tty and normalize_tty_path(fresh_fg.tty) != orig_tty:
                    return "wrong_target", "", ""
                re_sock, re_pane = self._resolve_window_tmux_target(fresh_fg, strict_tty=True, deadline=eff_dl)
                if _aborted():
                    return _ret("aborted", "pre_commit_aborted"), "", ""
                if time.monotonic() >= eff_dl:
                    return _ret("aborted", "deadline_exceeded"), "", ""
                if not re_pane or re_pane != orig_pane or not re_sock or not _same_tmux_server(orig_sock, re_sock):
                    return "wrong_target", "", ""
                if _has_conflicting_session_token(orig_titles, (fresh_fg.title, fresh_fg.raw_ax_title)):
                    return _ret("aborted", "session_conflict"), "", ""
                return "ok", re_sock, re_pane

            st, cur_sock, cur_pane = _verify_live_tmux_fg()
            if st in ("wrong_target", "retry_later"):
                if _aborted():
                    return _ret("aborted", "pre_commit_aborted")
                if time.monotonic() >= eff_dl:
                    return _ret("aborted", "deadline_exceeded")
                return st
            if st != "ok":
                return "aborted"
            fp_st, _ = _final_probe_ok()
            if fp_st != "ok":
                return fp_st
            cmd_prefix, tmux_env = self._build_tmux_delivery_cmd_and_env(tmux_exe, socket_path=cur_sock, strip_tmux_env=True)
            pre_paste_status = "aborted"

            def _pre_tmux_paste() -> bool:
                nonlocal pre_paste_status
                re_st, re_sock, re_pane = _verify_live_tmux_fg()
                if re_st == "retry_later":
                    pre_paste_status = "retry_later"
                    return False
                if re_st != "ok" or re_pane != cur_pane or not _same_tmux_server(cur_sock, re_sock):
                    if re_st != "aborted":
                        _record_detail("tmux_target_changed")
                    pre_paste_status = "aborted"
                    return False
                re_fp_st, _ = _final_probe_ok()
                if re_fp_st != "ok":
                    pre_paste_status = re_fp_st
                    return False
                return True

            res = self._invoke_tmux_buffer_delivery(
                cmd_prefix, text, seq_id=seq_id, target_pane=cur_pane, tmux_env=tmux_env,
                deadline=eff_dl, pre_paste_check=_pre_tmux_paste,
            )
            if res.ok:
                _maybe_clear_residual_clipboard()
                return "pasted"
            if res.status == "aborted_before_paste" and pre_paste_status == "retry_later":
                return "retry_later"
            if res.status != "aborted_before_paste":
                _record_detail("tmux_delivery_failed")
            return "aborted"

        if orig_surface and is_ghostty_only:
            ghostty_live_title = ""
            need_ax_title = False
            if orig_hint is not None:
                g_verdict, g_info = self._query_ghostty_terminal_ex(
                    deadline=eff_dl, cancel_token=cancel_token
                )
                if _aborted():
                    return _ret("aborted", "pre_commit_aborted")
                if time.monotonic() >= eff_dl:
                    return _ret("aborted", "deadline_exceeded")
                if g_verdict == "not_frontmost":
                    return _ret("retry_later", "not_frontmost")
                if g_verdict not in ("ok_front", "ok_unknown") or g_info is None:
                    return _ret("aborted", "osascript_failed")
                if g_info[0] != orig_surface:
                    return "wrong_target"
                ghostty_live_title = g_info[1]
                if _extract_session_hint(ghostty_live_title) is None:
                    need_ax_title = True
                elif _has_conflicting_session_token(orig_titles, (ghostty_live_title,)):
                    return _ret("aborted", "session_conflict")
            fp_st, probe = _final_probe_ok(
                want_title_for_hwnd=origin_win.hwnd if need_ax_title else 0,
                check_ax_title_conflict=need_ax_title,
            )
            if fp_st != "ok" or probe is None:
                return fp_st if fp_st == "retry_later" else "aborted"
            if (osa_to := step_timeout(cap_sec, eff_dl, min_sec=0.2)) is None:
                return _ret("aborted", "deadline_exceeded")
            osa_args = ["-e", _GHOSTTY_INPUT_SCRIPT, "--", orig_surface]
            if orig_hint is not None:
                osa_args.append(orig_hint.session_token.lower())
            p = self._run_osascript(
                osa_args,
                language="JavaScript",
                input_text=text,
                timeout=osa_to,
            )
            if p is None:
                return _ret("aborted", "osascript_failed")
            if p.returncode != 0:
                stderr_low = (p.stderr or "").lower()
                if "-1743" in stderr_low or "not authorized to send apple events" in stderr_low:
                    return _ret("aborted", "permission_denied")
                return _ret("aborted", "osascript_failed")
            verdict = (p.stdout or "").strip()
            if verdict == "ok":
                _maybe_clear_residual_clipboard()
                return "pasted"
            if verdict == "focus_changed":
                return "wrong_target"
            if verdict == "not_frontmost":
                return _ret("aborted", "pre_commit_aborted") if _aborted() else _ret("retry_later", "not_frontmost")
            if verdict == "session_conflict":
                return _ret("aborted", "session_conflict")
            return _ret("aborted", "osascript_unexpected")
        return _ret("aborted", "ineligible_target")

    @staticmethod
    def _invoke_same_window_verifier_ex(
        verifier: Callable[..., bool] | None,
        cur_fg: ForegroundWindow,
        *,
        deadline: float | None = None,
    ) -> tuple[bool, bool]:
        if verifier is None:
            return True, False
        raised_box = [False]

        def _guarded_verifier(w: ForegroundWindow, **kw: Any) -> bool:
            try:
                return bool(verifier(w, **kw))
            except Exception:
                raised_box[0] = True
                raise

        if getattr(verifier, "_accepts_deadline", False):
            setattr(_guarded_verifier, "_accepts_deadline", True)
        ok = invoke_same_window_verifier(_guarded_verifier, cur_fg, deadline=deadline)
        return ok, raised_box[0]

    def deferred_paste_clipboard(
        self,
        text: str,
        origin_win: ForegroundWindow,
        *,
        seq_id: int,
        expected_fallback_id: int = 0,
        shim_instance_id: int = 0,
        expected_key_down_count: int | None = None,
        expected_paste_shortcut_seq: int | None = None,
        expected_mouse_down_count: int | None = None,
        desktop_session_anchor: DesktopSessionAnchor | None = None,
        same_window_verifier: Callable[..., bool] | None = None,
        pre_commit_check: Callable[[], bool] | None = None,
        on_consumed_fallback_ids: Callable[[tuple[int, ...]], None] | None = None,
        on_detail: Callable[[str], None] | None = None,
        cancel_token: CancelToken | None = None,
        deadline: float | None = None,
        **_: Any,
    ) -> tuple[str, bool]:
        del seq_id

        def _note_detail(code: str) -> None:
            if code and on_detail is not None:
                try:
                    on_detail(code)
                except Exception:
                    pass

        if not text:
            _note_detail("empty_text")
            return "aborted", False
        if cancel_token is not None and cancel_token.is_cancelled():
            _note_detail("pre_commit_aborted")
            return "aborted", False
        key = macos_deferred_target_key(
            origin_win, desktop_session_anchor=desktop_session_anchor
        )
        if key is None or key[0] != "macos_desktop_clip" or not callable(same_window_verifier):
            _note_detail("ineligible_target")
            return "aborted", False
        writer = self._get_live_writer_for_instance(shim_instance_id)
        if writer is None or not self._shim_supports_deferred_paste_clip():
            _note_detail("shim_unavailable")
            return "aborted", False

        max_dl = deadline_after(MACOS_DELIVER_WORK_BUDGET_SEC, clock=time.monotonic)
        eff_dl = max_dl if deadline is None else min(max_dl, float(deadline))
        if time.monotonic() >= eff_dl:
            _note_detail("deadline_exceeded")
            return "aborted", False
        if pre_commit_check is not None and not pre_commit_check():
            _note_detail("pre_commit_aborted")
            return "aborted", False

        now_ver = time.monotonic()
        ver_dl = min(eff_dl, now_ver + MACOS_DEFERRED_VERIFIER_TIMEOUT_SEC)
        if now_ver >= ver_dl:
            _note_detail("deadline_exceeded")
            return "aborted", False
        live_stub = ForegroundWindow(
            hwnd=origin_win.hwnd,
            process=origin_win.process,
            title=origin_win.title,
            bundle_id=origin_win.bundle_id,
            pid=origin_win.pid,
            app_instances=1,
        )
        ver_ok, ver_raised = self._invoke_same_window_verifier_ex(
            same_window_verifier, live_stub, deadline=ver_dl
        )
        now_after_ver = time.monotonic()
        if not ver_ok:
            if cancel_token is not None and cancel_token.is_cancelled():
                _note_detail("pre_commit_aborted")
                return "aborted", False
            if now_after_ver >= eff_dl:
                _note_detail("deadline_exceeded")
                return "aborted", False
            if ver_raised:
                _note_detail("fg_probe_failed")
                return "retry_later", False
            if now_after_ver >= ver_dl:
                _note_detail("transient_busy")
                return "retry_later", False
            _note_detail("session_conflict")
            return "aborted", False
        if pre_commit_check is not None and not pre_commit_check():
            _note_detail("pre_commit_aborted")
            return "aborted", False

        # Compute RPC and native budgets strictly after pre_commit_check() + verifier, immediately before _shim_rpc.
        rem_now = eff_dl - time.monotonic()
        rpc_timeout = min(MACOS_PASTE_CLIP_RPC_TIMEOUT_SEC, rem_now)
        native_deadline_ms = min(
            MACOS_PASTE_CLIP_DEADLINE_MS,
            int((rpc_timeout - MACOS_DEFERRED_RPC_HEADROOM_SEC) * 1000),
        )
        if native_deadline_ms < MACOS_DEFERRED_MIN_NATIVE_DEADLINE_MS:
            _note_detail("deadline_exceeded")
            return "aborted", False
        if cancel_token is not None and cancel_token.is_cancelled():
            _note_detail("pre_commit_aborted")
            return "aborted", False

        eff_fb_id = max(0, int(expected_fallback_id or 0))
        req: dict[str, Any] = {
            "cmd": "paste_cmd_v",
            "text": text,
            "expect_bundle_id": origin_win.bundle_id.strip(),
            "expect_process": origin_win.process.strip(),
            "expect_pid": int(origin_win.pid),
            "expect_hwnd": int(origin_win.hwnd),
            "deadline_ms": native_deadline_ms,
            "no_fallback_write": True,
            "require_restorable_snapshot": True,
        }
        if eff_fb_id > 0:
            req["clear_after_paste_if_fallback_id"] = eff_fb_id
        if expected_key_down_count is not None:
            req["expected_key_down_count"] = int(expected_key_down_count)
        if expected_paste_shortcut_seq is not None:
            req["expected_paste_shortcut_seq"] = int(expected_paste_shortcut_seq)
        if expected_mouse_down_count is not None:
            req["expected_mouse_down_count"] = int(expected_mouse_down_count)

        self._rpc_tls.last_sent_shim_id = 0
        try:
            res = self._shim_rpc(
                req,
                timeout_sec=rpc_timeout,
                allow_retry=False,
                target_writer=writer,
                deadline=eff_dl,
                cancel_token=cancel_token,
                raise_not_sent=True,
            )
        except _ShimWriteTimeout as exc:
            if exc.write_status == "not_sent":
                _note_detail("rpc_not_sent")
                return "retry_later", False
            self._last_clipboard_paste_mono = time.monotonic()
            self.async_clipboard_restore_sec = MACOS_CLIP_RESTORE_DELAY_SEC
            _note_detail("rpc_partial_timeout")
            return "aborted", True
        except BrokenPipeError:
            _note_detail("rpc_failed")
            return "aborted", False
        except OperationCancelled:
            if int(getattr(self._rpc_tls, "last_sent_shim_id", 0) or 0) > 0:
                self._last_clipboard_paste_mono = time.monotonic()
                self.async_clipboard_restore_sec = MACOS_CLIP_RESTORE_DELAY_SEC
                _note_detail("rpc_failed")
                return "aborted", True
            _note_detail("pre_commit_aborted")
            return "aborted", False
        except Exception:
            self._last_clipboard_paste_mono = time.monotonic()
            self.async_clipboard_restore_sec = MACOS_CLIP_RESTORE_DELAY_SEC
            _note_detail("rpc_failed")
            return "aborted", True

        if res is None:
            self._last_clipboard_paste_mono = time.monotonic()
            self.async_clipboard_restore_sec = MACOS_CLIP_RESTORE_DELAY_SEC
            _note_detail("rpc_partial_timeout")
            return "aborted", True
        if not isinstance(res, dict):
            self._last_clipboard_paste_mono = time.monotonic()
            self.async_clipboard_restore_sec = MACOS_CLIP_RESTORE_DELAY_SEC
            _note_detail("rpc_failed")
            return "aborted", True
        if res.get("ok") is False or "error" in res:
            _note_detail("shim_error")
            return "aborted", False
        if res.get("ok") is not True:
            self._last_clipboard_paste_mono = time.monotonic()
            self.async_clipboard_restore_sec = MACOS_CLIP_RESTORE_DELAY_SEC
            _note_detail("rpc_failed")
            return "aborted", True

        consumed = parse_consumed_fallback_ids(res.get("consumed_fallback_ids"))
        if consumed and on_consumed_fallback_ids is not None:
            try:
                on_consumed_fallback_ids(consumed)
            except Exception:
                pass
        if bool(res.get("posted")):
            self._last_clipboard_paste_mono = time.monotonic()
            self.async_clipboard_restore_sec = MACOS_CLIP_RESTORE_DELAY_SEC
            if bool(res.get("clipboard")):
                return "pasted", True
            _note_detail("shim_error")
            return "aborted", True

        reason = str(res.get("reason") or "aborted")
        if reason == "paste_shortcut_activity":
            if eff_fb_id > 0 and eff_fb_id in consumed:
                _note_detail("consumed_fallback")
                return "aborted", False
            _note_detail("paste_shortcut_activity")
            return "retry_later", False
        if reason == "unrestorable_snapshot":
            _note_detail("unrestorable_snapshot")
            return "retry_backoff", False
        if reason in (
            "focus_changed",
            "input_held",
            "key_held",
            "key_activity",
            "mouse_activity",
            "clipboard_changed",
            "restore_pending",
            "paste_deadline_exceeded",
        ):
            _note_detail(reason)
            return "retry_later", False
        if reason in (
            "multi_instance",
            "accessibility_denied",
            "key_count_unavailable",
            "cgevent_failed",
            "clipboard_failed",
        ):
            _note_detail(reason)
            return "aborted", False
        _note_detail("shim_rejected")
        return "aborted", False

    def deferred_paste_deliver(
        self, text: str, origin_win: ForegroundWindow, **kw: Any
    ) -> tuple[str, bool]:
        if (
            kw.get("desktop_session_anchor") is not None
            or (origin_win.bundle_id or "").strip().lower() == GROKBOT_BUNDLE_ID
        ):
            return self.deferred_paste_clipboard(text, origin_win, **kw)
        return self.deferred_paste_direct(text, origin_win, **kw), False
