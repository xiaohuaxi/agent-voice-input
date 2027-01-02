"""Environment-aware HUD language resolution and bilingual status copy (single source of truth)."""
from __future__ import annotations

import array
from dataclasses import dataclass
import math
import os
import re
import sys
from typing import Mapping

from .config import (
    VALID_UI_LANGUAGES,
    VALID_UI_POSITIONS,
    normalize_ui_language,
    normalize_ui_position,
)

POSIX_LOCALE_VARS: tuple[str, ...] = ("LC_ALL", "LC_MESSAGES", "LANG")

_HOTKEY_LABELS: dict[str, tuple[str, str]] = {
    "rcontrol": ("右 Ctrl", "Right Ctrl"),
    "rctrl": ("右 Ctrl", "Right Ctrl"),
    "rightcontrol": ("右 Ctrl", "Right Ctrl"),
    "rightctrl": ("右 Ctrl", "Right Ctrl"),
    "lcontrol": ("左 Ctrl", "Left Ctrl"),
    "lctrl": ("左 Ctrl", "Left Ctrl"),
    "leftcontrol": ("左 Ctrl", "Left Ctrl"),
    "leftctrl": ("左 Ctrl", "Left Ctrl"),
    "control": ("Ctrl", "Ctrl"),
    "ctrl": ("Ctrl", "Ctrl"),
    "ralt": ("右 Alt", "Right Alt"),
    "rightalt": ("右 Alt", "Right Alt"),
    "rmenu": ("右 Alt", "Right Alt"),
    "lalt": ("左 Alt", "Left Alt"),
    "leftalt": ("左 Alt", "Left Alt"),
    "lmenu": ("左 Alt", "Left Alt"),
    "alt": ("Alt", "Alt"),
    "roption": ("右 Option", "Right Option"),
    "rightoption": ("右 Option", "Right Option"),
    "loption": ("左 Option", "Left Option"),
    "leftoption": ("左 Option", "Left Option"),
    "option": ("Option", "Option"),
    "rcommand": ("右 Cmd", "Right Cmd"),
    "rcmd": ("右 Cmd", "Right Cmd"),
    "rightcommand": ("右 Cmd", "Right Cmd"),
    "rightcmd": ("右 Cmd", "Right Cmd"),
    "lcommand": ("左 Cmd", "Left Cmd"),
    "lcmd": ("左 Cmd", "Left Cmd"),
    "leftcommand": ("左 Cmd", "Left Cmd"),
    "leftcmd": ("左 Cmd", "Left Cmd"),
    "command": ("Cmd", "Cmd"),
    "cmd": ("Cmd", "Cmd"),
    "rshift": ("右 Shift", "Right Shift"),
    "rightshift": ("右 Shift", "Right Shift"),
    "lshift": ("左 Shift", "Left Shift"),
    "leftshift": ("左 Shift", "Left Shift"),
    "shift": ("Shift", "Shift"),
    "fn": ("Fn", "Fn"),
    "function": ("Fn", "Fn"),
    "globe": ("Globe", "Globe"),
    "capslock": ("CapsLock", "CapsLock"),
    "scrolllock": ("ScrollLock", "ScrollLock"),
    "pause": ("Pause", "Pause"),
    "insert": ("Insert", "Insert"),
    "space": ("Space", "Space"),
}

INITIAL_SILENCE_ALL_ZERO_HUD_COPY: tuple[str, str] = (
    "! 麦克风无输入信号，请检查静音/设备",
    "! No mic signal — check mute/device",
)
INITIAL_SILENCE_LOW_LEVEL_HUD_COPY: tuple[str, str] = (
    "! 尚未检测到声音，请确认麦克风",
    "! No speech detected yet — check mic",
)

