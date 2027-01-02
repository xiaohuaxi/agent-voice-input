"""macOS Grok Bot (com.anysphere.sand) read-only session selection and replica parser."""
from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time
from typing import Any, Mapping
import urllib.parse

from .app_scope import GROKBOT_BUNDLE_ID
from .workspace_ctx import GROKBOT_MATCHED_BY, SessionMatch

GROKBOT_CLI = "grokbot"

_PERSIST_REL: tuple[str, ...] = (
    "Library",
    "Application Support",
    "Grok Bot",
    "sand-client-persistence",
)
_KEY_ACCOUNT_SLOT = "sand.client.slice.client-meta.account-slot"
_KEY_ACCOUNT_FMT = "sand.client.slice.account.{acct}.{suffix}"
_SUFFIX_LAST_AGENT = "selection.last-agent"
_SUFFIX_REPLICA_FMT = "transcript.replicas.{agent_id}"

_SUPPORTED_SCHEMA_VERSION = 1
_SLICE_MAX_BYTES = 64 * 1024  # 64 KiB cap for small metadata slices
_REPLICA_MAX_BYTES = 8 * 1024 * 1024  # 8 MiB cap for 200-entry transcript replicas
_ACCOUNT_SLOT_MAX_CHARS = 512
_MAX_BLOB_FILENAME_BYTES = 255
_MAX_TURN_TEXT_CHARS = 65536  # 64 Ki chars cap per extracted message turn
_MAX_REPLICA_IDENTITIES = 200  # Match the 200-entry sliding replica window

_AGENT_ID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


@dataclass(frozen=True, slots=True)
class GrokbotSelection:
    """In-process selection evidence for the currently active Grok Bot conversation."""

    account_encoded: str
    agent_id: str
    replica_path: Path


@dataclass(frozen=True, slots=True)
class GrokbotReplica:
    """Parsed Grok Bot transcript replica snapshot."""

    epoch: str
    min_seq: int
    max_seq: int
    turns: tuple[tuple[int, str, str], ...]
    entry_identities: tuple[tuple[int, str, int | None], ...] = ()


def encode_grokbot_blob_name(logical_key: str) -> str | None:
    """Encode a ``sand.client.slice.*`` logical key into its lowercase unpadded RFC 4648 Base32 ``.blob`` name."""
    if not isinstance(logical_key, str) or not logical_key:
        return None
    try:
        raw = logical_key.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        return None
    name = base64.b32encode(raw).decode("ascii").rstrip("=").lower() + ".blob"
    if len(name) > _MAX_BLOB_FILENAME_BYTES:
        return None
    return name


def encode_grokbot_kblob_name(logical_key: str) -> str | None:
    """Encode a ``sand.client.slice.*`` logical key into its v1.15 SHA-256 Base32 ``.kblob`` name."""
    if not isinstance(logical_key, str) or not logical_key:
        return None
    try:
        raw = logical_key.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        return None
    digest = hashlib.sha256(raw).digest()
    return base64.b32encode(digest).decode("ascii").lower().rstrip("=") + ".kblob"


def _encode_account_slot(slot: Any) -> str | None:
    if not isinstance(slot, str):
        return None
    if not slot.strip() or len(slot) > _ACCOUNT_SLOT_MAX_CHARS:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in slot):
        return None
    try:
        slot.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        return None
    # Match JavaScript encodeURIComponent() unescaped set: A-Za-z0-9 - _ . ! ~ * ' ( )
    return urllib.parse.quote(slot, safe="!'()*")


def _account_scope_digest(account_encoded: str) -> str:
    """Derive a short non-reversible opaque digest so multi-account same-UUID states stay isolated."""
    return hashlib.sha256(account_encoded.encode("utf-8")).hexdigest()[:12]


def _resolve_eff_home(home: Path | None, env: Mapping[str, str] | None) -> Path:
    if home is not None:
        return home
    eff_env = os.environ if env is None else env
    raw_home = (eff_env.get("HOME") or "").strip()
    return Path(raw_home) if raw_home else Path.home()


def _safe_persistence_root(home: Path, *, raise_on_error: bool = False) -> Path | None:
    """Return ``<home>/Library/Application Support/Grok Bot/sand-client-persistence`` if real non-symlink dirs."""
    app_support = home / _PERSIST_REL[0] / _PERSIST_REL[1]
    grok_dir = app_support / _PERSIST_REL[2]
    persist_dir = grok_dir / _PERSIST_REL[3]
    for candidate in (grok_dir, persist_dir):
        try:
            st = os.lstat(candidate)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError:
            if raise_on_error:
                raise
            return None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            if raise_on_error:
                raise OSError("unsafe_persistence_root")
            return None
    return persist_dir


