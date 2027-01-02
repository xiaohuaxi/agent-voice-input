"""Offline unit tests for macOS Grok Bot (com.anysphere.sand) read-only session context support."""
from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.parse

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_ROOT = _REPO_ROOT / "src"
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

from agent_voice_input.app_scope import (  # noqa: E402
    GROKBOT_BUNDLE_ID,
    classify_window_category,
    is_grokbot_desktop_window,
    is_terminal_window,
)
from agent_voice_input.asr_base import BaseAsrProvider  # noqa: E402
from agent_voice_input.audio_proc import pack_pcm16_mono_wav  # noqa: E402
from agent_voice_input.config import Config, HotkeyConfig, ProviderCredentials, RefinerConfig  # noqa: E402
from agent_voice_input.daemon import VoiceInputDaemon  # noqa: E402
from agent_voice_input.daemon_pipeline import (  # noqa: E402
    PipelineResult,
    _OriginWindowProbe,
    _Stage1State,
    _build_transcript_archive_record,
    _capture_grokbot_origin_selection,
    _extract_transcript_agent_fields,
    _make_desktop_same_window_verifier,
    _resolve_pipeline_window_routing,
    _resolve_stage1_context,
    _sanitize_matched_by,
    build_pipeline_summary,
    run_pipeline_once,
    run_probe_route_request,
    run_selftest_wav_request,
)
from agent_voice_input.diagnose import mask_session_key  # noqa: E402
from agent_voice_input.llm_common import AsrContext, AsrResult  # noqa: E402
from agent_voice_input.platform_common import (  # noqa: E402
    ForegroundWindow,
    PasteOutcome,
    invoke_same_window_verifier,
)
from agent_voice_input.refiner_agy import _compute_agy_context_delta  # noqa: E402
from agent_voice_input.refiner_core import (  # noqa: E402
    BaseRefiner,
    NoopRefiner,
    RefinerResult,
    build_refiner_context_chunks,
)
from agent_voice_input.session_ctx import SessionTracker  # noqa: E402
from agent_voice_input.session_model import (  # noqa: E402
    SessionSnapshot,
    chunk_turns_for_refiner,
)
from agent_voice_input.workspace_ctx import SessionMatch  # noqa: E402
from agent_voice_input.workspace_grokbot import (  # noqa: E402
    GROKBOT_CLI,
    GROKBOT_MATCHED_BY,
    _MAX_TURN_TEXT_CHARS,
    _REPLICA_MAX_BYTES,
    _SLICE_MAX_BYTES,
    encode_grokbot_blob_name,
    encode_grokbot_kblob_name,
    parse_grokbot_replica,
    read_grokbot_replica_if_changed,
    read_grokbot_selection,
    resolve_grokbot_desktop_session,
)

_UUID_A = "11111111-2222-3333-4444-555555555555"
_UUID_B = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
_UUID_BG = "99999999-8888-7777-6666-555555555555"
_SLOT_A = "grok|user_alpha_001"
_SLOT_B = "grok|user_beta_002"


def _persist_dir(home: Path) -> Path:
    d = home / "Library" / "Application Support" / "Grok Bot" / "sand-client-persistence"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write_blob_atomic(root: Path, logical_key: str, payload: object) -> Path:
    name = encode_grokbot_blob_name(logical_key)
    assert name is not None, f"failed to encode key: {logical_key!r}"
    target = root / name
    tmp = root / f".tmp-{os.getpid()}-{time.monotonic_ns()}"
    raw = payload if isinstance(payload, bytes) else json.dumps(payload, separators=(",", ":")).encode("utf-8")
    tmp.write_bytes(raw)
    os.replace(tmp, target)
    return target


def _write_kblob_atomic(
    root: Path,
    logical_key: str,
    payload: object,
    *,
    header_key: object = None,
    raw_bytes: bytes | None = None,
    line_sep: str = "\n",
    trailing: str = "\n",
) -> Path:
    name = encode_grokbot_kblob_name(logical_key)
    assert name is not None, f"failed to encode kblob key: {logical_key!r}"
    target = root / name
    tmp = root / f".tmp-{os.getpid()}-{time.monotonic_ns()}"
    if raw_bytes is not None:
        raw = raw_bytes
    else:
        hdr = json.dumps(logical_key if header_key is None else header_key, separators=(",", ":"))
        body = (
            payload.decode("utf-8")
            if isinstance(payload, bytes)
            else json.dumps(payload, separators=(",", ":"))
        )
        raw = f"{hdr}{line_sep}{body}{trailing}".encode("utf-8")
    tmp.write_bytes(raw)
    os.replace(tmp, target)
    return target


def _user_entry(
    seq: int,
    text: str,
    *,
    rich_text: str | None = None,
    entry_id: str | None = None,
    timestamp_ms: int | None = None,
) -> dict[str, object]:
    e: dict[str, object] = {
        "id": f"t1s{seq}" if entry_id is None else entry_id,
        "seq": seq,
        "timestampMs": (1700000000000 + seq * 1000) if timestamp_ms is None else timestamp_ms,
        "kind": "message",
        "role": "user",
        "content": text,
    }
    if rich_text is not None:
        e["richText"] = rich_text
    return e


def _bot_entry(
    seq: int,
    text: str,
    *,
    msg_type: str = "text",
    entry_id: str | None = None,
    timestamp_ms: int | None = None,
) -> dict[str, object]:
    msg: dict[str, object] = {"type": msg_type}
    if msg_type == "text":
        msg["content"] = text
    elif msg_type == "widget":
        msg["widget"] = {"prompt": text, "options": ["yes", "no"]}
    elif msg_type == "auto-review-approval":
        msg["approval"] = {"summary": text, "command": "ls"}
    elif msg_type == "secret-request":
        msg["secretRequest"] = {"label": text}
    return {
        "id": f"t1s{seq}" if entry_id is None else entry_id,
        "seq": seq,
        "timestampMs": (1700000000000 + seq * 1000) if timestamp_ms is None else timestamp_ms,
        "kind": "send-message",
        "message": msg,
    }


def _event_entry(
    seq: int,
    *,
    entry_id: str | None = None,
    timestamp_ms: int | None = None,
) -> dict[str, object]:
    return {
        "id": f"event-{seq}" if entry_id is None else entry_id,
        "seq": seq,
        "timestampMs": (1700000000000 + seq * 1000) if timestamp_ms is None else timestamp_ms,
        "kind": "event",
        "event": {"type": "automation-changed", "action": "updated"},
    }


def _attachment_entry(seq: int) -> dict[str, object]:
    return {
        "id": f"att-{seq}",
        "seq": seq,
        "timestampMs": 1700000000000 + seq * 1000,
        "kind": "user-attachment",
        "file_name": "notes.txt",
        "byteSize": 128,
    }


def _make_replica_doc(
    entries: list[dict[str, object]],
    *,
    epoch: str = "epoch-1:0",
    schema_version: object = 1,
    persisted_at: int = 1700000999000,
) -> dict[str, object]:
    last_seq = (
        entries[-1]["seq"]
        if entries and isinstance(entries[-1], dict) and "seq" in entries[-1]
        else 0
    )
    return {
        "schemaVersion": schema_version,
        "value": {
            "entries": entries,
            "epochHint": epoch,
            "acceptedSequenceHint": last_seq,
            "persistedAt": persisted_at,
        },
    }


def _setup_grokbot_env(
    home: Path,
    *,
    slot: str = _SLOT_A,
    agent_id: str = _UUID_A,
    entries: list[dict[str, object]] | None = None,
    epoch: str = "epoch-1:0",
) -> Path:
    root = _persist_dir(home)
    _write_blob_atomic(
        root,
        "sand.client.slice.client-meta.account-slot",
        {"schemaVersion": 1, "value": slot},
    )
    acct = urllib.parse.quote(slot, safe="!'()*")
    _write_blob_atomic(
        root,
        f"sand.client.slice.account.{acct}.selection.last-agent",
        {"schemaVersion": 1, "value": {"agentId": agent_id}},
    )
    rep_key = f"sand.client.slice.account.{acct}.transcript.replicas.{agent_id}"
    if entries is not None:
        return _write_blob_atomic(root, rep_key, _make_replica_doc(entries, epoch=epoch))
    name = encode_grokbot_blob_name(rep_key)
    assert name is not None
    return root / name