_STATIC_HUD_COPY: dict[str, tuple[str, str]] = {
    "recognizing": ("◐ 语音识别…", "◐ Transcribing…"),
    "processing": ("◐ 语音识别…", "◐ Transcribing…"),
    "refining": ("◈ 整理精修…", "◈ Refining…"),
    "done": ("✓ 已填入", "✓ Inserted"),
    "copied": ("✓ 已复制(窗口已切换)", "✓ Copied (window switched)"),
    "cancelled": ("○ 已取消", "○ Cancelled"),
    "empty": ("○ 未检测到语音", "○ No speech detected"),
    "no_mic": ("✕ 无可用麦克风", "✕ No microphone found"),
    "mic_unavailable": ("! 麦克风暂忙，请再试一次", "! Microphone busy, try again"),
    "queue_full": ("! 待处理队列已满，请稍候", "! Dictation queue full, please wait"),
    "initial_silence": INITIAL_SILENCE_LOW_LEVEL_HUD_COPY,
    "mic_no_stream": ("! 麦克风无音频流，请检查耳机/设备", "! No mic audio stream, check headset"),
    "mic_permission": ("✕ 麦克风权限未开启", "✕ Microphone access denied"),
    "mic_disconnected": ("✕ 麦克风已断开", "✕ Microphone disconnected"),
    "missing_asr_key": ("✕ 未配语音 Key，请配置 .env", "✕ Missing ASR API key"),
    "config_drift": ("✕ 配置已更新，请运行 restart", "✕ Config updated — run restart"),
    "wayland_scope_unsupported": (
        '✕ Wayland 全局快捷键无法校验应用范围，请设 scope="all" 或用 tmux 快捷键',
        '✕ Wayland hotkey cannot check app scope; set scope="all" or use tmux hotkey',
    ),
    "capture_failed": ("✕ 录音失败，请重试", "✕ Recording failed, please retry"),
    "max_duration_warn": (
        "! 即将达最长时长，15s 后自动停止",
        "! Max duration soon — stopping in 15s",
    ),
    "max_duration": (
        "! 已达最长时长，已自动停止录音",
        "! Max duration reached — recording stopped",
    ),
    "audio_recovered": ("! 麦克风短暂中断，已自动恢复", "! Mic briefly interrupted, resumed"),
    "partial_asr": ("! 部分语音未识别，可重试", "! Partial speech missed, retry available"),
    "partial_asr_unsaved": ("! 部分语音未识别", "! Partial speech missed"),
    "partial_asr_copied": ("! 已复制，部分未识别可重试", "! Copied; partial missed, can retry"),
    "partial_asr_copied_unsaved": ("! 已复制，部分语音未识别", "! Copied; partial speech missed"),
    "refiner_fallback": ("⚠ 已贴原文(精修失败)", "⚠ Raw pasted (refiner failed)"),
    "asr_empty_retry": ("! 识别为空，已存录音可重试", "! Empty transcript, audio saved for retry"),
    "asr_empty": ("✕ 识别为空", "✕ Empty transcript"),
    "paste_failed_retry": ("✕ 填入失败，已存录音可重试", "✕ Insert failed, audio saved for retry"),
    "paste_failed": ("✕ 填入失败", "✕ Failed to insert text"),
    "error_retry": ("✕ 识别失败，已存录音可重试", "✕ Transcription failed, audio saved for retry"),
    "error": ("✕ 识别失败", "✕ Transcription failed"),
}

_CONTROL_HUD_STATES: frozenset[str] = frozenset(
    {"", "idle", "hide", "hide_toast", "hide_all"}
)

_MAIN_HUD_STATES: frozenset[str] = frozenset(
    {"recording", "recognizing", "processing", "refining", "done", "copied"}
)

_PERSISTENT_HUD_STATES: frozenset[str] = frozenset(
    {
        *_CONTROL_HUD_STATES,
        "recording",
        "recognizing",
        "processing",
        "refining",
        "initial_silence",
    }
)

CANCELLABLE_HUD_STATES: frozenset[str] = frozenset(
    {"recording", "recognizing", "processing", "refining"}
)

HOLD_CANCEL_HINT_COPY: tuple[str, str] = ("继续按住取消…", "keep holding to cancel…")
TAP_MODE_HINT_COPY: tuple[str, str] = (
    '○ 短按开/停录音（长按请设 trigger_mode="ptt"）',
    '○ Tap to start/stop (set trigger_mode="ptt" to hold)',
)
TOO_SHORT_HUD_COPY: tuple[str, str] = (
    "○ 录音太短，请说完再结束",
    "○ Too short — speak a bit longer",
)
STARTING_MIC_HUD_COPY: tuple[str, str] = (
    "◐ 正在启动麦克风…",
    "◐ Starting microphone…",
)
SINGLE_HOP_HUD_COPY: tuple[str, str] = (
    "◈ 识别精修…",
    "◈ Refining audio…",
)
LONG_DICTATION_COPY_LAST_HINT_MIN_SEC: float = 60.0
LONG_DICTATION_COPY_LAST_HINT_DURATION_MS: int = 4000
DONE_COPY_LAST_HINT_COPY: tuple[str, str] = (
    "✓ 已填入 · 漏贴可运行 copy-last",
    "✓ Inserted · run copy-last if missed",
)

RETRYABLE_FAILURE_HUD_STATES: frozenset[str] = frozenset(
    {
        "error_retry",
        "asr_empty_retry",
        "paste_failed_retry",
        "partial_asr",
        "partial_asr_copied",
    }
)

TERMINAL_FAILURE_HUD_STATES: frozenset[str] = frozenset(
    {
        *RETRYABLE_FAILURE_HUD_STATES,
        "error",
        "asr_empty",
        "paste_failed",
        "partial_asr_unsaved",
        "partial_asr_copied_unsaved",
    }
)

