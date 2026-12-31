"""Offline unit tests for HUD UI language detection, config overrides, WSL2 & macOS HUD RPC, and bilingual copy."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_ROOT = _REPO_ROOT / "src"
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

from agent_voice_input.config import (  # noqa: E402
    Config,
    ConfigError,
    HotkeyConfig,
    UiConfig,
    VALID_UI_POSITIONS,
    load_config,
    normalize_ui_language,
    normalize_ui_position,
    redact_secrets,
)
from agent_voice_input.hud import (  # noqa: E402
    CENTER_COUNTDOWN_WARN_SEC,
    CENTER_HUD_STATES,
    DEFAULT_ERROR_HUD_DURATION_MS,
    HUD_STATE_DURATIONS_MS,
    center_countdown_warn_sec,
    default_hud_duration_ms,
    format_bg_count_badge,
    format_countdown_hint,
    format_hotkey_label,
    format_hud_text,
    format_max_duration_warn_hud_text,
    format_recording_duration,
    hud_layer_for_state,
    is_center_hud_state,
    is_toast_hud_state,
    is_zh_locale,
    pcm16le_rms_level,
    recording_countdown_warn_sec,
    resolve_ui_language,
)
from agent_voice_input.ffmpeg_recorder import FfmpegWavRecorder  # noqa: E402
from agent_voice_input.platform_macos import (  # noqa: E402
    read_mac_shim_source,
    MacOSPlatform,
    probe_macos_host,
)
from agent_voice_input.platform_wsl import (  # noqa: E402
    ForegroundWindow,
    POWERSHELL_EXE,
    WINDOWS_TERMINALS,
    WslPlatform,
    list_win_shim_sources,
    probe_wsl_host,
    read_win_shim_source,
)


_MOCK_HUD_SHIM = (
    "import json, pathlib, sys\n"
    "ui_cult, log_path = sys.argv[1], pathlib.Path(sys.argv[2])\n"
    "ready = {'event': 'ready'} if ui_cult == '__OMIT__' else {'event': 'ready', 'ui_culture': ui_cult}\n"
    "sys.stdout.write(json.dumps(ready) + '\\n'); sys.stdout.flush()\n"
    "for ln in sys.stdin:\n"
    "    req = json.loads(ln)\n"
    "    if req.get('cmd') == 'quit': break\n"
    "    with log_path.open('a', encoding='utf-8') as f:\n"
    "        f.write(json.dumps(req, ensure_ascii=False) + '\\n')\n"
    "    if int(req.get('seq_id') or 0) > 0:\n"
    "        sys.stdout.write(json.dumps({'type': 'reply', 'reply': req['cmd'], 'seq_id': req['seq_id'], 'ok': True}) + '\\n')\n"
    "        sys.stdout.flush()\n"
)


class HudLanguageConfigAndResolutionTests(unittest.TestCase):
    def test_config_and_env_ui_language_normalization_and_validation(self) -> None:
        self.assertEqual(Config().ui.language, "auto")
        self.assertEqual(normalize_ui_language("auto"), "auto")
        self.assertEqual(normalize_ui_language(" AUTO "), "auto")
        for zh_tag in ("zh", "ZH", "zh-CN", "zh_CN", "zh-TW", "zh-HK", "zh-Hans", "zh_CN.UTF-8"):
            self.assertEqual(normalize_ui_language(zh_tag), "zh", msg=zh_tag)
        for en_tag in ("en", "EN", "en-US", "en_US", "en-GB", "en_US.UTF-8", "en_US.UTF-8@euro"):
            self.assertEqual(normalize_ui_language(en_tag), "en", msg=en_tag)

        for bad_val in ("", "   ", "fr", "ja-JP", "C", "C.UTF-8", "POSIX", "enable", "zhx", "zh-", "en_", True, 123):
            with self.subTest(bad_val=bad_val):
                with self.assertRaises(ConfigError):
                    normalize_ui_language(bad_val)

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cfg_dir = home / ".agent-voice-input"
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "config.toml").write_text('[ui]\nlanguage = "zh-CN"\n', encoding="utf-8")

            # File sets zh-CN -> normalized to 'zh'; ordinary env vars do not override file
            cfg_file, _ = load_config(
                env={"HOME": str(home), "AGENT_VOICE_INPUT_UI_LANGUAGE": "en_US"},
                home_dir=home,
            )
            self.assertEqual(cfg_file.ui.language, "zh")

            # CLI override wins over file
            cfg_cli, _ = load_config(
                env={"HOME": str(home)},
                home_dir=home,
                cli_overrides={"ui.language": "en-GB"},
            )
            self.assertEqual(cfg_cli.ui.language, "en")

            # Invalid language in config.toml or unknown [ui] key raises ConfigError
            (cfg_dir / "config.toml").write_text('[ui]\nlanguage = "fr-FR"\n', encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(env={"HOME": str(home)}, home_dir=home)
            (cfg_dir / "config.toml").write_text('[ui]\nunknown_opt = "en"\n', encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(env={"HOME": str(home)}, home_dir=home)

    def test_config_and_env_ui_position_and_non_secret_redaction(self) -> None:
        self.assertEqual(VALID_UI_POSITIONS, frozenset({"bottom", "top"}))
        self.assertEqual(Config().ui.position, "bottom")
        self.assertEqual(normalize_ui_position(), "bottom")
        self.assertEqual(normalize_ui_position("bottom"), "bottom")
        self.assertEqual(normalize_ui_position(" BOTTOM "), "bottom")
        self.assertEqual(normalize_ui_position("top"), "top")
        self.assertEqual(normalize_ui_position(" Top "), "top")

        for bad_pos in ("", "   ", "center", "middle", "left", "right", "auto", True, 123):
            with self.subTest(bad_pos=bad_pos):
                with self.assertRaises(ValueError):
                    normalize_ui_position(bad_pos)

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cfg_dir = home / ".agent-voice-input"
            cfg_dir.mkdir(parents=True)

            # Default without config file is 'bottom'
            cfg_def, _ = load_config(env={"HOME": str(home)}, home_dir=home)
            self.assertEqual(cfg_def.ui.position, "bottom")

            # TOML sets 'top'; ordinary env vars are ignored
            (cfg_dir / "config.toml").write_text('[ui]\nposition = "TOP"\n', encoding="utf-8")
            cfg_top, _ = load_config(
                env={"HOME": str(home), "AGENT_VOICE_INPUT_UI_POSITION": "bottom"},
                home_dir=home,
            )
            self.assertEqual(cfg_top.ui.position, "top")

            # CLI override beats TOML
            cfg_cli, _ = load_config(
                env={"HOME": str(home)},
                home_dir=home,
                cli_overrides={"ui.position": "bottom"},
            )
            self.assertEqual(cfg_cli.ui.position, "bottom")

            (cfg_dir / "config.toml").write_text('[ui]\nposition = "middle"\n', encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(env={"HOME": str(home)}, home_dir=home)

        # Ensure non-secret env vars never cause redact_secrets to mask 'bottom'/'top'/'true'/'false'
        non_sec_env = {
            "AGENT_VOICE_INPUT_TMUX_HINT": "/tmp/tmux-1000/default,123,0",
            "AGENT_VOICE_INPUT_RUNTIME_DIR": "/tmp/rt",
        }
        sample = "hud position=bottom or top, only_in_terminals=true or false"
        self.assertEqual(redact_secrets(sample, non_sec_env), sample)

    def test_wsl2_windows_ui_culture_not_misled_by_posix_lang(self) -> None:
        # Core trap: WSL2 Ubuntu often has LANG=C.UTF-8 or en_US.UTF-8 even on Chinese Windows desktop!
        wsl_c_env = {"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
        wsl_en_env = {"LANG": "en_US.UTF-8"}
        self.assertEqual(resolve_ui_language("auto", env=wsl_c_env, win_ui_culture="zh-CN"), "zh")
        self.assertEqual(resolve_ui_language("auto", env=wsl_en_env, win_ui_culture="zh-TW"), "zh")
        self.assertEqual(resolve_ui_language("auto", env=wsl_en_env, win_ui_culture="zh-HK"), "zh")
        self.assertEqual(resolve_ui_language("auto", env=wsl_en_env, win_ui_culture="zh-Hans"), "zh")

        # Conversely, English (or non-zh / empty) Windows desktop stays English even if WSL2 LANG is zh_CN.UTF-8
        wsl_zh_env = {"LANG": "zh_CN.UTF-8", "LC_ALL": "zh_CN.UTF-8"}
        self.assertEqual(resolve_ui_language("auto", env=wsl_zh_env, win_ui_culture="en-US"), "en")
        self.assertEqual(resolve_ui_language("auto", env=wsl_zh_env, win_ui_culture="ja-JP"), "en")
        self.assertEqual(resolve_ui_language("auto", env=wsl_zh_env, win_ui_culture=""), "en")

        # Explicit config always wins over Windows UI culture; ordinary *_UI_LANGUAGE env is ignored
        self.assertEqual(resolve_ui_language("en", env=wsl_c_env, win_ui_culture="zh-CN"), "en")
        self.assertEqual(resolve_ui_language("zh-CN", env=wsl_en_env, win_ui_culture="en-US"), "zh")
        self.assertEqual(
            resolve_ui_language(
                "auto",
                env={"LANG": "C.UTF-8", "AGENT_VOICE_INPUT_UI_LANGUAGE": "en_US"},
                win_ui_culture="zh-CN",
            ),
            "zh",
        )

    def test_posix_locale_precedence(self) -> None:
        self.assertTrue(is_zh_locale("zh"))
        self.assertTrue(is_zh_locale("zh_CN.UTF-8"))
        self.assertTrue(is_zh_locale("zh-Hant-HK"))
        self.assertFalse(is_zh_locale("zhx"))
        self.assertFalse(is_zh_locale("C.UTF-8"))

        # LC_ALL > LC_MESSAGES > LANG when win_ui_culture is None
        self.assertEqual(
            resolve_ui_language(
                "auto",
                env={"LC_ALL": "C.UTF-8", "LC_MESSAGES": "zh_CN.UTF-8", "LANG": "zh_CN.UTF-8"},
            ),
            "en",
        )
        self.assertEqual(
            resolve_ui_language(
                "auto",
                env={"LC_ALL": "", "LC_MESSAGES": "zh_TW.UTF-8", "LANG": "en_US.UTF-8"},
            ),
            "zh",
        )
        self.assertEqual(
            resolve_ui_language(
                "auto",
                env={"LC_ALL": "", "LC_MESSAGES": "en_US.UTF-8", "LANG": "zh_CN.UTF-8"},
            ),
            "en",
        )
        self.assertEqual(resolve_ui_language("auto", env={"LANG": "zh_CN.UTF-8"}), "zh")
        self.assertEqual(resolve_ui_language("auto", env={"LANG": "zh_TW.UTF-8"}), "zh")
        self.assertEqual(resolve_ui_language("auto", env={"LANG": "C.UTF-8"}), "en")
        self.assertEqual(resolve_ui_language("auto", env={"LANG": "POSIX"}), "en")
        self.assertEqual(resolve_ui_language("auto", env={"LANG": "en_US.UTF-8"}), "en")
        self.assertEqual(resolve_ui_language("auto", env={}), "en")

    def test_default_hud_duration_ms_contract(self) -> None:
        for persistent in (
            "",
            "   ",
            "idle",
            " IDLE ",
            "hide",
            " HIDE ",
            "hide_toast",
            " HIDE_TOAST ",
            "hide_all",
            " HIDE_ALL ",
            "recording",
            "recognizing",
            "processing",
            "refining",
            "initial_silence",
            " INITIAL_SILENCE ",
        ):
            self.assertEqual(default_hud_duration_ms(persistent), 0, msg=persistent)
        self.assertEqual(HUD_STATE_DURATIONS_MS["done"], 900)
        self.assertEqual(HUD_STATE_DURATIONS_MS["copied"], 5000)
        self.assertEqual(HUD_STATE_DURATIONS_MS["empty"], 2200)
        self.assertEqual(HUD_STATE_DURATIONS_MS["no_mic"], 4000)
        self.assertEqual(HUD_STATE_DURATIONS_MS["mic_unavailable"], 4000)
        self.assertEqual(HUD_STATE_DURATIONS_MS["queue_full"], 3600)
        self.assertEqual(HUD_STATE_DURATIONS_MS["mic_no_stream"], 4500)
        self.assertEqual(HUD_STATE_DURATIONS_MS["mic_permission"], 4500)
        self.assertEqual(HUD_STATE_DURATIONS_MS["mic_disconnected"], 4500)
        self.assertEqual(HUD_STATE_DURATIONS_MS["missing_asr_key"], 4500)
        self.assertEqual(HUD_STATE_DURATIONS_MS["config_drift"], 4500)
        self.assertEqual(HUD_STATE_DURATIONS_MS["wayland_scope_unsupported"], 4500)
        self.assertEqual(HUD_STATE_DURATIONS_MS["capture_failed"], 4000)
        self.assertEqual(HUD_STATE_DURATIONS_MS["max_duration"], 5000)
        self.assertEqual(HUD_STATE_DURATIONS_MS["audio_recovered"], 2400)
        self.assertEqual(HUD_STATE_DURATIONS_MS["paste_failed"], 15000)
        self.assertEqual(HUD_STATE_DURATIONS_MS["error"], 15000)
        self.assertEqual(HUD_STATE_DURATIONS_MS["error_retry"], 15000)
        self.assertEqual(HUD_STATE_DURATIONS_MS["asr_empty"], 15000)
        self.assertEqual(HUD_STATE_DURATIONS_MS["asr_empty_retry"], 15000)
        self.assertEqual(HUD_STATE_DURATIONS_MS["paste_failed_retry"], 15000)
        self.assertEqual(HUD_STATE_DURATIONS_MS["partial_asr"], 15000)
        self.assertEqual(HUD_STATE_DURATIONS_MS["partial_asr_unsaved"], 15000)
        self.assertEqual(HUD_STATE_DURATIONS_MS["partial_asr_copied"], 15000)
        self.assertEqual(HUD_STATE_DURATIONS_MS["partial_asr_copied_unsaved"], 15000)
        self.assertEqual(DEFAULT_ERROR_HUD_DURATION_MS, 2600)
        self.assertEqual(default_hud_duration_ms("done"), 900)
        self.assertEqual(default_hud_duration_ms(" DONE "), 900)
        self.assertEqual(default_hud_duration_ms("copied"), 5000)
        self.assertEqual(default_hud_duration_ms("empty"), 2200)
        self.assertEqual(default_hud_duration_ms("no_mic"), 4000)
        self.assertEqual(default_hud_duration_ms("mic_unavailable"), 4000)
        self.assertEqual(default_hud_duration_ms("queue_full"), 3600)
        self.assertEqual(default_hud_duration_ms("mic_no_stream"), 4500)
        self.assertEqual(default_hud_duration_ms("mic_permission"), 4500)
        self.assertEqual(default_hud_duration_ms("mic_disconnected"), 4500)
        self.assertEqual(default_hud_duration_ms("missing_asr_key"), 4500)
        self.assertEqual(default_hud_duration_ms("config_drift"), 4500)
        self.assertEqual(default_hud_duration_ms("wayland_scope_unsupported"), 4500)
        self.assertEqual(default_hud_duration_ms("capture_failed"), 4000)
        self.assertEqual(default_hud_duration_ms("max_duration"), 5000)
        self.assertEqual(default_hud_duration_ms("audio_recovered"), 2400)
        self.assertEqual(default_hud_duration_ms("paste_failed"), 15000)
        self.assertEqual(default_hud_duration_ms("error"), 15000)
        self.assertEqual(default_hud_duration_ms("asr_timeout"), 2600)

    @unittest.skipIf(os.name == "nt", "POSIX-only: WslPlatform HUD RPC")
    def test_wsl_platform_hud_production_rpc_and_probe_never_launch_real_powershell(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)

            def _run_hud_scenario(
                *,
                cfg: Config,
                env: dict[str, str],
                ready_ui_culture: str,
                calls: list[tuple[str, str, int]],
            ) -> list[dict]:
                log_path = tmp_dir / f"rpc-{ready_ui_culture}-{len(list(tmp_dir.iterdir()))}.jsonl"
                plat = WslPlatform(
                    cfg,
                    env=env,
                    shim_cmd_factory=lambda: [
                        sys.executable,
                        "-u",
                        "-c",
                        _MOCK_HUD_SHIM,
                        ready_ui_culture,
                        str(log_path),
                    ],
                )
                try:
                    plat.start_event_listener(lambda _e: None)
                    for state, custom_text, dur_ms in calls:
                        plat.hud(state, text=custom_text, duration_ms=dur_ms)
                finally:
                    plat.close()
                if not log_path.exists():
                    return []
                return [
                    json.loads(ln)
                    for ln in log_path.read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]

            # 1. Chinese Windows desktop (ready ui_culture='zh-CN') + distracting Linux LANG=C.UTF-8 / en_US.UTF-8
            zh_cmds = _run_hud_scenario(
                cfg=Config(),
                env={"LANG": "C.UTF-8", "LC_ALL": "en_US.UTF-8"},
                ready_ui_culture="zh-CN",
                calls=[
                    ("recording", "", 0),
                    ("recognizing", "", 0),
                    ("refining", "", 0),
                    ("done", "", 0),
                    ("copied", "", 0),
                    ("empty", "", 0),
                    ("error", "", 0),
                    ("hide", "", 0),
                    ("recording", "Custom HUD", 0),
                    ("copied", "", 1500),
                ],
            )
            self.assertEqual(
                [(c["state"], c.get("text")) for c in zh_cmds],
                [
                    ("recording", "● 录音中… (按右 Ctrl 结束)"),
                    ("recognizing", "◐ 语音识别…"),
                    ("refining", "◈ 整理精修…"),
                    ("done", "✓ 已填入"),
                    ("copied", "✓ 已复制(窗口已切换)"),
                    ("empty", "○ 未检测到语音"),
                    ("error", "✕ 识别失败"),
                    ("hide", None),
                    ("recording", "Custom HUD"),
                    ("copied", "✓ 已复制(窗口已切换)"),
                ],
            )
            self.assertEqual(
                [c.get("duration_ms") for c in zh_cmds],
                [None, None, None, 900, 5000, 2200, 15000, None, None, 1500],
            )
            self.assertEqual(
                [c.get("position") for c in zh_cmds],
                ["bottom", "bottom", "bottom", "bottom", "bottom", "bottom", "center", None, "bottom", "bottom"],
            )

            # 2. English Windows desktop (ready ui_culture='en-US') + distracting Linux LANG=zh_CN.UTF-8 + PTT RAlt
            en_cmds = _run_hud_scenario(
                cfg=Config(hotkey=HotkeyConfig(key="RAlt", trigger_mode="ptt")),
                env={"LANG": "zh_CN.UTF-8", "LC_ALL": "zh_CN.UTF-8"},
                ready_ui_culture="en-US",
                calls=[
                    ("recording", "", 0),
                    ("recognizing", "", 0),
                    ("refining", "", 0),
                    ("done", "", 0),
                    ("copied", "", 0),
                    ("empty", "", 0),
                    ("error", "", 0),
                ],
            )
            self.assertEqual(
                [(c["state"], c.get("text")) for c in en_cmds],
                [
                    ("recording", "● Listening… (release Right Alt to end)"),
                    ("recognizing", "◐ Transcribing…"),
                    ("refining", "◈ Refining…"),
                    ("done", "✓ Inserted"),
                    ("copied", "✓ Copied (window switched)"),
                    ("empty", "○ No speech detected"),
                    ("error", "✕ Transcription failed"),
                ],
            )
            self.assertEqual(
                [c.get("duration_ms") for c in en_cmds],
                [None, None, None, 900, 5000, 2200, 15000],
            )

            # 3. Omitted ui_culture in ready event still passes empty string (never falls back to WSL Linux LANG=zh_CN.UTF-8)
            omit_cmds = _run_hud_scenario(
                cfg=Config(),
                env={"LANG": "zh_CN.UTF-8", "LC_ALL": "zh_CN.UTF-8"},
                ready_ui_culture="__OMIT__",
                calls=[("recording", "", 0)],
            )
            self.assertEqual(omit_cmds[0].get("text"), "● Listening… (press Right Ctrl to end)")

            # 4. Explicit config / env overrides ready ui_culture in real WslPlatform.hud RPC
            override_en_cmds = _run_hud_scenario(
                cfg=Config(ui=UiConfig(language="en")),
                env={"LANG": "zh_CN.UTF-8"},
                ready_ui_culture="zh-CN",
                calls=[("recording", "", 0)],
            )
            self.assertEqual(override_en_cmds[0].get("text"), "● Listening… (press Right Ctrl to end)")

            override_zh_cmds = _run_hud_scenario(
                cfg=Config(ui=UiConfig(language="zh", position="top")),
                env={"LANG": "C.UTF-8"},
                ready_ui_culture="en-US",
                calls=[("recording", "", 0), ("hide", "", 0)],
            )
            self.assertEqual(override_zh_cmds[0].get("text"), "● 录音中… (按右 Ctrl 结束)")
            self.assertEqual(override_zh_cmds[0].get("position"), "top")
            self.assertIsNone(override_zh_cmds[1].get("position"))

        # 5. probe_wsl_host resolves ui_lang from probe JSON ui_culture without launching real PowerShell
        def _fake_isfile(p: str | os.PathLike[str]) -> bool:
            return str(p) == POWERSHELL_EXE

        def _fake_run(cmd: list[str], **kwargs):
            if cmd[0] == POWERSHELL_EXE:
                out = json.dumps(
                    {
                        "ok": True,
                        "ps_version": "5.1.22621.1",
                        "wave_in_devs": 1,
                        "hwnd": 42,
                        "process": "WindowsTerminal",
                        "title": "codex",
                        "ui_culture": "zh-CN",
                    }
                )
                return subprocess.CompletedProcess(cmd, 0, stdout=out + "\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="RDPSource\n", stderr="")

        with (
            mock.patch("agent_voice_input.platform_wsl.os.path.isfile", side_effect=_fake_isfile),
            mock.patch("agent_voice_input.platform_wsl.to_windows_path", return_value=r"C:\mock\win_shim.ps1"),
            mock.patch("agent_voice_input.platform_wsl.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
            mock.patch("agent_voice_input.platform_wsl.subprocess.run", side_effect=_fake_run),
        ):
            info = probe_wsl_host(Config(), env={"LANG": "C.UTF-8", "LC_ALL": "en_US.UTF-8"})
        self.assertTrue(info["powershell_ok"])
        self.assertEqual(info["ui_culture"], "zh-CN")
        self.assertEqual(info["ui_lang"], "zh")

    @unittest.skipIf(os.name == "nt", "POSIX-only: MacOSPlatform HUD RPC")
    def test_macos_platform_hud_bilingual_rpc_and_posix_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cache_dir = tmp_dir / "cache"

            def _run_mac_hud_scenario(
                *,
                cfg: Config,
                env: dict[str, str],
                ready_ui_culture: str,
                calls: list[tuple[str, str, int]],
            ) -> list[dict]:
                log_path = tmp_dir / f"mac-rpc-{ready_ui_culture}-{len(list(tmp_dir.iterdir()))}.jsonl"
                plat = MacOSPlatform(
                    cfg,
                    env={"HOME": str(tmp_dir), **env},
                    cache_dir=cache_dir,
                    shim_cmd_factory=lambda: [
                        sys.executable,
                        "-u",
                        "-c",
                        _MOCK_HUD_SHIM,
                        ready_ui_culture,
                        str(log_path),
                    ],
                )
                try:
                    plat.start_event_listener(lambda _e: None)
                    for state, custom_text, dur_ms in calls:
                        plat.hud(state, text=custom_text, duration_ms=dur_ms)
                finally:
                    plat.close()
                if not log_path.exists():
                    return []
                return [
                    json.loads(ln)
                    for ln in log_path.read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]

            # 1. Chinese macOS desktop (ui_culture='zh-Hans-CN') with ROption on POSIX LANG=C.UTF-8
            mac_zh = _run_mac_hud_scenario(
                cfg=Config(hotkey=HotkeyConfig(key="ROption", trigger_mode="tap_toggle")),
                env={"LANG": "C.UTF-8"},
                ready_ui_culture="zh-Hans-CN",
                calls=[
                    ("recording", "", 0),
                    ("recognizing", "", 0),
                    ("refining", "", 0),
                    ("done", "", 0),
                    ("copied", "", 0),
                    ("empty", "", 0),
                    ("error", "", 0),
                    ("error", "", 1500),
                    ("hide", "", 0),
                ],
            )
            self.assertEqual(
                [(c["state"], c.get("text")) for c in mac_zh],
                [
                    ("recording", "● 录音中… (按右 Option 结束)"),
                    ("recognizing", "◐ 语音识别…"),
                    ("refining", "◈ 整理精修…"),
                    ("done", "✓ 已填入"),
                    ("copied", "✓ 已复制(窗口已切换)"),
                    ("empty", "○ 未检测到语音"),
                    ("error", "✕ 识别失败"),
                    ("error", "✕ 识别失败"),
                    ("hide", None),
                ],
            )
            self.assertEqual(
                [c.get("duration_ms") for c in mac_zh],
                [None, None, None, 900, 5000, 2200, 15000, 1500, None],
            )
            self.assertEqual(
                [c.get("position") for c in mac_zh],
                ["bottom", "bottom", "bottom", "bottom", "bottom", "bottom", "center", "center", None],
            )

            # 2. English macOS desktop (ui_culture='en-US') with RCommand PTT despite LANG=zh_CN.UTF-8
            mac_en = _run_mac_hud_scenario(
                cfg=Config(hotkey=HotkeyConfig(key="RCommand", trigger_mode="ptt")),
                env={"LANG": "zh_CN.UTF-8"},
                ready_ui_culture="en-US",
                calls=[("recording", "", 0), ("refining", "", 0), ("copied", "", 0)],
            )
            self.assertEqual(
                [(c["state"], c.get("text")) for c in mac_en],
                [
                    ("recording", "● Listening… (release Right Cmd to end)"),
                    ("refining", "◈ Refining…"),
                    ("copied", "✓ Copied (window switched)"),
                ],
            )
            self.assertEqual([c.get("duration_ms") for c in mac_en], [None, None, 5000])

            # 3. Omitted ui_culture on MacOSPlatform falls back to POSIX LANG (win_ui_culture=None)
            mac_posix_zh = _run_mac_hud_scenario(
                cfg=Config(hotkey=HotkeyConfig(key="Fn", trigger_mode="tap_toggle")),
                env={"LANG": "zh_CN.UTF-8"},
                ready_ui_culture="__OMIT__",
                calls=[("recording", "", 0)],
            )
            self.assertEqual(mac_posix_zh[0].get("text"), "● 录音中… (按 Fn 结束)")

            # 4. Explicit config override wins over mac_shim ui_culture and forwards position='top'
            mac_override = _run_mac_hud_scenario(
                cfg=Config(hotkey=HotkeyConfig(key="ROption"), ui=UiConfig(language="en", position="top")),
                env={"LANG": "zh_CN.UTF-8"},
                ready_ui_culture="zh-Hans-CN",
                calls=[("recording", "", 0), ("hide", "", 0)],
            )
            self.assertEqual(mac_override[0].get("text"), "● Listening… (press Right Option to end)")
            self.assertEqual(mac_override[0].get("position"), "top")
            self.assertIsNone(mac_override[1].get("position"))

            # 5. probe_macos_host parses self-check ui_culture and resolves ui_lang
            fake_bin = tmp_dir / "fake_mac_shim"
            fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_bin.chmod(0o700)

            def _fake_mac_run(cmd: list[str], **kwargs):
                if cmd[-1] == "--self-check":
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps({"ok": True, "mode": "self-check", "ui_culture": "zh-Hans-CN"}) + "\n",
                        stderr="",
                    )
                return subprocess.CompletedProcess(cmd, 0, stdout="AVFoundation audio devices:\n[0] Mic\n", stderr="")

            with (
                mock.patch("agent_voice_input.platform_macos.resolve_ffmpeg_bin", return_value="/opt/homebrew/bin/ffmpeg"),
                mock.patch("agent_voice_input.platform_macos.resolve_swiftc_bin", return_value="/usr/bin/swiftc"),
                mock.patch("agent_voice_input.platform_macos.compile_mac_shim", return_value=(fake_bin, "")),
                mock.patch("agent_voice_input.platform_macos.subprocess.run", side_effect=_fake_mac_run),
                mock.patch.object(MacOSPlatform, "get_foreground_window", return_value=ForegroundWindow(0, "Ghostty", "zsh")),
            ):
                minfo = probe_macos_host(Config(), env={"HOME": str(tmp_dir), "PATH": "/usr/bin", "LANG": "C.UTF-8"}, cache_dir=cache_dir)
            self.assertTrue(minfo["mac_shim_ok"])
            self.assertEqual(minfo["ui_culture"], "zh-Hans-CN")
            self.assertEqual(minfo["ui_lang"], "zh")

    def test_bilingual_hud_copy_hotkey_labels_and_trigger_modes(self) -> None:
        expected_labels = [
            ("RControl", "右 Ctrl", "Right Ctrl"),
            ("rctrl", "右 Ctrl", "Right Ctrl"),
            ("rightcontrol", "右 Ctrl", "Right Ctrl"),
            ("LControl", "左 Ctrl", "Left Ctrl"),
            ("RAlt", "右 Alt", "Right Alt"),
            ("rmenu", "右 Alt", "Right Alt"),
            ("LAlt", "左 Alt", "Left Alt"),
            ("lmenu", "左 Alt", "Left Alt"),
            ("ROption", "右 Option", "Right Option"),
            ("rightoption", "右 Option", "Right Option"),
            ("LOption", "左 Option", "Left Option"),
            ("leftoption", "左 Option", "Left Option"),
            ("Option", "Option", "Option"),
            ("RCommand", "右 Cmd", "Right Cmd"),
            ("rcmd", "右 Cmd", "Right Cmd"),
            ("rightcommand", "右 Cmd", "Right Cmd"),
            ("LCommand", "左 Cmd", "Left Cmd"),
            ("lcmd", "左 Cmd", "Left Cmd"),
            ("Command", "Cmd", "Cmd"),
            ("cmd", "Cmd", "Cmd"),
            ("Fn", "Fn", "Fn"),
            ("function", "Fn", "Fn"),
            ("Globe", "Globe", "Globe"),
            ("RShift", "右 Shift", "Right Shift"),
            ("LShift", "左 Shift", "Left Shift"),
            ("CapsLock", "CapsLock", "CapsLock"),
            ("f8", "F8", "F8"),
            ("0xa3", "0xA3", "0xA3"),
        ]
        for raw, zh_lbl, en_lbl in expected_labels:
            self.assertEqual(format_hotkey_label(raw, "zh"), zh_lbl)
            self.assertEqual(format_hotkey_label(raw, "en"), en_lbl)

        for st in ("", "idle", "hide", "hide_toast", "hide_all", " HIDE_TOAST ", " HIDE_ALL "):
            self.assertEqual(format_hud_text(st, "zh"), "")
            self.assertEqual(format_hud_text(st, "en"), "")

        self.assertEqual(
            format_hud_text("recording", "zh", hotkey="RControl", trigger_mode="tap_toggle"),
            "● 录音中… (按右 Ctrl 结束)",
        )
        self.assertEqual(
            format_hud_text("recording", "zh", hotkey="RControl", trigger_mode="ptt"),
            "● 录音中… (松开右 Ctrl 结束)",
        )
        self.assertEqual(
            format_hud_text("recording", "zh", hotkey="ROption", trigger_mode="tap_toggle"),
            "● 录音中… (按右 Option 结束)",
        )
        self.assertEqual(
            format_hud_text("recording", "zh", hotkey="RCommand", trigger_mode="ptt"),
            "● 录音中… (松开右 Cmd 结束)",
        )
        self.assertEqual(
            format_hud_text("recording", "zh", hotkey="CapsLock", trigger_mode="tap_toggle"),
            "● 录音中… (按 CapsLock 结束)",
        )
        self.assertEqual(
            format_hud_text("recording", "zh", hotkey="F8", trigger_mode="ptt"),
            "● 录音中… (松开 F8 结束)",
        )
        self.assertEqual(
            format_hud_text("recording", "en", hotkey="RControl", trigger_mode="tap_toggle"),
            "● Listening… (press Right Ctrl to end)",
        )
        self.assertEqual(
            format_hud_text("recording", "en", hotkey="RControl", trigger_mode="ptt"),
            "● Listening… (release Right Ctrl to end)",
        )
        self.assertEqual(
            format_hud_text("recording", "en", hotkey="ROption", trigger_mode="tap_toggle"),
            "● Listening… (press Right Option to end)",
        )
        self.assertEqual(
            format_hud_text("recording", "en", hotkey="RCommand", trigger_mode="ptt"),
            "● Listening… (release Right Cmd to end)",
        )
        self.assertEqual(
            format_hud_text("recording", "en", hotkey="RAlt", trigger_mode="tap_toggle"),
            "● Listening… (press Right Alt to end)",
        )
        self.assertEqual(
            format_hud_text("recording", "en", hotkey="CapsLock", trigger_mode="ptt"),
            "● Listening… (release CapsLock to end)",
        )
        # Linux custom shortcut labels & empty hotkey (never falls back to RControl / 右 Ctrl)
        self.assertEqual(
            format_hud_text("recording", "zh", hotkey="F9", trigger_mode="tap_toggle"),
            "● 录音中… (按 F9 结束)",
        )
        self.assertEqual(
            format_hud_text("recording", "en", hotkey="F9", trigger_mode="tap_toggle"),
            "● Listening… (press F9 to end)",
        )
        self.assertEqual(
            format_hud_text("recording", "zh", hotkey="Super+Z", trigger_mode="tap_toggle"),
            "● 录音中… (按 Super+Z 结束)",
        )
        self.assertEqual(
            format_hud_text("recording", "en", hotkey="Super+Z", trigger_mode="tap_toggle"),
            "● Listening… (press Super+Z to end)",
        )
        self.assertEqual(
            format_hud_text("recording", "zh", hotkey="Alt+V", trigger_mode="tap_toggle"),
            "● 录音中… (按 Alt+V 结束)",
        )
        self.assertEqual(
            format_hud_text("recording", "en", hotkey="Alt+V", trigger_mode="tap_toggle"),
            "● Listening… (press Alt+V to end)",
        )
        self.assertEqual(
            format_hud_text("recording", "zh", hotkey="", trigger_mode="tap_toggle"),
            "● 录音中… (再按快捷键结束)",
        )
        self.assertEqual(
            format_hud_text("recording", "en", hotkey="", trigger_mode="tap_toggle"),
            "● Listening… (press hotkey to end)",
        )
        self.assertEqual(
            format_hud_text("recording", "zh", hotkey="   ", trigger_mode="ptt"),
            "● 录音中… (松开快捷键结束)",
        )
        self.assertEqual(
            format_hud_text("recording", "en", hotkey="", trigger_mode="ptt"),
            "● Listening… (release hotkey to end)",
        )
        self.assertEqual(format_bg_count_badge(-1), "")
        self.assertEqual(format_bg_count_badge(0), "")
        self.assertEqual(format_bg_count_badge(1), "+1")
        self.assertEqual(format_bg_count_badge(2), "+2")

        pairs = [
            ("recognizing", "◐ 语音识别…", "◐ Transcribing…"),
            ("processing", "◐ 语音识别…", "◐ Transcribing…"),
            ("refining", "◈ 整理精修…", "◈ Refining…"),
            ("done", "✓ 已填入", "✓ Inserted"),
            ("copied", "✓ 已复制(窗口已切换)", "✓ Copied (window switched)"),
            ("empty", "○ 未检测到语音", "○ No speech detected"),
            ("no_mic", "✕ 无可用麦克风", "✕ No microphone found"),
            ("mic_unavailable", "! 麦克风暂忙，请再试一次", "! Microphone busy, try again"),
            ("initial_silence", "! 尚未检测到声音，请确认麦克风", "! No speech detected yet — check mic"),
            ("mic_no_stream", "! 麦克风无音频流，请检查耳机/设备", "! No mic audio stream, check headset"),
            ("mic_permission", "✕ 麦克风权限未开启", "✕ Microphone access denied"),
            ("mic_disconnected", "✕ 麦克风已断开", "✕ Microphone disconnected"),
            ("audio_recovered", "! 麦克风短暂中断，已自动恢复", "! Mic briefly interrupted, resumed"),
            ("paste_failed", "✕ 填入失败", "✕ Failed to insert text"),
            ("error", "✕ 识别失败", "✕ Transcription failed"),
        ]
        for state, zh_txt, en_txt in pairs:
            self.assertEqual(format_hud_text(state, "zh"), zh_txt)
            self.assertEqual(format_hud_text(state, "en"), en_txt)

    @unittest.skipIf(os.name == "nt", "POSIX-only: WslPlatform and MacOSPlatform HUD layer routing")
    def test_hud_layer_routing_and_dual_capsule_rpc_contract(self) -> None:
        for ctrl_st in ("", "   ", "idle", "hide", "hide_toast", "hide_all", " HIDE_TOAST ", " HIDE_ALL "):
            self.assertEqual(hud_layer_for_state(ctrl_st), "control", msg=ctrl_st)
            self.assertFalse(is_toast_hud_state(ctrl_st), msg=ctrl_st)
        for main_st in ("recording", " RECORDING ", "recognizing", "processing", "refining", "done", "copied"):
            self.assertEqual(hud_layer_for_state(main_st), "main", msg=main_st)
            self.assertFalse(is_toast_hud_state(main_st), msg=main_st)
        for toast_st in (
            "empty",
            "no_mic",
            "mic_unavailable",
            "initial_silence",
            "mic_no_stream",
            "mic_permission",
            "mic_disconnected",
            "audio_recovered",
            "paste_failed",
            "error",
            "asr_timeout",
        ):
            self.assertEqual(hud_layer_for_state(toast_st), "toast", msg=toast_st)
            self.assertTrue(is_toast_hud_state(toast_st), msg=toast_st)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            wsl_log = tmp_dir / "wsl-dual-hud.jsonl"
            mac_log = tmp_dir / "mac-dual-hud.jsonl"

            wplat = WslPlatform(
                Config(),
                env={"LANG": "C.UTF-8"},
                shim_cmd_factory=lambda: [
                    sys.executable,
                    "-u",
                    "-c",
                    _MOCK_HUD_SHIM,
                    "zh-CN",
                    str(wsl_log),
                ],
            )
            mplat = MacOSPlatform(
                Config(),
                env={"HOME": str(tmp_dir), "LANG": "C.UTF-8"},
                cache_dir=tmp_dir / "cache",
                shim_cmd_factory=lambda: [
                    sys.executable,
                    "-u",
                    "-c",
                    _MOCK_HUD_SHIM,
                    "en-US",
                    str(mac_log),
                ],
            )
            try:
                wplat.start_event_listener(lambda _e: None)
                mplat.start_event_listener(lambda _e: None)
                for plat in (wplat, mplat):
                    plat.hud("recording")
                    plat.hud("recording", clear_toast=False, bg_count=2)
                    plat.hud("initial_silence", clear_main=False)
                    plat.hud("audio_recovered", clear_main=False)
                    plat.hud("recognizing")
                    plat.hud("mic_disconnected", duration_ms=3200, clear_main=False)
                    plat.hud("refining", clear_toast=True)
                    plat.hud("mic_unavailable", clear_main=True)
                    plat.hud("mic_permission", clear_main=True)
                    plat.hud("paste_failed", clear_main=True)
                    plat.hud("hide_toast")
                    plat.hud("hide", clear_toast=True)
                    plat.hud("hide_all")
            finally:
                wplat.close()
                mplat.close()

            wsl_reqs = [json.loads(ln) for ln in wsl_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            mac_reqs = [json.loads(ln) for ln in mac_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(wsl_reqs), 13)
            self.assertEqual(len(mac_reqs), 13)

            for reqs, is_zh in ((wsl_reqs, True), (mac_reqs, False)):
                # 0: recording defaults to layer='main', clear_toast=True, omits bg_count when 0
                self.assertEqual(reqs[0]["layer"], "main")
                self.assertIs(reqs[0]["clear_toast"], True)
                self.assertNotIn("clear_main", reqs[0])
                self.assertNotIn("bg_count", reqs[0])

                # 1: recording with explicit clear_toast=False & bg_count=2 forwards both
                self.assertEqual(reqs[1]["layer"], "main")
                self.assertIs(reqs[1]["clear_toast"], False)
                self.assertEqual(reqs[1]["bg_count"], 2)

                # 2: initial_silence routes to persistent layer='toast' (omits duration_ms)
                self.assertEqual(reqs[2]["state"], "initial_silence")
                self.assertEqual(reqs[2]["layer"], "toast")
                self.assertIs(reqs[2]["clear_main"], False)
                self.assertNotIn("duration_ms", reqs[2])
                self.assertEqual(
                    reqs[2]["text"],
                    "! 尚未检测到声音，请确认麦克风" if is_zh else "! No speech detected yet — check mic",
                )

                # 3: audio_recovered routes to layer='toast' with clear_main=False & duration_ms=2400
                self.assertEqual(reqs[3]["layer"], "toast")
                self.assertIs(reqs[3]["clear_main"], False)
                self.assertEqual(reqs[3]["duration_ms"], 2400)
                self.assertEqual(
                    reqs[3]["text"],
                    "! 麦克风短暂中断，已自动恢复" if is_zh else "! Mic briefly interrupted, resumed",
                )

                # 4: recognizing routes to layer='main' without touching toast
                self.assertEqual(reqs[4]["layer"], "main")
                self.assertNotIn("clear_toast", reqs[4])
                self.assertNotIn("clear_main", reqs[4])

                # 5: mic_disconnected during salvage keeps main capsule (clear_main=False)
                self.assertEqual(reqs[5]["layer"], "toast")
                self.assertIs(reqs[5]["clear_main"], False)
                self.assertEqual(reqs[5]["duration_ms"], 3200)

                # 6: refining with explicit clear_toast=True
                self.assertEqual(reqs[6]["layer"], "main")
                self.assertIs(reqs[6]["clear_toast"], True)

                # 7, 8, 9: mic_unavailable / mic_permission / paste_failed toast states with clear_main=True
                self.assertEqual(reqs[7]["layer"], "toast")
                self.assertEqual(reqs[7]["position"], "center")
                self.assertIs(reqs[7]["clear_main"], True)
                self.assertEqual(reqs[7]["duration_ms"], 4000)
                self.assertEqual(
                    reqs[7]["text"],
                    "! 麦克风暂忙，请再试一次" if is_zh else "! Microphone busy, try again",
                )

                self.assertEqual(reqs[8]["layer"], "toast")
                self.assertEqual(reqs[8]["position"], "center")
                self.assertIs(reqs[8]["clear_main"], True)
                self.assertEqual(reqs[8]["duration_ms"], 4500)
                self.assertEqual(
                    reqs[8]["text"],
                    "✕ 麦克风权限未开启" if is_zh else "✕ Microphone access denied",
                )

                self.assertEqual(reqs[9]["layer"], "toast")
                self.assertEqual(reqs[9]["position"], "center")
                self.assertIs(reqs[9]["clear_main"], True)
                self.assertEqual(reqs[9]["duration_ms"], 15000)
                self.assertEqual(
                    reqs[9]["text"],
                    "✕ 填入失败" if is_zh else "✕ Failed to insert text",
                )

                # 10, 11, 12: control states omit layer/position/text/duration_ms and forward clear_toast when set
                for idx, expected_st in ((10, "hide_toast"), (11, "hide"), (12, "hide_all")):
                    self.assertEqual(reqs[idx]["state"], expected_st)
                    self.assertNotIn("layer", reqs[idx])
                    self.assertNotIn("position", reqs[idx])
                    self.assertNotIn("text", reqs[idx])
                    self.assertNotIn("duration_ms", reqs[idx])
                self.assertNotIn("clear_toast", reqs[10])
                self.assertIs(reqs[11]["clear_toast"], True)
                self.assertNotIn("clear_toast", reqs[12])

    def test_win_shim_ascii_ui_culture_and_layout_contract(self) -> None:
        import re

        for src_path in list_win_shim_sources():
            raw = src_path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{src_path.name} must not have UTF-8 BOM")
            self.assertTrue(all(b < 128 for b in raw), f"{src_path.name} must stay pure 7-bit ASCII")
        shim = read_win_shim_source()
        self.assertTrue(shim.isascii(), "win_shim sources must stay pure 7-bit ASCII using C# \\uXXXX escapes")
        self.assertNotIn("$UiLanguage", shim)
        self.assertIn("GetHostUiCulture()", shim)
        self.assertIn("CultureInfo.CurrentUICulture", shim)
        self.assertIn("CultureInfo.InstalledUICulture", shim)
        self.assertGreaterEqual(shim.count("ui_culture = [VoiceWinShim]::GetHostUiCulture()"), 2)
        self.assertIn("[VoiceWinShim]::EnableDpiAwareness()", shim)
        self.assertIn("SetProcessDpiAwarenessContext", shim)
        self.assertIn("GetDpiForMonitor", shim)
        self.assertIn("GetTargetDpi", shim)
        self.assertIn('"Segoe UI"', shim)
        self.assertIn('"Microsoft YaHei UI"', shim)
        self.assertIn("_ownsFont", shim)
        self.assertIn("GraphicsUnit.Pixel", shim)
        self.assertIn("FontStyle.Regular", shim)
        self.assertIn("TextFormatFlags.SingleLine | TextFormatFlags.NoPrefix", shim)
        self.assertIn("TextFormatFlags.EndEllipsis", shim)
        self.assertIn("SplitHudSegments", shim)
        # Per-Monitor DPI V2 layered anti-aliased capsule + compact 4pt bottom positioning
        self.assertIn("using System.Drawing.Drawing2D;", shim)
        self.assertIn("using System.Drawing.Imaging;", shim)
        self.assertIn("UpdateLayeredWindow(", shim)
        self.assertIn("PixelFormat.Format32bppPArgb", shim)
        self.assertIn("0x00080000", shim)
        self.assertNotIn("CreateRoundRectRgn(", shim)
        self.assertIn("wa.Width - ScalePx(24)", shim)
        self.assertIn("wa.Bottom - h - ScalePx(8)", shim)
        self.assertIn("wa.Top + ScalePx(36)", shim)
        self.assertIn("ScalePx(34)", shim)
        self.assertIn("ScalePx(14)", shim)
        self.assertIn("ScalePx(15)", shim)
        self.assertIn("ScalePx(11)", shim)
        self.assertIn("ScalePx(9)", shim)
        self.assertIn("ScalePx(6)", shim)
        self.assertIn("textDy", shim)
        self.assertIn("StripOuterParens(", shim)
        self.assertIn("DrawStatusIcon(", shim)
        self.assertIn("RecordingCountdownWarnSec(", shim)
        self.assertIn("FormatCountdownHint(", shim)
        self.assertIn("SmoothingMode.AntiAlias", shim)
        self.assertIn("PixelOffsetMode.HighQuality", shim)
        self.assertIn("new GraphicsPath()", shim)
        self.assertIn("path.AddArc(", shim)
        self.assertNotIn("DrawRectangle(", shim)
        self.assertIn("[string]$cmdObj.position", shim)
        self.assertIn('st == "no_mic"', shim)
        self.assertIn('st == "mic_unavailable"', shim)
        self.assertIn('st == "initial_silence"', shim)
        self.assertIn('st == "mic_no_stream"', shim)
        self.assertIn('st == "mic_permission"', shim)
        self.assertIn('st == "mic_disconnected"', shim)
        self.assertIn('st == "audio_recovered"', shim)
        self.assertIn('st == "paste_failed"', shim)
        self.assertIn('st == "cancelled"', shim)
        self.assertIn('"hold_cancel"', shim)
        self.assertIn('$op -eq "key_state"', shim)
        from agent_voice_input.hud import (
            CANCELLABLE_HUD_STATES,
            HOLD_CANCEL_HINT_COPY,
            format_hold_cancel_hint,
        )
        self.assertEqual(CANCELLABLE_HUD_STATES, frozenset({"recording", "recognizing", "processing", "refining"}))
        self.assertEqual(format_hold_cancel_hint("zh"), HOLD_CANCEL_HINT_COPY[0])
        self.assertEqual(format_hold_cancel_hint("en"), HOLD_CANCEL_HINT_COPY[1])
        self.assertEqual(format_hold_cancel_hint("zh"), "继续按住取消…")
        self.assertEqual(format_hold_cancel_hint("en"), "keep holding to cancel…")
        self.assertEqual(format_hud_text("cancelled", "zh"), "○ 已取消")
        self.assertEqual(format_hud_text("cancelled", "en"), "○ Cancelled")
        self.assertEqual(default_hud_duration_ms("cancelled"), 1600)
        self.assertTrue(is_toast_hud_state("cancelled"))
        self.assertEqual(hud_layer_for_state("cancelled"), "toast")
        self.assertEqual(format_hud_text("initial_silence", "zh"), "! 尚未检测到声音，请确认麦克风")
        self.assertEqual(format_hud_text("initial_silence", "en"), "! No speech detected yet — check mic")
        self.assertEqual(default_hud_duration_ms("initial_silence"), 0)
        self.assertTrue(is_toast_hud_state("initial_silence"))
        self.assertEqual(hud_layer_for_state("initial_silence"), "toast")
        self.assertEqual(format_hud_text("mic_no_stream", "zh"), "! 麦克风无音频流，请检查耳机/设备")
        self.assertEqual(format_hud_text("mic_no_stream", "en"), "! No mic audio stream, check headset")
        self.assertEqual(default_hud_duration_ms("mic_no_stream"), 4500)
        self.assertTrue(is_toast_hud_state("mic_no_stream"))
        self.assertEqual(hud_layer_for_state("mic_no_stream"), "toast")
        for esc_lit, state_key in (
            (r"\u2715 \u65E0\u53EF\u7528\u9EA6\u514B\u98CE", "no_mic"),
            (r"! \u9EA6\u514B\u98CE\u6682\u5FD9\uFF0C\u8BF7\u518D\u8BD5\u4E00\u6B21", "mic_unavailable"),
            (r"! \u5C1A\u672A\u68C0\u6D4B\u5230\u58F0\u97F3\uFF0C\u8BF7\u786E\u8BA4\u9EA6\u514B\u98CE", "initial_silence"),
            (r"! \u9EA6\u514B\u98CE\u65E0\u97F3\u9891\u6D41\uFF0C\u8BF7\u68C0\u67E5\u8033\u673A/\u8BBE\u5907", "mic_no_stream"),
            (r"\u2715 \u9EA6\u514B\u98CE\u6743\u9650\u672A\u5F00\u542F", "mic_permission"),
            (r"\u2715 \u9EA6\u514B\u98CE\u5DF2\u65AD\u5F00", "mic_disconnected"),
            (r"! \u9EA6\u514B\u98CE\u77ED\u6682\u4E2D\u65AD\uFF0C\u5DF2\u81EA\u52A8\u6062\u590D", "audio_recovered"),
            (r"\u2715 \u586B\u5165\u5931\u8D25", "paste_failed"),
            (r"\u25CB \u5DF2\u53D6\u6D88", "cancelled"),
        ):
            self.assertIn(esc_lit, shim)
            self.assertEqual(
                bytes(esc_lit, "ascii").decode("unicode_escape"),
                format_hud_text(state_key, "zh"),
            )
        for dur_decl in ("ms = 900;", "ms = 1600;", "ms = 2200;", "ms = 2400;", "ms = 2600;", "ms = 3600;", "ms = 4000;", "ms = 4500;", "ms = 5000;", "ms = 15000;"):
            self.assertIn(dur_decl, shim)

        # COM [PreserveSig] vtable integrity + WASAPI disconnect & seamless recovery contracts
        expected_com_Counts = {
            "IMMDeviceEnumerator": 5,
            "IMMDevice": 4,
            "IAudioClient": 12,
            "IAudioCaptureClient": 3,
        }
        for iface_name, expected_n in expected_com_Counts.items():
            im = re.search(rf"internal interface {iface_name}\s*\{{([^}}]+)\}}", shim, re.S)
            self.assertIsNotNone(im, msg=iface_name)
            assert im is not None
            method_lines = [ln.strip() for ln in im.group(1).splitlines() if ln.strip()]
            self.assertEqual(len(method_lines), expected_n, msg=iface_name)
            for ml in method_lines:
                self.assertTrue(ml.startswith("[PreserveSig]"), msg=f"{iface_name}: {ml}")

        for wasapi_sym in (
            "AUDCLNT_S_BUFFER_EMPTY = 0x08890001",
            "WasapiStartupFirstFrameTimeoutMs = 6000L",
            "WasapiStallTimeoutMs = 900L",
            "WasapiReopenVerifyTimeoutMs = 500L",
            "no_mic:0x80070490",
            "no_mic:wasapi_endpoint_inactive",
            "mic_permission:0x80070005",
            "mic_busy:0x{0:X8}",
            "mic_busy:wasapi_startup_no_frames",
            "IsEndpointStillActive(",
            "PeekMessage(out pm, IntPtr.Zero, 0, 0, 0);",
            "wasapi_device_unplugged",
            "wasapi_stream_lost:0x{0:X8}",
            "wasapi_stream_stalled",
            '"rec_lost"',
            '"rec_recovered"',
            "gap_ms =",
            "13.0f * dpi / 96.0f",
            "2.5f * dpiScale",
        ):
            self.assertIn(wasapi_sym, shim)
        self.assertNotIn("initEvt.WaitOne(3000)", shim)

        # Upper toast capsule (_toastHud) layout, styling & independent lifecycle contracts
        for toast_sym in (
            "_toastHud",
            "_hideTimer",
            "HudPillForm(bool isToast = false)",
            "Color.FromArgb(28, 28, 30)",
            "Color.FromArgb(251, 191, 36)",
            "Color.FromArgb(148, 251, 191, 36)",
            "Color.FromArgb(248, 113, 113)",
            "Color.FromArgb(156, 248, 113, 113)",
            "Color.FromArgb(200, 178, 182)",
            "Color.FromArgb(174, 232, 88, 102)",
            "Color.FromArgb(184, 245, 158, 11)",
            "Color.FromArgb(166, 56, 189, 248)",
            "Color.FromArgb(166, 192, 132, 252)",
            "Color.FromArgb(158, 74, 222, 128)",
            "Color.FromArgb(174, 129, 140, 248)",
            "_borderColor = RecBorderColor;",
            "Color.FromArgb(132, 244, 104, 114)",
            "Color.FromArgb(132, 251, 191, 36)",
            "Color.FromArgb(36, 255, 255, 255)",
            "Color.FromArgb(72, 255, 214, 220)",
            "Color.FromArgb(255, 255, 241, 242)",
            "Color.FromArgb(38, 254, 243, 199)",
            "Color.FromArgb(92, 251, 191, 36)",
            "Color.FromArgb(255, 254, 243, 199)",
            '"Segoe UI Semibold"',
            "11.5f * dpi / 96.0f",
            "(_isWaveRecording && _bgCount > 0) ? ScalePx(10) : ScalePx(15)",
            "int badgePadX = ScalePx(6);",
            "Math.Max(ScalePx(22), badgeTextSz.Width + badgePadX * 2)",
            "Math.Max(ScalePx(19), badgeTextSz.Height + ScalePx(4))",
            "badgeGap = (badgeSlotW > 0) ? ScalePx(9) : 0;",
            "Math.Max(1.0f, 1.0f * dpiScale)",
            "StripLeadingStatusSymbol(",
            'kind == "warning"',
            "ScalePx(30)",
            "ScalePx(12)",
            "12.25f * dpi / 96.0f",
            "wa.Bottom - ScalePx(8) - mainSlotH - ScalePx(8) - h",
            "wa.Top + ScalePx(36) + mainSlotH + ScalePx(8)",
            '"hide_toast"',
            '"hide_all"',
            "cmdObj.layer",
            "cmdObj.clear_main",
            "cmdObj.clear_toast",
            "cmdObj.bg_count",
            "bool isToast",
            "0x00000020",
            "RunHudLayoutSelfCheck()",
            "RunToastSingleSlotSelfCheck()",
            "inPlaceRecordingUpdate",
            "[string]$CacheDir",
            "AGENT_VOICE_INPUT_WIN_CACHE_DIR",
            r" \u7ED3\u675F)",
            " to end)",
        ):
            self.assertIn(toast_sym, shim)

        # Single-slot check must exercise production UpdateHud(...) routing
        m_slot = re.search(r"public static void RunToastSingleSlotSelfCheck\(\)\s*\{(.+?)public static int RunHeadlessSelfCheck\(\)", shim, re.S)
        self.assertIsNotNone(m_slot)
        assert m_slot is not None
        self.assertIn('UpdateHud("recording"', m_slot.group(1))
        self.assertIn("UpdateHud(seqToasts[i]", m_slot.group(1))

        # Single source of truth parity between platform_wsl.WINDOWS_TERMINALS and win_shim.ps1 $AllowedTerminals
        m = re.search(r"\$AllowedTerminals\s*=\s*@\(([^)]+)\)", shim)
        self.assertIsNotNone(m)
        assert m is not None
        shim_terms = {item.strip().strip('"').strip("'") for item in m.group(1).split(",") if item.strip()}
        self.assertEqual(shim_terms, set(WINDOWS_TERMINALS))

        # Dynamic waveform & recording duration contract across win_shim.ps1 and mac_shim/*.swift
        for sym in (
            "FormatRecordingDuration(",
            "DurationSlotTemplate(",
            "ComputePcm16RmsLevel(",
            "GetLiveAudioLevel(",
            "SetExternalAudioLevel(",
            "BuildVerticalBarPath(",
            "_animTimer",
            '"hud_level"',
        ):
            self.assertIn(sym, shim)

        mac_shim = read_mac_shim_source()
        for sym in (
            "func formatRecordingDuration(",
            "func durationSlotTemplate(",
            "func recordingCountdownWarnSec(",
            "func formatCountdownHint(",
            "func stripOuterParens(",
            "final class WaveBarsView: NSView",
            "final class StatusIconView: NSView",
            "monospacedDigitSystemFont",
            "updateAudioLevel(",
            'case "initial_silence":',
            'case "hud_level":',
            "p.ignoresMouseEvents = true",
            'obj["bg_count"]',
            "func computeWaveHudLayout(",
            "func computeStatusHudLayout(",
            "func drawStatusIcon(",
            "headless: true",
            "ctrl.update(",
            "private func runHudLayoutSelfCheck()",
            " 结束)",
            " to end)",
        ):
            self.assertIn(sym, mac_shim)
        self.assertNotIn("renderPixels:", mac_shim)

        # Verify platform_wsl.run_win_shim_self_check forwards optional cache_dir as -CacheDir
        from agent_voice_input import platform_wsl as wsl_mod
        seen_cmds: list[list[str]] = []

        class _FakeProc:
            returncode = 0
            stdout = json.dumps({"ok": True, "mode": "self-check", "hud_layout_cases": 186})
            stderr = ""

        with (
            mock.patch.object(wsl_mod.os.path, "isfile", return_value=True),
            mock.patch.object(wsl_mod, "to_windows_path", side_effect=lambda p: f"C:\\win\\{Path(p).name}"),
            mock.patch.object(wsl_mod.subprocess, "run", side_effect=lambda cmd, **_kw: (seen_cmds.append(list(cmd)), _FakeProc())[1]),
        ):
            sc_ok, sc_js, sc_err = wsl_mod.run_win_shim_self_check("self-check", cache_dir=Path("/tmp/iso_win_cache"))
            self.assertTrue(sc_ok, sc_err)
            self.assertEqual(sc_js.get("hud_layout_cases"), 186)
            self.assertIn("-CacheDir", seen_cmds[0])
            self.assertEqual(seen_cmds[0][seen_cmds[0].index("-CacheDir") + 1], r"C:\win\iso_win_cache")

        with (
            mock.patch.object(wsl_mod.os.path, "isfile", return_value=True),
            mock.patch.object(wsl_mod, "to_windows_path", side_effect=RuntimeError("wslpath unavailable")),
        ):
            sc_ok_err, sc_js_err, sc_msg_err = wsl_mod.run_win_shim_self_check("self-check", cache_dir=Path("/tmp/iso_win_cache"))
            self.assertFalse(sc_ok_err)
            self.assertEqual(sc_js_err, {})
            self.assertIn("wslpath unavailable", sc_msg_err)

    @unittest.skipIf(os.name == "nt", "POSIX-only: WslPlatform HUD countdown RPC")
    def test_countdown_warn_threshold_hint_copy_and_hud_rpc_fields(self) -> None:
        from agent_voice_input.config import AudioConfig

        self.assertEqual(recording_countdown_warn_sec(0), 0)
        self.assertEqual(recording_countdown_warn_sec(-10), 0)
        self.assertEqual(recording_countdown_warn_sec(1), 1)
        self.assertEqual(recording_countdown_warn_sec(2), 1)
        self.assertEqual(recording_countdown_warn_sec(9), 3)
        self.assertEqual(recording_countdown_warn_sec(20), 6)
        self.assertEqual(recording_countdown_warn_sec(36), 10)
        self.assertEqual(recording_countdown_warn_sec(44.9), 10)
        self.assertEqual(recording_countdown_warn_sec(45), 15)
        self.assertEqual(recording_countdown_warn_sec(600), 15)

        self.assertEqual(format_countdown_hint(12, "zh"), "(12s 后自动完成)")
        self.assertEqual(format_countdown_hint(12, "en"), "(auto-finish in 12s)")
        self.assertEqual(format_countdown_hint(-5, "zh"), "(0s 后自动完成)")
        self.assertEqual(format_countdown_hint(-5, "en"), "(auto-finish in 0s)")

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rpc_log = tmp / "countdown-rpc.jsonl"
            shim_echo = (
                "import json, pathlib, sys\n"
                "lp = pathlib.Path(sys.argv[1])\n"
                "sys.stdout.write(json.dumps({'event': 'ready', 'ui_culture': 'zh-CN'}) + '\\n'); sys.stdout.flush()\n"
                "for ln in sys.stdin:\n"
                "    req = json.loads(ln)\n"
                "    with lp.open('a', encoding='utf-8') as f: f.write(json.dumps(req, ensure_ascii=False) + '\\n')\n"
                "    if req.get('cmd') == 'quit': break\n"
                "    if 'seq_id' in req:\n"
                "        sys.stdout.write(json.dumps({'type': 'reply', 'reply': req['cmd'], 'seq_id': req['seq_id'], 'ok': True}) + '\\n')\n"
                "        sys.stdout.flush()\n"
            )
            wplat = WslPlatform(
                Config(audio=AudioConfig(max_duration_sec=600.0)),
                env={"LANG": "zh_CN.UTF-8"},
                shim_cmd_factory=lambda: [sys.executable, "-u", "-c", shim_echo, str(rpc_log)],
            )
            try:
                wplat.start_event_listener(lambda _e: None)
                wplat.hud("recording")
                wplat.hud("recognizing")
            finally:
                wplat.close()

            wplat_unlim = WslPlatform(
                Config(audio=AudioConfig(max_duration_sec=0.0)),
                env={"LANG": "zh_CN.UTF-8"},
                shim_cmd_factory=lambda: [sys.executable, "-u", "-c", shim_echo, str(rpc_log)],
            )
            try:
                wplat_unlim.start_event_listener(lambda _e: None)
                wplat_unlim.hud("recording")
            finally:
                wplat_unlim.close()

            hud_reqs = [
                json.loads(ln)
                for ln in rpc_log.read_text(encoding="utf-8").splitlines()
                if ln.strip() and json.loads(ln).get("cmd") == "hud"
            ]
            self.assertEqual(len(hud_reqs), 3)
            self.assertEqual(hud_reqs[0]["state"], "recording")
            self.assertEqual(hud_reqs[0]["max_duration_sec"], 600)
            self.assertEqual(hud_reqs[0]["warn_remain_sec"], 15)
            # Non-recording HUD requests and unlimited max_duration_sec=0 omit countdown fields
            self.assertNotIn("max_duration_sec", hud_reqs[1])
            self.assertNotIn("warn_remain_sec", hud_reqs[1])
            self.assertNotIn("max_duration_sec", hud_reqs[2])
            self.assertNotIn("warn_remain_sec", hud_reqs[2])

    def test_format_recording_duration_and_pcm16le_rms_level_boundaries(self) -> None:
        import array
        import struct

        self.assertEqual(format_recording_duration(-3.8), "0s")
        self.assertEqual(format_recording_duration(0), "0s")
        self.assertEqual(format_recording_duration(9), "9s")
        self.assertEqual(format_recording_duration(12.9), "12s")
        self.assertEqual(format_recording_duration(59), "59s")
        self.assertEqual(format_recording_duration(59.99), "59s")
        self.assertEqual(format_recording_duration(60), "1m 00s")
        self.assertEqual(format_recording_duration(65), "1m 05s")
        self.assertEqual(format_recording_duration(605), "10m 05s")
        self.assertEqual(format_recording_duration(3661), "61m 01s")

        # Empty / single odd byte / silence / low noise floor (-52 dBFS < -48 dBFS) -> 0.0
        self.assertEqual(pcm16le_rms_level(b""), 0.0)
        self.assertEqual(pcm16le_rms_level(b"\x7f"), 0.0)
        self.assertEqual(pcm16le_rms_level(b"\x00\x00" * 320), 0.0)
        quiet_amp = int(32768 * (10.0 ** (-52.0 / 20.0)))  # ~82
        quiet_pcm = struct.pack("<" + "h" * 64, *([quiet_amp, -quiet_amp] * 32))
        self.assertEqual(pcm16le_rms_level(quiet_pcm), 0.0)

        # Mid speech (-31 dBFS -> exact midpoint 0.5 of [-48, -14] dBFS), plus trailing odd byte & memoryview/bytearray
        mid_amp = int(round(32768 * (10.0 ** (-31.0 / 20.0))))  # ~923
        mid_pcm = struct.pack("<" + "h" * 100, *([mid_amp, -mid_amp] * 50))
        lvl_bytes = pcm16le_rms_level(mid_pcm + b"\xff")
        self.assertAlmostEqual(lvl_bytes, 0.5, delta=0.02)
        self.assertEqual(pcm16le_rms_level(bytearray(mid_pcm)), lvl_bytes)
        self.assertEqual(pcm16le_rms_level(memoryview(mid_pcm)), lvl_bytes)

        # Loud speech / full-scale peak (-6 dBFS and 0 dBFS >= -14 dBFS) -> clamped to 1.0
        loud_pcm = struct.pack("<" + "h" * 64, *([16000, -16000] * 32))
        peak_pcm = struct.pack("<" + "h" * 64, *([-32768, 32767] * 32))
        self.assertEqual(pcm16le_rms_level(loud_pcm), 1.0)
        self.assertEqual(pcm16le_rms_level(peak_pcm), 1.0)

        # Ensure big-endian host branch & Python 3.13+ (no audioop) compatibility
        import ast

        be_arr = array.array("h", [mid_amp, -mid_amp] * 20)
        be_arr.byteswap()
        with mock.patch("sys.byteorder", "big"), mock.patch.dict(sys.modules, {"audioop": None}):
            self.assertAlmostEqual(pcm16le_rms_level(be_arr.tobytes()), 0.5, delta=0.02)
        for py_file in (_REPO_ROOT / "src" / "agent_voice_input").glob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    self.assertTrue(all(alias.name != "audioop" for alias in node.names), msg=str(py_file))
                elif isinstance(node, ast.ImportFrom):
                    self.assertNotEqual(node.module, "audioop", msg=str(py_file))

    @unittest.skipIf(os.name == "nt", "POSIX-only: FfmpegWavRecorder, WslPlatform, and MacOSPlatform live level")
    def test_ffmpeg_recorder_live_level_and_one_way_hud_level_rpc_safety(self) -> None:
        import struct
        import threading
        import time
        from agent_voice_input.config import AudioConfig

        # 1. FfmpegWavRecorder updates current_level in real time, expires stale chunks (>0.25s), and resets on stop()
        speech_chunk = struct.pack("<" + "h" * 1024, *([2800, -2800] * 512))  # 2048 bytes (~ -21.4 dBFS -> ~0.78)
        with tempfile.TemporaryDirectory() as td:
            pause_gate = Path(td) / "pause.gate"
            paused_ack = Path(td) / "paused.ack"
            stream_src = (
                "import os, pathlib, time\n"
                f"chunk = {speech_chunk!r}\n"
                f"gate = pathlib.Path({str(pause_gate)!r})\n"
                f"ack = pathlib.Path({str(paused_ack)!r})\n"
                "dl = time.monotonic() + 10.0\n"
                "sent = 0\n"
                "while time.monotonic() < dl and not gate.exists():\n"
                "    os.write(1, chunk)\n"
                "    sent += len(chunk)\n"
                "    time.sleep(0.03)\n"
                "tmp = ack.with_suffix('.tmp')\n"
                "tmp.write_text(str(sent), encoding='utf-8')\n"
                "tmp.replace(ack)\n"
                "while time.monotonic() < dl:\n"
                "    time.sleep(0.05)\n"
            )
            rec = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-c", stream_src])
            self.assertEqual(rec.current_level, 0.0)
            drained_bytes = [0]

            def _on_level(_lvl: float) -> None:
                drained_bytes[0] = len(rec._buf)

            rec.start("pulse", "RDPSource", Path(td), {}, on_level=_on_level)
            deadline = time.monotonic() + 3.0
            live = 0.0
            while time.monotonic() < deadline:
                live = rec.current_level
                if live > 0.0:
                    break
                time.sleep(0.01)
            self.assertGreater(live, 0.65)
            self.assertLessEqual(live, 1.0)

            # Gate the child writer off and wait until every emitted byte has been processed by the
            # reader thread (updating _live_level_ts) before advancing monotonic clock for expiry.
            pause_gate.write_text("1", encoding="utf-8")
            ack_dl = time.monotonic() + 3.0
            while time.monotonic() < ack_dl and not paused_ack.exists():
                time.sleep(0.01)
            self.assertTrue(paused_ack.exists(), "stream child did not acknowledge pause gate")
            expected_bytes = int(paused_ack.read_text(encoding="utf-8").strip())
            drain_dl = time.monotonic() + 3.0
            while time.monotonic() < drain_dl and drained_bytes[0] < expected_bytes:
                time.sleep(0.01)
            self.assertGreaterEqual(drained_bytes[0], expected_bytes)

            # Advance monotonic clock >0.25s with no new audio chunks -> current_level automatically decays to 0.0
            real_mono = time.monotonic
            with mock.patch(
                "agent_voice_input.ffmpeg_recorder.time.monotonic",
                side_effect=lambda: real_mono() + 0.5,
            ):
                self.assertEqual(rec.current_level, 0.0)

            # Inject fresh timestamp then stop() -> immediately resets to 0.0
            rec._live_level = 0.8
            rec._live_level_ts = time.monotonic()
            self.assertGreater(rec.current_level, 0.7)
            wav = rec.stop(drain_sec=0.0)
            self.assertGreater(len(wav), 44)
            self.assertEqual(rec.current_level, 0.0)

        # 2. JsonlShimMixin.hud_level one-way JSONL + concurrent _shim_rpc interleaving + level streamer lifecycle
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            log_path = tmp_dir / "hud-level-rpc.jsonl"
            plat = MacOSPlatform(
                Config(audio=AudioConfig(tail_drain_sec=0.0)),
                env={"HOME": str(tmp_dir), "LANG": "zh_CN.UTF-8"},
                cache_dir=tmp_dir / "cache",
                shim_cmd_factory=lambda: [
                    sys.executable,
                    "-u",
                    "-c",
                    _MOCK_HUD_SHIM,
                    "zh-Hans-CN",
                    str(log_path),
                ],
            )
            plat._ff_rec = FfmpegWavRecorder(
                cmd_factory=lambda _f, _s: [
                    sys.executable,
                    "-c",
                    (
                        "import os, time\n"
                        "dl = time.monotonic() + 10.0\n"
                        "while time.monotonic() < dl:\n"
                        "    try:\n"
                        f"        os.write(1, {speech_chunk!r})\n"
                        "    except OSError:\n"
                        "        break\n"
                        "    time.sleep(0.05)\n"
                    ),
                ]
            )
            try:
                plat.start_event_listener(lambda _e: None)
                plat.hud("recording")
                def _read_shim_log_polling() -> list[dict]:
                    from tests._jsonl_poll import read_jsonl_polling

                    return read_jsonl_polling(log_path)

                # Direct one-way hud_level clamping & concurrent RPC safety
                # (wait for each single-slot level to flush before overwriting with the next test point)
                for raw_lvl, exp_lvl in ((-0.5, 0.0), (0.654321, 0.654), (1.8, 1.0)):
                    plat.hud_level(raw_lvl)
                    dl_lvl = time.monotonic() + 3.0
                    while time.monotonic() < dl_lvl:
                        cur_lvls = [
                            m["level"]
                            for m in _read_shim_log_polling()
                            if m.get("cmd") == "hud_level"
                        ]
                        if cur_lvls and cur_lvls[-1] == exp_lvl:
                            break
                        time.sleep(0.005)

                rpc_errors: list[Exception] = []

                def _hammer_rpc() -> None:
                    for _ in range(8):
                        try:
                            r = plat._shim_rpc({"cmd": "fg_window"}, timeout_sec=2.0)
                            if not r or not r.get("ok"):
                                rpc_errors.append(RuntimeError(f"bad reply: {r}"))
                        except Exception as exc:  # pragma: no cover
                            rpc_errors.append(exc)

                t_rpc = threading.Thread(target=_hammer_rpc)
                t_rpc.start()
                plat.start_recording(tmp_dir)
                dl_stream = time.monotonic() + 5.0
                while time.monotonic() < dl_stream:
                    cur_msgs = _read_shim_log_polling()
                    cur_lvls = [m for m in cur_msgs if m.get("cmd") == "hud_level"]
                    if len(cur_lvls) >= 5 and any(0.65 < m["level"] < 0.95 for m in cur_lvls[3:]):
                        break
                    time.sleep(0.01)
                t_rpc.join(timeout=5.0)
                self.assertEqual(rpc_errors, [])
                wav_mac, src_mac = plat.stop_recording(drain=False)
                self.assertEqual(src_mac, "avfoundation")
                self.assertGreater(len(wav_mac), 44)
                # Streamer thread must be stopped immediately upon stop_recording()
                self.assertIsNone(plat._level_thread)
                plat.hud("recognizing")
            finally:
                plat.close()

            logged = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            lvl_msgs = [m for m in logged if m.get("cmd") == "hud_level"]
            self.assertGreaterEqual(len(lvl_msgs), 5)
            for m in lvl_msgs:
                self.assertNotIn("seq_id", m)
                self.assertGreaterEqual(m["level"], 0.0)
                self.assertLessEqual(m["level"], 1.0)
            # First three explicit calls were clamped to 0.0, 0.654, 1.0, and streamer pushed >0.65 live speech levels
            self.assertEqual([m["level"] for m in lvl_msgs[:3]], [0.0, 0.654, 1.0])
            self.assertTrue(any(0.65 < m["level"] < 0.95 for m in lvl_msgs[3:]))

            # 3. BytesIO pipe compatibility in FfmpegWavRecorder._read_pipe & WslPlatform pulse streamer
            import io

            bio = io.BytesIO(speech_chunk)
            sink = bytearray()
            rec_bio = FfmpegWavRecorder()
            rec_bio._buf = sink
            rec_bio._proc = mock.Mock()  # type: ignore[assignment]
            rec_bio._read_pipe(bio, sink, 0)
            self.assertEqual(bytes(sink), speech_chunk)
            self.assertGreater(rec_bio.current_level, 0.65)
            rec_bio._proc = None

            wsl_log = tmp_dir / "wsl-pulse-level.jsonl"
            wplat = WslPlatform(
                Config(audio=AudioConfig(wsl_source="pulse", tail_drain_sec=0.0)),
                env={"LANG": "C.UTF-8"},
                shim_cmd_factory=lambda: [
                    sys.executable,
                    "-u",
                    "-c",
                    _MOCK_HUD_SHIM,
                    "zh-CN",
                    str(wsl_log),
                ],
            )
            wplat._ff_rec = FfmpegWavRecorder(
                cmd_factory=lambda _f, _s: [
                    sys.executable,
                    "-c",
                    (
                        "import os, time\n"
                        "dl = time.monotonic() + 10.0\n"
                        "while time.monotonic() < dl:\n"
                        "    try:\n"
                        f"        os.write(1, {speech_chunk!r})\n"
                        "    except OSError:\n"
                        "        break\n"
                        "    time.sleep(0.05)\n"
                    ),
                ]
            )
            try:
                wplat.start_event_listener(lambda _e: None)
                wplat.hud("recording")
                wplat.start_recording(tmp_dir)
                dl_wsl = time.monotonic() + 5.0
                while time.monotonic() < dl_wsl:
                    if wsl_log.exists():
                        try:
                            cur_w = [
                                json.loads(ln)
                                for ln in wsl_log.read_text(encoding="utf-8").splitlines()
                                if ln.strip()
                            ]
                        except (OSError, json.JSONDecodeError):
                            cur_w = []
                        if any(m.get("cmd") == "hud_level" and m.get("level", 0.0) > 0.65 for m in cur_w):
                            break
                    time.sleep(0.01)
                wplat.stop_recording(drain=False)
                self.assertIsNone(wplat._level_thread)
            finally:
                wplat.close()
            wsl_msgs = [json.loads(ln) for ln in wsl_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertTrue(any(m.get("cmd") == "hud_level" and m.get("level", 0.0) > 0.65 for m in wsl_msgs))

    @unittest.skipIf(os.name == "nt", "POSIX-only: JsonlShimMixin centered HUD RPC")
    def test_scenario3_center_hud_routing_ui_position_rejection_and_beep_contract(self) -> None:
        """Scenario 3: All 23 CENTER_HUD_STATES (including all 10 terminal failures at 15000ms)
        route to position='center' via JsonlShimMixin, ui.position still rejects 'center',
        regular/background states never center, queue_full emits a single beep('error'), and
        initial_silence emits zero beeps.
        """
        from agent_voice_input.config import AsrConfig, AudioConfig, RefinerConfig
        from agent_voice_input.daemon import VoiceInputDaemon
        from agent_voice_input.hud import TERMINAL_FAILURE_HUD_STATES
        from agent_voice_input.session_ctx import SessionTracker

        # 1. ui.position continues to reject "center" in normalize_ui_position and load_config
        self.assertEqual(set(VALID_UI_POSITIONS), {"bottom", "top"})
        with self.assertRaises(ConfigError):
            normalize_ui_position("center")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            bad_cfg = tmp_dir / "bad_center.toml"
            bad_cfg.write_text('[ui]\nposition = "center"\n', encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(config_path=str(bad_cfg), env={"HOME": str(tmp_dir)})

            # 2. JsonlShimMixin.hud() routes all 23 CENTER_HUD_STATES to position='center'
            #    even when ui.position='top', while non-center states keep 'top'
            log_path = tmp_dir / "center-routing.jsonl"
            plat = MacOSPlatform(
                Config(ui=UiConfig(language="zh", position="top")),
                env={"HOME": str(tmp_dir), "LANG": "zh_CN.UTF-8"},
                cache_dir=tmp_dir / "cache",
                shim_cmd_factory=lambda: [
                    sys.executable,
                    "-u",
                    "-c",
                    _MOCK_HUD_SHIM,
                    "zh-Hans-CN",
                    str(log_path),
                ],
            )
            non_center_states = (
                "recording",
                "recognizing",
                "refining",
                "done",
                "copied",
                "cancelled",
                "empty",
                "audio_recovered",
                "refiner_fallback",
            )
            try:
                plat.start_event_listener(lambda _e: None)
                for st in sorted(CENTER_HUD_STATES):
                    self.assertTrue(is_center_hud_state(st), st)
                    plat.hud(st)
                for st in non_center_states:
                    self.assertFalse(is_center_hud_state(st), st)
                    plat.hud(st)
            finally:
                plat.close()

            cmds = [
                json.loads(ln)
                for ln in log_path.read_text(encoding="utf-8").splitlines()
                if ln.strip() and json.loads(ln).get("cmd") == "hud"
            ]
            by_state = {c["state"]: c for c in cmds}
            for st in sorted(CENTER_HUD_STATES):
                self.assertEqual(by_state[st]["position"], "center", f"{st} must route to center")
                self.assertEqual(by_state[st]["layer"], "toast", f"{st} must use toast layer")
                if st in TERMINAL_FAILURE_HUD_STATES:
                    self.assertEqual(
                        by_state[st].get("duration_ms"),
                        15000,
                        f"{st} must forward unclamped 15000ms over JSONL",
                    )
            for st in non_center_states:
                self.assertEqual(by_state[st]["position"], "top", f"{st} must not route to center")

            # 3. Daemon beep contract: queue_full emits single beep('error'), initial_silence emits zero beeps
            beeps: list[str] = []
            huds: list[str] = []
            silence_cb_holder: list[object] = []

            class _BeepCheckPlatform:
                last_audio_error = ""

                def set_silence_alert_callback(self, cb: object) -> None:
                    silence_cb_holder.append(cb)

                def get_foreground_window(self) -> ForegroundWindow:
                    return ForegroundWindow(hwnd=1, process="Ghostty", title="term")

                def is_allowed_terminal(self, win: ForegroundWindow) -> bool:
                    del win
                    return True

                def start_recording(self, rt: Path, **kw: object) -> None:
                    del rt, kw

                def stop_recording(self, *, drain: bool = True) -> tuple[bytes, str]:
                    del drain
                    return b"", "fake"

                def cancel_recording(self) -> None:
                    pass

                def hud(self, state: str, **kw: object) -> None:
                    del kw
                    huds.append(state)

                def beep(self, kind: str) -> None:
                    beeps.append(kind)

                def close(self, *, deadline: float | None = None) -> None:
                    del deadline

            rt_dir = tmp_dir / "rt"
            rt_dir.mkdir(mode=0o700)
            empty_proc = tmp_dir / "proc"
            empty_proc.mkdir(mode=0o700)
            d_env = {"HOME": str(tmp_dir), "DASHSCOPE_API_KEY": "sk-test-key"}
            d_cfg = Config(
                asr=AsrConfig(provider="dashscope"),
                refiner=RefinerConfig(provider="off", include_git_status=False),
                audio=AudioConfig(beep=True, tail_drain_sec=0.0),
                hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
                ui=UiConfig(language="zh"),
            )
            daemon = VoiceInputDaemon(
                d_cfg,
                env=d_env,
                runtime_dir=rt_dir,
                platform=_BeepCheckPlatform(),
                tracker=SessionTracker(env=d_env, runtime_dir=rt_dir, proc_root=empty_proc),
                paste_settle_sec=0.0,
            )
            try:
                # initial_silence triggers zero beeps even with audio.beep=True
                r_start = daemon.handle_trigger("toggle")
                self.assertTrue(r_start["ok"])
                seq_rec = int(r_start["seq_id"])
                beeps.clear()
                huds.clear()
                cb = silence_cb_holder[0]
                assert callable(cb)
                cb(seq_rec, "all_zero")
                self.assertEqual(huds, ["initial_silence"])
                self.assertEqual(beeps, [])
                daemon.handle_cancel(silent_hud=True)

                # queue_full emits queue_full HUD and exactly one beep("error")
                beeps.clear()
                huds.clear()
                resp_qf = daemon._finish_rejected_trigger_on_lane(
                    mode="queue_full", cur_state="processing", cur_seq=seq_rec, eff_silent=False
                )
                self.assertFalse(resp_qf["ok"])
                self.assertEqual(resp_qf["ignored"], "queue_full")
                self.assertEqual(huds, ["queue_full"])
                self.assertEqual(beeps, ["error"])
            finally:
                daemon.close()

    def test_max_duration_warn_hud_copy_and_contract(self) -> None:
        self.assertTrue(is_center_hud_state("max_duration_warn"))
        self.assertEqual(hud_layer_for_state("max_duration_warn"), "toast")
        self.assertEqual(default_hud_duration_ms("max_duration_warn"), CENTER_COUNTDOWN_WARN_SEC * 1000)
        self.assertEqual(
            format_max_duration_warn_hud_text(15, "zh"),
            "! 即将达最长时长，15s 后自动停止",
        )
        self.assertEqual(
            format_max_duration_warn_hud_text(1, "en"),
            "! Max duration soon — stopping in 1s",
        )
        # Remaining <= 0 clamps cleanly to 1s
        self.assertEqual(
            format_max_duration_warn_hud_text(0, "zh"),
            "! 即将达最长时长，1s 后自动停止",
        )
        self.assertEqual(
            format_max_duration_warn_hud_text(-3, "en"),
            "! Max duration soon — stopping in 1s",
        )
        self.assertEqual(
            format_hud_text("max_duration_warn", lang="zh"),
            "! 即将达最长时长，15s 后自动停止",
        )
        self.assertEqual(
            format_hud_text("max_duration_warn", lang="en"),
            "! Max duration soon — stopping in 15s",
        )

    def test_center_countdown_warn_decoupled_from_bottom_pill_and_ceil_alignment(self) -> None:
        from agent_voice_input.config import AudioConfig
        from agent_voice_input.platform_win_shim import WinShimPlatformBase

        # Fixed 15s centered countdown threshold: disabled for <= 15s, fixed 15s for > 15s
        self.assertEqual(center_countdown_warn_sec(float("nan")), 0)
        self.assertEqual(center_countdown_warn_sec(float("inf")), 0)
        self.assertEqual(center_countdown_warn_sec(0.0), 0)
        self.assertEqual(center_countdown_warn_sec(1.4), 0)
        self.assertEqual(center_countdown_warn_sec(10.0), 0)
        self.assertEqual(center_countdown_warn_sec(15.0), 0)
        self.assertEqual(center_countdown_warn_sec(15.1), 15)
        self.assertEqual(center_countdown_warn_sec(20.0), 15)
        self.assertEqual(center_countdown_warn_sec(44.9), 15)
        self.assertEqual(center_countdown_warn_sec(45.0), 15)
        self.assertEqual(center_countdown_warn_sec(60.5), 15)
        self.assertEqual(center_countdown_warn_sec(600.0), 15)

        # Verify production HUD payload generation keeps bottom-pill dynamic warn_remain_sec
        # while forwarding math.ceil(max_duration_sec) so native > 15 matches Python > 15.0!
        cases = [
            (10.0, 10, 3, False),
            (15.0, 15, 5, False),
            (15.1, 16, 5, True),
            (20.0, 20, 6, True),
            (44.9, 45, 10, True),
            (45.0, 45, 15, True),
            (60.5, 61, 15, True),
        ]
        for cap_sec, exp_max_int, exp_bottom_warn, exp_center_enabled in cases:
            plat = WinShimPlatformBase(
                Config(audio=AudioConfig(max_duration_sec=cap_sec)),
                env={"LANG": "zh_CN.UTF-8"},
                shim_cmd_factory=lambda: ["true"],
                use_wasapi=True,
            )
            sent: list[dict[str, object]] = []
            try:
                with (
                    mock.patch.object(plat, "_has_managed_shim", return_value=True),
                    mock.patch.object(plat, "_ready_shim_writer", return_value=object()),
                    mock.patch.object(
                        plat,
                        "_enqueue_shim_async",
                        side_effect=lambda req, **_kw: sent.append(dict(req)),
                    ),
                ):
                    plat.hud("recording")
                self.assertEqual(len(sent), 1, f"cap={cap_sec}")
                self.assertEqual(sent[0]["max_duration_sec"], exp_max_int, f"cap={cap_sec}")
                self.assertEqual(sent[0]["warn_remain_sec"], exp_bottom_warn, f"cap={cap_sec}")
                self.assertEqual(
                    int(sent[0]["max_duration_sec"]) > CENTER_COUNTDOWN_WARN_SEC,
                    exp_center_enabled,
                    f"cap={cap_sec}",
                )
                self.assertEqual(
                    center_countdown_warn_sec(cap_sec) > 0,
                    exp_center_enabled,
                    f"cap={cap_sec}",
                )
            finally:
                plat.close()

    def test_done_copy_last_hint_hud_copy_bilingual_and_default_done_unchanged(self) -> None:
        from agent_voice_input.hud import (
            DONE_COPY_LAST_HINT_COPY,
            LONG_DICTATION_COPY_LAST_HINT_DURATION_MS,
            LONG_DICTATION_COPY_LAST_HINT_MIN_SEC,
            format_done_copy_last_hint_hud_text,
        )

        self.assertEqual(LONG_DICTATION_COPY_LAST_HINT_MIN_SEC, 60.0)
        self.assertEqual(LONG_DICTATION_COPY_LAST_HINT_DURATION_MS, 4000)
        self.assertEqual(format_hud_text("done", "zh"), "✓ 已填入")
        self.assertEqual(format_hud_text("done", "en"), "✓ Inserted")
        self.assertEqual(format_done_copy_last_hint_hud_text("zh"), DONE_COPY_LAST_HINT_COPY[0])
        self.assertEqual(format_done_copy_last_hint_hud_text("ZH"), DONE_COPY_LAST_HINT_COPY[0])
        self.assertEqual(format_done_copy_last_hint_hud_text("en"), DONE_COPY_LAST_HINT_COPY[1])
        self.assertEqual(format_done_copy_last_hint_hud_text(""), DONE_COPY_LAST_HINT_COPY[1])
        self.assertIn("copy-last", DONE_COPY_LAST_HINT_COPY[0])
        self.assertIn("copy-last", DONE_COPY_LAST_HINT_COPY[1])

    def test_session_conflict_copied_hud_copy_bilingual(self) -> None:
        from agent_voice_input.hud import format_copied_hud_text

        self.assertEqual(format_copied_hud_text("session_conflict", "zh"), "✓ 已复制(会话已切换)")
        self.assertEqual(format_copied_hud_text("SESSION_CONFLICT", "zh"), "✓ 已复制(会话已切换)")
        self.assertEqual(format_copied_hud_text("session_conflict", "en"), "✓ Copied (session switched)")
        self.assertEqual(format_copied_hud_text("session_conflict", ""), "✓ Copied (session switched)")
        self.assertEqual(format_copied_hud_text("focus_changed", "zh"), "✓ 已复制(窗口已切换)")
        self.assertEqual(format_copied_hud_text("focus_changed", "en"), "✓ Copied (window switched)")


if __name__ == "__main__":
    unittest.main()
