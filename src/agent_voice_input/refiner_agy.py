"""Local Antigravity CLI (``agy acp``) Stage 2 refiner implementation."""

from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass, field, replace
import hashlib
import json
import logging
import os
from pathlib import Path
import queue
import random
import re
import secrets
import stat
import subprocess
import threading
import time
from typing import Any, Callable, Mapping, Sequence

from . import _os_compat, __version__, local_cli
from ._vendor.py_zerokit import (
    atomic_io as _zerokit_atomic_io,
    file_lock as _zerokit_file_lock,
)
from ._remote_probe import (
    PRIOR_SESSION_PREFIX,
    PRIOR_SESSION_SUFFIX,
    SESSION_REF_SUFFIX,
)
from .cancel import CancelToken, combine_cancel_check as _combine_cancel_check
from .config import (
    Config,
    ConfigError,
    ProviderCredentials,
    ensure_secure_dir,
    get_runtime_dir,
    inspect_agy_bin,
    is_allowed_agy_audio_model,
    redact_secrets,
    resolve_credentials,
    validate_effort_value,
)
from .http_retry import compute_retry_delay, is_policy_block_http_error, make_rate_pacer_key
from .inline_hotwords import RecentUtterance
from .llm_common import (
    AsrResult,
    MAX_ASR_RETRY_REASONS,
    _EMPTY_USAGE,
    _TokenUsageTuple,
    _opt_int,
    cap_asr_retry_reasons,
    strip_lenticular_artifacts,
)
from .prompts import (
    AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER,
    AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER_INLINE,
    REFINER_TASK_REMINDER,
    REFINER_TASK_REMINDER_INLINE,
    SINGLE_HOP_MULTI_TURN_TASK_REMINDER,
    SINGLE_HOP_TASK_REMINDER,
    build_single_hop_audio_system_prompt,
)
from .refiner_core import (
    BaseRefiner,
    NoopRefiner,
    PERSONAL_DICTATION_PREFIX,
    PERSONAL_DICTATION_SUFFIX,
    RefinerResult,
    _RefinerAttemptError,
    _SESSION_REF_PREFIX,
    _cancel_fallback_kind,
    _fallback_result,
    _is_protocol_block_echo,
    _is_vocab_hints_block,
    _ms,
    _run_refiner_retry_loop,
    _safe_refiner_log_code,
    _safe_refiner_log_kind,
    _safe_refiner_log_model,
    _unpack,
    acquire_lock_until,
    build_final_refiner_block,
    compute_context_delta,
    effective_refiner_timeout_sec,
    extract_appendable_ref_body,
    prepare_refiner_turn,
    sleep_cooperative,
    stop_process_group,
)
from .session_ctx import SessionTracker

logger = logging.getLogger(__name__)
_AGY_AGENT_NAME = "avi-refiner"
_AGY_PROMPT_PREFIX = "[avi-refiner]\n"
_AGY_AGENT_MD_CONTENT = (
    "---\n"
    "name: avi-refiner\n"
    "description: Stateless text-only voice transcript refiner with zero tools.\n"
    "inheritCustomizations: false\n"
    "excludeDefaultComponents: true\n"
    "subagent: false\n"
    "tools: []\n"
    "---\n"
    "You are a stateless, non-conversational voice-dictation text editor with zero tools. "
    "Do NOT deliberate, analyze rules, or plan answers in internal reasoning—output the cleaned text directly and immediately.\n"
)
_AGY_ENV_KEEP: frozenset[str] = frozenset(
    {
        "HOME",
        "PATH",
        "USER",
        "LOGNAME",
        "SHELL",
        "LANG",
        "TMPDIR",
        "TERM",
        "DBUS_SESSION_BUS_ADDRESS",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "NODE_EXTRA_CA_CERTS",
        "GEMINI_API_KEY",
        "GOOGLE_GEMINI_BASE_URL",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_CLOUD_LOCATION",
        "CLOUDSDK_CONFIG",
    }
)
_AGY_ENV_PREFIXES: tuple[str, ...] = (
    "AGY_",
    "ANTIGRAVITY_",
    "GEMINI_",
    "GOOGLE_",
    "XDG_",
    "LC_",
)
_AGY_EFFORT_SUFFIXES: tuple[str, ...] = ("minimal", "low", "medium", "high", "xhigh", "extra", "max")
_AGY_FILTER_NOTICE = "This request was blocked by Gemini's filters"
_AGY_REFUSAL_STOPS: frozenset[str] = frozenset(
    {
        "refusal",
        "safety",
        "content_filter",
        "prohibited_content",
        "blocklist",
        "recitation",
        "spii",
        "image_safety",
        "model_armor",
        "jailbreak",
    }
)
_AGY_KNOWN_ERROR_STOPS: frozenset[str] = frozenset({"max_tokens", "cancelled", "max_turn_requests"})
_AGY_ERROR_LINE_RE = re.compile(r"AGY_ERROR:\s*(\{.*\})\s*$", re.M)
_AGY_PRINT_TIMEOUT_RE = re.compile(r"print timeout after \S+ with turn in progress")
_AGY_RESUME_MISS_RE = re.compile(
    r"(?:session|conversation).*(?:not found|invalid|unknown|missing|expired)", re.I
)
_AGY_UNKNOWN_FLAG_PHRASE_RE = re.compile(
    r"(?:flag provided but not defined|unknown (?:flag|shorthand flag|option|argument)|"
    r"unrecognized (?:option|argument|flag)s?|unexpected argument|invalid option)",
    re.I,
)
_AGY_ISO_FLAG_NAME_RE = re.compile(
    r"(?:gemini[-_]dir|app[-_]data[-_]dir|disable[-_]telemetry)",
    re.I,
)
_AGY_AUTH_REQUIRED_RE = re.compile(
    r"(?:auth(?:entication)?\s+required|not\s+(?:signed|logged)\s+in|silent\s+sign-in\s+failed)",
    re.I,
)
_AGY_NON_RETRYABLE_SOURCES: frozenset[str] = frozenset(
    {
        "auth",
        "denied",
        "tool",
        "filtered",
        "refusal",
        "config",
        "missing_cli",
        "max_tokens",
        "max_turn_requests",
        "cancelled",
        "upstream_cancelled",
        "payload_too_large",
    }
)

_AGY_ISO_PARENT_NAME = "iso"
_AGY_ISO_APP_DIR_NAME = "avi-iso"
_AGY_ISO_LOCK_SUFFIX = ".lock"
_AGY_ISO_MGR_LOCK_NAME = ".iso_mgr.lock"
_AGY_ISO_LEGACY_LOCK_NAME = ".lock"
_AGY_ISO_MGR_LOCK_CREATE_TIMEOUT_SEC: float = 5.0
_AGY_ISO_MGR_LOCK_SCAN_TIMEOUT_SEC: float = 0.2
_AGY_OAUTH_TOKEN_NAME = "antigravity-oauth-token"
_AGY_ISO_DIR_RE = re.compile(r"^[1-9]\d{0,9}-[1-9]\d{0,9}-[0-9a-f]{8,16}$")
_AGY_SAFE_SID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_AGY_COLD_CLEAN_DIRS: tuple[str, ...] = (
    "brain",
    "conversations",
    "annotations",
    "implicit",
    "crashes",
    "log",
    "presence",
    "media_cas",
)
_AGY_HOT_CLEAN_PREFIX_DIRS: tuple[str, ...] = (
    "conversations",
    "annotations",
    "presence",
)
_AGY_HOT_CLEANUP_MAX_SEC: float = 2.5
_AGY_HOT_CLEANUP_MIN_BUDGET_SEC: float = 0.15
_AGY_AUDIO_UPLOADED_DIR_NAME: str = ".user_uploaded"
_AGY_AUDIO_PREFERRED_MODELS: tuple[str, ...] = ("gemini-helium", "gemini-4-hydrogen")
_AGY_AUDIO_SESSION_IDLE_TTL_SEC: float = 600.0
_AGY_AUDIO_MAX_CUMULATIVE_SEC: float = 600.0
_AGY_AUDIO_MAX_TURNS: int = 8
_AGY_GENERAL_AUDIO_GLOBAL_KEY: str = "__avi_general_audio__:global"
_AGY_GENERAL_AUDIO_APP_PREFIX: str = "__avi_general_audio__:app:"
_AGY_INSTANCE_SEQ_LOCK = threading.Lock()
_AGY_INSTANCE_SEQ = 0


class AgyAudioError(RuntimeError):
    """Secret-redacted local ``agy`` audio error carrying retry metadata for ``AgyAudioProvider``."""

    def __init__(
        self,
        message: str,
        *,
        env: Mapping[str, str] | None = None,
        cfg: Config | None = None,
        extra_secrets: Sequence[str] = (),
        retry_kind: str = "never",
        retries_used: int = 0,
        retry_reason: str = "retry_never",
        retry_reasons: Sequence[str] = (),
        request_sent: bool = False,
    ) -> None:
        super().__init__(redact_secrets(message, env, cfg=cfg, extra_secrets=extra_secrets))
        self.__cause__ = None
        self.__suppress_context__ = True
        self.retry_kind = retry_kind
        self.retries_used = max(0, int(retries_used))
        self.retry_reason = retry_reason
        self.retry_reasons = cap_asr_retry_reasons(retry_reasons)
        self.request_sent = bool(request_sent)


def _next_agy_instance_seq() -> int:
    global _AGY_INSTANCE_SEQ
    with _AGY_INSTANCE_SEQ_LOCK:
        _AGY_INSTANCE_SEQ += 1
        return _AGY_INSTANCE_SEQ


def _agy_is_safe_session_id(sid: str) -> bool:
    return isinstance(sid, str) and bool(_AGY_SAFE_SID_RE.fullmatch(sid))


def _agy_is_unsupported_iso_flags_stderr(stderr_text: str) -> bool:
    if not stderr_text:
        return False
    return bool(
        _AGY_UNKNOWN_FLAG_PHRASE_RE.search(stderr_text)
        and _AGY_ISO_FLAG_NAME_RE.search(stderr_text)
    )


def _agy_supports_session_close(init_res: Mapping[str, Any]) -> bool:
    caps = init_res.get("agentCapabilities")
    if isinstance(caps, Mapping):
        sess_caps = caps.get("sessionCapabilities")
        if not isinstance(sess_caps, Mapping):
            sess_caps = caps.get("session_capabilities")
        if isinstance(sess_caps, Mapping):
            raw = sess_caps.get("close")
            return raw is True or isinstance(raw, Mapping)
    return False


def _agy_supports_prompt_audio(init_res: Mapping[str, Any]) -> bool:
    caps = init_res.get("agentCapabilities")
    if isinstance(caps, Mapping):
        prompt_caps = caps.get("promptCapabilities")
        if not isinstance(prompt_caps, Mapping):
            prompt_caps = caps.get("prompt_capabilities")
        if isinstance(prompt_caps, Mapping):
            return prompt_caps.get("audio") is True
    return False


