"""Configuration loading, credential resolution, and secret redaction for agent-voice-input.

Pure Python 3.10+ standard library implementation (no third-party dependencies).
Uses vendored ``py_zerokit.toml`` (tomli 2.4.1) via ``config_toml.loads`` across all Python 3.10+ runtimes.
"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import sys
from typing import Any, Callable, Iterable, Mapping, Sequence
import urllib.parse

from . import _os_compat, local_cli
from .config_toml import TomlParseError, _INT_RE, loads as _loads_toml


class ConfigError(ValueError):
    """Raised when configuration syntax or values are invalid."""

    def __init__(
        self,
        message: str,
        *,
        source_kind: str = "",
        source_path: str = "",
    ) -> None:
        super().__init__(message)
        self.source_kind = source_kind
        self.source_path = source_path


UTTERANCE_ID_RE = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{4}$")


def format_local_iso_ts(ts: float | None = None) -> str:
    """Format an epoch timestamp (or now) as a local-timezone ISO-8601 string (e.g. 2026-11-27T17:45:02+08:00)."""
    dt = (
        datetime.datetime.fromtimestamp(float(ts), tz=datetime.timezone.utc).astimezone()
        if ts is not None
        else datetime.datetime.now().astimezone()
    )
    return dt.isoformat(timespec="seconds")


def parse_diag_ts(val: Any) -> float | None:
    """Parse either an ISO-8601 timestamp string or legacy numeric epoch into a float Unix timestamp."""
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        fval = float(val)
        return fval if (math.isfinite(fval) and fval > 0.0) else None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            iso = (s[:-1] + "+00:00") if s.endswith(("Z", "z")) else s
            dt = datetime.datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.astimezone()
            ts_val = dt.timestamp()
            return ts_val if (math.isfinite(ts_val) and ts_val > 0.0) else None
        except ValueError:
            return None
    return None


def generate_utterance_id(now_ts: float | None = None) -> str:
    """Generate a compact local-time utterance ID: ``YYYYMMDD-HHMMSS-<4 lowercase hex>``."""
    dt = (
        datetime.datetime.fromtimestamp(float(now_ts), tz=datetime.timezone.utc).astimezone()
        if now_ts is not None
        else datetime.datetime.now().astimezone()
    )
    return f"{dt.strftime('%Y%m%d-%H%M%S')}-{os.urandom(2).hex()}"


VALID_TRIGGER_MODES = frozenset({"tap_toggle", "ptt"})
VALID_HOTKEY_SCOPES = frozenset({"all", "coding", "terminals"})
VALID_UI_LANGUAGES = frozenset({"auto", "zh", "en"})
VALID_UI_POSITIONS = frozenset({"bottom", "top"})
VALID_WSL_SOURCES = frozenset({"auto", "pulse", "wasapi"})
VALID_SILENCE_TRIM = frozenset({"off", "conservative", "balanced"})
MAX_EXTRA_INSTRUCTIONS_ITEMS: int = 20
MAX_EXTRA_INSTRUCTIONS_CHARS: int = 2000
_EXTRA_INSTR_BULLET_RE = re.compile(r"^(?:[-*•]\s+)+")
VALID_ASR_PROVIDERS = frozenset(
    {
        "auto",
        "agy",
        "codex-cli",
        "dashscope",
        "doubao",
        "openrouter",
        "gemini",
        "openai",
        "deepseek",
        "groq",
        "siliconflow",
        "openai-compatible",
    }
)
ASR_PROVIDER_ALIASES: dict[str, str] = {
    "volcengine": "doubao",
    "volc": "doubao",
    "bailian": "dashscope",
}
VALID_ASR_APIS = frozenset({"auto", "audio-transcriptions", "chat-completions"})
VALID_DOUBAO_MODES = frozenset({"auto", "flash", "submit"})
VALID_REFINER_PROVIDERS = frozenset(
    {
        "auto",
        "chatgpt",
        "codex-cli",
        "agy",
        "deepseek",
        "dashscope",
        "volcengine",
        "openrouter",
        "gemini",
        "openai",
        "groq",
        "siliconflow",
        "openai-compatible",
        "off",
    }
)
REFINER_PROVIDER_ALIASES: dict[str, str] = {
    "codex": "chatgpt",
    "doubao": "volcengine",
    "volc": "volcengine",
    "ark": "volcengine",
    "bailian": "dashscope",
}
VALID_REFINER_APIS = frozenset({"auto", "chat-completions", "responses"})
VALID_COLD_START_FALLBACKS = frozenset({"auto", "hotwords", "off"})
VALID_GENERAL_HISTORY_SCOPES = frozenset({"global", "app"})
VALID_GENERAL_HISTORY_PERSIST = frozenset({"always", "on_exit", "off"})
DEFAULT_GENERAL_HISTORY_PERSIST: str = "always"
MIN_GENERAL_HISTORY_MAX_CHARS: int = 1000
MAX_GENERAL_HISTORY_MAX_CHARS: int = 200000
MIN_GENERAL_HISTORY_CHUNK_CHARS: int = 500
DEFAULT_GENERAL_HISTORY_MAX_CHARS: int = 40000
DEFAULT_GENERAL_HISTORY_CHUNK_CHARS: int = 10000
VALID_EFFORTS = frozenset(
    {"default", "none", "minimal", "low", "medium", "high", "xhigh", "max"}
)
VALID_REFINER_EFFORTS = VALID_EFFORTS

ASR_AUTO_PRIORITY: tuple[str, ...] = (
    "openrouter",
    "dashscope",
    "doubao",
    "deepseek",
    "openai",
    "gemini",
    "groq",
    "siliconflow",
)

# Deliberate exclusion: "agy" is NOT in REFINER_AUTO_PRIORITY (or auto selection).
# Unlike ChatGPT OAuth (whose local auth/chatgpt.json is read purely offline and
# strictly scoped to subscription quota), `agy` stores credentials in the OS keyring
# (macOS Keychain / Linux Secret Service / Windows Credential Manager) and also
# supports pay-as-you-go modes (GCP pay-as-you-go, `useG1Credits`, or
# `modelProvider="gemini"` + `GEMINI_API_KEY`). Without spawning a resident `agy acp`
# subprocess, its login and billing state cannot be verified offline, so
# auto-selecting it risks startup failures or unintended billing. Re-evaluate only
# if `agy` exposes a stable, zero-subprocess offline auth/billing contract.
REFINER_AUTO_PRIORITY: tuple[str, ...] = (
    "openrouter",
    "deepseek",
    "dashscope",
    "gemini",
    "volcengine",
    "openai",
    "groq",
    "siliconflow",
)

DEFAULT_ASR_MODELS: dict[str, str] = {
    "agy": "gemini-helium",
    "codex-cli": "gpt-6.3-astra",
    "dashscope": "qwen3-asr-flash",
    "doubao": "bigmodel",
    "openrouter": "microsoft/mai-transcribe-2.5",
    "gemini": "gemini-3.7-flash",
    "openai": "gpt-transcribe",
    "deepseek": "deepseek-asr",
    "groq": "whisper-large-v3-turbo",
    "siliconflow": "FunAudioLLM/SenseVoiceSmall",
    "openai-compatible": "gpt-4o-mini-transcribe",
}

DEFAULT_REFINER_MODELS: dict[str, str] = {
    "chatgpt": "gpt-6.1-terra",
    "codex-cli": "gpt-6.1-terra",
    "agy": "gemini-4-hydrogen",
    "deepseek": "deepseek-flash",
    "dashscope": "qwen3.8-flash",
    "volcengine": "doubao-seed-2-0-mini-260428",
    "openrouter": "google/gemini-3.8-flash",
    "gemini": "gemini-3.7-flash",
    "openai": "gpt-6.1-terra",
    "groq": "llama-3.3-70b-versatile",
    "siliconflow": "Qwen/Qwen2.5-7B-Instruct",
}

DEFAULT_ASR_EFFORTS: dict[str, str] = {
    "agy": "low",
    "codex-cli": "low",
}

_AGY_AUDIO_FORBIDDEN_MODEL_TOKENS: frozenset[str] = frozenset(
    {"claude", "opus", "sonnet", "orchestrator"}
)
_AGY_AUDIO_MODEL_WORD_RE = re.compile(r"[a-z]+")


def is_allowed_agy_audio_model(model: str) -> bool:
    """Return True iff an explicit ``asr.model`` for ``agy`` is an allowed Gemini model."""
    low = (model or "").strip().lower()
    if not low:
        return True
    if any(tok in _AGY_AUDIO_FORBIDDEN_MODEL_TOKENS for tok in _AGY_AUDIO_MODEL_WORD_RE.findall(low)):
        return False
    return low.startswith("gemini-")

# Single source of truth for `asr.provider = "codex-cli"` ChatGPT subscription quota estimates
# (2026-12 benchmark baseline: reused thread cache, mean 18s utterance; ~4.4x higher without reuse).
CODEX_CLI_AUDIO_QUOTA_ESTIMATE: dict[str, Any] = {
    "billing": "chatgpt_subscription",
    "estimated": True,
    "basis_daily_minutes": 60,
    "mean_utterance_sec": 18,
    "thread_reuse_assumed": True,
    "no_reuse_multiplier": 4.4,
    "weekly_share_pct_by_plan": {
        "prolite": 13,
        "plus": 60,
    },
    "weekly_share_pct_by_daily_minutes": {
        15: {"prolite": 3, "plus": 16},
        60: {"prolite": 13, "plus": 60},
        180: {"prolite": 38, "plus": 180},
    },
    "recommended_heavy_asr": {
        "provider": "openrouter",
        "model": "microsoft/mai-transcribe-2.5",
    },
}


def build_codex_cli_audio_quota_estimate(plan_type: str = "") -> dict[str, Any]:
    """Return a fresh JSON-safe ``quota_estimate`` dict for ``asr.provider='codex-cli'``."""
    return {
        "billing": CODEX_CLI_AUDIO_QUOTA_ESTIMATE["billing"],
        "plan_type": (plan_type or "").strip().lower(),
        "estimated": bool(CODEX_CLI_AUDIO_QUOTA_ESTIMATE["estimated"]),
        "basis_daily_minutes": int(CODEX_CLI_AUDIO_QUOTA_ESTIMATE["basis_daily_minutes"]),
        "mean_utterance_sec": int(CODEX_CLI_AUDIO_QUOTA_ESTIMATE["mean_utterance_sec"]),
        "thread_reuse_assumed": bool(CODEX_CLI_AUDIO_QUOTA_ESTIMATE["thread_reuse_assumed"]),
        "weekly_share_pct_by_plan": dict(
            CODEX_CLI_AUDIO_QUOTA_ESTIMATE["weekly_share_pct_by_plan"]
        ),
        "recommended_heavy_asr": dict(
            CODEX_CLI_AUDIO_QUOTA_ESTIMATE["recommended_heavy_asr"]
        ),
    }


def format_codex_cli_audio_quota_notice(
    quota_estimate: Mapping[str, Any] | None = None,
) -> str:
    """Format the single-line ChatGPT subscription quota estimate for ``codex-cli`` audio single-hop."""
    est = (
        quota_estimate
        if isinstance(quota_estimate, Mapping)
        else CODEX_CLI_AUDIO_QUOTA_ESTIMATE
    )
    by_plan = (
        est.get("weekly_share_pct_by_plan")
        if isinstance(est.get("weekly_share_pct_by_plan"), Mapping)
        else CODEX_CLI_AUDIO_QUOTA_ESTIMATE["weekly_share_pct_by_plan"]
    )
    by_daily = CODEX_CLI_AUDIO_QUOTA_ESTIMATE["weekly_share_pct_by_daily_minutes"]
    prolite_1h = int(by_plan.get("prolite") or 13)
    plus_1h = int(by_plan.get("plus") or 60)
    prolite_3h = int(by_daily[180]["prolite"])
    plus_3h = int(by_daily[180]["plus"])
    rec = (
        est.get("recommended_heavy_asr")
        if isinstance(est.get("recommended_heavy_asr"), Mapping)
        else CODEX_CLI_AUDIO_QUOTA_ESTIMATE["recommended_heavy_asr"]
    )
    rec_prov = str(rec.get("provider") or "openrouter")
    rec_model = str(rec.get("model") or "microsoft/mai-transcribe-2.5")
    return (
        f"codex-cli audio uses ChatGPT subscription quota (reused-cache estimate: "
        f"1h/day ~{prolite_1h}% ProLite / ~{plus_1h}%+ Plus weekly; "
        f"3h/day ~{prolite_3h}% ProLite / ~{plus_3h}%+ Plus; cold switches cost more). "
        f"For Plus or heavy dictation, prefer a dedicated low-cost ASR such as {rec_prov} {rec_model}."
    )

DEFAULT_REFINER_EFFORTS: dict[str, str] = {
    "chatgpt": "low",
    "codex-cli": "low",
    "agy": "low",
    "openai": "low",
    "openrouter": "low",
}

DEFAULT_ASR_BASE_URLS: dict[str, str] = {
    "doubao": "https://openspeech.bytedance.com/api/v3/auc/bigmodel",
    "openrouter": "https://openrouter.ai/api/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
    "openai": "https://api.openai.com/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "groq": "https://api.groq.com/openai/v1",
    "siliconflow": "https://api.siliconflow.cn/v1",
}

DEFAULT_REFINER_BASE_URLS: dict[str, str] = {
    "chatgpt": "https://api.openai.com/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "dashscope": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "volcengine": "https://ark.cn-beijing.volces.com/api/v3",
    "openrouter": "https://openrouter.ai/api/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
    "openai": "https://api.openai.com/v1",
    "groq": "https://api.groq.com/openai/v1",
    "siliconflow": "https://api.siliconflow.cn/v1",
}

OPENAI_DEFAULT_BASE_URL: str = DEFAULT_ASR_BASE_URLS["openai"]
DEEPSEEK_DEFAULT_BASE_URL: str = DEFAULT_ASR_BASE_URLS["deepseek"]
GEMINI_DEFAULT_BASE_URL: str = DEFAULT_ASR_BASE_URLS["gemini"]
DOUBAO_DEFAULT_BASE_URL: str = DEFAULT_ASR_BASE_URLS["doubao"]
OPENROUTER_DEFAULT_BASE_URL: str = DEFAULT_ASR_BASE_URLS["openrouter"]
DASHSCOPE_COMPAT_BASE_URL: str = DEFAULT_REFINER_BASE_URLS["dashscope"]
DASHSCOPE_NATIVE_MULTIMODAL_URL: str = (
    "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation"
)

# Strict credential lookup priority (canonical vendor env var first, legacy aliases second).
# REDLINE: DOUBAO_ASR_API_ID / API_ID_DOUBAO_ASR typos MUST NEVER be added here.
CREDENTIAL_ENV_ORDER: dict[str, tuple[str, ...]] = {
    "dashscope": ("DASHSCOPE_API_KEY", "ALI_API_KEY", "API_KEY_ALI"),
    "deepseek": ("DEEPSEEK_API_KEY", "API_KEY_DEEPSEEK"),
    "doubao_app_id": ("DOUBAO_ASR_APP_ID", "APP_ID_DOUBAO_ASR"),
    "doubao_key": ("DOUBAO_SPEECH_API_KEY", "DOUBAO_ASR_API_KEY", "API_KEY_DOUBAO_ASR"),
    "volcengine": ("ARK_API_KEY", "VOLCENGINE_API_KEY", "HUOSHAN_API_KEY", "API_KEY_HUOSHAN"),
    "openrouter": ("OPENROUTER_API_KEY", "API_KEY_OPENROUTER"),
    "gemini": ("GEMINI_API_KEY", "API_KEY_GEMINI"),
    "openai": ("OPENAI_API_KEY", "API_KEY_OPENAI"),
    "groq": ("GROQ_API_KEY", "API_KEY_GROQ"),
    "siliconflow": ("SILICONFLOW_API_KEY", "API_KEY_SILICONFLOW"),
}

_SENSITIVE_ENV_NAME_RE = re.compile(
    r"(?:^|_)(?:API_KEY|ACCESS_KEY|APP_ID|API_ID|APP_KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|PRIVATE_KEY)(?:$|_)",
    re.IGNORECASE,
)
_NON_SECRET_ENV_NAMES = frozenset(
    {
        "AGENT_VOICE_INPUT_TMUX_HINT",
        "SSH_AUTH_SOCK",
    }
)
_NON_SECRET_ENV_SUFFIXES = (
    "_DIR",
    "_DIRECTORY",
    "_PATH",
    "_FILE",
    "_URL",
    "_ENV",
    "_LIMIT",
    "_COUNT",
    "_MAX",
    "_MIN",
    "_SIZE",
    "_MS",
    "_SEC",
)


_UNSET: Any = object()

_SSH_TARGET_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._@+-]{0,127}$")
_HOST_ALIAS_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,63}$")
_BARE_SSH_BIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
_SSH_CTRL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


def _validate_ssh_bin_str(raw: Any, field_name: str, *, allow_empty: bool = False) -> str:
    s = _as_str(raw, field_name).strip()
    if not s:
        if allow_empty:
            return ""
        raise ConfigError(f"{field_name} must not be empty")
    if _SSH_CTRL_CHAR_RE.search(s):
        raise ConfigError(f"{field_name}: control characters are not allowed")
    if s.startswith("-"):
        raise ConfigError(f"{field_name} must not start with '-': {raw!r}")
    if "/" not in s and "\\" not in s and not s.startswith("~"):
        if not _BARE_SSH_BIN_RE.match(s):
            raise ConfigError(f"{field_name}: invalid executable name {raw!r}")
    return s


@dataclass(frozen=True)
class RemoteHostConfig:
    name: str
    ssh_target: str
    aliases: tuple[str, ...] = ()
    ssh_bin: str = ""
    timeout_ms: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.ssh_target, str) or not _SSH_TARGET_RE.match(self.ssh_target.strip()):
            raise ConfigError(
                f"remote.hosts.ssh_target: invalid SSH target {self.ssh_target!r} "
                "(must match ^[A-Za-z0-9_][A-Za-z0-9._@+-]{0,127}$ and never start with '-')"
            )
        clean_target = self.ssh_target.strip()
        raw_name = (self.name or "").strip().lower().rstrip(".")
        if not raw_name:
            raw_name = clean_target.rsplit("@", 1)[-1].lower().rstrip(".")
        if not _HOST_ALIAS_RE.match(raw_name):
            raise ConfigError(
                f"remote.hosts.name: invalid host identifier {self.name!r} "
                "(must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$)"
            )
        if isinstance(self.aliases, (list, tuple)):
            raw_aliases = self.aliases
        else:
            raise ConfigError("remote.hosts.aliases: expected array of strings")
        norm_aliases: list[str] = []
        for item in raw_aliases:
            if not isinstance(item, str):
                raise ConfigError(f"remote.hosts.aliases: expected string, got {item!r}")
            al = item.strip().lower().rstrip(".")
            if not al:
                continue
            if not _HOST_ALIAS_RE.match(al):
                raise ConfigError(f"remote.hosts.aliases: invalid alias {item!r}")
            if al != raw_name and al not in norm_aliases:
                norm_aliases.append(al)
        clean_bin = _validate_ssh_bin_str(
            self.ssh_bin, "remote.hosts.ssh_bin", allow_empty=True
        )
        if self.timeout_ms is not None:
            if (
                isinstance(self.timeout_ms, bool)
                or not isinstance(self.timeout_ms, int)
                or not (0 <= self.timeout_ms <= 10000)
            ):
                raise ConfigError("remote.hosts.timeout_ms must satisfy 0 <= timeout_ms <= 10000")
        object.__setattr__(self, "name", raw_name)
        object.__setattr__(self, "ssh_target", clean_target)
        object.__setattr__(self, "aliases", tuple(norm_aliases))
        object.__setattr__(self, "ssh_bin", clean_bin)


@dataclass
class RemoteConfig:
    hosts: tuple[RemoteHostConfig, ...] = ()
    timeout_ms: int = 400
    ssh_bin: str = "ssh"

    def __post_init__(self) -> None:
        if isinstance(self.hosts, list):
            self.hosts = tuple(self.hosts)

    @property
    def enabled(self) -> bool:
        return bool(self.hosts)

    def lookup_host(self, tag_or_host: str) -> RemoteHostConfig | None:
        """Look up a whitelisted ``RemoteHostConfig`` by name, alias, target host, or unique short label."""
        if not self.hosts or not tag_or_host:
            return None
        raw = tag_or_host.strip().lower().rstrip(".")
        if "@" in raw:
            raw = raw.rsplit("@", 1)[-1].strip()
        if not raw or not _HOST_ALIAS_RE.match(raw):
            return None
        for h in self.hosts:
            target_host = h.ssh_target.rsplit("@", 1)[-1].lower().rstrip(".")
            if raw == h.name or raw in h.aliases or raw == target_host:
                return h
        if "." not in raw:
            short_hits = [
                h
                for h in self.hosts
                if h.name.split(".", 1)[0] == raw
                or h.ssh_target.rsplit("@", 1)[-1].lower().split(".", 1)[0] == raw
                or any(a.split(".", 1)[0] == raw for a in h.aliases)
            ]
            if len(short_hits) == 1:
                return short_hits[0]
        return None


MIN_TAP_MAX_MS: int = 50
DEFAULT_TAP_MAX_MS: int = 500
DEFAULT_HOLD_CANCEL_MS: int = 800
DEFAULT_HOLD_HINT_MS: int = 250
DEFAULT_HOLD_DEADZONE_MS: int = 300


@dataclass
class HotkeyConfig:
    key: str = "RControl"
    trigger_mode: str = "tap_toggle"
    tap_max_ms: int = DEFAULT_TAP_MAX_MS
    hold_cancel_ms: int = DEFAULT_HOLD_CANCEL_MS
    debounce_ms: int = 180
    scope: str = "all"
    yield_remote_desktop: bool = True
    ignore_apps: tuple[str, ...] = ()
    _key_explicit: bool = field(default=False, init=False, repr=False, compare=False)
    _hold_cancel_ms_explicit: bool = field(default=False, init=False, repr=False, compare=False)

    def __init__(
        self,
        key: Any = _UNSET,
        trigger_mode: str = "tap_toggle",
        tap_max_ms: int = DEFAULT_TAP_MAX_MS,
        debounce_ms: int = 180,
        *,
        hold_cancel_ms: Any = _UNSET,
        scope: Any = _UNSET,
        yield_remote_desktop: bool = True,
        ignore_apps: tuple[str, ...] = (),
    ) -> None:
        if key is _UNSET or key is None:
            self.key = "RControl"
            self._key_explicit = False
        else:
            self.key = key
            self._key_explicit = True
        self.trigger_mode = trigger_mode
        self.tap_max_ms = tap_max_ms
        if hold_cancel_ms is _UNSET or hold_cancel_ms is None:
            self.hold_cancel_ms = DEFAULT_HOLD_CANCEL_MS
            self._hold_cancel_ms_explicit = False
        else:
            self.hold_cancel_ms = hold_cancel_ms
            self._hold_cancel_ms_explicit = True
        self.debounce_ms = debounce_ms
        self.yield_remote_desktop = yield_remote_desktop
        self.ignore_apps = (
            tuple(ignore_apps) if isinstance(ignore_apps, (list, tuple)) else ignore_apps
        )
        if scope is not _UNSET and scope is not None:
            self.scope = scope.strip().lower() if isinstance(scope, str) else scope
        else:
            self.scope = "all"

    def effective_hold_cancel_ms(self) -> int:
        if self.hold_cancel_ms <= 0:
            return 0
        eff_tap = max(MIN_TAP_MAX_MS, self.tap_max_ms)
        if not self._hold_cancel_ms_explicit:
            return max(self.hold_cancel_ms, eff_tap + DEFAULT_HOLD_DEADZONE_MS)
        if self.hold_cancel_ms <= eff_tap:
            return eff_tap + DEFAULT_HOLD_DEADZONE_MS
        return self.hold_cancel_ms

    def effective_hold_hint_ms(self) -> int:
        hc = self.effective_hold_cancel_ms()
        if hc <= 1:
            return 0
        return min(DEFAULT_HOLD_HINT_MS, hc // 2)


@dataclass
class UiConfig:
    # Accepts "auto" | "zh" | "en" as well as standard BCP 47 tags like "zh-CN" / "en-US".
    language: str = "auto"
    position: str = "bottom"


DEFAULT_WSL_TAIL_DRAIN_SEC = 0.65
DEFAULT_MACOS_TAIL_DRAIN_SEC = 0.20
DEFAULT_LINUX_TAIL_DRAIN_SEC = 0.20


@dataclass
class AudioConfig:
    floor_dbfs: float = -50.0
    target_dbfs: float = -20.0
    max_gain_db: float = 40.0
    min_duration_sec: float = 0.3
    min_voiced_sec: float = 0.1
    max_duration_sec: float = 600.0
    wsl_source: str = "auto"
    macos_device: str = "default"
    linux_source: str = "default"
    beep: bool = False
    tail_drain_sec: float | None = None
    silence_trim: str = "balanced"

    def effective_tail_drain_sec(
        self, *, macos: bool = False, platform: str | None = None
    ) -> float:
        if self.tail_drain_sec is not None:
            return self.tail_drain_sec
        if platform is not None:
            plat = platform.strip().lower()
            if plat in ("darwin", "macos", "mac"):
                return DEFAULT_MACOS_TAIL_DRAIN_SEC
            if plat in ("linux", "linux-desktop", "ubuntu"):
                return DEFAULT_LINUX_TAIL_DRAIN_SEC
            return DEFAULT_WSL_TAIL_DRAIN_SEC
        return DEFAULT_MACOS_TAIL_DRAIN_SEC if macos else DEFAULT_WSL_TAIL_DRAIN_SEC


@dataclass
class ArchiveConfig:
    save_transcripts: bool = False
    save_audio: bool = False
    audio_max_count: int = 1000


DEFAULT_DEFERRED_PASTE_TIMEOUT_SEC = 0
MIN_DEFERRED_PASTE_TIMEOUT_SEC = 10
MAX_DEFERRED_PASTE_TIMEOUT_SEC = 600


@dataclass
class DeliveryConfig:
    deferred_paste_timeout_sec: int = DEFAULT_DEFERRED_PASTE_TIMEOUT_SEC


@dataclass
class HotwordsConfig:
    inline_commands: bool = True


def format_archive_status_dict(archive: ArchiveConfig | Mapping[str, Any]) -> dict[str, Any]:
    """Return a JSON-safe, text-free summary dict for ``[archive]`` configuration."""
    if isinstance(archive, Mapping):
        save_t = bool(archive.get("save_transcripts", False))
        save_a = bool(archive.get("save_audio", False))
        raw_max = archive.get("audio_max_count", 1000)
        max_cnt = int(raw_max) if isinstance(raw_max, int) and not isinstance(raw_max, bool) else 1000
    else:
        save_t = bool(archive.save_transcripts)
        save_a = bool(archive.save_audio)
        max_cnt = int(archive.audio_max_count)
    return {
        "save_transcripts": save_t,
        "save_audio": save_a,
        "audio_max_count": max_cnt,
    }


def format_archive_summary(archive: ArchiveConfig | Mapping[str, Any]) -> str:
    """Render concise single-line text for ``Archive: <summary>`` status rows."""
    info = format_archive_status_dict(archive)
    if not info["save_transcripts"] and not info["save_audio"]:
        return "off"
    t_lbl = "on" if info["save_transcripts"] else "off"
    if info["save_audio"]:
        cap_lbl = "unlimited" if info["audio_max_count"] == 0 else f"max {info['audio_max_count']}"
        a_lbl = f"on ({cap_lbl})"
    else:
        a_lbl = "off"
    return f"transcripts={t_lbl}, audio={a_lbl}"


@dataclass
class AsrConfig:
    provider: str = "auto"
    model: str = ""
    api: str = "auto"
    effort: str = ""
    doubao_resource_id: str = "auto"
    doubao_mode: str = "auto"
    base_url: str = ""
    api_key_env: str = ""
    timeout_sec: float = 60.0
    max_retries: int = 2

    def __post_init__(self) -> None:
        if isinstance(self.provider, str):
            self.provider = ASR_PROVIDER_ALIASES.get(
                self.provider.strip().lower(), self.provider.strip().lower()
            )

    def canonical_provider(self) -> str:
        low = self.provider.strip().lower()
        return ASR_PROVIDER_ALIASES.get(low, low)

    def has_explicit_model(self, resolved_provider: str | None = None) -> bool:
        _ = resolved_provider
        return bool(self.model and self.model.strip())

    def has_explicit_effort(self, resolved_provider: str | None = None) -> bool:
        _ = resolved_provider
        return bool(self.effort and self.effort.strip())

    def effective_model(self, resolved_provider: str | None = None) -> str:
        if self.model and self.model.strip():
            return self.model.strip()
        raw_p = (resolved_provider or self.provider).strip().lower()
        prov = ASR_PROVIDER_ALIASES.get(raw_p, raw_p)
        return DEFAULT_ASR_MODELS.get(prov, DEFAULT_ASR_MODELS["dashscope"])

    def effective_effort(self, resolved_provider: str | None = None) -> str:
        if self.effort and self.effort.strip():
            return self.effort.strip().lower()
        raw_p = (resolved_provider or self.provider).strip().lower()
        prov = ASR_PROVIDER_ALIASES.get(raw_p, raw_p)
        return DEFAULT_ASR_EFFORTS.get(prov, "none")

    def effective_base_url(self, resolved_provider: str | None = None) -> str:
        if self.base_url and self.base_url.strip():
            return self.base_url.strip()
        raw_p = (resolved_provider or self.provider).strip().lower()
        prov = ASR_PROVIDER_ALIASES.get(raw_p, raw_p)
        return DEFAULT_ASR_BASE_URLS.get(prov, "")


def normalize_extra_instructions(
    raw: Any, field_name: str = "refiner.extra_instructions"
) -> tuple[str, ...]:
    """Normalize ``refiner.extra_instructions`` from a string, multiline string, or string sequence."""
    if raw is None:
        return ()
    candidates: list[str] = []
    if isinstance(raw, str):
        candidates.extend(raw.splitlines())
    elif isinstance(raw, (list, tuple)):
        for idx, item in enumerate(raw):
            if not isinstance(item, str):
                raise ConfigError(
                    f"{field_name}[{idx}]: expected string, got {type(item).__name__}"
                )
            candidates.extend(item.splitlines())
    else:
        raise ConfigError(
            f"{field_name}: expected string or array of strings, got {type(raw).__name__}"
        )
    items: list[str] = []
    for raw_line in candidates:
        s = raw_line.strip()
        if not s:
            continue
        s = _EXTRA_INSTR_BULLET_RE.sub("", s).strip()
        if not s or s in ("-", "*", "•"):
            continue
        items.append(s)
    if len(items) > MAX_EXTRA_INSTRUCTIONS_ITEMS:
        raise ConfigError(
            f"{field_name}: too many entries ({len(items)} > max {MAX_EXTRA_INSTRUCTIONS_ITEMS})"
        )
    total_chars = sum(len(x) for x in items)
    if total_chars > MAX_EXTRA_INSTRUCTIONS_CHARS:
        raise ConfigError(
            f"{field_name}: total length exceeds limit "
            f"({total_chars} > max {MAX_EXTRA_INSTRUCTIONS_CHARS} chars)"
        )
    return tuple(items)


@dataclass
class GeneralHistoryConfig:
    enabled: bool = True
    scope: str = "global"
    max_chars: int = DEFAULT_GENERAL_HISTORY_MAX_CHARS
    chunk_chars: int = DEFAULT_GENERAL_HISTORY_CHUNK_CHARS
    persist: str = DEFAULT_GENERAL_HISTORY_PERSIST
    _chunk_chars_explicit: bool = field(default=False, init=False, repr=False, compare=False)

    def __init__(
        self,
        enabled: bool = True,
        scope: str = "global",
        max_chars: int = DEFAULT_GENERAL_HISTORY_MAX_CHARS,
        chunk_chars: Any = _UNSET,
        persist: str = DEFAULT_GENERAL_HISTORY_PERSIST,
    ) -> None:
        self.enabled = enabled
        self.scope = scope.strip().lower() if isinstance(scope, str) else scope
        self.max_chars = max_chars
        self.persist = persist.strip().lower() if isinstance(persist, str) else persist
        if chunk_chars is _UNSET or chunk_chars is None:
            self.chunk_chars = DEFAULT_GENERAL_HISTORY_CHUNK_CHARS
            self._chunk_chars_explicit = False
        else:
            self.chunk_chars = chunk_chars
            self._chunk_chars_explicit = True


def _default_refiner_effort(provider: str, model: str = "", base_url: str = "") -> str:
    raw_p = (provider or "").strip().lower()
    prov = REFINER_PROVIDER_ALIASES.get(raw_p, raw_p)
    eff_model = (model or "").strip() or DEFAULT_REFINER_MODELS.get(prov, "")
    if eff_model.lower() == "gpt-6-luna" and (
        prov == "chatgpt" or (prov == "openai" and is_openai_official_url(base_url))
    ):
        return "none"
    return DEFAULT_REFINER_EFFORTS.get(prov, "none")


@dataclass
class RefinerConfig:
    provider: str = "auto"
    model: str = ""
    api: str = "auto"
    effort: str = ""
    extra_instructions: tuple[str, ...] = ()
    include_git_status: bool = True
    context_max_chars: int = 200000
    cold_start_fallback: str = "auto"
    base_url: str = ""
    api_key_env: str = ""
    session_max_turns: int = 0
    timeout_sec: float = 90.0
    max_retries: int = 2
    force_on_single_hop: bool = False
    general_history: GeneralHistoryConfig = field(default_factory=GeneralHistoryConfig)
    fast: bool = False
    _model_explicit: bool = field(default=False, init=False, repr=False, compare=False)
    _effort_explicit: bool = field(default=False, init=False, repr=False, compare=False)
    _configured_as_codex: bool = field(default=False, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.provider is False:
            self.provider = "off"
        raw_p = self.provider.strip().lower() if isinstance(self.provider, str) else ""
        self._configured_as_codex = raw_p == "codex"
        if raw_p in ("none", "false", "0", "disabled"):
            prov = "off"
            self.provider = "off"
        else:
            prov = REFINER_PROVIDER_ALIASES.get(raw_p, raw_p)
        if prov and prov in REFINER_PROVIDER_ALIASES.values() and raw_p in REFINER_PROVIDER_ALIASES:
            self.provider = prov
        self._model_explicit = bool(self.model and self.model.strip())
        self._effort_explicit = bool(self.effort and self.effort.strip())
        if self.extra_instructions != ():
            self.extra_instructions = normalize_extra_instructions(
                self.extra_instructions, "refiner.extra_instructions"
            )
        if prov not in ("auto", "off"):
            if not self.model or not self.model.strip():
                self.model = DEFAULT_REFINER_MODELS.get(prov, "")
            if not self.effort or not self.effort.strip():
                self.effort = _default_refiner_effort(prov, self.model, self.base_url)

    def has_explicit_model(self, resolved_provider: str | None = None) -> bool:
        m = (self.model or "").strip()
        if not m:
            return False
        if self._model_explicit:
            return True
        raw_p = (resolved_provider or self.provider).strip().lower()
        prov = REFINER_PROVIDER_ALIASES.get(raw_p, raw_p)
        return m != DEFAULT_REFINER_MODELS.get(prov, "")

    def has_explicit_effort(self, resolved_provider: str | None = None) -> bool:
        e = (self.effort or "").strip().lower()
        if not e:
            return False
        if self._effort_explicit:
            return True
        raw_p = (resolved_provider or self.provider).strip().lower()
        prov = REFINER_PROVIDER_ALIASES.get(raw_p, raw_p)
        return e != _default_refiner_effort(prov, self.effective_model(prov), self.base_url)

    def effective_model(self, resolved_provider: str | None = None) -> str:
        if self.model and self.model.strip():
            return self.model.strip()
        raw_p = (resolved_provider or self.provider).strip().lower()
        prov = REFINER_PROVIDER_ALIASES.get(raw_p, raw_p)
        return DEFAULT_REFINER_MODELS.get(prov, "")

    def effective_effort(self, resolved_provider: str | None = None) -> str:
        if self.effort and self.effort.strip():
            return self.effort.strip().lower()
        raw_p = (resolved_provider or self.provider).strip().lower()
        prov = REFINER_PROVIDER_ALIASES.get(raw_p, raw_p)
        return _default_refiner_effort(prov, self.effective_model(prov), self.base_url)

    def effective_base_url(self, resolved_provider: str | None = None) -> str:
        if self.base_url and self.base_url.strip():
            return self.base_url.strip()
        raw_p = (resolved_provider or self.provider).strip().lower()
        prov = REFINER_PROVIDER_ALIASES.get(raw_p, raw_p)
        return DEFAULT_REFINER_BASE_URLS.get(prov, "")

    def effective_api(self, resolved_provider: str | None = None) -> str:
        if not isinstance(self.api, str):
            raise ConfigError(f"refiner.api: expected string, got {type(self.api).__name__}")
        req_api = (self.api or "auto").strip().lower()
        if req_api not in VALID_REFINER_APIS:
            raise ConfigError(
                f"refiner.api must be one of {sorted(VALID_REFINER_APIS)}, got {self.api!r}"
            )
        raw_p = (resolved_provider or self.provider).strip().lower()
        if raw_p in ("", "none", "false", "0", "disabled"):
            prov = "off"
        else:
            prov = REFINER_PROVIDER_ALIASES.get(raw_p, raw_p)
        if prov == "off":
            return "off"
        if prov == "auto":
            return req_api
        if prov == "gemini":
            if req_api != "auto":
                raise ConfigError(
                    f"refiner.api={req_api!r} is incompatible with provider 'gemini' "
                    "(uses native Gemini :generateContent; keep refiner.api='auto')"
                )
            return "gemini" if is_gemini_native_url(self.base_url) else "chat-completions"
        if prov == "chatgpt":
            if req_api == "chat-completions":
                raise ConfigError(
                    "refiner.api='chat-completions' is incompatible with provider 'chatgpt' "
                    "(uses official OpenAI 'responses' API; keep refiner.api='auto' or 'responses')"
                )
            return "responses"
        if prov == "agy":
            if req_api != "auto":
                raise ConfigError(
                    f"refiner.api={req_api!r} is incompatible with provider 'agy' "
                    "(uses local 'agy acp' stdio JSON-RPC; keep refiner.api='auto')"
                )
            return "agy-acp"
        if prov == "codex-cli":
            if req_api != "auto":
                raise ConfigError(
                    f"refiner.api={req_api!r} is incompatible with provider 'codex-cli' "
                    "(uses local 'codex app-server' stdio JSON-RPC; keep refiner.api='auto')"
                )
            return "codex-app-server"
        if prov == "openai":
            if req_api == "auto":
                return "responses" if is_openai_official_url(self.base_url) else "chat-completions"
            return req_api
        if req_api == "auto":
            return "chat-completions"
        return req_api

    def supports_fast(self, resolved_provider: str | None = None) -> bool:
        """Return True when the effective provider/protocol supports turn-scoped Fast mode."""
        raw_p = (resolved_provider or self.provider).strip().lower()
        if raw_p in ("", "none", "false", "0", "disabled"):
            prov = "off"
        else:
            prov = REFINER_PROVIDER_ALIASES.get(raw_p, raw_p)
        req_api = (self.api or "auto").strip().lower()
        if prov == "codex-cli":
            return not self.base_url.strip() and req_api == "auto"
        if prov == "chatgpt":
            return not self.base_url.strip() and req_api != "chat-completions"
        if prov == "openai":
            return is_openai_official_url(self.base_url) and self.effective_api("openai") == "responses"
        return False


@dataclass
class Config:
    hotkey: HotkeyConfig = field(default_factory=HotkeyConfig)
    ui: UiConfig = field(default_factory=UiConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    archive: ArchiveConfig = field(default_factory=ArchiveConfig)
    delivery: DeliveryConfig = field(default_factory=DeliveryConfig)
    hotwords: HotwordsConfig = field(default_factory=HotwordsConfig)
    asr: AsrConfig = field(default_factory=AsrConfig)
    refiner: RefinerConfig = field(default_factory=RefinerConfig)
    remote: RemoteConfig = field(default_factory=RemoteConfig)
    config_path: str | None = None


@dataclass(frozen=True)
class CredentialItem:
    """Holds a resolved secret value and the environment variable name it came from.

    ``__repr__`` and ``__str__`` intentionally redact ``value`` so credentials never leak
    into tracebacks, test diffs, or diagnostic logs.
    """

    value: str
    source_env: str

    def __repr__(self) -> str:
        return f"CredentialItem(value='[REDACTED]', source_env={self.source_env!r})"

    def __str__(self) -> str:
        return f"configured (via {self.source_env})"


@dataclass(frozen=True)
class ProviderCredentials:
    dashscope: CredentialItem | None = None
    volcengine: CredentialItem | None = None
    doubao_app_id: CredentialItem | None = None
    doubao_key: CredentialItem | None = None
    openrouter: CredentialItem | None = None
    gemini: CredentialItem | None = None
    openai: CredentialItem | None = None
    groq: CredentialItem | None = None
    siliconflow: CredentialItem | None = None
    asr_custom: CredentialItem | None = None
    refiner_custom: CredentialItem | None = None
    deepseek: CredentialItem | None = None

    def for_provider(self, provider: str) -> CredentialItem | None:
        prov = provider.strip().lower()
        mapping: dict[str, CredentialItem | None] = {
            "dashscope": self.dashscope,
            "deepseek": self.deepseek,
            "volcengine": self.volcengine,
            "doubao": self.doubao_key,
            "openrouter": self.openrouter,
            "gemini": self.gemini,
            "openai": self.openai,
            "groq": self.groq,
            "siliconflow": self.siliconflow,
            "openai-compatible": self.openai,
        }
        return mapping.get(prov)

    def all_secret_values(self) -> list[str]:
        vals: list[str] = []
        for f in dataclasses.fields(self):
            item: CredentialItem | None = getattr(self, f.name)
            if item is not None and item.value:
                vals.append(item.value)
        return vals


def expand_user_path(
    raw_path: str | Path,
    *,
    env: Mapping[str, str] | None = None,
    home_dir: str | Path | None = None,
) -> Path:
    """Expand leading ``~`` honoring explicit ``home_dir`` or ``env`` user home first."""
    s = str(raw_path).strip()
    if s == "~" or s.startswith("~/") or s.startswith("~\\"):
        home: str | None = None
        if home_dir is not None:
            home = str(home_dir)
        elif env is not None:
            home = _os_compat.resolve_env_home(env) or None
        if home:
            return Path(home) if len(s) == 1 else Path(home) / s[2:]
    return Path(os.path.expanduser(s))


def ensure_secure_dir(path: str | Path, *, expected_uid: int | None = None) -> Path:
    """Create ``path`` with private permissions and verify it is a non-link directory owned by the current user."""
    target = Path(path)
    try:
        pre_st = os.lstat(target)
    except FileNotFoundError:
        pre_st = None
    except OSError as exc:
        raise ConfigError(f"cannot inspect runtime directory {target}: {exc}") from None

    if pre_st is not None and (_os_compat.is_reparse_link(pre_st) or not stat.S_ISDIR(pre_st.st_mode)):
        raise ConfigError(f"unsafe runtime directory (not a real directory): {target}")

    try:
        target.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        raise ConfigError(f"cannot create runtime directory {target}: {exc}") from None

    try:
        return _os_compat.verify_private_dir(
            target, mode=0o700, expected_uid=expected_uid, tighten=True
        )
    except PermissionError as exc:
        raise ConfigError(f"unsafe runtime directory owner ({exc}): {target}") from None
    except OSError as exc:
        raise ConfigError(
            f"unsafe runtime directory (symlink or non-directory): {target}: {exc}"
        ) from None


def _verify_existing_app_dir(
    target: Path, pre_st: os.stat_result, expected_uid: int | None
) -> Path:
    if _os_compat.is_reparse_link(pre_st):
        try:
            st = os.stat(target)
        except OSError as exc:
            raise ConfigError(
                f"unsafe application directory (broken symlink): {target}: {exc}"
            ) from None
        if not stat.S_ISDIR(st.st_mode):
            raise ConfigError(
                f"unsafe application directory (symlink target is not a directory): {target}"
            )
        if not _os_compat.is_owned_by_current_user(
            st, expected_uid=expected_uid, path=target, follow_symlinks=True
        ):
            raise ConfigError(f"unsafe application directory owner: {target}")
        return target
    if not stat.S_ISDIR(pre_st.st_mode):
        raise ConfigError(f"unsafe application directory (not a directory): {target}")
    if not _os_compat.is_owned_by_current_user(pre_st, expected_uid=expected_uid, path=target):
        raise ConfigError(f"unsafe application directory owner: {target}")
    return target


def _mkdir_app_dir_0700(target: Path, expected_uid: int | None) -> Path:
    try:
        os.mkdir(target, 0o700)
    except FileExistsError:
        try:
            pre_st = os.lstat(target)
        except OSError as exc:
            raise ConfigError(f"cannot inspect application directory {target}: {exc}") from None
        return _verify_existing_app_dir(target, pre_st, expected_uid)
    except OSError as exc:
        raise ConfigError(f"cannot create application directory {target}: {exc}") from None

    try:
        return _os_compat.verify_private_dir(
            target, mode=0o700, expected_uid=expected_uid, tighten=True
        )
    except PermissionError as exc:
        raise ConfigError(f"unsafe application directory owner ({exc}): {target}") from None
    except OSError as exc:
        raise ConfigError(
            f"unsafe application directory (symlink or non-directory): {target}: {exc}"
        ) from None


def _ensure_app_parent_dirs(parent: Path, expected_uid: int | None) -> None:
    if parent == parent.parent:
        return
    try:
        st = os.stat(parent)
    except FileNotFoundError:
        try:
            os.lstat(parent)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise ConfigError(
                f"cannot inspect application directory parent {parent}: {exc}"
            ) from None
        else:
            raise ConfigError(f"unsafe application directory parent (broken symlink): {parent}")
        _ensure_app_parent_dirs(parent.parent, expected_uid)
        _mkdir_app_dir_0700(parent, expected_uid)
        return
    except OSError as exc:
        raise ConfigError(f"cannot inspect application directory parent {parent}: {exc}") from None
    if not stat.S_ISDIR(st.st_mode):
        raise ConfigError(f"unsafe application directory parent (not a directory): {parent}")


def ensure_app_dir(
    path: str | Path,
    *,
    expected_uid: int | None = None,
    create: bool = True,
) -> Path:
    """Ensure ``path`` is a safe application directory; allow same-owner directory links without altering targets."""
    target = Path(path)
    try:
        pre_st = os.lstat(target)
    except FileNotFoundError:
        if not create:
            return target
        _ensure_app_parent_dirs(target.parent, expected_uid)
        return _mkdir_app_dir_0700(target, expected_uid)
    except OSError as exc:
        raise ConfigError(f"cannot inspect application directory {target}: {exc}") from None
    return _verify_existing_app_dir(target, pre_st, expected_uid)


def resolve_app_home_dir(
    env: Mapping[str, str] | None = None,
    *,
    home_dir: str | Path | None = None,
) -> Path | None:
    """Resolve app home (``AGENT_VOICE_INPUT_HOME``, Windows ``%LOCALAPPDATA%\\agent-voice-input``, or ``~/.agent-voice-input``)."""
    if home_dir is not None:
        return Path(home_dir) / ".agent-voice-input"
    explicit = env is not None and env is not os.environ
    src = os.environ if env is None else env
    raw_home = _os_compat.resolve_env_home(src)
    if raw_app_home := (src.get("AGENT_VOICE_INPUT_HOME") or "").strip():
        if explicit and raw_app_home.startswith("~") and (not raw_home or _is_other_user_tilde(raw_app_home)):
            raise ConfigError(
                f"AGENT_VOICE_INPUT_HOME must be an absolute path: {raw_app_home!r}"
            )
        expanded = expand_user_path(raw_app_home, env=src)
        if not expanded.is_absolute():
            raise ConfigError(
                f"AGENT_VOICE_INPUT_HOME must be an absolute path, got {raw_app_home!r}"
            )
        return expanded
    return _os_compat.default_app_home_dir(src, explicit=explicit)


def get_runtime_dir(
    env: Mapping[str, str] | None = None,
    *,
    uid: int | None = None,
    create: bool = False,
) -> Path:
    """Return runtime directory (``AGENT_VOICE_INPUT_RUNTIME_DIR``, Windows ``%LOCALAPPDATA%\\agent-voice-input\\runtime``, or POSIX XDG/cache)."""
    src_env = os.environ if env is None else env
    explicit_rt = (src_env.get("AGENT_VOICE_INPUT_RUNTIME_DIR") or "").strip()
    if explicit_rt:
        explicit = env is not None and env is not os.environ
        raw_home = _os_compat.resolve_env_home(src_env)
        if explicit and explicit_rt.startswith("~") and (not raw_home or _is_other_user_tilde(explicit_rt)):
            raise ConfigError(
                f"AGENT_VOICE_INPUT_RUNTIME_DIR must be an absolute path: {explicit_rt!r}"
            )
        rt_dir = expand_user_path(explicit_rt, env=src_env)
        if not rt_dir.is_absolute():
            raise ConfigError(
                f"AGENT_VOICE_INPUT_RUNTIME_DIR must be an absolute path, got {explicit_rt!r}"
            )
    else:
        rt_dir = _os_compat.default_runtime_dir(
            src_env, expand_fn=lambda p: expand_user_path(p, env=src_env)
        )
    if create:
        ensure_secure_dir(rt_dir, expected_uid=uid)
    return rt_dir


def get_cache_dir(
    env: Mapping[str, str] | None = None,
    *,
    uid: int | None = None,
    create: bool = False,
) -> Path:
    """Return cache directory (Windows ``%LOCALAPPDATA%\\agent-voice-input\\cache`` or POSIX ``~/.cache/agent-voice-input``)."""
    src_env = os.environ if env is None else env
    cache_dir = _os_compat.default_cache_dir(
        src_env, expand_fn=lambda p: expand_user_path(p, env=src_env)
    )
    if create:
        ensure_secure_dir(cache_dir, expected_uid=uid)
    return cache_dir


def resolve_archive_audio_dir(
    env: Mapping[str, str] | None = None,
    *,
    uid: int | None = None,
    create: bool = False,
) -> Path:
    """Return ``<app_home>/audio`` (default ``~/.agent-voice-input/audio``)."""
    app_home = resolve_app_home_dir(env)
    if app_home is None:
        raise ConfigError(
            "cannot resolve archive audio directory: HOME and AGENT_VOICE_INPUT_HOME are unset"
        )
    audio_dir = app_home / "audio"
    if create:
        ensure_app_dir(app_home, expected_uid=uid, create=True)
        ensure_secure_dir(audio_dir, expected_uid=uid)
    return audio_dir


def resolve_archive_transcripts_dir(
    env: Mapping[str, str] | None = None,
    *,
    uid: int | None = None,
    create: bool = False,
) -> Path:
    """Return ``<app_home>/transcripts`` (default ``~/.agent-voice-input/transcripts``)."""
    app_home = resolve_app_home_dir(env)
    if app_home is None:
        raise ConfigError(
            "cannot resolve archive transcripts directory: HOME and AGENT_VOICE_INPUT_HOME are unset"
        )
    transcripts_dir = app_home / "transcripts"
    if create:
        ensure_app_dir(app_home, expected_uid=uid, create=True)
        ensure_secure_dir(transcripts_dir, expected_uid=uid)
    return transcripts_dir


def resolve_general_history_dir(
    env: Mapping[str, str] | None = None,
    *,
    uid: int | None = None,
    create: bool = False,
) -> Path | None:
    """Return ``<app_home>/general`` (or ``None`` in isolated envs with no home dir)."""
    app_home = resolve_app_home_dir(env)
    if app_home is None:
        return None
    general_dir = app_home / "general"
    if create:
        ensure_app_dir(app_home, expected_uid=uid, create=True)
        ensure_secure_dir(general_dir, expected_uid=uid)
    return general_dir


def _is_macbook_laptop(
    *,
    platform: str | None = None,
    run_fn: Callable[..., Any] | None = None,
) -> bool:
    """Return True only on macOS MacBook laptops (desktop Macs like Mac mini/Studio/iMac/Pro return False)."""
    eff_platform = sys.platform if platform is None else platform
    if eff_platform != "darwin":
        return False
    runner = subprocess.run if run_fn is None else run_fn
    try:
        proc = runner(
            ["sysctl", "-n", "hw.model"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=0.5,
            check=False,
        )
        model = (proc.stdout or "").strip().lower()
        if proc.returncode == 0 and model:
            if "macbook" in model:
                return True
            if any(tok in model for tok in ("macmini", "imac", "macpro", "macstudio")):
                return False
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc = runner(
            ["pmset", "-g", "batt"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=0.5,
            check=False,
        )
        if proc.returncode == 0 and "InternalBattery" in (proc.stdout or ""):
            return True
    except (OSError, subprocess.SubprocessError):
        pass
    return False


# ---------------------------------------------------------------------------
# Environment (.env) file parser
# ---------------------------------------------------------------------------

_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _parse_env_value(raw_val: str) -> str:
    s = raw_val.strip()
    if not s:
        return ""
    if s[0] == "'":
        end = s.find("'", 1)
        if end != -1:
            return s[1:end]
        return s[1:]
    if s[0] == '"':
        out: list[str] = []
        i = 1
        while i < len(s):
            ch = s[i]
            if ch == "\\" and i + 1 < len(s):
                nxt = s[i + 1]
                escapes = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\", "$": "$"}
                out.append(escapes.get(nxt, nxt))
                i += 2
                continue
            if ch == '"':
                break
            out.append(ch)
            i += 1
        return "".join(out)
    # Empty unquoted value followed directly by `# comment` (e.g. `KEY= # optional`)
    if s.startswith("#"):
        return ""
    # Unquoted value with trailing `# comment` preceded by whitespace
    m = re.search(r"\s+#", s)
    if m:
        s = s[: m.start()]
    s = s.strip()
    # Tolerate paired curly/smart quotes from Chinese IME or macOS TextEdit (`“...”` / `‘...’`)
    if len(s) >= 2 and (
        (s[0] == "\u201c" and s[-1] == "\u201d")
        or (s[0] == "\u2018" and s[-1] == "\u2019")
    ):
        return s[1:-1]
    return s


_TEMPLATE_PLACEHOLDER_VALUES: frozenset[str] = frozenset(
    {"...", "sk-...", "AIza...", "gsk_...", "sk-or-..."}
)
_TEMPLATE_PLACEHOLDER_ANGLE_RE = re.compile(
    r"^(?:<your-[a-z0-9_-]+>|your-[a-z0-9_-]+(?:api-key|app-id|access-token))$",
    re.IGNORECASE,
)


def is_template_placeholder_value(value: str) -> bool:
    """Return True when ``value`` is an unchanged template placeholder from `.env`."""
    s = value.strip()
    if not s:
        return False
    return s in _TEMPLATE_PLACEHOLDER_VALUES or bool(_TEMPLATE_PLACEHOLDER_ANGLE_RE.match(s))


def find_invalid_credential_reason(value: str) -> str | None:
    """Return a safe redacted reason if an API key has non-ASCII, control, or internal whitespace chars."""
    s = value.strip()
    if not s:
        return None
    if any(ord(ch) > 0x7F for ch in s):
        return "contains non-ASCII characters (likely curly/smart quotes or extra pasted characters)"
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in s):
        return "contains whitespace or control characters (likely a copy/paste space or line break)"
    return None


def parse_env_text(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    if text.startswith("\ufeff"):
        text = text[1:]
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") or line.startswith("export\t"):
            line = line[6:].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if not _ENV_KEY_RE.match(k):
            continue
        result[k] = _parse_env_value(v)
    return result


_BOOTSTRAP_ENV_KEYS = frozenset({"AGENT_VOICE_INPUT_HOME", "AGENT_VOICE_INPUT_CONFIG"})
_LEGACY_MIGRATION_FILES: tuple[str, ...] = (
    "config.toml",
    "agent-voice-input.env",
    ".env",
    "hotwords.txt",
)


def default_config_file_candidates(
    env: Mapping[str, str] | None = None,
    *,
    home_dir: str | Path | None = None,
) -> list[Path]:
    """Return default config file candidate (``[<app_home>/config.toml]`` when resolved)."""
    app_home = resolve_app_home_dir(env, home_dir=home_dir)
    return [app_home / "config.toml"] if app_home is not None else []


def default_env_file_candidates(
    env: Mapping[str, str] | None = None,
    *,
    config_path: str | Path | None = None,
    home_dir: str | Path | None = None,
) -> list[Path]:
    """Return the single default ``.env`` path (``[<app_home>/.env]`` when resolved)."""
    _ = config_path  # External --config never reads a sibling .env; isolate via AGENT_VOICE_INPUT_HOME.
    app_home = resolve_app_home_dir(env, home_dir=home_dir)
    return [app_home / ".env"] if app_home is not None else []


def _normalize_sig_path(path: Path) -> str:
    try:
        return str(path.resolve())
    except (OSError, RuntimeError):
        return ""


def _resolve_config_sig_targets(
    config_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    *,
    home_dir: str | Path | None = None,
) -> tuple[list[Path], list[Path]]:
    src = os.environ if env is None else env
    home_for_expand = Path(home_dir) if home_dir is not None else None
    explicit = ""
    if config_path is not None and str(config_path).strip():
        explicit = str(config_path).strip()
    elif (src.get("AGENT_VOICE_INPUT_CONFIG") or "").strip():
        explicit = str(src["AGENT_VOICE_INPUT_CONFIG"]).strip()
    if explicit:
        cfg_targets = [expand_user_path(explicit, env=src, home_dir=home_for_expand)]
    else:
        cfg_targets = default_config_file_candidates(env, home_dir=home_dir)
    env_targets = default_env_file_candidates(env, config_path=config_path, home_dir=home_dir)
    return cfg_targets, env_targets


def resolve_config_source_path(
    config_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    *,
    home_dir: str | Path | None = None,
) -> str:
    """Return canonicalized effective config file path matching ``load_config`` selection (or ``""``)."""
    cfg_targets, _ = _resolve_config_sig_targets(config_path, env, home_dir=home_dir)
    if not cfg_targets:
        return ""
    return _normalize_sig_path(cfg_targets[0])


def compute_config_signature(
    config_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    *,
    home_dir: str | Path | None = None,
) -> str:
    """Compute a content-free 16-char SHA-256 metadata fingerprint over config.toml and .env candidates.

    Follows symlinks via ``os.stat()`` and hashes only canonical path, existence, ``st_mtime_ns``,
    and ``st_size`` — never reads file contents or credential values. Returns ``""`` on non-ENOENT
    stat errors or when no candidate paths can be resolved.
    """
    cfg_targets, env_targets = _resolve_config_sig_targets(config_path, env, home_dir=home_dir)
    items: list[tuple[str, Path]] = [
        *(("cfg", p) for p in cfg_targets),
        *(("env", p) for p in env_targets),
    ]
    if not items:
        return ""
    h = hashlib.sha256()
    for kind, cand in items:
        norm = _normalize_sig_path(cand)
        if not norm:
            return ""
        try:
            st = os.stat(cand)
            exists_flag, mtime_ns, size = 1, st.st_mtime_ns, st.st_size
        except FileNotFoundError:
            exists_flag, mtime_ns, size = 0, 0, 0
        except OSError:
            return ""
        h.update(f"{kind}\0{norm}\0{exists_flag}\0{mtime_ns}\0{size}\n".encode("utf-8"))
    return h.hexdigest()[:16]


def resolve_target_config_paths(
    *,
    config_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    home_dir: str | Path | None = None,
) -> tuple[Path, Path, Path]:
    """Return ``(config_dir, config_toml_path, env_file_path)`` for ``init`` and diagnostics."""
    src = os.environ if env is None else env
    home_for_expand = Path(home_dir) if home_dir is not None else None
    explicit = ""
    if config_path is not None and str(config_path).strip():
        explicit = str(config_path).strip()
    elif src.get("AGENT_VOICE_INPUT_CONFIG", "").strip():
        explicit = src["AGENT_VOICE_INPUT_CONFIG"].strip()
    if explicit:
        toml_path = expand_user_path(explicit, env=src, home_dir=home_for_expand)
        cfg_dir = toml_path.parent
        return cfg_dir, toml_path, cfg_dir / ".env"
    app_home = resolve_app_home_dir(env, home_dir=home_dir)
    if app_home is None:
        raise ConfigError(
            "cannot resolve application home directory: HOME and AGENT_VOICE_INPUT_HOME are unset"
        )
    return app_home, app_home / "config.toml", app_home / ".env"


def detect_legacy_config_migration_hint(
    env: Mapping[str, str] | None = None,
    *,
    home_dir: str | Path | None = None,
) -> str:
    """Return a read-only single-line migration hint when ``<app_home>/config.toml`` is absent but legacy XDG files exist."""
    app_home = resolve_app_home_dir(env, home_dir=home_dir)
    if app_home is None:
        return ""
    try:
        if (app_home / "config.toml").is_file():
            return ""
    except OSError:
        return ""

    explicit = env is not None and env is not os.environ
    src = os.environ if env is None else env
    raw_home = (src.get("HOME") or "").strip()
    legacy_dir: Path | None = None
    if home_dir is not None:
        base_home = Path(home_dir)
        xdg = (src.get("XDG_CONFIG_HOME") or "").strip() if explicit else ""
        legacy_dir = (
            expand_user_path(xdg, env=src, home_dir=base_home) / "agent-voice-input"
            if xdg
            else base_home / ".config" / "agent-voice-input"
        )
    else:
        xdg = (src.get("XDG_CONFIG_HOME") or "").strip()
        if xdg and not (
            explicit and xdg.startswith("~") and (not raw_home or _is_other_user_tilde(xdg))
        ):
            legacy_dir = expand_user_path(xdg, env=src) / "agent-voice-input"
        elif raw_home:
            if not (explicit and _is_other_user_tilde(raw_home)):
                legacy_dir = Path(raw_home) / ".config" / "agent-voice-input"
        elif not explicit:
            legacy_dir = Path.home() / ".config" / "agent-voice-input"

    if legacy_dir is None:
        return ""
    try:
        if os.path.realpath(legacy_dir) == os.path.realpath(app_home):
            return ""
    except OSError:  # pragma: no cover - defensive realpath guard
        return ""

    found: list[str] = []
    for fname in _LEGACY_MIGRATION_FILES:
        try:
            if (legacy_dir / fname).is_file():
                found.append(fname)
        except OSError:
            continue
    if not found:
        return ""
    files_str = ", ".join(found)
    return (
        f"legacy config found in {legacy_dir} ({files_str}); "
        f"migrate into {app_home} (config.toml, .env, hotwords/personal.txt)"
    )


def load_env_files(
    base_env: Mapping[str, str] | None = None,
    *,
    env_paths: Sequence[str | Path] | None = None,
    config_path: str | Path | None = None,
    home_dir: str | Path | None = None,
) -> dict[str, str]:
    """Merge optional .env files behind existing environment variables (never overwrites; skips bootstrap path vars)."""
    merged: dict[str, str] = dict(os.environ if base_env is None else base_env)
    # Preserve case-insensitive precedence for proxy variables already defined in process/base env
    # (e.g. shell HTTPS_PROXY must never be overridden by lowercase https_proxy in .env).
    base_proxy_keys = {
        k.lower()
        for k in merged
        if k.lower().endswith("_proxy") or k.lower() == "no_proxy"
    }
    home_for_expand = Path(home_dir) if home_dir is not None else None
    candidates: Sequence[str | Path] = (
        env_paths
        if env_paths is not None
        else default_env_file_candidates(base_env, config_path=config_path, home_dir=home_dir)
    )
    for p in candidates:
        path = expand_user_path(p, env=merged, home_dir=home_for_expand)
        if not path.is_file():
            continue
        try:
            content = path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ConfigError(
                f"cannot decode env file {path} as UTF-8 (byte offset {exc.start}): {exc.reason}",
                source_kind="env_encoding",
                source_path=str(path),
            ) from None
        except OSError:
            continue
        file_proxy_keys: set[str] = set()
        for k, v in parse_env_text(content).items():
            if k in _BOOTSTRAP_ENV_KEYS:
                continue
            k_low = k.lower()
            is_proxy = k_low.endswith("_proxy") or k_low == "no_proxy"
            if is_proxy and k_low in base_proxy_keys:
                continue
            if k not in merged:
                merged[k] = v
                if is_proxy:
                    file_proxy_keys.add(k_low)
        base_proxy_keys.update(file_proxy_keys)
    return merged


def parse_toml(text: str) -> dict[str, Any]:
    """Parse TOML text via ``config_toml.loads`` (vendored ``py_zerokit.toml`` / ``tomli``)."""
    try:
        return _loads_toml(text)
    except TomlParseError as exc:
        raise ConfigError(str(exc)) from None


# ---------------------------------------------------------------------------
# Config merging, coercion, and validation
# ---------------------------------------------------------------------------


def _as_bool(val: Any, name: str) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    raise ConfigError(f"{name}: invalid boolean value {val!r}")


def _as_int(val: Any, name: str) -> int:
    if isinstance(val, bool):
        raise ConfigError(f"{name}: expected integer, got boolean")
    if isinstance(val, float):
        raise ConfigError(f"{name}: expected integer, got float {val!r}")
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        s = val.strip()
        if _INT_RE.match(s):
            try:
                return int(s.replace("_", ""), 10)
            except ValueError:
                raise ConfigError(f"{name}: integer value exceeds digit limit") from None
    raise ConfigError(f"{name}: invalid integer value {val!r}")


def _as_float(val: Any, name: str) -> float:
    if isinstance(val, bool):
        raise ConfigError(f"{name}: expected number, got boolean")
    try:
        fval = float(val)
    except OverflowError:
        raise ConfigError(f"{name}: numeric value out of float range") from None
    except (TypeError, ValueError):
        raise ConfigError(f"{name}: invalid float value {val!r}") from None
    if not math.isfinite(fval):
        raise ConfigError(f"{name}: float value must be finite, got {val!r}")
    return fval


def _parse_max_duration_sec(val: Any, name: str = "audio.max_duration_sec") -> float:
    if isinstance(val, bool):
        raise ConfigError(f"{name}: expected number, got boolean")
    try:
        fval = float(val)
    except OverflowError:
        raise ConfigError(f"{name}: numeric value out of float range") from None
    except (TypeError, ValueError):
        raise ConfigError(f"{name}: invalid float value {val!r}") from None
    if not math.isfinite(fval) or fval < 0.0:
        raise ConfigError("audio.max_duration_sec must be >= 0")
    return fval


def _as_str(val: Any, name: str) -> str:
    if isinstance(val, str):
        return val
    raise ConfigError(f"{name}: expected string, got {type(val).__name__}")


_ZH_EXPLICIT_RE = re.compile(r"^zh(?:[-_][a-z0-9]+)*$", re.IGNORECASE)
_EN_EXPLICIT_RE = re.compile(r"^en(?:[-_][a-z0-9]+)*$", re.IGNORECASE)


def normalize_ui_language(raw: Any, name: str = "ui.language") -> str:
    s = _as_str(raw, name).strip()
    if not s:
        raise ConfigError(
            f"{name} must be one of {sorted(VALID_UI_LANGUAGES)}, got {raw!r}"
        )
    low = s.lower()
    if low == "auto":
        return "auto"
    core = low.split("@", 1)[0].split(".", 1)[0]
    if _ZH_EXPLICIT_RE.match(core):
        return "zh"
    if _EN_EXPLICIT_RE.match(core):
        return "en"
    raise ConfigError(
        f"{name} must be one of {sorted(VALID_UI_LANGUAGES)}, got {raw!r}"
    )


def normalize_ui_position(raw: Any = "bottom", field_name: str = "ui.position") -> str:
    s = _as_str(raw, field_name).strip().lower()
    if s in VALID_UI_POSITIONS:
        return s
    raise ConfigError(
        f"{field_name} must be one of {sorted(VALID_UI_POSITIONS)}, got {raw!r}"
    )


def validate_effort_value(raw: Any, field_name: str, *, allow_empty: bool = True) -> str:
    """Validate and normalize an ``effort`` value, emitting a migration error for removed ``'auto'``."""
    s = _as_str(raw, field_name).strip().lower()
    if not s:
        if allow_empty:
            return ""
        raise ConfigError(
            f"{field_name} must be one of {sorted(VALID_EFFORTS)}, got {raw!r}"
        )
    if s == "auto":
        raise ConfigError(
            f"{field_name}='auto' has been removed; omit it or set {field_name}='' "
            "(empty string) to use the tool's recommended default for the provider, "
            "'none' to disable or minimize thinking, or 'default' to use the upstream provider default"
        )
    if s not in VALID_EFFORTS:
        raise ConfigError(
            f"{field_name} must be '' (recommended default) or one of {sorted(VALID_EFFORTS)}, "
            f"got {raw!r}"
        )
    return s


def normalize_asr_provider(raw: Any) -> str:
    s = _as_str(raw, "asr.provider").strip().lower()
    return ASR_PROVIDER_ALIASES.get(s, s)


def _normalize_refiner_provider(raw: Any) -> str:
    if raw is False:
        return "off"
    s = _as_str(raw, "refiner.provider").strip().lower()
    if s in ("none", "false", "0", "disabled"):
        return "off"
    return REFINER_PROVIDER_ALIASES.get(s, s)


normalize_refiner_provider = _normalize_refiner_provider


def _as_app_patterns(val: Any, name: str = "hotkey.ignore_apps") -> tuple[str, ...]:
    if not isinstance(val, (list, tuple)):
        raise ConfigError(f"{name}: expected array of strings, got {type(val).__name__}")
    out: list[str] = []
    for item in val:
        if not isinstance(item, str):
            raise ConfigError(f"{name}: every item must be a string, got {item!r}")
        s = item.strip()
        if not s:
            continue
        if s.rstrip("*").strip() == "":
            raise ConfigError(f"{name}: bare wildcard {item!r} is not allowed")
        out.append(s)
    return tuple(dict.fromkeys(out))


def _parse_remote_hosts_value(raw_hosts: Any) -> tuple[RemoteHostConfig, ...]:
    if not isinstance(raw_hosts, (list, tuple)):
        raise ConfigError(
            f"remote.hosts: expected array of host strings or [[remote.hosts]] tables, got {type(raw_hosts).__name__}"
        )
    parsed: list[RemoteHostConfig] = []
    for idx, item in enumerate(raw_hosts):
        if isinstance(item, RemoteHostConfig):
            parsed.append(item)
        elif isinstance(item, str):
            s = item.strip()
            if not s:
                raise ConfigError(f"remote.hosts[{idx}] must not be empty")
            parsed.append(RemoteHostConfig(name="", ssh_target=s))
        elif isinstance(item, Mapping):
            allowed_keys = {"name", "ssh_target", "aliases", "ssh_bin", "timeout_ms"}
            for hk in item:
                if hk not in allowed_keys:
                    raise ConfigError(f"unknown remote.hosts[{idx}] option {hk!r}")
            raw_name = item.get("name")
            raw_target = item.get("ssh_target")
            name_str = _as_str(raw_name, f"remote.hosts[{idx}].name").strip() if raw_name is not None else ""
            target_str = (
                _as_str(raw_target, f"remote.hosts[{idx}].ssh_target").strip()
                if raw_target is not None
                else name_str
            )
            if not target_str:
                raise ConfigError(
                    f"remote.hosts[{idx}] must specify 'name' or 'ssh_target'"
                )
            raw_aliases = item.get("aliases")
            if raw_aliases is None:
                aliases_tup: tuple[str, ...] = ()
            elif isinstance(raw_aliases, (list, tuple)):
                aliases_tup = tuple(
                    _as_str(a, f"remote.hosts[{idx}].aliases") for a in raw_aliases
                )
            else:
                raise ConfigError(
                    f"remote.hosts[{idx}].aliases: expected array of strings, got {type(raw_aliases).__name__}"
                )
            raw_sbin = item.get("ssh_bin")
            sbin_str = (
                _validate_ssh_bin_str(raw_sbin, f"remote.hosts[{idx}].ssh_bin", allow_empty=True)
                if raw_sbin is not None
                else ""
            )
            raw_tmo = item.get("timeout_ms")
            tmo_val: int | None = None
            if raw_tmo is not None:
                tmo_val = _as_int(raw_tmo, f"remote.hosts[{idx}].timeout_ms")
                if not (0 <= tmo_val <= 10000):
                    raise ConfigError(
                        f"remote.hosts[{idx}].timeout_ms must satisfy 0 <= timeout_ms <= 10000"
                    )
            parsed.append(
                RemoteHostConfig(
                    name=name_str,
                    ssh_target=target_str,
                    aliases=aliases_tup,
                    ssh_bin=sbin_str,
                    timeout_ms=tmo_val,
                )
            )
        else:
            raise ConfigError(
                f"remote.hosts[{idx}]: expected string or table, got {type(item).__name__}"
            )
    return tuple(parsed)


def _apply_hotkey_section(cfg: Config, hk: Any) -> None:
    if not isinstance(hk, Mapping):
        raise ConfigError("[hotkey] must be a table/object")
    for k, v in hk.items():
        if k == "only_in_terminals":
            raise ConfigError(
                'hotkey.only_in_terminals has been removed; use hotkey.scope = "terminals" '
                '(or "all" / "coding") instead'
            )
        if v is None:
            continue
        if k == "key":
            cfg.hotkey.key = _as_str(v, "hotkey.key").strip()
            cfg.hotkey._key_explicit = True
        elif k == "trigger_mode":
            cfg.hotkey.trigger_mode = _as_str(v, "hotkey.trigger_mode").strip().lower()
        elif k == "tap_max_ms":
            cfg.hotkey.tap_max_ms = _as_int(v, "hotkey.tap_max_ms")
        elif k == "hold_cancel_ms":
            cfg.hotkey.hold_cancel_ms = _as_int(v, "hotkey.hold_cancel_ms")
            cfg.hotkey._hold_cancel_ms_explicit = True
        elif k == "debounce_ms":
            cfg.hotkey.debounce_ms = _as_int(v, "hotkey.debounce_ms")
        elif k == "scope":
            cfg.hotkey.scope = _as_str(v, "hotkey.scope").strip().lower()
        elif k == "yield_remote_desktop":
            cfg.hotkey.yield_remote_desktop = _as_bool(v, "hotkey.yield_remote_desktop")
        elif k == "ignore_apps":
            cfg.hotkey.ignore_apps = _as_app_patterns(v, "hotkey.ignore_apps")
        else:
            raise ConfigError(f"unknown hotkey option {k!r}")


def _apply_ui_section(cfg: Config, ui: Any) -> None:
    if not isinstance(ui, Mapping):
        raise ConfigError("[ui] must be a table/object")
    for k, v in ui.items():
        if v is None:
            continue
        if k == "language":
            cfg.ui.language = normalize_ui_language(v, "ui.language")
        elif k == "position":
            cfg.ui.position = normalize_ui_position(v, "ui.position")
        else:
            raise ConfigError(f"unknown ui option {k!r}")


def _apply_audio_section(cfg: Config, au: Any) -> None:
    if not isinstance(au, Mapping):
        raise ConfigError("[audio] must be a table/object")
    for k, v in au.items():
        if k == "save_recordings":
            raise ConfigError(
                "audio.save_recordings has moved to [archive]; "
                "use archive.save_audio = true/false under [archive] in config.toml instead"
            )
        if k == "save_recordings_max_count":
            raise ConfigError(
                "audio.save_recordings_max_count has moved to [archive]; "
                "use archive.audio_max_count under [archive] in config.toml instead"
            )
        if v is None:
            continue
        if k == "floor_dbfs":
            cfg.audio.floor_dbfs = _as_float(v, "audio.floor_dbfs")
        elif k == "target_dbfs":
            cfg.audio.target_dbfs = _as_float(v, "audio.target_dbfs")
        elif k == "max_gain_db":
            cfg.audio.max_gain_db = _as_float(v, "audio.max_gain_db")
        elif k == "min_duration_sec":
            cfg.audio.min_duration_sec = _as_float(v, "audio.min_duration_sec")
        elif k == "min_voiced_sec":
            cfg.audio.min_voiced_sec = _as_float(v, "audio.min_voiced_sec")
        elif k == "max_duration_sec":
            cfg.audio.max_duration_sec = _parse_max_duration_sec(v, "audio.max_duration_sec")
        elif k == "wsl_source":
            wsl_val = _as_str(v, "audio.wsl_source").strip().lower()
            if wsl_val == "winmm":
                raise ConfigError(
                    "audio.wsl_source = 'winmm' has been removed; "
                    "use audio.wsl_source = 'wasapi' or 'auto' instead"
                )
            cfg.audio.wsl_source = wsl_val
        elif k == "macos_device":
            cfg.audio.macos_device = _as_str(v, "audio.macos_device").strip()
        elif k == "linux_source":
            cfg.audio.linux_source = _as_str(v, "audio.linux_source").strip()
        elif k == "beep":
            cfg.audio.beep = _as_bool(v, "audio.beep")
        elif k == "tail_drain_sec":
            cfg.audio.tail_drain_sec = _as_float(v, "audio.tail_drain_sec")
        elif k == "silence_trim":
            cfg.audio.silence_trim = _as_str(v, "audio.silence_trim").strip().lower()
        else:
            raise ConfigError(f"unknown audio option {k!r}")


def _apply_archive_section(cfg: Config, arch: Any) -> None:
    if not isinstance(arch, Mapping):
        raise ConfigError("[archive] must be a table/object")
    for k, v in arch.items():
        if v is None:
            continue
        if k == "save_transcripts":
            cfg.archive.save_transcripts = _as_bool(v, "archive.save_transcripts")
        elif k == "save_audio":
            cfg.archive.save_audio = _as_bool(v, "archive.save_audio")
        elif k == "audio_max_count":
            cfg.archive.audio_max_count = _as_int(v, "archive.audio_max_count")
        else:
            raise ConfigError(f"unknown archive option {k!r}")


def _apply_delivery_section(cfg: Config, deliv: Any) -> None:
    if not isinstance(deliv, Mapping):
        raise ConfigError("[delivery] must be a table/object")
    for k, v in deliv.items():
        if v is None:
            continue
        if k == "deferred_paste_timeout_sec":
            cfg.delivery.deferred_paste_timeout_sec = _as_int(v, "delivery.deferred_paste_timeout_sec")
        else:
            raise ConfigError(f"unknown delivery option {k!r}")


def _apply_hotwords_section(cfg: Config, hw: Any) -> None:
    if not isinstance(hw, Mapping):
        raise ConfigError("[hotwords] must be a table/object")
    for k, v in hw.items():
        if v is None:
            continue
        if k == "inline_commands":
            if not isinstance(v, bool):
                raise ConfigError(
                    f"hotwords.inline_commands: expected boolean (true/false), got {v!r}"
                )
            cfg.hotwords.inline_commands = v
        else:
            raise ConfigError(f"unknown hotwords option {k!r}")


def _apply_asr_section(
    cfg: Config,
    asr: Any,
    *,
    env: Mapping[str, str] | None = None,
    home_dir: str | Path | None = None,
) -> None:
    if not isinstance(asr, Mapping):
        raise ConfigError("[asr] must be a table/object")
    prev_asr_provider = cfg.asr.provider
    has_explicit_asr_provider = asr.get("provider") is not None
    has_explicit_asr_model = asr.get("model") is not None and str(asr.get("model")).strip() != ""
    has_explicit_asr_api = asr.get("api") is not None and str(asr.get("api")).strip() != ""
    has_explicit_asr_effort = (
        asr.get("effort") is not None and str(asr.get("effort")).strip() != ""
    )
    has_explicit_asr_base_url = (
        asr.get("base_url") is not None and str(asr.get("base_url")).strip() != ""
    )
    has_explicit_asr_key_env = (
        asr.get("api_key_env") is not None and str(asr.get("api_key_env")).strip() != ""
    )
    for k, v in asr.items():
        if k == "resource_id":
            raise ConfigError(
                "asr.resource_id has been renamed to asr.doubao_resource_id; "
                "please update 'resource_id' to 'doubao_resource_id' under [asr] in config.toml"
            )
        if v is None:
            continue
        if k == "provider":
            cfg.asr.provider = normalize_asr_provider(v)
        elif k == "model":
            cfg.asr.model = _as_str(v, "asr.model").strip()
        elif k == "api":
            cfg.asr.api = _as_str(v, "asr.api").strip().lower()
        elif k == "effort":
            cfg.asr.effort = validate_effort_value(v, "asr.effort", allow_empty=True)
        elif k == "doubao_resource_id":
            cfg.asr.doubao_resource_id = _as_str(v, "asr.doubao_resource_id").strip()
        elif k == "doubao_mode":
            cfg.asr.doubao_mode = _as_str(v, "asr.doubao_mode").strip().lower()
        elif k == "base_url":
            cfg.asr.base_url = _as_str(v, "asr.base_url").strip()
        elif k == "api_key_env":
            cfg.asr.api_key_env = _as_str(v, "asr.api_key_env").strip()
        elif k == "hotwords_file":
            hw_disp = "~/.agent-voice-input/hotwords/personal.txt"
            if env is not None or home_dir is not None:
                try:
                    app_home = resolve_app_home_dir(env, home_dir=home_dir)
                except ConfigError:
                    app_home = None
                if app_home is not None:
                    hw_disp = str(app_home / "hotwords" / "personal.txt")
            raise ConfigError(
                f"asr.hotwords_file has been removed; personal hotwords are now fixed at {hw_disp} "
                "(please remove 'hotwords_file' from [asr] in config.toml)"
            )
        elif k == "timeout_sec":
            cfg.asr.timeout_sec = _as_float(v, "asr.timeout_sec")
        elif k == "max_retries":
            cfg.asr.max_retries = _as_int(v, "asr.max_retries")
        else:
            raise ConfigError(f"unknown asr option {k!r}")
    if has_explicit_asr_provider and cfg.asr.provider != prev_asr_provider:
        if not has_explicit_asr_model:
            cfg.asr.model = ""
        if not has_explicit_asr_api:
            cfg.asr.api = "auto"
        if not has_explicit_asr_effort:
            cfg.asr.effort = ""
        if not has_explicit_asr_base_url:
            cfg.asr.base_url = ""
        if not has_explicit_asr_key_env:
            cfg.asr.api_key_env = ""


def _apply_general_history_section(gh: GeneralHistoryConfig, raw: Any) -> None:
    if not isinstance(raw, Mapping):
        raise ConfigError("[refiner.general_history] must be a table/object")
    for k, v in raw.items():
        if v is None:
            continue
        if k == "enabled":
            gh.enabled = _as_bool(v, "refiner.general_history.enabled")
        elif k == "scope":
            gh.scope = _as_str(v, "refiner.general_history.scope").strip().lower()
        elif k == "max_chars":
            gh.max_chars = _as_int(v, "refiner.general_history.max_chars")
        elif k == "chunk_chars":
            gh.chunk_chars = _as_int(v, "refiner.general_history.chunk_chars")
            gh._chunk_chars_explicit = True
        elif k == "persist":
            gh.persist = _as_str(v, "refiner.general_history.persist").strip().lower()
        else:
            raise ConfigError(f"unknown refiner.general_history option {k!r}")


def _apply_refiner_section(cfg: Config, ref: Any) -> None:
    if not isinstance(ref, Mapping):
        raise ConfigError("[refiner] must be a table/object")
    prev_ref_provider = cfg.refiner.provider
    has_explicit_ref_provider = ref.get("provider") is not None
    has_explicit_ref_model = ref.get("model") is not None and str(ref.get("model")).strip() != ""
    has_explicit_ref_api = ref.get("api") is not None and str(ref.get("api")).strip() != ""
    has_explicit_ref_effort = (
        ref.get("effort") is not None and str(ref.get("effort")).strip() != ""
    )
    has_explicit_ref_base_url = (
        ref.get("base_url") is not None and str(ref.get("base_url")).strip(" ") != ""
    )
    has_explicit_ref_key_env = (
        ref.get("api_key_env") is not None and str(ref.get("api_key_env")).strip() != ""
    )
    for k, v in ref.items():
        if k == "prompt":
            raise ConfigError(
                'refiner.prompt has been removed to protect built-in dictation and tag-safety rules; '
                'use refiner.extra_instructions = ["..."] instead (applies to both two-stage and single-hop pipelines)'
            )
        if k == "max_turns_per_thread":
            raise ConfigError(
                "refiner.max_turns_per_thread has been renamed to refiner.session_max_turns; "
                "please update 'max_turns_per_thread' to 'session_max_turns' under [refiner] in config.toml"
            )
        if v is None:
            continue
        if k == "provider":
            cfg.refiner._configured_as_codex = isinstance(v, str) and v.strip().lower() == "codex"
            cfg.refiner.provider = _normalize_refiner_provider(v)
        elif k == "model":
            cfg.refiner.model = _as_str(v, "refiner.model").strip()
            cfg.refiner._model_explicit = bool(cfg.refiner.model)
        elif k == "api":
            cfg.refiner.api = _as_str(v, "refiner.api").strip().lower()
        elif k == "effort":
            cfg.refiner.effort = validate_effort_value(v, "refiner.effort", allow_empty=True)
            cfg.refiner._effort_explicit = bool(cfg.refiner.effort)
        elif k == "extra_instructions":
            cfg.refiner.extra_instructions = normalize_extra_instructions(
                v, "refiner.extra_instructions"
            )
        elif k == "include_git_status":
            cfg.refiner.include_git_status = _as_bool(v, "refiner.include_git_status")
        elif k == "context_max_chars":
            cfg.refiner.context_max_chars = _as_int(v, "refiner.context_max_chars")
        elif k == "cold_start_fallback":
            cfg.refiner.cold_start_fallback = _as_str(v, "refiner.cold_start_fallback").strip().lower()
        elif k == "base_url":
            cfg.refiner.base_url = _as_str(v, "refiner.base_url").strip(" ")
        elif k == "api_key_env":
            cfg.refiner.api_key_env = _as_str(v, "refiner.api_key_env").strip()
        elif k == "session_max_turns":
            cfg.refiner.session_max_turns = _as_int(v, "refiner.session_max_turns")
        elif k == "timeout_sec":
            cfg.refiner.timeout_sec = _as_float(v, "refiner.timeout_sec")
        elif k == "max_retries":
            cfg.refiner.max_retries = _as_int(v, "refiner.max_retries")
        elif k == "force_on_single_hop":
            cfg.refiner.force_on_single_hop = _as_bool(v, "refiner.force_on_single_hop")
        elif k == "fast":
            if not isinstance(v, bool):
                raise ConfigError(
                    f"refiner.fast: expected boolean (true/false), got {v!r}"
                )
            cfg.refiner.fast = v
        elif k == "general_history":
            _apply_general_history_section(cfg.refiner.general_history, v)
        else:
            raise ConfigError(f"unknown refiner option {k!r}")
    if has_explicit_ref_provider and cfg.refiner.provider != prev_ref_provider:
        if not has_explicit_ref_model:
            cfg.refiner._model_explicit = False
            cfg.refiner.model = (
                ""
                if cfg.refiner.provider in ("auto", "off")
                else DEFAULT_REFINER_MODELS.get(cfg.refiner.provider, "")
            )
        if not has_explicit_ref_api:
            cfg.refiner.api = "auto"
        if not has_explicit_ref_base_url:
            cfg.refiner.base_url = ""
        if not has_explicit_ref_key_env:
            cfg.refiner.api_key_env = ""
        if not has_explicit_ref_effort:
            cfg.refiner._effort_explicit = False
            cfg.refiner.effort = (
                ""
                if cfg.refiner.provider in ("auto", "off")
                else _default_refiner_effort(
                    cfg.refiner.provider, cfg.refiner.model, cfg.refiner.base_url
                )
            )
    elif not cfg.refiner._effort_explicit and cfg.refiner.provider not in ("auto", "off"):
        cfg.refiner.effort = _default_refiner_effort(
            cfg.refiner.provider, cfg.refiner.model, cfg.refiner.base_url
        )


def _apply_remote_section(cfg: Config, rem: Any) -> None:
    if not isinstance(rem, Mapping):
        raise ConfigError("[remote] must be a table/object")
    for k, v in rem.items():
        if v is None:
            continue
        if k == "hosts":
            cfg.remote.hosts = _parse_remote_hosts_value(v)
        elif k == "timeout_ms":
            cfg.remote.timeout_ms = _as_int(v, "remote.timeout_ms")
        elif k == "ssh_bin":
            cfg.remote.ssh_bin = _validate_ssh_bin_str(v, "remote.ssh_bin")
        else:
            raise ConfigError(f"unknown remote option {k!r}")


_SECTION_APPLIERS: dict[str, Callable[[Config, Any], None]] = {
    "hotkey": _apply_hotkey_section,
    "ui": _apply_ui_section,
    "audio": _apply_audio_section,
    "archive": _apply_archive_section,
    "delivery": _apply_delivery_section,
    "hotwords": _apply_hotwords_section,
    "asr": _apply_asr_section,
    "refiner": _apply_refiner_section,
    "remote": _apply_remote_section,
}


def _apply_section_dict(
    cfg: Config,
    data: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    home_dir: str | Path | None = None,
) -> None:
    for k in data:
        if k not in _SECTION_APPLIERS:
            raise ConfigError(f"unknown top-level config section {k!r}")
    for sec_name, applier in _SECTION_APPLIERS.items():
        sec_val = data.get(sec_name)
        if sec_val is not None:
            if sec_name == "asr":
                _apply_asr_section(cfg, sec_val, env=env, home_dir=home_dir)
            else:
                applier(cfg, sec_val)


def _expand_cli_overrides(cli_overrides: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    nested: dict[str, dict[str, Any]] = {}
    for k, v in cli_overrides.items():
        if v is None:
            continue
        if isinstance(v, Mapping):
            sec = nested.setdefault(k, {})
            for sk, sv in v.items():
                if sv is not None:
                    sec[sk] = sv
        elif "." in k:
            sec_name, opt_name = k.split(".", 1)
            nested.setdefault(sec_name, {})[opt_name] = v
        else:
            raise ConfigError(f"invalid CLI override key {k!r}")
    return nested


def _host_matches_domain(url: str, *domains: str) -> bool:
    try:
        host = (urllib.parse.urlsplit(url.strip()).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if not host:
        return False
    return any(host == d or host.endswith(f".{d}") for d in domains)


def is_gemini_native_url(base_url: str) -> bool:
    """Return True when ``base_url`` targets Google's native ``:generateContent`` endpoint."""
    b = base_url.strip().rstrip("/")
    if not b:
        return True
    if _host_matches_domain(b, "googleapis.com"):
        parsed = urllib.parse.urlsplit(b)
        return "/openai" not in (parsed.path or "").lower()
    return False