CENTER_HUD_STATES: frozenset[str] = frozenset(
    {
        "no_mic",
        "mic_permission",
        "mic_unavailable",
        "mic_no_stream",
        "queue_full",
        "missing_asr_key",
        "config_drift",
        "wayland_scope_unsupported",
        "capture_failed",
        "mic_disconnected",
        "initial_silence",
        "max_duration_warn",
        "max_duration",
        *TERMINAL_FAILURE_HUD_STATES,
    }
)

HUD_STATE_DURATIONS_MS: dict[str, int] = {
    "done": 900,
    "copied": 5000,
    "cancelled": 1600,
    "empty": 2200,
    "no_mic": 4000,
    "mic_unavailable": 4000,
    "queue_full": 3600,
    "mic_no_stream": 4500,
    "mic_permission": 4500,
    "mic_disconnected": 4500,
    "missing_asr_key": 4500,
    "config_drift": 4500,
    "wayland_scope_unsupported": 4500,
    "capture_failed": 4000,
    "max_duration_warn": 15000,
    "max_duration": 5000,
    "audio_recovered": 2400,
    "partial_asr": 15000,
    "partial_asr_unsaved": 15000,
    "partial_asr_copied": 15000,
    "partial_asr_copied_unsaved": 15000,
    "refiner_fallback": 4000,
    "asr_empty_retry": 15000,
    "asr_empty": 15000,
    "paste_failed_retry": 15000,
    "paste_failed": 15000,
    "error_retry": 15000,
    "error": 15000,
}

DEFAULT_ERROR_HUD_DURATION_MS: int = 2600


def hud_layer_for_state(state: str) -> str:
    """Return HUD layer routing ('control' | 'main' | 'toast') for ``state``."""
    st = (state or "").strip().lower()
    if st in _CONTROL_HUD_STATES:
        return "control"
    if st in _MAIN_HUD_STATES:
        return "main"
    return "toast"


def is_toast_hud_state(state: str) -> bool:
    """Return True when ``state`` renders in the upper toast capsule above the main HUD slot."""
    return hud_layer_for_state(state) == "toast"


def is_center_hud_state(state: str) -> bool:
    """Return True when ``state`` renders as a centered high-salience alert capsule."""
    return (state or "").strip().lower() in CENTER_HUD_STATES


def default_hud_duration_ms(state: str) -> int:
    """Return default auto-hide duration in ms for ``state`` (0 = stay visible until next state)."""
    st = (state or "").strip().lower()
    if st in _PERSISTENT_HUD_STATES:
        return 0
    return HUD_STATE_DURATIONS_MS.get(st, DEFAULT_ERROR_HUD_DURATION_MS)


def is_zh_locale(tag: str | None) -> bool:
    """Return True when ``tag`` is a Chinese BCP-47 / POSIX locale identifier (e.g. zh-CN, zh_TW.UTF-8)."""
    if not tag:
        return False
    t = tag.strip().lower()
    return t == "zh" or t.startswith(("zh-", "zh_", "zh.", "zh@"))


def resolve_ui_language(
    configured: str | None = "auto",
    *,
    env: Mapping[str, str] | None = None,
    win_ui_culture: str | None = None,
) -> str:
    """Resolve effective HUD language ('zh' | 'en')."""
    src_env = os.environ if env is None else env
    if configured is not None and str(configured).strip() != "":
        norm = normalize_ui_language(configured, "ui.language")
        if norm != "auto":
            return norm

    if win_ui_culture is not None:
        return "zh" if is_zh_locale(win_ui_culture) else "en"

    for var_name in POSIX_LOCALE_VARS:
        raw_loc = (src_env.get(var_name) or "").strip()
        if raw_loc:
            return "zh" if is_zh_locale(raw_loc) else "en"
    return "en"


def format_hotkey_label(hotkey: str = "RControl", lang: str = "en") -> str:
    """Return human-friendly hotkey label in Chinese ('zh') or English ('en')."""
    k = (hotkey or "RControl").strip() or "RControl"
    zh = (lang or "en").strip().lower() == "zh"
    low = k.lower()
    if pair := _HOTKEY_LABELS.get(low):
        return pair[0] if zh else pair[1]
    if low.startswith("f") and low[1:].isdigit() and 1 <= (fn := int(low[1:])) <= 24:
        return f"F{fn}"
    if low.startswith("0x") and len(k) > 2:
        return "0x" + k[2:].upper()
    return k