def _open_regular_readonly(
    path: Path, *, raise_on_error: bool = False
) -> tuple[int, os.stat_result] | None:
    try:
        lst = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        if raise_on_error:
            raise
        return None
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        if raise_on_error:
            raise OSError("non_regular_file")
        return None
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    fd: int | None = None
    try:
        fd = os.open(str(path), flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("non_regular_file")
        return fd, st
    except FileNotFoundError:
        return None
    except OSError:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if raise_on_error:
            raise
        return None


def _read_fd_bounded(fd: int, max_bytes: int) -> bytes | None:
    chunks: list[bytes] = []
    total = 0
    limit = max_bytes + 1
    while total < limit:
        chunk = os.read(fd, min(65536, limit - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    if total == 0 or total > max_bytes:
        return None
    return b"".join(chunks)


def _read_bounded_regular_bytes(
    path: Path, max_bytes: int, *, raise_on_error: bool = False
) -> bytes | None:
    opened = _open_regular_readonly(path, raise_on_error=raise_on_error)
    if opened is None:
        return None
    fd, st = opened
    try:
        if st.st_size <= 0 or st.st_size > max_bytes:
            if raise_on_error:
                raise OSError("invalid_slice_size")
            return None
        data = _read_fd_bounded(fd, max_bytes)
        if data is None and raise_on_error:
            raise OSError("invalid_slice_size")
        return data
    except OSError:
        if raise_on_error:
            raise
        return None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def read_grokbot_replica_if_changed(
    path: str | Path,
    verified_stat: tuple[int, int, int, int, int] | None,
) -> tuple[
    str,
    bytes | None,
    tuple[int, int, int, int, int] | None,
    tuple[int, int, int, int, int] | None,
]:
    """Open a Grok Bot replica safely and read its bytes only when its stat 5-tuple changed.

    Returns ``(status, raw_bytes, start_stat, end_stat)`` where ``status`` is:
    - ``"unchanged"``: ``start_stat == verified_stat`` (O(1) shortcut, zero file read).
    - ``"read"``: bounded regular-file bytes read cleanly (``<= _REPLICA_MAX_BYTES``).
    - ``"error"``: missing, symlink, non-regular, empty, oversized, or I/O failure.
    """
    opened = _open_regular_readonly(Path(path))
    if opened is None:
        return "error", None, None, None
    fd, st_start = opened
    try:
        cur_stat = (
            st_start.st_dev,
            st_start.st_ino,
            st_start.st_size,
            st_start.st_mtime_ns,
            st_start.st_ctime_ns,
        )
        if verified_stat is not None and verified_stat == cur_stat:
            return "unchanged", None, cur_stat, cur_stat
        if st_start.st_size <= 0 or st_start.st_size > _REPLICA_MAX_BYTES:
            return "error", None, cur_stat, None
        raw = _read_fd_bounded(fd, _REPLICA_MAX_BYTES)
        if raw is None:
            return "error", None, cur_stat, None
        st_end = os.fstat(fd)
        end_stat = (
            st_end.st_dev,
            st_end.st_ino,
            st_end.st_size,
            st_end.st_mtime_ns,
            st_end.st_ctime_ns,
        )
        return "read", raw, cur_stat, end_stat
    except OSError:
        return "error", None, None, None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _path_exists_lstat(path: Path) -> bool:
    try:
        os.lstat(path)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _parse_kblob_object(
    raw: bytes,
    *,
    expected_key: str | None = None,
    expected_filename: str | None = None,
) -> dict[str, Any] | None:
    """Parse a v1.15 2-line ``.kblob`` file (line 1 JSON key string, line 2 JSON object)."""
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return None
    head, sep, rest = text.partition("\n")
    if not sep:
        return None
    rest = rest.strip()
    if not rest:
        return None
    try:
        header_key = json.loads(head)
        if not isinstance(header_key, str) or not header_key:
            return None
        if expected_key is not None and header_key != expected_key:
            return None
        if (
            expected_filename is not None
            and encode_grokbot_kblob_name(header_key) != expected_filename
        ):
            return None
        obj = json.loads(rest)
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


def _read_slice_value(
    root: Path,
    logical_key: str,
    max_bytes: int,
    *,
    raise_on_error: bool = False,
) -> Any | None:
    obj: dict[str, Any] | None = None
    kfname = encode_grokbot_kblob_name(logical_key)
    if kfname is not None:
        kpath = root / kfname
        kraw = _read_bounded_regular_bytes(kpath, max_bytes, raise_on_error=raise_on_error)
        if kraw is not None:
            obj = _parse_kblob_object(kraw, expected_key=logical_key)
            if obj is None:
                if raise_on_error:
                    raise ValueError("malformed_kblob")
                return None
        elif _path_exists_lstat(kpath):
            if raise_on_error:
                raise OSError("unreadable_kblob")
            return None
    if obj is None:
        fname = encode_grokbot_blob_name(logical_key)
        if fname is None:
            return None
        raw = _read_bounded_regular_bytes(root / fname, max_bytes, raise_on_error=raise_on_error)
        if raw is None:
            return None
        try:
            loaded = json.loads(raw.decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            if raise_on_error:
                raise ValueError("malformed_blob")
            return None
        if not isinstance(loaded, dict):
            if raise_on_error:
                raise ValueError("malformed_blob")
            return None
        obj = loaded
    if type(obj.get("schemaVersion")) is not int or obj["schemaVersion"] != _SUPPORTED_SCHEMA_VERSION:
        if raise_on_error:
            raise ValueError("unsupported_schema_version")
        return None
    if "value" not in obj:
        if raise_on_error:
            raise ValueError("missing_slice_value")
        return None
    return obj["value"]


def read_grokbot_selection(
    *,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    deadline: float | None = None,
    raise_on_error: bool = False,
) -> GrokbotSelection | None:
    """O(1) read of ``account-slot`` + ``selection.last-agent`` without directory scanning."""
    if deadline is not None and time.monotonic() >= deadline:
        return None
    eff_home = _resolve_eff_home(home, env)
    root = _safe_persistence_root(eff_home, raise_on_error=raise_on_error)
    if root is None:
        return None
    slot = _read_slice_value(root, _KEY_ACCOUNT_SLOT, _SLICE_MAX_BYTES, raise_on_error=raise_on_error)
    if slot is None or slot == "":
        return None
    acct = _encode_account_slot(slot)
    if acct is None:
        if raise_on_error:
            raise ValueError("invalid_account_slot")
        return None
    if deadline is not None and time.monotonic() >= deadline:
        return None
    sel_key = _KEY_ACCOUNT_FMT.format(acct=acct, suffix=_SUFFIX_LAST_AGENT)
    sel_val = _read_slice_value(root, sel_key, _SLICE_MAX_BYTES, raise_on_error=raise_on_error)
    if sel_val is None:
        return None
    if not isinstance(sel_val, dict):
        if raise_on_error:
            raise ValueError("invalid_selection_value")
        return None
    raw_aid = sel_val.get("agentId")
    if raw_aid is None or raw_aid == "":
        return None
    if not isinstance(raw_aid, str) or not _AGENT_ID_RE.fullmatch(raw_aid):
        if raise_on_error:
            raise ValueError("invalid_agent_id")
        return None
    rep_key = _KEY_ACCOUNT_FMT.format(
        acct=acct, suffix=_SUFFIX_REPLICA_FMT.format(agent_id=raw_aid)
    )
    krep_name = encode_grokbot_kblob_name(rep_key)
    if krep_name is None:
        return None
    rep_path = root / krep_name
    if not _path_exists_lstat(rep_path):
        brep_name = encode_grokbot_blob_name(rep_key)
        if brep_name is not None:
            brep_path = root / brep_name
            if _path_exists_lstat(brep_path):
                rep_path = brep_path
    return GrokbotSelection(
        account_encoded=acct,
        agent_id=raw_aid.lower(),
        replica_path=rep_path,
    )


setattr(read_grokbot_selection, "_supports_raise_on_error", True)


def resolve_grokbot_desktop_session(
    *,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    deadline: float | None = None,
    selection: GrokbotSelection | None = None,
) -> SessionMatch | None:
    """Resolve the active macOS Grok Bot conversation to a ``SessionMatch`` via O(1) key lookup."""
    if deadline is not None and time.monotonic() >= deadline:
        return None
    sel = selection if selection is not None else read_grokbot_selection(
        home=home, env=env, deadline=deadline
    )
    if sel is None:
        return None
    if deadline is not None and time.monotonic() >= deadline:
        return None
    opened = _open_regular_readonly(sel.replica_path)
    if opened is None:
        return None
    fd, st = opened
    try:
        if st.st_size <= 0 or st.st_size > _REPLICA_MAX_BYTES:
            return None
        mtime = st.st_mtime
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    if deadline is not None and time.monotonic() >= deadline:
        return None
    return SessionMatch(
        cli=GROKBOT_CLI,
        session_id=sel.agent_id,
        jsonl_path=str(sel.replica_path),
        cwd="",
        matched_by=GROKBOT_MATCHED_BY,
        jsonl_mtime=mtime,
        account_scope=_account_scope_digest(sel.account_encoded),
    )


def _extract_grokbot_turn(entry: Mapping[str, Any]) -> tuple[str, str] | None:
    kind = entry.get("kind")
    if kind == "message" and entry.get("role") == "user":
        txt = entry.get("content")
        role = "user"
    elif kind == "send-message":
        msg = entry.get("message")
        if not isinstance(msg, dict) or msg.get("type") != "text":
            return None
        txt = msg.get("content")
        role = "assistant"
    else:
        return None
    if not isinstance(txt, str):
        return None
    cleaned = txt.strip()
    if not cleaned:
        return None
    if len(cleaned) > _MAX_TURN_TEXT_CHARS:
        cleaned = cleaned[-_MAX_TURN_TEXT_CHARS:].lstrip()
    return role, cleaned


def parse_grokbot_replica(
    raw: bytes,
    *,
    is_kblob: bool | None = None,
    expected_key: str | None = None,
    expected_filename: str | None = None,
) -> GrokbotReplica | None:
    """Parse a Grok Bot ``transcript.replicas.<uuid>`` ``.kblob`` or legacy ``.blob`` into strict-seq turns.

    - ``is_kblob=True`` (or ``is_kblob=None`` with ``expected_key``/``expected_filename``):
      requires 2-line ``.kblob`` format with verified line-1 key/filename hash.
    - ``is_kblob=False`` (or ``is_kblob=None`` with no key/filename expectation):
      accepts strictly legacy single-object ``.blob`` JSON (never unverified 2-line ``.kblob``).
    """
    use_kblob = (is_kblob is True) or (
        is_kblob is None and (expected_key is not None or expected_filename is not None)
    )
    obj: dict[str, Any] | None
    if use_kblob:
        if expected_key is None and expected_filename is None:
            return None
        obj = _parse_kblob_object(
            raw,
            expected_key=expected_key,
            expected_filename=expected_filename,
        )
    else:
        try:
            loaded = json.loads(raw.decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            return None
        obj = loaded if isinstance(loaded, dict) else None
    if obj is None:
        return None
    if type(obj.get("schemaVersion")) is not int or obj["schemaVersion"] != _SUPPORTED_SCHEMA_VERSION:
        return None
    val = obj.get("value")
    if not isinstance(val, dict):
        return None
    entries = val.get("entries")
    if not isinstance(entries, list):
        return None
    raw_epoch = val.get("epochHint")
    if raw_epoch is not None and not isinstance(raw_epoch, str):
        return None
    epoch = (raw_epoch or "").strip()

    min_seq = -1
    prev_seq = -1
    turns: list[tuple[int, str, str]] = []
    identities: list[tuple[int, str, int | None]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        seq = entry.get("seq")
        if type(seq) is not int or seq < 0 or seq <= prev_seq:
            return None
        if min_seq < 0:
            min_seq = seq
        prev_seq = seq
        raw_id = entry.get("id")
        entry_id = raw_id.strip() if isinstance(raw_id, str) else ""
        raw_ts = entry.get("timestampMs")
        ts_ms = raw_ts if type(raw_ts) is int else None
        identities.append((seq, entry_id, ts_ms))
        turn = _extract_grokbot_turn(entry)
        if turn is not None:
            turns.append((seq, turn[0], turn[1]))

    if len(identities) > _MAX_REPLICA_IDENTITIES:
        identities = identities[-_MAX_REPLICA_IDENTITIES:]

    return GrokbotReplica(
        epoch=epoch,
        min_seq=min_seq,
        max_seq=prev_seq,
        turns=tuple(turns),
        entry_identities=tuple(identities),
    )


__all__ = [
    "GROKBOT_BUNDLE_ID",
    "GROKBOT_CLI",
    "GROKBOT_MATCHED_BY",
    "GrokbotReplica",
    "GrokbotSelection",
    "_MAX_TURN_TEXT_CHARS",
    "_REPLICA_MAX_BYTES",
    "_SLICE_MAX_BYTES",
    "encode_grokbot_blob_name",
    "encode_grokbot_kblob_name",
    "parse_grokbot_replica",
    "read_grokbot_replica_if_changed",
    "read_grokbot_selection",
    "resolve_grokbot_desktop_session",
]