def _normalize_ascii_hostname(raw_host: str) -> str:
    h = (raw_host or "").strip().rstrip(".")
    if not h:
        return ""
    try:
        return h.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError:
        return h.lower().rstrip(".")


_OPENAI_OFFICIAL_URL_RE = re.compile(
    r"^(?i:https)://(?i:api\.openai\.com)\.?(?::443)?(?P<path>/v1(?:/responses)?)/?\Z"
)


def is_openai_official_url(
    base_url: str,
    *,
    allow_empty: bool = True,
    require_responses_path: bool = False,
) -> bool:
    """Return True only when ``base_url`` strictly targets official ``https://api.openai.com[:443]/v1[/responses]``."""
    raw = base_url if isinstance(base_url, str) else ""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw) or not raw.isascii():
        return False
    b = raw.strip(" ")
    if not b:
        return allow_empty
    m = _OPENAI_OFFICIAL_URL_RE.match(b)
    if m is None:
        return False
    if require_responses_path:
        return m.group("path") == "/v1/responses"
    return True


def is_forbidden_chatgpt_backend_api_url(url: str) -> bool:
    """Return True when ``url`` targets any forbidden ``chatgpt.com/backend-api/*`` route."""
    raw = (url or "").strip()
    if not raw:
        return False
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return False
    host = _normalize_ascii_hostname(parsed.hostname or "")
    if host != "chatgpt.com" and not host.endswith(".chatgpt.com"):
        return False
    unquoted_path = urllib.parse.unquote(parsed.path or "")
    norm_path = posixpath.normpath("/" + unquoted_path.replace("\\", "/")).lower()
    segments = [seg for seg in norm_path.split("/") if seg]
    return "backend-api" in segments


