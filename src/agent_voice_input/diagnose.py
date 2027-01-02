"""Sub-second read-only live diagnostics for agent-voice-input runtime state.

Summarizes daemon health (online / unresponsive / stopped + code/version drift),
configured pipeline selection, recent ``diag.jsonl`` local diagnostic log latency/fallback/cache-hit
statistics, active CLI session match metadata (zero prose), staged ``failed/`` WAV count,
redacted ``daemon.log`` tail, and optional legacy ``codex-home/logs_2.sqlite`` counters.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import argparse
import contextlib
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time
from typing import Any
import urllib.parse

from . import __version__
from .asr_base import MAX_ASR_RETRY_REASONS, cap_asr_retry_reasons, sanitize_asr_retry_reason
from .audio_proc import list_failed_audios
from .cancel import deadline_after
from .config import (
    Config,
    compute_config_signature,
    default_config_file_candidates,
    get_runtime_dir,
    redact_secrets,
    resolve_config_source_path,
    resolve_credentials,
)
from .control_ipc import (
    DIAG_FILENAME,
    _LEGACY_DIAG_FILENAME,
    describe_daemon_drift,
    merge_recent_results,
    parse_diag_ts,
    probe_daemon_status,
    read_diag_history,
)
from .inline_hotwords import (
    INLINE_HOTWORD_REASON_CODES,
    INLINE_HOTWORD_REASON_RE,
    cap_inline_hotword_reasons,
)
from .llm_common import sanitize_gemini_blocked_text
from .session_ctx import SessionTracker
from .session_model import format_turns_text
from .workspace_ctx import (
    _effective_is_wsl,
    _is_unc_or_device_path_str,
    is_wsl_slow_mount_path,
    open_readonly_sqlite,
    sanitize_matched_by_value,
)


def mask_session_key(skey: str) -> str:
    """Return privacy-preserving ``<cli>#<8-hex>`` session tag (or ``'none'``)."""
    raw = (skey or "").strip()
    if not raw:
        return "none"
    cli = raw.split(":", 1)[0] if ":" in raw else "sess"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    return f"{cli}#{digest}"


_DELIVERY_FAIL_REASONS: frozenset[str] = frozenset(
    {"clipboard_failed", "paste_failed", "delivery_failed", "delivery_error"}
)
_VALID_DELIVERY_STATUS_ENUMS: frozenset[str] = frozenset(
    {
        "",
        "pasted",
        "copied",
        "dry_run",
        "inline_command",
        "undelivered_recoverable",
        "undelivered_unrecoverable",
    }
)
_VALID_INLINE_HOTWORDS_KIND_ENUMS: frozenset[str] = frozenset(
    {"", "pure_command", "mixed", "normal"}
)
_CONFIG_DRIFT_REASON_CHANGED: str = "config.toml/.env changed since daemon start"
_CONFIG_DRIFT_REASON_DIFFERS: str = "config source differs from running daemon"
_VALID_CONFIG_DRIFT_REASONS: frozenset[str] = frozenset(
    {
        _CONFIG_DRIFT_REASON_CHANGED,
        _CONFIG_DRIFT_REASON_DIFFERS,
    }
)
_DELIVER_STALL_MS: int = 600
_SLOW_LOCK_WAIT_MS: int = 500
_SLOW_QUEUE_WAIT_MS: int = 500
DIAG_DEFAULT_LAST: int = 10
DIAG_HOURS_DEFAULT_LAST: int = 100
DIAG_MAX_LAST: int = 100
DIAG_HOURS_SCAN_LIMIT: int = 500
DIAG_HOURS_ONLINE_IPC_LIMIT: int = 20
_MAX_DIAG_HOURS: float = 87600.0


def parse_diag_hours(raw: Any) -> float:
    """Validate and return a positive finite ``--hours`` lookback window."""
    if isinstance(raw, bool):
        raise ValueError("--hours must be a positive finite number (> 0)")
    try:
        val = float(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"invalid --hours value: {raw!r}") from exc
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError("--hours must be a positive finite number (> 0)")
    sec = val * 3600.0
    if not math.isfinite(sec) or val > _MAX_DIAG_HOURS:
        raise ValueError(f"--hours value out of range (max {_MAX_DIAG_HOURS:g})")
    return val


