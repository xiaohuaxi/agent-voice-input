"""Tests for v0.19 hotwords core expansion (350 cap), add --top/selection, remove --pin/--alias, and check."""
from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_voice_input import cli as cli_mod
from agent_voice_input.hotwords import (
    HotwordEntry,
    check_hotwords_file,
    clear_hotwords_cache,
    load_hotwords_table,
    order_stage2_entries,
    parse_hotwords_text,
    validate_hotwords_raw_text,
)
from agent_voice_input.hotwords_budget import (
    HOTWORDS_QUOTA_SPECS,
    SINGLE_HOP_HOTWORDS_MAX_CHARS,
    SINGLE_HOP_HOTWORDS_MAX_ITEMS,
    STAGE2_HOTWORDS_MAX_CHARS,
    STAGE2_HOTWORDS_MAX_ITEMS,
    STAGE2_VOCABULARY_HINTS_PREAMBLE,
    budget_stage2_hotwords,
    format_stage2_vocabulary_hints,
)
from agent_voice_input.hotwords_edit import (
    add_hotword,
    add_hotwords,
    remove_hotword,
    remove_hotwords,
)
from agent_voice_input.prompts import DICTATION_GOAL_AND_RULES, REFINER_GENERAL_SYSTEM_PROMPT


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


class TestHotwords350BudgetAndPreambleV019(unittest.TestCase):
    def test_stage2_and_single_hop_350_item_and_3000_char_independent_boundaries(self) -> None:
        self.assertEqual(STAGE2_HOTWORDS_MAX_ITEMS, 350)
        self.assertEqual(SINGLE_HOP_HOTWORDS_MAX_ITEMS, 350)
        self.assertEqual(STAGE2_HOTWORDS_MAX_CHARS, 3000)
        self.assertEqual(SINGLE_HOP_HOTWORDS_MAX_CHARS, 3000)
        self.assertEqual(HOTWORDS_QUOTA_SPECS["single_hop"].max_terms, 350)
        self.assertEqual(HOTWORDS_QUOTA_SPECS["single_hop"].max_chars, 3000)

        # Boundary 1: short terms hit 350-item cap well below 3,000 chars
        short_entries = [HotwordEntry(f"W{i:03d}") for i in range(365)]
        kept_s, dropped_s, used_s = budget_stage2_hotwords(short_entries)
        self.assertEqual(len(kept_s), 350)
        self.assertEqual(len(dropped_s), 15)
        self.assertEqual(dropped_s[0].term, "W350")
        self.assertLess(used_s, 3000)

        # Boundary 2: long terms hit 3,000-char cap well below 350 items
        long_entries = [HotwordEntry(f"LongHotwordTerm_{i:03d}_ABCDEF") for i in range(200)]
        kept_l, dropped_l, used_l = budget_stage2_hotwords(long_entries)
        self.assertLess(len(kept_l), 350)
        self.assertGreater(len(kept_l), 100)
        self.assertLessEqual(used_l, 3000)
        self.assertTrue(dropped_l)

    def test_stage2_preamble_aligned_with_prompts_rule6_alias_exception(self) -> None:
        self.assertIn("豆包 stays 豆包", STAGE2_VOCABULARY_HINTS_PREAMBLE)
        self.assertIn("unless explicitly listed under 'ASR has misheard as:'", STAGE2_VOCABULARY_HINTS_PREAMBLE)
        self.assertIn("are known examples, not exhaustive", STAGE2_VOCABULARY_HINTS_PREAMBLE)
        self.assertIn("other close-sounding mishearings", STAGE2_VOCABULARY_HINTS_PREAMBLE)
        self.assertNotIn("<", STAGE2_VOCABULARY_HINTS_PREAMBLE)
        self.assertNotIn(">", STAGE2_VOCABULARY_HINTS_PREAMBLE)
        self.assertIn("Keep correctly recognized Chinese proper nouns in Chinese (e.g., 豆包, 千问)", DICTATION_GOAL_AND_RULES)
        self.assertIn("explicit spoken-alias mapping in <vocabulary_hints>", DICTATION_GOAL_AND_RULES)
        self.assertIn("Qwen (ASR has misheard as: 千问)", DICTATION_GOAL_AND_RULES)
        self.assertNotIn("Qwen <- 千问", DICTATION_GOAL_AND_RULES)
        self.assertIn("takes priority over keeping the Chinese word", REFINER_GENERAL_SYSTEM_PROMPT)
        rendered = format_stage2_vocabulary_hints([HotwordEntry("Doubao", ("豆包误听",))])
        self.assertIn("unless explicitly listed under 'ASR has misheard as:'", rendered)
        self.assertIn("are known examples, not exhaustive", rendered)