def resolve_deepseek_endpoint_url(base_url: str, endpoint: str) -> str:
    """Resolve DeepSeek ``endpoint`` (e.g. ``/tools/asr`` or ``/models``) preserving proxy path and query."""
    raw = (base_url or "").strip() or DEEPSEEK_DEFAULT_BASE_URL
    ep = "/" + endpoint.strip().lstrip("/")
    parts = urllib.parse.urlsplit(raw)
    path = (parts.path or "").rstrip("/")
    for sfx in ("/tools/asr", "/chat/completions", "/responses", "/models"):
        if path.endswith(sfx):
            path = path[: -len(sfx)]
            break
    if not path and _host_matches_domain(raw, "deepseek.com"):
        path = "/v1"
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, f"{path}{ep}", parts.query, ""))


def is_dashscope_native_multimodal_model(model: str, base_url: str = "") -> bool:
    """Return True when DashScope model/URL uses the native multimodal-generation route."""
    b = base_url.strip().lower().rstrip("/")
    if b.endswith("/generation") or "/multimodal-generation" in b:
        return True
    m = model.strip().lower()
    return (
        m.startswith("qwen-audio-")
        or m.startswith("fun-asr")
        or m.startswith("paraformer")
        or m.startswith("sensevoice")
    )


def _is_dashscope_stream_only_omni_model(model: str) -> bool:
    m = model.strip().lower().split("/", 1)[-1].split(":", 1)[0]
    if not (m.startswith("qwen") and "omni" in m):
        return False
    return "realtime" in m or m.startswith(
        ("qwen-omni", "qwen2-omni", "qwen2.5-omni", "qwen3.5-omni")
    )


