"""Thin POSIX persistence layer for ``general`` personal dictation history (Tier 2).

Persists ``GeneralHistoryStore`` snapshots to ``<app_home>/general/history.json``
(``0700`` directory, ``0600`` atomic write via ``py_zerokit.atomic_io``) with
non-blocking directory-fd ``flock``, receiver-fingerprint isolation, 8 MiB hard
bounds, and fail-open recovery. Never imports ``refiner*`` or ``daemon*``.
"""
from __future__ import annotations

import contextlib
import datetime
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import threading
from typing import Any, Callable, Mapping
import urllib.parse

from ._vendor.py_zerokit import atomic_io as _zerokit_atomic_io, file_lock as _zerokit_file_lock
from .config import (
    ConfigError,
    DEFAULT_REFINER_BASE_URLS,
    REFINER_PROVIDER_ALIASES,
    ensure_app_dir,
    ensure_secure_dir,
    resolve_app_home_dir,
)
from .general_history import GeneralHistoryStore

HISTORY_SCHEMA_VERSION: int = 1
HISTORY_DIRNAME: str = "general"
HISTORY_FILENAME: str = "history.json"
HISTORY_MAX_BYTES: int = 8 * 1024 * 1024  # 8 MiB hard cap on read & write

_PYZK_TMP_RE = re.compile(r"^\.pyzk\.\d+\.[0-9a-f]{16}\.tmp$")
_UNSUPPORTED_LOCK_ERRNOS = frozenset(
    code
    for code in (
        errno.EINVAL,
        getattr(errno, "ENOLCK", None),
        getattr(errno, "ENOSYS", None),
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
    )
    if code is not None
)
_SECRET_QUERY_PARAM_NAMES: frozenset[str] = frozenset(
    {
        "key",
        "api_key",
        "api-key",
        "apikey",
        "x-api-key",
        "x_api_key",
        "access_token",
        "access-token",
        "id_token",
        "refresh_token",
        "token",
        "auth",
        "auth_token",
        "auth-token",
        "authorization",
        "bearer",
        "secret",
        "client_secret",
        "api_secret",
        "sig",
        "signature",
        "password",
        "passwd",
        "pwd",
        "pass",
        "credential",
        "credentials",
        "session_token",
    }
)
_DISABLED_PROVIDERS = frozenset({"", "off", "none", "false", "0", "disabled"})
_CHATGPT_OFFICIAL_ENDPOINT = DEFAULT_REFINER_BASE_URLS["chatgpt"]
_AGY_ENDPOINT_ID = "agy-acp"
_CODEX_CLI_ENDPOINT_ID = "codex-app-server"


def normalize_receiver_base_url(provider: str, base_url: str = "") -> str:
    """Normalize effective receiver endpoint (host/port/path; strips userinfo, fragment & secret query params)."""
    raw_p = (provider or "").strip().lower()
    prov = REFINER_PROVIDER_ALIASES.get(raw_p, raw_p)
    if prov == "chatgpt":
        return _CHATGPT_OFFICIAL_ENDPOINT
    if prov == "agy":
        return _AGY_ENDPOINT_ID
    if prov == "codex-cli":
        return _CODEX_CLI_ENDPOINT_ID
    raw = (base_url or "").strip() or DEFAULT_REFINER_BASE_URLS.get(prov, "")
    if not raw:
        return ""
    try:
        parsed = urllib.parse.urlsplit(raw)
        scheme = (parsed.scheme or "").strip().lower()
        host = (parsed.hostname or "").strip().lower()
    except ValueError:
        return ""
    if not scheme or not host:
        return raw.rstrip("/")
    try:
        port = parsed.port
    except ValueError:
        port = None
    if (scheme == "https" and port == 443) or (scheme == "http" and port == 80):
        port = None
    host_fmt = f"[{host}]" if ":" in host else host
    netloc = f"{host_fmt}:{port}" if port is not None else host_fmt
    path = parsed.path.rstrip("/")
    clean_query = ""
    if parsed.query:
        kept_pairs = sorted(
            (k, v)
            for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
            if k.strip().lower() not in _SECRET_QUERY_PARAM_NAMES
        )
        if kept_pairs:
            clean_query = urllib.parse.urlencode(kept_pairs)
    base = f"{scheme}://{netloc}{path}"
    return f"{base}?{clean_query}" if clean_query else base