def format_hud_text(
    state: str,
    lang: str = "en",
    *,
    hotkey: str = "RControl",
    trigger_mode: str = "tap_toggle",
) -> str:
    """Format HUD status pill copy in Chinese ('zh') or English ('en')."""
    st = (state or "").strip().lower()
    if st in _CONTROL_HUD_STATES:
        return ""
    zh = (lang or "en").strip().lower() == "zh"
    if st == "recording":
        is_ptt = (trigger_mode or "").strip().lower() in ("ptt", "push_to_talk")
        raw_hk = (hotkey or "").strip()
        if not raw_hk:
            if zh:
                return "● 录音中… (松开快捷键结束)" if is_ptt else "● 录音中… (再按快捷键结束)"
            return (
                "● Listening… (release hotkey to end)"
                if is_ptt
                else "● Listening… (press hotkey to end)"
            )
        hk = format_hotkey_label(raw_hk, "zh" if zh else "en")
        if zh:
            sep = " " if (hk and ord(hk[0]) <= 0x7F) else ""
            return f"● 录音中… ({'松开' if is_ptt else '按'}{sep}{hk} 结束)"
        return f"● Listening… ({'release' if is_ptt else 'press'} {hk} to end)"
    pair = _STATIC_HUD_COPY.get(st, ("✕ 识别失败", "✕ Transcription failed"))
    return pair[0] if zh else pair[1]


def format_copied_hud_text(reason: str = "", lang: str = "en") -> str:
    """Format bilingual HUD copy for clipboard-only fallback reasons without adding new visual states."""
    low = (reason or "").strip().lower()
    zh = (lang or "en").strip().lower() == "zh"
    if "deferred_armed" in low:
        return "✓ 已复制 · 切回自动填入" if zh else "✓ Copied · auto-paste on return"
    if "deferred_unarmed" in low:
        return "✓ 已复制(请手动粘贴)" if zh else "✓ Copied (paste manually)"
    if "session_conflict" in low:
        return "✓ 已复制(会话已切换)" if zh else "✓ Copied (session switched)"
    if "accessibility_denied" in low:
        return "✓ 已复制(需开启辅助功能)" if zh else "✓ Copied (grant Accessibility)"
    if "automation_denied" in low:
        return "✓ 已复制(需开启自动化权限)" if zh else "✓ Copied (grant Automation)"
    if "hotkey_held" in low or "key_held" in low:
        return "✓ 已复制(检测到按键按住)" if zh else "✓ Copied (modifier held)"
    if "manual_paste" in low or "focus_unknown" in low:
        return (
            "✓ 已复制，请按 Ctrl+Shift+V / Ctrl+V 粘贴"
            if zh
            else "✓ Copied — press Ctrl+Shift+V / Ctrl+V to paste"
        )
    if "send_input_failed" in low or "send_input_partial" in low:
        return "✓ 已复制(无法自动粘贴)" if zh else "✓ Copied (manual paste needed)"
    pair = _STATIC_HUD_COPY["copied"]
    return pair[0] if zh else pair[1]


_MISSING_KEY_RE = re.compile(
    r"\bmissing\b[^\n]{0,40}\bapi key\b|\bapi_key_env\b[^\n]{0,60}\bnot set\b"
)
_EXPLICIT_HTTP_STATUS_RE = re.compile(
    r"\b(?:http(?:/[12](?:\.\d)?)?(?:\s+(?:status|error|code))?|status(?:[_\s]?code)?)\s*[:=]?\s*([45]\d{2})(?!\.\d|\s*(?:ms|s|secs?|seconds?|b|bytes?|kb|mb)\b|\d)"
    r"|\(([45]\d{2})\)(?=\s*[:\-,]|$)"
    r"|\[([45]\d{2})\]"
    r"|\b(401)\s+unauthorized\b"
    r"|\b(402)\s+payment\s+required\b"
    r"|\b(403)\s+forbidden\b"
    r"|\b(404)\s+not\s+found\b"
    r"|\b(429)\s+too\s+many\s+requests\b"
)
_DEADLINE_EXCEEDED_RE = re.compile(
    r"\bexceeded\b[^\n]{0,30}\bdeadline\b|\bdeadline\b[^\n]{0,20}\bexceeded\b"
)


def extract_http_status_code(text: str) -> int | None:
    """Extract the first explicit 4xx/5xx HTTP status code in HTTP/status context, or None."""
    m = _EXPLICIT_HTTP_STATUS_RE.search((text or "").lower())
    return int(m.group(m.lastindex or 0)) if m is not None else None

_EXPLICIT_BILLING_TOKENS: tuple[str, ...] = (
    "payment_required",
    "payment required",
    "insufficient_quota",
    "insufficient quota",
    "insufficient_balance",
    "insufficient balance",
    "insufficient_credits",
    "insufficient credits",
    "insufficient credit",
    "insufficient funds",
    "out of credits",
    "credit balance is too low",
    "credit balance too low",
    "credit balance is low",
    "credit balance is zero",
    "credit balance exhausted",
    "credit balance has been exhausted",
    "low credit balance",
    "zero credit balance",
    "no credit balance",
    "arrearage",
)

