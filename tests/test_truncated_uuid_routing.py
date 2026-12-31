"""Comprehensive unit tests for arbitrary truncated UUID prefix fault tolerance across all platforms."""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from agent_voice_input import _remote_probe, session_ctx, session_discovery  # noqa: E402
from agent_voice_input._tmux import TmuxClientInfo, TmuxPaneInfo, TmuxServerSnapshot  # noqa: E402
from agent_voice_input.cancel import CancelToken  # noqa: E402
from agent_voice_input.deferred_paste import (  # noqa: E402
    PendingDeliveryMailbox,
    UUID_SLOT_ANCHOR_LEN,
    extract_windows_title_anchor,
    macos_deferred_target_key,
    windows_deferred_target_key,
    windows_probe_matches_target_key,
)
from agent_voice_input.platform_common import (  # noqa: E402
    DeferredProbeResult,
    ForegroundWindow,
    is_terminal_title_drifted,
    session_tokens_match,
)
from agent_voice_input.platform_macos import (  # noqa: E402
    MacOSPlatform,
    _GHOSTTY_INPUT_SCRIPT,
    _has_conflicting_session_token,
)
from agent_voice_input.platform_win_shim import (  # noqa: E402
    SHIM_SCRIPT,
    _build_win_paste_title_guards,
)
from agent_voice_input.remote_foreground import strip_host_tags_from_title  # noqa: E402
from agent_voice_input.session_ctx import SessionTracker  # noqa: E402
from agent_voice_input.session_model import SessionState, parse_window_title_hint  # noqa: E402
from agent_voice_input.session_registry import (  # noqa: E402
    _lookup_by_short_prefix,
    _lookup_in_registry_detailed,
    write_session_registry_entry,
)