def argparse_positive_hours(raw: str) -> float:
    """Argparse ``type=`` validator for ``diagnose --hours``."""
    try:
        return parse_diag_hours(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _filter_records_by_hours(
    candidates: Sequence[Mapping[str, Any]],
    *,
    hours: float,
    now_ts: float,
) -> list[dict[str, Any]]:
    """Filter records whose timestamp falls inside ``[now_ts - hours * 3600, now_ts]``."""
    cutoff_ts = now_ts - hours * 3600.0
    matched: list[dict[str, Any]] = []
    for rec in candidates:
        try:
            rec_ts = parse_diag_ts(rec.get("ts"))
        except (OSError, OverflowError, ValueError):
            rec_ts = None
        if rec_ts is None:
            continue
        if cutoff_ts <= rec_ts <= now_ts:
            matched.append(dict(rec))
    return matched


def _is_record_delivered_ok(rec: Mapping[str, Any]) -> bool:
    """Return True iff the local diagnostic record represents a genuinely delivered/dry-run/inline-command success."""
    if not rec.get("ok", False):
        return False
    ds = str(rec.get("delivery_status") or "").strip().lower()
    if ds in ("undelivered_recoverable", "undelivered_unrecoverable"):
        return False
    pr = str(rec.get("paste_reason") or "").strip().lower()
    if ds == "inline_command" or (not ds and pr == "inline_command"):
        return True
    if rec.get("pasted") is False and not rec.get("dry_run", False):
        if rec.get("clipboard") is False:
            return False
        if pr in _DELIVERY_FAIL_REASONS:
            return False
    return True


def _safe_nonneg_int(val: Any) -> int:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
        return max(0, int(round(val)))
    return 0


def _extract_asr_retry_reasons(rec: Mapping[str, Any]) -> tuple[str, ...]:
    raw = rec.get("asr_retry_reasons")
    if not isinstance(raw, (list, tuple)):
        return ()
    return cap_asr_retry_reasons(raw)


def _extract_inline_hotword_reasons(rec: Mapping[str, Any]) -> tuple[str, ...]:
    raw = rec.get("inline_hotword_reasons")
    if not isinstance(raw, (list, tuple)):
        return ()
    return cap_inline_hotword_reasons(raw)


def _format_inline_hotwords_info(rec: Mapping[str, Any]) -> str:
    """Return a concise, allowlisted informational badge for inline-hotword utterances (never free text)."""
    kind = str(rec.get("inline_hotwords_kind") or "").strip()
    if kind not in ("pure_command", "mixed"):
        return ""
    bits = [f"hw:{kind}"]
    raw_ops = rec.get("inline_hotwords_ops")
    if isinstance(raw_ops, int) and not isinstance(raw_ops, bool) and raw_ops >= 0:
        bits.append(f"ops={raw_ops}")
    changed = rec.get("inline_hotwords_changed")
    if isinstance(changed, bool):
        bits.append("changed" if changed else "unchanged")
    return f"[{' '.join(bits)}]"


_INLINE_HW_NON_REJECT_REASONS: frozenset[str] = frozenset({"folded_remove_add"})

_INLINE_HOTWORD_REASON_GUIDANCE: dict[str, str] = {
    "protocol_literal_in_draft": (
        "口述初稿包含协议标签字面量，已跳过本次内联热词写入（不会将其当作热词指令执行）。"
    ),
    "forged_boundary_tag": (
        "口述初稿包含保留边界标签，已安全跳过本次内联热词写入。"
    ),
    "non_trailing_sentinel": (
        "模型未将内联热词块置于输出末尾，已安全剥离并跳过本次写入"
        "（可重说一遍，或改用 `agent-voice-input hotwords add <term>` / `agent-voice-input hotwords remove <term>`）。"
    ),
    "multiple_sentinels": (
        "模型输出了多个内联热词块，已安全剥离并跳过本次写入"
        "（可重说一遍，或改用 `agent-voice-input hotwords add <term>` / `agent-voice-input hotwords remove <term>`）。"
    ),
    "unclosed_sentinel": (
        "模型输出了未闭合的内联热词标签，已安全剥离并跳过本次写入"
        "（可重说一遍，或改用 `agent-voice-input hotwords add <term>` / `agent-voice-input hotwords remove <term>`）。"
    ),
    "malformed_sentinel": (
        "模型输出了格式异常的内联热词标签，已安全剥离并跳过本次写入"
        "（可重说一遍，或改用 `agent-voice-input hotwords add <term>` / `agent-voice-input hotwords remove <term>`）。"
    ),
    "invalid_json": (
        "模型在内联热词块中输出了无效 JSON，已安全剥离并跳过本次写入"
        "（可重说一遍，或改用 `agent-voice-input hotwords add <term>` / `agent-voice-input hotwords remove <term>`）。"
    ),
    "invalid_payload": (
        "模型输出的内联热词载荷不是 JSON 对象，已安全剥离并跳过本次写入"
        "（可重说一遍，或改用 `agent-voice-input hotwords add <term>` / `agent-voice-input hotwords remove <term>`）。"
    ),
    "unsupported_version": (
        "模型输出了不支持的内联热词协议版本，已跳过本次写入"
        "（可重说一遍，或改用 `agent-voice-input hotwords add <term>` / `agent-voice-input hotwords remove <term>`）。"
    ),
    "invalid_ops_list": (
        "模型输出的 ops 列表缺失、为空或超出单轮上限，已跳过本次写入"
        "（可拆分指令重说，或改用 `agent-voice-input hotwords add <term>` / `agent-voice-input hotwords remove <term>`）。"
    ),
    "secret_blocked": (
        "本次口述或内联指令命中凭据脱敏规则，已安全拦截并跳过本次内联热词写入。"
    ),
    "invalid_op": (
        "模型输出了不支持的操作类型，已跳过该被拒操作"
        "（如需修改词库，请直接运行 `agent-voice-input hotwords add <term>` 或 `agent-voice-input hotwords remove <term>`）。"
    ),
    "invalid_term": (
        "词条未通过 personal.txt 校验（为空或含禁用字符），已跳过该被拒操作；"
        "可先运行 `agent-voice-input hotwords check` 只读检查词库文件，"
        "确认写法合法后再按需用 `agent-voice-input hotwords add <term>` 或 `agent-voice-input hotwords remove <term>` 写入修改。"
    ),
    "invalid_alias": (
        "别名未通过校验（为空、含禁用字符，或用于不支持别名的改大小写操作），已跳过该被拒操作；"
        "可先运行 `agent-voice-input hotwords check <term>` 只读查看词条，"
        "确认写法合法后再按需用 `agent-voice-input hotwords add <term> --alias <alias>` "
        "或 `agent-voice-input hotwords remove <term> --alias <alias>` 写入修改。"
    ),
    "short_ascii_alias": (
        "纯 ASCII 别名短于 3 个字符，已跳过该被拒操作以避免误替换；"
        "请改用更长的误听别名，或用 `agent-voice-input hotwords add <term> --alias <alias>` 手动添加。"
    ),
    "self_alias": (
        "别名与规范词条本身相同，已跳过该被拒操作；"
        "请使用不同的误听别名，并通过 `agent-voice-input hotwords add <term> --alias <alias>` 添加。"
    ),
    "ungrounded": (
        "引用的词条或别名未在本轮或近期口述中出现（适用于新增别名或删除操作），已跳过该被拒操作；"
        "请清晰重说对应词条，或直接运行 `agent-voice-input hotwords add <term>` / `agent-voice-input hotwords remove <term>`。"
    ),
    "folded_remove_add": (
        "提示：同轮“先删后加且仅大小写不同”已自动折叠为就地改大小写（保留原有别名与置顶等元数据）。"
    ),
    "suppress_unreadable": (
        "无法安全读取 suppress.txt（权限异常、软链或 I/O 错误），已跳过该被拒操作；"
        "请检查 `agent-voice-input hotwords path` 同级目录中的 suppress.txt 并运行 `agent-voice-input hotwords check`。"
    ),
    "suppressed": (
        "词条或别名已被 suppress.txt 屏蔽，已跳过该被拒操作；"
        "请运行 `agent-voice-input hotwords check <term>` 查看整词与别名屏蔽状态，"
        "或在 `agent-voice-input hotwords path` 同级目录编辑 suppress.txt。"
    ),
    "conflict": (
        "同轮指令存在冲突，或与既有词条/别名冲突，已跳过该被拒操作；"
        "请运行 `agent-voice-input hotwords check <term>` 或 `agent-voice-input hotwords list` 排查后通过 CLI 修改。"
    ),
    "entry_limit": (
        "personal.txt 已达到最大词条数上限，已跳过该被拒操作；"
        "请先运行 `agent-voice-input hotwords list` 排查，并用 `agent-voice-input hotwords remove <term>` 清理不常用词条。"
    ),
    "max_aliases": (
        "该词条已达到别名数量上限（5 个），已跳过该被拒操作；"
        "请先运行 `agent-voice-input hotwords remove <term> --alias <alias>` 移除无用别名。"
    ),
    "protected": (
        "该词条受 '!' 置顶或 '# keep' 保护，无法通过语音删除；"
        "仅解除 '!' 置顶可运行 `agent-voice-input hotwords remove <term> --pin`（保留词条且不解除 '# keep'），"
        "解除 '# keep' 请手工编辑 `agent-voice-input hotwords path` 指向的 personal.txt，"
        "确认要整词删除则显式运行 `agent-voice-input hotwords remove <term>`。"
    ),
    "duplicate": (
        "词条或别名已存在于 personal.txt（或大小写已一致），未重复写入；"
        "可运行 `agent-voice-input hotwords check <term>` 只读查看详情，"
        "或用 `agent-voice-input hotwords add <term> --pin` / `agent-voice-input hotwords add <term> --alias <alias>` 补充置顶或别名。"
    ),
    "not_found": (
        "在 personal.txt 中未找到待删除的词条或别名；"
        "请运行 `agent-voice-input hotwords check <term>` 或 `agent-voice-input hotwords list` 核对。"
    ),
    "lock_busy": (
        "并发编辑导致热词文件锁正忙，已跳过本次写入；"
        "请稍后重说语音指令，或运行 `agent-voice-input hotwords add <term>` / `agent-voice-input hotwords remove <term>`。"
    ),
    "write_error": (
        "写入 personal.txt 失败（权限异常、软链或 I/O 错误）；"
        "请查看 daemon.log 并运行 `agent-voice-input hotwords check` 排查。"
    ),
}


def _append_common_diag_flags(flags: list[str], rec: Mapping[str, Any]) -> None:
    """Append diagnostic clues that apply to both delivered-ok and failed/cancelled records."""
    if rec.get("recitation_rescued") is True:
        flags.append("RECITATION_RESCUED")
    asr_retries = _safe_nonneg_int(rec.get("asr_retries"))
    retry_reasons = _extract_asr_retry_reasons(rec)
    eff_retries = asr_retries if asr_retries > 0 else len(retry_reasons)
    if eff_retries > 0:
        if retry_reasons:
            reason_csv = ",".join(retry_reasons)
            if eff_retries > len(retry_reasons):
                reason_csv = f"{reason_csv},+{eff_retries - len(retry_reasons)}"
            flags.append(f"ASR_RETRY({eff_retries}:{reason_csv})")
        else:
            flags.append(f"ASR_RETRY({eff_retries})")
    lock_wait_ms = _safe_nonneg_int(rec.get("refiner_lock_wait_ms"))
    if lock_wait_ms >= _SLOW_LOCK_WAIT_MS:
        flags.append(f"LOCK_WAIT({lock_wait_ms}ms)")
    queue_wait_ms = _safe_nonneg_int(rec.get("queue_wait_ms"))
    if queue_wait_ms >= _SLOW_QUEUE_WAIT_MS:
        flags.append(f"QUEUE_WAIT({queue_wait_ms}ms)")
    hw_error = rec.get("inline_hotwords_error") is True
    hw_reasons = _extract_inline_hotword_reasons(rec)
    excluded = (
        _INLINE_HW_NON_REJECT_REASONS | {"write_error"}
        if hw_error
        else _INLINE_HW_NON_REJECT_REASONS
    )
    if hw_error:
        flags.append("INLINE_HW_ERROR")
    hw_reject_reasons = tuple(r for r in hw_reasons if r not in excluded)
    if hw_reject_reasons:
        flags.append(f"INLINE_HW_REJECT({','.join(hw_reject_reasons)})")


def diagnose_record_flags(rec: Mapping[str, Any], *, is_first_for_session: bool) -> list[str]:
    """Return diagnostic warning/anomaly flags for a single local diagnostic record."""
    flags: list[str] = []
    if not _is_record_delivered_ok(rec):
        reason = str(rec.get("skipped_reason") or rec.get("paste_reason") or "error")
        flags.append(f"SKIP({reason})")
        _append_common_diag_flags(flags, rec)
        return flags
    missed_chunks = int(rec.get("asr_missed_chunks") or 0)
    if missed_chunks > 0:
        flags.append(f"PARTIAL_ASR({missed_chunks})")
    _append_common_diag_flags(flags, rec)
    fb = str(rec.get("refiner_fallback") or "").strip()
    is_passthrough_sh = fb == "single_hop_passthrough" and int(rec.get("refine_ms") or 0) == 0
    is_single_hop_asr = bool(rec.get("is_single_hop_refined")) or is_passthrough_sh
    rec_mode = str(rec.get("mode") or "agent").strip().lower()
    if fb and fb != "single_hop_passthrough":
        flags.append(f"FALLBACK({fb})")
    if (
        rec_mode != "general"
        and not str(rec.get("session_key") or "").strip()
        and (is_single_hop_asr or str(rec.get("refiner_provider") or "") not in ("", "off"))
    ):
        flags.append("NO_SESSION_CTX")
    raw_audio_sec = max(0.0, float(rec.get("raw_audio_sec") or 0.0))
    asr_slow_thr = (
        max(6000.0, raw_audio_sec * 120.0)
        if is_single_hop_asr
        else max(4500.0, raw_audio_sec * 100.0)
    )
    if float(rec.get("asr_ms") or 0) >= asr_slow_thr:
        flags.append("ASR_SLOW")
    if int(rec.get("refine_init_ms") or 0) >= 250:
        flags.append("COLD_INIT")
    if int(rec.get("refine_ms") or 0) >= 8000:
        flags.append("REFINE_SLOW")
    if int(rec.get("deliver_ms") or 0) >= _DELIVER_STALL_MS:
        flags.append("DELIVER_STALL")
    in_tok = rec.get("input_tokens")
    cached_tok = rec.get("cached_input_tokens")
    ctx_chars = int(rec.get("ctx_chars") or 0)
    if (
        isinstance(in_tok, int)
        and in_tok >= 2048
        and isinstance(cached_tok, int)
        and ctx_chars >= 4000
        and not is_first_for_session
    ):
        if (100.0 * cached_tok / in_tok) < 30.0:
            flags.append("CACHE_MISS")
    rsn_tok = rec.get("reasoning_tokens")
    thought_chars = rec.get("thought_chars")
    thought_chunks = rec.get("thought_chunks")
    if (isinstance(rsn_tok, int) and rsn_tok >= 256) or (
        isinstance(thought_chars, int) and thought_chars >= 400
    ):
        flags.append("REASONING_BLOAT")
    elif (isinstance(thought_chunks, int) and thought_chunks > 0) or (
        isinstance(thought_chars, int) and thought_chars > 0
    ):
        flags.append(f"THOUGHT({int(thought_chunks or 0)}/{int(thought_chars or 0)}c)")
    return flags


_DIAG_NUMERIC_FIELDS: frozenset[str] = frozenset(
    {
        "seq_id",
        "raw_audio_sec",
        "voiced_audio_sec",
        "silence_trimmed_sec",
        "silence_trim_cuts",
        "queue_wait_ms",
        "gate_ms",
        "sync_ms",
        "asr_ms",
        "asr_duration_ms",
        "refine_init_ms",
        "refine_ms",
        "refiner_lock_wait_ms",
        "refiner_session_init_ms",
        "deliver_ms",
        "total_ms",
        "asr_chars",
        "final_chars",
        "ctx_chars",
        "ctx_chunks",
        "input_tokens",
        "cached_input_tokens",
        "output_tokens",
        "reasoning_tokens",
        "thought_chunks",
        "thought_chars",
        "cache_hit_pct",
        "audio_tokens",
        "asr_input_tokens",
        "asr_cached_input_tokens",
        "asr_output_tokens",
        "asr_reasoning_tokens",
        "asr_audio_tokens",
        "asr_retries",
        "refiner_retries",
        "asr_chunks",
        "asr_missed_chunks",
        "recovery_count",
        "recovery_gap_ms",
        "rec_start_ms",
        "startup_first_byte_ms",
        "startup_deadzone_ms",
        "startup_reopen_count",
        "inline_hotwords_ops",
    }
)
_DIAG_BOOL_FIELDS: frozenset[str] = frozenset(
    {
        "ok",
        "switched_fallback",
        "pasted",
        "clipboard",
        "deferred_armed",
        "is_single_hop_refined",
        "refiner_fast",
        "dry_run",
        "capture_interrupted",
        "recitation_rescued",
        "steady_noise_gated",
        "startup_nonzero_timeout",
        "inline_hotwords_changed",
        "inline_hotwords_error",
    }
)
_DIAG_ENUM_FIELDS: frozenset[str] = frozenset(
    {
        "skipped_reason",
        "audio_source",
        "mode",
        "asr_provider",
        "asr_model",
        "refiner_provider",
        "refiner_model",
        "refiner_fallback",
        "paste_reason",
        "delivery_status",
        "ctx_fallback",
        "matched_by",
        "inline_hotwords_kind",
    }
)
_VALID_CTX_FALLBACK_ENUMS: frozenset[str] = frozenset(
    {"", "prior_hotwords", "prior_session"}
)
_DIAG_TEXT_FIELDS: frozenset[str] = frozenset(
    {
        "asr_request_id",
        "refiner_warning",
        "error",
        "audio_error",
    }
)
_ASR_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,128}$")
_DIAG_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_DIAG_VERSION_RE = re.compile(r"^[0-9A-Za-z._+-]{1,32}$")
_DIAG_BUILD_ID_RE = re.compile(r"^[0-9a-f]{12}$")