def is_dashscope_omni_chat_model(model: str, base_url: str = "") -> bool:
    """Return True when DashScope model supports non-streaming Qwen-Omni chat/completions."""
    if is_dashscope_native_multimodal_model(model, base_url) or _is_dashscope_stream_only_omni_model(model):
        return False
    m = model.strip().lower().split("/", 1)[-1].split(":", 1)[0]
    return m.startswith("qwen") and "omni" in m


def classify_asr_model_api(model: str) -> str | None:
    """Classify known dedicated STT vs multimodal chat-audio models (case-insensitive).

    Returns ``'audio-transcriptions'``, ``'chat-completions'``, or ``None`` if unknown.
    """
    m = model.strip().lower()
    if not m:
        return None
    slug = m.split("/", 1)[-1]
    base_slug = slug.split(":", 1)[0]

    # 1. Dedicated STT signatures (transcribe BEFORE gemini-, -stt/voxtral-mini-3b-2507 BEFORE voxtral-small*)
    if (
        m.startswith(("deepgram/", "assemblyai/", "elevenlabs/", "fish-audio/"))
        or "whisper" in m
        or "transcribe" in m
        or "-stt" in m
        or "_stt" in m
        or base_slug.startswith("stt")
        or base_slug.endswith("stt")
        or "-asr" in m
        or "_asr" in m
        or base_slug.startswith("asr")
        or base_slug.endswith("asr")
        or "parakeet" in m
        or "chirp-" in m
        or "scribe-" in m
        or "sensevoice" in m
        or "telespeech" in m
        or "voxtral-mini-3b-2507" in m
    ):
        return "audio-transcriptions"

    # 2. Multimodal audio-understanding chat models
    if (
        base_slug.startswith("gpt-audio")
        or "-gpt-audio" in m
        or ("gpt-4o" in base_slug and "audio" in base_slug)
        or "-omni" in m
        or "_omni" in m
        or base_slug.endswith("omni")
        or base_slug.startswith("gemini-")
        or base_slug.startswith("muse-")
        or base_slug.startswith("mimo-")
        or base_slug.startswith("voxtral-small")
    ):
        return "chat-completions"

    return None