def _write_codex_rollout(path: Path, sid: str, cwd: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(
            {
                "type": "session_meta",
                "payload": {"id": sid, "cwd": cwd, "source": "cli"},
            }
        ),
        json.dumps(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "hello codex"}],
                },
            }
        ),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_claude_jsonl(path: Path, sid: str, cwd: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(
            {
                "type": "user",
                "sessionId": sid,
                "cwd": cwd,
                "isSidechain": False,
                "message": {"role": "user", "content": "hello claude"},
            }
        )
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_fake_proc(
    proc_root: Path,
    pid: int,
    *,
    comm: str,
    ppid: int,
    cwd: str,
    cmdline: list[str],
    fds: dict[str, str],
) -> None:
    pdir = proc_root / str(pid)
    (pdir / "fd").mkdir(parents=True, exist_ok=True)
    (pdir / "comm").write_text(comm + "\n", encoding="utf-8")
    (pdir / "cmdline").write_bytes(b"\x00".join(a.encode("utf-8") for a in cmdline) + b"\x00")
    # stat fields: pid (comm) state ppid pgrp session tty_nr tpgid ...
    rest = " ".join(["S", str(ppid), str(pid), str(pid), "0", str(pid)] + ["0"] * 20)
    (pdir / "stat").write_text(f"{pid} ({comm}) {rest}\n", encoding="utf-8")
    os.symlink(cwd, pdir / "cwd")
    for fd_name, target in fds.items():
        os.symlink(target, pdir / "fd" / fd_name)


class TestTruncatedUuidParsingAndMatching(unittest.TestCase):
    """Verify arbitrary truncated UUID regex, normalization, negative examples, and mutual-prefix rules."""

    FULL = "0196abcd-1111-4222-8333-444444444444"

    def test_strip_host_tags_always_strips_whitespace(self) -> None:
        self.assertEqual(strip_host_tags_from_title("  proj | 0196abcd-1111-4222-8333-44444  "), "proj | 0196abcd-1111-4222-8333-44444")
        self.assertEqual(strip_host_tags_from_title("  proj | 0196abcd-1111-4222-8333-44444 [@devbox]  "), "proj | 0196abcd-1111-4222-8333-44444")
        self.assertEqual(strip_host_tags_from_title(""), "")

    def test_arbitrary_lengths_delimiters_and_remote_probe_parity(self) -> None:
        cases: list[tuple[str, str, bool, bool]] = [
            # (title, expected_token, is_full_uuid, is_truncated_uuid)
            ("proj | 0196abcd-1111-4222-8...", "0196abcd-1111-4222-8", False, True),
            ("proj | 0196abcd-1111-4222-8333...", "0196abcd-1111-4222-8333", False, True),
            ("proj | 0196abcd-1111-4222-8333\u2026", "0196abcd-1111-4222-8333", False, True),
            # 24-char trailing dash stripped to 23-char
            ("proj | 0196abcd-1111-4222-8333-...", "0196abcd-1111-4222-8333", False, True),
            ("proj | 0196abcd-1111-4222-8333-", "0196abcd-1111-4222-8333", False, True),
            ("proj | 0196abcd-1111-4222-8333-4...", "0196abcd-1111-4222-8333-4", False, True),
            ("proj | 0196abcd-1111-4222-8333-44444...", "0196abcd-1111-4222-8333-44444", False, True),
            ("proj | 0196abcd-1111-4222-8333-444444\u2026", "0196abcd-1111-4222-8333-444444", False, True),
            ("proj | 0196abcd-1111-4222-8333-4444444", "0196abcd-1111-4222-8333-4444444", False, True),
            ("  proj | 0196ABCD-1111-4222-8333-4444444   ", "0196abcd-1111-4222-8333-4444444", False, True),
            ("proj | 0196abcd-1111-4222-8333-44444 [@devbox]", "0196abcd-1111-4222-8333-44444", False, True),
            ("proj | 0196abcd-1111-4222-8333-44444444444...", "0196abcd-1111-4222-8333-44444444444", False, True),
            (f"proj | {self.FULL}", self.FULL, True, False),
            (f"proj | {self.FULL}...", self.FULL, True, False),
            # Mid-title with ellipsis followed by non-word separator
            ("0196abcd-1111-4222-8333-44444... | Action Required", "0196abcd-1111-4222-8333-44444", False, True),
            ("0196abcd-1111-4222-8333-44444\u2026 (codex)", "0196abcd-1111-4222-8333-44444", False, True),
        ]
        for title, want_tok, want_full, want_trunc in cases:
            with self.subTest(title=title):
                hint = parse_window_title_hint(title)
                self.assertIsNotNone(hint)
                assert hint is not None
                self.assertEqual(hint.session_token, want_tok)
                self.assertEqual(hint.is_full_uuid, want_full)
                self.assertEqual(hint.is_truncated_uuid, want_trunc)
                r_tok, r_full, _r_cli, _r_exp = _remote_probe._parse_title_hint(title)
                self.assertEqual(r_tok, want_tok)
                self.assertEqual(r_full, want_full)
                self.assertEqual(_remote_probe._is_trunc_uuid_token(r_tok), want_trunc)

    def test_negative_examples_strictly_rejected(self) -> None:
        negatives = [
            "proj | 0196abcd-1111-4222-...",
            "proj | 0196abcd-1111-4222-\u2026",
            "proj | 0196abcd-1111-4222-",
            "proj | 0196abcd-1111-4222-8333-4444....",
            "proj | 0196abcd-1111-4222-8333-4444...foo",
            "proj | 0196abcd-1111-4222-8333-4444\u2026bar",
            "proj | 0196abcd-1111-4222-8333-4444.../sub",
            r"proj | 0196abcd-1111-4222-8333-4444...\sub",
            "proj | 0196abcd-1111-4222-8333-44444 mid-sentence",
            "/mnt/0196abcd-1111-4222-8333-44444...",
            r"C:\work\0196abcd-1111-4222-8333-44444...",
            "foo-0196abcd-1111-4222-8333-44444...",
            "id_0196abcd-1111-4222-8333-44444...",
            "x0196abcd-1111-4222-8333-44444...",
            "2026-12-25",
            "2026-12-25...",
            "deadbeef0123456789abcdef0123456789abcdef",
            "0196abcd-1111-4222-8333-4444444444445",
        ]
        for title in negatives:
            with self.subTest(title=title):
                self.assertIsNone(parse_window_title_hint(title))
                self.assertEqual(_remote_probe._parse_title_hint(title)[0], "")

    def test_rightmost_match_transition_and_injection_defense(self) -> None:
        # Unnamed -> named transition / body text mentions another full 36-char UUID,
        # while the real session's truncated UUID sits on the right -> rightmost MUST win!
        title = "fix 11111111-1111-4111-8111-111111111111 bug | 22222222-2222-4222-8222-22222..."
        hint = parse_window_title_hint(title)
        self.assertIsNotNone(hint)
        assert hint is not None
        self.assertEqual(hint.session_token, "22222222-2222-4222-8222-22222")
        self.assertTrue(hint.is_truncated_uuid)
        self.assertFalse(hint.is_full_uuid)
        self.assertEqual(_remote_probe._parse_title_hint(title)[:2], ("22222222-2222-4222-8222-22222", False))

        # Tag precedence still holds: [cli:#tok] > [#tok] > bare UUID/truncated UUID
        t_hash = "proj | 22222222-2222-4222-8222-22222... [#aabbccdd]"
        self.assertEqual(parse_window_title_hint(t_hash).session_token, "aabbccdd")  # type: ignore[union-attr]
        t_pref = "proj | [#aabbccdd] [claude:#deadbeef] 22222222-2222-4222-8222-22222..."
        self.assertEqual(parse_window_title_hint(t_pref).session_token, "deadbeef")  # type: ignore[union-attr]

    def test_session_tokens_match_and_title_drift_matrix(self) -> None:
        self.assertTrue(session_tokens_match(self.FULL, "0196abcd-1111-4222-8333-44444"))
        self.assertTrue(session_tokens_match("0196abcd-1111-4222-8333-44444", self.FULL))
        self.assertTrue(session_tokens_match("0196abcd-1111-4222-8", self.FULL))
        self.assertTrue(session_tokens_match("0196abcd-1111-4222-8333", "0196abcd-1111-4222-8333-444444"))
        self.assertTrue(session_tokens_match("A1B2C3D4", "a1b2c3d4"))
        # Strictly reject short tags & diverging prefixes
        self.assertFalse(session_tokens_match("a1b2c3d4", "a1b2c3"))
        self.assertFalse(session_tokens_match("a1b2c3", "a1b2c3d4"))
        self.assertFalse(session_tokens_match("0196abcd", self.FULL))
        self.assertFalse(session_tokens_match(self.FULL, "0196abcd"))
        self.assertFalse(session_tokens_match("0196abcd-1111-4222-8333-44444", "0196abcd-1111-4222-8333-55555"))
        self.assertFalse(session_tokens_match("", self.FULL))
        self.assertFalse(session_tokens_match(self.FULL, ""))

        # Action Required state transition must NOT trigger terminal title drift
        self.assertFalse(
            is_terminal_title_drifted(
                f"proj | chat | {self.FULL}",
                "[ ! ] Action Required | proj | chat | 0196abcd-1111-4222-8333-44444...",
                origin_token=self.FULL,
                current_token="0196abcd-1111-4222-8333-44444",
            )
        )
        self.assertFalse(
            is_terminal_title_drifted(
                "[ ! ] Action Required | proj | chat | 0196abcd-1111-4222-8333-44444...",
                f"proj | chat | {self.FULL}",
                origin_token="0196abcd-1111-4222-8333-44444",
                current_token=self.FULL,
            )
        )
        self.assertTrue(
            is_terminal_title_drifted(
                "proj | 0196abcd-1111-4222-8333-44444...",
                "proj | 0196abcd-1111-4222-8333-55555...",
                origin_token="0196abcd-1111-4222-8333-44444",
                current_token="0196abcd-1111-4222-8333-55555",
            )
        )
        self.assertTrue(
            is_terminal_title_drifted(
                "claude [#a1b2c3d4]",
                "claude [#a1b2c3]",
                origin_token="a1b2c3d4",
                current_token="a1b2c3",
            )
        )


class TestTruncatedUuidRoutingAndFailClosed(unittest.TestCase):
    """Verify native Windows, WSL2, tmux, and remote SSH truncated UUID routing & strict multi-hit fail-closed."""

    def test_native_windows_named_codex_truncated_uuid_and_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-win-trunc-") as td:
            root = Path(td)
            home = root / "home"
            rt = root / "runtime"
            repo = root / "repo"
            repo.mkdir()
            sid_a = "0196abcd-1111-4222-8333-444444444441"
            sid_b = "0196abcd-1111-4222-8333-444444444442"
            # Uppercase SID in meta to exercise .lower() prefix matching in session_discovery
            jf_a = home / ".codex" / "sessions" / "2026" / "12" / "25" / f"rollout-20261225-{sid_a}.jsonl"
            _write_codex_rollout(jf_a, sid_a.upper(), str(repo))

            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=root / "no_proc",
                tmux_probe_fn=lambda: TmuxServerSnapshot(),
            )
            with mock.patch.object(session_ctx._os_compat, "is_wsl_or_posix_host", return_value=False):
                # 1. Unique truncated UUID resolves named Codex session on native Windows
                hit = tracker.resolve_session("my-repo | named-chat | 0196abcd-1111-4222-8333-44444...")
                self.assertIsNotNone(hit)
                assert hit is not None
                self.assertEqual(hit.cli, "codex")
                self.assertEqual(hit.session_id.lower(), sid_a)
                self.assertEqual(hit.matched_by, "title_prefix")

                # 2. Structured claude prefix excludes codex -> fail closed
                self.assertIsNone(
                    tracker.resolve_session("claude · my-repo 0196abcd-1111-4222-8333-44444...")
                )

                # 3. Plain [#8hex] still does NOT enter disk fallback on native Windows
                self.assertIsNone(tracker.resolve_session("codex [#0196abcd]"))

                # 4. 0-hit truncated UUID fails closed
                self.assertIsNone(
                    tracker.resolve_session("my-repo | 99999999-1111-4222-8333-44444...")
                )

                # 5. >=2 colliding Codex sessions on disk sharing the same truncated prefix MUST fail closed
                jf_b = home / ".codex" / "sessions" / "2026" / "12" / "25" / f"rollout-20261225-{sid_b}.jsonl"
                _write_codex_rollout(jf_b, sid_b, str(repo))
                self.assertIsNone(
                    tracker.resolve_session("my-repo | named-chat | 0196abcd-1111-4222-8333-44444...")
                )
                # Longer non-colliding prefix (36-char full UUID) still resolves uniquely
                hit_full = tracker.resolve_session(f"my-repo | {sid_a}")
                self.assertIsNotNone(hit_full)
                assert hit_full is not None
                self.assertEqual(hit_full.session_id.lower(), sid_a)

    def test_claude_storage_case_insensitive_prefix_match(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-cl-case-") as td:
            root = Path(td)
            home = root / "home"
            repo = root / "repo"
            repo.mkdir()
            sid = "0196abcd-1111-4222-8333-444444444444"
            enc = _remote_probe.encode_claude_project_dir(str(repo))[0]
            jf = home / ".claude" / "projects" / enc / f"{sid}.jsonl"
            _write_claude_jsonl(jf, sid.upper(), str(repo))
            hits_cwd = session_discovery._collect_claude_storage_matches(
                home,
                matched_by="title_prefix",
                file_glob="0196abcd-1111-4222-8333-44444*.jsonl",
                sid_prefix="0196abcd-1111-4222-8333-44444",
                eff_cwd=str(repo),
                include_global=False,
            )
            self.assertEqual(len(hits_cwd), 1)
            hits_glob = session_discovery._collect_claude_storage_matches(
                home,
                matched_by="title_prefix",
                file_glob="0196abcd-1111-4222-8333-44444*.jsonl",
                sid_prefix="0196abcd-1111-4222-8333-44444",
                include_global=True,
                allow_empty_global=True,
            )
            self.assertEqual(len(hits_glob), 1)

    def test_storage_matches_uppercase_sid_prefix_normalized_directly(self) -> None:
        """Directly passing uppercase sid_prefix must match lowercase stored SIDs in both Codex & Claude."""
        with tempfile.TemporaryDirectory(prefix="avi-upper-prefix-") as td:
            root = Path(td)
            home = root / "home"
            repo = root / "repo"
            repo.mkdir()
            sid = "0196abcd-1111-4222-8333-444444444444"
            upper_prefix = "0196ABCD-1111-4222-8333-44444"

            codex_jf = home / ".codex" / "sessions" / "2026" / "12" / "25" / f"rollout-20261225-{sid}.jsonl"
            _write_codex_rollout(codex_jf, sid, str(repo))
            codex_hits = session_discovery._collect_codex_storage_matches(
                home,
                matched_by="title_prefix",
                file_glob="rollout-*-0196abcd-1111-4222-8333-44444*.jsonl",
                sid_prefix=upper_prefix,
            )
            self.assertEqual(len(codex_hits), 1)
            self.assertEqual(codex_hits[0].session_id, sid)

            enc = _remote_probe.encode_claude_project_dir(str(repo))[0]
            claude_jf = home / ".claude" / "projects" / enc / f"{sid}.jsonl"
            _write_claude_jsonl(claude_jf, sid, str(repo))
            claude_cwd_hits = session_discovery._collect_claude_storage_matches(
                home,
                matched_by="title_prefix",
                file_glob="0196abcd-1111-4222-8333-44444*.jsonl",
                sid_prefix=upper_prefix,
                eff_cwd=str(repo),
                include_global=False,
            )
            self.assertEqual(len(claude_cwd_hits), 1)
            self.assertEqual(claude_cwd_hits[0].session_id, sid)

            claude_global_hits = session_discovery._collect_claude_storage_matches(
                home,
                matched_by="title_prefix",
                file_glob="0196abcd-1111-4222-8333-44444*.jsonl",
                sid_prefix=upper_prefix,
                include_global=True,
                allow_empty_global=True,
            )
            self.assertEqual(len(claude_global_hits), 1)
            self.assertEqual(claude_global_hits[0].session_id, sid)

    def test_uppercase_filename_matching_and_windows_ntfs_normcase_dedup(self) -> None:
        """Uppercase filenames match case-insensitively; mixed-case collides; Win11 NTFS C--/c-- dedups."""
        import fnmatch

        with tempfile.TemporaryDirectory(prefix="avi-case-fs-") as td:
            root = Path(td)
            home, repo = root / "home", root / "repo"
            repo.mkdir()
            sid_a = "0196abcd-1111-4222-8333-aaaa11111111"
            sid_b = "0196abcd-1111-4222-8333-bbbb22222222"

            pat_codex = f"rollout-*-{session_discovery._ci_hex_glob('0196abcd-1111-4222-8333')}*.jsonl"
            self.assertTrue(fnmatch.fnmatchcase(f"rollout-20261225-{sid_b.upper()}.jsonl", pat_codex))
            self.assertTrue(fnmatch.fnmatchcase(f"rollout-20261225-{sid_a.lower()}.jsonl", pat_codex))
            pat_rem = f"rollout-*-{_remote_probe._ci_hex_glob('0196abcd-1111-4222-8333')}*.jsonl"
            self.assertTrue(fnmatch.fnmatchcase(f"rollout-20261225-{sid_b.upper()}.jsonl", pat_rem))

            jf_upper = home / ".codex" / "sessions" / "2026" / "12" / "25" / f"rollout-20261225-{sid_b.upper()}.jsonl"
            _write_codex_rollout(jf_upper, sid_b.upper(), str(repo))
            hint_b = parse_window_title_hint("0196abcd-1111-4222-8333-bbbb...")
            assert hint_b is not None
            hit_loc, _ = _lookup_by_short_prefix(hint_b, home, root / "no_proc", ())
            self.assertIsNotNone(hit_loc)
            assert hit_loc is not None
            self.assertEqual(hit_loc.session_id.lower(), sid_b)

            hit_rem = _remote_probe._lookup_by_token(
                "0196abcd-1111-4222-8333-bbbb", "codex", False, home, root / "no_proc", [], {}
            )
            self.assertIsNotNone(hit_rem)
            assert hit_rem is not None
            self.assertEqual(hit_rem["session_id"].lower(), sid_b)

            jf_lower = home / ".codex" / "sessions" / "2026" / "12" / "25" / f"rollout-20261225-{sid_a}.jsonl"
            _write_codex_rollout(jf_lower, sid_a, str(repo))
            hint_shared = parse_window_title_hint("0196abcd-1111-4222-8333...")
            assert hint_shared is not None
            hit_coll, v_coll = _lookup_by_short_prefix(hint_shared, home, root / "no_proc", ())
            self.assertIsNone(hit_coll)
            self.assertTrue(v_coll.ambiguous)
            self.assertIsNone(
                _remote_probe._lookup_by_token("0196abcd-1111-4222-8333", "codex", False, home, root / "no_proc", [], {})
            )

            # Win11 NTFS normcase dedup: C-- and c-- variants pointing to the same file count as 1
            cl_dir = home / ".claude" / "projects" / "C--Users-dev-repo"
            cl_file = cl_dir / f"{sid_a}.jsonl"
            _write_claude_jsonl(cl_file, sid_a, str(repo))
            with (
                mock.patch.object(
                    session_discovery,
                    "encode_claude_project_dir",
                    return_value=["C--Users-dev-repo", "c--Users-dev-repo"],
                ),
                mock.patch.object(
                    session_discovery,
                    "_safe_wsl_glob_files",
                    side_effect=lambda d, depth, fg, *, wsl: [
                        str(home / ".claude" / "projects" / ("c--Users-dev-repo" if "c--" in str(d) else "C--Users-dev-repo") / f"{sid_a}.jsonl")
                    ],
                ),
                mock.patch.object(
                    session_discovery,
                    "_read_claude_root_meta",
                    return_value=(True, sid_a, str(repo)),
                ),
                mock.patch.object(os.path, "normcase", side_effect=lambda p: p.lower()),
            ):
                hits = session_discovery._collect_claude_storage_matches(
                    home,
                    matched_by="title_prefix",
                    file_glob=f"{session_discovery._ci_hex_glob('0196abcd-1111-4222-8333')}*.jsonl",
                    sid_prefix="0196abcd-1111-4222-8333",
                    eff_cwd=str(repo),
                    include_global=True,
                )
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0].session_id, sid_a)

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink fixtures")
    def test_wsl2_same_dir_disambiguation_stale_recovery_and_multi_hit_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-wsl-trunc-") as td:
            root = Path(td)
            home = root / "home"
            rt = root / "runtime"
            proc = root / "proc"
            repo = root / "repo"
            repo.mkdir()
            pts1 = root / "pts1"
            pts2 = root / "pts2"
            pts1.write_text("", encoding="utf-8")
            pts2.write_text("", encoding="utf-8")

            sid1 = "0196abcd-1111-4222-8333-aaaa11111111"
            sid2 = "0196abcd-1111-4222-8333-bbbb22222222"
            jf1 = home / ".codex" / "sessions" / "2026" / "12" / "25" / f"rollout-20261225-{sid1}.jsonl"
            jf2 = home / ".codex" / "sessions" / "2026" / "12" / "25" / f"rollout-20261225-{sid2}.jsonl"
            _write_codex_rollout(jf1, sid1, str(repo))
            _write_codex_rollout(jf2, sid2, str(repo))

            _write_fake_proc(proc, 401, comm="codex", ppid=1, cwd=str(repo), cmdline=["codex"], fds={"0": str(pts1), "3": str(jf1)})
            _write_fake_proc(proc, 402, comm="codex", ppid=1, cwd=str(repo), cmdline=["codex"], fds={"0": str(pts2), "3": str(jf2)})

            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=proc,
                tmux_probe_fn=lambda: TmuxServerSnapshot(),
            )
            # 1. Two Codex sessions in the same dir cleanly separated by truncated UUID prefix
            h1 = tracker.resolve_session("repo | tab-a | 0196abcd-1111-4222-8333-aaaa...")
            h2 = tracker.resolve_session("repo | tab-b | 0196abcd-1111-4222-8333-bbbb...")
            self.assertIsNotNone(h1)
            self.assertIsNotNone(h2)
            assert h1 is not None and h2 is not None
            self.assertEqual(h1.session_id, sid1)
            self.assertEqual(h2.session_id, sid2)

            # 2. Shared truncated prefix across both live sessions MUST fail closed (ambiguous)
            self.assertIsNone(tracker.resolve_session("repo | 0196abcd-1111-4222-8333..."))

            # 3. Registry multi-hit with truncated UUID returns ambiguous=True
            write_session_registry_entry(rt, cli="codex", session_id=sid1, jsonl_path=str(jf1), cwd=str(repo), agent_pid=401)
            write_session_registry_entry(rt, cli="claude", session_id=sid2, jsonl_path=str(jf2), cwd=str(repo), agent_pid=402)
            hint_shared = parse_window_title_hint("repo | 0196abcd-1111-4222-8333...")
            assert hint_shared is not None
            reg_hit, reg_verdict = _lookup_in_registry_detailed(hint_shared, [rt], home, proc)
            self.assertIsNone(reg_hit)
            self.assertTrue(reg_verdict.ambiguous)

            # 4. WSL2 stale_exited live process recovery for truncated UUID:
            #    stale registry entry (dead pid 999) + unique live /proc process (pid 401) -> recovers with title_prefix
            for f in (rt / "sessions").glob("*.json"):
                f.unlink()
            write_session_registry_entry(rt, cli="codex", session_id=sid1, jsonl_path=str(jf1), cwd=str(repo), agent_pid=999)
            rec_hit = tracker.resolve_session(
                "repo | tab-a | 0196abcd-1111-4222-8333-aaaa...",
                allow_unscoped_fallback=True,
            )
            self.assertIsNotNone(rec_hit)
            assert rec_hit is not None
            self.assertEqual(rec_hit.session_id, sid1)
            self.assertEqual(rec_hit.matched_by, "title_prefix")

            # Stale recovery with 2 colliding live processes fails closed!
            self.assertIsNone(
                tracker.resolve_session(
                    "repo | 0196abcd-1111-4222-8333...",
                    allow_unscoped_fallback=True,
                )
            )

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink fixtures")
    def test_tmux_selection_outer_hint_pane_disambiguation_and_exclusion(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-tmux-trunc-") as td:
            root = Path(td)
            home = root / "home"
            rt = root / "runtime"
            proc = root / "proc"
            repo = root / "repo"
            repo.mkdir()
            pts1 = root / "pts1"
            pts1.write_text("", encoding="utf-8")

            sid1 = "0196abcd-1111-4222-8333-aaaa11111111"
            sid2 = "0196abcd-1111-4222-8333-aaaa22222222"
            jf1 = home / ".codex" / "sessions" / "2026" / "12" / "25" / f"rollout-20261225-{sid1}.jsonl"
            jf2 = home / ".codex" / "sessions" / "2026" / "12" / "25" / f"rollout-20261225-{sid2}.jsonl"
            _write_codex_rollout(jf1, sid1, str(repo))
            _write_codex_rollout(jf2, sid2, str(repo))

            pane1 = TmuxPaneInfo("%1", "$0", "@0", True, True, 500, str(pts1), "/tmp/s1.sock", str(repo), f"codex {sid1}")
            pane2 = TmuxPaneInfo("%2", "$1", "@1", True, True, 600, "/dev/pts/99", "/tmp/s2.sock", str(repo), "codex 99999999-1111-4222-8333-999999999999")
            c1 = TmuxClientInfo(session_id="$0", window_id="@0", pane_id="%1", activity=10.0, client_tty="/dev/pts/10", client_pid=100, focused=False, socket_path="/tmp/s1.sock")
            c2 = TmuxClientInfo(session_id="$1", window_id="@1", pane_id="%2", activity=20.0, client_tty="/dev/pts/11", client_pid=101, focused=True, socket_path="/tmp/s2.sock")
            snap = TmuxServerSnapshot(clients=(c1, c2), panes=(pane1, pane2))

            tracker = SessionTracker(home_dir=home, runtime_dir=rt, proc_root=proc, tmux_probe_fn=lambda: snap)
            # _select_active_tmux_target matches truncated outer title against full pane_title
            picked = tracker._select_active_tmux_target(snap, "codex | 0196abcd-1111-4222-8333-aaaa11...")
            self.assertIsNotNone(picked)
            assert picked is not None
            self.assertEqual(picked[1].pane_id, "%1")

            # _outer_hint_belongs_to_tmux matches truncated outer hint against full pane_title
            outer_h = parse_window_title_hint("codex | 0196abcd-1111-4222-8333-aaaa11...")
            assert outer_h is not None
            self.assertTrue(SessionTracker._outer_hint_belongs_to_tmux("", outer_h, pane1))

            # Pane with 2 colliding live processes inside the pane + truncated pane title MUST fail closed
            _write_fake_proc(proc, 500, comm="bash", ppid=1, cwd=str(repo), cmdline=["bash"], fds={"0": str(pts1)})
            _write_fake_proc(proc, 501, comm="codex", ppid=500, cwd=str(repo), cmdline=["codex"], fds={"0": str(pts1), "3": str(jf1)})
            _write_fake_proc(proc, 502, comm="codex", ppid=500, cwd=str(repo), cmdline=["codex"], fds={"0": str(pts1), "3": str(jf2)})
            pane_dual = TmuxPaneInfo("%1", "$0", "@0", True, True, 500, str(pts1), "/tmp/s1.sock", str(repo), "codex 0196abcd-1111-4222-8333-aaaa...")
            hit_dual, _ = tracker._resolve_tmux_active_pane_detailed(pane_dual, [rt])
            self.assertIsNone(hit_dual)

            # Single live process in pane resolves uniquely with truncated pane title
            for p in (proc / "502").rglob("*"):
                if p.is_symlink() or p.is_file():
                    p.unlink()
            for p in sorted((proc / "502").rglob("*"), reverse=True):
                p.rmdir()
            (proc / "502").rmdir()
            hit_single, _ = tracker._resolve_tmux_active_pane_detailed(pane_dual, [rt])
            self.assertIsNotNone(hit_single)
            assert hit_single is not None
            self.assertEqual(hit_single.session_id, sid1)

            # Non-/proc fallback excludes session whose truncated UUID appears in a tmux pane title
            pane_trunc = TmuxPaneInfo(
                "%1", "$0", "@0", True, True, 500, "/dev/ttys001", "/tmp/s1.sock", str(repo),
                "codex 0196abcd-1111-4222-8333-aaaa11...",
            )
            snap_np = TmuxServerSnapshot(clients=(c1,), panes=(pane_trunc,))
            tracker_np = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=root / "no_proc",
                tmux_probe_fn=lambda: snap_np,
            )
            # Outer window is a different non-tmux tab matching repo, while sid1 belongs to pane_trunc:
            # sid1 MUST be excluded by tmux_pane_uuids so sid2 wins instead of hijacking pane_trunc's sid1!
            non_tmux_hit = tracker_np.resolve_session("codex repo", window_cwd=str(repo))
            self.assertIsNotNone(non_tmux_hit)
            assert non_tmux_hit is not None
            self.assertEqual(non_tmux_hit.session_id, sid2)

    def test_lookup_by_short_prefix_unverified_agy_lock_fails_closed_for_truncated_uuid(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-agy-trunc-") as td:
            root = Path(td)
            home = root / "home"
            repo = root / "repo"
            repo.mkdir()
            sid_c = "0196abcd-1111-4222-8333-444444444441"
            jf_c = home / ".codex" / "sessions" / "2026" / "12" / "25" / f"rollout-20261225-{sid_c}.jsonl"
            _write_codex_rollout(jf_c, sid_c, str(repo))
            pdir = home / ".gemini" / "antigravity-cli" / "presence"
            pdir.mkdir(parents=True)
            real_scandir = os.scandir

            def _scandir_eio(p=".", *a, **kw):
                if os.fspath(p) == str(pdir):
                    raise OSError(errno.EIO, "i/o error", os.fspath(p))
                return real_scandir(p, *a, **kw)

            hint = parse_window_title_hint("0196abcd-1111-4222-8333-44444...")
            assert hint is not None
            with (
                mock.patch.object(session_discovery, "_effective_is_wsl", return_value=False),
                mock.patch("os.scandir", side_effect=_scandir_eio),
            ):
                hit, verdict = _lookup_by_short_prefix(hint, home, root / "no_proc", ())
            self.assertIsNone(hit)
            self.assertTrue(verdict.ambiguous)
            self.assertTrue(verdict.agy_owner_unverified)

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink fixtures")
    def test_remote_probe_truncated_uuid_disambiguation_tmux_and_cache(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-rem-trunc-") as td:
            root = Path(td)
            home = root / "home"
            proc = root / "proc"
            repo = root / "repo"
            repo.mkdir()
            pts1 = root / "pts1"
            pts1.write_text("", encoding="utf-8")

            sid1 = "0196abcd-1111-4222-8333-aaaa11111111"
            sid2 = "0196abcd-1111-4222-8333-aaaa22222222"
            jf1 = home / ".codex" / "sessions" / "2026" / "12" / "25" / f"rollout-20261225-{sid1}.jsonl"
            jf2 = home / ".codex" / "sessions" / "2026" / "12" / "25" / f"rollout-20261225-{sid2}.jsonl"
            _write_codex_rollout(jf1, sid1, str(repo))
            _write_codex_rollout(jf2, sid2, str(repo))

            # 1. Remote storage lookup: unique prefix resolves, colliding prefix fails closed
            hit1 = _remote_probe._lookup_by_token(
                "0196abcd-1111-4222-8333-aaaa11", "codex", False, home, root / "no_proc", [], {}
            )
            self.assertIsNotNone(hit1)
            assert hit1 is not None
            self.assertEqual(hit1["session_id"], sid1)

            hit_amb = _remote_probe._lookup_by_token(
                "0196abcd-1111-4222-8333-aaaa", "codex", False, home, root / "no_proc", [], {}
            )
            self.assertIsNone(hit_amb)

            # 2. Remote tmux pane with full UUID matches truncated outer raw_tok via session_tokens_match
            _write_fake_proc(proc, 700, comm="bash", ppid=1, cwd=str(repo), cmdline=["bash"], fds={"0": str(pts1)})
            _write_fake_proc(proc, 701, comm="codex", ppid=700, cwd=str(repo), cmdline=["codex"], fds={"0": str(pts1), "3": str(jf1)})
            fake_pane = {
                "pane_id": "%9",
                "pane_pid": 700,
                "cwd": str(repo),
                "pane_title": f"codex {sid1}",
            }
            with mock.patch.object(_remote_probe, "_probe_remote_tmux_active_pane", return_value=fake_pane):
                res, err = _remote_probe._resolve_remote_session(
                    {"title": "codex | 0196abcd-1111-4222-8333-aaaa11..."}, home, proc, {}
                )
                self.assertEqual(err, "")
                self.assertIsNotNone(res)
                assert res is not None
                self.assertEqual(res["session_id"], sid1)
                self.assertEqual(res["matched_by"], "remote_tmux_title")

                # Add a 2nd colliding process in the same remote pane -> truncated UUID fails closed
                _write_fake_proc(proc, 702, comm="codex", ppid=700, cwd=str(repo), cmdline=["codex"], fds={"0": str(pts1), "3": str(jf2)})
                res_amb, _ = _remote_probe._resolve_remote_session(
                    {"title": "codex | 0196abcd-1111-4222-8333-aaaa..."}, home, proc, {}
                )
                self.assertIsNotNone(res_amb)
                assert res_amb is not None
                # Fails closed to workspace fallback (not picking either colliding codex session!)
                self.assertEqual(res_amb["cli"], "workspace")

            # 3. _find_cached_remote_state: full <-> truncated mutual match & ambiguity fail-closed
            tracker = SessionTracker(home_dir=home, runtime_dir=root / "rt", proc_root=root / "no_proc")
            st1 = SessionState(session_key=f"codex:{sid1}", cli="codex", session_id=sid1, jsonl_path="", is_remote=True, host_name="devbox")
            st2 = SessionState(session_key=f"codex:{sid2}", cli="codex", session_id=sid2, jsonl_path="", is_remote=True, host_name="devbox")
            tracker._states[f"remote:devbox:codex:{sid1}"] = st1
            h_uniq = parse_window_title_hint("codex | 0196abcd-1111-4222-8333-aaaa11...")
            self.assertIs(tracker._find_cached_remote_state("devbox", hint=h_uniq), st1)

            tracker._states[f"remote:devbox:codex:{sid2}"] = st2
            amb_box: list[bool] = []
            h_coll = parse_window_title_hint("codex | 0196abcd-1111-4222-8333-aaaa...")
            self.assertIsNone(tracker._find_cached_remote_state("devbox", hint=h_coll, ambiguous_out=amb_box))
            self.assertEqual(amb_box, [True])


class TestCrossPlatformGuardsAndDeferredPaste(unittest.TestCase):
    """Verify macOS guards, Ghostty JXA script, deferred paste slot reuse, and win_shim.ps1 contracts."""

    FULL = "0196abcd-1111-4222-8333-444444444444"
    TRUNC = "0196abcd-1111-4222-8333-44444"

    def test_macos_conflict_and_origin_resolution_guards(self) -> None:
        self.assertFalse(
            _has_conflicting_session_token(
                f"proj | {self.FULL}",
                f"[ ! ] Action Required | proj | {self.TRUNC}...",
            )
        )
        self.assertTrue(
            _has_conflicting_session_token(
                f"proj | {self.TRUNC}...",
                "proj | 0196abcd-1111-4222-8333-55555...",
            )
        )
        self.assertTrue(_has_conflicting_session_token("claude [#a1b2c3d4]", "claude [#a1b2c3]"))

        plat = object.__new__(MacOSPlatform)
        trig = ForegroundWindow(hwnd=10, process="Terminal", bundle_id="com.apple.Terminal", title=f"proj | {self.FULL}")
        res_ok = ForegroundWindow(hwnd=10, process="Terminal", bundle_id="com.apple.Terminal", title=f"proj | {self.TRUNC}...")
        res_bad = ForegroundWindow(hwnd=10, process="Terminal", bundle_id="com.apple.Terminal", title="proj | 0196abcd-1111-4222-8333-55555...")
        self.assertFalse(plat.origin_resolution_conflicted(trig, res_ok))
        self.assertTrue(plat.origin_resolution_conflicted(trig, res_bad))

        # _enrich_window_tmux_target allows truncated <-> full UUID match, blocks mismatch
        win_base = ForegroundWindow(hwnd=10, process="Terminal", bundle_id="com.apple.Terminal", title=f"proj | {self.TRUNC}...", tmux_title_appended=True)
        with mock.patch.object(plat, "_resolve_window_tmux_target", side_effect=lambda *a, **kw: (kw["pane_title_out"].append(f"codex {self.FULL}") or ("/tmp/t.sock", "%1"))):
            enriched = plat._enrich_window_tmux_target(win_base, first_tmux_token=self.TRUNC)
            self.assertFalse(enriched.origin_drifted)
            self.assertTrue(enriched.tmux_title_appended)
        with mock.patch.object(plat, "_resolve_window_tmux_target", side_effect=lambda *a, **kw: (kw["pane_title_out"].append("codex 99999999-1111-4222-8333-999999999999") or ("/tmp/t.sock", "%1"))):
            enriched_bad = plat._enrich_window_tmux_target(win_base, first_tmux_token=self.TRUNC)
            self.assertTrue(enriched_bad.origin_drifted)

    def test_deferred_paste_windows_probe_macos_slot_and_enqueue_reuse(self) -> None:
        win_full = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=f"proj | {self.FULL}")
        win_trunc = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=f"[ ! ] Action Required | proj | {self.TRUNC}...")
        key_full = windows_deferred_target_key(win_full)
        self.assertIsNotNone(key_full)
        assert key_full is not None

        probe_trunc = DeferredProbeResult(app_pid=42, hwnd=100, process="WindowsTerminal.exe", title=win_trunc.title)
        probe_diff = DeferredProbeResult(app_pid=42, hwnd=100, process="WindowsTerminal.exe", title="proj | 99999999-1111-4222-8333-55555...")
        self.assertTrue(windows_probe_matches_target_key(probe_trunc, key_full))
        self.assertFalse(windows_probe_matches_target_key(probe_diff, key_full))

        # PendingDeliveryMailbox.enqueue reuses the same slot across full <-> truncated UUID change
        mb = PendingDeliveryMailbox(
            platform_kind="windows",
            deliver_lock=threading.Lock(),
            probe_fn=lambda **kw: None,
            deliver_fn=lambda *a, **kw: ("retry_later", {}),
            root_cancel_token=CancelToken(),
            is_paused_fn=lambda: True,
        )
        try:
            self.assertTrue(mb.enqueue(origin_win=win_full, text="first", seq_id=1, fallback_id=10, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(mb.enqueue(origin_win=win_trunc, text="second", seq_id=2, fallback_id=11, shim_instance_id=1, timeout_sec=60))
            with mb._dp_lock:
                self.assertEqual(len(mb._slots), 1)
                slot = next(iter(mb._slots.values()))
                self.assertEqual([it.text for it in slot.items], ["first", "second"])
        finally:
            mb.close()

        # _select_macos_slot_for_probe matches truncated probe title against full origin slot
        mb_mac = PendingDeliveryMailbox(
            platform_kind="macos",
            deliver_lock=threading.Lock(),
            probe_fn=lambda **kw: None,
            deliver_fn=lambda *a, **kw: ("retry_later", {}),
            root_cancel_token=CancelToken(),
            is_paused_fn=lambda: True,
        )
        try:
            g1 = ForegroundWindow(hwnd=200, bundle_id="com.mitchellh.ghostty", process="Ghostty", surface_id="s1", title=f"proj | {self.FULL}")
            g2 = ForegroundWindow(hwnd=200, bundle_id="com.mitchellh.ghostty", process="Ghostty", surface_id="s2", title="proj | 99999999-1111-4222-8333-999999999999")
            self.assertTrue(mb_mac.enqueue(origin_win=g1, text="a", seq_id=1, fallback_id=20, shim_instance_id=1, timeout_sec=60, force_same_slot=True))
            self.assertTrue(mb_mac.enqueue(origin_win=g2, text="b", seq_id=2, fallback_id=21, shim_instance_id=1, timeout_sec=60, force_same_slot=True))
            # Enqueuing truncated variant of g1 reuses g1's slot instead of creating a 3rd slot
            g1_trunc = ForegroundWindow(hwnd=200, bundle_id="com.mitchellh.ghostty", process="Ghostty", surface_id="s1", title=f"proj | {self.TRUNC}...")
            self.assertTrue(mb_mac.enqueue(origin_win=g1_trunc, text="a2", seq_id=3, fallback_id=22, shim_instance_id=1, timeout_sec=60, force_same_slot=True))
            g1_key = mb_mac.resolve_target_key(g1)
            with mb_mac._dp_lock:
                self.assertEqual(len(mb_mac._slots), 2)
                mac_slots = [(k, s.items[0], s.mode, s.away_title) for k, s in mb_mac._slots.items()]
            probe_mac = DeferredProbeResult(bundle_id="com.mitchellh.ghostty", hwnd=200, title=f"proj | {self.TRUNC}...")
            chosen = mb_mac._select_macos_slot_for_probe(probe_mac, mac_slots)
            self.assertEqual(chosen, g1_key)
        finally:
            mb_mac.close()

    def test_fixed_20char_slot_anchor_parity_has_live_items_and_contract_nail(self) -> None:
        """36/29/24/20-char UUIDs share one immutable 20-char TargetKey; unrelated UUIDs split; 20-char collision is accepted contract."""
        self.assertEqual(UUID_SLOT_ANCHOR_LEN, 20)
        forms = (
            f"proj | {self.FULL}",
            f"[ ! ] Action Required | proj | {self.TRUNC}...",
            "proj | 0196abcd-1111-4222-8333-...",
            "proj | 0196abcd-1111-4222-8...",
        )
        # 1. All 36/29/24/20-char forms produce identical TargetKey on Windows, macOS Ghostty, and macOS tmux
        win_keys = [
            windows_deferred_target_key(ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=t))
            for t in forms
        ]
        self.assertTrue(all(k == win_keys[0] and k is not None for k in win_keys))
        self.assertEqual(win_keys[0][5][0], self.FULL[:20])  # type: ignore[index]

        ghostty_keys = [
            macos_deferred_target_key(
                ForegroundWindow(hwnd=200, bundle_id="com.mitchellh.ghostty", process="Ghostty", surface_id="s1", title=t)
            )
            for t in forms
        ]
        self.assertTrue(all(k == ghostty_keys[0] and k is not None for k in ghostty_keys))
        self.assertEqual(ghostty_keys[0][4][0], self.FULL[:20])  # type: ignore[index]

        tmux_keys = [
            macos_deferred_target_key(
                ForegroundWindow(
                    hwnd=200,
                    bundle_id="com.mitchellh.ghostty",
                    process="Ghostty",
                    tmux_socket="/tmp/tmux.sock",
                    tmux_pane="%1",
                    title=t,
                )
            )
            for t in forms
        ]
        self.assertTrue(all(k == tmux_keys[0] and k is not None for k in tmux_keys))
        self.assertEqual(tmux_keys[0][5][0], self.FULL[:20])  # type: ignore[index]

        # 2. Enqueue 36-char -> has_live_items(29-char) returns True with exact dict lookup on both platforms
        for platform_kind in ("windows", "macos"):
            w36 = (
                ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=forms[0])
                if platform_kind == "windows"
                else ForegroundWindow(hwnd=200, bundle_id="com.mitchellh.ghostty", process="Ghostty", surface_id="s1", title=forms[0])
            )
            w29 = (
                ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=forms[1])
                if platform_kind == "windows"
                else ForegroundWindow(hwnd=200, bundle_id="com.mitchellh.ghostty", process="Ghostty", surface_id="s1", title=forms[1])
            )
            w_other = (
                ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title="proj | 99999999-1111-4222-8333-999999999999")
                if platform_kind == "windows"
                else ForegroundWindow(hwnd=200, bundle_id="com.mitchellh.ghostty", process="Ghostty", surface_id="s1", title="proj | 99999999-1111-4222-8333-999999999999")
            )
            mb = PendingDeliveryMailbox(
                platform_kind=platform_kind,
                deliver_lock=threading.Lock(),
                probe_fn=lambda *a, **kw: DeferredProbeResult(
                    bundle_id="com.apple.Safari", hwnd=999, key_down_count=1, key_count_available=True
                ),
                deliver_fn=lambda *a, **kw: ("retry_later", False),
                root_cancel_token=CancelToken(),
                is_paused_fn=lambda: True,
            )
            try:
                self.assertTrue(mb.enqueue(origin_win=w36, text="hello", seq_id=1, fallback_id=10, shim_instance_id=1, timeout_sec=60))
                self.assertTrue(mb.has_live_items(mb.resolve_target_key(w29)))
                self.assertFalse(mb.has_live_items(mb.resolve_target_key(w_other)))
                # Two unrelated UUIDs in the same window occupy 2 separate slots
                self.assertTrue(mb.enqueue(origin_win=w_other, text="other", seq_id=2, fallback_id=11, shim_instance_id=1, timeout_sec=60))
                with mb._dp_lock:
                    self.assertEqual(len(mb._slots), 2)
            finally:
                mb.close()

        # 3. Contract-nail test: two UUIDs sharing the same 20-char prefix share one slot key
        # (accepted out-of-contract boundary), while final paste guards still keep the full raw token
        # and reject the diverging suffix.
        sib_a = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title="proj | 0196abcd-1111-4222-8333-444444444444")
        sib_b = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title="proj | 0196abcd-1111-4222-8333-555555555555")
        self.assertEqual(windows_deferred_target_key(sib_a), windows_deferred_target_key(sib_b))
        self.assertEqual(
            extract_windows_title_anchor(sib_a.title),
            ("tok", ("0196abcd-1111-4222-8333-444444444444", "", "")),
        )
        _, guards_a = _build_win_paste_title_guards(sib_a)
        self.assertEqual(guards_a["expect_session_token"], "0196abcd-1111-4222-8333-444444444444")
        self.assertFalse(session_tokens_match(guards_a["expect_session_token"], "0196abcd-1111-4222-8333-555555555555"))

    def test_unnamed_to_named_cli_word_in_title_preserves_slot_and_omits_expect_cli(self) -> None:
        """Opus §6: Naming a bare Codex UUID thread with another CLI word (e.g. 'claude') must not split slot or trip expect_cli."""
        unnamed = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=f"proj | {self.FULL}")
        named_with_claude = ForegroundWindow(
            hwnd=100, pid=42, process="WindowsTerminal.exe", title=f"proj | fix claude hook | {self.TRUNC}..."
        )
        k_unnamed = windows_deferred_target_key(unnamed)
        k_named = windows_deferred_target_key(named_with_claude)
        self.assertIsNotNone(k_unnamed)
        self.assertEqual(k_unnamed, k_named)
        assert k_unnamed is not None
        self.assertTrue(
            windows_probe_matches_target_key(
                DeferredProbeResult(app_pid=42, hwnd=100, process="WindowsTerminal.exe", title=named_with_claude.title),
                k_unnamed,
            )
        )
        # Bare UUID omits expect_cli so free-text CLI words never trip Windows paste guard
        self.assertEqual(
            _build_win_paste_title_guards(unnamed),
            (True, {"expect_session_token": self.FULL, "expect_host_tag": ""}),
        )
        self.assertEqual(
            _build_win_paste_title_guards(named_with_claude),
            (True, {"expect_session_token": self.TRUNC, "expect_host_tag": ""}),
        )
        # macOS slot anchor also stays stable across unnamed -> named-with-claude
        g_unnamed = ForegroundWindow(hwnd=200, bundle_id="com.mitchellh.ghostty", process="Ghostty", surface_id="s1", title=unnamed.title)
        g_named = ForegroundWindow(hwnd=200, bundle_id="com.mitchellh.ghostty", process="Ghostty", surface_id="s1", title=named_with_claude.title)
        self.assertEqual(macos_deferred_target_key(g_unnamed), macos_deferred_target_key(g_named))
        self.assertFalse(_has_conflicting_session_token(unnamed.title, named_with_claude.title))
        self.assertFalse(
            is_terminal_title_drifted(unnamed.title, named_with_claude.title, origin_token=self.FULL, current_token=self.TRUNC)
        )

        # Bare UUIDs never depend on transient structured_cli_prefix (e.g. project dir named codex/claude)
        codex_dir_full = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=f"codex | {self.FULL}")
        codex_dir_action = ForegroundWindow(
            hwnd=100,
            pid=42,
            process="WindowsTerminal.exe",
            title=f"[ ! ] Action Required | codex | fix claude hook | {self.TRUNC}...",
        )
        structured_win = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=f"claude \u00b7 proj {self.TRUNC}...")
        self.assertEqual(windows_deferred_target_key(codex_dir_full), windows_deferred_target_key(codex_dir_action))
        self.assertNotIn("expect_cli", _build_win_paste_title_guards(codex_dir_full)[1])
        self.assertNotIn("expect_cli", _build_win_paste_title_guards(codex_dir_action)[1])
        self.assertNotIn("expect_cli", _build_win_paste_title_guards(structured_win)[1])

        # Explicit [cli:#...] tags and [#id8] short tags STILL keep cli & expect_cli
        explicit_win = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=f"proj [claude:#{self.FULL}]")
        short_win = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title="repo [#a1b2c3d4]")
        short_codex = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title="codex [#a1b2c3d4]")
        self.assertEqual(_build_win_paste_title_guards(explicit_win)[1].get("expect_cli"), "claude")
        self.assertEqual(_build_win_paste_title_guards(short_win)[1].get("expect_cli"), "")
        self.assertEqual(_build_win_paste_title_guards(short_codex)[1].get("expect_cli"), "codex")

    def test_daemon_deliver_entry_full_trunc_bidirectional_fifo_no_line_jump(self) -> None:
        """VoiceInputDaemon._deliver_for_utterance() must see live queued items across full <-> truncated switch."""
        from types import SimpleNamespace
        from agent_voice_input.daemon import VoiceInputDaemon, _QueuedUtterance
        from agent_voice_input.platform_common import PasteOutcome

        for proj_name in ("proj", "codex", "claude"):
            for platform_kind in ("windows", "macos"):
                for direction in ("full_to_trunc", "trunc_to_full"):
                    with self.subTest(proj_name=proj_name, platform_kind=platform_kind, direction=direction):
                        title_full = f"{proj_name} | {self.FULL}"
                        title_trunc = f"[ ! ] Action Required | {proj_name} | fix claude hook | {self.TRUNC}..."
                        if platform_kind == "windows":
                            win_full = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=title_full)
                            win_trunc = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=title_trunc)
                        else:
                            win_full = ForegroundWindow(hwnd=200, bundle_id="com.mitchellh.ghostty", process="Ghostty", surface_id="s1", title=title_full)
                            win_trunc = ForegroundWindow(hwnd=200, bundle_id="com.mitchellh.ghostty", process="Ghostty", surface_id="s1", title=title_trunc)
                        w1, w2 = (win_full, win_trunc) if direction == "full_to_trunc" else (win_trunc, win_full)
                        deliver_lock = threading.Lock()
                        mb = PendingDeliveryMailbox(
                            platform_kind=platform_kind,
                            deliver_lock=deliver_lock,
                            probe_fn=lambda *a, **kw: DeferredProbeResult(
                                bundle_id="com.apple.Safari", hwnd=999, key_down_count=1, key_count_available=True
                            ),
                            deliver_fn=lambda *a, **kw: ("retry_later", False),
                            root_cancel_token=CancelToken(),
                            is_paused_fn=lambda: True,
                        )
                        deliver_calls: list[dict[str, object]] = []

                        class _StubPlatform:
                            def deliver_text(self, text, **kw):
                                deliver_calls.append({"text": text, **kw})
                                if kw.get("clipboard_only"):
                                    return PasteOutcome(False, True, "clipboard_only", "term", clipboard_seq=len(deliver_calls), shim_instance_id=7)
                                if len(deliver_calls) == 1:
                                    return PasteOutcome(False, True, "focus_changed", "other", clipboard_seq=len(deliver_calls), shim_instance_id=7)
                                # Simulate focus restored on utterance 2: if FIFO slot missed, this would jump the line!
                                return PasteOutcome(True, True, "pasted", "term", clipboard_seq=len(deliver_calls), shim_instance_id=7)

                        d = object.__new__(VoiceInputDaemon)
                        d._deliver_lock = deliver_lock
                        d._stop_evt = threading.Event()
                        d.cfg = SimpleNamespace(delivery=SimpleNamespace(deferred_paste_timeout_sec=120))
                        d._deferred_paste = mb
                        d.platform = _StubPlatform()
                        d._is_recording_or_stopping = lambda: False
                        d._wait_clipboard_settle = lambda _tok: None
                        d._mark_clipboard_busy_locked = lambda: None
                        try:
                            t1 = _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="mic", origin_win=w1)
                            out1 = d._deliver_for_utterance(t1, "first", w1)
                            self.assertFalse(out1.pasted)
                            self.assertTrue(t1.deferred_armed)
                            self.assertFalse(bool(deliver_calls[-1].get("clipboard_only")))
                            self.assertTrue(mb.has_live_items(mb.resolve_target_key(w2)))

                            t2 = _QueuedUtterance(seq_id=2, raw_wav=b"", audio_source="mic", origin_win=w2)
                            out2 = d._deliver_for_utterance(t2, "second", w2)
                            self.assertFalse(out2.pasted)
                            self.assertEqual(out2.reason, "clipboard_only")
                            self.assertTrue(bool(deliver_calls[-1].get("clipboard_only")))
                            self.assertTrue(t2.deferred_armed)
                            with mb._dp_lock:
                                self.assertEqual(len(mb._slots), 1)
                                slot = next(iter(mb._slots.values()))
                                self.assertEqual([it.text for it in slot.items], ["first", "second"])
                        finally:
                            mb.close()

    def test_win_shim_and_jxa_contracts(self) -> None:
        raw = SHIM_SCRIPT.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertEqual([b for b in raw if b >= 128], [])
        ps1 = raw.decode("ascii")
        self.assertIn("function Test-SessionTokensMatch(", ps1)
        self.assertIn("function Get-TitleSessionCli(", ps1)
        self.assertIn("sessionTokensMatch", _GHOSTTY_INPUT_SCRIPT)
        self.assertIn(".replace(/-+$/, \"\")", _GHOSTTY_INPUT_SCRIPT)

    def test_v0306_token_requires_unique_match_truth_table_and_manual_hint(self) -> None:
        from agent_voice_input.session_model import TitleHint
        from agent_voice_input.workspace_ctx import SessionMatch

        cases: list[tuple[str, bool]] = [
            ("", False),
            ("   ", False),
            ("a", True),
            ("a1b2c3", True),
            ("  A1B2C3D  ", True),
            ("a1b2c3d4", False),
            ("A1B2C3D4", False),
            ("a1b2c3d4e5", False),
            # 20..35-char canonical truncated UUID prefixes (8-4-4-x)
            ("0196abcd-1111-4222-8", True),
            ("0196abcd-1111-4222-8333", True),
            ("0196ABCD-1111-4222-8333-44444", True),
            ("  0196abcd-1111-4222-8333-44444444444  ", True),
            # Full 36-char UUID -> exact match, not short/truncated
            ("0196abcd-1111-4222-8333-444444444444", False),
            ("0196ABCD-1111-4222-8333-444444444444", False),
            # Malformed 19-char trailing dash -> not canonical truncated UUID
            ("0196abcd-1111-4222-", False),
        ]
        for tok, want in cases:
            with self.subTest(tok=tok):
                self.assertEqual(_remote_probe._token_requires_unique_match(tok), want)

        # Hand-crafted TitleHint with is_truncated_uuid=False MUST still enforce uniqueness!
        trunc_tok = "0196abcd-1111-4222-8333-44444"
        sid1 = f"{trunc_tok}1111111"
        sid2 = f"{trunc_tok}2222222"
        manual_hint = TitleHint(
            session_token=trunc_tok,
            cli="codex",
            explicit_cli=True,
            is_full_uuid=False,
            is_truncated_uuid=False,
        )
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            rt_dir1 = Path(td) / "rt1"
            rt_dir2 = Path(td) / "rt2"
            write_session_registry_entry(
                rt_dir1, cli="codex", session_id=sid1, jsonl_path="", cwd=td, agent_pid=os.getpid()
            )
            write_session_registry_entry(
                rt_dir2, cli="codex", session_id=sid2, jsonl_path="", cwd=td, agent_pid=os.getpid()
            )
            reg_hit, reg_verd = _lookup_in_registry_detailed(
                manual_hint, [rt_dir1, rt_dir2], home, None
            )
            self.assertIsNone(reg_hit)
            self.assertTrue(reg_verd.ambiguous)

            proc_cands = [
                SessionMatch(cli="codex", session_id=sid1, jsonl_path="", cwd=td, matched_by="proc"),
                SessionMatch(cli="codex", session_id=sid2, jsonl_path="", cwd=td, matched_by="proc"),
            ]
            hit_short, verd_short = _lookup_by_short_prefix(manual_hint, home, None, proc_cands)
            self.assertIsNone(hit_short)
            self.assertTrue(verd_short.ambiguous)

            # Cached remote state lookup also enforces uniqueness for manual_hint
            tracker = SessionTracker(home_dir=home, runtime_dir=rt_dir1, proc_root=None)
            try:
                for sid in (sid1, sid2):
                    skey = f"remote:devbox:codex:{sid}"
                    tracker._states[skey] = SessionState(
                        session_key=skey,
                        cli="codex",
                        session_id=sid,
                        jsonl_path="",
                        cwd="/srv/app",
                        is_remote=True,
                        host_name="devbox",
                        matched_by="remote_ssh",
                    )
                amb_flag: list[bool] = []
                cached = tracker._find_cached_remote_state("devbox", hint=manual_hint, ambiguous_out=amb_flag)
                self.assertIsNone(cached)
                self.assertEqual(amb_flag, [True])
            finally:
                tracker.close()

    def test_guard_uuid_v4_short_pair_effective_cli_and_win_no_uuid_default_contract(self) -> None:
        from agent_voice_input._remote_probe import (
            is_rfc4122_uuid_v4_or_trunc,
            is_strict_8hex,
            is_uuid_v4_short_pair,
            session_tokens_equivalent_for_guard,
        )
        from agent_voice_input.session_model import extract_effective_title_cli

        uuid_v4 = "f1beb941-1111-4222-8333-444444444444"
        uuid_v4_trunc20 = "f1beb941-1111-4222-a"
        uuid_v4_bad_var = "f1beb941-1111-4222-5333-444444444444"
        uuid_v7 = "0196abcd-1111-7222-8333-444444444444"

        self.assertTrue(is_strict_8hex("f1beb941"))
        self.assertTrue(is_strict_8hex(" F1BEB941 "))
        self.assertFalse(is_strict_8hex("f1beb9"))
        self.assertFalse(is_strict_8hex(uuid_v4))
        self.assertTrue(is_rfc4122_uuid_v4_or_trunc(uuid_v4))
        self.assertTrue(is_rfc4122_uuid_v4_or_trunc(uuid_v4_trunc20))
        self.assertFalse(is_rfc4122_uuid_v4_or_trunc("f1beb941-1111-4222-"))
        self.assertFalse(is_rfc4122_uuid_v4_or_trunc(uuid_v4_bad_var))
        self.assertFalse(is_rfc4122_uuid_v4_or_trunc(uuid_v7))

        # Guard equivalence vs strict session_tokens_match separation
        self.assertTrue(is_uuid_v4_short_pair("f1beb941", uuid_v4))
        self.assertTrue(is_uuid_v4_short_pair(uuid_v4, "F1BEB941"))
        self.assertTrue(session_tokens_equivalent_for_guard("f1beb941", uuid_v4))
        self.assertTrue(session_tokens_equivalent_for_guard("f1beb941", uuid_v4_trunc20))
        self.assertFalse(session_tokens_match("f1beb941", uuid_v4))
        self.assertFalse(session_tokens_equivalent_for_guard("0196abcd", uuid_v7))
        self.assertFalse(session_tokens_equivalent_for_guard("f1beb9", uuid_v4))
        self.assertFalse(session_tokens_equivalent_for_guard("f1beb941", uuid_v4_bad_var))
        self.assertFalse(is_uuid_v4_short_pair("", uuid_v4))

        # Effective non-default CLI excludes bare-UUID default "codex" while preserving TitleHint.cli
        bare_title = f"proj | {uuid_v4}"
        bare_hint = parse_window_title_hint(bare_title)
        self.assertIsNotNone(bare_hint)
        assert bare_hint is not None
        self.assertEqual(bare_hint.cli, "codex")
        self.assertEqual(extract_effective_title_cli(bare_title), "")
        self.assertEqual(extract_effective_title_cli(f"agy --conversation={uuid_v4}"), "agy")
        self.assertEqual(extract_effective_title_cli(f"codex {uuid_v4}"), "codex")
        self.assertEqual(extract_effective_title_cli(f"claude --resume {uuid_v4}"), "claude")
        self.assertEqual(extract_effective_title_cli("[claude:#f1beb941]"), "claude")
        self.assertEqual(extract_effective_title_cli("agy [#f1beb941] · repo"), "agy")
        self.assertEqual(extract_effective_title_cli("pwsh | C:/work/[#f1beb941]"), "")
        self.assertEqual(extract_effective_title_cli("zsh"), "")
        self.assertEqual(extract_effective_title_cli(""), "")

        # is_terminal_title_drifted allows same-CLI or bare UUIDv4 short-alias, rejects cross-CLI & UUIDv7
        self.assertFalse(
            is_terminal_title_drifted(
                "agy [#f1beb941] · repo",
                f"agy --conversation={uuid_v4}",
                origin_token="f1beb941",
                current_token=uuid_v4,
            )
        )
        self.assertFalse(
            is_terminal_title_drifted(
                "agy [#f1beb941] · repo",
                bare_title,
                origin_token="f1beb941",
                current_token=uuid_v4,
            )
        )
        self.assertTrue(
            is_terminal_title_drifted(
                "agy [#f1beb941] · repo",
                f"codex {uuid_v4}",
                origin_token="f1beb941",
                current_token=uuid_v4,
            )
        )
        self.assertTrue(
            is_terminal_title_drifted(
                "claude [#f1beb941] · repo",
                f"agy --conversation={uuid_v4}",
                origin_token="f1beb941",
                current_token=uuid_v4,
            )
        )
        self.assertTrue(
            is_terminal_title_drifted(
                "codex [#0196abcd] · repo",
                f"codex {uuid_v7}",
                origin_token="0196abcd",
                current_token=uuid_v7,
            )
        )

        # Windows win_shim.ps1 contract: -NoUuidDefault + Test-SessionTokensEquivalent + 7-bit ASCII
        ps1_path = REPO_ROOT / "src" / "agent_voice_input" / "win_shim.ps1"
        ps1_raw = ps1_path.read_bytes()
        self.assertFalse(ps1_raw.startswith(b"\xef\xbb\xbf"))
        self.assertTrue(all(b < 128 for b in ps1_raw))
        ps1 = ps1_raw.decode("ascii")
        self.assertIn("function Test-UuidV4ShortPair([string]$a, [string]$b)", ps1)
        self.assertIn("function Test-SessionTokensEquivalent([string]$a, [string]$b)", ps1)
        self.assertIn("function Get-TitleSessionCli([string]$title, [switch]$NoUuidDefault)", ps1)
        self.assertIn("if ($isUuid -and -not $NoUuidDefault) { return \"codex\" }", ps1)
        self.assertIn("Get-TitleSessionCli $curTitle -NoUuidDefault", ps1)
        # Strict Test-SessionTokensMatch self-check rejection for 8-hex vs UUIDv4 stays intact
        self.assertIn(
            'if (Test-SessionTokensMatch "0196abcd" "0196abcd-1111-4222-8333-444444444444")',
            ps1,
        )


if __name__ == "__main__":
    unittest.main()