_REFINER_FALLBACK_COPY: dict[str, tuple[str, str]] = {
    "missing_cli": ("缺少本地 CLI", "CLI not found"),
    "upgrade": ("需升级 agy CLI", "upgrade agy CLI"),
    "auth": ("精修鉴权失败", "refiner auth error"),
    "billing": ("精修余额不足", "refiner balance low"),
    "quota": ("精修额度/限流", "refiner quota/limit"),
    "model": ("精修模型不可用", "refiner model error"),
    "timeout": ("精修超时", "refiner timeout"),
}

_ASR_ERROR_COPY: dict[str, tuple[str, str]] = {
    "missing_ffmpeg": ("缺少 ffmpeg", "ffmpeg not found"),
    "missing_cli": ("缺少本地 CLI", "CLI not found"),
    "upgrade": ("需升级 agy CLI", "upgrade agy CLI"),
    "missing_key": ("未配语音 Key", "missing ASR key"),
    "auth": ("语音鉴权失败", "ASR auth failed"),
    "billing": ("语音余额不足", "ASR balance low"),
    "quota": ("语音额度/限流", "ASR quota/rate limit"),
    "model": ("语音模型不可用", "ASR model unavailable"),
    "timeout": ("语音网络超时", "ASR network timeout"),
}


def _classify_upstream_error(text: str) -> str:
    """Classify an upstream/local error string into a bounded safe category."""
    low = (text or "").strip().lower()
    if not low:
        return "unknown"
    if "ffmpeg binary not found" in low:
        return "missing_ffmpeg"
    if "cli not found" in low:
        return "missing_cli"
    if "agy cli version is too old" in low or "upgrade to agy >=" in low:
        return "upgrade"
    if _MISSING_KEY_RE.search(low):
        return "missing_key"
    if "subscription_sharing_usage_limit_exceeded" in low:
        return "quota"
    http_code = extract_http_status_code(low)
    if http_code in (401, 403):
        return "auth"
    if http_code == 402:
        return "billing"
    if http_code == 429:
        if any(
            tok in low
            for tok in (
                "http 429 (rate_limited)",
                "http 429 rate_limited",
                "http 429 (quota_exceeded)",
                "http 429 quota_exceeded",
            )
        ):
            return "quota"
        if any(tok in low for tok in _EXPLICIT_BILLING_TOKENS):
            return "billing"
        return "quota"
    if any(
        tok in low
        for tok in (
            "unknown agy model ",
            "unknown agy audio model ",
            "unsupported agy audio model ",
            "agy default audio models ",
            "unknown codex-cli model ",
            "unknown codex-cli audio model ",
        )
    ):
        return "model"
    if any(
        tok in low
        for tok in (
            "unauthorized",
            "invalid api key",
            "invalid_api_key",
            "authentication",
            "permission denied",
            "expired",
            "forbidden",
            "not signed in",
            "not logged in",
            "is not configured",
            "signed out",
            "logged out",
            "sign in again",
            "re-login",
            "requires a chatgpt subscription",
            "rather than chatgpt subscription",
            "not a chatgpt subscription",
            "missing_scope",
            "missing direct scope",
            "required scope",
            "chatgpt.tokens.use.direct",
            "auth permissions",
            "too open",
            "auth directory",
            "chatgpt.json",
            "auth file corrupted",
            "missing both access_token and refresh_token",
            "residual tokens",
            "active_profile",
            "unsupported store version",
            "invalid status value",
            "account_switched",
            "switched to a different chatgpt account",
            "missing account identity",
            "rejected access token",
            "id token",
        )
    ):
        return "auth"
    if any(
        tok in low
        for tok in (
            *_EXPLICIT_BILLING_TOKENS,
            "billing",
            "balance",
            "credit",
        )
    ):
        return "billing"
    if any(
        tok in low
        for tok in (
            "quota",
            "usage limit",
            "usage_limit",
            "usagelimit",
            "insufficient",
            "rate limit",
            "rate_limit",
            "too many requests",
        )
    ):
        return "quota"
    if http_code == 404 or any(
        tok in low
        for tok in (
            "not found",
            "model_not_found",
            "model_not_supported",
            "invalid_model",
            "invalid model",
            "model_not_allowed",
            "unsupported model",
            "does not exist",
            "no such model",
            "unknown model",
            "unknown agy model",
            "unknown agy audio model",
            "unsupported agy audio model",
            "agy default audio models",
            "unknown codex-cli model",
            "unknown codex-cli audio model",
            "codex-cli default models",
            "does not accept effort",
            "does not support audio input",
            "no audio-capable models",
            "no_audio_model",
            "multiple audio-capable models without a unique default",
            "codex-cli rejected audio input",
        )
    ):
        return "model"
    if _DEADLINE_EXCEEDED_RE.search(low) or any(
        tok in low
        for tok in (
            "timeout",
            "timed out",
            "connection",
            "network",
            "unreachable",
            "dns",
            "reset by peer",
        )
    ):
        return "timeout"
    return "unknown"