def resolve_asr_api(
    provider: str,
    model: str,
    api: str = "auto",
    base_url: str = "",
) -> str:
    """Resolve effective Stage 1 ASR wire protocol and reject incompatible combinations."""
    raw_prov = provider.strip().lower()
    prov = ASR_PROVIDER_ALIASES.get(raw_prov, raw_prov)
    req_api = (api or "auto").strip().lower()
    if req_api not in VALID_ASR_APIS:
        raise ConfigError(
            f"asr.api must be one of {sorted(VALID_ASR_APIS)}, got {api!r}"
        )
    eff_model = model.strip() or DEFAULT_ASR_MODELS.get(prov, "")

    if prov == "agy":
        if req_api != "auto":
            raise ConfigError(
                f"asr.api={req_api!r} is incompatible with provider 'agy' "
                "(uses local 'agy acp' protocol; keep asr.api='auto')"
            )
        return "agy-acp"

    if prov == "codex-cli":
        if req_api != "auto":
            raise ConfigError(
                f"asr.api={req_api!r} is incompatible with provider 'codex-cli' "
                "(uses local 'codex app-server' protocol; keep asr.api='auto')"
            )
        return "codex-app-server"

    if prov == "doubao":
        if req_api != "auto":
            raise ConfigError(
                f"asr.api={req_api!r} is incompatible with provider 'doubao' "
                "(uses native Doubao ASR protocol; keep asr.api='auto')"
            )
        return "doubao-native"

    if prov == "deepseek":
        if req_api != "auto":
            raise ConfigError(
                f"asr.api={req_api!r} is incompatible with provider 'deepseek' "
                "(uses native DeepSeek /tools/asr protocol; keep asr.api='auto')"
            )
        return "deepseek-native"

    if prov == "gemini" and is_gemini_native_url(base_url):
        if req_api != "auto":
            raise ConfigError(
                f"asr.api={req_api!r} is incompatible with native 'gemini' :generateContent "
                "(keep asr.api='auto', or use provider='openrouter' / an OpenAI-compatible base_url)"
            )
        return "gemini-native"

    if prov == "dashscope":
        if is_dashscope_native_multimodal_model(eff_model, base_url):
            if req_api != "auto":
                raise ConfigError(
                    f"asr.api={req_api!r} is incompatible with DashScope native multimodal model "
                    f"{eff_model!r} (keep asr.api='auto')"
                )
            return "dashscope-native"
        if req_api == "audio-transcriptions":
            raise ConfigError(
                "asr.api='audio-transcriptions' is not supported by provider 'dashscope'"
            )
        if _is_dashscope_stream_only_omni_model(eff_model):
            raise ConfigError(
                f"DashScope model {eff_model!r} requires streaming/realtime protocol; "
                "use 'qwen3.8-omni-flash' or 'qwen3-omni-flash' for single-hop DashScope ASR"
            )
        return "chat-completions"

    if req_api != "auto":
        return req_api

    classified = classify_asr_model_api(eff_model)
    if classified is not None:
        return classified

    if prov == "openrouter":
        raise ConfigError(
            f"cannot infer asr.api for unknown OpenRouter model {eff_model!r} with asr.api='auto'; "
            "please explicitly set asr.api = 'audio-transcriptions' or 'chat-completions'"
        )
    return "audio-transcriptions"


_HOTKEY_SEP_RE = re.compile(r"[\s_-]+")
_HOTKEY_FKEY_RE = re.compile(r"^f([0-9]+)$")
_HOTKEY_HEX_RE = re.compile(r"^0x([0-9a-f]+)$")

_WINDOWS_UNSUPPORTED_HOTKEYS: frozenset[str] = frozenset({"Fn"})
_MACOS_UNSUPPORTED_HOTKEYS: frozenset[str] = frozenset(
    {"ScrollLock", "Pause", "Insert", "F21", "F22", "F23", "F24"}
)
_LINUX_UNSUPPORTED_HOTKEYS: frozenset[str] = frozenset({"Fn"})

HOTKEY_KEY_ALIASES: dict[str, str] = {
    "rcontrol": "RControl",
    "rctrl": "RControl",
    "rightcontrol": "RControl",
    "rightctrl": "RControl",
    "lcontrol": "LControl",
    "lctrl": "LControl",
    "leftcontrol": "LControl",
    "leftctrl": "LControl",
    "control": "LControl",
    "ctrl": "LControl",
    "ralt": "RAlt",
    "rightalt": "RAlt",
    "rmenu": "RAlt",
    "roption": "ROption",
    "rightoption": "ROption",
    "lalt": "LAlt",
    "leftalt": "LAlt",
    "lmenu": "LAlt",
    "alt": "LAlt",
    "loption": "LOption",
    "leftoption": "LOption",
    "option": "LOption",
    "rshift": "RShift",
    "rightshift": "RShift",
    "lshift": "LShift",
    "leftshift": "LShift",
    "shift": "LShift",
    "rcommand": "RCommand",
    "rcmd": "RCommand",
    "rightcommand": "RCommand",
    "rightcmd": "RCommand",
    "rwin": "RCommand",
    "rsuper": "RCommand",
    "rightwin": "RCommand",
    "rightsuper": "RCommand",
    "lcommand": "LCommand",
    "lcmd": "LCommand",
    "leftcommand": "LCommand",
    "leftcmd": "LCommand",
    "lwin": "LCommand",
    "lsuper": "LCommand",
    "leftwin": "LCommand",
    "leftsuper": "LCommand",
    "command": "LCommand",
    "cmd": "LCommand",
    "win": "LCommand",
    "super": "LCommand",
    "fn": "Fn",
    "function": "Fn",
    "globe": "Fn",
    "capslock": "CapsLock",
    "scrolllock": "ScrollLock",
    "pause": "Pause",
    "insert": "Insert",
    "space": "Space",
}


def normalize_hotkey_key(raw: Any, name: str = "hotkey.key") -> str:
    """Validate and normalize a hotkey key name across Windows/macOS aliases, F1..F24, and hex 0x00..0xFF."""
    s = _as_str(raw, name).strip()
    if not s:
        raise ConfigError(f"{name} must not be empty")
    compact = _HOTKEY_SEP_RE.sub("", s.lower())
    if canon := HOTKEY_KEY_ALIASES.get(compact):
        return canon
    if m_fn := _HOTKEY_FKEY_RE.match(compact):
        fn = int(m_fn.group(1), 10)
        if 1 <= fn <= 24:
            return f"F{fn}"
    if m_hex := _HOTKEY_HEX_RE.match(compact):
        hex_val = int(m_hex.group(1), 16)
        if 0 <= hex_val <= 0xFF:
            return f"0x{hex_val:02X}"
    raise ConfigError(
        f"{name}: unsupported hotkey {raw!r} "
        "(supported: RControl, LControl, RAlt/ROption, LAlt/LOption, RShift, LShift, "
        "RCommand/RWin, LCommand/LWin, Fn, CapsLock, ScrollLock, Pause, Insert, Space, "
        "F1..F24, or hex 0x00..0xFF)"
    )


def validate_hotkey_for_platform(raw: Any, platform: str, name: str = "hotkey.key") -> str:
    """Validate a hotkey against host platform capabilities while keeping ``load_config`` cross-platform."""
    canon = normalize_hotkey_key(raw, name)
    plat = (platform or "").strip().lower()
    if plat in ("wsl", "wsl2", "windows", "win32"):
        if canon in _WINDOWS_UNSUPPORTED_HOTKEYS:
            raise ConfigError(
                f"{name}: {raw!r} (normalized {canon!r}) is not supported on Windows/WSL2 "
                "(supported on Windows/WSL2: RControl, LControl, RAlt, LAlt, RShift, LShift, "
                "RCommand/RWin, LCommand/LWin, CapsLock, ScrollLock, Pause, Insert, Space, "
                "F1..F24, or hex 0x00..0xFF)"
            )
    elif plat in ("darwin", "macos", "mac"):
        if canon in _MACOS_UNSUPPORTED_HOTKEYS:
            raise ConfigError(
                f"{name}: {raw!r} (normalized {canon!r}) is not supported on macOS "
                "(supported on macOS: RControl, LControl, ROption/RAlt, LOption/LAlt, RShift, LShift, "
                "RCommand, LCommand, Fn/Globe, CapsLock, Space, F1..F20, or hex 0x00..0xFF)"
            )
    elif plat in ("linux", "linux-desktop", "ubuntu"):
        if canon in _LINUX_UNSUPPORTED_HOTKEYS:
            raise ConfigError(
                f"{name}: {raw!r} (normalized {canon!r}) is not supported on Linux "
                "(supported on Linux: RControl, LControl, RAlt, LAlt, RShift, LShift, "
                "RCommand/RSuper, LCommand/LSuper, CapsLock, ScrollLock, Pause, Insert, Space, "
                "F1..F24, or hex 0x00..0xFF)"
            )
    return canon


def _validate_hotkey_config(cfg: Config) -> None:
    cfg.hotkey.key = normalize_hotkey_key(cfg.hotkey.key, "hotkey.key")
    if cfg.hotkey.trigger_mode not in VALID_TRIGGER_MODES:
        raise ConfigError(
            f"hotkey.trigger_mode must be one of {sorted(VALID_TRIGGER_MODES)}, "
            f"got {cfg.hotkey.trigger_mode!r}"
        )
    if (
        isinstance(cfg.hotkey.tap_max_ms, bool)
        or not isinstance(cfg.hotkey.tap_max_ms, int)
        or cfg.hotkey.tap_max_ms < MIN_TAP_MAX_MS
    ):
        raise ConfigError(f"hotkey.tap_max_ms must be >= {MIN_TAP_MAX_MS}")
    if (
        isinstance(cfg.hotkey.hold_cancel_ms, bool)
        or not isinstance(cfg.hotkey.hold_cancel_ms, int)
        or cfg.hotkey.hold_cancel_ms < 0
    ):
        raise ConfigError("hotkey.hold_cancel_ms must be >= 0")
    if cfg.hotkey.hold_cancel_ms > 0:
        if cfg.hotkey._hold_cancel_ms_explicit:
            if cfg.hotkey.hold_cancel_ms <= cfg.hotkey.tap_max_ms:
                raise ConfigError(
                    "hotkey.hold_cancel_ms must be 0 (disabled) or > hotkey.tap_max_ms"
                )
        else:
            cfg.hotkey.hold_cancel_ms = max(
                DEFAULT_HOLD_CANCEL_MS,
                cfg.hotkey.tap_max_ms + DEFAULT_HOLD_DEADZONE_MS,
            )
    if cfg.hotkey.debounce_ms < 0:
        raise ConfigError("hotkey.debounce_ms must be >= 0")
    if not isinstance(cfg.hotkey.scope, str) or cfg.hotkey.scope not in VALID_HOTKEY_SCOPES:
        raise ConfigError(
            f"hotkey.scope must be one of {sorted(VALID_HOTKEY_SCOPES)}, "
            f"got {cfg.hotkey.scope!r}"
        )
    if not isinstance(cfg.hotkey.yield_remote_desktop, bool):
        raise ConfigError(
            f"hotkey.yield_remote_desktop: invalid boolean value {cfg.hotkey.yield_remote_desktop!r}"
        )
    cfg.hotkey.ignore_apps = _as_app_patterns(cfg.hotkey.ignore_apps, "hotkey.ignore_apps")


def _validate_ui_config(cfg: Config) -> None:
    cfg.ui.language = normalize_ui_language(cfg.ui.language, "ui.language")
    cfg.ui.position = normalize_ui_position(cfg.ui.position, "ui.position")


def _validate_audio_config(cfg: Config) -> None:
    if cfg.audio.wsl_source == "winmm":
        raise ConfigError(
            "audio.wsl_source = 'winmm' has been removed; "
            "use audio.wsl_source = 'wasapi' or 'auto' instead"
        )
    if cfg.audio.wsl_source not in VALID_WSL_SOURCES:
        raise ConfigError(
            f"audio.wsl_source must be one of {sorted(VALID_WSL_SOURCES)}, "
            f"got {cfg.audio.wsl_source!r}"
        )
    if (
        not isinstance(cfg.audio.silence_trim, str)
        or cfg.audio.silence_trim not in VALID_SILENCE_TRIM
    ):
        raise ConfigError(
            f"audio.silence_trim must be one of {sorted(VALID_SILENCE_TRIM)}, "
            f"got {cfg.audio.silence_trim!r}"
        )
    if not cfg.audio.macos_device or not cfg.audio.macos_device.strip():
        raise ConfigError("audio.macos_device must not be empty")
    if not cfg.audio.linux_source or not cfg.audio.linux_source.strip():
        raise ConfigError("audio.linux_source must not be empty")
    if cfg.audio.min_duration_sec < 0 or cfg.audio.min_voiced_sec < 0:
        raise ConfigError("audio min_duration_sec and min_voiced_sec must be >= 0")
    if (
        isinstance(cfg.audio.max_duration_sec, bool)
        or not isinstance(cfg.audio.max_duration_sec, (int, float))
        or not math.isfinite(cfg.audio.max_duration_sec)
        or cfg.audio.max_duration_sec < 0.0
    ):
        raise ConfigError("audio.max_duration_sec must be >= 0")
    if not (-120.0 <= cfg.audio.floor_dbfs < cfg.audio.target_dbfs <= 0.0):
        raise ConfigError(
            "audio dBFS bounds must satisfy -120.0 <= floor_dbfs < target_dbfs <= 0.0"
        )
    if not (0.0 <= cfg.audio.max_gain_db <= 120.0):
        raise ConfigError("audio.max_gain_db must satisfy 0.0 <= max_gain_db <= 120.0")
    if cfg.audio.tail_drain_sec is not None and not (0.0 <= cfg.audio.tail_drain_sec <= 5.0):
        raise ConfigError("audio.tail_drain_sec must satisfy 0.0 <= tail_drain_sec <= 5.0")


def _validate_archive_config(cfg: Config) -> None:
    if not isinstance(cfg.archive.save_transcripts, bool):
        raise ConfigError(
            f"archive.save_transcripts: invalid boolean value {cfg.archive.save_transcripts!r}"
        )
    if not isinstance(cfg.archive.save_audio, bool):
        raise ConfigError(
            f"archive.save_audio: invalid boolean value {cfg.archive.save_audio!r}"
        )
    if (
        isinstance(cfg.archive.audio_max_count, bool)
        or not isinstance(cfg.archive.audio_max_count, int)
        or cfg.archive.audio_max_count < 0
    ):
        raise ConfigError("archive.audio_max_count must be an integer >= 0 (0 = unlimited)")


def _validate_asr_config(cfg: Config, *, env: Mapping[str, str] | None = None) -> None:
    if cfg.asr.provider not in VALID_ASR_PROVIDERS:
        raise ConfigError(
            f"asr.provider must be one of {sorted(VALID_ASR_PROVIDERS)}, got {cfg.asr.provider!r}"
        )
    if cfg.asr.api not in VALID_ASR_APIS:
        raise ConfigError(
            f"asr.api must be one of {sorted(VALID_ASR_APIS)}, got {cfg.asr.api!r}"
        )
    cfg.asr.effort = validate_effort_value(cfg.asr.effort, "asr.effort", allow_empty=True)
    if cfg.asr.doubao_mode not in VALID_DOUBAO_MODES:
        raise ConfigError(
            f"asr.doubao_mode must be one of {sorted(VALID_DOUBAO_MODES)}, "
            f"got {cfg.asr.doubao_mode!r}"
        )
    if cfg.asr.timeout_sec <= 0:
        raise ConfigError("asr.timeout_sec must be > 0")
    if (
        isinstance(cfg.asr.max_retries, bool)
        or not isinstance(cfg.asr.max_retries, int)
        or not (0 <= cfg.asr.max_retries <= 10)
    ):
        raise ConfigError("asr.max_retries must satisfy 0 <= max_retries <= 10")
    if is_forbidden_chatgpt_backend_api_url(cfg.asr.base_url):
        raise ConfigError(
            "asr.base_url must not target chatgpt.com/backend-api/* (unsupported private endpoint)"
        )
    if cfg.asr.provider == "agy":
        if cfg.asr.base_url.strip():
            raise ConfigError(
                "asr.base_url is not allowed when asr.provider is 'agy' "
                "(uses local 'agy acp' stdio JSON-RPC; "
                "use asr.provider = 'gemini' or 'openai-compatible' for custom endpoints)"
            )
        if cfg.asr.api_key_env.strip():
            raise ConfigError(
                "asr.api_key_env is not allowed when asr.provider is 'agy' "
                "(uses local Antigravity CLI login; "
                "use asr.provider = 'gemini' for API key billing)"
            )
        if cfg.refiner.force_on_single_hop:
            raise ConfigError(
                "refiner.force_on_single_hop=true is incompatible with asr.provider='agy' "
                "(agy is a single-hop native audio provider and does not support a separate Stage 2 pass)"
            )
        if not is_allowed_agy_audio_model(cfg.asr.model):
            raise ConfigError(
                f"unsupported agy audio model {cfg.asr.model.strip()!r} "
                "(only Gemini models are allowed; Claude and Orchestrator models are rejected)"
            )
    if cfg.asr.provider == "codex-cli":
        if cfg.asr.base_url.strip():
            raise ConfigError(
                "asr.base_url is not allowed when asr.provider is 'codex-cli' "
                "(uses local 'codex app-server' with official ChatGPT subscription; "
                "use asr.provider = 'openai' or 'openai-compatible' for custom endpoints)"
            )
        if cfg.asr.api_key_env.strip():
            raise ConfigError(
                "asr.api_key_env is not allowed when asr.provider is 'codex-cli' "
                "(uses local Codex CLI ChatGPT login; "
                "use asr.provider = 'openai' for API key billing)"
            )
        if cfg.refiner.force_on_single_hop:
            raise ConfigError(
                "refiner.force_on_single_hop=true is incompatible with asr.provider='codex-cli' "
                "(codex-cli is a single-hop native audio provider and does not support a separate Stage 2 pass)"
            )
    if cfg.asr.provider == "openai-compatible" and not cfg.asr.base_url.strip():
        raise ConfigError(
            "asr.base_url must be explicitly set when asr.provider is 'openai-compatible' "
            "(use asr.provider='openai' for the official OpenAI API)"
        )

    if cfg.asr.provider != "auto":
        resolve_asr_api(
            cfg.asr.provider,
            cfg.asr.effective_model(cfg.asr.provider),
            cfg.asr.api,
            cfg.asr.base_url,
        )
    else:
        auto_prov = _infer_provider_from_explicit_asr_hints(cfg.asr)
        if auto_prov is None and env is not None:
            creds = resolve_credentials(cfg, env)
            if any(
                getattr(creds, k) is not None
                for k in (
                    "asr_custom",
                    "dashscope",
                    "doubao_key",
                    "openrouter",
                    "gemini",
                    "openai",
                    "deepseek",
                    "groq",
                    "siliconflow",
                )
            ) or cfg.asr.base_url.strip():
                auto_prov = select_asr_provider(cfg, creds)
        if auto_prov is not None:
            if auto_prov == "openai-compatible" and not cfg.asr.base_url.strip():
                raise ConfigError(
                    "asr.base_url must be explicitly set when asr.provider resolves to "
                    "'openai-compatible' (set asr.base_url or choose a built-in asr.provider)"
                )
            resolve_asr_api(
                auto_prov,
                cfg.asr.effective_model(auto_prov),
                cfg.asr.api,
                cfg.asr.base_url,
            )