class TestHotwordsAddTopAndRemoveInPlaceCoreV019(unittest.TestCase):
    def setUp(self) -> None:
        clear_hotwords_cache()

    def tearDown(self) -> None:
        clear_hotwords_cache()

    def test_add_top_inserts_into_matching_tier_and_never_moves_existing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hw = root / "home" / ".agent-voice-input" / "hotwords" / "personal.txt"
            env = {"HOME": str(root / "home")}
            hw.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            hw.write_text(
                "# Header\n"
                "!PinOld1\n"
                "!PinOld2\n"
                "# Aliased section\n"
                "AliasOld <- 别名旧\n"
                "# Plain section\n"
                "PlainOld1\n"
                "PlainOld2\n",
                encoding="utf-8",
            )

            # 1. Plain batch --top inserts before PlainOld1 in argument order; existing PlainOld2 stays put
            r1 = add_hotwords(hw, ["PlainNewA", "PlainOld2", "PlainNewB"], top=True, env=env)
            self.assertTrue(r1.changed)
            self.assertEqual(r1.added, ("PlainNewA", "PlainNewB"))
            self.assertEqual(r1.skipped, ("PlainOld2",))
            lines = hw.read_text(encoding="utf-8").splitlines()
            self.assertLess(lines.index("PlainNewA"), lines.index("PlainNewB"))
            self.assertLess(lines.index("PlainNewB"), lines.index("PlainOld1"))
            self.assertLess(lines.index("PlainOld1"), lines.index("PlainOld2"))

            # 2. Aliased-only --top inserts before AliasOld
            r2 = add_hotword(hw, "AliasNew", aliases=["新误听"], top=True, env=env)
            self.assertTrue(r2.changed)
            lines = hw.read_text(encoding="utf-8").splitlines()
            self.assertLess(lines.index("AliasNew <- 新误听"), lines.index("AliasOld <- 别名旧"))

            # 3. Pinned --top inserts before !PinOld1; updating existing PlainOld1 with --pin --top upgrades in place without moving
            r3 = add_hotwords(hw, ["PinNew", "PlainOld1"], pin=True, top=True, env=env)
            self.assertEqual(r3.added, ("PinNew",))
            self.assertEqual(r3.updated, ("PlainOld1",))
            lines = hw.read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines[0], "# Header")
            self.assertEqual(lines[1], "!PinNew")
            self.assertEqual(lines[2], "!PinOld1")
            # PlainOld1 was upgraded to !PlainOld1 in place (remains after PlainNewB)
            self.assertGreater(lines.index("!PlainOld1"), lines.index("PlainNewB"))

            # 4. Fallback when target tier does not exist yet:
            #    (a) Only pinned entries -> adding plain --top appends cleanly (even without trailing newline)
            hw2 = root / "home" / ".agent-voice-input" / "hotwords" / "only_pin.txt"
            hw2.write_text("!OnlyPin", encoding="utf-8")
            add_hotword(hw2, "TailPlain", top=True, env=env)
            self.assertEqual(hw2.read_text(encoding="utf-8"), "!OnlyPin\nTailPlain\n")

            #    (b) Only pinned + plain (no aliased-only) -> adding aliased --top inserts before first plain
            add_hotword(hw2, "MidAlias", aliases=["中间误听"], top=True, env=env)
            self.assertEqual(
                hw2.read_text(encoding="utf-8").splitlines(),
                ["!OnlyPin", "MidAlias <- 中间误听", "TailPlain"],
            )

            #    (c) Comment-only file -> adding pinned --top appends after comments
            hw3 = root / "home" / ".agent-voice-input" / "hotwords" / "comments.txt"
            hw3.write_text("# Just a comment\n", encoding="utf-8")
            add_hotword(hw3, "FirstPin", pin=True, top=True, env=env)
            self.assertEqual(hw3.read_text(encoding="utf-8"), "# Just a comment\n!FirstPin\n")

    def test_remove_pin_and_alias_in_place_and_guardrails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hw = root / "home" / ".agent-voice-input" / "hotwords" / "personal.txt"
            env = {"HOME": str(root / "home")}
            hw.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            hw.write_text(
                "\ufeff# Keep BOM and comments\n"
                "  !Harness <- 哈尼斯, 哈尼思, 哈尼三, 哈尼四, 哈尼五, 哈尼六  # inline note\n"
                "!Harness <- 哈尼七\n"
                r"\!BangLiteral <- 感叹误听" + "\n"
                r"!\!PinnedBang <- 置顶感叹" + "\n"
                "!SoloPin\n"
                "PlainOnly\n",
                encoding="utf-8",
            )

            # 1. Guardrails: empty/blank/comma-only --alias MUST raise ValueError and NEVER delete whole term
            for bad_aliases in (
                [""],
                ["   "],
                [","],
                [" , ， "],
                ["哈尼斯", ""],
                ["bad\nline"],
                [123],  # type: ignore[list-item]
            ):
                with self.assertRaises(ValueError):
                    remove_hotwords(hw, ["Harness"], aliases=bad_aliases, env=env)
            # Multi-term with --alias rejected (even with --pin)
            with self.assertRaises(ValueError):
                remove_hotwords(hw, ["Harness", "SoloPin"], aliases=["哈尼斯"], pin=True, env=env)
            # Confirm Harness is still intact!
            self.assertIn("Harness", [e.term for e in load_hotwords_table(hw, use_cache=False).entries])

            # 2. Remove >5th (hidden on read side) alias + duplicate-line alias, keeping inline comment & pin
            r_al = remove_hotword(hw, "harness", aliases=["哈尼六,哈尼七,哈尼六"], env=env)
            self.assertTrue(r_al.changed)
            self.assertEqual(r_al.removed, ())
            self.assertEqual(r_al.updated, ("Harness",))
            self.assertEqual(r_al.aliases_removed, ("哈尼六", "哈尼七"))
            self.assertEqual(r_al.unpinned, ())
            raw_after_al = hw.read_text(encoding="utf-8-sig")
            self.assertIn("  !Harness <- 哈尼斯, 哈尼思, 哈尼三, 哈尼四, 哈尼五  # inline note\n", raw_after_al)
            self.assertIn("\n!Harness\n", raw_after_al)  # last alias dropped -> clean '!Harness'

            # 3. Unpin literal escaped \!BangLiteral MUST NOT strip '\!' (already unpinned -> skipped)
            r_esc = remove_hotwords(hw, ["!BangLiteral", "!PinnedBang", "PlainOnly", "Missing"], pin=True, env=env)
            self.assertTrue(r_esc.changed)
            self.assertEqual(r_esc.updated, ("!PinnedBang",))
            self.assertEqual(r_esc.unpinned, ("!PinnedBang",))
            self.assertEqual(r_esc.skipped, ("!BangLiteral", "PlainOnly"))
            self.assertEqual(r_esc.not_found, ("Missing",))
            raw_after_esc = hw.read_text(encoding="utf-8-sig")
            self.assertIn(r"\!BangLiteral <- 感叹误听", raw_after_esc)
            self.assertIn(r"\!PinnedBang <- 置顶感叹", raw_after_esc)
            self.assertNotIn(r"!\!PinnedBang", raw_after_esc)

            # 4. Combined --pin --alias in single atomic write across duplicate lines + idempotent repeat
            r_both = remove_hotword(hw, "Harness", pin=True, aliases=["哈尼斯"], env=env)
            self.assertTrue(r_both.changed)
            self.assertEqual(r_both.updated, ("Harness",))
            self.assertEqual(r_both.unpinned, ("Harness",))
            self.assertEqual(r_both.aliases_removed, ("哈尼斯",))
            raw_after_both = hw.read_text(encoding="utf-8-sig")
            self.assertIn("  Harness <- 哈尼思, 哈尼三, 哈尼四, 哈尼五  # inline note\n", raw_after_both)
            self.assertIn("\nHarness\n", raw_after_both)

            r_idem = remove_hotword(hw, "Harness", pin=True, aliases=["哈尼斯"], env=env)
            self.assertFalse(r_idem.changed)
            self.assertEqual(r_idem.skipped, ("Harness",))
            self.assertEqual(r_idem.updated, ())

            # 5. Missing file returns not_found cleanly (including partial mode)
            missing_hw = root / "home" / ".agent-voice-input" / "hotwords" / "absent.txt"
            r_miss = remove_hotwords(missing_hw, ["Ghostty"], pin=True, env=env)
            self.assertFalse(r_miss.changed)
            self.assertEqual(r_miss.not_found, ("Ghostty",))

            # 6. File disappearing between pre-check and lock acquisition returns not_found
            disappear_hw = root / "home" / ".agent-voice-input" / "hotwords" / "race.txt"
            disappear_hw.write_text("!Codex\n", encoding="utf-8")
            real_inspect = cli_mod.__name__  # keep lint quiet
            _ = real_inspect
            with mock.patch(
                "agent_voice_input.hotwords_edit._inspect_writable_target",
                side_effect=[os.lstat(disappear_hw), None],
            ):
                r_race = remove_hotwords(disappear_hw, ["Codex"], pin=True, env=env)
            self.assertFalse(r_race.changed)
            self.assertEqual(r_race.not_found, ("Codex",))