def format_refiner_fallback_hud_text(
    warning: str = "",
    *,
    copied_only: bool = False,
    lang: str = "en",
) -> str:
    """Format bilingual non-blocking HUD warning copy when Stage 2 refiner falls back to Stage 1 text."""
    zh = (lang or "en").strip().lower() == "zh"
    kind = _classify_upstream_error(warning)
    reason_zh, reason_en = _REFINER_FALLBACK_COPY.get(kind, ("精修失败", "refiner failed"))
    if zh:
        prefix = "⚠ 已复制原文" if copied_only else "⚠ 已贴原文"
        return f"{prefix}({reason_zh})"
    prefix = "⚠ Raw copied" if copied_only else "⚠ Raw pasted"
    return f"{prefix} ({reason_en})"


def format_asr_error_hud_text(
    err_text: str = "",
    *,
    saved_for_retry: bool = False,
    lang: str = "en",
) -> str:
    """Format fixed redacted bilingual HUD copy for Stage 1 ASR or capture errors (never echoes raw error text)."""
    zh = (lang or "en").strip().lower() == "zh"
    kind = _classify_upstream_error(err_text)
    reason_zh, reason_en = _ASR_ERROR_COPY.get(kind, ("识别失败", "Transcription failed"))
    if zh:
        suffix = "，已存录音可重试" if saved_for_retry else ""
        return f"✕ {reason_zh}{suffix}"
    suffix = ", audio saved for retry" if saved_for_retry else ""
    return f"✕ {reason_en}{suffix}"


def format_bg_count_badge(bg_count: int) -> str:
    """Return compact background in-flight count badge (e.g. '+1', '+2') or '' when zero."""
    n = int(bg_count)
    return f"+{n}" if n > 0 else ""


def format_recording_duration(elapsed_sec: int | float) -> str:
    """Format recording elapsed seconds as '0s'..'59s' (< 60s) or '1m 00s' (>= 60s)."""
    sec = max(0, int(elapsed_sec))
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    return f"{m}m {s:02d}s"


CENTER_COUNTDOWN_WARN_SEC: int = 15