def _sanitize_diag_matched_by(raw: Any) -> str:
    return sanitize_matched_by_value(raw, fallback_unknown=False)


def _clean_single_line(text: str, redact_fn: Any, *, max_chars: int = 200) -> str:
    redacted = redact_fn(text)
    flat = " ".join(str(redacted).splitlines()).strip()
    return flat[:max_chars] if len(flat) > max_chars else flat


def _sanitize_diag_record(rec: Mapping[str, Any], redact_fn: Any) -> dict[str, Any]:
    """Filter a local diagnostic record through a strict field allowlist with secret redaction."""
    clean: dict[str, Any] = {}
    if "id" in rec and isinstance(rec["id"], str):
        raw_id = rec["id"].strip()
        if raw_id and _DIAG_ID_RE.fullmatch(raw_id):
            clean["id"] = raw_id
    if "version" in rec and isinstance(rec["version"], str):
        raw_ver = rec["version"].strip()
        if raw_ver and _DIAG_VERSION_RE.fullmatch(raw_ver):
            clean["version"] = raw_ver
    if "build_id" in rec and isinstance(rec["build_id"], str):
        raw_bid = rec["build_id"].strip()
        if raw_bid and _DIAG_BUILD_ID_RE.fullmatch(raw_bid):
            clean["build_id"] = raw_bid
    if "ts" in rec:
        ts_val = rec["ts"]
        if isinstance(ts_val, (int, float)) and not isinstance(ts_val, bool):
            clean["ts"] = ts_val
        elif isinstance(ts_val, str):
            ts_str = _clean_single_line(ts_val, redact_fn, max_chars=64)
            if ts_str and parse_diag_ts(ts_str) is not None:
                clean["ts"] = ts_str
    for k in _DIAG_NUMERIC_FIELDS:
        if k in rec:
            v = rec[k]
            if k == "startup_reopen_count":
                if isinstance(v, int) and not isinstance(v, bool) and v > 0:
                    clean[k] = v
            elif v is None or (isinstance(v, (int, float)) and not isinstance(v, bool)):
                clean[k] = v
    for k in _DIAG_BOOL_FIELDS:
        if k in rec and isinstance(rec[k], bool):
            clean[k] = rec[k]
    for k in _DIAG_ENUM_FIELDS:
        if k in rec and isinstance(rec[k], str):
            val = _clean_single_line(rec[k], redact_fn, max_chars=120) if rec[k] else ""
            if k == "ctx_fallback" and val not in _VALID_CTX_FALLBACK_ENUMS:
                val = ""
            elif k == "delivery_status" and val not in _VALID_DELIVERY_STATUS_ENUMS:
                val = ""
            elif k == "inline_hotwords_kind" and val not in _VALID_INLINE_HOTWORDS_KIND_ENUMS:
                val = ""
            elif k == "matched_by":
                val = _sanitize_diag_matched_by(val)
            clean[k] = val
    for k in _DIAG_TEXT_FIELDS:
        if k in rec and isinstance(rec[k], str) and rec[k].strip():
            if k == "asr_request_id":
                parts: list[str] = []
                total_len = 0
                for raw_part in rec[k].split(","):
                    part = raw_part.strip()
                    if part and _ASR_REQUEST_ID_RE.fullmatch(part):
                        clean_part = _clean_single_line(part, redact_fn, max_chars=256)
                        if not clean_part:
                            continue
                        added_len = len(clean_part) + (1 if parts else 0)
                        if total_len + added_len > 256:
                            break
                        parts.append(clean_part)
                        total_len += added_len
                if not parts:
                    continue
                clean[k] = ",".join(parts)
            else:
                clean[k] = sanitize_gemini_blocked_text(
                    _clean_single_line(rec[k], redact_fn, max_chars=200)
                )
    if "asr_chunk_secs" in rec and isinstance(rec["asr_chunk_secs"], list):
        clean["asr_chunk_secs"] = [
            float(x) for x in rec["asr_chunk_secs"] if isinstance(x, (int, float)) and not isinstance(x, bool)
        ]
    if "asr_chunk_ms" in rec and isinstance(rec["asr_chunk_ms"], list):
        clean_chunk_ms = [
            max(0, int(x))
            for x in rec["asr_chunk_ms"]
            if isinstance(x, int) and not isinstance(x, bool)
        ]
        if clean_chunk_ms:
            clean["asr_chunk_ms"] = clean_chunk_ms
    if "asr_retry_reasons" in rec and isinstance(rec["asr_retry_reasons"], (list, tuple)):
        clean_reasons: list[str] = []
        for raw_reason in rec["asr_retry_reasons"]:
            if len(clean_reasons) >= MAX_ASR_RETRY_REASONS:
                break
            tag = sanitize_asr_retry_reason(raw_reason)
            if tag and redact_fn(tag) == tag:
                clean_reasons.append(tag)
        if clean_reasons:
            clean["asr_retry_reasons"] = clean_reasons
    if "inline_hotword_reasons" in rec and isinstance(rec["inline_hotword_reasons"], (list, tuple)):
        clean_hw_reasons = list(
            cap_inline_hotword_reasons(rec["inline_hotword_reasons"], redact_fn=redact_fn)
        )
        if clean_hw_reasons:
            clean["inline_hotword_reasons"] = clean_hw_reasons
    return clean