class TestHotwordsRawValidationAndCheckCoreV019(unittest.TestCase):
    def setUp(self) -> None:
        clear_hotwords_cache()

    def tearDown(self) -> None:
        clear_hotwords_cache()

    def test_validate_hotwords_raw_text_covers_all_write_side_rules(self) -> None:
        # Clean file with BOM, comments, pinned, escaped literal '!'
        clean = "\ufeff# comment\n!Codex <- 科德斯\n\\!Bang <- 感叹词\n"
        errs, warns = validate_hotwords_raw_text(clean)
        self.assertEqual(errs, ())
        self.assertEqual(warns, ())

        # Complex dirty file covering conflict markers, Unicode line sep, legacy [section],
        # invalid term, empty alias, 1-char alias, self-alias, >5 aliases + canonical collision + 2-char warning,
        # and multi-owner alias collision
        dirty = (
            "<<<<<<< HEAD\n"
            "IgnoredInsideConflict\n"
            "<<<<<<< NESTED\n"
            "StillIgnored\n"
            ">>>>>>> NESTED\n"
            "=======\n"
            "AlsoIgnored\n"
            ">>>>>>> main\n"
            "LineSep\u2028Bad\n"
            "[legacy]\n"
            "Bad<Term>\n"
            "Alpha <- , 单, Alpha, Beta, 哈一, 哈二, 哈三, 哈四, 哈五, 哈六, 共享误听\n"
            "Beta <- 共享误听, ab\n"
            "SoloClean\n"
        )
        errs_d, warns_d = validate_hotwords_raw_text(dirty)
        joined_errs = "\n".join(errs_d)
        joined_warns = "\n".join(warns_d)
        self.assertIn("must not be empty", joined_errs)
        self.assertIn("too short", joined_errs)
        self.assertIn("cannot match its own canonical term", joined_errs)
        self.assertIn("conflicts with an existing canonical hotword", joined_errs)
        self.assertIn("claimed by multiple entries", joined_errs)
        self.assertIn("2-character mishearing alias", joined_warns)

        # Also cover >5 aliases (with 2-char ASCII warning) AND canonical collision + 2-char ASCII warning
        overflow_only = "OwnerSix <- 误一二, 误二三, 误三四, 误四五, 误五六, 双字, ax\n"
        errs_six, warns_six = validate_hotwords_raw_text(overflow_only)
        self.assertTrue(any("exceeds maximum of 5" in e for e in errs_six))
        self.assertTrue(any("ax" in w for w in warns_six))
        self.assertFalse(any("双字" in w for w in warns_six))

        coll_and_short = "TargetCanon\nOwnerColl <- TargetCanon, 双字, bx\n"
        errs_cc, warns_cc = validate_hotwords_raw_text(coll_and_short)
        self.assertTrue(any("conflicts with an existing canonical hotword" in e for e in errs_cc))
        self.assertTrue(any("bx" in w for w in warns_cc))
        self.assertFalse(any("双字" in w for w in warns_cc))

    def test_check_hotwords_file_clean_missing_and_read_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hw = root / "home" / ".agent-voice-input" / "hotwords" / "personal.txt"
            env = {"HOME": str(root / "home")}

            # Missing file -> ok=True, has_read_error=False
            chk_missing = check_hotwords_file(hw, env=env)
            self.assertTrue(chk_missing.ok)
            self.assertFalse(chk_missing.has_read_error)
            self.assertFalse(chk_missing.table.exists)

            # Valid file -> ok=True, exact physical line numbers
            hw.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            hw.write_text("# comment\n!Codex <- 科德斯\nGhostty\n", encoding="utf-8")
            chk_ok = check_hotwords_file(hw, env=env)
            self.assertTrue(chk_ok.ok)
            self.assertFalse(chk_ok.has_read_error)
            self.assertEqual(chk_ok.term_lines["codex"], (2,))
            self.assertEqual(chk_ok.term_lines["ghostty"], (3,))
            self.assertEqual(chk_ok.alias_lines["科德斯"], (("Codex", 2),))

            # Bad UTF-8 encoding -> ok=False, has_read_error=True
            hw.write_bytes(b"\xff\xfeA\x00")
            chk_bad = check_hotwords_file(hw, env=env)
            self.assertFalse(chk_bad.ok)
            self.assertTrue(chk_bad.has_read_error)

    def test_validate_hotwords_script_delegates_to_core_validator(self) -> None:
        script_path = (
            Path(__file__).resolve().parents[1]
            / ".agents"
            / "skills"
            / "manage-hotwords"
            / "scripts"
            / "validate_hotwords.py"
        )
        spec = importlib.util.spec_from_file_location("avi_validate_hotwords_mod", script_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as td:
            p_ok = Path(td) / "clean.txt"
            p_ok.write_text("!Codex <- 科德斯\nGhostty\n", encoding="utf-8")
            res_ok = mod.validate_candidate(p_ok)
            self.assertTrue(res_ok["ok"])
            self.assertEqual(res_ok["stage2"]["max_items"], 350)

            p_bad = Path(td) / "bad.txt"
            p_bad.write_text("Codex <- 哈一, 哈二, 哈三, 哈四, 哈五, 哈六\n", encoding="utf-8")
            res_bad = mod.validate_candidate(p_bad)
            self.assertFalse(res_bad["ok"])
            self.assertTrue(any("exceeds maximum of 5" in e for e in res_bad["cli_errors"]))


class TestHotwordsCliV019(unittest.TestCase):
    def setUp(self) -> None:
        clear_hotwords_cache()

    def tearDown(self) -> None:
        clear_hotwords_cache()

    def test_cli_add_selection_feedback_across_modes_and_top(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            app_home = root / "avi_home"
            cfg_path = root / "config.toml"
            cfg_path.write_text(
                '[asr]\nprovider = "doubao"\n[refiner]\nprovider = "deepseek"\n',
                encoding="utf-8",
            )
            env = {
                "HOME": str(home),
                "AGENT_VOICE_INPUT_HOME": str(app_home),
                "DOUBAO_SPEECH_API_KEY": "test-db-key",
                "DEEPSEEK_API_KEY": "test-ds-key",
            }

            # Seed 352 short plain terms so adding a plain term at bottom is dropped by BOTH Stage 1 (50) and Stage 2 (350)
            hw_path = app_home / "hotwords" / "personal.txt"
            hw_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            hw_path.write_text("\n".join(f"S{i:03d}" for i in range(352)) + "\n", encoding="utf-8")

            # 1. Plain add at bottom -> outside static budgets (two-stage refiner active -> may recall if eligible)
            rc, out, err = _run_cli(["hotwords", "add", "TailNew", "--config", str(cfg_path)], env)
            self.assertEqual(rc, 0, err)
            self.assertIn("Selection (active route: doubao/", out)
            self.assertIn("Stage 1 (doubao): OUT", out)
            self.assertIn("Stage 2: OUT of static block", out)
            self.assertIn("may still be dynamically recalled on draft hit if eligible", out)
            self.assertIn("outside Stage 1 and Stage 2 static budgets", out)
            self.assertIn("(static block; overflow tail-recalled on draft hit)", out)

            rc, out, err = _run_cli(["hotwords", "add", "TailJson", "--json", "--config", str(cfg_path)], env)
            self.assertEqual(rc, 0, err)
            js = json.loads(out)
            self.assertEqual(js["added"], ["TailJson"])
            self.assertIn("selection", js)
            self.assertEqual(js["selection"]["stage2_status"], "active")
            self.assertEqual(len(js["selection"]["terms"]), 1)
            self.assertTrue(js["selection"]["terms"][0]["both_dropped"])
            self.assertFalse(js["selection"]["terms"][0]["stage1_general_selected"])
            self.assertFalse(js["selection"]["terms"][0]["stage2_selected"])

            # 2. Add with --top (mix new + existing) -> new term selected at #1, existing stays put with Note!
            rc, out, err = _run_cli(
                ["hotwords", "add", "TopFresh", "TailNew", "--top", "--config", str(cfg_path)],
                env,
            )
            self.assertEqual(rc, 0, err)
            self.assertIn("TopFresh [plain #1]: Stage 1 (doubao): IN (#1/50 general, #1/35 agent 70%) | Stage 2: IN (#1/350)", out)
            self.assertIn("--top only inserts newly added entries", out)
            self.assertIn("TailNew", out)

            # 3. refiner = "off" -> Stage 2 reports n/a (refiner off)
            cfg_off = root / "config_off.toml"
            cfg_off.write_text('[asr]\nprovider = "doubao"\n[refiner]\nprovider = "off"\n', encoding="utf-8")
            rc, out, err = _run_cli(["hotwords", "add", "OffTerm", "--config", str(cfg_off)], env)
            self.assertEqual(rc, 0, err)
            self.assertIn("Stage 2: n/a (refiner off)", out)
            self.assertIn("dropped by both Stage 1 and Stage 2", out)

            # 4. single-hop (gemini) -> Stage 2 reports shared single-hop
            cfg_gem = root / "config_gem.toml"
            cfg_gem.write_text('[asr]\nprovider = "gemini"\n', encoding="utf-8")
            env_gem = {**env, "GEMINI_API_KEY": "test-gem-key"}
            rc, out, err = _run_cli(["hotwords", "add", "GemTop", "--top", "--config", str(cfg_gem)], env_gem)
            self.assertEqual(rc, 0, err)
            self.assertIn("Stage 2 (shared single-hop): IN (#1/350)", out)

            # 5. DeepSeek ASR (Stage 1 unsupported) -> Stage 1 reports n/a
            cfg_ds = root / "config_ds.toml"
            cfg_ds.write_text('[asr]\nprovider = "deepseek"\n[refiner]\nprovider = "deepseek"\n', encoding="utf-8")
            rc, out, err = _run_cli(["hotwords", "add", "DsTop", "--top", "--config", str(cfg_ds)], env)
            self.assertEqual(rc, 0, err)
            self.assertIn("Stage 1 (deepseek): n/a", out)
            self.assertIn("Stage 2: IN (#1/350)", out)

            # 6. General-only / agent 70% overflow case (rank 40 on Doubao: IN general 50, OUT agent 35)
            hw_path.write_text("\n".join(f"G{i:03d}" for i in range(39)) + "\n", encoding="utf-8")
            rc, out, err = _run_cli(["hotwords", "add", "Rank40", "--config", str(cfg_path)], env)
            self.assertEqual(rc, 0, err)
            self.assertIn("IN general (#40/50; agent 70% overflow, backfill-eligible)", out)

    def test_cli_remove_pin_and_alias_and_help(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            app_home = root / "avi_home"
            cfg_path = root / "config.toml"
            cfg_path.write_text('[asr]\nprovider = "doubao"\n', encoding="utf-8")
            env = {
                "HOME": str(home),
                "AGENT_VOICE_INPUT_HOME": str(app_home),
                "DOUBAO_SPEECH_API_KEY": "test-db-key",
            }
            hw_path = app_home / "hotwords" / "personal.txt"
            hw_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            hw_path.write_text(
                "!Harness <- 哈尼斯, 哈尼思\n"
                "!Codex\n"
                "Ghostty\n",
                encoding="utf-8",
            )

            # remove --help lists all 3 usage modes clearly
            parser = cli_mod._build_parser()
            hw_parser = parser._subparsers._group_actions[0].choices["hotwords"]  # type: ignore[union-attr]
            rm_help = hw_parser._subparsers._group_actions[0].choices["remove"].format_help()  # type: ignore[union-attr]
            self.assertIn("--pin", rm_help)
            self.assertIn("--alias", rm_help)
            self.assertIn("Whole-entry removal", rm_help)

            # Empty --alias MUST exit 2 and NOT delete Harness
            rc, _out, err = _run_cli(["hotwords", "remove", "Harness", "--alias", "", "--config", str(cfg_path)], env)
            self.assertEqual(rc, 2)
            self.assertIn("must not be empty", err)
            self.assertIn("Harness", hw_path.read_text(encoding="utf-8"))

            # Multi-term --alias MUST exit 2
            rc, _out, err = _run_cli(
                ["hotwords", "remove", "Harness", "Codex", "--alias", "哈尼斯", "--config", str(cfg_path)],
                env,
            )
            self.assertEqual(rc, 2)
            self.assertIn("--alias can only be used", err)

            # remove --pin --alias (JSON)
            rc, out, err = _run_cli(
                ["hotwords", "remove", "Harness", "--pin", "--alias", "哈尼斯", "--json", "--config", str(cfg_path)],
                env,
            )
            self.assertEqual(rc, 0, err)
            js = json.loads(out)
            self.assertTrue(js["changed"])
            self.assertEqual(js["removed"], [])
            self.assertEqual(js["updated"], ["Harness"])
            self.assertEqual(js["unpinned"], ["Harness"])
            self.assertEqual(js["aliases_removed"], ["哈尼斯"])

            # Idempotent repeat in text mode reports Skipped
            rc, out, err = _run_cli(
                ["hotwords", "remove", "Harness", "--pin", "--alias", "哈尼斯", "--config", str(cfg_path)],
                env,
            )
            self.assertEqual(rc, 0, err)
            self.assertIn("Skipped (1): Harness", out)

            # remove TERM... --pin in text mode
            rc, out, err = _run_cli(
                ["hotwords", "remove", "Codex", "Ghostty", "NoSuch", "--pin", "--config", str(cfg_path)],
                env,
            )
            self.assertEqual(rc, 0, err)
            self.assertIn("Updated (1): Codex (-pinned)", out)
            self.assertIn("Skipped (1): Ghostty", out)
            self.assertIn("Not found (1): NoSuch", out)

    def test_cli_check_strict_gate_and_term_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            app_home = root / "avi_home"
            cfg_path = root / "config.toml"
            cfg_path.write_text(
                '[asr]\nprovider = "doubao"\n[refiner]\nprovider = "deepseek"\n',
                encoding="utf-8",
            )
            env = {
                "HOME": str(home),
                "AGENT_VOICE_INPUT_HOME": str(app_home),
                "DOUBAO_SPEECH_API_KEY": "test-db-key",
                "DEEPSEEK_API_KEY": "test-ds-key",
            }
            hw_path = app_home / "hotwords" / "personal.txt"
            hw_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)

            # 1. Clean file with quota truncation (360 valid short terms) -> check exits 0!
            hw_path.write_text("\n".join(f"S{i:03d}" for i in range(360)) + "\n", encoding="utf-8")
            rc, out, err = _run_cli(["hotwords", "check", "--config", str(cfg_path)], env)
            self.assertEqual(rc, 0, err)
            self.assertIn("[OK] Hotwords check:", out)
            self.assertIn("stage2: 350/350 items", out)

            rc, out, err = _run_cli(["hotwords", "check", "--json", "--config", str(cfg_path)], env)
            self.assertEqual(rc, 0, err)
            chk_js = json.loads(out)
            self.assertTrue(chk_js["ok"])
            self.assertTrue(chk_js["stage2_budget"]["truncated"])

            # 2. Lookup budget-dropped term (S355) -> returns 0 with exact OUT status!
            rc, out, err = _run_cli(["hotwords", "check", "S355", "MissingTerm", "--json", "--config", str(cfg_path)], env)
            self.assertEqual(rc, 0, err)
            q_js = json.loads(out)
            self.assertTrue(q_js["ok"])
            self.assertEqual(len(q_js["queries"]), 2)
            s355 = q_js["queries"][0]
            self.assertTrue(s355["found"])
            self.assertEqual(s355["match_type"], "canonical")
            self.assertEqual(s355["canonical"]["lines"], [356])
            self.assertTrue(s355["canonical"]["selection"]["both_dropped"])
            self.assertFalse(q_js["queries"][1]["found"])

            # 3. File with write warning (2-char pure-ASCII alias) -> strict check exits 1!
            #    (2-char CJK alias passes with 0 warnings)
            hw_path.write_text("!Codex <- 科德\n", encoding="utf-8")
            rc_cjk, out_cjk, err_cjk = _run_cli(["hotwords", "check", "--config", str(cfg_path)], env)
            self.assertEqual(rc_cjk, 0, err_cjk)
            self.assertIn("[OK] Hotwords check:", out_cjk)

            hw_path.write_text("!Codex <- cx\n", encoding="utf-8")
            rc, out, err = _run_cli(["hotwords", "check", "--config", str(cfg_path)], env)
            self.assertEqual(rc, 1)
            self.assertIn("[FAIL] Hotwords check:", out)
            self.assertIn("[WRITE WARN]", out)

            # 4. File with conflicts (ambiguous alias, >5 aliases, canonical+alias collision, duplicate line)
            hw_path.write_text(
                "!Alpha <- al01, al02, al03, al04, al05, al06, 共享误听, Beta\n"
                "Alpha\n"
                "Beta <- 共享误听\n",
                encoding="utf-8",
            )
            rc, out, err = _run_cli(["hotwords", "check", "--json", "--config", str(cfg_path)], env)
            self.assertEqual(rc, 1)
            fail_js = json.loads(out)
            self.assertFalse(fail_js["ok"])
            self.assertTrue(fail_js["write_errors"])
            self.assertTrue(fail_js["parser_warnings"])

            # Lookup canonical Alpha, colliding Beta, hidden 6th alias al06, ambiguous alias 共享误听 (text + JSON)
            rc, out, err = _run_cli(
                ["hotwords", "check", "Alpha", "Beta", "al06", "共享误听", "NoMatch", "--config", str(cfg_path)],
                env,
            )
            self.assertEqual(rc, 0, err)
            self.assertIn("canonical 'Alpha' (line 1, 2, pinned", out)
            self.assertIn("[CONFLICT]", out)
            self.assertIn("alias of 'Alpha' (line 1, hidden)", out)
            self.assertIn("NoMatch: not found", out)

            rc, out, err = _run_cli(
                ["hotwords", "check", "Beta", "共享误听", "al06", "--json", "--config", str(cfg_path)],
                env,
            )
            self.assertEqual(rc, 0, err)
            lk = json.loads(out)
            beta_q, amb_q, hid_q = lk["queries"]
            self.assertEqual(beta_q["match_type"], "canonical+alias")
            self.assertTrue(beta_q["has_conflict"])
            self.assertEqual(amb_q["match_type"], "alias")
            self.assertEqual(len(amb_q["alias_matches"]), 2)
            self.assertTrue(amb_q["has_conflict"])
            self.assertEqual(hid_q["match_type"], "alias")
            self.assertFalse(hid_q["alias_matches"][0]["effective"])
            self.assertTrue(hid_q["has_conflict"])

            # 5. Bad UTF-8 encoding -> lookup mode also exits 1 with READ ERROR
            hw_path.write_bytes(b"\xff\xfeA\x00")
            rc, out, err = _run_cli(["hotwords", "check", "Alpha", "--config", str(cfg_path)], env)
            self.assertEqual(rc, 1)
            self.assertIn("[READ ERROR]", out)


class TestHotwordsAuditFixesV019(unittest.TestCase):
    def setUp(self) -> None:
        clear_hotwords_cache()

    def tearDown(self) -> None:
        clear_hotwords_cache()

    def test_p1_1_single_hop_selection_matches_block0_at_rank300_and_3000_char_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            app_home = root / "avi_home"
            cfg_gem = root / "config_gem.toml"
            cfg_gem.write_text('[asr]\nprovider = "gemini"\n', encoding="utf-8")
            env = {
                "HOME": str(home),
                "AGENT_VOICE_INPUT_HOME": str(app_home),
                "GEMINI_API_KEY": "test-gem-key",
            }
            hw_path = app_home / "hotwords" / "personal.txt"
            hw_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)

            # 1. Rank #300 short term on Gemini single-hop -> selected in BOTH Stage 1 & Stage 2 with NO agent 70% overflow!
            hw_path.write_text("\n".join(f"S{i:03d}" for i in range(299)) + "\n", encoding="utf-8")
            rc, out, err = _run_cli(["hotwords", "add", "S300", "--json", "--config", str(cfg_gem)], env)
            self.assertEqual(rc, 0, err)
            js = json.loads(out)
            sel = js["selection"]["terms"][0]
            self.assertEqual(sel["stage2_status"], "single_hop")
            self.assertTrue(sel["stage1_general_selected"])
            self.assertTrue(sel["stage1_agent_selected"])
            self.assertTrue(sel["stage2_selected"])
            self.assertEqual(sel["stage1_general_rank"], 300)
            self.assertEqual(sel["stage1_agent_rank"], 300)
            self.assertEqual(sel["stage2_rank"], 300)
            self.assertFalse(sel["both_dropped"])

            rc, out_txt, err = _run_cli(["hotwords", "add", "S301", "--config", str(cfg_gem)], env)
            self.assertEqual(rc, 0, err)
            self.assertIn("Stage 1 (gemini, single-hop): IN (#301/350)", out_txt)
            self.assertNotIn("agent 70% overflow", out_txt)

            # 2. Long aliased entries fill 3,000-char Block 0 well before 350 items -> trailing term dropped on BOTH!
            long_lines = [f"LongAlias{i:02d} <- 很长的中文误听别名甲{i:02d}, 很长的中文误听别名乙{i:02d}" for i in range(65)]
            hw_path.write_text("\n".join(long_lines) + "\n", encoding="utf-8")
            rc, out_l, err = _run_cli(
                ["hotwords", "add", "TrailingLongAliasEntry_XX", "--alias", "超长误听尾词甲,超长误听尾词乙", "--json", "--config", str(cfg_gem)],
                env,
            )
            self.assertEqual(rc, 0, err)
            js_l = json.loads(out_l)
            sel_l = js_l["selection"]["terms"][0]
            self.assertFalse(sel_l["stage1_general_selected"])
            self.assertFalse(sel_l["stage1_agent_selected"])
            self.assertFalse(sel_l["stage2_selected"])
            self.assertTrue(sel_l["both_dropped"])

            rc, out_lt, err = _run_cli(
                ["hotwords", "add", "TrailingLongAliasEntry_YY", "--alias", "超长误听尾词丙,超长误听尾词丁", "--config", str(cfg_gem)],
                env,
            )
            self.assertEqual(rc, 0, err)
            self.assertIn("Stage 1 (gemini, single-hop): OUT", out_lt)
            self.assertIn("Stage 2 (shared single-hop): OUT", out_lt)
            self.assertIn("dropped by both Stage 1 and Stage 2", out_lt)

    def test_p1_2_unpin_in_place_fidelity_and_self_alias_removal(self) -> None:
        from agent_voice_input.hotwords_edit import _parse_edit_line_raw_parts, _unpin_raw_line_in_place

        self.assertEqual(_unpin_raw_line_in_place("PlainNoPin\n"), "PlainNoPin\n")
        self.assertEqual(_unpin_raw_line_in_place("!!Bang <- 感叹词\n"), "\\!Bang <- 感叹词\n")
        self.assertIsNone(_parse_edit_line_raw_parts("Bad\u2028Line\n"))
        self.assertIsNone(_parse_edit_line_raw_parts("Bad<Term>\n"))
        self.assertIsNone(_parse_edit_line_raw_parts("[legacy]\n"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            app_home = root / "avi_home"
            cfg_path = root / "config.toml"
            cfg_path.write_text('[asr]\nprovider = "doubao"\n', encoding="utf-8")
            env = {
                "HOME": str(home),
                "AGENT_VOICE_INPUT_HOME": str(app_home),
                "DOUBAO_SPEECH_API_KEY": "test-db-key",
            }
            hw = app_home / "hotwords" / "personal.txt"
            hw.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            hw.write_bytes(
                (
                    "  !Harness <- 哈尼斯，哈尼思  # keep fullwidth & spacing\r\n"
                    r"!\!PinnedEsc <- 感叹甲，感叹乙  # keep escape" + "\r\n"
                    "!Codex <- cOdEx，科德斯  # self-alias note\r\n"
                    "SoloSelf <- soloself  # solo self\r\n"
                ).encode("utf-8")
            )

            # 1. Pin-only remove preserves fullwidth commas, exact spacing, \! escape, inline comments, and CRLF verbatim!
            r_unpin = remove_hotwords(hw, ["Harness", "!PinnedEsc"], pin=True, env=env)
            self.assertTrue(r_unpin.changed)
            self.assertEqual(r_unpin.unpinned, ("Harness", "!PinnedEsc"))
            raw_bytes = hw.read_bytes()
            self.assertIn(b"  Harness <- \xe5\x93\x88\xe5\xb0\xbc\xe6\x96\xaf\xef\xbc\x8c\xe5\x93\x88\xe5\xb0\xbc\xe6\x80\x9d  # keep fullwidth & spacing\r\n", raw_bytes)
            self.assertIn(b"\\!PinnedEsc <- \xe6\x84\x9f\xe5\x8f\xb9\xe7\x94\xb2\xef\xbc\x8c\xe6\x84\x9f\xe5\x8f\xb9\xe4\xb9\x99  # keep escape\r\n", raw_bytes)

            # 2. check fails on self-aliases -> remove --alias cleans them up -> check passes!
            rc_fail, _out, _err = _run_cli(["hotwords", "check", "--config", str(cfg_path)], env)
            self.assertEqual(rc_fail, 1)

            r_self1 = remove_hotword(hw, "Codex", aliases=["cOdEx"], env=env)
            self.assertTrue(r_self1.changed)
            self.assertEqual(r_self1.aliases_removed, ("cOdEx",))
            self.assertIn(b"!Codex <- \xe7\xa7\x91\xe5\xbe\xb7\xe6\x96\xaf  # self-alias note\r\n", hw.read_bytes())

            r_self2 = remove_hotword(hw, "SoloSelf", aliases=["SOLOSELF"], env=env)
            self.assertTrue(r_self2.changed)
            self.assertEqual(r_self2.aliases_removed, ("soloself",))
            self.assertIn(b"SoloSelf  # solo self\r\n", hw.read_bytes())

            # 3. Hand-written '!!Bang' unpins to '\!Bang' (re-parses as unpinned '!Bang'),
            #    and fullwidth-space-wrapped alias '\u3000误听词\u3000' matches remove --alias cleanly
            hw_edge = app_home / "hotwords" / "edge_r2.txt"
            hw_edge.write_text("!!Bang\nCodex <- \u3000全角空误听\u3000, 科德斯\n", encoding="utf-8")
            r_bang = remove_hotword(hw_edge, "!Bang", pin=True, env=env)
            self.assertTrue(r_bang.changed)
            self.assertEqual(r_bang.unpinned, ("!Bang",))
            tbl_edge = load_hotwords_table(hw_edge, env=env, use_cache=False)
            bang_e = [e for e in tbl_edge.entries if e.term == "!Bang"][0]
            self.assertFalse(bang_e.pinned)

            r_fwsp = remove_hotword(hw_edge, "Codex", aliases=["全角空误听"], env=env)
            self.assertTrue(r_fwsp.changed)
            self.assertEqual(r_fwsp.aliases_removed, ("全角空误听",))
            tbl_edge2 = load_hotwords_table(hw_edge, env=env, use_cache=False)
            codex_e = [e for e in tbl_edge2.entries if e.term == "Codex"][0]
            self.assertEqual(codex_e.aliases, ("科德斯",))

            rc_pass, _out, _err = _run_cli(["hotwords", "check", "--config", str(cfg_path)], env)
            self.assertEqual(rc_pass, 0)

    def test_p2_1_whisper_agent_selected_when_general_overflows_chars(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            app_home = root / "avi_home"
            cfg_path = root / "config.toml"
            cfg_path.write_text(
                '[asr]\nprovider = "openai"\nmodel = "whisper-1"\n[refiner]\nprovider = "off"\n',
                encoding="utf-8",
            )
            env = {
                "HOME": str(home),
                "AGENT_VOICE_INPUT_HOME": str(app_home),
                "OPENAI_API_KEY": "test-oai-key",
            }
            hw_path = app_home / "hotwords" / "personal.txt"
            hw_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            # 8 x 29 chars + 7 seps = 239 chars; then 48 + 48 + 15 fills general 353/353 while agent 70% (247) skips them
            seed_lines = [
                *[f"A{i:02d}_" + ("x" * 25) for i in range(8)],
                "L1_" + ("y" * 45),
                "L2_" + ("z" * 45),
                "FillFifteenChar",
            ]
            hw_path.write_text("\n".join(seed_lines) + "\n", encoding="utf-8")

            rc, out_j, err = _run_cli(["hotwords", "add", "AgOnly7", "--json", "--config", str(cfg_path)], env)
            self.assertEqual(rc, 0, err)
            js = json.loads(out_j)
            sel = js["selection"]["terms"][0]
            self.assertFalse(sel["stage1_general_selected"])
            self.assertTrue(sel["stage1_agent_selected"])
            self.assertFalse(sel["both_dropped"])
            # P2-3 strict backward compat on add --json: no unpinned/aliases_removed, legacy budget counts
            self.assertNotIn("unpinned", js)
            self.assertNotIn("aliases_removed", js)
            self.assertEqual(js["active_asr"]["budget"]["personal_kept"], 0)
            self.assertEqual(js["active_asr"]["budget"]["personal_dropped"], 0)

            rc, out_t, err = _run_cli(["hotwords", "add", "AgOnly7", "--config", str(cfg_path)], env)
            self.assertEqual(rc, 0, err)
            self.assertIn("IN agent 70%", out_t)
            self.assertNotIn("dropped by both Stage 1 and Stage 2", out_t)
            self.assertNotIn("outside Stage 1 and Stage 2 static budgets", out_t)

    def test_p2_2_and_p2_4_check_lookup_raw_line_errors_self_alias_and_non_regular_target(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            app_home = root / "avi_home"
            cfg_path = root / "config.toml"
            cfg_path.write_text('[asr]\nprovider = "doubao"\n', encoding="utf-8")
            env = {
                "HOME": str(home),
                "AGENT_VOICE_INPUT_HOME": str(app_home),
                "DOUBAO_SPEECH_API_KEY": "test-db-key",
            }
            hw_path = app_home / "hotwords" / "personal.txt"
            hw_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)

            # 1. Invalid alias line (parser skips entire line) + self-alias line + duplicate owner where line 2 skipped
            hw_path.write_text(
                "BadLineTerm <- ValidAl, x\n"
                "SelfTerm <- selfterm\n"
                "DupOwner <- KeepOne\n"
                "DupOwner <- HiddenByBadPeer, y\n",
                encoding="utf-8",
            )
            rc, out_j, err = _run_cli(
                ["hotwords", "check", "BadLineTerm", "ValidAl", "SelfTerm", "HiddenByBadPeer", "--json", "--config", str(cfg_path)],
                env,
            )
            self.assertEqual(rc, 0, err)
            q_bad, q_val, q_self, q_hid = json.loads(out_j)["queries"]

            self.assertTrue(q_bad["found"])
            self.assertEqual(q_bad["match_type"], "canonical")
            self.assertFalse(q_bad["canonical"]["active"])
            self.assertEqual(q_bad["canonical"]["lines"], [1])
            self.assertTrue(q_bad["has_conflict"])
            self.assertTrue(any("too short" in c for c in q_bad["conflicts"]))

            self.assertTrue(q_val["found"])
            self.assertFalse(q_val["alias_matches"][0]["effective"])
            self.assertTrue(q_val["has_conflict"])
            self.assertFalse(any("exceeds max 5 aliases" in c for c in q_val["conflicts"]))
            self.assertTrue(any("line 1 skipped by parser" in c for c in q_val["conflicts"]))

            self.assertTrue(q_self["found"])
            self.assertTrue(q_self["has_conflict"])
            self.assertTrue(any("cannot match its own canonical term" in c for c in q_self["conflicts"]))

            self.assertTrue(q_hid["found"])
            self.assertFalse(q_hid["alias_matches"][0]["effective"])
            self.assertFalse(any("exceeds max 5 aliases" in c for c in q_hid["conflicts"]))
            self.assertTrue(any("line 4 skipped by parser" in c for c in q_hid["conflicts"]))

            rc, out_txt, err = _run_cli(["hotwords", "check", "BadLineTerm", "--config", str(cfg_path)], env)
            self.assertEqual(rc, 0, err)
            self.assertIn("inactive on read side", out_txt)

            # 2. >2000-entry overflow term & its alias accurately report 2000-entry limit (not not-found / not >5 aliases)
            overflow_lines = [f"E{i:04d}" for i in range(2000)] + ["OverTerm <- OverAlias"]
            hw_path.write_text("\n".join(overflow_lines) + "\n", encoding="utf-8")
            rc, out_ov, err = _run_cli(["hotwords", "check", "OverTerm", "OverAlias", "--json", "--config", str(cfg_path)], env)
            self.assertEqual(rc, 0, err)
            q_ot, q_oa = json.loads(out_ov)["queries"]
            self.assertTrue(q_ot["found"])
            self.assertFalse(q_ot["canonical"]["active"])
            self.assertTrue(any("2000-entry limit" in c for c in q_ot["conflicts"]))
            self.assertTrue(q_oa["found"])
            self.assertTrue(any("2000-entry limit" in c for c in q_oa["conflicts"]))
            self.assertFalse(any("exceeds max 5 aliases" in c for c in q_oa["conflicts"]))

            # 3. P2-4: directory at personal.txt -> check_hotwords_file & CLI check fail (RC=1), load_hotwords_table unchanged
            hw_path.unlink()
            hw_path.mkdir(mode=0o700)
            tbl = load_hotwords_table(hw_path, env=env, use_cache=False)
            self.assertFalse(tbl.exists)
            self.assertEqual(tbl.file_warnings, ())

            chk_dir = check_hotwords_file(hw_path, env=env)
            self.assertFalse(chk_dir.ok)
            self.assertTrue(chk_dir.has_read_error)
            self.assertTrue(any("not a regular file" in w for w in chk_dir.parser_warnings))

            # Simulate Windows CRT os.open(dir) -> PermissionError: parity with POSIX for hotwords & suppress
            from agent_voice_input.hotwords import load_suppress_table

            with mock.patch(
                "agent_voice_input.hotwords.os.open",
                side_effect=PermissionError(13, "Permission denied"),
            ):
                tbl_win_dir = load_hotwords_table(hw_path, env=env, use_cache=False)
                self.assertFalse(tbl_win_dir.exists)
                self.assertEqual(tbl_win_dir.file_warnings, ())
                sup_win_dir = load_suppress_table(hw_path, env=env)
                self.assertFalse(sup_win_dir.exists)
                self.assertTrue(any("not a regular file" in w for w in sup_win_dir.file_warnings))

            rc_dir, _out_d, _err_d = _run_cli(["hotwords", "check", "--config", str(cfg_path)], env)
            self.assertEqual(rc_dir, 1)

            # Also cover os.lstat OSError branch in check_hotwords_file
            hw_path.rmdir()
            with mock.patch("agent_voice_input.hotwords.os.lstat", side_effect=PermissionError("denied")):
                chk_err = check_hotwords_file(hw_path, env=env)
            self.assertFalse(chk_err.ok)
            self.assertTrue(chk_err.has_read_error)


if __name__ == "__main__":
    unittest.main()