def _validate_refiner_config(cfg: Config, *, env: Mapping[str, str] | None = None) -> None:
    if cfg.refiner.provider not in VALID_REFINER_PROVIDERS:
        raise ConfigError(
            f"refiner.provider must be one of {sorted(VALID_REFINER_PROVIDERS)}, "
            f"got {cfg.refiner.provider!r}"
        )
    cfg.refiner.effective_api(cfg.refiner.provider)
    cfg.refiner.effort = validate_effort_value(
        cfg.refiner.effort, "refiner.effort", allow_empty=True
    )
    cfg.refiner.extra_instructions = normalize_extra_instructions(
        cfg.refiner.extra_instructions, "refiner.extra_instructions"
    )
    if not isinstance(cfg.refiner.include_git_status, bool):
        raise ConfigError(
            f"refiner.include_git_status: invalid boolean value {cfg.refiner.include_git_status!r}"
        )
    if not isinstance(cfg.refiner.fast, bool):
        raise ConfigError(
            f"refiner.fast: invalid boolean value {cfg.refiner.fast!r}"
        )
    if (
        isinstance(cfg.refiner.context_max_chars, bool)
        or not isinstance(cfg.refiner.context_max_chars, int)
        or cfg.refiner.context_max_chars < 0
    ):
        raise ConfigError("refiner.context_max_chars must be an integer >= 0")
    if (
        not isinstance(cfg.refiner.cold_start_fallback, str)
        or cfg.refiner.cold_start_fallback not in VALID_COLD_START_FALLBACKS
    ):
        raise ConfigError(
            f"refiner.cold_start_fallback must be one of {sorted(VALID_COLD_START_FALLBACKS)}, "
            f"got {cfg.refiner.cold_start_fallback!r}"
        )
    if is_forbidden_chatgpt_backend_api_url(cfg.refiner.base_url):
        raise ConfigError(
            "refiner.base_url must not target chatgpt.com/backend-api/* "
            "(unsupported private endpoint; use refiner.provider = 'chatgpt' with 'agent-voice-input auth login')"
        )
    if cfg.refiner.provider == "chatgpt":
        if cfg.refiner.base_url.strip():
            raise ConfigError(
                "refiner.base_url is not allowed when refiner.provider is 'chatgpt' "
                "(ChatGPT OAuth tokens are locked to official https://api.openai.com/v1; "
                "use refiner.provider = 'openai' or 'openai-compatible' for custom endpoints)"
            )
        if cfg.refiner.api_key_env.strip():
            raise ConfigError(
                "refiner.api_key_env is not allowed when refiner.provider is 'chatgpt' "
                "(uses OAuth via 'agent-voice-input auth login'; "
                "use refiner.provider = 'openai' for API key billing)"
            )
    if cfg.refiner.provider == "codex-cli":
        if cfg.refiner.base_url.strip():
            raise ConfigError(
                "refiner.base_url is not allowed when refiner.provider is 'codex-cli' "
                "(uses local 'codex app-server' with official ChatGPT subscription; "
                "use refiner.provider = 'openai' or 'openai-compatible' for custom endpoints)"
            )
        if cfg.refiner.api_key_env.strip():
            raise ConfigError(
                "refiner.api_key_env is not allowed when refiner.provider is 'codex-cli' "
                "(uses local Codex CLI ChatGPT login; "
                "use refiner.provider = 'openai' for API key billing)"
            )
    if cfg.refiner.provider == "openai-compatible":
        if not cfg.refiner.base_url.strip():
            raise ConfigError(
                "refiner.base_url must be explicitly set when refiner.provider is 'openai-compatible'"
            )
        if not cfg.refiner.model.strip():
            raise ConfigError(
                "refiner.model must be explicitly set when refiner.provider is 'openai-compatible'"
            )
    elif cfg.refiner.provider == "auto":
        auto_ref_prov = _infer_provider_from_explicit_refiner_hints(cfg.refiner)
        if auto_ref_prov is not None:
            if auto_ref_prov == "openai-compatible":
                if not cfg.refiner.base_url.strip():
                    raise ConfigError(
                        "refiner.base_url must be explicitly set when refiner.provider resolves to 'openai-compatible'"
                    )
                if not cfg.refiner.model.strip():
                    raise ConfigError(
                        "refiner.model must be explicitly set when refiner.provider resolves to 'openai-compatible'"
                    )
            cfg.refiner.effective_api(auto_ref_prov)
        elif env is not None and cfg.refiner.api.strip().lower() != "auto":
            creds_ref = resolve_credentials(cfg, env)
            resolved_ref = select_refiner_provider(cfg, creds_ref, env)
            if resolved_ref != "off":
                cfg.refiner.effective_api(resolved_ref)
    if cfg.refiner.fast and cfg.asr.provider != "codex-cli":
        if cfg.refiner.provider == "auto":
            if cfg.refiner.api.strip().lower() == "chat-completions":
                raise ConfigError(
                    "refiner.fast=true is incompatible with refiner.api='chat-completions' "
                    "(only supported for 'codex-cli', 'chatgpt', and official OpenAI '/v1/responses')"
                )
            auto_fast_prov = _infer_provider_from_explicit_refiner_hints(cfg.refiner)
            if auto_fast_prov is not None and not cfg.refiner.supports_fast(auto_fast_prov):
                raise ConfigError(
                    f"refiner.fast=true is not supported for provider {auto_fast_prov!r} "
                    "with the configured refiner.base_url / refiner.api "
                    "(supported: 'codex-cli', 'chatgpt', and official OpenAI '/v1/responses')"
                )
            if auto_fast_prov is None and not is_openai_official_url(cfg.refiner.base_url):
                raise ConfigError(
                    "refiner.fast=true is not supported with an invalid refiner.base_url "
                    "(supported: 'codex-cli', 'chatgpt', and official OpenAI '/v1/responses')"
                )
        elif not cfg.refiner.supports_fast(cfg.refiner.provider):
            if cfg.refiner.provider == "openai" and not is_openai_official_url(cfg.refiner.base_url):
                raise ConfigError(
                    "refiner.fast=true is only supported on official https://api.openai.com/v1/responses "
                    "(custom refiner.base_url is not allowed with fast=true)"
                )
            if cfg.refiner.provider == "openai":
                raise ConfigError(
                    "refiner.fast=true requires refiner.api='responses' (or 'auto') for provider 'openai'; "
                    "incompatible with 'chat-completions'"
                )
            raise ConfigError(
                f"refiner.fast=true is not supported for provider {cfg.refiner.provider!r} "
                "(supported providers: 'codex-cli', 'chatgpt', official OpenAI '/v1/responses', or 'auto')"
            )
    if (
        isinstance(cfg.refiner.session_max_turns, bool)
        or not isinstance(cfg.refiner.session_max_turns, int)
        or cfg.refiner.session_max_turns < 0
    ):
        raise ConfigError("refiner.session_max_turns must be >= 0")
    if cfg.refiner.timeout_sec <= 0:
        raise ConfigError("refiner.timeout_sec must be > 0")
    if (
        isinstance(cfg.refiner.max_retries, bool)
        or not isinstance(cfg.refiner.max_retries, int)
        or not (0 <= cfg.refiner.max_retries <= 10)
    ):
        raise ConfigError("refiner.max_retries must satisfy 0 <= max_retries <= 10")
    _validate_general_history_config(cfg.refiner.general_history)