def _voiced_wav(duration_ms: int = 450, amp: int = 6000) -> bytes:
    n_samples = int(16000 * duration_ms / 1000)
    pcm = bytearray()
    for i in range(n_samples):
        val = amp if (i // 32) % 2 == 0 else -amp
        pcm.extend(int(val).to_bytes(2, "little", signed=True))
    return pack_pcm16_mono_wav(bytes(pcm), sample_rate=16000)


class _DummyAsr(BaseAsrProvider):
    provider_name = "dashscope"

    def __init__(self, text: str = "测试口述内容") -> None:
        self.text = text
        self.seen_contexts: list[AsrContext | None] = []

    def transcribe(
        self,
        wav_bytes: bytes,
        context: AsrContext | None = None,
        *,
        is_cancelled: object = None,
        **_kw: object,
    ) -> AsrResult:
        del wav_bytes, is_cancelled
        self.seen_contexts.append(context)
        return AsrResult(text=self.text, provider="dashscope", model="qwen3-asr-flash", latency_ms=5)


class _RecordingPlatform:
    def __init__(self, fg: ForegroundWindow) -> None:
        self.fg = fg
        self.deliver_calls: list[tuple[str, ForegroundWindow, bool]] = []

    def get_foreground_window(self) -> ForegroundWindow:
        return self.fg

    def deliver_text(
        self,
        text: str,
        origin_window: ForegroundWindow,
        *,
        same_window_verifier: object = None,
        **_kw: object,
    ) -> PasteOutcome:
        ok = not origin_window.origin_drifted
        if ok and callable(same_window_verifier):
            ok = bool(same_window_verifier(self.fg))
        self.deliver_calls.append((text, origin_window, ok))
        if not ok:
            return PasteOutcome(pasted=False, clipboard=True, reason="focus_changed")
        return PasteOutcome(pasted=True, clipboard=False, reason="pasted")


class TestGrokbotBase32AndAppScope(unittest.TestCase):
    def test_base32_known_vector_and_js_encode_uri_component_alignment(self) -> None:
        key = "sand.client.slice.client-meta.account-slot"
        expected = (
            "onqw4zbomnwgszlooqxhg3djmnss4y3mnfsw45bnnvsxiyjomfrwg33vnz2c243mn52a.blob"
        )
        encoded = encode_grokbot_blob_name(key)
        self.assertEqual(encoded, expected)

        # Verify JS encodeURIComponent() alignment: !'()*~-_. remain unescaped while |@/ are encoded
        special_slot = "grok|user!(alpha)'*test~-_.@example.com"
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            _setup_grokbot_env(
                home,
                slot=special_slot,
                agent_id=_UUID_A,
                entries=[_user_entry(1, "special slot message")],
            )
            sel = read_grokbot_selection(home=home)
            self.assertIsNotNone(sel)
            assert sel is not None
            self.assertEqual(
                sel.account_encoded,
                "grok%7Cuser!(alpha)'*test~-_.%40example.com",
            )
            match = resolve_grokbot_desktop_session(home=home)
            self.assertIsNotNone(match)
            assert match is not None
            self.assertEqual(match.session_id, _UUID_A)

    def test_base32_invalid_inputs(self) -> None:
        self.assertIsNone(encode_grokbot_blob_name(""))
        self.assertIsNone(encode_grokbot_blob_name("\ud800"))
        self.assertIsNone(encode_grokbot_blob_name("x" * 200))  # > 255 base32 chars
        self.assertIsNone(encode_grokbot_kblob_name(""))
        self.assertIsNone(encode_grokbot_kblob_name("\ud800"))

    def test_kblob_exact_sha256_base32_hash_and_long_key_support(self) -> None:
        key = "sand.client.slice.client-meta.account-slot"
        expected = (
            base64.b32encode(hashlib.sha256(key.encode("utf-8")).digest())
            .decode("ascii")
            .lower()
            .rstrip("=")
            + ".kblob"
        )
        encoded = encode_grokbot_kblob_name(key)
        self.assertEqual(encoded, expected)
        assert encoded is not None
        self.assertEqual(len(encoded), 58)  # 52 unpadded SHA-256 base32 chars + ".kblob"
        # Long keys (>255 raw base32 bytes) still produce fixed 58-char .kblob filenames
        long_key = f"sand.client.slice.account.{'a' * 200}.transcript.replicas.{_UUID_A}"
        self.assertIsNone(encode_grokbot_blob_name(long_key))
        long_kblob = encode_grokbot_kblob_name(long_key)
        self.assertIsNotNone(long_kblob)
        assert long_kblob is not None
        self.assertEqual(len(long_kblob), 58)

    def test_kblob_mixed_layout_precedence_header_validation_and_corrupt_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = _persist_dir(home)
            acct = urllib.parse.quote(_SLOT_A, safe="!'()*")
            sel_key = f"sand.client.slice.account.{acct}.selection.last-agent"
            rep_key_a = f"sand.client.slice.account.{acct}.transcript.replicas.{_UUID_A}"
            rep_key_b = f"sand.client.slice.account.{acct}.transcript.replicas.{_UUID_B}"

            # 1) Real v1.15 mixed layout: account-slot still in .blob, selection & replica in .kblob
            #    with CRLF + blank line + trailing newline tolerance
            _write_blob_atomic(
                root,
                "sand.client.slice.client-meta.account-slot",
                {"schemaVersion": 1, "value": _SLOT_A},
            )
            _write_kblob_atomic(
                root,
                sel_key,
                {"schemaVersion": 1, "value": {"agentId": _UUID_A}},
                line_sep="\r\n\r\n",
                trailing="\r\n\n",
            )
            rep_kblob = _write_kblob_atomic(
                root,
                rep_key_a,
                _make_replica_doc([_user_entry(1, "kblob mixed user"), _bot_entry(2, "kblob reply")], epoch="ep-kb"),
                line_sep="\n\n",
                trailing="\n\n",
            )

            # Seed stale legacy .blob files pointing to Bot B and stale turns -> .kblob MUST win!
            _write_blob_atomic(
                root,
                sel_key,
                {"schemaVersion": 1, "value": {"agentId": _UUID_B}},
            )
            _write_blob_atomic(
                root,
                rep_key_a,
                _make_replica_doc([_user_entry(1, "stale legacy blob turn")], epoch="ep-stale"),
            )

            with mock.patch("os.scandir", side_effect=AssertionError("must not scan dir")), mock.patch(
                "os.listdir", side_effect=AssertionError("must not list dir")
            ):
                sel = read_grokbot_selection(home=home)
                match = resolve_grokbot_desktop_session(home=home)

            self.assertIsNotNone(sel)
            assert sel is not None
            self.assertEqual(sel.agent_id, _UUID_A)
            self.assertEqual(sel.replica_path, rep_kblob)
            self.assertIsNotNone(match)
            assert match is not None
            self.assertEqual(match.session_id, _UUID_A)
            self.assertEqual(Path(match.jsonl_path), rep_kblob)

            # SessionTracker ingests .kblob replica, enforces O(1) stat cache, and tracks updates
            tracker = SessionTracker(home_dir=home, env={"HOME": str(home)})
            snap1 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(
                snap1.clean_turns,
                (("user", "kblob mixed user"), ("assistant", "kblob reply")),
            )
            with mock.patch(
                "agent_voice_input.session_ctx.parse_grokbot_replica",
                side_effect=AssertionError("O(1) stat shortcut must skip kblob re-parse"),
            ):
                snap_cached = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(snap_cached.clean_turns, snap1.clean_turns)

            # Update .kblob replica atomically -> incremental sync picks up new turn
            _write_kblob_atomic(
                root,
                rep_key_a,
                _make_replica_doc(
                    [
                        _user_entry(1, "kblob mixed user"),
                        _bot_entry(2, "kblob reply"),
                        _user_entry(3, "kblob follow-up"),
                    ],
                    epoch="ep-kb",
                ),
            )
            snap2 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(len(snap2.clean_turns), 3)
            self.assertEqual(snap2.clean_turns[-1], ("user", "kblob follow-up"))

            # Direct parse_grokbot_replica strict .kblob vs legacy .blob separation (P2-3)
            kblob_raw = rep_kblob.read_bytes()
            # Unverified default / is_kblob=False / is_kblob=True without key/filename MUST reject .kblob
            self.assertIsNone(parse_grokbot_replica(kblob_raw))
            self.assertIsNone(parse_grokbot_replica(kblob_raw, is_kblob=False))
            self.assertIsNone(parse_grokbot_replica(kblob_raw, is_kblob=True))
            rep_by_key = parse_grokbot_replica(kblob_raw, is_kblob=True, expected_key=rep_key_a)
            self.assertIsNotNone(rep_by_key)
            assert rep_by_key is not None
            self.assertEqual(len(rep_by_key.turns), 3)
            self.assertIsNotNone(
                parse_grokbot_replica(kblob_raw, is_kblob=True, expected_filename=rep_kblob.name)
            )
            self.assertIsNotNone(parse_grokbot_replica(kblob_raw, expected_key=rep_key_a))
            self.assertIsNotNone(parse_grokbot_replica(kblob_raw, expected_filename=rep_kblob.name))
            # Key or filename hash mismatch rejected
            self.assertIsNone(parse_grokbot_replica(kblob_raw, is_kblob=True, expected_key=rep_key_b))
            self.assertIsNone(
                parse_grokbot_replica(
                    kblob_raw,
                    is_kblob=True,
                    expected_filename=encode_grokbot_kblob_name(rep_key_b),
                )
            )
            # Raw 1-line .blob content masquerading inside a .kblob file is rejected when filename checked
            raw_blob_doc = json.dumps(
                _make_replica_doc([_user_entry(1, "no header line")])
            ).encode("utf-8")
            self.assertIsNone(
                parse_grokbot_replica(raw_blob_doc, is_kblob=True, expected_filename=rep_kblob.name)
            )

            # Corrupt .kblob replica preserves prior SessionTracker state safely
            _write_kblob_atomic(
                root,
                rep_key_a,
                _make_replica_doc([_user_entry(1, "wrong header")]),
                header_key=rep_key_b,
            )
            snap_after_mismatch = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(snap_after_mismatch.clean_turns, snap2.clean_turns)

            # Legacy .blob path MUST NOT accept 2-line .kblob content (e.g. Bot B header injected into Bot A .blob)
            blob_only_home = Path(td) / "blob_rejects_kblob_home"
            blob_only_root = _persist_dir(blob_only_home)
            _write_blob_atomic(
                blob_only_root,
                "sand.client.slice.client-meta.account-slot",
                {"schemaVersion": 1, "value": _SLOT_A},
            )
            _write_blob_atomic(
                blob_only_root,
                sel_key,
                {"schemaVersion": 1, "value": {"agentId": _UUID_A}},
            )
            b_kblob_bytes = (
                json.dumps(rep_key_b)
                + "\n"
                + json.dumps(_make_replica_doc([_user_entry(1, "Bot B secret in A .blob")]))
                + "\n"
            ).encode("utf-8")
            _write_blob_atomic(blob_only_root, rep_key_a, b_kblob_bytes)
            blob_match = resolve_grokbot_desktop_session(home=blob_only_home)
            self.assertIsNotNone(blob_match)
            assert blob_match is not None
            self.assertTrue(blob_match.jsonl_path.endswith(".blob"))
            blob_tracker = SessionTracker(home_dir=blob_only_home, env={"HOME": str(blob_only_home)})
            blob_snap = blob_tracker.sync_ide_session(blob_match, include_git_info=False)
            self.assertEqual(blob_snap.clean_turns, ())

            # 2) Line-1 header mismatch on selection .kblob MUST be rejected (does NOT fall back to stale .blob!)
            _write_kblob_atomic(
                root,
                sel_key,
                {"schemaVersion": 1, "value": {"agentId": _UUID_A}},
                header_key="sand.client.slice.account.wrong.selection.last-agent",
            )
            self.assertIsNone(read_grokbot_selection(home=home))

            # 3) Malformed .kblob payloads & non-regular/symlink .kblob rejected cleanly
            bad_kblobs: list[bytes] = [
                b'"only-one-line"',
                json.dumps(sel_key).encode("utf-8") + b"\n   \n",
                b'123\n{"schemaVersion":1,"value":{"agentId":"' + _UUID_A.encode("ascii") + b'"}}',
                b'""\n{"schemaVersion":1,"value":{"agentId":"' + _UUID_A.encode("ascii") + b'"}}',
                b"\xff\xfe\n{}",
                json.dumps(sel_key).encode("utf-8") + b"\n{corrupt",
                json.dumps(sel_key).encode("utf-8") + b"\n[1,2,3]",
                json.dumps(sel_key).encode("utf-8")
                + b'\n{"schemaVersion":1,"value":{"agentId":"'
                + _UUID_A.encode("ascii")
                + b'"}}\nextra_garbage',
            ]
            for bad_raw in bad_kblobs:
                _write_kblob_atomic(root, sel_key, {}, raw_bytes=bad_raw)
                self.assertIsNone(read_grokbot_selection(home=home), msg=repr(bad_raw))

            sel_kpath = root / (encode_grokbot_kblob_name(sel_key) or "")
            # Empty 0-byte .kblob rejected (no fallback to stale .blob)
            sel_kpath.write_bytes(b"")
            self.assertIsNone(read_grokbot_selection(home=home))
            # Symlinked .kblob rejected (no fallback to stale .blob)
            real_sel = Path(td) / "outside_sel.kblob"
            real_sel.write_bytes(
                (json.dumps(sel_key) + '\n{"schemaVersion":1,"value":{"agentId":"' + _UUID_A + '"}}\n').encode("utf-8")
            )
            sel_kpath.unlink()
            sel_kpath.symlink_to(real_sel)
            self.assertIsNone(read_grokbot_selection(home=home))
            # Removing .kblob cleanly falls back to legacy .blob
            sel_kpath.unlink()
            sel_fallback = read_grokbot_selection(home=home)
            self.assertIsNotNone(sel_fallback)
            assert sel_fallback is not None
            self.assertEqual(sel_fallback.agent_id, _UUID_B)

            # 4) Account-slot in .kblob with long account name (>255 raw base32 bytes) works end-to-end
            long_home = Path(td) / "long_acct_home"
            long_root = _persist_dir(long_home)
            long_slot = "grok|" + ("u" * 200)
            long_acct = urllib.parse.quote(long_slot, safe="!'()*")
            _write_kblob_atomic(
                long_root,
                "sand.client.slice.client-meta.account-slot",
                {"schemaVersion": 1, "value": long_slot},
            )
            _write_kblob_atomic(
                long_root,
                f"sand.client.slice.account.{long_acct}.selection.last-agent",
                {"schemaVersion": 1, "value": {"agentId": _UUID_A}},
            )
            _write_kblob_atomic(
                long_root,
                f"sand.client.slice.account.{long_acct}.transcript.replicas.{_UUID_A}",
                _make_replica_doc([_user_entry(1, "long account kblob works")]),
            )
            long_match = resolve_grokbot_desktop_session(home=long_home)
            self.assertIsNotNone(long_match)
            assert long_match is not None
            self.assertEqual(long_match.session_id, _UUID_A)
            self.assertTrue(long_match.jsonl_path.endswith(".kblob"))

    def test_app_scope_grokbot_classification(self) -> None:
        grok_bid = ForegroundWindow(10, "Grok Bot", "Grok Bot", bundle_id=GROKBOT_BUNDLE_ID)
        grok_upper = ForegroundWindow(11, "Electron", "Chat", bundle_id="COM.ANYSPHERE.SAND")
        grok_proc = ForegroundWindow(12, "Grok Bot", "Grok Bot")
        grok_proc_app = ForegroundWindow(13, "Grok Bot.app", "Chat")
        other_bid = ForegroundWindow(14, "Grok Bot", "Grok Bot", bundle_id="com.example.other")
        other_proc = ForegroundWindow(15, "Slack", "General")
        term_win = ForegroundWindow(
            16, "ghostty", "Grok Bot", bundle_id="com.mitchellh.ghostty"
        )

        self.assertTrue(is_grokbot_desktop_window(grok_bid))
        self.assertTrue(is_grokbot_desktop_window(grok_upper))
        self.assertTrue(is_grokbot_desktop_window(grok_proc))
        self.assertTrue(is_grokbot_desktop_window(grok_proc_app))
        self.assertFalse(is_grokbot_desktop_window(other_bid))
        self.assertFalse(is_grokbot_desktop_window(other_proc))
        self.assertFalse(is_grokbot_desktop_window(term_win))
        self.assertEqual(
            classify_window_category(grok_bid, is_terminal=is_terminal_window),
            "general_gui",
        )


class TestGrokbotResolverAndParser(unittest.TestCase):
    def test_o1_resolution_percent_encoding_and_ignores_newer_bg_bot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = _persist_dir(home)
            rep_a = _setup_grokbot_env(
                home,
                slot=_SLOT_A,
                agent_id=_UUID_A,
                entries=[_user_entry(1, "hello from A")],
            )
            # Place a decoy unencoded '|' selection file pointing to _UUID_B -> must be ignored
            _write_blob_atomic(
                root,
                f"sand.client.slice.account.{_SLOT_A}.selection.last-agent",
                {"schemaVersion": 1, "value": {"agentId": _UUID_B}},
            )
            # Place a background scheduled bot with a much newer mtime & higher seq
            acct = urllib.parse.quote(_SLOT_A, safe="")
            rep_bg = _write_blob_atomic(
                root,
                f"sand.client.slice.account.{acct}.transcript.replicas.{_UUID_BG}",
                _make_replica_doc([_bot_entry(9999, "background cron alert")]),
            )
            future_ts = time.time() + 3600
            os.utime(rep_bg, (future_ts, future_ts))

            with mock.patch("os.scandir", side_effect=AssertionError("must not scan dir")), mock.patch(
                "os.listdir", side_effect=AssertionError("must not list dir")
            ):
                match = resolve_grokbot_desktop_session(home=home)

            self.assertIsNotNone(match)
            assert match is not None
            self.assertEqual(match.cli, GROKBOT_CLI)
            self.assertEqual(match.session_id, _UUID_A)
            self.assertEqual(match.session_key, f"grokbot:{_UUID_A}")
            self.assertEqual(match.cwd, "")
            self.assertEqual(match.matched_by, GROKBOT_MATCHED_BY)
            self.assertEqual(Path(match.jsonl_path), rep_a)

    def test_uppercase_uuid_selection_normalizes_session_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            upper_uuid = _UUID_B.upper()
            _setup_grokbot_env(
                home,
                agent_id=upper_uuid,
                entries=[_user_entry(1, "hi")],
            )
            match = resolve_grokbot_desktop_session(home=home)
            self.assertIsNotNone(match)
            assert match is not None
            self.assertEqual(match.session_id, _UUID_B)

    def test_env_home_resolution_and_deadline_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            _setup_grokbot_env(home, entries=[_user_entry(1, "via env")])
            match = resolve_grokbot_desktop_session(env={"HOME": str(home)})
            self.assertIsNotNone(match)
            expired = time.monotonic() - 1.0
            self.assertIsNone(resolve_grokbot_desktop_session(home=home, deadline=expired))
            self.assertIsNone(read_grokbot_selection(home=home, deadline=expired))

    def test_validation_rejects_bad_slices_symlinks_dirs_sizes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self.assertIsNone(resolve_grokbot_desktop_session(home=home))

            # Symlinked persistence dir rejected
            app_sup = home / "Library" / "Application Support" / "Grok Bot"
            app_sup.mkdir(parents=True)
            real_target = Path(td) / "outside"
            real_target.mkdir()
            (app_sup / "sand-client-persistence").symlink_to(real_target)
            self.assertIsNone(read_grokbot_selection(home=home))

        # Invalid agentIds, schema versions, account slots, corrupt JSON, sizes, symlinked blob, dir blob
        bad_agent_ids: list[object] = [
            "../etc/passwd",
            "",
            None,
            123,
            f"{_UUID_A}-extra",
            "not-a-uuid",
        ]
        for bad_aid in bad_agent_ids:
            with tempfile.TemporaryDirectory() as td:
                home = Path(td)
                root = _persist_dir(home)
                _write_blob_atomic(
                    root,
                    "sand.client.slice.client-meta.account-slot",
                    {"schemaVersion": 1, "value": _SLOT_A},
                )
                acct = urllib.parse.quote(_SLOT_A, safe="")
                _write_blob_atomic(
                    root,
                    f"sand.client.slice.account.{acct}.selection.last-agent",
                    {"schemaVersion": 1, "value": {"agentId": bad_aid}},
                )
                self.assertIsNone(read_grokbot_selection(home=home), f"failed for {bad_aid!r}")

        bad_slots: list[object] = ["", "   ", 123, "bad\nslot", "a" * 600]
        for bad_slot in bad_slots:
            with tempfile.TemporaryDirectory() as td:
                home = Path(td)
                root = _persist_dir(home)
                _write_blob_atomic(
                    root,
                    "sand.client.slice.client-meta.account-slot",
                    {"schemaVersion": 1, "value": bad_slot},
                )
                self.assertIsNone(read_grokbot_selection(home=home), f"failed for {bad_slot!r}")

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = _persist_dir(home)
            # Unsupported schemaVersion (2 and bool True)
            for bad_ver in (2, True, "1"):
                _write_blob_atomic(
                    root,
                    "sand.client.slice.client-meta.account-slot",
                    {"schemaVersion": bad_ver, "value": _SLOT_A},
                )
                self.assertIsNone(read_grokbot_selection(home=home))

            # Missing value key / non-dict / bad JSON / invalid UTF-8 / oversized > 64KiB
            for raw_payload in (
                json.dumps({"schemaVersion": 1}).encode("utf-8"),
                b"[1,2,3]",
                b"{corrupt",
                b"\xff\xfe\xfd",
                b"{" + b" " * (_SLICE_MAX_BYTES + 10) + b"}",
            ):
                _write_blob_atomic(
                    root,
                    "sand.client.slice.client-meta.account-slot",
                    raw_payload,
                )
                self.assertIsNone(read_grokbot_selection(home=home))

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            rep_path = _setup_grokbot_env(home, entries=[_user_entry(1, "ok")])
            # 0-byte replica rejected
            rep_path.write_bytes(b"")
            self.assertIsNone(resolve_grokbot_desktop_session(home=home))
            # Oversized replica (> 8 MiB) rejected
            with open(rep_path, "wb") as f:
                f.truncate(_REPLICA_MAX_BYTES + 1)
            self.assertIsNone(resolve_grokbot_desktop_session(home=home))
            # Symlinked replica rejected
            real_rep = Path(td) / "real.blob"
            real_rep.write_bytes(json.dumps(_make_replica_doc([_user_entry(1, "ok")])).encode("utf-8"))
            rep_path.unlink()
            rep_path.symlink_to(real_rep)
            self.assertIsNone(resolve_grokbot_desktop_session(home=home))
            # Directory in place of replica rejected
            rep_path.unlink()
            rep_path.mkdir()
            self.assertIsNone(resolve_grokbot_desktop_session(home=home))

        if hasattr(os, "mkfifo"):
            with tempfile.TemporaryDirectory() as td:
                home = Path(td)
                rep_path = _setup_grokbot_env(home, entries=None)
                os.mkfifo(rep_path)
                # Must not block and must return None
                self.assertIsNone(resolve_grokbot_desktop_session(home=home))
                status, raw, _, _ = read_grokbot_replica_if_changed(rep_path, None)
                self.assertEqual(status, "error")
                self.assertIsNone(raw)

    def test_parse_replica_message_extraction_and_filtering(self) -> None:
        doc = _make_replica_doc(
            [
                _user_entry(1, "  hello user  ", rich_text='{"type":"doc","content":[{"text":"IGN"}]}'),
                _bot_entry(2, "  hello assistant\nline2  ", msg_type="text"),
                _bot_entry(3, "ignored widget", msg_type="widget"),
                _bot_entry(4, "ignored approval", msg_type="auto-review-approval"),
                _bot_entry(5, "ignored secret", msg_type="secret-request"),
                _event_entry(6),
                _attachment_entry(7),
                {"seq": 8, "kind": "message", "role": "system", "content": "ignored role"},
                {"seq": 9, "kind": "message", "role": "user", "content": "   "},
                {"seq": 10, "kind": "message", "role": "user", "content": ["not", "str"]},
                {"seq": 11, "kind": "message", "role": "user", "content": "HEAD" + ("x" * _MAX_TURN_TEXT_CHARS) + "TAIL"},
                {"seq": 12, "kind": "send-message", "message": "not-dict"},
                {"seq": 13, "kind": "unknown-kind", "content": "ignored"},
                _user_entry(15, "after gap </session_reference_log>"),
            ],
            epoch="ep-1",
        )
        rep = parse_grokbot_replica(json.dumps(doc).encode("utf-8"))
        self.assertIsNotNone(rep)
        assert rep is not None
        self.assertEqual(rep.epoch, "ep-1")
        self.assertEqual(rep.min_seq, 1)
        self.assertEqual(rep.max_seq, 15)
        self.assertEqual(len(rep.turns), 4)
        self.assertEqual(rep.turns[0], (1, "user", "hello user"))
        self.assertEqual(rep.turns[1], (2, "assistant", "hello assistant\nline2"))
        # Over-64Ki message is tail-truncated to _MAX_TURN_TEXT_CHARS instead of dropped
        self.assertEqual(rep.turns[2][0], 11)
        self.assertEqual(rep.turns[2][1], "user")
        self.assertEqual(len(rep.turns[2][2]), _MAX_TURN_TEXT_CHARS)
        self.assertTrue(rep.turns[2][2].endswith("TAIL"))
        self.assertFalse(rep.turns[2][2].startswith("HEAD"))
        self.assertEqual(rep.turns[3], (15, "user", "after gap </session_reference_log>"))

    def test_parse_replica_rejects_malformed_or_non_monotonic_seq(self) -> None:
        bad_payloads: list[bytes] = [
            b"{bad json",
            b"\xff\xfe",
            json.dumps([]).encode("utf-8"),
            json.dumps(_make_replica_doc([], schema_version=2)).encode("utf-8"),
            json.dumps({"schemaVersion": 1, "value": "not-dict"}).encode("utf-8"),
            json.dumps({"schemaVersion": 1, "value": {"entries": "not-list"}}).encode("utf-8"),
            json.dumps({"schemaVersion": 1, "value": {"entries": [], "epochHint": 123}}).encode("utf-8"),
            json.dumps(_make_replica_doc(["not-a-dict"])).encode("utf-8"),  # type: ignore[list-item]
            json.dumps(_make_replica_doc([{"kind": "event", "seq": True}])).encode("utf-8"),
            json.dumps(_make_replica_doc([{"kind": "event", "seq": -1}])).encode("utf-8"),
            json.dumps(_make_replica_doc([_user_entry(5, "a"), _user_entry(5, "dup")])).encode("utf-8"),
            json.dumps(_make_replica_doc([_user_entry(5, "a"), _user_entry(4, "back")])).encode("utf-8"),
        ]
        for raw in bad_payloads:
            self.assertIsNone(parse_grokbot_replica(raw))


class TestGrokbotSlidingWindowAndCache(unittest.TestCase):
    def test_200_entry_sliding_window_atomic_rename_preserves_sealed_50k_chunks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            # 200 turns * ~600 chars = ~120K chars -> generates >= 2 sealed 50K chunks
            all_entries = [
                _user_entry(i, f"turn-{i:04d} " + ("alpha_beta_gamma " * 35))
                if i % 2 == 0
                else _bot_entry(i, f"reply-{i:04d} " + ("delta_epsilon_zeta " * 35))
                for i in range(215)
            ]
            rep_path = _setup_grokbot_env(home, entries=all_entries[:200], epoch="ep-slide")
            inode_1 = rep_path.stat().st_ino
            tracker = SessionTracker(home_dir=home)
            match = resolve_grokbot_desktop_session(home=home)
            assert match is not None

            snap1 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(len(snap1.clean_turns), 200)
            gen1 = snap1.generation
            chunks1 = chunk_turns_for_refiner(snap1.clean_turns)
            self.assertGreaterEqual(len(chunks1), 3)

            # Second sync with unchanged file hits O(1) verified_stat shortcut (zero JSON parse)
            with mock.patch(
                "agent_voice_input.session_ctx.parse_grokbot_replica",
                side_effect=AssertionError("O(1) shortcut should skip parse"),
            ):
                snap_cached = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(snap_cached.clean_turns, snap1.clean_turns)

            # Slide window to 5..204 via atomic rename (new inode!)
            _write_blob_atomic(
                _persist_dir(home),
                f"sand.client.slice.account.{urllib.parse.quote(_SLOT_A, safe='')}.transcript.replicas.{_UUID_A}",
                _make_replica_doc(all_entries[5:205], epoch="ep-slide"),
            )
            inode_2 = rep_path.stat().st_ino
            self.assertNotEqual(inode_1, inode_2)

            snap2 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(snap2.generation, gen1)
            self.assertEqual(len(snap2.clean_turns), 205)
            self.assertEqual(snap2.clean_turns[:200], snap1.clean_turns)

            chunks2 = chunk_turns_for_refiner(snap2.clean_turns)
            # Sealed prefix chunks (all chunks except the growing tail chunk) are byte-identical!
            self.assertEqual(chunks2[: len(chunks1) - 1], chunks1[:-1])

            # Slide again to 10..209 -> sealed chunks remain byte-identical via refiner context builder
            cfg = Config()
            blocks_before, _ = build_refiner_context_chunks(
                cfg, session_key=match.state_key, tracker=tracker, workspace_cwd=""
            )
            quoted_slot = urllib.parse.quote(_SLOT_A, safe="!'()*")
            _write_blob_atomic(
                _persist_dir(home),
                f"sand.client.slice.account.{quoted_slot}.transcript.replicas.{_UUID_A}",
                _make_replica_doc(all_entries[10:210], epoch="ep-slide"),
            )
            snap3 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(snap3.generation, gen1)
            self.assertEqual(len(snap3.clean_turns), 210)
            blocks_after, _ = build_refiner_context_chunks(
                cfg, session_key=match.state_key, tracker=tracker, workspace_cwd=""
            )
            self.assertEqual(blocks_after[: len(blocks_before) - 1], blocks_before[:-1])

    def test_streaming_tail_inplace_update_preserves_sealed_50k_chunks_without_duplication(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            acct = urllib.parse.quote(_SLOT_A, safe="")
            rep_key = f"sand.client.slice.account.{acct}.transcript.replicas.{_UUID_A}"
            root = _persist_dir(home)

            # Build 199 turns (~120K chars -> >= 2 sealed 50K chunks) + streaming tail at seq=199
            base_entries = [
                _user_entry(i, f"turn-{i:04d} " + ("alpha_beta_gamma " * 35))
                if i % 2 == 0
                else _bot_entry(i, f"reply-{i:04d} " + ("delta_epsilon_zeta " * 35))
                for i in range(199)
            ]
            _setup_grokbot_env(
                home,
                entries=[*base_entries, _bot_entry(199, "Streaming part 1")],
                epoch="ep-stream",
            )
            tracker = SessionTracker(home_dir=home)
            match = resolve_grokbot_desktop_session(home=home)
            assert match is not None

            snap1 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(len(snap1.clean_turns), 200)
            self.assertEqual(snap1.clean_turns[-1], ("assistant", "Streaming part 1"))
            gen1 = snap1.generation
            chunks1 = chunk_turns_for_refiner(snap1.clean_turns)
            self.assertGreaterEqual(len(chunks1), 3)
            cfg = Config()
            blocks1, _ = build_refiner_context_chunks(
                cfg, session_key=match.state_key, tracker=tracker, workspace_cwd=""
            )

            # 1) Tail grows in place on same seq=199 -> updates clean_turns[-1], no duplicate, same sealed chunks
            _write_blob_atomic(
                root,
                rep_key,
                _make_replica_doc(
                    [*base_entries, _bot_entry(199, "Streaming part 1 + part 2")],
                    epoch="ep-stream",
                ),
            )
            snap2 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(snap2.generation, gen1)
            self.assertEqual(len(snap2.clean_turns), 200)
            self.assertEqual(snap2.clean_turns[:-1], snap1.clean_turns[:-1])
            self.assertEqual(snap2.clean_turns[-1], ("assistant", "Streaming part 1 + part 2"))
            chunks2 = chunk_turns_for_refiner(snap2.clean_turns)
            self.assertEqual(chunks2[: len(chunks1) - 1], chunks1[:-1])
            blocks2, _ = build_refiner_context_chunks(
                cfg, session_key=match.state_key, tracker=tracker, workspace_cwd=""
            )
            self.assertEqual(blocks2[: len(blocks1) - 1], blocks1[:-1])

            # 2) Same snapshot finishes seq=199 AND adds new user turn seq=200 (sliding off seq=0)
            _write_blob_atomic(
                root,
                rep_key,
                _make_replica_doc(
                    [
                        *base_entries[1:],
                        _bot_entry(199, "Streaming part 1 + part 2 + final"),
                        _user_entry(200, "follow-up question"),
                    ],
                    epoch="ep-stream",
                ),
            )
            snap3 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(snap3.generation, gen1)
            self.assertEqual(len(snap3.clean_turns), 201)
            self.assertEqual(snap3.clean_turns[-2], ("assistant", "Streaming part 1 + part 2 + final"))
            self.assertEqual(snap3.clean_turns[-1], ("user", "follow-up question"))
            chunks3 = chunk_turns_for_refiner(snap3.clean_turns)
            self.assertEqual(chunks3[: len(chunks1) - 1], chunks1[:-1])

            # 3) Streaming reply starting as empty placeholder at seq=202 -> then grows at seq=202
            _write_blob_atomic(
                root,
                rep_key,
                _make_replica_doc(
                    [
                        *base_entries[3:],
                        _bot_entry(199, "Streaming part 1 + part 2 + final"),
                        _user_entry(200, "follow-up question"),
                        _event_entry(201),
                        _bot_entry(202, "   "),
                    ],
                    epoch="ep-stream",
                ),
            )
            snap4 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(snap4.generation, gen1)
            self.assertEqual(len(snap4.clean_turns), 201)

            _write_blob_atomic(
                root,
                rep_key,
                _make_replica_doc(
                    [
                        *base_entries[3:],
                        _bot_entry(199, "Streaming part 1 + part 2 + final"),
                        _user_entry(200, "follow-up question"),
                        _event_entry(201),
                        _bot_entry(202, "first tokens"),
                    ],
                    epoch="ep-stream",
                ),
            )
            snap5 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(snap5.generation, gen1)
            self.assertEqual(len(snap5.clean_turns), 202)
            self.assertEqual(snap5.clean_turns[-1], ("assistant", "first tokens"))

            _write_blob_atomic(
                root,
                rep_key,
                _make_replica_doc(
                    [
                        *base_entries[3:],
                        _bot_entry(199, "Streaming part 1 + part 2 + final"),
                        _user_entry(200, "follow-up question"),
                        _event_entry(201),
                        _bot_entry(202, "first tokens + complete"),
                    ],
                    epoch="ep-stream",
                ),
            )
            snap6 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(snap6.generation, gen1)
            self.assertEqual(len(snap6.clean_turns), 202)
            self.assertEqual(snap6.clean_turns[-1], ("assistant", "first tokens + complete"))

    def test_seq_skips_gaps_reset_epoch_switch_and_corrupt_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            acct = urllib.parse.quote(_SLOT_A, safe="")
            rep_key = f"sand.client.slice.account.{acct}.transcript.replicas.{_UUID_A}"
            root = _persist_dir(home)

            # 1) Start with legal seq skips (跳号: 10, 12, 15)
            _setup_grokbot_env(
                home,
                entries=[_user_entry(10, "u10"), _bot_entry(12, "b12"), _event_entry(15)],
                epoch="ep-1",
            )
            tracker = SessionTracker(home_dir=home)
            match = resolve_grokbot_desktop_session(home=home)
            assert match is not None

            s1 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(s1.clean_turns, (("user", "u10"), ("assistant", "b12")))
            gen = s1.generation

            # 2) Slide & skip again (12, 15, 19) -> incremental append
            _write_blob_atomic(
                root,
                rep_key,
                _make_replica_doc(
                    [_bot_entry(12, "b12"), _event_entry(15), _user_entry(19, "u19")],
                    epoch="ep-1",
                ),
            )
            s2 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(s2.generation, gen)
            self.assertEqual(
                s2.clean_turns, (("user", "u10"), ("assistant", "b12"), ("user", "u19"))
            )

            # 3) Corrupt JSON write -> preserves existing state without clearing!
            _write_blob_atomic(root, rep_key, b"{corrupt json")
            s_corrupt = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(s_corrupt.generation, gen)
            self.assertEqual(s_corrupt.clean_turns, s2.clean_turns)

            # Recover valid file with new turn seq=22 -> incremental append resumes seamlessly
            _write_blob_atomic(
                root,
                rep_key,
                _make_replica_doc(
                    [_bot_entry(12, "b12"), _event_entry(15), _user_entry(19, "u19"), _bot_entry(22, "b22")],
                    epoch="ep-1",
                ),
            )
            s_rec = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(s_rec.generation, gen)
            self.assertEqual(len(s_rec.clean_turns), 4)

            # 4) Disjoint 200+ entry jump (400..401) -> continues incrementally without spurious rebuild
            _write_blob_atomic(
                root,
                rep_key,
                _make_replica_doc([_user_entry(400, "u400"), _bot_entry(401, "b401")], epoch="ep-1"),
            )
            s_gap = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(s_gap.generation, gen)
            self.assertEqual(len(s_gap.clean_turns), 6)
            self.assertEqual(s_gap.clean_turns[-2:], (("user", "u400"), ("assistant", "b401")))

            # 5) Omitted/empty epochHint does NOT spuriously rebuild, and preserves prev non-empty epoch
            _write_blob_atomic(
                root,
                rep_key,
                _make_replica_doc(
                    [_user_entry(400, "u400"), _bot_entry(401, "b401"), _event_entry(402)],
                    epoch="",
                ),
            )
            s_empty_ep = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(s_empty_ep.generation, gen)
            self.assertEqual(len(s_empty_ep.clean_turns), 6)

            # 6) Non-empty epochHint change (ep-1 -> ep-2) triggers full rebuild
            _write_blob_atomic(
                root,
                rep_key,
                _make_replica_doc(
                    [_user_entry(400, "u400"), _bot_entry(401, "b401"), _user_entry(405, "u405")],
                    epoch="ep-2",
                ),
            )
            s_ep = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(s_ep.generation, gen + 1)
            self.assertEqual(
                s_ep.clean_turns,
                (("user", "u400"), ("assistant", "b401"), ("user", "u405")),
            )
            gen = s_ep.generation

            # 7) Seq reset / rollback (max_seq < last_seq: 1..2) triggers full rebuild
            _write_blob_atomic(
                root,
                rep_key,
                _make_replica_doc([_user_entry(1, "u1"), _bot_entry(2, "b2")], epoch="ep-2"),
            )
            s_rst = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(s_rst.generation, gen + 1)
            self.assertEqual(s_rst.clean_turns, (("user", "u1"), ("assistant", "b2")))
            gen = s_rst.generation

            # 8) Cleared entries=[] (max_seq=-1 < last_seq=2) triggers rebuild to empty turns
            _write_blob_atomic(root, rep_key, _make_replica_doc([], epoch="ep-2"))
            s_clr = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(s_clr.generation, gen + 1)
            self.assertEqual(s_clr.clean_turns, ())

    def test_empty_to_nonempty_and_account_switch_same_uuid_reset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = _persist_dir(home)
            acct_a = urllib.parse.quote(_SLOT_A, safe="")
            rep_key_a = f"sand.client.slice.account.{acct_a}.transcript.replicas.{_UUID_A}"
            _setup_grokbot_env(home, slot=_SLOT_A, agent_id=_UUID_A, entries=[])
            tracker = SessionTracker(home_dir=home)
            match_a = resolve_grokbot_desktop_session(home=home)
            assert match_a is not None

            s_empty = tracker.sync_ide_session(match_a, include_git_info=False)
            self.assertEqual(s_empty.clean_turns, ())
            gen0 = s_empty.generation

            # First message arrives in same epoch -> appends cleanly without generation bump
            _write_blob_atomic(
                root,
                rep_key_a,
                _make_replica_doc([_user_entry(1, "first")], epoch="epoch-1:0"),
            )
            s_first = tracker.sync_ide_session(match_a, include_git_info=False)
            self.assertEqual(s_first.generation, gen0)
            self.assertEqual(s_first.clean_turns, (("user", "first"),))

            # Switch account with identical UUID -> distinct account_scope / state_key isolates states
            _setup_grokbot_env(home, slot=_SLOT_B, agent_id=_UUID_A, entries=[_user_entry(1, "acctB")])
            match_b = resolve_grokbot_desktop_session(home=home)
            assert match_b is not None
            self.assertNotEqual(match_a.jsonl_path, match_b.jsonl_path)
            self.assertEqual(match_a.session_key, f"grokbot:{_UUID_A}")
            self.assertEqual(match_b.session_key, f"grokbot:{_UUID_A}")
            self.assertNotEqual(match_a.state_key, match_b.state_key)
            self.assertNotIn(_SLOT_A, match_a.state_key)
            self.assertNotIn(_SLOT_B, match_b.state_key)
            s_acct_b = tracker.sync_ide_session(match_b, include_git_info=False)
            self.assertEqual(s_acct_b.clean_turns, (("user", "acctB"),))
            # Account A state remains completely intact in tracker under its own state_key
            st_a = tracker.get_state(match_a.state_key)
            self.assertIsNotNone(st_a)
            assert st_a is not None
            self.assertEqual(tuple(st_a.clean_turns), (("user", "first"),))


class TestGrokbotDaemonPipelineAndVerifier(unittest.TestCase):
    def test_routing_takes_dedicated_desktop_path_even_for_explicit_agent_or_polluted_cwd(self) -> None:
        grok_win = ForegroundWindow(
            50,
            "Grok Bot",
            "Grok Bot",
            bundle_id=GROKBOT_BUNDLE_ID,
            cwd="/tmp/polluted-repo",
            tty="/dev/ttys009",
        )
        # Auto, explicit agent, and explicit general all skip terminal sync_session
        self.assertEqual(
            _resolve_pipeline_window_routing(
                grok_win,
                platform=None,
                origin_window=grok_win,
                window_title_override=None,
                audio_source="ptt",
                explicit_mode="auto",
            ),
            (False, "general"),
        )
        self.assertEqual(
            _resolve_pipeline_window_routing(
                grok_win,
                platform=None,
                origin_window=grok_win,
                window_title_override=None,
                audio_source="ptt",
                explicit_mode="agent",
            ),
            (False, "general"),
        )
        self.assertEqual(
            _resolve_pipeline_window_routing(
                grok_win,
                platform=None,
                origin_window=grok_win,
                window_title_override=None,
                audio_source="ptt",
                explicit_mode="general",
            ),
            (False, "general"),
        )
        # Explicit --title override preserves terminal override semantics
        self.assertEqual(
            _resolve_pipeline_window_routing(
                grok_win,
                platform=None,
                origin_window=grok_win,
                window_title_override="[claude:#12345678]",
                audio_source="file",
                explicit_mode="auto",
            ),
            (True, "agent"),
        )

    def test_stage1_dynamic_elevation_empty_guard_and_zero_local_cwd_probing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg = Config()
            env = {"HOME": str(home), "AGENT_VOICE_INPUT_HOME": str(home / ".avi")}
            grok_win = ForegroundWindow(
                77,
                "Grok Bot",
                "Grok Bot",
                bundle_id=GROKBOT_BUNDLE_ID,
                cwd=str(home),  # polluted cwd must never leak into workspace_cwd
            )

            # Case 1: Valid turns -> elevates to mode="agent", zero local git/cold-start probing
            _setup_grokbot_env(
                home,
                entries=[
                    _user_entry(1, "Let's discuss FastAPI and Pydantic v2 migration"),
                    _bot_entry(2, "Sure, we can inspect BaseModel validators."),
                ],
            )
            tracker = SessionTracker(home_dir=home, env=env)
            st = _Stage1State(t_total0=time.monotonic())
            with mock.patch.object(
                tracker, "sync_session", side_effect=AssertionError("must not call sync_session")
            ), mock.patch.object(
                tracker,
                "_get_prior_candidates_cached",
                side_effect=AssertionError("must not run cold-start prior"),
            ), mock.patch.object(
                tracker,
                "_get_git_info",
                side_effect=AssertionError("must not run git"),
            ), mock.patch(
                "agent_voice_input.daemon_pipeline.resolve_ide_workspace_cwd",
                side_effect=AssertionError("must not resolve IDE cwd"),
            ):
                asr_ctx = _resolve_stage1_context(
                    st,
                    cfg=cfg,
                    env=env,
                    tracker=tracker,
                    platform=None,
                    origin_window=grok_win,
                    window_title_override=None,
                    audio_source="ptt",
                    explicit_mode="auto",
                    cancel_check=None,
                )

            self.assertEqual(st.eff_mode, "agent")
            self.assertEqual(st.workspace_cwd, "")
            self.assertIsNotNone(st.snap)
            assert st.snap is not None
            self.assertEqual(st.snap.session_key, f"grokbot:{_UUID_A}")
            self.assertEqual(st.grokbot_bound_sid, _UUID_A)
            self.assertEqual(_sanitize_matched_by(st.snap), GROKBOT_MATCHED_BY)
            self.assertFalse(st.snap.prior_hotwords_used)
            self.assertIn("FastAPI", asr_ctx.dialog_text)

            # probe_route returns masked key, empty workspace_name, non-empty chunks
            probe = run_probe_route_request(
                {
                    "mode": "auto",
                    "hwnd": 77,
                    "process": "Grok Bot",
                    "title": "Grok Bot",
                    "bundle_id": GROKBOT_BUNDLE_ID,
                },
                cfg=cfg,
                env=env,
                probe_tracker=tracker,
                platform=None,
                known_cwds_snap=(),
                cancel_fn=lambda: False,
            )
            self.assertTrue(probe["ok"])
            self.assertEqual(probe["window_category"], "general_gui")
            self.assertEqual(probe["mode"], "agent")
            self.assertFalse(probe["should_sync"])
            self.assertEqual(probe["matched_by"], GROKBOT_MATCHED_BY)
            self.assertEqual(probe["session_key_masked"], f"grokbot:{_UUID_A[:8]}")
            self.assertNotIn(_UUID_A, json.dumps(probe))
            self.assertEqual(probe["workspace_name"], "")
            self.assertGreater(probe["ctx_chars"], 0)

            # Case 2: Explicit general skips Grok Bot context loading, yet STILL binds
            # selected identity and arms same_window_verifier to guard against bot switching
            st_gen = _Stage1State(t_total0=time.monotonic())
            with mock.patch(
                "agent_voice_input.daemon_pipeline.resolve_grokbot_desktop_session",
                side_effect=AssertionError("explicit general must not resolve replica context"),
            ), mock.patch.object(
                tracker,
                "sync_ide_session",
                side_effect=AssertionError("explicit general must not sync replica context"),
            ):
                _resolve_stage1_context(
                    st_gen,
                    cfg=cfg,
                    env=env,
                    tracker=tracker,
                    platform=None,
                    origin_window=grok_win,
                    window_title_override=None,
                    audio_source="ptt",
                    explicit_mode="general",
                    cancel_check=None,
                )
            self.assertEqual(st_gen.eff_mode, "general")
            self.assertIsNone(st_gen.snap)
            self.assertFalse(st_gen.win.origin_drifted)
            self.assertEqual(st_gen.grokbot_bound_sid, _UUID_A)
            gen_ver = _make_desktop_same_window_verifier(st_gen, tracker=tracker, env=env)
            self.assertIsNotNone(gen_ver)
            assert gen_ver is not None
            self.assertTrue(gen_ver(grok_win))

            # Case 3: Empty conversation (events/widgets only) conservatively stays general,
            # yet STILL arms same_window_verifier so switching bots mid-ASR falls back to clipboard.
            _setup_grokbot_env(
                home,
                agent_id=_UUID_B,
                entries=[_event_entry(1), _bot_entry(2, "card", msg_type="widget")],
            )
            st_empty = _Stage1State(t_total0=time.monotonic())
            _resolve_stage1_context(
                st_empty,
                cfg=cfg,
                env=env,
                tracker=tracker,
                platform=None,
                origin_window=grok_win,
                window_title_override=None,
                audio_source="ptt",
                explicit_mode="auto",
                cancel_check=None,
            )
            self.assertEqual(st_empty.eff_mode, "general")
            self.assertIsNone(st_empty.snap)
            self.assertEqual(st_empty.grokbot_bound_sid, _UUID_B)
            empty_ver = _make_desktop_same_window_verifier(st_empty, tracker=tracker, env=env)
            self.assertIsNotNone(empty_ver)
            assert empty_ver is not None
            self.assertTrue(empty_ver(grok_win))
            _setup_grokbot_env(home, agent_id=_UUID_A, entries=[_user_entry(1, "A")])
            self.assertFalse(empty_ver(grok_win))

    def test_same_window_verifier_blocks_bot_and_account_switch_but_allows_bot_reply(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = {"HOME": str(home)}
            rep_a = _setup_grokbot_env(
                home,
                slot=_SLOT_A,
                agent_id=_UUID_A,
                entries=[_user_entry(1, "hello")],
            )
            tracker = SessionTracker(home_dir=home, env=env)
            orig_win = ForegroundWindow(
                88, "Grok Bot", "Grok Bot", bundle_id=GROKBOT_BUNDLE_ID
            )
            st = _Stage1State(
                t_total0=time.monotonic(),
                win=orig_win,
                grokbot_bound_sid=_UUID_A,
                grokbot_bound_account=urllib.parse.quote(_SLOT_A, safe=""),
            )
            verifier = _make_desktop_same_window_verifier(st, tracker=tracker, env=env)
            self.assertIsNotNone(verifier)
            assert verifier is not None

            # 1) Same window, same title, same bot -> True
            self.assertTrue(verifier(orig_win))

            # 2) Bot replies during refinement (replica rewritten & new mtime) -> still True!
            _write_blob_atomic(
                _persist_dir(home),
                f"sand.client.slice.account.{urllib.parse.quote(_SLOT_A, safe='')}.transcript.replicas.{_UUID_A}",
                _make_replica_doc([_user_entry(1, "hello"), _bot_entry(2, "reply while refining")]),
            )
            self.assertTrue(rep_a.exists())
            self.assertTrue(verifier(orig_win))

            # 3) User switches to Bot B in the SAME window with UNCHANGED title -> False!
            _setup_grokbot_env(home, slot=_SLOT_A, agent_id=_UUID_B, entries=[_user_entry(1, "B")])
            self.assertFalse(verifier(orig_win))

            # 4) Switch back to Bot A but under a DIFFERENT account -> False!
            _setup_grokbot_env(home, slot=_SLOT_B, agent_id=_UUID_A, entries=[_user_entry(1, "B-acct")])
            self.assertFalse(verifier(orig_win))

            # 5) Restore slot A + Bot A, then test expired deadline -> False
            _setup_grokbot_env(home, slot=_SLOT_A, agent_id=_UUID_A, entries=[_user_entry(1, "A")])
            self.assertFalse(verifier(orig_win, deadline=time.monotonic() - 1.0))

            # 6) Selection unreadable / exception -> propagates so delivery paths distinguish
            #    probe failure from confirmed session switch, while invoke_same_window_verifier returns False
            with mock.patch(
                "agent_voice_input.daemon_pipeline.read_grokbot_selection",
                side_effect=RuntimeError("boom"),
            ):
                with self.assertRaises(RuntimeError):
                    verifier(orig_win)
                self.assertFalse(invoke_same_window_verifier(verifier, orig_win))

            # Underlying OSError & corrupt JSON also raise under raise_on_error=True
            with mock.patch("agent_voice_input.workspace_grokbot.os.open", side_effect=OSError("io_err")):
                with self.assertRaises(OSError):
                    verifier(orig_win)
                self.assertFalse(invoke_same_window_verifier(verifier, orig_win))
            with mock.patch("agent_voice_input.workspace_grokbot.os.lstat", side_effect=OSError("lstat_err")):
                with self.assertRaises(OSError):
                    read_grokbot_selection(home=home, raise_on_error=True)
            with mock.patch("agent_voice_input.workspace_grokbot.os.read", side_effect=OSError("read_err")):
                with self.assertRaises(OSError):
                    read_grokbot_selection(home=home, raise_on_error=True)

            sel_blob = (
                _persist_dir(home)
                / (
                    encode_grokbot_blob_name(
                        f"sand.client.slice.account.{urllib.parse.quote(_SLOT_A, safe='')}.selection.last-agent"
                    )
                    or ""
                )
            )
            saved_sel_bytes = sel_blob.read_bytes()
            # Corrupt / non-dict / wrong-schema / missing-value / empty .blob and .kblob raise ValueError/OSError
            for bad_blob, exc_cls in (
                (b"{corrupt", ValueError),
                (b"[1,2,3]", ValueError),
                (b'{"schemaVersion":99,"value":{"agentId":"' + _UUID_A.encode("ascii") + b'"}}', ValueError),
                (b'{"schemaVersion":1}', ValueError),
                (b"", OSError),
            ):
                sel_blob.write_bytes(bad_blob)
                with self.assertRaises(exc_cls):
                    read_grokbot_selection(home=home, raise_on_error=True)
            sel_kblob = (
                _persist_dir(home)
                / (
                    encode_grokbot_kblob_name(
                        f"sand.client.slice.account.{urllib.parse.quote(_SLOT_A, safe='')}.selection.last-agent"
                    )
                    or ""
                )
            )
            sel_kblob.write_bytes(b"corrupt_kblob")
            with self.assertRaises(ValueError):
                read_grokbot_selection(home=home, raise_on_error=True)
            sel_kblob.unlink()
            # Symlinked persistence dir / non-regular slice file raises OSError under raise_on_error=True
            sym_target = Path(td) / "sym_target.blob"
            sym_target.write_bytes(saved_sel_bytes)
            sel_blob.unlink()
            sel_blob.symlink_to(sym_target)
            with self.assertRaises(OSError):
                read_grokbot_selection(home=home, raise_on_error=True)
            sel_blob.unlink()
            # Cleanly deleted selection file -> returns None (no exception), verifier returns False
            self.assertIsNone(read_grokbot_selection(home=home, raise_on_error=True))
            self.assertFalse(verifier(orig_win))

            # P1-R2-1: Corrupt non-empty identity fields MUST raise ValueError under raise_on_error=True
            # while remaining None under default lenient mode; valid empty/unselected states return None.
            acct_key = "sand.client.slice.client-meta.account-slot"
            sel_key = f"sand.client.slice.account.{urllib.parse.quote(_SLOT_A, safe='')}.selection.last-agent"
            for bad_aid in ("not-a-uuid", "../etc/passwd", 123, f"{_UUID_A}-extra", "   ", True):
                _write_blob_atomic(_persist_dir(home), acct_key, {"schemaVersion": 1, "value": _SLOT_A})
                _write_blob_atomic(_persist_dir(home), sel_key, {"schemaVersion": 1, "value": {"agentId": bad_aid}})
                self.assertIsNone(read_grokbot_selection(home=home), f"lenient failed for agentId={bad_aid!r}")
                with self.assertRaises(ValueError, msg=f"strict failed for agentId={bad_aid!r}"):
                    read_grokbot_selection(home=home, raise_on_error=True)

            for bad_sel_val in ("oops", 123, ["a"]):
                _write_blob_atomic(_persist_dir(home), acct_key, {"schemaVersion": 1, "value": _SLOT_A})
                _write_blob_atomic(_persist_dir(home), sel_key, {"schemaVersion": 1, "value": bad_sel_val})
                self.assertIsNone(read_grokbot_selection(home=home), f"lenient failed for sel_val={bad_sel_val!r}")
                with self.assertRaises(ValueError, msg=f"strict failed for sel_val={bad_sel_val!r}"):
                    read_grokbot_selection(home=home, raise_on_error=True)

            for bad_slot in (123, True, "   ", "bad\nslot", "a" * 600, {"acct": "x"}):
                _write_blob_atomic(_persist_dir(home), acct_key, {"schemaVersion": 1, "value": bad_slot})
                self.assertIsNone(read_grokbot_selection(home=home), f"lenient failed for slot={bad_slot!r}")
                with self.assertRaises(ValueError, msg=f"strict failed for slot={bad_slot!r}"):
                    read_grokbot_selection(home=home, raise_on_error=True)

            # Valid empty / unselected states MUST return None cleanly even under raise_on_error=True
            for empty_slot in (None, ""):
                _write_blob_atomic(_persist_dir(home), acct_key, {"schemaVersion": 1, "value": empty_slot})
                self.assertIsNone(read_grokbot_selection(home=home, raise_on_error=True))
                self.assertFalse(verifier(orig_win))
            _write_blob_atomic(_persist_dir(home), acct_key, {"schemaVersion": 1, "value": _SLOT_A})
            for empty_sel in (None, {}, {"agentId": None}, {"agentId": ""}):
                _write_blob_atomic(_persist_dir(home), sel_key, {"schemaVersion": 1, "value": empty_sel})
                self.assertIsNone(read_grokbot_selection(home=home, raise_on_error=True))
                self.assertFalse(verifier(orig_win))

            # P2-R2-2: Non-regular fstat after os.open MUST close fd exactly once (no double-close / EBADF)
            from agent_voice_input.workspace_grokbot import _open_regular_readonly

            probe_file = Path(td) / "toctou_target.blob"
            probe_file.write_bytes(b"x")
            dir_stat = os.stat(td)
            self.assertFalse(stat.S_ISREG(dir_stat.st_mode))
            for strict in (True, False):
                closed_fds: list[int] = []

                def _fake_close(fd: int, _closed: list[int] = closed_fds) -> None:
                    already_closed = fd in _closed
                    _closed.append(fd)
                    if already_closed:
                        raise OSError(errno.EBADF, "Bad file descriptor")

                with (
                    mock.patch("agent_voice_input.workspace_grokbot.os.open", return_value=4242),
                    mock.patch("agent_voice_input.workspace_grokbot.os.fstat", return_value=dir_stat),
                    mock.patch("agent_voice_input.workspace_grokbot.os.close", side_effect=_fake_close),
                ):
                    if strict:
                        with self.assertRaises(OSError) as cm:
                            _open_regular_readonly(probe_file, raise_on_error=True)
                        self.assertEqual(str(cm.exception), "non_regular_file")
                    else:
                        self.assertIsNone(_open_regular_readonly(probe_file, raise_on_error=False))
                self.assertEqual(closed_fds, [4242], f"expected single close for raise_on_error={strict}")

            # 7) Different window / different app delegates to normal platform focus guard (returns True)
            other_win = ForegroundWindow(99, "Notes", "Memo", bundle_id="com.apple.Notes")
            self.assertTrue(verifier(other_win))

    def test_end_to_end_pipeline_paste_fallback_on_mid_refinement_bot_switch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg = Config()
            cfg.refiner.provider = "off"
            env = {"HOME": str(home), "AGENT_VOICE_INPUT_HOME": str(home / ".avi")}
            _setup_grokbot_env(
                home,
                slot=_SLOT_A,
                agent_id=_UUID_A,
                entries=[_user_entry(1, "Working on Grok Bot integration")],
            )
            grok_win = ForegroundWindow(
                101, "Grok Bot", "Grok Bot", bundle_id=GROKBOT_BUNDLE_ID
            )
            platform = _RecordingPlatform(grok_win)
            tracker = SessionTracker(home_dir=home, env=env)

            class _SwitchingAsr(_DummyAsr):
                def transcribe(self, wav_bytes, context=None, *, is_cancelled=None, **_kw):
                    # Simulate user switching to Bot B while ASR/refiner runs (window title unchanged!)
                    _setup_grokbot_env(
                        home,
                        slot=_SLOT_A,
                        agent_id=_UUID_B,
                        entries=[_user_entry(1, "Other bot")],
                    )
                    return super().transcribe(wav_bytes, context, is_cancelled=is_cancelled)

            res = run_pipeline_once(
                _voiced_wav(),
                cfg=cfg,
                env=env,
                tracker=tracker,
                asr_provider=_SwitchingAsr("投递文本"),
                refiner=NoopRefiner(),
                platform=platform,
                origin_window=grok_win,
                audio_source="ptt",
            )
            self.assertTrue(res.ok)
            self.assertEqual(res.mode, "agent")
            self.assertIsNotNone(res.paste)
            assert res.paste is not None
            self.assertFalse(res.paste.pasted)
            self.assertTrue(res.paste.clipboard)
            self.assertEqual(res.paste.reason, "focus_changed")

    def test_summary_masking_and_14_field_transcript_archive(self) -> None:
        match = SessionMatch(
            cli=GROKBOT_CLI,
            session_id=_UUID_A,
            jsonl_path="/tmp/fake.blob",
            cwd="",
            matched_by=GROKBOT_MATCHED_BY,
        )
        snap = SessionSnapshot(
            match=match,
            clean_turns=(("user", "hello"),),
            generation=0,
            git_status="",
            hotwords=(),
            byte_offset=0,
        )
        res = PipelineResult(
            ok=True,
            seq_id=1,
            final_text="final output",
            mode="agent",
            session=snap,
            asr=AsrResult(text="raw asr", provider="dashscope", model="qwen3-asr-flash", latency_ms=12),
            utterance_id="utt-001",
            record_ts_iso="2026-12-08T12:00:00+08:00",
        )
        summary = build_pipeline_summary(1, res)
        # Uniform with Codex Desktop / Claude Desktop / Antigravity: diag.jsonl stores full opaque
        # grokbot:<uuid> key, while display/probe layers mask via mask_session_key / _mask_session_key.
        self.assertEqual(summary["session_key"], f"grokbot:{_UUID_A}")
        self.assertTrue(mask_session_key(summary["session_key"]).startswith("grokbot#"))
        self.assertNotIn(_UUID_A, mask_session_key(summary["session_key"]))

        # Non-grokbot session_key contract remains unchanged
        codex_snap = SessionSnapshot(
            match=SessionMatch(
                cli="codex",
                session_id=_UUID_B,
                jsonl_path="/tmp/rollout.jsonl",
                cwd="/tmp/repo",
                matched_by="codex_desktop_db",
            ),
            clean_turns=(("user", "hi"),),
            generation=0,
            git_status="",
            hotwords=(),
            byte_offset=10,
        )
        codex_summary = build_pipeline_summary(
            2, PipelineResult(ok=True, seq_id=2, mode="agent", session=codex_snap)
        )
        self.assertEqual(codex_summary["session_key"], f"codex:{_UUID_B}")

        # 16-field transcript archive compatibility
        agent, agent_sid = _extract_transcript_agent_fields(res, "agent")
        self.assertEqual((agent, agent_sid), ("grokbot", _UUID_A))
        rec = _build_transcript_archive_record(
            res,
            utterance_id="utt-001",
            ts_iso="2026-12-08T12:00:00+08:00",
            env={},
            cfg=Config(),
        )
        self.assertEqual(len(rec), 16)
        self.assertEqual(rec["mode"], "agent")
        self.assertEqual(rec["agent"], "grokbot")
        self.assertEqual(rec["agent_session_id"], _UUID_A)
        self.assertTrue(rec["version"])
        self.assertRegex(rec["build_id"], r"^[0-9a-f]{12}$")

        # Unpromoted general mode -> agent fields are None
        res_gen = PipelineResult(ok=True, seq_id=3, final_text="hi", mode="general", session=None)
        self.assertEqual(_extract_transcript_agent_fields(res_gen, "general"), (None, None))


class TestGrokbotRealWorldScenarios(unittest.TestCase):
    """End-to-end real-world scenarios covering multi-bot roundtrips, queued switches,
    empty-chat guards, out-of-order streaming + 50K sealing, and cross-account isolation."""

    def test_twelve_bots_roundtrip_independent_50k_caches_and_background_cron_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = _persist_dir(home)
            acct = urllib.parse.quote(_SLOT_A, safe="!'()*")
            cfg = Config()
            tracker = SessionTracker(home_dir=home, env={"HOME": str(home)})

            bot_ids = [f"{i:08x}-1111-2222-3333-{i:012x}" for i in range(1, 13)]
            bot_entries: dict[str, list[dict[str, object]]] = {}
            for idx, bid in enumerate(bot_ids):
                # Bot 0 and Bot 1 carry >= 2 sealed 50K chunks; Bots 2..11 carry distinct active chats
                turn_count = 195 if idx < 2 else 6
                body_repeat = 35 if idx < 2 else 2
                bot_entries[bid] = [
                    _user_entry(
                        t,
                        f"BOT_{idx:02d}_USER_{t:04d} " + (f"marker_b{idx:02d}_token " * body_repeat),
                    )
                    if t % 2 == 0
                    else _bot_entry(
                        t,
                        f"BOT_{idx:02d}_REPLY_{t:04d} " + (f"reply_b{idx:02d}_token " * body_repeat),
                    )
                    for t in range(turn_count)
                ]
                _write_blob_atomic(
                    root,
                    f"sand.client.slice.account.{acct}.transcript.replicas.{bid}",
                    _make_replica_doc(bot_entries[bid], epoch=f"ep-bot-{idx}"),
                )

            def _select_bot(bid: str) -> None:
                _write_blob_atomic(
                    root,
                    "sand.client.slice.client-meta.account-slot",
                    {"schemaVersion": 1, "value": _SLOT_A},
                )
                _write_blob_atomic(
                    root,
                    f"sand.client.slice.account.{acct}.selection.last-agent",
                    {"schemaVersion": 1, "value": {"agentId": bid}},
                )

            def _churn_bg_cron_bot(seq_start: int) -> None:
                p = _write_blob_atomic(
                    root,
                    f"sand.client.slice.account.{acct}.transcript.replicas.{_UUID_BG}",
                    _make_replica_doc(
                        [_bot_entry(seq_start, f"BG_CRON_NOISE_{seq_start}")],
                        epoch="ep-cron",
                    ),
                )
                future = time.time() + 7200 + seq_start
                os.utime(p, (future, future))

            # 1) Sync Bot 0 (A) and capture its sealed 50K refiner chunks & generation
            _select_bot(bot_ids[0])
            _churn_bg_cron_bot(50000)
            match_a = resolve_grokbot_desktop_session(home=home)
            assert match_a is not None
            snap_a1 = tracker.sync_ide_session(match_a, include_git_info=False)
            gen_a = snap_a1.generation
            blocks_a1, _ = build_refiner_context_chunks(
                cfg, session_key=match_a.state_key, tracker=tracker, workspace_cwd=""
            )
            self.assertGreaterEqual(len(blocks_a1), 3)

            # 2) Sync Bot 1 (B) and capture its sealed 50K chunks & generation
            _select_bot(bot_ids[1])
            _churn_bg_cron_bot(50010)
            match_b = resolve_grokbot_desktop_session(home=home)
            assert match_b is not None
            snap_b1 = tracker.sync_ide_session(match_b, include_git_info=False)
            gen_b = snap_b1.generation
            blocks_b1, _ = build_refiner_context_chunks(
                cfg, session_key=match_b.state_key, tracker=tracker, workspace_cwd=""
            )
            self.assertGreaterEqual(len(blocks_b1), 3)
            self.assertIn("BOT_01_USER_0000", "\n".join(blocks_b1))
            self.assertNotIn("BOT_00_", "\n".join(blocks_b1))
            self.assertNotIn("BG_CRON_NOISE", "\n".join(blocks_b1))

            # 3) Cycle across all remaining 10 bots while background cron keeps writing newer mtimes
            for idx in range(2, 12):
                _select_bot(bot_ids[idx])
                _churn_bg_cron_bot(50100 + idx)
                m = resolve_grokbot_desktop_session(home=home)
                assert m is not None
                self.assertEqual(m.session_id, bot_ids[idx])
                s = tracker.sync_ide_session(m, include_git_info=False)
                joined = "\n".join(t for _, t in s.clean_turns)
                self.assertIn(f"BOT_{idx:02d}_USER_0000", joined)
                self.assertNotIn("BG_CRON_NOISE", joined)
                self.assertNotIn("BOT_00_", joined)

            # 4) Return to Bot 0 (A -> B..L -> A) and slide its replica window forward ->
            #    generation unchanged & sealed 50K prefix chunks remain byte-for-byte identical!
            _select_bot(bot_ids[0])
            _churn_bg_cron_bot(60000)
            new_a_turns = [
                *bot_entries[bot_ids[0]][3:],
                _user_entry(195, "BOT_00_ROUNDTRIP_FOLLOWUP"),
                _bot_entry(196, "BOT_00_ROUNDTRIP_ANSWER"),
            ]
            _write_blob_atomic(
                root,
                f"sand.client.slice.account.{acct}.transcript.replicas.{bot_ids[0]}",
                _make_replica_doc(new_a_turns, epoch="ep-bot-0"),
            )
            match_a2 = resolve_grokbot_desktop_session(home=home)
            assert match_a2 is not None
            snap_a2 = tracker.sync_ide_session(match_a2, include_git_info=False)
            self.assertEqual(snap_a2.generation, gen_a)
            self.assertEqual(len(snap_a2.clean_turns), 197)
            self.assertEqual(snap_a2.clean_turns[-1], ("assistant", "BOT_00_ROUNDTRIP_ANSWER"))
            blocks_a2, _ = build_refiner_context_chunks(
                cfg, session_key=match_a2.state_key, tracker=tracker, workspace_cwd=""
            )
            self.assertEqual(blocks_a2[: len(blocks_a1) - 1], blocks_a1[:-1])
            self.assertNotIn("BOT_01_", "\n".join(blocks_a2))
            self.assertNotIn("BG_CRON_NOISE", "\n".join(blocks_a2))

            # 5) Return to Bot 1 (B) -> its independent state & sealed chunks are untouched too
            _select_bot(bot_ids[1])
            match_b2 = resolve_grokbot_desktop_session(home=home)
            assert match_b2 is not None
            snap_b2 = tracker.sync_ide_session(match_b2, include_git_info=False)
            self.assertEqual(snap_b2.generation, gen_b)
            blocks_b2, _ = build_refiner_context_chunks(
                cfg, session_key=match_b2.state_key, tracker=tracker, workspace_cwd=""
            )
            self.assertEqual(blocks_b2, blocks_b1)

    def test_origin_locked_mid_recording_and_queued_same_window_bot_switch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = {"HOME": str(home), "AGENT_VOICE_INPUT_HOME": str(home / ".avi")}
            grok_win = ForegroundWindow(
                201, "Grok Bot", "Grok Bot", bundle_id=GROKBOT_BUNDLE_ID
            )

            # Part 1: Direct _OriginWindowProbe + run_pipeline_once (mid-recording switch A -> B)
            _setup_grokbot_env(
                home,
                slot=_SLOT_A,
                agent_id=_UUID_A,
                entries=[_user_entry(1, "QuantumCompiler architecture notes")],
            )
            init_sel, init_checked = _capture_grokbot_origin_selection(
                grok_win, home=home, env=env
            )
            self.assertTrue(init_checked)
            self.assertIsNotNone(init_sel)
            assert init_sel is not None
            self.assertEqual(init_sel.agent_id, _UUID_A)

            platform = _RecordingPlatform(grok_win)
            probe = _OriginWindowProbe(
                platform,
                grok_win,
                1,
                grokbot_home=home,
                grokbot_env=env,
                initial_grokbot_selection=init_sel,
                initial_grokbot_checked=init_checked,
            )

            # User switches to Bot B in the SAME window during recording (before Stage 1 starts!)
            _setup_grokbot_env(
                home,
                slot=_SLOT_A,
                agent_id=_UUID_B,
                entries=[_user_entry(1, "SecretFinanceReport_DoNotLeak")],
            )

            cfg = Config()
            cfg.refiner.provider = "off"
            tracker = SessionTracker(home_dir=home, env=env)
            asr = _DummyAsr("切走后口述内容")
            res = run_pipeline_once(
                _voiced_wav(),
                cfg=cfg,
                env=env,
                tracker=tracker,
                asr_provider=asr,
                refiner=NoopRefiner(),
                platform=platform,
                origin_window=grok_win,
                origin_probe=probe,
                audio_source="ptt",
            )
            self.assertTrue(res.ok)
            self.assertEqual(res.mode, "general")
            self.assertIsNone(res.session)
            self.assertEqual(len(asr.seen_contexts), 1)
            assert asr.seen_contexts[0] is not None
            self.assertEqual(asr.seen_contexts[0].dialog_text, "")
            self.assertNotIn("SecretFinanceReport", asr.seen_contexts[0].dialog_text)
            assert res.paste is not None
            self.assertFalse(res.paste.pasted)
            self.assertTrue(res.paste.clipboard)
            self.assertEqual(res.paste.reason, "focus_changed")

            # Part 2: Real VoiceInputDaemon queued utterance scenario:
            #   Utterance 1 holds _stage1_lock in Bot A -> Utterance 2 records & queues in Bot A
            #   -> user switches same window from Bot A to Bot B while Utterance 2 is queued!
            _setup_grokbot_env(
                home,
                slot=_SLOT_A,
                agent_id=_UUID_A,
                entries=[_user_entry(1, "BotAlphaDaemonContext")],
            )
            u1_in_asr = threading.Event()
            release_u1_asr = threading.Event()
            seen_asr_dialogs: list[tuple[int, str, str]] = []
            deliver_records: list[tuple[int, bool, bool, str]] = []

            class _QueuedGrokAsr(BaseAsrProvider):
                provider_name = "dashscope"

                def __init__(self) -> None:
                    self.count = 0

                def transcribe(
                    self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object
                ) -> AsrResult:
                    del wav_bytes
                    self.count += 1
                    idx = self.count
                    mode_seen = context.mode if context is not None else ""
                    dlg_seen = context.dialog_text if context is not None else ""
                    seen_asr_dialogs.append((idx, mode_seen, dlg_seen))
                    if idx == 1:
                        u1_in_asr.set()
                        release_u1_asr.wait(timeout=4.0)
                    return AsrResult(
                        text=f"utterance-{idx}",
                        provider="dashscope",
                        model="qwen3-asr-flash",
                        latency_ms=2,
                    )

            class _DaemonGrokPlatform:
                def __init__(self) -> None:
                    self.last_audio_error = ""
                    self._last_stop_recorder_lost = False
                    self._wav = _voiced_wav()

                def start_recording(self, runtime_dir: Path, **_kw: object) -> None:
                    del runtime_dir

                def stop_recording(self, drain: bool = True) -> tuple[bytes, str]:
                    del drain
                    return self._wav, "avfoundation"

                def cancel_recording(self) -> None:
                    pass

                def get_foreground_window(self) -> ForegroundWindow:
                    return grok_win

                def resolve_foreground_window(
                    self, hint: ForegroundWindow | None = None
                ) -> ForegroundWindow:
                    return hint or grok_win

                def deliver_text(
                    self,
                    text: str,
                    *,
                    seq_id: int,
                    origin_window: ForegroundWindow | None = None,
                    same_window_verifier: object = None,
                    before_commit: object = None,
                    **_kw: object,
                ) -> PasteOutcome:
                    del text
                    if callable(before_commit) and not before_commit():
                        return PasteOutcome(False, False, "cancelled", "Grok Bot")
                    ok = not (origin_window is not None and origin_window.origin_drifted)
                    if ok and callable(same_window_verifier):
                        ok = bool(same_window_verifier(grok_win))
                    outcome = (
                        PasteOutcome(True, False, "pasted", "Grok Bot")
                        if ok
                        else PasteOutcome(False, True, "focus_changed", "Grok Bot")
                    )
                    deliver_records.append(
                        (seq_id, outcome.pasted, outcome.clipboard, outcome.reason)
                    )
                    return outcome

                def hud(self, state: str, text: str = "", duration_ms: int = 0, **_kw: object) -> None:
                    del state, text, duration_ms

                def beep(self, kind: str) -> None:
                    del kind

                def switch_to_fallback_audio(self) -> bool:
                    return False

                def close(self, *, deadline: float | None = None) -> None:
                    del deadline

            d_cfg = Config(
                refiner=RefinerConfig(provider="off"),
                hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
            )
            rt_dir = home / "rt-queued"
            rt_dir.mkdir(parents=True, exist_ok=True)
            d_tracker = SessionTracker(home_dir=home, runtime_dir=rt_dir, proc_root=None, env=env)
            daemon = VoiceInputDaemon(
                d_cfg,
                env=env,
                runtime_dir=rt_dir,
                platform=_DaemonGrokPlatform(),
                asr_provider=_QueuedGrokAsr(),
                refiner=NoopRefiner(),
                tracker=d_tracker,
                paste_settle_sec=0.0,
            )
            try:
                # Utterance 1 starts & stops in Bot A -> enters Stage 1 ASR and blocks
                daemon.handle_trigger("toggle", grok_win)
                daemon.handle_trigger("toggle", grok_win)
                self.assertTrue(u1_in_asr.wait(timeout=3.0))

                # Utterance 2 starts & stops in Bot A while Utterance 1 holds _stage1_lock
                daemon.handle_trigger("toggle", grok_win)
                daemon.handle_trigger("toggle", grok_win)

                # While Utterance 2 is queued before Stage 1, user switches same window to Bot B!
                _setup_grokbot_env(
                    home,
                    slot=_SLOT_A,
                    agent_id=_UUID_B,
                    entries=[_user_entry(1, "BotBetaQueuedSecret_MustNeverLoad")],
                )
                release_u1_asr.set()

                with daemon._commit_cv:
                    drained = daemon._commit_cv.wait_for(
                        lambda: daemon._raw_pending_count_locked() == 0 and daemon._active_workers == 0,
                        timeout=4.0,
                    )
                self.assertTrue(drained)

                # Utterance 1 saw Bot A context in Stage 1; Utterance 2 saw drift -> stayed general, zero Bot B leak!
                self.assertEqual(len(seen_asr_dialogs), 2)
                self.assertEqual(seen_asr_dialogs[0][1], "agent")
                self.assertIn("BotAlphaDaemonContext", seen_asr_dialogs[0][2])
                self.assertEqual(seen_asr_dialogs[1][1], "general")
                self.assertEqual(seen_asr_dialogs[1][2], "")
                self.assertNotIn("BotBetaQueuedSecret", seen_asr_dialogs[1][2])

                # Both utterances must be blocked from pasting into Bot B -> safe clipboard fallback
                self.assertEqual(len(deliver_records), 2)
                for _, pasted, clipboard, reason in deliver_records:
                    self.assertFalse(pasted)
                    self.assertTrue(clipboard)
                    self.assertEqual(reason, "focus_changed")
            finally:
                release_u1_asr.set()
                daemon.close()

    def test_empty_and_missing_replica_bot_stays_general_yet_blocks_same_window_switch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg = Config()
            cfg.refiner.provider = "off"
            env = {"HOME": str(home), "AGENT_VOICE_INPUT_HOME": str(home / ".avi")}
            grok_win = ForegroundWindow(
                202, "Grok Bot", "Grok Bot", bundle_id=GROKBOT_BUNDLE_ID
            )
            tracker = SessionTracker(home_dir=home, env=env)

            # Case A: Brand-new Bot A with NO replica blob on disk yet -> mid-ASR switch to Bot B blocked!
            _setup_grokbot_env(home, slot=_SLOT_A, agent_id=_UUID_A, entries=None)
            platform_a = _RecordingPlatform(grok_win)

            class _SwitchToBotBAsr(_DummyAsr):
                def transcribe(self, wav_bytes, context=None, *, is_cancelled=None, **_kw):
                    _setup_grokbot_env(
                        home,
                        slot=_SLOT_A,
                        agent_id=_UUID_B,
                        entries=[_user_entry(1, "Bot B chat")],
                    )
                    return super().transcribe(wav_bytes, context, is_cancelled=is_cancelled)

            res_missing = run_pipeline_once(
                _voiced_wav(),
                cfg=cfg,
                env=env,
                tracker=tracker,
                asr_provider=_SwitchToBotBAsr("第一条新对话口述"),
                refiner=NoopRefiner(),
                platform=platform_a,
                origin_window=grok_win,
                audio_source="ptt",
            )
            self.assertTrue(res_missing.ok)
            self.assertEqual(res_missing.mode, "general")
            self.assertIsNone(res_missing.session)
            assert res_missing.paste is not None
            self.assertFalse(res_missing.paste.pasted)
            self.assertTrue(res_missing.paste.clipboard)
            self.assertEqual(res_missing.paste.reason, "focus_changed")

            # Case B: Bot A has event-only replica -> staying on Bot A pastes normally in general mode
            _setup_grokbot_env(home, slot=_SLOT_A, agent_id=_UUID_A, entries=[_event_entry(1)])
            platform_stay = _RecordingPlatform(grok_win)
            res_stay = run_pipeline_once(
                _voiced_wav(),
                cfg=cfg,
                env=env,
                tracker=tracker,
                asr_provider=_DummyAsr("留在空对话粘贴"),
                refiner=NoopRefiner(),
                platform=platform_stay,
                origin_window=grok_win,
                audio_source="ptt",
            )
            self.assertTrue(res_stay.ok)
            self.assertEqual(res_stay.mode, "general")
            self.assertIsNone(res_stay.session)
            assert res_stay.paste is not None
            self.assertTrue(res_stay.paste.pasted)
            self.assertEqual(res_stay.paste.reason, "pasted")

            # Case C: Bot A has event-only replica -> switching to Bot B mid-ASR is intercepted
            platform_switch = _RecordingPlatform(grok_win)
            res_ev_switch = run_pipeline_once(
                _voiced_wav(),
                cfg=cfg,
                env=env,
                tracker=tracker,
                asr_provider=_SwitchToBotBAsr("空对话切走防误贴"),
                refiner=NoopRefiner(),
                platform=platform_switch,
                origin_window=grok_win,
                audio_source="ptt",
            )
            self.assertTrue(res_ev_switch.ok)
            self.assertEqual(res_ev_switch.mode, "general")
            self.assertIsNone(res_ev_switch.session)
            assert res_ev_switch.paste is not None
            self.assertFalse(res_ev_switch.paste.pasted)
            self.assertTrue(res_ev_switch.paste.clipboard)
            self.assertEqual(res_ev_switch.paste.reason, "focus_changed")

    def test_streaming_out_of_order_50k_boundary_shrink_64ki_truncate_and_events(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = _persist_dir(home)
            acct = urllib.parse.quote(_SLOT_A, safe="!'()*")
            rep_key = f"sand.client.slice.account.{acct}.transcript.replicas.{_UUID_A}"
            cfg = Config()
            tracker = SessionTracker(home_dir=home, env={"HOME": str(home)})

            # (d1) Out-of-order streaming completion: seq=2 finishes AFTER user follow-up seq=3
            _setup_grokbot_env(
                home,
                entries=[_user_entry(1, "q1"), _bot_entry(2, "   "), _user_entry(3, "follow-up")],
                epoch="ep-ooo",
            )
            match = resolve_grokbot_desktop_session(home=home)
            assert match is not None
            s1 = tracker.sync_ide_session(match, include_git_info=False)
            gen0 = s1.generation
            self.assertEqual(s1.clean_turns, (("user", "q1"), ("user", "follow-up")))

            # Sync 2: seq=2 starts streaming partial text while seq=3 already exists
            _write_blob_atomic(
                root,
                rep_key,
                _make_replica_doc(
                    [_user_entry(1, "q1"), _bot_entry(2, "partial"), _user_entry(3, "follow-up")],
                    epoch="ep-ooo",
                ),
            )
            s2 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(s2.generation, gen0)
            self.assertEqual(
                s2.clean_turns,
                (("user", "q1"), ("assistant", "partial"), ("user", "follow-up")),
            )

            # Sync 3: seq=2 completes AND non-text event(4) is interspersed -> updated cleanly
            _write_blob_atomic(
                root,
                rep_key,
                _make_replica_doc(
                    [
                        _user_entry(1, "q1"),
                        _bot_entry(2, "partial + complete"),
                        _user_entry(3, "follow-up"),
                        _event_entry(4),
                    ],
                    epoch="ep-ooo",
                ),
            )
            s3 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(s3.generation, gen0)
            self.assertEqual(
                s3.clean_turns,
                (("user", "q1"), ("assistant", "partial + complete"), ("user", "follow-up")),
            )

            # (d2) Turn emptied, recovered, then regenerated with a new seq (no stale residue)
            _write_blob_atomic(
                root,
                rep_key,
                _make_replica_doc(
                    [
                        _user_entry(1, "q1"),
                        _bot_entry(2, "partial + complete"),
                        _user_entry(3, "follow-up"),
                        _event_entry(4),
                        _bot_entry(5, "draft reply"),
                    ],
                    epoch="ep-ooo",
                ),
            )
            s4 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(s4.clean_turns[-1], ("assistant", "draft reply"))

            # Emptied -> removed cleanly from active tail
            _write_blob_atomic(
                root,
                rep_key,
                _make_replica_doc(
                    [
                        _user_entry(1, "q1"),
                        _bot_entry(2, "partial + complete"),
                        _user_entry(3, "follow-up"),
                        _event_entry(4),
                        _bot_entry(5, "   "),
                    ],
                    epoch="ep-ooo",
                ),
            )
            s5 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(len(s5.clean_turns), 3)
            self.assertEqual(s5.clean_turns[-1], ("user", "follow-up"))

            # Recovered -> reappears; then deleted and regenerated as seq=6
            _write_blob_atomic(
                root,
                rep_key,
                _make_replica_doc(
                    [
                        _user_entry(1, "q1"),
                        _bot_entry(2, "partial + complete"),
                        _user_entry(3, "follow-up"),
                        _event_entry(4),
                        _bot_entry(5, "recovered reply"),
                    ],
                    epoch="ep-ooo",
                ),
            )
            s6 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(s6.clean_turns[-1], ("assistant", "recovered reply"))

            _write_blob_atomic(
                root,
                rep_key,
                _make_replica_doc(
                    [
                        _user_entry(1, "q1"),
                        _bot_entry(2, "partial + complete"),
                        _user_entry(3, "follow-up"),
                        _event_entry(4),
                        _bot_entry(6, "regenerated reply"),
                    ],
                    epoch="ep-ooo",
                ),
            )
            s7 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(len(s7.clean_turns), 4)
            self.assertEqual(s7.clean_turns[-1], ("assistant", "regenerated reply"))
            self.assertNotIn(("assistant", "recovered reply"), s7.clean_turns)

            # (d3) Crossing 50K boundary + tail shrinking back below 50K MUST preserve sealed chunk byte-for-byte
            _setup_grokbot_env(
                home,
                agent_id=_UUID_B,
                entries=[
                    _user_entry(1, "U" * 49950),
                    _bot_entry(2, "B" * 100),
                ],
                epoch="ep-50k",
            )
            match_b = resolve_grokbot_desktop_session(home=home)
            assert match_b is not None
            rep_key_b = f"sand.client.slice.account.{acct}.transcript.replicas.{_UUID_B}"

            tracker.sync_ide_session(match_b, include_git_info=False)
            chunks_b1, _ = tracker.get_refiner_context(match_b.state_key, include_git_status=False)
            blocks_b1, _ = build_refiner_context_chunks(
                cfg, session_key=match_b.state_key, tracker=tracker, workspace_cwd=""
            )
            self.assertEqual(len(chunks_b1), 2)
            self.assertEqual(len(chunks_b1[0]), 49960)
            self.assertEqual(len(chunks_b1[1]), 112)

            # Shrink seq=2 from 100 chars to 10 chars and add seq=3 (total would fit in 50,000 if re-chunked!)
            _write_blob_atomic(
                root,
                rep_key_b,
                _make_replica_doc(
                    [
                        _user_entry(1, "U" * 49950),
                        _bot_entry(2, "short_tail"),
                        _user_entry(3, "hi"),
                    ],
                    epoch="ep-50k",
                ),
            )
            tracker.sync_ide_session(match_b, include_git_info=False)
            chunks_b2, _ = tracker.get_refiner_context(match_b.state_key, include_git_status=False)
            blocks_b2, _ = build_refiner_context_chunks(
                cfg, session_key=match_b.state_key, tracker=tracker, workspace_cwd=""
            )
            self.assertEqual(len(chunks_b2), 2)
            self.assertEqual(chunks_b2[0], chunks_b1[0])  # Sealed chunk 0 NEVER reopened!
            self.assertEqual(blocks_b2[0], blocks_b1[0])
            self.assertIn("short_tail", chunks_b2[1])
            self.assertIn("hi", chunks_b2[1])

            # Now grow seq=4 across a SECOND 50K boundary with interspersed event(5),
            # then append seq=6 -> both chunk 0 and chunk 1 remain byte-identical and AGY delta resumes!
            _write_blob_atomic(
                root,
                rep_key_b,
                _make_replica_doc(
                    [
                        _user_entry(1, "U" * 49950),
                        _bot_entry(2, "short_tail"),
                        _user_entry(3, "hi"),
                        _bot_entry(4, "M" * 51000),
                        _event_entry(5),
                    ],
                    epoch="ep-50k",
                ),
            )
            tracker.sync_ide_session(match_b, include_git_info=False)
            blocks_b3, _ = build_refiner_context_chunks(
                cfg, session_key=match_b.state_key, tracker=tracker, workspace_cwd=""
            )
            self.assertEqual(len(blocks_b3), 3)
            self.assertEqual(blocks_b3[0], blocks_b1[0])

            _write_blob_atomic(
                root,
                rep_key_b,
                _make_replica_doc(
                    [
                        _user_entry(1, "U" * 49950),
                        _bot_entry(2, "short_tail"),
                        _user_entry(3, "hi"),
                        _bot_entry(4, "M" * 51000),
                        _event_entry(5),
                        _user_entry(6, "after second seal"),
                    ],
                    epoch="ep-50k",
                ),
            )
            tracker.sync_ide_session(match_b, include_git_info=False)
            blocks_b4, _ = build_refiner_context_chunks(
                cfg, session_key=match_b.state_key, tracker=tracker, workspace_cwd=""
            )
            self.assertEqual(blocks_b4[:2], blocks_b3[:2])
            can_resume, delta = _compute_agy_context_delta(tuple(blocks_b3), blocks_b4)
            self.assertTrue(can_resume)
            self.assertTrue(any("after second seal" in d for d in delta))

            # (d4) Streaming turn growing past 64 Ki chars is tail-truncated, never frozen at old text
            _write_blob_atomic(
                root,
                rep_key,
                _make_replica_doc(
                    [
                        _user_entry(1, "q1"),
                        _bot_entry(2, "A" * 65000),
                    ],
                    epoch="ep-64k",
                ),
            )
            s_65k = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(len(s_65k.clean_turns[-1][1]), 65000)

            suffix = "_FINAL_STREAM_TAIL_" + ("Z" * 1000)
            _write_blob_atomic(
                root,
                rep_key,
                _make_replica_doc(
                    [
                        _user_entry(1, "q1"),
                        _bot_entry(2, ("A" * 65000) + suffix),
                        _user_entry(3, "next prompt"),
                    ],
                    epoch="ep-64k",
                ),
            )
            s_66k = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(len(s_66k.clean_turns), 3)
            self.assertEqual(len(s_66k.clean_turns[1][1]), _MAX_TURN_TEXT_CHARS)
            self.assertTrue(s_66k.clean_turns[1][1].endswith(suffix))
            self.assertEqual(s_66k.clean_turns[2], ("user", "next prompt"))

    def test_cross_account_same_uuid_concurrent_stage2_isolation_and_full_pipeline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = {"HOME": str(home), "AGENT_VOICE_INPUT_HOME": str(home / ".avi")}
            cfg = Config(refiner=RefinerConfig(provider="openai"))
            tracker = SessionTracker(home_dir=home, env=env)
            grok_win = ForegroundWindow(
                203, "Grok Bot", "Grok Bot", bundle_id=GROKBOT_BUNDLE_ID
            )

            # Part 1: Interleaved Account A pending Stage 2 while Account B (same UUID) syncs
            _setup_grokbot_env(
                home,
                slot=_SLOT_A,
                agent_id=_UUID_A,
                entries=[_user_entry(1, "AccountAlphaSecretContext")],
            )
            match_a = resolve_grokbot_desktop_session(home=home)
            assert match_a is not None
            snap_a = tracker.sync_ide_session(match_a, include_git_info=False)

            _setup_grokbot_env(
                home,
                slot=_SLOT_B,
                agent_id=_UUID_A,
                entries=[_user_entry(1, "AccountBetaPrivateContext")],
            )
            match_b = resolve_grokbot_desktop_session(home=home)
            assert match_b is not None
            snap_b = tracker.sync_ide_session(match_b, include_git_info=False)

            self.assertEqual(snap_a.session_key, f"grokbot:{_UUID_A}")
            self.assertEqual(snap_b.session_key, f"grokbot:{_UUID_A}")
            self.assertNotEqual(snap_a.state_key, snap_b.state_key)

            blocks_a, _ = build_refiner_context_chunks(
                cfg, session_key=snap_a.state_key, tracker=tracker, workspace_cwd=""
            )
            blocks_b, _ = build_refiner_context_chunks(
                cfg, session_key=snap_b.state_key, tracker=tracker, workspace_cwd=""
            )
            self.assertIn("AccountAlphaSecretContext", "\n".join(blocks_a))
            self.assertNotIn("AccountBetaPrivateContext", "\n".join(blocks_a))
            self.assertIn("AccountBetaPrivateContext", "\n".join(blocks_b))
            self.assertNotIn("AccountAlphaSecretContext", "\n".join(blocks_b))

            # Part 2: Full daemon_pipeline Stage 1 -> Stage 2 -> same-window delivery E2E loop
            _setup_grokbot_env(
                home,
                slot=_SLOT_A,
                agent_id=_UUID_A,
                entries=[
                    _user_entry(1, "AccountAlphaSecretContext"),
                    _bot_entry(2, "Discussing Alpha pipeline delivery"),
                ],
            )
            captured_stage2: list[tuple[str, list[str]]] = []

            class _CapturingRefiner(BaseRefiner):
                provider_name = "openai"

                def __init__(self, *, on_before_build: object = None) -> None:
                    self._on_before_build = on_before_build

                def refine(
                    self,
                    asr_input: object,
                    *,
                    session_key: str = "",
                    tracker: object = None,
                    workspace_cwd: str = "",
                    mode: str = "agent",
                    **_kw: object,
                ) -> RefinerResult:
                    if callable(self._on_before_build):
                        self._on_before_build()
                    blocks: list[str] = []
                    if mode != "general" and tracker is not None:
                        blocks, _ = build_refiner_context_chunks(
                            cfg,
                            session_key=session_key,
                            tracker=tracker,  # type: ignore[arg-type]
                            workspace_cwd=workspace_cwd,
                        )
                    captured_stage2.append((session_key, blocks))
                    raw = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                    return RefinerResult(
                        text=f"refined:{raw}",
                        provider="openai",
                        model="gpt-test",
                        latency_ms=3,
                    )

            # 2a) Normal same-window Stage 1 -> Stage 2 -> paste success + clean diag/archive keys
            plat_ok = _RecordingPlatform(grok_win)
            res_ok = run_pipeline_once(
                _voiced_wav(),
                cfg=cfg,
                env=env,
                tracker=tracker,
                asr_provider=_DummyAsr("精修闭环测试"),
                refiner=_CapturingRefiner(),
                platform=plat_ok,
                origin_window=grok_win,
                audio_source="ptt",
            )
            self.assertTrue(res_ok.ok)
            self.assertEqual(res_ok.mode, "agent")
            self.assertEqual(res_ok.final_text, "refined:精修闭环测试")
            assert res_ok.paste is not None
            self.assertTrue(res_ok.paste.pasted)
            self.assertEqual(res_ok.paste.reason, "pasted")
            self.assertEqual(len(captured_stage2), 1)
            self.assertEqual(captured_stage2[0][0], snap_a.state_key)
            self.assertIn("AccountAlphaSecretContext", "\n".join(captured_stage2[0][1]))
            self.assertNotIn("AccountBetaPrivateContext", "\n".join(captured_stage2[0][1]))

            # External summary/diag & archive keep clean grokbot:<uuid> and never leak account digest/slot
            summary = build_pipeline_summary(1, res_ok)
            self.assertEqual(summary["session_key"], f"grokbot:{_UUID_A}")
            self.assertNotIn("@", summary["session_key"])
            self.assertNotIn(_SLOT_A, json.dumps(summary))
            self.assertEqual(
                _extract_transcript_agent_fields(res_ok, "agent"),
                ("grokbot", _UUID_A),
            )

            # 2b) Account B (same UUID!) switches & syncs BEFORE Account A's Stage 2 builds context:
            #     Stage 2 for A STILL sees only Account A's turns, and delivery falls back to clipboard!
            def _switch_to_account_b_and_sync() -> None:
                _setup_grokbot_env(
                    home,
                    slot=_SLOT_B,
                    agent_id=_UUID_A,
                    entries=[_user_entry(1, "AccountBetaPrivateContext_Concurrent")],
                )
                mb = resolve_grokbot_desktop_session(home=home)
                assert mb is not None
                tracker.sync_ide_session(mb, include_git_info=False)

            plat_sw = _RecordingPlatform(grok_win)
            res_sw = run_pipeline_once(
                _voiced_wav(),
                cfg=cfg,
                env=env,
                tracker=tracker,
                asr_provider=_DummyAsr("跨账号并发测试"),
                refiner=_CapturingRefiner(on_before_build=_switch_to_account_b_and_sync),
                platform=plat_sw,
                origin_window=grok_win,
                audio_source="ptt",
            )
            self.assertTrue(res_sw.ok)
            self.assertEqual(res_sw.mode, "agent")
            self.assertEqual(len(captured_stage2), 2)
            self.assertIn("AccountAlphaSecretContext", "\n".join(captured_stage2[1][1]))
            self.assertNotIn("AccountBetaPrivateContext", "\n".join(captured_stage2[1][1]))
            assert res_sw.paste is not None
            self.assertFalse(res_sw.paste.pasted)
            self.assertTrue(res_sw.paste.clipboard)
            self.assertEqual(res_sw.paste.reason, "focus_changed")

    def test_late_streaming_completion_across_50k_seal_preserves_earlier_sealed_chunks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = _persist_dir(home)
            acct = urllib.parse.quote(_SLOT_A, safe="!'()*")
            rep_key_a = f"sand.client.slice.account.{acct}.transcript.replicas.{_UUID_A}"
            cfg = Config()
            tracker = SessionTracker(home_dir=home, env={"HOME": str(home)})

            # (1) Exact single-chunk seal race: seq=1 (49,900) + seq=2 ("draft") sealed when
            #     follow-up seq=3 (100) arrives; seq=2 completing to "final" MUST refresh clean_turns.
            _setup_grokbot_env(
                home,
                agent_id=_UUID_A,
                entries=[
                    _user_entry(1, "U" * 49900),
                    _bot_entry(2, "draft"),
                    _user_entry(3, "F" * 100),
                ],
                epoch="ep-cross-seal",
            )
            match_a = resolve_grokbot_desktop_session(home=home)
            assert match_a is not None
            s1 = tracker.sync_ide_session(match_a, include_git_info=False)
            gen_a = s1.generation
            self.assertEqual(s1.clean_turns[1], ("assistant", "draft"))
            chunks_a1, _ = tracker.get_refiner_context(match_a.state_key, include_git_status=False)
            self.assertEqual(len(chunks_a1), 2)
            self.assertIn("draft", chunks_a1[0])

            _write_blob_atomic(
                root,
                rep_key_a,
                _make_replica_doc(
                    [
                        _user_entry(1, "U" * 49900),
                        _bot_entry(2, "final"),
                        _user_entry(3, "F" * 100),
                    ],
                    epoch="ep-cross-seal",
                ),
            )
            s2 = tracker.sync_ide_session(match_a, include_git_info=False)
            self.assertEqual(s2.generation, gen_a)
            self.assertEqual(s2.clean_turns[1], ("assistant", "final"))
            chunks_a2, _ = tracker.get_refiner_context(match_a.state_key, include_git_status=False)
            self.assertIn("final", chunks_a2[0])
            self.assertNotIn("draft", chunks_a2[0])

            # Subsequent unchanged sync stays on "final" (verified_stat did not freeze "draft")
            s3 = tracker.sync_ide_session(match_a, include_git_info=False)
            self.assertEqual(s3.clean_turns[1], ("assistant", "final"))

            # (2) Multi-chunk selective rollback: Chunk 0 (seq=1,2) + Chunk 1 (seq=3,4) both sealed
            #     by seq=5. Updating seq=4 inside Chunk 1 rolls back ONLY Chunk 1+, keeping Chunk 0
            #     byte-for-byte locked; late-appearing turn inside Chunk 1 also preserves Chunk 0.
            _setup_grokbot_env(
                home,
                agent_id=_UUID_B,
                entries=[
                    _user_entry(1, "A" * 49900),
                    _bot_entry(2, "chunk0_done"),
                    _user_entry(3, "B" * 49900),
                    _bot_entry(4, "chunk1_draft"),
                    _user_entry(5, "C" * 100),
                ],
                epoch="ep-multi-seal",
            )
            match_b = resolve_grokbot_desktop_session(home=home)
            assert match_b is not None
            rep_key_b = f"sand.client.slice.account.{acct}.transcript.replicas.{_UUID_B}"

            sb1 = tracker.sync_ide_session(match_b, include_git_info=False)
            gen_b = sb1.generation
            blocks_b1, _ = build_refiner_context_chunks(
                cfg, session_key=match_b.state_key, tracker=tracker, workspace_cwd=""
            )
            self.assertEqual(len(blocks_b1), 3)
            self.assertIn("chunk0_done", blocks_b1[0])
            self.assertIn("chunk1_draft", blocks_b1[1])

            _write_blob_atomic(
                root,
                rep_key_b,
                _make_replica_doc(
                    [
                        _user_entry(1, "A" * 49900),
                        _bot_entry(2, "chunk0_done"),
                        _user_entry(3, "B" * 49900),
                        _bot_entry(4, "chunk1_final_expanded_" + ("X" * 300)),
                        _user_entry(5, "C" * 100),
                    ],
                    epoch="ep-multi-seal",
                ),
            )
            sb2 = tracker.sync_ide_session(match_b, include_git_info=False)
            self.assertEqual(sb2.generation, gen_b)
            self.assertEqual(
                sb2.clean_turns[3], ("assistant", "chunk1_final_expanded_" + ("X" * 300))
            )
            blocks_b2, _ = build_refiner_context_chunks(
                cfg, session_key=match_b.state_key, tracker=tracker, workspace_cwd=""
            )
            self.assertEqual(blocks_b2[0], blocks_b1[0])  # Unaffected Chunk 0 stays byte-identical!
            joined_tail = "\n".join(blocks_b2[1:])
            self.assertIn("chunk1_final_expanded_", joined_tail)
            self.assertNotIn("chunk1_draft", joined_tail)

    def test_delete_max_seq_tail_preserves_slid_out_history_while_real_reset_rebuilds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = _persist_dir(home)
            acct = urllib.parse.quote(_SLOT_A, safe="!'()*")
            rep_key = f"sand.client.slice.account.{acct}.transcript.replicas.{_UUID_A}"
            cfg = Config()
            tracker = SessionTracker(home_dir=home, env={"HOME": str(home)})

            # Build 201 turns (~300 chars each -> >60K total, crossing a 50K sealed boundary)
            all_entries = [
                _user_entry(i, f"turn_{i:03d}_" + ("x" * 290))
                if i % 2 == 0
                else _bot_entry(i, f"reply_{i:03d}_" + ("y" * 290))
                for i in range(201)
            ]

            # Sync 1: 0..199
            _setup_grokbot_env(home, entries=all_entries[:200], epoch="ep-del-tail")
            match = resolve_grokbot_desktop_session(home=home)
            assert match is not None
            s1 = tracker.sync_ide_session(match, include_git_info=False)
            gen0 = s1.generation
            self.assertEqual(len(s1.clean_turns), 200)
            blocks_1, _ = build_refiner_context_chunks(
                cfg, session_key=match.state_key, tracker=tracker, workspace_cwd=""
            )
            self.assertGreaterEqual(len(blocks_1), 2)

            # Sync 2: slide window to 1..200 -> tracker retains 201 turns (0..200)
            _write_blob_atomic(
                root,
                rep_key,
                _make_replica_doc(all_entries[1:201], epoch="ep-del-tail"),
            )
            s2 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(s2.generation, gen0)
            self.assertEqual(len(s2.clean_turns), 201)
            self.assertTrue(s2.clean_turns[0][1].startswith("turn_000_"))
            self.assertTrue(s2.clean_turns[-1][1].startswith("turn_200_"))

            # Sync 3: delete max_seq=200 with NO new turn -> replica is 1..199 under same epoch
            # MUST remove only 200 and keep slid-out turn 0 + earlier sealed 50K chunk intact!
            _write_blob_atomic(
                root,
                rep_key,
                _make_replica_doc(all_entries[1:200], epoch="ep-del-tail"),
            )
            s3 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(s3.generation, gen0)
            self.assertEqual(len(s3.clean_turns), 200)
            self.assertTrue(s3.clean_turns[0][1].startswith("turn_000_"))
            self.assertTrue(s3.clean_turns[-1][1].startswith("reply_199_"))
            blocks_3, _ = build_refiner_context_chunks(
                cfg, session_key=match.state_key, tracker=tracker, workspace_cwd=""
            )
            self.assertEqual(blocks_3[0], blocks_1[0])

            # Sync 4: delete another tail turn (199 -> 1..198) -> still preserves 0..198 (199 turns)
            _write_blob_atomic(
                root,
                rep_key,
                _make_replica_doc(all_entries[1:199], epoch="ep-del-tail"),
            )
            s4 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(s4.generation, gen0)
            self.assertEqual(len(s4.clean_turns), 199)
            self.assertTrue(s4.clean_turns[0][1].startswith("turn_000_"))
            self.assertTrue(s4.clean_turns[-1][1].startswith("turn_198_"))

            # Sync 5: real same-epoch restart from seq=0..1 with new entry IDs/timestamps MUST rebuild!
            _write_blob_atomic(
                root,
                rep_key,
                _make_replica_doc(
                    [
                        _user_entry(0, "brand new chat 0", entry_id="t2s0", timestamp_ms=1700009000000),
                        _bot_entry(1, "brand new reply 1", entry_id="t2s1", timestamp_ms=1700009001000),
                    ],
                    epoch="ep-del-tail",
                ),
            )
            s5 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(s5.generation, gen0 + 1)
            self.assertEqual(
                s5.clean_turns,
                (("user", "brand new chat 0"), ("assistant", "brand new reply 1")),
            )

    def test_explicit_general_and_unreadable_selection_delivery_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = {"HOME": str(home), "AGENT_VOICE_INPUT_HOME": str(home / ".avi")}
            cfg = Config()
            tracker = SessionTracker(home_dir=home, env=env)
            grok_win = ForegroundWindow(
                301, "Grok Bot", "Grok Bot", bundle_id=GROKBOT_BUNDLE_ID
            )

            # (1) Explicit general mode on Grok Bot: skips replica context completely, yet
            #     pastes when staying on Bot A and blocks when switching to Bot B mid-ASR or mid-rec.
            _setup_grokbot_env(
                home,
                slot=_SLOT_A,
                agent_id=_UUID_A,
                entries=[_user_entry(1, "Bot A secret context")],
            )

            plat_stay = _RecordingPlatform(grok_win)
            with mock.patch(
                "agent_voice_input.daemon_pipeline.resolve_grokbot_desktop_session",
                side_effect=AssertionError("explicit general must not read replica"),
            ):
                res_stay = run_pipeline_once(
                    _voiced_wav(),
                    cfg=cfg,
                    env=env,
                    tracker=tracker,
                    asr_provider=_DummyAsr("显式通用同窗保留粘贴"),
                    refiner=NoopRefiner(),
                    platform=plat_stay,
                    origin_window=grok_win,
                    audio_source="ptt",
                    mode="general",
                )
            self.assertTrue(res_stay.ok)
            self.assertEqual(res_stay.mode, "general")
            self.assertIsNone(res_stay.session)
            assert res_stay.paste is not None
            self.assertTrue(res_stay.paste.pasted)
            self.assertEqual(res_stay.paste.reason, "pasted")

            class _SwitchToBotBAsr(_DummyAsr):
                def transcribe(self, wav_bytes, context, **kwargs):  # type: ignore[override]
                    _setup_grokbot_env(
                        home,
                        slot=_SLOT_A,
                        agent_id=_UUID_B,
                        entries=[_user_entry(1, "Bot B chat")],
                    )
                    return super().transcribe(wav_bytes, context, **kwargs)

            plat_sw = _RecordingPlatform(grok_win)
            res_sw = run_pipeline_once(
                _voiced_wav(),
                cfg=cfg,
                env=env,
                tracker=tracker,
                asr_provider=_SwitchToBotBAsr("显式通用切Bot防误贴"),
                refiner=NoopRefiner(),
                platform=plat_sw,
                origin_window=grok_win,
                audio_source="ptt",
                mode="general",
            )
            self.assertTrue(res_sw.ok)
            self.assertEqual(res_sw.mode, "general")
            self.assertIsNone(res_sw.session)
            assert res_sw.paste is not None
            self.assertFalse(res_sw.paste.pasted)
            self.assertTrue(res_sw.paste.clipboard)
            self.assertEqual(res_sw.paste.reason, "focus_changed")

            # Also verify explicit general with origin_probe locked on Bot A -> switched before Stage 1
            _setup_grokbot_env(
                home,
                slot=_SLOT_A,
                agent_id=_UUID_A,
                entries=[_user_entry(1, "Bot A chat")],
            )
            init_sel, init_checked = _capture_grokbot_origin_selection(
                grok_win, home=home, env=env
            )
            self.assertTrue(init_checked)
            self.assertIsNotNone(init_sel)
            probe_gen = _OriginWindowProbe(
                _RecordingPlatform(grok_win),
                grok_win,
                seq_id=77,
                grokbot_home=home,
                grokbot_env=env,
                initial_grokbot_selection=init_sel,
                initial_grokbot_checked=init_checked,
            )
            _setup_grokbot_env(
                home,
                slot=_SLOT_A,
                agent_id=_UUID_B,
                entries=[_user_entry(1, "Bot B chat")],
            )
            plat_probe_sw = _RecordingPlatform(grok_win)
            res_probe_sw = run_pipeline_once(
                _voiced_wav(),
                cfg=cfg,
                env=env,
                tracker=tracker,
                asr_provider=_DummyAsr("显式通用录中切Bot"),
                refiner=NoopRefiner(),
                platform=plat_probe_sw,
                origin_window=grok_win,
                origin_probe=probe_gen,
                audio_source="ptt",
                mode="general",
            )
            self.assertTrue(res_probe_sw.ok)
            self.assertEqual(res_probe_sw.mode, "general")
            assert res_probe_sw.paste is not None
            self.assertFalse(res_probe_sw.paste.pasted)
            self.assertTrue(res_probe_sw.paste.clipboard)
            self.assertEqual(res_probe_sw.paste.reason, "focus_changed")

            # (2) Unreadable selection at recording start (e.g. unlogged-in, empty state, or
            #     future storage change):
            #     - If unreadable throughout (origin=None, Stage 1=None, delivery=None): stays in
            #       general mode without forcing origin_drifted=True, allowing standard foreground
            #       window (bundle_id + hwnd) focus checks to auto-paste.
            #     - If a conversation becomes selected by Stage 1 (origin=None -> Stage 1=B):
            #       immediately marks origin_drifted=True and falls back to clipboard!
            #     - If still None at Stage 1, then a conversation becomes selected before delivery
            #       (origin=None -> Stage 1=None -> delivery=B): same_window_verifier blocks paste!
            empty_home = Path(td) / "unreadable_home"
            empty_home.mkdir()
            empty_env = {"HOME": str(empty_home), "AGENT_VOICE_INPUT_HOME": str(empty_home / ".avi")}
            empty_tracker = SessionTracker(home_dir=empty_home, env=empty_env)

            # 2a-i) Unreadable throughout (origin=None, Stage 1=None, delivery=None) -> pastes!
            u_sel, u_checked = _capture_grokbot_origin_selection(
                grok_win, home=empty_home, env=empty_env
            )
            self.assertTrue(u_checked)
            self.assertIsNone(u_sel)
            probe_unavail = _OriginWindowProbe(
                _RecordingPlatform(grok_win),
                grok_win,
                seq_id=78,
                grokbot_home=empty_home,
                grokbot_env=empty_env,
                initial_grokbot_selection=u_sel,
                initial_grokbot_checked=u_checked,
            )

            plat_unavail = _RecordingPlatform(grok_win)
            res_unavail = run_pipeline_once(
                _voiced_wav(),
                cfg=cfg,
                env=empty_env,
                tracker=empty_tracker,
                asr_provider=_DummyAsr("全程无身份降级general正常粘贴"),
                refiner=NoopRefiner(),
                platform=plat_unavail,
                origin_window=grok_win,
                origin_probe=probe_unavail,
                audio_source="ptt",
            )
            self.assertTrue(res_unavail.ok)
            self.assertEqual(res_unavail.mode, "general")
            self.assertIsNone(res_unavail.session)
            assert res_unavail.paste is not None
            self.assertTrue(res_unavail.paste.pasted)
            self.assertEqual(res_unavail.paste.reason, "pasted")
            self.assertFalse(plat_unavail.deliver_calls[-1][1].origin_drifted)

            # 2a-ii) origin=None -> Stage 1 sees Bot B selected -> origin_drifted=True (clipboard!)
            stage1_appear_home = Path(td) / "stage1_appear_home"
            stage1_appear_home.mkdir()
            stage1_appear_env = {
                "HOME": str(stage1_appear_home),
                "AGENT_VOICE_INPUT_HOME": str(stage1_appear_home / ".avi"),
            }
            stage1_appear_tracker = SessionTracker(home_dir=stage1_appear_home, env=stage1_appear_env)
            u_sel2, u_checked2 = _capture_grokbot_origin_selection(
                grok_win, home=stage1_appear_home, env=stage1_appear_env
            )
            self.assertTrue(u_checked2)
            self.assertIsNone(u_sel2)
            probe_stage1_appear = _OriginWindowProbe(
                _RecordingPlatform(grok_win),
                grok_win,
                seq_id=80,
                grokbot_home=stage1_appear_home,
                grokbot_env=stage1_appear_env,
                initial_grokbot_selection=u_sel2,
                initial_grokbot_checked=u_checked2,
            )
            # User clicks into Bot B before Stage 1 runs
            _setup_grokbot_env(
                stage1_appear_home,
                slot=_SLOT_A,
                agent_id=_UUID_B,
                entries=[_user_entry(1, "Bot B entered before Stage 1")],
            )
            plat_s1_app = _RecordingPlatform(grok_win)
            res_s1_app = run_pipeline_once(
                _voiced_wav(),
                cfg=cfg,
                env=stage1_appear_env,
                tracker=stage1_appear_tracker,
                asr_provider=_DummyAsr("起录无身份Stage1切入B防误贴"),
                refiner=NoopRefiner(),
                platform=plat_s1_app,
                origin_window=grok_win,
                origin_probe=probe_stage1_appear,
                audio_source="ptt",
            )
            self.assertTrue(res_s1_app.ok)
            self.assertEqual(res_s1_app.mode, "general")
            self.assertIsNone(res_s1_app.session)
            assert res_s1_app.paste is not None
            self.assertFalse(res_s1_app.paste.pasted)
            self.assertTrue(res_s1_app.paste.clipboard)
            self.assertEqual(res_s1_app.paste.reason, "focus_changed")
            self.assertTrue(plat_s1_app.deliver_calls[-1][1].origin_drifted)

            # 2a-iii) origin=None -> Stage 1=None -> delivery sees Bot B entered mid-ASR -> verifier blocks!
            deliv_appear_home = Path(td) / "deliv_appear_home"
            deliv_appear_home.mkdir()
            deliv_appear_env = {
                "HOME": str(deliv_appear_home),
                "AGENT_VOICE_INPUT_HOME": str(deliv_appear_home / ".avi"),
            }
            deliv_appear_tracker = SessionTracker(home_dir=deliv_appear_home, env=deliv_appear_env)
            u_sel3, u_checked3 = _capture_grokbot_origin_selection(
                grok_win, home=deliv_appear_home, env=deliv_appear_env
            )
            self.assertTrue(u_checked3)
            self.assertIsNone(u_sel3)
            probe_deliv_appear = _OriginWindowProbe(
                _RecordingPlatform(grok_win),
                grok_win,
                seq_id=81,
                grokbot_home=deliv_appear_home,
                grokbot_env=deliv_appear_env,
                initial_grokbot_selection=u_sel3,
                initial_grokbot_checked=u_checked3,
            )

            class _SelectBotBMidAsr(_DummyAsr):
                def transcribe(self, wav_bytes, context, **kwargs):  # type: ignore[override]
                    _setup_grokbot_env(
                        deliv_appear_home,
                        slot=_SLOT_A,
                        agent_id=_UUID_B,
                        entries=[_user_entry(1, "Bot B selected before delivery")],
                    )
                    return super().transcribe(wav_bytes, context, **kwargs)

            plat_deliv_app = _RecordingPlatform(grok_win)
            res_deliv_app = run_pipeline_once(
                _voiced_wav(),
                cfg=cfg,
                env=deliv_appear_env,
                tracker=deliv_appear_tracker,
                asr_provider=_SelectBotBMidAsr("起录与Stage1无身份投递前切入B拦截"),
                refiner=NoopRefiner(),
                platform=plat_deliv_app,
                origin_window=grok_win,
                origin_probe=probe_deliv_appear,
                audio_source="ptt",
            )
            self.assertTrue(res_deliv_app.ok)
            self.assertEqual(res_deliv_app.mode, "general")
            self.assertIsNone(res_deliv_app.session)
            assert res_deliv_app.paste is not None
            self.assertFalse(res_deliv_app.paste.pasted)
            self.assertTrue(res_deliv_app.paste.clipboard)
            self.assertEqual(res_deliv_app.paste.reason, "focus_changed")
            self.assertFalse(plat_deliv_app.deliver_calls[-1][1].origin_drifted)

            # 2b) No origin_probe (e.g. selftest_wav / direct pipeline) and persistence dir absent:
            #     stays general & pastes if still absent at delivery, yet blocks if Bot B enters before delivery
            no_persist_home = Path(td) / "no_persist"
            no_persist_home.mkdir()
            no_persist_env = {
                "HOME": str(no_persist_home),
                "AGENT_VOICE_INPUT_HOME": str(no_persist_home / ".avi"),
            }
            no_persist_tracker = SessionTracker(home_dir=no_persist_home, env=no_persist_env)
            plat_np = _RecordingPlatform(grok_win)
            res_np = run_pipeline_once(
                _voiced_wav(),
                cfg=cfg,
                env=no_persist_env,
                tracker=no_persist_tracker,
                asr_provider=_DummyAsr("无持久化目录降级general正常粘贴"),
                refiner=NoopRefiner(),
                platform=plat_np,
                origin_window=grok_win,
                audio_source="ptt",
            )
            self.assertTrue(res_np.ok)
            self.assertEqual(res_np.mode, "general")
            self.assertIsNone(res_np.session)
            assert res_np.paste is not None
            self.assertTrue(res_np.paste.pasted)
            self.assertEqual(res_np.paste.reason, "pasted")
            self.assertFalse(plat_np.deliver_calls[-1][1].origin_drifted)

            class _SelectBotBNoProbeAsr(_DummyAsr):
                def transcribe(self, wav_bytes, context, **kwargs):  # type: ignore[override]
                    _setup_grokbot_env(
                        no_persist_home,
                        slot=_SLOT_A,
                        agent_id=_UUID_B,
                        entries=[_user_entry(1, "Bot B entered during direct pipeline")],
                    )
                    return super().transcribe(wav_bytes, context, **kwargs)

            plat_np_sw = _RecordingPlatform(grok_win)
            res_np_sw = run_pipeline_once(
                _voiced_wav(),
                cfg=cfg,
                env=no_persist_env,
                tracker=no_persist_tracker,
                asr_provider=_SelectBotBNoProbeAsr("无probe投递前切入B拦截"),
                refiner=NoopRefiner(),
                platform=plat_np_sw,
                origin_window=grok_win,
                audio_source="ptt",
            )
            self.assertTrue(res_np_sw.ok)
            self.assertEqual(res_np_sw.mode, "general")
            assert res_np_sw.paste is not None
            self.assertFalse(res_np_sw.paste.pasted)
            self.assertTrue(res_np_sw.paste.clipboard)
            self.assertEqual(res_np_sw.paste.reason, "focus_changed")

            # 2b-bis) Concrete origin agent_A captured at recording start, then selection DISAPPEARS
            #         before Stage 1 -> MUST still strictly set origin_drifted=True (clipboard fallback)!
            disappear_home = Path(td) / "disappear_home"
            disappear_home.mkdir()
            disappear_env = {
                "HOME": str(disappear_home),
                "AGENT_VOICE_INPUT_HOME": str(disappear_home / ".avi"),
            }
            disappear_tracker = SessionTracker(home_dir=disappear_home, env=disappear_env)
            _setup_grokbot_env(
                disappear_home,
                slot=_SLOT_A,
                agent_id=_UUID_A,
                entries=[_user_entry(1, "Bot A before disappear")],
            )
            d_sel, d_checked = _capture_grokbot_origin_selection(
                grok_win, home=disappear_home, env=disappear_env
            )
            self.assertTrue(d_checked)
            self.assertIsNotNone(d_sel)
            probe_disappear = _OriginWindowProbe(
                _RecordingPlatform(grok_win),
                grok_win,
                seq_id=79,
                grokbot_home=disappear_home,
                grokbot_env=disappear_env,
                initial_grokbot_selection=d_sel,
                initial_grokbot_checked=d_checked,
            )
            # Remove selection file so cur_sel becomes None before Stage 1
            acct_a = urllib.parse.quote(_SLOT_A, safe="!'()*")
            sel_blob_path = _persist_dir(disappear_home) / (
                encode_grokbot_blob_name(
                    f"sand.client.slice.account.{acct_a}.selection.last-agent"
                )
                or ""
            )
            sel_blob_path.unlink()
            plat_dis = _RecordingPlatform(grok_win)
            res_dis = run_pipeline_once(
                _voiced_wav(),
                cfg=cfg,
                env=disappear_env,
                tracker=disappear_tracker,
                asr_provider=_DummyAsr("起点有A终点消失必须防误贴"),
                refiner=NoopRefiner(),
                platform=plat_dis,
                origin_window=grok_win,
                origin_probe=probe_disappear,
                audio_source="ptt",
            )
            self.assertTrue(res_dis.ok)
            self.assertEqual(res_dis.mode, "general")
            self.assertIsNone(res_dis.session)
            assert res_dis.paste is not None
            self.assertFalse(res_dis.paste.pasted)
            self.assertTrue(res_dis.paste.clipboard)
            self.assertEqual(res_dis.paste.reason, "focus_changed")
            self.assertTrue(plat_dis.deliver_calls[-1][1].origin_drifted)

            # 2c) Explicit general via run_selftest_wav_request(deliver=True, mode="general"):
            #     switching Bot A -> Bot B mid-ASR is intercepted and kept on clipboard!
            _setup_grokbot_env(
                home,
                slot=_SLOT_A,
                agent_id=_UUID_A,
                entries=[_user_entry(1, "Bot A selftest")],
            )
            wav_file = Path(td) / "selftest.wav"
            wav_file.write_bytes(_voiced_wav())
            plat_st = _RecordingPlatform(grok_win)
            st_resp = run_selftest_wav_request(
                {"mode": "general", "no_diag": True},
                wav_path=wav_file,
                origin_win=grok_win,
                deliver=True,
                eff_deadline=None,
                stop_evt=threading.Event(),
                cancel_token=None,
                peer_disconnected=None,
                cfg=cfg,
                creds=ProviderCredentials(),
                selftest_tracker=tracker,
                asr_provider=_SwitchToBotBAsr("selftest通用切Bot"),
                refiner=NoopRefiner(),
                platform=plat_st,
                runtime_dir=Path(td),
                env=env,
                known_cwds_snap=(),
                alloc_seq_fn=lambda _no_diag: 99,
                deliver_for_selftest_fn=lambda text, **kw: plat_st.deliver_text(
                    text,
                    origin_window=kw["origin_window"],
                    same_window_verifier=kw.get("same_window_verifier"),
                ),
                build_summary_fn=lambda seq, res, _dry: build_pipeline_summary(seq, res),
                record_diag_fn=lambda _s: None,
            )
            self.assertTrue(st_resp["ok"])
            self.assertEqual(st_resp["routing"]["mode"], "general")
            self.assertFalse(st_resp["pasted"])
            self.assertTrue(st_resp["clipboard"])
            self.assertEqual(st_resp["paste_reason"], "focus_changed")

    def test_real_reset_with_same_seq_common_phrase_rebuilds_via_entry_identity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = _persist_dir(home)
            acct = urllib.parse.quote(_SLOT_A, safe="!'()*")
            rep_key = f"sand.client.slice.account.{acct}.transcript.replicas.{_UUID_A}"
            cfg = Config()
            tracker = SessionTracker(home_dir=home, env={"HOME": str(home)})

            # Old conversation: 0..205 where seq=10 is the common phrase "继续"
            old_entries = [
                _user_entry(
                    i,
                    "继续" if i == 10 else f"old-turn-{i}",
                    entry_id=f"old-{i}",
                    timestamp_ms=1700000000000 + i * 1000,
                )
                if i % 2 == 0
                else _bot_entry(
                    i,
                    f"old-reply-{i}",
                    entry_id=f"old-{i}",
                    timestamp_ms=1700000000000 + i * 1000,
                )
                for i in range(206)
            ]
            # Sync 1: 0..199, Sync 2: slide to 6..205
            _setup_grokbot_env(home, entries=old_entries[:200], epoch="ep-same")
            match = resolve_grokbot_desktop_session(home=home)
            assert match is not None
            s1 = tracker.sync_ide_session(match, include_git_info=False)
            gen0 = s1.generation
            _write_blob_atomic(
                root, rep_key, _make_replica_doc(old_entries[6:206], epoch="ep-same")
            )
            s2 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(s2.generation, gen0)
            self.assertEqual(len(s2.clean_turns), 206)
            self.assertEqual(s2.clean_turns[0], ("user", "old-turn-0"))

            # Sync 3: true reset under same epoch, already slid to 2..201;
            # seq=10 is ALSO "继续", but entry IDs and timestampMs belong to the new session!
            new_entries = [
                _user_entry(
                    i,
                    "继续" if i == 10 else f"new-turn-{i}",
                    entry_id=f"new-{i}",
                    timestamp_ms=1700009000000 + i * 1000,
                )
                if i % 2 == 0
                else _bot_entry(
                    i,
                    f"new-reply-{i}",
                    entry_id=f"new-{i}",
                    timestamp_ms=1700009000000 + i * 1000,
                )
                for i in range(2, 202)
            ]
            _write_blob_atomic(
                root, rep_key, _make_replica_doc(new_entries, epoch="ep-same")
            )
            s3 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(s3.generation, gen0 + 1)
            self.assertEqual(len(s3.clean_turns), 200)
            self.assertEqual(s3.clean_turns[0], ("user", "new-turn-2"))
            self.assertEqual(s3.clean_turns[-1], ("assistant", "new-reply-201"))
            blocks, _ = build_refiner_context_chunks(
                cfg, session_key=match.state_key, tracker=tracker, workspace_cwd=""
            )
            joined = "\n".join(blocks)
            self.assertNotIn("old-turn-0", joined)
            self.assertNotIn("old-turn-1", joined)
            self.assertIn("new-turn-2", joined)

            # Sync 4: even if IDs collide, distinct timestampMs alone still detects a real reset
            ts_only_reset = [
                _user_entry(
                    i,
                    "继续" if i == 10 else f"ts-turn-{i}",
                    entry_id=f"new-{i}",
                    timestamp_ms=1700019000000 + i * 1000,
                )
                for i in range(2, 12)
            ]
            _write_blob_atomic(
                root, rep_key, _make_replica_doc(ts_only_reset, epoch="ep-same")
            )
            s4 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(s4.generation, gen0 + 2)
            self.assertEqual(len(s4.clean_turns), 10)
            self.assertEqual(s4.clean_turns[0], ("user", "ts-turn-2"))

            # Synthetic fixture omitting both id & timestampMs:
            # (a) single common short phrase overlap -> MUST rebuild (not misclassified as tail delete)
            # (b) full matching multi-turn overlap -> safely preserved as tail delete
            bare_a = [
                {"seq": 1, "kind": "message", "role": "user", "content": "继续"},
                {"seq": 2, "kind": "message", "role": "user", "content": "older question two"},
                {"seq": 3, "kind": "message", "role": "user", "content": "older question three"},
            ]
            _setup_grokbot_env(home, agent_id=_UUID_B, entries=bare_a, epoch="ep-bare")
            match_b = resolve_grokbot_desktop_session(home=home)
            assert match_b is not None
            rep_key_b = f"sand.client.slice.account.{acct}.transcript.replicas.{_UUID_B}"
            sb1 = tracker.sync_ide_session(match_b, include_git_info=False)
            gen_b = sb1.generation

            # Tail delete (drop seq=3, seq=1..2 identical without id/ts) -> preserves generation
            _write_blob_atomic(
                root, rep_key_b, _make_replica_doc(bare_a[:2], epoch="ep-bare")
            )
            sb2 = tracker.sync_ide_session(match_b, include_git_info=False)
            self.assertEqual(sb2.generation, gen_b)
            self.assertEqual(len(sb2.clean_turns), 2)

            # Reset leaving only a single short common phrase "继续" (no id/ts) -> MUST rebuild
            _write_blob_atomic(
                root,
                rep_key_b,
                _make_replica_doc(
                    [{"seq": 1, "kind": "message", "role": "user", "content": "继续"}],
                    epoch="ep-bare",
                ),
            )
            sb3 = tracker.sync_ide_session(match_b, include_git_info=False)
            self.assertEqual(sb3.generation, gen_b + 1)

            # Disjoint/mismatched text without id/ts -> MUST rebuild
            _write_blob_atomic(
                root,
                rep_key_b,
                _make_replica_doc(
                    [
                        {"seq": 1, "kind": "message", "role": "user", "content": "one long unique prompt for fallback"},
                        {"seq": 2, "kind": "message", "role": "user", "content": "second prompt"},
                    ],
                    epoch="ep-bare-2",
                ),
            )
            sb4 = tracker.sync_ide_session(match_b, include_git_info=False)
            gen_b2 = sb4.generation
            _write_blob_atomic(
                root,
                rep_key_b,
                _make_replica_doc(
                    [{"seq": 1, "kind": "message", "role": "user", "content": "different text at seq 1"}],
                    epoch="ep-bare-2",
                ),
            )
            sb5 = tracker.sync_ide_session(match_b, include_git_info=False)
            self.assertEqual(sb5.generation, gen_b2 + 1)

    def test_event_heavy_tail_delete_with_draft_completion_preserves_slid_out_history(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = _persist_dir(home)
            acct = urllib.parse.quote(_SLOT_A, safe="!'()*")
            rep_key = f"sand.client.slice.account.{acct}.transcript.replicas.{_UUID_A}"
            cfg = Config()
            tracker = SessionTracker(home_dir=home, env={"HOME": str(home)})

            events_1_to_198 = [_event_entry(i) for i in range(1, 199)]

            # Sync 1: 0..199 where seq=0 is early user text, seq=1..198 are non-text events,
            # and seq=199 is an in-progress streaming assistant draft.
            _setup_grokbot_env(
                home,
                entries=[
                    _user_entry(0, "early_slid_out_context_turn"),
                    *events_1_to_198,
                    _bot_entry(199, "streaming draft"),
                ],
                epoch="ep-events",
            )
            match = resolve_grokbot_desktop_session(home=home)
            assert match is not None
            s1 = tracker.sync_ide_session(match, include_git_info=False)
            gen0 = s1.generation
            self.assertEqual(
                s1.clean_turns,
                (("user", "early_slid_out_context_turn"), ("assistant", "streaming draft")),
            )

            # Sync 2: window slides to 1..200 (seq=0 slides out of the 200-entry window;
            # seq=200 adds a follow-up user turn).
            _write_blob_atomic(
                root,
                rep_key,
                _make_replica_doc(
                    [
                        *events_1_to_198,
                        _bot_entry(199, "streaming draft"),
                        _user_entry(200, "temporary follow-up"),
                    ],
                    epoch="ep-events",
                ),
            )
            s2 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(s2.generation, gen0)
            self.assertEqual(
                s2.clean_turns,
                (
                    ("user", "early_slid_out_context_turn"),
                    ("assistant", "streaming draft"),
                    ("user", "temporary follow-up"),
                ),
            )

            # Sync 3: delete seq=200 follow-up WHILE seq=199 draft completes to final text.
            # Zero text turns match verbatim inside 1..199, yet all 199 raw entry identities match!
            _write_blob_atomic(
                root,
                rep_key,
                _make_replica_doc(
                    [
                        *events_1_to_198,
                        _bot_entry(199, "completed final answer"),
                    ],
                    epoch="ep-events",
                ),
            )
            s3 = tracker.sync_ide_session(match, include_git_info=False)
            self.assertEqual(s3.generation, gen0)
            self.assertEqual(
                s3.clean_turns,
                (
                    ("user", "early_slid_out_context_turn"),
                    ("assistant", "completed final answer"),
                ),
            )
            blocks, _ = build_refiner_context_chunks(
                cfg, session_key=match.state_key, tracker=tracker, workspace_cwd=""
            )
            joined = "\n".join(blocks)
            self.assertIn("early_slid_out_context_turn", joined)
            self.assertIn("completed final answer", joined)
            self.assertNotIn("streaming draft", joined)
            self.assertNotIn("temporary follow-up", joined)

            # Verify parse_grokbot_replica bounds entry_identities to last 200 entries and
            # sanitizes non-string id / bool timestampMs cleanly without retaining message body.
            oversized = [_event_entry(i) for i in range(205)]
            oversized[-1] = {
                "seq": 204,
                "id": 12345,
                "timestampMs": True,
                "kind": "message",
                "role": "user",
                "content": "sensitive body never in identities",
            }
            rep = parse_grokbot_replica(
                json.dumps(_make_replica_doc(oversized, epoch="ep-cap")).encode("utf-8")
            )
            assert rep is not None
            self.assertEqual(len(rep.entry_identities), 200)
            self.assertEqual(rep.entry_identities[0][0], 5)
            self.assertEqual(rep.entry_identities[-1], (204, "", None))


if __name__ == "__main__":
    unittest.main()
