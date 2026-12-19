"""Tests for Wave 2 Stage 1: suppress.txt parser/conflicts, atomic CAS replace, hotwords check, and validate_hotwords.py."""
from __future__ import annotations

import errno
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_voice_input import cli as cli_mod
from agent_voice_input._vendor.py_zerokit.atomic_io import DirectorySyncError
from agent_voice_input.config import ConfigError
from agent_voice_input.hotwords import (
    HOTWORDS_MAX_BYTES,
    SUPPRESS_MAX_RULES,
    SuppressConflict,
    _HOTWORDS_CACHE,
    _HOTWORDS_CACHE_LOCK,
    _hotwords_cache_key,
    check_hotwords_file,
    clear_hotwords_cache,
    find_suppress_conflicts,
    load_hotwords_table,
    load_suppress_table,
    parse_hotwords_text,
    parse_suppress_text,
    resolve_suppress_hotwords_path,
)
from agent_voice_input.hotwords_budget import (
    format_stage2_vocabulary_hints,
    project_stage1_hotwords,
)
from agent_voice_input.hotwords_edit import (
    HotwordsConcurrentEditError,
    hotwords_edit_lock,
    replace_hotwords_file_if_unchanged,
)


def _run_cli(argv: list[str], env: dict[str, str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with (
        mock.patch.dict(os.environ, env, clear=True),
        mock.patch("sys.stdout", out),
        mock.patch("sys.stderr", err),
    ):
        rc = cli_mod.main(argv)
    return rc, out.getvalue(), err.getvalue()


def _load_validate_script_module():
    script_path = (
        Path(__file__).resolve().parents[1]
        / ".agents"
        / "skills"
        / "manage-hotwords"
        / "scripts"
        / "validate_hotwords.py"
    )
    spec = importlib.util.spec_from_file_location("avi_validate_hotwords_stage1", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestResolveSuppressPath(unittest.TestCase):
    def test_resolve_path_variants_and_hermetic_none(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_file = root / "custom" / "personal.txt"
            self.assertEqual(
                resolve_suppress_hotwords_path(hotwords_path=p_file),
                root / "custom" / "suppress.txt",
            )
            self.assertEqual(
                resolve_suppress_hotwords_path(hotwords_path=str(p_file)),
                root / "custom" / "suppress.txt",
            )
            env = {"HOME": str(root / "home")}
            self.assertEqual(
                resolve_suppress_hotwords_path(env, hotwords_path="~/dir/personal.txt"),
                root / "home" / "dir" / "suppress.txt",
            )
            self.assertEqual(
                resolve_suppress_hotwords_path(env, hotwords_path="   "),
                root / "home" / ".agent-voice-input" / "hotwords" / "suppress.txt",
            )
            self.assertEqual(
                resolve_suppress_hotwords_path(env),
                root / "home" / ".agent-voice-input" / "hotwords" / "suppress.txt",
            )
            self.assertEqual(
                resolve_suppress_hotwords_path(home_dir=root / "explicit"),
                root / "explicit" / ".agent-voice-input" / "hotwords" / "suppress.txt",
            )
            self.assertIsNone(resolve_suppress_hotwords_path({}))


class TestSuppressParser(unittest.TestCase):
    def test_whole_and_targeted_aliases_full_syntax_without_personal_limits(self) -> None:
        text = (
            "\ufeff# Header comment\r\n"
            "\r\n"
            "CommonWord   # inline note\r\n"
            "commonword\r\n"  # duplicate whole term ignored
            "Claude Code <- 克的, 考的，克劳，可乐，靠得，阔的，夸的\r\n"  # >5 aliases + 2-char + full-width comma
            "claude code <- 克的, 克劳德误\r\n"  # multi-line append + dedupe
            "OpenAI <- 欧盘\r\n"
            "OpenRouter <- 欧盘\r\n"  # cross-term shared mishearing allowed
            r"\!BangTerm" + "\r\n"
            r"\!BangAlias <- 邦误" + "\r\n"
            "BothTerm\r\n"
            "BothTerm <- 博误\r\n"
        )
        sup = parse_suppress_text(text)
        self.assertEqual(sup.warnings_count, 0)
        self.assertEqual(sup.diagnostic_warnings(), [])
        self.assertEqual(sup.whole_terms, ("CommonWord", "!BangTerm", "BothTerm"))
        self.assertTrue(sup.is_whole_suppressed("COMMONWORD"))
        self.assertTrue(sup.is_whole_suppressed("!bangterm"))
        self.assertFalse(sup.is_whole_suppressed("Claude Code"))
        self.assertFalse(sup.is_whole_suppressed("   "))

        # >5 aliases preserved, 2-char aliases allowed with zero warnings
        cc_aliases = sup.suppressed_aliases_for("claude code")
        self.assertEqual(len(cc_aliases), 8)
        self.assertEqual(cc_aliases[:3], ("克的", "考的", "克劳"))
        self.assertTrue(sup.is_alias_suppressed("Claude Code", "克的"))
        self.assertTrue(sup.is_alias_suppressed("CLAUDE CODE", "克劳德误"))
        self.assertFalse(sup.is_alias_suppressed("Claude Code", ""))
        self.assertFalse(sup.is_alias_suppressed("Claude Code", "其他"))

        # Cross-term shared alias preserved on both terms
        self.assertTrue(sup.is_alias_suppressed("OpenAI", "欧盘"))
        self.assertTrue(sup.is_alias_suppressed("OpenRouter", "欧盘"))
        self.assertTrue(sup.is_alias_suppressed("!BangAlias", "邦误"))
        self.assertEqual(sup.suppressed_aliases_for("   "), ())

    def test_arrow_lines_never_degrade_to_whole_term_suppression(self) -> None:
        text = (
            "EmptyArrow <-\n"
            "BlankArrow <-   \n"
            "CommasOnly <- , ， , \n"
            "SelfOnly <- selfonly\n"
            "SingleChar <- a\n"
            "BadMorph <- 合法别名, <bad>\n"
            "PinForbidden\n"
            "!PinnedTerm\n"
            "!PinnedArrow <- 误听\n"
            "\u3000!FullWidthPin\n"
            "\u3000\\!FullWidthEscaped\n"
            "\t!TabCtrlPin\n"
            "[legacy_section]\n"
            "UnicodeSep\u2028Broken\n"
            "<<<<<<< HEAD\n"
            "InConflict\n"
            "=======\n"
            "InConflict2\n"
            ">>>>>>> branch\n"
            "GoodTerm\n"
        )
        sup = parse_suppress_text(text)
        # Critical invariant: none of the malformed `<-` lines may degrade to whole-term suppression
        for term in ("EmptyArrow", "BlankArrow", "CommasOnly", "SelfOnly", "SingleChar", "BadMorph"):
            self.assertFalse(sup.is_whole_suppressed(term), f"{term} must not degrade to whole_term")
            self.assertEqual(sup.suppressed_aliases_for(term), ())
        self.assertFalse(sup.is_whole_suppressed("PinnedTerm"))
        self.assertFalse(sup.is_whole_suppressed("PinnedArrow"))
        self.assertFalse(sup.is_whole_suppressed("!FullWidthPin"))
        self.assertFalse(sup.is_whole_suppressed("FullWidthPin"))
        self.assertFalse(sup.is_whole_suppressed("!TabCtrlPin"))
        self.assertTrue(sup.is_whole_suppressed("!FullWidthEscaped"))
        self.assertFalse(sup.is_whole_suppressed("InConflict"))
        self.assertTrue(sup.is_whole_suppressed("PinForbidden"))
        self.assertTrue(sup.is_whole_suppressed("GoodTerm"))
        self.assertEqual(sup.conflict_lines, (15,))
        # 6 malformed arrow + 3 pin-prefix (incl. full-width space) + 1 tab ctrl + 1 section + 1 unicode sep = 12
        self.assertEqual(len(sup.invalid_lines), 12)
        warns = sup.diagnostic_warnings()
        self.assertTrue(any("missing mishearing alias after '<-'" in w for w in warns))
        self.assertTrue(any("pin prefix '!'" in w for w in warns))
        self.assertTrue(any("control characters" in w for w in warns))
        self.assertTrue(any("unresolved git conflict block" in w for w in warns))
        self.assertTrue(any("Unicode line separator" in w for w in warns))

    def test_rule_limit_2000_exact_boundary_and_overflow(self) -> None:
        # Exact 2000 rules -> zero overflow warning
        exact_lines = [f"Exact{i:04d}" for i in range(SUPPRESS_MAX_RULES)]
        sup_exact = parse_suppress_text("\n".join(exact_lines) + "\n")
        self.assertFalse(sup_exact.entry_limit_exceeded)
        self.assertEqual(sup_exact.total_rules, SUPPRESS_MAX_RULES)
        self.assertEqual(sup_exact.warnings_count, 0)

        # 2001 rules -> triggers overflow warning
        sup_2001 = parse_suppress_text("\n".join([*exact_lines, "ExactOverflow"]) + "\n")
        self.assertTrue(sup_2001.entry_limit_exceeded)
        self.assertEqual(sup_2001.total_rules, SUPPRESS_MAX_RULES + 1)
        self.assertFalse(sup_2001.is_whole_suppressed("ExactOverflow"))

        # Mixed whole + expanded aliases overflow (1500 whole + 600 aliases + 1 tail whole = 2101)
        lines = [f"Whole{i:04d}" for i in range(1500)]
        lines.extend(f"Target{i // 3:03d} <- 误听{i:04d}" for i in range(600))
        lines.append("WholeOverflowTail")
        sup = parse_suppress_text("\n".join(lines) + "\n")
        self.assertTrue(sup.entry_limit_exceeded)
        self.assertEqual(sup.total_rules, 2101)
        active_rules = len(sup.whole_terms) + sum(len(v) for v in sup.suppressed_aliases.values())
        self.assertEqual(active_rules, SUPPRESS_MAX_RULES)
        self.assertTrue(any("exceeded 2000 limit" in w for w in sup.diagnostic_warnings()))


class TestLoadSuppressAndConflicts(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX-only: unprivileged os.symlink rejection test")
    def test_load_suppress_missing_symlink_nonregular_encoding_and_size_limit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hw_dir = root / "home" / ".agent-voice-input" / "hotwords"
            hw_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
            env = {"HOME": str(root / "home")}

            # 1. Missing default suppress.txt -> exists=False, no warnings
            sup_missing = load_suppress_table(env=env)
            self.assertFalse(sup_missing.exists)
            self.assertEqual(sup_missing.warnings_count, 0)
            self.assertEqual(sup_missing.path, hw_dir / "suppress.txt")

            # Hermetic None & empty string
            self.assertIsNone(load_suppress_table(env={}).path)
            self.assertIsNone(load_suppress_table("  ", env=env).path)

            # 2. Normal file via Path and str
            sup_file = hw_dir / "suppress.txt"
            sup_file.write_text("NoiseWord\nClaude Code <- 克的\n", encoding="utf-8")
            sup_ok = load_suppress_table(str(sup_file), env=env)
            self.assertTrue(sup_ok.exists)
            self.assertTrue(sup_ok.is_whole_suppressed("NoiseWord"))
            self.assertTrue(sup_ok.is_alias_suppressed("Claude Code", "克的"))

            # 3. Symlink file rejected
            real_target = root / "outside.txt"
            real_target.write_text("Outside\n", encoding="utf-8")
            sym_path = hw_dir / "sym_suppress.txt"
            os.symlink(real_target, sym_path)
            sup_sym = load_suppress_table(sym_path, env=env)
            self.assertFalse(sup_sym.exists)
            self.assertTrue(sup_sym.has_read_error)
            self.assertTrue(any("symlink" in w for w in sup_sym.file_warnings))

            # 4. Non-regular target (directory) rejected with file_warnings
            dir_target = hw_dir / "dir_suppress"
            dir_target.mkdir(mode=0o700)
            sup_dir = load_suppress_table(dir_target, env=env)
            self.assertFalse(sup_dir.exists)
            self.assertTrue(sup_dir.has_read_error)
            self.assertTrue(any("not a regular file" in w for w in sup_dir.file_warnings))

            # 5. Non-UTF-8 encoding error
            bad_enc = hw_dir / "bad_enc.txt"
            bad_enc.write_bytes(b"\xff\xfeA\x00")
            sup_enc = load_suppress_table(bad_enc, env=env)
            self.assertTrue(sup_enc.exists)
            self.assertTrue(sup_enc.has_read_error)
            self.assertIn("UTF-16", sup_enc.encoding_error)
            self.assertTrue(any("UTF-16" in w for w in sup_enc.diagnostic_warnings()))

            # 6. Oversized > 256 KiB read cap
            big_path = hw_dir / "big_suppress.txt"
            line = "Term" + ("X" * 30) + "\n"
            big_path.write_text(line * ((HOTWORDS_MAX_BYTES // len(line)) + 20), encoding="utf-8")
            sup_big = load_suppress_table(big_path, env=env)
            self.assertTrue(sup_big.exists)
            self.assertTrue(sup_big.size_limit_exceeded)
            self.assertTrue(any("256 KiB" in w for w in sup_big.diagnostic_warnings()))

            # 7. Parent dir ConfigError, open OSError, read OSError
            with mock.patch("agent_voice_input.hotwords._ensure_hotwords_parent_dirs", side_effect=ConfigError("bad parent")):
                sup_p = load_suppress_table(sup_file, env=env)
                self.assertIn("bad parent", sup_p.file_warnings[0])
            with mock.patch("os.open", side_effect=PermissionError("denied")):
                sup_o = load_suppress_table(sup_file, env=env)
                self.assertIn("cannot open suppress file", sup_o.file_warnings[0])
            with mock.patch("agent_voice_input.hotwords._read_bounded_fd", side_effect=OSError("io fail")):
                sup_r = load_suppress_table(sup_file, env=env)
                self.assertIn("cannot read suppress file", sup_r.file_warnings[0])

    def test_find_suppress_conflicts_rules(self) -> None:
        table = parse_hotwords_text(
            "CommonWord <- 科门\n"
            "Claude Code <- 克的, 考拉\n"
            "OpenAI\n"
            "Ghostty <- 勾斯蒂\n"
        )
        sup = parse_suppress_text(
            "commonword\n"
            "commonword <- 科门\n"  # already whole-term conflict; should not duplicate as alias conflict
            "claude code <- 克的\n"
            "OpenAI <- 欧盘\n"  # legal: term in personal without that alias
            "Ghostty <- 苟斯\n"  # legal: personal has a different alias
        )
        conflicts = find_suppress_conflicts(table, sup)
        self.assertEqual(len(conflicts), 2)
        self.assertEqual(conflicts[0].kind, "whole_term")
        self.assertEqual(conflicts[0].term, "CommonWord")
        self.assertIn("whole term", conflicts[0].message)
        self.assertEqual(conflicts[0].as_dict()["suppress_term"], "commonword")

        self.assertEqual(conflicts[1].kind, "alias")
        self.assertEqual(conflicts[1].term, "Claude Code")
        self.assertEqual(conflicts[1].alias, "克的")
        self.assertIn("is suppressed", conflicts[1].message)
        self.assertEqual(conflicts[1].as_dict()["kind"], "alias")

        # Raw untruncated >5 aliases also caught when passed via raw_aliases_by_term
        table_six = parse_hotwords_text("Multi <- aa1, aa2, aa3, aa4, aa5, zzz6\n")
        sup_six = parse_suppress_text("Multi <- zzz6\n")
        self.assertEqual(find_suppress_conflicts(table_six, sup_six), ())
        c_raw = find_suppress_conflicts(
            table_six,
            sup_six,
            raw_aliases_by_term={"multi": ("aa1", "aa2", "aa3", "aa4", "aa5", "zzz6")},
        )
        self.assertEqual(len(c_raw), 1)
        self.assertEqual(c_raw[0].alias, "zzz6")


class TestAtomicReplaceIfUnchanged(unittest.TestCase):
    def setUp(self) -> None:
        clear_hotwords_cache()

    def tearDown(self) -> None:
        clear_hotwords_cache()

    @unittest.skipIf(os.name == "nt", "POSIX-only: 0600 mode, dir fsync, and os.symlink")
    def test_cas_create_update_noop_concurrent_conflict_and_locked_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hw_dir = root / "home" / ".agent-voice-input" / "hotwords"
            env = {"HOME": str(root / "home")}
            p_path = hw_dir / "personal.txt"
            s_path = hw_dir / "suppress.txt"

            # 1. Create from expected_old=None + fsync verification
            fsync_calls: list[int] = []
            real_fsync = os.fsync

            def _track_fsync(fd: int) -> None:
                fsync_calls.append(fd)
                real_fsync(fd)

            with mock.patch("os.fsync", side_effect=_track_fsync):
                wrote = replace_hotwords_file_if_unchanged(p_path, None, "Alpha\n", env=env)
            self.assertTrue(wrote)
            self.assertEqual(p_path.read_text(encoding="utf-8"), "Alpha\n")
            self.assertEqual(stat.S_IMODE(os.lstat(p_path).st_mode), 0o600)
            # Both temp file fd and parent directory fd should be fsynced
            self.assertGreaterEqual(len(fsync_calls), 2)

            # Prime hotwords cache then verify replace invalidates cache
            t1 = load_hotwords_table(p_path, env=env, use_cache=True)
            self.assertEqual(t1.terms, ("Alpha",))

            # 2. No-op when expected_old matches and new_text is identical
            self.assertFalse(replace_hotwords_file_if_unchanged(p_path, b"Alpha\n", "Alpha\n", env=env))

            # 3. Matching expected_old replaces atomically and evicts cache
            self.assertTrue(replace_hotwords_file_if_unchanged(p_path, b"Alpha\n", "Alpha\nBeta\n", env=env))
            t2 = load_hotwords_table(p_path, env=env, use_cache=True)
            self.assertEqual(t2.terms, ("Alpha", "Beta"))

            # 4. Concurrent edit conflict (stale expected_old) raises HotwordsConcurrentEditError
            with self.assertRaises(HotwordsConcurrentEditError):
                replace_hotwords_file_if_unchanged(p_path, b"Alpha\n", "Gamma\n", env=env)
            with self.assertRaises(HotwordsConcurrentEditError):
                replace_hotwords_file_if_unchanged(p_path, None, "Gamma\n", env=env)
            self.assertEqual(p_path.read_text(encoding="utf-8"), "Alpha\nBeta\n")

            # 5. already_locked=True inside hotwords_edit_lock updates both files without self-deadlock
            with hotwords_edit_lock(p_path, env=env):
                self.assertTrue(
                    replace_hotwords_file_if_unchanged(
                        p_path, b"Alpha\nBeta\n", "Alpha\nBeta\nGamma\n", env=env, already_locked=True
                    )
                )
                self.assertTrue(
                    replace_hotwords_file_if_unchanged(
                        s_path, None, "NoiseWord\n", env=env, already_locked=True
                    )
                )
            self.assertEqual(p_path.read_text(encoding="utf-8"), "Alpha\nBeta\nGamma\n")
            self.assertEqual(s_path.read_text(encoding="utf-8"), "NoiseWord\n")

            # 6. Oversized payload rejected before touching file
            with self.assertRaises(ConfigError):
                replace_hotwords_file_if_unchanged(p_path, p_path.read_bytes(), "x" * 20, max_bytes=10, env=env)

            # 6b. Oversized existing file on disk rejected with ConfigError (never matched on truncated prefix)
            big_existing = hw_dir / "oversized_existing.txt"
            big_existing.write_bytes(b"A" * 25)
            with self.assertRaises(ConfigError):
                replace_hotwords_file_if_unchanged(big_existing, b"A" * 11, "small\n", max_bytes=10, env=env)
            self.assertEqual(big_existing.read_bytes(), b"A" * 25)

            # 7. Symlink target refused
            ext = root / "ext.txt"
            ext.write_text("ext\n", encoding="utf-8")
            sym = hw_dir / "sym.txt"
            os.symlink(ext, sym)
            with self.assertRaises(ConfigError):
                replace_hotwords_file_if_unchanged(sym, b"ext\n", "new\n", env=env)

            # 8. Open failure during verification raises ConfigError
            with mock.patch("os.open", side_effect=PermissionError("no read")):
                with self.assertRaises(ConfigError):
                    replace_hotwords_file_if_unchanged(p_path, b"x", "y", env=env, already_locked=True)

            # 9. ENOSPC during write preserves original file and cleans temp file
            before = p_path.read_bytes()
            with mock.patch("os.replace", side_effect=OSError(errno.ENOSPC, "No space left")):
                with self.assertRaises(OSError):
                    replace_hotwords_file_if_unchanged(p_path, before, "Replaced\n", env=env)
            self.assertEqual(p_path.read_bytes(), before)
            self.assertEqual(list(hw_dir.glob("*.tmp")), [])

            # 10. Dir fsync ignores unsupported errnos (EINVAL) and surfaces EIO (DirectorySyncError);
            # cache is evicted even when dir fsync fails after os.replace.
            orig_fsync = os.fsync
            fsync_calls = [0]

            def _dir_fsync_einval(fd: int) -> None:
                fsync_calls[0] += 1
                if fsync_calls[0] == 2:
                    raise OSError(errno.EINVAL, "not supported")
                orig_fsync(fd)

            with mock.patch("os.fsync", side_effect=_dir_fsync_einval):
                self.assertTrue(
                    replace_hotwords_file_if_unchanged(p_path, before, "AfterDirSyncEinval\n", env=env)
                )
            before = p_path.read_bytes()

            # Prime cache, then fail dir fsync with EIO -> cache must already be invalidated after os.replace
            load_hotwords_table(p_path, env=env, use_cache=True)
            cache_key = _hotwords_cache_key(p_path)
            with _HOTWORDS_CACHE_LOCK:
                self.assertIn(cache_key, _HOTWORDS_CACHE)
            fsync_calls[0] = 0

            def _dir_fsync_eio(fd: int) -> None:
                fsync_calls[0] += 1
                if fsync_calls[0] == 2:
                    raise OSError(errno.EIO, "dir sync fail")
                orig_fsync(fd)

            with mock.patch("os.fsync", side_effect=_dir_fsync_eio):
                with self.assertRaises(DirectorySyncError):
                    replace_hotwords_file_if_unchanged(p_path, before, "FreshAfterDirSyncFail\n", env=env)
            with _HOTWORDS_CACHE_LOCK:
                self.assertNotIn(
                    cache_key,
                    _HOTWORDS_CACHE,
                    "stale cache entry must be explicitly evicted on DirectorySyncError before reload",
                )
            t_after_eio = load_hotwords_table(p_path, env=env, use_cache=True)
            self.assertEqual(t_after_eio.terms, ("FreshAfterDirSyncFail",))


class TestCliHotwordsCheckAndRuntimeIsolation(unittest.TestCase):
    def setUp(self) -> None:
        clear_hotwords_cache()

    def tearDown(self) -> None:
        clear_hotwords_cache()

    def test_runtime_stage1_and_stage2_never_read_suppress_txt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hw_dir = root / "home" / ".agent-voice-input" / "hotwords"
            hw_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
            env = {"HOME": str(root / "home")}
            p_path = hw_dir / "personal.txt"
            s_path = hw_dir / "suppress.txt"
            p_path.write_text("Claude Code <- 克的\nCodex\n", encoding="utf-8")
            s_path.write_text("Codex\nClaude Code <- 克的\n", encoding="utf-8")

            with mock.patch("agent_voice_input.hotwords.load_suppress_table") as spy:
                table = load_hotwords_table(p_path, env=env, use_cache=False)
                self.assertEqual(table.terms, ("Claude Code", "Codex"))
                hints = format_stage2_vocabulary_hints(table.stage2_entries)
                self.assertIn("Codex", hints)
                self.assertIn("克的", hints)
                ctx = SimpleNamespace(
                    hotwords_bucketed=True,
                    mode="general",
                    personal_hotwords=table.stage1_terms,
                    dynamic_hotwords=(),
                    builtin_hotwords=(),
                )
                proj = project_stage1_hotwords(ctx, "doubao")
                self.assertIn("Codex", proj.kept)
                spy.assert_not_called()

    def test_cli_hotwords_check_option_a_lenient_and_term_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hw_dir = root / "home" / ".agent-voice-input" / "hotwords"
            hw_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
            env = {"HOME": str(root / "home")}
            p_path = hw_dir / "personal.txt"
            s_path = hw_dir / "suppress.txt"
            p_path.write_text("Claude Code <- 考拉德\nCodex\n", encoding="utf-8")

            # 1. Without suppress.txt: zero [SUPPRESS WARN] noise in human output
            rc, out, _ = _run_cli(["hotwords", "check"], env)
            self.assertEqual(rc, 0)
            self.assertNotIn("[SUPPRESS WARN]", out)
            rc_j, out_j, _ = _run_cli(["hotwords", "check", "--json"], env)
            self.assertEqual(rc_j, 0)
            data_no_sup = json.loads(out_j)
            self.assertTrue(data_no_sup["ok"])
            self.assertFalse(data_no_sup["suppress"]["exists"])
            self.assertEqual(data_no_sup["suppress"]["conflicts"], [])

            # 2. With suppress.txt conflicts + parse warning: Option A keeps ok=True and RC=0
            s_path.write_text(
                "Codex\n"
                "Claude Code <- 考拉德, 克的\n"
                "RejectedOnly\n"
                "BrokenArrow <-\n",
                encoding="utf-8",
            )
            chk = check_hotwords_file(p_path, env=env)
            self.assertTrue(chk.ok)
            self.assertTrue(chk.suppress_exists)
            self.assertEqual(len(chk.suppress_warnings), 1)
            self.assertEqual(len(chk.suppress_conflicts), 2)

            rc_h, out_h, _ = _run_cli(["hotwords", "check"], env)
            self.assertEqual(rc_h, 0)
            self.assertIn("[OK]", out_h)
            self.assertIn("[SUPPRESS WARN]", out_h)
            self.assertIn("Codex", out_h)
            self.assertIn("考拉德", out_h)
            self.assertIn("missing mishearing alias", out_h)

            rc_json, out_json, _ = _run_cli(["hotwords", "check", "--json"], env)
            self.assertEqual(rc_json, 0)
            data = json.loads(out_json)
            self.assertTrue(data["ok"])
            self.assertTrue(data["suppress"]["exists"])
            self.assertEqual(len(data["suppress"]["warnings"]), 1)
            self.assertEqual(len(data["suppress"]["conflicts"]), 2)

            # 3. Term lookup: existing term (whole + alias) and absent-but-suppressed term
            rc_q, out_q, _ = _run_cli(["hotwords", "check", "Codex", "Claude Code", "RejectedOnly"], env)
            self.assertEqual(rc_q, 0)
            self.assertIn("suppressed as a whole term in suppress.txt", out_q)
            self.assertIn("suppressed aliases in suppress.txt: 考拉德, 克的", out_q)
            self.assertIn("RejectedOnly: not found", out_q)

            rc_qj, out_qj, _ = _run_cli(
                ["hotwords", "check", "--json", "Codex", "Claude Code", "RejectedOnly"], env
            )
            self.assertEqual(rc_qj, 0)
            q_data = json.loads(out_qj)
            self.assertTrue(q_data["ok"])
            self.assertTrue(q_data["file_ok"])
            self.assertTrue(q_data["suppress"]["exists"])
            q_by_name = {item["query"]: item for item in q_data["queries"]}
            self.assertTrue(q_by_name["Codex"]["suppressed_whole"])
            self.assertEqual(q_by_name["Codex"]["suppressed_aliases"], [])
            self.assertFalse(q_by_name["Claude Code"]["suppressed_whole"])
            self.assertEqual(q_by_name["Claude Code"]["suppressed_aliases"], ["考拉德", "克的"])
            self.assertFalse(q_by_name["RejectedOnly"]["found"])
            self.assertTrue(q_by_name["RejectedOnly"]["suppressed_whole"])

    def test_check_hotwords_file_edge_paths_with_suppress(self) -> None:
        # Hermetic env (no home)
        chk_none = check_hotwords_file(env={})
        self.assertIsNone(chk_none.suppress_path)
        self.assertFalse(chk_none.suppress_exists)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hw_dir = root / "home" / ".agent-voice-input" / "hotwords"
            hw_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
            env = {"HOME": str(root / "home")}
            s_path = hw_dir / "suppress.txt"
            s_path.write_text("Bad <-\n", encoding="utf-8")

            # Non-regular personal target (directory) still populates sibling suppress diagnostics
            dir_personal = hw_dir / "personal.txt"
            dir_personal.mkdir(mode=0o700)
            chk_dir = check_hotwords_file(dir_personal, env=env)
            self.assertFalse(chk_dir.ok)
            self.assertTrue(chk_dir.suppress_exists)
            self.assertEqual(len(chk_dir.suppress_warnings), 1)

            # lstat OSError path on personal target
            missing = hw_dir / "other.txt"
            real_lstat = os.lstat

            def _fail_missing_lstat(p, *a, **kw):
                if Path(p) == missing:
                    raise OSError("stat boom")
                return real_lstat(p, *a, **kw)

            with mock.patch("os.lstat", side_effect=_fail_missing_lstat):
                chk_err = check_hotwords_file(missing, env=env)
            self.assertFalse(chk_err.ok)
            self.assertTrue(chk_err.suppress_exists)


class TestValidateHotwordsScriptStage1(unittest.TestCase):
    def test_suppress_strict_gate_and_baseline_six_provider_diff(self) -> None:
        mod = _load_validate_script_module()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            baseline = root / "baseline.txt"
            candidate = root / "candidate.txt"
            sup_ok = root / "suppress_ok.txt"
            sup_conflict = root / "suppress_conflict.txt"
            sup_bad = root / "suppress_bad.txt"

            # Build 40 baseline terms so Whisper (35) drops tail terms and changes cause visible eviction
            base_lines = ["!PinOne", "!PinTwo", "Claude Code <- 克劳德"] + [
                f"Term{i:02d}" for i in range(1, 38)
            ]
            baseline.write_text("\n".join(base_lines) + "\n", encoding="utf-8")

            # Candidate: reorder/add pin, add a new alias, add new terms, drop Term37
            cand_lines = [
                "!PinTwo",
                "!PinNew",
                "Claude Code <- 克劳德, 克老德",
                "FreshTerm",
            ] + [f"Term{i:02d}" for i in range(1, 37)]
            candidate.write_text("\n".join(cand_lines) + "\n", encoding="utf-8")

            # Legal suppress: whole-term not in candidate, targeted alias not used in candidate
            sup_ok.write_text("RejectedTerm\nClaude Code <- 克的\n", encoding="utf-8")

            # 1. Clean run with --baseline and --suppress -> RC=0 and exact 6-provider diff
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                rc = mod.main([str(candidate), "--baseline", str(baseline), "--suppress", str(sup_ok), "--json"])
            self.assertEqual(rc, 0)
            res = json.loads(buf.getvalue())
            self.assertTrue(res["ok"])
            self.assertTrue(res["suppress"]["ok"])
            self.assertEqual(res["suppress"]["conflicts"], [])

            bdiff = res["baseline_diff"]
            self.assertEqual(len(bdiff["stage1"]), 6)
            providers = [r["provider"] for r in bdiff["stage1"]]
            self.assertEqual(
                providers,
                ["doubao", "openai(keywords)", "openrouter(keyterms)", "whisper", "dashscope", "single_hop"],
            )
            self.assertTrue(bdiff["pinned"]["changed"])
            self.assertEqual(bdiff["pinned"]["added"], ["PinNew"])
            self.assertEqual(bdiff["pinned"]["removed"], ["PinOne"])

            # Whisper (35 terms) must show PinNew & FreshTerm entering and evicted tail terms leaving
            whisper_diff = next(r for r in bdiff["stage1"] if r["provider"] == "whisper")
            self.assertIn("PinNew", whisper_diff["general"]["newly_kept"])
            self.assertIn("PinOne", whisper_diff["general"]["newly_dropped"])
            self.assertIn("PinNew", whisper_diff["agent_20dyn"]["newly_kept"])

            # Stage 2 diff shows exact term & alias deltas
            s2d = bdiff["stage2"]
            self.assertIn("PinNew", s2d["newly_kept"])
            self.assertIn("FreshTerm", s2d["newly_kept"])
            self.assertIn("PinOne", s2d["newly_dropped"])
            self.assertIn("Term37", s2d["newly_dropped"])
            self.assertEqual(s2d["aliases_delta"], 1)

            # Human output renders both Suppress and Baseline diff sections cleanly
            buf_h = io.StringIO()
            with mock.patch("sys.stdout", buf_h):
                rc_h = mod.main([str(candidate), "--baseline", str(baseline), "--suppress", str(sup_ok)])
            self.assertEqual(rc_h, 0)
            human_out = buf_h.getvalue()
            self.assertIn("Suppress [PASS]", human_out)
            self.assertIn("Baseline diff", human_out)
            self.assertIn("PINNED CHANGED", human_out)

            # 2. Strict gate: conflict in suppress.txt -> non-zero exit code
            sup_conflict.write_text("FreshTerm\nClaude Code <- 克老德\n", encoding="utf-8")
            buf_c = io.StringIO()
            with mock.patch("sys.stdout", buf_c):
                rc_c = mod.main([str(candidate), "--suppress", str(sup_conflict), "--json"])
            self.assertEqual(rc_c, 1)
            res_c = json.loads(buf_c.getvalue())
            self.assertFalse(res_c["ok"])
            self.assertFalse(res_c["suppress"]["ok"])
            self.assertEqual(len(res_c["suppress"]["conflicts"]), 2)

            # 3. Strict gate: parse warning in suppress.txt -> non-zero exit code
            sup_bad.write_text("Broken <-\n", encoding="utf-8")
            res_b = mod.validate_candidate(candidate, suppress=sup_bad)
            self.assertFalse(res_b["ok"])
            self.assertFalse(res_b["suppress"]["ok"])
            self.assertTrue(res_b["suppress"]["warnings"])

            # 4. Strict gate: missing suppress file -> non-zero exit code
            res_m = mod.validate_candidate(candidate, suppress=root / "does_not_exist.txt")
            self.assertFalse(res_m["ok"])
            self.assertFalse(res_m["suppress"]["ok"])
            self.assertIn("not found", res_m["suppress"]["warnings"][0])

            # 5. Missing baseline file -> non-zero exit code
            res_bm = mod.validate_candidate(candidate, baseline=root / "missing_base.txt")
            self.assertFalse(res_bm["ok"])
            self.assertIn("baseline:", res_bm["error"])

    def test_baseline_diff_agent_builtin_eviction_stage2_kept_aliases_and_pinned_alias_edit(self) -> None:
        mod = _load_validate_script_module()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # A. Agent mode full ra.kept diff catches builtin terms evicted by additional personal terms
            base_small = root / "base_small.txt"
            cand_bigger = root / "cand_bigger.txt"
            base_small.write_text("AlphaOne\n", encoding="utf-8")
            cand_bigger.write_text("\n".join(f"Personal{i:02d}" for i in range(1, 32)) + "\n", encoding="utf-8")
            res_evict = mod.validate_candidate(cand_bigger, baseline=base_small)
            self.assertTrue(res_evict["ok"])
            doubao_agent = next(
                r for r in res_evict["baseline_diff"]["stage1"] if r["provider"] == "doubao"
            )["agent_20dyn"]
            # In agent mode (50 cap: 15 dynamic + 35 remaining), adding 30 personal terms evicts builtin backfill terms
            self.assertTrue(doubao_agent["newly_dropped"])
            self.assertTrue(
                any(w != "AlphaOne" for w in doubao_agent["newly_dropped"]),
                f"expected evicted builtin terms in agent newly_dropped, got {doubao_agent['newly_dropped']}",
            )

            # B. Stage 2 aliases_delta uses kept s2 entries (overflow alias does not inflate s2 delta),
            #    and editing a pinned entry's alias or casing marks pinned.changed=True
            base_s2 = root / "base_s2.txt"
            cand_s2 = root / "cand_s2.txt"
            # 350 pinned entries fill Stage 2 item cap (350/350), so trailing aliased entry is dropped from s2_kept
            base_s2_lines = ["!PinAlpha <- 旧别名"] + [f"!P{i:03d}" for i in range(1, 350)] + ["TailTerm"]
            cand_s2_lines = (
                ["!PinAlpha <- 新别名"] + [f"!P{i:03d}" for i in range(1, 350)] + ["TailTerm <- 溢出别名"]
            )
            base_s2.write_text("\n".join(base_s2_lines) + "\n", encoding="utf-8")
            cand_s2.write_text("\n".join(cand_s2_lines) + "\n", encoding="utf-8")
            res_s2 = mod.validate_candidate(cand_s2, baseline=base_s2)
            self.assertTrue(res_s2["ok"])
            bdiff_s2 = res_s2["baseline_diff"]
            self.assertEqual(bdiff_s2["total_aliases_delta"], 1)
            self.assertEqual(bdiff_s2["stage2"]["aliases_delta"], 0)
            self.assertTrue(bdiff_s2["pinned"]["changed"])
            self.assertEqual(bdiff_s2["pinned"]["added"], [])
            self.assertEqual(bdiff_s2["pinned"]["removed"], [])
            self.assertFalse(bdiff_s2["pinned"]["reordered"])
            self.assertEqual(bdiff_s2["pinned"]["modified"], ["PinAlpha"])

            # C. Human output surfaces pinned_kept_delta and newly_pinned_dropped when Whisper drops newly pinned terms
            base_pin = root / "base_pin.txt"
            cand_pin = root / "cand_pin.txt"
            base_pin.write_text("\n".join(f"!P{i:02d}" for i in range(1, 35)) + "\n", encoding="utf-8")
            cand_pin.write_text("\n".join(f"!P{i:02d}" for i in range(1, 38)) + "\n", encoding="utf-8")
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                rc = mod.main([str(cand_pin), "--baseline", str(base_pin)])
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("pin=+1", out)
            self.assertIn("pin_drop=", out)


if __name__ == "__main__":
    unittest.main()