def _validate_general_history_config(gh: Any) -> None:
    if not isinstance(gh, GeneralHistoryConfig):
        raise ConfigError("[refiner.general_history] must be a GeneralHistoryConfig")
    if not isinstance(gh.enabled, bool):
        raise ConfigError(
            f"refiner.general_history.enabled: invalid boolean value {gh.enabled!r}"
        )
    if not isinstance(gh.scope, str):
        raise ConfigError(
            f"refiner.general_history.scope: expected string, got {type(gh.scope).__name__}"
        )
    norm_scope = gh.scope.strip().lower()
    if norm_scope not in VALID_GENERAL_HISTORY_SCOPES:
        raise ConfigError(
            f"refiner.general_history.scope must be one of {sorted(VALID_GENERAL_HISTORY_SCOPES)}, "
            f"got {gh.scope!r}"
        )
    gh.scope = norm_scope
    if (
        isinstance(gh.max_chars, bool)
        or not isinstance(gh.max_chars, int)
        or not (MIN_GENERAL_HISTORY_MAX_CHARS <= gh.max_chars <= MAX_GENERAL_HISTORY_MAX_CHARS)
    ):
        raise ConfigError(
            f"refiner.general_history.max_chars must be an integer in "
            f"{MIN_GENERAL_HISTORY_MAX_CHARS}..{MAX_GENERAL_HISTORY_MAX_CHARS}"
        )
    if isinstance(gh.chunk_chars, bool) or not isinstance(gh.chunk_chars, int):
        raise ConfigError("refiner.general_history.chunk_chars must be an integer")
    if not gh._chunk_chars_explicit and gh.chunk_chars > gh.max_chars:
        gh.chunk_chars = max(
            MIN_GENERAL_HISTORY_CHUNK_CHARS,
            min(DEFAULT_GENERAL_HISTORY_CHUNK_CHARS, gh.max_chars // 4),
        )
    if not (MIN_GENERAL_HISTORY_CHUNK_CHARS <= gh.chunk_chars <= gh.max_chars):
        raise ConfigError(
            f"refiner.general_history.chunk_chars must satisfy "
            f"{MIN_GENERAL_HISTORY_CHUNK_CHARS} <= chunk_chars <= max_chars"
        )
    if not isinstance(gh.persist, str):
        raise ConfigError(
            f"refiner.general_history.persist: expected string, got {type(gh.persist).__name__}"
        )
    norm_persist = gh.persist.strip().lower()
    if norm_persist not in VALID_GENERAL_HISTORY_PERSIST:
        raise ConfigError(
            f"refiner.general_history.persist must be one of {sorted(VALID_GENERAL_HISTORY_PERSIST)}, "
            f"got {gh.persist!r}"
        )
    gh.persist = norm_persist


def _validate_remote_config(cfg: Config) -> None:
    if (
        isinstance(cfg.remote.timeout_ms, bool)
        or not isinstance(cfg.remote.timeout_ms, int)
        or not (0 <= cfg.remote.timeout_ms <= 10000)
    ):
        raise ConfigError("remote.timeout_ms must satisfy 0 <= timeout_ms <= 10000")
    cfg.remote.ssh_bin = _validate_ssh_bin_str(cfg.remote.ssh_bin, "remote.ssh_bin")
    cfg.remote.hosts = _parse_remote_hosts_value(cfg.remote.hosts)
    seen_remote_keys: dict[str, str] = {}
    for h in cfg.remote.hosts:
        for key_label in (h.name, *h.aliases):
            prev_owner = seen_remote_keys.get(key_label)
            if prev_owner is not None and prev_owner != h.name:
                raise ConfigError(
                    f"remote.hosts: duplicate host name or alias {key_label!r} "
                    f"(shared by {prev_owner!r} and {h.name!r})"
                )
            seen_remote_keys[key_label] = h.name
        if seen_remote_keys.get(h.name) == h.name and sum(1 for x in cfg.remote.hosts if x.name == h.name) > 1:
            raise ConfigError(f"remote.hosts: duplicate host name {h.name!r}")


def _validate_delivery_config(cfg: Config) -> None:
    v = cfg.delivery.deferred_paste_timeout_sec
    if isinstance(v, bool) or not isinstance(v, int) or (v != 0 and not (MIN_DEFERRED_PASTE_TIMEOUT_SEC <= v <= MAX_DEFERRED_PASTE_TIMEOUT_SEC)):
        raise ConfigError(
            f"delivery.deferred_paste_timeout_sec must be 0 (disabled) or an integer between {MIN_DEFERRED_PASTE_TIMEOUT_SEC} and {MAX_DEFERRED_PASTE_TIMEOUT_SEC}"
        )


def _validate_hotwords_config(cfg: Config) -> None:
    if not isinstance(cfg.hotwords, HotwordsConfig):
        raise ConfigError("[hotwords] must be a HotwordsConfig")
    if not isinstance(cfg.hotwords.inline_commands, bool):
        raise ConfigError(
            f"hotwords.inline_commands: invalid boolean value {cfg.hotwords.inline_commands!r}"
        )


def _validate_config(cfg: Config, *, env: Mapping[str, str] | None = None) -> None:
    _validate_hotkey_config(cfg)
    _validate_ui_config(cfg)
    _validate_audio_config(cfg)
    _validate_archive_config(cfg)
    _validate_delivery_config(cfg)
    _validate_hotwords_config(cfg)
    _validate_asr_config(cfg, env=env)
    _validate_refiner_config(cfg, env=env)
    _validate_remote_config(cfg)


def _config_file_source_kind(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".json":
        return "json"
    if suffix == ".toml":
        return "toml"
    return "other"


def _load_config_file(path: Path) -> dict[str, Any]:
    is_json = path.suffix.lower() == ".json"
    kind = _config_file_source_kind(path)
    try:
        raw_text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ConfigError(
            f"cannot decode config file {path} as UTF-8 (byte offset {exc.start}): {exc.reason}",
            source_kind=kind,
            source_path=str(path),
        ) from None
    except OSError as exc:
        raise ConfigError(
            f"cannot read config file {path}: {exc}",
            source_kind=kind,
            source_path=str(path),
        ) from None
    if is_json:
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ConfigError(
                f"{path}: invalid JSON at line {exc.lineno}: {exc.msg}",
                source_kind="json",
                source_path=str(path),
            ) from None
        if not isinstance(parsed, dict):
            raise ConfigError(
                f"{path}: JSON config root must be an object",
                source_kind="json",
                source_path=str(path),
            )
        return parsed
    try:
        return parse_toml(raw_text)
    except ConfigError as exc:
        raise ConfigError(
            f"{path}: {exc}",
            source_kind=kind,
            source_path=str(path),
        ) from None


def load_config(
    *,
    config_path: str | Path | None = None,
    cli_overrides: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    env_paths: Sequence[str | Path] | None = None,
    home_dir: str | Path | None = None,
    load_default_env_files: bool = True,
    is_macbook: bool | None = None,
) -> tuple[Config, dict[str, str]]:
    """Load merged ``(Config, merged_env)`` following CLI > config file > defaults."""
    effective_env = (
        load_env_files(env, env_paths=env_paths, config_path=config_path, home_dir=home_dir)
        if load_default_env_files
        else dict(os.environ if env is None else env)
    )
    home_for_expand = Path(home_dir) if home_dir is not None else None
    src_bootstrap = os.environ if env is None else env

    chosen_path: Path | None = None
    if config_path is not None and str(config_path).strip():
        chosen_path = expand_user_path(config_path, env=effective_env, home_dir=home_for_expand)
        if not chosen_path.is_file():
            raise ConfigError(f"config file does not exist: {chosen_path}")
    elif src_bootstrap.get("AGENT_VOICE_INPUT_CONFIG", "").strip():
        chosen_path = expand_user_path(
            src_bootstrap["AGENT_VOICE_INPUT_CONFIG"], env=effective_env, home_dir=home_for_expand
        )
        if not chosen_path.is_file():
            raise ConfigError(f"AGENT_VOICE_INPUT_CONFIG file does not exist: {chosen_path}")
    else:
        for candidate in default_config_file_candidates(env, home_dir=home_dir):
            if candidate.is_file():
                chosen_path = candidate
                break

    cfg = Config()
    if chosen_path is not None:
        chosen_kind = _config_file_source_kind(chosen_path)
        file_data = _load_config_file(chosen_path)
        try:
            _apply_section_dict(cfg, file_data, env=env, home_dir=home_dir)
        except ConfigError as exc:
            if not exc.source_kind:
                exc.source_kind = chosen_kind
                exc.source_path = str(chosen_path)
            raise
        cfg.config_path = str(chosen_path)

    if cli_overrides:
        _apply_section_dict(cfg, _expand_cli_overrides(cli_overrides), env=env, home_dir=home_dir)

    if not cfg.hotkey._key_explicit:
        on_macbook = _is_macbook_laptop() if is_macbook is None else bool(is_macbook)
        if on_macbook:
            cfg.hotkey.key = "RCommand"

    if cfg.refiner.provider not in ("auto", "off"):
        if not cfg.refiner.model.strip():
            cfg.refiner.model = DEFAULT_REFINER_MODELS.get(cfg.refiner.provider, "")
        if not cfg.refiner._effort_explicit:
            cfg.refiner.effort = _default_refiner_effort(
                cfg.refiner.provider, cfg.refiner.model, cfg.refiner.base_url
            )

    val_env: Mapping[str, str] | None = (
        effective_env
        if (env is not None or home_dir is None)
        else dict(effective_env, HOME=str(home_dir))
    )
    try:
        _validate_config(cfg, env=val_env)
    except ConfigError as exc:
        if chosen_path is not None and not cli_overrides and not exc.source_kind:
            exc.source_kind = _config_file_source_kind(chosen_path)
            exc.source_path = str(chosen_path)
        raise
    return cfg, effective_env


# ---------------------------------------------------------------------------
# Credential resolution & provider auto-selection
# ---------------------------------------------------------------------------


def _first_present_credential(
    env: Mapping[str, str], candidates: Sequence[str]
) -> CredentialItem | None:
    for var_name in candidates:
        val = env.get(var_name)
        if val is not None and val.strip():
            return CredentialItem(value=val.strip(), source_env=var_name)
    return None


def resolve_credentials(
    cfg: Config | None, env: Mapping[str, str] | None = None
) -> ProviderCredentials:
    """Resolve provider credentials strictly honoring canonical vendor env priority."""
    src_env = os.environ if env is None else env
    asr_custom: CredentialItem | None = None
    refiner_custom: CredentialItem | None = None
    if cfg is not None:
        if cfg.asr.api_key_env.strip():
            asr_custom = _first_present_credential(src_env, (cfg.asr.api_key_env.strip(),))
        if cfg.refiner.api_key_env.strip():
            refiner_custom = _first_present_credential(src_env, (cfg.refiner.api_key_env.strip(),))

    return ProviderCredentials(
        dashscope=_first_present_credential(src_env, CREDENTIAL_ENV_ORDER["dashscope"]),
        deepseek=_first_present_credential(src_env, CREDENTIAL_ENV_ORDER["deepseek"]),
        volcengine=_first_present_credential(src_env, CREDENTIAL_ENV_ORDER["volcengine"]),
        doubao_app_id=_first_present_credential(src_env, CREDENTIAL_ENV_ORDER["doubao_app_id"]),
        doubao_key=_first_present_credential(src_env, CREDENTIAL_ENV_ORDER["doubao_key"]),
        openrouter=_first_present_credential(src_env, CREDENTIAL_ENV_ORDER["openrouter"]),
        gemini=_first_present_credential(src_env, CREDENTIAL_ENV_ORDER["gemini"]),
        openai=_first_present_credential(src_env, CREDENTIAL_ENV_ORDER["openai"]),
        groq=_first_present_credential(src_env, CREDENTIAL_ENV_ORDER["groq"]),
        siliconflow=_first_present_credential(src_env, CREDENTIAL_ENV_ORDER["siliconflow"]),
        asr_custom=asr_custom,
        refiner_custom=refiner_custom,
    )


def _is_other_user_tilde(raw: str) -> bool:
    return raw.startswith("~") and raw != "~" and not raw.startswith("~/") and not raw.startswith("~\\")


def is_hermetic_env(env: Mapping[str, str] | None) -> bool:
    """Return True when ``env`` is an isolated test mapping rather than the host environment."""
    return _os_compat.is_hermetic_env(env)


def resolve_oauth_auth_dir(env: Mapping[str, str] | None = None) -> Path | None:
    """Resolve ``<app_home>/auth`` without leaking host ``HOME`` into hermetic dicts."""
    try:
        app_home = resolve_app_home_dir(env)
    except ConfigError:
        return None
    if app_home is None:
        return None
    return app_home / "auth"


def inspect_chatgpt_oauth_status(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Pure-offline, redacted inspection of ``<app_home>/auth/chatgpt.json`` (never touches ``~/.codex``)."""
    from .openai_oauth import DEFAULT_PROFILE, OAuthStorageError, read_status

    auth_dir = resolve_oauth_auth_dir(env)
    if auth_dir is None:
        return {
            "exists": False,
            "active_profile": DEFAULT_PROFILE,
            "profile": DEFAULT_PROFILE,
            "profiles": [],
            "status": "not_configured",
            "corrupted": False,
            "connected": False,
            "permissions_ok": True,
            "has_access_token": False,
            "has_refresh_token": False,
            "has_required_scope": False,
            "client_id_prefix": "",
            "account_sub": "",
            "account_email_masked": "",
            "expires_at": None,
            "earliest_refresh_at": None,
            "obtained_at": None,
            "refreshed_at": None,
            "id_token_verify_pending": False,
            "last_error": "",
            "storage_error": "",
            "auth_dir": "",
        }
    try:
        st = read_status(auth_dir)
        st["corrupted"] = False
        st["storage_error"] = ""
        st["auth_dir"] = str(auth_dir)
        return st
    except OAuthStorageError as exc:
        return {
            "exists": True,
            "active_profile": DEFAULT_PROFILE,
            "profile": DEFAULT_PROFILE,
            "profiles": [],
            "status": "corrupted",
            "corrupted": True,
            "connected": False,
            "permissions_ok": False,
            "has_access_token": False,
            "has_refresh_token": False,
            "has_required_scope": False,
            "client_id_prefix": "",
            "account_sub": "",
            "account_email_masked": "",
            "expires_at": None,
            "earliest_refresh_at": None,
            "obtained_at": None,
            "refreshed_at": None,
            "id_token_verify_pending": False,
            "last_error": str(exc),
            "storage_error": str(exc),
            "auth_dir": str(auth_dir),
        }


def classify_chatgpt_status(
    *,
    auth_status: str,
    ready: bool,
    corrupted: bool,
    permissions_ok: bool,
    has_required_scope: bool,
    config_conflict: bool = False,
) -> str:
    """Classify ChatGPT OAuth readiness into the canonical 8-state status category."""
    st = (auth_status or "").strip().lower()
    if config_conflict:
        return "config_conflict"
    if corrupted:
        return "corrupted"
    if not permissions_ok:
        return "permissions_error"
    if st == "connected" and not has_required_scope:
        return "missing_scope"
    if st == "reauth_required":
        return "reauth_required"
    if st == "logged_out":
        return "logged_out"
    if ready:
        return "connected"
    return "not_logged_in"


_EXPLICIT_CHATGPT_UNREADY_REASONS: dict[str, str] = {
    "corrupted": "explicit refiner.provider=chatgpt (auth store error)",
    "permissions_error": "explicit refiner.provider=chatgpt (auth file permissions too open)",
    "missing_scope": "explicit refiner.provider=chatgpt (missing chatgpt.tokens.use.direct scope)",
    "reauth_required": "explicit refiner.provider=chatgpt (re-login required)",
    "logged_out": "explicit refiner.provider=chatgpt (logged out)",
}
_AUTO_CHATGPT_UNREADY_REASONS: dict[str, str] = {
    "corrupted": "auto kept chatgpt (auth store error; not falling back to paid API key)",
    "permissions_error": "auto kept chatgpt (auth file permissions too open; not falling back to paid API key)",
    "missing_scope": "auto kept chatgpt (missing direct scope; not falling back to paid API key)",
}


def _inspect_local_cli_bin(
    name: str,
    env_var: str,
    env: Mapping[str, str] | None = None,
    *,
    hermetic_explicit_only: bool = False,
) -> tuple[str | None, str | None]:
    """Resolve local CLI path, returning ``(resolved_path, unsafe_error)``."""
    explicit = env is not None and env is not os.environ
    src = os.environ if env is None else env
    src_home = _os_compat.resolve_env_home(src)
    hermetic = is_hermetic_env(env)
    eff_home = _os_compat.resolve_isolated_home(src) if hermetic else src_home
    if raw_bin := (_os_compat.env_lookup_ci(src, env_var) or "").strip():
        bin_path, tilde_err = local_cli.expand_explicit_local_cli_path(
            raw_bin,
            env=src,
            explicit=explicit,
            hermetic=hermetic,
            eff_home=eff_home,
            expand_fn=expand_user_path,
        )
        if tilde_err:
            return None, redact_secrets(tilde_err, src)
        if bin_path is None:
            return None, None
        resolved, err = local_cli.inspect_explicit_local_cli_bin(
            bin_path, env=src, which_fn=shutil.which
        )
        if resolved:
            return resolved, None
        if err:
            return None, redact_secrets(err, src)
        if hermetic_explicit_only and hermetic:
            return None, None
    if hermetic_explicit_only and hermetic:
        return None, None
    raw_path = _os_compat.env_lookup_ci(src, "PATH")
    found_in_path, first_broken_err = local_cli.inspect_local_cli_in_path(
        name, raw_path=raw_path, hermetic=hermetic, env=src, which_fn=shutil.which
    )
    if found_in_path:
        return found_in_path, None
    if hermetic and not eff_home:
        return None, (redact_secrets(first_broken_err, src) if first_broken_err else None)
    home = Path(eff_home) if (hermetic and eff_home) else expand_user_path("~", env=src)
    cands = local_cli.local_cli_fallback_candidates(
        name, home=home, env=src, hermetic=hermetic
    )
    for p in cands:
        resolved, err = local_cli.inspect_local_cli_candidate(
            p, env=src, which_fn=shutil.which
        )
        if resolved:
            return resolved, None
        if err and first_broken_err is None:
            first_broken_err = err
    return None, (redact_secrets(first_broken_err, src) if first_broken_err else None)


def inspect_agy_bin(env: Mapping[str, str] | None = None) -> tuple[str | None, str | None]:
    return _inspect_local_cli_bin("agy", "AGY_BIN", env, hermetic_explicit_only=False)


def inspect_codex_bin(env: Mapping[str, str] | None = None) -> tuple[str | None, str | None]:
    return _inspect_local_cli_bin("codex", "CODEX_BIN", env, hermetic_explicit_only=True)


def find_agy_bin(env: Mapping[str, str] | None = None) -> str | None:
    return inspect_agy_bin(env)[0]


def find_codex_bin(env: Mapping[str, str] | None = None) -> str | None:
    return inspect_codex_bin(env)[0]


def _infer_provider_from_explicit_refiner_hints(ref_cfg: RefinerConfig) -> str | None:
    """Infer target Refiner provider when ``provider='auto'`` has explicit base_url or api_key_env."""
    url = ref_cfg.base_url.strip()
    key_env = ref_cfg.api_key_env.strip().upper()

    if url:
        if _host_matches_domain(url, "deepseek.com"):
            return "deepseek"
        if _host_matches_domain(url, "aliyuncs.com", "dashscope.aliyuncs.com"):
            return "dashscope"
        if _host_matches_domain(url, "volces.com"):
            return "volcengine"
        if _host_matches_domain(url, "openrouter.ai"):
            return "openrouter"
        if _host_matches_domain(url, "googleapis.com"):
            return "gemini"
        if _host_matches_domain(url, "openai.com"):
            return "openai"
        if _host_matches_domain(url, "groq.com"):
            return "groq"
        if _host_matches_domain(url, "siliconflow.cn"):
            return "siliconflow"
        return "openai-compatible"

    if key_env:
        for group_key, names in CREDENTIAL_ENV_ORDER.items():
            if key_env in names and group_key in VALID_REFINER_PROVIDERS:
                return group_key
        return "openai-compatible"

    return None


def _chatgpt_oauth_locks_auto(oauth_st: Mapping[str, Any]) -> bool:
    """Return True when local ChatGPT OAuth state locks ``auto`` to ``chatgpt`` (fail-closed)."""
    oauth_exists = bool(oauth_st.get("exists"))
    oauth_corrupted = bool(oauth_st.get("corrupted") or oauth_st.get("storage_error"))
    oauth_clean_logged_out = (
        oauth_exists
        and oauth_st.get("status") == "logged_out"
        and not oauth_corrupted
        and bool(oauth_st.get("permissions_ok", True))
    )
    return (oauth_exists and not oauth_clean_logged_out) or oauth_corrupted


def needs_codex_cli_auto_probe(
    cfg: Config,
    env: Mapping[str, str] | None = None,
    oauth_status: Mapping[str, Any] | None = None,
) -> bool:
    """Return True only when ``refiner.provider='auto'`` is eligible to probe local ``codex`` CLI."""
    if _normalize_refiner_provider(cfg.refiner.provider) != "auto":
        return False
    if _infer_provider_from_explicit_refiner_hints(cfg.refiner) is not None:
        return False
    if (cfg.refiner.api or "auto").strip().lower() != "auto":
        return False
    oauth_st = oauth_status if oauth_status is not None else inspect_chatgpt_oauth_status(env)
    return not _chatgpt_oauth_locks_auto(oauth_st)


def select_refiner_provider(
    cfg: Config,
    creds: ProviderCredentials,
    env: Mapping[str, str] | None = None,
    *,
    oauth_status: Mapping[str, Any] | None = None,
    codex_cli_status: Mapping[str, Any] | None = None,
) -> str:
    """Resolve effective canonical Refiner provider without spawning subprocesses."""
    prov = _normalize_refiner_provider(cfg.refiner.provider)
    if prov not in VALID_REFINER_PROVIDERS:
        raise ConfigError(
            f"refiner.provider must be one of {sorted(VALID_REFINER_PROVIDERS)}, got {cfg.refiner.provider!r}"
        )
    if prov != "auto":
        return prov

    inferred = _infer_provider_from_explicit_refiner_hints(cfg.refiner)
    if inferred is not None:
        return inferred

    # Safe auto-selection: fall through past ChatGPT OAuth ONLY when chatgpt.json does
    # not exist OR is structurally intact with explicit status == "logged_out" (and
    # safe permissions / no storage_error / no corruption). Any other state (connected,
    # reauth_required, corrupted, missing scope, bad permissions, missing active_profile)
    # locks 'chatgpt' fail-closed so we never silently switch to paid API billing.
    # `agy` is intentionally never auto-selected (see REFINER_AUTO_PRIORITY note above).
    oauth_st = oauth_status if oauth_status is not None else inspect_chatgpt_oauth_status(env)
    if _chatgpt_oauth_locks_auto(oauth_st):
        return "chatgpt"

    if (cfg.refiner.api or "auto").strip().lower() == "auto":
        if codex_cli_status is not None:
            codex_state = str(codex_cli_status.get("state") or "").strip().lower()
            if codex_state in ("chatgpt", "error"):
                return "codex-cli"
        else:
            _, codex_err = inspect_codex_bin(env)
            if codex_err:
                return "codex-cli"

    for candidate in REFINER_AUTO_PRIORITY:
        if creds.for_provider(candidate) is not None:
            return candidate
    return "off"


def inspect_local_cli_refiner_unsafe_error(
    cfg: Config,
    env: Mapping[str, str] | None = None,
    *,
    creds: ProviderCredentials | None = None,
    oauth_status: Mapping[str, Any] | None = None,
    codex_cli_status: Mapping[str, Any] | None = None,
    resolved_provider: str | None = None,
) -> tuple[str, str, str] | None:
    """Return ``(provider, env_var, error_reason)`` when the active local CLI refiner has an unsafe explicit path.

    Strictly zero-subprocess and aligned 1:1 with ``create_refiner()`` (including single-hop ASR
    configs, because ``VoiceInputDaemon`` and ``run_pipeline_once`` always construct the refiner).
    """
    raw_prov = (
        _normalize_refiner_provider(resolved_provider)
        if resolved_provider is not None and resolved_provider.strip()
        else _normalize_refiner_provider(cfg.refiner.provider)
    )
    if raw_prov == "auto":
        eff_creds = creds if creds is not None else resolve_credentials(cfg, env)
        prov = select_refiner_provider(
            cfg, eff_creds, env, oauth_status=oauth_status, codex_cli_status=codex_cli_status
        )
    else:
        prov = raw_prov
    extra_secrets = creds.all_secret_values() if creds is not None else ()
    if cfg.asr.canonical_provider() == "agy":
        _, asr_agy_err = inspect_agy_bin(env)
        if asr_agy_err:
            return (
                "agy",
                "AGY_BIN",
                redact_secrets(asr_agy_err, env, cfg=cfg, extra_secrets=extra_secrets),
            )
    if cfg.asr.canonical_provider() == "codex-cli":
        _, asr_codex_err = inspect_codex_bin(env)
        if asr_codex_err:
            return (
                "codex-cli",
                "CODEX_BIN",
                redact_secrets(asr_codex_err, env, cfg=cfg, extra_secrets=extra_secrets),
            )
    if prov == "agy":
        _, agy_err = inspect_agy_bin(env)
        if agy_err:
            return ("agy", "AGY_BIN", redact_secrets(agy_err, env, cfg=cfg, extra_secrets=extra_secrets))
    elif prov == "codex-cli":
        _, codex_err = inspect_codex_bin(env)
        if codex_err:
            return ("codex-cli", "CODEX_BIN", redact_secrets(codex_err, env, cfg=cfg, extra_secrets=extra_secrets))
    return None


def validate_local_cli_refiner_config(
    cfg: Config,
    env: Mapping[str, str] | None = None,
    *,
    creds: ProviderCredentials | None = None,
    oauth_status: Mapping[str, Any] | None = None,
    codex_cli_status: Mapping[str, Any] | None = None,
    resolved_provider: str | None = None,
) -> None:
    """Raise ``ConfigError`` when the effective local CLI refiner has an unsafe explicit CLI path."""
    hit = inspect_local_cli_refiner_unsafe_error(
        cfg,
        env,
        creds=creds,
        oauth_status=oauth_status,
        codex_cli_status=codex_cli_status,
        resolved_provider=resolved_provider,
    )
    if hit is not None:
        prov, env_var, err = hit
        raise ConfigError(f"{prov} unsafe CLI entry ({env_var}: {err})")


def _infer_provider_from_explicit_asr_hints(asr_cfg: AsrConfig) -> str | None:
    """Infer target ASR provider when ``provider='auto'`` has explicit base_url, Doubao slot, or api_key_env."""
    url = asr_cfg.base_url.strip()
    rid = asr_cfg.doubao_resource_id.strip().lower()
    dmode = asr_cfg.doubao_mode.strip().lower()
    key_env = asr_cfg.api_key_env.strip().upper()

    if url:
        if _host_matches_domain(url, "aliyuncs.com", "dashscope.aliyuncs.com"):
            return "dashscope"
        if _host_matches_domain(url, "bytedance.com"):
            return "doubao"
        if _host_matches_domain(url, "openrouter.ai"):
            return "openrouter"
        if _host_matches_domain(url, "googleapis.com"):
            return "gemini"
        if _host_matches_domain(url, "openai.com"):
            return "openai"
        if _host_matches_domain(url, "deepseek.com"):
            return "deepseek"
        if _host_matches_domain(url, "groq.com"):
            return "groq"
        if _host_matches_domain(url, "siliconflow.cn"):
            return "siliconflow"
        return "openai-compatible"

    if (rid and rid != "auto") or (dmode and dmode != "auto"):
        return "doubao"

    if key_env:
        for group_key, names in CREDENTIAL_ENV_ORDER.items():
            if key_env in names:
                if group_key in ("doubao_app_id", "doubao_key"):
                    return "doubao"
                if group_key in VALID_ASR_PROVIDERS:
                    return group_key
        return "openai-compatible"

    return None


def _infer_provider_from_asr_model(model: str) -> str | None:
    """Infer canonical built-in ASR provider from an explicit model ID when unambiguous."""
    m = model.strip().lower()
    if not m:
        return None
    if "/" in m:
        vendor, _, slug = m.partition("/")
        if not vendor or not slug:
            return None
        if vendor == "models" and slug.startswith("gemini"):
            return "gemini"
        if vendor in ("funaudiollm", "teleai"):
            return "siliconflow"
        return "openrouter"
    if m == "bigmodel" or m.startswith("doubao"):
        return "doubao"
    if m.startswith(("qwen", "paraformer", "fun-asr", "sensevoice")):
        return "dashscope"
    if m == "deepseek-asr" or m.startswith("deepseek-"):
        return "deepseek"
    if m.startswith("gemini"):
        return "gemini"
    if m.startswith("whisper-large-v3"):
        return "groq"
    if (
        m == "whisper-1"
        or m == "gpt-transcribe"
        or m.startswith(("gpt-transcribe-", "gpt-audio"))
        or (m.startswith("gpt-4o") and ("transcribe" in m or "audio" in m))
    ):
        return "openai"
    return None


def _can_auto_select_codex_cli_asr(
    cfg: Config,
    *,
    env: Mapping[str, str] | None = None,
    oauth_status: Mapping[str, Any] | None = None,
    codex_cli_status: Mapping[str, Any] | None = None,
) -> bool:
    """Return True only when zero-key ``asr.provider='auto'`` may conservatively select ``codex-cli``."""
    if codex_cli_status is None:
        return False
    if str(codex_cli_status.get("state") or "").strip().lower() != "chatgpt":
        return False
    if cfg.asr.model.strip() or (cfg.asr.api or "auto").strip().lower() != "auto":
        return False
    if cfg.refiner.force_on_single_hop:
        return False
    ref_prov = _normalize_refiner_provider(cfg.refiner.provider)
    oauth_st = oauth_status if oauth_status is not None else inspect_chatgpt_oauth_status(env)
    if ref_prov == "auto":
        return needs_codex_cli_auto_probe(cfg, env, oauth_st)
    if ref_prov == "codex-cli":
        return not _chatgpt_oauth_locks_auto(oauth_st)
    return False


def select_asr_provider(
    cfg: Config,
    creds: ProviderCredentials,
    env: Mapping[str, str] | None = None,
    *,
    oauth_status: Mapping[str, Any] | None = None,
    codex_cli_status: Mapping[str, Any] | None = None,
) -> str:
    """Resolve effective canonical ASR provider name without cross-vendor key leakage."""
    prov = cfg.asr.canonical_provider()
    if prov not in VALID_ASR_PROVIDERS:
        raise ConfigError(
            f"asr.provider must be one of {sorted(VALID_ASR_PROVIDERS)}, got {cfg.asr.provider!r}"
        )
    if prov != "auto":
        return prov

    inferred = _infer_provider_from_explicit_asr_hints(cfg.asr)
    if inferred is not None:
        return inferred

    model_prov = _infer_provider_from_asr_model(cfg.asr.model)
    if model_prov is not None and creds.for_provider(model_prov) is not None:
        return model_prov

    for candidate in ASR_AUTO_PRIORITY:
        if creds.for_provider(candidate) is not None:
            return candidate
    if _can_auto_select_codex_cli_asr(
        cfg, env=env, oauth_status=oauth_status, codex_cli_status=codex_cli_status
    ):
        return "codex-cli"
    return "dashscope"


def is_loopback_url(url: str) -> bool:
    """Return True only when ``url`` targets a local loopback host (127.0.0.1 / localhost / ::1)."""
    s = (url or "").strip()
    if not s:
        return False
    try:
        host = (urllib.parse.urlparse(s).hostname or "").lower()
    except ValueError:
        return False
    return host in ("127.0.0.1", "localhost", "::1")


def sanitize_base_url(url: str) -> str:
    """Return ``scheme://host[:port]/path`` with userinfo, query, and fragment stripped."""
    s = (url or "").strip()
    if not s:
        return ""
    try:
        parsed = urllib.parse.urlsplit(s)
        host = (parsed.hostname or "").strip()
        port = parsed.port
    except ValueError:
        return ""
    if not parsed.scheme or not host:
        return ""
    host_fmt = f"[{host}]" if ":" in host else host
    netloc = f"{host_fmt}:{port}" if port is not None else host_fmt
    return f"{parsed.scheme.lower()}://{netloc}{parsed.path}"


def format_pipeline_summary(asr_info: Mapping[str, Any], ref_info: Mapping[str, Any]) -> str:
    """Format the single-line human-readable pipeline summary from ``asr`` and ``refiner`` dicts."""
    asr_part = f"ASR {asr_info.get('provider', '')}/{asr_info.get('model', '')} ({asr_info.get('reason', '')})"
    raw_ref_prov = str(ref_info.get("configured_provider") or "")
    resolved_ref = str(ref_info.get("provider") or "")
    ref_bypassed = bool(ref_info.get("bypassed"))
    ref_reason = str(ref_info.get("reason") or "")
    if raw_ref_prov == "off":
        ref_part = "Refiner off"
    elif ref_bypassed:
        ref_part = "Refiner bypassed (single-hop ASR)"
    elif resolved_ref == "off":
        ref_part = f"Refiner off ({ref_reason})"
    else:
        ref_part = f"Refiner {resolved_ref}/{ref_info.get('model', '')} ({ref_reason})"

    alt_bits: list[str] = []
    asr_alternatives = [str(x) for x in (asr_info.get("alternatives") or ()) if x]
    ref_alternatives = [str(x) for x in (ref_info.get("alternatives") or ()) if x]
    if asr_alternatives:
        alt_bits.append(f"asr=[{', '.join(asr_alternatives)}]")
    if ref_alternatives:
        alt_bits.append(f"refiner=[{', '.join(ref_alternatives)}]")
    alt_tail = f" | alternatives: {', '.join(alt_bits)}" if alt_bits else ""
    return f"{asr_part} -> {ref_part}{alt_tail}"


def explain_pipeline_selection(
    cfg: Config,
    creds: ProviderCredentials | None = None,
    env: Mapping[str, str] | None = None,
    *,
    oauth_status: Mapping[str, Any] | None = None,
    codex_cli_status: Mapping[str, Any] | None = None,
    resolved_asr_provider: str | None = None,
    resolved_refiner_provider: str | None = None,
) -> dict[str, Any]:
    """Single source of truth explaining active Stage 1 ASR + Stage 2 Refiner selection and ready alternatives."""
    eff_creds = creds if creds is not None else resolve_credentials(cfg, env)
    oauth_st = oauth_status if oauth_status is not None else inspect_chatgpt_oauth_status(env)
    chatgpt_ready = (
        bool(oauth_st.get("connected"))
        and bool(oauth_st.get("permissions_ok", True))
        and not bool(oauth_st.get("storage_error"))
    )
    eff_extra_secrets = eff_creds.all_secret_values()

    # --- Stage 1: ASR ---
    raw_asr_prov = cfg.asr.canonical_provider()
    eff_asr = (
        normalize_asr_provider(resolved_asr_provider)
        if resolved_asr_provider is not None and resolved_asr_provider.strip()
        else select_asr_provider(
            cfg, eff_creds, env, oauth_status=oauth_st, codex_cli_status=codex_cli_status
        )
    )
    eff_asr_model = cfg.asr.effective_model(eff_asr)
    eff_asr_url = cfg.asr.effective_base_url(eff_asr)
    eff_asr_api = resolve_asr_api(eff_asr, eff_asr_model, cfg.asr.api, cfg.asr.base_url)
    asr_is_single_hop = eff_asr_api in ("gemini-native", "codex-app-server", "agy-acp") or (
        eff_asr_api == "chat-completions"
        and (eff_asr != "dashscope" or is_dashscope_omni_chat_model(eff_asr_model, cfg.asr.base_url))
    )
    asr_codex_state = ""
    asr_codex_bin = ""
    asr_agy_bin = ""
    asr_unsafe_cli_var = ""
    asr_unsafe_cli_err = ""
    if eff_asr == "agy":
        found_asr_agy_bin, raw_asr_agy_err = inspect_agy_bin(env)
        if raw_asr_agy_err:
            asr_ready = False
            asr_unsafe_cli_var = "AGY_BIN"
            asr_unsafe_cli_err = redact_secrets(
                raw_asr_agy_err, env, cfg=cfg, extra_secrets=eff_extra_secrets
            )
        else:
            asr_agy_bin = redact_secrets(
                found_asr_agy_bin or "", env, cfg=cfg, extra_secrets=eff_extra_secrets
            )
            asr_ready = bool(found_asr_agy_bin)
        asr_cred_src = asr_agy_bin
    elif eff_asr == "codex-cli":
        found_asr_codex_bin, raw_asr_codex_err = inspect_codex_bin(env)
        if codex_cli_status is not None:
            asr_codex_state = str(codex_cli_status.get("state") or "").strip().lower()
            asr_codex_bin = str(codex_cli_status.get("bin") or "").strip()
        if raw_asr_codex_err:
            asr_codex_state = "error"
            asr_codex_bin = ""
            asr_ready = False
            asr_unsafe_cli_var = "CODEX_BIN"
            asr_unsafe_cli_err = redact_secrets(
                raw_asr_codex_err, env, cfg=cfg, extra_secrets=eff_extra_secrets
            )
        elif codex_cli_status is not None:
            if not asr_codex_bin and asr_codex_state not in ("missing_cli", "skipped", "error"):
                asr_codex_bin = found_asr_codex_bin or ""
            asr_ready = asr_codex_state == "chatgpt"
        else:
            asr_codex_bin = found_asr_codex_bin or ""
            asr_codex_state = "unprobed" if asr_codex_bin else "missing_cli"
            asr_ready = bool(asr_codex_bin)
        asr_codex_bin = redact_secrets(
            asr_codex_bin, env, cfg=cfg, extra_secrets=eff_extra_secrets
        )
        asr_cred_src = asr_codex_bin
    elif cfg.asr.api_key_env.strip():
        asr_ready = bool(eff_creds.asr_custom and eff_creds.asr_custom.value)
        asr_cred_src = eff_creds.asr_custom.source_env if eff_creds.asr_custom else cfg.asr.api_key_env.strip()
    elif eff_asr == "openai-compatible":
        asr_ready = bool(eff_creds.openai or is_loopback_url(eff_asr_url))
        asr_cred_src = eff_creds.openai.source_env if eff_creds.openai else "loopback"
    else:
        asr_item = eff_creds.for_provider(eff_asr)
        asr_ready = bool(asr_item)
        asr_cred_src = asr_item.source_env if asr_item else ""

    explicit_asr_hint = _infer_provider_from_explicit_asr_hints(cfg.asr)
    model_asr_hint = (
        _infer_provider_from_asr_model(cfg.asr.model)
        if raw_asr_prov == "auto" and explicit_asr_hint is None
        else None
    )
    if eff_asr == "agy":
        if asr_ready:
            asr_reason = f"explicit asr.provider=agy ({asr_cred_src})"
        elif asr_unsafe_cli_err:
            asr_reason = f"explicit asr.provider=agy ({asr_unsafe_cli_var}: {asr_unsafe_cli_err})"
        else:
            asr_reason = "explicit asr.provider=agy (agy CLI not found)"
    elif eff_asr == "codex-cli":
        if raw_asr_prov != "auto":
            if asr_codex_state in ("chatgpt", "unprobed") and asr_ready:
                asr_reason = f"explicit asr.provider=codex-cli ({asr_cred_src})"
            elif asr_codex_state == "missing_cli":
                asr_reason = "explicit asr.provider=codex-cli (codex CLI not found)"
            elif asr_codex_state == "not_logged_in":
                asr_reason = "explicit asr.provider=codex-cli (not logged in; run 'codex login')"
            elif asr_codex_state == "other_auth":
                asr_reason = (
                    "explicit asr.provider=codex-cli "
                    "(Codex CLI is not using ChatGPT subscription login)"
                )
            elif asr_codex_state == "skipped":
                asr_reason = "explicit asr.provider=codex-cli (probe skipped in isolated env)"
            elif asr_unsafe_cli_err:
                asr_reason = f"explicit asr.provider=codex-cli ({asr_unsafe_cli_var}: {asr_unsafe_cli_err})"
            else:
                asr_reason = "explicit asr.provider=codex-cli (status probe failed)"
        elif asr_ready:
            asr_reason = "auto zero-key local Codex CLI audio (ChatGPT subscription)"
        else:
            asr_reason = "auto kept codex-cli audio (status probe failed)"
    elif raw_asr_prov != "auto":
        asr_reason = f"explicit asr.provider={eff_asr}"
    elif explicit_asr_hint is not None:
        asr_reason = f"inferred from explicit asr config ({eff_asr})"
    elif asr_ready and model_asr_hint == eff_asr:
        asr_reason = f"inferred from explicit asr.model ({asr_cred_src})"
    elif asr_ready:
        asr_reason = f"auto priority ({asr_cred_src})"
    else:
        asr_reason = "auto default fallback (no ASR credentials configured)"

    asr_alternatives = [
        p for p in ASR_AUTO_PRIORITY if p != eff_asr and eff_creds.for_provider(p) is not None
    ]

    # --- Stage 2: Refiner ---
    raw_ref_prov = _normalize_refiner_provider(cfg.refiner.provider)
    resolved_ref = (
        _normalize_refiner_provider(resolved_refiner_provider)
        if resolved_refiner_provider is not None and resolved_refiner_provider.strip()
        else select_refiner_provider(
            cfg, eff_creds, env, oauth_status=oauth_st, codex_cli_status=codex_cli_status
        )
    )
    codex_cli_state = ""
    codex_cli_bin = ""
    if codex_cli_status is not None:
        codex_cli_state = str(codex_cli_status.get("state") or "").strip().lower()
        codex_cli_bin = str(codex_cli_status.get("bin") or "").strip()
    codex_cli_ready = codex_cli_state == "chatgpt"
    found_local_bin: str | None = None
    unsafe_cli_var = ""
    unsafe_cli_err = ""
    if resolved_ref == "codex-cli":
        found_local_bin, raw_cli_err = inspect_codex_bin(env)
        if raw_cli_err:
            unsafe_cli_var = "CODEX_BIN"
            unsafe_cli_err = redact_secrets(
                raw_cli_err, env, cfg=cfg, extra_secrets=eff_extra_secrets
            )
    elif resolved_ref == "agy":
        found_local_bin, raw_cli_err = inspect_agy_bin(env)
        if raw_cli_err:
            unsafe_cli_var = "AGY_BIN"
            unsafe_cli_err = redact_secrets(
                raw_cli_err, env, cfg=cfg, extra_secrets=eff_extra_secrets
            )
    ref_bypassed = bool(
        asr_is_single_hop
        and not cfg.refiner.force_on_single_hop
        and raw_ref_prov != "off"
        and not unsafe_cli_err
    )
    if resolved_ref == "off" or ref_bypassed:
        eff_ref_model = ""
        eff_ref_api = "off"
        eff_ref_effort = ""
        eff_ref_url = ""
        ref_ready = False
        ref_cred_src = ""
    elif resolved_ref == "chatgpt":
        eff_ref_model = cfg.refiner.effective_model("chatgpt")
        eff_ref_api = cfg.refiner.effective_api("chatgpt")
        eff_ref_effort = cfg.refiner.effective_effort("chatgpt")
        eff_ref_url = OPENAI_DEFAULT_BASE_URL
        ref_ready = chatgpt_ready
        ref_cred_src = "ChatGPT OAuth"
    elif resolved_ref == "codex-cli":
        eff_ref_model = cfg.refiner.effective_model("codex-cli")
        eff_ref_api = cfg.refiner.effective_api("codex-cli")
        eff_ref_effort = cfg.refiner.effective_effort("codex-cli")
        eff_ref_url = ""
        if unsafe_cli_err:
            codex_cli_state = "error"
            codex_cli_bin = ""
            ref_ready = False
        elif codex_cli_status is not None:
            if not codex_cli_bin and codex_cli_state not in ("missing_cli", "skipped", "error"):
                codex_cli_bin = found_local_bin or ""
            ref_ready = codex_cli_ready
        else:
            codex_cli_bin = found_local_bin or ""
            codex_cli_state = "unprobed" if codex_cli_bin else "missing_cli"
            ref_ready = bool(codex_cli_bin)
        codex_cli_bin = redact_secrets(
            codex_cli_bin, env, cfg=cfg, extra_secrets=eff_extra_secrets
        )
        ref_cred_src = codex_cli_bin
    elif resolved_ref == "agy":
        eff_ref_model = cfg.refiner.effective_model("agy")
        eff_ref_api = cfg.refiner.effective_api("agy")
        eff_ref_effort = cfg.refiner.effective_effort("agy")
        eff_ref_url = ""
        ref_ready = bool(found_local_bin) and not unsafe_cli_err
        ref_cred_src = (
            redact_secrets(
                found_local_bin or "",
                env,
                cfg=cfg,
                extra_secrets=eff_extra_secrets,
            )
            if not unsafe_cli_err
            else ""
        )
    else:
        eff_ref_model = cfg.refiner.effective_model(resolved_ref)
        eff_ref_api = cfg.refiner.effective_api(resolved_ref)
        eff_ref_effort = cfg.refiner.effective_effort(resolved_ref)
        eff_ref_url = cfg.refiner.effective_base_url(resolved_ref)
        if cfg.refiner.api_key_env.strip():
            ref_ready = bool(eff_creds.refiner_custom and eff_creds.refiner_custom.value)
            ref_cred_src = (
                eff_creds.refiner_custom.source_env
                if eff_creds.refiner_custom
                else cfg.refiner.api_key_env.strip()
            )
        elif resolved_ref == "openai-compatible":
            ref_ready = bool(eff_creds.openai or is_loopback_url(eff_ref_url))
            ref_cred_src = eff_creds.openai.source_env if eff_creds.openai else "loopback"
        else:
            ref_item = eff_creds.for_provider(resolved_ref)
            ref_ready = bool(ref_item)
            ref_cred_src = ref_item.source_env if ref_item else ""

    oauth_state_str = str(oauth_st.get("status") or "not_configured")
    is_oauth_corrupted = bool(oauth_st.get("corrupted") or oauth_st.get("storage_error"))
    oauth_perms_ok = bool(oauth_st.get("permissions_ok", True))
    oauth_has_scope = bool(oauth_st.get("has_required_scope"))
    oauth_cat = classify_chatgpt_status(
        auth_status=oauth_state_str,
        ready=chatgpt_ready,
        corrupted=is_oauth_corrupted,
        permissions_ok=oauth_perms_ok,
        has_required_scope=oauth_has_scope,
    )
    if raw_ref_prov == "off":
        ref_reason = "explicit refiner.provider=off"
    elif ref_bypassed:
        ref_reason = "bypassed (single-hop ASR passthrough)"
    elif raw_ref_prov != "auto":
        if resolved_ref == "chatgpt":
            if ref_ready:
                ref_reason = "explicit refiner.provider=chatgpt (ChatGPT OAuth)"
            else:
                ref_reason = _EXPLICIT_CHATGPT_UNREADY_REASONS.get(
                    oauth_cat, "explicit refiner.provider=chatgpt (not logged in)"
                )
        elif resolved_ref == "codex-cli":
            if codex_cli_state in ("chatgpt", "unprobed") and ref_ready:
                ref_reason = f"explicit refiner.provider=codex-cli ({ref_cred_src})"
            elif codex_cli_state == "missing_cli":
                ref_reason = "explicit refiner.provider=codex-cli (codex CLI not found)"
            elif codex_cli_state == "not_logged_in":
                ref_reason = "explicit refiner.provider=codex-cli (not logged in; run 'codex login')"
            elif codex_cli_state == "other_auth":
                ref_reason = (
                    "explicit refiner.provider=codex-cli "
                    "(Codex CLI is not using ChatGPT subscription login)"
                )
            elif codex_cli_state == "skipped":
                ref_reason = "explicit refiner.provider=codex-cli (probe skipped in isolated env)"
            elif unsafe_cli_err:
                ref_reason = f"explicit refiner.provider=codex-cli ({unsafe_cli_var}: {unsafe_cli_err})"
            else:
                ref_reason = "explicit refiner.provider=codex-cli (status probe failed)"
        elif resolved_ref == "agy":
            if ref_ready:
                ref_reason = f"explicit refiner.provider=agy ({ref_cred_src})"
            elif unsafe_cli_err:
                ref_reason = f"explicit refiner.provider=agy ({unsafe_cli_var}: {unsafe_cli_err})"
            else:
                ref_reason = "explicit refiner.provider=agy (agy CLI not found)"
        else:
            ref_reason = f"explicit refiner.provider={resolved_ref}"
    elif _infer_provider_from_explicit_refiner_hints(cfg.refiner) is not None:
        ref_reason = f"inferred from explicit refiner config ({resolved_ref})"
    elif resolved_ref == "chatgpt":
        if ref_ready:
            ref_reason = "auto preferred ChatGPT OAuth (official subscription quota)"
        else:
            ref_reason = _AUTO_CHATGPT_UNREADY_REASONS.get(
                oauth_cat, "auto kept chatgpt (re-login required; not falling back to paid API key)"
            )
    elif resolved_ref == "codex-cli":
        if ref_ready:
            ref_reason = "auto preferred local Codex CLI (ChatGPT subscription)"
        elif unsafe_cli_err:
            ref_reason = (
                f"auto kept codex-cli ({unsafe_cli_var}: {unsafe_cli_err}; "
                "not falling back to paid API key)"
            )
        else:
            ref_reason = "auto kept codex-cli (status probe failed; not falling back to paid API key)"
    elif resolved_ref == "off":
        ref_reason = "auto degraded to off (no Stage 2 credentials configured)"
    else:
        ref_reason = f"auto priority ({ref_cred_src})"

    ref_alternatives: list[str] = []
    if chatgpt_ready and (ref_bypassed or resolved_ref != "chatgpt"):
        ref_alternatives.append("chatgpt")
    if codex_cli_ready and (ref_bypassed or resolved_ref != "codex-cli"):
        ref_alternatives.append("codex-cli")
    for p in REFINER_AUTO_PRIORITY:
        if (ref_bypassed or p != resolved_ref) and eff_creds.for_provider(p) is not None:
            ref_alternatives.append(p)

    asr_dict: dict[str, Any] = {
        "configured_provider": raw_asr_prov,
        "provider": eff_asr,
        "model": eff_asr_model,
        "api": eff_asr_api,
        "base_url": sanitize_base_url(eff_asr_url),
        "effort": cfg.asr.effective_effort(eff_asr),
        "ready": asr_ready,
        "single_hop": asr_is_single_hop,
        "reason": asr_reason,
        "alternatives": asr_alternatives,
    }
    if eff_asr == "agy":
        if asr_agy_bin:
            asr_dict["agy_bin"] = asr_agy_bin
        if asr_unsafe_cli_err:
            asr_dict["unsafe_cli_var"] = asr_unsafe_cli_var
            asr_dict["unsafe_cli_error"] = asr_unsafe_cli_err
    elif eff_asr == "codex-cli":
        asr_dict["codex_cli_state"] = asr_codex_state
        if asr_codex_bin:
            asr_dict["codex_cli_bin"] = asr_codex_bin
        asr_dict["fast"] = bool(cfg.refiner.fast is True)
        asr_dict["quota_estimate"] = build_codex_cli_audio_quota_estimate()
        if asr_unsafe_cli_err:
            asr_dict["unsafe_cli_var"] = asr_unsafe_cli_var
            asr_dict["unsafe_cli_error"] = asr_unsafe_cli_err
    ref_dict: dict[str, Any] = {
        "configured_provider": raw_ref_prov,
        "provider": resolved_ref,
        "model": eff_ref_model,
        "api": eff_ref_api,
        "base_url": sanitize_base_url(eff_ref_url),
        "effort": eff_ref_effort,
        "fast": bool(
            cfg.refiner.fast is True
            and not ref_bypassed
            and cfg.refiner.supports_fast(resolved_ref)
        ),
        "ready": ref_ready,
        "bypassed": ref_bypassed,
        "reason": ref_reason,
        "alternatives": ref_alternatives,
    }
    if resolved_ref == "chatgpt" and not ref_bypassed:
        has_cfg_conflict = bool(cfg.refiner.base_url.strip() or cfg.refiner.api_key_env.strip())
        if has_cfg_conflict:
            ref_dict["ready"] = False
        status_cat = classify_chatgpt_status(
            auth_status=oauth_state_str,
            ready=ref_ready,
            corrupted=is_oauth_corrupted,
            permissions_ok=oauth_perms_ok,
            has_required_scope=oauth_has_scope,
            config_conflict=has_cfg_conflict,
        )
        ref_dict["auth_status"] = oauth_state_str
        ref_dict["status_category"] = status_cat
        ref_dict["corrupted"] = is_oauth_corrupted
        ref_dict["auth_profile"] = str(oauth_st.get("active_profile") or "default")
        ref_dict["has_required_scope"] = oauth_has_scope
        ref_dict["permissions_ok"] = oauth_perms_ok
        if masked_email := str(oauth_st.get("account_email_masked") or ""):
            ref_dict["account_email_masked"] = masked_email
        if cfg.refiner._configured_as_codex:
            ref_dict["configured_as_codex"] = True
    elif resolved_ref == "codex-cli" and not ref_bypassed:
        ref_dict["codex_cli_state"] = codex_cli_state
        if codex_cli_bin:
            ref_dict["codex_cli_bin"] = codex_cli_bin
    elif resolved_ref == "agy" and not ref_bypassed:
        if ref_cred_src:
            ref_dict["agy_bin"] = ref_cred_src
    ref_dict["unsafe_cli_var"] = unsafe_cli_var
    if unsafe_cli_err:
        ref_dict["unsafe_cli_error"] = unsafe_cli_err

    return {
        "asr": asr_dict,
        "refiner": ref_dict,
        "summary": format_pipeline_summary(asr_dict, ref_dict),
    }


# ---------------------------------------------------------------------------
# Secret redaction & auth CLI hint formatting
# ---------------------------------------------------------------------------


def format_auth_login_cmd(profile: str | None = None) -> str:
    """Format ``agent-voice-input auth login`` preserving a non-default ``--profile``."""
    prof = (profile or "").strip()
    if not prof or prof == "default":
        return "agent-voice-input auth login"
    if prof.startswith("-"):
        return f"agent-voice-input auth login --profile={shlex.quote(prof)}"
    return f"agent-voice-input auth login --profile {shlex.quote(prof)}"


# Use ASCII word boundaries (?<![A-Za-z0-9_]) instead of Unicode \b so secrets
# immediately adjacent to CJK/non-ASCII prose (e.g. "把sk-abc123456加进词库")
# are still matched without false-positiving on English compound words.
_BEARER_RE = re.compile(r"(?<![A-Za-z0-9_])(Bearer\s+)[A-Za-z0-9._~+/=-]{4,}", re.IGNORECASE)
_SK_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])sk-[A-Za-z0-9_-]{6,}")
_GSK_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])gsk_[A-Za-z0-9_-]{12,}")
_GH_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,})(?![A-Za-z0-9_])"
)
_AIZA_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])AIza[0-9A-Za-z_-]{12,}")
_JWT_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{4,}(?![A-Za-z0-9_])"
)
_URL_USERINFO_SECRET_RE = re.compile(r"(https?://[^/\s:@]+:)[^/\s@]+(@)", re.IGNORECASE)
_SECRET_KEY_ALT = (
    r"x-api-key|x-api-access-key|x-api-app-key|x-goog-api-key|chatgpt[-_]account[-_]id|authorization|"
    r"api_?key|access_?key|access_?token|refresh_?token|id_?token|auth_?token|account_?id|"
    r"app_?id|api_?id|app_?key|secret|token|password"
)
_QUOTED_KEYVAL_SECRET_RE = re.compile(
    rf"""((['"])(?:{_SECRET_KEY_ALT})\2\s*:\s*)(['"])(?:\\.|(?!\3)[^\\])*?\3""",
    re.IGNORECASE | re.DOTALL,
)
_ESCAPED_QUOTED_KEYVAL_SECRET_RE = re.compile(
    rf"""(\\(['"])(?:{_SECRET_KEY_ALT})\\\2\s*:\s*)(\\(['"]))"""
    r"""(?:(?!\4)[^\\]|\\\\\\\\|\\\\\\\4|\\\\\\(?!\\|\4)[^\\]|\\\\(?!\\|\4)[^\\]|\\(?!\\|\4)[^\\])*(\\\4)""",
    re.IGNORECASE | re.DOTALL,
)
_AUTH_HEADER_LINE_RE = re.compile(
    r"(?<![A-Za-z0-9_])(authorization\s*[:=]\s*)(?:(['\"])(?:\\[^\r\n]|(?!\2)[^\\\r\n])*\2|"
    r"(?:(?:Bearer|Basic|Token|ApiKey|Digest)\s+)?[^\s\"',;}\]\r\n]+)",
    re.IGNORECASE,
)
_UNQUOTED_HEADER_SECRET_RE = re.compile(
    r"(?<![A-Za-z0-9_])((?:x-api-key|x-api-access-key|x-api-app-key|x-goog-api-key|chatgpt[-_]account[-_]id|"
    r"access_?token|refresh_?token|id_?token|auth_?token|account_?id)\s*[:=]\s*)"
    r"(?:(['\"])(?:\\[^\r\n]|(?!\2)[^\\\r\n])*\2|[^\s\"',;}\]\r\n]+)",
    re.IGNORECASE,
)
_QUERY_SECRET_RE = re.compile(
    r"([?&](?:key|api_key|access_key|access_token|refresh_token|id_token|auth_token|account_id|token)=)[^&\s\"']+",
    re.IGNORECASE,
)
_DATA_AUDIO_BASE64_RE = re.compile(
    r"(data:audio/[a-z0-9.+-]+(?:;[^;\s\"'<>]+)*;base64,)[A-Za-z0-9+/=_-]+",
    re.IGNORECASE,
)