def compute_receiver_fingerprint(
    *,
    provider: str,
    base_url: str = "",
    model: str = "",
    oauth_profile: str = "",
    oauth_account_sub: str = "",
) -> str:
    """Compute a redacted ``sha256:<64hex>`` receiver fingerprint (or ``""`` when refiner/account is unavailable).

    Includes normalized provider, normalized effective base URL (host/port/path without
    userinfo or secret query params), ChatGPT OAuth ``(profile, account_sub)``, and
    OpenRouter upstream vendor prefix. Deliberately excludes direct-provider ``model``
    and API keys (or key hashes).
    """
    raw_p = (provider or "").strip().lower()
    prov = REFINER_PROVIDER_ALIASES.get(raw_p, raw_p)
    if prov in _DISABLED_PROVIDERS:
        return ""
    if prov == "chatgpt":
        sub = (oauth_account_sub or "").strip()
        if not sub:
            return ""
        prof = (oauth_profile or "default").strip() or "default"
        parts = ["v1", "chatgpt", _CHATGPT_OFFICIAL_ENDPOINT, prof, sub]
    elif prov == "agy":
        parts = ["v1", "agy", _AGY_ENDPOINT_ID]
    elif prov == "codex-cli":
        parts = ["v1", "codex-cli", _CODEX_CLI_ENDPOINT_ID]
    elif prov == "openrouter":
        norm_url = normalize_receiver_base_url(prov, base_url)
        if not norm_url and (base_url or "").strip():
            return ""
        clean_model = (model or "").strip().lower()
        upstream_vendor = clean_model.split("/", 1)[0] if "/" in clean_model else clean_model
        parts = ["v1", "openrouter", norm_url, upstream_vendor]
    else:
        norm_url = normalize_receiver_base_url(prov, base_url)
        if not norm_url and (base_url or "").strip():
            return ""
        parts = ["v1", prov, norm_url]
    encoded = json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def _format_utc_iso_ts() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _inspect_existing_general_dir(app_home: Path, *, expected_uid: int) -> Path | None:
    """Inspect ``<app_home>/general`` without creating any directories; return None if absent."""
    try:
        os.lstat(app_home)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ConfigError(f"cannot inspect application directory {app_home}: {exc}") from None
    ensure_app_dir(app_home, expected_uid=expected_uid, create=False)
    gen_dir = app_home / HISTORY_DIRNAME
    try:
        st = os.lstat(gen_dir)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ConfigError(f"cannot inspect general history directory {gen_dir}: {exc}") from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ConfigError(f"unsafe general history directory (not a real directory): {gen_dir}")
    if st.st_uid != expected_uid:
        raise ConfigError(
            f"unsafe general history directory owner uid={st.st_uid} (expected {expected_uid}): {gen_dir}"
        )
    return gen_dir


def _open_verified_dir_fd(gen_dir: Path, *, expected_uid: int) -> int:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(str(gen_dir), flags)
    try:
        os.set_inheritable(fd, False)
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode):  # pragma: no cover - O_DIRECTORY guarantees directory on POSIX
            raise ConfigError(f"unsafe general history directory (not a directory): {gen_dir}")
        if st.st_uid != expected_uid:
            raise ConfigError(
                f"unsafe general history directory owner uid={st.st_uid} (expected {expected_uid}): {gen_dir}"
            )
    except BaseException:
        try:
            os.close(fd)
        except OSError:  # pragma: no cover - defensive close cleanup
            pass
        raise
    return fd