def read_redacted_log_tail(
    log_path: Path,
    start_offset: int,
    env: Mapping[str, str],
    *,
    cfg: Config | None = None,
    max_bytes: int = 2048,
    max_lines: int = 12,
    max_line_chars: int = 240,
) -> str:
    """Read newly appended regular-file log lines since ``start_offset`` with secret redaction."""
    try:
        target_path = log_path
        st: os.stat_result | None = None
        try:
            cand_st = os.lstat(target_path)
            if stat.S_ISREG(cand_st.st_mode):
                st = cand_st
        except OSError:
            st = None
        if (st is None or st.st_size <= 0) and start_offset < 0:
            backup_path = log_path.with_name(f"{log_path.name}.1")
            try:
                bst = os.lstat(backup_path)
                if stat.S_ISREG(bst.st_mode) and bst.st_size > 0:
                    target_path = backup_path
                    st = bst
            except OSError:
                pass
        if st is None or st.st_size <= 0:
            return ""
        base = start_offset if 0 <= start_offset < st.st_size else max(0, st.st_size - max_bytes)
        seek_pos = max(base, st.st_size - max(256, int(max_bytes)))
        with open(target_path, "rb") as f:
            if seek_pos > 0:
                f.seek(seek_pos)
            raw = f.read()
        lines = [ln.rstrip() for ln in raw.decode("utf-8", errors="replace").splitlines() if ln.strip()]
        if not lines:
            return ""
        creds = resolve_credentials(cfg, env) if cfg is not None else None
        extra = creds.all_secret_values() if creds is not None else ()
        redacted = redact_secrets("\n".join(lines[-max_lines:]), env, cfg=cfg, extra_secrets=extra)
        clipped = [
            (ln[:max_line_chars] + "…") if len(ln) > max_line_chars else ln
            for ln in redacted.splitlines()
        ]
        return "\n".join(clipped)
    except Exception:
        return ""