def _is_real_nonlink_dir(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return not _os_compat.is_reparse_link(st) and stat.S_ISDIR(st.st_mode)


def _clean_uploaded_audio_files(iso_root: Path | None, sid: str) -> bool:
    """Strictly verify non-symlink parent chain and delete all regular files in ``brain/<sid>/.user_uploaded/``.

    Preserves ``.user_uploaded/`` itself so subsequent warm turns in the same session keep working.
    Returns ``True`` when clean (including when ``brain`` / ``<sid>`` / ``.user_uploaded`` was not
    created), or ``False`` on any parent-chain violation, symlink/reparse point, non-regular entry,
    or non-``FileNotFoundError`` unlink error (caller must immediately retire session & worker).
    """
    if iso_root is None or not _agy_is_safe_session_id(sid):
        return False
    if not _is_real_nonlink_dir(iso_root):
        return False
    iso_app_dir = iso_root / _AGY_ISO_APP_DIR_NAME
    if not _is_real_nonlink_dir(iso_app_dir):
        return False

    brain_dir = iso_app_dir / "brain"
    sid_dir = brain_dir / sid
    uploaded_dir = sid_dir / _AGY_AUDIO_UPLOADED_DIR_NAME
    for cur in (brain_dir, sid_dir, uploaded_dir):
        try:
            os.lstat(cur)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        if not _is_real_nonlink_dir(cur):
            return False

    try:
        with os.scandir(uploaded_dir) as it:
            entries = list(it)
    except FileNotFoundError:
        return True
    except OSError:
        return False

    all_ok = True
    for entry in entries:
        try:
            est = entry.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError:
            all_ok = False
            continue
        if _os_compat.is_reparse_link(est) or not stat.S_ISREG(est.st_mode):
            all_ok = False
            continue
        try:
            _os_compat.safe_unlink_nofollow(Path(entry.path))
        except FileNotFoundError:
            continue
        except OSError:
            all_ok = False
    return all_ok


def _remove_isolated_oauth_token(iso_app_dir: Path, *, context: str) -> None:
    """Safely remove isolated ``antigravity-oauth-token`` without following symlinks on parent or token."""
    if not _is_real_nonlink_dir(iso_app_dir):
        return
    tok_dst = iso_app_dir / _AGY_OAUTH_TOKEN_NAME
    try:
        st = os.lstat(tok_dst)
    except OSError:
        return
    if not _os_compat.is_reparse_link(st) and stat.S_ISREG(st.st_mode):
        try:
            removed = _os_compat.safe_unlink_nofollow(tok_dst)
        except OSError:
            removed = False
        if removed:
            logger.info(
                "agy isolated oauth token copy removed during %s (replaced via atomic refresh)",
                context,
            )
    else:
        _os_compat.safe_rmtree_nofollow(tok_dst, ignore_errors=True)


def _hot_clean_session_files(iso_app_dir: Path, sid: str) -> int:
    """Remove per-session files for a closed ``sid`` inside ``iso_app_dir`` without following symlinks.

    Never touches ``media_cas/`` or ``conversation_summaries.db*``. Returns the count of
    suppressed non-``FileNotFoundError`` ``OSError`` failures left for cold cleanup.
    """
    if not _agy_is_safe_session_id(sid):
        return 0
    try:
        app_st = os.lstat(iso_app_dir)
    except FileNotFoundError:
        return 0
    except OSError:
        return 1
    if _os_compat.is_reparse_link(app_st) or not stat.S_ISDIR(app_st.st_mode):
        return 0

    skipped_errors = 0

    def _on_err(_p: Path, _exc: OSError) -> None:
        nonlocal skipped_errors
        skipped_errors += 1

    brain_dir = iso_app_dir / "brain"
    try:
        bst = os.lstat(brain_dir)
    except FileNotFoundError:
        bst = None
    except OSError:
        skipped_errors += 1
        bst = None
    if bst is not None and not _os_compat.is_reparse_link(bst) and stat.S_ISDIR(bst.st_mode):
        _os_compat.safe_rmtree_nofollow(
            brain_dir / sid, ignore_errors=True, on_error=_on_err
        )

    prefix = f"{sid}."
    for sub in _AGY_HOT_CLEAN_PREFIX_DIRS:
        sub_dir = iso_app_dir / sub
        try:
            sst = os.lstat(sub_dir)
        except FileNotFoundError:
            continue
        except OSError:
            skipped_errors += 1
            continue
        if _os_compat.is_reparse_link(sst) or not stat.S_ISDIR(sst.st_mode):
            continue
        try:
            with os.scandir(sub_dir) as it:
                entries = list(it)
        except FileNotFoundError:
            continue
        except OSError:
            skipped_errors += 1
            continue
        for entry in entries:
            if entry.name != sid and not entry.name.startswith(prefix):
                continue
            _os_compat.safe_rmtree_nofollow(
                Path(entry.path), ignore_errors=True, on_error=_on_err
            )
    return skipped_errors


def _cold_clean_iso_app_dir(iso_app_dir: Path) -> bool:
    """Clear session artifacts and isolated token inside ``iso_app_dir`` after worker exit.

    Returns ``True`` only when ``brain/`` is confirmed absent/removed (or ``iso_app_dir``
    itself does not exist); returns ``False`` on symlink/reparse violations or persistent
    deletion failures so the caller detaches the directory instead of reusing it.
    """
    for cur in (iso_app_dir.parent, iso_app_dir):
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        if _os_compat.is_reparse_link(st) or not stat.S_ISDIR(st.st_mode):
            return False

    brain_cleaned = True
    for sub in _AGY_COLD_CLEAN_DIRS:
        ok = _os_compat.safe_rmtree_nofollow(iso_app_dir / sub, ignore_errors=True)
        if sub == "brain" and not ok:
            brain_cleaned = False

    try:
        with os.scandir(iso_app_dir) as it:
            entries = list(it)
    except OSError:
        entries = []
    for entry in entries:
        name = entry.name
        if (
            name == "conversation_summaries.db"
            or name.startswith("conversation_summaries.db-")
            or name.startswith("conversation_summaries.db.")
        ):
            _os_compat.safe_rmtree_nofollow(Path(entry.path), ignore_errors=True)

    _remove_isolated_oauth_token(iso_app_dir, context="cold cleanup")

    if brain_cleaned:
        try:
            os.lstat(iso_app_dir / "brain")
        except FileNotFoundError:
            pass
        except OSError:
            brain_cleaned = False
        else:
            brain_cleaned = False
    return brain_cleaned


def _try_acquire_iso_mgr_lock(
    iso_parent: Path,
    *,
    timeout: float,
) -> _zerokit_file_lock.FileLock | None:
    """Best-effort short acquire of cross-process ``<iso_parent>/.iso_mgr.lock``."""
    mgr_path = iso_parent / _AGY_ISO_MGR_LOCK_NAME
    try:
        if timeout > 0:
            return _zerokit_file_lock.acquire(
                mgr_path, blocking=True, timeout=timeout, mode=0o600
            )
        return _zerokit_file_lock.acquire(mgr_path, blocking=False, mode=0o600)
    except (_zerokit_file_lock.LockBusyError, OSError):
        return None


def _release_and_unlink_iso_lock(
    iso_parent: Path,
    iso_lock: _zerokit_file_lock.FileLock | None,
    *,
    unlink_lock: bool = True,
    mgr_held: bool = False,
) -> None:
    """Release sibling ``<id>.lock`` and (when ``unlink_lock=True``) unlink it under ``.iso_mgr.lock``."""
    if iso_lock is None:
        return
    if not unlink_lock:
        _os_compat.release_and_unlink_file_lock(iso_lock, unlink_lock=False)
        return
    mgr_lock = None if mgr_held else _try_acquire_iso_mgr_lock(iso_parent, timeout=1.0)
    can_unlink = mgr_held or (mgr_lock is not None)
    try:
        _os_compat.release_and_unlink_file_lock(iso_lock, unlink_lock=can_unlink)
    finally:
        if mgr_lock is not None:
            try:
                mgr_lock.release()
            except OSError:
                pass


def _allocate_iso_dir(iso_parent: Path) -> tuple[Path, _zerokit_file_lock.FileLock]:
    """Allocate an exclusive ``<iso_parent>/<id>/`` with sibling ``<iso_parent>/<id>.lock``.

    Holds short-lived ``<iso_parent>/.iso_mgr.lock`` across acquiring ``<id>.lock`` and
    creating ``<id>/`` + ``<id>/avi-iso/`` so orphan scans can never observe an unlocked
    in-flight instance directory.
    """
    mgr_path = iso_parent / _AGY_ISO_MGR_LOCK_NAME
    try:
        mgr_lock = _zerokit_file_lock.acquire(
            mgr_path,
            blocking=True,
            timeout=_AGY_ISO_MGR_LOCK_CREATE_TIMEOUT_SEC,
            mode=0o600,
        )
    except (_zerokit_file_lock.LockBusyError, OSError) as exc:
        raise ConfigError(
            f"cannot lock agy isolated storage manager under {iso_parent}: {exc}"
        ) from None

    last_err: Exception | None = None
    try:
        for _ in range(4):
            seq = _next_agy_instance_seq()
            cand_id = f"{os.getpid()}-{seq}-{secrets.token_hex(4)}"
            lock_path = iso_parent / f"{cand_id}{_AGY_ISO_LOCK_SUFFIX}"
            cand_dir = iso_parent / cand_id
            try:
                lock = _zerokit_file_lock.acquire(lock_path, blocking=False, mode=0o600)
            except _zerokit_file_lock.LockBusyError as exc:
                last_err = exc
                continue
            except OSError as exc:
                raise ConfigError(
                    f"cannot lock agy isolated storage directory {cand_dir}: {exc}"
                ) from None
            try:
                ensure_secure_dir(cand_dir)
                iso_root = Path(os.path.abspath(str(cand_dir)))
                ensure_secure_dir(iso_root / _AGY_ISO_APP_DIR_NAME)
            except BaseException:
                removed = _os_compat.safe_rmtree_nofollow(cand_dir, ignore_errors=True)
                _release_and_unlink_iso_lock(
                    iso_parent, lock, unlink_lock=removed, mgr_held=True
                )
                raise
            return iso_root, lock
    finally:
        try:
            mgr_lock.release()
        except OSError:
            pass
    raise ConfigError(f"cannot allocate agy isolated storage directory under {iso_parent}: {last_err}")


def _destroy_iso_dir(
    iso_root: Path | None,
    iso_lock: _zerokit_file_lock.FileLock | None,
    *,
    iso_parent: Path | None = None,
    legacy_lock: _zerokit_file_lock.FileLock | None = None,
    context: str = "close",
    log_oauth_refresh: bool = True,
) -> bool:
    """Destroy claimed ``iso_root`` while holding sibling ``iso_lock``, then release & unlink ``iso_lock``."""
    eff_parent = iso_parent
    if eff_parent is None:
        if iso_lock is not None:
            eff_parent = iso_lock.path.parent
        elif iso_root is not None:
            eff_parent = iso_root.parent

    removed_dir = True
    if iso_root is not None:
        root_is_real = _is_real_nonlink_dir(iso_root)
        if root_is_real and log_oauth_refresh:
            _remove_isolated_oauth_token(iso_root / _AGY_ISO_APP_DIR_NAME, context=context)
        if legacy_lock is not None:
            if root_is_real:
                _os_compat.remove_dir_contents_nofollow(
                    iso_root, skip_names=(_AGY_ISO_LEGACY_LOCK_NAME,), ignore_errors=True
                )
            try:
                legacy_lock.release()
            except OSError:
                pass
        removed_dir = _os_compat.safe_rmtree_nofollow(iso_root, ignore_errors=True)

    if iso_lock is not None:
        if eff_parent is not None:
            _release_and_unlink_iso_lock(eff_parent, iso_lock, unlink_lock=removed_dir)
        else:
            try:
                iso_lock.release()
            except OSError:
                pass
    return removed_dir


def _cleanup_orphan_iso_dirs(
    iso_parent: Path,
    *,
    self_dir_name: str,
    mgr_lock_timeout: float = _AGY_ISO_MGR_LOCK_SCAN_TIMEOUT_SEC,
) -> int:
    """Reclaim unlocked crashed sibling instance directories and stray sibling ``.lock`` files."""
    if not _is_real_nonlink_dir(iso_parent):
        return 0
    mgr_lock = _try_acquire_iso_mgr_lock(iso_parent, timeout=mgr_lock_timeout)
    if mgr_lock is None:
        return 0

    claimed: list[
        tuple[Path | None, _zerokit_file_lock.FileLock, _zerokit_file_lock.FileLock | None]
    ] = []
    try:
        try:
            with os.scandir(iso_parent) as it:
                entries = list(it)
        except OSError:
            return 0

        cand_dirs: dict[str, Path] = {}
        cand_locks: dict[str, Path] = {}
        for entry in entries:
            name = entry.name
            if name == _AGY_ISO_MGR_LOCK_NAME or name == self_dir_name:
                continue
            try:
                est = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if _os_compat.is_reparse_link(est):
                continue
            if stat.S_ISDIR(est.st_mode) and _AGY_ISO_DIR_RE.fullmatch(name):
                cand_dirs[name] = Path(entry.path)
            elif (
                stat.S_ISREG(est.st_mode)
                and name.endswith(_AGY_ISO_LOCK_SUFFIX)
            ):
                stem = name[: -len(_AGY_ISO_LOCK_SUFFIX)]
                if stem != self_dir_name and _AGY_ISO_DIR_RE.fullmatch(stem):
                    cand_locks[stem] = Path(entry.path)

        all_ids = sorted(set(cand_dirs) | set(cand_locks))
        for cand_id in all_ids:
            cand_dir = cand_dirs.get(cand_id)
            existing_sib_lock = cand_locks.get(cand_id)
            legacy_lock: _zerokit_file_lock.FileLock | None = None

            # Compatibility: respect pre-R1 internal <id>/.lock if present on legacy orphan dirs.
            if cand_dir is not None and existing_sib_lock is None:
                legacy_path = cand_dir / _AGY_ISO_LEGACY_LOCK_NAME
                try:
                    lst = os.lstat(legacy_path)
                except FileNotFoundError:
                    lst = None
                except OSError:
                    continue
                if lst is not None:
                    if _os_compat.is_reparse_link(lst) or not stat.S_ISREG(lst.st_mode):
                        continue
                    try:
                        legacy_lock = _zerokit_file_lock.acquire(
                            legacy_path, blocking=False, mode=0o600
                        )
                    except (_zerokit_file_lock.LockBusyError, OSError):
                        continue

            sib_lock_path = iso_parent / f"{cand_id}{_AGY_ISO_LOCK_SUFFIX}"
            try:
                sib_lock = _zerokit_file_lock.acquire(
                    sib_lock_path, blocking=False, mode=0o600
                )
            except (_zerokit_file_lock.LockBusyError, OSError):
                if legacy_lock is not None:
                    try:
                        legacy_lock.release()
                    except OSError:
                        pass
                continue
            claimed.append((cand_dir, sib_lock, legacy_lock))
    finally:
        try:
            mgr_lock.release()
        except OSError:
            pass

    cleaned = 0
    for cand_dir, sib_lock, legacy_lock in claimed:
        if _destroy_iso_dir(
            cand_dir,
            sib_lock,
            iso_parent=iso_parent,
            legacy_lock=legacy_lock,
            context="orphan cleanup",
            log_oauth_refresh=False,
        ):
            cleaned += 1
    return cleaned

# Hard UTF-8 byte ceiling per single ACP ``session/prompt`` text payload.
# ``agy acp`` silently truncates wrapped prompts past 192,000 UTF-8 bytes; 175,000 leaves
# ~17 KB headroom for first-turn framing while preserving recent history and the tail draft.
_AGY_MAX_PROMPT_BYTES = 175_000
_AGY_HEAD_CUT_OMITTED_MARKER = "[… earlier part of this log omitted …]\n"
_AGY_MIN_HEAD_CUT_BODY_BYTES = 2048
_AGY_MAX_THREADS = 64
_AGY_MAX_LOADED_SESSIONS = 64
_AGY_GENERAL_HISTORY_MAX_TURNS = 60
_AGY_GENERAL_GLOBAL_THREAD_KEY = "avi-general:global"

# 60 min idle TTL avoids frequent cold-boot stalls across work/thinking gaps; sleep/shutdown/errors still stop worker immediately.
_AGY_IDLE_TTL_SEC: float = 3600.0
_AGY_SESSION_REF_PREFIX = _SESSION_REF_PREFIX
_AGY_FIDELITY_DRAFT_CHARS = 400
_AGY_FIDELITY_CTX_DRAFT_CHARS = 300
_AGY_FIDELITY_CTX_CHARS = 30_000


def _agy_should_use_fidelity_reminder(eff_mode: str, clean_draft: str, ctx_chars: int) -> bool:
    if eff_mode == "general":
        return False
    draft_len = len(clean_draft)
    return draft_len >= _AGY_FIDELITY_DRAFT_CHARS or (
        draft_len >= _AGY_FIDELITY_CTX_DRAFT_CHARS and ctx_chars >= _AGY_FIDELITY_CTX_CHARS
    )


_AGY_BASE_TASK_REMINDERS: tuple[str, str] = (
    REFINER_TASK_REMINDER,
    REFINER_TASK_REMINDER_INLINE,
)


def _agy_replace_task_reminder(block: str, task_reminder: str) -> str:
    for src_reminder in _AGY_BASE_TASK_REMINDERS:
        if block.endswith(src_reminder):
            if src_reminder == task_reminder:
                return block
            return block[: -len(src_reminder)] + task_reminder
    best_idx = -1
    best_src = ""
    for src_reminder in _AGY_BASE_TASK_REMINDERS:
        idx = block.rfind(f"\n{src_reminder}\n")
        if idx > best_idx:
            best_idx = idx
            best_src = src_reminder
    if best_idx >= 0:
        if best_src == task_reminder:
            return block
        return block[: best_idx + 1] + task_reminder + block[best_idx + 1 + len(best_src) :]
    return block


def _agy_head_cut_reference_block(block: str, max_bytes: int) -> str:
    """Head-cut a wrapped reference block to fit within ``max_bytes`` UTF-8 bytes.

    Only blocks with a recognized ``<session_reference_log>``, ``<prior_session_reference>``,
    or ``<personal_dictation_log>`` envelope are eligible. Returns ``""`` when the envelope is
    unrecognized or fewer than ``_AGY_MIN_HEAD_CUT_BODY_BYTES`` remain for the body after
    envelope + omission marker.
    """
    if max_bytes <= 0:
        return ""
    prefix = ""
    suffix = ""
    for cand_pre, cand_suf in (
        (_AGY_SESSION_REF_PREFIX, SESSION_REF_SUFFIX),
        (PRIOR_SESSION_PREFIX, PRIOR_SESSION_SUFFIX),
        (PERSONAL_DICTATION_PREFIX, PERSONAL_DICTATION_SUFFIX),
    ):
        if (
            block.startswith(cand_pre)
            and block.endswith(cand_suf)
            and len(block) >= len(cand_pre) + len(cand_suf)
        ):
            prefix, suffix = cand_pre, cand_suf
            break
    if not prefix:
        return ""
    body = block[len(prefix) : len(block) - len(suffix)]
    if not body:
        return ""
    if len(block.encode("utf-8")) <= max_bytes:
        return block
    overhead_bytes = (
        len(prefix.encode("utf-8"))
        + len(_AGY_HEAD_CUT_OMITTED_MARKER.encode("utf-8"))
        + len(suffix.encode("utf-8"))
    )
    body_budget = max_bytes - overhead_bytes
    if body_budget < _AGY_MIN_HEAD_CUT_BODY_BYTES:
        return ""
    body_bytes = body.encode("utf-8")
    cut_pos = len(body_bytes) - body_budget
    tail_str = body_bytes[cut_pos:].decode("utf-8", errors="ignore")
    already_turn_start = (
        cut_pos >= 2
        and body_bytes[cut_pos - 2 : cut_pos] == b"\n\n"
        and tail_str.startswith("[")
    )
    if not already_turn_start:
        half = len(tail_str) // 2
        idx = tail_str.find("\n\n[", 0, half)
        if idx != -1:
            tail_str = tail_str[idx + 2 :]
        elif not (cut_pos >= 1 and body_bytes[cut_pos - 1 : cut_pos] == b"\n"):
            nl_idx = tail_str.find("\n", 0, half)
            if nl_idx != -1:
                tail_str = tail_str[nl_idx + 1 :]
    if not tail_str.strip():
        return ""
    result = f"{prefix}{_AGY_HEAD_CUT_OMITTED_MARKER}{tail_str}{suffix}"
    return result if len(result.encode("utf-8")) <= max_bytes else ""


def _agy_final_block_candidates(
    final_block: str,
    clean_draft: str,
    *,
    recalled_vocabulary: str = "",
    task_reminder: str = REFINER_TASK_REMINDER,
    inline_hotwords_suffix: str = "",
) -> list[str]:
    """Return ordered fallback candidates: full -> drop recent_dictation -> recalled-only -> draft-only."""
    full_cand = _agy_replace_task_reminder(final_block, task_reminder)
    candidates = [full_cand]
    if inline_hotwords_suffix and full_cand.endswith(inline_hotwords_suffix):
        without_recent = full_cand[: -len(inline_hotwords_suffix)]
        if without_recent not in candidates:
            candidates.append(without_recent)
    if (recalled_vocabulary or "").strip():
        recalled_only = _agy_replace_task_reminder(
            build_final_refiner_block(
                clean_draft,
                recalled_vocabulary=recalled_vocabulary,
            ),
            task_reminder,
        )
        if recalled_only not in candidates:
            candidates.append(recalled_only)
    draft_only = _agy_replace_task_reminder(
        build_final_refiner_block(clean_draft),
        task_reminder,
    )
    if draft_only not in candidates:
        candidates.append(draft_only)
    return candidates


def _agy_fit_full_prompt(
    sys_prompt: str,
    context_blocks: Sequence[str],
    final_block: str,
    clean_draft: str,
    max_bytes: int | None = None,
    *,
    recalled_vocabulary: str = "",
    task_reminder: str = REFINER_TASK_REMINDER,
    inline_hotwords_suffix: str = "",
    static_trimmed_out: list[bool] | None = None,
) -> tuple[str, bool, bool, bool]:
    """Assemble a cold-turn AGY prompt within ``max_bytes`` UTF-8 bytes.

    Returns ``(prompt_text, kept_vocab, kept_prior, trimmed)`` where ``kept_vocab`` and
    ``kept_prior`` indicate whether the emitted prompt includes a static Block 0
    ``<vocabulary_hints>`` or ``<prior_session_reference>`` block, and ``trimmed`` reports
    whether any dynamic tail or static context block was dropped/cut. When provided,
    ``static_trimmed_out`` receives ``[static_trimmed]`` tracking ONLY whether static
    ``context_blocks`` (Block 0 vocab or history blocks) were dropped/head-cut, so dropping
    only dynamic ``<recent_dictation>`` does not discard a valid static-history CID.
    Raises non-retryable ``_AgyRpcError`` with ``source="payload_too_large"`` if the required
    head + draft still exceeds ``max_bytes``.
    """
    limit = _AGY_MAX_PROMPT_BYTES if max_bytes is None else int(max_bytes)
    head = f"{_AGY_PROMPT_PREFIX}{sys_prompt}"
    candidates = _agy_final_block_candidates(
        final_block,
        clean_draft,
        recalled_vocabulary=recalled_vocabulary,
        task_reminder=task_reminder,
        inline_hotwords_suffix=inline_hotwords_suffix,
    )
    eff_final = ""
    base_bytes = 0
    for cand in candidates:
        cand_bytes = len(f"{head}\n\n{cand}".encode("utf-8"))
        if cand_bytes <= limit:
            eff_final = cand
            base_bytes = cand_bytes
            break
    if not eff_final:
        raise _AgyRpcError(
            f"agy payload_too_large: required prompt exceeds {limit} UTF-8 bytes",
            source="payload_too_large",
        )
    if (
        inline_hotwords_suffix
        and eff_final == candidates[0]
        and len(candidates) > 1
        and base_bytes + sum(len(b.encode("utf-8")) + 2 for b in context_blocks) > limit
    ):
        # Drop <recent_dictation> tail first when approaching the 175 KB ceiling so static context survives.
        eff_final = candidates[1]
        base_bytes = len(f"{head}\n\n{eff_final}".encode("utf-8"))
    trimmed = eff_final != candidates[0]
    static_trimmed = False

    remaining = limit - base_bytes
    vocab_blk: str | None = None
    hist_blocks: Sequence[str] = context_blocks
    if context_blocks and _is_vocab_hints_block(context_blocks[0]):
        vocab_blk = context_blocks[0]
        hist_blocks = context_blocks[1:]

    kept_vocab = False
    kept_prefix: list[str] = []
    if vocab_blk is not None:
        vocab_cost = len(vocab_blk.encode("utf-8")) + 2
        if vocab_cost <= remaining:
            kept_prefix.append(vocab_blk)
            remaining -= vocab_cost
            kept_vocab = True
        else:
            trimmed = True
            static_trimmed = True

    kept_hist_rev: list[str] = []
    for idx in range(len(hist_blocks) - 1, -1, -1):
        blk = hist_blocks[idx]
        cost = len(blk.encode("utf-8")) + 2
        if cost <= remaining:
            kept_hist_rev.append(blk)
            remaining -= cost
        else:
            trimmed = True
            static_trimmed = True
            cut_blk = _agy_head_cut_reference_block(blk, remaining - 2)
            if cut_blk:
                kept_hist_rev.append(cut_blk)
                remaining -= len(cut_blk.encode("utf-8")) + 2
            break
    kept_hist_rev.reverse()

    all_blocks = [*kept_prefix, *kept_hist_rev]
    prompt_text = "\n\n".join((head, *all_blocks, eff_final))
    kept_prior = any(b.startswith("<prior_session_reference") for b in kept_hist_rev)
    if static_trimmed_out is not None:
        static_trimmed_out[:] = [static_trimmed]
    return prompt_text, kept_vocab, kept_prior, trimmed


def _agy_fit_audio_text_blocks(
    context_blocks: Sequence[str],
    seed_personal_blocks: Sequence[str],
    dynamic_tail: str,
    reminder: str,
    max_bytes: int | None = None,
    *,
    sent_stats_out: list[int] | None = None,
) -> tuple[str, bool, bool, bool, bool]:
    """Fit cold-turn audio text blocks (leading context/tail + trailing reminder) within ``max_bytes``.

    Never counts base64 audio bytes. Returns ``(leading_text, kept_vocab, kept_prior, trimmed, static_trimmed)``.
    When ``sent_stats_out`` is provided, populates ``[kept_hist_chunks, kept_hist_chars]``.
    """
    limit = _AGY_MAX_PROMPT_BYTES if max_bytes is None else int(max_bytes)
    rem_bytes = len(reminder.encode("utf-8"))
    if rem_bytes > limit:
        raise _AgyRpcError(
            f"agy payload_too_large: required audio reminder exceeds {limit} UTF-8 bytes",
            source="payload_too_large",
        )
    prefix_bytes = len(_AGY_PROMPT_PREFIX.encode("utf-8"))
    leading_budget = limit - rem_bytes - prefix_bytes
    if leading_budget <= 0:
        has_any = bool(context_blocks or seed_personal_blocks or (dynamic_tail or "").strip())
        if sent_stats_out is not None:
            sent_stats_out[:] = [0, 0]
        return "", False, False, has_any, bool(context_blocks or seed_personal_blocks)

    tail_clean = (dynamic_tail or "").strip()
    vocab_blk: str | None = None
    hist_blocks: list[str] = list(context_blocks)
    if hist_blocks and _is_vocab_hints_block(hist_blocks[0]):
        vocab_blk = hist_blocks[0]
        hist_blocks = hist_blocks[1:]
    if seed_personal_blocks:
        hist_blocks.extend(seed_personal_blocks)

    remaining = leading_budget
    trimmed = False
    static_trimmed = False
    kept_tail = ""
    if tail_clean:
        tail_cost = len(tail_clean.encode("utf-8"))
        if tail_cost <= remaining:
            kept_tail = tail_clean
            remaining -= tail_cost
        else:
            trimmed = True

    kept_vocab = False
    kept_prefix: list[str] = []
    if vocab_blk is not None:
        sep_cost = 2 if kept_tail else 0
        vocab_cost = len(vocab_blk.encode("utf-8")) + sep_cost
        if vocab_cost <= remaining:
            kept_prefix.append(vocab_blk)
            remaining -= vocab_cost
            kept_vocab = True
        else:
            trimmed = True
            static_trimmed = True

    kept_hist_rev: list[str] = []
    for idx in range(len(hist_blocks) - 1, -1, -1):
        blk = hist_blocks[idx]
        has_other = bool(kept_prefix or kept_hist_rev or kept_tail)
        sep_cost = 2 if has_other else 0
        cost = len(blk.encode("utf-8")) + sep_cost
        if cost <= remaining:
            kept_hist_rev.append(blk)
            remaining -= cost
        else:
            trimmed = True
            static_trimmed = True
            cut_blk = _agy_head_cut_reference_block(blk, remaining - sep_cost)
            if cut_blk:
                kept_hist_rev.append(cut_blk)
                remaining -= len(cut_blk.encode("utf-8")) + sep_cost
            break
    kept_hist_rev.reverse()

    parts = [*kept_prefix, *kept_hist_rev, *([kept_tail] if kept_tail else [])]
    leading_text = f"{_AGY_PROMPT_PREFIX}" + "\n\n".join(parts) if parts else ""
    kept_prior = any(b.startswith("<prior_session_reference") for b in kept_hist_rev)
    if sent_stats_out is not None:
        sent_stats_out[:] = [len(kept_hist_rev), sum(len(b) for b in kept_hist_rev)]
    return leading_text, kept_vocab, kept_prior, trimmed, static_trimmed


def _agy_should_probe_session_list(init_res: Mapping[str, Any]) -> bool:
    caps = init_res.get("agentCapabilities")
    if isinstance(caps, Mapping):
        sess_caps = caps.get("sessionCapabilities")
        if not isinstance(sess_caps, Mapping):
            sess_caps = caps.get("session_capabilities")
        if isinstance(sess_caps, Mapping):
            return "list" in sess_caps
    return True


def _agy_supports_system_prompt_append(init_res: Mapping[str, Any]) -> bool:
    caps = init_res.get("agentCapabilities")
    meta = caps.get("_meta") if isinstance(caps, Mapping) else None
    ag = meta.get("antigravity") if isinstance(meta, Mapping) else None
    sp = ag.get("systemPrompt") if isinstance(ag, Mapping) else None
    return isinstance(sp, Mapping) and sp.get("append") is True


_extract_appendable_ref_body = extract_appendable_ref_body
_compute_agy_context_delta = compute_context_delta


class _AgyRpcError(RuntimeError):
    def __init__(self, message: str, *, source: str) -> None:
        super().__init__(message)
        self.source = source


@dataclass
class _AgyThreadState:
    conversation_id: str = ""
    turn_count: int = 0
    sent_blocks: tuple[str, ...] = ()
    model: str = ""
    effort: str = ""
    prompt_hash: str = ""
    has_prior: bool = False
    eviction_epoch: int = 0
    system_prompt_appended: bool = False
    audio_sec_total: float = 0.0
    last_used_mono: float = 0.0
    has_personal_history: bool = False
    trimmed_ctx_chunks: int = 0
    trimmed_ctx_chars: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def reset(self) -> str:
        """Reset all per-session runtime state and return the previous ``conversation_id``."""
        old_cid = self.conversation_id
        self.conversation_id = ""
        self.turn_count = 0
        self.sent_blocks = ()
        self.has_prior = False
        self.eviction_epoch = 0
        self.system_prompt_appended = False
        self.audio_sec_total = 0.0
        self.last_used_mono = 0.0
        self.has_personal_history = False
        self.trimmed_ctx_chunks = 0
        self.trimmed_ctx_chars = 0
        return old_cid


def _agy_child_env(env: Mapping[str, str]) -> dict[str, str]:
    return _os_compat.filter_child_env(
        env,
        allowed_keys=_AGY_ENV_KEEP,
        allowed_prefixes=_AGY_ENV_PREFIXES,
        strip_keys=("CODEX_API_KEY",),
        strip_prefixes=("OPENAI_",),
    )


def _agy_select_reject_option_id(options: Any) -> str | None:
    if not isinstance(options, list):
        return None
    valid: list[tuple[str, str]] = []
    for opt in options:
        if not isinstance(opt, Mapping):
            continue
        oid = opt.get("optionId")
        kind = opt.get("kind")
        if not isinstance(oid, str) or not oid.strip() or not isinstance(kind, str) or not kind.strip():
            continue
        k_low = kind.strip().lower()
        o_low = oid.strip().lower()
        if "allow" in k_low or "allow" in o_low:
            continue
        valid.append((oid, k_low))
    for target in ("reject_once", "reject_always"):
        for oid, k_low in valid:
            if k_low == target:
                return oid
    return None


def _agy_config_entry(config_options: Any, cid: str) -> Mapping[str, Any] | None:
    for item in config_options or ():
        if isinstance(item, Mapping) and item.get("id") == cid:
            return item
    return None


def _agy_option_values(entry: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(entry, Mapping):
        return []
    return [
        val
        for opt in (entry.get("options") or ())
        if isinstance(opt, Mapping) and isinstance((val := opt.get("value")), str) and val
    ]


def _agy_canonical_effort_token(raw: str) -> str:
    low = raw.strip().lower()
    if low in ("max", "extra"):
        return "xhigh"
    return low


_AGY_FALLBACK_EXCLUDED_TOKENS: frozenset[str] = frozenset(
    {"orchestrator", "neon", "carbon", "pro", "claude", "opus", "sonnet", "ultra"}
)
_AGY_FALLBACK_TIER_PRIORITY: tuple[str, ...] = (
    "boron",
    "beryllium",
    "lithium",
    "hydrogen",
    "helium",
    "flash-lite",
    "flash",
)
_AGY_TOKEN_RE = re.compile(r"[a-z]+|[0-9]+")
_AGY_LEADING_VER_RE = re.compile(r"^gemini-(\d+)(?:\.(\d+))?(?=-|$)")
_AGY_DATE_SEGMENT_RE = re.compile(
    r"(?<=-)(?:\d{4}-\d{2}(?:-\d{2})?|\d{2}-\d{4}|\d{2}-\d{2})(?=-|$)"
)
_AGY_FALLBACK_VER_RE = re.compile(
    r"(?<=-)(?:(0)\.(\d{1,2})|([1-9]\d?)(?:\.(\d{1,2}))?)(?=-|$)"
)
_AGY_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


def _agy_safe_model_label(
    model: str,
    env: Mapping[str, str] | None = None,
    cfg: Config | None = None,
    *,
    max_len: int = 128,
) -> str:
    txt = str(model or "")
    if not txt:
        return ""
    safe = redact_secrets(txt, env, cfg=cfg)
    safe = _AGY_CONTROL_CHARS_RE.sub(" ", safe)
    safe = " ".join(safe.split())
    if len(safe) > max_len:
        return safe[: max_len - 3].rstrip() + "..."
    return safe


def _agy_extract_model_version(model_low: str) -> tuple[int, int]:
    m = _AGY_LEADING_VER_RE.match(model_low)
    if m:
        return (int(m.group(1)), int(m.group(2) or 0))
    stripped = _AGY_DATE_SEGMENT_RE.sub("", model_low)
    m = _AGY_FALLBACK_VER_RE.search(stripped)
    if not m:
        return (0, 0)
    major = m.group(1) if m.group(1) is not None else m.group(3)
    minor = m.group(2) if m.group(1) is not None else m.group(4)
    return (int(major), int(minor or 0))


def _agy_lightweight_tier(tokens: Sequence[str]) -> int | None:
    token_set = set(tokens)
    if token_set & _AGY_FALLBACK_EXCLUDED_TOKENS:
        return None
    has_flash_lite = "flashlite" in token_set or any(
        tokens[i] == "flash" and tokens[i + 1] == "lite" for i in range(len(tokens) - 1)
    )
    for rank, tier in enumerate(_AGY_FALLBACK_TIER_PRIORITY):
        if tier == "flash-lite":
            if has_flash_lite:
                return rank
        elif tier in token_set:
            return rank
    return None


def _agy_select_lightweight_fallback(available_models: Sequence[str]) -> str | None:
    best_key: tuple[int, int, int, int] | None = None
    best_model: str | None = None
    for idx, raw in enumerate(available_models):
        low = raw.strip().lower()
        if not low.startswith("gemini-"):
            continue
        tokens = _AGY_TOKEN_RE.findall(low)
        tier = _agy_lightweight_tier(tokens)
        if tier is None:
            continue
        major, minor = _agy_extract_model_version(low)
        key = (tier, -major, -minor, idx)
        if best_key is None or key < best_key:
            best_key = key
            best_model = raw
    return best_model


def _agy_match_model(
    requested_model: str,
    available_models: Sequence[str],
    *,
    model_explicit: bool = True,
) -> tuple[str | None, str | None]:
    if not requested_model.strip():
        return None, None
    req = requested_model.strip().lower()
    if not available_models:
        raise _AgyRpcError("agy ACP returned an empty model list", source="config")
    exact = [m for m in available_models if m.lower() == req]
    if len(exact) == 1:
        return exact[0], None
    base, sep, suffix = req.rpartition("-")
    if sep and base and suffix in _AGY_EFFORT_SUFFIXES:
        exact_base = [m for m in available_models if m.lower() == base]
        if len(exact_base) == 1:
            return exact_base[0], suffix
    if not model_explicit:
        fallback = _agy_select_lightweight_fallback(available_models)
        if fallback is not None:
            return fallback, None
        raise _AgyRpcError(
            f"unknown agy default model {requested_model!r} and no lightweight Gemini fallback found "
            f"(available: {', '.join(available_models)})",
            source="config",
        )
    raise _AgyRpcError(
        f"unknown agy model {requested_model!r} (available: {', '.join(available_models)})",
        source="config",
    )


def _agy_match_audio_model(
    requested_model: str,
    available_models: Sequence[str],
    *,
    model_explicit: bool = False,
) -> tuple[str | None, str | None]:
    """Select an audio-eligible Gemini model from ACP ``configOptions``.

    Implicit/default selection is strictly limited to verified ``('gemini-helium', 'gemini-4-hydrogen')``.
    Explicit requests must be non-excluded ``gemini-*`` models present in ``available_models``
    (Claude / Orchestrator / non-Gemini models are hard-rejected with ``source='config'``).
    """
    req_raw = (requested_model or "").strip()
    if model_explicit and req_raw and not is_allowed_agy_audio_model(req_raw):
        raise _AgyRpcError(
            f"unsupported agy audio model {req_raw!r} "
            "(only Gemini models are allowed; Claude and Orchestrator models are rejected)",
            source="config",
        )
    if not available_models:
        raise _AgyRpcError("agy ACP returned an empty model list", source="config")
    if model_explicit and req_raw:
        req = req_raw.lower()
        exact = [m for m in available_models if m.lower() == req]
        if len(exact) == 1:
            return exact[0], None
        base, sep, suffix = req.rpartition("-")
        if sep and base and suffix in _AGY_EFFORT_SUFFIXES:
            exact_base = [m for m in available_models if m.lower() == base]
            if len(exact_base) == 1 and is_allowed_agy_audio_model(exact_base[0]):
                return exact_base[0], suffix
        raise _AgyRpcError(
            f"unknown agy audio model {req_raw!r} (available: {', '.join(available_models)})",
            source="config",
        )
    by_low = {m.lower(): m for m in available_models}
    for cand in _AGY_AUDIO_PREFERRED_MODELS:
        if cand in by_low:
            return by_low[cand], None
    raise _AgyRpcError(
        "agy default audio models ('gemini-helium', 'gemini-4-hydrogen') are unavailable "
        f"(available: {', '.join(available_models)})",
        source="config",
    )


_AGY_EFFORT_ORDER: tuple[str, ...] = ("none", "minimal", "low", "medium", "high", "xhigh", "extra")


def _agy_match_effort(
    target_model: str | None,
    effort: str,
    *,
    effort_explicit: bool,
    implied_effort: str | None,
    config_options: Sequence[Any],
    effort_field: str = "refiner.effort",
) -> str | None:
    req_e = (effort or "").strip().lower()
    is_passthrough = req_e in ("", "default")
    explicit_concrete = None if is_passthrough else req_e
    if effort_explicit and explicit_concrete and implied_effort:
        if _agy_canonical_effort_token(explicit_concrete) != _agy_canonical_effort_token(implied_effort):
            raise _AgyRpcError(
                f"agy model {target_model!r} suffix effort {implied_effort!r} conflicts with {effort_field}={effort!r}",
                source="config",
            )
    if effort_explicit and explicit_concrete:
        desired: str | None = explicit_concrete
    elif implied_effort:
        desired = implied_effort
    else:
        desired = explicit_concrete

    tl_entry = _agy_config_entry(config_options, "thought_level")
    tl_values = _agy_option_values(tl_entry)
    if not tl_values:
        if desired is None or desired == "none":
            return None
        if target_model and target_model.lower().endswith(f"-{desired}"):
            return None
        if not effort_explicit and not implied_effort:
            return None
        raise _AgyRpcError(
            f"agy model {target_model or '<default>'!r} does not support effort {desired!r}",
            source="config",
        )
    if desired is None:
        return None
    if desired == "none":
        for lvl in _AGY_EFFORT_ORDER:
            if lvl in tl_values:
                return lvl
        return tl_values[0]
    if desired == "minimal":
        if "minimal" in tl_values:
            return "minimal"
        cand = "low"
    else:
        cand = _agy_canonical_effort_token(desired)
        if cand == "xhigh" and "extra" in tl_values and "xhigh" not in tl_values:
            cand = "extra"
    if cand not in tl_values:
        raise _AgyRpcError(
            f"agy model {target_model or '<default>'!r} does not accept effort {desired!r} "
            f"(available: {', '.join(tl_values)})",
            source="config",
        )
    return cand


def _agy_convert_usage(raw_usage: Any) -> _TokenUsageTuple:
    if not isinstance(raw_usage, Mapping) or not raw_usage:
        return _EMPTY_USAGE
    uncached_in = _opt_int(raw_usage.get("inputTokens"))
    cached_read = _opt_int(raw_usage.get("cachedReadTokens"))
    out_tok = _opt_int(raw_usage.get("outputTokens"))
    thought_tok = _opt_int(raw_usage.get("thoughtTokens"))
    total_in = (uncached_in + (cached_read or 0)) if uncached_in is not None else None
    if total_in is None and cached_read is None and out_tok is None and thought_tok is None:
        return _EMPTY_USAGE
    return (total_in, cached_read, out_tok, thought_tok or 0)


_AGY_SAFE_ERR_CODE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,48}$")


def _agy_safe_code(val: Any) -> str:
    if isinstance(val, int) and not isinstance(val, bool):
        return str(val)
    if isinstance(val, str):
        s = val.strip()
        if s and _AGY_SAFE_ERR_CODE_RE.match(s):
            return s
    return ""


def _agy_is_exact_filter_notice(text: str) -> bool:
    s = text.strip()
    return s == _AGY_FILTER_NOTICE or s == f"{_AGY_FILTER_NOTICE}."


def _agy_check_filter_and_refusal(
    texts: Sequence[str],
    *,
    stop_reason: Any = None,
    edata: Any = None,
) -> None:
    if any(_agy_is_exact_filter_notice(t) for t in texts if t):
        raise _AgyRpcError(
            "Gemini safety filter blocked the agy reply",
            source="filtered",
        )
    is_refusal = str(stop_reason or "").strip().lower() in _AGY_REFUSAL_STOPS
    if not is_refusal and isinstance(edata, Mapping):
        is_refusal = any(
            str(edata.get(k) or "").strip().lower() in _AGY_REFUSAL_STOPS
            for k in ("stopReason", "stop_reason", "finishReason", "finish_reason", "status", "reason")
        )
    if is_refusal:
        raise _AgyRpcError("agy refused the refinement turn", source="refusal")


def _agy_parse_stderr_error(stderr_text: str) -> Mapping[str, Any] | None:
    """Parse structured JSON payload from an ``AGY_ERROR: {...}`` stderr line, if present."""
    m = _AGY_ERROR_LINE_RE.search(stderr_text)
    if not m:
        return None
    try:
        parsed = json.loads(m.group(1))
    except ValueError:
        return None
    return parsed if isinstance(parsed, Mapping) else None


def _agy_safe_stderr_summary(stderr_text: str) -> str:
    """Extract only validated short structured error codes from ``AGY_ERROR`` (never free-text messages)."""
    parsed = _agy_parse_stderr_error(stderr_text)
    if parsed is None:
        return ""
    parts: list[str] = []
    if code := _agy_safe_code(parsed.get("code")):
        parts.append(f"code={code}")
    if etype := _agy_safe_code(parsed.get("type") or parsed.get("status")):
        parts.append(f"type={etype}")
    return ", ".join(parts)


_agy_stop_process_group = stop_process_group


def _agy_close_pipes(proc: subprocess.Popen[str]) -> None:
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        if pipe is not None:
            try:
                pipe.close()
            except OSError:
                pass


_agy_acquire_lock_until = acquire_lock_until
_WORKER_SLEEP_WALL_DRIFT_SEC: float = 15.0


class _AgyWorker:
    """Single reusable ``agy acp`` subprocess with background stdout/stderr reader threads."""

    def __init__(
        self,
        *,
        agy_bin: str,
        workdir: Path,
        tree: _os_compat.ChildProcessTree | None = None,
        proc: subprocess.Popen[str] | None = None,
        on_stopped: Callable[[Any], None],
        last_active_mono: float | None = None,
        last_active_wall: float | None = None,
        iso_root: Path | None = None,
    ) -> None:
        if tree is None:
            assert proc is not None
            tree = _os_compat.ChildProcessTree(proc)
        eff_proc = tree.proc
        assert eff_proc.stdin is not None and eff_proc.stdout is not None and eff_proc.stderr is not None
        self.agy_bin = agy_bin
        self.workdir = workdir
        self.iso_root = iso_root
        self.tree = tree
        self.proc = eff_proc
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.stderr_lines: list[str] = []
        self.stderr_lock = threading.Lock()
        self.next_req_id = 1
        self.loaded_sessions: OrderedDict[str, tuple[str, str, str]] = OrderedDict()
        self.supports_system_prompt_append: bool = False
        self.supports_session_close: bool = False
        self.supports_prompt_audio: bool = False
        self.last_active_mono: float = (
            time.monotonic() if last_active_mono is None else float(last_active_mono)
        )
        self.last_active_wall: float = (
            time.time() if last_active_wall is None else float(last_active_wall)
        )
        self.closed = False
        self._stopped = False
        self._stop_lock = threading.Lock()
        self._on_stopped = on_stopped
        self.stdin_writer = _os_compat.StdinPipeWriter(
            eff_proc,
            name="avi-agy-stdin",
            on_poisoned=self._on_stdin_poisoned,
        )
        self.tree.close_stdin_fn = self.stdin_writer.close_stdin_if_idle
        self.stdin_fd = self.stdin_writer.stdin_fd
        self.t_out = threading.Thread(target=self._stdout_reader, daemon=True)
        self.t_err = threading.Thread(target=self._stderr_reader, daemon=True)
        try:
            self.t_out.start()
            self.t_err.start()
        except BaseException:
            self.stdin_writer.shutdown_and_close_stdin(join_timeout=0.5)
            raise

    def _on_stdin_poisoned(self) -> None:
        self.closed = True
        if self.tree.is_alive():
            self.tree.terminate(hard=True)

    def _stdout_reader(self) -> None:
        assert self.proc.stdout is not None
        try:
            for line in self.proc.stdout:
                self.events.put(("stdout", line))
        except (OSError, ValueError):
            pass
        finally:
            try:
                self.proc.stdout.close()
            except OSError:
                pass
            self.events.put(("eof", None))

    def _stderr_reader(self) -> None:
        assert self.proc.stderr is not None
        try:
            for line in self.proc.stderr:
                with self.stderr_lock:
                    self.stderr_lines.append(line)
                    if len(self.stderr_lines) > 200:
                        del self.stderr_lines[:100]
        except (OSError, ValueError):
            pass
        finally:
            try:
                self.proc.stderr.close()
            except OSError:
                pass

    def is_alive(self) -> bool:
        return not self.closed and not self.stdin_writer.poisoned and self.proc.poll() is None

    def stderr_text(self) -> str:
        with self.stderr_lock:
            return "".join(self.stderr_lines)

    def clear_stderr(self) -> None:
        with self.stderr_lock:
            self.stderr_lines.clear()

    def drain_idle_events(self) -> bool:
        """Drop stale idle messages; return False if the worker hit EOF or was cancelled."""
        while True:
            try:
                ev_type, _ = self.events.get_nowait()
            except queue.Empty:
                return self.is_alive()
            if ev_type in ("eof", "cancelled"):
                return False

    def alloc_req_id(self) -> int:
        rid = self.next_req_id
        self.next_req_id += 1
        return rid

    def record_loaded_session(self, sid: str, req_model: str, eff_key: str, res_model: str) -> None:
        self.loaded_sessions[sid] = (req_model, eff_key, res_model)
        self.loaded_sessions.move_to_end(sid)
        while len(self.loaded_sessions) > _AGY_MAX_LOADED_SESSIONS:
            self.loaded_sessions.popitem(last=False)

    def abort(self) -> None:
        self.closed = True
        self.stdin_writer.abort()
        self.events.put(("cancelled", None))
        if self.tree.is_alive():
            self.tree.terminate(hard=False)

    def stop(self, *, fast: bool = False) -> bool:
        """Stop worker process tree and return ``True`` iff the tree is confirmed dead."""
        self.closed = True
        eff_fast = bool(fast) or self.stdin_writer.in_flight or self.stdin_writer.poisoned
        if eff_fast:
            self.stdin_writer.abort()
        self.events.put(("cancelled", None))
        if eff_fast and self.tree.is_alive():
            self.tree.terminate(hard=False)
        with self._stop_lock:
            if self._stopped:
                return not self.tree.is_alive()
            self._stopped = True
            try:
                _agy_stop_process_group(self.tree, fast=eff_fast)
            finally:
                self.stdin_writer.shutdown_and_close_stdin(join_timeout=0.5)
                cur_th = threading.current_thread()
                if self.t_out is not cur_th:
                    self.t_out.join(timeout=0.5)
                if self.t_err is not cur_th:
                    self.t_err.join(timeout=0.5)
                if not self.t_out.is_alive() and self.proc.stdout is not None:
                    try:
                        self.proc.stdout.close()
                    except OSError:
                        pass
                if not self.t_err.is_alive() and self.proc.stderr is not None:
                    try:
                        self.proc.stderr.close()
                    except OSError:
                        pass
                self._on_stopped(self.tree)
            return not self.tree.is_alive()


@dataclass(eq=False)
class _BgStopEntry:
    """Tracks one evicted-worker stop operation bound to its ``iso_root``."""

    iso_root: Path | None
    done: threading.Event = field(default_factory=threading.Event)
    confirmed_dead: bool = False
    detached: bool = False
    thread: threading.Thread | None = None


def _stop_worker_and_check_dead(worker: Any, *, fast: bool = False) -> bool:
    """Stop ``worker`` and return ``True`` only when ``stop()`` explicitly confirms process-tree exit."""
    return worker.stop(fast=fast) is True


class _AgyRpcChannel:
    """Single shared ACP JSON-RPC send/receive/dispatch loop enforcing fail-closed tool interception."""

    def __init__(
        self,
        *,
        worker: _AgyWorker,
        deadline: float,
        timeout_s: float,
        is_aborted: Callable[[], bool],
        fail_fast_on_permission: bool = False,
    ) -> None:
        self.worker = worker
        self.deadline = deadline
        self.timeout_s = timeout_s
        self.is_aborted = is_aborted
        self.fail_fast_on_permission = fail_fast_on_permission
        self.emergency_kill = False
        self.active_prompt_sid: str | None = None
        self.text_chunks: list[str] = []
        self.thought_chunks = 0
        self.thought_chars = 0
        self.denied_calls: list[bool] = []

    def check_tools_and_denial(self) -> None:
        if self.denied_calls:
            self.emergency_kill = True
            raise _AgyRpcError(
                "agy ACP permission denied",
                source="denied",
            )

    def _raise_if_unsupported_iso_flags(self) -> None:
        self.worker.t_err.join(timeout=0.3)
        if _agy_is_unsupported_iso_flags_stderr(self.worker.stderr_text()):
            raise _AgyRpcError(
                "agy CLI version is too old for isolated storage flags "
                "(--gemini-dir/--app-data-dir/--disable-telemetry); upgrade to agy >= 1.6.7",
                source="config",
            )

    def send_rpc(
        self,
        payload: Mapping[str, Any],
        *,
        on_first_write: Callable[[], None] | None = None,
    ) -> None:
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")

        def _check_write() -> None:
            if self.is_aborted():
                raise _AgyRpcError("agy request cancelled", source="cancelled")
            if self.deadline - time.monotonic() <= 0:
                self.check_tools_and_denial()
                raise _AgyRpcError(
                    f"agy did not finish within {self.timeout_s:.1f}s", source="hard_timeout"
                )

        try:
            wrote = self.worker.stdin_writer.write(
                data,
                deadline=self.deadline,
                check_write=_check_write,
                on_first_write=on_first_write,
                write_fn=os.write,
            )
        except _os_compat.StdinPipeWriteError as exc:
            self.check_tools_and_denial()
            self._raise_if_unsupported_iso_flags()
            raise _AgyRpcError(f"agy {exc}", source="protocol") from None
        if not wrote:
            self.check_tools_and_denial()
            self._raise_if_unsupported_iso_flags()
            raise _AgyRpcError("agy stdin pipe closed", source="protocol")

    def _handle_server_msg(self, msg: Mapping[str, Any]) -> None:
        if "id" in msg and "method" in msg:
            method = msg.get("method")
            if method == "session/request_permission":
                params = msg.get("params") if isinstance(msg.get("params"), Mapping) else {}
                opts = params.get("options")
                rej_id = _agy_select_reject_option_id(opts)
                self.denied_calls.append(True)
                if rej_id is not None:
                    if self.fail_fast_on_permission:
                        self.emergency_kill = True
                    self.send_rpc(
                        {
                            "jsonrpc": "2.0",
                            "id": msg["id"],
                            "result": {"outcome": {"outcome": "selected", "optionId": rej_id}},
                        }
                    )
                    if self.fail_fast_on_permission:
                        self.check_tools_and_denial()
                else:
                    self.emergency_kill = True
                    self.send_rpc(
                        {
                            "jsonrpc": "2.0",
                            "id": msg["id"],
                            "result": {"outcome": {"outcome": "cancelled"}},
                        }
                    )
                    self.check_tools_and_denial()
            else:
                self.send_rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "error": {
                            "code": -32601,
                            "message": f"Method not supported in agent-voice-input: {method}",
                        },
                    }
                )
            return

        if msg.get("method") == "session/update":
            params = msg.get("params") if isinstance(msg.get("params"), Mapping) else {}
            upd = params.get("update") if isinstance(params.get("update"), Mapping) else {}
            st = upd.get("sessionUpdate")
            if st == "agent_message_chunk":
                if self.active_prompt_sid is None:
                    return
                msg_sid = params.get("sessionId")
                if not isinstance(msg_sid, str) or msg_sid != self.active_prompt_sid:
                    return
                content = upd.get("content")
                if isinstance(content, Mapping) and content.get("type") == "text":
                    chunk_txt = content.get("text")
                    if isinstance(chunk_txt, str):
                        self.text_chunks.append(chunk_txt)
            elif st == "agent_thought_chunk":
                if self.active_prompt_sid is None:
                    return
                msg_sid = params.get("sessionId")
                if not isinstance(msg_sid, str) or msg_sid != self.active_prompt_sid:
                    return
                self.thought_chunks += 1
                content = upd.get("content")
                if isinstance(content, Mapping):
                    t_txt = content.get("text")
                    if isinstance(t_txt, str):
                        self.thought_chars += len(t_txt)
                elif isinstance(content, str):
                    self.thought_chars += len(content)
            elif st in ("tool_call", "tool_call_update"):
                # Verified 2026-12-19 on agy 1.6.1 (avi-refiner tools: []): zero tool events
                # emitted in normal refining; fail closed unconditionally on any tool event.
                self.emergency_kill = True
                self.check_tools_and_denial()
                raise _AgyRpcError(
                    "agy ACP blocked tool call",
                    source="tool",
                )

    def rpc_call(
        self,
        method: str,
        params: Mapping[str, Any],
        *,
        on_first_write: Callable[[], None] | None = None,
    ) -> Mapping[str, Any]:
        req_id = self.worker.alloc_req_id()
        self.send_rpc(
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params},
            on_first_write=on_first_write,
        )
        while True:
            if self.is_aborted():
                raise _AgyRpcError("agy request cancelled", source="cancelled")
            rem = self.deadline - time.monotonic()
            if rem <= 0:
                self.check_tools_and_denial()
                raise _AgyRpcError(
                    f"agy did not finish within {self.timeout_s:.1f}s", source="hard_timeout"
                )
            try:
                ev_type, payload = self.worker.events.get(timeout=min(0.05, max(0.0, rem)))
            except queue.Empty:
                continue
            if ev_type == "cancelled":
                raise _AgyRpcError("agy request cancelled", source="cancelled")
            if ev_type == "eof":
                self.worker.t_out.join(timeout=0.3)
                self.worker.t_err.join(timeout=0.3)
                try:
                    self.worker.proc.wait(timeout=0.3)
                except subprocess.TimeoutExpired:
                    pass
                self.check_tools_and_denial()
                ef = self.worker.stderr_text()
                _agy_check_filter_and_refusal(["".join(self.text_chunks), ef])
                stderr_err = _agy_parse_stderr_error(ef)
                if stderr_err is not None:
                    se_code = " ".join(
                        s
                        for k in ("code", "reason")
                        if (v := stderr_err.get(k)) is not None
                        and not isinstance(v, bool)
                        and (s := str(v).strip())
                    )
                    se_type = " ".join(
                        s
                        for k in ("type", "status")
                        if (v := stderr_err.get(k)) is not None
                        and not isinstance(v, bool)
                        and (s := str(v).strip())
                    )
                    se_msg_parts = [
                        s
                        for k in ("message", "detail")
                        if (v := stderr_err.get(k)) is not None
                        and not isinstance(v, bool)
                        and (s := str(v).strip())
                    ]
                    _agy_check_filter_and_refusal(se_msg_parts, edata=stderr_err)
                    if is_policy_block_http_error(
                        " ".join(se_msg_parts), error_code=se_code, error_type=se_type
                    ):
                        raise _AgyRpcError(
                            "Gemini safety filter blocked the agy reply",
                            source="filtered",
                        )
                if _agy_is_unsupported_iso_flags_stderr(ef):
                    raise _AgyRpcError(
                        "agy CLI version is too old for isolated storage flags "
                        "(--gemini-dir/--app-data-dir/--disable-telemetry); upgrade to agy >= 1.6.7",
                        source="config",
                    )
                if _AGY_PRINT_TIMEOUT_RE.search(ef):
                    raise _AgyRpcError("agy hit internal print timeout", source="print_timeout")
                rc = self.worker.proc.returncode
                if rc not in (0, None):
                    safe_detail = _agy_safe_stderr_summary(ef)
                    suffix = f": {safe_detail}" if safe_detail else ""
                    raise _AgyRpcError(f"agy exited {rc} during {method}{suffix}", source="exit")
                raise _AgyRpcError(
                    f"agy produced no result for {method} (EOF)",
                    source="no_result",
                )
            if ev_type == "stdout" and isinstance(payload, str):
                line = payload.strip()
                if not line.startswith("{"):
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, Mapping):
                    continue
                if "method" in msg:
                    self._handle_server_msg(msg)
                    continue
                if msg.get("id") == req_id:
                    return msg