def recording_countdown_warn_sec(max_duration_sec: float) -> int:
    """Return bottom-pill dynamic countdown threshold in seconds before ``max_duration_sec`` (`0` when disabled)."""
    if not math.isfinite(max_duration_sec) or max_duration_sec <= 0:
        return 0
    if max_duration_sec >= 45:
        return 15
    return max(1, min(10, int(max_duration_sec // 3) or 1))


def center_countdown_warn_sec(max_duration_sec: float) -> int:
    """Return fixed centered countdown alert threshold (`15` when ``max_duration_sec > 15``, else `0`)."""
    if not math.isfinite(max_duration_sec) or max_duration_sec <= float(CENTER_COUNTDOWN_WARN_SEC):
        return 0
    return CENTER_COUNTDOWN_WARN_SEC


def format_countdown_hint(remain_sec: int, lang: str = "en") -> str:
    """Format countdown bracket hint near maximum recording duration."""
    r = max(0, int(remain_sec))
    if (lang or "en").strip().lower() == "zh":
        return f"({r}s 后自动完成)"
    return f"(auto-finish in {r}s)"


def format_max_duration_warn_hud_text(remain_sec: int, lang: str = "en") -> str:
    """Format bilingual centered countdown warning copy near maximum recording duration."""
    r = max(1, int(remain_sec))
    if (lang or "en").strip().lower() == "zh":
        return f"! 即将达最长时长，{r}s 后自动停止"
    return f"! Max duration soon — stopping in {r}s"


def format_hold_cancel_hint(lang: str = "en") -> str:
    """Format hold-to-cancel preview hint copy in Chinese ('zh') or English ('en')."""
    return (
        HOLD_CANCEL_HINT_COPY[0]
        if (lang or "en").strip().lower() == "zh"
        else HOLD_CANCEL_HINT_COPY[1]
    )


def format_tap_mode_hint_hud_text(lang: str = "en") -> str:
    """Format gentle bilingual HUD hint when holding the hotkey while idle in tap_toggle mode."""
    return (
        TAP_MODE_HINT_COPY[0]
        if (lang or "en").strip().lower() == "zh"
        else TAP_MODE_HINT_COPY[1]
    )


def format_too_short_hud_text(lang: str = "en") -> str:
    """Format bilingual HUD copy for recordings rejected as too short (< 0.3s)."""
    return (
        TOO_SHORT_HUD_COPY[0]
        if (lang or "en").strip().lower() == "zh"
        else TOO_SHORT_HUD_COPY[1]
    )


def format_starting_mic_hud_text(lang: str = "en") -> str:
    """Format bilingual HUD copy shown when microphone startup exceeds the transition delay."""
    return (
        STARTING_MIC_HUD_COPY[0]
        if (lang or "en").strip().lower() == "zh"
        else STARTING_MIC_HUD_COPY[1]
    )


def format_single_hop_hud_text(lang: str = "en") -> str:
    """Format bilingual HUD copy for single-hop audio refinement (reuses the 'refining' pill)."""
    return SINGLE_HOP_HUD_COPY[0] if is_zh_locale(lang) else SINGLE_HOP_HUD_COPY[1]


def format_initial_silence_hud_text(reason: str = "low_level", lang: str = "en") -> str:
    """Format bilingual toast copy for initial recording silence alerts ('all_zero' | 'low_level')."""
    zh = (lang or "en").strip().lower() == "zh"
    if (reason or "").strip().lower() == "all_zero":
        return (
            INITIAL_SILENCE_ALL_ZERO_HUD_COPY[0]
            if zh
            else INITIAL_SILENCE_ALL_ZERO_HUD_COPY[1]
        )
    return (
        INITIAL_SILENCE_LOW_LEVEL_HUD_COPY[0]
        if zh
        else INITIAL_SILENCE_LOW_LEVEL_HUD_COPY[1]
    )


def format_config_drift_hud_text(
    *,
    saved_for_retry: bool = False,
    lang: str = "en",
) -> str:
    """Format fixed bilingual HUD copy prompting a restart when config/.env drifted."""
    zh = (lang or "en").strip().lower() == "zh"
    if zh:
        return (
            "✕ 配置已更新，请运行 restart（已存录音可重试）"
            if saved_for_retry
            else "✕ 配置已更新，请运行 restart"
        )
    return (
        "✕ Config updated — run restart (audio saved)"
        if saved_for_retry
        else "✕ Config updated — run restart"
    )


def format_deferred_pasted_hud_text(lang: str = "en") -> str:
    """Format short bilingual toast copy when deferred auto-paste succeeds."""
    return "✓ 已自动填入" if (lang or "en").strip().lower() == "zh" else "✓ Auto-pasted"


def format_done_copy_last_hint_hud_text(lang: str = "en") -> str:
    """Format one-shot bilingual 'done' HUD copy hinting at ``copy-last`` after a long simulated paste."""
    return (
        DONE_COPY_LAST_HINT_COPY[0]
        if (lang or "en").strip().lower() == "zh"
        else DONE_COPY_LAST_HINT_COPY[1]
    )


def format_missing_asr_key_hud_text(lang: str = "en") -> str:
    """Format fixed bilingual HUD copy when starting hotkey dictation without a Stage 1 ASR key."""
    return (
        "✕ 未配语音 Key，请配置 .env"
        if (lang or "en").strip().lower() == "zh"
        else "✕ Missing ASR API key"
    )


def pcm16le_rms_level(pcm_bytes: bytes | bytearray | memoryview) -> float:
    """Compute normalized visual audio level in [0.0, 1.0] from 16-bit signed LE PCM bytes."""
    even_n = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if even_n < 2:
        return 0.0
    samples = array.array("h")
    samples.frombytes(pcm_bytes[:even_n])
    if sys.byteorder != "little":
        samples.byteswap()
    rms = math.sqrt(sum(x * x for x in samples) / len(samples)) / 32768.0
    if rms <= 1e-5:
        return 0.0
    db = 20.0 * math.log10(rms)
    if db <= -48.0:
        return 0.0
    if db >= -14.0:
        return 1.0
    return (db + 48.0) / 34.0


HudCall = tuple[str, str, int, str | None, bool | None, bool | None, int]


@dataclass(frozen=True, slots=True)
class MainHudState:
    """Desired or last-emitted persistent main-layer HUD state."""

    state: str = ""
    text: str = ""
    bg_count: int = 0
    layer: str | None = None

    @property
    def visible(self) -> bool:
        return bool(self.state)


def derive_main_hud(
    *,
    capture_phase: str = "idle",
    capture_silent: bool = False,
    startup_hud_shown: bool = False,
    startup_text: str = "",
    visible_bg_stage: str = "",
    visible_bg_count: int = 0,
    single_hop_hud_text: str = "",
) -> MainHudState:
    """Purely derive the desired main-layer HUD from a locked daemon state snapshot."""
    phase = (capture_phase or "idle").strip().lower()
    bg_stage = (visible_bg_stage or "").strip().lower()
    bg_cnt = max(0, int(visible_bg_count))
    if not capture_silent:
        if phase == "live":
            return MainHudState(state="recording", bg_count=bg_cnt)
        if phase == "starting" and startup_hud_shown:
            return MainHudState(state="processing", text=startup_text, layer="main")
        if phase == "stopping":
            eff_stage = bg_stage or "recognizing"
            if single_hop_hud_text and eff_stage == "recognizing":
                return MainHudState(state="refining", text=single_hop_hud_text)
            return MainHudState(state=eff_stage)
    if bg_stage:
        if single_hop_hud_text and bg_stage == "recognizing":
            return MainHudState(state="refining", text=single_hop_hud_text)
        return MainHudState(state=bg_stage)
    return MainHudState()


def plan_main_hud_transition(
    prev: MainHudState,
    desired: MainHudState,
    *,
    rec_active: bool = False,
    clear_toast_on_main_enter: bool = False,
    event_state: str = "",
    event_text: str = "",
    event_duration_ms: int = 0,
    event_silent: bool = False,
) -> tuple[list[HudCall], MainHudState]:
    """Compute minimal diff HUD calls and next main HUD state for ``prev`` -> ``desired`` + optional event."""
    calls: list[HudCall] = []
    ev = (event_state or "").strip().lower()

    if event_silent or not ev:
        if desired == prev:
            return calls, prev
        if desired.visible:
            if desired.state == "recording" and prev.state == "recording":
                clr_t: bool | None = False
            elif clear_toast_on_main_enter:
                clr_t = True
            else:
                clr_t = None
            calls.append(
                (desired.state, desired.text, 0, desired.layer, None, clr_t, desired.bg_count)
            )
            return calls, desired
        if prev.visible:
            calls.append(
                ("hide", "", 0, None, None, True if clear_toast_on_main_enter else None, 0)
            )
        return calls, MainHudState()

    ev_is_toast = is_toast_hud_state(ev)
    if desired.visible:
        if desired != prev:
            if desired.state == "recording" and prev.state == "recording":
                clr_t = False
            elif clear_toast_on_main_enter:
                clr_t = True
            else:
                clr_t = None
            calls.append(
                (desired.state, desired.text, 0, desired.layer, None, clr_t, desired.bg_count)
            )
        if ev == "copied":
            calls.append(("copied", event_text, event_duration_ms, "toast", False, None, 0))
        elif ev_is_toast:
            calls.append((ev, event_text, event_duration_ms, None, False, None, 0))
        return calls, desired

    if rec_active:
        if ev == "copied":
            calls.append(("copied", event_text, event_duration_ms, "toast", True, None, 0))
        elif ev_is_toast:
            calls.append((ev, event_text, event_duration_ms, None, True, None, 0))
        elif prev.visible:
            calls.append(("hide", "", 0, None, None, None, 0))
        return calls, MainHudState()

    calls.append(
        (
            ev,
            event_text,
            event_duration_ms,
            None,
            True if ev_is_toast else None,
            None,
            0,
        )
    )
    return calls, MainHudState()


__all__ = [
    "CANCELLABLE_HUD_STATES",
    "CENTER_COUNTDOWN_WARN_SEC",
    "CENTER_HUD_STATES",
    "DEFAULT_ERROR_HUD_DURATION_MS",
    "DONE_COPY_LAST_HINT_COPY",
    "HOLD_CANCEL_HINT_COPY",
    "HUD_STATE_DURATIONS_MS",
    "INITIAL_SILENCE_ALL_ZERO_HUD_COPY",
    "INITIAL_SILENCE_LOW_LEVEL_HUD_COPY",
    "LONG_DICTATION_COPY_LAST_HINT_DURATION_MS",
    "LONG_DICTATION_COPY_LAST_HINT_MIN_SEC",
    "HudCall",
    "MainHudState",
    "POSIX_LOCALE_VARS",
    "RETRYABLE_FAILURE_HUD_STATES",
    "SINGLE_HOP_HUD_COPY",
    "STARTING_MIC_HUD_COPY",
    "TAP_MODE_HINT_COPY",
    "TERMINAL_FAILURE_HUD_STATES",
    "TOO_SHORT_HUD_COPY",
    "VALID_UI_LANGUAGES",
    "VALID_UI_POSITIONS",
    "center_countdown_warn_sec",
    "default_hud_duration_ms",
    "derive_main_hud",
    "format_asr_error_hud_text",
    "format_bg_count_badge",
    "format_config_drift_hud_text",
    "format_copied_hud_text",
    "format_countdown_hint",
    "format_deferred_pasted_hud_text",
    "format_done_copy_last_hint_hud_text",
    "format_hold_cancel_hint",
    "format_hotkey_label",
    "format_hud_text",
    "format_initial_silence_hud_text",
    "format_max_duration_warn_hud_text",
    "format_missing_asr_key_hud_text",
    "format_recording_duration",
    "format_refiner_fallback_hud_text",
    "format_single_hop_hud_text",
    "format_starting_mic_hud_text",
    "format_tap_mode_hint_hud_text",
    "format_too_short_hud_text",
    "hud_layer_for_state",
    "is_center_hud_state",
    "is_toast_hud_state",
    "is_zh_locale",
    "normalize_ui_language",
    "normalize_ui_position",
    "pcm16le_rms_level",
    "plan_main_hud_transition",
    "recording_countdown_warn_sec",
    "resolve_ui_language",
]