def probe_optional_legacy_codex_sqlite(rt_dir: Path) -> dict[str, Any] | None:
    """Optionally inspect legacy ``codex-home/logs_2.sqlite`` read-only if present."""
    db_path = rt_dir / "codex-home" / "logs_2.sqlite"
    db_str = str(db_path)
    eff_wsl = _effective_is_wsl()
    if _is_unc_or_device_path_str(db_str) or is_wsl_slow_mount_path(db_str, wsl=eff_wsl):
        return None
    if not os.path.lexists(db_path):
        return None
    try:
        lst = os.lstat(db_path)
    except OSError:
        return None
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        return None
    try:
        with open_readonly_sqlite(
            db_path, wsl=eff_wsl, deadline=deadline_after(1.0), raise_on_error=True
        ) as conn:
            if conn is None:
                return {"present": True, "readable": False}
            with contextlib.closing(conn.cursor()) as cur:
                tables = {
                    str(r[0])
                    for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                if "logs" not in tables:
                    return {"present": True, "readable": True, "has_logs_table": False}
                cols = {str(r[1]) for r in cur.execute("PRAGMA table_info(logs)").fetchall()}
                cutoff_ts = int(time.time()) - 3600
                where_ts = f"WHERE ts >= {cutoff_ts}" if "ts" in cols else ""
                proc_cnt = 0
                if "process_uuid" in cols:
                    row = cur.execute(
                        f"SELECT COUNT(DISTINCT process_uuid) FROM logs {where_ts}"
                    ).fetchone()
                    proc_cnt = int(row[0] or 0) if row else 0
                warn_cnt = 0
                err_cnt = 0
                if "level" in cols:
                    for lvl, cnt in cur.execute(
                        f"SELECT UPPER(level), COUNT(*) FROM logs {where_ts} GROUP BY UPPER(level)"
                    ).fetchall():
                        if lvl == "WARN":
                            warn_cnt = int(cnt or 0)
                        elif lvl == "ERROR":
                            err_cnt = int(cnt or 0)
                return {
                    "present": True,
                    "readable": True,
                    "recent_1h_processes": proc_cnt,
                    "recent_1h_warns": warn_cnt,
                    "recent_1h_errors": err_cnt,
                }
    except Exception:
        return {"present": True, "readable": False}


def _percentile(vals: Sequence[float], pct: float) -> float | None:
    if not vals:
        return None
    s = sorted(float(v) for v in vals)
    k = (len(s) - 1) * (pct / 100.0)
    f, c = math.floor(k), math.ceil(k)
    return s[f] + (k - f) * (s[c] - s[f])


def summarize_diag_records(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compute latency, fallback, failure, and per-mode prefix-cache hit summary over annotated records."""
    ok_recs = [r for r in records if _is_record_delivered_ok(r)]
    asr_ms = [int(r["asr_ms"]) for r in ok_recs if isinstance(r.get("asr_ms"), (int, float))]
    ref_ms = [int(r["refine_ms"]) for r in ok_recs if isinstance(r.get("refine_ms"), (int, float))]
    tot_ms = [int(r["total_ms"]) for r in ok_recs if isinstance(r.get("total_ms"), (int, float))]
    hit_rates: list[float] = []
    agent_hit_rates: list[float] = []
    general_hit_rates: list[float] = []
    for r in ok_recs:
        in_t = r.get("input_tokens")
        c_t = r.get("cached_input_tokens")
        if isinstance(in_t, int) and in_t > 0 and isinstance(c_t, int):
            pct = 100.0 * c_t / in_t
            hit_rates.append(pct)
            mode_str = str(r.get("mode") or "agent").strip().lower()
            if mode_str == "general":
                general_hit_rates.append(pct)
            else:
                agent_hit_rates.append(pct)
    fallback_count = sum(
        1
        for r in ok_recs
        if str(r.get("refiner_fallback") or "").strip() not in ("", "single_hop_passthrough")
    )
    refiner_fast_count = sum(1 for r in ok_recs if r.get("refiner_fast") is True)
    recitation_rescued_count = sum(1 for r in records if r.get("recitation_rescued") is True)
    asr_retry_records = 0
    asr_retries_total = 0
    asr_retry_reason_counts: dict[str, int] = {}
    lock_wait_vals: list[int] = []
    queue_wait_vals: list[int] = []
    inline_hw_records = 0
    inline_hw_ops_total = 0
    inline_hw_changed_count = 0
    inline_hw_error_count = 0
    inline_hw_reason_counts: dict[str, int] = {}
    for r in records:
        r_retries = _safe_nonneg_int(r.get("asr_retries"))
        r_retry_reasons = _extract_asr_retry_reasons(r)
        eff_r_retries = r_retries if r_retries > 0 else len(r_retry_reasons)
        if eff_r_retries > 0:
            asr_retry_records += 1
            asr_retries_total += eff_r_retries
        for tag in r_retry_reasons:
            asr_retry_reason_counts[tag] = asr_retry_reason_counts.get(tag, 0) + 1
        lw = _safe_nonneg_int(r.get("refiner_lock_wait_ms"))
        if lw > 0:
            lock_wait_vals.append(lw)
        qw = _safe_nonneg_int(r.get("queue_wait_ms"))
        if qw > 0:
            queue_wait_vals.append(qw)
        hw_kind = str(r.get("inline_hotwords_kind") or "").strip()
        hw_ops = _safe_nonneg_int(r.get("inline_hotwords_ops"))
        hw_changed = r.get("inline_hotwords_changed") is True
        hw_error = r.get("inline_hotwords_error") is True
        hw_reasons = _extract_inline_hotword_reasons(r)
        if (
            hw_kind in ("pure_command", "mixed")
            or hw_ops > 0
            or hw_changed
            or hw_error
            or hw_reasons
        ):
            inline_hw_records += 1
            inline_hw_ops_total += hw_ops
            if hw_changed:
                inline_hw_changed_count += 1
            if hw_error:
                inline_hw_error_count += 1
            for tag in hw_reasons:
                inline_hw_reason_counts[tag] = inline_hw_reason_counts.get(tag, 0) + 1
    flag_counts: dict[str, int] = {}
    for r in records:
        for fl in r.get("diag_flags") or ():
            key = str(fl).split("(", 1)[0]
            flag_counts[key] = flag_counts.get(key, 0) + 1
    r1 = lambda v: round(v, 1) if v is not None else None
    avg_fn = lambda vals: round(sum(vals) / len(vals), 1) if vals else None
    return {
        "total": len(records),
        "ok_count": len(ok_recs),
        "failed_or_skipped": len(records) - len(ok_recs),
        "fallback_count": fallback_count,
        "refiner_fast_count": refiner_fast_count,
        "recitation_rescued_count": recitation_rescued_count,
        "asr_ms_p50": r1(_percentile(asr_ms, 50)),
        "refine_ms_p50": r1(_percentile(ref_ms, 50)),
        "total_ms_p50": r1(_percentile(tot_ms, 50)),
        "cache_hit_pct_avg": avg_fn(hit_rates),
        "agent_cache_hit_pct_avg": avg_fn(agent_hit_rates),
        "agent_cache_samples": len(agent_hit_rates),
        "general_cache_hit_pct_avg": avg_fn(general_hit_rates),
        "general_cache_samples": len(general_hit_rates),
        "asr_retry_records": asr_retry_records,
        "asr_retries_total": asr_retries_total,
        "asr_retry_reason_counts": asr_retry_reason_counts,
        "refiner_lock_wait_records": len(lock_wait_vals),
        "refiner_lock_wait_ms_p50": r1(_percentile(lock_wait_vals, 50)),
        "refiner_lock_wait_ms_max": max(lock_wait_vals) if lock_wait_vals else 0,
        "queue_wait_records": len(queue_wait_vals),
        "queue_wait_ms_max": max(queue_wait_vals) if queue_wait_vals else 0,
        "inline_hotwords_records": inline_hw_records,
        "inline_hotwords_ops_total": inline_hw_ops_total,
        "inline_hotwords_changed_count": inline_hw_changed_count,
        "inline_hotwords_error_count": inline_hw_error_count,
        "inline_hotword_reason_counts": inline_hw_reason_counts,
        "flag_counts": flag_counts,
    }


def _read_optional_status_snapshot(rt_dir: Path) -> dict[str, Any]:
    snap_path = rt_dir / "status.json"
    if not snap_path.is_file() or snap_path.is_symlink():
        return {}
    try:
        obj = json.loads(snap_path.read_text(encoding="utf-8"))
        return dict(obj) if isinstance(obj, Mapping) else {}
    except (OSError, ValueError):
        return {}


def _redact_obj(val: Any, redact_fn: Any) -> Any:
    if isinstance(val, str):
        return redact_fn(val)
    if isinstance(val, dict):
        return {str(k): _redact_obj(v, redact_fn) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [_redact_obj(v, redact_fn) for v in val]
    return val


def collect_live_diagnostics(
    cfg: Config,
    env: Mapping[str, str],
    *,
    runtime_dir: Path | None = None,
    window_title: str = "",
    last: int | None = None,
    hours: float | None = None,
    config_arg: str | Path | None = None,
) -> dict[str, Any]:
    """Collect a redacted, read-only diagnostic snapshot of the local voice-input runtime."""
    t0 = time.monotonic()
    eff_hours = parse_diag_hours(hours) if hours is not None else None
    creds = resolve_credentials(cfg, env)
    secrets = creds.all_secret_values()
    redact_fn = lambda s: redact_secrets(str(s), env, cfg=cfg, extra_secrets=secrets)

    rt_dir = runtime_dir if runtime_dir is not None else get_runtime_dir(env, create=False)
    default_last = DIAG_HOURS_DEFAULT_LAST if eff_hours is not None else DIAG_DEFAULT_LAST
    raw_last = default_last if last is None else int(last)
    last_n = max(1, min(DIAG_MAX_LAST, raw_last))

    status_obj: dict[str, Any] = {}
    records: list[dict[str, Any]] = []
    window_scan_truncated = False
    if eff_hours is not None:
        mem_records: list[dict[str, Any]] = []
        if rt_dir.is_dir():
            status_obj = probe_daemon_status(
                rt_dir, timeout_sec=1.5, history=DIAG_HOURS_ONLINE_IPC_LIMIT
            )
            raw_recs = status_obj.get("recent_results")
            if isinstance(raw_recs, list):
                mem_records = [r for r in raw_recs if isinstance(r, dict)]
        daemon_online = bool(status_obj.get("ok"))
        daemon_state = str(status_obj.get("state") or ("idle" if daemon_online else "stopped"))
        status_snapshot = (
            _read_optional_status_snapshot(rt_dir) if (not daemon_online and rt_dir.is_dir()) else {}
        )
        disk_records = read_diag_history(rt_dir, limit=DIAG_HOURS_SCAN_LIMIT) if rt_dir.is_dir() else []
        window_scan_truncated = len(disk_records) >= DIAG_HOURS_SCAN_LIMIT
        if daemon_online and mem_records:
            candidates = merge_recent_results(
                mem_records,
                disk_records,
                limit=DIAG_HOURS_SCAN_LIMIT + len(mem_records),
            )
        else:
            candidates = disk_records
        filtered = _filter_records_by_hours(candidates, hours=eff_hours, now_ts=time.time())
        records = filtered[-last_n:]
    else:
        if rt_dir.is_dir():
            status_obj = probe_daemon_status(rt_dir, timeout_sec=1.5, history=last_n)
            raw_recs = status_obj.get("recent_results")
            if isinstance(raw_recs, list):
                records = [r for r in raw_recs if isinstance(r, dict)]
        daemon_online = bool(status_obj.get("ok"))
        daemon_state = str(status_obj.get("state") or ("idle" if daemon_online else "stopped"))
        status_snapshot = (
            _read_optional_status_snapshot(rt_dir) if (not daemon_online and rt_dir.is_dir()) else {}
        )
        if not records and rt_dir.is_dir():
            records = read_diag_history(rt_dir, limit=last_n)

    explicit_cfg_arg = str(config_arg).strip() if config_arg is not None else ""
    explicit_cfg_env = str(env.get("AGENT_VOICE_INPUT_CONFIG") or "").strip()
    cfg_arg_for_sig = explicit_cfg_arg or (cfg.config_path if cfg.config_path else None)
    cur_cfg_path = resolve_config_source_path(cfg_arg_for_sig, env)
    default_cfg_cands = default_config_file_candidates(env)
    default_cfg_path = (
        resolve_config_source_path(default_cfg_cands[0], env)
        if default_cfg_cands
        else ""
    )
    config_explicit = bool(
        explicit_cfg_arg
        or (
            bool(explicit_cfg_env)
            and (not default_cfg_path or cur_cfg_path != default_cfg_path)
        )
        or (
            bool(cfg.config_path)
            and bool(cur_cfg_path)
            and (not default_cfg_path or cur_cfg_path != default_cfg_path)
        )
    )
    if daemon_online:
        drift = describe_daemon_drift(
            status_obj,
            current_config_sig=compute_config_signature(cfg_arg_for_sig, env),
            current_config_path=cur_cfg_path,
        )
    else:
        drift = None
    if isinstance(status_obj.get("pipeline"), Mapping):
        pipeline = status_obj.get("pipeline")
    else:
        from .refiner import resolve_pipeline_snapshot

        pipeline = resolve_pipeline_snapshot(cfg, creds, env).explain(cfg, env)

    sess_meta: dict[str, Any] = {"matched": False}
    try:
        tracker = SessionTracker(env=env, runtime_dir=rt_dir if rt_dir.is_dir() else None)
        snap = tracker.sync_session(window_title=window_title)
        if snap is not None:
            j_size = 0
            try:
                j_size = os.path.getsize(snap.match.jsonl_path)
            except OSError:
                j_size = 0
            is_remote_match = (
                str(getattr(snap.match, "origin", "") or "").strip().lower() == "remote"
                or bool(str(getattr(snap.match, "host_name", "") or "").strip())
            )
            clean_matched_by = sanitize_matched_by_value(
                getattr(snap.match, "matched_by", ""),
                is_remote=is_remote_match,
            )
            sess_meta = {
                "matched": True,
                "session_tag": mask_session_key(snap.session_key),
                "matched_by": clean_matched_by,
                "turns": len(snap.clean_turns),
                "generation": snap.generation,
                "dialog_chars": len(format_turns_text(snap.clean_turns, max_chars=250_000)),
                "jsonl_kb": round(j_size / 1024.0, 1),
                "hotword_count": len(snap.hotwords),
            }
    except Exception as exc:
        sess_meta = {"matched": False, "error": redact_fn(str(exc))}

    failed_files = list_failed_audios(rt_dir) if rt_dir.is_dir() else []
    newest_failed_ts = ""
    if failed_files:
        try:
            newest_failed_ts = time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(failed_files[0].stat().st_mtime)
            )
        except OSError:
            newest_failed_ts = "-"

    diag_path = rt_dir / DIAG_FILENAME
    if not diag_path.exists():
        legacy_path = rt_dir / _LEGACY_DIAG_FILENAME
        if legacy_path.is_file() and not legacy_path.is_symlink():
            diag_path = legacy_path
    diag_kb = 0.0
    if diag_path.is_file() and not diag_path.is_symlink():
        try:
            diag_kb = round(diag_path.stat().st_size / 1024.0, 1)
        except OSError:
            diag_kb = 0.0

    log_tail = (
        read_redacted_log_tail(rt_dir / "daemon.log", -1, env, cfg=cfg, max_bytes=1536, max_lines=8)
        if rt_dir.is_dir()
        else ""
    )
    legacy_sqlite = probe_optional_legacy_codex_sqlite(rt_dir) if rt_dir.is_dir() else None

    seen_skeys: set[str] = set()
    annotated_records: list[dict[str, Any]] = []
    for rec in records:
        skey = str(rec.get("session_key") or "").strip()
        is_first = bool(skey and skey not in seen_skeys)
        if skey:
            seen_skeys.add(skey)
        clean_rec = _sanitize_diag_record(rec, redact_fn)
        flags_input = {**clean_rec, "session_key": skey}
        flags = diagnose_record_flags(flags_input, is_first_for_session=is_first)
        clean_rec["has_saved_audio"] = bool(str(rec.get("saved_audio") or "").strip())
        clean_rec["session_tag"] = mask_session_key(skey)
        clean_rec["diag_flags"] = [redact_fn(fl) for fl in flags]
        annotated_records.append(clean_rec)

    summary_stats = summarize_diag_records(annotated_records)
    elapsed_ms = max(0, int(round((time.monotonic() - t0) * 1000)))
    asr_info = pipeline.get("asr") if isinstance(pipeline.get("asr"), Mapping) else {}
    ref_info = pipeline.get("refiner") if isinstance(pipeline.get("refiner"), Mapping) else {}
    eff_asr = str(status_obj.get("asr_provider") or asr_info.get("provider") or "")
    eff_ref = str(status_obj.get("refiner_provider") or ref_info.get("provider") or "")
    daemon_info: dict[str, Any] = {
        "online": daemon_online,
        "state": daemon_state,
        "pid": status_obj.get("pid") or status_snapshot.get("pid"),
        "version": str(status_obj.get("version") or status_snapshot.get("version") or ""),
        "build_id": str(status_obj.get("build_id") or status_snapshot.get("build_id") or ""),
        "code_drift": bool(drift and drift["drifted"]),
        "drift_reason": str(drift["reason"]) if (drift and drift["drifted"]) else "",
        "config_drift": bool(drift and drift.get("config_drift")),
        "config_drift_reason": (
            str(drift.get("config_drift_reason") or "")
            if (drift and drift.get("config_drift"))
            else ""
        ),
        "config_explicit": config_explicit,
        "seq_id": status_obj.get("seq_id", 0),
        "pending_count": status_obj.get("pending_count", 0),
        "shim_ok": status_obj.get("shim_ok"),
        "asr_provider": eff_asr,
        "asr_model": asr_info.get("model") or "",
        "refiner_provider": eff_ref,
        "refiner_model": ref_info.get("model") or "",
        "refiner_effort": ref_info.get("effort") or "",
    }
    if daemon_err := str(status_obj.get("error") or "").strip():
        daemon_info["error"] = redact_fn(daemon_err)

    storage_info: dict[str, Any] = {
        "runtime_dir_exists": rt_dir.is_dir(),
        "diag_kb": diag_kb,
        "failed_audio_count": len(failed_files),
        "newest_failed_at": newest_failed_ts,
    }
    if legacy_sqlite is not None:
        storage_info["legacy_codex_sqlite"] = legacy_sqlite

    payload: dict[str, Any] = {
        "version": __version__,
        "diag_elapsed_ms": elapsed_ms,
        "requested_last": last_n,
        "daemon": daemon_info,
        "pipeline": dict(pipeline),
        "summary": summary_stats,
        "session_match": sess_meta,
        "storage": storage_info,
        "recent_results": annotated_records,
        "daemon_log_tail": log_tail,
    }
    if eff_hours is not None:
        payload["requested_hours"] = eff_hours
        payload["window_scan_limit"] = DIAG_HOURS_SCAN_LIMIT
        payload["window_scan_truncated"] = window_scan_truncated
    return _redact_obj(payload, redact_fn)


def _fmt_time_short(ts_val: Any) -> str:
    parsed = parse_diag_ts(ts_val)
    if parsed is not None and parsed > 0:
        return time.strftime("%H:%M:%S", time.localtime(parsed))
    return "-"


def _fmt_opt_int(val: Any) -> str:
    return str(val) if isinstance(val, int) and not isinstance(val, bool) else "-"


def format_live_diagnostics_markdown(payload: Mapping[str, Any]) -> str:
    """Render a redacted live diagnostics payload as readable Markdown."""
    d_info = payload["daemon"]
    sess_meta = payload["session_match"]
    storage = payload["storage"]
    stats = payload["summary"]
    annotated_records = payload["recent_results"]
    last_n = int(payload.get("requested_last") or len(annotated_records) or 10)

    if d_info.get("online"):
        status_label = "ONLINE"
    elif d_info.get("state") == "unresponsive":
        status_label = "UNRESPONSIVE"
    elif d_info.get("state") == "error":
        status_label = "ERROR"
    else:
        status_label = "STOPPED"

    lines = [
        f"# `agent-voice-input` Live Diagnostics (`v{payload['version']}`, `{payload['diag_elapsed_ms']}ms`)",
        "",
        f"- Daemon: `{status_label}` (state=`{d_info['state']}`, pid=`{d_info['pid'] or '-'}`, pending=`{d_info['pending_count']}`, shim_ok=`{d_info['shim_ok']}`)",
    ]
    raw_cfg_rsn = str(d_info.get("config_drift_reason") or "").strip()
    cfg_rsn = (
        raw_cfg_rsn
        if raw_cfg_rsn in _VALID_CONFIG_DRIFT_REASONS
        else _CONFIG_DRIFT_REASON_CHANGED
    )
    restart_cmd = (
        "agent-voice-input restart --config <path>"
        if (
            d_info.get("config_explicit") is True
            or (bool(d_info.get("config_drift")) and cfg_rsn == _CONFIG_DRIFT_REASON_DIFFERS)
        )
        else "agent-voice-input restart"
    )
    if d_info.get("error"):
        lines.append(f"- Daemon Warning: `{d_info['error']}` (try `{restart_cmd}`)")
    if d_info.get("code_drift"):
        lines.append(
            f"- Version/Code Drift: `{d_info.get('drift_reason') or 'mismatch'}` — run `{restart_cmd}`"
        )
    if d_info.get("config_drift"):
        lines.append(f"- Config Drift: `{cfg_rsn}` — run `{restart_cmd}`")
    pipeline_summary = str((payload.get("pipeline") or {}).get("summary") or "").strip()
    if pipeline_summary:
        lines.append(f"- Pipeline: {pipeline_summary}")
    else:
        lines.append(
            f"- Configured Pipeline: Stage 1 `{d_info['asr_provider']}/{d_info['asr_model']}` -> "
            f"Stage 2 `{d_info['refiner_provider']}/{d_info['refiner_model'] or '-'}` (`effort={d_info['refiner_effort']}`)"
        )

    if stats.get("total", 0) > 0:
        f_ms = lambda v: f"{v}ms" if v is not None else "-"
        agent_hit = stats.get("agent_cache_hit_pct_avg")
        general_hit = stats.get("general_cache_hit_pct_avg")
        agent_n = int(stats.get("agent_cache_samples") or 0)
        general_n = int(stats.get("general_cache_samples") or 0)
        if agent_hit is not None and general_hit is not None:
            cache_part = (
                f"avg cache_hit: agent=`{agent_hit}%` (n={agent_n}), "
                f"general=`{general_hit}%` (n={general_n})"
            )
        elif agent_hit is not None:
            cache_part = f"avg cache_hit(agent)=`{agent_hit}%`"
        elif general_hit is not None:
            cache_part = f"avg cache_hit(general)=`{general_hit}%`"
        else:
            hit_s = f"{stats['cache_hit_pct_avg']}%" if stats.get("cache_hit_pct_avg") is not None else "-"
            cache_part = f"avg cache_hit=`{hit_s}`"
        recitation_rescued_cnt = int(stats.get("recitation_rescued_count") or 0)
        recitation_part = (
            f", recitation_rescued=`{recitation_rescued_cnt}`"
            if recitation_rescued_cnt > 0
            else ""
        )
        fast_cnt = _safe_nonneg_int(stats.get("refiner_fast_count"))
        fast_part = f", fast=`{fast_cnt}/{stats['ok_count']}`" if fast_cnt > 0 else ""
        lines.append(
            f"- Recent Stats (`{stats['ok_count']}/{stats['total']}` ok, fallbacks=`{stats['fallback_count']}`, "
            f"failed/skipped=`{stats['failed_or_skipped']}`{recitation_part}{fast_part}): "
            f"p50 total=`{f_ms(stats.get('total_ms_p50'))}` (ASR=`{f_ms(stats.get('asr_ms_p50'))}`, "
            f"Refine=`{f_ms(stats.get('refine_ms_p50'))}`), {cache_part}"
        )
        asr_retry_total = _safe_nonneg_int(stats.get("asr_retries_total"))
        asr_retry_recs = _safe_nonneg_int(stats.get("asr_retry_records"))
        raw_retry_counts = stats.get("asr_retry_reason_counts")
        retry_counts: dict[str, int] = {}
        if isinstance(raw_retry_counts, Mapping):
            for k, v in raw_retry_counts.items():
                tag = sanitize_asr_retry_reason(k)
                cnt = _safe_nonneg_int(v)
                if tag and cnt > 0:
                    retry_counts[tag] = retry_counts.get(tag, 0) + cnt
        if asr_retry_total > 0 or retry_counts:
            eff_total = asr_retry_total if asr_retry_total > 0 else sum(retry_counts.values())
            rec_part = f" across `{asr_retry_recs}` utterance(s)" if asr_retry_recs > 0 else ""
            if retry_counts:
                rsn_items = [
                    f"`{k}={v}`"
                    for k, v in sorted(retry_counts.items(), key=lambda kv: (-kv[1], kv[0]))
                ]
                captured = sum(retry_counts.values())
                if eff_total > captured:
                    rsn_items.append(f"`+{eff_total - captured} untagged/capped`")
                rsn_part = f" ({', '.join(rsn_items)})"
            else:
                rsn_part = ""
            lines.append(f"- ASR Retries: `{eff_total}` total{rec_part}{rsn_part}")

        lock_wait_recs = _safe_nonneg_int(stats.get("refiner_lock_wait_records"))
        lock_wait_max = _safe_nonneg_int(stats.get("refiner_lock_wait_ms_max"))
        lock_wait_p50 = stats.get("refiner_lock_wait_ms_p50")
        queue_wait_recs = _safe_nonneg_int(stats.get("queue_wait_records"))
        queue_wait_max = _safe_nonneg_int(stats.get("queue_wait_ms_max"))
        wait_parts: list[str] = []
        if lock_wait_recs > 0 or lock_wait_max > 0:
            lw_bits = []
            if lock_wait_recs > 0:
                lw_bits.append(f"`{lock_wait_recs}` utterance(s)")
            if (
                isinstance(lock_wait_p50, (int, float))
                and not isinstance(lock_wait_p50, bool)
                and math.isfinite(lock_wait_p50)
            ):
                lw_bits.append(f"p50=`{lock_wait_p50}ms`")
            lw_bits.append(f"max=`{lock_wait_max}ms`")
            wait_parts.append(
                f"refiner lock_wait ({', '.join(lw_bits)}; included in `Refine`/`refine_ms`)"
            )
        if queue_wait_recs > 0 or queue_wait_max > 0:
            qw_bits = []
            if queue_wait_recs > 0:
                qw_bits.append(f"`{queue_wait_recs}` utterance(s)")
            qw_bits.append(f"max=`{queue_wait_max}ms`")
            wait_parts.append(
                f"enqueue queue_wait ({', '.join(qw_bits)}; enqueue-to-worker wait)"
            )
        if wait_parts:
            lines.append(f"- Wait Breakdown: {'; '.join(wait_parts)}")

        hw_recs = _safe_nonneg_int(stats.get("inline_hotwords_records"))
        hw_ops_total = _safe_nonneg_int(stats.get("inline_hotwords_ops_total"))
        hw_changed = _safe_nonneg_int(stats.get("inline_hotwords_changed_count"))
        hw_errors = _safe_nonneg_int(stats.get("inline_hotwords_error_count"))
        raw_hw_counts = stats.get("inline_hotword_reason_counts")
        hw_counts: dict[str, int] = {}
        if isinstance(raw_hw_counts, Mapping):
            for k, v in raw_hw_counts.items():
                if (
                    isinstance(k, str)
                    and k in INLINE_HOTWORD_REASON_CODES
                    and INLINE_HOTWORD_REASON_RE.fullmatch(k)
                ):
                    cnt = _safe_nonneg_int(v)
                    if cnt > 0:
                        hw_counts[k] = hw_counts.get(k, 0) + cnt
        if hw_recs > 0 or hw_ops_total > 0 or hw_changed > 0 or hw_errors > 0 or hw_counts:
            hw_bits = [
                f"`{hw_recs}` utterance(s)",
                f"parsed_ops=`{hw_ops_total}`",
                f"changed=`{hw_changed}`",
            ]
            if hw_errors > 0:
                hw_bits.append(f"errors=`{hw_errors}`")
            sorted_hw_counts: list[tuple[str, int]] = []
            if hw_counts:
                sorted_hw_counts = sorted(
                    hw_counts.items(), key=lambda kv: (-kv[1], kv[0])
                )
                rsn_items = [f"`{k}={v}`" for k, v in sorted_hw_counts]
                hw_bits.append(f"reasons=({', '.join(rsn_items)})")
            lines.append(f"- Inline Hotwords: {', '.join(hw_bits)}")
            for k, _cnt in sorted_hw_counts:
                lines.append(f"  - `{k}`: {_INLINE_HOTWORD_REASON_GUIDANCE[k]}")

    if sess_meta.get("matched"):
        lines.append(
            f"- Active Session Match: `{sess_meta['session_tag']}` via `{sess_meta['matched_by']}` "
            f"(turns=`{sess_meta['turns']}`, gen=`{sess_meta['generation']}`, dialog_chars=`{sess_meta['dialog_chars']}`, "
            f"jsonl=`{sess_meta['jsonl_kb']} KB`, hotwords=`{sess_meta['hotword_count']}`)"
        )
    else:
        err_sfx = f" ({sess_meta['error']})" if sess_meta.get("error") else ""
        lines.append(f"- Active Session Match: `none`{err_sfx}")

    failed_cnt = int(storage.get("failed_audio_count") or 0)
    newest_failed_ts = str(storage.get("newest_failed_at") or "")
    failed_note = f"`{failed_cnt}` (newest: `{newest_failed_ts}`)" if failed_cnt else "`0`"
    lines.append(
        f"- Runtime Storage: `diag.jsonl`=`{storage.get('diag_kb', 0.0)} KB` | `failed/` WAVs={failed_note}"
    )

    legacy_sqlite = storage.get("legacy_codex_sqlite")
    if legacy_sqlite is not None:
        if legacy_sqlite.get("readable") and legacy_sqlite.get("has_logs_table", True):
            lines.append(
                f"- Legacy `codex-home/logs_2.sqlite` (1h): processes=`{legacy_sqlite.get('recent_1h_processes', 0)}`, "
                f"WARN=`{legacy_sqlite.get('recent_1h_warns', 0)}`, ERROR=`{legacy_sqlite.get('recent_1h_errors', 0)}`"
            )
        else:
            lines.append("- Legacy `codex-home/logs_2.sqlite`: present (unreadable or empty schema)")

    raw_hours = payload.get("requested_hours")
    has_window = (
        isinstance(raw_hours, (int, float))
        and not isinstance(raw_hours, bool)
        and math.isfinite(raw_hours)
        and raw_hours > 0.0
    )
    hours_lbl = f"{float(raw_hours):g}h" if has_window else ""
    lines.append("")
    if has_window:
        lines.append(
            f"## Recent Utterances (last `{len(annotated_records)}` of requested `{last_n}`, window=`{hours_lbl}`)"
        )
    else:
        lines.append(f"## Recent Utterances (last `{len(annotated_records)}` of requested `{last_n}`)")
    if has_window and payload.get("window_scan_truncated"):
        scan_lim = _safe_nonneg_int(payload.get("window_scan_limit")) or DIAG_HOURS_SCAN_LIMIT
        lines.append(
            f"_Note: time-window scan reached the bounded limit of `{scan_lim}` recent `diag.jsonl` records; older entries within `{hours_lbl}` may be omitted._"
        )
    lines.append("")
    if not annotated_records:
        if has_window:
            lines.append(f"_No utterance diagnostics recorded in the last `{hours_lbl}`._")
        else:
            lines.append("_No utterance diagnostics recorded yet._")
    else:
        lines.append(
            "| Seq | Time | Session | Audio(s) | Sync | ASR | Init | Refine | Deliv | Total(ms) | Ctx(ch/chr) | In / Cached (Hit%) | Rsn | Flags |"
        )
        lines.append(
            "| ---: | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |"
        )
        for rec in annotated_records:
            in_t = rec.get("input_tokens")
            c_t = rec.get("cached_input_tokens")
            if isinstance(in_t, int) and in_t > 0 and isinstance(c_t, int):
                tok_col = f"{in_t} / {c_t} ({100.0 * c_t / in_t:.1f}%)"
            elif isinstance(in_t, int):
                tok_col = f"{in_t} / -"
            else:
                tok_col = "-"
            flags_str = ", ".join(rec.get("diag_flags") or []) or "OK"
            if hw_info := _format_inline_hotwords_info(rec):
                flags_str += f" {hw_info}"
            if warn := sanitize_gemini_blocked_text(
                str(rec.get("refiner_warning") or rec.get("error") or "").strip()
            ):
                flags_str += f" `{warn[:48]}`"
            raw_sec = float(rec.get("raw_audio_sec") or 0.0)
            voiced_sec = float(rec.get("voiced_audio_sec") or 0.0)
            trimmed_sec = float(rec.get("silence_trimmed_sec") or 0.0)
            audio_col = (
                f"{voiced_sec:.1f}/{raw_sec:.1f}→{max(0.0, raw_sec - trimmed_sec):.1f}"
                if trimmed_sec > 0.0
                else f"{voiced_sec:.1f}/{raw_sec:.1f}"
            )
            refine_ms_val = int(rec.get("refine_ms") or 0)
            lock_wait_val = _safe_nonneg_int(rec.get("refiner_lock_wait_ms"))
            sess_init_val = _safe_nonneg_int(rec.get("refiner_session_init_ms"))
            incl_bits: list[str] = []
            if refine_ms_val > 0:
                if lock_wait_val > 0:
                    incl_bits.append(f"lock {lock_wait_val}")
                if sess_init_val > 0:
                    incl_bits.append(f"sess {sess_init_val}")
            refine_col = (
                f"{refine_ms_val} (incl. {', '.join(incl_bits)})"
                if incl_bits
                else f"{refine_ms_val}"
            )
            lines.append(
                f"| {rec.get('seq_id', '-')} | {_fmt_time_short(rec.get('ts'))} | `{rec.get('session_tag')}` | "
                f"{audio_col} | "
                f"{int(rec.get('sync_ms') or 0)} | {int(rec.get('asr_ms') or 0)} | "
                f"{int(rec.get('refine_init_ms') or 0)} | {refine_col} | "
                f"{int(rec.get('deliver_ms') or 0)} | {int(rec.get('total_ms') or 0)} | "
                f"{int(rec.get('ctx_chunks') or 0)}/{int(rec.get('ctx_chars') or 0)} | "
                f"{tok_col} | {_fmt_opt_int(rec.get('reasoning_tokens'))} | {flags_str} |"
            )

    if log_tail := str(payload.get("daemon_log_tail") or "").strip():
        lines.extend(["", "## Recent `daemon.log` Tail (Redacted)", "", "```text", log_tail, "```"])
    return "\n".join(lines)


def _print_stdout_safe(text: str) -> None:
    """Print text to stdout without raising UnicodeEncodeError on non-UTF-8 text streams."""
    target = sys.stdout
    try:
        print(text, file=target)
        return
    except UnicodeEncodeError:
        pass
    enc = getattr(target, "encoding", None) or "ascii"
    try:
        safe_text = text.encode(enc, errors="replace").decode(enc, errors="replace")
    except LookupError:  # pragma: no cover - defensive fallback for non-standard stream encoding names
        safe_text = text.encode("ascii", errors="replace").decode("ascii")
    print(safe_text, file=target)


def _write_stdout_utf8_line(text: str) -> None:
    """Write text to stdout as UTF-8 bytes via ``.buffer`` when available, falling back to safe text output."""
    target = sys.stdout
    buf = getattr(target, "buffer", None)
    if buf is not None:
        try:
            target.flush()
        except Exception:  # pragma: no cover - best-effort flush before raw buffer write
            pass
        buf.write(f"{text}\n".encode("utf-8", errors="replace"))
        try:
            buf.flush()
        except Exception:  # pragma: no cover - best-effort flush after raw buffer write
            pass
        return
    _print_stdout_safe(text)


def _json_dumps_for_stdout(obj: Any, *, indent: int | None = None) -> str:
    """Serialize JSON for stdout, escaping non-ASCII when the stream is not UTF-8."""
    out_enc = str(getattr(sys.stdout, "encoding", "") or "").strip().lower().replace("_", "-")
    use_ascii = bool(out_enc) and out_enc not in ("utf-8", "utf8")
    return json.dumps(obj, ensure_ascii=use_ascii, indent=indent)


def run_diagnose_command(
    cfg: Config,
    env: Mapping[str, str],
    *,
    runtime_dir: str = "",
    window_title: str = "",
    last: int | None = None,
    hours: float | None = None,
    config_arg: str | Path | None = None,
    as_json: bool = False,
) -> int:
    """Execute read-only live diagnostics and print Markdown or JSON to stdout."""
    rt_path = Path(runtime_dir).expanduser().resolve() if runtime_dir.strip() else None
    payload = collect_live_diagnostics(
        cfg,
        env,
        runtime_dir=rt_path,
        window_title=window_title,
        last=last,
        hours=hours,
        config_arg=config_arg,
    )
    if as_json:
        _print_stdout_safe(_json_dumps_for_stdout(payload, indent=2))
    else:
        _write_stdout_utf8_line(format_live_diagnostics_markdown(payload))
    return 0