def _is_secret_env_var_name(name: str) -> bool:
    upper = name.upper()
    if upper in _NON_SECRET_ENV_NAMES:
        return False
    if upper.endswith(_NON_SECRET_ENV_SUFFIXES):
        return False
    return bool(_SENSITIVE_ENV_NAME_RE.search(upper))


def redact_secrets(
    text: str,
    env: Mapping[str, str] | None = None,
    *,
    cfg: Config | None = None,
    extra_secrets: Iterable[str] = (),
) -> str:
    """Replace all sensitive env values (len >= 4) and token patterns with ``[REDACTED]``."""
    if not text:
        return text

    src_env = os.environ if env is None else env
    raw_secrets: set[str] = set()

    for group in CREDENTIAL_ENV_ORDER.values():
        for name in group:
            val = src_env.get(name)
            if val and len(val.strip()) >= 4:
                raw_secrets.add(val.strip())

    # Follow configured custom API key env var pointers from Config
    ptr_names: list[str] = []
    if cfg is not None:
        ptr_names.append(cfg.asr.api_key_env.strip())
        ptr_names.append(cfg.refiner.api_key_env.strip())

    for custom_name in ptr_names:
        if custom_name:
            cval = src_env.get(custom_name)
            if cval and len(cval.strip()) >= 4:
                raw_secrets.add(cval.strip())

    for name, val in src_env.items():
        if _is_secret_env_var_name(name) and val and len(val.strip()) >= 4:
            raw_secrets.add(val.strip())

    for s in extra_secrets:
        if s and len(s.strip()) >= 4:
            raw_secrets.add(s.strip())

    candidates: set[str] = set()
    for secret in raw_secrets:
        candidates.add(secret)
        pct = urllib.parse.quote(secret, safe="")
        if len(pct) >= 4:
            candidates.add(pct)
        json_esc = json.dumps(secret)[1:-1]
        if len(json_esc) >= 4:
            candidates.add(json_esc)

    out = text
    for secret in sorted(candidates, key=len, reverse=True):
        out = out.replace(secret, "[REDACTED]")

    out = _URL_USERINFO_SECRET_RE.sub(r"\1[REDACTED]\2", out)
    out = _ESCAPED_QUOTED_KEYVAL_SECRET_RE.sub(r"\1\3[REDACTED]\5", out)
    out = _QUOTED_KEYVAL_SECRET_RE.sub(r"\1\3[REDACTED]\3", out)
    out = _AUTH_HEADER_LINE_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]{m.group(2)}"
        if m.group(2)
        else f"{m.group(1)}[REDACTED]",
        out,
    )
    out = _UNQUOTED_HEADER_SECRET_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]{m.group(2)}"
        if m.group(2)
        else f"{m.group(1)}[REDACTED]",
        out,
    )
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    out = _QUERY_SECRET_RE.sub(r"\1[REDACTED]", out)
    out = _SK_TOKEN_RE.sub("[REDACTED]", out)
    out = _GSK_TOKEN_RE.sub("[REDACTED]", out)
    out = _GH_TOKEN_RE.sub("[REDACTED]", out)
    out = _AIZA_TOKEN_RE.sub("[REDACTED]", out)
    out = _JWT_TOKEN_RE.sub("[REDACTED]", out)
    out = _DATA_AUDIO_BASE64_RE.sub(r"\1[REDACTED]", out)
    return out
