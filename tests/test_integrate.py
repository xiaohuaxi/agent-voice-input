"""Offline unit tests for agent_voice_input.integrate (Claude Code, Codex CLI, Antigravity CLI)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

from agent_voice_input import integrate as mod
from agent_voice_input.config import parse_toml
from tests._win_test_helpers import assert_private_file_mode


def _no_which(_name: str) -> str | None:
    return None


class TestHelpersAndShellContracts(unittest.TestCase):
    def test_has_codex_voice_title_variants(self) -> None:
        self.assertFalse(mod.has_codex_voice_title(None))  # type: ignore[arg-type]
        self.assertFalse(mod.has_codex_voice_title({}))
        self.assertFalse(mod.has_codex_voice_title({"tui": {"terminal_title": ["spinner"]}}))
        self.assertFalse(mod.has_codex_voice_title({"tui": {"terminal_title": "thread-id"}}))
        self.assertTrue(
            mod.has_codex_voice_title({"tui": {"terminal_title": ["spinner", "thread-id"]}})
        )
        self.assertTrue(mod.has_codex_voice_title({"notify": "agent-voice-input session-hook --cli codex"}))
        self.assertTrue(mod.has_codex_voice_title({"notify": "~/.local/bin/voice-title.sh"}))
        self.assertFalse(mod.has_codex_voice_title({"notify": "echo done"}))
        self.assertTrue(
            mod.has_codex_voice_title({"notify": ["agent-voice-input", "session-hook", "--cli", "codex"]})
        )
        self.assertFalse(mod.has_codex_voice_title({"notify": ["echo", "hello"]}))

    @unittest.skipIf(os.name == "nt", "POSIX sh -c hook contract; Windows uses PowerShell -File hook")
    def test_inline_commands_missing_binary_and_stub_execution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            # Isolated env with minimal PATH that has /bin/sh & standard POSIX utils, no agent-voice-input
            base_env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}

            # 1. Missing binary: Claude exits 0 with empty stdout; AGY exits 0 with exact "{}\n"
            res_c = subprocess.run(
                mod.CLAUDE_HOOK_COMMAND, shell=True, env=base_env, capture_output=True, text=True, check=False
            )
            self.assertEqual(res_c.returncode, 0)
            self.assertEqual(res_c.stdout, "")

            res_a = subprocess.run(
                mod.AGY_HOOK_COMMAND, shell=True, env=base_env, capture_output=True, text=True, check=False
            )
            self.assertEqual(res_a.returncode, 0)
            self.assertEqual(res_a.stdout, "{}\n")

            # 2. Installed in $HOME/.local/bin/agent-voice-input (even if binary prints noise & fails)
            local_bin = home / ".local" / "bin"
            local_bin.mkdir(parents=True)
            log_file = home / "invocations.log"
            stub = local_bin / "agent-voice-input"
            stub.write_text(
                f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{log_file}'\necho noisy-stdout\nexit 1\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)

            res_c2 = subprocess.run(
                mod.CLAUDE_HOOK_COMMAND, shell=True, env=base_env, capture_output=True, text=True, check=False
            )
            self.assertEqual(res_c2.returncode, 0)
            self.assertEqual(res_c2.stdout, "")

            res_a2 = subprocess.run(
                mod.AGY_HOOK_COMMAND, shell=True, env=base_env, capture_output=True, text=True, check=False
            )
            self.assertEqual(res_a2.returncode, 0)
            self.assertEqual(res_a2.stdout, "{}\n")

            logged = log_file.read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                logged,
                [
                    "session-hook --cli claude --quiet",
                    "session-hook --cli agy --quiet",
                ],
            )

    def test_normalize_targets_validation(self) -> None:
        expected_all = mod.WINDOWS_CLIS if os.name == "nt" else mod.CLIS
        self.assertEqual(mod._normalize_targets("all"), (True, expected_all))
        self.assertEqual(mod._normalize_targets(["all"]), (True, expected_all))
        self.assertEqual(mod._normalize_targets(["claude", "codex", "claude"]), (False, ("claude", "codex")))
        with self.assertRaises(ValueError):
            mod._normalize_targets([])
        with self.assertRaises(ValueError):
            mod._normalize_targets("unknown-cli")

    def test_platform_detection_and_env_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            custom_cache = home / "xdg-cache"
            custom_codex = home / "custom-codex"
            custom_codex.mkdir()
            (custom_codex / "config.toml").write_text('[tui]\nterminal_title = ["thread-id"]\n', encoding="utf-8")
            env = {
                "HOME": str(home),
                "XDG_CACHE_HOME": str(custom_cache),
                "CODEX_HOME": str(custom_codex),
                "WSL_DISTRO_NAME": "Ubuntu",
            }
            if os.name == "nt":
                env["USERPROFILE"] = str(home)
            with mock.patch("sys.platform", "linux"):
                statuses = mod.inspect_integrations(env=env, which_fn=_no_which)
            by_cli = {s.cli: s for s in statuses}
            self.assertEqual(by_cli["codex"].necessity, "recommended")
            self.assertTrue(by_cli["codex"].configured)
            self.assertEqual(by_cli["codex"].config_path, str(custom_codex / "config.toml"))
            expected_cache = (
                home / ".agent-voice-input" / "cache"
                if os.name == "nt"
                else custom_cache / "agent-voice-input"
            )
            self.assertEqual(mod._resolve_cache_dir(None, home, env), expected_cache)
            self.assertEqual(mod._detect_platform("macos", None), "darwin")
            self.assertEqual(mod._detect_platform("linux", None), "linux")
            self.assertEqual(mod._detect_platform("wsl2", None), "wsl")
            if os.name == "nt":
                self.assertEqual(mod._detect_platform(None, {}), "windows")
            else:
                with mock.patch("sys.platform", "darwin"):
                    self.assertEqual(mod._detect_platform(None, {}), "darwin")
                with mock.patch("sys.platform", "linux"):
                    self.assertEqual(mod._detect_platform(None, {}), "linux")
            self.assertEqual(mod._resolve_home(None, None), Path.home())

            # When env=None and home_dir=None, os.environ CODEX_HOME & XDG_CACHE_HOME are respected
            # On Windows, restrict targets=("codex",) so inspect_integrations() never reads host
            # PowerShell $PROFILE via SHGetKnownFolderPath (offline isolation).
            win_targets = ("codex",) if os.name == "nt" else None
            with mock.patch.dict(os.environ, env, clear=True):
                statuses_env = {
                    s.cli: s for s in mod.inspect_integrations(which_fn=_no_which, targets=win_targets)
                }
                self.assertEqual(statuses_env["codex"].config_path, str(custom_codex / "config.toml"))
                self.assertTrue(statuses_env["codex"].configured)
                self.assertEqual(mod._resolve_cache_dir(None, home, None), expected_cache)

                # Explicit home_dir with env=None MUST stay isolated from host CODEX_HOME / XDG_CACHE_HOME
                iso_home = home / "isolated"
                iso_home.mkdir()
                statuses_iso = {
                    s.cli: s
                    for s in mod.inspect_integrations(
                        home_dir=iso_home, which_fn=_no_which, targets=win_targets
                    )
                }
                self.assertEqual(statuses_iso["codex"].config_path, str(iso_home / ".codex" / "config.toml"))
                self.assertFalse(statuses_iso["codex"].configured)
                expected_iso_cache = (
                    iso_home / ".agent-voice-input" / "cache"
                    if os.name == "nt"
                    else iso_home / ".cache" / "agent-voice-input"
                )
                self.assertEqual(
                    mod._resolve_cache_dir(None, iso_home, None, home_explicit=True),
                    expected_iso_cache,
                )

    def test_integration_example_json_files_match_hook_commands(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        claude_cfg = json.loads((repo_root / "integrations" / "claude" / "settings.hooks.json").read_text(encoding="utf-8"))
        for ev in mod.CLAUDE_HOOK_EVENTS:
            self.assertEqual(claude_cfg["hooks"][ev][0]["hooks"][0]["command"], mod.CLAUDE_HOOK_COMMAND)

        agy_cfg = json.loads((repo_root / "integrations" / "gemini" / "hooks.json").read_text(encoding="utf-8"))
        ns = agy_cfg[mod.AGY_NAMESPACE_KEY]
        for ev in ("SessionStart", "PreInvocation", "Stop"):
            self.assertEqual(ns[ev][0]["command"], mod.AGY_HOOK_COMMAND)


class TestInspectIntegrations(unittest.TestCase):
    def test_inspect_macos_linux_partial_legacy_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            # Claude: partial config (SessionStart only)
            (home / ".claude").mkdir()
            (home / ".claude" / "settings.json").write_text(
                json.dumps(
                    {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "voice-title.sh"}]}]}}
                ),
                encoding="utf-8",
            )
            # AGY: legacy ~/.gemini/hooks.json
            (home / ".gemini").mkdir()
            (home / ".gemini" / "hooks.json").write_text(
                json.dumps({"voice-session-title": {"SessionStart": [{"command": "agent-voice-input session-hook --cli agy"}]}}),
                encoding="utf-8",
            )
            # Codex: legacy notify
            (home / ".codex").mkdir()
            (home / ".codex" / "config.toml").write_text(
                'notify = ["agent-voice-input", "session-hook", "--cli", "codex"]\n', encoding="utf-8"
            )

            statuses = mod.inspect_integrations(home_dir=home, platform="darwin", which_fn=_no_which)
            by_cli = {s.cli: s for s in statuses}
            self.assertEqual(by_cli["claude"].necessity, "optional")
            self.assertIn("Ghostty", by_cli["claude"].note)
            self.assertTrue(by_cli["claude"].configured)
            self.assertIn("missing UserPromptSubmit, Stop", by_cli["claude"].detected_via)

            self.assertTrue(by_cli["agy"].configured)
            self.assertIn("legacy:", by_cli["agy"].detected_via)

            self.assertTrue(by_cli["codex"].configured)
            self.assertEqual(by_cli["codex"].detected_via, "legacy:notify")

            # Formatters (text + json)
            txt = mod.format_status_text(statuses)
            self.assertIn("Note (optional):", txt)
            self.assertIn("[claude]", txt)
            as_json = mod.format_status_json(statuses)
            self.assertEqual(len(as_json), 3)
            self.assertEqual(as_json[0]["cli"], "claude")

            # Corrupt files + Linux platform note
            (home / ".claude" / "settings.json").write_text("{broken", encoding="utf-8")
            (home / ".gemini" / "config").mkdir()
            (home / ".gemini" / "config" / "hooks.json").write_text("[]", encoding="utf-8")
            (home / ".codex" / "config.toml").write_text("[tui\nbroken", encoding="utf-8")
            bad = {s.cli: s for s in mod.inspect_integrations(home_dir=home, platform="linux", which_fn=_no_which)}
            for cli in mod.CLIS:
                self.assertFalse(bad[cli].configured)
                self.assertEqual(bad[cli].detected_via, "invalid_config")
                self.assertTrue(bad[cli].error)
            self.assertIn("error (", mod.format_status_text(list(bad.values())))

            # Non-matching JSON entries (e.g. non-list event, non-dict entry) stay unconfigured
            (home / ".claude" / "settings.json").write_text(
                json.dumps({"hooks": {"SessionStart": "bad", "PreToolUse": ["not-dict", {"command": "echo ok"}]}}),
                encoding="utf-8",
            )
            (home / ".gemini" / "config" / "hooks.json").unlink()
            (home / ".gemini" / "hooks.json").unlink()
            (home / ".gemini" / "settings.json").write_text(
                json.dumps({"hooks": {"PreInvocation": [{"command": "agent-voice-input session-hook --cli agy"}]}}),
                encoding="utf-8",
            )
            checked = {s.cli: s for s in mod.inspect_integrations(home_dir=home, platform="linux", which_fn=_no_which)}
            self.assertFalse(checked["claude"].configured)
            self.assertTrue(checked["agy"].configured)
            self.assertIn("settings.json", checked["agy"].detected_via)


class TestClaudeIntegration(unittest.TestCase):
    def test_claude_install_merge_idempotent_and_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            cache = Path(td) / "cache"
            home.mkdir()
            (home / ".claude").mkdir()
            settings = home / ".claude" / "settings.json"
            existing = {
                "permissions": {"allow": ["Read"]},
                "hooks": {
                    "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "guard.sh"}]}],
                    "SessionStart": [
                        {"hooks": [{"type": "command", "command": "user-start.sh"}]},
                        "non-dict-preserved",
                    ],
                    "Notification": "keep-non-list-untouched",
                },
            }
            settings.write_text(json.dumps(existing, indent=2), encoding="utf-8")

            # dry-run writes nothing
            dry = mod.apply_integrations("claude", dry_run=True, home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(dry[0].action, "would_install")
            self.assertEqual(json.loads(settings.read_text(encoding="utf-8")), existing)
            self.assertFalse(cache.exists())

            # real install merges all three events and backs up
            res = mod.apply_integrations("claude", home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(res[0].action, "installed")
            self.assertTrue(Path(res[0].backup_path).is_file())
            assert_private_file_mode(self, Path(res[0].backup_path), 0o600)
            after = json.loads(settings.read_text(encoding="utf-8"))
            self.assertEqual(after["permissions"], {"allow": ["Read"]})
            self.assertEqual(after["hooks"]["PreToolUse"], existing["hooks"]["PreToolUse"])
            self.assertEqual(after["hooks"]["Notification"], "keep-non-list-untouched")
            self.assertEqual(len(after["hooks"]["SessionStart"]), 3)
            self.assertEqual(len(after["hooks"]["UserPromptSubmit"]), 1)
            self.assertEqual(len(after["hooks"]["Stop"]), 1)
            expected_claude_cmd = (
                mod._build_windows_hook_command(
                    mod._windows_hook_script_path(home, None, home_explicit=True), "claude"
                )[0]
                if os.name == "nt"
                else mod.CLAUDE_HOOK_COMMAND
            )
            self.assertEqual(
                after["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"],
                expected_claude_cmd,
            )
            self.assertEqual(
                after["hooks"]["Stop"][0]["hooks"][0]["command"],
                expected_claude_cmd,
            )

            # idempotent re-run
            res2 = mod.apply_integrations("claude", home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(res2[0].action, "already_configured")

            # uninstall removes only managed entries, preserves user-start.sh, PreToolUse, and cleans UserPromptSubmit/Stop
            un_dry = mod.apply_integrations("claude", dry_run=True, uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(un_dry[0].action, "would_uninstall")
            un = mod.apply_integrations("claude", uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(un[0].action, "uninstalled")
            restored = json.loads(settings.read_text(encoding="utf-8"))
            self.assertNotIn("UserPromptSubmit", restored["hooks"])
            self.assertNotIn("Stop", restored["hooks"])
            self.assertEqual(restored["hooks"]["SessionStart"], existing["hooks"]["SessionStart"])
            self.assertEqual(restored["hooks"]["PreToolUse"], existing["hooks"]["PreToolUse"])

            # second uninstall is idempotent
            un2 = mod.apply_integrations("claude", uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(un2[0].action, "not_configured")

    def test_claude_uninstall_cleans_empty_hooks_and_preserves_custom_and_voice_title_sh(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            cache = Path(td) / "cache"
            home.mkdir()
            # Explicit target creates ~/.claude even if not installed
            res = mod.apply_integrations("claude", home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(res[0].action, "installed")
            settings = home / ".claude" / "settings.json"
            assert_private_file_mode(self, settings, 0o600)

            # Uninstall cleans empty 'hooks' key completely
            un = mod.apply_integrations("claude", uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(un[0].action, "uninstalled")
            self.assertEqual(json.loads(settings.read_text(encoding="utf-8")), {})

            # Mixed matcher (one user hook + one managed hook) + flat managed entry + voice-title.sh
            managed_claude_cmd = (
                mod._build_windows_hook_command(
                    mod._windows_hook_script_path(home, None, home_explicit=True), "claude"
                )[0]
                if os.name == "nt"
                else mod.CLAUDE_HOOK_COMMAND
            )
            settings.write_text(
                json.dumps(
                    {
                        "hooks": {
                            "SessionStart": [
                                {
                                    "matcher": "startup",
                                    "hooks": [
                                        {"type": "command", "command": "keep-me.sh"},
                                        {"type": "command", "command": managed_claude_cmd},
                                    ],
                                },
                                {"type": "command", "command": "agent-voice-input session-hook --cli claude"},
                            ],
                            "UserPromptSubmit": [
                                {"hooks": [{"type": "command", "command": "~/.claude/hooks/voice-title.sh"}]}
                            ],
                            "Stop": [
                                {"hooks": [{"type": "command", "command": "~/.claude/hooks/voice-title.sh"}]}
                            ],
                        }
                    }
                ),
                encoding="utf-8",
            )
            # Install skips all three events (voice-title.sh counts as already configured)
            self.assertEqual(
                mod.apply_integrations("claude", home_dir=home, cache_dir=cache, which_fn=_no_which)[0].action,
                "already_configured",
            )
            # Uninstall removes managed entries only, keeps keep-me.sh and voice-title.sh
            self.assertEqual(
                mod.apply_integrations("claude", uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)[0].action,
                "uninstalled",
            )
            after = json.loads(settings.read_text(encoding="utf-8"))
            self.assertEqual(len(after["hooks"]["SessionStart"]), 1)
            self.assertEqual(after["hooks"]["SessionStart"][0]["hooks"], [{"type": "command", "command": "keep-me.sh"}])
            self.assertEqual(len(after["hooks"]["UserPromptSubmit"]), 1)

    def test_claude_fail_closed_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            cache = Path(td) / "cache"
            (home / ".claude").mkdir(parents=True)
            settings = home / ".claude" / "settings.json"

            # Uninstall when file missing
            self.assertEqual(
                mod.apply_integrations("claude", uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)[0].action,
                "not_configured",
            )
            for payload in ("{bad json", '["not-obj"]', '{"hooks": "bad"}', '{"hooks": {"SessionStart": "bad"}}'):
                settings.write_text(payload, encoding="utf-8")
                act = mod.apply_integrations("claude", home_dir=home, cache_dir=cache, which_fn=_no_which)[0]
                self.assertEqual(act.action, "error")
                self.assertEqual(settings.read_text(encoding="utf-8"), payload)
            # Uninstall with non-dict hooks fails closed
            settings.write_text('{"hooks": []}', encoding="utf-8")
            self.assertEqual(
                mod.apply_integrations("claude", uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)[0].action,
                "error",
            )
            # Uninstall with no hooks key -> not_configured
            settings.write_text('{"theme": "dark"}', encoding="utf-8")
            self.assertEqual(
                mod.apply_integrations("claude", uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)[0].action,
                "not_configured",
            )


class TestAgyIntegration(unittest.TestCase):
    def test_agy_install_preserve_siblings_legacy_and_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            cache = Path(td) / "cache"
            cfg_dir = home / ".gemini" / "config"
            cfg_dir.mkdir(parents=True)
            hooks_file = cfg_dir / "hooks.json"
            existing = {
                "agy-agent-depth-guard": {"PreInvocation": [{"type": "command", "command": "guard.py", "timeout": 5}]}
            }
            hooks_file.write_text(json.dumps(existing, indent=2), encoding="utf-8")

            res = mod.apply_integrations("agy", home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(res[0].action, "installed")
            data = json.loads(hooks_file.read_text(encoding="utf-8"))
            self.assertEqual(data["agy-agent-depth-guard"], existing["agy-agent-depth-guard"])
            ns = data[mod.AGY_NAMESPACE_KEY]
            self.assertEqual(ns["SessionStart"][0]["timeout"], 5)
            expected_agy_cmd = (
                mod._build_windows_hook_command(
                    mod._windows_hook_script_path(home, None, home_explicit=True), "agy"
                )[0]
                if os.name == "nt"
                else mod.AGY_HOOK_COMMAND
            )
            self.assertEqual(ns["PreInvocation"][0]["command"], expected_agy_cmd)
            self.assertEqual(ns["Stop"][0]["command"], expected_agy_cmd)

            # Idempotent re-run
            self.assertEqual(
                mod.apply_integrations("agy", home_dir=home, cache_dir=cache, which_fn=_no_which)[0].action,
                "already_configured",
            )

            # Partial upgrade (existing v0.29.6 config missing Stop) idempotently adds Stop without duplicating
            partial_agy = {
                mod.AGY_NAMESPACE_KEY: {
                    "SessionStart": [{"type": "command", "command": expected_agy_cmd, "timeout": 5}],
                    "PreInvocation": [{"type": "command", "command": expected_agy_cmd, "timeout": 5}],
                }
            }
            hooks_file.write_text(json.dumps(partial_agy), encoding="utf-8")
            st_partial = {s.cli: s for s in mod.inspect_integrations(home_dir=home, which_fn=_no_which)}
            self.assertTrue(st_partial["agy"].configured)
            self.assertIn("missing Stop", st_partial["agy"].detected_via)
            up_agy = mod.apply_integrations("agy", home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(up_agy[0].action, "installed")
            upgraded_ns = json.loads(hooks_file.read_text(encoding="utf-8"))[mod.AGY_NAMESPACE_KEY]
            self.assertEqual(len(upgraded_ns["SessionStart"]), 1)
            self.assertEqual(len(upgraded_ns["PreInvocation"]), 1)
            self.assertEqual(len(upgraded_ns["Stop"]), 1)
            st_full = {s.cli: s for s in mod.inspect_integrations(home_dir=home, which_fn=_no_which)}
            self.assertEqual(st_full["agy"].detected_via, "config/hooks.json")

            # Restore full with sibling before uninstall test
            data_with_sib = {
                **existing,
                mod.AGY_NAMESPACE_KEY: upgraded_ns,
            }
            hooks_file.write_text(json.dumps(data_with_sib, indent=2), encoding="utf-8")

            # Uninstall removes only voice-session-title
            un = mod.apply_integrations("agy", uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(un[0].action, "uninstalled")
            self.assertEqual(json.loads(hooks_file.read_text(encoding="utf-8")), existing)
            self.assertEqual(
                mod.apply_integrations("agy", uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)[0].action,
                "not_configured",
            )

            # Corrupt namespace type fails closed
            hooks_file.write_text(json.dumps({mod.AGY_NAMESPACE_KEY: "bad"}), encoding="utf-8")
            self.assertEqual(
                mod.apply_integrations("agy", home_dir=home, cache_dir=cache, which_fn=_no_which)[0].action,
                "error",
            )
            # Corrupt JSON fails closed
            hooks_file.write_text("{bad", encoding="utf-8")
            self.assertEqual(
                mod.apply_integrations("agy", home_dir=home, cache_dir=cache, which_fn=_no_which)[0].action,
                "error",
            )

    def test_agy_legacy_detection_prevents_duplication(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            cache = Path(td) / "cache"
            (home / ".gemini").mkdir(parents=True)
            legacy = home / ".gemini" / "hooks.json"
            legacy.write_text(
                json.dumps({"voice-session-title": {"SessionStart": [{"command": "agent-voice-input session-hook --cli agy"}]}}),
                encoding="utf-8",
            )
            # Primary does not exist yet
            res = mod.apply_integrations("agy", home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(res[0].action, "already_configured")
            self.assertIn("legacy", res[0].detail)
            self.assertFalse((home / ".gemini" / "config" / "hooks.json").exists())

            # Uninstall when primary missing mentions legacy
            un = mod.apply_integrations("agy", uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(un[0].action, "not_configured")
            self.assertIn("legacy", un[0].detail)

            # Primary exists with unrelated key, legacy still stops duplication
            (home / ".gemini" / "config").mkdir()
            (home / ".gemini" / "config" / "hooks.json").write_text('{"other": {}}', encoding="utf-8")
            res2 = mod.apply_integrations("agy", home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(res2[0].action, "already_configured")
            self.assertIn("legacy", res2[0].detail)

            # Brand new primary install (no legacy)
            legacy.unlink()
            (home / ".gemini" / "config" / "hooks.json").unlink()
            res3 = mod.apply_integrations("agy", home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(res3[0].action, "installed")
            self.assertTrue((home / ".gemini" / "config" / "hooks.json").is_file())

    def test_agy_custom_namespace_upgrade_and_inspect_consistency(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            cache = Path(td) / "cache"
            cfg_dir = home / ".gemini" / "config"
            cfg_dir.mkdir(parents=True)
            hooks_file = cfg_dir / "hooks.json"
            expected_agy_cmd = (
                mod._build_windows_hook_command(
                    mod._windows_hook_script_path(home, None, home_explicit=True), "agy"
                )[0]
                if os.name == "nt"
                else mod.AGY_HOOK_COMMAND
            )

            # 1. Non-default managed namespace (`personal`) missing Stop
            hooks_file.write_text(
                json.dumps(
                    {
                        "personal": {
                            "SessionStart": [{"type": "command", "command": expected_agy_cmd, "timeout": 5}],
                            "PreInvocation": [{"type": "command", "command": expected_agy_cmd, "timeout": 5}],
                        },
                        "other-plugin": {
                            "PreToolUse": [{"type": "command", "command": "guard.py", "timeout": 5}],
                        },
                    }
                ),
                encoding="utf-8",
            )
            st_before = {s.cli: s for s in mod.inspect_integrations(home_dir=home, which_fn=_no_which)}
            self.assertTrue(st_before["agy"].configured)
            self.assertIn("missing Stop", st_before["agy"].detected_via)

            up = mod.apply_integrations("agy", home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(up[0].action, "installed")
            self.assertIn("'personal'", up[0].detail)
            self.assertNotIn(mod.AGY_NAMESPACE_KEY, up[0].detail)
            after = json.loads(hooks_file.read_text(encoding="utf-8"))
            self.assertNotIn(mod.AGY_NAMESPACE_KEY, after)
            self.assertIn("other-plugin", after)
            for ev in ("SessionStart", "PreInvocation", "Stop"):
                self.assertEqual(len(after["personal"][ev]), 1)
                self.assertEqual(after["personal"][ev][0]["command"], expected_agy_cmd)

            st_after = {s.cli: s for s in mod.inspect_integrations(home_dir=home, which_fn=_no_which)}
            self.assertEqual(st_after["agy"].detected_via, "config/hooks.json")

            # Idempotent re-run
            self.assertEqual(
                mod.apply_integrations("agy", home_dir=home, cache_dir=cache, which_fn=_no_which)[0].action,
                "already_configured",
            )

            # Uninstall cleanly removes managed hooks from `personal`, preserving `other-plugin`
            un = mod.apply_integrations("agy", uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(un[0].action, "uninstalled")
            after_un = json.loads(hooks_file.read_text(encoding="utf-8"))
            self.assertNotIn("personal", after_un)
            self.assertIn("other-plugin", after_un)

            # 2. Unmanaged custom command in `personal` missing Stop: inspect reports missing, merge does not duplicate
            custom_payload = {
                "personal": {
                    "SessionStart": [{"type": "command", "command": "~/.gemini/voice-title.sh"}],
                    "PreInvocation": [{"type": "command", "command": "~/.gemini/voice-title.sh"}],
                }
            }
            hooks_file.write_text(json.dumps(custom_payload), encoding="utf-8")
            st_custom = {s.cli: s for s in mod.inspect_integrations(home_dir=home, which_fn=_no_which)}
            self.assertTrue(st_custom["agy"].configured)
            self.assertIn("missing Stop", st_custom["agy"].detected_via)
            self.assertEqual(
                mod.apply_integrations("agy", home_dir=home, cache_dir=cache, which_fn=_no_which)[0].action,
                "already_configured",
            )
            self.assertEqual(json.loads(hooks_file.read_text(encoding="utf-8")), custom_payload)

            # 3. Malformed Stop value in managed `personal` namespace fails closed
            bad_payload = {
                "personal": {
                    "SessionStart": [{"type": "command", "command": expected_agy_cmd, "timeout": 5}],
                    "Stop": "not-a-list",
                }
            }
            hooks_file.write_text(json.dumps(bad_payload), encoding="utf-8")
            bad_res = mod.apply_integrations("agy", home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(bad_res[0].action, "error")
            self.assertIn("personal.Stop", bad_res[0].detail)

            # 4. Cross-namespace dedupe: `personal` has SessionStart+PreInvocation, sibling namespace has voice-title.sh Stop
            split_complete = {
                "personal": {
                    "SessionStart": [{"type": "command", "command": expected_agy_cmd, "timeout": 5}],
                    "PreInvocation": [{"type": "command", "command": expected_agy_cmd, "timeout": 5}],
                },
                "custom-stop": {
                    "Stop": [{"type": "command", "command": "~/.gemini/voice-title.sh"}],
                },
            }
            hooks_file.write_text(json.dumps(split_complete), encoding="utf-8")
            st_split = {s.cli: s for s in mod.inspect_integrations(home_dir=home, which_fn=_no_which)}
            self.assertEqual(st_split["agy"].detected_via, "config/hooks.json")
            res_split = mod.apply_integrations("agy", home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(res_split[0].action, "already_configured")
            self.assertEqual(json.loads(hooks_file.read_text(encoding="utf-8")), split_complete)

            # 4b. Cross-namespace partial fill: `personal` missing PreInvocation while `custom-stop` already covers Stop
            split_partial = {
                "personal": {
                    "SessionStart": [{"type": "command", "command": expected_agy_cmd, "timeout": 5}],
                },
                "custom-stop": {
                    "Stop": [{"type": "command", "command": "~/.gemini/voice-title.sh"}],
                },
            }
            hooks_file.write_text(json.dumps(split_partial), encoding="utf-8")
            st_partial = {s.cli: s for s in mod.inspect_integrations(home_dir=home, which_fn=_no_which)}
            self.assertIn("missing PreInvocation", st_partial["agy"].detected_via)
            self.assertNotIn("Stop", st_partial["agy"].detected_via)
            res_partial = mod.apply_integrations("agy", home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(res_partial[0].action, "installed")
            self.assertIn("'personal'", res_partial[0].detail)
            self.assertNotIn(mod.AGY_NAMESPACE_KEY, res_partial[0].detail)
            after_partial = json.loads(hooks_file.read_text(encoding="utf-8"))
            self.assertNotIn(mod.AGY_NAMESPACE_KEY, after_partial)
            self.assertIn("PreInvocation", after_partial["personal"])
            self.assertNotIn("Stop", after_partial["personal"])
            self.assertEqual(after_partial["custom-stop"], split_partial["custom-stop"])

            # 4c. Default namespace `voice-session-title` also respects sibling `voice-title.sh` Stop without duplicating
            default_split = {
                mod.AGY_NAMESPACE_KEY: {
                    "SessionStart": [{"type": "command", "command": expected_agy_cmd, "timeout": 5}],
                    "PreInvocation": [{"type": "command", "command": expected_agy_cmd, "timeout": 5}],
                },
                "custom-stop": {
                    "Stop": [{"type": "command", "command": "~/.gemini/voice-title.sh"}],
                },
            }
            hooks_file.write_text(json.dumps(default_split), encoding="utf-8")
            st_def_split = {s.cli: s for s in mod.inspect_integrations(home_dir=home, which_fn=_no_which)}
            self.assertEqual(st_def_split["agy"].detected_via, "config/hooks.json")
            res_def_split = mod.apply_integrations("agy", home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(res_def_split[0].action, "already_configured")
            self.assertEqual(json.loads(hooks_file.read_text(encoding="utf-8")), default_split)

    def test_m2_surgical_hooks_conflict_guard_and_usr_local_bin_fallback(self) -> None:
        self.assertIn('/usr/local/bin/agent-voice-input', mod.CLAUDE_HOOK_COMMAND)
        self.assertIn('/usr/local/bin/agent-voice-input', mod.AGY_HOOK_COMMAND)

        # Standalone vs chained command detection
        legacy_claude = next(iter(mod._LEGACY_CLAUDE_HOOK_COMMANDS))
        legacy_agy = next(iter(mod._LEGACY_AGY_HOOK_COMMANDS))
        self.assertTrue(mod._is_managed_voice_hook(legacy_claude))
        self.assertTrue(mod._is_managed_voice_hook(legacy_agy))
        self.assertTrue(mod._is_managed_voice_hook("agent-voice-input session-hook --cli claude --quiet"))
        self.assertTrue(mod._is_managed_voice_hook("/usr/local/bin/agent-voice-input session-hook --cli agy >/dev/null 2>&1 || true"))
        self.assertFalse(mod._is_managed_voice_hook("agent-voice-input session-hook --cli claude && my-notify"))
        self.assertFalse(mod._is_managed_voice_hook("my-pre; agent-voice-input session-hook --cli claude"))
        self.assertFalse(mod._is_managed_voice_hook("echo hi | agent-voice-input session-hook --cli claude"))

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            cache = Path(td) / "cache"
            (home / ".claude").mkdir(parents=True)
            claude_settings = home / ".claude" / "settings.json"
            chained_cmd = "agent-voice-input session-hook --cli claude && my-notify"
            pre_cmd = "my-pre; agent-voice-input session-hook --cli claude"
            claude_settings.write_text(
                json.dumps(
                    {
                        "hooks": {
                            "SessionStart": [
                                {"hooks": [{"type": "command", "command": legacy_claude}]},
                                {"hooks": [{"type": "command", "command": chained_cmd}]},
                            ],
                            "UserPromptSubmit": [
                                {"hooks": [{"type": "command", "command": pre_cmd}]},
                            ],
                            "Stop": [
                                {"hooks": [{"type": "command", "command": "agent-voice-input session-hook --cli claude"}]},
                            ],
                            "Notification": [
                                {"hooks": [{"type": "command", "command": "agent-voice-input session-hook --cli claude"}]},
                            ],
                        }
                    }
                ),
                encoding="utf-8",
            )
            un_c = mod.apply_integrations("claude", uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(un_c[0].action, "uninstalled")
            after_c = json.loads(claude_settings.read_text(encoding="utf-8"))
            # Legacy managed entry in SessionStart & Stop removed; chained entries & non-managed Notification event untouched
            self.assertEqual(len(after_c["hooks"]["SessionStart"]), 1)
            self.assertEqual(after_c["hooks"]["SessionStart"][0]["hooks"][0]["command"], chained_cmd)
            self.assertEqual(after_c["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"], pre_cmd)
            self.assertNotIn("Stop", after_c["hooks"])
            self.assertEqual(
                after_c["hooks"]["Notification"][0]["hooks"][0]["command"],
                "agent-voice-input session-hook --cli claude",
            )

            # Upgrade from v0.29.6 Claude config (SessionStart + UserPromptSubmit only) adds Stop without duplicating
            expected_claude_cmd = (
                mod._build_windows_hook_command(
                    mod._windows_hook_script_path(home, None, home_explicit=True), "claude"
                )[0]
                if os.name == "nt"
                else mod.CLAUDE_HOOK_COMMAND
            )
            claude_settings.write_text(
                json.dumps(
                    {
                        "hooks": {
                            "SessionStart": [{"hooks": [{"type": "command", "command": expected_claude_cmd}]}],
                            "UserPromptSubmit": [{"hooks": [{"type": "command", "command": expected_claude_cmd}]}],
                        }
                    }
                ),
                encoding="utf-8",
            )
            st_cl_part = {s.cli: s for s in mod.inspect_integrations(home_dir=home, which_fn=_no_which)}
            self.assertIn("missing Stop", st_cl_part["claude"].detected_via)
            up_cl = mod.apply_integrations("claude", home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(up_cl[0].action, "installed")
            up_cl_data = json.loads(claude_settings.read_text(encoding="utf-8"))
            for ev in ("SessionStart", "UserPromptSubmit", "Stop"):
                self.assertEqual(len(up_cl_data["hooks"][ev]), 1)
            self.assertEqual(
                mod.apply_integrations("claude", home_dir=home, cache_dir=cache, which_fn=_no_which)[0].action,
                "already_configured",
            )
            self.assertEqual(
                mod.apply_integrations("claude", uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)[0].action,
                "uninstalled",
            )
            self.assertEqual(json.loads(claude_settings.read_text(encoding="utf-8")), {})

            # AGY install: refuses to overwrite conflicting custom voice-session-title namespace
            cfg_dir = home / ".gemini" / "config"
            cfg_dir.mkdir(parents=True)
            agy_hooks = cfg_dir / "hooks.json"
            conflict_payload = {
                mod.AGY_NAMESPACE_KEY: {
                    "PostToolUse": [{"type": "command", "command": "custom-tool.sh"}],
                    "SessionStart": [{"type": "command", "command": "user-custom-start.sh"}],
                }
            }
            agy_hooks.write_text(json.dumps(conflict_payload), encoding="utf-8")
            res_conflict = mod.apply_integrations("agy", home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(res_conflict[0].action, "error")
            self.assertIn("conflict", res_conflict[0].detail.lower())
            self.assertEqual(json.loads(agy_hooks.read_text(encoding="utf-8")), conflict_payload)

            # AGY uninstall: removes only managed entries in SessionStart/PreInvocation, preserves custom event & chained command
            mixed_agy = {
                mod.AGY_NAMESPACE_KEY: {
                    "SessionStart": [
                        {"type": "command", "command": legacy_agy, "timeout": 5},
                        {"type": "command", "command": "agent-voice-input session-hook --cli agy && my-agy-hook"},
                    ],
                    "PreInvocation": [
                        {"type": "command", "command": mod.AGY_HOOK_COMMAND, "timeout": 5},
                    ],
                    "CustomEvent": [
                        {"type": "command", "command": "keep-custom.sh"},
                    ],
                }
            }
            agy_hooks.write_text(json.dumps(mixed_agy), encoding="utf-8")
            un_a = mod.apply_integrations("agy", uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(un_a[0].action, "uninstalled")
            after_a = json.loads(agy_hooks.read_text(encoding="utf-8"))
            self.assertIn(mod.AGY_NAMESPACE_KEY, after_a)
            self.assertNotIn("PreInvocation", after_a[mod.AGY_NAMESPACE_KEY])
            self.assertEqual(
                after_a[mod.AGY_NAMESPACE_KEY]["SessionStart"],
                [{"type": "command", "command": "agent-voice-input session-hook --cli agy && my-agy-hook"}],
            )
            self.assertEqual(
                after_a[mod.AGY_NAMESPACE_KEY]["CustomEvent"],
                [{"type": "command", "command": "keep-custom.sh"}],
            )

            # voice-title.sh includes --quiet >/dev/null 2>&1
            repo_root = Path(__file__).resolve().parents[1]
            vts = (repo_root / "integrations" / "claude" / "voice-title.sh").read_text(encoding="utf-8")
            self.assertIn("--quiet >/dev/null 2>&1", vts)


class TestCodexIntegration(unittest.TestCase):
    def test_codex_create_append_preserve_comments_and_multiline_strings(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            cache = Path(td) / "cache"
            codex_cfg = home / ".codex" / "config.toml"

            # Uninstall on missing file
            self.assertEqual(
                mod.apply_integrations("codex", uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)[0].action,
                "not_configured",
            )
            # Create fresh file
            res = mod.apply_integrations("codex", home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(res[0].action, "installed")
            self.assertEqual(parse_toml(codex_cfg.read_text(encoding="utf-8"))["tui"]["terminal_title"], list(mod.CODEX_DEFAULT_TERMINAL_TITLE))

            # Uninstall cleans empty [tui]
            un = mod.apply_integrations("codex", uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(un[0].action, "uninstalled")
            self.assertEqual(codex_cfg.read_text(encoding="utf-8").strip(), "")

            # File with comments, multiline strings containing fake "[tui]", and no trailing newline
            orig = (
                '# Top comment\n'
                'model = "gpt-5"\n'
                'note = """\n[tui]\nnot a real section \\"quoted\\"\n"""\n'
                "lit = '''\n[tui]\n'''"
            )
            codex_cfg.write_text(orig, encoding="utf-8")
            res2 = mod.apply_integrations("codex", home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(res2[0].action, "installed")
            txt = codex_cfg.read_text(encoding="utf-8")
            self.assertIn("# Top comment", txt)
            self.assertIn("not a real section", txt)
            parsed = parse_toml(txt)
            self.assertEqual(parsed["tui"]["terminal_title"], list(mod.CODEX_DEFAULT_TERMINAL_TITLE))

            # Uninstall restores without leaving stray empty [tui]
            un2 = mod.apply_integrations("codex", uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(un2[0].action, "uninstalled")
            txt_un = codex_cfg.read_text(encoding="utf-8")
            self.assertIn("# Top comment", txt_un)
            self.assertNotIn("terminal_title", txt_un)
            self.assertEqual(parse_toml(txt_un)["model"], "gpt-5")

    def test_codex_existing_tui_section_and_array_variants(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            cache = Path(td) / "cache"
            (home / ".codex").mkdir(parents=True)
            cfg = home / ".codex" / "config.toml"

            # 1. Existing [tui] with other keys/comments, no terminal_title (in middle of file)
            cfg.write_text("[tui]\n# keep tui comment\nanimations = true\n\n[other]\nx = 1\n", encoding="utf-8")
            self.assertEqual(mod.apply_integrations("codex", home_dir=home, cache_dir=cache, which_fn=_no_which)[0].action, "installed")
            txt = cfg.read_text(encoding="utf-8")
            self.assertIn("# keep tui comment", txt)
            self.assertIn("animations = true", txt)
            self.assertEqual(parse_toml(txt)["tui"]["terminal_title"], list(mod.CODEX_DEFAULT_TERMINAL_TITLE))
            # Uninstall keeps [tui] because animations & comment remain
            self.assertEqual(mod.apply_integrations("codex", uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)[0].action, "uninstalled")
            txt2 = cfg.read_text(encoding="utf-8")
            self.assertIn("[tui]", txt2)
            self.assertIn("animations = true", txt2)
            self.assertNotIn("terminal_title", txt2)

            # 2. Existing [tui] in middle of file with ONLY default terminal_title -> uninstall drops empty [tui]
            cfg.write_text('model = "x"\n\n[tui]\nterminal_title = ["spinner", "project-name", "thread-title", "thread-id"]\n\n[other]\nx = 1\n', encoding="utf-8")
            self.assertEqual(mod.apply_integrations("codex", uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)[0].action, "uninstalled")
            txt_mid = cfg.read_text(encoding="utf-8")
            self.assertNotIn("[tui]", txt_mid)
            self.assertEqual(parse_toml(txt_mid)["other"]["x"], 1)

            # 3. Single-line custom arrays: empty, trailing comma, single quotes, embedded #/], trailing comment
            cases = [
                ('[tui]\nterminal_title = [] # empty\n', ["thread-id"], []),
                ('[tui]\nterminal_title = ["spinner",] # comma\n', ["spinner", "thread-id"], ["spinner"]),
                ("[tui]\nterminal_title = ['a#b', \"c]d\\\"\"] # keep\n", ["a#b", 'c]d"', "thread-id"], ["a#b", 'c]d"']),
            ]
            for raw_in, expected_after, expected_un in cases:
                cfg.write_text(raw_in, encoding="utf-8")
                self.assertEqual(mod.apply_integrations("codex", home_dir=home, cache_dir=cache, which_fn=_no_which)[0].action, "installed")
                after_txt = cfg.read_text(encoding="utf-8")
                self.assertEqual(parse_toml(after_txt)["tui"]["terminal_title"], expected_after)
                self.assertIn("#", after_txt)
                # Idempotent
                self.assertEqual(mod.apply_integrations("codex", home_dir=home, cache_dir=cache, which_fn=_no_which)[0].action, "already_configured")
                # Uninstall removes only thread-id
                self.assertEqual(mod.apply_integrations("codex", uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)[0].action, "uninstalled")
                un_txt = cfg.read_text(encoding="utf-8")
                self.assertEqual(parse_toml(un_txt)["tui"]["terminal_title"], expected_un)
                self.assertIn("#", un_txt)

            # 4. Simple comment-free multiline array -> install appends & default multiline uninstall removes
            cfg.write_text('[tui]\nterminal_title = [\n  "spinner",\n  "project-name"\n]\n', encoding="utf-8")
            self.assertEqual(mod.apply_integrations("codex", home_dir=home, cache_dir=cache, which_fn=_no_which)[0].action, "installed")
            self.assertEqual(
                parse_toml(cfg.read_text(encoding="utf-8"))["tui"]["terminal_title"],
                ["spinner", "project-name", "thread-id"],
            )
            # Custom multiline uninstall fails closed
            self.assertEqual(mod.apply_integrations("codex", uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)[0].action, "error")

            # Default 4-item comment-free multiline -> uninstall succeeds cleanly
            cfg.write_text(
                '[tui]\nterminal_title = [\n  "spinner",\n  "project-name",\n  "thread-title",\n  "thread-id",\n]\n',
                encoding="utf-8",
            )
            self.assertEqual(mod.apply_integrations("codex", uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)[0].action, "uninstalled")
            self.assertEqual(cfg.read_text(encoding="utf-8").strip(), "")

    def test_codex_fail_closed_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            cache = Path(td) / "cache"
            (home / ".codex").mkdir(parents=True)
            cfg = home / ".codex" / "config.toml"

            bad_installs = [
                "[tui\nbroken",
                '[tui]\nterminal_title = "not-array"\n',
                'tui.theme = "dark"\n',  # dotted key without explicit [tui] header -> fail-closed across py3.10-3.14
                'tui = { theme = "dark" }\n',  # inline table without explicit [tui] header -> fail-closed
                '[tui]\nterminal_title = [\n  "spinner", # inline comment\n  "project-name",\n]\n',
                '[tui]\nterminal_title = [["nested"]]\n',
            ]
            for raw in bad_installs:
                cfg.write_text(raw, encoding="utf-8")
                act = mod.apply_integrations("codex", home_dir=home, cache_dir=cache, which_fn=_no_which)[0]
                self.assertEqual(act.action, "error", msg=f"expected error for {raw!r}")
                self.assertEqual(cfg.read_text(encoding="utf-8"), raw)

            # Appending [tui] after dotted tui.* or inline tui = {...} must still fail closed.
            for raw in ('tui.theme = "dark"\n', 'tui = { theme = "dark" }\n'):
                cfg.write_text(raw, encoding="utf-8")
                act = mod.apply_integrations("codex", home_dir=home, cache_dir=cache, which_fn=_no_which)[0]
                self.assertEqual(act.action, "error", msg=f"expected fail-closed error for {raw!r}")
                self.assertEqual(cfg.read_text(encoding="utf-8"), raw)

            # Fail-closed uninstall cases
            bad_uninstalls = [
                "[tui\nbroken",
                'tui.terminal_title = ["thread-id"]\n',  # no [tui] section header
                '[tui]\nterminal_title = [\n  "spinner", # inline comment\n  "project-name",\n  "thread-title",\n  "thread-id",\n]\n',
            ]
            for raw in bad_uninstalls:
                cfg.write_text(raw, encoding="utf-8")
                act = mod.apply_integrations("codex", uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)[0]
                self.assertEqual(act.action, "error", msg=f"expected uninstall error for {raw!r}")
                self.assertEqual(cfg.read_text(encoding="utf-8"), raw)

            # Legacy notify on uninstall returns not_configured with helpful detail
            cfg.write_text('notify = ["agent-voice-input", "session-hook"]\n', encoding="utf-8")
            act_leg = mod.apply_integrations("codex", uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)[0]
            self.assertEqual(act_leg.action, "not_configured")
            self.assertIn("notify", act_leg.detail)

            # Direct parser edge checks
            self.assertIsNone(mod._split_single_line_toml_array("not-array"))
            self.assertIsNone(mod._split_single_line_toml_array('["a"] trailing_junk'))
            self.assertIsNone(mod._split_single_line_toml_array('["a" # comment'))
            self.assertIsNone(mod._find_simple_multiline_end(['terminal_title = ["a"]\n'], 0, 1))
            self.assertIsNone(mod._find_simple_multiline_end(['terminal_title = [\n', '  "a"\n', '] junk\n'], 0, 3))
            self.assertIsNone(mod._find_simple_multiline_end(['terminal_title = [\n', '  "unterminated\n', ']\n'], 0, 3))
            self.assertIsNone(mod._find_simple_multiline_end(['terminal_title = [\n', '  "a"\n'], 0, 2))


class TestSymlinksBackupsAndTargetsAll(unittest.TestCase):
    @unittest.skipIf(
        os.name == "nt",
        "requires POSIX symlinks and mode preservation (WinError 1314 without symlink privilege)",
    )
    def test_dotfiles_symlink_preserved_and_backups_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            cache = root / "cache"
            dotfiles = root / "dotfiles"
            home.mkdir()
            dotfiles.mkdir()

            real_claude = dotfiles / "claude-settings.json"
            real_claude.write_text('{"model": "opus"}\n', encoding="utf-8")
            real_claude.chmod(0o644)
            (home / ".claude").mkdir()
            link_claude = home / ".claude" / "settings.json"
            link_claude.symlink_to(real_claude)

            # Inspect reports symlink & resolved path
            st = {s.cli: s for s in mod.inspect_integrations(home_dir=home, platform="darwin", which_fn=_no_which)}
            self.assertTrue(st["claude"].is_symlink)
            self.assertEqual(st["claude"].resolved_path, str(real_claude.resolve()))
            self.assertIn("->", mod.format_status_text([st["claude"]]))

            # targets="all" touches ONLY installed CLIs (claude dir exists; codex & agy do NOT)
            actions = mod.apply_integrations("all", home_dir=home, cache_dir=cache, which_fn=_no_which)
            by_cli = {a.cli: a for a in actions}
            self.assertEqual(by_cli["claude"].action, "installed")
            self.assertTrue(by_cli["claude"].is_symlink)
            self.assertEqual(by_cli["claude"].resolved_path, str(real_claude.resolve()))
            self.assertEqual(by_cli["codex"].action, "not_installed")
            self.assertEqual(by_cli["agy"].action, "not_installed")
            self.assertFalse((home / ".codex").exists())
            self.assertFalse((home / ".gemini").exists())

            # Symlink is STILL a symlink pointing to real_claude, permissions preserved, dotfiles dir clean
            self.assertTrue(link_claude.is_symlink())
            self.assertEqual(link_claude.resolve(), real_claude.resolve())
            self.assertEqual(stat.S_IMODE(real_claude.stat().st_mode), 0o644)
            self.assertEqual([p.name for p in dotfiles.iterdir()], ["claude-settings.json"])

            # Backup lives under cache/integrate-backups/<stamp>/ with 0700 dir & 0600 file
            bk1 = Path(by_cli["claude"].backup_path)
            self.assertTrue(bk1.is_file())
            self.assertEqual(bk1.read_text(encoding="utf-8"), '{"model": "opus"}\n')
            self.assertEqual(stat.S_IMODE(bk1.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(bk1.parent.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(bk1.parent.parent.stat().st_mode), 0o700)

            # Same-second second backup (uninstall) gets suffixed instead of colliding
            un = mod.apply_integrations("claude", uninstall=True, home_dir=home, cache_dir=cache, which_fn=_no_which)
            self.assertEqual(un[0].action, "uninstalled")
            bk2 = Path(un[0].backup_path)
            self.assertTrue(bk2.is_file())
            self.assertNotEqual(bk1, bk2)
            self.assertTrue(link_claude.is_symlink())

            # Action formatters (text + json)
            txt = mod.format_actions_text(actions, dry_run=False)
            self.assertIn("symlink ->", txt)
            self.assertIn("backup:", txt)
            txt_dry = mod.format_actions_text(actions, dry_run=True)
            self.assertTrue(txt_dry.startswith("[dry-run] "))
            self.assertEqual(len(mod.format_actions_json(actions)), 3)

    def test_dangling_symlink_non_regular_file_and_uid_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            cache = Path(td) / "cache"
            (home / ".claude").mkdir(parents=True)
            (home / ".codex").mkdir(parents=True)
            (home / ".gemini" / "config").mkdir(parents=True)

            # Dangling symlink (POSIX only; Windows requires elevated symlink privilege)
            if os.name != "nt":
                (home / ".claude" / "settings.json").symlink_to(home / "does-not-exist.json")
            # Directory instead of file
            (home / ".codex" / "config.toml").mkdir()
            # Regular file with simulated foreign UID
            agy_file = home / ".gemini" / "config" / "hooks.json"
            agy_file.write_text("{}\n", encoding="utf-8")

            insp = {s.cli: s for s in mod.inspect_integrations(home_dir=home, which_fn=_no_which)}
            if os.name != "nt":
                self.assertIn("dangling symlink", insp["claude"].error)
            self.assertIn("not a regular file", insp["codex"].error)

            if os.name != "nt":
                with mock.patch("os.getuid", return_value=os.getuid() + 1):
                    acts = {
                        a.cli: a
                        for a in mod.apply_integrations("all", home_dir=home, cache_dir=cache, which_fn=_no_which)
                    }
                self.assertEqual(acts["claude"].action, "error")
                self.assertEqual(acts["codex"].action, "error")
                self.assertEqual(acts["agy"].action, "error")
                self.assertIn("uid=", acts["agy"].detail)
            else:
                acts_codex = mod.apply_integrations("codex", home_dir=home, cache_dir=cache, which_fn=_no_which)[0]
                self.assertEqual(acts_codex.action, "error")

            # Atomic write failure cleans temp file and bubbles to action error
            with mock.patch("os.replace", side_effect=OSError("disk full")):
                act_fail = mod.apply_integrations("agy", home_dir=home, cache_dir=cache, which_fn=_no_which)[0]
            self.assertEqual(act_fail.action, "error")
            self.assertIn("disk full", act_fail.detail)
            leftovers = [p for p in agy_file.parent.iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