def _safe_unlink_regular_file(path: Path, *, expected_uid: int) -> bool:
    """Unlink ``path`` only if it is an existing non-symlink regular file owned by ``expected_uid``."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return False
    if st.st_uid != expected_uid:
        return False
    try:
        os.unlink(path)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def _cleanup_orphan_tmp_files(gen_dir: Path, *, expected_uid: int) -> int:
    """Remove leftover ``.pyzk.<pid>.<16hex>.tmp`` regular files inside ``gen_dir`` (non-recursive)."""
    removed = 0
    try:
        with os.scandir(gen_dir) as entries:
            for entry in entries:
                if _PYZK_TMP_RE.match(entry.name):
                    if _safe_unlink_regular_file(Path(entry.path), expected_uid=expected_uid):
                        removed += 1
    except OSError:
        return removed
    return removed


def _read_snapshot_bytes(
    path: Path,
    *,
    expected_uid: int,
    max_bytes: int = HISTORY_MAX_BYTES,
) -> tuple[bytes | None, str]:
    """Safely read up to ``max_bytes`` from a regular, non-symlink, same-UID file."""
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return None, "missing"
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, "symlink"
        return None, "open_error"

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, "non_regular"
        if st.st_uid != expected_uid:
            return None, "wrong_uid"
        if st.st_size > max_bytes:
            return None, "oversized"
        chunks: list[bytes] = []
        total = 0
        limit = max_bytes + 1
        while total < limit:
            piece = os.read(fd, min(65536, limit - total))
            if not piece:
                break
            chunks.append(piece)
            total += len(piece)
        if total > max_bytes:
            return None, "oversized"
        return b"".join(chunks), "ok"
    except OSError:
        return None, "read_error"
    finally:
        try:
            os.close(fd)
        except OSError:  # pragma: no cover - defensive close cleanup
            pass


def _sanitize_export_buckets(
    buckets: list[dict[str, Any]],
    redact_fn: Callable[[str], str] | None,
) -> tuple[list[dict[str, Any]], bool]:
    """Pre-write safety redaction: drop whole sealed chunks or active entries matching ``redact_fn``."""
    if redact_fn is None:
        return buckets, False
    out: list[dict[str, Any]] = []
    changed = False
    for b in buckets:
        sealed_out: list[str] = []
        dropped_sealed = 0
        for chunk in b["sealed_chunks"]:
            if redact_fn(chunk) != chunk:
                changed = True
                dropped_sealed += 1
                continue
            sealed_out.append(chunk)
        active_out: list[str] = []
        for entry in b["active_entries"]:
            if redact_fn(entry) != entry:
                changed = True
                continue
            active_out.append(entry)
        if not sealed_out and not active_out:
            changed = True
            continue
        out.append(
            {
                "key": b["key"],
                "eviction_epoch": int(b["eviction_epoch"]) + dropped_sealed,
                "sealed_chunks": sealed_out,
                "active_entries": active_out,
            }
        )
    return out, changed


class GeneralHistoryPersistence:
    """Lifecycle-bound persistence manager for ``<app_home>/general/history.json``."""

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        uid: int | None = None,
        log_fn: Callable[[str], None] | None = None,
        max_bytes: int = HISTORY_MAX_BYTES,
    ) -> None:
        self._env = env
        getuid = getattr(os, "getuid", None)
        self._uid = (getuid() if callable(getuid) else None) if uid is None else int(uid)
        self._log_fn = log_fn
        self._max_bytes = max(1, int(max_bytes))
        self._io_lock = threading.Lock()
        self._dir_fd: int | None = None
        self._lock_stack: contextlib.ExitStack | None = None
        self._dir_lock_held: bool = False
        self._owned: bool = False
        self._read_only_protected: bool = False
        self._general_dir: Path | None = None
        self._dirty: bool = False
        self._saved_revision: int | None = None
        self._min_generation: int = 0
        self._last_written_generation: int = -1

    @property
    def owned(self) -> bool:
        return self._owned

    @property
    def read_only_protected(self) -> bool:
        return self._read_only_protected

    @property
    def dir_lock_held(self) -> bool:
        return self._dir_lock_held

    @property
    def history_path(self) -> Path | None:
        return (self._general_dir / HISTORY_FILENAME) if self._general_dir is not None else None

    def _log(self, msg: str) -> None:
        if self._log_fn is not None:
            try:
                self._log_fn(msg)
            except Exception:
                pass

    def _acquire_dir_lock(self, gen_dir: Path) -> str:
        """Acquire non-blocking ``flock`` on ``gen_dir`` fd; return locked|unlocked_fallback|busy|error."""
        try:
            fd = _open_verified_dir_fd(gen_dir, expected_uid=self._uid)
        except (ConfigError, OSError):
            return "error"
        stack = contextlib.ExitStack()
        try:
            stack.enter_context(_zerokit_file_lock.fd_lock(fd, blocking=False))
        except _zerokit_file_lock.LockBusyError:
            stack.close()
            try:
                os.close(fd)
            except OSError:  # pragma: no cover - defensive close cleanup
                pass
            return "busy"
        except OSError as exc:
            stack.close()
            try:
                os.close(fd)
            except OSError:  # pragma: no cover - defensive close cleanup
                pass
            if exc.errno in _UNSUPPORTED_LOCK_ERRNOS:
                self._log(
                    f"general_history directory flock unsupported (errno={exc.errno}); "
                    "continuing without directory lock"
                )
                self._dir_lock_held = False
                return "unlocked_fallback"
            return "error"
        except NotImplementedError:  # pragma: no cover - non-POSIX fallback
            stack.close()
            try:
                os.close(fd)
            except OSError:
                pass
            self._dir_lock_held = False
            return "unlocked_fallback"

        self._dir_fd = fd
        self._lock_stack = stack
        self._dir_lock_held = True
        return "locked"

    def _release_dir_lock_unlocked(self) -> None:
        stack, self._lock_stack = self._lock_stack, None
        fd, self._dir_fd = self._dir_fd, None
        self._dir_lock_held = False
        if stack is not None:
            try:
                stack.close()
            except OSError:  # pragma: no cover - defensive unlock cleanup
                pass
        if fd is not None:
            try:
                os.close(fd)
            except OSError:  # pragma: no cover - defensive close cleanup
                pass

    def startup_after_lock(
        self,
        *,
        enabled: bool,
        persist_mode: str,
        store: GeneralHistoryStore | None,
        receiver_fingerprint: str,
        redact_fn: Callable[[str], str] | None = None,
    ) -> bool:
        """Initialize persistence strictly AFTER ``daemon.lock`` is held.

        - ``enabled=False`` or ``persist_mode="off"``: delete any residual ``history.json``
          without creating an empty ``general/`` directory, then remain pure in-memory.
        - ``persist_mode="on_exit"``: acquire dir lock, load valid snapshot into memory,
          immediately unlink ``history.json``.
        - ``persist_mode="always"``: acquire dir lock, load valid snapshot into memory and
          keep disk file (rewriting immediately if config shrinking/redaction trimmed data).
        """
        with self._io_lock:
            mode = (persist_mode or "always").strip().lower()
            try:
                app_home = resolve_app_home_dir(self._env)
            except ConfigError as exc:
                self._log(f"general_history persistence disabled (invalid app home): {exc}")
                return False
            if app_home is None:
                if enabled and mode != "off":
                    self._log(
                        "general_history persistence disabled (no app home in isolated env); running in memory"
                    )
                return False

            if not enabled or mode == "off" or store is None:
                try:
                    gen_dir = _inspect_existing_general_dir(app_home, expected_uid=self._uid)
                except ConfigError as exc:
                    self._log(f"general_history cleanup skipped (unsafe dir): {exc}")
                    return False
                if gen_dir is None:
                    return False
                lock_status = self._acquire_dir_lock(gen_dir)
                if lock_status in ("busy", "error"):
                    self._log(
                        f"general_history cleanup skipped (directory lock {lock_status})"
                    )
                    return False
                try:
                    hist_path = gen_dir / HISTORY_FILENAME
                    deleted = _safe_unlink_regular_file(hist_path, expected_uid=self._uid)
                    if self._dir_lock_held:
                        _cleanup_orphan_tmp_files(gen_dir, expected_uid=self._uid)
                    if deleted:
                        self._log(
                            f"general_history removed residual snapshot (mode={'disabled' if not enabled else 'off'})"
                        )
                finally:
                    self._release_dir_lock_unlocked()
                return False

            try:
                ensure_app_dir(app_home, expected_uid=self._uid, create=True)
                gen_dir = ensure_secure_dir(app_home / HISTORY_DIRNAME, expected_uid=self._uid)
            except (ConfigError, OSError) as exc:
                self._log(
                    f"general_history persistence disabled (cannot secure dir): {exc}; running in memory"
                )
                return False

            lock_status = self._acquire_dir_lock(gen_dir)
            if lock_status == "busy":
                self._log(
                    "general_history directory locked by another instance; running in memory"
                )
                return False
            if lock_status == "error":
                self._log(
                    "general_history directory lock failed; running in memory"
                )
                return False

            self._general_dir = gen_dir
            self._owned = True
            self._read_only_protected = False
            self._dirty = False
            self._saved_revision = store.revision
            self._min_generation = 0
            self._last_written_generation = 0
            if self._dir_lock_held:
                _cleanup_orphan_tmp_files(gen_dir, expected_uid=self._uid)

            hist_path = gen_dir / HISTORY_FILENAME
            self._log(f"general_history persistence={mode} path={hist_path} (0600)")
            self._load_existing_unlocked(
                hist_path,
                store=store,
                persist_mode=mode,
                receiver_fingerprint=receiver_fingerprint,
                redact_fn=redact_fn,
            )
            return True

    def _load_existing_unlocked(
        self,
        hist_path: Path,
        *,
        store: GeneralHistoryStore,
        persist_mode: str,
        receiver_fingerprint: str,
        redact_fn: Callable[[str], str] | None,
    ) -> None:
        raw_bytes, status = _read_snapshot_bytes(
            hist_path, expected_uid=self._uid, max_bytes=self._max_bytes
        )
        if status == "missing":
            self._saved_revision = store.revision
            return
        if status == "oversized":
            _safe_unlink_regular_file(hist_path, expected_uid=self._uid)
            self._log("general_history snapshot exceeded 8 MiB limit; discarded and cold-starting")
            self._saved_revision = store.revision
            return
        if status != "ok" or raw_bytes is None:
            self._read_only_protected = True
            self._dirty = False
            self._saved_revision = store.revision
            self._log(
                f"general_history snapshot read skipped ({status}); "
                "degrading to read-only in-memory mode to preserve existing disk snapshot"
            )
            return

        def _discard(reason: str) -> None:
            _safe_unlink_regular_file(hist_path, expected_uid=self._uid)
            self._log(f"general_history snapshot discarded ({reason}); cold-starting")
            self._saved_revision = store.revision

        try:
            payload = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            _discard("corrupted_json")
            return
        if not isinstance(payload, dict):
            _discard("invalid_root")
            return
        sv = payload.get("schema_version")
        if type(sv) is not int or sv != HISTORY_SCHEMA_VERSION:
            _discard("unsupported_schema_version")
            return
        file_scope = payload.get("scope")
        if not isinstance(file_scope, str) or file_scope != store.scope:
            _discard("scope_mismatch")
            return
        file_fp = payload.get("receiver_fingerprint")
        if (
            not isinstance(file_fp, str)
            or not file_fp
            or not receiver_fingerprint
            or file_fp != receiver_fingerprint
        ):
            _discard("receiver_mismatch")
            return
        raw_buckets = payload.get("buckets")
        if not isinstance(raw_buckets, list):
            _discard("invalid_buckets")
            return

        if not store.import_state(
            {"scope": file_scope, "buckets": raw_buckets},
            redact_fn=redact_fn,
        ):
            _discard("invalid_bucket_structure")
            return

        exported_buckets = store.export_state()["buckets"]

        if persist_mode == "on_exit":
            _safe_unlink_regular_file(hist_path, expected_uid=self._uid)
            self._dirty = not store.is_empty()
            self._saved_revision = None if self._dirty else store.revision
            return

        # persist_mode == "always": keep valid snapshot; rewrite immediately if trimmed or sanitized.
        raw_view = [
            {
                "key": b.get("key"),
                "eviction_epoch": b.get("eviction_epoch", 0),
                "sealed_chunks": b.get("sealed_chunks"),
                "active_entries": b.get("active_entries"),
            }
            for b in raw_buckets
        ]
        if exported_buckets != raw_view:
            self._write_snapshot_unlocked(
                store,
                receiver_fingerprint=receiver_fingerprint,
                redact_fn=redact_fn,
            )
        else:
            self._dirty = False
            self._saved_revision = store.revision

    def _write_snapshot_unlocked(
        self,
        store: GeneralHistoryStore,
        *,
        receiver_fingerprint: str,
        redact_fn: Callable[[str], str] | None = None,
    ) -> bool:
        if not self._owned or self._general_dir is None or self._read_only_protected:
            return False
        hist_path = self._general_dir / HISTORY_FILENAME
        if not receiver_fingerprint:
            _safe_unlink_regular_file(hist_path, expected_uid=self._uid)
            self._dirty = False
            self._saved_revision = store.revision
            return False

        exported = store.export_state()
        buckets, _ = _sanitize_export_buckets(exported["buckets"], redact_fn)
        if not buckets:
            _safe_unlink_regular_file(hist_path, expected_uid=self._uid)
            self._dirty = False
            self._saved_revision = store.revision
            return True

        payload_obj = {
            "schema_version": HISTORY_SCHEMA_VERSION,
            "updated_at": _format_utc_iso_ts(),
            "scope": exported["scope"],
            "receiver_fingerprint": receiver_fingerprint,
            "buckets": buckets,
        }
        try:
            raw = json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError, UnicodeEncodeError) as exc:
            self._log(f"general_history snapshot encode failed: {exc}")
            return False
        if len(raw) > self._max_bytes:
            self._log("general_history snapshot exceeds 8 MiB limit; skipping disk write")
            return False

        try:
            ensure_secure_dir(self._general_dir, expected_uid=self._uid)
            _zerokit_atomic_io.atomic_write_bytes(hist_path, raw, mode=0o600)
        except _zerokit_atomic_io.DirectorySyncError as exc:
            self._log(f"general_history directory fsync warning after atomic replace: {exc}")
            self._dirty = False
            self._saved_revision = store.revision
            return True
        except (ConfigError, OSError) as exc:
            self._log(f"general_history snapshot write failed: {exc}")
            self._dirty = True
            return False

        self._dirty = False
        self._saved_revision = store.revision
        return True

    def save_snapshot(
        self,
        store: GeneralHistoryStore,
        *,
        receiver_fingerprint: str,
        redact_fn: Callable[[str], str] | None = None,
        generation: int | None = None,
    ) -> bool:
        """Atomically persist ``store`` to ``<app_home>/general/history.json``."""
        with self._io_lock:
            if generation is not None:
                if generation < self._min_generation:
                    return False
                self._min_generation = max(self._min_generation, generation)
            ok = self._write_snapshot_unlocked(
                store,
                receiver_fingerprint=receiver_fingerprint,
                redact_fn=redact_fn,
            )
            if ok and generation is not None:
                self._last_written_generation = max(self._last_written_generation, generation)
            return ok

    def delete_snapshot(self, *, min_generation: int | None = None) -> bool:
        """Safely unlink stale ``history.json`` (used on runtime receiver/account switch)."""
        with self._io_lock:
            if min_generation is not None:
                self._min_generation = max(self._min_generation, min_generation)
                if self._last_written_generation >= min_generation:
                    return False
            if not self._owned or self._general_dir is None or self._read_only_protected:
                return False
            deleted = _safe_unlink_regular_file(
                self._general_dir / HISTORY_FILENAME, expected_uid=self._uid
            )
            self._dirty = False
            self._saved_revision = None
            return deleted

    def flush_on_close(
        self,
        store: GeneralHistoryStore | None,
        *,
        persist_mode: str,
        receiver_fingerprint: str,
        redact_fn: Callable[[str], str] | None = None,
        close_generation: int | None = None,
    ) -> bool:
        """Freeze ``store`` and flush pending state before releasing locks (never raises)."""
        if not self._owned or self._general_dir is None:
            return False
        if store is not None:
            store.freeze()
        try:
            with self._io_lock:
                if close_generation is not None:
                    self._min_generation = max(self._min_generation, close_generation)
                if not self._owned or self._general_dir is None or self._read_only_protected:
                    return False
                if store is None or not store.enabled:
                    return False
                mode = (persist_mode or "always").strip().lower()
                if mode == "on_exit":
                    ok = self._write_snapshot_unlocked(
                        store,
                        receiver_fingerprint=receiver_fingerprint,
                        redact_fn=redact_fn,
                    )
                    if ok and close_generation is not None:
                        self._last_written_generation = max(
                            self._last_written_generation, close_generation
                        )
                    return ok
                if mode == "always":
                    if (
                        self._dirty
                        or self._saved_revision != store.revision
                        or store.is_empty()
                    ):
                        ok = self._write_snapshot_unlocked(
                            store,
                            receiver_fingerprint=receiver_fingerprint,
                            redact_fn=redact_fn,
                        )
                        if ok and close_generation is not None:
                            self._last_written_generation = max(
                                self._last_written_generation, close_generation
                            )
                        return ok
                return False
        except Exception as exc:  # pragma: no cover - defensive shutdown barrier
            self._log(f"general_history close flush error: {exc}")
            return False

    def close_and_release(self) -> None:
        """Idempotently release the directory lock and clear ownership."""
        with self._io_lock:
            self._owned = False
            self._read_only_protected = False
            self._release_dir_lock_unlocked()