class AgyRefiner(BaseRefiner):
    """Stage 2 text refiner backed by local Antigravity CLI (``agy acp``) with zero tools.

    Lock-order contract (6 instance-state memory locks + 2 cross-process OS file locks;
    separate from module-level leaf ``_AGY_INSTANCE_SEQ_LOCK`` and per-worker
    ``_AgyWorker.stderr_lock`` / ``_stop_lock``):
      Instance memory locks:
        ``thread_state.lock`` -> ``_worker_lock`` -> ``_state_lock`` -> ``_threads_lock``
        ``_worker_lock`` -> ``_workdir_lock`` / ``_procs_lock``
      Module / worker locks:
        - ``_AGY_INSTANCE_SEQ_LOCK`` (module-level leaf) and ``_AgyWorker.stderr_lock``
          (worker-local leaf) never acquire any other lock.
        - ``_AgyWorker._stop_lock`` -> ``_on_stopped`` -> ``_procs_lock`` (leaf).
      Invariants & serial paths:
        - ``_threads_lock``, ``_workdir_lock``, and ``_procs_lock`` never acquire
          ``_state_lock``, ``_worker_lock``, ``thread_state.lock``, or each other.
        - ``_state_lock`` may acquire ``_threads_lock`` (``evict_connections`` ->
          ``_clear_all_thread_cids``), never ``_workdir_lock`` or ``_procs_lock``.
        - ``_detach_iso_instance_dir`` acquires ``_workdir_lock`` and ``_state_lock``
          serially (release-then-acquire, non-nested); ``drop_audio_thread`` releases
          ``_threads_lock`` before its bounded ``_worker_lock.acquire``.
      Deliberate memory-lock exception:
        - ``_reap_evicted_worker`` (plus background ``_on_idle_timeout`` and
          ``_run_prewarm``) uses non-blocking ``_worker_lock.acquire(blocking=False)``
          so background cleanup never blocks or inverts against an active turn.
      Cross-process OS file locks (acquired under ``_workdir_lock`` on allocation/scan):
        ``.iso_mgr.lock`` -> ``<id>.lock`` (strictly ``blocking=False``; orphan cleanup
        checks legacy pre-R1 ``<id>/.lock`` non-blockingly first).
      Deliberate file-lock exceptions (both deadlock-free because every
      ``.iso_mgr.lock -> <id>.lock`` holder strictly uses ``blocking=False`` on ``<id>.lock``):
        - First-allocation orphan scan (``_ensure_iso_instance_locked`` and
          ``_allocate_ephemeral_iso_dir``) still holds its own freshly acquired
          ``<id>.lock`` when calling ``_cleanup_orphan_iso_dirs``, which attempts a
          bounded timed acquire of ``.iso_mgr.lock`` (default ``0.2s``,
          ``_AGY_ISO_MGR_LOCK_SCAN_TIMEOUT_SEC``) and skips cleanly on timeout.
        - ``_destroy_iso_dir`` -> ``_release_and_unlink_iso_lock(..., mgr_held=False)``
          already holds ``<id>.lock`` and attempts a bounded timed acquire of
          ``.iso_mgr.lock`` (``timeout=1.0``); on timeout, ``<id>.lock`` is released
          without unlinking and reclaimed by a future orphan scan.
    """

    provider_name = "agy"

    def __init__(
        self,
        cfg: Config,
        creds: ProviderCredentials | None = None,
        *,
        env: Mapping[str, str] | None = None,
        runtime_dir: Path | None = None,
        clock_fn: Callable[[], float] = time.monotonic,
        wall_clock_fn: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], None] = time.sleep,
        rand_fn: Callable[[], float] = random.random,
        idle_ttl_sec: float = _AGY_IDLE_TTL_SEC,
        audio_mode: bool = False,
    ) -> None:
        self.cfg = cfg
        self.env: Mapping[str, str] = os.environ if env is None else env
        self.creds = creds or resolve_credentials(cfg, self.env)
        self._runtime_dir = runtime_dir
        self.clock_fn, self.sleep_fn, self.rand_fn = clock_fn, sleep_fn, rand_fn
        self.wall_clock_fn = wall_clock_fn
        self._idle_ttl_sec = max(0.0, float(idle_ttl_sec))
        self._audio_mode = bool(audio_mode)
        self._closed = False
        self._threads_lock = threading.Lock()
        self._threads: OrderedDict[tuple[str, str], _AgyThreadState] = OrderedDict()
        self._retired_sids: deque[str] = deque(maxlen=256)
        self._procs_lock = threading.Lock()
        self._active_procs: set[_os_compat.ChildProcessTree] = set()
        self._workdir_lock = threading.Lock()
        self._iso_root: Path | None = None
        self._iso_lock: _zerokit_file_lock.FileLock | None = None
        self._orphans_cleaned = False
        self._worker_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._worker: _AgyWorker | None = None
        self._worker_busy = False
        self._worker_is_prewarm = False
        self._cold_clean_pending = False
        self._hot_clean_skipped_errors = 0
        self._idle_timer: threading.Timer | None = None
        self._idle_gen = 0
        self._prewarm_active = 0
        self._prewarm_threads: set[threading.Thread] = set()
        self._bg_stop_entries: set[_BgStopEntry] = set()
        self._unconfirmed_dead_iso_roots: set[Path] = set()
        self._unconfirmed_dead_unknown_iso = False

    def _ensure_iso_instance_locked(
        self, workdir: Path
    ) -> tuple[Path, _zerokit_file_lock.FileLock]:
        """Initialize this instance's exclusive ``<workdir>/iso/<id>/`` dir + sibling ``<id>.lock``."""
        if self._iso_root is not None and self._iso_lock is not None:
            return self._iso_root, self._iso_lock
        iso_parent = ensure_secure_dir(workdir / _AGY_ISO_PARENT_NAME)
        iso_root, iso_lock = _allocate_iso_dir(iso_parent)
        if self._closed:
            _destroy_iso_dir(iso_root, iso_lock, context="close")
            raise _AgyRpcError("agy refiner closed", source="cancelled")
        self._iso_root = iso_root
        self._iso_lock = iso_lock
        if not self._orphans_cleaned:
            self._orphans_cleaned = True
            _cleanup_orphan_iso_dirs(iso_parent, self_dir_name=iso_root.name)
        return iso_root, iso_lock

    def _allocate_ephemeral_iso_dir(self, workdir: Path) -> tuple[Path, _zerokit_file_lock.FileLock]:
        """Allocate a short-lived sibling isolated dir for one-shot ``reuse_worker=False`` probes."""
        with self._workdir_lock:
            iso_parent = ensure_secure_dir(workdir / _AGY_ISO_PARENT_NAME)
            eph_root, eph_lock = _allocate_iso_dir(iso_parent)
            if self._closed:
                _destroy_iso_dir(eph_root, eph_lock, context="probe close")
                raise _AgyRpcError("agy refiner closed", source="cancelled")
            if not self._orphans_cleaned:
                self._orphans_cleaned = True
                _cleanup_orphan_iso_dirs(iso_parent, self_dir_name=eph_root.name)
            return eph_root, eph_lock

    def _get_iso_instance_for_workdir(
        self, workdir: Path
    ) -> tuple[Path, _zerokit_file_lock.FileLock]:
        with self._workdir_lock:
            return self._ensure_iso_instance_locked(workdir)

    def _get_iso_root(self) -> Path | None:
        with self._workdir_lock:
            return self._iso_root

    def _get_iso_app_dir(self) -> Path | None:
        with self._workdir_lock:
            if self._iso_root is None:
                return None
            return self._iso_root / _AGY_ISO_APP_DIR_NAME

    def _resolve_primary_oauth_token_path(self) -> Path | None:
        """Return verified POSIX primary ``~/.gemini/antigravity-cli/antigravity-oauth-token`` or ``None``."""
        uid = _os_compat.current_posix_uid()
        if uid is None:
            return None
        raw_home = _os_compat.resolve_env_home(self.env)
        if not raw_home:
            if self.env is os.environ:
                raw_home = str(Path.home())
            else:
                return None
        src = Path(raw_home) / ".gemini" / "antigravity-cli" / _AGY_OAUTH_TOKEN_NAME
        try:
            st = os.lstat(src)
        except FileNotFoundError:
            return None
        except OSError:
            return None
        if (
            _os_compat.is_reparse_link(st)
            or not stat.S_ISREG(st.st_mode)
            or not _os_compat.is_owned_by_current_user(st, expected_uid=uid, path=src)
            or (stat.S_IMODE(st.st_mode) & 0o077) != 0
        ):
            logger.warning(
                "skipping agy primary oauth token symlink (non-regular, symlink, foreign owner, or open permissions)"
            )
            return None
        return src

    def _ensure_posix_oauth_token_symlink(self, iso_app_dir: Path) -> bool:
        """Maintain single-file POSIX symlink to compliant primary OAuth token (no copy, no host writes)."""
        if _os_compat.current_posix_uid() is None:
            return False
        src = self._resolve_primary_oauth_token_path()
        dst = iso_app_dir / _AGY_OAUTH_TOKEN_NAME
        try:
            dst_st = os.lstat(dst)
        except FileNotFoundError:
            dst_st = None
        except OSError:
            return False

        if dst_st is not None:
            if stat.S_ISLNK(dst_st.st_mode):
                try:
                    cur_target = os.readlink(dst)
                except OSError:
                    cur_target = ""
                if src is not None and cur_target == str(src):
                    return True
                try:
                    _os_compat.safe_unlink_nofollow(dst)
                except OSError:
                    return False
            elif stat.S_ISDIR(dst_st.st_mode) and not _os_compat.is_reparse_link(dst_st):
                _os_compat.safe_rmtree_nofollow(dst, ignore_errors=True)
            else:
                logger.info(
                    "agy isolated oauth token file replaced during refresh; recreating symlink to primary token"
                )
                try:
                    _os_compat.safe_unlink_nofollow(dst)
                except OSError:
                    return False

        if src is None:
            return False
        try:
            os.symlink(str(src), str(dst))
            return True
        except OSError:
            logger.warning("failed to create agy isolated oauth token symlink")
            return False

    def _clear_all_thread_cids(self) -> None:
        with self._threads_lock:
            for st in self._threads.values():
                st.reset()
            self._retired_sids.clear()

    def _queue_retired_sid(self, sid: str) -> None:
        if not _agy_is_safe_session_id(sid):
            return
        with self._threads_lock:
            if sid not in self._retired_sids:
                self._retired_sids.append(sid)

    def _flush_hot_clean_error_summary(self, *, context: str) -> None:
        with self._state_lock:
            skipped = self._hot_clean_skipped_errors
            self._hot_clean_skipped_errors = 0
        if skipped > 0:
            logger.info(
                "agy hot cleanup deferred %d file error(s) prior to %s",
                skipped,
                context,
            )

    def _cold_clean_after_worker_stop(
        self,
        *,
        clear_threads: bool = True,
        expected_iso_root: Path | None = None,
    ) -> bool:
        self._flush_hot_clean_error_summary(context="cold cleanup")
        cur_iso = self._get_iso_root()
        if expected_iso_root is not None and cur_iso != expected_iso_root:
            if clear_threads:
                self._clear_all_thread_cids()
            return True
        iso_app_dir = (cur_iso / _AGY_ISO_APP_DIR_NAME) if cur_iso is not None else None
        brain_cleaned = True
        if iso_app_dir is not None:
            brain_cleaned = _cold_clean_iso_app_dir(iso_app_dir)
        if clear_threads:
            self._clear_all_thread_cids()
        if not brain_cleaned and cur_iso is not None:
            self._detach_iso_instance_dir(
                expected_iso_root=cur_iso,
                reason="cold cleanup could not confirm brain/ removal",
            )
            return False
        with self._state_lock:
            self._cold_clean_pending = False
        return True

    @staticmethod
    def _entry_applies_to_iso(entry_iso: Path | None, target_iso: Path | None) -> bool:
        return target_iso is None or entry_iso is None or entry_iso == target_iso

    def _is_iso_unconfirmed_locked(self, target_iso: Path | None) -> bool:
        if self._unconfirmed_dead_unknown_iso:
            return True
        if target_iso is None:
            return bool(self._unconfirmed_dead_iso_roots)
        return target_iso in self._unconfirmed_dead_iso_roots

    def _record_stop_outcome(
        self,
        iso_root: Path | None,
        confirmed_dead: bool,
        *,
        stop_entry: _BgStopEntry | None = None,
    ) -> None:
        is_confirmed = confirmed_dead is True
        with self._state_lock:
            if stop_entry is not None:
                stop_entry.confirmed_dead = is_confirmed
                if stop_entry.detached:
                    return
            if not is_confirmed:
                if iso_root is not None:
                    self._unconfirmed_dead_iso_roots.add(iso_root)
                else:
                    self._unconfirmed_dead_unknown_iso = True

    def _wait_bg_stop_threads(
        self,
        *,
        timeout_sec: float = 2.0,
        iso_root: Path | None = None,
        join_all: bool = False,
    ) -> bool:
        """Wait up to a shared ``timeout_sec`` for relevant background stops.

        Returns ``True`` iff every stop affecting ``iso_root`` (or all stops when
        ``iso_root is None``) finished within budget AND confirmed process-tree exit.
        """
        with self._state_lock:
            entries = list(self._bg_stop_entries)
        cur = threading.current_thread()
        dl = time.monotonic() + max(0.0, float(timeout_sec))
        target_ok = True

        ordered_entries = [
            e for e in entries if self._entry_applies_to_iso(e.iso_root, iso_root)
        ]
        if join_all:
            ordered_entries.extend(
                e for e in entries if not self._entry_applies_to_iso(e.iso_root, iso_root)
            )

        for entry in ordered_entries:
            applies = self._entry_applies_to_iso(entry.iso_root, iso_root)
            th = entry.thread
            if th is cur:
                continue
            rem = max(0.0, dl - time.monotonic())
            if not entry.done.wait(timeout=rem):
                if applies:
                    target_ok = False
                continue
            if th is not None and th.is_alive():
                rem = max(0.0, dl - time.monotonic())
                th.join(timeout=rem)
                if th.is_alive() and applies:
                    target_ok = False
            if applies and not entry.confirmed_dead:
                target_ok = False

        with self._state_lock:
            if self._is_iso_unconfirmed_locked(iso_root):
                target_ok = False
        return target_ok

    def _detach_iso_instance_dir(
        self,
        *,
        expected_iso_root: Path | None = None,
        reason: str = "worker stop did not confirm exit",
    ) -> None:
        """Unbind current isolated dir without deleting it so orphan cleanup can reclaim it later."""
        with self._workdir_lock:
            if expected_iso_root is not None and self._iso_root != expected_iso_root:
                return
            iso_root = self._iso_root
            iso_lock = self._iso_lock
            self._iso_root = None
            self._iso_lock = None
        with self._state_lock:
            self._cold_clean_pending = False
            if iso_root is not None:
                self._unconfirmed_dead_iso_roots.discard(iso_root)
            if expected_iso_root is not None:
                self._unconfirmed_dead_iso_roots.discard(expected_iso_root)
            if expected_iso_root is None or iso_root is None:
                self._unconfirmed_dead_unknown_iso = False
            for entry in self._bg_stop_entries:
                if not entry.done.is_set() and (
                    (iso_root is not None and entry.iso_root == iso_root)
                    or (expected_iso_root is None and entry.iso_root is None)
                ):
                    entry.detached = True
        if iso_root is not None:
            logger.warning(
                "agy %s; detaching isolated dir %s for later orphan cleanup",
                reason,
                iso_root.name,
            )
        if iso_lock is not None:
            try:
                _os_compat.detach_file_lock_keep_child_flock(iso_lock)
            except OSError:
                pass

    def _destroy_iso_instance_dir(self) -> None:
        with self._workdir_lock:
            iso_root = self._iso_root
            iso_lock = self._iso_lock
            self._iso_root = None
            self._iso_lock = None
        _destroy_iso_dir(iso_root, iso_lock, context="close")

    def _finalize_stopped_worker(
        self,
        worker: Any,
        *,
        fast: bool,
        clean_shared: bool = True,
    ) -> bool:
        """Stop ``worker`` and either cold-clean (if confirmed dead) or detach iso dir (if stop timed out)."""
        confirmed_dead = _stop_worker_and_check_dead(worker, fast=fast)
        if clean_shared:
            w_iso = getattr(worker, "iso_root", None)
            self._clear_all_thread_cids()
            if confirmed_dead:
                self._cold_clean_after_worker_stop(
                    clear_threads=False, expected_iso_root=w_iso
                )
            else:
                self._detach_iso_instance_dir(expected_iso_root=w_iso)
        return confirmed_dead

    def _close_session_on_worker(
        self,
        worker: _AgyWorker,
        sid: str,
        *,
        deadline: float | None = None,
        timeout_sec: float = _AGY_HOT_CLEANUP_MAX_SEC,
        is_aborted: Callable[[], bool] | None = None,
    ) -> tuple[bool, bool]:
        """Issue bounded ACP ``session/close`` over the shared ``_AgyRpcChannel``.

        Returns ``(closed_ok, retire_worker)``:
        - ``(True, False)``: server returned a valid JSON-RPC ``result`` object (``Mapping``) or ``null`` with no ``error``.
        - ``(False, False)``: unsupported, insufficient budget before send, or clean JSON-RPC ``error``.
        - ``(False, True)``: timeout, malformed response, EOF/pipe error, mid-RPC cancel,
          or fail-closed tool/permission event — caller MUST immediately retire ``worker``.
        """
        if not worker.is_alive() or not worker.supports_session_close:
            return False, False
        if self._closed or (is_aborted is not None and is_aborted()):
            return False, False
        now_mono = time.monotonic()
        eff_dl = (
            float(deadline)
            if deadline is not None
            else (now_mono + max(0.0, float(timeout_sec)))
        )
        rem = eff_dl - now_mono
        if rem < _AGY_HOT_CLEANUP_MIN_BUDGET_SEC:
            return False, False

        def _aborted() -> bool:
            return self._closed or (is_aborted is not None and is_aborted())

        chan = _AgyRpcChannel(
            worker=worker,
            deadline=eff_dl,
            timeout_s=max(0.0, rem),
            is_aborted=_aborted,
            fail_fast_on_permission=True,
        )
        try:
            resp = chan.rpc_call("session/close", {"sessionId": sid})
            chan.check_tools_and_denial()
        except _AgyRpcError:
            return False, True
        if chan.emergency_kill or chan.denied_calls:
            return False, True
        has_res = "result" in resp
        has_err = "error" in resp
        if has_res and not has_err:
            res_val = resp.get("result")
            if isinstance(res_val, Mapping) or res_val is None:
                return True, False
            return False, True
        if has_err and not has_res:
            return False, False
        return False, True

    def _drain_retired_sessions_on_worker(
        self,
        worker: _AgyWorker,
        *,
        deadline: float | None = None,
        is_aborted: Callable[[], bool] | None = None,
    ) -> bool:
        """Close and hot-clean retired sessions within one shared ``deadline``.

        Returns ``True`` if ``worker`` remains healthy, or ``False`` if ``worker`` was
        retired/terminated due to timeout, protocol anomaly, or tool violation.
        """
        iso_app_dir = self._get_iso_app_dir()
        if iso_app_dir is None or not worker.is_alive():
            return worker.is_alive()
        now_mono = time.monotonic()
        eff_deadline = (
            min(float(deadline), now_mono + _AGY_HOT_CLEANUP_MAX_SEC)
            if deadline is not None
            else (now_mono + _AGY_HOT_CLEANUP_MAX_SEC)
        )
        with self._threads_lock:
            if not self._retired_sids:
                return True
            if eff_deadline - now_mono < _AGY_HOT_CLEANUP_MIN_BUDGET_SEC:
                self._retired_sids.clear()
                return True
            active_sids = {
                st.conversation_id for st in self._threads.values() if st.conversation_id
            }
            candidates = list(self._retired_sids)
            self._retired_sids.clear()

        to_retire = [
            s for s in candidates if s and s not in active_sids and _agy_is_safe_session_id(s)
        ]
        if not to_retire or not worker.supports_session_close:
            return True
        for old_sid in to_retire:
            if not worker.is_alive() or self._closed or (is_aborted is not None and is_aborted()):
                return worker.is_alive()
            if eff_deadline - time.monotonic() < _AGY_HOT_CLEANUP_MIN_BUDGET_SEC:
                return True
            closed_ok, retire_worker = self._close_session_on_worker(
                worker, old_sid, deadline=eff_deadline, is_aborted=is_aborted
            )
            if retire_worker:
                self._discard_worker(worker, fast=True)
                return False
            if closed_ok:
                worker.loaded_sessions.pop(old_sid, None)
                skipped = _hot_clean_session_files(iso_app_dir, old_sid)
                if skipped > 0:
                    with self._state_lock:
                        self._hot_clean_skipped_errors += skipped
        return worker.is_alive()

    def _drain_retired_after_turn(
        self,
        *,
        overall_deadline: float,
        is_aborted: Callable[[], bool],
    ) -> bool:
        """Drain queued retired sessions on the active live worker within bounded hot-cleanup budget.

        Returns ``True`` when the live worker remains healthy (or nothing was queued), or ``False``
        if the worker died or was discarded during cleanup.
        """
        with self._state_lock:
            live_w = self._worker
        with self._threads_lock:
            has_retired = bool(self._retired_sids)
        if live_w is None or not live_w.is_alive() or not has_retired:
            return live_w is None or live_w.is_alive()
        rem_overall = max(0.0, overall_deadline - self.clock_fn())
        hot_dl = (
            min(overall_deadline, time.monotonic() + _AGY_HOT_CLEANUP_MAX_SEC)
            if self.clock_fn is time.monotonic
            else (time.monotonic() + min(_AGY_HOT_CLEANUP_MAX_SEC, rem_overall))
        )
        try:
            worker_ok = self._drain_retired_sessions_on_worker(
                live_w, deadline=hot_dl, is_aborted=is_aborted
            )
        except Exception:
            self._discard_worker(live_w, fast=True)
            return False
        return worker_ok and live_w.is_alive()

    @staticmethod
    def _require_worker_audio_capabilities(worker: _AgyWorker) -> None:
        """Fail closed unless ``worker`` advertises both ACP audio and ``systemPrompt.append``."""
        if not worker.supports_prompt_audio:
            raise _AgyRpcError(
                "agy CLI does not support ACP native audio "
                "(promptCapabilities.audio=true required); upgrade to agy >= 1.6.7",
                source="config",
            )
        if not worker.supports_system_prompt_append:
            raise _AgyRpcError(
                "agy CLI does not support ACP systemPrompt.append required for "
                "single-hop audio; upgrade to agy >= 1.6.7",
                source="config",
            )

    def _ensure_agent_workdir(self) -> Path:
        with self._workdir_lock:
            base_rt = self._runtime_dir if self._runtime_dir is not None else get_runtime_dir(self.env)
            ensure_secure_dir(base_rt)
            workdir = ensure_secure_dir(base_rt / "agy-refiner")
            agents_root = ensure_secure_dir(workdir / ".agents")
            agents_dir = ensure_secure_dir(agents_root / "agents")
            agent_md = agents_dir / f"{_AGY_AGENT_NAME}.md"
            try:
                st = os.lstat(agent_md)
            except FileNotFoundError:
                st = None
            need_write = True
            if st is not None:
                try:
                    priv_ok = _os_compat.verify_private_regular_file(agent_md, st, mode=0o600)
                except OSError:
                    raise ConfigError(
                        f"unsafe agy agent file (not a regular file): {agent_md}"
                    ) from None
                if priv_ok:
                    try:
                        if agent_md.read_text(encoding="utf-8") == _AGY_AGENT_MD_CONTENT:
                            need_write = False
                    except OSError:
                        pass
            if need_write:
                _zerokit_atomic_io.atomic_write_text(agent_md, _AGY_AGENT_MD_CONTENT, mode=0o600)
                _os_compat.chmod_private(agent_md, 0o600, is_dir=False)
            return workdir

    def _get_thread_state(self, key: tuple[str, str]) -> _AgyThreadState:
        with self._threads_lock:
            state = self._threads.get(key)
            if state is not None:
                self._threads.move_to_end(key)
                return state
            state = _AgyThreadState()
            self._threads[key] = state
            while len(self._threads) > _AGY_MAX_THREADS:
                _, evicted = self._threads.popitem(last=False)
                if evicted.conversation_id and _agy_is_safe_session_id(evicted.conversation_id):
                    if evicted.conversation_id not in self._retired_sids:
                        self._retired_sids.append(evicted.conversation_id)
            return state

    def _spawn_worker(
        self,
        *,
        agy_bin: str,
        workdir: Path,
        iso_root_override: Path | None = None,
        iso_lock_override: _zerokit_file_lock.FileLock | None = None,
    ) -> _AgyWorker:
        try:
            argv_prefix = local_cli.resolve_local_cli_command(
                agy_bin, env=self.env, allow_js_entry=True
            )
        except FileNotFoundError:
            raise _AgyRpcError(f"{agy_bin} CLI not found", source="missing_cli") from None
        except ValueError as exc:
            raise _AgyRpcError(f"agy unsafe CLI entry: {exc}", source="config") from None

        if iso_root_override is None:
            cur_iso = self._get_iso_root()
            if cur_iso is not None:
                bg_ok = self._wait_bg_stop_threads(timeout_sec=2.0, iso_root=cur_iso)
                if not bg_ok:
                    # Never cold-clean or reuse an isolated dir whose previous worker stop
                    # timed out or failed to confirm process-tree exit.
                    self._clear_all_thread_cids()
                    self._detach_iso_instance_dir(expected_iso_root=cur_iso)
                else:
                    with self._state_lock:
                        need_cold = self._cold_clean_pending
                    if need_cold:
                        self._cold_clean_after_worker_stop()
            else:
                with self._state_lock:
                    self._cold_clean_pending = False
            iso_root, iso_lock = self._get_iso_instance_for_workdir(workdir)
        else:
            iso_root = Path(os.path.abspath(str(iso_root_override)))
            iso_lock = iso_lock_override
        iso_app_dir = ensure_secure_dir(iso_root / _AGY_ISO_APP_DIR_NAME)
        self._ensure_posix_oauth_token_symlink(iso_app_dir)

        cmd = [
            *argv_prefix,
            "acp",
            "--agent",
            _AGY_AGENT_NAME,
            "--include-default-customizations=false",
            "--disable-telemetry",
            "--gemini-dir",
            os.path.abspath(str(iso_root)),
            "--app-data-dir",
            _AGY_ISO_APP_DIR_NAME,
        ]
        pass_fds = _os_compat.inheritable_lock_fds(iso_lock)
        try:
            tree = _os_compat.spawn_process_tree(
                cmd,
                popen_fn=subprocess.Popen,
                umask=0o077,
                pass_fds=pass_fds,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(workdir),
                env=_agy_child_env(self.env),
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except FileNotFoundError:
            raise _AgyRpcError(f"{agy_bin} CLI not found", source="missing_cli") from None
        except OSError as exc:
            raise _AgyRpcError(f"agy spawn failed: {exc}", source="config") from None

        with self._procs_lock:
            closed = self._closed
            if not closed:
                self._active_procs.add(tree)
        if closed:
            try:
                _agy_stop_process_group(tree, fast=True)
            finally:
                _agy_close_pipes(tree.proc)
            raise _AgyRpcError("agy refiner closed", source="cancelled")

        def _on_stopped(t: _os_compat.ChildProcessTree) -> None:
            with self._procs_lock:
                self._active_procs.discard(t)

        try:
            return _AgyWorker(
                agy_bin=agy_bin,
                workdir=workdir,
                tree=tree,
                on_stopped=_on_stopped,
                last_active_mono=float(self.clock_fn()),
                last_active_wall=float(self.wall_clock_fn()),
                iso_root=iso_root,
            )
        except BaseException:
            try:
                _agy_stop_process_group(tree, fast=True)
            finally:
                _agy_close_pipes(tree.proc)
                _on_stopped(tree)
            raise

    def _cancel_idle_timer_locked(self) -> None:
        timer = self._idle_timer
        self._idle_timer = None
        self._idle_gen += 1
        if timer is not None:
            timer.cancel()

    def _arm_idle_timer_locked(self) -> bool:
        """Arm idle reaper timer under ``_state_lock``; return False if thread creation failed."""
        self._cancel_idle_timer_locked()
        if self._closed or self._worker is None or self._worker_busy or self._idle_ttl_sec <= 0:
            return True
        gen = self._idle_gen
        timer = threading.Timer(self._idle_ttl_sec, self._on_idle_timeout, args=(gen,))
        timer.daemon = True
        timer.name = "avi-agy-idle-reaper"
        try:
            timer.start()
        except Exception:
            self._idle_timer = None
            return False
        self._idle_timer = timer
        return True

    def _on_idle_timeout(self, expected_gen: int) -> None:
        if not self._worker_lock.acquire(blocking=False):
            return
        try:
            with self._state_lock:
                if self._idle_gen != expected_gen or self._worker_busy or self._worker is None:
                    return
                worker = self._worker
                self._worker = None
                self._idle_timer = None
            self._finalize_stopped_worker(worker, fast=False, clean_shared=True)
        finally:
            self._worker_lock.release()

    def _is_worker_stale(self, worker: _AgyWorker) -> bool:
        """Detect sleep/hibernate wall-clock drift or TTL expiry on an idle worker."""
        now_mono = float(self.clock_fn())
        now_wall = float(self.wall_clock_fn())
        mono_age = now_mono - worker.last_active_mono
        wall_age = now_wall - worker.last_active_wall
        if mono_age < 0.0:
            return True
        if self._idle_ttl_sec > 0.0 and (
            mono_age >= self._idle_ttl_sec or wall_age >= self._idle_ttl_sec
        ):
            return True
        return abs(wall_age - mono_age) >= _WORKER_SLEEP_WALL_DRIFT_SEC

    def _discard_worker(self, target: _AgyWorker | None = None, *, fast: bool = True) -> None:
        with self._state_lock:
            if target is None or self._worker is target:
                worker = self._worker
                self._worker = None
            else:
                worker = target
            cleared_shared = self._worker is None
        if worker is not None:
            self._finalize_stopped_worker(worker, fast=fast, clean_shared=cleared_shared)

    def _reap_unusable_worker_locked(self, *, agy_bin: str, workdir: Path) -> _AgyWorker | None:
        """Validate cached worker under ``_worker_lock``; discard & cold-clean if unusable.

        Runs before computing ``resume_cid``/delta so dead, expired, or clock-drifted
        workers clear ``self._threads`` prior to deciding cold vs warm turn construction.
        """
        with self._state_lock:
            cand = self._worker
        if cand is None:
            return None
        if (
            cand.agy_bin == agy_bin
            and cand.workdir == workdir
            and not self._is_worker_stale(cand)
            and cand.drain_idle_events()
        ):
            return cand
        self._discard_worker(cand, fast=True)
        return None

    def _release_busy_worker(self, *, keep_worker: bool, clear_prewarm: bool = False) -> None:
        """Release ``_worker_busy`` flag and either arm idle timer or synchronously reap worker."""
        worker_to_stop: _AgyWorker | None = None
        stop_fast = not keep_worker
        with self._state_lock:
            self._worker_busy = False
            if clear_prewarm:
                self._worker_is_prewarm = False
            if keep_worker and not self._closed and self._worker is not None:
                if not self._arm_idle_timer_locked():
                    # Timer thread creation failed; reap worker synchronously instead of leaking or raising.
                    worker_to_stop = self._worker
                    self._worker = None
                    stop_fast = False
            else:
                self._cancel_idle_timer_locked()
                worker_to_stop = self._worker
                self._worker = None
        if worker_to_stop is not None:
            self._finalize_stopped_worker(worker_to_stop, fast=stop_fast, clean_shared=True)

    def _run_acp_session(
        self,
        *,
        agy_bin: str,
        workdir: Path,
        timeout_sec: float,
        deadline: float | None = None,
        prompt_text: str | None = None,
        requested_model: str = "",
        model_explicit: bool = True,
        requested_effort: str = "",
        effort_explicit: bool = False,
        conversation_id: str = "",
        is_cancelled: Callable[[], bool] | None = None,
        cancel_token: CancelToken | None = None,
        reuse_worker: bool = True,
        track_loaded_session: bool = True,
        warm_backend: bool = False,
        thought_stats_out: list[int] | None = None,
        on_prompt_dispatch: Callable[[], None] | None = None,
        system_prompt_append: str = "",
        cold_task_reminder: str = "",
        sys_prompt_appended_out: list[bool] | None = None,
        expected_sys_prompt_appended: bool | None = None,
        resolved_model_out: list[str] | None = None,
        session_init_sec_out: list[float] | None = None,
        require_audio: bool = False,
        audio_block: Mapping[str, Any] | None = None,
        prompt_tail_text: str = "",
        allow_empty_output: bool = False,
        use_audio_model_matcher: bool = False,
        probe_session_only: bool = False,
        media_cleanup_failed_out: list[bool] | None = None,
        worker_out: list[_AgyWorker | None] | None = None,
    ) -> tuple[str, str, str, _TokenUsageTuple, int]:
        """Run one ACP turn (reusing the warm ``agy acp`` worker when ``reuse_worker=True``)."""
        t_start = time.monotonic()
        timeout_s = max(0.0, float(timeout_sec))
        eff_deadline = float(deadline) if deadline is not None else (t_start + timeout_s)
        eff_cancelled = _combine_cancel_check(is_cancelled, cancel_token)
        use_reusable = bool(reuse_worker)
        is_audio_session = bool(
            require_audio or audio_block is not None or use_audio_model_matcher or self._audio_mode
        )
        is_handshake_only = (
            prompt_text is None and audio_block is None and not probe_session_only
        )

        def _is_aborted() -> bool:
            return self._closed or (eff_cancelled is not None and eff_cancelled())

        if _is_aborted():
            raise _AgyRpcError("agy request cancelled before spawn", source="cancelled")
        if eff_deadline - time.monotonic() <= 0:
            raise _AgyRpcError(f"agy did not finish within {timeout_s:.1f}s", source="hard_timeout")
        # Guard ONLY UTF-8 text blocks against agy's 192 KB prompt truncation ceiling;
        # base64 audio blocks are validated separately by WAV/MP3 chunking limits.
        text_bytes = (
            (len(prompt_text.encode("utf-8")) if prompt_text else 0)
            + (len(prompt_tail_text.encode("utf-8")) if prompt_tail_text else 0)
        )
        if text_bytes > _AGY_MAX_PROMPT_BYTES:
            raise _AgyRpcError(
                f"agy payload_too_large: prompt exceeds {_AGY_MAX_PROMPT_BYTES} UTF-8 bytes",
                source="payload_too_large",
            )

        worker: _AgyWorker | None = None
        chan: _AgyRpcChannel | None = None
        ephemeral_iso: tuple[Path, _zerokit_file_lock.FileLock] | None = None
        abort_hook_id = 0
        emergency_kill = False
        turn_ok = False

        def _unwrap_rpc(resp_msg: Mapping[str, Any], method: str) -> Mapping[str, Any]:
            assert chan is not None
            chan.check_tools_and_denial()
            err_obj = resp_msg.get("error")
            if err_obj is not None:
                if isinstance(err_obj, Mapping):
                    code = err_obj.get("code")
                    safe_code = _agy_safe_code(code)
                    raw_msg = str(err_obj.get("message") or "").strip()
                    edata = err_obj.get("data")
                else:
                    code, safe_code, raw_msg, edata = None, "", "", None
                edata_resp = (
                    str(edata.get("response"))
                    if isinstance(edata, Mapping) and isinstance(edata.get("response"), str)
                    else ""
                )
                edata_msg = (
                    str(edata.get("message"))
                    if isinstance(edata, Mapping) and isinstance(edata.get("message"), str)
                    else ""
                )
                _agy_check_filter_and_refusal(
                    ["".join(chan.text_chunks), raw_msg, edata_msg, edata_resp], edata=edata
                )
                edata_code = (
                    " ".join(
                        s
                        for k in ("code", "reason")
                        if (v := edata.get(k)) is not None
                        and not isinstance(v, bool)
                        and (s := str(v).strip())
                    )
                    if isinstance(edata, Mapping)
                    else ""
                )
                edata_type = (
                    " ".join(
                        s
                        for k in ("type", "status")
                        if (v := edata.get(k)) is not None
                        and not isinstance(v, bool)
                        and (s := str(v).strip())
                    )
                    if isinstance(edata, Mapping)
                    else ""
                )
                if is_policy_block_http_error(
                    f"{raw_msg} {edata_msg} {edata_resp}",
                    error_code=edata_code,
                    error_type=edata_type,
                ):
                    raise _AgyRpcError(
                        "Gemini safety filter blocked the agy reply",
                        source="filtered",
                    )
                code_bit = f", code={safe_code}" if safe_code else ""
                if code == -32000 and _AGY_AUTH_REQUIRED_RE.search(f"{raw_msg} {edata_msg}"):
                    raise _AgyRpcError(
                        "agy authentication required (code=-32000; run 'agy login')",
                        source="auth",
                    )
                if code == -32603 and "must not be absolute" in f"{raw_msg} {edata_msg}".lower():
                    raise _AgyRpcError(
                        "agy isolated storage configuration error (--app-data-dir must be relative)",
                        source="config",
                    )
                if method == "session/set_config_option" and code in (-32600, -32602):
                    raise _AgyRpcError(
                        f"agy rejected config option ({method}{code_bit})", source="config"
                    )
                if method == "session/resume" and (
                    code in (-32600, -32602)
                    or bool(_AGY_RESUME_MISS_RE.search(f"{raw_msg} {edata_msg}"))
                ):
                    raise _AgyRpcError(
                        f"agy could not resume conversation ({method}{code_bit})",
                        source="conversation",
                    )
                if method == "session/prompt" and isinstance(edata, Mapping):
                    estatus = str(
                        edata.get("stopReason") or edata.get("stop_reason") or edata.get("status") or ""
                    ).strip().lower()
                    if estatus in ("max_tokens", "cancelled", "max_turn_requests"):
                        err_src = "upstream_cancelled" if estatus == "cancelled" else estatus
                        raise _AgyRpcError(
                            f"agy RPC error ({method}{code_bit}, stopReason={estatus})",
                            source=err_src,
                        )
                raise _AgyRpcError(f"agy RPC error ({method}{code_bit})", source="status")
            if method == "session/prompt":
                _agy_check_filter_and_refusal(["".join(chan.text_chunks)])
            if "result" not in resp_msg:
                raise _AgyRpcError(
                    f"agy malformed RPC response ({method}: missing result)",
                    source="protocol",
                )
            res = resp_msg.get("result")
            if method == "session/list":
                if res is not None and not isinstance(res, Mapping):
                    raise _AgyRpcError(
                        f"agy malformed RPC result ({method})",
                        source="protocol",
                    )
                return res if isinstance(res, Mapping) else {}
            if not isinstance(res, Mapping):
                raise _AgyRpcError(
                    f"agy malformed RPC result ({method})",
                    source="protocol",
                )
            return res

        try:
            init_ms = 0
            reused_worker = False
            if use_reusable:
                cand = self._reap_unusable_worker_locked(agy_bin=agy_bin, workdir=workdir)
                if cand is not None:
                    worker = cand
                    worker.clear_stderr()
                    reused_worker = True

            if worker is None:
                if not use_reusable:
                    ephemeral_iso = self._allocate_ephemeral_iso_dir(workdir)
                    worker = self._spawn_worker(
                        agy_bin=agy_bin,
                        workdir=workdir,
                        iso_root_override=ephemeral_iso[0],
                        iso_lock_override=ephemeral_iso[1],
                    )
                else:
                    worker = self._spawn_worker(agy_bin=agy_bin, workdir=workdir)
                if use_reusable:
                    with self._state_lock:
                        if self._closed:
                            emergency_kill = True
                            raise _AgyRpcError("agy refiner closed", source="cancelled")
                        self._worker = worker

            if cancel_token is not None:
                active_w = worker

                def _on_abort() -> None:
                    nonlocal emergency_kill
                    emergency_kill = True
                    active_w.abort()

                abort_hook_id = cancel_token.register_abort(_on_abort)

            chan = _AgyRpcChannel(
                worker=worker,
                deadline=eff_deadline,
                timeout_s=timeout_s,
                is_aborted=_is_aborted,
                fail_fast_on_permission=is_audio_session,
            )

            init_res: Mapping[str, Any] = {}
            if not reused_worker:
                init_res = _unwrap_rpc(
                    chan.rpc_call(
                        "initialize",
                        {
                            "protocolVersion": 1,
                            "clientInfo": {"name": "agent-voice-input", "version": __version__},
                        },
                    ),
                    "initialize",
                )
                worker.supports_system_prompt_append = _agy_supports_system_prompt_append(init_res)
                worker.supports_session_close = _agy_supports_session_close(init_res)
                worker.supports_prompt_audio = _agy_supports_prompt_audio(init_res)
            if require_audio:
                self._require_worker_audio_capabilities(worker)
            if is_handshake_only:
                if not reused_worker and warm_backend and _agy_should_probe_session_list(init_res):
                    list_resp = chan.rpc_call("session/list", {})
                    list_err = list_resp.get("error")
                    if list_err is not None:
                        err_code = list_err.get("code") if isinstance(list_err, Mapping) else None
                        if err_code != -32601:
                            _unwrap_rpc(list_resp, "session/list")
                init_ms = (
                    max(0, int(round((time.monotonic() - t_start) * 1000)))
                    if not reused_worker
                    else 0
                )
                turn_ok = True
                return "", "", "", _EMPTY_USAGE, init_ms
            if not reused_worker:
                init_ms = max(0, int(round((time.monotonic() - t_start) * 1000)))

            if conversation_id and not reused_worker:
                logger.info(
                    "agy worker was freshly spawned with clean isolated storage; rebuilding cold session instead of resuming"
                )
                # Keep the newly initialized healthy worker alive for the immediate cold rebuild.
                turn_ok = True
                raise _AgyRpcError(
                    "agy fresh isolated worker cannot resume prior session",
                    source="conversation",
                )

            if (
                conversation_id
                and expected_sys_prompt_appended is not None
                and expected_sys_prompt_appended != worker.supports_system_prompt_append
            ):
                logger.info(
                    "agy worker systemPrompt.append capability changed (%s -> %s); rebuilding cold session",
                    expected_sys_prompt_appended,
                    worker.supports_system_prompt_append,
                )
                # Keep the newly initialized healthy worker alive for the immediate cold rebuild.
                turn_ok = True
                raise _AgyRpcError(
                    "agy worker systemPrompt.append capability changed",
                    source="conversation",
                )

            model_key = f"{requested_model}:{'1' if model_explicit else '0'}"
            effort_key = f"{requested_effort}:{'1' if effort_explicit else '0'}"
            loaded_entry = worker.loaded_sessions.get(conversation_id) if conversation_id else None
            if (
                conversation_id
                and loaded_entry is not None
                and loaded_entry[0] == model_key
                and loaded_entry[1] == effort_key
            ):
                # Hot path: live worker already holds this session with configured model & effort.
                sid = conversation_id
                resolved_model = loaded_entry[2]
                worker.loaded_sessions.move_to_end(sid)
            else:
                t_sess_init0 = self.clock_fn()
                try:
                    if conversation_id:
                        sess_res = _unwrap_rpc(
                            chan.rpc_call(
                                "session/resume",
                                {"sessionId": conversation_id, "cwd": str(workdir), "mcpServers": []},
                            ),
                            "session/resume",
                        )
                    else:
                        new_params: dict[str, Any] = {"cwd": str(workdir), "mcpServers": []}
                        if audio_block is not None:
                            if system_prompt_append and worker.supports_system_prompt_append:
                                new_params["_meta"] = {
                                    "antigravity": {"systemPrompt": {"append": system_prompt_append}}
                                }
                                if sys_prompt_appended_out is not None:
                                    sys_prompt_appended_out[0] = True
                        else:
                            expected_prefix = (
                                f"{_AGY_PROMPT_PREFIX}{system_prompt_append}\n\n"
                                if system_prompt_append
                                else ""
                            )
                            if (
                                expected_prefix
                                and worker.supports_system_prompt_append
                                and prompt_text is not None
                                and prompt_text.startswith(expected_prefix)
                            ):
                                new_params["_meta"] = {
                                    "antigravity": {"systemPrompt": {"append": system_prompt_append}}
                                }
                                prompt_text = f"{_AGY_PROMPT_PREFIX}{prompt_text[len(expected_prefix):]}"
                                if cold_task_reminder:
                                    prompt_text = _agy_replace_task_reminder(prompt_text, cold_task_reminder)
                                if sys_prompt_appended_out is not None:
                                    sys_prompt_appended_out[0] = True
                        sess_res = _unwrap_rpc(
                            chan.rpc_call(
                                "session/new",
                                new_params,
                            ),
                            "session/new",
                        )

                    sid_raw = sess_res.get("sessionId")
                    if not isinstance(sid_raw, str) or not sid_raw:
                        raise _AgyRpcError("agy did not report a sessionId", source="conversation")
                    if not _agy_is_safe_session_id(sid_raw):
                        raise _AgyRpcError("agy reported an invalid sessionId", source="conversation")
                    sid = sid_raw
                    if conversation_id and sid != conversation_id:
                        raise _AgyRpcError(
                            "agy answered in an unexpected session",
                            source="conversation",
                        )

                    config_options = list(sess_res.get("configOptions") or ())
                    model_entry = _agy_config_entry(config_options, "model")
                    available_models = _agy_option_values(model_entry)
                    current_model = str(model_entry.get("currentValue") or "") if isinstance(model_entry, Mapping) else ""

                    if use_audio_model_matcher:
                        target_model, implied_effort = _agy_match_audio_model(
                            requested_model,
                            available_models,
                            model_explicit=model_explicit,
                        )
                    else:
                        target_model, implied_effort = (
                            _agy_match_model(
                                requested_model,
                                available_models,
                                model_explicit=model_explicit,
                            )
                            if requested_model.strip()
                            else (current_model or None, None)
                        )
                    if (
                        not model_explicit
                        and target_model
                        and implied_effort is None
                        and requested_model.strip()
                        and target_model.lower() != requested_model.strip().lower()
                    ):
                        logger.info(
                            "agy default model %r unavailable; falling back to lightweight candidate %r",
                            _agy_safe_model_label(requested_model.strip(), self.env, self.cfg),
                            _agy_safe_model_label(target_model, self.env, self.cfg),
                        )
                    if target_model and target_model.lower() != current_model.lower():
                        cfg_res = _unwrap_rpc(
                            chan.rpc_call(
                                "session/set_config_option",
                                {"sessionId": sid, "configId": "model", "value": target_model},
                            ),
                            "session/set_config_option",
                        )
                        reported_model = ""
                        if isinstance(cfg_res.get("configOptions"), list):
                            config_options = list(cfg_res["configOptions"])
                            model_entry = _agy_config_entry(config_options, "model")
                            reported_model = (
                                str(model_entry.get("currentValue") or "").strip()
                                if isinstance(model_entry, Mapping)
                                else ""
                            )
                            if reported_model and reported_model.lower() != target_model.lower():
                                safe_target = _agy_safe_model_label(target_model, self.env, self.cfg)
                                safe_reported = _agy_safe_model_label(reported_model, self.env, self.cfg)
                                raise _AgyRpcError(
                                    f"agy ACP model switch to {safe_target!r} did not take effect "
                                    f"(currentValue={safe_reported!r})",
                                    source="config",
                                )
                        if use_audio_model_matcher and (
                            not reported_model or reported_model.lower() != target_model.lower()
                        ):
                            safe_target = _agy_safe_model_label(target_model, self.env, self.cfg)
                            raise _AgyRpcError(
                                f"agy ACP model switch to {safe_target!r} was not confirmed in configOptions",
                                source="config",
                            )
                        current_model = reported_model or target_model

                    resolved_model = target_model or current_model or requested_model
                    eff_tl = _agy_match_effort(
                        resolved_model,
                        requested_effort,
                        effort_explicit=effort_explicit,
                        implied_effort=implied_effort,
                        config_options=config_options,
                        effort_field="asr.effort" if use_audio_model_matcher else "refiner.effort",
                    )
                    if eff_tl is not None:
                        tl_entry = _agy_config_entry(config_options, "thought_level")
                        current_tl = (
                            str(tl_entry.get("currentValue") or "").strip()
                            if isinstance(tl_entry, Mapping)
                            else ""
                        )
                        if eff_tl.lower() != current_tl.lower():
                            tl_res = _unwrap_rpc(
                                chan.rpc_call(
                                    "session/set_config_option",
                                    {"sessionId": sid, "configId": "thought_level", "value": eff_tl},
                                ),
                                "session/set_config_option",
                            )
                            if isinstance(tl_res.get("configOptions"), list):
                                config_options = list(tl_res["configOptions"])
                                tl_entry = _agy_config_entry(config_options, "thought_level")
                                reported_tl = (
                                    str(tl_entry.get("currentValue") or "").strip()
                                    if isinstance(tl_entry, Mapping)
                                    else ""
                                )
                                if reported_tl and reported_tl.lower() != eff_tl.lower():
                                    safe_tl = _agy_safe_model_label(reported_tl, self.env, self.cfg)
                                    raise _AgyRpcError(
                                        f"agy ACP thought_level switch to {eff_tl!r} did not take effect "
                                        f"(currentValue={safe_tl!r})",
                                        source="config",
                                    )
                                tl_model_entry = _agy_config_entry(config_options, "model")
                                tl_reported_model = (
                                    str(tl_model_entry.get("currentValue") or "").strip()
                                    if isinstance(tl_model_entry, Mapping)
                                    else ""
                                )
                                if (
                                    resolved_model
                                    and tl_reported_model
                                    and tl_reported_model.lower() != resolved_model.lower()
                                ):
                                    safe_target = _agy_safe_model_label(resolved_model, self.env, self.cfg)
                                    safe_reported = _agy_safe_model_label(tl_reported_model, self.env, self.cfg)
                                    raise _AgyRpcError(
                                        f"agy ACP thought_level switch changed model from {safe_target!r} "
                                        f"to {safe_reported!r}",
                                        source="config",
                                    )
                    if track_loaded_session and use_reusable:
                        worker.record_loaded_session(sid, model_key, effort_key, resolved_model)
                finally:
                    if session_init_sec_out is not None and session_init_sec_out:
                        session_init_sec_out[0] += max(0.0, self.clock_fn() - t_sess_init0)

            if resolved_model and resolved_model_out is not None:
                resolved_model_out[0] = resolved_model
            if probe_session_only:
                if worker.supports_session_close and worker.is_alive():
                    try:
                        self._close_session_on_worker(
                            worker,
                            sid,
                            deadline=min(eff_deadline, time.monotonic() + _AGY_HOT_CLEANUP_MAX_SEC),
                            is_aborted=_is_aborted,
                        )
                    except Exception:
                        pass
                turn_ok = True
                return "", sid, resolved_model, _EMPTY_USAGE, init_ms

            if audio_block is not None:
                prompt_items: list[dict[str, Any]] = []
                if prompt_text:
                    prompt_items.append({"type": "text", "text": prompt_text})
                prompt_items.append(dict(audio_block))
                if prompt_tail_text:
                    prompt_items.append({"type": "text", "text": prompt_tail_text})
            else:
                prompt_items = [{"type": "text", "text": prompt_text}]

            audio_prompt_dispatched = False

            def _on_first_write() -> None:
                nonlocal audio_prompt_dispatched
                audio_prompt_dispatched = True
                if on_prompt_dispatch is not None:
                    on_prompt_dispatch()

            chan.active_prompt_sid = sid
            try:
                prompt_res = _unwrap_rpc(
                    chan.rpc_call(
                        "session/prompt",
                        {"sessionId": sid, "prompt": prompt_items},
                        on_first_write=_on_first_write,
                    ),
                    "session/prompt",
                )
            finally:
                chan.active_prompt_sid = None
                if audio_block is not None and audio_prompt_dispatched:
                    if not _clean_uploaded_audio_files(worker.iso_root, sid):
                        emergency_kill = True
                        if media_cleanup_failed_out is not None and media_cleanup_failed_out:
                            media_cleanup_failed_out[0] = True
            chan.check_tools_and_denial()

            stop_reason = prompt_res.get("stopReason")
            streamed = "".join(chan.text_chunks)
            raw_res_resp = prompt_res.get("response") if isinstance(prompt_res.get("response"), str) else ""
            # Validate BOTH streamed text and final result.response before selecting output
            # so a non-empty stream prefix can never mask an explicit policy/filter notice.
            _agy_check_filter_and_refusal(
                [streamed, raw_res_resp],
                stop_reason=stop_reason,
                edata=prompt_res,
            )
            out_text = streamed.strip() or raw_res_resp.strip()
            if stop_reason not in ("end_turn", None):
                s_low = str(stop_reason).strip().lower()
                if s_low in _AGY_KNOWN_ERROR_STOPS:
                    stop_src = "upstream_cancelled" if s_low == "cancelled" else s_low
                    raise _AgyRpcError(f"agy stopReason={s_low}", source=stop_src)
                raise _AgyRpcError("agy ACP unexpected stopReason", source="status")

            if not out_text and not allow_empty_output:
                raise _AgyRpcError("agy returned an empty answer", source="empty")
            usage = _agy_convert_usage(prompt_res.get("usage"))
            if thought_stats_out is not None and len(thought_stats_out) >= 2:
                thought_stats_out[0] = chan.thought_chunks
                thought_stats_out[1] = chan.thought_chars
            if worker_out is not None and worker_out:
                worker_out[0] = worker
            turn_ok = True
            return out_text, sid, resolved_model, usage, init_ms
        finally:
            if cancel_token is not None and abort_hook_id:
                cancel_token.unregister_abort(abort_hook_id)
            eff_emergency = emergency_kill or (chan is not None and chan.emergency_kill)
            ephemeral_dead = True
            if worker is not None:
                if not use_reusable:
                    ephemeral_dead = _stop_worker_and_check_dead(
                        worker, fast=(not turn_ok) or eff_emergency or _is_aborted()
                    )
                elif not turn_ok or eff_emergency or _is_aborted():
                    self._discard_worker(worker, fast=True)
                else:
                    worker.last_active_mono = float(self.clock_fn())
                    worker.last_active_wall = float(self.wall_clock_fn())
            if ephemeral_iso is not None:
                if ephemeral_dead:
                    _destroy_iso_dir(ephemeral_iso[0], ephemeral_iso[1], context="probe cleanup")
                else:
                    try:
                        _os_compat.detach_file_lock_keep_child_flock(ephemeral_iso[1])
                    except OSError:
                        pass

    def prepare_session(self, session_key: str = "") -> None:
        """Asynchronously prewarm ``agy acp`` worker + read-only backend boot (``initialize`` + ``session/list``)."""
        if self._closed or self._idle_ttl_sec <= 0:
            return
        with self._state_lock:
            if (
                self._closed
                or self._prewarm_active > 0
                or self._worker_busy
                or (
                    self._worker is not None
                    and self._worker.is_alive()
                    and not self._is_worker_stale(self._worker)
                )
            ):
                return
            self._prewarm_active += 1
        th = threading.Thread(target=self._run_prewarm, name="avi-agy-prewarm", daemon=True)
        with self._state_lock:
            if self._closed:
                self._prewarm_active = max(0, self._prewarm_active - 1)
                return
            self._prewarm_threads.add(th)
        try:
            th.start()
        except Exception:
            with self._state_lock:
                self._prewarm_threads.discard(th)
                self._prewarm_active = max(0, self._prewarm_active - 1)

    def _run_prewarm(self) -> None:
        worker_lock_acquired = False
        worker_busy_marked = False
        keep_worker = False
        try:
            if self._closed or self._idle_ttl_sec <= 0:
                return
            agy_bin, _ = inspect_agy_bin(self.env)
            if not agy_bin or self._closed:
                return
            if not self._worker_lock.acquire(blocking=False):
                return
            worker_lock_acquired = True
            with self._state_lock:
                if (
                    self._closed
                    or self._idle_ttl_sec <= 0
                    or (
                    self._worker is not None
                    and self._worker.is_alive()
                    and not self._is_worker_stale(self._worker)
                )
                ):
                    return
                self._cancel_idle_timer_locked()
                self._worker_busy = True
                self._worker_is_prewarm = True
                worker_busy_marked = True
            workdir = self._ensure_agent_workdir()
            cfg_tmo = self.cfg.asr.timeout_sec if self._audio_mode else self.cfg.refiner.timeout_sec
            prewarm_timeout = min(15.0, max(5.0, float(cfg_tmo)))
            self._run_acp_session(
                agy_bin=agy_bin,
                workdir=workdir,
                timeout_sec=prewarm_timeout,
                prompt_text=None,
                reuse_worker=True,
                warm_backend=True,
                require_audio=self._audio_mode,
            )
            keep_worker = not self._closed and self._idle_ttl_sec > 0
        except Exception:
            pass
        finally:
            try:
                if worker_busy_marked:
                    self._release_busy_worker(keep_worker=keep_worker, clear_prewarm=True)
            finally:
                if worker_lock_acquired:
                    self._worker_lock.release()
                with self._state_lock:
                    self._prewarm_active = max(0, self._prewarm_active - 1)
                    self._prewarm_threads.discard(threading.current_thread())

    def probe_ping(
        self,
        *,
        timeout_sec: float = 30.0,
        cancel_token: CancelToken | None = None,
        allow_inference: bool = False,
    ) -> tuple[str, int, str]:
        """Probe ``agy acp`` (``initialize`` only when ``allow_inference=False``, or minimal live inference turn)."""
        t0 = self.clock_fn()
        agy_bin, explicit_err = inspect_agy_bin(self.env)
        if not agy_bin:
            if explicit_err:
                safe = redact_secrets(
                    f"agy unsafe CLI entry (AGY_BIN: {explicit_err})", self.env, cfg=self.cfg
                )[:160]
                return "FAIL", 0, f"FAIL ({safe})"
            return "FAIL", 0, "FAIL (agy CLI not found in PATH)"
        requested_model = (
            self.cfg.asr.effective_model("agy")
            if self._audio_mode
            else self.cfg.refiner.effective_model("agy")
        )
        if self._audio_mode and not is_allowed_agy_audio_model(self.cfg.asr.model):
            ms = _ms(t0, self.clock_fn)
            safe = redact_secrets(
                f"unsupported agy audio model {self.cfg.asr.model.strip()!r} "
                "(only Gemini models are allowed; Claude and Orchestrator models are rejected)",
                self.env,
                cfg=self.cfg,
            )[:160]
            return "FAIL", ms, f"FAIL ({ms}ms: {safe})"
        timeout_s = max(0.05, float(timeout_sec))
        deadline = t0 + timeout_s
        eff_cancelled = _combine_cancel_check(None, cancel_token)

        def _is_aborted() -> bool:
            return self._closed or (eff_cancelled is not None and eff_cancelled())

        lock_err = _agy_acquire_lock_until(
            self._worker_lock, deadline, self.clock_fn, _is_aborted
        )
        if lock_err == "cancelled":
            ms = _ms(t0, self.clock_fn)
            if cancel_token is not None and cancel_token.reason == "timeout":
                kind_lbl = "live inference probe" if allow_inference else "ACP handshake"
                return "FAIL", ms, f"FAIL ({ms}ms: agy {kind_lbl} timed out after {float(timeout_sec):.1f}s)"
            return "FAIL", ms, f"FAIL ({ms}ms: agy request cancelled)"
        if lock_err == "timeout":
            ms = _ms(t0, self.clock_fn)
            kind_lbl = "live inference probe" if allow_inference else "ACP handshake"
            return "FAIL", ms, f"FAIL ({ms}ms: agy {kind_lbl} timed out after {float(timeout_sec):.1f}s)"

        try:
            workdir = self._ensure_agent_workdir()
            rem_timeout = max(0.01, deadline - self.clock_fn())
            if self._audio_mode:
                validate_effort_value(self.cfg.asr.effort, "asr.effort", allow_empty=True)
                model_explicit = self.cfg.asr.has_explicit_model("agy")
                requested_effort = self.cfg.asr.effective_effort("agy")
                effort_explicit = self.cfg.asr.has_explicit_effort("agy")
                _, _, resolved_model, _, _ = self._run_acp_session(
                    agy_bin=agy_bin,
                    workdir=workdir,
                    timeout_sec=rem_timeout,
                    prompt_text=None,
                    requested_model=requested_model,
                    model_explicit=model_explicit,
                    requested_effort=requested_effort,
                    effort_explicit=effort_explicit,
                    reuse_worker=False,
                    track_loaded_session=False,
                    require_audio=True,
                    use_audio_model_matcher=True,
                    probe_session_only=True,
                    cancel_token=cancel_token,
                )
                ms = _ms(t0, self.clock_fn)
                shown_model = _agy_safe_model_label(
                    resolved_model or requested_model, self.env, self.cfg
                )
                return (
                    "OK",
                    ms,
                    f"OK ({ms}ms, ACP audio capability & auth verified: "
                    f"model={shown_model}/{requested_effort}; inference not verified)",
                )
            if not allow_inference:
                _, _, _, _, _ = self._run_acp_session(
                    agy_bin=agy_bin,
                    workdir=workdir,
                    timeout_sec=rem_timeout,
                    prompt_text=None,
                    reuse_worker=False,
                    cancel_token=cancel_token,
                )
                ms = _ms(t0, self.clock_fn)
                return (
                    "OK",
                    ms,
                    f"OK ({ms}ms, ACP initialize handshake; model access not verified — omit --no-infer to run live inference check)",
                )
            validate_effort_value(self.cfg.refiner.effort, "refiner.effort", allow_empty=True)
            model_explicit = self.cfg.refiner.has_explicit_model("agy")
            requested_effort = self.cfg.refiner.effective_effort("agy")
            effort_explicit = self.cfg.refiner.has_explicit_effort("agy")
            _, _, resolved_model, _, _ = self._run_acp_session(
                agy_bin=agy_bin,
                workdir=workdir,
                timeout_sec=rem_timeout,
                prompt_text=f"{_AGY_PROMPT_PREFIX}Reply OK",
                requested_model=requested_model,
                model_explicit=model_explicit,
                requested_effort=requested_effort,
                effort_explicit=effort_explicit,
                reuse_worker=False,
                track_loaded_session=False,
                cancel_token=cancel_token,
            )
            ms = _ms(t0, self.clock_fn)
            shown_model = _agy_safe_model_label(
                resolved_model or requested_model, self.env, self.cfg
            )
            return "OK", ms, f"OK ({ms}ms, live inference verified: model={shown_model})"
        except _AgyRpcError as exc:
            ms = _ms(t0, self.clock_fn)
            if exc.source == "hard_timeout" or (
                exc.source == "cancelled"
                and cancel_token is not None
                and cancel_token.reason == "timeout"
            ):
                kind_lbl = "live inference probe" if allow_inference else "ACP handshake"
                return "FAIL", ms, f"FAIL ({ms}ms: agy {kind_lbl} timed out after {float(timeout_sec):.1f}s)"
            safe = redact_secrets(str(exc), self.env, cfg=self.cfg)[:160]
            return "FAIL", ms, f"FAIL ({ms}ms: {safe})"
        except Exception as exc:
            ms = _ms(t0, self.clock_fn)
            safe = redact_secrets(str(exc), self.env, cfg=self.cfg)[:160]
            return "FAIL", ms, f"FAIL ({ms}ms: {safe})"
        finally:
            self._worker_lock.release()

    def refine(
        self,
        asr_input: AsrResult | str,
        *,
        session_key: str = "",
        tracker: SessionTracker | None = None,
        fallback_context: str = "",
        is_cancelled: Callable[[], bool] | None = None,
        cancel_token: CancelToken | None = None,
        mode: str = "agent",
        workspace_cwd: str = "",
        vocabulary_hints: str = "",
        unbound_prior_chunk: str = "",
        tail_vocabulary: str = "",
        recalled_vocabulary: str = "",
        general_history: Sequence[str] = (),
        general_history_eviction_epoch: int = 0,
        recent_utterances: Sequence[RecentUtterance] = (),
        allow_fast: bool = True,
    ) -> RefinerResult:
        _ = allow_fast
        requested_model = self.cfg.refiner.effective_model("agy")
        validate_effort_value(self.cfg.refiner.effort, "refiner.effort", allow_empty=True)
        requested_effort = self.cfg.refiner.effective_effort("agy")
        clean_draft, single_hop = _unpack(asr_input)
        if not clean_draft or (single_hop and not self.cfg.refiner.force_on_single_hop):
            return NoopRefiner().refine(asr_input, mode=mode)
        t0 = self.clock_fn()
        if c_kind := _cancel_fallback_kind(cancel_token, is_cancelled):
            return _fallback_result(clean_draft, self.provider_name, requested_model, t0, self.clock_fn, c_kind)

        agy_bin, explicit_err = inspect_agy_bin(self.env)
        if not agy_bin:
            if explicit_err:
                unsafe_reason = redact_secrets(
                    f"agy unsafe CLI entry (AGY_BIN: {explicit_err})", self.env, cfg=self.cfg
                )
                return _fallback_result(
                    clean_draft,
                    self.provider_name,
                    requested_model,
                    t0,
                    self.clock_fn,
                    "asr_draft",
                    unsafe_reason,
                )
            return _fallback_result(
                clean_draft,
                self.provider_name,
                requested_model,
                t0,
                self.clock_fn,
                "asr_draft",
                "agy CLI not found in PATH (install Antigravity CLI or set AGY_BIN)",
            )

        turn = prepare_refiner_turn(
            self.cfg, clean_draft, session_key=session_key, tracker=tracker,
            fallback_context=fallback_context, mode=mode, workspace_cwd=workspace_cwd,
            vocabulary_hints=vocabulary_hints, unbound_prior_chunk=unbound_prior_chunk,
            tail_vocabulary=tail_vocabulary, recalled_vocabulary=recalled_vocabulary,
            general_history=general_history, recent_utterances=recent_utterances,
        )
        eff_mode, inline_enabled, inline_suffix = turn.mode, turn.inline_enabled, turn.inline_suffix
        grounding_recent, context_blocks, final_block = turn.grounding_recent, turn.context_blocks, turn.final_block
        ctx_chunks, ctx_chars = turn.context_chunks, turn.context_chars
        has_input_vocab, has_personal_history, sys_prompt = (
            turn.has_input_vocab, turn.has_personal_history, turn.system_prompt,
        )

        try:
            workdir = self._ensure_agent_workdir()
        except Exception as exc:
            warn = redact_secrets(str(exc), self.env, cfg=self.cfg)
            return _fallback_result(
                clean_draft,
                self.provider_name,
                requested_model,
                t0,
                self.clock_fn,
                "asr_draft",
                warn,
                context_chars=ctx_chars,
                context_chunks=ctx_chunks,
                used_prior_session=False,
            )
        want_fidelity_reminder = _agy_should_use_fidelity_reminder(eff_mode, clean_draft, ctx_chars)
        standard_reminder = (
            REFINER_TASK_REMINDER_INLINE if inline_enabled else REFINER_TASK_REMINDER
        )
        fidelity_reminder = (
            AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER_INLINE
            if inline_enabled
            else AGY_AGENT_HIGH_FIDELITY_TASK_REMINDER
        )
        prompt_hash = hashlib.sha256(sys_prompt.encode("utf-8")).hexdigest()[:16]
        model_explicit = self.cfg.refiner.has_explicit_model("agy")
        effort_explicit = self.cfg.refiner.has_explicit_effort("agy")
        effort_key = f"{requested_effort}:{'1' if effort_explicit else '0'}"
        norm_session_key = session_key.strip()
        gh_cfg = self.cfg.refiner.general_history
        is_general_global_thread = (
            eff_mode == "general"
            and bool(gh_cfg.enabled)
            and (gh_cfg.scope or "global").strip().lower() == "global"
            and has_personal_history
        )
        cfg_max_turns = max(0, int(self.cfg.refiner.session_max_turns))
        if is_general_global_thread:
            max_turns = (
                min(cfg_max_turns, _AGY_GENERAL_HISTORY_MAX_TURNS)
                if cfg_max_turns > 0
                else _AGY_GENERAL_HISTORY_MAX_TURNS
            )
            # Contract: ACP conversation is an attempt log while GeneralHistoryStore is the
            # committed log. Deltas are computed purely from sent_blocks with no cross-thread
            # invalidation callbacks; un-admitted turns naturally produce an empty warm delta,
            # while 40K whole-chunk eviction mismatches sent_blocks and triggers cold rebuild.
            thread_state: _AgyThreadState | None = self._get_thread_state(
                (_AGY_GENERAL_GLOBAL_THREAD_KEY, "general")
            )
        elif norm_session_key and eff_mode != "general":
            max_turns = cfg_max_turns
            thread_state = self._get_thread_state((norm_session_key, eff_mode))
        else:
            max_turns = cfg_max_turns
            thread_state = None

        tsec = effective_refiner_timeout_sec(self.cfg.refiner.timeout_sec, len(clean_draft))
        overall_deadline = t0 + tsec
        eff_cancelled = _combine_cancel_check(is_cancelled, cancel_token)
        resolved_model_box = [requested_model]
        secrets: tuple[str, ...] = tuple(self.creds.all_secret_values())
        pacer_key = make_rate_pacer_key("agy", f"local://{agy_bin}", "")

        def _is_aborted() -> bool:
            return self._closed or (eff_cancelled is not None and eff_cancelled())

        def _lock_wait_fallback(kind: str, label: str, *, lock_wait_ms: int = 0) -> RefinerResult:
            if kind == "cancelled":
                c_kind = _cancel_fallback_kind(cancel_token, is_cancelled) or "cancelled"
                return _fallback_result(
                    clean_draft,
                    self.provider_name,
                    requested_model,
                    t0,
                    self.clock_fn,
                    c_kind,
                    context_chars=ctx_chars,
                    context_chunks=ctx_chunks,
                    used_prior_session=False,
                    lock_wait_ms=lock_wait_ms,
                )
            return _fallback_result(
                clean_draft,
                self.provider_name,
                requested_model,
                t0,
                self.clock_fn,
                "asr_draft",
                f"agy refiner timed out waiting for {label} (budget={tsec:.2f}s)",
                context_chars=ctx_chars,
                context_chunks=ctx_chunks,
                used_prior_session=False,
                lock_wait_ms=lock_wait_ms,
            )

        lock_wait_ms = 0
        if thread_state is not None:
            t_slock0 = self.clock_fn()
            lock_err = _agy_acquire_lock_until(
                thread_state.lock, overall_deadline, self.clock_fn, _is_aborted
            )
            lock_wait_ms += _ms(t_slock0, self.clock_fn)
            if lock_err:
                return _lock_wait_fallback(lock_err, "session lock", lock_wait_ms=lock_wait_ms)

        worker_lock_acquired = False
        worker_busy_marked = False
        keep_worker = False
        acp_touched_box: list[bool] = [False]
        local_payload_reject_box: list[bool] = [False]
        pending_thread_commit: list[tuple[str, int, bool, bool]] = []
        retired_in_turn: list[str] = []
        last_turn_sid_box: list[str] = [""]
        effective_used_prior_box: list[bool] = [False]
        effective_recent_box: list[tuple[RecentUtterance, ...]] = [grounding_recent]
        thought_stats_box: list[int] = [0, 0]
        session_init_sec_box: list[float] = [0.0]
        try:
            t_wlock0 = self.clock_fn()
            lock_err = _agy_acquire_lock_until(
                self._worker_lock, overall_deadline, self.clock_fn, _is_aborted
            )
            lock_wait_ms += _ms(t_wlock0, self.clock_fn)
            if lock_err:
                return _lock_wait_fallback(lock_err, "worker lock", lock_wait_ms=lock_wait_ms)
            worker_lock_acquired = True

            with self._state_lock:
                self._cancel_idle_timer_locked()
                if self._closed:
                    return _lock_wait_fallback("cancelled", "worker lock", lock_wait_ms=lock_wait_ms)
                self._worker_busy = True
                worker_busy_marked = True

            def _attempt(
                req_timeout: float, _wall_dl: float | None, _is_first: bool
            ) -> tuple[str, _TokenUsageTuple, int]:
                pending_thread_commit.clear()
                last_turn_sid_box[0] = ""
                local_payload_reject_box[0] = False
                effective_used_prior_box[0] = False
                effective_recent_box[0] = grounding_recent
                thought_stats_box[0] = 0
                thought_stats_box[1] = 0
                attempt_deadline = min(overall_deadline, self.clock_fn() + req_timeout)
                resume_cid = ""
                prev_turns = 0
                prev_has_prior = False
                prev_sys_prompt_appended = False
                delta_blocks: list[str] = []
                thread_cleared = False

                def _clear_thread_state() -> None:
                    nonlocal thread_cleared
                    # Clear right before dispatching session/prompt (or on explicit conversation expiry)
                    # so pre-dispatch transient init/spawn errors preserve a still-valid CID, while any
                    # post-dispatch timeout/cancel/EOF/echo failure never leaves a dirty thread behind.
                    if thread_state is not None and not thread_cleared:
                        thread_cleared = True
                        old_cid = thread_state.reset()
                        if old_cid and old_cid not in retired_in_turn:
                            retired_in_turn.append(old_cid)

                # Reap any exited, stale, or clock-drifted worker BEFORE computing resume_cid/delta
                # so cold cleanup clears self._threads prior to prompt construction.
                live_worker = self._reap_unusable_worker_locked(agy_bin=agy_bin, workdir=workdir)
                if thread_state is not None:
                    if (
                        bool(thread_state.conversation_id)
                        and live_worker is not None
                        and thread_state.system_prompt_appended
                        != live_worker.supports_system_prompt_append
                    ):
                        logger.info(
                            "agy worker systemPrompt.append capability changed (%s -> %s); clearing thread for cold rebuild",
                            thread_state.system_prompt_appended,
                            live_worker.supports_system_prompt_append,
                        )
                        _clear_thread_state()

                    can_resume_meta = (
                        bool(thread_state.conversation_id)
                        and (max_turns == 0 or thread_state.turn_count < max_turns)
                        and thread_state.model == requested_model
                        and thread_state.effort == effort_key
                        and thread_state.prompt_hash == prompt_hash
                        and (
                            not is_general_global_thread
                            or thread_state.eviction_epoch == general_history_eviction_epoch
                        )
                    )
                    if can_resume_meta:
                        ctx_ok, computed_delta = _compute_agy_context_delta(
                            thread_state.sent_blocks, context_blocks
                        )
                        if ctx_ok:
                            resume_cid = thread_state.conversation_id
                            prev_turns = thread_state.turn_count
                            prev_has_prior = thread_state.has_prior
                            prev_sys_prompt_appended = thread_state.system_prompt_appended
                            delta_blocks = computed_delta

                def _remaining_or_timeout() -> float:
                    rem = attempt_deadline - self.clock_fn()
                    if rem <= 0:
                        raise _AgyRpcError(
                            f"agy did not finish within {tsec:.1f}s", source="hard_timeout"
                        )
                    return rem

                wall_attempt_dl = attempt_deadline if self.clock_fn is time.monotonic else None
                track_sess = thread_state is not None

                def _run_cold_turn() -> tuple[str, str, str, _TokenUsageTuple, int, bool, bool, bool]:
                    static_trimmed_box = [False]
                    full_prompt, kept_vocab, kept_prior, trimmed = _agy_fit_full_prompt(
                        sys_prompt,
                        context_blocks,
                        final_block,
                        clean_draft,
                        max_bytes=_AGY_MAX_PROMPT_BYTES,
                        recalled_vocabulary=recalled_vocabulary,
                        task_reminder=standard_reminder,
                        inline_hotwords_suffix=inline_suffix,
                        static_trimmed_out=static_trimmed_box,
                    )
                    static_trimmed = static_trimmed_box[0]
                    effective_recent_box[0] = (
                        grounding_recent
                        if (not inline_suffix or full_prompt.endswith(inline_suffix))
                        else ()
                    )
                    if trimmed:
                        logger.info(
                            "agy cold prompt trimmed to %d UTF-8 bytes (kept_vocab=%s, kept_prior=%s, static_trimmed=%s)",
                            len(full_prompt.encode("utf-8")),
                            kept_vocab,
                            kept_prior,
                            static_trimmed,
                        )
                    can_commit = ((not has_input_vocab) or kept_vocab) and not (
                        is_general_global_thread and static_trimmed
                    )
                    rem_timeout = _remaining_or_timeout()
                    acp_touched_box[0] = True
                    sys_appended_box = [False]
                    out_t, new_sid, new_mod, new_usage, new_init_ms = self._run_acp_session(
                        agy_bin=agy_bin,
                        workdir=workdir,
                        timeout_sec=rem_timeout,
                        deadline=wall_attempt_dl,
                        prompt_text=full_prompt,
                        requested_model=requested_model,
                        model_explicit=model_explicit,
                        requested_effort=requested_effort,
                        effort_explicit=effort_explicit,
                        conversation_id="",
                        is_cancelled=is_cancelled,
                        cancel_token=cancel_token,
                        track_loaded_session=track_sess and can_commit,
                        thought_stats_out=thought_stats_box,
                        on_prompt_dispatch=_clear_thread_state,
                        system_prompt_append=sys_prompt,
                        cold_task_reminder=(
                            fidelity_reminder if want_fidelity_reminder else ""
                        ),
                        sys_prompt_appended_out=sys_appended_box,
                        resolved_model_out=resolved_model_box,
                        session_init_sec_out=session_init_sec_box,
                    )
                    _clear_thread_state()
                    return (
                        out_t,
                        new_sid,
                        new_mod,
                        new_usage,
                        new_init_ms,
                        kept_prior,
                        can_commit,
                        sys_appended_box[0],
                    )

                try:
                    run_cold = not resume_cid
                    resumed = False
                    turn_has_prior = False
                    can_commit_sid = True
                    turn_sys_prompt_appended = False
                    if resume_cid:
                        warm_reminder = (
                            fidelity_reminder
                            if (want_fidelity_reminder and prev_sys_prompt_appended)
                            else standard_reminder
                        )
                        hot_candidates = _agy_final_block_candidates(
                            final_block,
                            clean_draft,
                            recalled_vocabulary=recalled_vocabulary,
                            task_reminder=warm_reminder,
                            inline_hotwords_suffix=inline_suffix,
                        )
                        if (
                            len(f"{_AGY_PROMPT_PREFIX}{hot_candidates[-1]}".encode("utf-8"))
                            > _AGY_MAX_PROMPT_BYTES
                        ):
                            raise _AgyRpcError(
                                f"agy payload_too_large: required prompt exceeds {_AGY_MAX_PROMPT_BYTES} UTF-8 bytes",
                                source="payload_too_large",
                            )
                        resume_prompt = ""
                        resume_bytes = 0
                        for cand_final in hot_candidates:
                            cand_prompt = f"{_AGY_PROMPT_PREFIX}" + "\n\n".join(
                                (*delta_blocks, cand_final)
                            )
                            cand_bytes = len(cand_prompt.encode("utf-8"))
                            resume_bytes = cand_bytes
                            if cand_bytes <= _AGY_MAX_PROMPT_BYTES:
                                resume_prompt = cand_prompt
                                break
                        if not resume_prompt:
                            logger.info(
                                "agy hot delta prompt (%d bytes) exceeds %d-byte limit; rebuilding cold session",
                                resume_bytes,
                                _AGY_MAX_PROMPT_BYTES,
                            )
                            run_cold = True
                        else:
                            try:
                                effective_recent_box[0] = (
                                    grounding_recent
                                    if (not inline_suffix or resume_prompt.endswith(inline_suffix))
                                    else ()
                                )
                                rem_timeout = _remaining_or_timeout()
                                acp_touched_box[0] = True
                                out_txt, sid, res_mod, usage, init_ms = self._run_acp_session(
                                    agy_bin=agy_bin,
                                    workdir=workdir,
                                    timeout_sec=rem_timeout,
                                    deadline=wall_attempt_dl,
                                    prompt_text=resume_prompt,
                                    requested_model=requested_model,
                                    model_explicit=model_explicit,
                                    requested_effort=requested_effort,
                                    effort_explicit=effort_explicit,
                                    conversation_id=resume_cid,
                                    is_cancelled=is_cancelled,
                                    cancel_token=cancel_token,
                                    track_loaded_session=track_sess,
                                    thought_stats_out=thought_stats_box,
                                    on_prompt_dispatch=_clear_thread_state,
                                    expected_sys_prompt_appended=prev_sys_prompt_appended,
                                    resolved_model_out=resolved_model_box,
                                    session_init_sec_out=session_init_sec_box,
                                )
                                _clear_thread_state()
                                resumed = True
                                turn_has_prior = prev_has_prior or any(
                                    b.startswith("<prior_session_reference") for b in delta_blocks
                                )
                                can_commit_sid = True
                                turn_sys_prompt_appended = prev_sys_prompt_appended
                            except _AgyRpcError as exc:
                                if exc.source in ("filtered", "refusal"):
                                    _clear_thread_state()
                                    raise
                                if exc.source != "conversation":
                                    raise
                                logger.info(
                                    "agy session/resume rejected (source=conversation); falling back to cold session"
                                )
                                _clear_thread_state()
                                thought_stats_box[0] = 0
                                thought_stats_box[1] = 0
                                run_cold = True

                    if run_cold:
                        (
                            out_txt,
                            sid,
                            res_mod,
                            usage,
                            init_ms,
                            turn_has_prior,
                            can_commit_sid,
                            turn_sys_prompt_appended,
                        ) = _run_cold_turn()
                        resumed = False
                except _AgyRpcError as exc:
                    if exc.source in ("filtered", "refusal"):
                        _clear_thread_state()
                    if exc.source == "payload_too_large" and not acp_touched_box[0]:
                        local_payload_reject_box[0] = True
                    rkind = "never" if exc.source in _AGY_NON_RETRYABLE_SOURCES else "transient"
                    raise _RefinerAttemptError(str(exc), retry_kind=rkind, error_code=exc.source) from None

                effective_used_prior_box[0] = turn_has_prior
                if sid:
                    last_turn_sid_box[0] = sid
                if can_commit_sid:
                    pending_thread_commit.append(
                        (
                            sid,
                            (prev_turns + 1) if resumed else 1,
                            turn_has_prior,
                            turn_sys_prompt_appended,
                        )
                    )
                if res_mod:
                    resolved_model_box[0] = res_mod
                return out_txt, usage, init_ms

            res = _run_refiner_retry_loop(
                cfg=self.cfg,
                env=self.env,
                provider_name=self.provider_name,
                model=requested_model,
                model_fn=lambda: resolved_model_box[0],
                clean_draft=clean_draft,
                t0=t0,
                tsec=tsec,
                clock_fn=self.clock_fn,
                sleep_fn=self.sleep_fn,
                rand_fn=self.rand_fn,
                is_cancelled=is_cancelled,
                pacer_key_fn=lambda: pacer_key,
                secrets_fn=lambda: secrets,
                attempt_fn=_attempt,
                context_chars=ctx_chars,
                context_chunks=ctx_chunks,
                used_prior_session=False,
                cancel_token=cancel_token,
                thought_stats_fn=lambda: (thought_stats_box[0], thought_stats_box[1]),
                has_vocabulary_hints=turn.has_vocabulary_hints,
                has_personal_history=has_personal_history,
                inline_hotwords_recent_utterances=grounding_recent,
                inline_hotwords_recent_fn=lambda: effective_recent_box[0],
            )
            session_init_ms = max(0, int(round(session_init_sec_box[0] * 1000)))
            if not res.used_fallback:
                res = replace(
                    res,
                    used_prior_session=effective_used_prior_box[0],
                    lock_wait_ms=lock_wait_ms,
                    session_init_ms=session_init_ms,
                )
            elif lock_wait_ms > 0 or session_init_ms > 0:
                res = replace(
                    res,
                    lock_wait_ms=lock_wait_ms,
                    session_init_ms=session_init_ms,
                )
            succeeded = (
                not res.used_fallback
                and not res.draft_backfilled
                and not self._closed
                and not (eff_cancelled is not None and eff_cancelled())
                and self.clock_fn() <= overall_deadline + 1e-9
            )
            committed_sid = ""
            if succeeded:
                keep_worker = self._idle_ttl_sec > 0
                if thread_state is not None and pending_thread_commit:
                    (
                        committed_sid,
                        committed_turns,
                        committed_has_prior,
                        committed_sys_appended,
                    ) = pending_thread_commit[-1]
                    thread_state.conversation_id = committed_sid
                    thread_state.turn_count = committed_turns
                    thread_state.sent_blocks = tuple(context_blocks)
                    thread_state.model = requested_model
                    thread_state.effort = effort_key
                    thread_state.prompt_hash = prompt_hash
                    thread_state.has_prior = committed_has_prior
                    thread_state.eviction_epoch = (
                        general_history_eviction_epoch if is_general_global_thread else 0
                    )
                    thread_state.system_prompt_appended = committed_sys_appended
                for old_cid in retired_in_turn:
                    if old_cid and old_cid != committed_sid:
                        self._queue_retired_sid(old_cid)
                turn_sid = last_turn_sid_box[0]
                if turn_sid and turn_sid != committed_sid:
                    self._queue_retired_sid(turn_sid)
                if keep_worker:
                    with self._threads_lock:
                        has_retired = bool(self._retired_sids)
                    if has_retired:
                        if not self._drain_retired_after_turn(
                            overall_deadline=overall_deadline, is_aborted=_is_aborted
                        ):
                            keep_worker = False
                        res = replace(res, latency_ms=max(res.latency_ms, _ms(t0, self.clock_fn)))
            elif local_payload_reject_box[0] and not acp_touched_box[0] and not self._closed:
                # Pure-local budget rejection never touched ACP; keep a live healthy shared worker,
                # while letting an already-exited idle worker take the normal teardown path.
                with self._state_lock:
                    worker_alive = self._worker is not None and self._worker.is_alive()
                keep_worker = self._idle_ttl_sec > 0 and worker_alive
            return res
        finally:
            try:
                if worker_busy_marked:
                    self._release_busy_worker(keep_worker=keep_worker)
            finally:
                if worker_lock_acquired:
                    self._worker_lock.release()
                if thread_state is not None:
                    thread_state.lock.release()

    def _evict_secret_sid_on_live_worker(
        self,
        live_w: _AgyWorker,
        sid: str,
        *,
        deadline: float | None = None,
        is_aborted: Callable[[], bool] | None = None,
    ) -> bool:
        """Close and hot-clean a secret-bearing session on ``live_w``; discard worker if unconfirmed."""
        if not live_w.is_alive():
            return False
        iso_app_dir = self._get_iso_app_dir()
        closed_ok, _retire = self._close_session_on_worker(
            live_w, sid, deadline=deadline, is_aborted=is_aborted
        )
        if closed_ok and iso_app_dir is not None:
            live_w.loaded_sessions.pop(sid, None)
            skipped = _hot_clean_session_files(iso_app_dir, sid)
            if skipped == 0:
                return True
            with self._state_lock:
                self._hot_clean_skipped_errors += skipped
        self._discard_worker(live_w, fast=True)
        return False

    def _resolve_audio_thread_key(
        self,
        *,
        eff_mode: str,
        session_key: str,
        general_app_bucket: str,
        origin_drifted: bool,
        isolate_session: bool,
    ) -> tuple[str, str] | None:
        """Resolve isolated ``:audio`` thread-pool key (returns ``None`` when stateless)."""
        if isolate_session:
            return None
        if eff_mode == "general":
            gh_cfg = self.cfg.refiner.general_history
            if not gh_cfg.enabled or origin_drifted:
                return None
            scope = (gh_cfg.scope or "global").strip().lower()
            if scope == "global":
                return (_AGY_GENERAL_AUDIO_GLOBAL_KEY, "general:audio")
            if scope == "app":
                bucket = (general_app_bucket or "").strip()
                return (
                    (f"{_AGY_GENERAL_AUDIO_APP_PREFIX}{bucket}", "general:audio")
                    if bucket
                    else None
                )
            return None
        norm_skey = (session_key or "").strip()
        return (norm_skey, f"{eff_mode}:audio") if norm_skey else None

    def drop_audio_thread(
        self,
        *,
        mode: str = "agent",
        session_key: str = "",
        general_app_bucket: str = "",
        origin_drifted: bool = False,
        isolate_session: bool = False,
    ) -> bool:
        """Evict and immediately close/hot-clean the active ``:audio`` session for the given scope."""
        thread_key = self._resolve_audio_thread_key(
            eff_mode=(mode or "agent").strip().lower() or "agent",
            session_key=session_key,
            general_app_bucket=general_app_bucket,
            origin_drifted=origin_drifted,
            isolate_session=isolate_session,
        )
        if thread_key is None:
            return False
        with self._threads_lock:
            slot = self._threads.pop(thread_key, None)
        if slot is None or not slot.conversation_id:
            return False
        old_sid = slot.reset()
        if self._worker_lock.acquire(timeout=_AGY_HOT_CLEANUP_MAX_SEC):
            try:
                with self._state_lock:
                    live_w = self._worker
                if live_w is not None and live_w.is_alive():
                    self._evict_secret_sid_on_live_worker(live_w, old_sid)
                else:
                    self._queue_retired_sid(old_sid)
            finally:
                self._worker_lock.release()
        else:
            self._queue_retired_sid(old_sid)
        return True

    def transcribe_audio(
        self,
        audio_b64: str,
        *,
        mime_type: str = "audio/mpeg",
        audio_duration_sec: float = 0.0,
        context_blocks: Sequence[str] = (),
        personal_log_blocks: Sequence[str] = (),
        dynamic_tail: str = "",
        mode: str = "agent",
        session_key: str = "",
        general_app_bucket: str = "",
        general_history_eviction_epoch: int = 0,
        origin_drifted: bool = False,
        isolate_session: bool = False,
        allow_fast: bool = False,
        timeout_sec: float | None = None,
        deadline: float | None = None,
        context_chars: int = 0,
        context_chunks: int = 0,
        input_has_prior: bool = False,
        has_vocabulary_hints: bool = False,
        normalize_fn: Callable[[str], str] | None = None,
        is_cancelled: Callable[[], bool] | None = None,
        cancel_token: CancelToken | None = None,
        t0: float | None = None,
    ) -> AsrResult:
        """Single-hop native audio transcription + refinement via local ``agy acp`` (Branch A)."""
        _ = allow_fast
        validate_effort_value(self.cfg.asr.effort, "asr.effort", allow_empty=True)
        requested_model = self.cfg.asr.effective_model("agy")
        model_explicit = self.cfg.asr.has_explicit_model("agy")
        requested_effort = self.cfg.asr.effective_effort("agy")
        effort_explicit = self.cfg.asr.has_explicit_effort("agy")
        start_ts = self.clock_fn() if t0 is None else float(t0)
        eff_cancelled = _combine_cancel_check(is_cancelled, cancel_token)
        secrets_tuple: tuple[str, ...] = tuple(self.creds.all_secret_values())

        def _is_aborted() -> bool:
            return self._closed or (eff_cancelled is not None and eff_cancelled())

        def _empty_asr(
            *,
            latency_ms: int | None = None,
            retries: int = 0,
            retry_reasons: Sequence[str] = (),
            lock_wait_ms: int = 0,
            session_init_ms: int = 0,
        ) -> AsrResult:
            return AsrResult(
                text="",
                provider=self.provider_name,
                model=requested_model,
                latency_ms=_ms(start_ts, self.clock_fn) if latency_ms is None else latency_ms,
                is_single_hop_refined=True,
                retries=retries,
                context_chars=context_chars,
                context_chunks=context_chunks,
                retry_reasons=cap_asr_retry_reasons(retry_reasons),
                lock_wait_ms=lock_wait_ms,
                used_fast=False,
                session_init_ms=max(0, int(session_init_ms)),
            )

        def _audio_err(
            msg: str,
            *,
            retry_kind: str = "never",
            retries_used: int = 0,
            retry_reason: str = "retry_never",
            retry_reasons: Sequence[str] = (),
            request_sent: bool = False,
        ) -> AgyAudioError:
            return AgyAudioError(
                msg,
                env=self.env,
                cfg=self.cfg,
                extra_secrets=secrets_tuple,
                retry_kind=retry_kind,
                retries_used=retries_used,
                retry_reason=retry_reason,
                retry_reasons=retry_reasons,
                request_sent=request_sent,
            )

        if not audio_b64:
            return _empty_asr(latency_ms=0)
        if _is_aborted():
            return _empty_asr()
        if model_explicit and not is_allowed_agy_audio_model(requested_model):
            raise _audio_err(
                f"unsupported agy audio model {requested_model!r} "
                "(only Gemini models are allowed; Claude and Orchestrator models are rejected)",
                retry_kind="never",
            )

        now = self.clock_fn()
        eff_timeout = max(
            0.005, float(self.cfg.asr.timeout_sec if timeout_sec is None else timeout_sec)
        )
        if deadline is not None:
            if now >= deadline:
                raise _audio_err(
                    "agy audio transcribe timed out before request",
                    retry_reason="budget_timeout",
                )
            overall_deadline = min(float(deadline), now + eff_timeout)
        else:
            overall_deadline = now + eff_timeout

        agy_bin, explicit_err = inspect_agy_bin(self.env)
        if not agy_bin:
            if explicit_err:
                raise _audio_err(
                    f"agy unsafe CLI entry (AGY_BIN: {explicit_err})",
                    retry_kind="never",
                )
            raise _audio_err(
                "agy CLI not found in PATH (install Antigravity CLI or set AGY_BIN)",
                retry_kind="never",
            )
        try:
            workdir = self._ensure_agent_workdir()
        except Exception as exc:
            raise _audio_err(f"agy runtime workdir error: {exc}", retry_kind="never") from None

        eff_mode = (mode or "agent").strip().lower() or "agent"
        general_history_allowed = (
            eff_mode == "general"
            and bool(self.cfg.refiner.general_history.enabled)
            and not origin_drifted
            and not isolate_session
        )
        blocks = [str(b) for b in context_blocks if str(b).strip()]
        has_input_vocab = bool(blocks) and _is_vocab_hints_block(blocks[0])
        seed_personal_blocks = (
            [str(b) for b in personal_log_blocks if str(b).strip()]
            if general_history_allowed
            else []
        )
        audio_block: dict[str, Any] = {
            "type": "audio",
            "data": audio_b64,
            "mimeType": (mime_type or "audio/mpeg").strip() or "audio/mpeg",
        }
        sys_prompt = build_single_hop_audio_system_prompt(
            mode=eff_mode,
            extra_instructions=self.cfg.refiner.extra_instructions,
            include_no_tools_note=True,
            include_anti_compression=False,
            has_personal_history=general_history_allowed,
        )
        prompt_hash = hashlib.sha256(sys_prompt.encode("utf-8")).hexdigest()[:16]
        effort_key = f"{requested_effort}:{'1' if effort_explicit else '0'}"
        thread_key = self._resolve_audio_thread_key(
            eff_mode=eff_mode,
            session_key=session_key,
            general_app_bucket=general_app_bucket,
            origin_drifted=origin_drifted,
            isolate_session=isolate_session,
        )
        thread_state = self._get_thread_state(thread_key) if thread_key is not None else None
        audio_reminder = (
            SINGLE_HOP_MULTI_TURN_TASK_REMINDER
            if thread_state is not None
            else SINGLE_HOP_TASK_REMINDER
        )
        dur_s = max(0.0, float(audio_duration_sec))

        lock_wait_ms = 0
        if thread_state is not None:
            t_slock0 = self.clock_fn()
            lock_err = _agy_acquire_lock_until(
                thread_state.lock, overall_deadline, self.clock_fn, _is_aborted
            )
            lock_wait_ms += _ms(t_slock0, self.clock_fn)
            if lock_err == "cancelled":
                return _empty_asr(lock_wait_ms=lock_wait_ms)
            if lock_err:
                raise _audio_err(
                    f"agy audio timed out waiting for session lock (budget={eff_timeout:.2f}s)",
                    retry_reason="budget_timeout",
                )

        worker_lock_acquired = False
        worker_busy_marked = False
        keep_worker = False
        session_init_sec_box: list[float] = [0.0]
        try:
            t_wlock0 = self.clock_fn()
            lock_err = _agy_acquire_lock_until(
                self._worker_lock, overall_deadline, self.clock_fn, _is_aborted
            )
            lock_wait_ms += _ms(t_wlock0, self.clock_fn)
            if lock_err == "cancelled":
                return _empty_asr(lock_wait_ms=lock_wait_ms)
            if lock_err:
                raise _audio_err(
                    f"agy audio timed out waiting for worker lock (budget={eff_timeout:.2f}s)",
                    retry_reason="budget_timeout",
                )
            worker_lock_acquired = True

            with self._state_lock:
                self._cancel_idle_timer_locked()
                if self._closed:
                    return _empty_asr(lock_wait_ms=lock_wait_ms)
                self._worker_busy = True
                worker_busy_marked = True

            max_retries = max(0, int(self.cfg.asr.max_retries))
            attempt_no = 0
            retries_used = 0
            retry_reasons: list[str] = []
            retired_in_turn: list[str] = []
            resolved_model_box = [requested_model]

            while True:
                if _is_aborted():
                    return _empty_asr(
                        retries=retries_used,
                        retry_reasons=retry_reasons,
                        lock_wait_ms=lock_wait_ms,
                        session_init_ms=max(0, int(round(session_init_sec_box[0] * 1000))),
                    )
                rem = overall_deadline - self.clock_fn()
                if rem <= 0:
                    raise _audio_err(
                        f"agy audio did not finish within {eff_timeout:.1f}s",
                        retries_used=retries_used,
                        retry_reason="budget_timeout",
                        retry_reasons=retry_reasons,
                        request_sent=retries_used > 0,
                    )
                attempt_no += 1
                thought_stats_box: list[int] = [0, 0]
                media_cleanup_failed_box: list[bool] = [False]
                turn_worker_box: list[_AgyWorker | None] = [None]
                thread_cleared = False

                def _clear_audio_thread_state() -> None:
                    nonlocal thread_cleared
                    if thread_state is not None and not thread_cleared:
                        thread_cleared = True
                        old_cid = thread_state.reset()
                        if old_cid and old_cid not in retired_in_turn:
                            retired_in_turn.append(old_cid)

                live_worker = self._reap_unusable_worker_locked(agy_bin=agy_bin, workdir=workdir)
                resume_cid = ""
                prev_turns = 0
                prev_audio_sec = 0.0
                prev_has_prior = False
                prev_has_personal = False
                prev_trimmed_chunks = 0
                prev_trimmed_chars = 0
                delta_blocks: list[str] = []
                now_mono = float(self.clock_fn())
                single_turn_over_limit = dur_s > _AGY_AUDIO_MAX_CUMULATIVE_SEC

                if thread_state is not None and thread_state.conversation_id:
                    idle_age = now_mono - thread_state.last_used_mono
                    within_idle_ttl = (
                        thread_state.last_used_mono > 0.0
                        and 0.0 <= idle_age <= _AGY_AUDIO_SESSION_IDLE_TTL_SEC
                    )
                    can_reuse_meta = (
                        live_worker is not None
                        and not single_turn_over_limit
                        and thread_state.turn_count < _AGY_AUDIO_MAX_TURNS
                        and thread_state.audio_sec_total < _AGY_AUDIO_MAX_CUMULATIVE_SEC
                        and (thread_state.audio_sec_total + dur_s)
                        <= _AGY_AUDIO_MAX_CUMULATIVE_SEC + 1e-9
                        and within_idle_ttl
                        and thread_state.model == requested_model
                        and thread_state.effort == effort_key
                        and thread_state.prompt_hash == prompt_hash
                        and (
                            not general_history_allowed
                            or thread_state.eviction_epoch == general_history_eviction_epoch
                        )
                    )
                    if can_reuse_meta:
                        ctx_ok, computed_delta = _compute_agy_context_delta(
                            thread_state.sent_blocks, blocks
                        )
                        if ctx_ok:
                            resume_cid = thread_state.conversation_id
                            prev_turns = thread_state.turn_count
                            prev_audio_sec = thread_state.audio_sec_total
                            prev_has_prior = thread_state.has_prior
                            prev_has_personal = thread_state.has_personal_history
                            prev_trimmed_chunks = thread_state.trimmed_ctx_chunks
                            prev_trimmed_chars = thread_state.trimmed_ctx_chars
                            delta_blocks = computed_delta
                        else:
                            _clear_audio_thread_state()
                    else:
                        _clear_audio_thread_state()

                # When rotating away from a prior session (e.g. cumulative > 600s, idle TTL,
                # or single > 600s clip), close and hot-clean the old session before opening a new one.
                if (
                    not resume_cid
                    and retired_in_turn
                    and live_worker is not None
                    and live_worker.is_alive()
                ):
                    for old_cid in retired_in_turn:
                        self._queue_retired_sid(old_cid)
                    retired_in_turn.clear()
                    self._drain_retired_after_turn(
                        overall_deadline=overall_deadline, is_aborted=_is_aborted
                    )

                wall_attempt_dl = overall_deadline if self.clock_fn is time.monotonic else None
                track_sess = thread_state is not None

                def _run_cold_audio() -> tuple[
                    str, str, str, _TokenUsageTuple, int, bool, bool, bool, int, int
                ]:
                    cold_sent_stats = [0, 0]
                    leading_txt, kept_vocab, kept_prior, trimmed, static_trimmed = (
                        _agy_fit_audio_text_blocks(
                            blocks,
                            seed_personal_blocks,
                            dynamic_tail,
                            audio_reminder,
                            max_bytes=_AGY_MAX_PROMPT_BYTES,
                            sent_stats_out=cold_sent_stats,
                        )
                    )
                    if trimmed:
                        logger.info(
                            "agy cold audio text trimmed to %d UTF-8 bytes "
                            "(kept_vocab=%s, kept_prior=%s, static_trimmed=%s)",
                            len(leading_txt.encode("utf-8")) + len(audio_reminder.encode("utf-8")),
                            kept_vocab,
                            kept_prior,
                            static_trimmed,
                        )
                    can_commit = (
                        ((not has_input_vocab) or kept_vocab)
                        and not (general_history_allowed and static_trimmed)
                        and not single_turn_over_limit
                    )
                    rem_t = overall_deadline - self.clock_fn()
                    if rem_t <= 0:
                        raise _AgyRpcError(
                            f"agy audio did not finish within {eff_timeout:.1f}s",
                            source="hard_timeout",
                        )
                    sys_appended_box = [False]
                    turn_worker_box[0] = None
                    out_t, new_sid, new_mod, new_usage, new_init_ms = self._run_acp_session(
                        agy_bin=agy_bin,
                        workdir=workdir,
                        timeout_sec=rem_t,
                        deadline=wall_attempt_dl,
                        prompt_text=leading_txt,
                        requested_model=requested_model,
                        model_explicit=model_explicit,
                        requested_effort=requested_effort,
                        effort_explicit=effort_explicit,
                        conversation_id="",
                        is_cancelled=is_cancelled,
                        cancel_token=cancel_token,
                        track_loaded_session=track_sess and can_commit,
                        thought_stats_out=thought_stats_box,
                        on_prompt_dispatch=_clear_audio_thread_state,
                        system_prompt_append=sys_prompt,
                        sys_prompt_appended_out=sys_appended_box,
                        resolved_model_out=resolved_model_box,
                        session_init_sec_out=session_init_sec_box,
                        require_audio=True,
                        audio_block=audio_block,
                        prompt_tail_text=audio_reminder,
                        allow_empty_output=True,
                        use_audio_model_matcher=True,
                        media_cleanup_failed_out=media_cleanup_failed_box,
                        worker_out=turn_worker_box,
                    )
                    _clear_audio_thread_state()
                    eff_chunks = (
                        cold_sent_stats[0]
                        if (static_trimmed and (context_chunks > 0 or context_chars > 0))
                        else context_chunks
                    )
                    eff_chars = (
                        cold_sent_stats[1]
                        if (static_trimmed and (context_chunks > 0 or context_chars > 0))
                        else context_chars
                    )
                    return (
                        out_t,
                        new_sid,
                        new_mod,
                        new_usage,
                        new_init_ms,
                        kept_prior,
                        can_commit,
                        bool(seed_personal_blocks),
                        eff_chunks,
                        eff_chars,
                    )

                try:
                    run_cold = not resume_cid
                    resumed = False
                    turn_has_prior = False
                    can_commit_sid = True
                    turn_has_personal = bool(seed_personal_blocks)
                    turn_ctx_chunks = context_chunks
                    turn_ctx_chars = context_chars
                    turn_trimmed_chunks = 0
                    turn_trimmed_chars = 0
                    if resume_cid:
                        tail_clean = (dynamic_tail or "").strip()
                        warm_parts = [*delta_blocks, *([tail_clean] if tail_clean else [])]
                        warm_leading = (
                            f"{_AGY_PROMPT_PREFIX}" + "\n\n".join(warm_parts)
                            if warm_parts
                            else ""
                        )
                        warm_text_bytes = len(warm_leading.encode("utf-8")) + len(
                            audio_reminder.encode("utf-8")
                        )
                        if warm_text_bytes > _AGY_MAX_PROMPT_BYTES:
                            logger.info(
                                "agy warm audio text delta (%d bytes) exceeds %d-byte limit; rebuilding cold session",
                                warm_text_bytes,
                                _AGY_MAX_PROMPT_BYTES,
                            )
                            _clear_audio_thread_state()
                            run_cold = True
                        else:
                            try:
                                rem_t = overall_deadline - self.clock_fn()
                                if rem_t <= 0:
                                    raise _AgyRpcError(
                                        f"agy audio did not finish within {eff_timeout:.1f}s",
                                        source="hard_timeout",
                                    )
                                turn_worker_box[0] = None
                                out_txt, sid, res_mod, usage, init_ms = self._run_acp_session(
                                    agy_bin=agy_bin,
                                    workdir=workdir,
                                    timeout_sec=rem_t,
                                    deadline=wall_attempt_dl,
                                    prompt_text=warm_leading,
                                    requested_model=requested_model,
                                    model_explicit=model_explicit,
                                    requested_effort=requested_effort,
                                    effort_explicit=effort_explicit,
                                    conversation_id=resume_cid,
                                    is_cancelled=is_cancelled,
                                    cancel_token=cancel_token,
                                    track_loaded_session=track_sess,
                                    thought_stats_out=thought_stats_box,
                                    on_prompt_dispatch=_clear_audio_thread_state,
                                    expected_sys_prompt_appended=True,
                                    resolved_model_out=resolved_model_box,
                                    session_init_sec_out=session_init_sec_box,
                                    require_audio=True,
                                    audio_block=audio_block,
                                    prompt_tail_text=audio_reminder,
                                    allow_empty_output=True,
                                    use_audio_model_matcher=True,
                                    media_cleanup_failed_out=media_cleanup_failed_box,
                                    worker_out=turn_worker_box,
                                )
                                _clear_audio_thread_state()
                                resumed = True
                                turn_has_prior = prev_has_prior or any(
                                    b.startswith("<prior_session_reference") for b in delta_blocks
                                )
                                can_commit_sid = True
                                turn_has_personal = prev_has_personal
                                turn_ctx_chars = max(0, context_chars - prev_trimmed_chars)
                                turn_ctx_chunks = max(0, context_chunks - prev_trimmed_chunks)
                                if turn_ctx_chunks == 0 and turn_ctx_chars > 0:
                                    turn_ctx_chunks = 1
                                turn_trimmed_chunks = max(0, context_chunks - turn_ctx_chunks)
                                turn_trimmed_chars = max(0, context_chars - turn_ctx_chars)
                            except _AgyRpcError as exc:
                                if exc.source in ("filtered", "refusal"):
                                    _clear_audio_thread_state()
                                    raise
                                if exc.source != "conversation":
                                    raise
                                logger.info(
                                    "agy audio session/resume rejected (source=conversation); falling back to cold session"
                                )
                                _clear_audio_thread_state()
                                thought_stats_box[:] = [0, 0]
                                media_cleanup_failed_box[0] = False
                                run_cold = True

                    if run_cold:
                        (
                            out_txt,
                            sid,
                            res_mod,
                            usage,
                            init_ms,
                            turn_has_prior,
                            can_commit_sid,
                            turn_has_personal,
                            turn_ctx_chunks,
                            turn_ctx_chars,
                        ) = _run_cold_audio()
                        turn_trimmed_chunks = max(0, context_chunks - turn_ctx_chunks)
                        turn_trimmed_chars = max(0, context_chars - turn_ctx_chars)
                        resumed = False
                except _AgyRpcError as exc:
                    if _is_aborted() or exc.source == "cancelled":
                        return _empty_asr(
                            retries=retries_used,
                            retry_reasons=retry_reasons,
                            lock_wait_ms=lock_wait_ms,
                            session_init_ms=max(0, int(round(session_init_sec_box[0] * 1000))),
                        )
                    if exc.source in ("filtered", "refusal"):
                        _clear_audio_thread_state()
                    rkind = "never" if exc.source in _AGY_NON_RETRYABLE_SOURCES else "transient"
                    rreason = (
                        "budget_timeout"
                        if (
                            exc.source == "hard_timeout"
                            and self.clock_fn() >= overall_deadline - 0.02
                        )
                        else ("transport_timeout" if exc.source == "hard_timeout" else f"retry_{rkind}")
                    )
                    err = _audio_err(
                        str(exc),
                        retry_kind=rkind,
                        retries_used=retries_used,
                        retry_reason=rreason,
                        retry_reasons=retry_reasons,
                        request_sent=True,
                    )
                    if rkind == "transient" and retries_used < max_retries and not _is_aborted():
                        delay = compute_retry_delay(
                            "transient", retries_used + 1, rand_fn=self.rand_fn
                        )
                        if (overall_deadline - self.clock_fn()) > max(0.02, delay + 0.01):
                            if len(retry_reasons) < MAX_ASR_RETRY_REASONS and err.retry_reason:
                                retry_reasons.append(err.retry_reason)
                            retries_used += 1
                            logger.warning(
                                "refiner_retry_scheduled provider=agy model=%s stage=audio attempt=%d retries=%d/%d kind=%s status=- code=%s delay_ms=%d elapsed_ms=%d",
                                _safe_refiner_log_model(
                                    requested_model,
                                    env=self.env,
                                    cfg=self.cfg,
                                    extra_secrets=secrets_tuple,
                                ),
                                attempt_no,
                                retries_used,
                                max_retries,
                                _safe_refiner_log_kind(rkind),
                                _safe_refiner_log_code(exc.source),
                                max(0, int(round(delay * 1000))),
                                _ms(start_ts, self.clock_fn),
                            )
                            sleep_cooperative(
                                delay,
                                sleep_fn=self.sleep_fn,
                                is_cancelled=eff_cancelled,
                                cancel_token=cancel_token,
                            )
                            continue
                    err.retries_used = retries_used
                    err.retry_reasons = cap_asr_retry_reasons(retry_reasons)
                    raise err from None

                if _is_aborted():
                    keep_worker = False
                    return _empty_asr(
                        retries=retries_used,
                        retry_reasons=retry_reasons,
                        lock_wait_ms=lock_wait_ms,
                        session_init_ms=max(0, int(round(session_init_sec_box[0] * 1000))),
                    )

                if out_txt and _is_protocol_block_echo(
                    out_txt,
                    "",
                    has_personal_history=turn_has_personal,
                    strip_vocab_echo=has_vocabulary_hints,
                ):
                    with self._state_lock:
                        live_w_echo = self._worker
                    echo_secret = (
                        redact_secrets(
                            out_txt, self.env, cfg=self.cfg, extra_secrets=secrets_tuple
                        )
                        != out_txt
                    )
                    if sid and live_w_echo is not None and live_w_echo.is_alive():
                        if echo_secret:
                            self._evict_secret_sid_on_live_worker(
                                live_w_echo, sid, is_aborted=_is_aborted
                            )
                        else:
                            self._queue_retired_sid(sid)
                            self._drain_retired_sessions_on_worker(
                                live_w_echo, is_aborted=_is_aborted
                            )
                    raise _audio_err(
                        "agy echoed protocol block",
                        retry_kind="never",
                        retries_used=retries_used,
                        retry_reasons=retry_reasons,
                        request_sent=True,
                    )

                normalized = (
                    (
                        normalize_fn(out_txt)
                        if normalize_fn is not None
                        else strip_lenticular_artifacts(out_txt).strip()
                    )
                    if out_txt
                    else ""
                )
                eff_model_out = res_mod or resolved_model_box[0] or requested_model
                in_tok, cached_tok, out_tok, rsn_tok = usage
                hit_secret = (
                    bool(out_txt)
                    and redact_secrets(
                        out_txt, self.env, cfg=self.cfg, extra_secrets=secrets_tuple
                    )
                    != out_txt
                ) or (
                    bool(normalized)
                    and redact_secrets(
                        normalized, self.env, cfg=self.cfg, extra_secrets=secrets_tuple
                    )
                    != normalized
                )
                next_turns = (prev_turns + 1) if resumed else 1
                next_audio_sec = (prev_audio_sec + dur_s) if resumed else dur_s
                media_failed = bool(media_cleanup_failed_box[0])

                # Final commit-gate recheck runs strictly AFTER text normalization and
                # redact_secrets() so late cancel, budget exhaustion, or worker loss never commits a SID.
                if _is_aborted():
                    keep_worker = False
                    return _empty_asr(
                        retries=retries_used,
                        retry_reasons=retry_reasons,
                        lock_wait_ms=lock_wait_ms,
                        session_init_ms=max(0, int(round(session_init_sec_box[0] * 1000))),
                    )

                within_budget = self.clock_fn() <= overall_deadline + 1e-9
                with self._state_lock:
                    live_w_commit = self._worker
                worker_valid = (
                    live_w_commit is not None
                    and (turn_worker_box[0] is None or live_w_commit is turn_worker_box[0])
                    and live_w_commit.is_alive()
                )

                committed_sid = ""
                evicted_sids: set[str] = set()
                if media_failed or not within_budget or not worker_valid:
                    # Never commit a session when media cleanup failed, overall budget elapsed,
                    # or the owning worker is no longer valid; retire worker & cold-clean in finally.
                    keep_worker = False
                else:
                    keep_worker = self._idle_ttl_sec > 0 and not self._closed
                    if hit_secret:
                        if sid and live_w_commit is not None and live_w_commit.is_alive():
                            if self._evict_secret_sid_on_live_worker(
                                live_w_commit, sid, is_aborted=_is_aborted
                            ):
                                evicted_sids.add(sid)
                            else:
                                keep_worker = False
                        elif sid:
                            self._queue_retired_sid(sid)
                    elif (
                        thread_state is not None
                        and sid
                        and normalized
                        and can_commit_sid
                        and not single_turn_over_limit
                        and next_turns < _AGY_AUDIO_MAX_TURNS
                        and next_audio_sec < _AGY_AUDIO_MAX_CUMULATIVE_SEC - 1e-9
                    ):
                        committed_sid = sid
                        thread_state.conversation_id = sid
                        thread_state.turn_count = next_turns
                        thread_state.sent_blocks = tuple(blocks)
                        thread_state.model = requested_model
                        thread_state.effort = effort_key
                        thread_state.prompt_hash = prompt_hash
                        thread_state.has_prior = turn_has_prior
                        thread_state.eviction_epoch = (
                            general_history_eviction_epoch if general_history_allowed else 0
                        )
                        thread_state.system_prompt_appended = True
                        thread_state.audio_sec_total = next_audio_sec
                        thread_state.last_used_mono = float(self.clock_fn())
                        thread_state.has_personal_history = turn_has_personal
                        thread_state.trimmed_ctx_chunks = turn_trimmed_chunks
                        thread_state.trimmed_ctx_chars = turn_trimmed_chars
                    elif sid:
                        # Rotated (>= 8 turns or >= 600s), stateless, empty, or static-trimmed -> hot-clean.
                        self._queue_retired_sid(sid)

                    for old_cid in retired_in_turn:
                        if old_cid and old_cid != committed_sid and old_cid not in evicted_sids:
                            self._queue_retired_sid(old_cid)

                    if keep_worker:
                        if not self._drain_retired_after_turn(
                            overall_deadline=overall_deadline, is_aborted=_is_aborted
                        ):
                            keep_worker = False

                return AsrResult(
                    text=normalized,
                    provider=self.provider_name,
                    model=eff_model_out,
                    latency_ms=_ms(start_ts, self.clock_fn),
                    is_single_hop_refined=True,
                    retries=retries_used,
                    input_tokens=in_tok,
                    cached_input_tokens=cached_tok,
                    output_tokens=out_tok,
                    reasoning_tokens=rsn_tok,
                    context_chars=turn_ctx_chars,
                    context_chunks=turn_ctx_chunks,
                    retry_reasons=cap_asr_retry_reasons(retry_reasons),
                    init_ms=init_ms,
                    lock_wait_ms=lock_wait_ms,
                    used_prior_session=turn_has_prior,
                    thought_chunks=thought_stats_box[0],
                    thought_chars=thought_stats_box[1],
                    used_fast=False,
                    session_init_ms=max(0, int(round(session_init_sec_box[0] * 1000))),
                )
        finally:
            try:
                if worker_busy_marked:
                    self._release_busy_worker(keep_worker=keep_worker)
            finally:
                if worker_lock_acquired:
                    self._worker_lock.release()
                if thread_state is not None:
                    thread_state.lock.release()

    def _reap_evicted_worker(
        self,
        worker: Any,
        *,
        do_abort: bool,
        stop_entry: _BgStopEntry | None = None,
    ) -> bool:
        """Stop an evicted worker, persist its exit outcome, and clean or detach when still owner."""
        w_iso: Path | None = getattr(worker, "iso_root", None)
        confirmed_dead = False
        try:
            try:
                if do_abort:
                    worker.abort()
                confirmed_dead = _stop_worker_and_check_dead(worker, fast=True)
            except Exception:
                confirmed_dead = False
            # Persist stop outcome BEFORE attempting _worker_lock or checking _closed so a racing
            # _spawn_worker() or close() never mistakes thread exit for confirmed process-tree exit.
            self._record_stop_outcome(w_iso, confirmed_dead, stop_entry=stop_entry)
            if not self._closed and self._worker_lock.acquire(blocking=False):
                try:
                    cur_iso = self._get_iso_root()
                    same_iso = w_iso is None or cur_iso == w_iso
                    with self._state_lock:
                        iso_unconfirmed = self._is_iso_unconfirmed_locked(cur_iso)
                        can_act = (
                            self._worker is None
                            and not self._closed
                            and same_iso
                            and (iso_unconfirmed or not confirmed_dead or self._cold_clean_pending)
                        )
                    if can_act:
                        if confirmed_dead and not iso_unconfirmed:
                            self._cold_clean_after_worker_stop(expected_iso_root=w_iso)
                        else:
                            self._detach_iso_instance_dir(expected_iso_root=w_iso)
                finally:
                    self._worker_lock.release()
        except Exception:
            pass
        finally:
            if stop_entry is not None:
                with self._state_lock:
                    self._bg_stop_entries.discard(stop_entry)
                    stop_entry.done.set()
        return confirmed_dead

    def evict_connections(self) -> int:
        """Detach any idle (or background prewarming) reusable ``agy acp`` worker and reap asynchronously."""
        reap_inline: tuple[_AgyWorker, bool, _BgStopEntry] | None = None
        with self._state_lock:
            self._cancel_idle_timer_locked()
            if self._worker is None or (self._worker_busy and not self._worker_is_prewarm):
                return 0
            worker = self._worker
            self._worker = None
            was_prewarm = self._worker_is_prewarm
            self._cold_clean_pending = True
            self._clear_all_thread_cids()
            entry = _BgStopEntry(iso_root=getattr(worker, "iso_root", None))
            self._bg_stop_entries.add(entry)
            if self._closed:
                reap_inline = (worker, was_prewarm, entry)
            else:
                def _reap(
                    w: _AgyWorker = worker,
                    do_abort: bool = was_prewarm,
                    stop_entry: _BgStopEntry = entry,
                ) -> None:
                    self._reap_evicted_worker(w, do_abort=do_abort, stop_entry=stop_entry)

                th = threading.Thread(target=_reap, name="avi-agy-evict", daemon=True)
                entry.thread = th
                try:
                    th.start()
                except Exception:
                    entry.thread = None
                    reap_inline = (worker, was_prewarm, entry)
        if reap_inline is not None:
            w_in, do_abort_in, entry_in = reap_inline
            self._reap_evicted_worker(w_in, do_abort=do_abort_in, stop_entry=entry_in)
        return 1

    def close(self) -> None:
        with self._state_lock:
            self._closed = True
            self._cancel_idle_timer_locked()
            worker = self._worker
            self._worker = None
            prewarm_threads = list(self._prewarm_threads)
        all_dead = True
        if worker is not None:
            worker.abort()
            if not _stop_worker_and_check_dead(worker, fast=True):
                all_dead = False
        with self._procs_lock:
            procs = list(self._active_procs)
            self._active_procs.clear()
        for proc in procs:
            _agy_stop_process_group(proc, fast=True)
            if proc.is_alive():
                all_dead = False
        cur = threading.current_thread()
        for th in prewarm_threads:
            if th is not cur and th.is_alive():
                th.join(timeout=1.0)
                if th.is_alive():
                    all_dead = False
        cur_iso = self._get_iso_root()
        bg_ok = self._wait_bg_stop_threads(timeout_sec=2.0, iso_root=cur_iso, join_all=True)
        self._flush_hot_clean_error_summary(context="close")
        self._clear_all_thread_cids()
        if all_dead and bg_ok:
            self._destroy_iso_instance_dir()
        else:
            self._detach_iso_instance_dir()
        with self._state_lock:
            self._unconfirmed_dead_iso_roots.clear()
            self._unconfirmed_dead_unknown_iso = False
