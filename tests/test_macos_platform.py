"""Offline isolated unit tests (plus Swift --self-check compile guard) for macOS + Ghostty support."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable
import unittest
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_ROOT = _REPO_ROOT / "src"
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))


def _is_ci() -> bool:
    return (
        os.environ.get("CI", "").strip().lower() in {"1", "true", "yes"}
        or os.environ.get("AGENT_VOICE_INPUT_CI_NO_SKIP", "").strip().lower() in {"1", "true", "yes"}
    )


def _make_fake_popen_from_run(fake_run: Callable[..., Any]) -> Callable[..., Any]:
    """Adapt a test's ``subprocess.run`` stub for cancellable ``subprocess.Popen`` osascript calls."""
    orig_popen = subprocess.Popen

    def _fake_popen(cmd: list[str], **kw: Any) -> Any:
        exe = Path(cmd[0]).name if cmd else ""
        if exe != "osascript":
            return orig_popen(cmd, **kw)
        res = fake_run(
            cmd,
            stdin=kw.get("stdin"),
            input=None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=kw.get("env"),
            timeout=2.5,
            check=False,
        )
        out_r, out_w = os.pipe()
        err_r, err_w = os.pipe()
        out_b = res.stdout.encode("utf-8") if isinstance(res.stdout, str) else (res.stdout or b"")
        err_b = res.stderr.encode("utf-8") if isinstance(res.stderr, str) else (res.stderr or b"")
        if out_b:
            os.write(out_w, out_b)
        os.close(out_w)
        if err_b:
            os.write(err_w, err_b)
        os.close(err_w)
        proc = mock.Mock(
            pid=0,
            returncode=res.returncode,
            stdin=None,
            stdout=os.fdopen(out_r, "rb", 0),
            stderr=os.fdopen(err_r, "rb", 0),
        )
        proc.poll.side_effect = lambda: proc.returncode
        proc.wait.side_effect = lambda timeout=None: proc.returncode
        return proc

    return _fake_popen


@contextlib.contextmanager
def _patch_macos_subproc(side_effect: Callable[..., Any], *, global_run: bool = False):
    run_target = "subprocess.run" if global_run else "agent_voice_input.platform_macos.subprocess.run"
    with (
        mock.patch(run_target, side_effect=side_effect),
        mock.patch(
            "agent_voice_input.platform_macos.subprocess.Popen",
            side_effect=_make_fake_popen_from_run(side_effect),
        ),
    ):
        yield

from agent_voice_input import __version__, cli as cli_mod  # noqa: E402
from agent_voice_input import cli_run as cli_run_mod  # noqa: E402
from agent_voice_input import cli_common as cli_common_mod  # noqa: E402
from agent_voice_input import cli_doctor as cli_doctor_mod  # noqa: E402
from agent_voice_input.asr_base import BaseAsrProvider  # noqa: E402
from agent_voice_input.llm_common import AsrContext, AsrResult  # noqa: E402
from agent_voice_input.audio_proc import pack_pcm16_mono_wav  # noqa: E402
from agent_voice_input.config import AudioConfig, Config, ConfigError, HotkeyConfig, RefinerConfig, load_config  # noqa: E402
from agent_voice_input.daemon import VoiceInputDaemon, run_pipeline_once  # noqa: E402
from agent_voice_input.platform_macos import (  # noqa: E402
    APPLE_TERMINAL_BUNDLE_ID,
    GHOSTTY_BUNDLE_ID,
    ITERM2_BUNDLE_ID,
    MACOS_CLIP_RESTORE_DELAY_SEC,
    MACOS_TERMINALS,
    MACOS_TERMINAL_BUNDLE_IDS,
    MAC_SHIM_DIR,
    MacOSPlatform,
    SHIM_SCHEMA_VERSION,
    _APPLE_SEP,
    _CMD_V_SCRIPT,
    _FRONTMOST_APP_SCRIPT,
    _FRONTMOST_AXTITLE_SCRIPT,
    _FrontmostProbeResult,
    _GHOSTTY_INPUT_SCRIPT,
    _GHOSTTY_QUERY_SCRIPT,
    _ITERM2_QUERY_SCRIPT,
    _TERMINAL_QUERY_SCRIPT,
    _extract_session_hint,
    _has_conflicting_session_token,
    _prune_stale_mac_shim_binaries,
    _summarize_osascript_error,
    check_macos_clt_ready,
    classify_macos_mic_permission,
    compile_mac_shim,
    get_macos_cache_dir,
    is_apple_terminal_app,
    is_macos_terminal_window,
    list_mac_shim_sources,
    parse_avfoundation_audio_devices,
    probe_macos_host,
    read_mac_shim_source,
    resolve_macos_audio_device,
    run_mac_shim_audio_status,
    run_mac_shim_self_check,
    run_macos_key_test,
)
from agent_voice_input._tmux import (  # noqa: E402
    TmuxBufferDeliveryResult,
    TmuxClientInfo,
    TmuxPaneInfo,
    TmuxServerSnapshot,
    _TMUX_FIELD_SEP,
    probe_tmux_snapshot,
    resolve_tmux_bin,
)
from agent_voice_input.control_ipc import _window_from_mapping  # noqa: E402
from agent_voice_input.ffmpeg_recorder import FfmpegWavRecorder  # noqa: E402
from agent_voice_input.platform_common import PasteOutcome  # noqa: E402
from agent_voice_input.platform_wsl import (  # noqa: E402
    ForegroundWindow,
    MicrophoneUnavailableError,
    NoMicrophoneError,
)
from agent_voice_input.refiner import create_refiner  # noqa: E402
from agent_voice_input.session_ctx import SessionTracker  # noqa: E402
from agent_voice_input.session_registry import write_session_registry_entry  # noqa: E402


def _voiced_wav() -> bytes:
    return pack_pcm16_mono_wav([3200, -3200] * 4000)


class _StubAsr(BaseAsrProvider):
    provider_name = "dashscope"

    def __init__(self, text: str) -> None:
        self.text = text
        self.seen_contexts: list[AsrContext | None] = []

    def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
        self.seen_contexts.append(context)
        return AsrResult(text=self.text, provider="dashscope", model="qwen3-asr-flash", latency_ms=10)


class MacOSPlatformAndGhosttyTests(unittest.TestCase):
    _shared_shim_tmpdir: tempfile.TemporaryDirectory[str] | None = None
    _shared_shim_bin: Path | None = None
    _shared_shim_env: dict[str, str] | None = None

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls._shared_shim_tmpdir = None
        cls._shared_shim_bin = None
        cls._shared_shim_env = None

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._shared_shim_tmpdir is not None:
            cls._shared_shim_tmpdir.cleanup()
            cls._shared_shim_tmpdir = None
        cls._shared_shim_bin = None
        cls._shared_shim_env = None
        super().tearDownClass()
    def test_macos_audio_device_config_and_env_precedence(self) -> None:
        # Default is 'default' -> ':default'
        default_cfg = Config()
        self.assertEqual(default_cfg.audio.macos_device, "default")
        self.assertEqual(resolve_macos_audio_device(default_cfg, {}), "default")

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg_file = home / "config.toml"
            cfg_file.write_text('[audio]\nmacos_device = "1"\n', encoding="utf-8")
            loaded_cfg, _ = load_config(config_path=cfg_file, env={"HOME": str(home)}, home_dir=home)
            self.assertEqual(loaded_cfg.audio.macos_device, "1")
            self.assertEqual(resolve_macos_audio_device(loaded_cfg, {}), "1")

            # Leading colon is stripped cleanly; ordinary *_MACOS_AUDIO_DEVICE env vars do not override config
            self.assertEqual(
                resolve_macos_audio_device(loaded_cfg, {"AGENT_VOICE_INPUT_MACOS_AUDIO_DEVICE": "2"}),
                "1",
            )
            self.assertEqual(
                resolve_macos_audio_device(Config(audio=AudioConfig(macos_device=":MacBook Pro Mic")), {}),
                "MacBook Pro Mic",
            )

            # Empty macos_device is rejected by config validation
            bad_cfg = home / "bad.toml"
            bad_cfg.write_text('[audio]\nmacos_device = "   "\n', encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(config_path=bad_cfg, env={"HOME": str(home)}, home_dir=home)

            # Verify MacOSPlatform.start_recording passes ':default' / ':<configured>' to FfmpegWavRecorder
            seen_fmt_src: list[tuple[str, str]] = []
            ok_pcm_cmd = [
                sys.executable,
                "-c",
                "import os, time; os.write(1, b'\\x01\\x00' * 320); time.sleep(0.5)",
            ]
            plat_default = MacOSPlatform(Config(), env={"HOME": str(home)}, cache_dir=home / "cache")
            plat_default._ff_rec = FfmpegWavRecorder(
                cmd_factory=lambda fmt, src: (seen_fmt_src.append((fmt, src)) or list(ok_pcm_cmd))
            )
            plat_default.start_recording(home)
            plat_default.cancel_recording()

            plat_cfg = MacOSPlatform(
                Config(audio=AudioConfig(macos_device="3")),
                env={"HOME": str(home)},
                cache_dir=home / "cache",
            )
            plat_cfg._ff_rec = FfmpegWavRecorder(
                cmd_factory=lambda fmt, src: (seen_fmt_src.append((fmt, src)) or list(ok_pcm_cmd))
            )
            plat_cfg.start_recording(home)
            plat_cfg.cancel_recording()

            self.assertEqual(seen_fmt_src, [("avfoundation", ":default"), ("avfoundation", ":3")])

    def test_ghostty_foreground_capture_and_daemon_origin_metadata_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sid = "12345678-1111-2222-3333-444444444444"
            rollout = tmp / f"rollout-{sid}.jsonl"
            rollout.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": sid, "source": "cli", "cwd": str(tmp)}})
                + "\n"
                + json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "item_completed",
                            "item": {"type": "UserMessage", "content": [{"type": "text", "text": "Ghostty 分屏上下文"}]},
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            write_session_registry_entry(tmp, cli="codex", session_id=sid, jsonl_path=str(rollout), cwd=str(tmp))

            osa_calls: list[tuple[list[str], Any, float | None]] = []

            def fake_run(cmd, *, stdin=None, input=None, capture_output=False, text=False, env=None, timeout=None, check=False, **kw):
                exe = Path(cmd[0]).name
                if exe == "pbcopy":
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if exe == "osascript":
                    osa_calls.append((list(cmd), stdin, timeout))
                    script = cmd[cmd.index("-e") + 1] if "-e" in cmd and cmd.index("-e") + 1 < len(cmd) else ""
                    if 'tell application "System Events"' in script:
                        out = _APPLE_SEP.join(["Ghostty", GHOSTTY_BUNDLE_ID, "901", ""])
                        return subprocess.CompletedProcess(cmd, 0, out + "\n", "")
                    if "focused terminal of selected tab of front window" in script:
                        out = _APPLE_SEP.join(
                            ["surface-split-A", "codex [#12345678]", "/dev/ttys016", "/Users/test/proj", "955", "1"]
                        )
                        return subprocess.CompletedProcess(cmd, 0, out + "\n", "")
                    if script == _GHOSTTY_INPUT_SCRIPT:
                        self.assertEqual(cmd[1:3], ["-l", "JavaScript"])
                        self.assertIsNone(stdin)
                        self.assertEqual(input, "安全直投到分屏A")
                        self.assertNotIn("安全直投到分屏A", cmd)
                        target_id = cmd[cmd.index("--") + 1]
                        self.assertEqual(target_id, "surface-split-A")
                        return subprocess.CompletedProcess(cmd, 0, "ok\n", "")
                if exe == "git":
                    return subprocess.CompletedProcess(cmd, 1, "", "")
                raise AssertionError(f"unexpected subprocess call: {cmd}")

            with mock.patch("agent_voice_input.platform_macos.shutil.which", return_value="/usr/bin/mock"), _patch_macos_subproc(
                fake_run
            ):
                plat = MacOSPlatform(
                    Config(refiner=RefinerConfig(provider="off")),
                    env={"HOME": str(tmp), "AGENT_VOICE_INPUT_SWIFTC": "none"},
                    cache_dir=tmp / "cache",
                )
                # 1. Direct get_foreground_window() captures full Ghostty split metadata
                fg = plat.get_foreground_window()
                self.assertEqual(fg.process, "Ghostty")
                self.assertEqual(fg.app_name, "Ghostty")
                self.assertEqual(fg.bundle_id, GHOSTTY_BUNDLE_ID)
                self.assertEqual(fg.surface_id, "surface-split-A")
                self.assertEqual(fg.title, "codex [#12345678]")
                self.assertEqual(fg.tty, "/dev/ttys016")
                self.assertEqual(fg.cwd, "/Users/test/proj")
                self.assertEqual(fg.pid, 955)
                for _, used_stdin, used_timeout in osa_calls:
                    self.assertEqual(used_stdin, subprocess.DEVNULL)
                    self.assertIsNotNone(used_timeout)

                # 2. Daemon start triggered from mac_shim event (process+bundle_id hint without title/surface_id)
                #    enriches Ghostty split metadata WITHOUT needing System Events, matches session, and injects!
                osa_calls.clear()
                plat.start_recording = lambda _rt, *, loopback=False, seq_id=None, cancel_token=None: None  # type: ignore[method-assign]
                plat.stop_recording = lambda *, drain=True: (_voiced_wav(), "avfoundation")  # type: ignore[method-assign]
                asr = _StubAsr("安全直投到分屏A")
                tracker = SessionTracker(home_dir=tmp, env={"HOME": str(tmp)}, runtime_dir=tmp, proc_root=tmp / "noproc")
                daemon = VoiceInputDaemon(
                    Config(refiner=RefinerConfig(provider="off")),
                    env={"HOME": str(tmp)},
                    runtime_dir=tmp,
                    platform=plat,
                    asr_provider=asr,
                    refiner=create_refiner(Config(refiner=RefinerConfig(provider="off"))),
                    tracker=tracker,
                )
                try:
                    shim_hint = ForegroundWindow(
                        hwnd=0, process="Ghostty", title="", bundle_id=GHOSTTY_BUNDLE_ID, pid=901, app_instances=1
                    )
                    r_start = daemon.handle_trigger("toggle", shim_hint)
                    self.assertTrue(r_start["ok"])
                    probe_dl = time.monotonic() + 2.0
                    while time.monotonic() < probe_dl and daemon._origin_win.surface_id != "surface-split-A":
                        time.sleep(0.005)
                    self.assertEqual(daemon._origin_win.surface_id, "surface-split-A")
                    self.assertEqual(daemon._origin_win.tty, "/dev/ttys016")
                    self.assertEqual(daemon._origin_win.cwd, "/Users/test/proj")
                    # With shim hint, System Events was skipped completely (only 1 Ghostty query ran)!
                    self.assertEqual(len(osa_calls), 1)

                    daemon._last_trigger_ts = -1e9
                    r_stop = daemon.handle_trigger("toggle")
                    seq = r_stop["seq_id"]
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline and daemon.last_result.get("seq_id") != seq:
                        time.sleep(0.02)

                    self.assertTrue(daemon.last_result["ok"])
                    self.assertTrue(daemon.last_result["pasted"])
                    self.assertEqual(daemon.last_result["paste_reason"], "ok")
                    self.assertEqual(daemon.last_result["session_key"], f"codex:{sid}")
                    self.assertIn("Ghostty 分屏上下文", asr.seen_contexts[0].dialog_text if asr.seen_contexts[0] else "")
                finally:
                    daemon.close()

    def test_ghostty_deliver_text_argv_injection_safety_and_split_focus_drift(self) -> None:
        tricky_text = '-e "hello\\nworld" \\ \' & do shell script "touch /tmp/pwn" & \'\n第二行'
        clipboard_writes: list[str] = []
        osa_invocations: list[tuple[list[str], object, object, dict[str, str]]] = []
        beeps: list[str] = []
        verdict_box = ["ok"]
        frontmost_app_box = ["Safari"]

        def fake_run(cmd, *, stdin=None, input=None, capture_output=False, text=False, env=None, timeout=None, check=False, **kw):
            exe = Path(cmd[0]).name
            if exe == "pbcopy":
                clipboard_writes.append(input or "")
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if exe == "osascript":
                osa_invocations.append((list(cmd), stdin, input, dict(env or {})))
                script = cmd[cmd.index("-e") + 1] if "-e" in cmd and cmd.index("-e") + 1 < len(cmd) else ""
                if script == _GHOSTTY_INPUT_SCRIPT:
                    # CRITICAL REDLINE: Speech text MUST ONLY traverse UTF-8 stdin, NEVER JXA source, argv, or env!
                    self.assertEqual(cmd[1:3], ["-l", "JavaScript"])
                    self.assertIsNone(stdin)
                    self.assertIsInstance(input, str)
                    self.assertNotIn("do shell script", script)
                    self.assertNotIn("第二行", script)
                    self.assertEqual(cmd[5:], ["--", "surf-origin-1", "aaaaaaaa"])
                    if input:
                        self.assertTrue(all(input not in tok for tok in cmd))
                        self.assertNotIn(input, str(env or {}))
                    if verdict_box[0] == "denied":
                        return subprocess.CompletedProcess(
                            cmd, 1, "", "execution error: Not authorized to send Apple events to Ghostty. (-1743)"
                        )
                    return subprocess.CompletedProcess(cmd, 0, verdict_box[0] + "\n", "")
                self.assertEqual(stdin, subprocess.DEVNULL)
                self.assertNotIn("-l", cmd)
                if script == _GHOSTTY_QUERY_SCRIPT:
                    raise AssertionError("_deliver_to_ghostty_surface must NOT run a separate _GHOSTTY_QUERY_SCRIPT")
                if 'tell application "System Events"' in script:
                    out = _APPLE_SEP.join([frontmost_app_box[0], "com.apple.Safari", "400", "Apple"])
                    return subprocess.CompletedProcess(cmd, 0, out + "\n", "")
            raise AssertionError(f"unexpected cmd: {cmd}")

        cfg = Config(audio=AudioConfig(beep=True))
        origin = ForegroundWindow(
            hwnd=0,
            process="Ghostty",
            title="claude [#aaaaaaaa]",
            bundle_id=GHOSTTY_BUNDLE_ID,
            surface_id="surf-origin-1",
            tty="/dev/ttys004",
            cwd="/tmp/work",
        )
        with tempfile.TemporaryDirectory() as td, mock.patch(
            "agent_voice_input.platform_macos.shutil.which", return_value="/usr/bin/mock"
        ), _patch_macos_subproc(fake_run):
            plat = MacOSPlatform(cfg, env={"HOME": td}, cache_dir=Path(td) / "cache")
            plat.beep = lambda kind: beeps.append(kind)  # type: ignore[method-assign]

            # Case 1: Same Ghostty surface -> single JXA invocation via stdin without argv/env exposure or clipboard touch
            osa_before_ok = len(osa_invocations)
            out_ok = plat.deliver_text(tricky_text, seq_id=1, origin_window=origin)
            self.assertTrue(out_ok.pasted)
            self.assertFalse(out_ok.clipboard)
            self.assertEqual(out_ok.reason, "ok")
            self.assertEqual(out_ok.fg_process, "Ghostty")
            self.assertEqual(len(osa_invocations) - osa_before_ok, 1)
            last_cmd, last_stdin, last_input, last_env = osa_invocations[-1]
            self.assertEqual(last_cmd[1:3], ["-l", "JavaScript"])
            self.assertEqual(last_cmd[5:], ["--", "surf-origin-1", "aaaaaaaa"])
            self.assertIsNone(last_stdin)
            self.assertEqual(last_input, tricky_text)
            self.assertTrue(all(tricky_text not in tok and "第二行" not in tok for tok in last_cmd))
            self.assertNotIn("第二行", str(last_env))
            self.assertEqual(clipboard_writes, [])
            self.assertEqual(beeps, [])

            # Case 1b: Empty text passes empty UTF-8 stdin cleanly without argv exposure
            out_empty = plat.deliver_text("", seq_id=11, origin_window=origin)
            self.assertTrue(out_empty.pasted)
            self.assertEqual(osa_invocations[-1][2], "")
            self.assertIsNone(osa_invocations[-1][1])

            # Case 2: User switched split or tab inside Ghostty -> focus_changed, keeps clipboard, plays focus cue
            verdict_box[0] = "focus_changed"
            osa_before_split = len(osa_invocations)
            out_split_drift = plat.deliver_text("切分屏后的文本", seq_id=2, origin_window=origin)
            self.assertEqual(len(osa_invocations) - osa_before_split, 1)
            self.assertFalse(out_split_drift.pasted)
            self.assertTrue(out_split_drift.clipboard)
            self.assertEqual(out_split_drift.reason, "focus_changed")
            self.assertEqual(out_split_drift.fg_process, "Ghostty")
            self.assertEqual(clipboard_writes[-1], "切分屏后的文本")
            self.assertEqual(beeps, ["focus"])

            # Case 3: User switched away to Safari -> focus_changed with Safari fg_process
            beeps.clear()
            verdict_box[0] = "not_frontmost"
            out_app_drift = plat.deliver_text("切到浏览器后的文本", seq_id=3, origin_window=origin)
            self.assertFalse(out_app_drift.pasted)
            self.assertTrue(out_app_drift.clipboard)
            self.assertEqual(out_app_drift.reason, "focus_changed")
            self.assertEqual(out_app_drift.fg_process, "Safari")
            self.assertEqual(beeps, ["focus"])

            # Case 4: Ghostty Automation permission denied -> clear actionable reason, no crash, zero retry
            verdict_box[0] = "denied"
            osa_before_denied = len(osa_invocations)
            out_denied = plat.deliver_text("未授权文本", seq_id=4, origin_window=origin)
            self.assertFalse(out_denied.pasted)
            self.assertTrue(out_denied.clipboard)
            self.assertIn("automation_denied", out_denied.reason)
            self.assertNotIn("未授权文本", out_denied.reason)
            # Exactly one osascript attempt (single JXA invocation); NEVER pre-queries, falls back to argv, or retries inputText!
            self.assertEqual(len(osa_invocations) - osa_before_denied, 1)
            jxa_denied_calls = [c for c in osa_invocations[osa_before_denied:] if "-l" in c[0]]
            self.assertEqual(len(jxa_denied_calls), 1)

    def test_non_ghostty_fallback_tmux_cmd_v_accessibility_denied_and_window_drift(self) -> None:
        cur_app = ["iTerm2", "com.googlecode.iterm2", "512", "⠙ claude [#abcd1234]"]
        cmd_v_rc = [0]
        cmd_v_err = [""]
        tmux_calls: list[list[str]] = []

        def fake_run(cmd, *, stdin=None, input=None, capture_output=False, text=False, env=None, timeout=None, check=False, **kw):
            exe = Path(cmd[0]).name
            if exe == "pbcopy":
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if exe == "tmux":
                tmux_calls.append(list(cmd))
                if "display-message" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, "pane-ctx\n", "")
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if exe == "osascript":
                self.assertEqual(stdin, subprocess.DEVNULL)
                script = cmd[2] if len(cmd) > 2 else ""
                if 'keystroke "v"' in script:
                    return subprocess.CompletedProcess(cmd, cmd_v_rc[0], "", cmd_v_err[0])
                return subprocess.CompletedProcess(cmd, 0, _APPLE_SEP.join(cur_app) + "\n", "")
            raise AssertionError(f"unexpected cmd: {cmd}")

        with tempfile.TemporaryDirectory() as td, mock.patch(
            "agent_voice_input.platform_macos.shutil.which", return_value="/usr/bin/mock"
        ), _patch_macos_subproc(fake_run):
            # 1. Missing Accessibility when reading AXTitle -> gracefully returns empty title without raising
            cur_app[:] = ["iTerm2", "com.googlecode.iterm2", "512", ""]
            plat = MacOSPlatform(Config(), env={"HOME": td}, cache_dir=Path(td) / "cache")
            fg_no_ax = plat.get_foreground_window()
            self.assertEqual(fg_no_ax.process, "iTerm2")
            self.assertEqual(fg_no_ax.title, "")

            # 2. Braille spinner rotation on same window is NOT treated as focus drift; Cmd+V succeeds
            origin_iterm = ForegroundWindow(0, "iTerm2", "⠋ claude [#abcd1234]", bundle_id="com.googlecode.iterm2")
            cur_app[:] = ["iTerm2", "com.googlecode.iterm2", "512", "⠸ claude [#abcd1234]"]
            out_cmdv = plat.deliver_text("终端粘贴", seq_id=1, origin_window=origin_iterm)
            self.assertTrue(out_cmdv.pasted)
            self.assertEqual(out_cmdv.reason, "ok")

            # 3. Switching to a different iTerm2 window title blocks paste with focus_changed
            cur_app[:] = ["iTerm2", "com.googlecode.iterm2", "512", "zsh — ~/other-repo"]
            out_win_drift = plat.deliver_text("误切窗口", seq_id=2, origin_window=origin_iterm)
            self.assertFalse(out_win_drift.pasted)
            self.assertEqual(out_win_drift.reason, "focus_changed")

            # 4. Accessibility permission denied on System Events Cmd+V -> clear error summary, keeps clipboard
            cur_app[:] = ["iTerm2", "com.googlecode.iterm2", "512", "⠋ claude [#abcd1234]"]
            cmd_v_rc[0] = 1
            cmd_v_err[0] = "System Events got an error: osascript is not allowed to send keystrokes. (1002)"
            out_ax_err = plat.deliver_text("缺辅助功能权限", seq_id=3, origin_window=origin_iterm)
            self.assertFalse(out_ax_err.pasted)
            self.assertTrue(out_ax_err.clipboard)
            self.assertIn("accessibility_denied", out_ax_err.reason)

            # 5. $TMUX active uses tmux load-buffer + paste-buffer before System Events Cmd+V
            plat_tmux = MacOSPlatform(Config(), env={"HOME": td, "TMUX": "/tmp/tmux-501/default,123,0"}, cache_dir=Path(td) / "cache")
            origin_tmux = plat_tmux.get_foreground_window()
            out_tmux = plat_tmux.deliver_text("tmux 粘贴文本", seq_id=4, origin_window=origin_tmux)
            self.assertTrue(out_tmux.pasted)
            self.assertEqual(out_tmux.reason, "tmux")
            self.assertTrue(any("load-buffer" in c for c in tmux_calls))
            self.assertTrue(any("paste-buffer" in c for c in tmux_calls))

    def test_mac_shim_cache_hit_atomic_replace_and_missing_swiftc_graceful_degradation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cache_dir = tmp / "isolated_cache"
            env_no_swift = {"HOME": str(tmp), "XDG_CACHE_HOME": str(tmp / "xdg"), "AGENT_VOICE_INPUT_SWIFTC": "none"}

            # 1. Cache dir honors XDG_CACHE_HOME and never touches real ~/Library/Caches
            resolved_cdir = get_macos_cache_dir(env_no_swift, create=True)
            self.assertEqual(resolved_cdir, tmp / "xdg" / "agent-voice-input")
            self.assertEqual(resolved_cdir.stat().st_mode & 0o777, 0o700)

            # 2. Missing swiftc degrades cleanly: compile returns None, listener & HUD are no-ops, key-test raises clear error
            bin_none, err_none = compile_mac_shim(env=env_no_swift, cache_dir=cache_dir)
            self.assertIsNone(bin_none)
            self.assertIn("swiftc", err_none)

            stderr_buf = io.StringIO()
            plat_deg = MacOSPlatform(Config(), env=env_no_swift, cache_dir=cache_dir)
            with mock.patch("sys.stderr", stderr_buf):
                self.assertIsNone(plat_deg.start_event_listener(lambda _e: None))
                self.assertIsNone(plat_deg.hud("recording"))
            plat_deg.close()
            self.assertIn("mac_shim unavailable", stderr_buf.getvalue())

            with self.assertRaises(RuntimeError) as kt_ctx:
                run_macos_key_test(Config(), seconds=1, env=env_no_swift, cache_dir=cache_dir)
            self.assertIn("swiftc", str(kt_ctx.exception))

            # 3. Mock swiftc verifies SHA256 cache hit, atomic temp output -> replace, and old hash cleanup
            fake_swift = tmp / "fake_shim.swift"
            fake_swift.write_text("// v1\n", encoding="utf-8")
            compile_log = tmp / "swiftc_calls.log"
            fake_swiftc = tmp / "mock_swiftc"
            fake_swiftc.write_text(
                f"#!{sys.executable}\n"
                "import os, pathlib, sys\n"
                f"log = pathlib.Path({str(compile_log)!r})\n"
                "out_idx = sys.argv.index('-o') + 1\n"
                "out_path = pathlib.Path(sys.argv[out_idx])\n"
                "with log.open('a', encoding='utf-8') as f:\n"
                "    f.write(out_path.name + '\\n')\n"
                "if 'FAIL_BUILD' in os.environ:\n"
                "    out_path.write_text('partial', encoding='utf-8')\n"
                "    sys.stderr.write('syntax error near line 1\\n')\n"
                "    sys.exit(1)\n"
                "out_path.write_text('#!/bin/sh\\necho \"{\\\"ok\\\":true}\"\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            fake_swiftc.chmod(0o755)

            # Failed build cleans up temp file and leaves no broken binary
            b_fail, e_fail = compile_mac_shim(
                env={"HOME": str(tmp), "FAIL_BUILD": "1"},
                cache_dir=cache_dir,
                swift_source=fake_swift,
                swiftc_bin=str(fake_swiftc),
            )
            self.assertIsNone(b_fail)
            self.assertIn("syntax error", e_fail)
            self.assertEqual([p for p in cache_dir.iterdir() if p.is_file()], [])

            # Successful build outputs to hidden .tmp first, then atomically replaces final binary
            b1, e1 = compile_mac_shim(
                env={"HOME": str(tmp)},
                cache_dir=cache_dir,
                swift_source=fake_swift,
                swiftc_bin=str(fake_swiftc),
            )
            self.assertEqual(e1, "")
            assert b1 is not None
            self.assertTrue(b1.is_file())
            self.assertEqual(b1.stat().st_mode & 0o777, 0o700)
            calls_after_first = compile_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(calls_after_first), 2)
            self.assertTrue(calls_after_first[-1].startswith(".mac_shim-"))
            self.assertTrue(calls_after_first[-1].endswith(".tmp"))

            # Second call with identical source hits cache without invoking swiftc again
            b2, e2 = compile_mac_shim(
                env={"HOME": str(tmp)},
                cache_dir=cache_dir,
                swift_source=fake_swift,
                swiftc_bin=str(fake_swiftc),
            )
            self.assertEqual(b2, b1)
            self.assertEqual(e2, "")
            self.assertEqual(len(compile_log.read_text(encoding="utf-8").splitlines()), 2)

            # Modifying source compiles new SHA256 binary while retaining recent prior cache within max_keep=3
            fake_swift.write_text("// v2 updated\n", encoding="utf-8")
            b3, _ = compile_mac_shim(
                env={"HOME": str(tmp)},
                cache_dir=cache_dir,
                swift_source=fake_swift,
                swiftc_bin=str(fake_swiftc),
            )
            assert b3 is not None
            self.assertNotEqual(b3, b1)
            self.assertTrue(b3.is_file())
            self.assertTrue(b1.exists())

            # Multi-file Swift source directory: sorted invocation, warm cache hit, content/rename/add/delete invalidation, empty-dir error
            multi_dir = tmp / "multi_shim"
            multi_dir.mkdir()
            empty_b, empty_e = compile_mac_shim(
                env={"HOME": str(tmp)},
                cache_dir=cache_dir,
                swift_source=multi_dir,
                swiftc_bin=str(fake_swiftc),
            )
            self.assertIsNone(empty_b)
            self.assertIn("not found", empty_e)
            with self.assertRaises(FileNotFoundError):
                read_mac_shim_source(multi_dir)

            (multi_dir / "B.swift").write_text("let b = 2\n", encoding="utf-8")
            (multi_dir / "A.swift").write_text("let a = 1\n", encoding="utf-8")
            seen_dir_cmds: list[list[str]] = []
            seen_dir_timeouts: list[object] = []

            def _spy_dir_swiftc(cmd, **_kw):
                seen_dir_cmds.append(list(cmd))
                out = Path(cmd[cmd.index("-o") + 1])
                out.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")

                class _FakeCompileProc:
                    returncode = 0
                    stdout = None
                    stderr = None

                    def poll(self):
                        return 0

                    def communicate(self, timeout=None):
                        seen_dir_timeouts.append(timeout)
                        return "", ""

                return _FakeCompileProc()

            dir_cache = tmp / "dir_cache"
            fake_ps_ok = subprocess.CompletedProcess(["ps", "-axo", "command="], 0, "", "")
            with (
                mock.patch("agent_voice_input.platform_macos.subprocess.Popen", side_effect=_spy_dir_swiftc),
                mock.patch("agent_voice_input.platform_macos.subprocess.run", return_value=fake_ps_ok),
            ):
                d1, de1 = compile_mac_shim(env={"HOME": str(tmp)}, cache_dir=dir_cache, swift_source=multi_dir, swiftc_bin="/opt/mock/swiftc")
                self.assertEqual(de1, "")
                assert d1 is not None
                os.utime(d1, (1000, 1000))
                self.assertEqual(len(seen_dir_cmds), 1)
                self.assertEqual(len(seen_dir_timeouts), 1)
                self.assertGreater(float(seen_dir_timeouts[0]), 175.0)
                self.assertLessEqual(float(seen_dir_timeouts[0]), 180.0)
                swift_args = [a for a in seen_dir_cmds[0] if a.endswith(".swift")]
                self.assertEqual([Path(a).name for a in swift_args], ["A.swift", "B.swift"])

                # Warm cache hit
                d1_warm, de1_warm = compile_mac_shim(env={"HOME": str(tmp)}, cache_dir=dir_cache, swift_source=multi_dir, swiftc_bin="/opt/mock/swiftc")
                self.assertEqual(de1_warm, "")
                self.assertEqual(d1_warm, d1)
                self.assertEqual(len(seen_dir_cmds), 1)

                # Modifying one file invalidates hash (still within max_keep=3)
                (multi_dir / "B.swift").write_text("let b = 3\n", encoding="utf-8")
                d2, de2 = compile_mac_shim(env={"HOME": str(tmp)}, cache_dir=dir_cache, swift_source=multi_dir, swiftc_bin="/opt/mock/swiftc")
                self.assertEqual(de2, "")
                assert d2 is not None and d2 != d1
                os.utime(d2, (2000, 2000))
                self.assertTrue(d1.exists())

                # Renaming a file (same content!) invalidates hash (reaches max_keep=3)
                (multi_dir / "B.swift").rename(multi_dir / "C.swift")
                d3, de3 = compile_mac_shim(env={"HOME": str(tmp)}, cache_dir=dir_cache, swift_source=multi_dir, swiftc_bin="/opt/mock/swiftc")
                self.assertEqual(de3, "")
                assert d3 is not None and d3 != d2
                os.utime(d3, (3000, 3000))
                self.assertTrue(d1.exists())
                self.assertTrue(d2.exists())

                # Adding a file invalidates hash -> 4th binary prunes oldest inactive (d1), keeps d4/d3/d2
                (multi_dir / "D.swift").write_text("let d = 4\n", encoding="utf-8")
                d4, de4 = compile_mac_shim(env={"HOME": str(tmp)}, cache_dir=dir_cache, swift_source=multi_dir, swiftc_bin="/opt/mock/swiftc")
                self.assertEqual(de4, "")
                assert d4 is not None and d4 != d3
                self.assertFalse(d1.exists())
                self.assertTrue(d2.exists())
                self.assertTrue(d3.exists())
                self.assertTrue(d4.exists())

            # 4. Managed bridge lifecycle: hotkey events, HUD RPC, crash self-healing, and clean shutdown
            mock_bridge = (
                "import json, sys\n"
                "gen = int(sys.argv[1])\n"
                "sys.stdout.write(json.dumps({'event': 'ready', 'gen': gen}) + '\\n'); sys.stdout.flush()\n"
                "if gen == 2:\n"
                "    sys.stdout.write(json.dumps({'event': 'toggle', 'process': 'Ghostty', 'bundle_id': 'com.mitchellh.ghostty', 'pid': 77}) + '\\n')\n"
                "    sys.stdout.write(json.dumps({'type': 'reply', 'reply': 'paste', 'seq_id': 999999, 'ok': False, 'error': 'late_timeout'}) + '\\n')\n"
                "    sys.stdout.flush()\n"
                "for ln in sys.stdin:\n"
                "    req = json.loads(ln)\n"
                "    if req.get('cmd') == 'quit': break\n"
                "    if gen == 1 and req.get('cmd') == 'hud': sys.exit(2)\n"
                "    sys.stdout.write(json.dumps({'type': 'reply', 'reply': req['cmd'], 'seq_id': req['seq_id'], 'ok': True}) + '\\n')\n"
                "    sys.stdout.flush()\n"
            )
            spawns = [0]
            received: list[dict] = []
            got_evt = threading.Event()

            def bridge_factory() -> list[str]:
                spawns[0] += 1
                return [sys.executable, "-u", "-c", mock_bridge, str(spawns[0])]

            plat_live = MacOSPlatform(Config(), env={"HOME": str(tmp)}, cache_dir=cache_dir, shim_cmd_factory=bridge_factory)
            try:
                plat_live.start_event_listener(
                    lambda m: (received.append(m), got_evt.set() if m.get("event") == "toggle" else None)
                )
                self.assertEqual(spawns[0], 1)
                # First HUD crashes gen=1; reader EOF emits shim_disconnected and schedules background respawn into gen=2 transparently
                plat_live.hud("recording")
                self.assertTrue(got_evt.wait(timeout=3.0))
                self.assertGreaterEqual(spawns[0], 2)
                toggle_evts = [m for m in received if m.get("event") == "toggle"]
                self.assertTrue(toggle_evts)
                self.assertEqual(toggle_evts[0]["bundle_id"], GHOSTTY_BUNDLE_ID)
                self.assertTrue(any(m.get("event") == "shim_disconnected" for m in received))
                self.assertFalse(plat_live._shim_disabled)
                ping_after_late = plat_live._shim_rpc({"cmd": "ping"}, timeout_sec=2.0)
                self.assertTrue(ping_after_late.get("ok"))
                self.assertFalse(plat_live._shim_disabled)
            finally:
                plat_live.close()

            # 5. Pre-ready ok=False startup failure on graceful shim disables cleanly; Ghostty surface_id keeps t_pid (0) instead of GUI app_pid
            plat_init_fail = MacOSPlatform(
                Config(),
                env={"HOME": str(tmp)},
                cache_dir=cache_dir,
                shim_cmd_factory=lambda: [
                    sys.executable,
                    "-u",
                    "-c",
                    "import json, sys; sys.stdout.write(json.dumps({'ok': False, 'error': 'init_denied'}) + '\\n'); sys.stdout.flush()",
                ],
            )
            try:
                with mock.patch("sys.stderr", io.StringIO()):
                    plat_init_fail.start_event_listener(lambda _e: None)
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline and not plat_init_fail._shim_disabled:
                        time.sleep(0.02)
                self.assertTrue(plat_init_fail._shim_disabled)
            finally:
                plat_init_fail.close()

            with mock.patch.object(
                plat_init_fail,
                "_query_frontmost_probe",
                return_value=_FrontmostProbeResult(
                    process="Ghostty", bundle_id=GHOSTTY_BUNDLE_ID, title="Ghostty", pid=4242
                ),
            ), mock.patch.object(
                plat_init_fail,
                "_query_ghostty_terminal_ex",
                return_value=("ok_front", ("surf-split-1", "zsh", "/dev/ttys019", "/tmp", 0)),
            ):
                fg_split = plat_init_fail.get_foreground_window()
            self.assertEqual(fg_split.surface_id, "surf-split-1")
            self.assertEqual(fg_split.pid, 0)

    def test_doctor_and_cli_key_test_on_macos(self) -> None:
        sample_ff = (
            "[AVFoundation indev @ 0x123] AVFoundation video devices:\n"
            "[AVFoundation indev @ 0x123] [0] FaceTime HD Camera\n"
            "[AVFoundation indev @ 0x123] AVFoundation audio devices:\n"
            "[AVFoundation indev @ 0x123] [0] MacBook Pro Microphone\n"
            "[AVFoundation indev @ 0x123] [1] AirPods Pro\n"
            "[in#0 @ 0x123] Error opening input: Input/output error\n"
        )
        self.assertEqual(
            parse_avfoundation_audio_devices(sample_ff),
            ["[0] MacBook Pro Microphone", "[1] AirPods Pro"],
        )
        self.assertEqual(
            parse_avfoundation_audio_devices("[AVFoundation indev @ 0x1] AVFoundation audio devices:\nError opening input\n"),
            [],
        )

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sid = "fedcba98-0000-1111-2222-333333333333"
            rollout = tmp / f"rollout-{sid}.jsonl"
            rollout.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": sid, "source": "cli", "cwd": str(tmp)}}) + "\n",
                encoding="utf-8",
            )
            rt_dir = tmp / "rt"
            write_session_registry_entry(rt_dir, cli="codex", session_id=sid, jsonl_path=str(rollout), cwd=str(tmp))

            fake_probe = {
                "avfoundation_ok": True,
                "audio_devices": ["[0] MacBook Pro Microphone"],
                "configured_audio_device": ":default",
                "pbcopy_ok": True,
                "tmux_active": False,
                "swiftc_ok": True,
                "swiftc_bin": "/usr/bin/swiftc",
                "mac_shim_ok": True,
                "mac_shim_bin": str(tmp / "mac_shim-arm64-deadbeef"),
                "mac_shim_error": "",
                "fg_process": "Ghostty",
                "fg_bundle_id": GHOSTTY_BUNDLE_ID,
                "fg_title": "codex [#fedcba98]",
                "fg_surface_id": "surf-doc-1",
                "fg_tty": "/dev/ttys999",
                "fg_cwd": str(tmp),
                "permissions_hint": "Microphone -> terminal; Automation -> Ghostty",
            }
            env = {
                "HOME": str(tmp),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir),
                "DASHSCOPE_API_KEY": "dummy_dashscope_key_doctor",
            }
            cfg = Config(refiner=RefinerConfig(provider="off"))
            out_buf = io.StringIO()
            with (
                mock.patch("sys.platform", "darwin"),
                mock.patch("agent_voice_input.platform_macos.probe_macos_host", return_value=fake_probe),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/opt/homebrew/bin/ffmpeg"),
                mock.patch.object(SessionTracker, "_probe_tmux", return_value=TmuxServerSnapshot()),
                mock.patch.object(SessionTracker, "_find_tty_ssh_target", return_value=None),
                mock.patch("sys.stdout", out_buf),
            ):
                rc = cli_doctor_mod._cmd_doctor(cfg, env)
            self.assertEqual(rc, 0)
            doc_out = out_buf.getvalue()
            self.assertIn("device=:default", doc_out)
            self.assertIn("[0] MacBook Pro Microphone", doc_out)
            self.assertIn("surface=surf-doc-1", doc_out)
            self.assertIn(f"codex:{sid}", doc_out)
            self.assertIn("[macos-tcc]", doc_out)

            # Verify CLI key-test routes to run_macos_key_test on darwin (never PowerShell)
            cfg_toml = tmp / "k.toml"
            cfg_toml.write_text('[refiner]\nprovider = "off"\n', encoding="utf-8")
            with mock.patch("sys.platform", "darwin"), mock.patch(
                "agent_voice_input.platform_macos.run_macos_key_test", return_value=0
            ) as mock_mkt, mock.patch.dict(os.environ, {"HOME": str(tmp)}, clear=False):
                rc_kt = cli_mod.main(["key-test", "--config", str(cfg_toml), "--seconds", "3"])
            self.assertEqual(rc_kt, 0)
            mock_mkt.assert_called_once()
            self.assertEqual(mock_mkt.call_args.kwargs["seconds"], 3)

    def test_privacy_redaction_ghostty_fallback_early_exit_and_once_title_override(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            secret_token = "sk-very-secret-dashscope-token-987654"
            sensitive_speech = "这是绝对不能落入状态快照的用户私密语音原文"
            env = {"HOME": str(tmp), "DASHSCOPE_API_KEY": secret_token, "AGENT_VOICE_INPUT_SWIFTC": "none"}

            # 1. Privacy redline: osascript stderr echoing pasteText & secret NEVER leaks into PasteOutcome.reason or daemon status
            def fake_osa_leak(cmd, *, stdin=None, input=None, capture_output=False, text=False, env=None, timeout=None, check=False, **kw):
                exe = Path(cmd[0]).name
                if exe == "pbcopy":
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if exe == "osascript":
                    self.assertEqual(cmd[1:3], ["-l", "JavaScript"])
                    self.assertIsNone(stdin)
                    self.assertEqual(input, sensitive_speech)
                    self.assertTrue(all(sensitive_speech not in tok for tok in cmd))
                    self.assertNotIn(sensitive_speech, str(env or {}))
                    err_echo = f'execution error: Ghostty failed on "{sensitive_speech}" key={secret_token} (-1708)'
                    return subprocess.CompletedProcess(cmd, 1, "", err_echo)
                if exe == "git":
                    return subprocess.CompletedProcess(cmd, 1, "", "")
                raise AssertionError(f"unexpected cmd: {cmd}")

            origin_g = ForegroundWindow(0, "Ghostty", "codex", GHOSTTY_BUNDLE_ID, surface_id="surf-priv-1")
            with mock.patch("agent_voice_input.platform_macos.shutil.which", return_value="/usr/bin/mock"), _patch_macos_subproc(
                fake_osa_leak
            ):
                plat_priv = MacOSPlatform(Config(refiner=RefinerConfig(provider="off")), env=env, cache_dir=tmp / "cache")
                out_priv = plat_priv.deliver_text(sensitive_speech, seq_id=1, origin_window=origin_g)
                self.assertFalse(out_priv.pasted)
                self.assertEqual(out_priv.reason, "ghostty_osascript_error(-1708)")
                self.assertNotIn(sensitive_speech, out_priv.reason)
                self.assertNotIn(secret_token, out_priv.reason)

                plat_priv.start_recording = lambda _rt, *, loopback=False, seq_id=None, cancel_token=None: None  # type: ignore[method-assign]
                plat_priv.stop_recording = lambda *, drain=True: (_voiced_wav(), "avfoundation")  # type: ignore[method-assign]
                daemon = VoiceInputDaemon(
                    Config(refiner=RefinerConfig(provider="off")),
                    env=env,
                    runtime_dir=tmp / "rt_priv",
                    platform=plat_priv,
                    asr_provider=_StubAsr(sensitive_speech),
                    refiner=create_refiner(Config(refiner=RefinerConfig(provider="off"))),
                    tracker=SessionTracker(home_dir=tmp, env=env, runtime_dir=tmp / "rt_priv", proc_root=tmp / "noproc"),
                )
                try:
                    daemon.handle_trigger("toggle", origin_g)
                    daemon._last_trigger_ts = -1e9
                    r_stop = daemon.handle_trigger("toggle")
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline and daemon.last_result.get("seq_id") != r_stop["seq_id"]:
                        time.sleep(0.02)
                    st_dump = json.dumps(daemon.handle_control({"cmd": "status"}), ensure_ascii=False)
                    self.assertNotIn(sensitive_speech, st_dump)
                    self.assertNotIn(secret_token, st_dump)
                finally:
                    daemon.close()

            # 2. Ghostty fallback when _query_ghostty_terminal_ex returns unavailable: fetches AXTitle on demand & NEVER blindly injects fg.surface_id
            ghostty_query_enabled = [False]
            ghostty_inject_calls: list[list[str]] = []

            def fake_ghostty_fallback(cmd, *, stdin=None, input=None, capture_output=False, text=False, env=None, timeout=None, check=False, **kw):
                exe = Path(cmd[0]).name
                if exe in ("pbcopy", "ffmpeg"):
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if exe == "osascript":
                    script = cmd[cmd.index("-e") + 1] if "-e" in cmd and cmd.index("-e") + 1 < len(cmd) else ""
                    if script == _GHOSTTY_INPUT_SCRIPT:
                        ghostty_inject_calls.append(list(cmd))
                        return subprocess.CompletedProcess(cmd, 0, "ok\n", "")
                    if 'keystroke "v"' in script:
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    if "focused terminal of selected tab of front window" in script:
                        if not ghostty_query_enabled[0]:
                            return subprocess.CompletedProcess(cmd, 1, "", "appleevents disabled (-1743)")
                        out = _APPLE_SEP.join(["surf-other-split", "claude [#11111111]", "/dev/ttys020", str(tmp), "789", "1"])
                        return subprocess.CompletedProcess(cmd, 0, out + "\n", "")
                    if "first process whose frontmost is true" in script and "character id 31" in script:
                        return subprocess.CompletedProcess(cmd, 0, _APPLE_SEP.join(["Ghostty", GHOSTTY_BUNDLE_ID, "700", ""]) + "\n", "")
                    if 'attribute "AXTitle"' in script:
                        return subprocess.CompletedProcess(cmd, 0, "claude [#11111111]\n", "")
                raise AssertionError(f"unexpected cmd: {cmd}")

            with mock.patch("agent_voice_input.platform_macos.shutil.which", return_value="/usr/bin/mock"), _patch_macos_subproc(
                fake_ghostty_fallback
            ):
                plat_fb = MacOSPlatform(Config(), env=env, cache_dir=tmp / "cache")
                # Unknown instance count (no shim, app_instances==0) + -1743 fails closed
                fg_unknown_fail = plat_fb.get_foreground_window()
                self.assertTrue(fg_unknown_fail.origin_drifted)
                self.assertEqual(fg_unknown_fail.surface_id, "")
                # Known single-instance Ghostty (app_instances==1) + -1743 fetches AXTitle and falls back to Cmd+V
                single_hint = ForegroundWindow(0, "Ghostty", "", GHOSTTY_BUNDLE_ID, pid=700, app_instances=1)
                fg_fb = plat_fb.get_foreground_window(hint=single_hint)
                self.assertFalse(fg_fb.origin_drifted)
                self.assertEqual(fg_fb.surface_id, "")
                self.assertEqual(fg_fb.title, "claude [#11111111]")
                self.assertEqual(fg_fb.pid, 700)

                # Even if Ghostty AppleScript later returns surf-other-split, origin without surface_id MUST NOT inject via fg.surface_id
                ghostty_query_enabled[0] = True
                out_fb = plat_fb.deliver_text("回退粘贴", seq_id=2, origin_window=fg_fb)
                self.assertEqual(ghostty_inject_calls, [])
                self.assertTrue(out_fb.pasted)
                self.assertEqual(out_fb.reason, "ok")

                # Also verify probe_macos_host includes fg_pid
                probe_info = probe_macos_host(Config(), env, cache_dir=tmp / "cache")
                self.assertEqual(probe_info["fg_pid"], 789)

            # Verify JXA _GHOSTTY_INPUT_SCRIPT reads UTF-8 stdin and wraps focused terminal lookup in try/catch -> "focus_changed"
            self.assertIn("readUtf8Stdin", _GHOSTTY_INPUT_SCRIPT)
            self.assertIn("try {", _GHOSTTY_INPUT_SCRIPT)
            self.assertIn('return "focus_changed"', _GHOSTTY_INPUT_SCRIPT)
            self.assertIn("app.inputText(pasteText", _GHOSTTY_INPUT_SCRIPT)
            self.assertNotIn("on run argv", _GHOSTTY_INPUT_SCRIPT)

            # 3. mac_shim ok:false / early exit returns promptly (<2s, no 5s hang), redacts secret, and does NOT respawn infinitely
            ok_false_spawns = [0]
            extra_bad_spawn = threading.Event()
            stderr_capture = io.StringIO()
            ok_false_script = (
                "import json, sys\n"
                f"sys.stdout.write(json.dumps({{'ok': False, 'error': 'BadKey token={secret_token}'}}) + '\\n')\n"
                "sys.stdout.flush()\n"
                "sys.exit(2)\n"
            )

            def _bad_factory() -> list[str]:
                ok_false_spawns[0] += 1
                if ok_false_spawns[0] > 1:
                    extra_bad_spawn.set()
                return [sys.executable, "-u", "-c", ok_false_script]

            plat_bad = MacOSPlatform(
                Config(),
                env=env,
                cache_dir=tmp / "cache",
                shim_cmd_factory=_bad_factory,
            )
            plat_bad._shim_respawn_delays = (0.02, 0.04)
            t0 = time.monotonic()
            try:
                with mock.patch("sys.stderr", stderr_capture):
                    plat_bad.start_event_listener(lambda _m: None)
                    elapsed = time.monotonic() - t0
                    self.assertTrue(plat_bad._shim_disabled)
                    self.assertFalse(plat_bad._respawn_scheduled)
                    self.assertFalse(extra_bad_spawn.wait(timeout=0.08), "ok:false shim must not respawn")
            finally:
                plat_bad.close()
            self.assertLess(elapsed, 2.0, f"start_event_listener hung for {elapsed:.2f}s on ok:false")
            self.assertEqual(ok_false_spawns[0], 1, "ok:false shim must not respawn infinitely")
            self.assertTrue(plat_bad._shim_disabled)
            self.assertNotIn(secret_token, plat_bad.last_shim_error)
            self.assertNotIn(secret_token, stderr_capture.getvalue())

            early_spawns = [0]
            extra_early_spawn = threading.Event()

            def _early_factory() -> list[str]:
                early_spawns[0] += 1
                if early_spawns[0] > 1:
                    extra_early_spawn.set()
                return [sys.executable, "-c", "import sys; sys.exit(1)"]

            plat_early = MacOSPlatform(
                Config(),
                env=env,
                cache_dir=tmp / "cache",
                shim_cmd_factory=_early_factory,
            )
            plat_early._shim_respawn_delays = (0.02, 0.04)
            t1 = time.monotonic()
            try:
                with mock.patch("sys.stderr", io.StringIO()):
                    plat_early.start_event_listener(lambda _m: None)
                    elapsed_early = time.monotonic() - t1
                    self.assertTrue(plat_early._shim_disabled)
                    self.assertFalse(plat_early._respawn_scheduled)
                    self.assertFalse(extra_early_spawn.wait(timeout=0.08), "early exit shim must not respawn")
            finally:
                plat_early.close()
            self.assertLess(elapsed_early, 2.0, f"start_event_listener hung for {elapsed_early:.2f}s on early exit")
            self.assertEqual(early_spawns[0], 1)

            # 4. once --title override on non-Ghostty terminal matches session via override while checking focus against real window title
            sid = "87654321-1111-2222-3333-444444444444"
            rollout = tmp / f"rollout-{sid}.jsonl"
            rollout.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": sid, "source": "cli", "cwd": str(tmp)}}) + "\n",
                encoding="utf-8",
            )
            write_session_registry_entry(tmp / "rt_once", cli="codex", session_id=sid, jsonl_path=str(rollout), cwd=str(tmp))

            def fake_iterm_once(cmd, *, stdin=None, input=None, capture_output=False, text=False, env=None, timeout=None, check=False, **kw):
                exe = Path(cmd[0]).name
                if exe == "pbcopy":
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if exe == "osascript":
                    script = cmd[2] if len(cmd) > 2 else ""
                    if 'keystroke "v"' in script:
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    return subprocess.CompletedProcess(cmd, 0, _APPLE_SEP.join(["iTerm2", "com.googlecode.iterm2", "512", "zsh — ~/proj"]) + "\n", "")
                if exe == "git":
                    return subprocess.CompletedProcess(cmd, 1, "", "")
                raise AssertionError(f"unexpected cmd: {cmd}")

            with mock.patch("agent_voice_input.platform_macos.shutil.which", return_value="/usr/bin/mock"), _patch_macos_subproc(
                fake_iterm_once
            ):
                plat_once = MacOSPlatform(Config(refiner=RefinerConfig(provider="off")), env=env, cache_dir=tmp / "cache")
                real_win = plat_once.get_foreground_window()
                self.assertEqual(real_win.title, "zsh — ~/proj")
                res_once = run_pipeline_once(
                    _voiced_wav(),
                    cfg=Config(refiner=RefinerConfig(provider="off")),
                    tracker=SessionTracker(home_dir=tmp, env=env, runtime_dir=tmp / "rt_once", proc_root=tmp / "noproc"),
                    asr_provider=_StubAsr("once 标题覆盖不漂移"),
                    refiner=create_refiner(Config(refiner=RefinerConfig(provider="off"))),
                    platform=plat_once,
                    origin_window=real_win,
                    window_title_override="codex [#87654321]",
                    dry_run=False,
                    env=env,
                )
                self.assertTrue(res_once.ok)
                assert res_once.session is not None and res_once.paste is not None
                self.assertEqual(res_once.session.session_key, f"codex:{sid}")
                self.assertTrue(res_once.paste.pasted)
                self.assertEqual(res_once.paste.reason, "ok")

    def test_daemon_and_doctor_forward_ghostty_split_tty_cwd_pid_to_tracker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            rt = tmp / "rt"
            proj_a = home / "repos" / "split-alpha"
            proj_b = home / "repos" / "split-beta"
            proj_a.mkdir(parents=True)
            proj_b.mkdir(parents=True)
            rt.mkdir(parents=True)

            cx_dir = home / ".codex" / "sessions" / "2026" / "11" / "14"
            cx_dir.mkdir(parents=True)
            sid_a = "aaaa9999-1111-4222-8333-000000000001"
            sid_b = "bbbb9999-1111-4222-8333-000000000002"
            f_a = cx_dir / f"rollout-2026-11-14-{sid_a}.jsonl"
            f_b = cx_dir / f"rollout-2026-11-14-{sid_b}.jsonl"
            f_a.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": sid_a, "source": "cli", "cwd": str(proj_a)}})
                + "\n"
                + json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "item_completed",
                            "item": {"type": "UserMessage", "content": [{"type": "text", "text": "正在修改 split_alpha_router.py"}]},
                        },
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            f_b.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": sid_b, "source": "cli", "cwd": str(proj_b)}})
                + "\n"
                + json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "item_completed",
                            "item": {"type": "UserMessage", "content": [{"type": "text", "text": "隔壁分屏 split_beta_worker.py"}]},
                        },
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            now = time.time()
            os.utime(f_a, (now - 120, now - 120))
            os.utime(f_b, (now - 2, now - 2))

            env = {
                "HOME": str(home),
                "XDG_RUNTIME_DIR": str(tmp / "xdg"),
                "DASHSCOPE_API_KEY": "sk-test-dummy-key-value",
            }

            def fake_subproc(cmd, *, stdin=None, input=None, capture_output=False, text=False, env=None, timeout=None, check=False, **kw):
                exe = Path(cmd[0]).name
                if exe == "pbcopy":
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if exe == "osascript":
                    script = cmd[cmd.index("-e") + 1] if "-e" in cmd and cmd.index("-e") + 1 < len(cmd) else ""
                    if script == _GHOSTTY_INPUT_SCRIPT:
                        self.assertEqual(cmd[1:3], ["-l", "JavaScript"])
                        self.assertIsNone(stdin)
                        return subprocess.CompletedProcess(cmd, 0, "ok\n", "")
                    if "focused terminal" in script:
                        out = _APPLE_SEP.join(["surf-alpha", "zsh", "/dev/ttys021", str(proj_a), "4101", "1"])
                        return subprocess.CompletedProcess(cmd, 0, out + "\n", "")
                    out = _APPLE_SEP.join(["Ghostty", GHOSTTY_BUNDLE_ID, "676", "zsh"])
                    return subprocess.CompletedProcess(cmd, 0, out + "\n", "")
                if exe == "ps" and "-t" in cmd:
                    self.assertIs(stdin, subprocess.DEVNULL)
                    t_arg = cmd[cmd.index("-t") + 1]
                    if t_arg == "ttys021":
                        return subprocess.CompletedProcess(
                            cmd, 0, b"4100 600 Ss ttys021 -zsh\n4101 4100 S+ ttys021 /Users/dev/.local/bin/codex\n", b""
                        )
                    if t_arg == "ttys022":
                        return subprocess.CompletedProcess(
                            cmd, 0, b"4200 600 Ss ttys022 -zsh\n4202 4200 S+ ttys022 /Users/dev/.local/bin/codex\n", b""
                        )
                    return subprocess.CompletedProcess(cmd, 1, b"", b"")
                if exe == "lsof" and "-p" in cmd:
                    self.assertIs(stdin, subprocess.DEVNULL)
                    pid_arg = cmd[cmd.index("-p") + 1]
                    if pid_arg == "4101":
                        return subprocess.CompletedProcess(
                            cmd, 0, f"p4101\nfcwd\nn{proj_a}\nf12\nn{f_a}\n".encode("utf-8"), b""
                        )
                    return subprocess.CompletedProcess(cmd, 1, b"", b"")
                if exe == "git":
                    return subprocess.CompletedProcess(cmd, 1, b"", b"")
                raise AssertionError(f"unexpected cmd: {cmd}")

            # 1. run_pipeline_once wires win.tty / win.cwd / win.pid into SessionTracker.sync_session
            stub_asr = _StubAsr("检查 split_alpha_router.py")
            with mock.patch("agent_voice_input.platform_macos.shutil.which", return_value="/usr/bin/mock"), _patch_macos_subproc(
                fake_subproc, global_run=True
            ):
                plat = MacOSPlatform(Config(refiner=RefinerConfig(provider="off")), env=env, cache_dir=tmp / "cache")
                tracker = SessionTracker(home_dir=home, env=env, runtime_dir=rt, proc_root=tmp / "noproc")
                res = run_pipeline_once(
                    _voiced_wav(),
                    cfg=Config(refiner=RefinerConfig(provider="off")),
                    tracker=tracker,
                    asr_provider=stub_asr,
                    refiner=create_refiner(Config(refiner=RefinerConfig(provider="off"))),
                    platform=plat,
                    dry_run=False,
                    env=env,
                )
            self.assertTrue(res.ok)
            assert res.session is not None and res.paste is not None
            self.assertEqual(res.session.match.session_id, sid_a)
            self.assertEqual(res.session.match.matched_by, "tty_ps")
            self.assertIn("split_alpha_router.py", res.session.hotwords)
            self.assertNotIn("split_beta_worker.py", res.session.hotwords)
            assert stub_asr.seen_contexts and stub_asr.seen_contexts[0] is not None
            self.assertIn("split_alpha_router.py", stub_asr.seen_contexts[0].dialog_text)
            self.assertTrue(res.paste.pasted)
            self.assertEqual(res.paste.reason, "ok")

            # 2. _cmd_doctor on Darwin forwards fg_tty / fg_cwd / fg_pid into SessionTracker.resolve_session
            fake_probe = {
                "avfoundation_ok": True,
                "configured_audio_device": "default",
                "audio_devices": ["[0] Built-in Mic"],
                "pbcopy_ok": True,
                "tmux_active": False,
                "swiftc_ok": True,
                "swiftc_bin": "/usr/bin/swiftc",
                "mac_shim_ok": True,
                "mac_shim_bin": "/tmp/mac_shim",
                "mac_shim_error": "",
                "fg_process": "Ghostty",
                "fg_surface_id": "surf-alpha",
                "fg_tty": "/dev/ttys021",
                "fg_cwd": str(proj_a),
                "fg_pid": 4101,
                "fg_title": "zsh",
                "permissions_hint": "Microphone=ok",
            }
            orig_st_init = SessionTracker
            buf = io.StringIO()
            with mock.patch("sys.platform", "darwin"), mock.patch.object(
                cli_common_mod, "_is_macbook_laptop", return_value=False
            ), mock.patch(
                "agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/opt/homebrew/bin/ffmpeg"
            ), mock.patch(
                "agent_voice_input.platform_macos.probe_macos_host", return_value=fake_probe
            ), mock.patch(
                "agent_voice_input.session_ctx.SessionTracker",
                side_effect=lambda **kw: orig_st_init(home_dir=home, proc_root=tmp / "noproc", **kw),
            ), mock.patch(
                "subprocess.run", side_effect=fake_subproc
            ), mock.patch("sys.stdout", buf):
                rc = cli_doctor_mod._cmd_doctor(Config(refiner=RefinerConfig(provider="off")), env)
            self.assertEqual(rc, 0)
            doctor_out = buf.getvalue()
            self.assertIn(f"[session]   codex:{sid_a} (tty_ps)", doctor_out)
            self.assertIn("tty=/dev/ttys021", doctor_out)

    def test_macos_terminal_whitelist_chinese_terminal_paste_and_hotkey_gate(self) -> None:
        expected_procs = {
            "terminal",
            "终端",
            "iterm2",
            "iterm",
            "wezterm",
            "wezterm-gui",
            "alacritty",
            "ghostty",
            "kitty",
            "warp",
            "hyper",
            "rio",
            "tabby",
        }
        expected_bundles = {
            GHOSTTY_BUNDLE_ID,
            "com.apple.terminal",
            "com.googlecode.iterm2",
            "com.github.wez.wezterm",
            "org.alacritty",
            "io.alacritty",
            "net.kovidgoyal.kitty",
            "dev.warp.warp-stable",
            "dev.warp.warp",
            "co.zeit.hyper",
            "com.raphaelamorim.rio",
            "org.tabby",
        }
        self.assertEqual(MACOS_TERMINALS, expected_procs)
        self.assertEqual(MACOS_TERMINAL_BUNDLE_IDS, expected_bundles)

        self.assertTrue(is_macos_terminal_window("Ghostty", GHOSTTY_BUNDLE_ID))
        self.assertTrue(is_macos_terminal_window("终端", "com.apple.Terminal"))
        self.assertTrue(is_macos_terminal_window("终端.app", ""))
        self.assertTrue(is_macos_terminal_window("LocalizedTerm", "com.apple.Terminal"))
        self.assertTrue(is_macos_terminal_window("Terminal.app", ""))
        self.assertTrue(is_macos_terminal_window("Warp.app", "dev.warp.warp-stable"))
        self.assertFalse(is_macos_terminal_window("Windows App", "com.microsoft.rdc.macos"))
        self.assertFalse(is_macos_terminal_window("Safari", "com.apple.Safari"))
        self.assertFalse(is_macos_terminal_window("", ""))

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            osa_calls: list[list[str]] = []
            hud_calls: list[str] = []
            beep_calls: list[str] = []
            rec_starts: list[bool] = []
            cancel_calls: list[int] = []
            cur_app = ["终端", "com.apple.Terminal", "601", "codex — zsh"]

            def fake_run(cmd, *, stdin=None, input=None, capture_output=False, text=False, env=None, timeout=None, check=False, **kw):
                exe = Path(cmd[0]).name
                if exe == "pbcopy":
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if exe == "osascript":
                    osa_calls.append(list(cmd))
                    script = cmd[cmd.index("-e") + 1] if "-e" in cmd and cmd.index("-e") + 1 < len(cmd) else ""
                    if 'keystroke "v"' in script:
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    if "focused terminal of selected tab of front window" in script:
                        out = _APPLE_SEP.join(["surf-g1", "codex", "/dev/ttys011", str(tmp), "701"])
                        return subprocess.CompletedProcess(cmd, 0, out + "\n", "")
                    if script == _GHOSTTY_INPUT_SCRIPT:
                        return subprocess.CompletedProcess(cmd, 0, "ok\n", "")
                    return subprocess.CompletedProcess(cmd, 0, _APPLE_SEP.join(cur_app) + "\n", "")
                if exe in ("git", "tmux", "ps"):
                    empty = "" if text else b""
                    return subprocess.CompletedProcess(cmd, 1, empty, empty)
                raise AssertionError(f"unexpected subprocess call: {cmd}")

            with mock.patch("agent_voice_input.platform_macos.shutil.which", return_value="/usr/bin/mock"), _patch_macos_subproc(
                fake_run
            ):
                plat = MacOSPlatform(
                    Config(audio=AudioConfig(beep=True), refiner=RefinerConfig(provider="off")),
                    env={"HOME": str(tmp), "AGENT_VOICE_INPUT_SWIFTC": "none"},
                    cache_dir=tmp / "cache",
                )
                plat.hud = lambda state, text="", *, duration_ms=0, **_kw: hud_calls.append(state)  # type: ignore[method-assign]
                plat.beep = lambda kind: beep_calls.append(kind)  # type: ignore[method-assign]
                plat.start_recording = lambda _rt, *, loopback=False, seq_id=None, cancel_token=None: rec_starts.append(loopback)  # type: ignore[method-assign]
                plat.stop_recording = lambda *, drain=True: (_voiced_wav(), "avfoundation")  # type: ignore[method-assign]
                plat.cancel_recording = lambda *, deadline=None: cancel_calls.append(1)  # type: ignore[method-assign]

                # 1. Chinese macOS built-in Terminal (`终端` / `com.apple.Terminal`) is allowed and pastes via Cmd+V
                zh_term_win = ForegroundWindow(0, "终端", "codex — zsh", bundle_id="com.apple.Terminal", pid=601)
                self.assertTrue(plat.is_allowed_terminal(zh_term_win))
                paste_zh = plat.deliver_text("中文系统终端粘贴", seq_id=1, origin_window=zh_term_win)
                self.assertTrue(paste_zh.pasted)
                self.assertEqual(paste_zh.reason, "ok")

                osa_calls.clear()
                hud_calls.clear()
                beep_calls.clear()
                rec_starts.clear()

                daemon = VoiceInputDaemon(
                    Config(
                        hotkey=HotkeyConfig(scope="terminals"),
                        audio=AudioConfig(beep=True),
                        refiner=RefinerConfig(provider="off"),
                    ),
                    env={"HOME": str(tmp)},
                    runtime_dir=tmp / "rt",
                    platform=plat,
                    asr_provider=_StubAsr("终端语音输入"),
                    refiner=create_refiner(Config(refiner=RefinerConfig(provider="off"))),
                    tracker=SessionTracker(home_dir=tmp, env={"HOME": str(tmp)}, runtime_dir=tmp / "rt", proc_root=tmp / "noproc"),
                )
                try:
                    # 2. Frontmost Windows App (RDP) yields as "remote_client"; Safari or empty window -> "non_terminal"
                    for non_term, exp_reason in (
                        (ForegroundWindow(0, "Windows App", "", bundle_id="com.microsoft.rdc.macos", pid=810), "remote_client"),
                        (ForegroundWindow(0, "Safari", "", bundle_id="com.apple.Safari", pid=811), "non_terminal"),
                        (ForegroundWindow(), "non_terminal"),
                    ):
                        prev_ts = daemon._last_trigger_ts
                        res_ig = daemon.handle_trigger("toggle", non_term, from_hotkey=True)
                        self.assertEqual(
                            res_ig,
                            {"ok": False, "ignored": exp_reason, "state": "idle", "seq_id": 0},
                        )
                        self.assertEqual(daemon.state, "idle")
                        self.assertEqual(daemon.seq_id, 0)
                        self.assertEqual(daemon._last_trigger_ts, prev_ts)
                        self.assertEqual(osa_calls, [])
                        self.assertEqual(hud_calls, [])
                        self.assertEqual(beep_calls, [])
                        self.assertEqual(rec_starts, [])

                    # 3. Immediately switching to Chinese `终端` (`com.apple.Terminal`) starts recording without debounce block
                    r_zh_start = daemon.handle_trigger(
                        "toggle",
                        ForegroundWindow(0, "终端", "", bundle_id="com.apple.Terminal", pid=601),
                        from_hotkey=True,
                    )
                    self.assertTrue(r_zh_start["ok"])
                    self.assertEqual(daemon.state, "recording")
                    self.assertEqual(rec_starts, [False])
                    self.assertEqual(hud_calls, ["recording"])
                    self.assertEqual(beep_calls, ["start"])

                    # 4. Active recording started in terminal, then focus switched to Windows App -> toggle stop & ptt_cancel NEVER blocked!
                    cur_app[:] = ["Windows App", "com.microsoft.rdc.macos", "810", "Win11 Remote"]
                    win_app_fg = ForegroundWindow(0, "Windows App", "Win11 Remote", bundle_id="com.microsoft.rdc.macos", pid=810)
                    daemon._last_trigger_ts = -1e9
                    r_stop = daemon.handle_trigger("toggle", win_app_fg, from_hotkey=True)
                    self.assertTrue(r_stop["ok"])
                    self.assertEqual(r_stop["state"], "recognizing")
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline and daemon.last_result.get("seq_id") != r_stop["seq_id"]:
                        time.sleep(0.02)
                    self.assertTrue(daemon.last_result["ok"])
                    self.assertFalse(daemon.last_result["pasted"])
                    self.assertEqual(daemon.last_result["paste_reason"], "focus_changed")

                    # Start in Ghostty via ptt_start, switch to Windows App, ptt_cancel cleanly cancels
                    daemon._last_trigger_ts = -1e9
                    r_ptt = daemon.handle_trigger(
                        "ptt_start",
                        ForegroundWindow(0, "Ghostty", "", bundle_id=GHOSTTY_BUNDLE_ID, pid=700),
                        from_hotkey=True,
                    )
                    self.assertTrue(r_ptt["ok"])
                    self.assertEqual(daemon.state, "recording")
                    r_cancel = daemon.handle_trigger("ptt_cancel", win_app_fg, from_hotkey=True)
                    self.assertEqual(r_cancel, {"ok": True, "state": "idle", "seq_id": r_ptt["seq_id"] + 1})
                    self.assertEqual(cancel_calls, [1])
                    self.assertEqual(daemon.state, "idle")
                finally:
                    daemon.close()

                # 5. only_in_terminals = False allows Safari while yielding Windows App unless yield_remote_desktop=False
                daemon_all = VoiceInputDaemon(
                    Config(hotkey=HotkeyConfig(scope="all"), refiner=RefinerConfig(provider="off")),
                    env={"HOME": str(tmp)},
                    runtime_dir=tmp / "rt_all",
                    platform=plat,
                    asr_provider=_StubAsr("允许任意窗口"),
                    refiner=create_refiner(Config(refiner=RefinerConfig(provider="off"))),
                    tracker=SessionTracker(home_dir=tmp, env={"HOME": str(tmp)}, runtime_dir=tmp / "rt_all", proc_root=tmp / "noproc"),
                )
                try:
                    cur_app[:] = ["Windows App", "com.microsoft.rdc.macos", "810", "Win11 Remote"]
                    r_yield = daemon_all.handle_trigger(
                        "toggle",
                        ForegroundWindow(0, "Windows App", "", bundle_id="com.microsoft.rdc.macos", pid=810),
                        from_hotkey=True,
                    )
                    self.assertEqual(r_yield["ignored"], "remote_client")
                    daemon_all.cfg.hotkey.yield_remote_desktop = False
                    r_any = daemon_all.handle_trigger(
                        "toggle",
                        ForegroundWindow(0, "Windows App", "", bundle_id="com.microsoft.rdc.macos", pid=810),
                        from_hotkey=True,
                    )
                    self.assertTrue(r_any["ok"])
                    self.assertEqual(daemon_all.state, "recording")
                finally:
                    daemon_all.close()

    def test_mac_shim_static_invariants(self) -> None:
        self.assertEqual(SHIM_SCHEMA_VERSION, 6)
        self.assertTrue(MAC_SHIM_DIR.is_dir())
        self.assertEqual(len(list_mac_shim_sources()), 8)
        src = read_mac_shim_source()
        self.assertNotIn("import Carbon", src)
        self.assertIn("AVI_INJECT_TAG", src)
        self.assertIn("paste_cmd_v", src)
        self.assertIn('"paste_clip"', src)
        self.assertIn('"deferred_paste_clip"', src)
        self.assertIn("kPbReqFlagStrict", src)
        self.assertIn("kPbStatusSensitiveClearOnly", src)
        self.assertIn("mouse_down_count", src)
        self.assertIn("final class PasteboardGuard", src)
        self.assertIn("static let defaultMaxSnapshotBytes = 10 * 1024 * 1024", src)
        self.assertIn("org.nspasteboard.TransientType", src)
        self.assertIn("org.nspasteboard.AutoGeneratedType", src)
        self.assertIn("org.nspasteboard.ConcealedType", src)
        self.assertIn("com.agentvoiceinput.transient", src)
        self.assertIn("com.agentvoiceinput.restored", src)
        self.assertIn("NSPasteboard.withUniqueName()", src)
        self.assertIn("pasteboardGuard.flushPendingRestore()", src)
        self.assertIn("CGPreflightPostEventAccess()", src)
        self.assertIn("expect_bundle_id", src)
        self.assertIn("expect_hwnd", src)
        self.assertIn("events.append(ev)", src)
        self.assertIn("import AVFoundation", src)
        self.assertIn("import CoreAudio", src)
        self.assertIn("import Security", src)
        self.assertNotIn("requestAccess", src)
        # Right Control dual compatibility: keyCode 0x3E (62) + NX_DEVICERCTLKEYMASK (0x00002000)
        self.assertIn("0x00002000", src)
        self.assertIn("0x3E", src)
        # Zero Input Monitoring TCC prompt for default modifier hotkeys + physical keyState recovery
        self.assertIn("CGPreflightListenEventAccess() || AXIsProcessTrusted()", src)
        self.assertIn(": [.flagsChanged]", src)
        self.assertIn("CGEventSource.keyState", src)
        # Non-activating capsule HUD + independent Doubao-style upper toast panel invariants
        self.assertIn(".accessory", src)
        self.assertIn(".nonactivatingPanel", src)
        self.assertIn("p.appearance = NSAppearance(named: .darkAqua)", src)
        self.assertEqual(src.count("p.appearance = NSAppearance(named: .darkAqua)"), 2)
        self.assertIn("backingAlignedRect(rect, options: .alignAllEdgesNearest)", src)
        self.assertIn("private func alignSubviewRect(", src)
        self.assertIn("private var toastPanel: NSPanel?", src)
        self.assertIn("private var toastHideWorkItem: DispatchWorkItem?", src)
        self.assertIn("ignoresMouseEvents = true", src)
        self.assertIn("hidesOnDeactivate = false", src)
        self.assertIn("orderFrontRegardless()", src)
        self.assertNotIn("makeKeyAndOrderFront", src)
        # Chord tainting, HUD bottom/top positioning, & two-layer HUD states
        self.assertIn("chordTainted", src)
        self.assertIn("ptt_cancel", src)
        self.assertIn("counterForEventType", src)
        self.assertIn('case "recognizing", "processing":', src)
        self.assertIn('case "refining":', src)
        self.assertIn('case "no_mic":', src)
        self.assertIn('case "mic_unavailable":', src)
        self.assertIn('case "mic_no_stream":', src)
        self.assertIn('case "mic_permission":', src)
        self.assertIn('case "mic_disconnected":', src)
        self.assertIn('case "audio_recovered":', src)
        self.assertIn('case "paste_failed":', src)
        self.assertIn('case "cancelled":', src)
        self.assertIn("○ 已取消", src)
        self.assertIn("autoHideMs: 1600", src)
        self.assertIn('"hold_cancel"', src)
        self.assertIn("✕ 无可用麦克风", src)
        self.assertIn("! 麦克风暂忙，请再试一次", src)
        self.assertIn("! 麦克风无音频流，请检查耳机/设备", src)
        self.assertIn("! No mic audio stream, check headset", src)
        self.assertIn("! 麦克风短暂中断，已自动恢复", src)
        self.assertIn("✕ 麦克风已断开", src)
        self.assertIn("func computeHudPillY(", src)
        self.assertIn("func computeHudToastY(", src)
        self.assertIn("func primaryScreenHeight(", src)
        self.assertIn("func cgRectToAppKit(", src)
        self.assertIn("func selectHudScreenIndex(", src)
        self.assertIn("func selectFrontmostWindowCgFrame(", src)
        self.assertNotIn("preferredWindowNumber", src)
        self.assertIn("CGWindowLevelForKey(.floatingWindow)", src)
        wp_src = (MAC_SHIM_DIR / "WindowProbe.swift").read_text(encoding="utf-8")
        hud_layout_src = (MAC_SHIM_DIR / "HudLayout.swift").read_text(encoding="utf-8")
        self_check_src = (MAC_SHIM_DIR / "SelfCheck.swift").read_text(encoding="utf-8")

        def _extract_swift_func_body(src_text: str, marker: str) -> str:
            start = src_text.index(marker)
            brace_open = src_text.index("{", start)
            depth = 0
            for idx in range(brace_open, len(src_text)):
                ch = src_text[idx]
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        return src_text[start : idx + 1]
            self.fail(f"unclosed Swift function body for {marker!r}")

        wp_no_comments = re.sub(
            r'"(?:\\.|[^"\\])*"|/\*.*?\*/|//[^\n]*',
            lambda m: m.group(0) if m.group(0).startswith('"') else "",
            wp_src,
            flags=re.S,
        )
        self.assertIn("struct CgWindowCandidate", wp_src)
        self.assertNotIn("windowNumber: Int = 0", wp_src)
        self.assertNotIn("struct CgWindowCandidate", hud_layout_src)
        self.assertNotIn("func selectFrontmostWindowCgMatch(", hud_layout_src)
        self.assertIn("let kPrimaryWindowMinSide: CGFloat = 40.0", wp_src)
        self.assertIn("let kPrimaryWindowMinArea: CGFloat = 10_000.0", wp_src)
        self.assertIn("func isPrimaryWindowBounds(", wp_src)
        self.assertIn("func selectFrontmostWindowCgMatch(", wp_src)
        self.assertIn("func selectFrontmostWindowNumber(", wp_src)
        cg_list_calls = re.findall(r"\bCGWindowListCopyWindowInfo\s*\(", wp_no_comments)
        self.assertEqual(len(cg_list_calls), 1)
        collect_body = _extract_swift_func_body(wp_no_comments, "private func collectCgWindowCandidates(")
        self.assertEqual(len(re.findall(r"\bCGWindowListCopyWindowInfo\s*\(", collect_body)), 1)
        win_num_body = _extract_swift_func_body(wp_no_comments, "func queryFrontmostWindowNumber(")
        self.assertIn("collectCgWindowCandidates(", win_num_body)
        self.assertIn("selectFrontmostWindowNumber(", win_num_body)
        ax_frame_body = _extract_swift_func_body(wp_no_comments, "private func queryWindowAxFrameOffMain(")
        self.assertIn("isPrimaryWindowBounds(", ax_frame_body)
        self.assertNotIn("size.width >= 20.0", ax_frame_body)
        cg_pid_match_body = _extract_swift_func_body(wp_no_comments, "private func queryCgFrontmostWindowMatch(")
        self.assertIn("collectCgWindowCandidates(", cg_pid_match_body)
        self.assertIn("selectFrontmostWindowCgMatch(", cg_pid_match_body)
        self.assertNotIn("AXUIElement", cg_pid_match_body)
        cg_front_match_body = _extract_swift_func_body(wp_no_comments, "func queryFrontmostWindowCgMatch(")
        self.assertIn("queryCgFrontmostWindowMatch(", cg_front_match_body)
        self.assertNotIn("AXUIElement", cg_front_match_body)
        self.assertIn("private func runWindowSelectionSelfCheck()", self_check_src)
        self.assertIn('"window_selection_checks"', self_check_src)
        self.assertIn("incident 66x20 hover appear/disappear/reappear", self_check_src)
        self.assertIn("real same-PID dual-window switch", self_check_src)
        self.assertIn("all_small_only_66x20", self_check_src)
        self.assertIn("windowless_alpha_le_0_01_only", self_check_src)
        self.assertIn("private func queryFrontmostWindowCgFrame()", wp_src)
        cg_frame_body = _extract_swift_func_body(wp_no_comments, "private func queryFrontmostWindowCgFrame()")
        self.assertIn("queryFrontmostWindowCgMatch(", cg_frame_body)
        self.assertNotIn("AXUIElement", cg_frame_body)
        self.assertIn("layoutWavePill(forceFrame: true, screenMetrics: preResolvedMetrics)", src)
        self.assertIn("kCGWindowBounds", src)
        self.assertIn("kAXPositionAttribute", src)
        self.assertIn("kAXSizeAttribute", src)
        self.assertIn("HUD screen prefers focused window on secondary over mouse on primary", src)
        self.assertIn("HUD screen anchors to floating secondary Ghostty window", src)
        self.assertIn("let effMainH = max(36.0, mainH)", src)
        self.assertIn("round(visibleMinY + 8.0)", src)
        self.assertIn("round(visibleMaxY - pillH - 14.0)", src)
        self.assertIn("round(visibleMinY + 8.0 + effMainH + 8.0)", src)
        self.assertIn("round(visibleMaxY - 14.0 - effMainH - 8.0 - toastH)", src)
        self.assertIn("func splitHudSegments(", src)
        self.assertIn("func stripOuterParens(", src)
        self.assertIn("func stripLeadingHudSymbol(", src)
        self.assertIn("func resolveHudVisualStyle(", src)
        self.assertIn("rgba(64, 18, 26, 0.98)", src)
        self.assertIn("rgba(72, 38, 12, 0.98)", src)
        self.assertIn("hudRgba(64, 18, 26, 0.98)", src)
        self.assertIn("hudRgba(16, 40, 72, 0.98)", src)
        self.assertIn("hudRgba(46, 22, 76, 0.98)", src)
        self.assertIn("hudRgba(14, 54, 36, 0.98)", src)
        self.assertIn("hudRgba(28, 32, 82, 0.98)", src)
        self.assertIn("HudRgba(r: 28.0 / 255.0, g: 28.0 / 255.0, b: 30.0 / 255.0, a: 0.96)", src)
        self.assertIn("hudRgba(200, 178, 182, 1.0)", src)
        self.assertIn("rgba(200, 178, 182, 1.0)", src)
        self.assertIn("HudRgba(r: 190.0 / 255.0, g: 195.0 / 255.0, b: 208.0 / 255.0, a: 1.0)", src)
        self.assertIn("HudRgba(r: 251.0 / 255.0, g: 191.0 / 255.0, b: 36.0 / 255.0, a: 0.52)", src)
        self.assertIn("HudRgba(r: 248.0 / 255.0, g: 113.0 / 255.0, b: 113.0 / 255.0, a: 0.55)", src)
        self.assertIn("rgba(244, 104, 114, 0.52)", src)
        self.assertIn("rgba(251, 191, 36, 0.52)", src)
        self.assertIn("recBadgeBg = rgba(255, 255, 255, 0.14)", src)
        self.assertIn("recBadgeBorder = rgba(255, 214, 220, 0.28)", src)
        self.assertIn("recBadgeTextCol = rgba(255, 241, 242, 1.0)", src)
        self.assertIn("warnBadgeBg = rgba(254, 243, 199, 0.15)", src)
        self.assertIn("warnBadgeBorder = rgba(251, 191, 36, 0.36)", src)
        self.assertIn("warnBadgeTextCol = rgba(254, 243, 199, 1.0)", src)
        self.assertIn("bv.layer?.backgroundColor = (isWarn ? Self.warnBadgeBg : Self.recBadgeBg).cgColor", src)
        self.assertIn("bv.layer?.borderColor = (isWarn ? Self.warnBadgeBorder : Self.recBadgeBorder).cgColor", src)
        self.assertIn("bl.textColor = isWarn ? Self.warnBadgeTextCol : Self.recBadgeTextCol", src)
        self.assertIn("let padR: CGFloat = hasBadge ? 10.0 : 16.0", src)
        self.assertIn("let badgePadX: CGFloat = 6.0", src)
        self.assertIn("max(20.0, ceil(badgeTextH) + 4.0)", src)
        self.assertIn("let badgeGap: CGFloat = hasBadge ? 10.0 : 0.0", src)
        self.assertIn("monospacedDigitSystemFont(ofSize: 11.5, weight: .semibold)", src)
        self.assertIn("final class StatusIconView: NSView", src)
        self.assertIn("static let mainBoxSize: CGFloat = 13.0", src)
        self.assertIn("static let toastBoxSize: CGFloat = 12.0", src)
        self.assertIn("func recordingCountdownWarnSec(", src)
        self.assertIn("func formatCountdownHint(", src)
        # 36pt Retina-scaled main capsule & 32pt toast capsule + CoreAudio & TCC read-only query
        self.assertIn("max(36.0, ceil(textH) + 12.0)", src)
        self.assertIn("max(32.0, ceil(textH) + 10.0)", src)
        self.assertNotIn("42.0", src)
        self.assertIn("ofSize: 13.5, weight: .regular", src)
        self.assertIn("ofSize: 12.5, weight: .regular", src)
        self.assertIn("barWidth: CGFloat = 2.5", src)
        self.assertIn("barGap: CGFloat = 2.5", src)
        self.assertIn("maxBarHeight: CGFloat = 15.0", src)
        self.assertIn("totalWidth: CGFloat = 42.5", src)
        self.assertIn("contentsScale = scale", src)
        self.assertIn('obj["position"] as? String', src)
        self.assertIn("func queryMicrophonePermissionInfo() -> [String: Any]", src)
        self.assertIn("AVCaptureDevice.authorizationStatus(for: .audio)", src)
        self.assertIn("SessionGetInfo(callerSecuritySession, &sid, &attrs) == errSessionSuccess", src)
        self.assertIn('"hal_ok": halOk', src)
        self.assertIn('"list_complete": listComplete', src)
        self.assertIn("halOk: false", src)
        self.assertIn("halOk: true", src)
        self.assertIn("func queryAudioInputStatus()", src)
        self.assertIn("kAudioHardwarePropertyDevices", src)
        self.assertIn("kAudioHardwarePropertyDefaultInputDevice", src)
        self.assertIn("kAudioDevicePropertyDeviceIsAlive", src)
        self.assertIn('"audio_devices_changed"', src)
        self.assertIn("func queryFrontWindowMetadata(", src)
        self.assertIn("func shouldProbeWebAreaForEventKind(", src)
        self.assertIn("func shouldProbeWebAreaTitle(", src)
        self.assertIn("func sanitizeWebAreaUrl(", src)
        self.assertIn("func selectPreferredWebAreaTitle(", src)
        self.assertIn("func selectPreferredWebAreaResult(", src)
        self.assertIn("func queryClaudeWebAreaMetadata(", src)
        self.assertIn("func isClaudeTrustedOrigin(", src)
        self.assertIn("func isStrictUuid36(", src)
        self.assertIn("kRejectedWebAreaUrl", src)
        self.assertNotIn("AXManualAccessibility", src)
        self.assertIn("CGWindowListCopyWindowInfo", src)
        self.assertIn("AXUIElementSetMessagingTimeout", src)
        self.assertIn('case "key_state":', src)
        self.assertIn("stCopiedMain", src)
        self.assertIn("stCopiedToast", src)
        self.assertNotIn("pbpaste", src)
        self.assertNotIn("import Carbon", src)
        self.assertNotIn("DispatchQueue.main.sync", src)
        self.assertIn("audioQueryQueue", src)
        self.assertIn("windowQueryQueue", src)
        self.assertIn("eventEmitQueue", src)
        self.assertIn("static let defaultMaxCaptureMs: UInt64 = 500", src)
        self.assertIn("--pasteboard-worker", src)
        self.assertIn("--audio-status", src)
        self.assertIn("private final class PasteboardWorkerClient", src)
        self.assertNotIn("CaptureRequestToken", src)
        self.assertNotIn("cancelledReqIds", src)
        self.assertNotIn("kPbReadyMagic", src)
        self.assertNotIn("kPbBeginMagic", src)
        self.assertNotIn("kPbDoneMagic", src)
        self.assertIn("kPbMaxItems = 4096", src)
        self.assertNotIn("initialObservedChangeCount", src)
        self.assertIn("resolveClaudeWebAreaDeadlineMs(", src)
        self.assertNotIn("handlePostWriteNonPost(", src)
        self.assertNotIn("recapturedNewClipboard", src)
        self.assertIn("DispatchSource.makeProcessSource(", src)
        self.assertIn("Darwin._exit(0)", src)
        self.assertIn("avi.pasteboard.worker_io", src)
        self.assertIn("Darwin.kill(targetPid, SIGKILL)", src)
        self.assertIn("Darwin.waitpid(targetPid", src)
        self.assertIn("classifyRawPasteboardItems(", src)
        self.assertNotIn("evaluatePreWriteDecision(", src)
        self.assertNotIn("lastTimedOutChangeCount", src)
        self.assertNotIn("maxRetriesOnChange", src)
        self.assertIn("armPendingRestoreTimer()", src)
        self.assertIn("shouldProbeAxForEventKind(", src)
        self.assertIn("captureCurrentReadOnly(", src)
        self.assertIn("maxCaptureMs: UInt64 = PasteboardGuard.defaultMaxCaptureMs", src)
        self.assertIn("workerKillCount", src)
        self.assertIn("autoreleasepool", src)
        self.assertIn("isStaleKeyEventTimestamp(", src)
        self.assertIn("mutating func resetForStaleEvent()", src)
        self.assertIn("engine.resetForStaleEvent()", src)
        self.assertNotIn("func writeTransientChecked(", src)
        self.assertNotIn("func writeTransientCheckedAsync(", src)
        self.assertNotIn("func writeTransientAndArm(", src)
        # In paste_cmd_v, linear pipeline runs: force_clipboard_only fast-path, one-shot captureSnapshotAsync,
        # single pre-write gate (checkFocus + isHotkeyOrModifierHeld), synchronous writeTransient + Cmd+V post
        # (zero focus3 / zero recapture / zero post-write rollback), then armPendingRestoreTimer strictly after post.
        paste_case_start = src.index('case "paste_cmd_v":')
        paste_case_end = src.index('case "hud":', paste_case_start)
        paste_case_src = src[paste_case_start:paste_case_end]
        self.assertNotIn("focus3", paste_case_src)
        self.assertIn("writePersistentFallbackIfWithinDeadline(", paste_case_src)
        self.assertIn("runManagedPastePipeline(", paste_case_src)
        self.assertIn("ev.post(tap: .cghidEventTap)", paste_case_src)
        self.assertIn('"clipboard_only"', src)
        self.assertIn('"paste_deadline_exceeded"', src)
        self.assertIn("let clearedChangeCount = pb.prepareForNewContents(with: .currentHostOnly)", src)

        pipe_start = src.index("func runManagedPastePipeline(")
        pipe_end = src.index("@main", pipe_start)
        pipe_src = src[pipe_start:pipe_end]
        self.assertNotIn("focus3", pipe_src)
        cap_call_idx = pipe_src.index("pasteboardGuard.captureSnapshotAsync(")
        gate_call_idx = pipe_src.index("executeManagedPasteGate(", cap_call_idx)
        self.assertLess(cap_call_idx, gate_call_idx)

        gate_start = src.index("func executeManagedPasteGate(")
        gate_src = src[gate_start:pipe_start]
        self.assertNotIn("focus3", gate_src)
        focus_idx = gate_src.index("let focus = checkFocus()")
        title_idx = gate_src.index("matchesPasteTitleExpectation(", focus_idx)
        held_idx = gate_src.index("isHotkeyOrModifierHeld()", title_idx)
        paste_seq_idx = gate_src.index("expectedPasteShortcutSeq", held_idx)
        key_down_idx = gate_src.index("expectedKeyDownCount", paste_seq_idx)
        mouse_down_idx = gate_src.index("expectedMouseDownCount", key_down_idx)
        write_idx = gate_src.index("pasteboardGuard.writeTransientDetailed(", mouse_down_idx)
        post_idx = gate_src.index("postCmdV()", write_idx)
        promote_idx = gate_src.index("pasteboardGuard.promotePendingRestoreToClearOnly(", post_idx)
        arm_timer_idx = gate_src.index("pasteboardGuard.armPendingRestoreTimer()", promote_idx)
        self.assertLess(focus_idx, title_idx)
        self.assertLess(title_idx, held_idx)
        self.assertLess(held_idx, paste_seq_idx)
        self.assertLess(paste_seq_idx, key_down_idx)
        self.assertLess(key_down_idx, mouse_down_idx)
        self.assertLess(mouse_down_idx, write_idx)
        self.assertLess(write_idx, post_idx)
        self.assertLess(post_idx, promote_idx)
        self.assertLess(promote_idx, arm_timer_idx)
        # item.data(forType:) must ONLY appear inside the isolated static captureCurrentReadOnly helper
        cg_src = (MAC_SHIM_DIR / "ClipboardGuard.swift").read_text(encoding="utf-8")
        pbg_start = cg_src.index("final class PasteboardGuard")
        pbg_src = cg_src[pbg_start:]
        cap_start = pbg_src.index("static func captureCurrentReadOnly(")
        cap_end = pbg_src.index("func writePersistentFallback(", cap_start)
        cap_body = pbg_src[cap_start:cap_end]
        pbg_outside_cap = pbg_src[:cap_start] + pbg_src[cap_end:]
        self.assertIn("item.data(forType:", cap_body)
        self.assertNotIn("item.data(forType:", pbg_outside_cap)
        self.assertEqual(src.count("item.data(forType:"), 1)
        self.assertIn("if screens.count <= 1", src)
        self.assertIn("queryFrontmostWindowNumber(pid:", src)
        self.assertIn("postEventsIfWithinDeadline(", src)
        self.assertIn('"key_held"', src)
        py_macos_src = (_REPO_ROOT / "src" / "agent_voice_input" / "platform_macos.py").read_text(encoding="utf-8")
        self.assertNotIn("pbpaste", py_macos_src)
        self.assertIn("SHIM_SCHEMA_VERSION = 6", py_macos_src)

    def test_macos_coreaudio_fast_fail_busy_disconnect_and_seamless_respawn(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rt = tmp / "rt"
            rt.mkdir()
            env = {"HOME": str(tmp), "AGENT_VOICE_INPUT_SWIFTC": "none"}

            # 1. audio_status.has_input == False -> zero ffmpeg subprocesses spawned, fast-fails with NoMicrophoneError
            ff_spawns_1: list[tuple[str, str]] = []
            plat_no_in = MacOSPlatform(Config(), env=env, cache_dir=tmp / "c1")
            plat_no_in._ff_rec = FfmpegWavRecorder(
                cmd_factory=lambda fmt, src: (ff_spawns_1.append((fmt, src)) or [sys.executable, "-c", "pass"])
            )
            plat_no_in._has_managed_shim = lambda: True  # type: ignore[method-assign]
            plat_no_in._shim_rpc = lambda payload, timeout_sec=0.8, **kw: (  # type: ignore[method-assign]
                {
                    "ok": True,
                    "reply": True,
                    "audio_status": {
                        "has_input": False,
                        "input_count": 0,
                        "default_uid": "",
                        "default_name": "",
                        "alive_uids": [],
                    },
                }
                if payload.get("cmd") == "audio_status"
                else {"ok": True}
            )
            with self.assertRaises(NoMicrophoneError):
                plat_no_in.start_recording(rt)
            self.assertEqual(ff_spawns_1, [])
            self.assertEqual(plat_no_in.last_audio_error, "coreaudio_no_input_device")

            # 2. has_input == True + ffmpeg fails with Input/output error (e.g. BT A2DP->HFP switch)
            # -> raises MicrophoneUnavailableError(reason_code="mic_unavailable", hud_state="mic_unavailable")
            io_err_src = "import sys; sys.stderr.write('[in#0] Error opening input: Input/output error\\n'); sys.exit(251)"
            plat_busy = MacOSPlatform(Config(), env=env, cache_dir=tmp / "c2")
            plat_busy._ff_rec = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-c", io_err_src])
            plat_busy._has_managed_shim = lambda: True  # type: ignore[method-assign]
            plat_busy._shim_rpc = lambda payload, timeout_sec=0.8, **kw: (  # type: ignore[method-assign]
                {
                    "ok": True,
                    "reply": True,
                    "audio_status": {
                        "has_input": True,
                        "input_count": 1,
                        "default_uid": "bt-earbuds:input",
                        "default_name": "FreeClip",
                        "alive_uids": ["bt-earbuds:input"],
                    },
                }
                if payload.get("cmd") == "audio_status"
                else {"ok": True}
            )
            with self.assertRaises(MicrophoneUnavailableError) as busy_ctx:
                plat_busy.start_recording(rt)
            self.assertEqual(busy_ctx.exception.reason_code, "mic_unavailable")
            self.assertEqual(busy_ctx.exception.hud_state, "mic_unavailable")

            # 3. Mid-recording audio_devices_changed (active_uid disappears) -> immediately aborts recording,
            # preserves first-half PCM, sets last_audio_error="coreaudio_device_disconnected", fires _recorder_lost_cb
            hold_src = (
                "import os, sys, time\n"
                "os.write(1, (b'\\xe8\\x0e\\x18\\xf1' * 4000))\n"  # 0.5s @ 16kHz voiced audio
                "sys.stdout.flush()\n"
                "time.sleep(10.0)\n"
            )
            lost_evt = threading.Event()
            rescued_box: list[tuple[bytes, str]] = []
            plat_drop = MacOSPlatform(Config(), env=env, cache_dir=tmp / "c3")
            plat_drop._ff_rec = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-c", hold_src])
            plat_drop._has_managed_shim = lambda: True  # type: ignore[method-assign]
            plat_drop._shim_rpc = lambda payload, timeout_sec=0.8, **kw: (  # type: ignore[method-assign]
                {
                    "ok": True,
                    "reply": True,
                    "audio_status": {
                        "has_input": True,
                        "input_count": 1,
                        "default_uid": "bt-earbuds:input",
                        "default_name": "FreeClip",
                        "alive_uids": ["bt-earbuds:input"],
                    },
                }
                if payload.get("cmd") == "audio_status"
                else {"ok": True}
            )

            def _on_lost_drop() -> None:
                rescued_box.append(plat_drop.stop_recording(drain=False))
                lost_evt.set()

            plat_drop.set_recorder_lost_callback(_on_lost_drop)
            plat_drop.start_recording(rt)
            self.assertEqual(plat_drop._active_recording_uid, "bt-earbuds:input")
            t_drop = time.monotonic()
            plat_drop._on_shim_internal_event(
                {
                    "event": "audio_devices_changed",
                    "has_input": False,
                    "input_count": 0,
                    "default_uid": "",
                    "default_name": "",
                    "alive_uids": [],
                }
            )
            self.assertTrue(lost_evt.wait(timeout=2.5))
            self.assertLess(time.monotonic() - t_drop, 1.5)
            self.assertEqual(plat_drop.last_audio_error, "coreaudio_device_disconnected")
            self.assertEqual(len(rescued_box), 1)
            rescued_wav, rescued_backend = rescued_box[0]
            self.assertEqual(rescued_backend, "avfoundation")
            self.assertEqual(len(rescued_wav), 44 + 16000)
            self.assertEqual(rescued_wav[44:52], b"\xe8\x0e\x18\xf1" * 2)

            # 4. Mid-recording transient ffmpeg exit while active_uid remains in alive_uids ->
            # seamlessly respawns ffmpeg once, concatenates both PCM segments + silence padding, fires _recorder_recovered_cb
            gen_counter = [0]
            seg1_src = (
                "import os, pathlib, sys, time\n"
                "os.write(1, b'\\x11\\x22' * 3200)\n"  # 6400 bytes PCM (0.2s)
                "sys.stdout.flush()\n"
                "gate = pathlib.Path(sys.argv[1])\n"
                "dl = time.monotonic() + 5.0\n"
                "while not gate.exists() and time.monotonic() < dl:\n"
                "    time.sleep(0.005)\n"
                "sys.stderr.write('transient HFP glitch\\n')\n"
                "sys.exit(251)\n"
            )
            seg2_src = (
                "import os, sys, time\n"
                "os.write(1, b'\\x33\\x44' * 4800)\n"  # 9600 bytes PCM (0.3s)
                "sys.stdout.flush()\n"
                "time.sleep(5.0)\n"
            )

            seen_respawn_srcs: list[str] = []
            seg1_rec_gate = tmp / "seg1_rec.gate"

            def _respawn_cmd_factory(_fmt: str, src: str) -> list[str]:
                seen_respawn_srcs.append(src)
                gen_counter[0] += 1
                if gen_counter[0] == 1:
                    return [sys.executable, "-c", seg1_src, str(seg1_rec_gate)]
                return [sys.executable, "-c", seg2_src]

            recovered_gaps: list[int] = []
            rec_evt = threading.Event()
            bogus_lost: list[int] = []
            plat_rec = MacOSPlatform(
                Config(audio=AudioConfig(tail_drain_sec=0.0)),
                env=env,
                cache_dir=tmp / "c4",
            )
            plat_rec._ff_rec = FfmpegWavRecorder(cmd_factory=_respawn_cmd_factory)
            plat_rec._has_managed_shim = lambda: True  # type: ignore[method-assign]
            plat_rec._shim_rpc = lambda payload, timeout_sec=0.8, **kw: (  # type: ignore[method-assign]
                {
                    "ok": True,
                    "reply": True,
                    "audio_status": {
                        "has_input": True,
                        "input_count": 1,
                        "default_uid": "bt-earbuds:input",
                        "default_name": "FreeClip",
                        "alive_uids": ["bt-earbuds:input"],
                    },
                }
                if payload.get("cmd") == "audio_status"
                else {"ok": True}
            )
            plat_rec.set_recorder_lost_callback(lambda: bogus_lost.append(1))
            plat_rec.set_recorder_recovered_callback(lambda gap: (recovered_gaps.append(gap), rec_evt.set()))

            plat_rec.start_recording(rt)
            seg1_rec_gate.write_text("go", encoding="utf-8")
            self.assertTrue(rec_evt.wait(timeout=2.0))
            self.assertEqual(gen_counter[0], 2)
            self.assertEqual(seen_respawn_srcs, [":default", ":FreeClip"])
            self.assertEqual(bogus_lost, [])
            self.assertEqual(len(recovered_gaps), 1)
            self.assertGreaterEqual(recovered_gaps[0], 0)

            merged_wav, merged_backend = plat_rec.stop_recording(drain=False)
            self.assertEqual(merged_backend, "avfoundation")
            self.assertEqual(plat_rec.last_audio_error, "")
            expected_pad = (min(30000, recovered_gaps[0]) * 32) & ~1
            merged_pcm = merged_wav[44:]
            self.assertEqual(len(merged_pcm), 6400 + expected_pad + 9600)
            self.assertEqual(merged_pcm[:6400], b"\x11\x22" * 3200)
            if expected_pad > 0:
                self.assertEqual(merged_pcm[6400 : 6400 + expected_pad], b"\x00" * expected_pad)
            self.assertEqual(merged_pcm[-9600:], b"\x33\x44" * 4800)

            # 5. No silent drift to another mic B when default_uid changed mid-recording, AND immediate-EOF on
            # respawned child reports lost instead of false recovered!
            drift_gen = [0]
            seg1_drift_gate = tmp / "seg1_drift.gate"
            plat_drift = MacOSPlatform(Config(audio=AudioConfig(tail_drain_sec=0.0)), env=env, cache_dir=tmp / "c5")
            plat_drift._ff_rec = FfmpegWavRecorder(
                cmd_factory=lambda _f, _s: (
                    drift_gen.__setitem__(0, drift_gen[0] + 1)
                    or (
                        [sys.executable, "-c", seg1_src, str(seg1_drift_gate)]
                        if drift_gen[0] == 1
                        else [sys.executable, "-c", seg2_src]
                    )
                )
            )
            plat_drift._has_managed_shim = lambda: True  # type: ignore[method-assign]
            cur_def = ["mic-a:input"]
            plat_drift._shim_rpc = lambda payload, timeout_sec=0.8, **kw: (  # type: ignore[method-assign]
                {
                    "ok": True,
                    "reply": True,
                    "audio_status": {
                        "has_input": True,
                        "input_count": 2,
                        "default_uid": cur_def[0],
                        "default_name": "Mic",
                        "alive_uids": ["mic-a:input", "mic-b:input"],
                    },
                }
                if payload.get("cmd") == "audio_status"
                else {"ok": True}
            )
            drift_lost = threading.Event()
            plat_drift.set_recorder_lost_callback(drift_lost.set)
            plat_drift.start_recording(rt)
            cur_def[0] = "mic-b:input"  # Default switched to B while A is still in alive_uids
            seg1_drift_gate.write_text("go", encoding="utf-8")
            self.assertTrue(drift_lost.wait(timeout=2.0))
            self.assertEqual(drift_gen[0], 1)  # Must NOT respawn onto mic-b!
            wav_drift, _ = plat_drift.stop_recording(drain=False)
            self.assertEqual(wav_drift[44:], b"\x11\x22" * 3200)

            imm_eof_gen = [0]
            seg1_imm_gate = tmp / "seg1_imm.gate"
            imm_eof_seg2 = (
                "import os, sys\n"
                "os.write(1, b'\\x55\\x66' * 100)\n"
                "sys.stdout.flush()\n"
                "sys.exit(1)\n"
            )
            plat_imm = MacOSPlatform(Config(audio=AudioConfig(tail_drain_sec=0.0)), env=env, cache_dir=tmp / "c6")
            plat_imm._ff_rec = FfmpegWavRecorder(
                cmd_factory=lambda _f, _s: (
                    imm_eof_gen.__setitem__(0, imm_eof_gen[0] + 1)
                    or (
                        [sys.executable, "-c", seg1_src, str(seg1_imm_gate)]
                        if imm_eof_gen[0] == 1
                        else [sys.executable, "-c", imm_eof_seg2]
                    )
                )
            )
            plat_imm._has_managed_shim = lambda: True  # type: ignore[method-assign]
            plat_imm._shim_rpc = plat_rec._shim_rpc  # type: ignore[method-assign]
            imm_lost = threading.Event()
            imm_false_rec: list[int] = []
            plat_imm.set_recorder_lost_callback(imm_lost.set)
            plat_imm.set_recorder_recovered_callback(imm_false_rec.append)
            plat_imm.start_recording(rt)
            seg1_imm_gate.write_text("go", encoding="utf-8")
            self.assertTrue(imm_lost.wait(timeout=2.0))
            self.assertEqual(imm_false_rec, [])
            wav_imm, _ = plat_imm.stop_recording(drain=False)
            self.assertGreaterEqual(len(wav_imm), 44 + 6400)

            # 6. Post-start live CoreAudio verification catches default switch during start() even before
            # audio_devices_changed event is consumed, AND late EOF during post_st RPC is never swallowed.
            switch_rpc_calls = [0]
            seg1_post_sw_gate = tmp / "seg1_post_sw.gate"
            plat_post_sw = MacOSPlatform(Config(audio=AudioConfig(tail_drain_sec=0.0)), env=env, cache_dir=tmp / "c7")
            plat_post_sw._ff_rec = FfmpegWavRecorder(
                cmd_factory=lambda _f, _s: (
                    [sys.executable, "-c", seg1_src, str(seg1_post_sw_gate)]
                    if switch_rpc_calls[0] <= 1
                    else [sys.executable, "-c", seg2_src]
                )
            )
            plat_post_sw._has_managed_shim = lambda: True  # type: ignore[method-assign]

            def _post_switch_rpc(payload: dict[str, object], timeout_sec: float = 0.8, **kw: object) -> dict[str, object]:
                if payload.get("cmd") != "audio_status":
                    return {"ok": True}
                switch_rpc_calls[0] += 1
                # Call 1 (start_recording) & Call 2 (pre-respawn): mic-a ("MicA"); Call 3 (post-respawn): switched to mic-b!
                is_after_respawn = switch_rpc_calls[0] >= 3
                return {
                    "ok": True,
                    "reply": True,
                    "audio_status": {
                        "has_input": True,
                        "input_count": 2,
                        "default_uid": "mic-b:input" if is_after_respawn else "mic-a:input",
                        "default_name": "MicB" if is_after_respawn else "MicA",
                        "default_name_unique": True,
                        "alive_uids": ["mic-a:input", "mic-b:input"],
                        "uid_names": {"mic-a:input": "MicA", "mic-b:input": "MicB"},
                    },
                }

            plat_post_sw._shim_rpc = _post_switch_rpc  # type: ignore[method-assign]
            post_sw_lost = threading.Event()
            post_sw_false_rec: list[int] = []
            plat_post_sw.set_recorder_lost_callback(post_sw_lost.set)
            plat_post_sw.set_recorder_recovered_callback(post_sw_false_rec.append)
            plat_post_sw.start_recording(rt)
            seg1_post_sw_gate.write_text("go", encoding="utf-8")
            self.assertTrue(post_sw_lost.wait(timeout=2.5))
            self.assertEqual(post_sw_false_rec, [])
            self.assertEqual(plat_post_sw.last_audio_error, "coreaudio_default_input_switched")
            wav_post_sw, _ = plat_post_sw.stop_recording(drain=False)
            self.assertEqual(wav_post_sw[44:], b"\x11\x22" * 3200)

            # Late EOF arriving AFTER 0.08s wait while post_st RPC is in flight must not be swallowed
            late_exit_gate = tmp / "late_eof_go"
            late_eof_seg2 = (
                "import os, pathlib, sys, time\n"
                "os.write(1, b'\\x77\\x88' * 200)\n"
                "sys.stdout.flush()\n"
                f"gate = pathlib.Path({str(late_exit_gate)!r})\n"
                "deadline = time.monotonic() + 2.0\n"
                "while not gate.exists() and time.monotonic() < deadline:\n"
                "    time.sleep(0.005)\n"
                "sys.exit(1)\n"
            )
            late_gen = [0]
            late_rpc_calls = [0]
            seg1_late_gate = tmp / "seg1_late.gate"
            plat_late = MacOSPlatform(Config(audio=AudioConfig(tail_drain_sec=0.0)), env=env, cache_dir=tmp / "c8")
            plat_late._ff_rec = FfmpegWavRecorder(
                cmd_factory=lambda _f, _s: (
                    late_gen.__setitem__(0, late_gen[0] + 1)
                    or (
                        [sys.executable, "-c", seg1_src, str(seg1_late_gate)]
                        if late_gen[0] == 1
                        else [sys.executable, "-c", late_eof_seg2]
                    )
                )
            )
            plat_late._has_managed_shim = lambda: True  # type: ignore[method-assign]

            def _slow_post_rpc(payload: dict[str, object], timeout_sec: float = 0.8, **kw: object) -> dict[str, object]:
                if payload.get("cmd") == "audio_status":
                    late_rpc_calls[0] += 1
                    if late_rpc_calls[0] >= 3:
                        late_exit_gate.write_text("go", encoding="utf-8")
                        wait_dl = time.monotonic() + 3.0
                        while time.monotonic() < wait_dl:
                            sess = plat_late._cur_session
                            if sess is not None and (sess.pending_exit or not sess.rec.is_running):
                                break
                            time.sleep(0.005)
                return plat_rec._shim_rpc(payload, timeout_sec=timeout_sec)

            plat_late._shim_rpc = _slow_post_rpc  # type: ignore[method-assign]
            late_lost = threading.Event()
            late_false_rec: list[int] = []
            plat_late.set_recorder_lost_callback(late_lost.set)
            plat_late.set_recorder_recovered_callback(late_false_rec.append)
            plat_late.start_recording(rt)
            seg1_late_gate.write_text("go", encoding="utf-8")
            self.assertTrue(late_lost.wait(timeout=2.5))
            self.assertEqual(late_false_rec, [])
            _, _ = plat_late.stop_recording(drain=False)

            # 7. >1.5s recovery gap pads full actual silence without 1500ms truncation, AND busy timeout isolates sessions
            long_gap_gen = [0]
            seg1_lgap_gate = tmp / "seg1_lgap.gate"
            plat_lgap = MacOSPlatform(Config(audio=AudioConfig(tail_drain_sec=0.0)), env=env, cache_dir=tmp / "c9")
            plat_lgap._ff_rec = FfmpegWavRecorder(
                cmd_factory=lambda _f, _s: (
                    long_gap_gen.__setitem__(0, long_gap_gen[0] + 1)
                    or (
                        [sys.executable, "-c", seg1_src, str(seg1_lgap_gate)]
                        if long_gap_gen[0] == 1
                        else [sys.executable, "-c", seg2_src]
                    )
                )
            )
            plat_lgap._has_managed_shim = lambda: True  # type: ignore[method-assign]
            lgap_calls = [0]
            lgap_mono_offset = [0.0]
            real_mono_lgap = time.monotonic

            def _shifted_mono_lgap() -> float:
                return real_mono_lgap() + lgap_mono_offset[0]

            def _delayed_pre_rpc(payload: dict[str, object], timeout_sec: float = 0.8, **kw: object) -> dict[str, object]:
                if payload.get("cmd") == "audio_status":
                    lgap_calls[0] += 1
                    if lgap_calls[0] == 2:
                        lgap_mono_offset[0] += 1.65
                return plat_rec._shim_rpc(payload, timeout_sec=timeout_sec)

            plat_lgap._shim_rpc = _delayed_pre_rpc  # type: ignore[method-assign]
            lgap_vals: list[int] = []
            lgap_evt = threading.Event()
            plat_lgap.set_recorder_recovered_callback(lambda g: (lgap_vals.append(g), lgap_evt.set()))
            with mock.patch("time.monotonic", side_effect=_shifted_mono_lgap):
                plat_lgap.start_recording(rt)
                seg1_lgap_gate.write_text("go", encoding="utf-8")
                self.assertTrue(lgap_evt.wait(timeout=4.0))
                self.assertGreater(lgap_vals[0], 1520)
                wav_lgap, _ = plat_lgap.stop_recording(drain=False)
            self.assertEqual(len(wav_lgap[44:]), 6400 + ((lgap_vals[0] * 32) & ~1) + 9600)

            # Session isolation under busy timeout: stuck old recovery cannot leak PCM or stop a newly started session
            block_enter = threading.Event()
            block_release = threading.Event()
            iso_gen = [0]
            seg1_iso_gate = tmp / "seg1_iso.gate"
            plat_iso = MacOSPlatform(Config(audio=AudioConfig(tail_drain_sec=0.0)), env=env, cache_dir=tmp / "c10")
            plat_iso._busy_wait_timeout_sec = 0.08
            plat_iso._ff_rec = FfmpegWavRecorder(
                cmd_factory=lambda _f, _s: (
                    iso_gen.__setitem__(0, iso_gen[0] + 1)
                    or (
                        [sys.executable, "-c", seg1_src, str(seg1_iso_gate)]
                        if iso_gen[0] == 1
                        else [sys.executable, "-c", seg2_src]
                    )
                )
            )
            plat_iso._has_managed_shim = lambda: True  # type: ignore[method-assign]
            iso_rpc_calls = [0]

            def _blocking_rpc(payload: dict[str, object], timeout_sec: float = 0.8, **kw: object) -> dict[str, object]:
                if payload.get("cmd") == "audio_status":
                    iso_rpc_calls[0] += 1
                    if iso_rpc_calls[0] == 2:
                        block_enter.set()
                        block_release.wait(timeout=3.0)
                return plat_rec._shim_rpc(payload, timeout_sec=timeout_sec)

            plat_iso._shim_rpc = _blocking_rpc  # type: ignore[method-assign]
            plat_iso.start_recording(rt)
            old_sess = plat_iso._cur_session
            self.assertIsNotNone(old_sess)
            assert old_sess is not None
            seg1_iso_gate.write_text("go", encoding="utf-8")
            self.assertTrue(block_enter.wait(timeout=3.0))
            # stop_recording times out explicitly instead of touching busy recorder or leaving orphaned cache
            wav_to, _ = plat_iso.stop_recording(drain=False)
            self.assertEqual(wav_to, b"")
            self.assertEqual(plat_iso.last_audio_error, "recorder_busy_timeout")
            self.assertIsNone(plat_iso._cur_session)
            # Starting a new session while old session is still blocked allocates an isolated recorder
            plat_iso.start_recording(rt)
            new_sess = plat_iso._cur_session
            self.assertIsNotNone(new_sess)
            assert new_sess is not None
            self.assertTrue(new_sess.rec.is_running)
            block_release.set()
            with plat_iso._rec_cond:
                self.assertTrue(
                    plat_iso._rec_cond.wait_for(lambda: not old_sess.busy, timeout=3.0),
                    "old recovery task did not finish after block_release",
                )
            # Unblocked old task must NOT have stopped new_sess.rec!
            self.assertTrue(new_sess.rec.is_running)
            wav_new, _ = plat_iso.stop_recording(drain=False)
            self.assertEqual(wav_new[44:], b"\x33\x44" * 4800)

            # 8. Slow post-respawn RPC while seg2 keeps streaming uses first_chunk_ts (no double-counted gap)
            seg2_fc_gates = [tmp / f"seg2_fc_{idx}.gate" for idx in range(3)]
            streaming_seg2 = (
                "import os, pathlib, sys, time\n"
                "os.write(1, b'\\x55\\x66' * 400)\n"
                "for p in sys.argv[1:]:\n"
                "    gate = pathlib.Path(p)\n"
                "    dl = time.monotonic() + 15.0\n"
                "    while not gate.exists() and time.monotonic() < dl:\n"
                "        time.sleep(0.01)\n"
                "    if gate.exists():\n"
                "        os.write(1, b'\\x55\\x66' * 400)\n"
                "time.sleep(30.0)\n"
            )
            fc_gen = [0]
            fc_rpc = [0]
            fc_mono_offset = [0.0]
            fc_ts_spread_ok = [False]
            real_mono_fc = time.monotonic

            def _shifted_mono_fc() -> float:
                return real_mono_fc() + fc_mono_offset[0]

            seg1_fc_gate = tmp / "seg1_fc.gate"
            plat_fc = MacOSPlatform(Config(audio=AudioConfig(tail_drain_sec=0.0)), env=env, cache_dir=tmp / "c11")
            plat_fc._ff_rec = FfmpegWavRecorder(
                cmd_factory=lambda _f, _s: (
                    fc_gen.__setitem__(0, fc_gen[0] + 1)
                    or (
                        [sys.executable, "-c", seg1_src, str(seg1_fc_gate)]
                        if fc_gen[0] == 1
                        else [sys.executable, "-u", "-c", streaming_seg2, *[str(g) for g in seg2_fc_gates]]
                    )
                )
            )
            plat_fc._has_managed_shim = lambda: True  # type: ignore[method-assign]

            def _slow_post_for_fc(payload: dict[str, object], timeout_sec: float = 0.8, **kw: object) -> dict[str, object]:
                if payload.get("cmd") == "audio_status":
                    fc_rpc[0] += 1
                    if fc_rpc[0] == 3:
                        # Advance clock in three +0.50s steps (< 1.2s stall watchdog each) while releasing gated
                        # seg2 chunks so last_chunk_ts and monotonic() jump >= +1.40s while first_chunk_ts stays anchored.
                        sess_fc = plat_fc._cur_session
                        if sess_fc is not None:
                            for idx, target_spread in enumerate((0.45, 0.95, 1.40)):
                                fc_mono_offset[0] += 0.50
                                seg2_fc_gates[idx].write_text("go", encoding="utf-8")
                                dl_chunk = real_mono_fc() + 3.0
                                while real_mono_fc() < dl_chunk:
                                    fts = sess_fc.rec.first_chunk_ts or 0.0
                                    lts = sess_fc.rec.last_chunk_ts or 0.0
                                    if fts > 0.0 and (lts - fts) >= target_spread:
                                        break
                                    time.sleep(0.005)
                            fts = sess_fc.rec.first_chunk_ts or 0.0
                            lts = sess_fc.rec.last_chunk_ts or 0.0
                            fc_ts_spread_ok[0] = fts > 0.0 and (lts - fts) >= 1.40
                return plat_rec._shim_rpc(payload, timeout_sec=timeout_sec)

            plat_fc._shim_rpc = _slow_post_for_fc  # type: ignore[method-assign]
            fc_gaps: list[int] = []
            fc_evt = threading.Event()
            plat_fc.set_recorder_recovered_callback(lambda g: (fc_gaps.append(g), fc_evt.set()))
            try:
                with mock.patch("time.monotonic", side_effect=_shifted_mono_fc):
                    plat_fc.start_recording(rt)
                    seg1_fc_gate.write_text("go", encoding="utf-8")
                    self.assertTrue(fc_evt.wait(timeout=6.0))
                    self.assertTrue(
                        fc_ts_spread_ok[0],
                        "streaming seg2 did not advance last_chunk_ts >= 1.40s past first_chunk_ts",
                    )
                    # True startup gap stays well below the +1500ms post_st RPC / later streaming shift
                    # even under 4-worker CI subprocess jitter!
                    self.assertLess(fc_gaps[0], 1300)
                    _, _ = plat_fc.stop_recording(drain=False)
            finally:
                plat_fc.close()

    def test_macos_clt_check_first_run_progress_and_xcode_license_hint(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cache_dir = tmp / "clt_cache"

            # 1. DEVELOPER_DIR validation without invoking xcode-select
            dev_dir = tmp / "FakeXcode.app" / "Contents" / "Developer"
            dev_dir.mkdir(parents=True)
            self.assertEqual(check_macos_clt_ready({"DEVELOPER_DIR": str(dev_dir)}), (True, ""))
            ok_bad_dev, err_bad_dev = check_macos_clt_ready({"DEVELOPER_DIR": str(tmp / "missing_dev")})
            self.assertFalse(ok_bad_dev)
            self.assertIn("xcode-select --install", err_bad_dev)

            # 2. Missing CLT when using /usr/bin/swiftc stub: NEVER invokes /usr/bin/swiftc (no GUI modal!)
            fake_xs = tmp / "xcode-select"
            fake_xs.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(2)\n", encoding="utf-8")
            fake_xs.chmod(0o755)
            subproc_calls: list[list[str]] = []

            def spy_run(cmd, *a, **kw):
                subproc_calls.append(list(cmd))
                if Path(cmd[0]).name == "xcode-select":
                    return subprocess.CompletedProcess(cmd, 2, "", "xcode-select: error: unable to get active developer directory\n")
                raise AssertionError(f"/usr/bin/swiftc stub MUST NOT be invoked when CLT is missing: {cmd}")

            err_buf = io.StringIO()
            orig_isfile = os.path.isfile
            with (
                mock.patch(
                    "agent_voice_input.platform_macos.os.path.isfile",
                    side_effect=lambda p: str(p) == str(fake_xs) or (str(p) != "/usr/bin/xcode-select" and orig_isfile(p)),
                ),
                mock.patch("agent_voice_input.platform_macos.os.access", return_value=True),
                mock.patch("agent_voice_input.platform_macos.shutil.which", side_effect=lambda n, path=None: str(fake_xs) if n == "xcode-select" else None),
                mock.patch("agent_voice_input.platform_macos.subprocess.run", side_effect=spy_run),
                mock.patch("sys.stderr", err_buf),
            ):
                b_clt, e_clt = compile_mac_shim(
                    env={"HOME": str(tmp), "PATH": str(tmp)},
                    cache_dir=cache_dir,
                    swiftc_bin="/usr/bin/swiftc",
                    announce=True,
                )
            self.assertIsNone(b_clt)
            self.assertIn("xcode-select --install", e_clt)
            self.assertIn("agent-voice-input restart", e_clt)
            self.assertEqual(len(subproc_calls), 1)
            self.assertEqual(Path(subproc_calls[0][0]).name, "xcode-select")
            # No misleading "Compiling..." progress when CLT is missing
            self.assertEqual(err_buf.getvalue(), "")

            # 3. Cold compile with announce=True emits clear stderr progress once; warm cache hit stays silent
            fake_swift = tmp / "prog_shim.swift"
            fake_swift.write_text("// cold-compile-test\n", encoding="utf-8")
            fake_swiftc = tmp / "prog_swiftc"
            fake_swiftc.write_text(
                f"#!{sys.executable}\n"
                "import os, pathlib, sys\n"
                "if 'UNACCEPTED_LICENSE' in os.environ:\n"
                "    sys.stderr.write('Agreeing to the Xcode/iOS license requires admin privileges, please run \"sudo xcodebuild -license\"\\n')\n"
                "    sys.exit(69)\n"
                "out = pathlib.Path(sys.argv[sys.argv.index('-o') + 1])\n"
                "out.write_text('#!/bin/sh\\necho ok\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            fake_swiftc.chmod(0o755)

            # Unaccepted Xcode license appends non-interactive `sudo xcodebuild -license accept` hint
            b_lic, e_lic = compile_mac_shim(
                env={"HOME": str(tmp), "UNACCEPTED_LICENSE": "1"},
                cache_dir=cache_dir,
                swift_source=fake_swift,
                swiftc_bin=str(fake_swiftc),
            )
            self.assertIsNone(b_lic)
            self.assertIn("sudo xcodebuild -license accept", e_lic)

            cold_out, cold_err = io.StringIO(), io.StringIO()
            with mock.patch("sys.stdout", cold_out), mock.patch("sys.stderr", cold_err):
                b_cold, e_cold = compile_mac_shim(
                    env={"HOME": str(tmp)},
                    cache_dir=cache_dir,
                    swift_source=fake_swift,
                    swiftc_bin=str(fake_swiftc),
                    announce=True,
                )
            self.assertIsNotNone(b_cold)
            self.assertEqual(e_cold, "")
            self.assertEqual(cold_out.getvalue(), "")
            self.assertIn("Compiling native macOS helper (first run, may take 5-15s)", cold_err.getvalue())
            self.assertIn("Native macOS helper ready", cold_err.getvalue())

            warm_err = io.StringIO()
            with mock.patch("sys.stderr", warm_err):
                b_warm, e_warm = compile_mac_shim(
                    env={"HOME": str(tmp)},
                    cache_dir=cache_dir,
                    swift_source=fake_swift,
                    swiftc_bin=str(fake_swiftc),
                    announce=True,
                )
            self.assertEqual(b_warm, b_cold)
            self.assertEqual(e_warm, "")
            self.assertEqual(warm_err.getvalue(), "")

            # 4. _cmd_doctor clearly reports MISSING CLT when clt_ok is False
            fake_probe_noclts = {
                "avfoundation_ok": True,
                "audio_devices": ["[0] Built-in Mic"],
                "configured_audio_device": ":default",
                "pbcopy_ok": True,
                "tmux_active": False,
                "clt_ok": False,
                "clt_error": "Xcode Command Line Tools not installed",
                "swiftc_ok": False,
                "swiftc_bin": "/usr/bin/swiftc",
                "mac_shim_ok": False,
                "mac_shim_bin": "",
                "mac_shim_error": "Xcode Command Line Tools not installed; run 'xcode-select --install'",
                "fg_process": "Ghostty",
                "fg_title": "zsh",
                "permissions_hint": "Microphone -> terminal",
            }
            doc_buf = io.StringIO()
            with (
                mock.patch("sys.platform", "darwin"),
                mock.patch("agent_voice_input.platform_macos.probe_macos_host", return_value=fake_probe_noclts),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/opt/homebrew/bin/ffmpeg"),
                mock.patch("sys.stdout", doc_buf),
            ):
                cli_doctor_mod._cmd_doctor(Config(refiner=RefinerConfig(provider="off")), {"HOME": str(tmp), "DASHSCOPE_API_KEY": "sk-doc"})
            self.assertIn("MISSING CLT (run 'xcode-select --install')", doc_buf.getvalue())

    def test_macos_mic_permission_classification_precheck_and_first_prompt_loop(self) -> None:
        # 1. Full matrix of classify_macos_mic_permission
        ssh_env = {"SSH_CONNECTION": "10.0.0.2 51234 10.0.0.1 22", "SSH_TTY": "/dev/ttys904"}
        self.assertIsNone(
            classify_macos_mic_permission(
                {"mic_auth": "authorized", "has_graphic_session": False, "is_remote_session": True},
                ssh_env,
            )
        )
        err_denied = classify_macos_mic_permission({"mic_auth": "denied", "has_graphic_session": True}, {})
        assert err_denied is not None
        self.assertEqual((err_denied.reason_code, err_denied.hud_state), ("mic_permission", "mic_permission"))
        self.assertIn("System Settings -> Privacy & Security -> Microphone", str(err_denied))

        err_restr = classify_macos_mic_permission({"mic_auth": "restricted"}, {})
        assert err_restr is not None
        self.assertEqual((err_restr.reason_code, err_restr.hud_state), ("mic_permission", "mic_permission"))
        self.assertIn("restricted", str(err_restr))

        err_non_gui = classify_macos_mic_permission(
            {"mic_auth": "not_determined", "has_graphic_session": False, "is_remote_session": True},
            {},
        )
        assert err_non_gui is not None
        self.assertEqual((err_non_gui.reason_code, err_non_gui.hud_state), ("mic_permission", "mic_permission"))
        self.assertIn("agent-voice-input restart", str(err_non_gui))

        # SSH/remote session with mic_auth=not_determined MUST warn even when has_graphic_session=True (M3 fix)
        err_ssh_gui = classify_macos_mic_permission(
            {"mic_auth": "not_determined", "has_graphic_session": True, "is_remote_session": True},
            ssh_env,
        )
        assert err_ssh_gui is not None
        self.assertEqual((err_ssh_gui.reason_code, err_ssh_gui.hud_state), ("mic_permission", "mic_permission"))
        err_remote_only = classify_macos_mic_permission(
            {"mic_auth": "not_determined", "has_graphic_session": True, "is_remote_session": True},
            {},
        )
        assert err_remote_only is not None
        self.assertEqual(err_remote_only.reason_code, "mic_permission")
        err_ssh_env_only = classify_macos_mic_permission(
            {"mic_auth": "not_determined", "has_graphic_session": True, "is_remote_session": False},
            ssh_env,
        )
        assert err_ssh_env_only is not None
        self.assertEqual(err_ssh_env_only.reason_code, "mic_permission")
        # Local non-remote GUI session with not_determined still allows triggering first TCC prompt
        self.assertIsNone(
            classify_macos_mic_permission(
                {"mic_auth": "not_determined", "has_graphic_session": True, "is_remote_session": False},
                {},
            )
        )

        # Fallback when has_graphic_session is missing or non-bool: SSH env vars block, clean env allows
        for ssh_k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"):
            err_fb = classify_macos_mic_permission({"mic_auth": "not_determined"}, {ssh_k: "non-empty"})
            assert err_fb is not None
            self.assertEqual(err_fb.reason_code, "mic_permission")
        err_non_bool = classify_macos_mic_permission(
            {"mic_auth": "not_determined", "has_graphic_session": "true"},
            {"SSH_CLIENT": "10.0.0.2 51234 22"},
        )
        assert err_non_bool is not None
        self.assertEqual(err_non_bool.reason_code, "mic_permission")
        self.assertIsNone(classify_macos_mic_permission({"mic_auth": "not_determined"}, {}))
        self.assertIsNone(classify_macos_mic_permission({"mic_auth": "unknown"}, ssh_env))
        self.assertIsNone(classify_macos_mic_permission(None, ssh_env))

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rt = tmp / "rt"
            rt.mkdir()
            env = {"HOME": str(tmp), "AGENT_VOICE_INPUT_SWIFTC": "none"}

            # Verify compile_mac_shim links AVFoundation and Security frameworks with 180s cold-compile timeout
            seen_swiftc_argv: list[list[str]] = []
            seen_swiftc_timeouts: list[object] = []
            fake_swift = tmp / "fw_shim.swift"
            fake_swift.write_text("// fw-check\n", encoding="utf-8")

            def _spy_swiftc_run(cmd, **_kw):
                seen_swiftc_argv.append(list(cmd))
                out = Path(cmd[cmd.index("-o") + 1])
                out.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")

                class _FakeCompileProc:
                    returncode = 0
                    stdout = None
                    stderr = None

                    def poll(self):
                        return 0

                    def communicate(self, timeout=None):
                        seen_swiftc_timeouts.append(timeout)
                        return "", ""

                return _FakeCompileProc()

            with mock.patch("agent_voice_input.platform_macos.subprocess.Popen", side_effect=_spy_swiftc_run):
                b_fw, e_fw = compile_mac_shim(
                    env={"HOME": str(tmp)},
                    cache_dir=tmp / "fw_cache",
                    swift_source=fake_swift,
                    swiftc_bin="/opt/custom/swiftc",
                )
            self.assertIsNotNone(b_fw)
            self.assertEqual(e_fw, "")
            self.assertEqual(len(seen_swiftc_argv), 1)
            self.assertEqual(len(seen_swiftc_timeouts), 1)
            self.assertGreater(float(seen_swiftc_timeouts[0]), 175.0)
            self.assertLessEqual(float(seen_swiftc_timeouts[0]), 180.0)
            self.assertIn("AVFoundation", seen_swiftc_argv[0])
            self.assertIn("Security", seen_swiftc_argv[0])

            # 2. MacOSPlatform.start_recording precheck priority & live status refresh
            ff_spawns: list[tuple[str, str]] = []
            ok_pcm_src = "import os, time; os.write(1, b'\\x01\\x00' * 320); time.sleep(1.0)"
            cur_audio_st: dict[str, object] = {
                "hal_ok": True,
                "has_input": False,
                "input_count": 0,
                "default_uid": "",
                "default_name": "",
                "alive_uids": [],
                "mic_auth": "denied",
                "has_graphic_session": True,
            }
            plat_pre = MacOSPlatform(Config(), env=env, cache_dir=tmp / "c_pre")
            plat_pre._ff_rec = FfmpegWavRecorder(
                cmd_factory=lambda fmt, src: (ff_spawns.append((fmt, src)) or [sys.executable, "-c", ok_pcm_src])
            )
            plat_pre._has_managed_shim = lambda: True  # type: ignore[method-assign]
            plat_pre._shim_rpc = lambda payload, timeout_sec=0.8, **_kw: (  # type: ignore[method-assign]
                {"ok": True, "reply": True, "audio_status": dict(cur_audio_st)}
                if payload.get("cmd") == "audio_status"
                else {"ok": True}
            )

            # 2a. hal_ok=True, has_input=False, mic_auth="denied" -> no_mic wins (hardware enumerated, zero mics)
            with self.assertRaises(NoMicrophoneError):
                plat_pre.start_recording(rt)
            self.assertEqual(ff_spawns, [])
            self.assertEqual(plat_pre.last_audio_error, "coreaudio_no_input_device")

            # 2b. hal_ok=False, has_input=False, mic_auth="denied" -> mic_permission wins over HAL failure
            cur_audio_st.update(hal_ok=False, has_input=False, mic_auth="denied")
            with self.assertRaises(MicrophoneUnavailableError) as cm_perm:
                plat_pre.start_recording(rt)
            self.assertEqual(cm_perm.exception.reason_code, "mic_permission")
            self.assertEqual(cm_perm.exception.hud_state, "mic_permission")
            self.assertEqual(ff_spawns, [])
            self.assertEqual(plat_pre.last_audio_error, "macos_mic_permission")

            # 2c. hal_ok=False, has_input=False, mic_auth="authorized" -> falls through to NoMicrophoneError
            cur_audio_st.update(hal_ok=False, has_input=False, mic_auth="authorized")
            with self.assertRaises(NoMicrophoneError):
                plat_pre.start_recording(rt)
            self.assertEqual(ff_spawns, [])

            # 2d. First denied, then user enables permission in System Settings -> live query refreshes and starts!
            cur_audio_st.update(
                hal_ok=True,
                has_input=True,
                input_count=1,
                default_uid="built-in:mic",
                default_name="MacBook Pro Microphone",
                alive_uids=["built-in:mic"],
                mic_auth="denied",
            )
            with self.assertRaises(MicrophoneUnavailableError):
                plat_pre.start_recording(rt)
            self.assertEqual(ff_spawns, [])

            cur_audio_st["mic_auth"] = "authorized"
            seen_timeouts: list[float] = []
            orig_rec_start = FfmpegWavRecorder.start

            def _spy_start(rec_self, *a, **kw):
                seen_timeouts.append(float(kw.get("startup_timeout_sec", 0.0)))
                return orig_rec_start(rec_self, *a, **kw)

            with mock.patch.object(FfmpegWavRecorder, "start", autospec=True, side_effect=_spy_start):
                plat_pre.start_recording(rt)
            self.assertEqual(len(ff_spawns), 1)
            self.assertEqual(seen_timeouts, [6.0])
            plat_pre.cancel_recording()

            # 3. First-prompt closed loop: not_determined + has_graphic_session=True -> startup_timeout_sec=15.0;
            #    if user clicks "Don't Allow" -> stop_recording sees denied -> Daemon reports mic_permission & clears main HUD!
            prompt_st: dict[str, object] = {
                "hal_ok": True,
                "has_input": True,
                "input_count": 1,
                "default_uid": "built-in:mic",
                "default_name": "MacBook Pro Microphone",
                "alive_uids": ["built-in:mic"],
                "mic_auth": "not_determined",
                "has_graphic_session": True,
                "is_remote_session": False,
            }
            prompt_timeouts: list[float] = []
            hud_calls: list[tuple[str, int, dict[str, object]]] = []
            beep_calls: list[str] = []
            silent_capture_src = (
                "import os, time\n"
                "dl = time.monotonic() + 30.0\n"
                "while time.monotonic() < dl:\n"
                "    try:\n"
                "        os.write(1, b'\\x00\\x00' * 320)\n"  # keep stream alive past nonzero wait while TCC prompt is up
                "    except OSError:\n"
                "        break\n"
                "    time.sleep(0.15)\n"
            )
            plat_prompt = MacOSPlatform(
                Config(audio=AudioConfig(tail_drain_sec=0.0), refiner=RefinerConfig(provider="off")),
                env=env,
                cache_dir=tmp / "c_prompt",
            )
            plat_prompt._ff_rec = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-c", silent_capture_src])
            plat_prompt._has_managed_shim = lambda: True  # type: ignore[method-assign]
            plat_prompt._shim_rpc = lambda payload, timeout_sec=0.8, **_kw: (  # type: ignore[method-assign]
                {"ok": True, "reply": True, "audio_status": dict(prompt_st)}
                if payload.get("cmd") == "audio_status"
                else {"ok": True}
            )
            plat_prompt.hud = lambda st, text="", duration_ms=0, **kw: hud_calls.append((st, duration_ms, dict(kw)))  # type: ignore[method-assign]
            plat_prompt.beep = lambda kind: beep_calls.append(kind)  # type: ignore[method-assign]
            plat_prompt.resolve_foreground_window = lambda win=None: ForegroundWindow(  # type: ignore[method-assign]
                0, "Ghostty", "codex", GHOSTTY_BUNDLE_ID
            )

            orig_prompt_rec_start = FfmpegWavRecorder.start

            def _spy_prompt_start(rec_self, *a, **kw):
                prompt_timeouts.append(float(kw.get("startup_timeout_sec", 0.0)))
                return orig_prompt_rec_start(rec_self, *a, **kw)

            daemon_prompt = VoiceInputDaemon(
                Config(audio=AudioConfig(tail_drain_sec=0.0), refiner=RefinerConfig(provider="off")),
                env=env,
                runtime_dir=rt,
                platform=plat_prompt,
                asr_provider=_StubAsr("unused"),
                refiner=create_refiner(Config(refiner=RefinerConfig(provider="off"))),
                tracker=SessionTracker(home_dir=tmp, env=env, runtime_dir=rt, proc_root=tmp / "noproc"),
            )
            try:
                with mock.patch.object(FfmpegWavRecorder, "start", autospec=True, side_effect=_spy_prompt_start):
                    r_pstart = daemon_prompt.handle_trigger(
                        "toggle", ForegroundWindow(0, "Ghostty", "codex", GHOSTTY_BUNDLE_ID)
                    )
                self.assertTrue(r_pstart["ok"])
                self.assertEqual(daemon_prompt.state, "recording")
                self.assertEqual(prompt_timeouts, [15.0])

                # User clicks "Don't Allow" in macOS TCC dialog, then presses hotkey to stop
                prompt_st["mic_auth"] = "denied"
                hud_calls.clear()
                beep_calls.clear()
                daemon_prompt._last_trigger_ts = -1e9
                r_pstop = daemon_prompt.handle_trigger(
                    "toggle", ForegroundWindow(0, "Ghostty", "codex", GHOSTTY_BUNDLE_ID)
                )
                self.assertFalse(r_pstop["ok"])
                self.assertEqual(r_pstop["state"], "idle")
                self.assertEqual(r_pstop.get("skipped_reason"), "mic_permission")
                self.assertEqual(daemon_prompt.state, "idle")
                self.assertEqual(daemon_prompt.last_result.get("skipped_reason"), "mic_permission")
                self.assertEqual(plat_prompt.last_audio_error, "macos_mic_permission")
                self.assertEqual(
                    hud_calls,
                    [
                        ("recognizing", 0, {}),
                        ("mic_permission", 0, {"clear_main": True}),
                    ],
                )
                self.assertEqual(beep_calls, ["error"])
            finally:
                daemon_prompt.close()

            # 4. CLI _cmd_start & _cmd_doctor on darwin: non-GUI not_determined warns to stderr and still returns 0;
            #    already-running fast path does NOT run self-check or emit extra TCC warnings!
            fake_shim_bin = tmp / "mac_shim-arm64-test"
            fake_shim_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            fake_shim_bin.chmod(0o700)

            sc_payload = {
                "ok": True,
                "mode": "self-check",
                "ui_culture": "zh-Hans-CN",
                "audio_status": {
                    "hal_ok": True,
                    "has_input": True,
                    "input_count": 1,
                    "default_uid": "built-in:mic",
                    "default_name": "MacBook Pro Microphone",
                    "alive_uids": ["built-in:mic"],
                    "mic_auth": "not_determined",
                    "has_graphic_session": False,
                    "is_remote_session": True,
                },
            }
            fake_sc_script = tmp / "selfcheck_shim"
            fake_sc_script.write_text(
                f"#!{sys.executable}\nimport json\nprint(json.dumps({sc_payload!r}))\n",
                encoding="utf-8",
            )
            fake_sc_script.chmod(0o755)
            sc_ok, sc_parsed, sc_err = run_mac_shim_self_check(fake_sc_script, {"HOME": str(tmp)})
            self.assertTrue(sc_ok)
            self.assertEqual(sc_err, "")
            self.assertEqual(sc_parsed["audio_status"]["mic_auth"], "not_determined")

            # Lightweight --audio-status helper shares strict JSON validation without invoking --self-check
            fake_as_script = tmp / "audiostatus_shim"
            fake_as_script.write_text(
                f"#!{sys.executable}\nimport json, sys\n"
                f"assert sys.argv[1:] == ['--audio-status'], sys.argv\n"
                f"print(json.dumps({{'ok': True, 'mode': 'audio-status', 'audio_status': {sc_payload['audio_status']!r}}}))\n",
                encoding="utf-8",
            )
            fake_as_script.chmod(0o755)
            as_ok, as_parsed, as_err = run_mac_shim_audio_status(fake_as_script, {"HOME": str(tmp)})
            self.assertTrue(as_ok)
            self.assertEqual(as_err, "")
            self.assertEqual(as_parsed["mode"], "audio-status")
            self.assertEqual(as_parsed["audio_status"]["mic_auth"], "not_determined")

            # Strict payload validation: empty output, non-JSON, non-dict, and ok != True MUST fail
            for idx, body in enumerate(
                [
                    "",
                    "print('not valid json')",
                    "print('[1, 2, 3]')",
                    "print('{\"ok\": false, \"mode\": \"self-check\"}')",
                    "print('{\"mode\": \"self-check\"}')",
                ]
            ):
                bad_sc = tmp / f"bad_selfcheck_{idx}"
                bad_sc.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
                bad_sc.chmod(0o755)
                b_ok, b_parsed, b_err = run_mac_shim_self_check(bad_sc, {"HOME": str(tmp)})
                self.assertFalse(b_ok, f"case {idx} should fail")
                self.assertEqual(b_parsed, {})
                self.assertTrue(bool(b_err))

            parser = cli_mod._build_parser()
            rt_cli = tmp / "rt_cli"
            rt_cli.mkdir()
            cli_env = {"HOME": str(tmp), "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_cli)}

            # 4a. Already-running branch: returns 0 without calling compile_mac_shim or run_mac_shim_self_check
            out_running, err_running = io.StringIO(), io.StringIO()
            with (
                mock.patch("sys.platform", "darwin"),
                mock.patch(
                    "agent_voice_input.control_ipc.send_control_command",
                    return_value={"ok": True, "pid": 4321, "state": "idle", "shim_ok": True},
                ),
                mock.patch("agent_voice_input.platform_macos.compile_mac_shim") as mock_comp_run,
                mock.patch("agent_voice_input.platform_macos.run_mac_shim_self_check") as mock_sc_run,
                mock.patch("sys.stdout", out_running),
                mock.patch("sys.stderr", err_running),
            ):
                rc_already = cli_run_mod._cmd_start(
                    parser.parse_args(["start"]), cli_env, cfg=Config(refiner=RefinerConfig(provider="off"))
                )
            self.assertEqual(rc_already, 0)
            self.assertIn(f"already running (v{__version__}, pid=4321", out_running.getvalue())
            self.assertEqual(err_running.getvalue(), "")
            mock_comp_run.assert_not_called()
            mock_sc_run.assert_not_called()

            # 4b. Fresh start on darwin in non-GUI session (has_graphic_session=False):
            #     refuses cold launch (RC=1), does NOT spawn Popen, and guides to a new non-tmux GUI terminal.
            class _LiveProc:
                pid = 88888
                returncode = None

                def poll(self) -> None:
                    return None

            ctrl_calls = [0]

            def _ctrl_down_then_up(_rt, _req, timeout_sec=1.0):
                ctrl_calls[0] += 1
                if ctrl_calls[0] == 1:
                    raise ConnectionRefusedError("not running yet")
                return {"ok": True, "pid": 88888, "state": "idle", "shim_ok": True}

            out_fresh, err_fresh = io.StringIO(), io.StringIO()
            with (
                mock.patch("sys.platform", "darwin"),
                mock.patch("agent_voice_input.control_ipc.send_control_command", side_effect=_ctrl_down_then_up),
                mock.patch("agent_voice_input.platform_macos.compile_mac_shim", return_value=(fake_shim_bin, "")),
                mock.patch("agent_voice_input.platform_macos.run_mac_shim_self_check", return_value=(True, sc_payload, "")) as mock_sc_fresh,
                mock.patch.object(cli_run_mod.subprocess, "Popen", return_value=_LiveProc()) as mock_popen_fresh,
                mock.patch("sys.stdout", out_fresh),
                mock.patch("sys.stderr", err_fresh),
            ):
                rc_fresh = cli_run_mod._cmd_start(
                    parser.parse_args(["start"]), cli_env, cfg=Config(refiner=RefinerConfig(provider="off"))
                )
            self.assertEqual(rc_fresh, 1)
            mock_sc_fresh.assert_called_once()
            mock_popen_fresh.assert_not_called()
            self.assertIn("non-GUI/SSH session", err_fresh.getvalue())
            self.assertIn("non-tmux", err_fresh.getvalue())

            # 4c. _cmd_doctor displays caller_mic_auth and non-fatal current-shell context WARN while keeping rc=0
            fake_probe_ssh = {
                "avfoundation_ok": True,
                "audio_devices": ["[0] MacBook Pro Microphone"],
                "configured_audio_device": ":default",
                "pbcopy_ok": True,
                "tmux_active": True,
                "clt_ok": True,
                "swiftc_ok": True,
                "swiftc_bin": "/usr/bin/swiftc",
                "mac_shim_ok": True,
                "mac_shim_bin": str(fake_shim_bin),
                "mac_shim_error": "",
                "caller_mic_auth": "not_determined",
                "caller_has_graphic_session": False,
                "caller_is_remote_session": True,
                "caller_mic_warning": str(err_non_gui),
                "fg_process": "Ghostty",
                "fg_title": "zsh",
                "permissions_hint": "Microphone -> terminal",
            }
            doc_ssh_buf = io.StringIO()
            with (
                mock.patch("sys.platform", "darwin"),
                mock.patch("agent_voice_input.platform_macos.probe_macos_host", return_value=fake_probe_ssh),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/opt/homebrew/bin/ffmpeg"),
                mock.patch("sys.stdout", doc_ssh_buf),
            ):
                rc_doc_ssh = cli_doctor_mod._cmd_doctor(
                    Config(refiner=RefinerConfig(provider="off")),
                    {**cli_env, "DASHSCOPE_API_KEY": "sk-doc-ssh"},
                )
            self.assertEqual(rc_doc_ssh, 0)
            doc_ssh_txt = doc_ssh_buf.getvalue()
            self.assertIn("caller_mic_auth=not_determined", doc_ssh_txt)
            self.assertIn("not an already-running GUI daemon", doc_ssh_txt)

            # 5. Unmanaged MacOSPlatform (`agent-voice-input once` without bridge shim) enforces TCC precheck,
            #    grants 15s first-prompt startup window, and isolates mock-recorder unit tests on darwin!
            once_st: dict[str, object] = {
                "hal_ok": True,
                "has_input": True,
                "input_count": 1,
                "default_uid": "built-in:mic",
                "default_name": "MacBook Pro Microphone",
                "alive_uids": ["built-in:mic"],
                "mic_auth": "denied",
                "has_graphic_session": True,
                "is_remote_session": False,
            }
            once_ff_spawns: list[tuple[str, str]] = []
            once_timeouts: list[float] = []

            def _make_once_plat() -> MacOSPlatform:
                p = MacOSPlatform(
                    Config(audio=AudioConfig(tail_drain_sec=0.0), refiner=RefinerConfig(provider="off")),
                    env=cli_env,
                    cache_dir=tmp / "c_once_unmanaged",
                    self_check_fn=lambda: dict(once_st),
                )
                p._ff_rec = FfmpegWavRecorder(
                    cmd_factory=lambda fmt, src: (once_ff_spawns.append((fmt, src)) or [sys.executable, "-c", silent_capture_src])
                )
                p.get_foreground_window = lambda **kw: ForegroundWindow(0, "Ghostty", "codex", GHOSTTY_BUNDLE_ID)  # type: ignore[method-assign]
                return p

            for bad_mode in ("denied", "non_gui_not_determined"):
                if bad_mode == "denied":
                    once_st["mic_auth"] = "denied"
                    once_st["has_graphic_session"] = True
                else:
                    once_st["mic_auth"] = "not_determined"
                    once_st["has_graphic_session"] = False
                once_ff_spawns.clear()
                with mock.patch("agent_voice_input.daemon.create_platform", side_effect=lambda *_a, **_kw: _make_once_plat()):
                    with self.assertRaises(MicrophoneUnavailableError) as once_err_ctx:
                        cli_run_mod._run_wav_or_live(
                            wav_file=None,
                            audio_source="live",
                            duration=0.2,
                            dry_run=True,
                            title="codex",
                            cfg=Config(refiner=RefinerConfig(provider="off")),
                            env={**cli_env, "DASHSCOPE_API_KEY": "sk-test-once-mic-0001"},
                        )
                self.assertEqual(once_err_ctx.exception.reason_code, "mic_permission")
                self.assertEqual(once_ff_spawns, [])

            # Unmanaged local GUI not_determined gets 15.0s startup_timeout_sec and rechecks on stop_recording()
            once_st["mic_auth"] = "not_determined"
            once_st["has_graphic_session"] = True
            plat_once_gui = _make_once_plat()
            self.assertFalse(plat_once_gui._has_managed_shim())
            orig_once_rec_start = FfmpegWavRecorder.start

            def _spy_once_start(rec_self, *a, **kw):
                once_timeouts.append(float(kw.get("startup_timeout_sec", 0.0)))
                return orig_once_rec_start(rec_self, *a, **kw)

            with mock.patch.object(FfmpegWavRecorder, "start", autospec=True, side_effect=_spy_once_start):
                plat_once_gui.start_recording(rt_cli)
            self.assertEqual(once_timeouts, [15.0])
            once_st["mic_auth"] = "denied"
            with self.assertRaises(MicrophoneUnavailableError) as once_stop_err:
                plat_once_gui.stop_recording(drain=False)
            self.assertEqual(once_stop_err.exception.reason_code, "mic_permission")
            plat_once_gui.close()

            # Darwin host fallback isolation: fake _ff_rec (unit test) skips host compile_mac_shim,
            # while real default FfmpegWavRecorder (_cmd_factory is None) queries lightweight run_mac_shim_audio_status
            # (never full run_mac_shim_self_check!).
            plat_mock_iso = MacOSPlatform(Config(), env=cli_env, cache_dir=tmp / "c_iso_mock")
            plat_mock_iso._ff_rec = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-c", "pass"])
            with (
                mock.patch("sys.platform", "darwin"),
                mock.patch("agent_voice_input.platform_macos.compile_mac_shim") as mock_iso_comp,
            ):
                self.assertIsNone(plat_mock_iso._probe_unmanaged_audio_status())
            mock_iso_comp.assert_not_called()

            plat_prod_once = MacOSPlatform(Config(), env=cli_env, cache_dir=tmp / "c_iso_prod")
            with (
                mock.patch("sys.platform", "darwin"),
                mock.patch("agent_voice_input.platform_macos._find_cached_mac_shim_bin", return_value=fake_shim_bin),
                mock.patch("agent_voice_input.platform_macos.compile_mac_shim") as mock_prod_comp,
                mock.patch(
                    "agent_voice_input.platform_macos.run_mac_shim_audio_status",
                    return_value=(True, {"ok": True, "mode": "audio-status", "audio_status": sc_payload["audio_status"]}, ""),
                ) as mock_prod_as,
                mock.patch("agent_voice_input.platform_macos.run_mac_shim_self_check") as mock_prod_sc,
            ):
                with self.assertRaises(MicrophoneUnavailableError) as prod_once_err:
                    plat_prod_once.start_recording(rt_cli)
            self.assertEqual(prod_once_err.exception.reason_code, "mic_permission")
            mock_prod_comp.assert_not_called()
            mock_prod_as.assert_called_once()
            self.assertAlmostEqual(float(mock_prod_as.call_args.kwargs.get("timeout", 0.0)), 0.8, places=3)
            mock_prod_sc.assert_not_called()

            # 6. First-prompt TCC dialog denied AND ffmpeg exits early (_on_recorder_lost):
            #    reports mic_permission (NOT mic_disconnected!), absorbs follow-up toggle,
            #    while real hardware unplug still preserves mic_disconnected!
            early_exit_after_chunk_src = (
                "import os, pathlib, sys, time\n"
                "os.write(1, b'\\x01\\x00' * 800)\n"
                "sys.stdout.flush()\n"
                "gate = pathlib.Path(sys.argv[1])\n"
                "dl = time.monotonic() + 5.0\n"
                "while not gate.exists() and time.monotonic() < dl:\n"
                "    time.sleep(0.005)\n"
                "sys.exit(1)\n"
            )
            cur_exit_gate = [tmp / "exit_6a.gate"]
            lost_perm_st: dict[str, object] = {
                "hal_ok": True,
                "has_input": True,
                "input_count": 1,
                "default_uid": "built-in:mic",
                "default_name": "MacBook Pro Microphone",
                "default_name_unique": True,
                "alive_uids": ["built-in:mic"],
                "uid_names": {"built-in:mic": "MacBook Pro Microphone"},
                "mic_auth": "not_determined",
                "has_graphic_session": True,
                "is_remote_session": False,
            }
            lost_perm_huds: list[tuple[str, int, dict[str, object]]] = []
            lost_perm_beeps: list[str] = []
            lost_perm_spawns = [0]
            plat_lost_perm = MacOSPlatform(
                Config(audio=AudioConfig(tail_drain_sec=0.0), refiner=RefinerConfig(provider="off")),
                env=env,
                cache_dir=tmp / "c_lost_perm",
            )
            plat_lost_perm._ff_rec = FfmpegWavRecorder(
                cmd_factory=lambda _f, _s: (
                    lost_perm_spawns.__setitem__(0, lost_perm_spawns[0] + 1)
                    or [sys.executable, "-c", early_exit_after_chunk_src, str(cur_exit_gate[0])]
                )
            )
            plat_lost_perm._has_managed_shim = lambda: True  # type: ignore[method-assign]

            def _lost_perm_rpc(payload: dict[str, object], timeout_sec: float = 0.8, **kw: object) -> dict[str, object]:
                if payload.get("cmd") == "audio_status":
                    return {"ok": True, "reply": True, "audio_status": dict(lost_perm_st)}
                return {"ok": True}

            plat_lost_perm._shim_rpc = _lost_perm_rpc  # type: ignore[method-assign]
            plat_lost_perm.hud = lambda st, text="", duration_ms=0, **kw: lost_perm_huds.append((st, duration_ms, dict(kw)))  # type: ignore[method-assign]
            plat_lost_perm.beep = lambda kind: lost_perm_beeps.append(kind)  # type: ignore[method-assign]
            plat_lost_perm.resolve_foreground_window = lambda win=None: ForegroundWindow(  # type: ignore[method-assign]
                0, "Ghostty", "codex", GHOSTTY_BUNDLE_ID
            )
            daemon_lost_perm = VoiceInputDaemon(
                Config(audio=AudioConfig(tail_drain_sec=0.0), refiner=RefinerConfig(provider="off")),
                env=env,
                runtime_dir=rt,
                platform=plat_lost_perm,
                asr_provider=_StubAsr("unused"),
                refiner=create_refiner(Config(refiner=RefinerConfig(provider="off"))),
                tracker=SessionTracker(home_dir=tmp, env=env, runtime_dir=rt, proc_root=tmp / "noproc"),
            )
            try:
                # 6a. Dialog denied + ffmpeg exits -> mic_permission (no respawn, no mic_disconnected)
                r_lp_start = daemon_lost_perm.handle_trigger(
                    "toggle", ForegroundWindow(0, "Ghostty", "codex", GHOSTTY_BUNDLE_ID)
                )
                self.assertTrue(r_lp_start["ok"])
                lost_perm_st["mic_auth"] = "denied"
                cur_exit_gate[0].write_text("go", encoding="utf-8")
                deadline = time.monotonic() + 2.5
                while time.monotonic() < deadline and (
                    daemon_lost_perm.state != "idle" or not any(h[0] == "mic_permission" for h in lost_perm_huds)
                ):
                    time.sleep(0.02)
                self.assertEqual(daemon_lost_perm.state, "idle")
                self.assertEqual(lost_perm_spawns[0], 1)
                self.assertEqual(daemon_lost_perm.last_result.get("skipped_reason"), "mic_permission")
                self.assertNotIn("mic_disconnected", [h[0] for h in lost_perm_huds])
                self.assertEqual(lost_perm_huds[-1], ("mic_permission", 0, {"clear_main": True}))
                # Immediate follow-up toggle within absorption window (past debounce) is absorbed cleanly
                daemon_lost_perm._last_trigger_ts = -1e9
                r_absorb = daemon_lost_perm.handle_trigger(
                    "toggle", ForegroundWindow(0, "Ghostty", "codex", GHOSTTY_BUNDLE_ID)
                )
                self.assertEqual(r_absorb.get("ignored"), "already_stopped")
                self.assertEqual(daemon_lost_perm.state, "idle")

                # 6b. Real hardware unplug during not_determined (has_input=False) preserves mic_disconnected!
                cur_exit_gate[0] = tmp / "exit_6b.gate"
                lost_perm_st["mic_auth"] = "not_determined"
                lost_perm_st["has_input"] = True
                lost_perm_st["alive_uids"] = ["built-in:mic"]
                lost_perm_huds.clear()
                daemon_lost_perm._last_trigger_ts = -1e9
                daemon_lost_perm._recorder_lost_ts = -1e9
                r_hw_start = daemon_lost_perm.handle_trigger(
                    "toggle", ForegroundWindow(0, "Ghostty", "codex", GHOSTTY_BUNDLE_ID)
                )
                self.assertTrue(r_hw_start["ok"])
                # Unplug mic (hal_ok=True, has_input=False) even if mic_auth simultaneously reads denied
                lost_perm_st["has_input"] = False
                lost_perm_st["alive_uids"] = []
                lost_perm_st["mic_auth"] = "denied"
                cur_exit_gate[0].write_text("go", encoding="utf-8")
                deadline = time.monotonic() + 2.5
                while time.monotonic() < deadline and (
                    daemon_lost_perm.state != "idle" or not any(h[0] == "mic_disconnected" for h in lost_perm_huds)
                ):
                    time.sleep(0.02)
                self.assertEqual(daemon_lost_perm.state, "idle")
                self.assertEqual(daemon_lost_perm.last_result.get("skipped_reason"), "mic_disconnected")
                self.assertEqual(lost_perm_huds[-1], ("mic_disconnected", 0, {"clear_main": True}))

                # 6c. CoreAudio audio_devices_changed event setting coreaudio_device_disconnected also preserves mic_disconnected!
                lost_perm_st["mic_auth"] = "not_determined"
                lost_perm_st["has_input"] = True
                lost_perm_st["alive_uids"] = ["built-in:mic"]
                plat_lost_perm._ff_rec = FfmpegWavRecorder(
                    cmd_factory=lambda _f, _s: [sys.executable, "-c", silent_capture_src]
                )
                lost_perm_huds.clear()
                daemon_lost_perm._last_trigger_ts = -1e9
                daemon_lost_perm._recorder_lost_ts = -1e9
                self.assertTrue(
                    daemon_lost_perm.handle_trigger(
                        "toggle", ForegroundWindow(0, "Ghostty", "codex", GHOSTTY_BUNDLE_ID)
                    )["ok"]
                )
                lost_perm_st["mic_auth"] = "denied"
                plat_lost_perm._on_shim_internal_event(
                    {
                        "event": "audio_devices_changed",
                        "hal_ok": True,
                        "has_input": False,
                        "input_count": 0,
                        "default_uid": "",
                        "default_name": "",
                        "alive_uids": [],
                    }
                )
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and (
                    daemon_lost_perm.state != "idle" or not any(h[0] == "mic_disconnected" for h in lost_perm_huds)
                ):
                    time.sleep(0.02)
                self.assertEqual(daemon_lost_perm.state, "idle")
                self.assertEqual(daemon_lost_perm.last_result.get("skipped_reason"), "mic_disconnected")
                self.assertEqual(lost_perm_huds[-1], ("mic_disconnected", 0, {"clear_main": True}))

                # 6d. If valid voiced speech (gate.passed) was already captured before denied + exit, rescue still delivers!
                exit_6d_gate = tmp / "exit_6d.gate"
                voiced_exit_src = (
                    "import os, pathlib, sys, time\n"
                    "os.write(1, b'\\xe8\\x0e\\x18\\xf1' * 4800)\n"
                    "sys.stdout.flush()\n"
                    f"gate = pathlib.Path({str(exit_6d_gate)!r})\n"
                    "dl = time.monotonic() + 5.0\n"
                    "while not gate.exists() and time.monotonic() < dl:\n"
                    "    time.sleep(0.005)\n"
                    "sys.exit(1)\n"
                )
                rescued_texts: list[str] = []
                plat_lost_perm.deliver_text = lambda txt, seq_id, target_hwnd=0, *, origin_window=None, **_kw: (  # type: ignore[method-assign]
                    rescued_texts.append(txt) or PasteOutcome(True, True, "ok", "Ghostty")
                )
                daemon_lost_perm.asr_provider = _StubAsr("保留已有语音不丢字")
                lost_perm_st["mic_auth"] = "not_determined"
                lost_perm_st["has_input"] = True
                lost_perm_st["alive_uids"] = ["built-in:mic"]
                plat_lost_perm._ff_rec = FfmpegWavRecorder(
                    cmd_factory=lambda _f, _s: [sys.executable, "-c", voiced_exit_src]
                )
                lost_perm_huds.clear()
                daemon_lost_perm._last_trigger_ts = -1e9
                daemon_lost_perm._recorder_lost_ts = -1e9
                self.assertTrue(
                    daemon_lost_perm.handle_trigger(
                        "toggle", ForegroundWindow(0, "Ghostty", "codex", GHOSTTY_BUNDLE_ID)
                    )["ok"]
                )
                lost_perm_st["mic_auth"] = "denied"
                exit_6d_gate.write_text("go", encoding="utf-8")
                deadline = time.monotonic() + 2.5
                while time.monotonic() < deadline and (
                    not rescued_texts or daemon_lost_perm.state != "idle" or not any(h[0] == "done" for h in lost_perm_huds)
                ):
                    time.sleep(0.02)
                self.assertEqual(rescued_texts, ["保留已有语音不丢字"])
                self.assertEqual(daemon_lost_perm.state, "idle")
                self.assertTrue(daemon_lost_perm.last_result.get("ok"), daemon_lost_perm.last_result)
                self.assertIn("done", [h[0] for h in lost_perm_huds])
            finally:
                daemon_lost_perm.close()

    def _require_macos_swiftc(self) -> None:
        if sys.platform != "darwin":
            self.skipTest("macOS required for native mac_shim test")
        has_swiftc = bool(os.path.isfile("/usr/bin/swiftc") or shutil.which("swiftc"))
        clt_ok, clt_err = check_macos_clt_ready()
        if not has_swiftc or not clt_ok:
            reason = f"macOS swiftc + Xcode Command Line Tools required (has_swiftc={has_swiftc}, clt={clt_err or 'missing'})"
            if os.environ.get("AGENT_VOICE_INPUT_CI_NO_SKIP") == "1":
                self.fail(f"AGENT_VOICE_INPUT_CI_NO_SKIP=1: {reason}")
            self.skipTest(reason)

    def _ensure_shared_real_mac_shim(self) -> tuple[Path, dict[str, str]]:
        cls = type(self)
        if cls._shared_shim_tmpdir is None:
            cls._shared_shim_tmpdir = tempfile.TemporaryDirectory(prefix="avi-test-mac-shim-")
        tmp = Path(cls._shared_shim_tmpdir.name)
        isolated_env = {
            **os.environ,
            "HOME": str(tmp),
            "XDG_CACHE_HOME": str(tmp / "cache"),
            "AGENT_VOICE_INPUT_CACHE_DIR": str(tmp / "shim_cache"),
        }
        bin_path, err = compile_mac_shim(env=isolated_env, cache_dir=tmp / "shim_cache")
        self.assertEqual(err, "", f"mac_shim failed to compile: {err}")
        self.assertIsNotNone(bin_path)
        assert bin_path is not None
        self.assertTrue(bin_path.is_file())
        cls._shared_shim_bin = bin_path
        cls._shared_shim_env = isolated_env
        return bin_path, isolated_env

    def test_real_swiftc_compiles_mac_shim_and_passes_self_check(self) -> None:
        self._require_macos_swiftc()
        bin_path, isolated_env = self._ensure_shared_real_mac_shim()

        proc = subprocess.run(
            [str(bin_path), "--self-check"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=isolated_env,
            timeout=10,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"--self-check failed: stderr={proc.stderr!r} stdout={proc.stdout!r}")
        self.assertNotIn(
            "synchronous promise fulfillment requested from a background thread",
            proc.stderr or "",
            f"--self-check leaked AppKit background promise warning: {proc.stderr!r}",
        )
        payload = json.loads(proc.stdout.strip())
        self.assertTrue(payload.get("ok"))
        self.assertEqual(payload.get("mode"), "self-check")
        self.assertEqual(payload.get("rcontrol_vk"), "0x3E")
        self.assertEqual(payload.get("rcontrol_mask"), "0x2000")
        win_sel_checks = payload.get("window_selection_checks")
        self.assertIsInstance(win_sel_checks, int)
        self.assertNotIsInstance(win_sel_checks, bool)
        self.assertGreater(win_sel_checks, 0)
        aud_st = payload.get("audio_status")
        self.assertIsInstance(aud_st, dict)
        self.assertIsInstance(aud_st.get("hal_ok"), bool)
        self.assertIn(
            aud_st.get("mic_auth"),
            {"authorized", "denied", "restricted", "not_determined", "unknown"},
        )

        as_ok, as_payload, as_err = run_mac_shim_audio_status(bin_path, isolated_env, timeout=5.0)
        self.assertTrue(as_ok, f"--audio-status failed: {as_err!r}")
        self.assertEqual(as_payload.get("mode"), "audio-status")
        as_aud = as_payload.get("audio_status")
        self.assertIsInstance(as_aud, dict)
        self.assertIsInstance(as_aud.get("hal_ok"), bool)

    def test_real_swiftc_mac_shim_bridge_headless_smoke(self) -> None:
        self._require_macos_swiftc()
        bin_path, isolated_env = self._ensure_shared_real_mac_shim()

        proc = subprocess.Popen(
            [str(bin_path), "--mode", "bridge"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=isolated_env,
        )
        lines: list[str] = []
        eof_evt = threading.Event()

        def _reader() -> None:
            assert proc.stdout is not None
            try:
                for raw in proc.stdout:
                    lines.append(raw)
            finally:
                eof_evt.set()

        reader_th = threading.Thread(target=_reader, daemon=True)
        reader_th.start()

        def _wait_for_json(predicate: Callable[[dict[str, Any]], bool], timeout: float = 8.0) -> dict[str, Any]:
            deadline = time.monotonic() + timeout
            seen = 0
            while time.monotonic() < deadline:
                while seen < len(lines):
                    ln = lines[seen].strip()
                    seen += 1
                    if not ln:
                        continue
                    obj = json.loads(ln)
                    if isinstance(obj, dict) and predicate(obj):
                        return obj
                if eof_evt.is_set() and seen >= len(lines):
                    break
                time.sleep(0.02)
            self.fail(f"timed out waiting for bridge JSONL; received lines={lines!r}")

        try:
            ready = _wait_for_json(lambda m: m.get("event") == "ready")
            self.assertIsInstance(ready.get("audio_status"), dict)
            self.assertIn("ui_culture", ready)

            assert proc.stdin is not None
            for req in (
                {"cmd": "ping", "seq_id": 101},
                {"cmd": "audio_status", "seq_id": 102},
                {"cmd": "fg_window", "seq_id": 103},
            ):
                proc.stdin.write(json.dumps(req) + "\n")
            proc.stdin.flush()

            ping_rep = _wait_for_json(lambda m: m.get("type") == "reply" and m.get("seq_id") == 101)
            self.assertTrue(ping_rep.get("ok"))
            self.assertEqual(ping_rep.get("reply"), "ping")
            self.assertIsInstance(ping_rep.get("ax_trusted"), bool)
            self.assertIsInstance(ping_rep.get("audio_status"), dict)

            aud_rep = _wait_for_json(lambda m: m.get("type") == "reply" and m.get("seq_id") == 102)
            self.assertTrue(aud_rep.get("ok"))
            self.assertIsInstance(aud_rep.get("audio_status"), dict)

            fg_rep = _wait_for_json(lambda m: m.get("type") == "reply" and m.get("seq_id") == 103)
            self.assertTrue(fg_rep.get("ok"))
            self.assertEqual(fg_rep.get("reply"), "fg_window")
            self.assertIn("process", fg_rep)

            # Closing stdin must trigger graceful bridge exit with code 0 and no zombie.
            proc.stdin.close()
            rc = proc.wait(timeout=6.0)
            stderr_txt = proc.stderr.read() if proc.stderr is not None else ""
            self.assertEqual(rc, 0, f"bridge did not exit cleanly on stdin EOF: rc={rc}, stderr={stderr_txt!r}")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3.0)
            reader_th.join(timeout=2.0)
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass

    def test_apple_terminal_tab_tty_shim_hwnd_focus_drift_and_daemon_tmux_paste(self) -> None:
        # 1. is_apple_terminal_app & Terminal Automation error summary
        self.assertEqual(APPLE_TERMINAL_BUNDLE_ID, "com.apple.terminal")
        self.assertTrue(is_apple_terminal_app("Terminal", "com.apple.Terminal"))
        self.assertTrue(is_apple_terminal_app("终端", "com.apple.Terminal"))
        self.assertTrue(is_apple_terminal_app("Terminal.app", ""))
        self.assertTrue(is_apple_terminal_app("终端", ""))
        self.assertFalse(is_apple_terminal_app("Terminal", "com.googlecode.iterm2"))
        self.assertFalse(is_apple_terminal_app("Ghostty", GHOSTTY_BUNDLE_ID))
        self.assertEqual(
            _summarize_osascript_error("Not authorized to send Apple events to Terminal. (-1743)", kind="terminal"),
            "automation_denied (grant Automation permission for Terminal)",
        )
        self.assertNotIn("do script", _TERMINAL_QUERY_SCRIPT)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            env = {"HOME": str(tmp), "AGENT_VOICE_INPUT_SWIFTC": "none"}
            term_state = {
                "wid": "42",
                "tty": "/dev/ttys004",
                "wname": "dev — claude ∙ git — 80×24",
                "tcustom": "claude · ~/proj [#abcd1234]",
                "denied": False,
            }
            cmd_v_rc = [0]
            cmd_v_err = [""]
            osa_scripts: list[str] = []
            tmux_cmds: list[list[str]] = []
            seen_encodings: list[str | None] = []
            paste_buf_rc = [0]
            paste_buf_timeout = [False]

            def fake_term_run(cmd, *, stdin=None, input=None, capture_output=False, text=False, encoding=None, env=None, timeout=None, check=False, **kw):
                exe = Path(cmd[0]).name
                if exe == "pbcopy":
                    seen_encodings.append(encoding)
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if exe == "osascript":
                    script = cmd[2] if len(cmd) > 2 else ""
                    osa_scripts.append(script)
                    if script == _TERMINAL_QUERY_SCRIPT:
                        if term_state["denied"]:
                            return subprocess.CompletedProcess(cmd, 1, "", "Not authorized (-1743)")
                        out = _APPLE_SEP.join(
                            ["at1", str(term_state["wid"]), str(term_state["tty"]), str(term_state["wname"]), str(term_state["tcustom"])]
                        )
                        return subprocess.CompletedProcess(cmd, 0, out + "\n", "")
                    if 'keystroke "v"' in script:
                        return subprocess.CompletedProcess(cmd, cmd_v_rc[0], "", cmd_v_err[0])
                    if 'attribute "AXTitle"' in script and "character id 31" not in script:
                        return subprocess.CompletedProcess(cmd, 0, "AX Fallback Title\n", "")
                    return subprocess.CompletedProcess(
                        cmd, 0, _APPLE_SEP.join(["Terminal", "com.apple.Terminal", "601", str(term_state["wname"])]) + "\n", ""
                    )
                if exe == "tmux":
                    tmux_cmds.append(list(cmd))
                    if "load-buffer" in cmd:
                        seen_encodings.append(encoding)
                    if "paste-buffer" in cmd:
                        if paste_buf_timeout[0]:
                            raise subprocess.TimeoutExpired(cmd, timeout or 2.0)
                        return subprocess.CompletedProcess(cmd, paste_buf_rc[0], "", "")
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                raise AssertionError(f"unexpected subprocess call: {cmd}")

            with (
                mock.patch("agent_voice_input.platform_macos.shutil.which", return_value="/usr/bin/mock"),
                _patch_macos_subproc(fake_term_run),
            ):
                plat = MacOSPlatform(Config(), env=env, cache_dir=tmp / "cache")

                # 2. resolve_foreground_window enriches Terminal.app shim_hint (even with hwnd > 0 & title) with active tab TTY + custom title
                shim_hint = ForegroundWindow(
                    hwnd=999,
                    process="终端",
                    title="dev — claude ∙ git — 80×24",
                    bundle_id="com.apple.Terminal",
                    pid=601,
                )
                origin_term = plat.resolve_foreground_window(shim_hint)
                self.assertEqual(origin_term.hwnd, 42)
                self.assertEqual(origin_term.tty, "/dev/ttys004")
                self.assertIn("[#abcd1234]", origin_term.title)
                self.assertIn("80×24", origin_term.title)

                # 3. Same Terminal window + same tab TTY with dynamic foreground process/dimensions title update -> pasted=True!
                term_state["wname"] = "dev — zsh — 120×40"
                out_same_tab = plat.deliver_text("同标签页动态标题不误判漂移", seq_id=1, origin_window=origin_term)
                self.assertTrue(out_same_tab.pasted)
                self.assertEqual(out_same_tab.reason, "ok")

                # 4. Switching tabs inside the SAME Terminal window (ttys004 -> ttys005, even with identical title) -> focus_changed!
                term_state["tty"] = "/dev/ttys005"
                out_tab_drift = plat.deliver_text("切标签页拦截", seq_id=2, origin_window=origin_term)
                self.assertFalse(out_tab_drift.pasted)
                self.assertEqual(out_tab_drift.reason, "focus_changed")

                # 5. Conflicting explicit [#tag] on the SAME tab TTY -> session_conflict!
                term_state["tty"] = "/dev/ttys004"
                term_state["tcustom"] = "claude · ~/other [#ffff9999]"
                out_tag_drift = plat.deliver_text("同TTY切会话标签拦截", seq_id=3, origin_window=origin_term)
                self.assertFalse(out_tag_drift.pasted)
                self.assertEqual(out_tag_drift.reason, "session_conflict")

                # 6. Automation denied (-1743) on Terminal.app degrades gracefully to shim/AX title without failing
                term_state["denied"] = True
                deg_win = plat.resolve_foreground_window(shim_hint)
                self.assertEqual(deg_win.hwnd, 999)
                self.assertEqual(deg_win.tty, "")
                self.assertEqual(deg_win.title, "dev — claude ∙ git — 80×24")

                # 7. mac_shim fg_window hwnd + in-process title skips System Events osascript AND catches same-title window drift!
                osa_scripts.clear()
                shim_fg_box = [
                    {
                        "ok": True,
                        "reply": "fg_window",
                        "hwnd": 101,
                        "process": "Alacritty",
                        "bundle_id": "org.alacritty",
                        "pid": 9000,
                        "title": "zsh",
                    }
                ]
                plat_shim = MacOSPlatform(Config(), env=env, cache_dir=tmp / "cache2")
                plat_shim._has_managed_shim = lambda: True  # type: ignore[method-assign]
                plat_shim._shim_rpc = lambda payload, timeout_sec=1.5, **kw: (  # type: ignore[method-assign]
                    dict(shim_fg_box[0]) if payload.get("cmd") == "fg_window" else {"ok": True}
                )
                alac_origin = plat_shim.get_foreground_window()
                self.assertEqual((alac_origin.hwnd, alac_origin.process, alac_origin.title), (101, "Alacritty", "zsh"))
                self.assertEqual(osa_scripts, [], "mac_shim supplying non-empty title must spawn zero osascript calls")

                shim_fg_box[0]["hwnd"] = 202  # Second Alacritty window with identical 'zsh' title!
                out_hwnd_drift = plat_shim.deliver_text("同名窗口切换拦截", seq_id=4, origin_window=alac_origin)
                self.assertFalse(out_hwnd_drift.pasted)
                self.assertEqual(out_hwnd_drift.reason, "focus_changed")

                # 8. Daemon-mode ($TMUX absent) attached tmux paste via eff_tty (zero Cmd+V needed) + delete-buffer cleanup on failure
                term_state["denied"] = False
                term_state["tty"] = "/dev/ttys004"
                term_state["tcustom"] = "claude · ~/proj [#abcd1234]"
                tmux_snap = TmuxServerSnapshot(
                    clients=(
                        TmuxClientInfo(
                            session_id="$0",
                            window_id="@0",
                            pane_id="%3",
                            activity=1000.0,
                            client_tty="/dev/ttys004",
                            client_pid=710,
                            focused=True,
                            socket_path="/tmp/avi_mock.sock",
                        ),
                    ),
                    panes=(
                        TmuxPaneInfo(
                            pane_id="%3",
                            session_id="$0",
                            window_id="@0",
                            window_active=True,
                            pane_active=True,
                            pane_pid=720,
                            pane_tty="/dev/ttys020",
                            socket_path="/tmp/avi_mock.sock",
                            current_path=str(tmp),
                            pane_title="claude [#abcd1234]",
                        ),
                    ),
                )
                plat_dtmux = MacOSPlatform(
                    Config(), env=env, cache_dir=tmp / "cache3", tmux_probe_fn=lambda: tmux_snap
                )
                origin_dtmux = plat_dtmux.get_foreground_window()
                osa_scripts.clear()
                tmux_cmds.clear()
                cmd_v_rc[0] = 1
                cmd_v_err[0] = "not allowed to send keystrokes (1002)"
                out_dtmux = plat_dtmux.deliver_text("守护进程直投tmux窗格", seq_id=5, origin_window=origin_dtmux)
                self.assertTrue(out_dtmux.pasted)
                self.assertEqual(out_dtmux.reason, "tmux")
                self.assertFalse(any('keystroke "v"' in s for s in osa_scripts), "attached tmux must bypass Cmd+V")
                self.assertEqual(len(tmux_cmds), 2)
                self.assertIn("load-buffer", tmux_cmds[0])
                self.assertIn("paste-buffer", tmux_cmds[1])
                self.assertEqual(tmux_cmds[1][-2:], ["-t", "%3"])

                # If paste-buffer fails or times out:
                # - with locked origin tmux_pane: cleans up delete-buffer and stops on clipboard (tmux_paste_failed, zero Cmd+V)
                # - without origin_window: cleans up delete-buffer before falling back to Cmd+V
                osa_scripts.clear()
                tmux_cmds.clear()
                paste_buf_rc[0] = 1
                out_pb_fail = plat_dtmux.deliver_text("粘贴缓冲失败终止", seq_id=6, origin_window=origin_dtmux)
                self.assertFalse(out_pb_fail.pasted)
                self.assertTrue(out_pb_fail.clipboard)
                self.assertEqual(out_pb_fail.reason, "tmux_paste_failed")
                self.assertFalse(any('keystroke "v"' in s for s in osa_scripts), "locked tmux pane failure must not fall back to Cmd+V")
                self.assertEqual([c[c.index("-S") + 2] for c in tmux_cmds], ["load-buffer", "paste-buffer", "delete-buffer"])

                tmux_cmds.clear()
                out_pb_no_orig = plat_dtmux.deliver_text("无origin粘贴缓冲失败回退", seq_id=60, origin_window=None)
                self.assertFalse(out_pb_no_orig.pasted)
                self.assertIn("accessibility_denied", out_pb_no_orig.reason)
                self.assertEqual([c[c.index("-S") + 2] for c in tmux_cmds], ["load-buffer", "paste-buffer", "delete-buffer"])

                tmux_cmds.clear()
                paste_buf_rc[0] = 0
                paste_buf_timeout[0] = True
                out_pb_to = plat_dtmux.deliver_text("粘贴缓冲超时清理", seq_id=61, origin_window=origin_dtmux)
                paste_buf_timeout[0] = False
                self.assertFalse(out_pb_to.pasted)
                self.assertFalse(out_pb_to.clipboard)
                self.assertEqual(out_pb_to.reason, "tmux_paste_unconfirmed")
                self.assertEqual([c[c.index("-S") + 2] for c in tmux_cmds], ["load-buffer", "paste-buffer", "delete-buffer"])
                self.assertTrue(all(enc == "utf-8" for enc in seen_encodings), f"expected utf-8 encodings, got {seen_encodings}")

                # Cmd+W closed window (hwnd=0, title='', ax_trusted=True) & Cmd+, Settings panel ('通用', hwnd=500 != wid=42) -> focus_changed!
                osa_scripts.clear()
                shim_fg_box[0] = {
                    "ok": True,
                    "reply": "fg_window",
                    "hwnd": 0,
                    "process": "终端",
                    "bundle_id": "com.apple.Terminal",
                    "pid": 601,
                    "title": "",
                    "ax_trusted": True,
                }
                plat_term_shim = MacOSPlatform(Config(), env=env, cache_dir=tmp / "cache_tshim")
                plat_term_shim._has_managed_shim = lambda: True  # type: ignore[method-assign]
                plat_term_shim._shim_rpc = plat_shim._shim_rpc  # type: ignore[method-assign]
                out_cmd_w = plat_term_shim.deliver_text("关窗后拦截", seq_id=62, origin_window=origin_term)
                self.assertFalse(out_cmd_w.pasted)
                self.assertEqual(out_cmd_w.reason, "focus_changed")
                self.assertEqual(osa_scripts, [], "Cmd+W hwnd=0 from mac_shim must skip Terminal/System Events osascript")

                shim_fg_box[0] = {
                    "ok": True,
                    "reply": "fg_window",
                    "hwnd": 500,
                    "process": "终端",
                    "bundle_id": "com.apple.Terminal",
                    "pid": 601,
                    "title": "通用",
                    "ax_trusted": True,
                }
                fg_settings = plat_term_shim.get_foreground_window()
                self.assertEqual((fg_settings.hwnd, fg_settings.tty, fg_settings.title), (500, "", "通用"))
                out_settings = plat_term_shim.deliver_text("打开设置面板拦截", seq_id=63, origin_window=origin_term)
                self.assertFalse(out_settings.pasted)
                self.assertEqual(out_settings.reason, "focus_changed")

                # Single-PTY third-party terminal (Alacritty pid=9000, eff_tty='', ax_trusted=False, title='')
                # resolves hotkey hint AND pastes directly via attached tmux with ZERO osascript / System Events calls!
                osa_scripts.clear()
                paste_buf_rc[0] = 0
                shim_fg_box[0] = {
                    "ok": True,
                    "reply": "fg_window",
                    "hwnd": 101,
                    "process": "Alacritty",
                    "bundle_id": "org.alacritty",
                    "pid": 9000,
                    "title": "",
                    "ax_trusted": False,
                }
                alac_tmux_snap = TmuxServerSnapshot(
                    clients=(
                        TmuxClientInfo(
                            session_id="$0",
                            window_id="@0",
                            pane_id="%7",
                            activity=1000.0,
                            client_tty="/dev/ttys010",
                            client_pid=9002,
                            focused=True,
                            socket_path="/tmp/avi_alac.sock",
                        ),
                    ),
                    panes=(
                        TmuxPaneInfo(
                            pane_id="%7",
                            session_id="$0",
                            window_id="@0",
                            window_active=True,
                            pane_active=True,
                            pane_pid=9100,
                            pane_tty="/dev/ttys025",
                            socket_path="/tmp/avi_alac.sock",
                            current_path=str(tmp),
                            pane_title="codex",
                        ),
                    ),
                )
                plat_alac_rescue = MacOSPlatform(
                    Config(), env=env, cache_dir=tmp / "cache4", tmux_probe_fn=lambda: alac_tmux_snap
                )
                plat_alac_rescue._has_managed_shim = lambda: True  # type: ignore[method-assign]
                plat_alac_rescue._shim_rpc = plat_shim._shim_rpc  # type: ignore[method-assign]
                alac_untrusted_hint = ForegroundWindow(
                    hwnd=101,
                    process="Alacritty",
                    title="",
                    bundle_id="org.alacritty",
                    pid=9000,
                    ax_trusted=False,
                )
                alac_resolved = plat_alac_rescue.resolve_foreground_window(alac_untrusted_hint)
                self.assertEqual(osa_scripts, [], "ax_trusted=False shim hint must never trigger System Events TCC popup")
                with mock.patch.object(
                    SessionTracker,
                    "_list_darwin_user_ps_rows",
                    return_value=[
                        (9000, 1, "Ss", "", ["alacritty"]),
                        (9001, 9000, "Ss", "/dev/ttys010", ["-zsh"]),
                        (9002, 9001, "S+", "/dev/ttys010", ["tmux", "attach"]),
                    ],
                ):
                    out_rescue = plat_alac_rescue.deliver_text(
                        "Alacritty免辅助功能tmux直投", seq_id=7, origin_window=alac_resolved
                    )
                self.assertTrue(out_rescue.pasted)
                self.assertEqual(out_rescue.reason, "tmux")
                self.assertEqual(osa_scripts, [], "attached tmux on single-PTY Alacritty must bypass Cmd+V osascript completely")

                # 8b. P2-1: ax_trusted=False, title='' on Terminal.app:
                #     - Normal terminal window (hwnd=42 == t_wid=42) enriches tty & pastes via tmux without System Events;
                #     - Settings/Inspector panel (hwnd=500 != t_wid=42) sets is_other_panel=True (tty='') -> focus_changed!
                osa_scripts.clear()
                tmux_cmds.clear()
                term_state["denied"] = False
                term_state["wid"] = 42
                term_state["tty"] = "/dev/ttys004"
                term_state["wname"] = "dev — tmux — 80×24"
                term_state["tcustom"] = ""
                cur_tmux_box = [tmux_snap]
                plat_term_untrusted = MacOSPlatform(
                    Config(), env=env, cache_dir=tmp / "cache_t_untrusted", tmux_probe_fn=lambda: cur_tmux_box[0]
                )
                plat_term_untrusted._has_managed_shim = lambda: True  # type: ignore[method-assign]
                plat_term_untrusted._shim_rpc = plat_shim._shim_rpc  # type: ignore[method-assign]
                shim_fg_box[0] = {
                    "ok": True,
                    "reply": "fg_window",
                    "hwnd": 42,
                    "process": "终端",
                    "bundle_id": "com.apple.Terminal",
                    "pid": 601,
                    "title": "",
                    "ax_trusted": False,
                }
                untrusted_term_hint = ForegroundWindow(
                    hwnd=42,
                    process="终端",
                    title="",
                    bundle_id="com.apple.Terminal",
                    pid=601,
                    ax_trusted=False,
                )
                origin_untrusted_term = plat_term_untrusted.resolve_foreground_window(untrusted_term_hint)
                self.assertEqual(origin_untrusted_term.hwnd, 42)
                self.assertEqual(origin_untrusted_term.tty, "/dev/ttys004")
                self.assertEqual(origin_untrusted_term.tmux_pane, "%3")
                self.assertFalse(any('attribute "AXTitle"' in s for s in osa_scripts))

                osa_scripts.clear()
                out_untrusted_ok = plat_term_untrusted.deliver_text(
                    "无辅助功能正常窗口直投", seq_id=71, origin_window=origin_untrusted_term
                )
                self.assertTrue(out_untrusted_ok.pasted)
                self.assertEqual(out_untrusted_ok.reason, "tmux")
                self.assertFalse(any('keystroke "v"' in s for s in osa_scripts))

                # Terminal.app opens Settings/Inspector panel while ax_trusted=False (hwnd=500 != t_wid=42, title='')
                osa_scripts.clear()
                tmux_cmds.clear()
                shim_fg_box[0] = {
                    "ok": True,
                    "reply": "fg_window",
                    "hwnd": 500,
                    "process": "终端",
                    "bundle_id": "com.apple.Terminal",
                    "pid": 601,
                    "title": "",
                    "ax_trusted": False,
                }
                fg_untrusted_panel = plat_term_untrusted.get_foreground_window()
                self.assertEqual(
                    (fg_untrusted_panel.hwnd, fg_untrusted_panel.tty, fg_untrusted_panel.title, fg_untrusted_panel.tmux_pane),
                    (500, "", "", ""),
                )
                out_untrusted_panel = plat_term_untrusted.deliver_text(
                    "无辅助功能设置面板拦截", seq_id=72, origin_window=origin_untrusted_term
                )
                self.assertFalse(out_untrusted_panel.pasted)
                self.assertEqual(out_untrusted_panel.reason, "focus_changed")
                self.assertEqual(tmux_cmds, [])
                self.assertFalse(any('keystroke "v"' in s for s in osa_scripts))

                # 8c. P2-2: Switching tmux active pane (%3 -> %4) on the SAME TTY (/dev/ttys004) blocks paste
                #     with focus_changed (both unchanged & changed title, plus TOCTOU & manual-origin fallback),
                #     while same-pane (%3) window resize still pastes cleanly!
                shim_fg_box[0] = {
                    "ok": True,
                    "reply": "fg_window",
                    "hwnd": 42,
                    "process": "终端",
                    "bundle_id": "com.apple.Terminal",
                    "pid": 601,
                    "title": "dev — tmux — 80×24",
                    "ax_trusted": True,
                }
                tmux_snap_pane4 = TmuxServerSnapshot(
                    clients=(
                        TmuxClientInfo(
                            session_id="$0",
                            window_id="@0",
                            pane_id="%4",
                            activity=1001.0,
                            client_tty="/dev/ttys004",
                            client_pid=710,
                            focused=True,
                            socket_path="/tmp/avi_mock.sock",
                        ),
                    ),
                    panes=(
                        TmuxPaneInfo(
                            pane_id="%3",
                            session_id="$0",
                            window_id="@0",
                            window_active=True,
                            pane_active=False,
                            pane_pid=720,
                            pane_tty="/dev/ttys020",
                            socket_path="/tmp/avi_mock.sock",
                            current_path=str(tmp),
                            pane_title="claude [#abcd1234]",
                        ),
                        TmuxPaneInfo(
                            pane_id="%4",
                            session_id="$0",
                            window_id="@0",
                            window_active=True,
                            pane_active=True,
                            pane_pid=721,
                            pane_tty="/dev/ttys021",
                            socket_path="/tmp/avi_mock.sock",
                            current_path=str(tmp),
                            pane_title="vim",
                        ),
                    ),
                )
                cur_tmux_box[0] = tmux_snap
                origin_p3 = plat_term_untrusted.get_foreground_window()
                self.assertEqual((origin_p3.tmux_socket, origin_p3.tmux_pane), ("/tmp/avi_mock.sock", "%3"))

                # Same pane %3 + Terminal window resize (80×24 -> 120×40) -> pasted=True via tmux!
                term_state["wname"] = "dev — tmux — 120×40"
                shim_fg_box[0]["title"] = "dev — tmux — 120×40"
                osa_scripts.clear()
                tmux_cmds.clear()
                out_p3_resize = plat_term_untrusted.deliver_text("同窗格缩放直投", seq_id=73, origin_window=origin_p3)
                self.assertTrue(out_p3_resize.pasted)
                self.assertEqual(out_p3_resize.reason, "tmux")
                self.assertEqual(tmux_cmds[1][-2:], ["-t", "%3"])

                # Switch active pane %3 -> %4 on same /dev/ttys004 WITH UNCHANGED outer title -> focus_changed, zero Cmd+V!
                cur_tmux_box[0] = tmux_snap_pane4
                osa_scripts.clear()
                tmux_cmds.clear()
                out_p4_same_title = plat_term_untrusted.deliver_text(
                    "同TTY无标题变化切窗格拦截", seq_id=74, origin_window=origin_p3
                )
                self.assertFalse(out_p4_same_title.pasted)
                self.assertEqual(out_p4_same_title.reason, "focus_changed")
                self.assertEqual(tmux_cmds, [])
                self.assertFalse(any('keystroke "v"' in s for s in osa_scripts))

                # Switch active pane %3 -> %4 WITH CHANGED outer title -> focus_changed, zero Cmd+V!
                term_state["wname"] = "dev — tmux:1:vim — 120×40"
                shim_fg_box[0]["title"] = "dev — tmux:1:vim — 120×40"
                osa_scripts.clear()
                tmux_cmds.clear()
                out_p4_diff_title = plat_term_untrusted.deliver_text(
                    "同TTY变标题切窗格拦截", seq_id=75, origin_window=origin_p3
                )
                self.assertFalse(out_p4_diff_title.pasted)
                self.assertEqual(out_p4_diff_title.reason, "focus_changed")
                self.assertEqual(tmux_cmds, [])
                self.assertFalse(any('keystroke "v"' in s for s in osa_scripts))

                # TOCTOU race guard: get_foreground_window sees %3, then tmux switches to %4 before _try_deliver_attached_tmux
                probe_seq = iter([tmux_snap, tmux_snap_pane4])
                plat_toctou = MacOSPlatform(
                    Config(), env=env, cache_dir=tmp / "cache_toctou", tmux_probe_fn=lambda: next(probe_seq, tmux_snap_pane4)
                )
                plat_toctou._has_managed_shim = lambda: True  # type: ignore[method-assign]
                plat_toctou._shim_rpc = plat_shim._shim_rpc  # type: ignore[method-assign]
                osa_scripts.clear()
                tmux_cmds.clear()
                cmd_v_rc[0] = 0
                out_toctou = plat_toctou.deliver_text("TOCTOU切窗格不回退CmdV", seq_id=76, origin_window=origin_p3)
                self.assertFalse(out_toctou.pasted)
                self.assertEqual(out_toctou.reason, "focus_changed")
                self.assertEqual(tmux_cmds, [])
                self.assertFalse(any('keystroke "v"' in s for s in osa_scripts), "TOCTOU pane drift must never fall back to Cmd+V")

                # Manual origin (tmux_pane=='') attached to tmux: title change blocks, dimension-only change passes!
                manual_origin = ForegroundWindow(
                    hwnd=42,
                    process="终端",
                    title="dev — tmux:0:codex — 80×24",
                    bundle_id="com.apple.Terminal",
                    tty="/dev/ttys004",
                    pid=601,
                )
                osa_scripts.clear()
                tmux_cmds.clear()
                out_manual_drift = plat_term_untrusted.deliver_text(
                    "手工origin标题变化拦截", seq_id=77, origin_window=manual_origin
                )
                self.assertFalse(out_manual_drift.pasted)
                self.assertEqual(out_manual_drift.reason, "focus_changed")
                self.assertEqual(tmux_cmds, [])
                self.assertFalse(any('keystroke "v"' in s for s in osa_scripts))

                term_state["wname"] = "dev — tmux:0:codex — 120×40"
                shim_fg_box[0]["title"] = "dev — tmux:0:codex — 120×40"
                out_manual_resize = plat_term_untrusted.deliver_text(
                    "手工origin仅尺寸变化放行", seq_id=78, origin_window=manual_origin
                )
                self.assertTrue(out_manual_resize.pasted)
                self.assertEqual(out_manual_resize.reason, "tmux")

                # Single-PTY Alacritty (ax_trusted=False, title='') switching tmux pane %7 -> %8 -> focus_changed!
                alac_snap_box = [alac_tmux_snap]
                plat_alac_drift = MacOSPlatform(
                    Config(), env=env, cache_dir=tmp / "cache_alac_drift", tmux_probe_fn=lambda: alac_snap_box[0]
                )
                plat_alac_drift._has_managed_shim = lambda: True  # type: ignore[method-assign]
                plat_alac_drift._shim_rpc = plat_shim._shim_rpc  # type: ignore[method-assign]
                shim_fg_box[0] = {
                    "ok": True,
                    "reply": "fg_window",
                    "hwnd": 101,
                    "process": "Alacritty",
                    "bundle_id": "org.alacritty",
                    "pid": 9000,
                    "title": "",
                    "ax_trusted": False,
                }
                with mock.patch.object(
                    SessionTracker,
                    "_list_darwin_user_ps_rows",
                    return_value=[
                        (9000, 1, "Ss", "", ["alacritty"]),
                        (9001, 9000, "Ss", "/dev/ttys010", ["-zsh"]),
                        (9002, 9001, "S+", "/dev/ttys010", ["tmux", "attach"]),
                    ],
                ):
                    alac_orig_p7 = plat_alac_drift.resolve_foreground_window(alac_untrusted_hint)
                    self.assertEqual(alac_orig_p7.tmux_pane, "%7")
                    alac_snap_box[0] = TmuxServerSnapshot(
                        clients=(
                            TmuxClientInfo(
                                session_id="$0",
                                window_id="@0",
                                pane_id="%8",
                                activity=1002.0,
                                client_tty="/dev/ttys010",
                                client_pid=9002,
                                focused=True,
                                socket_path="/tmp/avi_alac.sock",
                            ),
                        ),
                        panes=(
                            TmuxPaneInfo(
                                pane_id="%8",
                                session_id="$0",
                                window_id="@0",
                                window_active=True,
                                pane_active=True,
                                pane_pid=9101,
                                pane_tty="/dev/ttys026",
                                socket_path="/tmp/avi_alac.sock",
                                current_path=str(tmp),
                                pane_title="zsh",
                            ),
                        ),
                    )
                    osa_scripts.clear()
                    tmux_cmds.clear()
                    out_alac_p8 = plat_alac_drift.deliver_text(
                        "Alacritty无标题切窗格拦截", seq_id=79, origin_window=alac_orig_p7
                    )
                self.assertFalse(out_alac_p8.pasted)
                self.assertEqual(out_alac_p8.reason, "focus_changed")
                self.assertEqual(tmux_cmds, [])
                self.assertEqual(osa_scripts, [])

                # $TMUX env set (e.g. 'once' path):
                # 1) Server B on foreground TTY (/dev/ttys004) must pass '-S server_b.sock' instead of defaulting to $TMUX server A;
                # 2) If foreground TTY detaches while another client (/dev/ttys099) stays on %3, must NOT borrow other client!
                env_with_tmux = {**env, "TMUX": "/tmp/server_a.sock,500,0"}
                multi_srv_snap_box = [
                    TmuxServerSnapshot(
                        clients=(
                            TmuxClientInfo(
                                session_id="$0",
                                window_id="@0",
                                pane_id="%3",
                                activity=1000.0,
                                client_tty="/dev/ttys099",
                                client_pid=801,
                                focused=True,
                                socket_path="/tmp/server_a.sock",
                            ),
                            TmuxClientInfo(
                                session_id="$0",
                                window_id="@0",
                                pane_id="%3",
                                activity=1005.0,
                                client_tty="/dev/ttys004",
                                client_pid=802,
                                focused=True,
                                socket_path="/tmp/server_b.sock",
                            ),
                        ),
                        panes=(
                            TmuxPaneInfo(
                                pane_id="%3",
                                session_id="$0",
                                window_id="@0",
                                window_active=True,
                                pane_active=True,
                                pane_pid=811,
                                pane_tty="/dev/ttys031",
                                socket_path="/tmp/server_a.sock",
                                current_path=str(tmp),
                                pane_title="other",
                            ),
                            TmuxPaneInfo(
                                pane_id="%3",
                                session_id="$0",
                                window_id="@0",
                                window_active=True,
                                pane_active=True,
                                pane_pid=812,
                                pane_tty="/dev/ttys032",
                                socket_path="/tmp/server_b.sock",
                                current_path=str(tmp),
                                pane_title="target",
                            ),
                        ),
                    )
                ]
                shim_fg_box[0] = {
                    "ok": True,
                    "reply": "fg_window",
                    "hwnd": 42,
                    "process": "终端",
                    "bundle_id": "com.apple.Terminal",
                    "pid": 601,
                    "title": "",
                    "ax_trusted": False,
                }
                term_state["tty"] = "/dev/ttys004"
                plat_once_tmux = MacOSPlatform(
                    Config(),
                    env=env_with_tmux,
                    cache_dir=tmp / "cache_once_tmux",
                    tmux_probe_fn=lambda: multi_srv_snap_box[0],
                )
                plat_once_tmux._has_managed_shim = lambda: True  # type: ignore[method-assign]
                plat_once_tmux._shim_rpc = plat_shim._shim_rpc  # type: ignore[method-assign]
                orig_srv_b = plat_once_tmux.get_foreground_window()
                self.assertEqual((orig_srv_b.tmux_socket, orig_srv_b.tmux_pane), ("/tmp/server_b.sock", "%3"))
                tmux_cmds.clear()
                paste_buf_rc[0] = 0
                out_srv_b = plat_once_tmux.deliver_text("跨server精确socket直投", seq_id=80, origin_window=orig_srv_b)
                self.assertTrue(out_srv_b.pasted)
                self.assertEqual(out_srv_b.reason, "tmux")
                buf_cmds = [c for c in tmux_cmds if "load-buffer" in c or "paste-buffer" in c]
                self.assertEqual(len(buf_cmds), 2)
                self.assertIn("-S", buf_cmds[0])
                exp_srv_b = os.path.realpath("/tmp/server_b.sock")
                self.assertEqual(os.path.realpath(buf_cmds[0][buf_cmds[0].index("-S") + 1]), exp_srv_b)
                self.assertEqual(os.path.realpath(buf_cmds[1][buf_cmds[1].index("-S") + 1]), exp_srv_b)
                self.assertEqual(buf_cmds[1][-2:], ["-t", "%3"])

                # Detach /dev/ttys004 while /dev/ttys099 remains attached to server_a %3 -> must NOT borrow /dev/ttys099!
                multi_srv_snap_box[0] = TmuxServerSnapshot(
                    clients=(multi_srv_snap_box[0].clients[0],),
                    panes=multi_srv_snap_box[0].panes,
                )
                osa_scripts.clear()
                tmux_cmds.clear()
                out_detached_tty = plat_once_tmux.deliver_text(
                    "前台TTY已detach不借用其他客户端", seq_id=81, origin_window=orig_srv_b
                )
                self.assertFalse(out_detached_tty.pasted)
                self.assertEqual(out_detached_tty.reason, "focus_changed")
                self.assertEqual([c for c in tmux_cmds if "load-buffer" in c or "paste-buffer" in c], [])
                self.assertFalse(any('keystroke "v"' in s for s in osa_scripts))

            # 9. _cmd_doctor [macos-fg] displays tty=... when fg_tty is present without fg_surface_id (Terminal.app)
            fake_term_probe = {
                "avfoundation_ok": True,
                "audio_devices": ["[0] Built-in Mic"],
                "configured_audio_device": ":default",
                "pbcopy_ok": True,
                "tmux_active": False,
                "clt_ok": True,
                "clt_error": "",
                "swiftc_ok": True,
                "swiftc_bin": "/usr/bin/swiftc",
                "mac_shim_ok": True,
                "mac_shim_bin": "/tmp/mac_shim",
                "mac_shim_error": "",
                "fg_process": "Terminal",
                "fg_surface_id": "",
                "fg_tty": "/dev/ttys004",
                "fg_cwd": "",
                "fg_pid": 601,
                "fg_title": "zsh — 80×24",
                "permissions_hint": "Microphone -> terminal",
            }
            doc_out = io.StringIO()
            with (
                mock.patch("sys.platform", "darwin"),
                mock.patch("agent_voice_input.platform_macos.probe_macos_host", return_value=fake_term_probe),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/opt/homebrew/bin/ffmpeg"),
                mock.patch.object(SessionTracker, "resolve_session", return_value=None),
                mock.patch("sys.stdout", doc_out),
            ):
                rc_doc = cli_doctor_mod._cmd_doctor(
                    Config(refiner=RefinerConfig(provider="off")),
                    {"HOME": str(tmp), "DASHSCOPE_API_KEY": "sk-doc"},
                )
            self.assertEqual(rc_doc, 0)
            self.assertIn("[macos-fg]  app='Terminal' tty=/dev/ttys004 cwd=- title='zsh — 80×24'", doc_out.getvalue())

    @unittest.skipUnless(
        sys.platform == "darwin",
        "macOS required for unattended real Darwin PTY + tmux integration test",
    )
    def test_real_darwin_pty_and_tmux_unattended_daemon_session_and_paste_e2e(self) -> None:
        tmux_bin = shutil.which("tmux") or ("" if _is_ci() else resolve_tmux_bin())
        if not tmux_bin:
            if _is_ci():
                self.fail("tmux must be installed on macOS CI (silent skip forbidden)")
            self.skipTest("tmux not installed")
        short_dir = Path(tempfile.mkdtemp(prefix="avi_m_", dir="/tmp"))
        sock_path = short_dir / "t.sock"
        gui_proc: subprocess.Popen[str] | None = None
        try:
            with tempfile.TemporaryDirectory() as td:
                tmp = Path(td)
                home = tmp / "home"
                rt = tmp / "rt"
                proj = home / "repos" / "darwin-tmux-live"
                fake_bin = tmp / "bin"
                for d in (home, rt, proj, fake_bin):
                    d.mkdir(parents=True)

                sid = "01967777-8888-7999-8aaa-bbbbccccdddd"
                cx_dir = home / ".codex" / "sessions" / "2026" / "11" / "16"
                cx_dir.mkdir(parents=True)
                rollout_f = cx_dir / f"rollout-2026-11-16T02-00-00-{sid}.jsonl"
                rollout_f.write_text(
                    json.dumps({"type": "session_meta", "payload": {"id": sid, "source": "cli", "cwd": str(proj)}})
                    + "\n"
                    + json.dumps(
                        {
                            "type": "event_msg",
                            "payload": {
                                "type": "item_completed",
                                "item": {
                                    "type": "UserMessage",
                                    "content": [{"type": "text", "text": "请核对 darwin_pty_bridge.py 的会话路由"}],
                                },
                            },
                        },
                        ensure_ascii=False,
                    )
                    + "\n",
                    encoding="utf-8",
                )

                ready_f = tmp / "agent_ready"
                captured_f = tmp / "pane_captured.bin"
                codex_stub = fake_bin / "codex"
                codex_stub.write_text(
                    "import os, pathlib, select, sys, tty\n"
                    f"os.chdir({str(proj)!r})\n"
                    "tty.setcbreak(0)\n"
                    f"rf = open({str(rollout_f)!r}, 'r', encoding='utf-8')\n"
                    f"pathlib.Path({str(ready_f)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
                    f"cap = pathlib.Path({str(captured_f)!r})\n"
                    "while True:\n"
                    "    r, _, _ = select.select([0], [], [], 0.5)\n"
                    "    if 0 in r:\n"
                    "        try:\n"
                    "            data = os.read(0, 4096)\n"
                    "        except OSError:\n"
                    "            break\n"
                    "        if not data:\n"
                    "            break\n"
                    "        with cap.open('ab') as out:\n"
                    "            out.write(data)\n",
                    encoding="utf-8",
                )

                clean_env = {
                    k: v
                    for k, v in os.environ.items()
                    if k not in ("TMUX", "TMUX_PANE", "AGENT_VOICE_INPUT_DISABLE_TMUX")
                }
                clean_env.update(
                    {
                        "HOME": str(home),
                        "TERM": "xterm-256color",
                        "TMUX_TMPDIR": str(short_dir),
                        "AGENT_VOICE_INPUT_TMUX_HINT": f"{sock_path},1,0",
                        "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                        "AGENT_VOICE_INPUT_SWIFTC": "none",
                    }
                )

                ns = subprocess.run(
                    [
                        tmux_bin,
                        "-S",
                        str(sock_path),
                        "-f",
                        "/dev/null",
                        "new-session",
                        "-d",
                        "-s",
                        "main",
                        "-x",
                        "80",
                        "-y",
                        "24",
                        "-c",
                        str(proj),
                        sys.executable,
                        "-u",
                        str(codex_stub),
                    ],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    env=clean_env,
                    timeout=5.0,
                    check=False,
                )
                self.assertEqual(ns.returncode, 0, f"tmux new-session failed: {ns.stderr!r}")

                gui_holder = tmp / "gui_holder.py"
                gui_holder.write_text(
                    "import fcntl, json, os, pty, select, signal, struct, subprocess, sys, termios, time\n"
                    "mfd, sfd = pty.openpty()\n"
                    "fcntl.ioctl(mfd, termios.TIOCSWINSZ, struct.pack('HHHH', 24, 80, 0, 0))\n"
                    "stty = os.ttyname(sfd)\n"
                    "def _ctty():\n"
                    "    os.setsid()\n"
                    "    fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
                    f"proc = subprocess.Popen([{tmux_bin!r}, '-S', {str(sock_path)!r}, 'attach', '-t', 'main'], "
                    "stdin=sfd, stdout=sfd, stderr=sfd, preexec_fn=_ctty, close_fds=True)\n"
                    "os.close(sfd)\n"
                    "sys.stdout.write(json.dumps({'gui_pid': os.getpid(), 'client_pid': proc.pid, 'client_tty': stty}) + '\\n')\n"
                    "sys.stdout.flush()\n"
                    "stop = [False]\n"
                    "signal.signal(signal.SIGTERM, lambda *_: stop.__setitem__(0, True))\n"
                    "try:\n"
                    "    while not stop[0] and proc.poll() is None:\n"
                    "        r, _, _ = select.select([mfd], [], [], 0.2)\n"
                    "        if mfd in r:\n"
                    "            try:\n"
                    "                if not os.read(mfd, 4096): break\n"
                    "            except OSError:\n"
                    "                break\n"
                    "finally:\n"
                    "    if proc.poll() is None:\n"
                    "        proc.terminate()\n"
                    "        try: proc.wait(timeout=2.0)\n"
                    "        except Exception: proc.kill()\n"
                    "    try: os.close(mfd)\n"
                    "    except OSError: pass\n",
                    encoding="utf-8",
                )
                gui_proc = subprocess.Popen(
                    [sys.executable, "-u", str(gui_holder)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env=clean_env,
                    start_new_session=True,
                )
                assert gui_proc.stdout is not None
                meta_line = gui_proc.stdout.readline().strip()
                self.assertTrue(meta_line, "gui_holder failed to report PTY metadata")
                meta = json.loads(meta_line)
                gui_pid = int(meta["gui_pid"])
                client_tty = str(meta["client_tty"])
                self.assertTrue(client_tty.startswith("/dev/tty"), client_tty)

                deadline = time.monotonic() + 5.0
                live_snap = TmuxServerSnapshot()
                while time.monotonic() < deadline:
                    live_snap = probe_tmux_snapshot(env=clean_env)
                    if ready_f.is_file() and len(live_snap.clients) == 1 and len(live_snap.panes) == 1:
                        break
                    time.sleep(0.05)
                self.assertTrue(ready_f.is_file(), "codex stub inside tmux pane did not become ready")
                self.assertEqual(len(live_snap.clients), 1)
                codex_pid = int(ready_f.read_text(encoding="utf-8").strip())
                pane_pid = live_snap.panes[0].pane_pid

                # Filter real `ps` rows to ONLY our isolated test processes so lsof never touches unrelated host PIDs
                orig_list_ps = SessionTracker._list_darwin_user_ps_rows
                allowed_roots = {gui_pid, int(meta["client_pid"]), pane_pid, codex_pid}

                def _scoped_real_ps_rows(tracker_self: SessionTracker, *args, **kwargs):
                    rows = orig_list_ps(tracker_self, *args, **kwargs)
                    if not rows:
                        return rows
                    keep = set(allowed_roots)
                    changed = True
                    while changed:
                        changed = False
                        for r_pid, r_ppid, _st, _tty, _argv in rows:
                            if r_ppid in keep and r_pid not in keep:
                                keep.add(r_pid)
                                changed = True
                    return [row for row in rows if row[0] in keep]

                # 1. Terminal.app unattended e2e: real PTY + real tmux + real ps/lsof session lookup + zero-osascript tmux paste!
                term_win = ForegroundWindow(
                    hwnd=77,
                    process="Terminal",
                    title="dev — tmux — 80×24",
                    bundle_id="com.apple.Terminal",
                    tty=client_tty,
                    pid=gui_pid,
                )
                plat = MacOSPlatform(
                    Config(refiner=RefinerConfig(provider="off")),
                    env=clean_env,
                    cache_dir=tmp / "cache",
                )
                plat._copy_to_clipboard = lambda _txt: True  # type: ignore[method-assign]
                plat.get_foreground_window = (  # type: ignore[method-assign]
                    lambda *, hint=None, deadline=None: plat._enrich_window_tmux_target(term_win, deadline=deadline)
                )
                plat._run_osascript = lambda *a, **kw: (_ for _ in ()).throw(  # type: ignore[method-assign]
                    AssertionError("unattended Terminal.app + tmux paste must spawn zero osascript calls")
                )
                plat.start_recording = lambda _rt, *, loopback=False, **kw: None  # type: ignore[method-assign]
                plat.stop_recording = lambda *, drain=True: (_voiced_wav(), "avfoundation")  # type: ignore[method-assign]

                asr = _StubAsr("实测 darwin_pty_bridge.py 无弹窗直投")
                tracker = SessionTracker(home_dir=home, runtime_dir=rt, env=clean_env)
                with mock.patch.object(SessionTracker, "_list_darwin_user_ps_rows", _scoped_real_ps_rows):
                    daemon = VoiceInputDaemon(
                        Config(refiner=RefinerConfig(provider="off")),
                        env=clean_env,
                        runtime_dir=rt,
                        platform=plat,
                        asr_provider=asr,
                        refiner=create_refiner(Config(refiner=RefinerConfig(provider="off"))),
                        tracker=tracker,
                    )
                    try:
                        r_on = daemon.handle_trigger("toggle", term_win)
                        self.assertTrue(r_on["ok"])
                        daemon._last_trigger_ts = -1e9
                        r_off = daemon.handle_trigger("toggle", term_win)
                        wait_until = time.monotonic() + 4.0
                        while time.monotonic() < wait_until and daemon.last_result.get("seq_id") != r_off["seq_id"]:
                            time.sleep(0.03)
                    finally:
                        daemon.close()

                self.assertTrue(daemon.last_result.get("ok"), daemon.last_result)
                self.assertEqual(daemon.last_result.get("session_key"), f"codex:{sid}")
                self.assertTrue(daemon.last_result.get("pasted"))
                self.assertEqual(daemon.last_result.get("paste_reason"), "tmux")
                assert asr.seen_contexts and asr.seen_contexts[0] is not None
                self.assertIn("darwin_pty_bridge.py", asr.seen_contexts[0].dialog_text)

                cap_deadline = time.monotonic() + 3.0
                received_text = ""
                while time.monotonic() < cap_deadline:
                    if captured_f.is_file():
                        received_text = captured_f.read_bytes().decode("utf-8", errors="replace")
                        if "实测 darwin_pty_bridge.py 无弹窗直投" in received_text:
                            break
                    time.sleep(0.03)
                self.assertIn("实测 darwin_pty_bridge.py 无弹窗直投", received_text)
                self.assertFalse(received_text.endswith(("\n", "\r")), f"paste must not append Enter: {received_text!r}")

                buf_check = subprocess.run(
                    [tmux_bin, "-S", str(sock_path), "list-buffers", "-F", "#{buffer_name}"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    env=clean_env,
                    timeout=2.0,
                    check=False,
                )
                avi_bufs = [ln for ln in (buf_check.stdout or "").splitlines() if ln.startswith("avi-")]
                self.assertEqual(avi_bufs, [], "named avi-* tmux paste buffer must be auto-deleted by -d")

                # 2. Single-tab GUI terminal (Alacritty: tty='', pid=gui_pid, ax_trusted=False) resolves session
                #    via real PTY tree AND pastes directly via attached tmux with zero osascript calls!
                captured_f.unlink(missing_ok=True)
                alac_osa_calls: list[list[str]] = []
                alac_win = ForegroundWindow(
                    hwnd=88,
                    process="Alacritty",
                    title="",
                    bundle_id="org.alacritty",
                    tty="",
                    pid=gui_pid,
                    ax_trusted=False,
                )
                with mock.patch.object(SessionTracker, "_list_darwin_user_ps_rows", _scoped_real_ps_rows):
                    m_gui = tracker.resolve_session("Alacritty", window_tty="", window_pid=gui_pid)
                    assert m_gui is not None
                    self.assertEqual((m_gui.cli, m_gui.session_id, m_gui.matched_by), ("codex", sid, "tmux_proc_scan"))

                    plat.get_foreground_window = (  # type: ignore[method-assign]
                        lambda *, hint=None, deadline=None: plat._enrich_window_tmux_target(alac_win, deadline=deadline)
                    )
                    plat._run_osascript = lambda args, **kw: (  # type: ignore[method-assign]
                        alac_osa_calls.append(list(args))
                        or subprocess.CompletedProcess(["osascript", *args], 1, "", "not allowed to send keystrokes (1002)")
                    )
                    resolved_alac = plat.resolve_foreground_window(alac_win)
                    self.assertEqual(
                        (resolved_alac.hwnd, resolved_alac.process, resolved_alac.tty, resolved_alac.ax_trusted),
                        (alac_win.hwnd, alac_win.process, alac_win.tty, alac_win.ax_trusted),
                    )
                    self.assertEqual(resolved_alac.tmux_pane, live_snap.panes[0].pane_id)
                    out_alac = plat.deliver_text("第三方单标签终端实测直投", seq_id=2, origin_window=resolved_alac)
                self.assertTrue(out_alac.pasted)
                self.assertEqual(out_alac.reason, "tmux")
                self.assertEqual(alac_osa_calls, [], "single-tab GUI terminal attached to tmux must spawn zero osascript calls")

                cap_deadline2 = time.monotonic() + 3.0
                received_alac = ""
                while time.monotonic() < cap_deadline2:
                    if captured_f.is_file():
                        received_alac = captured_f.read_bytes().decode("utf-8", errors="replace")
                        if "第三方单标签终端实测直投" in received_alac:
                            break
                    time.sleep(0.03)
                self.assertIn("第三方单标签终端实测直投", received_alac)
        finally:
            subprocess.run(
                [tmux_bin, "-S", str(sock_path), "kill-server"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3.0,
                check=False,
            )
            if gui_proc is not None:
                if gui_proc.poll() is None:
                    gui_proc.terminate()
                    try:
                        gui_proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        gui_proc.kill()
                        gui_proc.wait(timeout=2.0)
                if gui_proc.stdout is not None:
                    gui_proc.stdout.close()
                if gui_proc.stderr is not None:
                    gui_proc.stderr.close()
            shutil.rmtree(short_dir, ignore_errors=True)

    def test_macos_serial_batch_ghostty_and_tmux_preserve_unpasted_clipboard_fallback(self) -> None:
        pbcopy_payloads: list[str] = []
        ghostty_injected: list[tuple[str, str]] = []
        tmux_injected: list[str] = []
        cur_surface = ["surface-split-A"]
        cur_front_app = ["Ghostty", GHOSTTY_BUNDLE_ID, "901", ""]
        ghostty_verdict = ["ok"]
        s1_gate = threading.Event()
        asr_items = iter(["分屏A未贴第一段", "分屏B直投第二段"])

        class _BatchAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                pass

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                txt = next(asr_items)
                if txt == "分屏A未贴第一段":
                    s1_gate.wait(timeout=2.0)
                return AsrResult(text=txt, provider="dashscope", model="qwen3-asr-flash", latency_ms=5)

        def fake_run(cmd, *, stdin=None, input=None, capture_output=False, text=False, env=None, timeout=None, check=False, **kw):
            exe = Path(cmd[0]).name
            empty = "" if (text or kw.get("encoding")) else b""
            if exe == "pbcopy":
                raw = input.decode("utf-8") if isinstance(input, (bytes, bytearray)) else str(input or "")
                pbcopy_payloads.append(raw)
                return subprocess.CompletedProcess(cmd, 0, empty, empty)
            if exe == "tmux":
                if "load-buffer" in cmd:
                    raw = input.decode("utf-8") if isinstance(input, (bytes, bytearray)) else str(input or "")
                    tmux_injected.append(raw)
                return subprocess.CompletedProcess(cmd, 0, empty, empty)
            if exe == "osascript":
                script = cmd[cmd.index("-e") + 1] if "-e" in cmd and cmd.index("-e") + 1 < len(cmd) else ""
                if script == _GHOSTTY_INPUT_SCRIPT:
                    self.assertEqual(cmd[1:3], ["-l", "JavaScript"])
                    self.assertIsNone(stdin)
                    target_sid = cmd[cmd.index("--") + 1]
                    payload = str(input or "")
                    self.assertNotIn(payload, cmd)
                    if ghostty_verdict[0] == "ok":
                        ghostty_injected.append((target_sid, payload))
                    return subprocess.CompletedProcess(cmd, 0, ghostty_verdict[0] + "\n", "")
                if "focused terminal of selected tab of front window" in script:
                    out = _APPLE_SEP.join([cur_surface[0], "codex", "/dev/ttys011", "/tmp/proj", "950", "1"])
                    return subprocess.CompletedProcess(cmd, 0, out + "\n", "")
                if 'tell application "System Events"' in script:
                    return subprocess.CompletedProcess(cmd, 0, _APPLE_SEP.join(cur_front_app) + "\n", "")
            if exe in ("git", "ps", "lsof", "pgrep"):
                return subprocess.CompletedProcess(cmd, 1, empty, empty)
            raise AssertionError(f"unexpected cmd: {cmd}")

        with tempfile.TemporaryDirectory() as td, mock.patch(
            "agent_voice_input.platform_macos.shutil.which", return_value="/usr/bin/mock"
        ), _patch_macos_subproc(fake_run):
            tmp = Path(td)
            env = {"HOME": str(tmp), "AGENT_VOICE_INPUT_SWIFTC": "none"}
            plat = MacOSPlatform(Config(refiner=RefinerConfig(provider="off")), env=env, cache_dir=tmp / "cache")
            plat.start_recording = lambda _rt, *, loopback=False, seq_id=None, cancel_token=None: None  # type: ignore[method-assign]
            plat.stop_recording = lambda *, drain=True: (_voiced_wav(), "avfoundation")  # type: ignore[method-assign]

            daemon = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="off")),
                env=env,
                runtime_dir=tmp / "rt",
                platform=plat,
                asr_provider=_BatchAsr(),
                refiner=create_refiner(Config(refiner=RefinerConfig(provider="off"))),
                tracker=SessionTracker(home_dir=tmp, env=env, runtime_dir=tmp / "rt", proc_root=tmp / "noproc"),
                paste_settle_sec=0.0,
            )
            try:
                # 1. Start & stop segment 1 on Ghostty split A (blocked in ASR)
                cur_surface[0] = "surface-split-A"
                daemon.handle_trigger("toggle")
                daemon._last_trigger_ts = -1e9
                r_s1 = daemon.handle_trigger("toggle")

                # 2. Switch to Ghostty split B and start recording segment 2 while segment 1 is still in ASR
                cur_surface[0] = "surface-split-B"
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle")
                probe_dl = time.monotonic() + 2.0
                while time.monotonic() < probe_dl and daemon._origin_win.surface_id != "surface-split-B":
                    time.sleep(0.005)
                self.assertEqual(daemon._origin_win.surface_id, "surface-split-B")

                # Segment 1 finishes while focused on split B -> Ghostty script reports focus_changed -> pbcopy gets "分屏A未贴第一段"
                ghostty_verdict[0] = "focus_changed"
                s1_gate.set()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon.last_result.get("seq_id") != r_s1["seq_id"]:
                    time.sleep(0.02)
                self.assertEqual(pbcopy_payloads, ["分屏A未贴第一段"])

                # 3. Finish segment 2 on split B -> Ghostty 'input text' succeeds directly:
                #    split B receives "分屏B直投第二段", and pbcopy is NOT called again!
                ghostty_verdict[0] = "ok"
                daemon._last_trigger_ts = -1e9
                r_s2 = daemon.handle_trigger("toggle")
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon.last_result.get("seq_id") != r_s2["seq_id"]:
                    time.sleep(0.02)
                self.assertEqual(ghostty_injected, [("surface-split-B", "分屏B直投第二段")])
                self.assertEqual(pbcopy_payloads, ["分屏A未贴第一段"], "Ghostty direct paste must not overwrite unpasted clipboard fallback")
                self.assertTrue(daemon.last_result["pasted"])

                # 4. Direct tmux paste-buffer never touches system clipboard
                plat.env["TMUX"] = "/tmp/tmux-mock/default,123,0"
                cur_front_app[:] = ["iTerm2", "com.googlecode.iterm2", "512", "tmux"]
                tmux_win = plat.get_foreground_window()
                out_tmux_preserve = plat.deliver_text(
                    "tmux直投不覆写剪贴板",
                    seq_id=20,
                    origin_window=tmux_win,
                )
                self.assertTrue(out_tmux_preserve.pasted)
                self.assertFalse(out_tmux_preserve.clipboard)
                self.assertFalse(out_tmux_preserve.used_clipboard_paste)
                self.assertEqual(tmux_injected, ["tmux直投不覆写剪贴板"])
                self.assertEqual(pbcopy_payloads, ["分屏A未贴第一段"])

                out_tmux_normal = plat.deliver_text(
                    "常规单段tmux直投亦不碰剪贴板",
                    seq_id=21,
                    origin_window=tmux_win,
                )
                self.assertTrue(out_tmux_normal.pasted)
                self.assertFalse(out_tmux_normal.clipboard)
                self.assertEqual(pbcopy_payloads, ["分屏A未贴第一段"])
            finally:
                daemon.close()

            # 5. Reusing MacOSPlatform for direct tmux delivery AFTER daemon.close() / plat.close() still succeeds!
            self.assertTrue(plat._closed)
            out_after_close = plat.deliver_text(
                "close后仍可tmux直投",
                seq_id=22,
                origin_window=tmux_win,
            )
            self.assertTrue(out_after_close.pasted)
            self.assertEqual(out_after_close.reason, "tmux")
            self.assertEqual(tmux_injected[-1], "close后仍可tmux直投")

    def test_macos_cmd_v_waits_for_key_state_release_and_rechecks_focus_while_direct_channels_do_not_wait(self) -> None:
        pbcopy_payloads: list[str] = []
        pbcopy_rcs: list[int] = []
        cmd_v_count = [0]
        cmd_v_rc = [0]
        beeps: list[str] = []
        cur_app = ["iTerm2", "com.googlecode.iterm2", "512", "claude [#abcd1234]"]

        def fake_run(cmd, *, stdin=None, input=None, capture_output=False, text=False, env=None, timeout=None, check=False, **kw):
            exe = Path(cmd[0]).name
            empty = "" if (text or kw.get("encoding")) else b""
            if exe == "pbcopy":
                rc = pbcopy_rcs.pop(0) if pbcopy_rcs else 0
                if rc == 0:
                    raw = input.decode("utf-8") if isinstance(input, (bytes, bytearray)) else str(input or "")
                    pbcopy_payloads.append(raw)
                return subprocess.CompletedProcess(cmd, rc, empty, empty)
            if exe == "tmux":
                return subprocess.CompletedProcess(cmd, 0, empty, empty)
            if exe == "osascript":
                script = cmd[cmd.index("-e") + 1] if "-e" in cmd and cmd.index("-e") + 1 < len(cmd) else ""
                if script == _GHOSTTY_INPUT_SCRIPT:
                    return subprocess.CompletedProcess(cmd, 0, "ok\n", "")
                if 'keystroke "v"' in script:
                    cmd_v_count[0] += 1
                    err = "System Events got an error: not allowed (1002)" if cmd_v_rc[0] != 0 else ""
                    return subprocess.CompletedProcess(cmd, cmd_v_rc[0], "", err)
                return subprocess.CompletedProcess(cmd, 0, _APPLE_SEP.join(cur_app) + "\n", "")
            if exe in ("git", "ps", "lsof", "pgrep"):
                return subprocess.CompletedProcess(cmd, 1, empty, empty)
            raise AssertionError(f"unexpected cmd: {cmd}")

        with tempfile.TemporaryDirectory() as td, mock.patch(
            "agent_voice_input.platform_macos.shutil.which", return_value="/usr/bin/mock"
        ), _patch_macos_subproc(fake_run):
            plat = MacOSPlatform(
                Config(),
                env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"},
                cache_dir=Path(td) / "cache",
            )
            plat._has_managed_shim = lambda: True  # type: ignore[method-assign]
            key_rpc_calls: list[tuple[dict[str, object], bool]] = []
            held_handler: list[Any] = [lambda: {"ok": True, "hotkey_held": True}]

            def dispatch_shim_rpc(
                payload: dict[str, object],
                timeout_sec: float = 0.8,
                *,
                allow_retry: bool = True,
                deadline: float | None = None,
                cancel_token: object = None,
                raise_not_sent: bool = False,
                on_sent: object = None,
            ) -> dict[str, object]:
                del timeout_sec, deadline, cancel_token, raise_not_sent, on_sent
                if payload.get("cmd") == "fg_window":
                    return {
                        "ok": True,
                        "hwnd": 100,
                        "process": cur_app[0],
                        "bundle_id": cur_app[1],
                        "pid": int(cur_app[2]),
                        "title": cur_app[3],
                        "ax_trusted": True,
                    }
                if payload.get("cmd") == "key_state":
                    key_rpc_calls.append((dict(payload), allow_retry))
                    return held_handler[0]()
                return {"ok": True}

            plat._shim_rpc = dispatch_shim_rpc  # type: ignore[method-assign]

            # 1. Ghostty 'input text' and 'tmux paste-buffer' NEVER wait on key_state even when hotkey is held
            cur_app[:] = ["Ghostty", GHOSTTY_BUNDLE_ID, "901", ""]
            out_g = plat.deliver_text(
                "Ghostty按住热键直投",
                seq_id=1,
                origin_window=ForegroundWindow(0, "Ghostty", "codex", GHOSTTY_BUNDLE_ID, surface_id="surf-1"),
            )
            self.assertTrue(out_g.pasted)
            self.assertEqual(key_rpc_calls, [])

            cur_app[:] = ["iTerm2", "com.googlecode.iterm2", "512", "tmux"]
            plat.env["TMUX"] = "/tmp/s,123,0"
            tmux_origin = plat.get_foreground_window()
            out_t = plat.deliver_text(
                "tmux按住热键直投",
                seq_id=2,
                origin_window=tmux_origin,
            )
            self.assertTrue(out_t.pasted)
            self.assertEqual(out_t.reason, "tmux")
            self.assertEqual(key_rpc_calls, [])
            plat.env.pop("TMUX", None)

            # 2. System Events Cmd+V polls key_state (allow_retry=False) until released, re-verifies focus, then pastes
            pbcopy_payloads.clear()
            origin_iterm = ForegroundWindow(100, "iTerm2", "claude [#abcd1234]", "com.googlecode.iterm2")
            cur_app[:] = ["iTerm2", "com.googlecode.iterm2", "512", "claude [#abcd1234]"]
            held_seq = iter(
                [
                    {"ok": True, "hotkey_held": True},
                    {"ok": True, "hotkey_held": True},
                    {"ok": True, "hotkey_held": False},
                ]
            )
            held_handler[0] = lambda: next(held_seq)
            settle_called = [0]
            out_cv = plat.deliver_text(
                "松键后CmdV粘贴",
                seq_id=3,
                origin_window=origin_iterm,
                before_clipboard_write=lambda: settle_called.__setitem__(0, settle_called[0] + 1),
            )
            self.assertTrue(out_cv.pasted)
            self.assertTrue(out_cv.clipboard)
            self.assertTrue(out_cv.used_clipboard_paste)
            self.assertEqual(cmd_v_count[0], 1)
            self.assertEqual(settle_called[0], 1)
            self.assertEqual(pbcopy_payloads, ["松键后CmdV粘贴"])
            self.assertEqual(len(key_rpc_calls), 3)
            for req, allow_retry in key_rpc_calls:
                self.assertEqual(req.get("cmd"), "key_state")
                self.assertFalse(allow_retry)

            # 3. Focus switches to Safari while hotkey is held -> post-release recheck skips Cmd+V & writes fallback_clipboard_text
            pbcopy_payloads.clear()
            key_rpc_calls.clear()
            cmd_v_count[0] = 0
            drift_step = [0]

            def on_key_drift() -> dict[str, object]:
                drift_step[0] += 1
                if drift_step[0] == 1:
                    return {"ok": True, "hotkey_held": True}
                cur_app[:] = ["Safari", "com.apple.Safari", "777", "Docs"]
                return {"ok": True, "hotkey_held": False}

            held_handler[0] = on_key_drift
            cur_app[:] = ["iTerm2", "com.googlecode.iterm2", "512", "claude [#abcd1234]"]
            out_cv_drift = plat.deliver_text(
                "松键前切到了浏览器",
                seq_id=4,
                origin_window=origin_iterm,
            )
            self.assertFalse(out_cv_drift.pasted)
            self.assertTrue(out_cv_drift.clipboard)
            self.assertFalse(out_cv_drift.used_clipboard_paste)
            self.assertEqual(out_cv_drift.reason, "focus_changed")
            self.assertEqual(cmd_v_count[0], 0)
            self.assertEqual(pbcopy_payloads, ["松键前切到了浏览器"])

            # 4. Hold timeout safety net -> writes text persistently without sending Cmd+V
            pbcopy_payloads.clear()
            plat._paste_hold_timeout_sec = 0.08
            cur_app[:] = ["iTerm2", "com.googlecode.iterm2", "512", "claude [#abcd1234]"]
            held_handler[0] = lambda: {"ok": True, "hotkey_held": True}
            out_cv_to = plat.deliver_text(
                "长按超时回退",
                seq_id=5,
                origin_window=origin_iterm,
            )
            self.assertFalse(out_cv_to.pasted)
            self.assertTrue(out_cv_to.clipboard)
            self.assertEqual(out_cv_to.reason, "hotkey_held")
            self.assertEqual(cmd_v_count[0], 0)
            self.assertEqual(pbcopy_payloads, ["长按超时回退"])

            # 5. Settle wait BEFORE key_state & focus check: focus drifting during before_clipboard_write
            #    skips Cmd+V, writes text once, and does NOT call before_clipboard_write twice!
            pbcopy_payloads.clear()
            key_rpc_calls.clear()
            cmd_v_count[0] = 0
            plat._paste_hold_timeout_sec = 1.0
            cur_app[:] = ["iTerm2", "com.googlecode.iterm2", "512", "claude [#abcd1234]"]
            held_handler[0] = lambda: {"ok": True, "hotkey_held": False}
            settle_invocations = [0]

            def settle_switches_focus() -> bool:
                settle_invocations[0] += 1
                self.assertEqual(key_rpc_calls, [], "before_clipboard_write must execute BEFORE key_state polling")
                cur_app[:] = ["Safari", "com.apple.Safari", "777", "Docs"]
                return True

            out_settle_drift = plat.deliver_text(
                "冷却等待期间切走窗口",
                seq_id=6,
                origin_window=origin_iterm,
                before_clipboard_write=settle_switches_focus,
            )
            self.assertFalse(out_settle_drift.pasted)
            self.assertTrue(out_settle_drift.clipboard)
            self.assertEqual(out_settle_drift.reason, "focus_changed")
            self.assertEqual(cmd_v_count[0], 0)
            self.assertEqual(settle_invocations[0], 1)
            self.assertEqual(pbcopy_payloads, ["冷却等待期间切走窗口"])

            # 6. Transient key_state failures (None / ok:False / exception) NEVER prematurely release Cmd+V
            pbcopy_payloads.clear()
            key_rpc_calls.clear()
            cmd_v_count[0] = 0
            cur_app[:] = ["iTerm2", "com.googlecode.iterm2", "512", "claude [#abcd1234]"]
            flaky_step = [0]

            def flaky_key_state() -> Any:
                flaky_step[0] += 1
                if flaky_step[0] == 1:
                    return None
                if flaky_step[0] == 2:
                    return {"ok": False, "error": "busy"}
                if flaky_step[0] == 3:
                    raise RuntimeError("transient_rpc_timeout")
                if flaky_step[0] == 4:
                    return {"ok": True, "hotkey_held": True}
                return {"ok": True, "hotkey_held": False}

            held_handler[0] = flaky_key_state
            out_flaky_ok = plat.deliver_text("瞬时RPC抖动后松键粘贴", seq_id=7, origin_window=origin_iterm)
            self.assertTrue(out_flaky_ok.pasted)
            self.assertEqual(flaky_step[0], 5)
            self.assertEqual(cmd_v_count[0], 1)

            pbcopy_payloads.clear()
            cmd_v_count[0] = 0
            plat._paste_hold_timeout_sec = 0.08
            held_handler[0] = lambda: None
            out_none_timeout = plat.deliver_text(
                "key_state持续None超时回退",
                seq_id=8,
                origin_window=origin_iterm,
            )
            self.assertFalse(out_none_timeout.pasted)
            self.assertTrue(out_none_timeout.clipboard)
            self.assertEqual(out_none_timeout.reason, "hotkey_held")
            self.assertEqual(cmd_v_count[0], 0)
            self.assertEqual(pbcopy_payloads, ["key_state持续None超时回退"])

            # 7. pbcopy fails on clipboard write:
            #    must report clipboard=False, reason="clipboard_failed" (never false 'copied'), and daemon saves failed audio!
            plat.beep = lambda kind: beeps.append(kind)  # type: ignore[method-assign]
            pbcopy_payloads.clear()
            beeps.clear()
            cmd_v_count[0] = 0
            cmd_v_rc[0] = 1
            pbcopy_rcs[:] = [1]
            plat._paste_hold_timeout_sec = 1.0
            held_handler[0] = lambda: {"ok": True, "hotkey_held": False}
            out_restore_fail = plat.deliver_text(
                "单段首写失败",
                seq_id=9,
                origin_window=origin_iterm,
            )
            self.assertFalse(out_restore_fail.pasted)
            self.assertFalse(out_restore_fail.clipboard)
            self.assertEqual(out_restore_fail.reason, "clipboard_failed")
            self.assertEqual(beeps, [], "must not play focus beep when clipboard write failed")

            # Verify end-to-end with VoiceInputDaemon: emits 'error' (never 'copied') and stashes failed WAV!
            hud_seen: list[str] = []
            plat.hud = lambda st, **_kw: hud_seen.append(st)  # type: ignore[method-assign]
            plat.start_recording = lambda _rt, *, loopback=False, seq_id=None, cancel_token=None: None  # type: ignore[method-assign]
            plat.stop_recording = lambda *, drain=True: (_voiced_wav(), "avfoundation")  # type: ignore[method-assign]
            rt_fail = Path(td) / "rt_restore_fail"
            daemon_rf = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="off")),
                env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"},
                runtime_dir=rt_fail,
                platform=plat,
                asr_provider=_StubAsr("需写板但失败的本段"),
                refiner=create_refiner(Config(refiner=RefinerConfig(provider="off"))),
                tracker=SessionTracker(home_dir=Path(td), env={"HOME": td}, runtime_dir=rt_fail, proc_root=Path(td) / "noproc"),
                paste_settle_sec=0.0,
            )
            try:
                pbcopy_rcs[:] = [1]
                daemon_rf.handle_trigger("toggle", origin_iterm)
                daemon_rf._last_trigger_ts = -1e9
                r_rf = daemon_rf.handle_trigger("toggle")
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon_rf.last_result.get("seq_id") != r_rf["seq_id"]:
                    time.sleep(0.02)
                self.assertFalse(daemon_rf.last_result["ok"])
                self.assertFalse(daemon_rf.last_result["pasted"])
                self.assertEqual(daemon_rf.last_result["paste_reason"], "clipboard_failed")
                self.assertEqual(daemon_rf.last_result["delivery_status"], "undelivered_recoverable")
                self.assertNotIn("copied", hud_seen)
                self.assertIn("paste_failed_retry", hud_seen)
                saved_wav = str(daemon_rf.last_result.get("saved_audio") or "")
                self.assertTrue(saved_wav and Path(saved_wav).is_file())
            finally:
                daemon_rf.close()

            # 8. Managed shim dies & disables itself mid-key_state wait: MUST fall back to clipboard (never fire Cmd+V!)
            plat.__dict__.pop("_has_managed_shim", None)
            plat._closed = False
            plat._shim_disabled = False
            plat._on_event = lambda _m: None
            pbcopy_rcs.clear()
            pbcopy_payloads.clear()
            cmd_v_count[0] = 0
            cmd_v_rc[0] = 0
            plat._paste_hold_timeout_sec = 5.0

            def shim_dies_and_disables() -> Any:
                plat._shim_disabled = True
                return None

            held_handler[0] = shim_dies_and_disables
            t_disable0 = time.monotonic()
            out_shim_died = plat.deliver_text(
                "shim失效回退段",
                seq_id=11,
                origin_window=origin_iterm,
            )
            elapsed_disable = time.monotonic() - t_disable0
            self.assertFalse(out_shim_died.pasted)
            self.assertTrue(out_shim_died.clipboard)
            self.assertEqual(out_shim_died.reason, "focus_changed")
            self.assertEqual(cmd_v_count[0], 0, "must NEVER fire Cmd+V when managed shim disappears before confirming key release")
            self.assertLess(elapsed_disable, 1.0, "must fail over to clipboard immediately when shim becomes disabled")
            self.assertEqual(pbcopy_payloads, ["shim失效回退段"])

            # 9. before_commit returning False aborts AFTER key_state release wait and BEFORE pbcopy / Cmd+V / Ghostty
            pbcopy_payloads.clear()
            cmd_v_count[0] = 0
            key_seq_cancel = iter(
                [
                    {"ok": True, "hotkey_held": True},
                    {"ok": True, "hotkey_held": False},
                ]
            )
            held_handler[0] = lambda: next(key_seq_cancel)
            commit_calls = [0]
            out_cancel_cmdv = plat.deliver_text(
                "绝不写入剪贴板或按Cmd+V",
                seq_id=12,
                origin_window=origin_iterm,
                before_commit=lambda: (commit_calls.__setitem__(0, commit_calls[0] + 1) or False),
            )
            self.assertEqual(commit_calls[0], 1)
            self.assertFalse(out_cancel_cmdv.pasted)
            self.assertFalse(out_cancel_cmdv.clipboard)
            self.assertEqual(out_cancel_cmdv.reason, "cancelled")
            self.assertEqual(pbcopy_payloads, [])
            self.assertEqual(cmd_v_count[0], 0)

            ghostty_osa_calls: list[list[str]] = []
            orig_run_osa = plat._run_osascript
            plat._run_osascript = lambda args, **kw: (ghostty_osa_calls.append(list(args)) or orig_run_osa(args, **kw))  # type: ignore[method-assign]
            out_cancel_ghostty = plat.deliver_text(
                "绝不注入Ghostty",
                seq_id=13,
                origin_window=ForegroundWindow(100, "Ghostty", "agy", "com.mitchellh.ghostty", surface_id="surf-9"),
                before_commit=lambda: False,
            )
            self.assertFalse(out_cancel_ghostty.pasted)
            self.assertEqual(out_cancel_ghostty.reason, "cancelled")
            self.assertEqual(ghostty_osa_calls, [])

    def test_macos_paste_clip_capability_single_slot_guard_and_timeout_fallback(self) -> None:
        mock_paste_clip_shim = (
            "import json, sys\n"
            "clip = {'kind': 'png', 'val': 'IMAGE_0_BYTES', 'transient': False, 'concealed': False, 'seq': 10}\n"
            "saved = None\n"
            "exp_seq = -1\n"
            "pending = False\n"
            "cur_app = ['ChatGPT', 'com.openai.chat', 42]\n"
            "mode = 'ok'\n"
            "def flush_restore():\n"
            "    global saved, exp_seq, pending\n"
            "    if not pending: return\n"
            "    snap, exp = saved, exp_seq\n"
            "    saved, exp_seq, pending = None, -1, False\n"
            "    if snap is None or clip['seq'] != exp: return\n"
            "    if snap['kind'] == 'clear':\n"
            "        clip.update(kind='empty', val='', transient=False, concealed=False, seq=clip['seq'] + 1)\n"
            "    else:\n"
            "        clip.update(kind=snap['kind'], val=snap['val'], transient=True, concealed=False, seq=clip['seq'] + 1)\n"
            "sys.stdout.write(json.dumps({'event': 'ready', 'caps': ['paste_clip']}) + '\\n'); sys.stdout.flush()\n"
            "for ln in sys.stdin:\n"
            "    req = json.loads(ln)\n"
            "    op = req.get('cmd')\n"
            "    sid = req.get('seq_id', 0)\n"
            "    if op == 'quit':\n"
            "        flush_restore()\n"
            "        break\n"
            "    if op == 'fg_window':\n"
            "        sys.stdout.write(json.dumps({'type': 'reply', 'reply': 'fg_window', 'seq_id': sid, 'ok': True, "
            "'hwnd': cur_app[2], 'process': cur_app[0], 'bundle_id': cur_app[1], 'pid': 900, 'title': 'Chat', 'ax_trusted': True}) + '\\n'); sys.stdout.flush()\n"
            "        continue\n"
            "    if op == 'key_state':\n"
            "        sys.stdout.write(json.dumps({'type': 'reply', 'reply': 'key_state', 'seq_id': sid, 'ok': True, 'hotkey_held': False}) + '\\n'); sys.stdout.flush()\n"
            "        continue\n"
            "    if op == 'test_ctl':\n"
            "        act = req.get('act')\n"
            "        if act == 'flush': flush_restore()\n"
            "        elif act == 'user_copy': clip.update(kind=req.get('kind', 'text'), val=req['val'], transient=False, concealed=bool(req.get('concealed')), seq=clip['seq'] + 1)\n"
            "        elif act == 'set_mode': mode = req['mode']\n"
            "        elif act == 'set_app': cur_app[:] = [req['proc'], req['bundle'], int(req['hwnd'])]\n"
            "        sys.stdout.write(json.dumps({'type': 'reply', 'reply': 'test_ctl', 'seq_id': sid, 'ok': True, 'clip': dict(clip), 'pending': pending}) + '\\n'); sys.stdout.flush()\n"
            "        continue\n"
            "    if op == 'paste_cmd_v':\n"
            "        txt = req.get('text', '')\n"
            "        fb = txt\n"
            "        if req.get('force_clipboard_only'):\n"
            "            saved, pending = None, False\n"
            "            clip.update(kind='text', val=fb, transient=False, concealed=False, seq=clip['seq'] + 1)\n"
            "            sys.stdout.write(json.dumps({'type': 'reply', 'reply': 'paste_cmd_v', 'seq_id': sid, 'ok': True, 'posted': False, 'clipboard': True, 'reason': 'clipboard_only'}) + '\\n'); sys.stdout.flush()\n"
            "            continue\n"
            "        if mode == 'ax_denied':\n"
            "            saved, pending = None, False\n"
            "            clip.update(kind='text', val=fb, transient=False, concealed=False, seq=clip['seq'] + 1)\n"
            "            sys.stdout.write(json.dumps({'type': 'reply', 'reply': 'paste_cmd_v', 'seq_id': sid, 'ok': True, 'posted': False, 'clipboard': True, 'reason': 'accessibility_denied'}) + '\\n'); sys.stdout.flush()\n"
            "            continue\n"
            "        exp_b = (req.get('expect_bundle_id') or '').lower()\n"
            "        exp_h = int(req.get('expect_hwnd') or 0)\n"
            "        if (exp_b and exp_b != cur_app[1].lower()) or (exp_h > 0 and exp_h != cur_app[2]):\n"
            "            saved, pending = None, False\n"
            "            clip.update(kind='text', val=fb, transient=False, concealed=False, seq=clip['seq'] + 1)\n"
            "            sys.stdout.write(json.dumps({'type': 'reply', 'reply': 'paste_cmd_v', 'seq_id': sid, 'ok': True, 'posted': False, 'clipboard': True, 'reason': 'focus_changed', 'fg_process': cur_app[0]}) + '\\n'); sys.stdout.flush()\n"
            "            continue\n"
            "        if not pending or clip['seq'] != exp_seq:\n"
            "            if clip['kind'] == 'empty' or clip.get('concealed'): saved = {'kind': 'clear', 'val': ''}\n"
            "            elif clip['kind'] == 'oversize': saved = None\n"
            "            else: saved = {'kind': clip['kind'], 'val': clip['val']}\n"
            "        clip.update(kind='text', val=txt, transient=True, concealed=False, seq=clip['seq'] + 1)\n"
            "        if mode == 'cg_fail':\n"
            "            saved, pending = None, False\n"
            "            clip.update(kind='text', val=fb, transient=False, concealed=False, seq=clip['seq'] + 1)\n"
            "            sys.stdout.write(json.dumps({'type': 'reply', 'reply': 'paste_cmd_v', 'seq_id': sid, 'ok': True, 'posted': False, 'clipboard': True, 'reason': 'cgevent_failed', 'fg_process': cur_app[0]}) + '\\n'); sys.stdout.flush()\n"
            "            continue\n"
            "        if saved is not None:\n"
            "            exp_seq = clip['seq']; pending = True\n"
            "        else:\n"
            "            pending = False\n"
            "        sys.stdout.write(json.dumps({'type': 'reply', 'reply': 'paste_cmd_v', 'seq_id': sid, 'ok': True, 'posted': True, 'clipboard': True, 'reason': 'ok', 'fg_process': cur_app[0]}) + '\\n'); sys.stdout.flush()\n"
        )

        pbcopy_writes: list[str] = []
        osa_cmd_v_calls = [0]
        beeps: list[str] = []

        def fake_run(
            cmd: list[str],
            *,
            stdin: object = None,
            input: object = None,
            capture_output: bool = False,
            text: bool = False,
            env: object = None,
            timeout: object = None,
            check: bool = False,
            **kw: object,
        ) -> subprocess.CompletedProcess[object]:
            del stdin, capture_output, env, timeout, check
            exe = Path(cmd[0]).name
            empty: object = "" if (text or kw.get("encoding")) else b""
            if exe == "pbcopy":
                raw = input.decode("utf-8") if isinstance(input, (bytes, bytearray)) else str(input or "")
                pbcopy_writes.append(raw)
                return subprocess.CompletedProcess(cmd, 0, empty, empty)
            if exe == "osascript":
                script = cmd[2] if len(cmd) > 2 else ""
                if 'keystroke "v"' in script:
                    osa_cmd_v_calls[0] += 1
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if exe in ("ps", "lsof", "pgrep", "git", "tmux"):
                return subprocess.CompletedProcess(cmd, 1, empty, empty)
            raise AssertionError(f"unexpected subprocess cmd: {cmd}")

        with tempfile.TemporaryDirectory() as td, mock.patch(
            "agent_voice_input.platform_macos.shutil.which", return_value="/usr/bin/mock"
        ), _patch_macos_subproc(fake_run):
            plat = MacOSPlatform(
                Config(),
                env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"},
                cache_dir=Path(td) / "cache",
                shim_cmd_factory=lambda: [sys.executable, "-u", "-c", mock_paste_clip_shim],
            )
            plat.beep = lambda kind: beeps.append(kind)  # type: ignore[method-assign]
            try:
                plat.start_event_listener(lambda _e: None)
                self.assertIn("paste_clip", plat._shim_caps)
                self.assertTrue(plat._shim_supports_paste_clip())
                origin = ForegroundWindow(hwnd=42, process="ChatGPT", title="Chat", bundle_id="com.openai.chat", pid=900)

                # 1. Rapid-fire #1 + #2 uses shim one-shot paste_cmd_v (zero pbcopy subprocess!) and restores IMAGE_0_BYTES
                out1 = plat.deliver_text("第一句口述", seq_id=1, origin_window=origin)
                out2 = plat.deliver_text("第二句连发", seq_id=2, origin_window=origin)
                self.assertTrue(out1.pasted and out1.used_clipboard_paste)
                self.assertTrue(out2.pasted and out2.used_clipboard_paste)
                self.assertEqual(pbcopy_writes, [])
                self.assertEqual(osa_cmd_v_calls[0], 0)
                st_flush = plat._shim_rpc({"cmd": "test_ctl", "act": "flush"}, timeout_sec=2.0) or {}
                self.assertEqual(st_flush["clip"]["kind"], "png")
                self.assertEqual(st_flush["clip"]["val"], "IMAGE_0_BYTES")

                # 2. Manual Cmd+C during 1200ms pending window is NEVER overwritten on restore flush
                self.assertTrue(plat.deliver_text("临时粘贴句", seq_id=3, origin_window=origin).pasted)
                plat._shim_rpc({"cmd": "test_ctl", "act": "user_copy", "kind": "text", "val": "用户手动Cmd+C"}, timeout_sec=2.0)
                st_user = plat._shim_rpc({"cmd": "test_ctl", "act": "flush"}, timeout_sec=2.0) or {}
                self.assertEqual(st_user["clip"]["val"], "用户手动Cmd+C")

                # 3. ConcealedType password manager secret -> cleared on restore flush (never retained in plaintext)
                plat._shim_rpc({"cmd": "test_ctl", "act": "user_copy", "kind": "text", "val": "s3cr3t!", "concealed": True}, timeout_sec=2.0)
                self.assertTrue(plat.deliver_text("密码后口述", seq_id=4, origin_window=origin).pasted)
                st_pw = plat._shim_rpc({"cmd": "test_ctl", "act": "flush"}, timeout_sec=2.0) or {}
                self.assertEqual(st_pw["clip"]["kind"], "empty")
                self.assertEqual(st_pw["clip"]["val"], "")

                # 4. Mid-flight focus drift / accessibility_denied cancels pending restore and persists fallback_text without transient marker
                plat._shim_rpc({"cmd": "test_ctl", "act": "user_copy", "kind": "png", "val": "IMG_BEFORE_FB"}, timeout_sec=2.0)
                self.assertTrue(plat.deliver_text("前一句正常", seq_id=5, origin_window=origin).pasted)
                plat._shim_rpc({"cmd": "test_ctl", "act": "set_mode", "mode": "ax_denied"}, timeout_sec=2.0)
                beeps.clear()
                out_ax = plat.deliver_text("权限拒绝句", seq_id=6, origin_window=origin)
                self.assertFalse(out_ax.pasted)
                self.assertTrue(out_ax.clipboard)
                self.assertIn("accessibility_denied", out_ax.reason)
                self.assertEqual(beeps, ["focus"])
                self.assertEqual(pbcopy_writes, [])
                st_ax = plat._shim_rpc({"cmd": "test_ctl", "act": "flush"}, timeout_sec=2.0) or {}
                self.assertEqual(st_ax["clip"]["val"], "权限拒绝句")
                self.assertFalse(st_ax["clip"]["transient"])

                # 5. Stale/expired shim paste_cmd_v reply OR None timeout NEVER fires osascript Cmd+V AND NEVER blind-writes pbcopy!
                #    Returns pasted=False, clipboard=False, reason="shim_paste_unconfirmed" so daemon stashes WAV in failed/.
                plat._shim_rpc({"cmd": "test_ctl", "act": "set_mode", "mode": "ok"}, timeout_sec=2.0)
                orig_rpc = plat._shim_rpc
                plat._shim_rpc = lambda payload, timeout_sec=1.5, **kw: (  # type: ignore[method-assign]
                    {"type": "reply", "reply": "paste_cmd_v", "ok": True, "posted": False, "clipboard": False, "reason": "shim_paste_unconfirmed"}
                    if payload.get("cmd") == "paste_cmd_v"
                    else orig_rpc(payload, timeout_sec=timeout_sec, **kw)
                )
                beeps.clear()
                pbcopy_writes.clear()
                out_exp = plat.deliver_text("队列过期防迟贴", seq_id=7, origin_window=origin)
                self.assertFalse(out_exp.pasted)
                self.assertFalse(out_exp.clipboard)
                self.assertEqual(out_exp.reason, "shim_paste_unconfirmed")
                self.assertEqual(osa_cmd_v_calls[0], 0)
                self.assertEqual(pbcopy_writes, [])
                self.assertEqual(beeps, [])

                pbcopy_writes.clear()
                plat._shim_rpc = lambda payload, timeout_sec=1.5, **kw: (  # type: ignore[method-assign]
                    None if payload.get("cmd") == "paste_cmd_v" else orig_rpc(payload, timeout_sec=timeout_sec, **kw)
                )
                beeps.clear()
                out_to = plat.deliver_text("超时防双贴", seq_id=8, origin_window=origin)
                self.assertFalse(out_to.pasted)
                self.assertFalse(out_to.clipboard)
                self.assertEqual(out_to.reason, "shim_paste_unconfirmed")
                self.assertEqual(osa_cmd_v_calls[0], 0)
                self.assertEqual(pbcopy_writes, [])
                self.assertEqual(beeps, [])

                # 6. Python-detected focus drift with online paste_clip shim routes via force_clipboard_only=True
                #    (cancels pending restore, persists text, ZERO pbcopy subprocesses!).
                plat._shim_rpc = orig_rpc  # type: ignore[method-assign]
                plat._shim_rpc({"cmd": "test_ctl", "act": "user_copy", "kind": "png", "val": "IMG_BEFORE_PY_DRIFT"}, timeout_sec=2.0)
                self.assertTrue(plat.deliver_text("漂移前一句", seq_id=9, origin_window=origin).pasted)
                pbcopy_writes.clear()
                beeps.clear()
                drifted_origin = ForegroundWindow(hwnd=42, process="ChatGPT", title="Chat", bundle_id="com.openai.chat", pid=900, origin_drifted=True)
                out_py_drift = plat.deliver_text("切窗仅写板", seq_id=10, origin_window=drifted_origin)
                self.assertFalse(out_py_drift.pasted)
                self.assertTrue(out_py_drift.clipboard)
                self.assertEqual(out_py_drift.reason, "focus_changed")
                self.assertEqual(pbcopy_writes, [])
                self.assertEqual(beeps, ["focus"])
                st_drift = plat._shim_rpc({"cmd": "test_ctl", "act": "flush"}, timeout_sec=2.0) or {}
                self.assertEqual(st_drift["clip"]["val"], "切窗仅写板")
                self.assertFalse(st_drift["clip"]["transient"])
                self.assertFalse(st_drift["pending"])

                # 7. Non-paste shim replies with clipboard=False (e.g. clipboard_failed / key_held unconfirmed)
                #    NEVER trigger hot-path pbcopy overwrites.
                for safe_reason, seq_no in (("clipboard_failed", 11), ("key_held", 12)):
                    pbcopy_writes.clear()
                    beeps.clear()
                    plat._shim_rpc = lambda payload, timeout_sec=1.5, _r=safe_reason, **kw: (  # type: ignore[method-assign]
                        {
                            "type": "reply",
                            "reply": "paste_cmd_v",
                            "ok": True,
                            "posted": False,
                            "clipboard": False,
                            "reason": _r,
                            "fg_process": "Notes",
                        }
                        if payload.get("cmd") == "paste_cmd_v"
                        else orig_rpc(payload, timeout_sec=timeout_sec, **kw)
                    )
                    out_safe = plat.deliver_text(
                        f"安全保板_{safe_reason}",
                        seq_id=seq_no,
                        origin_window=origin,
                    )
                    self.assertFalse(out_safe.pasted)
                    self.assertFalse(out_safe.clipboard)
                    self.assertEqual(out_safe.reason, safe_reason)
                    self.assertEqual(out_safe.fg_process, "Notes")
                    self.assertEqual(pbcopy_writes, [])
                    self.assertEqual(osa_cmd_v_calls[0], 0)

                # 8. force_clipboard_only returning paste_deadline_exceeded propagates reason & clipboard=False without beep/pbcopy
                pbcopy_writes.clear()
                beeps.clear()
                seen_mac_deadlines: list[tuple[bool, int, float]] = []

                def _capture_fb_exp(payload: dict[str, object], timeout_sec: float = 1.5, **kw: object) -> dict[str, object] | None:
                    if payload.get("cmd") == "paste_cmd_v":
                        seen_mac_deadlines.append((bool(payload.get("force_clipboard_only")), int(payload.get("deadline_ms") or 0), float(timeout_sec)))
                        if payload.get("force_clipboard_only"):
                            return {
                                "type": "reply",
                                "reply": "paste_cmd_v",
                                "ok": True,
                                "posted": False,
                                "clipboard": False,
                                "reason": "paste_deadline_exceeded",
                            }
                    return orig_rpc(payload, timeout_sec=timeout_sec, **kw)

                plat._shim_rpc = _capture_fb_exp  # type: ignore[method-assign]
                out_fb_exp = plat.deliver_text(
                    "切窗过期防覆盖",
                    seq_id=13,
                    origin_window=drifted_origin,
                )
                self.assertFalse(out_fb_exp.pasted)
                self.assertFalse(out_fb_exp.clipboard)
                self.assertEqual(out_fb_exp.reason, "paste_deadline_exceeded")
                self.assertEqual(pbcopy_writes, [])
                self.assertEqual(beeps, [])
                out_clip_ok = plat.deliver_text("显式deadline检查", seq_id=130, origin_window=origin)
                self.assertTrue(out_clip_ok.pasted)
                self.assertEqual(seen_mac_deadlines, [(True, 2800, 5.0), (False, 2800, 5.0)])

                # 9. Degraded legacy non-paste_clip path (caps cleared after shim exit/restart):
                #    RPC timeout on _post_cmd_v MUST NOT perform a second pbcopy overwrite (A+B)
                #    and MUST return clipboard=False, reason="shim_paste_unconfirmed" so daemon stashes in failed/.
                plat._shim_caps = frozenset()
                self.assertFalse(plat._shim_supports_paste_clip())
                pbcopy_writes.clear()
                beeps.clear()
                legacy_deadlines: list[tuple[int, float]] = []

                def _capture_legacy_to(payload: dict[str, object], timeout_sec: float = 1.0, **kw: object) -> dict[str, object] | None:
                    if payload.get("cmd") == "paste_cmd_v":
                        legacy_deadlines.append((int(payload.get("deadline_ms") or 0), float(timeout_sec)))
                        return None
                    return orig_rpc(payload, timeout_sec=timeout_sec, **kw)

                plat._shim_rpc = _capture_legacy_to  # type: ignore[method-assign]
                out_legacy_to = plat.deliver_text(
                    "本句B",
                    seq_id=14,
                    origin_window=origin,
                )
                self.assertFalse(out_legacy_to.pasted)
                self.assertFalse(out_legacy_to.clipboard)
                self.assertEqual(out_legacy_to.reason, "shim_paste_unconfirmed")
                self.assertEqual(pbcopy_writes, ["本句B"])
                self.assertEqual(beeps, [])
                self.assertEqual(osa_cmd_v_calls[0], 0)
                self.assertEqual(legacy_deadlines, [(750, 1.0)])

                # 10. _last_clipboard_paste_mono is recorded ONLY when mac_shim paste_clip armed async restore,
                #     and reset to 0.0 on synchronous pbcopy fallback so CLI once/retry never sleeps 1200ms needlessly.
                plat._shim_caps = frozenset({"paste_clip"})
                plat._shim_rpc = lambda payload, **kw: (  # type: ignore[method-assign]
                    {"ok": True, "posted": True, "clipboard": True, "reason": "ok", "fg_process": "Notes"}
                    if payload.get("cmd") == "paste_clip"
                    else orig_rpc(payload, **kw)
                )
                out_shim_ok = plat.deliver_text("shim_ok", seq_id=15, origin_window=origin)
                self.assertTrue(out_shim_ok.pasted and out_shim_ok.used_clipboard_paste)
                self.assertGreater(plat._last_clipboard_paste_mono, 0.0)
                self.assertEqual(plat.async_clipboard_restore_sec, MACOS_CLIP_RESTORE_DELAY_SEC)

                plat._shim_caps = frozenset()
                plat._shim_rpc = lambda payload, **kw: (  # type: ignore[method-assign]
                    {"ok": True, "posted": True, "reason": "ok", "fg_process": "Notes"}
                    if payload.get("cmd") == "paste_cmd_v"
                    else orig_rpc(payload, **kw)
                )
                out_pb_ok = plat.deliver_text("pbcopy_ok", seq_id=16, origin_window=origin)
                self.assertTrue(out_pb_ok.pasted and out_pb_ok.used_clipboard_paste)
                self.assertEqual(plat._last_clipboard_paste_mono, 0.0)
                self.assertEqual(plat.async_clipboard_restore_sec, 0.0)
            finally:
                plat.close()

    def test_graceful_shim_cold_timeout_recovers_and_iterm2_osa_cooldown_expires(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            spawns = [0]
            ready_evt = threading.Event()
            cold_then_fast_script = (
                "import json, sys, time\n"
                "gen = int(sys.argv[1])\n"
                "if gen == 1:\n"
                "    time.sleep(5.0)\n"
                "sys.stdout.write(json.dumps({'event': 'ready'}) + '\\n')\n"
                "sys.stdout.flush()\n"
                "sys.stdout.write(json.dumps({'event': 'test_online', 'gen': gen}) + '\\n')\n"
                "sys.stdout.flush()\n"
                "for ln in sys.stdin:\n"
                "    pass\n"
            )

            class _FastTimeoutMacPlatform(MacOSPlatform):
                _shim_ready_timeout = 0.12
                _shim_backoff_base = 0.05

            seen_gen: list[int] = []
            plat_holder: list[_FastTimeoutMacPlatform] = []

            def _cold_then_fast_factory() -> list[str]:
                spawns[0] += 1
                if spawns[0] >= 2 and plat_holder:
                    # Gen 2 is the healthy respawn: give ample readiness budget under 4-worker load
                    plat_holder[0]._shim_ready_timeout = 3.0
                return [sys.executable, "-u", "-c", cold_then_fast_script, str(spawns[0])]

            plat = _FastTimeoutMacPlatform(
                Config(),
                env={"HOME": str(tmp)},
                cache_dir=tmp / "cache",
                shim_cmd_factory=_cold_then_fast_factory,
            )
            plat_holder.append(plat)
            try:
                plat.start_event_listener(
                    lambda m: (seen_gen.append(int(m["gen"])), ready_evt.set())
                    if m.get("event") == "test_online"
                    else None
                )
                self.assertFalse(plat._shim_disabled, "single cold readiness timeout must not permanently disable mac_shim")
                self.assertTrue(ready_evt.wait(timeout=3.0), "background respawn did not recover mac_shim after cold timeout")
                self.assertEqual(seen_gen, [2])
                self.assertFalse(plat._shim_disabled)
            finally:
                plat.close()

            # iTerm2 -1743 Automation denial cools down and recovers once permission is granted
            plat_it = MacOSPlatform(Config(), env={"HOME": str(tmp), "PATH": "/usr/bin"}, cache_dir=tmp / "cache")
            try:
                osa_mode = ["denied"]
                fake_now = [100.0]

                def _fake_osa(_args: list[str], *, timeout: float = 2.5, **_kw: Any) -> subprocess.CompletedProcess[str]:
                    del timeout
                    if osa_mode[0] == "denied":
                        return subprocess.CompletedProcess(["osascript"], 1, "", "execution error: Not authorized (-1743)")
                    return subprocess.CompletedProcess(
                        ["osascript"],
                        0,
                        _APPLE_SEP.join(["it1", "77", "/dev/ttys008", "claude", "proj"]) + "\n",
                        "",
                    )

                with mock.patch("agent_voice_input.platform_macos._can_automate_bundle_without_prompt", return_value=True), mock.patch.object(
                    plat_it, "_run_osascript", side_effect=_fake_osa
                ), mock.patch("agent_voice_input.platform_macos.time.monotonic", side_effect=lambda: fake_now[0]):
                    self.assertEqual(plat_it._query_iterm2_terminal_ex(), ("err", None))
                    osa_mode[0] = "ok"
                    # Within 60s cooldown: skipped without invoking osascript
                    fake_now[0] = 120.0
                    self.assertEqual(plat_it._query_iterm2_terminal_ex(), ("err", None))
                    # Past 60s cooldown: recovers automatically without daemon restart!
                    fake_now[0] = 165.0
                    verdict, res = plat_it._query_iterm2_terminal_ex()
                    self.assertEqual(verdict, "ok_unknown")
                    self.assertIsNotNone(res)
                    assert res is not None
                    self.assertEqual(res[2], "/dev/ttys008")
            finally:
                plat_it.close()

            # Copied daemon env dict (matching host HOME, PATH='/opt/homebrew/bin') falls back to /usr/bin/pbcopy & /usr/bin/osascript
            with mock.patch.dict(os.environ, {"HOME": str(tmp), "PATH": "/opt/homebrew/bin"}, clear=False):
                daemon_dict_env = {"HOME": str(tmp), "PATH": "/opt/homebrew/bin"}
                plat_dict = MacOSPlatform(Config(), env=daemon_dict_env, cache_dir=tmp / "cache_dict")
                try:
                    spawned_argv: list[list[str]] = []

                    def _spy_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
                        spawned_argv.append(list(cmd))
                        return subprocess.CompletedProcess(cmd, 0, "", "")

                    with mock.patch(
                        "agent_voice_input.platform_macos.os.path.isfile",
                        side_effect=lambda p: str(p) in ("/usr/bin/pbcopy", "/usr/bin/osascript"),
                    ), mock.patch(
                        "agent_voice_input.platform_macos.os.access",
                        side_effect=lambda p, _m: str(p) in ("/usr/bin/pbcopy", "/usr/bin/osascript"),
                    ), mock.patch("agent_voice_input.platform_macos.subprocess.run", side_effect=_spy_run):
                        self.assertTrue(plat_dict._copy_to_clipboard("回退剪贴板文本"))
                        self.assertIsNotNone(plat_dict._run_osascript(["-e", "return 1"]))
                    self.assertEqual(spawned_argv[0], ["/usr/bin/pbcopy"])
                    self.assertEqual(spawned_argv[1][0], "/usr/bin/osascript")
                finally:
                    plat_dict.close()

    def test_macos_paste_key_state_timeout_tightening_ptt_dynamic_idle_and_unavail_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # 1. Timeout calculation contract: explicit override > tap_toggle idle cap > ptt max_duration cap
            cfg_tap = Config()
            cfg_tap.hotkey.trigger_mode = "tap_toggle"
            cfg_tap.audio.max_duration_sec = 600
            plat_tap = MacOSPlatform(cfg_tap, env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}, cache_dir=Path(td) / "c_tap")
            self.assertEqual(plat_tap._effective_paste_hold_timeout_sec(), 5.0)
            plat_tap._paste_hold_timeout_sec = 0.25
            self.assertEqual(plat_tap._effective_paste_hold_timeout_sec(), 0.25)
            plat_tap._paste_hold_timeout_sec = None

            cfg_tap_long_hc = Config()
            cfg_tap_long_hc.hotkey.trigger_mode = "tap_toggle"
            cfg_tap_long_hc.hotkey.hold_cancel_ms = 4000
            plat_tap_long = MacOSPlatform(
                cfg_tap_long_hc, env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}, cache_dir=Path(td) / "c_tap2"
            )
            self.assertEqual(plat_tap_long._effective_paste_hold_timeout_sec(), 6.0)

            cfg_ptt = Config()
            cfg_ptt.hotkey.trigger_mode = "ptt"
            cfg_ptt.audio.max_duration_sec = 600
            plat_ptt = MacOSPlatform(cfg_ptt, env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}, cache_dir=Path(td) / "c_ptt")
            self.assertEqual(plat_ptt._effective_paste_hold_timeout_sec(), 602.0)

            cfg_ptt_short = Config()
            cfg_ptt_short.hotkey.trigger_mode = "ptt"
            cfg_ptt_short.audio.max_duration_sec = 10
            plat_ptt_short = MacOSPlatform(
                cfg_ptt_short, env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}, cache_dir=Path(td) / "c_ptt2"
            )
            self.assertEqual(plat_ptt_short._effective_paste_hold_timeout_sec(), 15.0)

            origin_iterm = ForegroundWindow(100, "iTerm2", "claude [#abcd1234]", "com.googlecode.iterm2")
            pbcopy_payloads: list[str] = []
            cmd_v_count = [0]

            def fake_run(cmd, *, stdin=None, input=None, capture_output=False, text=False, env=None, timeout=None, check=False, **kw):
                del stdin, capture_output, env, timeout, check
                exe = Path(cmd[0]).name
                empty = "" if (text or kw.get("encoding")) else b""
                if exe == "pbcopy":
                    raw = input.decode("utf-8") if isinstance(input, (bytes, bytearray)) else str(input or "")
                    pbcopy_payloads.append(raw)
                    return subprocess.CompletedProcess(cmd, 0, empty, empty)
                if exe == "osascript":
                    script = cmd[2] if len(cmd) > 2 else ""
                    if 'keystroke "v"' in script:
                        cmd_v_count[0] += 1
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if exe in ("git", "ps", "lsof", "pgrep", "tmux"):
                    return subprocess.CompletedProcess(cmd, 1, empty, empty)
                raise AssertionError(f"unexpected cmd: {cmd}")

            fake_now = [100.0]

            def fake_sleep(sec: float) -> None:
                fake_now[0] += max(0.0, float(sec))

            def wire_plat(plat: MacOSPlatform, key_state_fn: Callable[[], bool | None]) -> None:
                plat._has_managed_shim = lambda: True  # type: ignore[method-assign]
                plat._query_shim_key_state = (  # type: ignore[method-assign]
                    lambda *, immediate=False, timeout_sec=0.8, deadline=None: key_state_fn()
                )
                plat._flush_shim_events = lambda timeout_sec=0.05: True  # type: ignore[method-assign]
                plat.beep = lambda _k: None  # type: ignore[method-assign]
                plat._shim_rpc = lambda payload, timeout_sec=0.8, **kw: (  # type: ignore[method-assign]
                    {
                        "ok": True,
                        "hwnd": 100,
                        "process": "iTerm2",
                        "bundle_id": "com.googlecode.iterm2",
                        "pid": 512,
                        "title": "claude [#abcd1234]",
                        "ax_trusted": True,
                    }
                    if payload.get("cmd") == "fg_window"
                    else {"ok": True, "posted": True, "reason": "ok"}
                )

            with (
                mock.patch("agent_voice_input.platform_macos.shutil.which", return_value="/usr/bin/mock"),
                _patch_macos_subproc(fake_run),
                mock.patch("agent_voice_input.platform_macos.time.monotonic", side_effect=lambda: fake_now[0]),
                mock.patch("agent_voice_input.platform_macos.time.sleep", side_effect=fake_sleep),
            ):
                # 2. tap_toggle tightens default hold wait to 5.0s
                pbcopy_payloads.clear()
                cmd_v_count[0] = 0
                fake_now[0] = 100.0
                wire_plat(plat_tap, lambda: True)
                out_tap_to = plat_tap.deliver_text(
                    "tap模式5秒超时回退",
                    seq_id=1,
                    origin_window=origin_iterm,
                )
                self.assertFalse(out_tap_to.pasted)
                self.assertTrue(out_tap_to.clipboard)
                self.assertEqual(out_tap_to.reason, "hotkey_held")
                self.assertAlmostEqual(fake_now[0] - 100.0, 5.0, delta=0.15)
                self.assertEqual(pbcopy_payloads, ["tap模式5秒超时回退"])

                # 3. PTT dynamic two-phase wait:
                #    - First 0.04s startup race (not recording) is covered by idle_timeout=5.0s
                #    - Then active session for 12s (>5.0s idle cap) keeps waiting on full PTT deadline
                #    - Once recording ends, stuck external modifier times out after 5.0s idle_timeout!
                from agent_voice_input.platform_macos import _MacRecSession

                def _set_ptt_recording(plat_obj: MacOSPlatform, active: bool) -> None:
                    with plat_obj._rec_cond:
                        plat_obj._cur_session = (
                            _MacRecSession(1, plat_obj._ff_rec, Path(td)) if active else None
                        )

                pbcopy_payloads.clear()
                fake_now[0] = 200.0
                _set_ptt_recording(plat_ptt, False)

                def ptt_rec_then_stuck() -> bool:
                    elapsed = fake_now[0] - 200.0
                    _set_ptt_recording(plat_ptt, 0.04 <= elapsed < 12.04)
                    return True

                wire_plat(plat_ptt, ptt_rec_then_stuck)
                out_ptt_idle = plat_ptt.deliver_text(
                    "ptt录音后卡键回退",
                    seq_id=2,
                    origin_window=origin_iterm,
                )
                self.assertFalse(out_ptt_idle.pasted)
                self.assertTrue(out_ptt_idle.clipboard)
                self.assertEqual(out_ptt_idle.reason, "hotkey_held")
                self.assertGreaterEqual(fake_now[0] - 200.0, 17.0)
                self.assertLess(fake_now[0] - 200.0, 17.3)
                self.assertEqual(pbcopy_payloads, ["ptt录音后卡键回退"])

                # 3b. PTT recording > 8s followed by clean release pastes successfully
                pbcopy_payloads.clear()
                fake_now[0] = 300.0
                _set_ptt_recording(plat_ptt, True)

                def ptt_rec_then_release() -> bool:
                    elapsed = fake_now[0] - 300.0
                    if elapsed < 8.5:
                        _set_ptt_recording(plat_ptt, True)
                        return True
                    _set_ptt_recording(plat_ptt, False)
                    return elapsed < 9.0

                wire_plat(plat_ptt, ptt_rec_then_release)
                out_ptt_ok = plat_ptt.deliver_text("ptt长按录音后正常松键粘贴", seq_id=3, origin_window=origin_iterm)
                self.assertTrue(out_ptt_ok.pasted)
                self.assertAlmostEqual(fake_now[0] - 300.0, 9.0, delta=0.15)
                self.assertEqual(pbcopy_payloads, ["ptt长按录音后正常松键粘贴"])

                # 4. Consecutive key_state is None times out after 4.0s (even during active PTT),
                #    while 3 transient Nones reset cleanly upon receiving True and still paste on False.
                pbcopy_payloads.clear()
                fake_now[0] = 400.0
                _set_ptt_recording(plat_ptt, True)
                wire_plat(plat_ptt, lambda: None)
                out_unavail = plat_ptt.deliver_text(
                    "shim无响应4秒回退",
                    seq_id=4,
                    origin_window=origin_iterm,
                )
                self.assertFalse(out_unavail.pasted)
                self.assertTrue(out_unavail.clipboard)
                self.assertEqual(out_unavail.reason, "hotkey_held")
                self.assertAlmostEqual(fake_now[0] - 400.0, 4.0, delta=0.15)
                self.assertEqual(pbcopy_payloads, ["shim无响应4秒回退"])

                pbcopy_payloads.clear()
                fake_now[0] = 500.0
                _set_ptt_recording(plat_ptt, False)
                # 3 Nones -> True (resets unavail_since) -> 3 Nones -> False (releases cleanly)
                jitter_seq = iter([None, None, None, True, None, None, None, False])
                jitter_calls = [0]

                def jitter_key_state() -> bool | None:
                    jitter_calls[0] += 1
                    return next(jitter_seq)

                wire_plat(plat_tap, jitter_key_state)
                out_jitter = plat_tap.deliver_text("瞬态None抖动恢复后粘贴", seq_id=5, origin_window=origin_iterm)
                self.assertTrue(out_jitter.pasted)
                self.assertEqual(jitter_calls[0], 8)
                self.assertEqual(pbcopy_payloads, ["瞬态None抖动恢复后粘贴"])

                # 4b. Two separate 3.0s None stretches separated by a single True (total 6.0s > 4.0s)
                #     MUST reset unavail_since on True and paste cleanly when False arrives!
                pbcopy_payloads.clear()
                fake_now[0] = 600.0
                _set_ptt_recording(plat_ptt, True)
                saw_mid_true = [False]

                def two_stretch_none_with_true_reset() -> bool | None:
                    elapsed = fake_now[0] - 600.0
                    if elapsed < 3.0:
                        return None
                    if not saw_mid_true[0]:
                        saw_mid_true[0] = True
                        return True
                    if elapsed < 6.0:
                        return None
                    _set_ptt_recording(plat_ptt, False)
                    return False

                wire_plat(plat_ptt, two_stretch_none_with_true_reset)
                out_reset_ok = plat_ptt.deliver_text("两段3秒None中间True清零后粘贴", seq_id=6, origin_window=origin_iterm)
                self.assertTrue(out_reset_ok.pasted)
                self.assertTrue(saw_mid_true[0])
                self.assertGreaterEqual(fake_now[0] - 600.0, 6.0)
                self.assertEqual(pbcopy_payloads, ["两段3秒None中间True清零后粘贴"])

                # 5. Immediate key_state freshness recheck BEFORE before_commit() preserves real CancelToken cancellability;
                #    if paste_cmd_v still hits <1ms key_held window after commit, degrade cleanly to clipboard (no retry loop).
                from agent_voice_input.http_transport import CancelToken

                pbcopy_payloads.clear()
                fake_now[0] = 700.0
                plat_clip = MacOSPlatform(
                    cfg_tap, env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}, cache_dir=Path(td) / "c_clip"
                )
                plat_clip._has_managed_shim = lambda: True  # type: ignore[method-assign]
                plat_clip._shim_caps = frozenset({"paste_clip", "key_state_immediate"})
                plat_clip._flush_shim_events = lambda timeout_sec=0.05: True  # type: ignore[method-assign]
                plat_clip.beep = lambda _k: None  # type: ignore[method-assign]

                # 5a. FIFO key_state=False -> flush ok -> immediate key_state=True re-enters wait while CancelToken stays ACTIVE;
                #     cancelling the real CancelToken during re-wait aborts cleanly with 0 paste_cmd_v calls and uncommitted token!
                tok_cancel = CancelToken()
                paste_attempts_5a = [0]
                ks_calls_5a: list[bool] = []

                def clip_imm_rehold_then_cancel(
                    payload: dict[str, object], timeout_sec: float = 1.5, **kw: object
                ) -> dict[str, object]:
                    del timeout_sec, kw
                    op = payload.get("cmd")
                    if op == "fg_window":
                        return {
                            "ok": True,
                            "hwnd": 100,
                            "process": "iTerm2",
                            "bundle_id": "com.googlecode.iterm2",
                            "pid": 512,
                            "title": "claude [#abcd1234]",
                            "ax_trusted": True,
                        }
                    if op == "key_state":
                        is_imm = bool(payload.get("immediate"))
                        ks_calls_5a.append(is_imm)
                        if len(ks_calls_5a) == 1:
                            return {"ok": True, "hotkey_held": False}
                        if len(ks_calls_5a) == 2:
                            self.assertTrue(is_imm)
                            return {"ok": True, "hotkey_held": True}
                        # Cancel real CancelToken during the re-entered wait (MUST still be ACTIVE, not COMMITTED!)
                        self.assertTrue(tok_cancel.cancel("hold_cancel"))
                        return {"ok": True, "hotkey_held": True}
                    if op == "paste_cmd_v":
                        paste_attempts_5a[0] += 1
                        return {"ok": True, "posted": True, "clipboard": True, "reason": "ok"}
                    return {"ok": True}

                plat_clip._shim_rpc = clip_imm_rehold_then_cancel  # type: ignore[method-assign]
                out_imm_cancel = plat_clip.deliver_text(
                    "即时复核重等期间取消生效",
                    seq_id=7,
                    origin_window=origin_iterm,
                    is_cancelled=tok_cancel.is_cancelled,
                    before_commit=tok_cancel.try_commit,
                )
                self.assertFalse(out_imm_cancel.pasted)
                self.assertFalse(out_imm_cancel.clipboard)
                self.assertEqual(out_imm_cancel.reason, "cancelled")
                self.assertTrue(tok_cancel.is_cancelled())
                self.assertFalse(tok_cancel.is_committed())
                self.assertEqual(paste_attempts_5a[0], 0)
                self.assertEqual(pbcopy_payloads, [])
                self.assertEqual(ks_calls_5a, [False, True, False])

                # 5b. Immediate key_state=True re-enters wait, then releases cleanly -> commits & pastes once
                pbcopy_payloads.clear()
                fake_now[0] = 750.0
                tok_ok = CancelToken()
                paste_attempts_5b = [0]
                ks_calls_5b: list[bool] = []

                def clip_imm_rehold_then_paste(
                    payload: dict[str, object], timeout_sec: float = 1.5, **kw: object
                ) -> dict[str, object]:
                    del timeout_sec, kw
                    op = payload.get("cmd")
                    if op == "fg_window":
                        return {
                            "ok": True,
                            "hwnd": 100,
                            "process": "iTerm2",
                            "bundle_id": "com.googlecode.iterm2",
                            "pid": 512,
                            "title": "claude [#abcd1234]",
                            "ax_trusted": True,
                        }
                    if op == "key_state":
                        is_imm = bool(payload.get("immediate"))
                        ks_calls_5b.append(is_imm)
                        # 1: FIFO False -> 2: immediate True (re-wait) -> 3: FIFO False -> 4: immediate False (commit & paste)
                        return {"ok": True, "hotkey_held": (len(ks_calls_5b) == 2)}
                    if op == "paste_cmd_v":
                        paste_attempts_5b[0] += 1
                        return {"ok": True, "posted": True, "clipboard": True, "reason": "ok", "fg_process": "iTerm2"}
                    return {"ok": True}

                plat_clip._shim_rpc = clip_imm_rehold_then_paste  # type: ignore[method-assign]
                out_imm_ok = plat_clip.deliver_text(
                    "即时复核重等松键后粘贴",
                    seq_id=8,
                    origin_window=origin_iterm,
                    is_cancelled=tok_ok.is_cancelled,
                    before_commit=tok_ok.try_commit,
                )
                self.assertTrue(out_imm_ok.pasted)
                self.assertTrue(tok_ok.is_committed())
                self.assertEqual(paste_attempts_5b[0], 1)
                self.assertEqual(ks_calls_5b, [False, True, False, True])

                # 5c. Extreme <1ms window: paste_cmd_v returns reason="key_held" AFTER before_commit() ->
                #     shim itself persists fallback text (clipboard=True) with ZERO retry RPCs and ZERO pbcopy!
                pbcopy_payloads.clear()
                fake_now[0] = 800.0
                tok_narrow = CancelToken()
                paste_attempts_5c = [0]
                paste_reqs_5c: list[dict[str, object]] = []

                def clip_narrow_key_held(
                    payload: dict[str, object], timeout_sec: float = 1.5, **kw: object
                ) -> dict[str, object]:
                    del timeout_sec, kw
                    op = payload.get("cmd")
                    if op == "fg_window":
                        return {
                            "ok": True,
                            "hwnd": 100,
                            "process": "iTerm2",
                            "bundle_id": "com.googlecode.iterm2",
                            "pid": 512,
                            "title": "claude [#abcd1234]",
                            "ax_trusted": True,
                        }
                    if op == "key_state":
                        return {"ok": True, "hotkey_held": False}
                    if op == "paste_cmd_v":
                        paste_attempts_5c[0] += 1
                        paste_reqs_5c.append(dict(payload))
                        return {
                            "type": "reply",
                            "reply": "paste_cmd_v",
                            "ok": True,
                            "posted": False,
                            "clipboard": True,
                            "reason": "key_held",
                        }
                    return {"ok": True}

                plat_clip._shim_rpc = clip_narrow_key_held  # type: ignore[method-assign]
                out_kh_degrade = plat_clip.deliver_text(
                    "极窄窗口key_held直接降级剪贴板",
                    seq_id=9,
                    origin_window=origin_iterm,
                    is_cancelled=tok_narrow.is_cancelled,
                    before_commit=tok_narrow.try_commit,
                )
                self.assertFalse(out_kh_degrade.pasted)
                self.assertTrue(out_kh_degrade.clipboard)
                self.assertEqual(out_kh_degrade.reason, "key_held")
                self.assertTrue(tok_narrow.is_committed())
                self.assertEqual(paste_attempts_5c[0], 1, "must never retry paste_cmd_v after CancelToken is committed")
                self.assertNotIn("fallback_text", paste_reqs_5c[0])
                self.assertEqual(pbcopy_payloads, [])

                # 5d. Fake clock expires right after waking from wait -> NEVER sends auto-paste; routes single force_clipboard_only RPC (0 pbcopy)
                pbcopy_payloads.clear()
                fake_now[0] = 900.0
                paste_attempts_5d = [0]
                clip_only_5d: list[str] = []
                ks_step_5d = [0]

                def clip_expire_on_wake(
                    payload: dict[str, object], timeout_sec: float = 1.5, **kw: object
                ) -> dict[str, object]:
                    del timeout_sec, kw
                    op = payload.get("cmd")
                    if op == "fg_window":
                        return {
                            "ok": True,
                            "hwnd": 100,
                            "process": "iTerm2",
                            "bundle_id": "com.googlecode.iterm2",
                            "pid": 512,
                            "title": "claude [#abcd1234]",
                            "ax_trusted": True,
                        }
                    if op == "key_state":
                        ks_step_5d[0] += 1
                        if ks_step_5d[0] == 1:
                            return {"ok": True, "hotkey_held": True}
                        # Simulate RPC / wake crossing the 5.0s deadline before returning False
                        fake_now[0] = 905.2
                        return {"ok": True, "hotkey_held": False}
                    if op == "paste_cmd_v":
                        if payload.get("force_clipboard_only"):
                            clip_only_5d.append(str(payload.get("text") or ""))
                            return {"ok": True, "posted": False, "clipboard": True, "reason": "clipboard_only"}
                        paste_attempts_5d[0] += 1
                        return {"ok": True, "posted": True, "clipboard": True, "reason": "ok"}
                    return {"ok": True}

                plat_clip._shim_rpc = clip_expire_on_wake  # type: ignore[method-assign]
                out_exp_wake = plat_clip.deliver_text(
                    "醒来已超期禁止发粘贴RPC",
                    seq_id=10,
                    origin_window=origin_iterm,
                )
                self.assertFalse(out_exp_wake.pasted)
                self.assertTrue(out_exp_wake.clipboard)
                self.assertEqual(out_exp_wake.reason, "hotkey_held")
                self.assertEqual(paste_attempts_5d[0], 0)
                self.assertEqual(clip_only_5d, ["醒来已超期禁止发粘贴RPC"])
                self.assertEqual(pbcopy_payloads, [])

                # 5e. Immediate key_state returns False at 4.9s (< 5.0s deadline), but the subsequent
                #     focus recheck finishes at 5.2s (>= 5.0s) returning the same window -> MUST NOT
                #     send auto-paste; routes single force_clipboard_only RPC (0 pbcopy).
                pbcopy_payloads.clear()
                fake_now[0] = 1000.0
                paste_attempts_5e = [0]
                clip_only_5e: list[str] = []
                fg_calls_5e = [0]
                ks_calls_5e: list[bool] = []

                def clip_expire_during_focus_recheck(
                    payload: dict[str, object], timeout_sec: float = 1.5, **kw: object
                ) -> dict[str, object]:
                    del timeout_sec, kw
                    op = payload.get("cmd")
                    if op == "fg_window":
                        fg_calls_5e[0] += 1
                        if fg_calls_5e[0] >= 2:
                            fake_now[0] = 1005.2
                        return {
                            "ok": True,
                            "hwnd": 100,
                            "process": "iTerm2",
                            "bundle_id": "com.googlecode.iterm2",
                            "pid": 512,
                            "title": "claude [#abcd1234]",
                            "ax_trusted": True,
                        }
                    if op == "key_state":
                        is_imm = bool(payload.get("immediate"))
                        ks_calls_5e.append(is_imm)
                        if len(ks_calls_5e) == 1:
                            return {"ok": True, "hotkey_held": True}
                        fake_now[0] = 1004.9
                        return {"ok": True, "hotkey_held": False}
                    if op == "paste_cmd_v":
                        if payload.get("force_clipboard_only"):
                            clip_only_5e.append(str(payload.get("text") or ""))
                            return {"ok": True, "posted": False, "clipboard": True, "reason": "clipboard_only"}
                        paste_attempts_5e[0] += 1
                        return {"ok": True, "posted": True, "clipboard": True, "reason": "ok"}
                    return {"ok": True}

                # 5e-1. Post-release focus recheck gets its own independent 3.0s clock (separate from hold_deadline):
                #       taking 0.3s across the old 1005.0 boundary after key release still pastes cleanly!
                plat_clip._shim_rpc = clip_expire_during_focus_recheck  # type: ignore[method-assign]
                out_focus_ok = plat_clip.deliver_text(
                    "松键后二次焦点0.3s正常粘贴",
                    seq_id=11,
                    origin_window=origin_iterm,
                )
                self.assertTrue(out_focus_ok.pasted)
                self.assertEqual(out_focus_ok.reason, "ok")
                self.assertEqual(paste_attempts_5e[0], 1)
                self.assertEqual(fg_calls_5e[0], 2)
                self.assertEqual(ks_calls_5e, [False, False, True])
                self.assertEqual(clip_only_5e, [])
                self.assertEqual(pbcopy_payloads, [])

                # 5e-2. When post-release focus recheck exceeds its own 3.0s soft cap, safely degrade to
                #       clipboard with reason="focus_changed" (NEVER misreport "hotkey_held"!).
                fake_now[0] = 1100.0
                fg_calls_5e2 = [0]
                paste_attempts_5e2 = [0]
                clip_only_5e2: list[str] = []
                ks_calls_5e2: list[bool] = []

                def clip_slow_focus_recheck(
                    payload: dict[str, object], timeout_sec: float = 1.5, **kw: object
                ) -> dict[str, object]:
                    del timeout_sec, kw
                    op = payload.get("cmd")
                    if op == "fg_window":
                        fg_calls_5e2[0] += 1
                        if fg_calls_5e2[0] >= 2:
                            fake_now[0] += 3.2
                        return {
                            "ok": True,
                            "hwnd": 100,
                            "process": "iTerm2",
                            "bundle_id": "com.googlecode.iterm2",
                            "pid": 512,
                            "title": "claude [#abcd1234]",
                            "ax_trusted": True,
                        }
                    if op == "key_state":
                        ks_calls_5e2.append(bool(payload.get("immediate")))
                        if len(ks_calls_5e2) == 1:
                            return {"ok": True, "hotkey_held": True}
                        fake_now[0] = 1101.0
                        return {"ok": True, "hotkey_held": False}
                    if op == "paste_cmd_v":
                        if payload.get("force_clipboard_only"):
                            clip_only_5e2.append(str(payload.get("text") or ""))
                            return {"ok": True, "posted": False, "clipboard": True, "reason": "clipboard_only"}
                        paste_attempts_5e2[0] += 1
                        return {"ok": True, "posted": True, "clipboard": True, "reason": "ok"}
                    return {"ok": True}

                plat_clip._shim_rpc = clip_slow_focus_recheck  # type: ignore[method-assign]
                out_focus_exp = plat_clip.deliver_text(
                    "焦点复核超3秒安全降级仅复制",
                    seq_id=12,
                    origin_window=origin_iterm,
                )
                self.assertFalse(out_focus_exp.pasted)
                self.assertTrue(out_focus_exp.clipboard)
                self.assertEqual(out_focus_exp.reason, "focus_changed")
                self.assertEqual(paste_attempts_5e2[0], 0)
                self.assertEqual(fg_calls_5e2[0], 2)
                self.assertEqual(clip_only_5e2, ["焦点复核超3秒安全降级仅复制"])
                self.assertEqual(pbcopy_payloads, [])

            # 6. Real _event_worker flush barrier on key_state == False (both [False] and [True, False]):
            #    When a preceding event temporarily occupies _event_worker past a 50ms flush slice and
            #    hold_cancel is queued right behind it, deliver_text MUST NOT paste prematurely and
            #    MUST honor cancellation once the worker drains hold_cancel.
            for case_idx, ks_values in enumerate(([False], [True, False])):
                pbcopy_payloads.clear()
                cmd_v_count[0] = 0
                plat_flush = MacOSPlatform(
                    cfg_tap,
                    env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"},
                    cache_dir=Path(td) / f"c_flush_{case_idx}",
                )
                plat_flush._paste_hold_timeout_sec = 2.0
                blocker = threading.Event()
                blocker_entered = threading.Event()
                cancelled = [False]
                flush_returns: list[bool] = []
                paste_rpc_calls = [0]

                def on_evt(msg: dict[str, Any], _blk=blocker, _ent=blocker_entered, _can=cancelled) -> None:
                    if msg.get("event") == "slow_prev":
                        _ent.set()
                        _blk.wait(timeout=2.0)
                    elif msg.get("event") == "hold_cancel":
                        _can[0] = True

                plat_flush._on_event = on_evt
                plat_flush._ensure_event_worker()
                orig_flush = plat_flush._flush_shim_events

                def spy_flush(
                    timeout_sec: float = 0.05,
                    _orig=orig_flush,
                    _rec=flush_returns,
                    _blk=blocker,
                ) -> bool:
                    ok = _orig(timeout_sec=timeout_sec)
                    _rec.append(ok)
                    if not ok:
                        _blk.set()
                    return ok

                plat_flush._flush_shim_events = spy_flush  # type: ignore[method-assign]
                ks_iter = iter(ks_values)

                def flush_rpc(payload: dict[str, object], timeout_sec: float = 0.8, **kw: object) -> dict[str, object]:
                    del timeout_sec, kw
                    op = payload.get("cmd")
                    if op == "fg_window":
                        return {
                            "ok": True,
                            "hwnd": 100,
                            "process": "iTerm2",
                            "bundle_id": "com.googlecode.iterm2",
                            "pid": 512,
                            "title": "claude [#abcd1234]",
                            "ax_trusted": True,
                        }
                    if op == "key_state":
                        return {"ok": True, "hotkey_held": next(ks_iter, False)}
                    if op == "paste_cmd_v":
                        paste_rpc_calls[0] += 1
                        return {"ok": True, "posted": True, "clipboard": True, "reason": "ok"}
                    return {"ok": True}

                plat_flush._shim_rpc = flush_rpc  # type: ignore[method-assign]
                plat_flush._shim_caps = frozenset({"paste_clip"})
                try:
                    plat_flush._event_q.put({"event": "slow_prev"})
                    plat_flush._event_q.put({"event": "hold_cancel"})
                    self.assertTrue(blocker_entered.wait(timeout=3.0))
                    try:
                        with (
                            mock.patch("agent_voice_input.platform_macos.shutil.which", return_value="/usr/bin/mock"),
                            _patch_macos_subproc(fake_run),
                        ):
                            out_cancel = plat_flush.deliver_text(
                                f"排空前禁止提前粘贴_{case_idx}",
                                seq_id=100 + case_idx,
                                origin_window=origin_iterm,
                                is_cancelled=lambda: cancelled[0],
                            )
                    finally:
                        blocker.set()
                    self.assertFalse(out_cancel.pasted)
                    self.assertFalse(out_cancel.clipboard)
                    self.assertEqual(out_cancel.reason, "cancelled")
                    self.assertEqual(paste_rpc_calls[0], 0, f"case {ks_values}: must NEVER call paste_cmd_v before event queue drains")
                    self.assertEqual(cmd_v_count[0], 0)
                    self.assertEqual(pbcopy_payloads, [])
                    self.assertIn(False, flush_returns, f"case {ks_values}: expected at least one _flush_shim_events timeout retry")
                finally:
                    plat_flush.close()

    def test_macos_hwnd_zero_to_positive_drift_and_immediate_unavail_cap(self) -> None:
        """P1-C8 + P2-bridge-misc (a): hwnd 0->positive is drift (0->0 allowed); immediate=True None keeps unavail_since."""
        with tempfile.TemporaryDirectory() as td:
            cfg_ptt = Config()
            cfg_ptt.hotkey.trigger_mode = "ptt"
            cfg_ptt.audio.max_duration_sec = 600
            plat = MacOSPlatform(
                cfg_ptt, env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}, cache_dir=Path(td) / "c_p1c8"
            )
            try:
                # 1. _is_focus_drifted: 0 -> 0 stays allowed (windowless overlay), 0 -> positive is focus drift!
                orig_spot = ForegroundWindow(0, "Spotlight", "", bundle_id="com.apple.Spotlight", ax_trusted=True)
                cur_spot = ForegroundWindow(0, "Spotlight", "", bundle_id="com.apple.Spotlight", ax_trusted=True)
                self.assertFalse(plat._is_focus_drifted(orig_spot, cur_spot))

                orig_cg = ForegroundWindow(0, "ChatGPT", "", bundle_id="com.openai.codex", ax_trusted=True)
                cur_cg_pop = ForegroundWindow(42, "ChatGPT", "New Popup", bundle_id="com.openai.codex", ax_trusted=True)
                self.assertTrue(plat._is_focus_drifted(orig_cg, cur_cg_pop))

                orig_term0 = ForegroundWindow(0, "Terminal", "", bundle_id="com.apple.Terminal", ax_trusted=True)
                cur_term_pop = ForegroundWindow(99, "Terminal", "zsh", bundle_id="com.apple.Terminal", ax_trusted=True)
                self.assertTrue(plat._is_focus_drifted(orig_term0, cur_term_pop))

                # 2. Alternating FIFO key_state=False + immediate=True -> None MUST hit 4.0s unavail cap (not 602s PTT cap!)
                pbcopy_payloads: list[str] = []
                paste_attempts = [0]
                clip_only_payloads: list[str] = []
                fake_now = [100.0]

                def fake_sleep(sec: float) -> None:
                    fake_now[0] += max(0.0, float(sec))

                def fake_run(cmd, *, input=None, text=False, **kw):
                    exe = Path(cmd[0]).name
                    empty = "" if (text or kw.get("encoding")) else b""
                    if exe == "pbcopy":
                        raw = input.decode("utf-8") if isinstance(input, (bytes, bytearray)) else str(input or "")
                        pbcopy_payloads.append(raw)
                        return subprocess.CompletedProcess(cmd, 0, empty, empty)
                    return subprocess.CompletedProcess(cmd, 1, empty, empty)

                origin_iterm = ForegroundWindow(100, "iTerm2", "claude [#abcd1234]", "com.googlecode.iterm2")
                plat._has_managed_shim = lambda: True  # type: ignore[method-assign]
                plat._shim_caps = frozenset({"paste_clip", "key_state_immediate"})
                plat._flush_shim_events = lambda timeout_sec=0.05: True  # type: ignore[method-assign]
                plat.beep = lambda _k: None  # type: ignore[method-assign]
                from agent_voice_input.platform_macos import _MacRecSession

                with plat._rec_cond:
                    plat._cur_session = _MacRecSession(1, plat._ff_rec, Path(td))

                def alt_fail_rpc(payload: dict[str, object], timeout_sec: float = 1.5, **kw: object):
                    del timeout_sec, kw
                    op = payload.get("cmd")
                    if op == "fg_window":
                        return {
                            "ok": True,
                            "hwnd": 100,
                            "process": "iTerm2",
                            "bundle_id": "com.googlecode.iterm2",
                            "pid": 512,
                            "title": "claude [#abcd1234]",
                            "ax_trusted": True,
                        }
                    if op == "key_state":
                        if payload.get("immediate"):
                            return None  # simulates immediate RPC timeout/error
                        return {"ok": True, "hotkey_held": False}
                    if op == "paste_cmd_v":
                        if payload.get("force_clipboard_only"):
                            clip_only_payloads.append(str(payload.get("text") or ""))
                            return {"ok": True, "posted": False, "clipboard": True, "reason": "clipboard_only"}
                        paste_attempts[0] += 1
                        return {"ok": True, "posted": True, "clipboard": True, "reason": "ok"}
                    return {"ok": True}

                plat._shim_rpc = alt_fail_rpc  # type: ignore[method-assign]
                with (
                    mock.patch("agent_voice_input.platform_macos.shutil.which", return_value="/usr/bin/mock"),
                    _patch_macos_subproc(fake_run),
                    mock.patch("agent_voice_input.platform_macos.time.monotonic", side_effect=lambda: fake_now[0]),
                    mock.patch("agent_voice_input.platform_macos.time.sleep", side_effect=fake_sleep),
                ):
                    out_alt = plat.deliver_text(
                        "交替失败4秒回退",
                        seq_id=201,
                        origin_window=origin_iterm,
                    )
                self.assertFalse(out_alt.pasted)
                self.assertTrue(out_alt.clipboard)
                self.assertEqual(out_alt.reason, "hotkey_held")
                self.assertEqual(paste_attempts[0], 0)
                self.assertAlmostEqual(fake_now[0] - 100.0, 4.0, delta=0.15)
                self.assertEqual(clip_only_payloads, ["交替失败4秒回退"])
                self.assertEqual(pbcopy_payloads, [])

                # 2b. Once immediate=True DOES recover to False (at t=2.0s), unavail_since is cleared so a slow
                #     post-wait focus recheck (t=4.5s > 4.0s, still << 602s PTT deadline) does NOT false-timeout!
                pbcopy_payloads.clear()
                paste_attempts[0] = 0
                fake_now[0] = 300.0
                fg_calls = [0]

                def recover_rpc(payload: dict[str, object], timeout_sec: float = 1.5, **kw: object):
                    del timeout_sec, kw
                    op = payload.get("cmd")
                    if op == "fg_window":
                        fg_calls[0] += 1
                        if fg_calls[0] >= 2:
                            fake_now[0] = 304.5
                        return {
                            "ok": True,
                            "hwnd": 100,
                            "process": "iTerm2",
                            "bundle_id": "com.googlecode.iterm2",
                            "pid": 512,
                            "title": "claude [#abcd1234]",
                            "ax_trusted": True,
                        }
                    if op == "key_state":
                        if payload.get("immediate"):
                            if (fake_now[0] - 300.0) < 2.0:
                                return None
                            return {"ok": True, "hotkey_held": False}
                        return {"ok": True, "hotkey_held": False}
                    if op == "paste_cmd_v":
                        paste_attempts[0] += 1
                        return {"ok": True, "posted": True, "clipboard": True, "reason": "ok", "fg_process": "iTerm2"}
                    return {"ok": True}

                plat._shim_rpc = recover_rpc  # type: ignore[method-assign]
                with (
                    mock.patch("agent_voice_input.platform_macos.shutil.which", return_value="/usr/bin/mock"),
                    _patch_macos_subproc(fake_run),
                    mock.patch("agent_voice_input.platform_macos.time.monotonic", side_effect=lambda: fake_now[0]),
                    mock.patch("agent_voice_input.platform_macos.time.sleep", side_effect=fake_sleep),
                ):
                    out_rec = plat.deliver_text("恢复后清零正常粘贴", seq_id=202, origin_window=origin_iterm)
                self.assertTrue(out_rec.pasted)
                self.assertEqual(paste_attempts[0], 1)
            finally:
                plat.close()

    def test_macos_hwnd_zero_applescript_terminal_identity_and_unwaited_same_window_verifier(self) -> None:
        """R2 polish item 5: hwnd 0->positive respects AppleScript fallback & terminal identities; pre-commit same_window_verifier on unwaited path."""
        with tempfile.TemporaryDirectory() as td:
            cfg = Config()
            plat = MacOSPlatform(
                cfg, env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}, cache_dir=Path(td) / "c_r2_5"
            )
            try:
                # 1a. AppleScript fallback origin (ax_trusted=None, hwnd=0) -> shim-recovered hwnd>0 with same non-empty title is NOT drift
                orig_osa = ForegroundWindow(0, "ChatGPT", "Optimize Alpha", bundle_id="com.openai.codex", ax_trusted=None)
                cur_shim = ForegroundWindow(42, "ChatGPT", "Optimize Alpha", bundle_id="com.openai.codex", ax_trusted=True)
                self.assertFalse(plat._is_focus_drifted(orig_osa, cur_shim))

                # 1a-empty. AppleScript fallback origin (ax_trusted=None, hwnd=0) with empty/whitespace title on either side MUST NOT claim new hwnd>0 popup!
                orig_osa_empty = ForegroundWindow(0, "ChatGPT", "", bundle_id="com.openai.codex", ax_trusted=None)
                orig_osa_ws = ForegroundWindow(0, "ChatGPT", "   ", bundle_id="com.openai.codex", ax_trusted=None)
                cur_popup_titled = ForegroundWindow(42, "ChatGPT", "New Popup", bundle_id="com.openai.codex", ax_trusted=True)
                cur_popup_empty = ForegroundWindow(42, "ChatGPT", "", bundle_id="com.openai.codex", ax_trusted=True)
                self.assertTrue(plat._is_focus_drifted(orig_osa_empty, cur_popup_titled))
                self.assertTrue(plat._is_focus_drifted(orig_osa_ws, cur_popup_titled))
                self.assertTrue(plat._is_focus_drifted(orig_osa_empty, cur_popup_empty))
                self.assertTrue(plat._is_focus_drifted(orig_osa, cur_popup_empty))

                # 1b. Independent terminal identities (surface_id / tty / tmux_pane) checked before hwnd 0->positive
                orig_surf = ForegroundWindow(0, "Ghostty", "zsh", bundle_id=GHOSTTY_BUNDLE_ID, surface_id="surf-1", ax_trusted=True)
                cur_surf_same = ForegroundWindow(77, "Ghostty", "zsh", bundle_id=GHOSTTY_BUNDLE_ID, surface_id="surf-1", ax_trusted=True)
                cur_surf_diff = ForegroundWindow(77, "Ghostty", "zsh", bundle_id=GHOSTTY_BUNDLE_ID, surface_id="surf-2", ax_trusted=True)
                cur_surf_lost = ForegroundWindow(77, "Ghostty", "zsh", bundle_id=GHOSTTY_BUNDLE_ID, surface_id="", ax_trusted=True)
                self.assertFalse(plat._is_focus_drifted(orig_surf, cur_surf_same))
                self.assertTrue(plat._is_focus_drifted(orig_surf, cur_surf_diff))
                self.assertTrue(plat._is_focus_drifted(orig_surf, cur_surf_lost))

                orig_tty = ForegroundWindow(0, "Terminal", "zsh", bundle_id=APPLE_TERMINAL_BUNDLE_ID, tty="/dev/ttys003", ax_trusted=True)
                cur_tty_same = ForegroundWindow(88, "Terminal", "zsh", bundle_id=APPLE_TERMINAL_BUNDLE_ID, tty="/dev/ttys003", ax_trusted=True)
                cur_tty_diff = ForegroundWindow(88, "Terminal", "zsh", bundle_id=APPLE_TERMINAL_BUNDLE_ID, tty="/dev/ttys004", ax_trusted=True)
                cur_tty_lost = ForegroundWindow(88, "Terminal", "zsh", bundle_id=APPLE_TERMINAL_BUNDLE_ID, tty="", ax_trusted=True)
                self.assertFalse(plat._is_focus_drifted(orig_tty, cur_tty_same))
                self.assertTrue(plat._is_focus_drifted(orig_tty, cur_tty_diff))
                self.assertTrue(plat._is_focus_drifted(orig_tty, cur_tty_lost))

                orig_tmux = ForegroundWindow(0, "WezTerm", "tmux", bundle_id="com.github.wez.wezterm", tmux_pane="%5", ax_trusted=True)
                cur_tmux_same = ForegroundWindow(99, "WezTerm", "tmux", bundle_id="com.github.wez.wezterm", tmux_pane="%5", ax_trusted=True)
                cur_tmux_diff = ForegroundWindow(99, "WezTerm", "tmux", bundle_id="com.github.wez.wezterm", tmux_pane="%6", ax_trusted=True)
                cur_tmux_lost = ForegroundWindow(99, "WezTerm", "tmux", bundle_id="com.github.wez.wezterm", tmux_pane="", ax_trusted=True)
                self.assertFalse(plat._is_focus_drifted(orig_tmux, cur_tmux_same))
                self.assertTrue(plat._is_focus_drifted(orig_tmux, cur_tmux_diff))
                self.assertTrue(plat._is_focus_drifted(orig_tmux, cur_tmux_lost))

                # 1c. No terminal identity + shim-confirmed ax_trusted (True or False) + hwnd 0->positive IS drift
                orig_ax_false = ForegroundWindow(0, "ChatGPT", "", bundle_id="com.openai.codex", ax_trusted=False)
                cur_popup = ForegroundWindow(55, "ChatGPT", "New Popup", bundle_id="com.openai.codex", ax_trusted=False)
                self.assertTrue(plat._is_focus_drifted(orig_ax_false, cur_popup))

                # 2. deliver_text unwaited path (waited_for_key=False, waited_for_settle=False) still re-verifies same_window_verifier before commit
                orig_codex = ForegroundWindow(901, "ChatGPT", "Local Task", bundle_id="com.openai.codex", ax_trusted=True)
                swapped_cloud = ForegroundWindow(901, "ChatGPT", "Cloud Chat", bundle_id="com.openai.codex", ax_trusted=True)

                copied: list[str] = []
                paste_rpcs: list[dict[str, object]] = []
                clip_only_rpcs: list[dict[str, object]] = []

                def _fake_copy(txt: str) -> bool:
                    copied.append(txt)
                    return True

                def _fake_rpc(payload: dict[str, object], timeout_sec: float = 1.5, **kw: object) -> dict[str, object]:
                    del timeout_sec, kw
                    op = payload.get("cmd")
                    if op == "key_state":
                        return {"ok": True, "hotkey_held": False}
                    if op == "paste_cmd_v":
                        if payload.get("force_clipboard_only"):
                            clip_only_rpcs.append(dict(payload))
                            return {"ok": True, "posted": False, "clipboard": True, "reason": "clipboard_only", "fg_process": "ChatGPT"}
                        paste_rpcs.append(dict(payload))
                        return {"ok": True, "posted": True, "clipboard": True, "reason": "ok", "fg_process": "ChatGPT"}
                    return {"ok": True}

                plat._has_managed_shim = lambda: True  # type: ignore[method-assign]
                plat._shim_caps = frozenset({"paste_clip"})
                plat._flush_shim_events = lambda timeout_sec=0.05: True  # type: ignore[method-assign]
                plat._shim_rpc = _fake_rpc  # type: ignore[method-assign]
                plat._copy_to_clipboard = _fake_copy  # type: ignore[method-assign]
                plat.beep = lambda _k: None  # type: ignore[method-assign]

                # 2a. First sample sees Local Task (passes), pre-commit sample sees Cloud Chat -> verifier rejects ->
                #     routes single force_clipboard_only RPC (0 auto-paste RPCs, 0 pbcopy)!
                fg_seq = iter([orig_codex, swapped_cloud])
                verified_titles: list[str] = []
                with mock.patch.object(
                    plat, "_query_paste_foreground_window", side_effect=lambda *, deadline=None: next(fg_seq)
                ):
                    out_drift = plat.deliver_text(
                        "本地对话文本",
                        seq_id=301,
                        origin_window=orig_codex,
                        same_window_verifier=lambda w: (verified_titles.append(w.title) or w.title == "Local Task"),
                    )
                self.assertFalse(out_drift.pasted)
                self.assertTrue(out_drift.clipboard)
                self.assertEqual(out_drift.reason, "session_conflict")
                self.assertEqual(paste_rpcs, [])
                self.assertEqual([r.get("text") for r in clip_only_rpcs], ["本地对话文本"])
                self.assertEqual(copied, [])
                self.assertEqual(verified_titles, ["Local Task", "Cloud Chat"])

                # 2b. Pre-commit re-sample stays on Local Task -> verifier passes twice and pastes once
                copied.clear()
                paste_rpcs.clear()
                clip_only_rpcs.clear()
                verified_titles.clear()
                with mock.patch.object(plat, "_query_paste_foreground_window", return_value=orig_codex):
                    out_ok = plat.deliver_text(
                        "本地对话正常粘贴",
                        seq_id=302,
                        origin_window=orig_codex,
                        same_window_verifier=lambda w: (verified_titles.append(w.title) or w.title == "Local Task"),
                    )
                self.assertTrue(out_ok.pasted)
                self.assertEqual(len(paste_rpcs), 1)
                self.assertEqual(clip_only_rpcs, [])
                self.assertEqual(verified_titles, ["Local Task", "Local Task"])

                # 2c. Pre-commit re-sample raises exception -> safely degrades via force_clipboard_only (never pastes blindly, 0 pbcopy)
                copied.clear()
                paste_rpcs.clear()
                clip_only_rpcs.clear()
                fg_err_calls = [0]

                def _fg_ok_then_err(*, deadline: float | None = None) -> ForegroundWindow:
                    del deadline
                    fg_err_calls[0] += 1
                    if fg_err_calls[0] == 1:
                        return orig_codex
                    raise RuntimeError("AX re-sample failed")

                with mock.patch.object(plat, "_query_paste_foreground_window", side_effect=_fg_ok_then_err):
                    out_err = plat.deliver_text(
                        "采样异常安全降级",
                        seq_id=303,
                        origin_window=orig_codex,
                        same_window_verifier=lambda w: w.title == "Local Task",
                    )
                self.assertFalse(out_err.pasted)
                self.assertTrue(out_err.clipboard)
                self.assertEqual(out_err.reason, "focus_changed")
                self.assertEqual(paste_rpcs, [])
                self.assertEqual([r.get("text") for r in clip_only_rpcs], ["采样异常安全降级"])
                self.assertEqual(copied, [])
            finally:
                plat.close()

    def test_ghostty_multi_instance_query_verdict_and_single_instance_zero_regression(self) -> None:
        """Query verdict parsing distinguishes ok_front/not_frontmost/ok_unknown/unavailable while single-instance stays unchanged."""
        self.assertIn("frontmost", _GHOSTTY_QUERY_SCRIPT)
        self.assertIn("-1743", _GHOSTTY_QUERY_SCRIPT)

        with tempfile.TemporaryDirectory(prefix="avi-ghostty-q-") as td:
            tmp = Path(td)
            env = {"HOME": str(tmp), "AGENT_VOICE_INPUT_SWIFTC": "none"}
            cfg = Config()
            cfg.audio.beep = False
            plat = MacOSPlatform(cfg, env=env, cache_dir=tmp / "cache")
            try:
                # 1. Verdict matrix for _query_ghostty_terminal_ex
                out_front = _APPLE_SEP.join(["surf-1", "zsh", "/dev/ttys001", str(tmp), "701", "1"]) + "\n"
                with mock.patch.object(plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, out_front, "")):
                    verdict, info = plat._query_ghostty_terminal_ex()
                    self.assertEqual(verdict, "ok_front")
                    self.assertEqual(info, ("surf-1", "zsh", "/dev/ttys001", str(tmp), 701))

                out_back = _APPLE_SEP.join(["surf-1", "zsh", "/dev/ttys001", str(tmp), "701", "0"]) + "\n"
                with mock.patch.object(plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, out_back, "")):
                    verdict, info = plat._query_ghostty_terminal_ex()
                    self.assertEqual(verdict, "not_frontmost")
                    self.assertEqual(info, ("surf-1", "zsh", "/dev/ttys001", str(tmp), 701))

                with mock.patch.object(plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, "not_frontmost\n", "")):
                    verdict, info = plat._query_ghostty_terminal_ex()
                    self.assertEqual(verdict, "not_frontmost")
                    self.assertIsNone(info)

                out_legacy5 = _APPLE_SEP.join(["surf-5", "codex", "/dev/ttys005", str(tmp), "705"]) + "\n"
                with mock.patch.object(plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, out_legacy5, "")):
                    verdict, info = plat._query_ghostty_terminal_ex()
                    self.assertEqual(verdict, "ok_unknown")
                    self.assertEqual(info, ("surf-5", "codex", "/dev/ttys005", str(tmp), 705))

                for bad_res in (
                    None,
                    subprocess.CompletedProcess(["osascript"], 1, "", "Not authorized (-1743)"),
                    subprocess.CompletedProcess(["osascript"], 0, "\n", ""),
                    subprocess.CompletedProcess(["osascript"], 0, _APPLE_SEP.join(["", "zsh", "", "", "0", "1"]) + "\n", ""),
                ):
                    with mock.patch.object(plat, "_run_osascript", return_value=bad_res):
                        verdict, info = plat._query_ghostty_terminal_ex()
                        self.assertEqual(verdict, "unavailable")
                        self.assertIsNone(info)

                # 2. Single-instance Ghostty (app_instances == 1) zero regression:
                #    Even if frontmost flips to "0" before query completes, single instance accepts surface,
                #    makes ZERO extra probe recheck RPCs, and never scans Darwin ps rows.
                probe_calls = [0]

                def _single_probe(*, deadline=None, cancel_token=None):
                    del deadline, cancel_token
                    probe_calls[0] += 1
                    return _FrontmostProbeResult(
                        process="Ghostty",
                        bundle_id=GHOSTTY_BUNDLE_ID,
                        title="",
                        pid=901,
                        hwnd=101,
                        from_shim=True,
                        ax_trusted=True,
                        app_instances=1,
                    )

                with mock.patch.object(plat, "_query_frontmost_probe", side_effect=_single_probe), mock.patch.object(
                    plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, out_back, "")
                ), mock.patch.object(SessionTracker, "_list_darwin_user_ps_rows", side_effect=AssertionError("ps must not run for single-instance")):
                    fg1 = plat.get_foreground_window()
                self.assertEqual(probe_calls[0], 1)
                self.assertEqual(fg1.surface_id, "surf-1")
                self.assertEqual(fg1.pid, 701)
                self.assertEqual(fg1.app_instances, 1)
                self.assertFalse(fg1.ghostty_window_fallback)

                # 3. _window_from_mapping & shim fg_window app_instances parsing (and external fallback flag ignored)
                w_ok = _window_from_mapping({
                    "hwnd": 202,
                    "process": "Ghostty",
                    "bundle_id": GHOSTTY_BUNDLE_ID,
                    "pid": 902,
                    "app_instances": 2,
                    "ghostty_window_fallback": True,
                })
                self.assertEqual(w_ok.app_instances, 2)
                self.assertFalse(w_ok.ghostty_window_fallback)
                self.assertEqual(_window_from_mapping({"process": "Ghostty", "app_instances": True}).app_instances, 0)
                self.assertEqual(_window_from_mapping({"process": "Ghostty", "app_instances": "bad"}).app_instances, 0)
                self.assertEqual(_window_from_mapping({"process": "Ghostty"}).app_instances, 0)

                with mock.patch.object(plat, "_has_managed_shim", return_value=True), mock.patch.object(
                    plat,
                    "_shim_rpc",
                    return_value={
                        "ok": True,
                        "hwnd": 202,
                        "process": "Ghostty",
                        "bundle_id": GHOSTTY_BUNDLE_ID,
                        "pid": 902,
                        "title": "p2-win",
                        "ax_trusted": True,
                        "app_instances": 2,
                    },
                ):
                    pr = plat._query_frontmost_probe()
                self.assertEqual(pr.app_instances, 2)
                self.assertEqual(pr.hwnd, 202)
                self.assertEqual(pr.title, "p2-win")
            finally:
                plat.close()

    def test_ghostty_multi_instance_p2_fallback_blocks_p1_tmux_and_uses_cmd_v(self) -> None:
        """Multi-instance P2 not_frontmost degrades cleanly to expect_hwnd Cmd+V and blocks P1/daemon $TMUX cross-talk."""
        with tempfile.TemporaryDirectory(prefix="avi-ghostty-p2-") as td:
            tmp = Path(td)
            p1_sock = str(tmp / "tmux-p1.sock")
            env = {
                "HOME": str(tmp),
                "AGENT_VOICE_INPUT_SWIFTC": "none",
                "TMUX": f"{p1_sock},100,0",
                "TMUX_PANE": "%1",
            }
            cfg = Config()
            cfg.audio.beep = False
            plat = MacOSPlatform(cfg, env=env, cache_dir=tmp / "cache")
            try:
                p1_snap = TmuxServerSnapshot(
                    clients=(
                        TmuxClientInfo(
                            client_tty="/dev/ttys901",
                            session_id="$1",
                            window_id="@1",
                            pane_id="%1",
                            client_pid=1100,
                            focused=True,
                            socket_path=p1_sock,
                        ),
                    ),
                    panes=(
                        TmuxPaneInfo(
                            session_id="$1",
                            window_id="@1",
                            pane_id="%1",
                            pane_pid=1101,
                            pane_tty="/dev/ttys909",
                            pane_title="p1-tmux-pane",
                            current_path=str(tmp / "p1"),
                            socket_path=p1_sock,
                            window_active=True,
                            pane_active=True,
                        ),
                    ),
                )
                plat._tmux_probe_fn = lambda: p1_snap
                p1_back_out = _APPLE_SEP.join(["surf-p1", "p1-zsh", "/dev/ttys001", str(tmp / "p1"), "1100", "0"]) + "\n"

                # P2 GUI process (902) was launched from P1's shell (/dev/ttys001) and owns single tab /dev/ttys020!
                p2_single_ps_rows = [
                    (901, 1, "Ss", "", ["/Applications/Ghostty.app/Contents/MacOS/ghostty"]),
                    (1100, 901, "S+", "/dev/ttys001", ["tmux", "attach"]),
                    (902, 1100, "Ss", "/dev/ttys001", ["/Applications/Ghostty.app/Contents/MacOS/ghostty"]),
                    (9020, 902, "Ss", "/dev/ttys020", ["/usr/bin/login", "-fp", "dev"]),
                    (9021, 9020, "S+", "/dev/ttys020", ["-zsh"]),
                ]
                p2_probe = _FrontmostProbeResult(
                    process="Ghostty",
                    bundle_id=GHOSTTY_BUNDLE_ID,
                    title="p2-proj — zsh",
                    pid=902,
                    hwnd=202,
                    from_shim=True,
                    ax_trusted=True,
                    app_instances=2,
                )

                paste_rpcs: list[dict[str, Any]] = []
                ghostty_input_calls: list[list[str]] = []
                tmux_deliver_calls: list[dict[str, Any]] = []
                tmux_title_calls: list[str] = []

                def _fake_shim_rpc(payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
                    cmd = payload.get("cmd")
                    if cmd == "key_state":
                        return {"ok": True, "hotkey_held": False}
                    if cmd == "paste_cmd_v":
                        paste_rpcs.append(dict(payload))
                        if payload.get("force_clipboard_only"):
                            return {"ok": True, "posted": False, "clipboard": True, "reason": "clipboard_only"}
                        return {"ok": True, "posted": True, "clipboard": True, "reason": "ok", "fg_process": "Ghostty"}
                    return {"ok": True}

                def _fake_osascript(
                    args: list[str],
                    *,
                    timeout: float = 2.5,
                    language: str | None = None,
                    input_text: str | None = None,
                    **_kw: Any,
                ):
                    del timeout, language, input_text
                    script = args[1] if len(args) > 1 else ""
                    if script == _GHOSTTY_INPUT_SCRIPT:
                        ghostty_input_calls.append(list(args))
                        return subprocess.CompletedProcess(["osascript"], 0, "not_frontmost\n", "")
                    return subprocess.CompletedProcess(["osascript"], 0, p1_back_out, "")

                plat._shim_caps = {"paste_clip", "key_state_immediate"}
                with mock.patch.object(plat, "_has_managed_shim", return_value=True), mock.patch.object(
                    plat, "_shim_rpc", side_effect=_fake_shim_rpc
                ), mock.patch.object(plat, "_flush_shim_events", return_value=True), mock.patch.object(
                    plat, "_query_frontmost_probe", return_value=p2_probe
                ), mock.patch.object(plat, "_run_osascript", side_effect=_fake_osascript), mock.patch.object(
                    plat, "_resolve_tmux_exe", return_value="/opt/homebrew/bin/tmux"
                ), mock.patch.object(
                    plat, "_append_tmux_pane_title", side_effect=lambda title, *a, **kw: (tmux_title_calls.append(title), title)[1]
                ), mock.patch.object(
                    plat, "_deliver_via_tmux_buffer", side_effect=lambda *a, **kw: (tmux_deliver_calls.append(dict(kw)), True)[1]
                ), mock.patch.object(
                    SessionTracker, "_list_darwin_user_ps_rows", return_value=p2_single_ps_rows
                ):
                    origin_p2 = plat.get_foreground_window()
                    self.assertTrue(origin_p2.ghostty_window_fallback)
                    self.assertFalse(origin_p2.origin_drifted)
                    self.assertEqual(origin_p2.surface_id, "")
                    self.assertEqual(origin_p2.cwd, "")
                    self.assertEqual(origin_p2.pid, 902)
                    self.assertEqual(origin_p2.hwnd, 202)
                    self.assertEqual(origin_p2.tty, "/dev/ttys020")
                    self.assertFalse(origin_p2.tty_ambiguous)
                    self.assertEqual(origin_p2.tmux_pane, "")
                    self.assertEqual(origin_p2.title, "p2-proj — zsh")
                    self.assertEqual(tmux_title_calls, [])

                    # Delivery MUST bypass $TMUX & attached tmux & Ghostty surface script, and use paste_cmd_v(expect_hwnd=202)
                    out = plat.deliver_text("hello p2", seq_id=1, origin_window=origin_p2)
                    self.assertTrue(out.pasted)
                    self.assertEqual(out.reason, "ok")
                    self.assertEqual(ghostty_input_calls, [])
                    self.assertEqual(tmux_deliver_calls, [])
                    self.assertEqual(len(paste_rpcs), 1)
                    self.assertEqual(paste_rpcs[0].get("expect_hwnd"), 202)
                    self.assertEqual(paste_rpcs[0].get("expect_bundle_id"), GHOSTTY_BUNDLE_ID)

                    # Even if P2 itself runs a tmux client on /dev/ttys020, window-level fallback STILL uses paste_cmd_v
                    p2_and_p1_snap = TmuxServerSnapshot(
                        clients=(
                            *p1_snap.clients,
                            TmuxClientInfo(
                                client_tty="/dev/ttys020",
                                session_id="$2",
                                window_id="@2",
                                pane_id="%2",
                                client_pid=9021,
                                focused=True,
                                socket_path=p1_sock,
                            ),
                        ),
                        panes=(
                            *p1_snap.panes,
                            TmuxPaneInfo(
                                session_id="$2",
                                window_id="@2",
                                pane_id="%2",
                                pane_pid=9022,
                                pane_tty="/dev/ttys025",
                                pane_title="p2-tmux",
                                current_path=str(tmp / "p2"),
                                socket_path=p1_sock,
                                window_active=True,
                                pane_active=True,
                            ),
                        ),
                    )
                    plat._tmux_probe_fn = lambda: p2_and_p1_snap
                    paste_rpcs.clear()
                    out_p2_tmux = plat.deliver_text("hello p2 tmux", seq_id=2, origin_window=origin_p2)
                    self.assertTrue(out_p2_tmux.pasted)
                    self.assertEqual(tmux_deliver_calls, [])
                    self.assertEqual(len(paste_rpcs), 1)
                    self.assertEqual(paste_rpcs[0].get("expect_hwnd"), 202)

                # Multi-PTY P2 sets tty_ambiguous=True, tty="", and _resolve_window_tmux_target returns empty even with $TMUX
                p2_multi_ps_rows = [
                    *p2_single_ps_rows,
                    (9030, 902, "Ss", "/dev/ttys021", ["/usr/bin/login", "-fp", "dev"]),
                    (9031, 9030, "S+", "/dev/ttys021", ["-zsh"]),
                ]
                with mock.patch.object(plat, "_query_frontmost_probe", return_value=p2_probe), mock.patch.object(
                    plat, "_run_osascript", side_effect=_fake_osascript
                ), mock.patch.object(SessionTracker, "_list_darwin_user_ps_rows", return_value=p2_multi_ps_rows):
                    fg_multi = plat.get_foreground_window()
                self.assertTrue(fg_multi.ghostty_window_fallback)
                self.assertTrue(fg_multi.tty_ambiguous)
                self.assertEqual(fg_multi.tty, "")
                self.assertEqual(plat._resolve_window_tmux_target(fg_multi), ("", ""))

                # Focus drift checks: switching from P2 to P1 (hwnd 101), Safari, shim disconnect (hwnd=0),
                # or AXTitle change inside multi-tab P2 all fail closed to clipboard!
                for drift_fg in (
                    ForegroundWindow(101, "Ghostty", "p1-zsh", GHOSTTY_BUNDLE_ID, surface_id="surf-p1", pid=1100, app_instances=2),
                    ForegroundWindow(303, "Safari", "Docs", "com.apple.Safari", pid=500),
                    ForegroundWindow(0, "Ghostty", "p2-proj — zsh", GHOSTTY_BUNDLE_ID, surface_id="surf-p1", tty="/dev/ttys001", pid=1100),
                ):
                    self.assertTrue(plat._is_focus_drifted(origin_p2, drift_fg), f"expected drift for {drift_fg}")

                fg_multi_other_tab = ForegroundWindow(
                    202,
                    "Ghostty",
                    "other-tab — vim",
                    GHOSTTY_BUNDLE_ID,
                    pid=902,
                    ax_trusted=True,
                    tty_ambiguous=True,
                    app_instances=2,
                    ghostty_window_fallback=True,
                )
                self.assertTrue(plat._is_focus_drifted(fg_multi, fg_multi_other_tab))
            finally:
                plat.close()

    def test_ghostty_multi_instance_races_and_origin_resolution_conflict_rules(self) -> None:
        """P2->P1 races drift instead of splicing P1 surface; origin_resolution_conflicted respects PID & AXTitle rules."""
        with tempfile.TemporaryDirectory(prefix="avi-ghostty-race-") as td:
            tmp = Path(td)
            env = {"HOME": str(tmp), "AGENT_VOICE_INPUT_SWIFTC": "none"}
            cfg = Config()
            cfg.audio.beep = False
            plat = MacOSPlatform(cfg, env=env, cache_dir=tmp / "cache")
            try:
                hint_p2 = ForegroundWindow(
                    hwnd=202,
                    process="Ghostty",
                    title="p2-proj — zsh",
                    bundle_id=GHOSTTY_BUNDLE_ID,
                    pid=902,
                    ax_trusted=True,
                    app_instances=2,
                )
                probe_p1 = _FrontmostProbeResult(
                    process="Ghostty",
                    bundle_id=GHOSTTY_BUNDLE_ID,
                    title="p1-proj — zsh",
                    pid=901,
                    hwnd=101,
                    from_shim=True,
                    ax_trusted=True,
                    app_instances=2,
                )
                p1_front_out = _APPLE_SEP.join(["surf-p1", "zsh", "/dev/ttys001", str(tmp), "1100", "1"]) + "\n"
                p1_back_out = _APPLE_SEP.join(["surf-p1", "zsh", "/dev/ttys001", str(tmp), "1100", "0"]) + "\n"
                p1_legacy_out = _APPLE_SEP.join(["surf-p1", "zsh", "/dev/ttys001", str(tmp), "1100"]) + "\n"

                # Race 1: Hotkey in P2 -> user switches to P1 before AppleScript runs -> P1 answers ok_front,
                # live recheck sees P1 (pid 901 != 902, hwnd 101 != 202) -> MUST drift and NEVER attach surf-p1!
                with mock.patch.object(plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, p1_front_out, "")), mock.patch.object(
                    plat, "_query_frontmost_probe", return_value=probe_p1
                ):
                    res_r1 = plat.resolve_foreground_window(hint_p2)
                self.assertTrue(res_r1.origin_drifted)
                self.assertEqual(res_r1.surface_id, "")
                self.assertFalse(res_r1.ghostty_window_fallback)

                # Race 2: Hotkey in P2 -> query answers not_frontmost -> user switches to P1 before recheck -> MUST drift!
                with mock.patch.object(plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, p1_back_out, "")), mock.patch.object(
                    plat, "_query_frontmost_probe", return_value=probe_p1
                ):
                    res_r2 = plat.resolve_foreground_window(hint_p2)
                self.assertTrue(res_r2.origin_drifted)
                self.assertFalse(res_r2.ghostty_window_fallback)

                # Race 3: Multi-instance ok_unknown (missing frontmost flag) -> MUST drift!
                with mock.patch.object(plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, p1_legacy_out, "")):
                    res_r3 = plat.resolve_foreground_window(hint_p2)
                self.assertTrue(res_r3.origin_drifted)

                # Race 4: No-hint delivery probe hits mismatch (fg.origin_drifted=True) -> caught at first deliver_text check!
                copied: list[str] = []
                plat._copy_to_clipboard = lambda txt, **_kw: (copied.append(txt), True)[1]  # type: ignore[method-assign]
                with mock.patch.object(
                    plat,
                    "_query_frontmost_probe",
                    side_effect=[
                        _FrontmostProbeResult("Ghostty", GHOSTTY_BUNDLE_ID, "p2", 902, 202, True, True, app_instances=2),
                        probe_p1,
                    ],
                ), mock.patch.object(
                    plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, p1_front_out, "")
                ):
                    out_r4 = plat.deliver_text("race clip", seq_id=9, origin_window=None)
                self.assertFalse(out_r4.pasted)
                self.assertTrue(out_r4.clipboard)
                self.assertEqual(out_r4.reason, "focus_changed")
                self.assertEqual(copied, ["race clip"])

                # origin_resolution_conflicted rules:
                # 1) Never compare pid when either side has surface_id (GUI app_pid vs terminal foreground pid)
                # 2) Exempt plain AXTitle vs terminal.name difference (including custom tab title vs tagged terminal),
                #    while still catching conflicting explicit session tokens on both sides!
                trig_p1 = ForegroundWindow(101, "Ghostty", "proj — Custom Tab Title", GHOSTTY_BUNDLE_ID, pid=901, ax_trusted=True, app_instances=2)
                res_p1 = ForegroundWindow(101, "Ghostty", "zsh", GHOSTTY_BUNDLE_ID, surface_id="surf-p1", tty="/dev/ttys001", pid=1100, ax_trusted=True, app_instances=2)
                self.assertFalse(plat.origin_resolution_conflicted(trig_p1, res_p1))
                res_p1_tag = ForegroundWindow(101, "Ghostty", "claude [#aaaaaaaa]", GHOSTTY_BUNDLE_ID, surface_id="surf-p1", tty="/dev/ttys001", pid=1100, ax_trusted=True, app_instances=2)
                self.assertFalse(plat.origin_resolution_conflicted(trig_p1, res_p1_tag))
                trig_p1_tag_b = ForegroundWindow(101, "Ghostty", "codex [#bbbbbbbb]", GHOSTTY_BUNDLE_ID, pid=901, ax_trusted=True, app_instances=2)
                self.assertTrue(plat.origin_resolution_conflicted(trig_p1_tag_b, res_p1_tag))

                # 3) Both non-surface Ghostty windows with different GUI app_pid -> conflicted (even when hwnd==0)
                trig_ns = ForegroundWindow(0, "Ghostty", "zsh", GHOSTTY_BUNDLE_ID, pid=902, app_instances=2)
                res_ns = ForegroundWindow(0, "Ghostty", "zsh", GHOSTTY_BUNDLE_ID, pid=901, app_instances=2)
                self.assertTrue(plat.origin_resolution_conflicted(trig_ns, res_ns))

                # 4) Both surfaced Ghostty windows with different surface_id -> conflicted
                res_p1_b = ForegroundWindow(101, "Ghostty", "zsh", GHOSTTY_BUNDLE_ID, surface_id="surf-p1-b", pid=1100)
                self.assertTrue(plat.origin_resolution_conflicted(res_p1, res_p1_b))

                # 5) P1-2: Single-instance Ghostty (app_instances <= 1) and non-AX IPC hints (ax_trusted is None)
                #    MUST keep strict title conflict check (e.g. split A tagged -> switched to plain split B).
                for single_inst in (0, 1):
                    trig_single_a = ForegroundWindow(
                        101, "Ghostty", "claude [#aaaaaaaa]", GHOSTTY_BUNDLE_ID, pid=901, ax_trusted=True, app_instances=single_inst
                    )
                    res_single_b = ForegroundWindow(
                        101, "Ghostty", "zsh", GHOSTTY_BUNDLE_ID, surface_id="surf-b", tty="/dev/ttys002", pid=1101, ax_trusted=True, app_instances=single_inst
                    )
                    self.assertTrue(plat.origin_resolution_conflicted(trig_single_a, res_single_b))
                trig_ipc_a = ForegroundWindow(
                    101, "Ghostty", "claude [#aaaaaaaa]", GHOSTTY_BUNDLE_ID, pid=901, ax_trusted=None, app_instances=2
                )
                res_ipc_b = ForegroundWindow(
                    101, "Ghostty", "zsh", GHOSTTY_BUNDLE_ID, surface_id="surf-b", tty="/dev/ttys002", pid=1101, ax_trusted=None, app_instances=2
                )
                self.assertTrue(plat.origin_resolution_conflicted(trig_ipc_a, res_ipc_b))

                # 6) P0-1: Multi-instance hint with missing native window number (hwnd=0) MUST fail closed.
                hint_no_hwnd = ForegroundWindow(
                    hwnd=0,
                    process="Ghostty",
                    title="p2-proj — zsh",
                    bundle_id=GHOSTTY_BUNDLE_ID,
                    pid=902,
                    ax_trusted=True,
                    app_instances=2,
                )
                res_no_hwnd = plat.resolve_foreground_window(hint_no_hwnd)
                self.assertTrue(res_no_hwnd.origin_drifted)
                self.assertFalse(res_no_hwnd.ghostty_window_fallback)
            finally:
                plat.close()

    def test_ghostty_audit_regressions_p0_2_p0_3_p1_3_p1_4(self) -> None:
        """Regressions for P0-2 (shim disconnect), P0-3 (unknown instances), P1-3 (P1 unresponsive), P1-4 (frontmost read error)."""
        # P1-4: _GHOSTTY_QUERY_SCRIPT initializes isFront to unknown "" (never defaults to "1").
        self.assertIn('set isFront to ""', _GHOSTTY_QUERY_SCRIPT)
        self.assertNotIn('set isFront to "1"\n    try', _GHOSTTY_QUERY_SCRIPT)

        with tempfile.TemporaryDirectory(prefix="avi-ghostty-audit-") as td:
            tmp = Path(td)
            p1_sock = str(tmp / "p1.sock")
            env = {"HOME": str(tmp), "AGENT_VOICE_INPUT_SWIFTC": "none", "TMUX": f"{p1_sock},100,0", "TMUX_PANE": "%1"}
            cfg = Config()
            cfg.audio.beep = False
            plat = MacOSPlatform(cfg, env=env, cache_dir=tmp / "cache")
            try:
                p1_snap = TmuxServerSnapshot(
                    clients=(
                        TmuxClientInfo(
                            client_tty="/dev/ttys901",
                            session_id="$1",
                            window_id="@1",
                            pane_id="%1",
                            client_pid=1100,
                            focused=True,
                            socket_path=p1_sock,
                        ),
                    ),
                    panes=(
                        TmuxPaneInfo(
                            session_id="$1",
                            window_id="@1",
                            pane_id="%1",
                            pane_pid=1101,
                            pane_tty="/dev/ttys909",
                            pane_title="p1-pane",
                            current_path=str(tmp / "p1"),
                            socket_path=p1_sock,
                            window_active=True,
                            pane_active=True,
                        ),
                    ),
                )
                plat._tmux_probe_fn = lambda: p1_snap

                # P1-4: Empty 6th field (frontmost read threw error) -> ok_unknown -> multi-instance drifts!
                out_empty_front = _APPLE_SEP.join(["surf-p1", "zsh", "/dev/ttys001", str(tmp), "1100", ""]) + "\n"
                with mock.patch.object(
                    plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, out_empty_front, "")
                ):
                    verdict, info = plat._query_ghostty_terminal_ex()
                    self.assertEqual(verdict, "ok_unknown")
                    self.assertIsNotNone(info)
                    p2_probe = _FrontmostProbeResult(
                        "Ghostty", GHOSTTY_BUNDLE_ID, "p2-win", 902, 202, True, True, app_instances=2
                    )
                    with mock.patch.object(plat, "_query_frontmost_probe", return_value=p2_probe):
                        fg_unk = plat.get_foreground_window()
                    self.assertTrue(fg_unk.origin_drifted)
                    self.assertEqual(fg_unk.surface_id, "")

                # P0-3: app_instances == 0 (no shim / System Events probe) + frontmost == "0"
                #       MUST discard all background P1 surface/TTY/tmux fields and mark origin_drifted=True!
                out_p1_bg = _APPLE_SEP.join(["surf-p1", "p1-zsh", "/dev/ttys001", str(tmp / "p1"), "1100", "0"]) + "\n"
                no_shim_probe = _FrontmostProbeResult(
                    "Ghostty", GHOSTTY_BUNDLE_ID, "", 902, 0, False, None, app_instances=0
                )
                tmux_calls: list[dict[str, Any]] = []
                copied_p03: list[str] = []
                with mock.patch.object(plat, "_query_frontmost_probe", return_value=no_shim_probe), mock.patch.object(
                    plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, out_p1_bg, "")
                ), mock.patch.object(plat, "_resolve_tmux_exe", return_value="/opt/homebrew/bin/tmux"), mock.patch.object(
                    plat, "_deliver_via_tmux_buffer", side_effect=lambda *a, **kw: (tmux_calls.append(dict(kw)), True)[1]
                ), mock.patch.object(
                    plat, "_copy_to_clipboard", side_effect=lambda t: (copied_p03.append(t), True)[1]
                ):
                    fg_no_shim = plat.get_foreground_window()
                    self.assertTrue(fg_no_shim.origin_drifted)
                    self.assertEqual(fg_no_shim.surface_id, "")
                    self.assertEqual(fg_no_shim.tty, "")
                    self.assertEqual(fg_no_shim.cwd, "")
                    self.assertEqual(fg_no_shim.tmux_pane, "")
                    self.assertFalse(fg_no_shim.ghostty_window_fallback)

                    out_no_shim = plat.deliver_text("keep safe", seq_id=31, origin_window=fg_no_shim)
                    self.assertFalse(out_no_shim.pasted)
                    self.assertTrue(out_no_shim.clipboard)
                    self.assertEqual(out_no_shim.reason, "focus_changed")
                    self.assertEqual(tmux_calls, [])
                    self.assertEqual(copied_p03, ["keep safe"])

                # P0-2: Verified P2 loses shim AFTER foreground sampling passes -> MUST NOT fall back to
                #       pbcopy + System Events global Cmd+V; safely saves clipboard with shim_unavailable!
                origin_p2 = ForegroundWindow(
                    hwnd=202,
                    process="Ghostty",
                    title="p2-proj — zsh",
                    bundle_id=GHOSTTY_BUNDLE_ID,
                    tty="/dev/ttys020",
                    pid=902,
                    ax_trusted=True,
                    app_instances=2,
                    ghostty_window_fallback=True,
                )
                p2_probe_live = _FrontmostProbeResult(
                    "Ghostty", GHOSTTY_BUNDLE_ID, "p2-proj — zsh", 902, 202, True, True, app_instances=2
                )
                osa_cmd_v_calls: list[list[str]] = []
                copied_p02: list[str] = []
                plat._shim_caps = {"paste_clip", "key_state_immediate"}
                with mock.patch.object(plat, "_has_managed_shim", return_value=False), mock.patch.object(
                    plat, "_query_frontmost_probe", return_value=p2_probe_live
                ), mock.patch.object(
                    plat, "_copy_to_clipboard", side_effect=lambda t: (copied_p02.append(t), True)[1]
                ), mock.patch.object(
                    plat,
                    "_run_osascript",
                    side_effect=lambda args, *, timeout=2.5: (
                        osa_cmd_v_calls.append(list(args)),
                        subprocess.CompletedProcess(["osascript"], 0, "", ""),
                    )[1],
                ):
                    out_disc = plat.deliver_text(
                        "p2 text",
                        seq_id=32,
                        origin_window=origin_p2,
                    )
                self.assertFalse(out_disc.pasted)
                self.assertTrue(out_disc.clipboard)
                self.assertEqual(out_disc.reason, "shim_unavailable")
                self.assertEqual(osa_cmd_v_calls, [])
                self.assertEqual(copied_p02, ["p2 text"])

                # Direct _post_cmd_v guard also refuses unguarded System Events Cmd+V for P2 fallback
                with mock.patch.object(plat, "_has_managed_shim", return_value=False), mock.patch.object(
                    plat, "_run_osascript", side_effect=AssertionError("osascript Cmd+V must not run for P2 fallback")
                ):
                    ok_v, rsn_v, _ = plat._post_cmd_v(origin_window=origin_p2, expected_fg=origin_p2)
                self.assertFalse(ok_v)
                self.assertEqual(rsn_v, "shim_unavailable")

                # P1-3: Verified single-PTY P2 delivery reads native shim probe ONLY — succeeds even
                #       when background P1 is completely unresponsive (osascript would fail/timeout) and
                #       never rescans Darwin ps rows; still catches focus drift to P1 / other tab / shim loss.
                paste_rpcs_p13: list[dict[str, Any]] = []

                def _p13_shim_rpc(payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
                    if payload.get("cmd") == "key_state":
                        return {"ok": True, "hotkey_held": False}
                    paste_rpcs_p13.append(dict(payload))
                    return {"ok": True, "posted": True, "clipboard": True, "reason": "ok", "fg_process": "Ghostty"}

                with mock.patch.object(plat, "_has_managed_shim", return_value=True), mock.patch.object(
                    plat, "_shim_rpc", side_effect=_p13_shim_rpc
                ), mock.patch.object(plat, "_flush_shim_events", return_value=True), mock.patch.object(
                    plat, "_query_frontmost_probe", return_value=p2_probe_live
                ), mock.patch.object(
                    plat, "_run_osascript", side_effect=AssertionError("P2 delivery must not query background P1")
                ), mock.patch.object(
                    SessionTracker,
                    "_list_darwin_user_ps_rows",
                    side_effect=AssertionError("P2 delivery must not rescan Darwin PTYs"),
                ):
                    out_p13 = plat.deliver_text("p2 unblocked", seq_id=33, origin_window=origin_p2)
                self.assertTrue(out_p13.pasted)
                self.assertEqual(out_p13.reason, "ok")
                self.assertEqual(len(paste_rpcs_p13), 1)
                self.assertEqual(paste_rpcs_p13[0].get("expect_hwnd"), 202)

                # P1-3 negative checks: switching to P1, another tab inside P2, or losing shim probe all drift
                for drift_probe in (
                    _FrontmostProbeResult("Ghostty", GHOSTTY_BUNDLE_ID, "p1-zsh", 901, 101, True, True, app_instances=2),
                    _FrontmostProbeResult("Ghostty", GHOSTTY_BUNDLE_ID, "other-tab — vim", 902, 202, True, True, app_instances=2),
                    _FrontmostProbeResult("Ghostty", GHOSTTY_BUNDLE_ID, "p2-proj — zsh", 902, 0, False, None, app_instances=0),
                    _FrontmostProbeResult("Safari", "com.apple.Safari", "Docs", 500, 303, True, True, app_instances=0),
                ):
                    copied_drift: list[str] = []
                    with mock.patch.object(plat, "_has_managed_shim", return_value=False), mock.patch.object(
                        plat, "_query_frontmost_probe", return_value=drift_probe
                    ), mock.patch.object(
                        plat, "_copy_to_clipboard", side_effect=lambda t: (copied_drift.append(t), True)[1]
                    ), mock.patch.object(
                        plat, "_run_osascript", side_effect=AssertionError("must not invoke osascript on drift")
                    ):
                        out_dr = plat.deliver_text("drift text", seq_id=34, origin_window=origin_p2)
                    self.assertFalse(out_dr.pasted, f"expected drift for {drift_probe}")
                    self.assertEqual(out_dr.reason, "focus_changed", f"expected focus_changed for {drift_probe}")
                    self.assertEqual(copied_drift, ["drift text"])
            finally:
                plat.close()

    def test_ghostty_r2_audit_regressions_unknown_instances_title_loss_and_helpers(self) -> None:
        """Regressions for R2 P0 (app_instances==0), R2 P1 (P2 title disappears), and R2 P2 cleanups."""
        with tempfile.TemporaryDirectory(prefix="avi-ghostty-r2-") as td:
            tmp = Path(td)
            p1_sock = str(tmp / "p1.sock")
            env = {
                "HOME": str(tmp),
                "AGENT_VOICE_INPUT_SWIFTC": "none",
                "TMUX": f"{p1_sock},100,0",
                "TMUX_PANE": "%1",
            }
            cfg = Config(refiner=RefinerConfig(provider="off"))
            cfg.audio.beep = False
            plat = MacOSPlatform(cfg, env=env, cache_dir=tmp / "cache")
            try:
                p1_snap = TmuxServerSnapshot(
                    clients=(
                        TmuxClientInfo(
                            client_tty="/dev/ttys901",
                            session_id="$1",
                            window_id="@1",
                            pane_id="%1",
                            client_pid=1100,
                            focused=True,
                            socket_path=p1_sock,
                        ),
                    ),
                    panes=(
                        TmuxPaneInfo(
                            session_id="$1",
                            window_id="@1",
                            pane_id="%1",
                            pane_pid=1101,
                            pane_tty="/dev/ttys909",
                            pane_title="p1-pane",
                            current_path=str(tmp / "p1"),
                            socket_path=p1_sock,
                            window_active=True,
                            pane_active=True,
                        ),
                    ),
                )
                plat._tmux_probe_fn = lambda: p1_snap
                no_shim_p2 = _FrontmostProbeResult(
                    "Ghostty", GHOSTTY_BUNDLE_ID, "", 902, 0, False, None, app_instances=0
                )
                no_shim_p1 = _FrontmostProbeResult(
                    "Ghostty", GHOSTTY_BUNDLE_ID, "", 901, 0, False, None, app_instances=0
                )

                # R2 P0-A: `once` entry (no shim, app_instances==0), P2 stays frontmost,
                #          Ghostty query times out or is denied (-1743) -> origin_drifted=True,
                #          MUST NOT bind session or fall through to empty-target $TMUX delivery!
                for label, osa_res in (
                    ("timeout", None),
                    ("denied_1743", subprocess.CompletedProcess(["osascript"], 1, "", "Not authorized (-1743)")),
                ):
                    tmux_calls: list[dict[str, Any]] = []
                    sync_calls: list[dict[str, Any]] = []
                    copied: list[str] = []
                    tracker = SessionTracker(home_dir=tmp, env=env, runtime_dir=tmp / f"rt-{label}", proc_root=tmp / "noproc")
                    tracker.sync_session = lambda *a, **kw: (sync_calls.append(dict(kw)), None)[1]  # type: ignore[method-assign]
                    with mock.patch.object(plat, "_query_frontmost_probe", return_value=no_shim_p2), mock.patch.object(
                        plat, "_run_osascript", return_value=osa_res
                    ), mock.patch.object(plat, "_resolve_tmux_exe", return_value="/opt/homebrew/bin/tmux"), mock.patch.object(
                        plat, "_deliver_via_tmux_buffer", side_effect=lambda *a, **kw: (tmux_calls.append(dict(kw)), True)[1]
                    ), mock.patch.object(
                        plat, "_deliver_to_ghostty_surface", side_effect=AssertionError("must not deliver to P1 surface")
                    ), mock.patch.object(
                        plat, "_copy_to_clipboard", side_effect=lambda t: (copied.append(t), True)[1]
                    ):
                        origin = plat.get_foreground_window()
                        self.assertTrue(origin.origin_drifted, label)
                        self.assertEqual(origin.surface_id, "", label)
                        self.assertEqual(origin.tmux_pane, "", label)
                        self.assertFalse(origin.ghostty_window_fallback, label)

                        res = run_pipeline_once(
                            _voiced_wav(),
                            cfg=cfg,
                            platform=plat,
                            origin_window=origin,
                            asr_provider=_StubAsr("keep off p1"),
                            refiner=create_refiner(cfg),
                            tracker=tracker,
                            runtime_dir=tmp / f"rt-{label}",
                            env=env,
                        )
                    self.assertIsNone(res.session, label)
                    self.assertEqual(sync_calls, [], label)
                    self.assertEqual(tmux_calls, [], label)
                    assert res.paste is not None
                    self.assertFalse(res.paste.pasted, label)
                    self.assertTrue(res.paste.clipboard, label)
                    self.assertEqual(res.paste.reason, "focus_changed", label)
                    self.assertEqual(copied, ["keep off p1"], label)

                # R2 P0-B: `once` entry (no shim, app_instances==0), initial probe samples P2 (pid=902)
                #          or misses GUI PID (pid=0), focus switches to P1 (pid=901) before AppleScript
                #          runs -> P1 returns ok_front ("1"), recheck sees pid=901 -> MUST reject P1
                #          surface and mark origin_drifted=True!
                out_p1_front = _APPLE_SEP.join(["surf-p1", "p1-zsh", "/dev/ttys001", str(tmp / "p1"), "1100", "1"]) + "\n"
                no_shim_p0 = _FrontmostProbeResult(
                    "Ghostty", GHOSTTY_BUNDLE_ID, "", 0, 0, False, None, app_instances=0
                )
                for sw_label, init_probe in (
                    ("pid_switch", no_shim_p2),
                    ("missing_initial_pid", no_shim_p0),
                ):
                    tmux_calls_b: list[dict[str, Any]] = []
                    sync_calls_b: list[dict[str, Any]] = []
                    copied_b: list[str] = []
                    tracker_b = SessionTracker(
                        home_dir=tmp, env=env, runtime_dir=tmp / f"rt-switch-{sw_label}", proc_root=tmp / "noproc"
                    )
                    tracker_b.sync_session = lambda *a, **kw: (sync_calls_b.append(dict(kw)), None)[1]  # type: ignore[method-assign]
                    with mock.patch.object(
                        plat, "_query_frontmost_probe", side_effect=[init_probe, no_shim_p1]
                    ), mock.patch.object(
                        plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, out_p1_front, "")
                    ), mock.patch.object(plat, "_resolve_tmux_exe", return_value="/opt/homebrew/bin/tmux"), mock.patch.object(
                        plat, "_deliver_via_tmux_buffer", side_effect=lambda *a, **kw: (tmux_calls_b.append(dict(kw)), True)[1]
                    ), mock.patch.object(
                        plat, "_deliver_to_ghostty_surface", side_effect=AssertionError("must not deliver to switched P1 surface")
                    ), mock.patch.object(
                        plat, "_copy_to_clipboard", side_effect=lambda t: (copied_b.append(t), True)[1]
                    ):
                        origin_sw = plat.get_foreground_window()
                        self.assertTrue(origin_sw.origin_drifted, sw_label)
                        self.assertEqual(origin_sw.surface_id, "", sw_label)
                        self.assertEqual(origin_sw.tty, "", sw_label)
                        self.assertEqual(origin_sw.cwd, "", sw_label)
                        self.assertEqual(origin_sw.tmux_pane, "", sw_label)

                        res_sw = run_pipeline_once(
                            _voiced_wav(),
                            cfg=cfg,
                            platform=plat,
                            origin_window=origin_sw,
                            asr_provider=_StubAsr("do not hijack p1"),
                            refiner=create_refiner(cfg),
                            tracker=tracker_b,
                            runtime_dir=tmp / f"rt-switch-{sw_label}",
                            env=env,
                        )
                    self.assertIsNone(res_sw.session, sw_label)
                    self.assertEqual(sync_calls_b, [], sw_label)
                    self.assertEqual(tmux_calls_b, [], sw_label)
                    assert res_sw.paste is not None
                    self.assertFalse(res_sw.paste.pasted, sw_label)
                    self.assertTrue(res_sw.paste.clipboard, sw_label)
                    self.assertEqual(res_sw.paste.reason, "focus_changed", sw_label)
                    self.assertEqual(copied_b, ["do not hijack p1"], sw_label)

                # R2 P0-C: app_instances==0 + ok_unknown (empty 6th frontmost field) -> fail closed;
                #          app_instances==0 + ok_front + stable GUI PID (901 == 901) -> accepted.
                out_p1_unk = _APPLE_SEP.join(["surf-p1", "p1-zsh", "/dev/ttys001", str(tmp / "p1"), "1100", ""]) + "\n"
                with mock.patch.object(plat, "_query_frontmost_probe", return_value=no_shim_p1), mock.patch.object(
                    plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, out_p1_unk, "")
                ):
                    fg_unk0 = plat.get_foreground_window()
                self.assertTrue(fg_unk0.origin_drifted)
                self.assertEqual(fg_unk0.surface_id, "")

                with mock.patch.object(plat, "_query_frontmost_probe", return_value=no_shim_p1), mock.patch.object(
                    plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, out_p1_front, "")
                ):
                    fg_ok0 = plat.get_foreground_window()
                self.assertFalse(fg_ok0.origin_drifted)
                self.assertEqual(fg_ok0.surface_id, "surf-p1")

                # R2 P1: Verified P2 started with a non-empty title; P1 later exits so app_instances drops
                #        to 1 and Swift skips AXTitle on delivery recheck (title=="") -> MUST drift to clipboard!
                origin_p2_titled = ForegroundWindow(
                    hwnd=202,
                    process="Ghostty",
                    title="claude · repo-a [#11111111]",
                    bundle_id=GHOSTTY_BUNDLE_ID,
                    tty="/dev/ttys020",
                    pid=902,
                    ax_trusted=True,
                    app_instances=2,
                    ghostty_window_fallback=True,
                )
                cur_p2_empty_title = ForegroundWindow(
                    hwnd=202,
                    process="Ghostty",
                    title="",
                    bundle_id=GHOSTTY_BUNDLE_ID,
                    pid=902,
                    ax_trusted=True,
                    app_instances=1,
                    ghostty_window_fallback=True,
                )
                self.assertTrue(plat._is_focus_drifted(origin_p2_titled, cur_p2_empty_title))
                # Control: when origin had no title (e.g. ax_trusted=False), empty recheck title is not false drift
                origin_p2_untitled = ForegroundWindow(
                    hwnd=202,
                    process="Ghostty",
                    title="",
                    bundle_id=GHOSTTY_BUNDLE_ID,
                    tty="/dev/ttys020",
                    pid=902,
                    ax_trusted=False,
                    app_instances=2,
                    ghostty_window_fallback=True,
                )
                self.assertFalse(plat._is_focus_drifted(origin_p2_untitled, cur_p2_empty_title))

                p2_single_probe_no_title = _FrontmostProbeResult(
                    "Ghostty", GHOSTTY_BUNDLE_ID, "", 902, 202, True, True, app_instances=1
                )
                paste_rpcs_p1: list[dict[str, Any]] = []
                copied_p1: list[str] = []
                plat._shim_caps = {"paste_clip", "key_state_immediate"}
                with mock.patch.object(plat, "_has_managed_shim", return_value=True), mock.patch.object(
                    plat, "_query_frontmost_probe", return_value=p2_single_probe_no_title
                ), mock.patch.object(
                    plat,
                    "_shim_rpc",
                    side_effect=lambda payload, **_kw: (
                        (copied_p1.append(str(payload.get("text") or "")), {"ok": True, "posted": False, "clipboard": True, "reason": "clipboard_only"})[1]
                        if payload.get("force_clipboard_only")
                        else (paste_rpcs_p1.append(dict(payload)), {"ok": True, "posted": True, "clipboard": True, "reason": "ok"})[1]
                    ),
                ), mock.patch.object(
                    plat, "_run_osascript", side_effect=AssertionError("must not invoke osascript")
                ):
                    out_title_lost = plat.deliver_text("tab a speech", seq_id=35, origin_window=origin_p2_titled)
                self.assertFalse(out_title_lost.pasted)
                self.assertTrue(out_title_lost.clipboard)
                self.assertEqual(out_title_lost.reason, "focus_changed")
                self.assertEqual(paste_rpcs_p1, [])
                self.assertEqual(copied_p1, ["tab a speech"])

                # R2 P2-1: _resolve_ghostty_focus calls _query_ghostty_terminal_ex directly with deadline
                #          and accepts both ok_front and ok_unknown for single-instance Ghostty.
                stub_info = ("surf-stub", "zsh", "/dev/ttys009", str(tmp), 1234)
                with mock.patch.object(
                    plat, "_query_ghostty_terminal_ex", side_effect=lambda *, deadline=None, **_kw: ("ok_front", stub_info)
                ):
                    res_kw = plat._resolve_ghostty_focus(app_pid=901, app_hwnd=101, app_instances=1, deadline=999.0)
                self.assertEqual(res_kw.kind, "surface")
                self.assertEqual(res_kw.info, stub_info)
                with mock.patch.object(
                    plat, "_query_ghostty_terminal_ex", side_effect=lambda *, deadline=None, **_kw: ("ok_unknown", stub_info)
                ):
                    res_unk = plat._resolve_ghostty_focus(app_pid=901, app_hwnd=101, app_instances=1, deadline=999.0)
                self.assertEqual(res_unk.kind, "surface")
                self.assertEqual(res_unk.info, stub_info)

                # R2 P2-3: _query_ghostty_fallback_delivery_window fails fast on shim disconnect/RPC loss
                #          WITHOUT spawning System Events osascript!
                with mock.patch.object(plat, "_has_managed_shim", return_value=False), mock.patch.object(
                    plat, "_run_osascript", side_effect=AssertionError("shim-only probe must not invoke System Events")
                ):
                    fg_disc = plat._query_ghostty_fallback_delivery_window()
                self.assertTrue(fg_disc.origin_drifted)

                with mock.patch.object(plat, "_has_managed_shim", return_value=True), mock.patch.object(
                    plat, "_shim_rpc", return_value=None
                ), mock.patch.object(
                    plat, "_run_osascript", side_effect=AssertionError("shim RPC failure must not fall back to System Events")
                ):
                    fg_rpc_none = plat._query_ghostty_fallback_delivery_window()
                self.assertTrue(fg_rpc_none.origin_drifted)
            finally:
                plat.close()

    def test_capture_lightweight_origin_cancel_multi_instance_and_stub_compat(self) -> None:
        from agent_voice_input.cancel import CancelToken

        with tempfile.TemporaryDirectory() as td:
            env = {"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}
            plat = MacOSPlatform(Config(), env=env, cache_dir=Path(td))
            try:
                # 1) Pre-cancelled token returns drifted without probing
                tok_pre = CancelToken()
                tok_pre.cancel()
                with mock.patch.object(plat, "_query_frontmost_probe", side_effect=AssertionError("must not probe")):
                    self.assertTrue(plat.capture_lightweight_origin(cancel_token=tok_pre).origin_drifted)

                # 2) Post-probe cancellation returns drifted before Ghostty resolution
                tok_post = CancelToken()

                def _probe_and_cancel(*, deadline=None, cancel_token=None):
                    del deadline, cancel_token
                    tok_post.cancel()
                    return _FrontmostProbeResult("Ghostty", GHOSTTY_BUNDLE_ID, "zsh", 901, 101, True, True, app_instances=1)

                with (
                    mock.patch.object(plat, "_query_frontmost_probe", side_effect=_probe_and_cancel),
                    mock.patch.object(plat, "_resolve_ghostty_window", side_effect=AssertionError("must not resolve")),
                ):
                    self.assertTrue(plat.capture_lightweight_origin(cancel_token=tok_post).origin_drifted)

                # 3) Multi-instance Terminal.app & iTerm2 preserve app_instances and set tty_ambiguous=True
                for proc, bid in (("Terminal", APPLE_TERMINAL_BUNDLE_ID), ("iTerm2", "com.googlecode.iterm2")):
                    p_multi = _FrontmostProbeResult(proc, bid, "zsh", 701, 88, True, True, app_instances=2)
                    with mock.patch.object(plat, "_query_frontmost_probe", return_value=p_multi):
                        w = plat.capture_lightweight_origin()
                    self.assertFalse(w.origin_drifted)
                    self.assertEqual(w.app_instances, 2)
                    self.assertTrue(w.tty_ambiguous)

                # 4) Unsurfaced Ghostty resolved during capture_lightweight_origin still drifts
                stub_ghostty = ForegroundWindow(101, "Ghostty", "zsh", GHOSTTY_BUNDLE_ID, pid=901, app_instances=1)
                p_ghostty = _FrontmostProbeResult("Ghostty", GHOSTTY_BUNDLE_ID, "zsh", 901, 101, True, True, app_instances=1)
                with (
                    mock.patch.object(plat, "_query_frontmost_probe", return_value=p_ghostty),
                    mock.patch.object(plat, "_resolve_ghostty_window", return_value=stub_ghostty),
                ):
                    w_stub = plat.capture_lightweight_origin()
                self.assertTrue(w_stub.origin_drifted)
                self.assertEqual(w_stub.process, "Ghostty")
            finally:
                plat.close()

    def test_tmux_buffer_delivery_no_typeerror_retry_and_cmd_env_helper(self) -> None:
        from agent_voice_input._tmux import TmuxBufferDeliveryResult

        with tempfile.TemporaryDirectory() as td:
            env = {"HOME": td, "TMUX": "/tmp/env-sock,1,0", "TMUX_PANE": "%9", "AGENT_VOICE_INPUT_SWIFTC": "none"}
            plat = MacOSPlatform(Config(), env=env, cache_dir=Path(td))
            try:
                # 1) Real internal TypeError propagates immediately with call_count == 1 (never retried!)
                calls = [0]

                def _boom(*args, **kw):
                    del args, kw
                    calls[0] += 1
                    raise TypeError("internal delivery bug")

                with mock.patch.object(plat, "_deliver_via_tmux_buffer", side_effect=_boom):
                    with self.assertRaisesRegex(TypeError, "internal delivery bug"):
                        plat._invoke_tmux_buffer_delivery(
                            ["tmux"], "hi", seq_id=1, target_pane="%1", tmux_env={}, pre_paste_check=lambda: True
                        )
                self.assertEqual(calls[0], 1)

                # 2) pre_paste_check=False forwards to deliver_via_tmux_buffer: skips paste-buffer & cleans buffer
                ran_cmds: list[list[str]] = []

                def _fake_run(cmd, **_kw):
                    ran_cmds.append(list(cmd))
                    return subprocess.CompletedProcess(cmd, 0, "", "")

                with mock.patch("agent_voice_input.platform_macos.subprocess.run", side_effect=_fake_run):
                    res = plat._invoke_tmux_buffer_delivery(
                        ["tmux", "-S", "/tmp/s"], "hello", seq_id=2, target_pane="%2",
                        tmux_env={"HOME": td}, pre_paste_check=lambda: False,
                    )
                self.assertIsInstance(res, TmuxBufferDeliveryResult)
                self.assertFalse(res.ok)
                self.assertTrue(any("load-buffer" in c for c in ran_cmds))
                self.assertFalse(any("paste-buffer" in c for c in ran_cmds))
                self.assertTrue(any("delete-buffer" in c for c in ran_cmds))

                # 3) _build_tmux_delivery_cmd_and_env preserves strip_tmux_env across all 3 paths
                from agent_voice_input._tmux import preferred_tmux_socket_arg

                exp_sock = preferred_tmux_socket_arg("/tmp/s")
                cmd1, env1 = plat._build_tmux_delivery_cmd_and_env("/usr/bin/tmux", socket_path="/tmp/s", strip_tmux_env=True)
                self.assertEqual(cmd1, ["/usr/bin/tmux", "-S", exp_sock])
                self.assertNotIn("TMUX", env1)
                self.assertNotIn("TMUX_PANE", env1)

                cmd2, env2 = plat._build_tmux_delivery_cmd_and_env("/usr/bin/tmux", socket_path="", strip_tmux_env=False)
                self.assertEqual(cmd2, ["/usr/bin/tmux"])
                self.assertEqual(env2.get("TMUX"), "/tmp/env-sock,1,0")
                self.assertNotIn("TMUX_PANE", env2)

                cmd3, env3 = plat._build_tmux_delivery_cmd_and_env("/usr/bin/tmux", socket_path="/tmp/s", strip_tmux_env=False)
                self.assertEqual(cmd3, ["/usr/bin/tmux", "-S", exp_sock])
                self.assertNotIn("TMUX", env3)
                self.assertNotIn("TMUX_PANE", env3)
            finally:
                plat.close()

    def test_terminal_and_iterm2_multi_instance_isolation_and_window_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = {"HOME": td, "TMUX": "/tmp/env-sock,1,0", "AGENT_VOICE_INPUT_SWIFTC": "none"}
            plat = MacOSPlatform(Config(), env=env, cache_dir=Path(td))
            try:
                # 1) Multi-instance Terminal.app & iTerm2 skip AppleScript & $TMUX title append, set tty_ambiguous=True
                for proc, bid in (("Terminal", APPLE_TERMINAL_BUNDLE_ID), ("iTerm2", "com.googlecode.iterm2")):
                    hint_multi = ForegroundWindow(88, proc, "zsh", bid, pid=701, ax_trusted=True, app_instances=2)
                    with (
                        mock.patch.object(plat, "_query_apple_terminal_ex", side_effect=AssertionError("must skip AppleScript")),
                        mock.patch.object(plat, "_query_iterm2_terminal_ex", side_effect=AssertionError("must skip AppleScript")),
                        mock.patch.object(plat, "_resolve_tmux_exe", side_effect=AssertionError("must skip tmux")),
                    ):
                        fg = plat.get_foreground_window(hint=hint_multi)
                    self.assertTrue(fg.tty_ambiguous)
                    self.assertEqual(fg.app_instances, 2)
                    self.assertEqual(fg.tty, "")

                    # resolve_foreground_window strips stale tty/tmux_pane and marks tty_ambiguous=True
                    stale = ForegroundWindow(
                        88, proc, "zsh", bid, tty="/dev/ttys001", pid=701,
                        tmux_socket="/tmp/s", tmux_pane="%1", app_instances=2,
                    )
                    res_stale = plat.resolve_foreground_window(stale)
                    self.assertEqual(res_stale.tty, "")
                    self.assertEqual(res_stale.tmux_pane, "")
                    self.assertTrue(res_stale.tty_ambiguous)

                # 2) saw_other_panel / windowless_shim set tty_ambiguous=True; plain Automation failure stays False
                hint_panel = ForegroundWindow(88, "Terminal", "Settings", APPLE_TERMINAL_BUNDLE_ID, pid=701, ax_trusted=True, app_instances=1)
                with (
                    mock.patch.object(
                        plat, "_query_apple_terminal_ex", return_value=("ok_frontmost", (77, "zsh", "/dev/ttys001", "zsh"))
                    ),
                    mock.patch.object(plat, "_resolve_tmux_exe", side_effect=AssertionError("other panel skips tmux")),
                ):
                    fg_panel = plat.get_foreground_window(hint=hint_panel)
                self.assertTrue(fg_panel.tty_ambiguous)

                hint_auto_fail = ForegroundWindow(88, "Terminal", "zsh", APPLE_TERMINAL_BUNDLE_ID, pid=701, ax_trusted=True, app_instances=1)
                with (
                    mock.patch.object(plat, "_query_apple_terminal_ex", return_value=("err", None)),
                    mock.patch.object(plat, "_resolve_tmux_exe", return_value=""),
                ):
                    fg_auto = plat.get_foreground_window(hint=hint_auto_fail)
                self.assertFalse(fg_auto.tty_ambiguous)

                # 3) _is_focus_drifted symmetric positive hwnd + positive GUI pid guard (both directions)
                m_ok = ForegroundWindow(88, "Terminal", "zsh", APPLE_TERMINAL_BUNDLE_ID, pid=701, app_instances=2, tty_ambiguous=True)
                s_ok = ForegroundWindow(88, "Terminal", "zsh", APPLE_TERMINAL_BUNDLE_ID, pid=701, app_instances=1)
                s_bad_pid = ForegroundWindow(88, "Terminal", "zsh", APPLE_TERMINAL_BUNDLE_ID, pid=702, app_instances=1)
                s_zero_pid = ForegroundWindow(88, "Terminal", "zsh", APPLE_TERMINAL_BUNDLE_ID, pid=0, app_instances=1)
                s_zero_hwnd = ForegroundWindow(0, "Terminal", "zsh", APPLE_TERMINAL_BUNDLE_ID, pid=701, app_instances=1)
                self.assertFalse(plat._is_focus_drifted(m_ok, s_ok))
                self.assertFalse(plat._is_focus_drifted(s_ok, m_ok))
                self.assertTrue(plat._is_focus_drifted(m_ok, s_bad_pid))
                self.assertTrue(plat._is_focus_drifted(s_bad_pid, m_ok))
                self.assertTrue(plat._is_focus_drifted(m_ok, s_zero_pid))
                self.assertTrue(plat._is_focus_drifted(s_zero_pid, m_ok))
                self.assertTrue(plat._is_focus_drifted(m_ok, s_zero_hwnd))

                # 4) Single -> multi transition during key-hold wait recomputes window guard & falls back cleanly on shim loss
                fg_seq = [s_ok, m_ok]
                key_states = [True, False]
                copied: list[str] = []
                shim_online = [True]
                plat._shim_caps = {"paste_clip"}
                plat._flush_shim_events = lambda timeout_sec=0.05: True  # type: ignore[method-assign]
                plat._has_managed_shim = lambda: shim_online[0]  # type: ignore[method-assign]

                def _next_fg(deadline=None):
                    del deadline
                    win = fg_seq.pop(0)
                    if not fg_seq:
                        shim_online[0] = False  # shim drops right after post-hold recheck sees multi-instance
                    return win

                with (
                    mock.patch.object(plat, "_query_paste_foreground_window", side_effect=_next_fg),
                    mock.patch.object(plat, "_query_shim_key_state", side_effect=lambda **_kw: key_states.pop(0)),
                    mock.patch.object(plat, "_resolve_tmux_exe", return_value=""),
                    mock.patch.object(plat, "_copy_to_clipboard", side_effect=lambda t: (copied.append(t), True)[1]),
                    mock.patch.object(plat, "_run_osascript", side_effect=AssertionError("must NEVER use unguarded System Events")),
                    mock.patch("agent_voice_input.platform_macos.sleep_cooperative", return_value=None),
                ):
                    out = plat.deliver_text("guarded", seq_id=10, origin_window=s_ok)
                self.assertFalse(out.pasted)
                self.assertTrue(out.clipboard)
                self.assertEqual(out.reason, "shim_unavailable")
                self.assertEqual(copied, ["guarded"])

                # 5) Multi-instance with expect_hwnd <= 0 (origin=None, fg.hwnd=0) falls back to clipboard (6-line precheck)
                copied2: list[str] = []
                fg_multi_zero = ForegroundWindow(0, "Terminal", "zsh", APPLE_TERMINAL_BUNDLE_ID, pid=701, app_instances=2, tty_ambiguous=True)
                plat._has_managed_shim = lambda: True  # type: ignore[method-assign]
                with (
                    mock.patch.object(plat, "_query_paste_foreground_window", return_value=fg_multi_zero),
                    mock.patch.object(plat, "_query_shim_key_state", return_value=False),
                    mock.patch.object(plat, "_copy_via_shim_clip", side_effect=lambda t, **_kw: (copied2.append(t), (True, "clipboard_only", 9, 1, 0, ()))[1]),
                    mock.patch.object(plat, "_deliver_cmd_v_via_shim_clip", side_effect=AssertionError("must not paste without expect_hwnd")),
                ):
                    out_zero = plat.deliver_text("no-hwnd", seq_id=11, origin_window=None)
                self.assertFalse(out_zero.pasted)
                self.assertTrue(out_zero.clipboard)
                self.assertEqual(out_zero.reason, "focus_changed")
                self.assertEqual(copied2, ["no-hwnd"])
            finally:
                plat.close()

    def test_unscoped_env_tmux_boundary_and_raw_ax_cross_guard(self) -> None:
        from agent_voice_input._tmux import TmuxClientInfo, TmuxPaneInfo, TmuxServerSnapshot
        from agent_voice_input.session_ctx import SessionTracker

        with tempfile.TemporaryDirectory() as td:
            env = {"HOME": td, "TMUX": "/tmp/bg-tmux,123,0", "AGENT_VOICE_INPUT_SWIFTC": "none"}
            snap = TmuxServerSnapshot(
                clients=(
                    TmuxClientInfo(
                        session_id="$1",
                        window_id="@1",
                        pane_id="%1",
                        client_tty="/dev/ttys001",
                        client_pid=601,
                        focused=True,
                        socket_path="/tmp/bg-tmux",
                    ),
                ),
                panes=(
                    TmuxPaneInfo(
                        pane_id="%1",
                        session_id="$1",
                        window_id="@1",
                        window_active=True,
                        pane_active=True,
                        pane_pid=602,
                        pane_tty="/dev/ttys002",
                        socket_path="/tmp/bg-tmux",
                        current_path="/tmp",
                        pane_title="claude [#aaaa1111]",
                    ),
                ),
            )
            plat = MacOSPlatform(Config(), env=env, cache_dir=Path(td), tmux_probe_fn=lambda: snap)
            try:
                # 1) Explicit TTY in tmux with fixed outer title: _append_tmux_pane_title preserved -> A->B detected as focus_changed
                orig_in_tmux = ForegroundWindow(
                    55, "Terminal", "my-work claude [#aaaa1111]", APPLE_TERMINAL_BUNDLE_ID,
                    tty="/dev/ttys001", pid=500, tmux_socket="/tmp/bg-tmux", tmux_pane="%1", raw_ax_title="my-work",
                )
                cur_in_tmux_b = ForegroundWindow(
                    55, "Terminal", "my-work claude [#bbbb2222]", APPLE_TERMINAL_BUNDLE_ID,
                    tty="/dev/ttys001", pid=500, tmux_socket="/tmp/bg-tmux", tmux_pane="%1", raw_ax_title="my-work",
                )
                self.assertTrue(plat._is_focus_drifted(orig_in_tmux, cur_in_tmux_b))
                self.assertFalse(plat._is_focus_drifted(orig_in_tmux, orig_in_tmux))

                # 2) Explicit TTY plain shell + background $TMUX -> NO unscoped paste-buffer, falls through to Cmd+V
                plain_fg = ForegroundWindow(
                    55, "Terminal", "zsh", APPLE_TERMINAL_BUNDLE_ID,
                    tty="/dev/ttys099", pid=500, raw_ax_title="zsh",
                )
                posted = [0]
                with (
                    mock.patch.object(plat, "_query_paste_foreground_window", return_value=plain_fg),
                    mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                    mock.patch.object(plat, "_invoke_tmux_buffer_delivery", side_effect=AssertionError("must not blind-paste into $TMUX")),
                    mock.patch.object(plat, "_copy_to_clipboard", return_value=True),
                    mock.patch.object(plat, "_post_cmd_v", side_effect=lambda **_kw: (posted.__setitem__(0, posted[0] + 1), (True, "ok", "Terminal"))[1]),
                ):
                    out_plain = plat.deliver_text("plain shell text", seq_id=20, origin_window=plain_fg)
                self.assertTrue(out_plain.pasted)
                self.assertEqual(posted[0], 1)

                # 3) Plain non-tmux TTY A->B while inherited $TMUX pane title C stays constant -> 5-line raw_ax_title cross-guard
                orig_ax_a = ForegroundWindow(
                    55, "Terminal", "claude [#aaaa1111] claude [#cccccccc]", APPLE_TERMINAL_BUNDLE_ID,
                    tty="/dev/ttys099", pid=500, raw_ax_title="claude [#aaaa1111]",
                )
                cur_ax_b = ForegroundWindow(
                    55, "Terminal", "claude [#bbbb2222] claude [#cccccccc]", APPLE_TERMINAL_BUNDLE_ID,
                    tty="/dev/ttys099", pid=500, raw_ax_title="claude [#bbbb2222]",
                )
                self.assertTrue(plat._is_focus_drifted(orig_ax_a, cur_ax_b))

                # 4) Multi-PTY PID tree preserves tty_ambiguous=True through _enrich_window_tmux_target and blocks unscoped $TMUX paste-buffer
                multi_pty_rows = [
                    (800, 1, "Ss", "", ["/Applications/WezTerm.app/Contents/MacOS/wezterm-gui"]),
                    (801, 800, "Ss", "/dev/ttys010", ["-zsh"]),
                    (802, 800, "Ss", "/dev/ttys011", ["-zsh"]),
                ]
                wez_win = ForegroundWindow(66, "WezTerm", "zsh", "com.github.wez.wezterm", pid=800)
                posted_multi = [0]
                with (
                    mock.patch.object(SessionTracker, "_list_darwin_user_ps_rows", return_value=multi_pty_rows),
                    mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                    mock.patch.object(plat, "_invoke_tmux_buffer_delivery", side_effect=AssertionError("must not blind-paste into $TMUX")),
                    mock.patch.object(plat, "_copy_to_clipboard", return_value=True),
                    mock.patch.object(plat, "_post_cmd_v", side_effect=lambda **_kw: (posted_multi.__setitem__(0, posted_multi[0] + 1), (True, "ok", "WezTerm"))[1]),
                ):
                    self.assertEqual(plat._resolve_window_tmux_target(wez_win), ("", ""))
                    enriched_wez = plat._enrich_window_tmux_target(wez_win)
                    self.assertTrue(enriched_wez.tty_ambiguous)
                    self.assertEqual(enriched_wez.tmux_pane, "")
                    with mock.patch.object(plat, "_query_paste_foreground_window", return_value=enriched_wez):
                        out_multi = plat.deliver_text("multi-pty text", seq_id=21, origin_window=enriched_wez)
                self.assertTrue(out_multi.pasted)
                self.assertEqual(posted_multi[0], 1)

                # 4b) Multiple descendant tmux clients (no direct tab_ttys) also propagate tty_ambiguous=True
                multi_client_snap = TmuxServerSnapshot(
                    clients=(
                        TmuxClientInfo(session_id="s1", client_tty="/dev/ttys010", client_pid=811, socket_path="/tmp/bg-tmux"),
                        TmuxClientInfo(session_id="s2", client_tty="/dev/ttys011", client_pid=812, socket_path="/tmp/bg-tmux"),
                    ),
                    panes=snap.panes,
                )
                multi_client_rows = [
                    (800, 1, "Ss", "", ["/Applications/WezTerm.app/Contents/MacOS/wezterm-gui"]),
                    (811, 800, "S+", "", ["tmux", "attach"]),
                    (812, 800, "S+", "", ["tmux", "attach"]),
                ]
                with (
                    mock.patch.object(plat, "_tmux_probe_fn", lambda: multi_client_snap),
                    mock.patch.object(SessionTracker, "_list_darwin_user_ps_rows", return_value=multi_client_rows),
                ):
                    enriched_desc = plat._enrich_window_tmux_target(wez_win)
                self.assertTrue(enriched_desc.tty_ambiguous)
                self.assertEqual(enriched_desc.tmux_pane, "")

                # 5) No-TTY third-party terminal without PTY ambiguity still allows $TMUX fallback
                with mock.patch.object(SessionTracker, "_list_darwin_user_ps_rows", return_value=[]):
                    self.assertEqual(plat._resolve_window_tmux_target(wez_win), ("/tmp/bg-tmux", "%1"))
                    enriched_clean = plat._enrich_window_tmux_target(wez_win)
                    self.assertFalse(enriched_clean.tty_ambiguous)
                    self.assertEqual(enriched_clean.tmux_pane, "%1")

                # 6) Multi-instance iTerm2 A (no TTY) -> single-instance same window tab B (with TTY) + inherited $TMUX title A -> blocked
                orig_iterm_multi_a = ForegroundWindow(
                    66, "iTerm2", "claude [#aaaa1111]", "com.googlecode.iterm2",
                    tty="", pid=500, app_instances=2, tty_ambiguous=True, raw_ax_title="claude [#aaaa1111]",
                )
                cur_iterm_single_b = ForegroundWindow(
                    66, "iTerm2", "claude [#bbbb2222] claude [#aaaa1111]", "com.googlecode.iterm2",
                    tty="/dev/ttys009", pid=500, app_instances=1, raw_ax_title="claude [#bbbb2222]",
                )
                cur_iterm_single_b_tmux = ForegroundWindow(
                    66, "iTerm2", "claude [#bbbb2222] claude [#aaaa1111]", "com.googlecode.iterm2",
                    tty="/dev/ttys009", pid=500, app_instances=1,
                    tmux_socket="/tmp/bg-tmux", tmux_pane="%1", raw_ax_title="claude [#bbbb2222]",
                )
                cur_iterm_single_same_a = ForegroundWindow(
                    66, "iTerm2", "claude [#aaaa1111] claude [#aaaa1111]", "com.googlecode.iterm2",
                    tty="/dev/ttys009", pid=500, app_instances=1, raw_ax_title="claude [#aaaa1111]",
                )
                cur_iterm_single_same_a_tmux = ForegroundWindow(
                    66, "iTerm2", "claude [#aaaa1111] claude [#aaaa1111]", "com.googlecode.iterm2",
                    tty="/dev/ttys009", pid=500, app_instances=1,
                    tmux_socket="/tmp/bg-tmux", tmux_pane="%1", raw_ax_title="claude [#aaaa1111]",
                )
                self.assertTrue(plat._is_focus_drifted(orig_iterm_multi_a, cur_iterm_single_b))
                self.assertTrue(plat._is_focus_drifted(orig_iterm_multi_a, cur_iterm_single_b_tmux))
                self.assertFalse(plat._is_focus_drifted(orig_iterm_multi_a, cur_iterm_single_same_a))
                self.assertFalse(plat._is_focus_drifted(orig_iterm_multi_a, cur_iterm_single_same_a_tmux))
                for idx, cur_drifted in enumerate((cur_iterm_single_b, cur_iterm_single_b_tmux)):
                    with (
                        mock.patch.object(plat, "_query_paste_foreground_window", return_value=cur_drifted),
                        mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                        mock.patch.object(plat, "_invoke_tmux_buffer_delivery", side_effect=AssertionError("must not tmux-paste on drift")),
                        mock.patch.object(plat, "_copy_to_clipboard", return_value=True),
                        mock.patch.object(plat, "_post_cmd_v", side_effect=AssertionError("must not Cmd+V on tab switch")),
                    ):
                        out_iterm_drift = plat.deliver_text("tab b text", seq_id=22 + idx, origin_window=orig_iterm_multi_a)
                    self.assertFalse(out_iterm_drift.pasted)
                    self.assertEqual(out_iterm_drift.reason, "focus_changed")
            finally:
                plat.close()

    def test_ghostty_single_instance_raw_ax_title_conflict_on_origin(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = {"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}
            plat = MacOSPlatform(Config(), env=env, cache_dir=Path(td))
            try:
                # 1) Hotkey async resolution: hint has title="" and raw_ax_title=A, live terminal.name=B -> origin_drifted
                hint_a = ForegroundWindow(
                    101, "Ghostty", "", GHOSTTY_BUNDLE_ID, pid=901,
                    ax_trusted=True, app_instances=1, raw_ax_title="claude [#aaaa1111]",
                )
                live_b = ("surf-b", "claude [#bbbb2222]", "/dev/ttys001", td, 955)
                with mock.patch.object(plat, "_query_ghostty_terminal_ex", return_value=("ok_front", live_b)):
                    res_hotkey = plat.get_foreground_window(hint=hint_a)
                self.assertTrue(res_hotkey.origin_drifted)

                # 2) Lightweight IPC: probe.raw_ax_title=A, live terminal.name=B -> origin_drifted
                probe_a = _FrontmostProbeResult(
                    "Ghostty", GHOSTTY_BUNDLE_ID, "", 901, 101, True, True,
                    app_instances=1, raw_ax_title="claude [#aaaa1111]",
                )
                with (
                    mock.patch.object(plat, "_query_frontmost_probe", return_value=probe_a),
                    mock.patch.object(plat, "_query_ghostty_terminal_ex", return_value=("ok_front", live_b)),
                ):
                    res_lw = plat.capture_lightweight_origin()
                self.assertTrue(res_lw.origin_drifted)

                # 3) Control: single-sided missing token or matching token -> NOT falsely drifted
                live_plain = ("surf-a", "zsh", "/dev/ttys001", td, 955)
                live_same = ("surf-a", "claude [#aaaa1111]", "/dev/ttys001", td, 955)
                with mock.patch.object(plat, "_query_ghostty_terminal_ex", return_value=("ok_front", live_plain)):
                    res_plain = plat.get_foreground_window(hint=hint_a)
                self.assertFalse(res_plain.origin_drifted)
                self.assertEqual(res_plain.surface_id, "surf-a")

                with (
                    mock.patch.object(plat, "_query_frontmost_probe", return_value=probe_a),
                    mock.patch.object(plat, "_query_ghostty_terminal_ex", return_value=("ok_front", live_same)),
                ):
                    res_same = plat.capture_lightweight_origin()
                self.assertFalse(res_same.origin_drifted)
                self.assertEqual(res_same.surface_id, "surf-a")
            finally:
                plat.close()

    def test_a1_session_token_conflict_pure_helpers(self) -> None:
        uid_a = "11111111-2222-3333-4444-555555555555"
        uid_b = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

        # Extraction across [cli:#tok], [cli:tok], [#tok], full UUID, [@host] stripping, and multi-title fallback
        h_pref_hash = _extract_session_hint("Terminal - [claude:#ABCD1234] [@devbox]")
        self.assertIsNotNone(h_pref_hash)
        assert h_pref_hash is not None
        self.assertEqual(h_pref_hash.session_token, "abcd1234")
        self.assertEqual(h_pref_hash.host_tag, "devbox")

        h_pref_colon = _extract_session_hint("Terminal - [codex:ABCD1234]")
        self.assertIsNotNone(h_pref_colon)
        assert h_pref_colon is not None
        self.assertEqual(h_pref_colon.session_token, "abcd1234")

        h_hash = _extract_session_hint("agy · repo [#abcd1234] [@prod]")
        self.assertIsNotNone(h_hash)
        assert h_hash is not None
        self.assertEqual(h_hash.session_token, "abcd1234")

        h_uuid = _extract_session_hint(None, "", "shell", f"codex · {uid_a} [@gpu]")
        self.assertIsNotNone(h_uuid)
        assert h_uuid is not None
        self.assertEqual(h_uuid.session_token, uid_a)
        self.assertIsNone(_extract_session_hint(None, "", "zsh", "plain [@devbox]"))

        # Matching tokens across syntax/case/host-tag differences -> False (no conflict)
        self.assertFalse(_has_conflicting_session_token("[claude:#ABCD1234] [@devbox]", "claude [#abcd1234]"))
        self.assertFalse(_has_conflicting_session_token(f"codex {uid_a}", f"codex {uid_a.upper()} [@devbox]"))

        # Conflicting tokens -> True
        self.assertTrue(_has_conflicting_session_token("claude [#aaaa1111]", "claude [#bbbb2222]"))
        self.assertTrue(_has_conflicting_session_token("[claude:#aaaa1111] [@devbox]", "[codex:bbbb2222] [@devbox]"))
        self.assertTrue(_has_conflicting_session_token(f"codex {uid_a}", f"codex {uid_b}"))
        self.assertTrue(
            _has_conflicting_session_token(("shell", "claude [#aaaa1111]"), ("zsh", "claude [#bbbb2222]"))
        )

        # Single-sided missing token or both missing -> always False
        self.assertFalse(_has_conflicting_session_token("claude [#aaaa1111]", "zsh"))
        self.assertFalse(_has_conflicting_session_token("zsh", "claude [#bbbb2222]"))
        self.assertFalse(_has_conflicting_session_token(("shell", ""), ("zsh", "claude [#bbbb2222]")))
        self.assertFalse(_has_conflicting_session_token(("claude [#aaaa1111]", ""), ("", None)))
        self.assertFalse(_has_conflicting_session_token("", ""))

    def test_a1_gap1_terminal_and_iterm2_frontmost_verification_when_instances_unknown(self) -> None:
        self.assertIn("frontmost", _TERMINAL_QUERY_SCRIPT)
        self.assertIn("not_frontmost", _TERMINAL_QUERY_SCRIPT)
        self.assertIn("frontmost", _ITERM2_QUERY_SCRIPT)
        self.assertIn("not_frontmost", _ITERM2_QUERY_SCRIPT)

        with tempfile.TemporaryDirectory() as td:
            env = {"HOME": td, "TMUX": "/tmp/env-tmux,123,0", "AGENT_VOICE_INPUT_SWIFTC": "none"}
            plat = MacOSPlatform(Config(), env=env, cache_dir=Path(td))
            try:
                cases = (
                    ("Terminal", APPLE_TERMINAL_BUNDLE_ID, "at1", plat._query_apple_terminal_ex),
                    ("iTerm2", "com.googlecode.iterm2", "it1", plat._query_iterm2_terminal_ex),
                )
                for proc, bid, tag, query_ex in cases:
                    with mock.patch("agent_voice_input.platform_macos._can_automate_bundle_without_prompt", return_value=True):
                        # 1) app_instances == 0 + isFront="0" (6-field) AND "not_frontmost" (0 windows):
                        #    discard tty/wid/title, set tty_ambiguous=True & origin_drifted=True,
                        #    and skip _append_tmux_pane_title & _enrich_window_tmux_target!
                        for raw_out in (
                            _APPLE_SEP.join([tag, "77", "/dev/ttys001", "p1-win", "p1-tab", "0"]) + "\n",
                            "not_frontmost\n",
                        ):
                            hint_unk = ForegroundWindow(0, proc, "p2-title", bid, pid=801, ax_trusted=None, app_instances=0, raw_ax_title="p2-title")
                            with (
                                mock.patch.object(plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, raw_out, "")),
                                mock.patch.object(plat, "_append_tmux_pane_title", side_effect=AssertionError("must skip _append_tmux_pane_title")),
                                mock.patch.object(plat, "_enrich_window_tmux_target", side_effect=AssertionError("must skip _enrich_window_tmux_target")),
                            ):
                                fg_rej = plat.get_foreground_window(hint=hint_unk)
                                v_ex, _ = query_ex()
                            self.assertEqual(v_ex, "not_frontmost")
                            self.assertTrue(fg_rej.tty_ambiguous)
                            self.assertTrue(fg_rej.origin_drifted)
                            self.assertEqual(fg_rej.tty, "")
                            self.assertEqual(fg_rej.hwnd, 0)
                            self.assertEqual(fg_rej.title, "p2-title")

                        # 2) Contrast: app_instances == 0 + isFront="1" -> ok_frontmost, allowed normally
                        ok_out = _APPLE_SEP.join([tag, "77", "/dev/ttys002", "work", "claude", "1"]) + "\n"
                        hint_ok0 = ForegroundWindow(0, proc, "work", bid, pid=801, ax_trusted=None, app_instances=0, raw_ax_title="work")
                        with (
                            mock.patch.object(plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, ok_out, "")),
                            mock.patch.object(plat, "_append_tmux_pane_title", side_effect=lambda title, *a, **kw: title),
                            mock.patch.object(plat, "_enrich_window_tmux_target", side_effect=lambda w, **kw: w),
                        ):
                            fg_ok0 = plat.get_foreground_window(hint=hint_ok0)
                            v_ok, info_ok = query_ex()
                        self.assertEqual(v_ok, "ok_frontmost")
                        self.assertIsNotNone(info_ok)
                        self.assertFalse(fg_ok0.origin_drifted)
                        self.assertFalse(fg_ok0.tty_ambiguous)
                        self.assertEqual(fg_ok0.tty, "/dev/ttys002")
                        self.assertEqual(fg_ok0.hwnd, 77)

                        # 3) Contrast: legacy 5-field response (no 6th field) -> ok_unknown, allowed normally
                        legacy_out = _APPLE_SEP.join([tag, "78", "/dev/ttys003", "work", "tab"]) + "\n"
                        with (
                            mock.patch.object(plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, legacy_out, "")),
                            mock.patch.object(plat, "_append_tmux_pane_title", side_effect=lambda title, *a, **kw: title),
                            mock.patch.object(plat, "_enrich_window_tmux_target", side_effect=lambda w, **kw: w),
                        ):
                            fg_leg = plat.get_foreground_window(hint=hint_ok0)
                            v_leg, info_leg = query_ex()
                        self.assertEqual(v_leg, "ok_unknown")
                        self.assertIsNotNone(info_leg)
                        self.assertFalse(fg_leg.origin_drifted)
                        self.assertEqual(fg_leg.tty, "/dev/ttys003")

                        # 4) Contrast: app_instances == 1 + isFront="0" -> kept pass-through (zero regression)
                        single_nf_out = _APPLE_SEP.join([tag, "79", "/dev/ttys004", "work", "tab", "0"]) + "\n"
                        hint_single = ForegroundWindow(79, proc, "work", bid, pid=801, ax_trusted=True, app_instances=1, raw_ax_title="work")
                        with (
                            mock.patch.object(plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, single_nf_out, "")),
                            mock.patch.object(plat, "_append_tmux_pane_title", side_effect=lambda title, *a, **kw: title),
                            mock.patch.object(plat, "_enrich_window_tmux_target", side_effect=lambda w, **kw: w),
                        ):
                            fg_single = plat.get_foreground_window(hint=hint_single)
                        self.assertFalse(fg_single.origin_drifted)
                        self.assertFalse(fg_single.tty_ambiguous)
                        self.assertEqual(fg_single.tty, "/dev/ttys004")
            finally:
                plat.close()

    def test_a1_gap2_append_tmux_pane_title_scoped_by_client_tty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = {
                "HOME": td,
                "TMUX": "/tmp/env-tmux,123,0",
                "TMUX_PANE": "%99",
                "AGENT_VOICE_INPUT_SWIFTC": "none",
            }
            plat = MacOSPlatform(Config(), env=env, cache_dir=Path(td))
            try:
                # 1) Terminal.app & iTerm2 with known tab TTY pass client_tty -> single list-clients call stripping TMUX_PANE
                for proc, bid, tag, tty in (
                    ("Terminal", APPLE_TERMINAL_BUNDLE_ID, "at1", "/dev/ttys011"),
                    ("iTerm2", "com.googlecode.iterm2", "it1", "/dev/ttys022"),
                ):
                    seen_cmds: list[list[str]] = []
                    seen_envs: list[dict[str, str]] = []
                    osa_out = _APPLE_SEP.join([tag, "55", tty, "outer-win", "", "1"]) + "\n"

                    def _fake_tmux_match(cmd, *, env=None, **kw):
                        del kw
                        seen_cmds.append(list(cmd))
                        seen_envs.append(dict(env or {}))
                        return subprocess.CompletedProcess(
                            cmd,
                            0,
                            f"/dev/ttys999{_TMUX_FIELD_SEP}other [#ffff0000]\n{tty}{_TMUX_FIELD_SEP}claude [#aaaa1111]\n",
                            "",
                        )

                    hint = ForegroundWindow(55, proc, "outer-win", bid, pid=600, ax_trusted=True, app_instances=1, raw_ax_title="outer-win")
                    with (
                        mock.patch("agent_voice_input.platform_macos._can_automate_bundle_without_prompt", return_value=True),
                        mock.patch.object(plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, osa_out, "")),
                        mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                        mock.patch("agent_voice_input.platform_macos.subprocess.run", side_effect=_fake_tmux_match),
                        mock.patch.object(plat, "_enrich_window_tmux_target", side_effect=lambda w, **kw: w),
                    ):
                        fg = plat.get_foreground_window(hint=hint)
                    self.assertEqual(len(seen_cmds), 1)
                    self.assertEqual(
                        seen_cmds[0],
                        ["/usr/bin/tmux", "list-clients", "-F", f"#{{client_tty}}{_TMUX_FIELD_SEP}#{{pane_title}}"],
                    )
                    self.assertNotIn("TMUX_PANE", seen_envs[0])
                    self.assertEqual(fg.title, "outer-win claude [#aaaa1111]")
                    self.assertEqual(fg.raw_ax_title, "outer-win")

                # 2) 0 matches (plain non-tmux tab) -> title unchanged (no background $TMUX pollution!)
                with (
                    mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                    mock.patch(
                        "agent_voice_input.platform_macos.subprocess.run",
                        return_value=subprocess.CompletedProcess(
                            ["tmux"], 0, f"/dev/ttys001{_TMUX_FIELD_SEP}claude [#cccccccc]\n", ""
                        ),
                    ),
                ):
                    out_zero = plat._append_tmux_pane_title("zsh", "Terminal", APPLE_TERMINAL_BUNDLE_ID, client_tty="/dev/ttys099")
                self.assertEqual(out_zero, "zsh")

                # 3) Duplicate multiple matches for same client_tty -> title unchanged (fail-closed)
                with (
                    mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                    mock.patch(
                        "agent_voice_input.platform_macos.subprocess.run",
                        return_value=subprocess.CompletedProcess(
                            ["tmux"],
                            0,
                            f"/dev/ttys011{_TMUX_FIELD_SEP}claude [#aaaa1111]\n/dev/ttys011{_TMUX_FIELD_SEP}claude [#bbbb2222]\n",
                            "",
                        ),
                    ),
                ):
                    out_dup = plat._append_tmux_pane_title("zsh", "Terminal", APPLE_TERMINAL_BUNDLE_ID, client_tty="/dev/ttys011")
                self.assertEqual(out_dup, "zsh")

                # 4) Timeout / error on list-clients -> title unchanged
                with (
                    mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                    mock.patch(
                        "agent_voice_input.platform_macos.subprocess.run",
                        side_effect=subprocess.TimeoutExpired(["tmux"], 1.0),
                    ),
                ):
                    out_to = plat._append_tmux_pane_title("zsh", "Terminal", APPLE_TERMINAL_BUNDLE_ID, client_tty="/dev/ttys011")
                self.assertEqual(out_to, "zsh")

                # 5) Empty / unknown client_tty -> keeps display-message fallback (e.g. WezTerm / Kitty)
                fb_cmds: list[list[str]] = []

                def _fake_display_msg(cmd, **kw):
                    del kw
                    fb_cmds.append(list(cmd))
                    return subprocess.CompletedProcess(cmd, 0, "codex [#dddd4444]\n", "")

                with (
                    mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                    mock.patch("agent_voice_input.platform_macos.subprocess.run", side_effect=_fake_display_msg),
                ):
                    out_fb = plat._append_tmux_pane_title("wezterm", "WezTerm", "com.github.wez.wezterm", client_tty="")
                self.assertEqual(fb_cmds, [["/usr/bin/tmux", "display-message", "-p", "#{pane_title}"]])
                self.assertEqual(out_fb, "wezterm codex [#dddd4444]")
            finally:
                plat.close()

    def test_a1_gap3_ghostty_deliver_text_same_surface_session_token_guard(self) -> None:
        from agent_voice_input.cancel import CancelToken

        with tempfile.TemporaryDirectory() as td:
            env = {"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}
            plat = MacOSPlatform(Config(), env=env, cache_dir=Path(td))
            try:
                orig_token = ForegroundWindow(
                    101, "Ghostty", "claude [#AAAA1111]", GHOSTTY_BUNDLE_ID,
                    surface_id="surf-1", tty="/dev/ttys001", pid=500, app_instances=1,
                    raw_ax_title="claude [#AAAA1111]",
                )
                orig_ax_only = ForegroundWindow(
                    101, "Ghostty", "shell", GHOSTTY_BUNDLE_ID,
                    surface_id="surf-1", tty="/dev/ttys001", pid=500, app_instances=1,
                    raw_ax_title="codex [codex:#AAbb1122] [@devbox]",
                )
                orig_plain = ForegroundWindow(
                    101, "Ghostty", "zsh", GHOSTTY_BUNDLE_ID,
                    surface_id="surf-1", tty="/dev/ttys001", pid=500, app_instances=1,
                )

                # 1) Tagged origin (title or raw_ax_title) -> ZERO _query_ghostty_terminal_ex calls,
                #    ONLY 1 osascript call with lowercase expected_token passed as argv[1]
                for orig_case, expected_tok in (
                    (orig_token, "aaaa1111"),
                    (orig_ax_only, "aabb1122"),
                ):
                    with (
                        mock.patch.object(
                            plat, "_query_ghostty_terminal_ex",
                            side_effect=AssertionError("must NOT pre-query Ghostty separately"),
                        ),
                        mock.patch.object(
                            plat, "_run_osascript",
                            return_value=subprocess.CompletedProcess(["osascript"], 0, "ok\n", ""),
                        ) as m_in_same,
                    ):
                        out_same = plat.deliver_text("same session", seq_id=1, origin_window=orig_case)
                    self.assertTrue(out_same.pasted)
                    self.assertEqual(out_same.reason, "ok")
                    m_in_same.assert_called_once()
                    self.assertEqual(
                        m_in_same.call_args.args[0],
                        ["-e", _GHOSTTY_INPUT_SCRIPT, "--", "surf-1", expected_tok],
                    )
                    self.assertEqual(m_in_same.call_args.kwargs["language"], "JavaScript")
                    self.assertEqual(m_in_same.call_args.kwargs["input_text"], "same session")
                    self.assertNotIn("same session", m_in_same.call_args.args[0])

                # 2) Single JXA reports session_conflict (preserved as session_conflict) or focus_changed ->
                #    falls back to clipboard with fg_process='Ghostty' in 1 osascript call
                for orig_case, expected_tok, jxa_verdict, expected_reason in (
                    (orig_token, "aaaa1111", "session_conflict\n", "session_conflict"),
                    (orig_ax_only, "aabb1122", "session_conflict\n", "session_conflict"),
                    (orig_token, "aaaa1111", "focus_changed\n", "focus_changed"),
                ):
                    copied: list[str] = []
                    with (
                        mock.patch.object(
                            plat, "_query_ghostty_terminal_ex",
                            side_effect=AssertionError("must NOT pre-query Ghostty separately"),
                        ),
                        mock.patch.object(
                            plat, "_run_osascript",
                            return_value=subprocess.CompletedProcess(["osascript"], 0, jxa_verdict, ""),
                        ) as m_in_diff,
                        mock.patch.object(plat, "_copy_to_clipboard", side_effect=lambda t: (copied.append(t), True)[1]),
                        mock.patch.object(plat, "beep"),
                    ):
                        out_diff = plat.deliver_text("for session A", seq_id=2, origin_window=orig_case)
                    self.assertFalse(out_diff.pasted)
                    self.assertTrue(out_diff.clipboard)
                    self.assertEqual(out_diff.reason, expected_reason)
                    self.assertEqual(out_diff.fg_process, "Ghostty")
                    self.assertEqual(copied, ["for session A"])
                    m_in_diff.assert_called_once()
                    self.assertEqual(
                        m_in_diff.call_args.args[0],
                        ["-e", _GHOSTTY_INPUT_SCRIPT, "--", "surf-1", expected_tok],
                    )

                # 3) Atomic JXA reports not_frontmost -> resolves real frontmost process (e.g. Safari)
                #    and falls back to clipboard
                copied_nf: list[str] = []
                with (
                    mock.patch.object(
                        plat, "_query_ghostty_terminal_ex",
                        side_effect=AssertionError("must NOT pre-query Ghostty separately"),
                    ),
                    mock.patch.object(
                        plat, "_run_osascript",
                        return_value=subprocess.CompletedProcess(["osascript"], 0, "not_frontmost\n", ""),
                    ) as m_in_nf,
                    mock.patch.object(
                        plat, "_query_frontmost_process_and_title",
                        return_value=("Safari", "com.apple.Safari", "Apple", 400),
                    ) as m_front,
                    mock.patch.object(plat, "_copy_to_clipboard", side_effect=lambda t: (copied_nf.append(t), True)[1]),
                    mock.patch.object(plat, "beep"),
                ):
                    out_nf = plat.deliver_text("drifted", seq_id=4, origin_window=orig_token)
                self.assertFalse(out_nf.pasted)
                self.assertTrue(out_nf.clipboard)
                self.assertEqual(out_nf.reason, "focus_changed")
                self.assertEqual(out_nf.fg_process, "Safari")
                self.assertEqual(copied_nf, ["drifted"])
                m_in_nf.assert_called_once()
                m_front.assert_called_once()

                # 4) origin_window without token -> ZERO calls to _query_ghostty_terminal_ex,
                #    single osascript call WITHOUT argv[1]
                with (
                    mock.patch.object(
                        plat, "_query_ghostty_terminal_ex",
                        side_effect=AssertionError("must NOT pre-query when origin has no token"),
                    ),
                    mock.patch.object(
                        plat, "_run_osascript",
                        return_value=subprocess.CompletedProcess(["osascript"], 0, "ok\n", ""),
                    ) as m_in_plain,
                ):
                    out_plain = plat.deliver_text("plain shell", seq_id=5, origin_window=orig_plain)
                self.assertTrue(out_plain.pasted)
                m_in_plain.assert_called_once()
                self.assertEqual(
                    m_in_plain.call_args.args[0],
                    ["-e", _GHOSTTY_INPUT_SCRIPT, "--", "surf-1"],
                )

                # 5) Pre-commit cancellation (via CancelToken) -> returns cancelled, zero osascript/clipboard calls
                tok = CancelToken()
                self.assertTrue(tok.cancel("user_cancelled"))
                with (
                    mock.patch.object(plat, "_run_osascript", side_effect=AssertionError("must not paste when cancelled")),
                    mock.patch.object(plat, "_copy_to_clipboard", side_effect=AssertionError("must not copy when cancelled")),
                ):
                    out_cancel = plat.deliver_text(
                        "cancelled pre-check",
                        seq_id=6,
                        origin_window=orig_token,
                        is_cancelled=tok.is_cancelled,
                        before_commit=tok.try_commit,
                    )
                self.assertFalse(out_cancel.pasted)
                self.assertFalse(out_cancel.clipboard)
                self.assertEqual(out_cancel.reason, "cancelled")

                # 5b) Cancellation racing at before_commit boundary -> returns cancelled without osascript
                tok_commit = CancelToken()

                def _cancel_on_commit() -> bool:
                    self.assertTrue(tok_commit.cancel("user_cancelled"))
                    return tok_commit.try_commit()

                with (
                    mock.patch.object(plat, "_run_osascript", side_effect=AssertionError("must not paste when cancelled")),
                    mock.patch.object(plat, "_copy_to_clipboard", side_effect=AssertionError("must not copy when cancelled")),
                ):
                    out_cancel_commit = plat.deliver_text(
                        "cancelled at commit",
                        seq_id=61,
                        origin_window=orig_token,
                        is_cancelled=tok_commit.is_cancelled,
                        before_commit=_cancel_on_commit,
                    )
                self.assertFalse(out_cancel_commit.pasted)
                self.assertFalse(out_cancel_commit.clipboard)
                self.assertEqual(out_cancel_commit.reason, "cancelled")

                # 6) Permission denied (-1743) -> single osascript attempt, falls back to clipboard
                copied_err: list[str] = []
                with (
                    mock.patch.object(
                        plat, "_query_ghostty_terminal_ex",
                        side_effect=AssertionError("must NOT pre-query Ghostty separately"),
                    ),
                    mock.patch.object(
                        plat, "_run_osascript",
                        return_value=subprocess.CompletedProcess(
                            ["osascript"], 1, "", "execution error: Not authorized to send Apple events to Ghostty. (-1743)"
                        ),
                    ) as m_in_denied,
                    mock.patch.object(plat, "_copy_to_clipboard", side_effect=lambda t: (copied_err.append(t), True)[1]),
                    mock.patch.object(plat, "beep"),
                ):
                    out_denied = plat.deliver_text("denied fallback", seq_id=7, origin_window=orig_token)
                self.assertFalse(out_denied.pasted)
                self.assertTrue(out_denied.clipboard)
                self.assertIn("automation_denied", out_denied.reason)
                self.assertEqual(copied_err, ["denied fallback"])
                m_in_denied.assert_called_once()
            finally:
                plat.close()

    def test_a1_origin_resolution_fixed_outer_title_with_tmux_tag_roundtrip(self) -> None:
        """Terminal.app & iTerm2 fixed untagged outer title + active tagged tmux pane must not false-drift."""
        from dataclasses import replace

        with tempfile.TemporaryDirectory() as td:
            env = {
                "HOME": td,
                "TMUX": "/tmp/env-tmux,123,0",
                "TMUX_PANE": "%99",
                "AGENT_VOICE_INPUT_SWIFTC": "none",
            }
            for proc, bid, tag, active_tty in (
                ("Terminal", APPLE_TERMINAL_BUNDLE_ID, "at1", "/dev/ttys011"),
                ("iTerm2", "com.googlecode.iterm2", "it1", "/dev/ttys022"),
            ):
                snap = TmuxServerSnapshot(
                    clients=(
                        TmuxClientInfo(
                            session_id="s1",
                            window_id="@1",
                            pane_id="%1",
                            activity=200.0,
                            client_tty=active_tty,
                            client_pid=701,
                            focused=True,
                            socket_path="/tmp/env-tmux",
                        ),
                        TmuxClientInfo(
                            session_id="s2",
                            window_id="@2",
                            pane_id="%2",
                            activity=150.0,
                            client_tty="/dev/ttys099",
                            client_pid=702,
                            focused=False,
                            socket_path="/tmp/env-tmux",
                        ),
                    ),
                    panes=(
                        TmuxPaneInfo(
                            pane_id="%1",
                            session_id="s1",
                            window_id="@1",
                            window_active=True,
                            pane_active=True,
                            pane_pid=711,
                            pane_tty="/dev/ttys101",
                            socket_path="/tmp/env-tmux",
                            current_path=td,
                            pane_title="claude [#aaaa1111]",
                        ),
                        TmuxPaneInfo(
                            pane_id="%2",
                            session_id="s2",
                            window_id="@2",
                            window_active=True,
                            pane_active=True,
                            pane_pid=712,
                            pane_tty="/dev/ttys102",
                            socket_path="/tmp/env-tmux",
                            current_path=td,
                            pane_title="zsh",
                        ),
                    ),
                )
                plat = MacOSPlatform(Config(), env=env, cache_dir=Path(td), tmux_probe_fn=lambda s=snap: s)
                try:
                    osa_out = _APPLE_SEP.join([tag, "55", active_tty, "outer-win", "", "1"]) + "\n"
                    list_clients_out = (
                        f"/dev/ttys099{_TMUX_FIELD_SEP}zsh\n"
                        f"{active_tty}{_TMUX_FIELD_SEP}claude [#aaaa1111]\n"
                    )
                    probe_outer = _FrontmostProbeResult(
                        process=proc,
                        bundle_id=bid,
                        title="outer-win",
                        pid=600,
                        hwnd=55,
                        from_shim=True,
                        ax_trusted=True,
                        app_instances=1,
                        raw_ax_title="outer-win",
                    )
                    orig = ForegroundWindow(
                        hwnd=55,
                        process=proc,
                        title="outer-win",
                        bundle_id=bid,
                        pid=600,
                        ax_trusted=True,
                        app_instances=1,
                        raw_ax_title="outer-win",
                    )
                    delivered_tmux: list[tuple[str, str]] = []

                    def _fake_tmux_deliver(prefix, text, *, target_pane="", **kw):
                        del prefix, kw
                        delivered_tmux.append((target_pane, text))
                        return TmuxBufferDeliveryResult("ok")

                    with (
                        mock.patch("agent_voice_input.platform_macos._can_automate_bundle_without_prompt", return_value=True),
                        mock.patch.object(plat, "_query_frontmost_probe", return_value=probe_outer),
                        mock.patch.object(plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, osa_out, "")),
                        mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                        mock.patch(
                            "agent_voice_input.platform_macos.subprocess.run",
                            return_value=subprocess.CompletedProcess(["tmux"], 0, list_clients_out, ""),
                        ),
                        mock.patch.object(plat, "_invoke_tmux_buffer_delivery", side_effect=_fake_tmux_deliver),
                    ):
                        resolved = plat._get_foreground_window_scoped(hint=orig)
                        self.assertEqual(resolved.title, "outer-win claude [#aaaa1111]")
                        self.assertEqual(resolved.raw_ax_title, "outer-win")
                        self.assertEqual(resolved.tty, active_tty)
                        self.assertEqual(resolved.tmux_pane, "%1")
                        self.assertTrue(resolved.tmux_title_appended)
                        self.assertFalse(resolved.tty_ambiguous)
                        self.assertFalse(resolved.origin_drifted)

                        # Positive: fixed outer title + verified tmux pane tag -> NOT conflicted
                        self.assertFalse(plat.origin_resolution_conflicted(orig, resolved))

                        # Positive with Terminal.app dimension suffix (e.g. "outer-win — 80×24")
                        orig_dim = replace(orig, title="outer-win — 80×24", raw_ax_title="outer-win — 80×24")
                        resolved_dim = replace(
                            resolved,
                            title="outer-win — 120×40 claude [#aaaa1111]",
                            raw_ax_title="outer-win — 80×24",
                        )
                        self.assertFalse(plat.origin_resolution_conflicted(orig_dim, resolved_dim))

                        # End-to-end delivery through deliver_text succeeds via tmux (never false focus_changed)
                        out = plat.deliver_text("hello fixed outer", seq_id=1, origin_window=resolved)
                        self.assertTrue(out.pasted)
                        self.assertFalse(out.clipboard)
                        self.assertEqual(out.reason, "tmux")
                        self.assertEqual(out.fg_process, proc)
                        self.assertEqual(delivered_tmux, [("%1", "hello fixed outer")])

                    # Negative controls: MUST still conflict
                    # 1) Outer raw_ax_title switched to another tagged session
                    self.assertTrue(
                        plat.origin_resolution_conflicted(
                            orig, replace(resolved, raw_ax_title="claude [#bbbb2222]")
                        )
                    )
                    # 2) Outer raw_ax_title switched to a different untagged window title
                    self.assertTrue(
                        plat.origin_resolution_conflicted(
                            orig, replace(resolved, raw_ax_title="other-win")
                        )
                    )
                    # 3) orig itself carried a different explicit token [#bbbb2222]
                    self.assertTrue(
                        plat.origin_resolution_conflicted(
                            replace(orig, title="outer-win claude [#bbbb2222]", raw_ax_title="outer-win claude [#bbbb2222]"),
                            resolved,
                        )
                    )
                    self.assertTrue(
                        plat.origin_resolution_conflicted(
                            replace(orig, raw_ax_title="claude [#bbbb2222]"),
                            resolved,
                        )
                    )
                    # 4) Missing tmux_pane, ambiguous TTY, or non-appended flag -> fail-closed
                    self.assertTrue(
                        plat.origin_resolution_conflicted(orig, replace(resolved, tmux_pane=""))
                    )
                    self.assertTrue(
                        plat.origin_resolution_conflicted(orig, replace(resolved, tty_ambiguous=True))
                    )
                    self.assertTrue(
                        plat.origin_resolution_conflicted(orig, replace(resolved, tmux_title_appended=False))
                    )
                finally:
                    plat.close()

    def test_a1_r2_terminal_hint_tab_switch_conflicts_and_falls_back_clipboard(self) -> None:
        """Real Terminal.app hint chain: switching to Tab 2 (same hwnd) must conflict and never tmux-deliver to %2."""
        from agent_voice_input.daemon_pipeline import _OriginWindowProbe

        with tempfile.TemporaryDirectory() as td:
            tab2_tty = "/dev/ttys022"
            snap = TmuxServerSnapshot(
                clients=(
                    TmuxClientInfo(
                        session_id="s2",
                        window_id="@2",
                        pane_id="%2",
                        activity=200.0,
                        client_tty=tab2_tty,
                        client_pid=702,
                        focused=True,
                        socket_path="/tmp/env-tmux",
                    ),
                ),
                panes=(
                    TmuxPaneInfo(
                        pane_id="%2",
                        session_id="s2",
                        window_id="@2",
                        window_active=True,
                        pane_active=True,
                        pane_pid=712,
                        pane_tty="/dev/ttys102",
                        socket_path="/tmp/env-tmux",
                        current_path=td,
                        pane_title="claude [#aaaa1111]",
                    ),
                ),
            )
            hint = ForegroundWindow(
                hwnd=55,
                process="Terminal",
                title="my-work",
                bundle_id=APPLE_TERMINAL_BUNDLE_ID,
                pid=600,
                ax_trusted=True,
                app_instances=1,
                raw_ax_title="my-work",
            )
            cases = [
                # (name, inherit_tmux, tab2_wname, expect_appended)
                ("no_tmux_other_project_tagged", False, "other-project claude [#aaaa1111]", False),
                ("tmux_other_project_tagged_pre_append", True, "other-project claude [#aaaa1111]", False),
                ("tmux_other_project_untagged_then_appended", True, "other-project", False),
                ("no_tmux_same_prefix_tagged", False, "my-work claude [#aaaa1111]", False),
                ("tmux_same_prefix_already_tagged", True, "my-work claude [#aaaa1111]", False),
            ]
            for idx, (label, inherit_tmux, tab2_wname, expect_appended) in enumerate(cases, start=1):
                with self.subTest(case=label):
                    env: dict[str, str] = {"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}
                    if inherit_tmux:
                        env["TMUX"] = "/tmp/env-tmux,123,0"
                        env["TMUX_PANE"] = "%99"
                    plat = MacOSPlatform(Config(), env=env, cache_dir=Path(td), tmux_probe_fn=lambda s=snap: s)
                    try:
                        osa_out = _APPLE_SEP.join(["at1", "55", tab2_tty, tab2_wname, "", "1"]) + "\n"
                        list_clients_out = f"{tab2_tty}{_TMUX_FIELD_SEP}claude [#aaaa1111]\n"
                        delivered_tmux: list[tuple[str, str]] = []
                        copied: list[str] = []

                        def _fake_tmux_deliver(prefix, text, *, target_pane="", **kw):
                            del prefix, kw
                            delivered_tmux.append((target_pane, text))
                            return TmuxBufferDeliveryResult("ok")

                        with (
                            mock.patch(
                                "agent_voice_input.platform_macos._can_automate_bundle_without_prompt",
                                return_value=True,
                            ),
                            mock.patch.object(plat, "_which", return_value="/usr/bin/osascript"),
                            mock.patch.object(
                                plat,
                                "_run_osascript",
                                return_value=subprocess.CompletedProcess(["osascript"], 0, osa_out, ""),
                            ),
                            mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                            mock.patch(
                                "agent_voice_input.platform_macos.subprocess.run",
                                return_value=subprocess.CompletedProcess(["tmux"], 0, list_clients_out, ""),
                            ),
                            mock.patch.object(plat, "_invoke_tmux_buffer_delivery", side_effect=_fake_tmux_deliver),
                            mock.patch.object(
                                plat, "_copy_to_clipboard", side_effect=lambda txt, **kw: (copied.append(txt), True)[1]
                            ),
                            mock.patch.object(
                                plat, "_post_cmd_v", side_effect=AssertionError("must not Cmd+V on tab switch")
                            ),
                        ):
                            resolved = plat.get_foreground_window(hint=hint)
                            # Real hint chain passes raw_ax_title through unchanged (never manually mutated!)
                            self.assertEqual(resolved.raw_ax_title, "my-work")
                            self.assertEqual(resolved.hwnd, 55)
                            self.assertEqual(resolved.tmux_pane, "%2")
                            self.assertEqual(resolved.tmux_title_appended, expect_appended)
                            self.assertTrue(plat.origin_resolution_conflicted(hint, resolved))

                            # Full async _OriginWindowProbe -> deliver_text pipeline must drift and fall back to clipboard.
                            probe = _OriginWindowProbe(plat, hint, seq_id=idx)
                            checked = probe.resolve(2.0)
                            self.assertTrue(checked.origin_drifted)
                            out = plat.deliver_text(f"payload-{idx}", seq_id=idx, origin_window=checked)
                            self.assertFalse(out.pasted)
                            self.assertTrue(out.clipboard)
                            self.assertEqual(out.reason, "focus_changed")
                            self.assertEqual(delivered_tmux, [])
                            self.assertEqual(copied, [f"payload-{idx}"])
                    finally:
                        plat.close()

    def test_a1_r3_terminal_and_iterm2_outer_title_drift_disables_tmux_title_appended(self) -> None:
        """A1 R3: live outer title (t_wname / it_wname) must equal hint.title to set tmux_title_appended."""
        from agent_voice_input.daemon_pipeline import _OriginWindowProbe

        with tempfile.TemporaryDirectory() as td:
            active_tty = "/dev/ttys022"
            snap = TmuxServerSnapshot(
                clients=(
                    TmuxClientInfo(
                        session_id="s2",
                        window_id="@2",
                        pane_id="%2",
                        activity=200.0,
                        client_tty=active_tty,
                        client_pid=702,
                        focused=True,
                        socket_path="/tmp/env-tmux",
                    ),
                ),
                panes=(
                    TmuxPaneInfo(
                        pane_id="%2",
                        session_id="s2",
                        window_id="@2",
                        window_active=True,
                        pane_active=True,
                        pane_pid=712,
                        pane_tty="/dev/ttys102",
                        socket_path="/tmp/env-tmux",
                        current_path=td,
                        pane_title="claude [#aaaa1111]",
                    ),
                ),
            )
            env = {
                "HOME": td,
                "AGENT_VOICE_INPUT_SWIFTC": "none",
                "TMUX": "/tmp/env-tmux,123,0",
                "TMUX_PANE": "%99",
            }
            list_clients_out = f"{active_tty}{_TMUX_FIELD_SEP}claude [#aaaa1111]\n"

            # Negative cases: live outer title drifted or missing -> tmux_title_appended=False, conflict -> clipboard
            drift_cases = [
                ("terminal_suffix_drift", "at1", "Terminal", APPLE_TERMINAL_BUNDLE_ID, "my-work — staging"),
                ("iterm2_prefix_drift", "it1", "iTerm2", ITERM2_BUNDLE_ID, "staging — my-work"),
                ("iterm2_empty_live_wname", "it1", "iTerm2", ITERM2_BUNDLE_ID, ""),
            ]
            for idx, (label, tag, proc, bid, live_wname) in enumerate(drift_cases, start=1):
                with self.subTest(case=label):
                    hint = ForegroundWindow(
                        hwnd=55,
                        process=proc,
                        title="my-work",
                        bundle_id=bid,
                        pid=600,
                        ax_trusted=True,
                        app_instances=1,
                        raw_ax_title="my-work",
                    )
                    plat = MacOSPlatform(Config(), env=env, cache_dir=Path(td), tmux_probe_fn=lambda s=snap: s)
                    try:
                        osa_out = _APPLE_SEP.join([tag, "55", active_tty, live_wname, "", "1"]) + "\n"
                        delivered_tmux: list[tuple[str, str]] = []
                        copied: list[str] = []

                        def _fake_tmux_deliver(prefix, text, *, target_pane="", **kw):
                            del prefix, kw
                            delivered_tmux.append((target_pane, text))
                            return TmuxBufferDeliveryResult("ok")

                        with (
                            mock.patch(
                                "agent_voice_input.platform_macos._can_automate_bundle_without_prompt",
                                return_value=True,
                            ),
                            mock.patch.object(plat, "_which", return_value="/usr/bin/osascript"),
                            mock.patch.object(
                                plat,
                                "_run_osascript",
                                return_value=subprocess.CompletedProcess(["osascript"], 0, osa_out, ""),
                            ),
                            mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                            mock.patch(
                                "agent_voice_input.platform_macos.subprocess.run",
                                return_value=subprocess.CompletedProcess(["tmux"], 0, list_clients_out, ""),
                            ),
                            mock.patch.object(plat, "_invoke_tmux_buffer_delivery", side_effect=_fake_tmux_deliver),
                            mock.patch.object(
                                plat, "_copy_to_clipboard", side_effect=lambda txt, **kw: (copied.append(txt), True)[1]
                            ),
                            mock.patch.object(
                                plat, "_post_cmd_v", side_effect=AssertionError("must not Cmd+V on drifted outer title")
                            ),
                        ):
                            resolved = plat.get_foreground_window(hint=hint)
                            self.assertEqual(resolved.tmux_pane, "%2")
                            self.assertIn("claude [#aaaa1111]", resolved.title)
                            self.assertFalse(resolved.tmux_title_appended)
                            self.assertTrue(plat.origin_resolution_conflicted(hint, resolved))

                            probe = _OriginWindowProbe(plat, hint, seq_id=idx)
                            checked = probe.resolve(2.0)
                            self.assertTrue(checked.origin_drifted)
                            out = plat.deliver_text(f"drift-{idx}", seq_id=idx, origin_window=checked)
                            self.assertFalse(out.pasted)
                            self.assertTrue(out.clipboard)
                            self.assertEqual(out.reason, "focus_changed")
                            self.assertEqual(delivered_tmux, [])
                            self.assertEqual(copied, [f"drift-{idx}"])
                    finally:
                        plat.close()

            # Positive controls: exact match (and Terminal.app dimension suffix) still allow tmux delivery
            positive_cases = [
                ("terminal_exact", "at1", "Terminal", APPLE_TERMINAL_BUNDLE_ID, "my-work"),
                ("terminal_dim_suffix", "at1", "Terminal", APPLE_TERMINAL_BUNDLE_ID, "my-work — 120×40"),
                ("iterm2_exact", "it1", "iTerm2", ITERM2_BUNDLE_ID, "my-work"),
            ]
            for idx, (label, tag, proc, bid, live_wname) in enumerate(positive_cases, start=10):
                with self.subTest(case=label):
                    hint = ForegroundWindow(
                        hwnd=55,
                        process=proc,
                        title="my-work",
                        bundle_id=bid,
                        pid=600,
                        ax_trusted=True,
                        app_instances=1,
                        raw_ax_title="my-work",
                    )
                    probe_live = _FrontmostProbeResult(
                        process=proc,
                        bundle_id=bid,
                        title=live_wname,
                        pid=600,
                        hwnd=55,
                        from_shim=True,
                        ax_trusted=True,
                        app_instances=1,
                        raw_ax_title=live_wname,
                    )
                    plat = MacOSPlatform(Config(), env=env, cache_dir=Path(td), tmux_probe_fn=lambda s=snap: s)
                    try:
                        osa_out = _APPLE_SEP.join([tag, "55", active_tty, live_wname, "", "1"]) + "\n"
                        delivered_tmux: list[tuple[str, str]] = []

                        def _fake_tmux_deliver(prefix, text, *, target_pane="", **kw):
                            del prefix, kw
                            delivered_tmux.append((target_pane, text))
                            return TmuxBufferDeliveryResult("ok")

                        with (
                            mock.patch(
                                "agent_voice_input.platform_macos._can_automate_bundle_without_prompt",
                                return_value=True,
                            ),
                            mock.patch.object(plat, "_which", return_value="/usr/bin/osascript"),
                            mock.patch.object(plat, "_query_frontmost_probe", return_value=probe_live),
                            mock.patch.object(
                                plat,
                                "_run_osascript",
                                return_value=subprocess.CompletedProcess(["osascript"], 0, osa_out, ""),
                            ),
                            mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                            mock.patch(
                                "agent_voice_input.platform_macos.subprocess.run",
                                return_value=subprocess.CompletedProcess(["tmux"], 0, list_clients_out, ""),
                            ),
                            mock.patch.object(plat, "_invoke_tmux_buffer_delivery", side_effect=_fake_tmux_deliver),
                        ):
                            resolved = plat.get_foreground_window(hint=hint)
                            self.assertTrue(resolved.tmux_title_appended)
                            self.assertFalse(resolved.origin_drifted)
                            self.assertFalse(plat.origin_resolution_conflicted(hint, resolved))

                            probe = _OriginWindowProbe(plat, hint, seq_id=idx)
                            checked = probe.resolve(2.0)
                            self.assertFalse(checked.origin_drifted)
                            out = plat.deliver_text(f"ok-{idx}", seq_id=idx, origin_window=checked)
                            self.assertTrue(out.pasted)
                            self.assertFalse(out.clipboard)
                            self.assertEqual(out.reason, "tmux")
                            self.assertEqual(delivered_tmux, [("%2", f"ok-{idx}")])
                    finally:
                        plat.close()

    def test_a1_r2_ghostty_single_instance_hint_split_switch_to_tagged_tmux_conflicts(self) -> None:
        """Single-instance Ghostty hint (with populated title) switching split to tagged tmux pane must drift.

        Note: real mac_shim single-instance Ghostty events leave ``title=""`` and carry the AX window
        title only in ``raw_ax_title`` (see ``WindowProbe.swift:492-498``); that real shim shape is
        covered by ``test_a1_r3_ghostty_single_instance_empty_title_raw_ax_title_bilateral_vs_unilateral``.
        """
        with tempfile.TemporaryDirectory() as td:
            env = {"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}
            split2_tty = "/dev/ttys032"
            snap = TmuxServerSnapshot(
                clients=(
                    TmuxClientInfo(
                        session_id="s2",
                        window_id="@2",
                        pane_id="%2",
                        activity=200.0,
                        client_tty=split2_tty,
                        client_pid=802,
                        focused=True,
                        socket_path="/tmp/ghostty-tmux",
                    ),
                ),
                panes=(
                    TmuxPaneInfo(
                        pane_id="%2",
                        session_id="s2",
                        window_id="@2",
                        window_active=True,
                        pane_active=True,
                        pane_pid=812,
                        pane_tty="/dev/ttys132",
                        socket_path="/tmp/ghostty-tmux",
                        current_path=td,
                        pane_title="claude [#aaaa1111]",
                    ),
                ),
            )
            hint = ForegroundWindow(
                hwnd=101,
                process="Ghostty",
                title="zsh - repo-A",
                bundle_id=GHOSTTY_BUNDLE_ID,
                pid=901,
                ax_trusted=True,
                app_instances=1,
                raw_ax_title="zsh - repo-A",
            )
            for q_title in ("claude [#aaaa1111]", "zsh - repo-A claude [#aaaa1111]"):
                with self.subTest(q_title=q_title):
                    plat = MacOSPlatform(Config(), env=env, cache_dir=Path(td), tmux_probe_fn=lambda s=snap: s)
                    try:
                        live_split2 = ("surf-2", q_title, split2_tty, td, 955)
                        # Verify direct conflict check on the real g_win shape (raw_ax_title inherited from hint).
                        g_win_direct = ForegroundWindow(
                            hwnd=101,
                            process="Ghostty",
                            title=q_title,
                            bundle_id=GHOSTTY_BUNDLE_ID,
                            surface_id="surf-2",
                            tty=split2_tty,
                            cwd=td,
                            pid=955,
                            ax_trusted=True,
                            tmux_socket="/tmp/ghostty-tmux",
                            tmux_pane="%2",
                            app_instances=1,
                            raw_ax_title="zsh - repo-A",
                        )
                        self.assertFalse(g_win_direct.tmux_title_appended)
                        self.assertTrue(plat.origin_resolution_conflicted(hint, g_win_direct))

                        with mock.patch.object(
                            plat, "_query_ghostty_terminal_ex", return_value=("ok_front", live_split2)
                        ):
                            resolved = plat.get_foreground_window(hint=hint)
                        self.assertTrue(resolved.origin_drifted)
                    finally:
                        plat.close()

    def test_a1_r3_ghostty_single_instance_empty_title_raw_ax_title_bilateral_vs_unilateral(self) -> None:
        """Real mac_shim single-instance Ghostty shape (title='' + raw_ax_title, WindowProbe.swift:492-498):
        bilateral session-token mismatch drifts via L1937, while unilateral tagged raw_ax_title + untagged
        q_title on the same window does not false-positive."""
        with tempfile.TemporaryDirectory() as td:
            env = {"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}
            plat = MacOSPlatform(Config(), env=env, cache_dir=Path(td))
            try:
                # 1) Bilateral conflict: raw_ax_title carries [#bbbb2222], live split carries [#aaaa1111] -> drift
                hint_conflict = ForegroundWindow(
                    hwnd=101,
                    process="Ghostty",
                    title="",
                    bundle_id=GHOSTTY_BUNDLE_ID,
                    pid=901,
                    ax_trusted=True,
                    app_instances=1,
                    raw_ax_title="claude [#bbbb2222]",
                )
                live_other = ("surf-2", "claude [#aaaa1111]", "/dev/ttys032", td, 955)
                with mock.patch.object(
                    plat, "_query_ghostty_terminal_ex", return_value=("ok_front", live_other)
                ):
                    resolved_conflict = plat.get_foreground_window(hint=hint_conflict)
                self.assertTrue(resolved_conflict.origin_drifted)

                # 2) Unilateral same-window: raw_ax_title carries [#aaaa1111], live split is plain 'zsh' -> OK
                hint_same = ForegroundWindow(
                    hwnd=101,
                    process="Ghostty",
                    title="",
                    bundle_id=GHOSTTY_BUNDLE_ID,
                    pid=901,
                    ax_trusted=True,
                    app_instances=1,
                    raw_ax_title="claude [#aaaa1111]",
                )
                live_same = ("surf-1", "zsh", "/dev/ttys011", td, 955)
                with mock.patch.object(
                    plat, "_query_ghostty_terminal_ex", return_value=("ok_front", live_same)
                ):
                    resolved_same = plat.get_foreground_window(hint=hint_same)
                self.assertFalse(resolved_same.origin_drifted)
                self.assertEqual(resolved_same.surface_id, "surf-1")
                self.assertEqual(resolved_same.title, "zsh")
                self.assertEqual(resolved_same.raw_ax_title, "claude [#aaaa1111]")
                self.assertFalse(plat.origin_resolution_conflicted(hint_same, resolved_same))
            finally:
                plat.close()

    def test_a1_r2_ghostty_untagged_title_with_tagged_raw_ax_title_same_window_no_conflict(self) -> None:
        """Ghostty same-window with untagged title='zsh' and tagged raw_ax_title must not self-conflict."""
        with tempfile.TemporaryDirectory() as td:
            env = {"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}
            plat = MacOSPlatform(Config(), env=env, cache_dir=Path(td))
            try:
                hint = ForegroundWindow(
                    hwnd=101,
                    process="Ghostty",
                    title="zsh",
                    bundle_id=GHOSTTY_BUNDLE_ID,
                    surface_id="surf-1",
                    tty="/dev/ttys011",
                    cwd=td,
                    pid=955,
                    ax_trusted=True,
                    app_instances=1,
                    raw_ax_title="claude [#aaaa1111]",
                )
                same_resolved = ForegroundWindow(
                    hwnd=101,
                    process="Ghostty",
                    title="zsh",
                    bundle_id=GHOSTTY_BUNDLE_ID,
                    surface_id="surf-1",
                    tty="/dev/ttys011",
                    cwd=td,
                    pid=955,
                    ax_trusted=True,
                    app_instances=1,
                    raw_ax_title="claude [#aaaa1111]",
                )
                self.assertFalse(plat.origin_resolution_conflicted(hint, same_resolved))

                live_same = ("surf-1", "zsh", "/dev/ttys011", td, 955)
                with mock.patch.object(plat, "_query_ghostty_terminal_ex", return_value=("ok_front", live_same)):
                    resolved = plat.get_foreground_window(hint=hint)
                self.assertFalse(resolved.origin_drifted)
                self.assertEqual(resolved.surface_id, "surf-1")
                self.assertEqual(resolved.title, "zsh")
                self.assertEqual(resolved.raw_ax_title, "claude [#aaaa1111]")
                self.assertFalse(plat.origin_resolution_conflicted(hint, resolved))
            finally:
                plat.close()

    def test_a1_r4_dual_sample_pane_switch_clears_tmux_title_appended(self) -> None:
        """A1 R4: pane switch between sample #1 (list-clients) and sample #2 (_probe_tmux_for_paste)
        must clear tmux_title_appended and block delivery when the selected pane no longer carries the
        same session token, while preserving delivery when the same token remains on %1."""
        from agent_voice_input.daemon_pipeline import _OriginWindowProbe

        with tempfile.TemporaryDirectory() as td:
            active_tty = "/dev/ttys022"
            outer_title = "outer-win"
            env = {
                "HOME": td,
                "AGENT_VOICE_INPUT_SWIFTC": "none",
                "TMUX": "/tmp/env-tmux,123,0",
                "TMUX_PANE": "%99",
            }
            list_clients_out = f"{active_tty}{_TMUX_FIELD_SEP}claude [#aaaa1111]\n"
            apps = [
                ("terminal", "at1", "Terminal", APPLE_TERMINAL_BUNDLE_ID),
                ("iterm2", "it1", "iTerm2", ITERM2_BUNDLE_ID),
            ]

            def _make_snap(active_pane_id: str, active_pane_title: str) -> TmuxServerSnapshot:
                panes = (
                    TmuxPaneInfo(
                        pane_id="%1",
                        session_id="s1",
                        window_id="@1",
                        window_active=True,
                        pane_active=(active_pane_id == "%1"),
                        pane_pid=711,
                        pane_tty="/dev/ttys101",
                        socket_path="/tmp/env-tmux",
                        current_path=td,
                        pane_title=active_pane_title if active_pane_id == "%1" else "claude [#aaaa1111]",
                    ),
                    TmuxPaneInfo(
                        pane_id="%2",
                        session_id="s1",
                        window_id="@1",
                        window_active=True,
                        pane_active=(active_pane_id == "%2"),
                        pane_pid=712,
                        pane_tty="/dev/ttys102",
                        socket_path="/tmp/env-tmux",
                        current_path=td,
                        pane_title=active_pane_title if active_pane_id == "%2" else "zsh",
                    ),
                )
                return TmuxServerSnapshot(
                    clients=(
                        TmuxClientInfo(
                            session_id="s1",
                            window_id="@1",
                            pane_id=active_pane_id,
                            activity=200.0,
                            client_tty=active_tty,
                            client_pid=702,
                            focused=True,
                            socket_path="/tmp/env-tmux",
                        ),
                    ),
                    panes=panes,
                )

            neg_cases = [
                ("neg_a_plain_zsh", "%2", "zsh"),
                ("neg_a_empty_title", "%2", ""),
                ("neg_b_other_token", "%2", "claude [#bbbb2222]"),
            ]
            seq_id = 0
            for app_label, tag, proc, bid in apps:
                osa_out = _APPLE_SEP.join([tag, "55", active_tty, outer_title, "", "1"]) + "\n"
                hint = ForegroundWindow(
                    hwnd=55,
                    process=proc,
                    title=outer_title,
                    bundle_id=bid,
                    pid=600,
                    ax_trusted=True,
                    app_instances=1,
                    raw_ax_title=outer_title,
                )
                probe_live = _FrontmostProbeResult(
                    process=proc,
                    bundle_id=bid,
                    title=outer_title,
                    pid=600,
                    hwnd=55,
                    from_shim=True,
                    ax_trusted=True,
                    app_instances=1,
                    raw_ax_title=outer_title,
                )

                for case_label, pane_id, pane_title in neg_cases:
                    seq_id += 1
                    with self.subTest(app=app_label, case=case_label):
                        snap = _make_snap(pane_id, pane_title)
                        plat = MacOSPlatform(Config(), env=env, cache_dir=Path(td), tmux_probe_fn=lambda s=snap: s)
                        try:
                            delivered_tmux: list[tuple[str, str]] = []
                            copied: list[str] = []

                            def _fake_tmux_deliver(prefix, text, *, target_pane="", **kw):
                                del prefix, kw
                                delivered_tmux.append((target_pane, text))
                                return TmuxBufferDeliveryResult("ok")

                            with (
                                mock.patch(
                                    "agent_voice_input.platform_macos._can_automate_bundle_without_prompt",
                                    return_value=True,
                                ),
                                mock.patch.object(plat, "_which", return_value="/usr/bin/osascript"),
                                mock.patch.object(plat, "_query_frontmost_probe", return_value=probe_live),
                                mock.patch.object(
                                    plat,
                                    "_run_osascript",
                                    return_value=subprocess.CompletedProcess(["osascript"], 0, osa_out, ""),
                                ),
                                mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                                mock.patch(
                                    "agent_voice_input.platform_macos.subprocess.run",
                                    return_value=subprocess.CompletedProcess(["tmux"], 0, list_clients_out, ""),
                                ),
                                mock.patch.object(plat, "_invoke_tmux_buffer_delivery", side_effect=_fake_tmux_deliver),
                                mock.patch.object(
                                    plat,
                                    "_copy_to_clipboard",
                                    side_effect=lambda txt, **kw: (copied.append(txt), True)[1],
                                ),
                                mock.patch.object(
                                    plat,
                                    "_post_cmd_v",
                                    side_effect=AssertionError("must not Cmd+V on pane-switch race"),
                                ),
                            ):
                                resolved = plat.get_foreground_window(hint=hint)
                                self.assertEqual(resolved.tmux_pane, "%2")
                                self.assertIn("claude [#aaaa1111]", resolved.title)
                                self.assertFalse(resolved.tmux_title_appended)
                                self.assertTrue(resolved.origin_drifted)
                                self.assertTrue(plat.origin_resolution_conflicted(hint, resolved))

                                probe = _OriginWindowProbe(plat, hint, seq_id=seq_id)
                                checked = probe.resolve(2.0)
                                self.assertTrue(checked.origin_drifted)
                                payload = f"race-{app_label}-{case_label}"
                                out = plat.deliver_text(payload, seq_id=seq_id, origin_window=checked)
                                self.assertFalse(out.pasted)
                                self.assertTrue(out.clipboard)
                                self.assertEqual(out.reason, "focus_changed")
                                self.assertEqual(delivered_tmux, [])
                                self.assertEqual(copied, [payload])
                        finally:
                            plat.close()

                pos_cases = [
                    ("pos_exact_title", "%1", "claude [#aaaa1111]"),
                    ("pos_mutated_text_same_token", "%1", "claude - busy [#aaaa1111]"),
                ]
                for case_label, pane_id, pane_title in pos_cases:
                    seq_id += 1
                    with self.subTest(app=app_label, case=case_label):
                        snap = _make_snap(pane_id, pane_title)
                        plat = MacOSPlatform(Config(), env=env, cache_dir=Path(td), tmux_probe_fn=lambda s=snap: s)
                        try:
                            delivered_tmux: list[tuple[str, str]] = []

                            def _fake_tmux_deliver(prefix, text, *, target_pane="", **kw):
                                del prefix, kw
                                delivered_tmux.append((target_pane, text))
                                return TmuxBufferDeliveryResult("ok")

                            with (
                                mock.patch(
                                    "agent_voice_input.platform_macos._can_automate_bundle_without_prompt",
                                    return_value=True,
                                ),
                                mock.patch.object(plat, "_which", return_value="/usr/bin/osascript"),
                                mock.patch.object(plat, "_query_frontmost_probe", return_value=probe_live),
                                mock.patch.object(
                                    plat,
                                    "_run_osascript",
                                    return_value=subprocess.CompletedProcess(["osascript"], 0, osa_out, ""),
                                ),
                                mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                                mock.patch(
                                    "agent_voice_input.platform_macos.subprocess.run",
                                    return_value=subprocess.CompletedProcess(["tmux"], 0, list_clients_out, ""),
                                ),
                                mock.patch.object(plat, "_invoke_tmux_buffer_delivery", side_effect=_fake_tmux_deliver),
                            ):
                                resolved = plat.get_foreground_window(hint=hint)
                                self.assertEqual(resolved.tmux_pane, "%1")
                                self.assertTrue(resolved.tmux_title_appended)
                                self.assertFalse(resolved.origin_drifted)
                                self.assertFalse(plat.origin_resolution_conflicted(hint, resolved))

                                probe = _OriginWindowProbe(plat, hint, seq_id=seq_id)
                                checked = probe.resolve(2.0)
                                self.assertFalse(checked.origin_drifted)
                                payload = f"ok-{app_label}-{case_label}"
                                out = plat.deliver_text(payload, seq_id=seq_id, origin_window=checked)
                                self.assertTrue(out.pasted)
                                self.assertFalse(out.clipboard)
                                self.assertEqual(out.reason, "tmux")
                                self.assertEqual(delivered_tmux, [("%1", payload)])
                        finally:
                            plat.close()

    def test_dual_sample_pane_switch_empty_and_generic_outer_title_marks_origin_drifted(self) -> None:
        """Dual-sample tmux pane switch must mark origin_drifted=True directly even when the outer
        window title is empty or a generic app title (Terminal / iTerm2)."""
        from agent_voice_input.daemon_pipeline import _OriginWindowProbe

        with tempfile.TemporaryDirectory() as td:
            active_tty = "/dev/ttys023"
            env = {
                "HOME": td,
                "AGENT_VOICE_INPUT_SWIFTC": "none",
                "TMUX": "/tmp/env-tmux,123,0",
                "TMUX_PANE": "%99",
            }
            list_clients_out = f"{active_tty}{_TMUX_FIELD_SEP}claude [#aaaa1111]\n"
            title_matrix = [
                ("terminal_empty", "at1", "Terminal", APPLE_TERMINAL_BUNDLE_ID, "", ""),
                ("terminal_generic", "at1", "Terminal", APPLE_TERMINAL_BUNDLE_ID, "Terminal", "Terminal"),
                ("terminal_generic_empty_live", "at1", "Terminal", APPLE_TERMINAL_BUNDLE_ID, "Terminal", ""),
                ("iterm2_empty", "it1", "iTerm2", ITERM2_BUNDLE_ID, "", ""),
                ("iterm2_generic", "it1", "iTerm2", ITERM2_BUNDLE_ID, "iTerm2", "iTerm2"),
                ("iterm2_generic_empty_live", "it1", "iTerm2", ITERM2_BUNDLE_ID, "iTerm2", ""),
            ]

            def _make_snap(active_pane_id: str, active_pane_title: str) -> TmuxServerSnapshot:
                panes = (
                    TmuxPaneInfo(
                        pane_id="%1",
                        session_id="s1",
                        window_id="@1",
                        window_active=True,
                        pane_active=(active_pane_id == "%1"),
                        pane_pid=711,
                        pane_tty="/dev/ttys101",
                        socket_path="/tmp/env-tmux",
                        current_path=td,
                        pane_title=active_pane_title if active_pane_id == "%1" else "claude [#aaaa1111]",
                    ),
                    TmuxPaneInfo(
                        pane_id="%2",
                        session_id="s1",
                        window_id="@1",
                        window_active=True,
                        pane_active=(active_pane_id == "%2"),
                        pane_pid=712,
                        pane_tty="/dev/ttys102",
                        socket_path="/tmp/env-tmux",
                        current_path=td,
                        pane_title=active_pane_title if active_pane_id == "%2" else "zsh",
                    ),
                )
                return TmuxServerSnapshot(
                    clients=(
                        TmuxClientInfo(
                            session_id="s1",
                            window_id="@1",
                            pane_id=active_pane_id,
                            activity=200.0,
                            client_tty=active_tty,
                            client_pid=702,
                            focused=True,
                            socket_path="/tmp/env-tmux",
                        ),
                    ),
                    panes=panes,
                )

            neg_cases = [
                ("neg_plain_zsh", "%2", "zsh"),
                ("neg_empty_pane_title", "%2", ""),
                ("neg_other_token", "%2", "claude [#bbbb2222]"),
            ]
            pos_cases = [
                ("pos_exact_token", "%1", "claude [#aaaa1111]"),
                ("pos_same_token_mutated_text", "%1", "claude - busy [#aaaa1111]"),
            ]
            seq_id = 100
            for label, tag, proc, bid, hint_title, live_outer_title in title_matrix:
                osa_out = _APPLE_SEP.join([tag, "55", active_tty, live_outer_title, "", "1"]) + "\n"
                hint = ForegroundWindow(
                    hwnd=55,
                    process=proc,
                    title=hint_title,
                    bundle_id=bid,
                    pid=600,
                    ax_trusted=True,
                    app_instances=1,
                    raw_ax_title=hint_title,
                )
                probe_live = _FrontmostProbeResult(
                    process=proc,
                    bundle_id=bid,
                    title=live_outer_title,
                    pid=600,
                    hwnd=55,
                    from_shim=True,
                    ax_trusted=True,
                    app_instances=1,
                    raw_ax_title=live_outer_title,
                )
                for case_label, pane_id, pane_title in neg_cases:
                    seq_id += 1
                    with self.subTest(matrix=label, case=case_label):
                        snap = _make_snap(pane_id, pane_title)
                        plat = MacOSPlatform(Config(), env=env, cache_dir=Path(td), tmux_probe_fn=lambda s=snap: s)
                        try:
                            delivered_tmux: list[tuple[str, str]] = []
                            copied: list[str] = []

                            def _fake_tmux_deliver(prefix, text, *, target_pane="", **kw):
                                del prefix, kw
                                delivered_tmux.append((target_pane, text))
                                return TmuxBufferDeliveryResult("ok")

                            with (
                                mock.patch(
                                    "agent_voice_input.platform_macos._can_automate_bundle_without_prompt",
                                    return_value=True,
                                ),
                                mock.patch.object(plat, "_which", return_value="/usr/bin/osascript"),
                                mock.patch.object(plat, "_query_frontmost_probe", return_value=probe_live),
                                mock.patch.object(
                                    plat,
                                    "_run_osascript",
                                    return_value=subprocess.CompletedProcess(["osascript"], 0, osa_out, ""),
                                ),
                                mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                                mock.patch(
                                    "agent_voice_input.platform_macos.subprocess.run",
                                    return_value=subprocess.CompletedProcess(["tmux"], 0, list_clients_out, ""),
                                ),
                                mock.patch.object(plat, "_invoke_tmux_buffer_delivery", side_effect=_fake_tmux_deliver),
                                mock.patch.object(
                                    plat,
                                    "_copy_to_clipboard",
                                    side_effect=lambda txt, **kw: (copied.append(txt), True)[1],
                                ),
                                mock.patch.object(
                                    plat,
                                    "_post_cmd_v",
                                    side_effect=AssertionError("must not Cmd+V on dual-sample conflict"),
                                ),
                            ):
                                resolved = plat.get_foreground_window(hint=hint)
                                self.assertEqual(resolved.tmux_pane, "%2")
                                self.assertFalse(resolved.tmux_title_appended)
                                self.assertTrue(resolved.origin_drifted)
                                self.assertTrue(plat.origin_resolution_conflicted(hint, resolved))

                                probe = _OriginWindowProbe(plat, hint, seq_id=seq_id)
                                checked = probe.resolve(2.0)
                                self.assertTrue(checked.origin_drifted)
                                payload = f"conflict-{label}-{case_label}"
                                out = plat.deliver_text(payload, seq_id=seq_id, origin_window=checked)
                                self.assertFalse(out.pasted)
                                self.assertTrue(out.clipboard)
                                self.assertEqual(out.reason, "focus_changed")
                                self.assertEqual(delivered_tmux, [])
                                self.assertEqual(copied, [payload])
                        finally:
                            plat.close()

                # Positive controls for empty/generic outer titles when live outer title matches hint
                if hint_title == live_outer_title:
                    for case_label, pane_id, pane_title in pos_cases:
                        seq_id += 1
                        with self.subTest(matrix=label, case=case_label):
                            snap = _make_snap(pane_id, pane_title)
                            plat = MacOSPlatform(Config(), env=env, cache_dir=Path(td), tmux_probe_fn=lambda s=snap: s)
                            try:
                                delivered_tmux: list[tuple[str, str]] = []

                                def _fake_tmux_deliver(prefix, text, *, target_pane="", **kw):
                                    del prefix, kw
                                    delivered_tmux.append((target_pane, text))
                                    return TmuxBufferDeliveryResult("ok")

                                with (
                                    mock.patch(
                                        "agent_voice_input.platform_macos._can_automate_bundle_without_prompt",
                                        return_value=True,
                                    ),
                                    mock.patch.object(plat, "_which", return_value="/usr/bin/osascript"),
                                    mock.patch.object(plat, "_query_frontmost_probe", return_value=probe_live),
                                    mock.patch.object(
                                        plat,
                                        "_run_osascript",
                                        return_value=subprocess.CompletedProcess(["osascript"], 0, osa_out, ""),
                                    ),
                                    mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                                    mock.patch(
                                        "agent_voice_input.platform_macos.subprocess.run",
                                        return_value=subprocess.CompletedProcess(["tmux"], 0, list_clients_out, ""),
                                    ),
                                    mock.patch.object(plat, "_invoke_tmux_buffer_delivery", side_effect=_fake_tmux_deliver),
                                ):
                                    resolved = plat.get_foreground_window(hint=hint)
                                    self.assertEqual(resolved.tmux_pane, "%1")
                                    self.assertTrue(resolved.tmux_title_appended)
                                    self.assertFalse(resolved.origin_drifted)
                                    self.assertFalse(plat.origin_resolution_conflicted(hint, resolved))

                                    probe = _OriginWindowProbe(plat, hint, seq_id=seq_id)
                                    checked = probe.resolve(2.0)
                                    self.assertFalse(checked.origin_drifted)
                                    payload = f"ok-{label}-{case_label}"
                                    out = plat.deliver_text(payload, seq_id=seq_id, origin_window=checked)
                                    self.assertTrue(out.pasted)
                                    self.assertFalse(out.clipboard)
                                    self.assertEqual(out.reason, "tmux")
                                    self.assertEqual(delivered_tmux, [("%1", payload)])
                            finally:
                                plat.close()

    def test_dual_sample_pane_switch_applescript_tagged_tcustom_and_sname_marks_origin_drifted(self) -> None:
        """When AppleScript tcustom (Terminal) or sname (iTerm2) already carries a session tag,
        tmux_title_appended is False, yet a pane switch between sample #1 (list-clients) and
        sample #2 (_probe_tmux_for_paste) to plain zsh / empty / another token MUST still mark
        origin_drifted=True and block tmux delivery."""
        from agent_voice_input.daemon_pipeline import _OriginWindowProbe

        with tempfile.TemporaryDirectory() as td:
            active_tty = "/dev/ttys024"
            env = {
                "HOME": td,
                "AGENT_VOICE_INPUT_SWIFTC": "none",
                "TMUX": "/tmp/env-tmux,123,0",
                "TMUX_PANE": "%99",
            }
            list_clients_out = f"{active_tty}{_TMUX_FIELD_SEP}claude [#aaaa1111]\n"
            apps = [
                ("terminal_tcustom", "at1", "Terminal", APPLE_TERMINAL_BUNDLE_ID, "outer-win", "claude [#aaaa1111]"),
                ("iterm2_sname", "it1", "iTerm2", ITERM2_BUNDLE_ID, "outer-win", "claude [#aaaa1111]"),
            ]

            def _make_snap(active_pane_id: str, active_pane_title: str) -> TmuxServerSnapshot:
                panes = (
                    TmuxPaneInfo(
                        pane_id="%1",
                        session_id="s1",
                        window_id="@1",
                        window_active=True,
                        pane_active=(active_pane_id == "%1"),
                        pane_pid=711,
                        pane_tty="/dev/ttys101",
                        socket_path="/tmp/env-tmux",
                        current_path=td,
                        pane_title=active_pane_title if active_pane_id == "%1" else "claude [#aaaa1111]",
                    ),
                    TmuxPaneInfo(
                        pane_id="%2",
                        session_id="s1",
                        window_id="@1",
                        window_active=True,
                        pane_active=(active_pane_id == "%2"),
                        pane_pid=712,
                        pane_tty="/dev/ttys102",
                        socket_path="/tmp/env-tmux",
                        current_path=td,
                        pane_title=active_pane_title if active_pane_id == "%2" else "zsh",
                    ),
                )
                return TmuxServerSnapshot(
                    clients=(
                        TmuxClientInfo(
                            session_id="s1",
                            window_id="@1",
                            pane_id=active_pane_id,
                            activity=200.0,
                            client_tty=active_tty,
                            client_pid=702,
                            focused=True,
                            socket_path="/tmp/env-tmux",
                        ),
                    ),
                    panes=panes,
                )

            neg_cases = [
                ("neg_plain_zsh", "%2", "zsh"),
                ("neg_empty_pane_title", "%2", ""),
                ("neg_other_token", "%2", "claude [#bbbb2222]"),
            ]
            pos_cases = [
                ("pos_same_token", "%1", "claude [#aaaa1111]"),
                ("pos_same_token_mutated", "%1", "claude - busy [#aaaa1111]"),
            ]
            seq_id = 200
            for label, tag, proc, bid, wname, extra_name in apps:
                osa_out = _APPLE_SEP.join([tag, "55", active_tty, wname, extra_name, "1"]) + "\n"
                tagged_hint_title = f"{wname} {extra_name}"
                hint = ForegroundWindow(
                    hwnd=55,
                    process=proc,
                    title=tagged_hint_title,
                    bundle_id=bid,
                    pid=600,
                    ax_trusted=True,
                    app_instances=1,
                    raw_ax_title=tagged_hint_title,
                )
                probe_live = _FrontmostProbeResult(
                    process=proc,
                    bundle_id=bid,
                    title=wname,
                    pid=600,
                    hwnd=55,
                    from_shim=True,
                    ax_trusted=True,
                    app_instances=1,
                    raw_ax_title=tagged_hint_title,
                )
                for case_label, pane_id, pane_title in neg_cases:
                    seq_id += 1
                    with self.subTest(app=label, case=case_label):
                        snap = _make_snap(pane_id, pane_title)
                        plat = MacOSPlatform(Config(), env=env, cache_dir=Path(td), tmux_probe_fn=lambda s=snap: s)
                        try:
                            delivered_tmux: list[tuple[str, str]] = []
                            copied: list[str] = []

                            def _fake_tmux_deliver(prefix, text, *, target_pane="", **kw):
                                del prefix, kw
                                delivered_tmux.append((target_pane, text))
                                return TmuxBufferDeliveryResult("ok")

                            with (
                                mock.patch(
                                    "agent_voice_input.platform_macos._can_automate_bundle_without_prompt",
                                    return_value=True,
                                ),
                                mock.patch.object(plat, "_which", return_value="/usr/bin/osascript"),
                                mock.patch.object(plat, "_query_frontmost_probe", return_value=probe_live),
                                mock.patch.object(
                                    plat,
                                    "_run_osascript",
                                    return_value=subprocess.CompletedProcess(["osascript"], 0, osa_out, ""),
                                ),
                                mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                                mock.patch(
                                    "agent_voice_input.platform_macos.subprocess.run",
                                    return_value=subprocess.CompletedProcess(["tmux"], 0, list_clients_out, ""),
                                ),
                                mock.patch.object(plat, "_invoke_tmux_buffer_delivery", side_effect=_fake_tmux_deliver),
                                mock.patch.object(
                                    plat,
                                    "_copy_to_clipboard",
                                    side_effect=lambda txt, **kw: (copied.append(txt), True)[1],
                                ),
                                mock.patch.object(
                                    plat,
                                    "_post_cmd_v",
                                    side_effect=AssertionError("must not Cmd+V on tagged tcustom/sname dual-sample drift"),
                                ),
                            ):
                                resolved = plat.get_foreground_window(hint=hint)
                                self.assertEqual(resolved.tmux_pane, "%2")
                                self.assertFalse(resolved.tmux_title_appended)
                                self.assertTrue(resolved.origin_drifted)

                                probe = _OriginWindowProbe(plat, hint, seq_id=seq_id)
                                checked = probe.resolve(2.0)
                                self.assertTrue(checked.origin_drifted)
                                payload = f"tagged-drift-{label}-{case_label}"
                                out = plat.deliver_text(payload, seq_id=seq_id, origin_window=checked)
                                self.assertFalse(out.pasted)
                                self.assertTrue(out.clipboard)
                                self.assertEqual(out.reason, "focus_changed")
                                self.assertEqual(delivered_tmux, [])
                                self.assertEqual(copied, [payload])
                        finally:
                            plat.close()

                for case_label, pane_id, pane_title in pos_cases:
                    seq_id += 1
                    with self.subTest(app=label, case=case_label):
                        snap = _make_snap(pane_id, pane_title)
                        plat = MacOSPlatform(Config(), env=env, cache_dir=Path(td), tmux_probe_fn=lambda s=snap: s)
                        try:
                            delivered_tmux: list[tuple[str, str]] = []

                            def _fake_tmux_deliver(prefix, text, *, target_pane="", **kw):
                                del prefix, kw
                                delivered_tmux.append((target_pane, text))
                                return TmuxBufferDeliveryResult("ok")

                            with (
                                mock.patch(
                                    "agent_voice_input.platform_macos._can_automate_bundle_without_prompt",
                                    return_value=True,
                                ),
                                mock.patch.object(plat, "_which", return_value="/usr/bin/osascript"),
                                mock.patch.object(plat, "_query_frontmost_probe", return_value=probe_live),
                                mock.patch.object(
                                    plat,
                                    "_run_osascript",
                                    return_value=subprocess.CompletedProcess(["osascript"], 0, osa_out, ""),
                                ),
                                mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                                mock.patch(
                                    "agent_voice_input.platform_macos.subprocess.run",
                                    return_value=subprocess.CompletedProcess(["tmux"], 0, list_clients_out, ""),
                                ),
                                mock.patch.object(plat, "_invoke_tmux_buffer_delivery", side_effect=_fake_tmux_deliver),
                            ):
                                resolved = plat.get_foreground_window(hint=hint)
                                self.assertEqual(resolved.tmux_pane, "%1")
                                self.assertFalse(resolved.tmux_title_appended)
                                self.assertFalse(resolved.origin_drifted)

                                probe = _OriginWindowProbe(plat, hint, seq_id=seq_id)
                                checked = probe.resolve(2.0)
                                self.assertFalse(checked.origin_drifted)
                                payload = f"tagged-ok-{label}-{case_label}"
                                out = plat.deliver_text(payload, seq_id=seq_id, origin_window=checked)
                                self.assertTrue(out.pasted)
                                self.assertFalse(out.clipboard)
                                self.assertEqual(out.reason, "tmux")
                                self.assertEqual(delivered_tmux, [("%1", payload)])
                        finally:
                            plat.close()

    def test_ghostty_jxa_stdin_real_osascript_syntax_and_branches(self) -> None:
        # 1. Cross-platform unit check of _run_osascript language/stdin/timeout contract (no real osascript needed)
        with tempfile.TemporaryDirectory() as td:
            plat = MacOSPlatform(
                Config(),
                env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"},
                cache_dir=Path(td) / "cache",
            )
            try:
                seen_calls: list[tuple[list[str], dict[str, Any]]] = []

                def _capture_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                    seen_calls.append((list(cmd), dict(kw)))
                    return subprocess.CompletedProcess(cmd, 0, "ok\n", "")

                with (
                    mock.patch.object(plat, "_which", return_value="/usr/bin/osascript"),
                    mock.patch("agent_voice_input.platform_macos.subprocess.run", side_effect=_capture_run),
                ):
                    res_as = plat._run_osascript(["-e", "return 1"], timeout=1.5)
                    self.assertIsNotNone(res_as)
                    res_jxa = plat._run_osascript(
                        ["-e", _GHOSTTY_INPUT_SCRIPT, "--", "surf-1"],
                        language="JavaScript",
                        input_text="秘密中文\n'quotes'\\slash",
                        timeout=1.5,
                    )
                    self.assertIsNotNone(res_jxa)

                as_cmd, as_kw = seen_calls[0]
                self.assertEqual(as_cmd, ["/usr/bin/osascript", "-e", "return 1"])
                self.assertIs(as_kw["stdin"], subprocess.DEVNULL)
                self.assertNotIn("input", as_kw)

                jxa_cmd, jxa_kw = seen_calls[1]
                self.assertEqual(jxa_cmd, ["/usr/bin/osascript", "-l", "JavaScript", "-e", _GHOSTTY_INPUT_SCRIPT, "--", "surf-1"])
                self.assertNotIn("stdin", jxa_kw)
                self.assertEqual(jxa_kw["input"], "秘密中文\n'quotes'\\slash")
                self.assertEqual(jxa_kw["encoding"], "utf-8")
                self.assertTrue(all("秘密中文" not in tok for tok in jxa_cmd))
                self.assertNotIn("秘密中文", str(jxa_kw.get("env") or {}))

                # Timeout returns None cleanly without raising or echoing input_text
                with (
                    mock.patch.object(plat, "_which", return_value="/usr/bin/osascript"),
                    mock.patch(
                        "agent_voice_input.platform_macos.subprocess.run",
                        side_effect=subprocess.TimeoutExpired(["/usr/bin/osascript"], 1.0),
                    ),
                ):
                    self.assertIsNone(
                        plat._run_osascript(
                            ["-e", _GHOSTTY_INPUT_SCRIPT, "--", "surf-1"],
                            language="JavaScript",
                            input_text="超时口述原文",
                            timeout=1.0,
                        )
                    )
            finally:
                plat.close()

        # 2. macOS offline real-JXA syntax compile + stubbed Application() execution (zero IPC to real Ghostty!)
        osa_bin = shutil.which("osascript")
        compile_bin = shutil.which("osacompile")
        if sys.platform != "darwin" or not osa_bin or not compile_bin:
            return
        with tempfile.TemporaryDirectory() as td:
            compiled = Path(td) / "ghostty_input.scpt"
            cp_comp = subprocess.run(
                [compile_bin, "-l", "JavaScript", "-o", str(compiled), "-e", _GHOSTTY_INPUT_SCRIPT],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(cp_comp.returncode, 0, cp_comp.stderr)
            self.assertTrue(compiled.is_file())

        def _run_stubbed_jxa(
            mode: str,
            target_id: str,
            payload: str,
            *,
            expected_token: str | None = None,
            cur_name: str = "",
        ) -> subprocess.CompletedProcess[str]:
            wrapper = (
                "function run(argv) {\n"
                "    var __captured = [];\n"
                "    var __nameCalls = 0;\n"
                f"    var __mode = {json.dumps(mode)};\n"
                f"    var __curName = {json.dumps(cur_name)};\n"
                "    var __fakeApplication = function(bid) {\n"
                "        return {\n"
                '            running: function() { return __mode !== "not_running"; },\n'
                '            frontmost: function() { return __mode !== "not_frontmost"; },\n'
                '            windows: __mode === "no_window" ? [] : [{}],\n'
                "            frontWindow: function() {\n"
                '                if (__mode === "denied") {\n'
                '                    var err = new Error("Not authorized to send Apple events to Ghostty. (-1743)");\n'
                "                    err.errorNumber = -1743;\n"
                "                    throw err;\n"
                "                }\n"
                '                if (__mode === "lookup_err") {\n'
                '                    var err2 = new Error("Cannot get object.");\n'
                "                    err2.errorNumber = -1728;\n"
                "                    throw err2;\n"
                "                }\n"
                "                return {\n"
                "                    selectedTab: function() {\n"
                "                        return {\n"
                "                            focusedTerminal: function() {\n"
                "                                return {\n"
                '                                    id: function() { return __mode === "other_surface" ? "surf-other" : "surf-42"; },\n'
                "                                    name: function() {\n"
                "                                        __nameCalls += 1;\n"
                '                                        if (__mode === "name_denied") {\n'
                '                                            var e3 = new Error("Not authorized to send Apple events to Ghostty. (-1743)");\n'
                "                                            e3.errorNumber = -1743;\n"
                "                                            throw e3;\n"
                "                                        }\n"
                '                                        if (__mode === "name_err") {\n'
                '                                            var e4 = new Error("Transient name read error.");\n'
                "                                            e4.errorNumber = -1728;\n"
                "                                            throw e4;\n"
                "                                        }\n"
                '                                        if (__mode === "name_null") return null;\n'
                "                                        return __curName;\n"
                "                                    }\n"
                "                                };\n"
                "                            }\n"
                "                        };\n"
                "                    }\n"
                "                };\n"
                "            },\n"
                "            terminals: { byId: function(id) { return { __termId: id }; } },\n"
                "            inputText: function(txt, opts) { __captured.push({bid: bid, txt: txt, to: opts.to.__termId}); }\n"
                "        };\n"
                "    };\n"
                "    var __verdict = (function(Application) {\n"
                f"{_GHOSTTY_INPUT_SCRIPT}\n"
                "        return run(argv);\n"
                "    })(__fakeApplication);\n"
                "    return JSON.stringify({verdict: __verdict, captured: __captured, nameCalls: __nameCalls});\n"
                "}\n"
            )
            cmd = [osa_bin, "-l", "JavaScript", "-e", wrapper, "--", target_id]
            if expected_token is not None:
                cmd.append(expected_token)
            return subprocess.run(
                cmd,
                input=payload,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
            )

        tricky_utf8 = '中文测试 "double" \'single\' \\backslash\\\nline2\r\nline3\t🚀'
        for mode, tid, payload, exp_tok, cname, exp_rc, exp_verdict, exp_cap, exp_name_calls in (
            ("ok", "surf-42", tricky_utf8, None, "claude [#bbbb2222]", 0, "ok", [{"bid": GHOSTTY_BUNDLE_ID, "txt": tricky_utf8, "to": "surf-42"}], 0),
            ("ok", "surf-42", "", None, "", 0, "ok", [{"bid": GHOSTTY_BUNDLE_ID, "txt": "", "to": "surf-42"}], 0),
            ("not_running", "surf-42", tricky_utf8, "aaaa1111", "", 0, "not_frontmost", [], 0),
            ("not_frontmost", "surf-42", tricky_utf8, "aaaa1111", "", 0, "not_frontmost", [], 0),
            ("no_window", "surf-42", tricky_utf8, "aaaa1111", "", 0, "focus_changed", [], 0),
            ("other_surface", "surf-42", tricky_utf8, "aaaa1111", "claude [#aaaa1111]", 0, "focus_changed", [], 0),
            ("lookup_err", "surf-42", tricky_utf8, "aaaa1111", "", 0, "focus_changed", [], 0),
            ("ok", "", tricky_utf8, "aaaa1111", "claude [#aaaa1111]", 0, "focus_changed", [], 0),
            ("denied", "surf-42", tricky_utf8, "aaaa1111", "", 1, None, None, 0),
            # Token guard branches on verified exact surface_id:
            ("ok", "surf-42", tricky_utf8, "aaaa1111", "claude · ~/repo [#AAAA1111] ✻ [@devbox]", 0, "ok", [{"bid": GHOSTTY_BUNDLE_ID, "txt": tricky_utf8, "to": "surf-42"}], 1),
            ("ok", "surf-42", tricky_utf8, "aaaa1111", "claude · ~/repo [#bbbb2222] [@devbox]", 0, "session_conflict", [], 1),
            ("ok", "surf-42", tricky_utf8, "aaaa1111", "zsh", 0, "ok", [{"bid": GHOSTTY_BUNDLE_ID, "txt": tricky_utf8, "to": "surf-42"}], 1),
            ("ok", "surf-42", tricky_utf8, "aaaa1111", "", 0, "ok", [{"bid": GHOSTTY_BUNDLE_ID, "txt": tricky_utf8, "to": "surf-42"}], 1),
            ("name_null", "surf-42", tricky_utf8, "aaaa1111", "", 0, "ok", [{"bid": GHOSTTY_BUNDLE_ID, "txt": tricky_utf8, "to": "surf-42"}], 1),
            ("name_err", "surf-42", tricky_utf8, "aaaa1111", "", 0, "ok", [{"bid": GHOSTTY_BUNDLE_ID, "txt": tricky_utf8, "to": "surf-42"}], 1),
            ("name_denied", "surf-42", tricky_utf8, "aaaa1111", "", 1, None, None, 1),
            # Explicit Windows shell title & path bare UUID veto -> curToken="" -> not mistaken for conflict
            ("ok", "surf-42", tricky_utf8, "aaaa1111", "pwsh | C:/work/[#bbbb2222]", 0, "ok", [{"bid": GHOSTTY_BUNDLE_ID, "txt": tricky_utf8, "to": "surf-42"}], 1),
            ("ok", "surf-42", tricky_utf8, "aaaa1111", "[1/2] dev@box:/mnt/12345678-1111-4222-8333-444444444444", 0, "ok", [{"bid": GHOSTTY_BUNDLE_ID, "txt": tricky_utf8, "to": "surf-42"}], 1),
        ):
            cp = _run_stubbed_jxa(mode, tid, payload, expected_token=exp_tok, cur_name=cname)
            self.assertEqual(cp.returncode, exp_rc, f"mode={mode} tok={exp_tok} cname={cname!r}: {cp.stderr}")
            if exp_rc == 0:
                parsed = json.loads(cp.stdout)
                self.assertEqual(parsed["verdict"], exp_verdict, f"mode={mode} tok={exp_tok} cname={cname!r}: {parsed}")
                self.assertEqual(parsed["captured"], exp_cap, f"mode={mode} tok={exp_tok} cname={cname!r}: {parsed}")
                self.assertEqual(parsed["nameCalls"], exp_name_calls, f"mode={mode} tok={exp_tok}: {parsed}")
            else:
                self.assertIn("-1743", cp.stderr)
                self.assertNotIn("中文测试", cp.stderr)

        # 2b. Pure JS differential parity check via real `osascript -l JavaScript` (zero Ghostty GUI / keystrokes):
        #     Verify _GHOSTTY_INPUT_SCRIPT's extractTitleSessionToken matches Python parse_window_title_hint across supported title formats.
        from agent_voice_input.session_model import parse_window_title_hint

        diff_titles: list[str] = [
            "",
            "   \t\n  ",
            "feat/codex-config",
            "[1/2] zsh",
            "short [#12345]",
            "short [claude:1234567]",
            "claude [#123456]x",
            "claude [#123456] [@dev]foo",
            "claude [#123456] 中文",
            "claude [claude:#DEADBEEF]",
            "codex [codex:12345678]",
            "agy [agy:#a1b2c3d4]",
            "CLAUDE [CLAUDE:#12345678-1111-2222-3333-444444444444]",
            "agy · ~/repo [#a1b2c3d4]",
            "claude [§AbCdEf] [@devbox]",
            "codex [#1a2b3c][@devbox]",
            "claude [#12345678-1111-2222-3333-444444444444] [@prod]",
            "codex 12345678-1111-2222-3333-444444444444",
            "0196ABCD-1111-4222-8333-444444444444 - codex [@gpu]",
            "old [#11112222] new [#33334444]",
            "old [claude:#11112222] new [codex:#33334444]",
            "11111111-1111-1111-1111-111111111111 22222222-2222-2222-2222-222222222222",
            "12345678-1111-2222-3333-444444444444 [#aabbccdd] [claude:#DEADBEEF]",
            "12345678-1111-2222-3333-444444444444 [#aabbccdd]",
            "[#11112222] [@host1] [#33334444] [@host2]",
            "[@onlyhost]",
            # Bare UUIDs adjacent to POSIX/Windows path separators are excluded
            "[1/2] dev@box:/mnt/12345678-1111-4222-8333-444444444444",
            "[2/2] root@box:/mnt/12345678-1111-4222-8333-444444444444",
            r"C:\mnt\12345678-1111-4222-8333-444444444444",
            r"dev@win:C:\work\12345678-1111-4222-8333-444444444444",
            "~/12345678-1111-4222-8333-444444444444/sub",
            "12345678-1111-4222-8333-444444444444/sub",
            r"12345678-1111-4222-8333-444444444444\sub",
            "a12345678-1111-4222-8333-444444444444",
            "12345678-1111-4222-8333-444444444444-extra",
            "dev@box:/mnt/12345678-1111-4222-8333-444444444444 [codex:#a1b2c3d4]",
            "dev@box:/mnt/12345678-1111-4222-8333-444444444444 [#a1b2c3d4]",
            # Explicit Windows shell titles veto token extraction
            "pwsh | C:/work/[#12345678]",
            "pwsh · ~/work/[#12345678]",
            "[1/2] Administrator: pwsh | C:/work/[#12345678]",
            r"管理员: powershell | C:\work\[claude:#12345678]",
            "0:0.1* ● 管理员:PS C:\\work\\[#12345678]",
            "cmd | C:/work/12345678-1234-1234-1234-1234567890ab",
            "PS ~/work/12345678-1111-4222-8333-444444444444",
            "PS ~/work/[#12345678]",
            "PS ~",
            "PS ~foo [#12345678]",
            r"PS C:\work\[#12345678]",
            r"PS \\server\share\[#12345678]",
            "PS //server/share/[#12345678]",
            r"C:\work\[#12345678]",
            "C:/work/[#12345678]",
            # Truncated UUID prefixes (arbitrary 20..35 lengths, `...` / `…` / hard EOL, rightmost priority) & negatives
            "proj | 0196abcd-1111-4222-8...",
            "proj | 0196abcd-1111-4222-8333\u2026",
            "proj | 0196abcd-1111-4222-8333-...",
            "proj | 0196abcd-1111-4222-8333-4...",
            "proj | 0196abcd-1111-4222-8333-44444...",
            "proj | 0196abcd-1111-4222-8333-444444\u2026 [@devbox]",
            "proj | 0196abcd-1111-4222-8333-4444444 [@devbox]",
            "proj | 0196abcd-1111-4222-8333-44444444444...",
            "ref 11111111-1111-4111-8111-111111111111 | 22222222-2222-4222-8222-22222...",
            "proj | 0196abcd-1111-4222-...",
            "proj | 0196abcd-1111-4222-8333-4444....",
            "proj | 0196abcd-1111-4222-8333-4444...foo",
            "foo-0196abcd-1111-4222-8333-44444...",
            "id_0196abcd-1111-4222-8333-44444...",
            "/mnt/0196abcd-1111-4222-8333-44444...",
            "2026-12-25...",
            "deadbeef0123456789abcdef0123456789abcdef",
        ]
        conflict_pairs: list[tuple[str, str]] = [
            ("claude [#aaaa1111]", "claude [#AAAA1111] [@devbox]"),
            ("claude [#aaaa1111]", "claude [#bbbb2222]"),
            ("claude [#a1b2c3d4]", "claude [#a1b2c3]"),
            ("claude [claude:#DEADBEEF]", "codex [#deadbeef]"),
            ("claude [claude:#DEADBEEF]", "codex [#cafebabe]"),
            ("claude [#aaaa1111]", "zsh"),
            ("claude [#aaaa1111]", "pwsh | C:/work/[#bbbb2222]"),
            ("claude [#aaaa1111]", "[1/2] dev@box:/mnt/12345678-1111-4222-8333-444444444444"),
            ("codex 11111111-1111-1111-1111-111111111111", "codex 22222222-2222-2222-2222-222222222222"),
            ("codex 11111111-1111-1111-1111-111111111111", "codex 11111111-1111-1111-1111-111111111111 [@box]"),
            ("proj | 0196abcd-1111-4222-8333-444444444444", "[ ! ] Action Required | proj | 0196abcd-1111-4222-8333-44444..."),
            ("[ ! ] Action Required | proj | 0196abcd-1111-4222-8333-44444...", "proj | 0196abcd-1111-4222-8333-444444444444"),
            ("proj | 0196abcd-1111-4222-8333-44444...", "proj | 0196abcd-1111-4222-8333-55555..."),
            ("codex [#0196abcd]", "proj | 0196abcd-1111-4222-8333-444444444444"),
            ("codex [#0196abcd]", "proj | 0196abcd-1111-7222-8333-444444444444"),
            ("zsh", "claude [#bbbb2222]"),
        ]
        diff_harness = (
            "function run(argv) {\n"
            f"    var __titles = {json.dumps(diff_titles)};\n"
            f"    var __pairs = {json.dumps(conflict_pairs)};\n"
            "    var __fns = (function() {\n"
            f"{_GHOSTTY_INPUT_SCRIPT}\n"
            "        return {extract: extractTitleSessionToken, match: sessionTokensMatch, equiv: sessionTokensEquivalentForGuard};\n"
            "    })();\n"
            "    var __toks = [];\n"
            "    for (var i = 0; i < __titles.length; i++) __toks.push(__fns.extract(__titles[i]));\n"
            "    var __strict_matches = [];\n"
            "    var __conflicts = [];\n"
            "    for (var j = 0; j < __pairs.length; j++) {\n"
            "        var oTok = __fns.extract(__pairs[j][0]);\n"
            "        var cTok = __fns.extract(__pairs[j][1]);\n"
            "        __strict_matches.push(Boolean(oTok && cTok && __fns.match(cTok, oTok)));\n"
            "        __conflicts.push(Boolean(oTok && cTok && !__fns.equiv(cTok, oTok)));\n"
            "    }\n"
            "    return JSON.stringify({tokens: __toks, strict_matches: __strict_matches, conflicts: __conflicts});\n"
            "}\n"
        )
        cp_diff = subprocess.run(
            [osa_bin, "-l", "JavaScript", "-e", diff_harness],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
        self.assertEqual(cp_diff.returncode, 0, cp_diff.stderr)
        diff_res = json.loads(cp_diff.stdout)
        py_tokens = [
            (h.session_token.lower() if (h := parse_window_title_hint(t)) is not None else "")
            for t in diff_titles
        ]
        self.assertEqual(len(diff_res["tokens"]), len(diff_titles))
        for title, jxa_tok, py_tok in zip(diff_titles, diff_res["tokens"], py_tokens):
            self.assertEqual(
                jxa_tok,
                py_tok,
                msg=f"JXA extractTitleSessionToken diverged from Python parse_window_title_hint for {title!r}: jxa={jxa_tok!r} py={py_tok!r}",
            )
        from agent_voice_input.platform_common import session_tokens_match as _py_tokens_match

        py_strict_matches = [
            bool(
                (oh := parse_window_title_hint(orig_t)) is not None
                and (ch := parse_window_title_hint(cur_t)) is not None
                and _py_tokens_match(ch.session_token, oh.session_token)
            )
            for orig_t, cur_t in conflict_pairs
        ]
        self.assertEqual(diff_res["strict_matches"], py_strict_matches)
        # Strict sessionTokensMatch STILL rejects 8-hex vs full UUIDv4!
        self.assertFalse(diff_res["strict_matches"][-3])
        py_conflicts = [
            _has_conflicting_session_token(orig_t, cur_t)
            for orig_t, cur_t in conflict_pairs
        ]
        self.assertEqual(diff_res["conflicts"], py_conflicts)

        # 3. _summarize_osascript_error only extracts trailing negative OSStatus code, NEVER parenthesized numbers from echoed speech
        self.assertEqual(
            _summarize_osascript_error(
                'execution error: Error: Error: failed on "验证码 (123456)" (-1700)\n',
                kind="ghostty",
            ),
            "ghostty_osascript_error(-1700)",
        )
        self.assertNotIn(
            "123456",
            _summarize_osascript_error(
                'execution error: Error: Error: failed on "验证码 (123456)" (-1700)\n',
                kind="ghostty",
            ),
        )
        for non_standard_err in (
            'execution error: Ghostty failed on "验证码 (123456)"\n',
            "execution error: Ghostty failed on 验证码 (123456)\n",
            'execution error: Ghostty failed on "金额 (-999) 元"\n',
        ):
            summary = _summarize_osascript_error(non_standard_err, kind="ghostty")
            self.assertEqual(summary, "ghostty_osascript_failed")
            self.assertNotIn("123456", summary)
            self.assertNotIn("-999", summary)
        self.assertEqual(
            _summarize_osascript_error("execution error: Error: Error: 不能获取对象。 (-1728)\n", kind="ghostty"),
            "ghostty_osascript_error(-1728)",
        )

    @unittest.skipUnless(sys.platform == "darwin", "requires macOS osacompile")
    def test_builtin_system_applescripts_compile_with_osacompile(self) -> None:
        compile_bin = shutil.which("osacompile")
        self.assertTrue(compile_bin, "osacompile must exist on macOS")
        assert compile_bin
        with tempfile.TemporaryDirectory(prefix="avi-as-compile-") as td:
            for name, src in (
                ("frontmost_app", _FRONTMOST_APP_SCRIPT),
                ("frontmost_axtitle", _FRONTMOST_AXTITLE_SCRIPT),
                ("terminal_query", _TERMINAL_QUERY_SCRIPT),
                ("cmd_v", _CMD_V_SCRIPT),
            ):
                with self.subTest(applescript=name):
                    out_scpt = Path(td) / f"{name}.scpt"
                    cp_as = subprocess.run(
                        [compile_bin, "-l", "AppleScript", "-o", str(out_scpt), "-e", src],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                    )
                    self.assertEqual(cp_as.returncode, 0, f"{name} osacompile failed: {cp_as.stderr}")
                    self.assertTrue(out_scpt.is_file())

    def test_compile_mac_shim_prune_protects_live_processes_and_fails_safe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            arch = "arm64"

            def _mk_bin(directory: Path, name: str, mtime: int) -> Path:
                p = directory / name
                p.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
                p.chmod(0o700)
                os.utime(p, (mtime, mtime))
                return p

            # 1. Active live-process binary (even the oldest, beyond max_keep) is NEVER deleted,
            #    while non-basename path fragments are NOT mistaken for active binaries.
            d_active = tmp / "active_case"
            d_active.mkdir()
            b_oldest_active = _mk_bin(d_active, f"mac_shim-{arch}-0000000000000001", 100)
            b_fake_substr = _mk_bin(d_active, f"mac_shim-{arch}-0000000000000002", 200)
            b_active_spaced = _mk_bin(d_active, f"mac_shim-{arch}-0000000000000003", 300)
            b_inactive_old = _mk_bin(d_active, f"mac_shim-{arch}-0000000000000004", 400)
            b_inactive_mid = _mk_bin(d_active, f"mac_shim-{arch}-0000000000000005", 500)
            b_inactive_new = _mk_bin(d_active, f"mac_shim-{arch}-0000000000000006", 600)
            b_keep = _mk_bin(d_active, f"mac_shim-{arch}-0000000000000007", 700)
            b_other_arch = _mk_bin(d_active, "mac_shim-x86_64-0000000000000001", 50)
            b_subdir = d_active / f"mac_shim-{arch}-0000000000000008"
            b_subdir.mkdir()

            ps_stdout = "\n".join(
                [
                    f"/Users/alice/Library/Caches/agent-voice-input/{b_oldest_active.name} --mode bridge --hotkey right_ctrl",
                    f"/Users/alice/My Cache/{b_active_spaced.name}",
                    # Path fragments / near-misses for b_fake_substr must NOT protect it
                    f"/tmp/{b_fake_substr.name}/child --flag",
                    f"/tmp/prefix_{b_fake_substr.name} --flag",
                    f"/tmp/{b_fake_substr.name}.bak --flag",
                    f"/tmp/{b_fake_substr.name}ff --flag",
                ]
            )
            ps_calls: list[tuple[list[str], dict[str, Any]]] = []

            def _fake_ps_active(cmd, **kw):
                ps_calls.append((list(cmd), dict(kw)))
                return subprocess.CompletedProcess(cmd, 0, ps_stdout, "")

            with mock.patch("agent_voice_input.platform_macos.subprocess.run", side_effect=_fake_ps_active):
                _prune_stale_mac_shim_binaries(d_active, arch=arch, keep_name=b_keep.name, max_keep=3)

            self.assertEqual(len(ps_calls), 1)
            self.assertEqual(ps_calls[0][0], ["ps", "-axo", "command="])
            self.assertEqual(ps_calls[0][1].get("stdin"), subprocess.DEVNULL)
            self.assertEqual(ps_calls[0][1].get("timeout"), 1.0)
            self.assertIs(ps_calls[0][1].get("check"), False)
            # Protected: keep_name, both active binaries, newest 2 inactive binaries, other-arch, and dir
            self.assertTrue(b_keep.exists())
            self.assertTrue(b_oldest_active.exists())
            self.assertTrue(b_active_spaced.exists())
            self.assertTrue(b_inactive_new.exists())
            self.assertTrue(b_inactive_mid.exists())
            self.assertTrue(b_other_arch.exists())
            self.assertTrue(b_subdir.is_dir())
            # Pruned: older inactive binaries beyond max_keep - 1 = 2
            self.assertFalse(b_fake_substr.exists())
            self.assertFalse(b_inactive_old.exists())

            # 2. Fail-safe: ps error, timeout, or non-zero exit skips pruning completely
            for label, side_effect in (
                ("oserror", OSError("ps missing")),
                ("timeout", subprocess.TimeoutExpired(["ps", "-axo", "command="], 1.0)),
                ("nonzero", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "ps failed")),
            ):
                d_fail = tmp / f"fail_{label}"
                d_fail.mkdir()
                bins = [_mk_bin(d_fail, f"mac_shim-{arch}-00000000000000a{i}", 100 * i) for i in range(1, 6)]
                with mock.patch("agent_voice_input.platform_macos.subprocess.run", side_effect=side_effect):
                    _prune_stale_mac_shim_binaries(d_fail, arch=arch, keep_name=bins[-1].name, max_keep=3)
                self.assertTrue(all(p.exists() for p in bins), f"fail-safe violated for {label}")

            # 3. Clean inactive pruning: keeps keep_name + newest (max_keep - 1), deletes older cache
            d_clean = tmp / "clean_case"
            d_clean.mkdir()
            clean_bins = [_mk_bin(d_clean, f"mac_shim-{arch}-00000000000000b{i}", 100 * i) for i in range(1, 6)]
            with mock.patch(
                "agent_voice_input.platform_macos.subprocess.run",
                return_value=subprocess.CompletedProcess(["ps", "-axo", "command="], 0, "", ""),
            ):
                _prune_stale_mac_shim_binaries(d_clean, arch=arch, keep_name=clean_bins[-1].name, max_keep=3)
            self.assertFalse(clean_bins[0].exists())
            self.assertFalse(clean_bins[1].exists())
            self.assertTrue(clean_bins[2].exists())
            self.assertTrue(clean_bins[3].exists())
            self.assertTrue(clean_bins[4].exists())

            # 4. End-to-end compile_mac_shim: cache hit NEVER calls ps; fresh compile calls ps and protects live shim
            e2e_cache = tmp / "e2e_cache"
            e2e_cache.mkdir()
            import platform as _py_platform

            host_arch = (_py_platform.machine() or "unknown").lower()
            pre_active = _mk_bin(e2e_cache, f"mac_shim-{host_arch}-00000000000000c1", 100)
            pre_old_drop = _mk_bin(e2e_cache, f"mac_shim-{host_arch}-00000000000000c2", 200)
            pre_recent_1 = _mk_bin(e2e_cache, f"mac_shim-{host_arch}-00000000000000c3", 300)
            pre_recent_2 = _mk_bin(e2e_cache, f"mac_shim-{host_arch}-00000000000000c4", 400)
            swift_src = tmp / "prune_e2e.swift"
            swift_src.write_text("// prune e2e\n", encoding="utf-8")

            def _fake_popen(cmd, **_kw):
                out = Path(cmd[cmd.index("-o") + 1])
                out.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")

                class _Proc:
                    returncode = 0
                    stdout = None
                    stderr = None

                    def communicate(self, timeout=None):
                        return "", ""

                return _Proc()

            with (
                mock.patch("agent_voice_input.platform_macos.subprocess.Popen", side_effect=_fake_popen),
                mock.patch(
                    "agent_voice_input.platform_macos.subprocess.run",
                    return_value=subprocess.CompletedProcess(
                        ["ps", "-axo", "command="],
                        0,
                        f"/Users/live/Library/Caches/agent-voice-input/{pre_active.name} --mode bridge\n",
                        "",
                    ),
                ) as mock_ps_compile,
            ):
                compiled, err = compile_mac_shim(
                    env={"HOME": str(tmp)},
                    cache_dir=e2e_cache,
                    swift_source=swift_src,
                    swiftc_bin="/opt/mock/swiftc",
                )
            self.assertEqual(err, "")
            assert compiled is not None and compiled.is_file()
            self.assertEqual(mock_ps_compile.call_count, 1)
            self.assertTrue(pre_active.exists())
            self.assertFalse(pre_old_drop.exists())
            self.assertTrue(pre_recent_1.exists())
            self.assertTrue(pre_recent_2.exists())

            # Add more old files and verify cache-hit path completely skips ps/pruning
            extra_old_1 = _mk_bin(e2e_cache, f"mac_shim-{host_arch}-00000000000000d1", 50)
            extra_old_2 = _mk_bin(e2e_cache, f"mac_shim-{host_arch}-00000000000000d2", 60)
            with mock.patch(
                "agent_voice_input.platform_macos.subprocess.run",
                side_effect=AssertionError("cache-hit path must not invoke ps"),
            ):
                cached, err_hit = compile_mac_shim(
                    env={"HOME": str(tmp)},
                    cache_dir=e2e_cache,
                    swift_source=swift_src,
                    swiftc_bin="/opt/mock/swiftc",
                )
            self.assertEqual(err_hit, "")
            self.assertEqual(cached, compiled)
            self.assertTrue(extra_old_1.exists())
            self.assertTrue(extra_old_2.exists())

    def test_macos_nonzero_startup_cancel_token_and_hfp_device_event_recheck(self) -> None:
        from agent_voice_input.cancel import CancelToken, OperationCancelled
        from agent_voice_input.platform_macos import (
            MACOS_STARTUP_HUD_DELAY_SEC,
            MACOS_STARTUP_NONZERO_TIMEOUT_SEC,
        )

        self.assertEqual(MACOS_STARTUP_NONZERO_TIMEOUT_SEC, 1.2)
        self.assertEqual(MACOS_STARTUP_HUD_DELAY_SEC, 1.0)
        self.assertEqual(MacOSPlatform.startup_hud_delay_sec, 1.0)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rt = tmp / "rt"
            rt.mkdir()
            env = {"HOME": str(tmp)}
            bt_st = {
                "hal_ok": True,
                "has_input": True,
                "input_count": 1,
                "default_uid": "bt-freeclip:input",
                "default_name": "HUAWEI FreeClip",
                "default_name_unique": True,
                "alive_uids": ["bt-freeclip:input"],
                "uid_names": {"bt-freeclip:input": "HUAWEI FreeClip"},
                "mic_auth": "authorized",
            }
            plat = MacOSPlatform(
                Config(audio=AudioConfig(tail_drain_sec=0.0)),
                env=env,
                cache_dir=tmp / "cache",
            )
            plat._has_managed_shim = lambda: True  # type: ignore[method-assign]
            plat._shim_rpc = lambda payload, timeout_sec=0.8, **_kw: (  # type: ignore[method-assign]
                {"ok": True, "reply": True, "audio_status": dict(bt_st)}
                if payload.get("cmd") == "audio_status"
                else {"ok": True}
            )
            try:
                # 1) CancelToken during Phase 2 nonzero wait aborts immediately with OperationCancelled
                zero_stream_src = (
                    "import os, time\n"
                    "os.write(1, b'\\x00' * 320)\n"
                    "time.sleep(30.0)\n"
                )
                plat._ff_rec = FfmpegWavRecorder(
                    cmd_factory=lambda _f, _s: [sys.executable, "-u", "-c", zero_stream_src]
                )
                tok = CancelToken()
                cancel_stop = threading.Event()
                cancel_ts: list[float] = []

                def _cancel_in_phase2() -> None:
                    dl = time.monotonic() + 5.0
                    while not cancel_stop.is_set() and time.monotonic() < dl:
                        with plat._rec_cond:
                            recs = list(plat._spawning_recs.values())
                        if any(getattr(r, "first_chunk_ts", 0.0) > 0.0 for r in recs):
                            cancel_ts.append(time.monotonic())
                            tok.cancel("cancelled")
                            return
                        time.sleep(0.005)

                cancel_th = threading.Thread(target=_cancel_in_phase2, daemon=True)
                cancel_th.start()
                try:
                    with self.assertRaises(OperationCancelled):
                        plat.start_recording(rt, seq_id=1, cancel_token=tok)
                    self.assertTrue(cancel_ts, "cancel thread did not observe Phase 2 nonzero wait")
                    self.assertLess(time.monotonic() - cancel_ts[0], 2.0)
                    self.assertFalse(plat.is_recording)
                finally:
                    cancel_stop.set()
                    cancel_th.join(timeout=3.0)

                # 2) Bluetooth HFP audio_devices_changed during Phase 2 while selected device stays in
                # alive_uids must recheck cleanly and commit without false coreaudio_device_disconnected!
                hfp_gate = tmp / "hfp_ready.gate"
                hfp_src = (
                    "import os, pathlib, struct, time\n"
                    f"gate = pathlib.Path({str(hfp_gate)!r})\n"
                    "os.write(1, b'\\x00' * 3200)\n"  # 100ms leading zeros
                    "dl = time.monotonic() + 5.0\n"
                    "while not gate.exists() and time.monotonic() < dl:\n"
                    "    os.write(1, b'\\x00' * 320)\n"
                    "    time.sleep(0.01)\n"
                    "os.write(1, struct.pack('<640h', *([900] * 640)))\n"  # 40ms nonzero
                    "time.sleep(2.0)\n"
                )
                plat._ff_rec = FfmpegWavRecorder(
                    cmd_factory=lambda _f, _s: [sys.executable, "-u", "-c", hfp_src]
                )

                hfp_stop = threading.Event()
                hfp_fired = threading.Event()

                def _fire_hfp_in_phase2() -> None:
                    dl = time.monotonic() + 5.0
                    while not hfp_stop.is_set() and time.monotonic() < dl:
                        with plat._rec_cond:
                            recs = list(plat._spawning_recs.values())
                        if any(
                            getattr(r, "first_chunk_ts", 0.0) > 0.0
                            and getattr(r, "first_nonzero_ts", 0.0) == 0.0
                            for r in recs
                        ):
                            plat._on_shim_internal_event(
                                {
                                    "event": "audio_devices_changed",
                                    "has_input": True,
                                    "input_count": 1,
                                    "default_uid": "bt-freeclip:input",
                                    "default_name": "HUAWEI FreeClip",
                                    "alive_uids": ["bt-freeclip:input"],
                                }
                            )
                            hfp_fired.set()
                            hfp_gate.write_text("go", encoding="utf-8")
                            return
                        time.sleep(0.005)

                ev_th = threading.Thread(target=_fire_hfp_in_phase2, daemon=True)
                ev_th.start()
                try:
                    plat.start_recording(rt, seq_id=2)
                    self.assertTrue(hfp_fired.is_set(), "HFP event thread did not observe Phase 2 nonzero wait")
                    self.assertTrue(plat.is_recording)
                    stats = plat.startup_stats()
                    self.assertIsNotNone(stats["first_byte_ms"])
                    self.assertIsNotNone(stats["deadzone_ms"])
                    self.assertGreaterEqual(int(stats["deadzone_ms"]), 100)
                    self.assertFalse(stats["nonzero_timeout"])
                    wav, backend = plat.stop_recording(drain=False)
                    self.assertEqual(backend, "avfoundation")
                    # Trimmed WAV must contain only the 40ms nonzero audio (1280 bytes) + 44-byte header
                    self.assertEqual(len(wav), 44 + 1280)
                finally:
                    hfp_stop.set()
                    if not hfp_gate.exists():
                        hfp_gate.write_text("go", encoding="utf-8")
                    ev_th.join(timeout=3.0)
            finally:
                plat.close()

    def test_wave1b_macos_terminal_title_drift_truth_table_and_normalization(self) -> None:
        """Wave 1B (M2/M4): macOS uses unified platform_common title cleaning and fail-closed empty-title truth table."""
        from agent_voice_input.platform_common import normalize_terminal_title_for_drift
        from agent_voice_input.platform_macos import _normalize_title_for_drift

        self.assertIs(_normalize_title_for_drift, normalize_terminal_title_for_drift)
        self.assertEqual(
            _normalize_title_for_drift("[1/2] Administrator: \u280b foo * bar"),
            "[1/2] foo * bar",
        )
        self.assertEqual(_normalize_title_for_drift("0:0.1 \u2819 work"), "0:0.1 work")

        with tempfile.TemporaryDirectory() as td:
            plat = MacOSPlatform(
                Config(), env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}, cache_dir=Path(td) / "c_w1b_m2"
            )
            try:
                def _ala(title: str, *, raw_ax: str | None = None) -> ForegroundWindow:
                    return ForegroundWindow(
                        hwnd=42,
                        process="Alacritty",
                        title=title,
                        bundle_id="org.alacritty",
                        pid=1234,
                        ax_trusted=True,
                        raw_ax_title=title if raw_ax is None else raw_ax,
                    )

                # Valid origin title -> empty / pure-spinner current MUST fail closed even with same positive hwnd
                self.assertTrue(plat._is_focus_drifted(_ala("Tab A"), _ala("")))
                self.assertTrue(plat._is_focus_drifted(_ala("Tab A"), _ala("   ")))
                self.assertTrue(plat._is_focus_drifted(_ala("Tab A"), _ala("\u280b")))
                self.assertTrue(plat._is_focus_drifted(_ala("[1/2] \u280b work"), _ala("[2/2] \u280b work")))
                self.assertFalse(plat._is_focus_drifted(_ala("[1/2] \u280b work"), _ala("[1/2] \u2819 work")))

                # Token-based truth table: matching token allows status change; losing/gaining token fails closed
                self.assertFalse(plat._is_focus_drifted(_ala("\u280b work [#a1b2c3]"), _ala("\u2819 other [#A1B2C3]")))
                self.assertTrue(plat._is_focus_drifted(_ala("work [#a1b2c3]"), _ala("work")))
                self.assertTrue(plat._is_focus_drifted(_ala("work [#a1b2c3]"), _ala("")))
                self.assertTrue(plat._is_focus_drifted(_ala("work"), _ala("work [#a1b2c3]")))

                # Origin without valid identity (empty / whitespace / pure spinner / elevation-only) stays allowed
                for untitled in ("", "   ", "\u280b", "Administrator: "):
                    self.assertFalse(plat._is_focus_drifted(_ala(untitled), _ala("")))
                    self.assertFalse(plat._is_focus_drifted(_ala(untitled), _ala("Tab B")))

                # Secondary Ghostty fallback shares the exact same truth table
                def _p2(title: str) -> ForegroundWindow:
                    return ForegroundWindow(
                        hwnd=202,
                        process="Ghostty",
                        title=title,
                        bundle_id=GHOSTTY_BUNDLE_ID,
                        pid=9002,
                        ax_trusted=True,
                        app_instances=2,
                        ghostty_window_fallback=True,
                        raw_ax_title=title,
                    )

                self.assertTrue(plat._is_focus_drifted(_p2("Tab A"), _p2("")))
                self.assertTrue(plat._is_focus_drifted(_p2("Tab A"), _p2("\u280b")))
                self.assertTrue(plat._is_focus_drifted(_p2("work [#deadbeef]"), _p2("work")))
                self.assertFalse(plat._is_focus_drifted(_p2("\u280b work [#deadbeef]"), _p2("\u2819 next [#DEADBEEF]")))
                self.assertFalse(plat._is_focus_drifted(_p2("\u280b"), _p2("Tab B")))
            finally:
                plat.close()

    def test_wave1b_macos_claude_desktop_page_url_drift_guard(self) -> None:
        """Wave 1B (M3): Claude Desktop same-hwnd cloud /chat/<id> and canonical local page_url drift guard."""
        with tempfile.TemporaryDirectory() as td:
            plat = MacOSPlatform(
                Config(), env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}, cache_dir=Path(td) / "c_w1b_m3"
            )
            try:
                def _claude(page_url: str, title: str = "Claude") -> ForegroundWindow:
                    return ForegroundWindow(
                        hwnd=707,
                        process="Claude",
                        title=title,
                        bundle_id="com.anthropic.claudefordesktop",
                        pid=5555,
                        ax_trusted=True,
                        page_url=page_url,
                    )

                # Cloud /chat/a -> /chat/b blocked; canonical same chat allowed (origin & trailing slash)
                self.assertTrue(
                    plat._is_focus_drifted(
                        _claude("https://claude.ai/chat/aaa"),
                        _claude("https://claude.ai/chat/bbb"),
                    )
                )
                self.assertFalse(
                    plat._is_focus_drifted(
                        _claude("https://claude.ai/chat/aaa"),
                        _claude("app://localhost/chat/AAA/"),
                    )
                )
                # Concrete origin /chat/a -> empty, about:rejected, or /new fails closed
                for bad_cur in ("", "about:rejected", "https://claude.ai/new", "https://evil.example/chat/aaa"):
                    self.assertTrue(
                        plat._is_focus_drifted(_claude("https://claude.ai/chat/aaa"), _claude(bad_cur)),
                        f"expected drift for current page_url={bad_cur!r}",
                    )

                # Origin empty / about:rejected / non-session (/new, /, /settings) does not false-kill
                for non_session_orig in (
                    "",
                    "about:rejected",
                    "https://claude.ai/new",
                    "https://claude.ai/",
                    "https://claude.ai/settings",
                ):
                    self.assertFalse(
                        plat._is_focus_drifted(_claude(non_session_orig), _claude("https://claude.ai/chat/bbb")),
                        f"expected allow for origin page_url={non_session_orig!r}",
                    )
                    self.assertFalse(
                        plat._is_focus_drifted(_claude(non_session_orig), _claude("about:rejected")),
                    )

                # Canonical local (kind, local_sid) equivalence: epitaxy/code, trailing slash, app:// vs https://
                uid_a = "local_c9012345-0000-4000-8000-000000000000"
                uid_b = "local_d9012345-0000-4000-8000-000000000000"
                self.assertFalse(
                    plat._is_focus_drifted(
                        _claude(f"app://localhost/epitaxy/{uid_a}"),
                        _claude(f"https://claude.ai/code/{uid_a}/"),
                    )
                )
                self.assertTrue(
                    plat._is_focus_drifted(
                        _claude(f"app://localhost/code/{uid_a}"),
                        _claude(f"app://localhost/code/{uid_b}"),
                    )
                )
                self.assertTrue(
                    plat._is_focus_drifted(
                        _claude(f"app://localhost/cowork/{uid_a}"),
                        _claude("https://claude.ai/chat/aaa"),
                    )
                )

                # Non-Claude GUI same-hwnd early return remains unaffected
                notes_a = ForegroundWindow(hwnd=808, process="Notes", title="Note A", bundle_id="com.apple.Notes", page_url="https://claude.ai/chat/aaa")
                notes_b = ForegroundWindow(hwnd=808, process="Notes", title="Note B", bundle_id="com.apple.Notes", page_url="https://claude.ai/chat/bbb")
                self.assertFalse(plat._is_focus_drifted(notes_a, notes_b))

                # End-to-end deliver_text blocks Claude Desktop cloud /chat/a -> /chat/b even without same_window_verifier
                copied: list[str] = []
                plat.beep = lambda _k: None  # type: ignore[method-assign]
                with (
                    mock.patch.object(plat, "_query_paste_foreground_window", return_value=_claude("https://claude.ai/chat/bbb")),
                    mock.patch.object(plat, "_copy_to_clipboard", side_effect=lambda s: copied.append(s) or True),
                    mock.patch.object(plat, "_post_cmd_v", side_effect=AssertionError("must not paste on cloud chat switch")),
                ):
                    out = plat.deliver_text("cloud msg", seq_id=71, origin_window=_claude("https://claude.ai/chat/aaa"))
                self.assertFalse(out.pasted)
                self.assertTrue(out.clipboard)
                self.assertEqual(out.reason, "focus_changed")
                self.assertEqual(copied, ["cloud msg"])
            finally:
                plat.close()

    def test_wave1b_macos_paste_cmd_v_title_and_token_expectations(self) -> None:
        """Wave 1B (M1): mutually exclusive expect_session_token/expect_title RPC contract, P2 raw_ax_title, and focus_changed fallback."""
        with tempfile.TemporaryDirectory() as td:
            plat = MacOSPlatform(
                Config(), env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}, cache_dir=Path(td) / "c_w1b_m1"
            )
            try:
                # 1) Terminal without surface_id/tty with token in raw_ax_title -> expect_session_token only (ignores tmux-appended .title)
                ala_tok = ForegroundWindow(
                    hwnd=301,
                    process="Alacritty",
                    title="work [#11111111] tmux [#22222222]",
                    bundle_id="org.alacritty",
                    raw_ax_title="\u280b work [#A1B2C3D4]",
                )
                req_tok: dict[str, Any] = {"cmd": "paste_cmd_v"}
                plat._populate_paste_expectations(req_tok, origin_window=ala_tok, expected_fg=ala_tok)
                self.assertEqual(req_tok.get("expect_session_token"), "a1b2c3d4")
                self.assertNotIn("expect_title", req_tok)

                # 2) Terminal without surface_id/tty without token -> normalized expect_title only
                ala_plain = ForegroundWindow(
                    hwnd=302,
                    process="Alacritty",
                    title="[1/2] \u280b repo-main",
                    bundle_id="org.alacritty",
                    raw_ax_title="[1/2] \u280b repo-main",
                )
                req_title: dict[str, Any] = {"cmd": "paste_cmd_v"}
                plat._populate_paste_expectations(req_title, origin_window=ala_plain, expected_fg=ala_plain)
                self.assertEqual(req_title.get("expect_title"), "[1/2] repo-main")
                self.assertNotIn("expect_session_token", req_title)

                # 3) Pure spinner or empty raw_ax_title -> neither title guard emitted
                ala_spin = ForegroundWindow(
                    hwnd=303,
                    process="Alacritty",
                    title="\u280b",
                    bundle_id="org.alacritty",
                    raw_ax_title="\u280b",
                )
                req_spin: dict[str, Any] = {"cmd": "paste_cmd_v"}
                plat._populate_paste_expectations(req_spin, origin_window=ala_spin, expected_fg=ala_spin)
                self.assertNotIn("expect_title", req_spin)
                self.assertNotIn("expect_session_token", req_spin)

                # 4) Non-terminal GUI and terminals with live surface_id/tty MUST NOT emit title guards
                gui_win = ForegroundWindow(
                    hwnd=304,
                    process="Claude",
                    title="Doc [#a1b2c3d4]",
                    bundle_id="com.anthropic.claudefordesktop",
                    raw_ax_title="Doc [#a1b2c3d4]",
                )
                term_tty = ForegroundWindow(
                    hwnd=305,
                    process="Terminal",
                    title="work [#a1b2c3d4]",
                    bundle_id=APPLE_TERMINAL_BUNDLE_ID,
                    tty="/dev/ttys003",
                    raw_ax_title="work [#a1b2c3d4]",
                )
                ghostty_surf = ForegroundWindow(
                    hwnd=306,
                    process="Ghostty",
                    title="work [#a1b2c3d4]",
                    bundle_id=GHOSTTY_BUNDLE_ID,
                    surface_id="surf-1",
                    raw_ax_title="work [#a1b2c3d4]",
                )
                for skipped in (gui_win, term_tty, ghostty_surf):
                    req_skip: dict[str, Any] = {"cmd": "paste_cmd_v"}
                    plat._populate_paste_expectations(req_skip, origin_window=skipped, expected_fg=skipped)
                    self.assertNotIn("expect_title", req_skip)
                    self.assertNotIn("expect_session_token", req_skip)

                # 5) Secondary Ghostty (ghostty_window_fallback=True): preserves raw_ax_title and emits title guard even if origin had single-tab tty
                p2_probe = _FrontmostProbeResult(
                    process="Ghostty",
                    bundle_id=GHOSTTY_BUNDLE_ID,
                    title="\u280b tab-p2",
                    pid=9002,
                    hwnd=202,
                    from_shim=True,
                    ax_trusted=True,
                    app_instances=2,
                    raw_ax_title="\u280b tab-p2",
                )
                with mock.patch.object(plat, "_query_frontmost_probe", return_value=p2_probe):
                    p2_fg = plat._query_ghostty_fallback_delivery_window()
                self.assertTrue(p2_fg.ghostty_window_fallback)
                self.assertEqual(p2_fg.raw_ax_title, "\u280b tab-p2")

                p2_orig_with_tty = plat._build_ghostty_secondary_window(
                    hwnd=202,
                    process="Ghostty",
                    title="\u280b tab-p2",
                    bundle_id=GHOSTTY_BUNDLE_ID,
                    app_pid=9002,
                    ax_trusted=True,
                    app_instances=2,
                    probe_ptys=False,
                )
                self.assertEqual(p2_orig_with_tty.raw_ax_title, "\u280b tab-p2")
                p2_orig_single_tty = ForegroundWindow(
                    hwnd=202,
                    process="Ghostty",
                    title="\u280b tab-p2",
                    bundle_id=GHOSTTY_BUNDLE_ID,
                    tty="/dev/ttys009",
                    pid=9002,
                    ax_trusted=True,
                    app_instances=2,
                    ghostty_window_fallback=True,
                    raw_ax_title="\u280b tab-p2",
                )
                req_p2: dict[str, Any] = {"cmd": "paste_cmd_v"}
                plat._populate_paste_expectations(req_p2, origin_window=p2_orig_single_tty, expected_fg=p2_fg)
                self.assertEqual(req_p2.get("expect_title"), "tab-p2")
                self.assertNotIn("expect_session_token", req_p2)

                # 6) End-to-end shim paste_clip returns focus_changed on title mismatch -> persistent clipboard fallback
                plat._has_managed_shim = lambda: True  # type: ignore[method-assign]
                plat._shim_caps = frozenset({"paste_clip"})
                plat._flush_shim_events = lambda timeout_sec=0.05: True  # type: ignore[method-assign]
                beeps: list[str] = []
                plat.beep = lambda kind: beeps.append(kind)  # type: ignore[method-assign]
                seen_rpcs: list[dict[str, Any]] = []

                def _fake_rpc(payload: dict[str, Any], *a: Any, **kw: Any) -> dict[str, Any]:
                    del a, kw
                    if payload.get("cmd") == "key_state":
                        return {"ok": True, "hotkey_held": False}
                    seen_rpcs.append(dict(payload))
                    return {
                        "ok": True,
                        "posted": False,
                        "clipboard": True,
                        "reason": "focus_changed",
                        "fg_process": "Alacritty",
                        "clipboard_seq": 99,
                    }

                plat._shim_rpc = _fake_rpc  # type: ignore[method-assign]
                with mock.patch.object(plat, "_query_paste_foreground_window", return_value=ala_plain):
                    out = plat.deliver_text("hello tab", seq_id=72, origin_window=ala_plain)
                self.assertFalse(out.pasted)
                self.assertTrue(out.clipboard)
                self.assertEqual(out.reason, "focus_changed")
                self.assertEqual(beeps, ["focus"])
                self.assertEqual(len(seen_rpcs), 1)
                self.assertEqual(seen_rpcs[0].get("expect_title"), "[1/2] repo-main")
                self.assertNotIn("expect_session_token", seen_rpcs[0])

                # 7) Swift source contract check
                swift_src = read_mac_shim_source()
                self.assertIn("expect_session_token", swift_src)
                self.assertIn("expect_title", swift_src)
                self.assertIn("normalizeTerminalTitleForDrift", swift_src)
                self.assertIn("extractTitleSessionToken", swift_src)
                self.assertIn("matchesPasteTitleExpectation", swift_src)
            finally:
                plat.close()

    def test_macos_dedicated_ssh_client_title_drift_and_paste_guard(self) -> None:
        """macOS dedicated SSH clients (e.g. Termius) enforce title drift and emit expect_title/expect_session_token without expanding MACOS_TERMINALS."""
        with tempfile.TemporaryDirectory() as td:
            plat = MacOSPlatform(
                Config(),
                env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none", "TMUX": "/tmp/tmux-1000/default,1,0"},
                cache_dir=Path(td) / "c_ssh_guard",
            )
            try:
                orig_prod = ForegroundWindow(
                    hwnd=501,
                    process="Termius",
                    title="prod",
                    bundle_id="com.termius-dmg.mac",
                    raw_ax_title="prod",
                )
                cur_dev = ForegroundWindow(
                    hwnd=501,
                    process="Termius",
                    title="dev",
                    bundle_id="com.termius-dmg.mac",
                    raw_ax_title="dev",
                )
                self.assertFalse(plat.is_allowed_terminal(orig_prod))
                self.assertTrue(plat._is_focus_drifted(orig_prod, cur_dev))

                plat._has_managed_shim = lambda: True  # type: ignore[method-assign]
                plat._shim_caps = frozenset({"paste_clip"})
                plat._flush_shim_events = lambda timeout_sec=0.05: True  # type: ignore[method-assign]
                plat.beep = lambda kind: None  # type: ignore[method-assign]
                seen_rpcs: list[dict[str, Any]] = []

                def _fake_rpc(payload: dict[str, Any], *a: Any, **kw: Any) -> dict[str, Any]:
                    del a, kw
                    if payload.get("cmd") == "key_state":
                        return {"ok": True, "hotkey_held": False}
                    seen_rpcs.append(dict(payload))
                    if payload.get("force_clipboard_only") is True:
                        return {"ok": True, "clipboard": True, "clipboard_seq": 10}
                    return {"ok": True, "posted": True, "clipboard": True, "reason": "ok", "fg_process": "Termius"}

                plat._shim_rpc = _fake_rpc  # type: ignore[method-assign]
                with (
                    mock.patch.object(plat, "_query_paste_foreground_window", return_value=cur_dev),
                    mock.patch.object(
                        plat, "_invoke_tmux_buffer_delivery", side_effect=AssertionError("SSH client must never use local tmux")
                    ),
                ):
                    out_drift = plat.deliver_text("cmd for prod", seq_id=80, origin_window=orig_prod)
                self.assertFalse(out_drift.pasted)
                self.assertTrue(out_drift.clipboard)
                self.assertEqual(out_drift.reason, "focus_changed")
                self.assertEqual(len(seen_rpcs), 1)
                self.assertTrue(seen_rpcs[0].get("force_clipboard_only"))

                # Same tab -> sends paste_clip with expect_title="prod" and skips local $TMUX
                seen_rpcs.clear()
                with (
                    mock.patch.object(plat, "_query_paste_foreground_window", return_value=orig_prod),
                    mock.patch.object(
                        plat, "_invoke_tmux_buffer_delivery", side_effect=AssertionError("SSH client must never use local tmux")
                    ),
                ):
                    out_ok = plat.deliver_text("cmd for prod", seq_id=81, origin_window=orig_prod)
                self.assertTrue(out_ok.pasted)
                self.assertEqual(len(seen_rpcs), 1)
                self.assertEqual(seen_rpcs[0].get("expect_title"), "prod")
                self.assertNotIn("expect_session_token", seen_rpcs[0])

                # Legacy shim fg_window reply missing ax_title still populates raw_ax_title for dedicated SSH clients
                plat._shim_rpc = lambda payload, *a, **kw: {  # type: ignore[method-assign]
                    "ok": True,
                    "process": "Termius",
                    "bundle_id": "com.termius-dmg.mac",
                    "title": "prod",
                    "pid": 777,
                    "hwnd": 501,
                    "ax_trusted": True,
                }
                probe = plat._query_frontmost_probe(shim_only=True)
                self.assertEqual(probe.raw_ax_title, "prod")
            finally:
                plat.close()

    def test_iterm2_trailing_non_ascii_ws_with_session_name_no_false_drift(self) -> None:
        """iTerm2 titles with trailing NBSP / ideographic space + separate session name must not false-drift."""
        from dataclasses import replace

        from agent_voice_input.control_ipc import _has_window_fields
        from agent_voice_input.daemon_pipeline import _OriginWindowProbe
        from agent_voice_input.platform_macos import _outer_title_matches_hint

        with tempfile.TemporaryDirectory() as td:
            env = {"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}
            plat = MacOSPlatform(Config(), env=env, cache_dir=Path(td))
            try:
                for idx, title in enumerate(("proj", "proj\u00a0", "proj\u3000"), start=1):
                    with self.subTest(title=title):
                        trigger_win = ForegroundWindow(
                            hwnd=77,
                            process="iTerm2",
                            title=title,
                            bundle_id=ITERM2_BUNDLE_ID,
                            pid=808,
                            ax_trusted=True,
                            app_instances=1,
                            raw_ax_title=title,
                        )
                        osa_out = _APPLE_SEP.join(["it1", "77", "/dev/ttys015", title, "zsh", "1"]) + "\n"
                        with (
                            mock.patch(
                                "agent_voice_input.platform_macos._can_automate_bundle_without_prompt",
                                return_value=True,
                            ),
                            mock.patch.object(plat, "_which", return_value="/usr/bin/osascript"),
                            mock.patch.object(
                                plat,
                                "_run_osascript",
                                return_value=subprocess.CompletedProcess(["osascript"], 0, osa_out, ""),
                            ),
                        ):
                            resolved = plat.resolve_foreground_window(trigger_win)
                            self.assertFalse(resolved.origin_drifted)
                            self.assertEqual(resolved.tty, "/dev/ttys015")
                            self.assertEqual(resolved.title, f"{title} {title} zsh")
                            self.assertFalse(plat.origin_resolution_conflicted(trigger_win, resolved))

                            probe = _OriginWindowProbe(plat, trigger_win, seq_id=idx)
                            finalized = probe._finalize_sampled(resolved, require_identity=True)
                            self.assertFalse(finalized.origin_drifted)
                            self.assertEqual(finalized.tty, "/dev/ttys015")

                            async_checked = probe.resolve(2.0)
                            self.assertFalse(async_checked.origin_drifted)
                            self.assertEqual(async_checked.tty, "/dev/ttys015")

                # Negative control: real switch to another iTerm2 window with trailing NBSP still drifts.
                orig_nbsp = ForegroundWindow(
                    hwnd=77,
                    process="iTerm2",
                    title="proj\u00a0",
                    bundle_id=ITERM2_BUNDLE_ID,
                    pid=808,
                    ax_trusted=True,
                    app_instances=1,
                    raw_ax_title="proj\u00a0",
                )
                other_osa = _APPLE_SEP.join(["it1", "77", "/dev/ttys016", "other\u00a0", "zsh", "1"]) + "\n"
                with (
                    mock.patch(
                        "agent_voice_input.platform_macos._can_automate_bundle_without_prompt",
                        return_value=True,
                    ),
                    mock.patch.object(plat, "_which", return_value="/usr/bin/osascript"),
                    mock.patch.object(
                        plat,
                        "_run_osascript",
                        return_value=subprocess.CompletedProcess(["osascript"], 0, other_osa, ""),
                    ),
                ):
                    other_resolved = plat.resolve_foreground_window(orig_nbsp)
                    self.assertTrue(other_resolved.tty_ambiguous)
                    self.assertTrue(
                        plat.origin_resolution_conflicted(
                            orig_nbsp, replace(other_resolved, title="other\u00a0 zsh")
                        )
                    )

                # Same-rule parity: Apple Terminal, Ghostty, outer hint check, and control IPC title presence.
                at_trigger = ForegroundWindow(
                    hwnd=88,
                    process="Terminal",
                    title="proj\u00a0",
                    bundle_id=APPLE_TERMINAL_BUNDLE_ID,
                    pid=809,
                    ax_trusted=True,
                    app_instances=1,
                    raw_ax_title="proj\u00a0",
                )
                at_osa = _APPLE_SEP.join(["at1", "88", "/dev/ttys017", "proj\u00a0", "zsh", "1"]) + "\n"
                with (
                    mock.patch.object(plat, "_which", return_value="/usr/bin/osascript"),
                    mock.patch.object(
                        plat,
                        "_run_osascript",
                        return_value=subprocess.CompletedProcess(["osascript"], 0, at_osa, ""),
                    ),
                ):
                    at_resolved = plat.resolve_foreground_window(at_trigger)
                    self.assertEqual(at_resolved.title, "proj\u00a0 zsh")
                    self.assertFalse(plat.origin_resolution_conflicted(at_trigger, at_resolved))

                g_trigger = ForegroundWindow(
                    hwnd=99,
                    process="Ghostty",
                    title="proj\u3000",
                    bundle_id=GHOSTTY_BUNDLE_ID,
                    pid=810,
                    ax_trusted=True,
                    app_instances=1,
                    raw_ax_title="proj\u3000",
                )
                g_osa = _APPLE_SEP.join(["surf-1", "proj\u3000", "/dev/ttys018", "/tmp", "811", "1"]) + "\n"
                with (
                    mock.patch.object(plat, "_which", return_value="/usr/bin/osascript"),
                    mock.patch.object(
                        plat,
                        "_run_osascript",
                        return_value=subprocess.CompletedProcess(["osascript"], 0, g_osa, ""),
                    ),
                ):
                    g_resolved = plat.resolve_foreground_window(g_trigger)
                    self.assertEqual(g_resolved.title, "proj\u3000")
                    self.assertFalse(g_resolved.origin_drifted)
                    self.assertFalse(plat.origin_resolution_conflicted(g_trigger, g_resolved))

                self.assertTrue(_outer_title_matches_hint(orig_nbsp, "proj\u00a0"))
                self.assertFalse(_outer_title_matches_hint(orig_nbsp, "proj"))
                self.assertTrue(_has_window_fields({"title": "\u00a0"}))
                self.assertFalse(_has_window_fields({"title": " \t\r\n"}))
            finally:
                plat.close()

    def test_strip_term_dim_tokens_equivalence_and_origin_conflict_linear_time(self) -> None:
        import random
        import re
        from agent_voice_input import platform_macos as pmac
        from agent_voice_input.platform_macos import _strip_term_dim_tokens

        old_dim_re = re.compile(r"\s*(?:[—–-]|\s)\s*\d+\s*[×x]\s*\d+(?=\s|$)")
        samples = [
            "",
            "plain title without x",
            "tmux - bash",
            "80x24",
            " 80x24",
            "-80x24",
            "repo — 80×24",
            "repo — 80×24 — zsh",
            "repo - 120x40 tail",
            "repo 80x24 120x40 tail",
            "repo 80x24-120x40 tail",
            "repo 80x24x10",
            "repo  -  80 x 24 ",
            "repo --80x24",
            "repo - 80x24a",
            "repo x 24",
            "repo 80 x",
            "repo80x24",
            "repo – 100 × 30 – claude [#12345678]",
        ]
        for s in samples:
            self.assertEqual(_strip_term_dim_tokens(s), old_dim_re.sub("", s), msg=repr(s))

        rng = random.Random(20260301)
        pieces = [
            "",
            " ",
            "  ",
            "\t",
            "\u00a0",
            "-",
            "–",
            "—",
            "x",
            "×",
            "X",
            "0",
            "80",
            "24",
            "foo",
            "80x24",
            " - 80×24",
            " -- ",
        ]
        for _ in range(2_000):
            s = "".join(rng.choices(pieces, k=rng.randint(1, 12)))
            self.assertEqual(_strip_term_dim_tokens(s), old_dim_re.sub("", s), msg=repr(s))

        # Non-tail dimensions are stripped while preserving surrounding text.
        self.assertEqual(_strip_term_dim_tokens("repo — 80×24 — zsh"), "repo — zsh")
        self.assertEqual(_strip_term_dim_tokens("repo 80x24 120x40 tail"), "repo tail")

        # 4,000-char whitespace + truncated UUID title on real MacOSPlatform.origin_resolution_conflicted():
        # Old O(N^2) regex takes ~21s on 4,000 chars (guaranteeing failure against the 1.5s bound),
        # while the linear scanner stays < 2ms with ample headroom under 4-worker coverage tracing.
        # 1) both sides carry session tokens -> short-circuit without title normalization
        # 2) tmux_title_appended path -> exercises linear-time _normalize_tmux_title_for_drift
        uid_a = "550e8400-e29b-41d4-a716-"
        uid_b = "660e8400-e29b-41d4-a716-"
        pad_a = " " * (4000 - len("proj") - len(uid_a) - 3)
        long_title_a = f"proj{pad_a}{uid_a}..."
        long_title_b = f"proj{pad_a}{uid_b}..."
        self.assertEqual(len(long_title_a), 4000)

        plat = MacOSPlatform(Config())
        try:
            trig_same = ForegroundWindow(
                hwnd=1,
                process="Terminal",
                title=long_title_a,
                bundle_id=APPLE_TERMINAL_BUNDLE_ID,
                pid=101,
                ax_trusted=True,
                app_instances=1,
            )
            res_same = ForegroundWindow(
                hwnd=1,
                process="Terminal",
                title=long_title_a,
                bundle_id=APPLE_TERMINAL_BUNDLE_ID,
                pid=101,
                ax_trusted=True,
                app_instances=1,
            )
            res_diff = ForegroundWindow(
                hwnd=1,
                process="Terminal",
                title=long_title_b,
                bundle_id=APPLE_TERMINAL_BUNDLE_ID,
                pid=101,
                ax_trusted=True,
                app_instances=1,
            )
            res_no_token = ForegroundWindow(
                hwnd=1,
                process="Terminal",
                title="proj plain",
                bundle_id=APPLE_TERMINAL_BUNDLE_ID,
                pid=101,
                ax_trusted=True,
                app_instances=1,
            )

            with mock.patch.object(
                pmac,
                "_normalize_tmux_title_for_drift",
                wraps=pmac._normalize_tmux_title_for_drift,
            ) as spy_norm:
                t0 = time.perf_counter()
                self.assertFalse(plat.origin_resolution_conflicted(trig_same, res_same))
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self.assertLess(elapsed_ms, 1500.0, msg=f"ReDoS regression: {elapsed_ms:.2f}ms")
                self.assertTrue(plat.origin_resolution_conflicted(trig_same, res_diff))
                self.assertTrue(plat.origin_resolution_conflicted(trig_same, res_no_token))
                self.assertEqual(spy_norm.call_count, 0)

            # Force _normalize_tmux_title_for_drift on 4,000-char whitespace + x + truncated UUID via tmux_title_appended
            outer_pad = " " * (4000 - len("tmux ") - len(" — 80×24"))
            outer_long = f"tmux {outer_pad} — 80×24"
            self.assertEqual(len(outer_long), 4000)
            trig_tmux = ForegroundWindow(
                hwnd=2,
                process="Terminal",
                title=outer_long,
                bundle_id=APPLE_TERMINAL_BUNDLE_ID,
                pid=102,
                ax_trusted=True,
                app_instances=1,
                raw_ax_title=outer_long,
            )
            res_tmux = ForegroundWindow(
                hwnd=2,
                process="Terminal",
                title=f"{outer_long} {uid_a}...",
                bundle_id=APPLE_TERMINAL_BUNDLE_ID,
                pid=102,
                ax_trusted=True,
                app_instances=1,
                tmux_pane="%1",
                tmux_title_appended=True,
                raw_ax_title=outer_long,
            )
            t1 = time.perf_counter()
            self.assertFalse(plat.origin_resolution_conflicted(trig_tmux, res_tmux))
            tmux_elapsed_ms = (time.perf_counter() - t1) * 1000.0
            self.assertLess(tmux_elapsed_ms, 1500.0, msg=f"tmux norm regression: {tmux_elapsed_ms:.2f}ms")

            # Long whitespace followed by a failing dimension suffix (e.g. `80x24a`):
            # old regex backtracks O(N^2) (~21s on 4,000 chars); linear scanner stays well under 1.5s.
            fail_pad = " " * (4000 - len("tmux ") - len("80x24a"))
            outer_fail = f"tmux {fail_pad}80x24a"
            self.assertEqual(len(outer_fail), 4000)
            t2 = time.perf_counter()
            self.assertEqual(pmac._normalize_tmux_title_for_drift(outer_fail), "tmux 80x24a")
            fail_norm_ms = (time.perf_counter() - t2) * 1000.0
            self.assertLess(fail_norm_ms, 1500.0, msg=f"failing-suffix norm regression: {fail_norm_ms:.2f}ms")

            trig_fail = ForegroundWindow(
                hwnd=3,
                process="Terminal",
                title=outer_fail,
                bundle_id=APPLE_TERMINAL_BUNDLE_ID,
                pid=103,
                ax_trusted=True,
                app_instances=1,
                raw_ax_title=outer_fail,
            )
            res_fail = ForegroundWindow(
                hwnd=3,
                process="Terminal",
                title=f"{outer_fail} {uid_a}...",
                bundle_id=APPLE_TERMINAL_BUNDLE_ID,
                pid=103,
                ax_trusted=True,
                app_instances=1,
                tmux_pane="%2",
                tmux_title_appended=True,
                raw_ax_title=outer_fail,
            )
            t3 = time.perf_counter()
            self.assertFalse(plat.origin_resolution_conflicted(trig_fail, res_fail))
            fail_conflict_ms = (time.perf_counter() - t3) * 1000.0
            self.assertLess(fail_conflict_ms, 1500.0, msg=f"failing-suffix conflict regression: {fail_conflict_ms:.2f}ms")
        finally:
            plat.close()

    def test_append_tmux_pane_title_passes_utf8_replace_under_c_locale(self) -> None:
        """T1-2: tmux list-clients and display-message pass encoding='utf-8', errors='replace'."""
        with tempfile.TemporaryDirectory() as td:
            env = {"HOME": td, "LC_ALL": "C", "LANG": "C", "TMUX": "/tmp/tmux-501/default,1,0"}
            plat = MacOSPlatform(Config(), env=env, cache_dir=Path(td))
            try:
                seen_kwargs: list[dict[str, object]] = []

                def _fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                    seen_kwargs.append(dict(kwargs))
                    if "list-clients" in cmd:
                        return subprocess.CompletedProcess(
                            cmd, 0, "/dev/ttys001|AVI_FS|claude [#a1b2c3d4] · 中文标题\n", ""
                        )
                    return subprocess.CompletedProcess(cmd, 0, "agy [#deadbeef] · 调试会话\n", "")

                with (
                    mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                    mock.patch("agent_voice_input.platform_macos.subprocess.run", side_effect=_fake_run),
                ):
                    out1 = plat._append_tmux_pane_title("Terminal", "Terminal", APPLE_TERMINAL_BUNDLE_ID, client_tty="/dev/ttys001")
                    out2 = plat._append_tmux_pane_title("Terminal", "Terminal", APPLE_TERMINAL_BUNDLE_ID, client_tty="")
                self.assertIn("· 中文标题", out1)
                self.assertIn("· 调试会话", out2)
                self.assertEqual(len(seen_kwargs), 2)
                for kw in seen_kwargs:
                    self.assertEqual(kw.get("encoding"), "utf-8")
                    self.assertEqual(kw.get("errors"), "replace")
            finally:
                plat.close()


_FAKE_OSASCRIPT_WORKER_PY = r"""
import json
import os
import subprocess
import sys
import time

mode = os.environ.get("FAKE_OSA_MODE", "block_with_grandchild")
ready_file = os.environ.get("FAKE_OSA_READY_FILE", "")
release_file = os.environ.get("FAKE_OSA_RELEASE_FILE", "")
marker_file = os.environ.get("FAKE_OSA_MARKER_FILE", "")
done_file = os.environ.get("FAKE_OSA_DONE_FILE", "")


def _write_json_atomic(path: str, payload: dict) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    os.replace(tmp, path)


if mode == "marker":
    if marker_file:
        _write_json_atomic(marker_file, {"pid": os.getpid()})
    sys.stdout.write("unexpected\n")
    sys.stdout.flush()
    sys.exit(0)

if mode == "delayed_ok":
    if ready_file:
        _write_json_atomic(ready_file, {"pid": os.getpid(), "pgid": os.getpgrp()})
    deadline = time.monotonic() + 10.0
    while release_file and not os.path.exists(release_file) and time.monotonic() < deadline:
        time.sleep(0.01)
    if not sys.stdin.isatty():
        try:
            _ = sys.stdin.read()
        except Exception:
            pass
    sys.stdout.write("ok\n")
    sys.stdout.flush()
    sys.exit(0)

if mode == "block_solo":
    if ready_file:
        _write_json_atomic(ready_file, {"pid": os.getpid(), "pgid": os.getpgrp()})
    time.sleep(30.0)
    if done_file:
        _write_json_atomic(done_file, {"pid": os.getpid()})
    sys.exit(0)

if mode == "hold_pipe_escaped_descendant":
    escaped_code = (
        "import os, sys, time; "
        "rf = sys.argv[1]; "
        "dl = time.monotonic() + 10.0; "
        "exec('while not os.path.exists(rf) and time.monotonic() < dl: time.sleep(0.01)')"
    )
    esc = subprocess.Popen(
        [sys.executable, "-c", escaped_code, release_file],
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    if ready_file:
        _write_json_atomic(
            ready_file,
            {"pid": os.getpid(), "pgid": os.getpgrp(), "escaped_pid": esc.pid},
        )
    time.sleep(30.0)
    sys.exit(0)

gc = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(30.0)"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
try:
    if ready_file:
        _write_json_atomic(
            ready_file,
            {"pid": os.getpid(), "pgid": os.getpgrp(), "grandchild_pid": gc.pid},
        )
    time.sleep(30.0)
    if done_file:
        _write_json_atomic(done_file, {"pid": os.getpid()})
finally:
    try:
        gc.kill()
        gc.wait(timeout=1.0)
    except Exception:
        pass
"""


@unittest.skipIf(os.name == "nt", "POSIX process groups required")
class MacOSOsaScriptCancellableTests(unittest.TestCase):
    """T3-1: Cancellable process-group isolation for read-only osascript & _OriginWindowProbe."""

    @staticmethod
    def _make_fake_osascript_bin(root: Path) -> Path:
        bin_dir = root / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        worker_py = root / "fake_osascript_worker.py"
        worker_py.write_text(_FAKE_OSASCRIPT_WORKER_PY, encoding="utf-8")
        osa_sh = bin_dir / "osascript"
        osa_sh.write_text(
            f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(worker_py))} \"$@\"\n",
            encoding="utf-8",
        )
        osa_sh.chmod(0o755)
        return bin_dir

    @staticmethod
    def _wait_ready_json(path: Path, timeout: float = 5.0) -> dict[str, Any]:
        dl = time.monotonic() + timeout
        while time.monotonic() < dl:
            if path.is_file():
                try:
                    return json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    pass
            time.sleep(0.01)
        raise AssertionError(f"timed out waiting for fake osascript ready file: {path}")

    @staticmethod
    def _wait_pid_dead(pid: int, timeout: float = 5.0) -> bool:
        dl = time.monotonic() + timeout
        while time.monotonic() < dl:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            except PermissionError:
                return False
            time.sleep(0.01)
        return False

    @staticmethod
    def _cleanup_live_pids(live_pids: set[int]) -> None:
        # Only signal PIDs that were never confirmed exited in the test body.
        for pid in list(live_pids):
            if pid <= 0:
                continue
            try:
                os.kill(pid, 0)
            except OSError:
                live_pids.discard(pid)
                continue
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            live_pids.discard(pid)

    def test_osascript_cancellable_cancel_token_kills_pgroup_and_grandchild(self) -> None:
        from agent_voice_input.cancel import CancelToken

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = self._make_fake_osascript_bin(root)
            ready_file = root / "ready.json"
            done_file = root / "done.json"
            env = {
                "HOME": td,
                "PATH": str(bin_dir),
                "AGENT_VOICE_INPUT_SWIFTC": "none",
                "FAKE_OSA_MODE": "block_with_grandchild",
                "FAKE_OSA_READY_FILE": str(ready_file),
                "FAKE_OSA_DONE_FILE": str(done_file),
            }
            plat = MacOSPlatform(Config(), env=env, cache_dir=root / "cache")
            tok = CancelToken()
            box: list[Any] = []
            live_pids: set[int] = set()
            th: threading.Thread | None = None
            try:
                th = threading.Thread(
                    target=lambda: box.append(
                        plat._run_osascript(
                            ["-e", _FRONTMOST_APP_SCRIPT],
                            timeout=20.0,
                            cancel_token=tok,
                            cancellable=True,
                        )
                    ),
                    daemon=True,
                )
                th.start()
                info = self._wait_ready_json(ready_file, timeout=5.0)
                child_pid = int(info["pid"])
                pgid = int(info["pgid"])
                gc_pid = int(info["grandchild_pid"])
                live_pids.update((child_pid, gc_pid))
                self.assertEqual(pgid, child_pid)

                t0 = time.monotonic()
                tok.cancel("user_cancelled")
                th.join(timeout=5.0)
                elapsed = time.monotonic() - t0

                self.assertFalse(th.is_alive())
                self.assertEqual(box, [None])
                self.assertLess(elapsed, 2.0)
                self.assertFalse(done_file.exists())
                self.assertTrue(self._wait_pid_dead(child_pid, timeout=5.0))
                live_pids.discard(child_pid)
                self.assertTrue(self._wait_pid_dead(gc_pid, timeout=5.0))
                live_pids.discard(gc_pid)
                self.assertEqual(len(tok._hooks), 0)
                self.assertEqual(len(plat._shutdown_cancel_token._hooks), 0)
            finally:
                tok.cancel("test_cleanup")
                plat.close()
                if th is not None and th.is_alive():
                    th.join(timeout=10.0)
                self._cleanup_live_pids(live_pids)

    def test_osascript_cancellable_begin_shutdown_and_close_kill_inflight_probes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = self._make_fake_osascript_bin(root)
            for idx, trigger in enumerate(("begin_shutdown", "close")):
                ready_file = root / f"ready_{idx}.json"
                done_file = root / f"done_{idx}.json"
                env = {
                    "HOME": td,
                    "PATH": str(bin_dir),
                    "AGENT_VOICE_INPUT_SWIFTC": "none",
                    "FAKE_OSA_MODE": "block_with_grandchild",
                    "FAKE_OSA_READY_FILE": str(ready_file),
                    "FAKE_OSA_DONE_FILE": str(done_file),
                }
                plat = MacOSPlatform(Config(), env=env, cache_dir=root / f"cache_{idx}")
                box: list[Any] = []
                live_pids: set[int] = set()
                seen_timeouts: list[float] = []
                orig_run_osa = plat._run_osascript
                th: threading.Thread | None = None

                def _spy_run_osa(
                    args: list[str],
                    *,
                    timeout: float = 2.5,
                    language: str | None = None,
                    input_text: str | None = None,
                    cancel_token: Any = None,
                    cancellable: bool = False,
                    _orig: Any = orig_run_osa,
                    _seen: list[float] = seen_timeouts,
                ) -> Any:
                    _seen.append(float(timeout))
                    return _orig(
                        args,
                        timeout=timeout,
                        language=language,
                        input_text=input_text,
                        cancel_token=cancel_token,
                        cancellable=cancellable,
                    )

                try:
                    # Widen internal probe timeout to 15.0s so natural timeout can NEVER masquerade as fast cancellation.
                    with (
                        mock.patch("agent_voice_input.platform_macos._remaining_fg_timeout", return_value=15.0),
                        mock.patch.object(plat, "_run_osascript", side_effect=_spy_run_osa),
                    ):
                        if trigger == "begin_shutdown":
                            target = lambda p=plat, b=box: b.append(p._query_frontmost_probe(deadline=time.monotonic() + 20.0))
                        else:
                            target = lambda p=plat, b=box: b.append(p._query_ghostty_terminal_ex(deadline=time.monotonic() + 20.0))
                        t_start = time.monotonic()
                        th = threading.Thread(target=target, daemon=True)
                        th.start()
                        info = self._wait_ready_json(ready_file, timeout=5.0)
                        child_pid = int(info["pid"])
                        gc_pid = int(info["grandchild_pid"])
                        live_pids.update((child_pid, gc_pid))

                        t0 = time.monotonic()
                        if trigger == "begin_shutdown":
                            plat.begin_shutdown()
                        else:
                            plat.close()
                        th.join(timeout=5.0)
                        elapsed = time.monotonic() - t0
                        total_elapsed = time.monotonic() - t_start

                    self.assertFalse(th.is_alive(), trigger)
                    self.assertEqual(seen_timeouts, [15.0], trigger)
                    self.assertLess(elapsed, 2.0, trigger)
                    self.assertLess(total_elapsed, 8.0, trigger)
                    self.assertFalse(done_file.exists(), trigger)
                    if trigger == "begin_shutdown":
                        self.assertEqual(box, [_FrontmostProbeResult()])
                    else:
                        self.assertEqual(box, [("unavailable", None)])
                    self.assertTrue(self._wait_pid_dead(child_pid, timeout=5.0), trigger)
                    live_pids.discard(child_pid)
                    self.assertTrue(self._wait_pid_dead(gc_pid, timeout=5.0), trigger)
                    live_pids.discard(gc_pid)
                    self.assertEqual(len(plat._shutdown_cancel_token._hooks), 0)
                finally:
                    plat.close()
                    if th is not None and th.is_alive():
                        th.join(timeout=10.0)
                    self._cleanup_live_pids(live_pids)

    def test_osascript_cancellable_timeout_kills_pgroup_and_reaps_cleanly(self) -> None:
        from agent_voice_input.cancel import CancelToken

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = self._make_fake_osascript_bin(root)
            ready_file = root / "ready_timeout.json"
            done_file = root / "done_timeout.json"
            env = {
                "HOME": td,
                "PATH": str(bin_dir),
                "AGENT_VOICE_INPUT_SWIFTC": "none",
                "FAKE_OSA_MODE": "block_with_grandchild",
                "FAKE_OSA_READY_FILE": str(ready_file),
                "FAKE_OSA_DONE_FILE": str(done_file),
            }
            plat = MacOSPlatform(Config(), env=env, cache_dir=root / "cache")
            tok = CancelToken()
            live_pids: set[int] = set()
            try:
                # 1.5s timeout decouples POSIX Python cold-start latency from timeout target (blocked baseline = 30s).
                res = plat._run_osascript(
                    ["-e", _GHOSTTY_QUERY_SCRIPT],
                    timeout=1.5,
                    cancel_token=tok,
                    cancellable=True,
                )
                self.assertIsNone(res)
                self.assertFalse(done_file.exists())
                self.assertTrue(ready_file.is_file(), "fake osascript must have started before timeout")
                info = json.loads(ready_file.read_text(encoding="utf-8"))
                child_pid = int(info["pid"])
                gc_pid = int(info["grandchild_pid"])
                live_pids.update((child_pid, gc_pid))

                self.assertTrue(self._wait_pid_dead(child_pid, timeout=5.0))
                live_pids.discard(child_pid)
                self.assertTrue(self._wait_pid_dead(gc_pid, timeout=5.0))
                live_pids.discard(gc_pid)
                self.assertEqual(len(tok._hooks), 0)
                self.assertEqual(len(plat._shutdown_cancel_token._hooks), 0)
            finally:
                plat.close()
                self._cleanup_live_pids(live_pids)

    def test_osascript_cancellable_killpg_error_falls_back_to_proc_kill_with_bounded_drain(self) -> None:
        from agent_voice_input.cancel import CancelToken

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = self._make_fake_osascript_bin(root)
            ready_file = root / "ready_killpg_err.json"
            done_file = root / "done_killpg_err.json"
            env = {
                "HOME": td,
                "PATH": str(bin_dir),
                "AGENT_VOICE_INPUT_SWIFTC": "none",
                "FAKE_OSA_MODE": "block_solo",
                "FAKE_OSA_READY_FILE": str(ready_file),
                "FAKE_OSA_DONE_FILE": str(done_file),
            }
            plat = MacOSPlatform(Config(), env=env, cache_dir=root / "cache")
            tok = CancelToken()
            live_pids: set[int] = set()
            try:
                t0 = time.monotonic()
                with mock.patch(
                    "agent_voice_input.platform_macos.os.killpg",
                    side_effect=PermissionError("simulated killpg EPERM"),
                ):
                    res = plat._run_osascript(
                        ["-e", _FRONTMOST_APP_SCRIPT],
                        timeout=1.5,
                        cancel_token=tok,
                        cancellable=True,
                    )
                elapsed = time.monotonic() - t0
                self.assertIsNone(res)
                self.assertFalse(done_file.exists())
                self.assertLess(elapsed, 5.0)
                self.assertTrue(ready_file.is_file())
                child_pid = int(json.loads(ready_file.read_text(encoding="utf-8"))["pid"])
                live_pids.add(child_pid)
                self.assertTrue(self._wait_pid_dead(child_pid, timeout=5.0))
                live_pids.discard(child_pid)
                self.assertEqual(len(tok._hooks), 0)
                self.assertEqual(len(plat._shutdown_cancel_token._hooks), 0)
            finally:
                plat.close()
                self._cleanup_live_pids(live_pids)

    def test_osascript_cancellable_cancel_with_held_pipe_exits_within_bounded_drain(self) -> None:
        """P2-2: even if an escaped descendant keeps stdout write-end open after cancel, return within unified 0.5s drain."""
        from agent_voice_input.cancel import CancelToken

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = self._make_fake_osascript_bin(root)
            ready_file = root / "ready_held_pipe.json"
            release_file = root / "release_escaped.flag"
            env = {
                "HOME": td,
                "PATH": str(bin_dir),
                "AGENT_VOICE_INPUT_SWIFTC": "none",
                "FAKE_OSA_MODE": "hold_pipe_escaped_descendant",
                "FAKE_OSA_READY_FILE": str(ready_file),
                "FAKE_OSA_RELEASE_FILE": str(release_file),
            }
            plat = MacOSPlatform(Config(), env=env, cache_dir=root / "cache")
            tok = CancelToken()
            box: list[Any] = []
            live_pids: set[int] = set()
            th: threading.Thread | None = None
            try:
                th = threading.Thread(
                    target=lambda: box.append(
                        plat._run_osascript(
                            ["-e", _FRONTMOST_APP_SCRIPT],
                            timeout=15.0,
                            cancel_token=tok,
                            cancellable=True,
                        )
                    ),
                    daemon=True,
                )
                th.start()
                info = self._wait_ready_json(ready_file, timeout=5.0)
                child_pid = int(info["pid"])
                escaped_pid = int(info["escaped_pid"])
                live_pids.update((child_pid, escaped_pid))

                t0 = time.monotonic()
                tok.cancel("user_cancelled")
                th.join(timeout=5.0)
                elapsed = time.monotonic() - t0

                self.assertFalse(th.is_alive())
                self.assertEqual(box, [None])
                # Must cut to unified 0.5s drain rather than waiting out the 15.0s probe timeout.
                self.assertLess(elapsed, 2.0)
                self.assertTrue(self._wait_pid_dead(child_pid, timeout=5.0))
                live_pids.discard(child_pid)
                self.assertEqual(len(tok._hooks), 0)
                self.assertEqual(len(plat._shutdown_cancel_token._hooks), 0)

                release_file.write_text("go", encoding="utf-8")
                self.assertTrue(self._wait_pid_dead(escaped_pid, timeout=5.0))
                live_pids.discard(escaped_pid)
            finally:
                release_file.write_text("go", encoding="utf-8")
                tok.cancel("test_cleanup")
                plat.close()
                if th is not None and th.is_alive():
                    th.join(timeout=10.0)
                self._cleanup_live_pids(live_pids)

    def test_osascript_cancellable_pre_cancelled_does_not_spawn_subprocess(self) -> None:
        from agent_voice_input.cancel import CancelToken

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = self._make_fake_osascript_bin(root)
            marker_file = root / "spawned.json"
            env = {
                "HOME": td,
                "PATH": str(bin_dir),
                "AGENT_VOICE_INPUT_SWIFTC": "none",
                "FAKE_OSA_MODE": "marker",
                "FAKE_OSA_MARKER_FILE": str(marker_file),
            }
            plat = MacOSPlatform(Config(), env=env, cache_dir=root / "cache")
            try:
                tok = CancelToken()
                tok.cancel("already_cancelled")
                self.assertIsNone(
                    plat._run_osascript(
                        ["-e", _FRONTMOST_APP_SCRIPT],
                        timeout=5.0,
                        cancel_token=tok,
                        cancellable=True,
                    )
                )
                self.assertFalse(marker_file.exists())

                fg = plat.get_foreground_window(cancel_token=tok)
                self.assertTrue(fg.origin_drifted)
                fg_res = plat.resolve_foreground_window(None, cancel_token=tok)
                self.assertTrue(fg_res.origin_drifted)
                self.assertFalse(marker_file.exists())

                plat.begin_shutdown()
                self.assertIsNone(
                    plat._run_osascript(
                        ["-e", _FRONTMOST_AXTITLE_SCRIPT],
                        timeout=5.0,
                        cancellable=True,
                    )
                )
                self.assertFalse(marker_file.exists())
            finally:
                plat.close()

    def test_osascript_non_cancellable_side_effect_not_killed_by_cancel_or_shutdown(self) -> None:
        from agent_voice_input.cancel import CancelToken

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = self._make_fake_osascript_bin(root)
            # Verify BOTH input_text!=None (Ghostty inputText) AND input_text=None (Cmd+V keystroke) stay non-cancellable.
            for idx, (lang, inp) in enumerate((("JavaScript", "dictated text"), (None, None))):
                ready_file = root / f"ready_se_{idx}.json"
                release_file = root / f"release_se_{idx}.flag"
                env = {
                    "HOME": td,
                    "PATH": str(bin_dir),
                    "AGENT_VOICE_INPUT_SWIFTC": "none",
                    "FAKE_OSA_MODE": "delayed_ok",
                    "FAKE_OSA_READY_FILE": str(ready_file),
                    "FAKE_OSA_RELEASE_FILE": str(release_file),
                }
                plat = MacOSPlatform(Config(), env=env, cache_dir=root / f"cache_se_{idx}")
                tok = CancelToken()
                box: list[Any] = []
                live_pids: set[int] = set()
                th: threading.Thread | None = None
                try:
                    th = threading.Thread(
                        target=lambda p=plat, b=box, l=lang, i=inp, t=tok: b.append(
                            p._run_osascript(
                                ["-e", _CMD_V_SCRIPT if i is None else _GHOSTTY_INPUT_SCRIPT],
                                timeout=10.0,
                                language=l,
                                input_text=i,
                                cancel_token=t,
                                cancellable=False,
                            )
                        ),
                        daemon=True,
                    )
                    th.start()
                    info = self._wait_ready_json(ready_file, timeout=5.0)
                    child_pid = int(info["pid"])
                    live_pids.add(child_pid)

                    tok.cancel("cancelled")
                    plat.begin_shutdown()
                    # Side-effect osascript MUST remain alive until it completes on its own.
                    os.kill(child_pid, 0)
                    release_file.write_text("go", encoding="utf-8")
                    th.join(timeout=5.0)

                    self.assertFalse(th.is_alive())
                    self.assertEqual(len(box), 1)
                    self.assertIsNotNone(box[0])
                    self.assertEqual(box[0].returncode, 0)
                    self.assertEqual(box[0].stdout.strip(), "ok")
                    self.assertTrue(self._wait_pid_dead(child_pid, timeout=5.0))
                    live_pids.discard(child_pid)
                finally:
                    release_file.write_text("go", encoding="utf-8")
                    plat.close()
                    if th is not None and th.is_alive():
                        th.join(timeout=10.0)
                    self._cleanup_live_pids(live_pids)

    def test_origin_window_probe_timeout_cancels_token_and_reaps_inflight_osascript(self) -> None:
        from agent_voice_input.cancel import CancelToken
        from agent_voice_input.daemon_pipeline import _OriginWindowProbe

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = self._make_fake_osascript_bin(root)
            for idx, with_explicit_tokens in enumerate((False, True)):
                ready_file = root / f"ready_probe_{idx}.json"
                done_file = root / f"done_probe_{idx}.json"
                env = {
                    "HOME": td,
                    "PATH": str(bin_dir),
                    "AGENT_VOICE_INPUT_SWIFTC": "none",
                    "FAKE_OSA_MODE": "block_with_grandchild",
                    "FAKE_OSA_READY_FILE": str(ready_file),
                    "FAKE_OSA_DONE_FILE": str(done_file),
                }
                plat = MacOSPlatform(Config(), env=env, cache_dir=root / f"cache_probe_{idx}")
                live_pids: set[int] = set()
                seen_timeouts: list[float] = []
                orig_run_osa = plat._run_osascript
                probe: Any = None

                def _spy_run_osa(
                    args: list[str],
                    *,
                    timeout: float = 2.5,
                    language: str | None = None,
                    input_text: str | None = None,
                    cancel_token: Any = None,
                    cancellable: bool = False,
                    _orig: Any = orig_run_osa,
                    _seen: list[float] = seen_timeouts,
                ) -> Any:
                    _seen.append(float(timeout))
                    return _orig(
                        args,
                        timeout=timeout,
                        language=language,
                        input_text=input_text,
                        cancel_token=cancel_token,
                        cancellable=cancellable,
                    )

                try:
                    # Widen internal probe timeout to 15.0s so natural timeout can NEVER masquerade as active cancel.
                    with (
                        mock.patch("agent_voice_input.platform_macos._remaining_fg_timeout", return_value=15.0),
                        mock.patch.object(plat, "_run_osascript", side_effect=_spy_run_osa),
                    ):
                        origin_tok = CancelToken() if with_explicit_tokens else None
                        task_tok = CancelToken() if with_explicit_tokens else None
                        t_start = time.monotonic()
                        probe = _OriginWindowProbe(plat, None, seq_id=70 + idx, cancel_token=origin_tok)
                        info = self._wait_ready_json(ready_file, timeout=5.0)
                        child_pid = int(info["pid"])
                        gc_pid = int(info["grandchild_pid"])
                        live_pids.update((child_pid, gc_pid))

                        t0 = time.monotonic()
                        win = probe.resolve(0.05, cancel_token=task_tok)
                        self.assertTrue(win.origin_drifted)
                        self.assertTrue(probe._cancel_token.is_cancelled())
                        self.assertEqual(probe._cancel_token.reason, "timeout")
                        if origin_tok is not None:
                            self.assertTrue(origin_tok.is_cancelled())
                            self.assertEqual(origin_tok.reason, "timeout")
                        if task_tok is not None:
                            self.assertFalse(task_tok.is_cancelled())

                        self.assertIsNotNone(probe._done)
                        assert probe._done is not None
                        self.assertTrue(probe._done.wait(timeout=5.0))
                        elapsed = time.monotonic() - t0
                        total_elapsed = time.monotonic() - t_start

                    self.assertEqual(seen_timeouts, [15.0])
                    self.assertLess(elapsed, 2.0)
                    self.assertLess(total_elapsed, 8.0)
                    self.assertFalse(done_file.exists())
                    self.assertTrue(self._wait_pid_dead(child_pid, timeout=5.0))
                    live_pids.discard(child_pid)
                    self.assertTrue(self._wait_pid_dead(gc_pid, timeout=5.0))
                    live_pids.discard(gc_pid)
                finally:
                    if probe is not None:
                        probe.cancel("test_cleanup")
                    plat.close()
                    if probe is not None and probe._done is not None:
                        probe._done.wait(timeout=10.0)
                    self._cleanup_live_pids(live_pids)

    def test_deliver_text_committed_tmux_failure_during_shutdown_rechecks_fg_and_pastes(self) -> None:
        """P2-1: committed utterance whose $TMUX load-buffer fails while begin_shutdown() fires still rechecks fg and pastes."""
        from agent_voice_input.cancel import CancelToken

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = {
                "HOME": td,
                "TMUX": "/tmp/tmux-mock/default,123,0",
                "AGENT_VOICE_INPUT_SWIFTC": "none",
            }
            plat = MacOSPlatform(Config(), env=env, cache_dir=root / "cache")
            try:
                stop_evt = threading.Event()
                tok = CancelToken()
                pbcopy_texts: list[str] = []
                cmd_v_calls = [0]

                def _before_commit() -> bool:
                    return tok.is_committed() or ((not stop_evt.is_set()) and tok.try_commit())

                def _is_cancelled() -> bool:
                    return (not tok.is_committed() and stop_evt.is_set()) or tok.is_cancelled()

                def _fake_run(
                    cmd: list[str],
                    *,
                    stdin: Any = None,
                    input: Any = None,
                    capture_output: bool = False,
                    text: bool = False,
                    env: Any = None,
                    timeout: Any = None,
                    check: bool = False,
                    **kw: Any,
                ) -> subprocess.CompletedProcess[Any]:
                    del stdin, capture_output, env, timeout, check
                    exe = Path(cmd[0]).name
                    empty: Any = "" if (text or kw.get("encoding")) else b""
                    if exe == "tmux":
                        if "load-buffer" in cmd:
                            # Shutdown begins right after commit while tmux load-buffer fails.
                            stop_evt.set()
                            plat.begin_shutdown()
                            return subprocess.CompletedProcess(cmd, 1, empty, "load-buffer failed" if text else b"err")
                        return subprocess.CompletedProcess(cmd, 0, empty, empty)
                    if exe == "pbcopy":
                        raw = input.decode("utf-8") if isinstance(input, (bytes, bytearray)) else str(input or "")
                        pbcopy_texts.append(raw)
                        return subprocess.CompletedProcess(cmd, 0, empty, empty)
                    if exe == "osascript":
                        script = cmd[cmd.index("-e") + 1] if "-e" in cmd and cmd.index("-e") + 1 < len(cmd) else ""
                        if 'keystroke "v"' in script:
                            cmd_v_calls[0] += 1
                            return subprocess.CompletedProcess(cmd, 0, "", "")
                        if 'tell application "System Events"' in script:
                            return subprocess.CompletedProcess(
                                cmd,
                                0,
                                _APPLE_SEP.join(["iTerm2", ITERM2_BUNDLE_ID, "512", "claude [#abcd1234]"]) + "\n",
                                "",
                            )
                        return subprocess.CompletedProcess(cmd, 1, "", "")
                    raise AssertionError(f"unexpected cmd: {cmd}")

                origin_iterm = ForegroundWindow(0, "iTerm2", "claude [#abcd1234]", ITERM2_BUNDLE_ID, pid=512)
                with (
                    mock.patch("agent_voice_input.platform_macos.shutil.which", return_value="/usr/bin/mock"),
                    _patch_macos_subproc(_fake_run),
                ):
                    out = plat.deliver_text(
                        "已提交回退粘贴",
                        seq_id=1,
                        origin_window=origin_iterm,
                        suppress_beep=True,
                        is_cancelled=_is_cancelled,
                        before_clipboard_write=lambda: True,
                        before_commit=_before_commit,
                    )

                self.assertTrue(tok.is_committed())
                self.assertTrue(out.pasted, f"committed fallback must paste instead of degrading: {out}")
                self.assertEqual(out.reason, "ok")
                self.assertEqual(cmd_v_calls[0], 1)
                self.assertEqual(pbcopy_texts, ["已提交回退粘贴"])

                # Mirror negative check: an UNCOMMITTED delivery during shutdown MUST NOT paste (cancelled).
                tok_uncommitted = CancelToken()
                out_uncommitted = plat.deliver_text(
                    "未提交应取消",
                    seq_id=2,
                    origin_window=origin_iterm,
                    suppress_beep=True,
                    is_cancelled=lambda: (not tok_uncommitted.is_committed() and stop_evt.is_set()) or tok_uncommitted.is_cancelled(),
                    before_commit=lambda: tok_uncommitted.is_committed() or ((not stop_evt.is_set()) and tok_uncommitted.try_commit()),
                )
                self.assertFalse(out_uncommitted.pasted)
                self.assertFalse(out_uncommitted.clipboard)
                self.assertEqual(out_uncommitted.reason, "cancelled")
            finally:
                plat.close()

    def test_run_osascript_cancellable_rejects_input_text(self) -> None:
        """P2-2: cancellable=True must fail fast when input_text is passed instead of silently dropping stdin."""
        with tempfile.TemporaryDirectory() as td:
            plat = MacOSPlatform(Config(), env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}, cache_dir=Path(td) / "cache")
            try:
                with self.assertRaisesRegex(ValueError, "cancellable=True does not support input_text"):
                    plat._run_osascript(["-e", "return 1"], input_text="hello", cancellable=True)
            finally:
                plat.close()

    def test_deliver_text_pre_commit_cancel_aborts_readonly_fg_probe_and_releases_deliver_lock(self) -> None:
        """P1-2: pre-commit user cancel interrupts blocking read-only osascript in deliver_text and releases _deliver_lock."""
        from agent_voice_input.cancel import CancelToken
        from agent_voice_input.daemon import VoiceInputDaemon, _QueuedUtterance

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = self._make_fake_osascript_bin(root)
            ready_file = root / "ready_deliver.json"
            done_file = root / "done_deliver.json"
            rt_dir = root / "rt"
            rt_dir.mkdir()
            env = {
                "HOME": td,
                "AGENT_VOICE_INPUT_HOME": td,
                "PATH": str(bin_dir),
                "AGENT_VOICE_INPUT_SWIFTC": "none",
                "FAKE_OSA_MODE": "block_with_grandchild",
                "FAKE_OSA_READY_FILE": str(ready_file),
                "FAKE_OSA_DONE_FILE": str(done_file),
            }
            plat = MacOSPlatform(Config(), env=env, cache_dir=root / "cache")
            daemon = VoiceInputDaemon(
                Config(refiner=Config().refiner),
                platform=plat,
                runtime_dir=rt_dir,
                env=env,
            )
            live_pids: set[int] = set()
            seen_timeouts: list[float] = []
            orig_run_osa = plat._run_osascript

            def _spy_run_osa(
                args: list[str],
                *,
                timeout: float = 2.5,
                language: str | None = None,
                input_text: str | None = None,
                cancel_token: Any = None,
                cancellable: bool = False,
            ) -> Any:
                seen_timeouts.append(float(timeout))
                return orig_run_osa(
                    args,
                    timeout=timeout,
                    language=language,
                    input_text=input_text,
                    cancel_token=cancel_token,
                    cancellable=cancellable,
                )

            out_box: list[Any] = []
            waiter_acquired_at: list[float] = []
            deliver_th: threading.Thread | None = None
            waiter_th: threading.Thread | None = None
            try:
                origin_iterm = ForegroundWindow(0, "iTerm2", "claude [#abcd1234]", ITERM2_BUNDLE_ID, pid=512)
                task = _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="live", origin_win=origin_iterm)
                with (
                    mock.patch("agent_voice_input.platform_macos._remaining_fg_timeout", return_value=15.0),
                    mock.patch.object(plat, "_run_osascript", side_effect=_spy_run_osa),
                ):
                    deliver_th = threading.Thread(
                        target=lambda: out_box.append(
                            daemon._deliver_for_utterance(task, "取消投递前探测", origin_iterm)
                        ),
                        daemon=True,
                    )
                    deliver_th.start()
                    info = self._wait_ready_json(ready_file, timeout=5.0)
                    child_pid = int(info["pid"])
                    gc_pid = int(info["grandchild_pid"])
                    live_pids.update((child_pid, gc_pid))

                    # Confirm _deliver_lock is actively held while osascript is blocked, then queue
                    # a contender thread behind it and verify lock acquisition happens only after cancel.
                    self.assertTrue(daemon._deliver_lock.locked())

                    def _wait_deliver_lock() -> None:
                        with daemon._deliver_lock:
                            waiter_acquired_at.append(time.monotonic())

                    waiter_th = threading.Thread(target=_wait_deliver_lock, daemon=True)
                    waiter_th.start()

                    t_cancel = time.monotonic()
                    self.assertTrue(task.cancel_token.cancel("cancelled"))
                    deliver_th.join(timeout=5.0)
                    waiter_th.join(timeout=5.0)
                    cancel_elapsed = time.monotonic() - t_cancel

                self.assertFalse(deliver_th.is_alive())
                self.assertFalse(waiter_th.is_alive())
                self.assertEqual(len(out_box), 1)
                self.assertFalse(out_box[0].pasted)
                self.assertFalse(out_box[0].clipboard)
                self.assertEqual(out_box[0].reason, "cancelled")
                self.assertEqual(len(waiter_acquired_at), 1)
                self.assertGreaterEqual(waiter_acquired_at[0], t_cancel)
                self.assertLess(waiter_acquired_at[0] - t_cancel, 2.0)
                self.assertLess(cancel_elapsed, 2.0)
                self.assertEqual(seen_timeouts, [15.0])
                self.assertFalse(done_file.exists())
                self.assertTrue(self._wait_pid_dead(child_pid, timeout=5.0))
                live_pids.discard(child_pid)
                self.assertTrue(self._wait_pid_dead(gc_pid, timeout=5.0))
                live_pids.discard(gc_pid)

                # Also verify deferred_paste_direct forwards cancel_token into its live tmux fg recheck.
                ready_dp = root / "ready_dp.json"
                done_dp = root / "done_dp.json"
                plat.env["FAKE_OSA_READY_FILE"] = str(ready_dp)
                plat.env["FAKE_OSA_DONE_FILE"] = str(done_dp)
                dp_tok = CancelToken()
                dp_box: list[str] = []
                origin_tmux = ForegroundWindow(
                    hwnd=22,
                    process="Terminal",
                    title="claude [#abcd1234]",
                    bundle_id=APPLE_TERMINAL_BUNDLE_ID,
                    pid=612,
                    tty="/dev/ttys002",
                    tmux_pane="%1",
                    tmux_socket="/tmp/tmux-dp.sock",
                    app_instances=1,
                )
                with (
                    mock.patch("agent_voice_input.platform_macos._remaining_fg_timeout", return_value=15.0),
                    mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                ):
                    dp_th = threading.Thread(
                        target=lambda: dp_box.append(
                            plat.deferred_paste_direct(
                                "延迟复核取消",
                                origin_tmux,
                                seq_id=2,
                                shim_instance_id=1,
                                remaining_sec=10.0,
                                cancel_token=dp_tok,
                            )
                        ),
                        daemon=True,
                    )
                    dp_th.start()
                    info_dp = self._wait_ready_json(ready_dp, timeout=5.0)
                    dp_child = int(info_dp["pid"])
                    dp_gc = int(info_dp["grandchild_pid"])
                    live_pids.update((dp_child, dp_gc))
                    t_dp = time.monotonic()
                    dp_tok.cancel("cancelled")
                    dp_th.join(timeout=5.0)
                    dp_elapsed = time.monotonic() - t_dp
                self.assertFalse(dp_th.is_alive())
                self.assertEqual(dp_box, ["aborted"])
                self.assertLess(dp_elapsed, 2.0)
                self.assertFalse(done_dp.exists())
                self.assertTrue(self._wait_pid_dead(dp_child, timeout=5.0))
                live_pids.discard(dp_child)
                self.assertTrue(self._wait_pid_dead(dp_gc, timeout=5.0))
                live_pids.discard(dp_gc)
            finally:
                daemon.close()
                if deliver_th is not None:
                    deliver_th.join(timeout=5.0)
                if waiter_th is not None:
                    waiter_th.join(timeout=5.0)
                self._cleanup_live_pids(live_pids)

    def test_macos_clipboard_restore_window_and_current_host_only_source_contract(self) -> None:
        self.assertEqual(MACOS_CLIP_RESTORE_DELAY_SEC, 2.5)
        self.assertEqual(MacOSPlatform.clipboard_paste_settle_sec, MACOS_CLIP_RESTORE_DELAY_SEC)
        self.assertEqual(MacOSPlatform.async_clipboard_restore_sec, MACOS_CLIP_RESTORE_DELAY_SEC)
        guard_src = (
            Path(__file__).resolve().parents[1]
            / "src"
            / "agent_voice_input"
            / "mac_shim"
            / "ClipboardGuard.swift"
        ).read_text(encoding="utf-8")
        self.assertIn("static let defaultRestoreDelayMs = 2500", guard_src)
        self.assertEqual(
            guard_src.count("pb.prepareForNewContents(with: .currentHostOnly)"),
            4,
            "writeTransientDetailed + failed-write .items recovery + flushPendingRestore (.items and .clearOnly/.sensitiveClearOnly) must isolate to .currentHostOnly",
        )
        # Persistent fallback and .plainFallback restore must retain plain clearContents() (zero hidden markers)
        wf_start = guard_src.index("func writePersistentFallback(")
        wf_end = guard_src.index("func writePersistentFallbackIfWithinDeadline(")
        self.assertIn("pb.clearContents()", guard_src[wf_start:wf_end])
        self.assertNotIn(".currentHostOnly", guard_src[wf_start:wf_end])
        fr_start = guard_src.index("func flushPendingRestore()")
        pf_start = guard_src.index("case .plainFallback(", fr_start)
        pf_end = guard_src.index("case .items(", pf_start)
        self.assertIn("pb.clearContents()", guard_src[pf_start:pf_end])
        self.assertNotIn(".currentHostOnly", guard_src[pf_start:pf_end])

    def test_resume_uuidv4_short_alias_end_to_end_ghostty_jxa_and_session_conflict_decoupling(self) -> None:
        """End-to-end accident repro: agy [#id8] <-> agy --conversation=<uuidv4> pastes directly; real conflict returns session_conflict."""
        osa_bin = shutil.which("osascript")
        if not osa_bin:
            self.skipTest("osascript not available")

        uuid_v4 = "f1beb941-1111-4222-8333-444444444444"
        uuid_v7 = "f1beb941-1111-7222-8333-444444444444"
        other_v4 = "deadbeef-1111-4222-8333-444444444444"

        def _exec_stubbed_ghostty_jxa(
            osa_args: list[str],
            *,
            cur_name: str,
            cur_id: str = "surf-1",
            input_text: str = "",
            captured_inputs: list[tuple[str, str]] | None = None,
        ) -> subprocess.CompletedProcess[str]:
            # Run the REAL _GHOSTTY_INPUT_SCRIPT with a stubbed Ghostty Application() object (zero GUI side effects).
            assert osa_args[0] == "-e" and osa_args[1] == _GHOSTTY_INPUT_SCRIPT and osa_args[2] == "--"
            jxa_argv = osa_args[3:]
            wrapper = (
                "function run(argv) {\n"
                "    var __captured = [];\n"
                "    var __fakeApplication = function(bid) {\n"
                "        return {\n"
                "            running: function() { return true; },\n"
                "            frontmost: function() { return true; },\n"
                "            windows: [{}],\n"
                "            frontWindow: function() {\n"
                "                return { selectedTab: function() { return { focusedTerminal: function() {\n"
                f"                    return {{ id: function() {{ return {json.dumps(cur_id)}; }}, name: function() {{ return {json.dumps(cur_name)}; }} }};\n"
                "                } }; } };\n"
                "            },\n"
                "            terminals: { byId: function(id) { return { _id: id }; } },\n"
                "            inputText: function(txt, opts) { __captured.push([opts.to._id, txt]); }\n"
                "        };\n"
                "    };\n"
                "    var __v = (function(Application) {\n"
                f"{_GHOSTTY_INPUT_SCRIPT}\n"
                "        return run(argv);\n"
                "    })(__fakeApplication);\n"
                "    return JSON.stringify({verdict: __v, captured: __captured});\n"
                "}\n"
            )
            cp = subprocess.run(
                [osa_bin, "-l", "JavaScript", "-e", wrapper, "--", *jxa_argv],
                input=input_text,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
            )
            self.assertEqual(cp.returncode, 0, cp.stderr)
            parsed = json.loads(cp.stdout)
            if captured_inputs is not None:
                captured_inputs.extend((a, b) for a, b in parsed["captured"])
            return subprocess.CompletedProcess(["osascript"], 0, parsed["verdict"] + "\n", "")

        with tempfile.TemporaryDirectory() as td:
            plat = MacOSPlatform(Config(), env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}, cache_dir=Path(td))
            try:
                # 1. Forward accident repro: origin agy [#f1beb941] -> current agy --conversation=<uuidv4> -> direct paste!
                orig_short = ForegroundWindow(
                    101, "Ghostty", "agy [#f1beb941] · repo · task", GHOSTTY_BUNDLE_ID,
                    surface_id="surf-1", tty="/dev/ttys001", pid=900, app_instances=1,
                    raw_ax_title="agy [#f1beb941] · repo · task",
                )
                cap_fwd: list[tuple[str, str]] = []
                with (
                    mock.patch.object(
                        plat, "_run_osascript",
                        side_effect=lambda args, language="AppleScript", input_text=None, timeout=2.5: _exec_stubbed_ghostty_jxa(
                            args, cur_name=f"agy --conversation={uuid_v4}", input_text=input_text or "", captured_inputs=cap_fwd
                        ),
                    ),
                    mock.patch.object(plat, "_copy_to_clipboard", side_effect=AssertionError("must not fall back to clipboard")),
                ):
                    out_fwd = plat.deliver_text("继续修复", seq_id=1, origin_window=orig_short)
                self.assertTrue(out_fwd.pasted)
                self.assertFalse(out_fwd.clipboard)
                self.assertEqual(out_fwd.reason, "ok")
                self.assertEqual(cap_fwd, [("surf-1", "继续修复")])

                # 2. Reverse accident repro: origin agy --conversation=<uuidv4> -> current agy [#f1beb941] · repo -> direct paste!
                orig_full = ForegroundWindow(
                    101, "Ghostty", f"agy --conversation={uuid_v4}", GHOSTTY_BUNDLE_ID,
                    surface_id="surf-1", tty="/dev/ttys001", pid=900, app_instances=1,
                    raw_ax_title=f"agy --conversation={uuid_v4}",
                )
                cap_rev: list[tuple[str, str]] = []
                with (
                    mock.patch.object(
                        plat, "_run_osascript",
                        side_effect=lambda args, language="AppleScript", input_text=None, timeout=2.5: _exec_stubbed_ghostty_jxa(
                            args, cur_name="agy [#f1beb941] · repo · refreshed", input_text=input_text or "", captured_inputs=cap_rev
                        ),
                    ),
                    mock.patch.object(plat, "_copy_to_clipboard", side_effect=AssertionError("must not fall back to clipboard")),
                ):
                    out_rev = plat.deliver_text("反向也直贴", seq_id=2, origin_window=orig_full)
                self.assertTrue(out_rev.pasted)
                self.assertFalse(out_rev.clipboard)
                self.assertEqual(out_rev.reason, "ok")
                self.assertEqual(cap_rev, [("surf-1", "反向也直贴")])

                # 3. UUIDv7 or unrelated session on same surface -> real session_conflict (NOT folded to focus_changed!)
                for bad_title in (f"codex {uuid_v7}", f"agy --conversation={other_v4}"):
                    copied: list[str] = []
                    with (
                        mock.patch.object(
                            plat, "_run_osascript",
                            side_effect=lambda args, language="AppleScript", input_text=None, timeout=2.5, _t=bad_title: _exec_stubbed_ghostty_jxa(
                                args, cur_name=_t, input_text=input_text or ""
                            ),
                        ),
                        mock.patch.object(plat, "_copy_to_clipboard", side_effect=lambda t: (copied.append(t), True)[1]),
                        mock.patch.object(plat, "beep"),
                    ):
                        out_bad = plat.deliver_text("must block", seq_id=3, origin_window=orig_short)
                    self.assertFalse(out_bad.pasted)
                    self.assertTrue(out_bad.clipboard)
                    self.assertEqual(out_bad.reason, "session_conflict", msg=bad_title)
                    self.assertEqual(copied, ["must block"])

                # 4. Switching to another Ghostty surface -> still returns focus_changed!
                copied_sw: list[str] = []
                with (
                    mock.patch.object(
                        plat, "_run_osascript",
                        side_effect=lambda args, language="AppleScript", input_text=None, timeout=2.5: _exec_stubbed_ghostty_jxa(
                            args, cur_name="agy [#f1beb941]", cur_id="surf-2", input_text=input_text or ""
                        ),
                    ),
                    mock.patch.object(plat, "_copy_to_clipboard", side_effect=lambda t: (copied_sw.append(t), True)[1]),
                    mock.patch.object(plat, "beep"),
                ):
                    out_sw = plat.deliver_text("other split", seq_id=4, origin_window=orig_short)
                self.assertFalse(out_sw.pasted)
                self.assertEqual(out_sw.reason, "focus_changed")

                # 5. _classify_focus_drift: same TTY / same tmux pane token conflict -> session_conflict; pane/tab switch -> focus_changed
                from dataclasses import replace

                tmux_orig = ForegroundWindow(
                    55, "Terminal", "agy [#f1beb941] · repo", APPLE_TERMINAL_BUNDLE_ID,
                    tty="/dev/ttys001", pid=500, tmux_socket="/tmp/tmux-test", tmux_pane="%1",
                )
                tmux_same_resume = replace(tmux_orig, title=f"agy --conversation={uuid_v4}")
                tmux_diff_session = replace(tmux_orig, title="agy [#deadbeef] · repo")
                tmux_diff_pane = replace(tmux_orig, tmux_pane="%2", title="agy [#deadbeef] · repo")
                tmux_diff_tty = replace(tmux_orig, tty="/dev/ttys002", title="agy [#f1beb941] · repo")
                self.assertEqual(plat._classify_focus_drift(tmux_orig, tmux_same_resume), "")
                self.assertEqual(plat._classify_focus_drift(tmux_orig, tmux_diff_session), "session_conflict")
                self.assertEqual(plat._classify_focus_drift(tmux_orig, tmux_diff_pane), "focus_changed")
                self.assertEqual(plat._classify_focus_drift(tmux_orig, tmux_diff_tty), "focus_changed")
                # Without per-tab identity (Alacritty no tty/tmux), token mismatch stays focus_changed
                alac_a = ForegroundWindow(77, "Alacritty", "agy [#f1beb941]", "org.alacritty", pid=600)
                alac_b = ForegroundWindow(77, "Alacritty", "agy [#deadbeef]", "org.alacritty", pid=600)
                self.assertEqual(plat._classify_focus_drift(alac_a, alac_b), "focus_changed")
                # Alacritty with verified same tmux_pane (no tty) token conflict -> session_conflict
                alac_tmux_a = replace(alac_a, tmux_socket="/tmp/tmux-test", tmux_pane="%7")
                alac_tmux_b = replace(alac_b, tmux_socket="/tmp/tmux-test", tmux_pane="%7")
                self.assertEqual(plat._classify_focus_drift(alac_tmux_a, alac_tmux_b), "session_conflict")
            finally:
                plat.close()

    def test_startup_three_race_sites_allow_uuidv4_short_pair_and_reject_uuidv7_or_cross_cli(self) -> None:
        """All 3 startup race checks (_resolve_ghostty_window, origin_resolution_conflicted, _enrich_window_tmux_target) close the race."""
        uuid_v4 = "f1beb941-1111-4222-8333-444444444444"
        uuid_v7 = "f1beb941-1111-7222-8333-444444444444"
        with tempfile.TemporaryDirectory() as td:
            plat = MacOSPlatform(Config(), env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}, cache_dir=Path(td))
            try:
                # Site 1: _resolve_ghostty_window (eff_raw_ax vs q_title)
                for raw_ax, q_title, expect_drifted in (
                    ("agy [#f1beb941] · repo", f"agy --conversation={uuid_v4}", False),
                    (f"agy --conversation={uuid_v4}", "agy [#f1beb941] · repo", False),
                    ("agy [#f1beb941] · repo", f"proj | {uuid_v4}", False),
                    ("claude [#f1beb941] · repo", f"agy --conversation={uuid_v4}", True),
                    ("agy [#f1beb941] · repo", f"codex {uuid_v4}", True),
                    ("codex [#f1beb941] · repo", f"codex {uuid_v7}", True),
                ):
                    hint = ForegroundWindow(
                        101, "Ghostty", "", GHOSTTY_BUNDLE_ID, pid=901,
                        ax_trusted=True, app_instances=1, raw_ax_title=raw_ax,
                    )
                    live = ("surf-1", q_title, "/dev/ttys001", td, 955)
                    with (
                        mock.patch.object(plat, "_query_ghostty_terminal_ex", return_value=("ok_front", live)),
                        mock.patch.object(plat, "_enrich_window_tmux_target", side_effect=lambda w, **kw: w),
                    ):
                        res = plat._resolve_ghostty_window(
                            app_hwnd=101, app_name="Ghostty", win_title="", bundle_id=GHOSTTY_BUNDLE_ID,
                            app_pid=901, from_shim=True, ax_trusted=True, app_instances=1,
                            hint=hint, lightweight_origin=True, raw_ax_title=raw_ax,
                        )
                    self.assertEqual(res.origin_drifted, expect_drifted, msg=(raw_ax, q_title))

                # Site 2: origin_resolution_conflicted (trigger_win vs resolved)
                for t_title, r_title, expect_conflict in (
                    ("agy [#f1beb941] · repo", f"agy --conversation={uuid_v4}", False),
                    (f"agy --conversation={uuid_v4}", "agy [#f1beb941] · repo", False),
                    ("agy [#f1beb941] · repo", f"proj | {uuid_v4}", False),
                    ("claude [#f1beb941] · repo", f"agy --conversation={uuid_v4}", True),
                    ("agy [#f1beb941] · repo", f"codex {uuid_v4}", True),
                    ("codex [#f1beb941] · repo", f"codex {uuid_v7}", True),
                    ("agy [#f1beb941] · repo", "zsh", True),  # missing token still drifts!
                ):
                    tw = ForegroundWindow(101, "Ghostty", t_title, GHOSTTY_BUNDLE_ID, surface_id="surf-1", tty="/dev/ttys001")
                    rw = ForegroundWindow(101, "Ghostty", r_title, GHOSTTY_BUNDLE_ID, surface_id="surf-1", tty="/dev/ttys001")
                    self.assertEqual(plat.origin_resolution_conflicted(tw, rw), expect_conflict, msg=(t_title, r_title))

                # Site 3: _enrich_window_tmux_target (first_tmux_token vs pane_title_out[0])
                for w_title, first_tok, pane_title, expect_drifted in (
                    ("agy [#f1beb941] · repo", "f1beb941", f"agy --conversation={uuid_v4}", False),
                    (f"agy --conversation={uuid_v4}", uuid_v4, "agy [#f1beb941] · repo", False),
                    ("agy [#f1beb941] · repo", "f1beb941", f"proj | {uuid_v4}", False),
                    ("claude [#f1beb941] · repo", "f1beb941", f"agy --conversation={uuid_v4}", True),
                    ("codex [#f1beb941] · repo", "f1beb941", f"codex {uuid_v7}", True),
                    ("agy [#f1beb941] · repo", "f1beb941", "zsh", True),  # missing token still drifts!
                ):
                    wb = ForegroundWindow(55, "Terminal", w_title, APPLE_TERMINAL_BUNDLE_ID, tty="/dev/ttys001", pid=500)
                    def _fake_resolve(_w, deadline=None, ambiguous_out=None, pane_title_out=None, _pt=pane_title):
                        if pane_title_out is not None:
                            pane_title_out.append(_pt)
                        return "/tmp/tmux-test", "%1"
                    with mock.patch.object(plat, "_resolve_window_tmux_target", side_effect=_fake_resolve):
                        enriched = plat._enrich_window_tmux_target(wb, first_tmux_token=first_tok)
                    self.assertEqual(enriched.origin_drifted, expect_drifted, msg=(w_title, first_tok, pane_title))
            finally:
                plat.close()

    def test_tmux_outer_title_cli_word_no_pollution_and_inherited_tmux_same_tty_session_conflict(self) -> None:
        """Review fixes 5 & 6: outer CLI word must not pollute _enrich_window_tmux_target; inherited $TMUX same-TTY conflict returns session_conflict."""
        uuid_v4 = "f1beb941-1111-4222-8333-444444444444"
        with tempfile.TemporaryDirectory() as td:
            plat = MacOSPlatform(
                Config(),
                env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none", "TMUX": "/tmp/tmux-501/default,123,0"},
                cache_dir=Path(td),
            )
            try:
                # Fix 5a: _append_tmux_pane_title captures raw pane_t effective CLI on both list-clients and display-message paths
                from agent_voice_input._tmux import _TMUX_FIELD_SEP
                for client_tty, stdout_text, expected_cli in (
                    ("/dev/ttys001", f"/dev/ttys001{_TMUX_FIELD_SEP}agy [#f1beb941]\n", "agy"),
                    ("", "agy [#f1beb941]\n", "agy"),
                    ("", "[#f1beb941]\n", ""),
                ):
                    tok_out: list[str] = []
                    cli_out: list[str] = []
                    with (
                        mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                        mock.patch("subprocess.run", return_value=subprocess.CompletedProcess(["tmux"], 0, stdout_text, "")),
                    ):
                        merged = plat._append_tmux_pane_title(
                            "codex | project",
                            "Alacritty",
                            "org.alacritty",
                            client_tty=client_tty,
                            token_out=tok_out,
                            cli_out=cli_out,
                        )
                    self.assertEqual(tok_out, ["f1beb941"])
                    self.assertEqual(cli_out, [expected_cli])
                    # Concatenated outer title starts with "codex | project", keep_appended=False -> MUST NOT drift on agy UUIDv4!
                    wb = ForegroundWindow(
                        77, "Alacritty", merged, "org.alacritty", pid=600,
                        raw_ax_title="codex | project", tmux_title_appended=False,
                    )
                    def _fake_res_ok(_w, deadline=None, ambiguous_out=None, pane_title_out=None):
                        if pane_title_out is not None:
                            pane_title_out.append(f"agy --conversation={uuid_v4}")
                        return "/tmp/tmux-test", "%1"
                    with mock.patch.object(plat, "_resolve_window_tmux_target", side_effect=_fake_res_ok):
                        enriched = plat._enrich_window_tmux_target(
                            wb, first_tmux_token=tok_out[0], first_tmux_cli=cli_out[0]
                        )
                    self.assertFalse(enriched.origin_drifted, msg=(client_tty, merged, cli_out))

                # Fix 5b: real cross-CLI in pane_t (claude [#id8] -> agy UUIDv4) still drifts even under outer "agy | project"
                tok_bad: list[str] = []
                cli_bad: list[str] = []
                with (
                    mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                    mock.patch("subprocess.run", return_value=subprocess.CompletedProcess(["tmux"], 0, "claude [#f1beb941]\n", "")),
                ):
                    merged_bad = plat._append_tmux_pane_title(
                        "agy | project", "Alacritty", "org.alacritty", token_out=tok_bad, cli_out=cli_bad
                    )
                wb_bad = ForegroundWindow(77, "Alacritty", merged_bad, "org.alacritty", pid=600, raw_ax_title="agy | project")
                with mock.patch.object(
                    plat, "_resolve_window_tmux_target",
                    side_effect=lambda _w, deadline=None, ambiguous_out=None, pane_title_out=None: (
                        pane_title_out.append(f"agy --conversation={uuid_v4}") or ("/tmp/tmux-test", "%1")
                    ),
                ):
                    enriched_bad = plat._enrich_window_tmux_target(
                        wb_bad, first_tmux_token=tok_bad[0], first_tmux_cli=cli_bad[0]
                    )
                self.assertTrue(enriched_bad.origin_drifted)

                # Fix 5c: end-to-end _get_foreground_window_scoped passes cli_out from _append_tmux_pane_title to _enrich_window_tmux_target
                hint_alac = ForegroundWindow(
                    77, "Alacritty", "codex | project", "org.alacritty",
                    pid=600, ax_trusted=True, raw_ax_title="codex | project",
                )
                with (
                    mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                    mock.patch("subprocess.run", return_value=subprocess.CompletedProcess(["tmux"], 0, "agy [#f1beb941]\n", "")),
                    mock.patch.object(
                        plat, "_resolve_window_tmux_target",
                        side_effect=lambda _w, deadline=None, ambiguous_out=None, pane_title_out=None: (
                            pane_title_out.append(f"agy --conversation={uuid_v4}") or ("/tmp/tmux-test", "%9")
                        ),
                    ),
                ):
                    resolved_alac = plat._get_foreground_window_scoped(hint=hint_alac)
                self.assertEqual(resolved_alac.tmux_pane, "%9")
                self.assertFalse(resolved_alac.origin_drifted)

                # Fix 6: inherited $TMUX, no tmux_pane, raw_ax_title conflict:
                # - verified identical unambiguous tty -> session_conflict
                # - differing tty, tty_ambiguous=True, or empty tty -> focus_changed
                orig_same_tty = ForegroundWindow(
                    55, "Terminal", "agy [#f1beb941]", APPLE_TERMINAL_BUNDLE_ID,
                    tty="/dev/ttys001", pid=500, raw_ax_title="agy [#f1beb941]",
                )
                cur_same_tty = ForegroundWindow(
                    55, "Terminal", "agy [#deadbeef]", APPLE_TERMINAL_BUNDLE_ID,
                    tty="/dev/ttys001", pid=500, raw_ax_title="agy [#deadbeef]",
                )
                cur_diff_tty = ForegroundWindow(
                    55, "Terminal", "agy [#deadbeef]", APPLE_TERMINAL_BUNDLE_ID,
                    tty="/dev/ttys002", pid=500, raw_ax_title="agy [#deadbeef]",
                )
                orig_ambig_tty = ForegroundWindow(
                    55, "Terminal", "agy [#f1beb941]", APPLE_TERMINAL_BUNDLE_ID,
                    tty="/dev/ttys001", pid=500, tty_ambiguous=True, raw_ax_title="agy [#f1beb941]",
                )
                orig_no_tty = ForegroundWindow(
                    77, "Alacritty", "agy [#f1beb941]", "org.alacritty",
                    pid=600, raw_ax_title="agy [#f1beb941]",
                )
                cur_no_tty = ForegroundWindow(
                    77, "Alacritty", "agy [#deadbeef]", "org.alacritty",
                    pid=600, raw_ax_title="agy [#deadbeef]",
                )
                self.assertEqual(plat._classify_focus_drift(orig_same_tty, cur_same_tty), "session_conflict")
                self.assertEqual(plat._classify_focus_drift(orig_same_tty, cur_diff_tty), "focus_changed")
                self.assertEqual(plat._classify_focus_drift(orig_ambig_tty, cur_same_tty), "focus_changed")
                self.assertEqual(plat._classify_focus_drift(orig_no_tty, cur_no_tty), "focus_changed")
            finally:
                plat.close()

    def _make_reopen_test_platform(
        self,
        tmp: Path,
        *,
        audio_status: dict[str, Any] | None = None,
        rpc_side_effect: Any = None,
        audio_dev: str = "",
        tail_drain_sec: float = 0.0,
    ) -> MacOSPlatform:
        default_st = {
            "hal_ok": True,
            "list_complete": True,
            "has_input": True,
            "input_count": 1,
            "default_uid": "bt-freeclip:input",
            "default_name": "HUAWEI FreeClip",
            "default_name_unique": True,
            "alive_uids": ["bt-freeclip:input"],
            "uid_names": {"bt-freeclip:input": "HUAWEI FreeClip"},
            "mic_auth": "authorized",
            "has_graphic_session": True,
            "is_remote_session": False,
        }
        if audio_status is not None:
            default_st.update(audio_status)
        cfg = Config(audio=AudioConfig(tail_drain_sec=tail_drain_sec, macos_device=audio_dev))
        plat = MacOSPlatform(cfg, env={"HOME": str(tmp)}, cache_dir=tmp / "cache")
        plat._has_managed_shim = lambda: True  # type: ignore[method-assign]
        if rpc_side_effect is not None:
            plat._shim_rpc = rpc_side_effect  # type: ignore[method-assign]
        else:
            plat._shim_rpc = lambda payload, timeout_sec=0.8, **_kw: (  # type: ignore[method-assign]
                {"ok": True, "reply": True, "audio_status": dict(default_st)}
                if payload.get("cmd") == "audio_status"
                else {"ok": True}
            )
        return plat

    def test_macos_startup_soft_reopen_heals_all_zero_and_preserves_reopen_count_across_stop(self) -> None:
        """Self-heal loop + Race 1 burst all_zero gate + stop_recording() preserves reopen_count."""
        from agent_voice_input import platform_macos as mac_mod

        with tempfile.TemporaryDirectory(prefix="avi-mac-reopen-heal-") as td:
            tmp = Path(td)
            rt = tmp / "rt"
            rt.mkdir()
            pid1_file = tmp / "rec1.pid"
            # rec_1 bursts 2.5s of zeros immediately (triggers burst all_zero -> skips grace window)
            # then keeps emitting zero chunks so it looks active.
            rec1_src = (
                "import os, pathlib, time\n"
                f"pathlib.Path({str(pid1_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
                "os.write(1, b'\\x00' * 80000)\n"
                "dl = time.monotonic() + 10.0\n"
                "while time.monotonic() < dl:\n"
                "    os.write(1, b'\\x00' * 320)\n"
                "    time.sleep(0.01)\n"
            )
            # rec_2 emits 60ms leading zero deadzone + voiced audio
            rec2_src = (
                "import os, struct, time\n"
                "os.write(1, b'\\x00' * 1920)\n"
                "os.write(1, struct.pack('<1600h', *([4000 if (i % 8 < 4) else -4000 for i in range(1600)])))\n"
                "time.sleep(5.0)\n"
            )
            spawn_count = 0

            def _factory(_fmt: str, _src: str) -> list[str]:
                nonlocal spawn_count
                spawn_count += 1
                code = rec1_src if spawn_count == 1 else rec2_src
                return [sys.executable, "-u", "-c", code]

            plat = self._make_reopen_test_platform(tmp)
            plat._ff_rec = FfmpegWavRecorder(cmd_factory=_factory)
            silence_events: list[tuple[int | None, str]] = []
            plat.set_silence_alert_callback(lambda seq, st: silence_events.append((seq, st)))
            try:
                t0 = time.monotonic()
                plat.start_recording(rt, seq_id=101)
                elapsed = time.monotonic() - t0
                # Burst all_zero skipped the 0.4s grace window cleanly
                self.assertEqual(spawn_count, 2)
                self.assertTrue(plat.is_recording)
                self.assertEqual(silence_events, [])
                self.assertEqual(plat._spawning_recs, {})
                self.assertLess(elapsed, 3.0)

                # rec_1 process must be dead (zero orphans)
                pid1 = int(pid1_file.read_text(encoding="utf-8").strip())
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid1, 0)

                st_live = plat.startup_stats()
                self.assertEqual(st_live.get("reopen_count"), 1)
                self.assertFalse(st_live.get("nonzero_timeout"))
                self.assertIsNotNone(st_live.get("first_byte_ms"))
                self.assertIsNotNone(st_live.get("deadzone_ms"))
                self.assertGreaterEqual(int(st_live["deadzone_ms"]), 60)

                wav, backend = plat.stop_recording(drain=False)
                self.assertEqual(backend, "avfoundation")
                # Leading zeros trimmed -> only 1600 voiced samples (3200 bytes) + 44 header
                self.assertEqual(len(wav), 44 + 3200)
                # stop_recording() must NOT overwrite/erase reopen_count!
                st_after = plat.startup_stats()
                self.assertEqual(st_after.get("reopen_count"), 1)
                self.assertFalse(st_after.get("nonzero_timeout"))
                self.assertEqual(st_after.get("deadzone_ms"), st_live.get("deadzone_ms"))
                # Sanity check constants unchanged
                self.assertEqual(mac_mod.MACOS_STARTUP_REOPEN_MAX, 1)
            finally:
                plat.close()

    def test_macos_startup_soft_reopen_double_all_zero_degrades_gracefully_and_caps_at_two(self) -> None:
        """Both rec_1 and rec_2 all-zero -> max 2 processes, rec_2 all_zero delivered, degrades to mic_no_stream."""
        with tempfile.TemporaryDirectory(prefix="avi-mac-reopen-dbl0-") as td:
            tmp = Path(td)
            rt = tmp / "rt"
            rt.mkdir()
            zero_burst_src = (
                "import os, time\n"
                "os.write(1, b'\\x00' * 80000)\n"
                "dl = time.monotonic() + 10.0\n"
                "while time.monotonic() < dl:\n"
                "    os.write(1, b'\\x00' * 320)\n"
                "    time.sleep(0.01)\n"
            )
            spawn_count = 0

            def _factory(_fmt: str, _src: str) -> list[str]:
                nonlocal spawn_count
                spawn_count += 1
                return [sys.executable, "-u", "-c", zero_burst_src]

            plat = self._make_reopen_test_platform(tmp)
            plat._ff_rec = FfmpegWavRecorder(cmd_factory=_factory)
            silence_events: list[tuple[int | None, str]] = []
            plat.set_silence_alert_callback(lambda seq, st: silence_events.append((seq, st)))
            try:
                t0 = time.monotonic()
                plat.start_recording(rt, seq_id=202)
                elapsed = time.monotonic() - t0
                self.assertEqual(spawn_count, 2)
                self.assertLess(elapsed, 6.0)
                self.assertTrue(plat.is_recording)
                # Only rec_2's all_zero reached callback (never twice)
                self.assertEqual(silence_events, [(202, "all_zero")])
                st = plat.startup_stats()
                self.assertEqual(st.get("reopen_count"), 1)
                self.assertTrue(st.get("nonzero_timeout"))
                self.assertIsNone(st.get("deadzone_ms"))

                wav, backend = plat.stop_recording(drain=False)
                self.assertEqual(backend, "avfoundation")
                # All-zero audio preserved untrimmed (>0.5s) so pipeline classifies mic_no_stream
                self.assertGreater(len(wav), 44 + 16000)
                self.assertEqual(plat.startup_stats().get("reopen_count"), 1)
            finally:
                plat.close()

    def test_macos_startup_soft_reopen_grace_window_protects_slow_bluetooth_and_flushes_silence(self) -> None:
        """Slow-starting Bluetooth emits nonzero within 0.4s grace window -> keeps rec_1 without reopen."""
        with tempfile.TemporaryDirectory(prefix="avi-mac-reopen-grace-") as td:
            tmp = Path(td)
            rt = tmp / "rt"
            rt.mkdir()
            # Keep emitting zeros past shortened 0.15s nonzero timeout, then emit nonzero at ~0.23s (inside 0.4s grace)
            slow_bt_src = (
                "import os, struct, time\n"
                "t0 = time.monotonic()\n"
                "while time.monotonic() - t0 < 0.23:\n"
                "    os.write(1, b'\\x00' * 320)\n"
                "    time.sleep(0.01)\n"
                "os.write(1, struct.pack('<960h', *([3000 if (i % 8 < 4) else -3000 for i in range(960)])))\n"
                "time.sleep(5.0)\n"
            )
            spawn_count = 0

            def _factory(_fmt: str, _src: str) -> list[str]:
                nonlocal spawn_count
                spawn_count += 1
                return [sys.executable, "-u", "-c", slow_bt_src]

            plat = self._make_reopen_test_platform(tmp)
            plat._ff_rec = FfmpegWavRecorder(cmd_factory=_factory)
            try:
                with mock.patch("agent_voice_input.platform_macos.MACOS_STARTUP_NONZERO_TIMEOUT_SEC", 0.15):
                    plat.start_recording(rt, seq_id=301)
                self.assertEqual(spawn_count, 1)
                self.assertTrue(plat.is_recording)
                st = plat.startup_stats()
                self.assertNotIn("reopen_count", st)
                self.assertTrue(st.get("nonzero_timeout"))
                self.assertIsNotNone(st.get("deadzone_ms"))
                wav, _ = plat.stop_recording(drain=False)
                self.assertGreater(len(wav), 44)

                # Also verify: when rec_1 is kept (e.g., remaining budget < 2.5s) after burst all_zero,
                # deferred all_zero alert IS flushed to daemon callback once committed.
                burst_only_src = (
                    "import os, time\n"
                    "os.write(1, b'\\x00' * 80000)\n"
                    "dl = time.monotonic() + 5.0\n"
                    "while time.monotonic() < dl:\n"
                    "    os.write(1, b'\\x00' * 320)\n"
                    "    time.sleep(0.01)\n"
                )
                spawn_count = 0
                plat._ff_rec = FfmpegWavRecorder(
                    cmd_factory=lambda _f, _s: [sys.executable, "-u", "-c", burst_only_src]
                )
                flushed: list[tuple[int | None, str]] = []
                plat.set_silence_alert_callback(lambda seq, st_s: flushed.append((seq, st_s)))
                with (
                    mock.patch("agent_voice_input.platform_macos.MACOS_FFMPEG_STARTUP_TIMEOUT_SEC", 2.0),
                    mock.patch("agent_voice_input.platform_macos.MACOS_STARTUP_REOPEN_MIN_REMAIN_SEC", 2.5),
                ):
                    plat.start_recording(rt, seq_id=302)
                self.assertEqual(flushed, [(302, "all_zero")])
                self.assertNotIn("reopen_count", plat.startup_stats())
                plat.stop_recording(drain=False)
            finally:
                plat.close()

    def test_macos_startup_soft_reopen_live_audio_recheck_and_default_uid_refresh(self) -> None:
        """Race 2: live CoreAudio recheck fail-fast (no_mic, mic_permission, disconnect), default_uid refresh & rec_2 error attr."""
        with tempfile.TemporaryDirectory(prefix="avi-mac-reopen-r2-") as td:
            tmp = Path(td)
            rt = tmp / "rt"
            rt.mkdir()
            pid_file = tmp / "live_rec1.pid"
            burst_src = (
                "import os, pathlib, time\n"
                f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
                "os.write(1, b'\\x00' * 80000)\n"
                "dl = time.monotonic() + 10.0\n"
                "while time.monotonic() < dl:\n"
                "    os.write(1, b'\\x00' * 320)\n"
                "    time.sleep(0.01)\n"
            )
            voiced_src = (
                "import os, struct, time\n"
                "os.write(1, struct.pack('<1600h', *([3500 if (i % 8 < 4) else -3500 for i in range(1600)])))\n"
                "time.sleep(5.0)\n"
            )
            base_st = {
                "hal_ok": True,
                "list_complete": True,
                "has_input": True,
                "input_count": 1,
                "default_uid": "uid-old",
                "default_name": "Old Mic",
                "default_name_unique": True,
                "alive_uids": ["uid-old"],
                "uid_names": {"uid-old": "Old Mic"},
                "mic_auth": "authorized",
                "has_graphic_session": True,
                "is_remote_session": False,
            }

            # Case A: recheck sees has_input=False -> NoMicrophoneError, rec_1 reaped, _spawning_recs empty
            rpc_calls = 0

            def _rpc_no_mic(payload: dict[str, Any], timeout_sec: float = 0.8, **_kw: Any) -> dict[str, Any]:
                nonlocal rpc_calls
                if payload.get("cmd") != "audio_status":
                    return {"ok": True}
                rpc_calls += 1
                st = dict(base_st) if rpc_calls == 1 else {**base_st, "has_input": False, "input_count": 0, "alive_uids": []}
                return {"ok": True, "reply": True, "audio_status": st}

            plat_a = self._make_reopen_test_platform(tmp, rpc_side_effect=_rpc_no_mic)
            plat_a._ff_rec = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-u", "-c", burst_src])
            try:
                with self.assertRaises(NoMicrophoneError):
                    plat_a.start_recording(rt, seq_id=401)
                self.assertEqual(plat_a.last_audio_error, "coreaudio_no_input_device")
                self.assertEqual(plat_a._spawning_recs, {})
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(pid_file.read_text(encoding="utf-8").strip()), 0)
            finally:
                plat_a.close()

            # Case B: recheck sees mic_auth="denied" -> mic_permission, rec_1 reaped
            rpc_calls = 0

            def _rpc_denied(payload: dict[str, Any], timeout_sec: float = 0.8, **_kw: Any) -> dict[str, Any]:
                nonlocal rpc_calls
                if payload.get("cmd") != "audio_status":
                    return {"ok": True}
                rpc_calls += 1
                st = dict(base_st) if rpc_calls == 1 else {**base_st, "mic_auth": "denied"}
                return {"ok": True, "reply": True, "audio_status": st}

            plat_b = self._make_reopen_test_platform(tmp, rpc_side_effect=_rpc_denied)
            plat_b._ff_rec = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-u", "-c", burst_src])
            try:
                with self.assertRaises(MicrophoneUnavailableError) as cm_perm:
                    plat_b.start_recording(rt, seq_id=402)
                self.assertEqual(cm_perm.exception.reason_code, "mic_permission")
                self.assertEqual(plat_b.last_audio_error, "macos_mic_permission")
                self.assertEqual(plat_b._spawning_recs, {})
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(pid_file.read_text(encoding="utf-8").strip()), 0)
            finally:
                plat_b.close()

            # Case C: default_uid switches to new Bluetooth headset -> session.active_* refreshed on rec_2
            rpc_calls = 0
            spawn_n = 0

            def _rpc_bt_switch(payload: dict[str, Any], timeout_sec: float = 0.8, **_kw: Any) -> dict[str, Any]:
                nonlocal rpc_calls
                if payload.get("cmd") != "audio_status":
                    return {"ok": True}
                rpc_calls += 1
                if rpc_calls == 1:
                    return {"ok": True, "reply": True, "audio_status": dict(base_st)}
                return {
                    "ok": True,
                    "reply": True,
                    "audio_status": {
                        **base_st,
                        "default_uid": "uid-bt-new",
                        "default_name": "AirPods Pro",
                        "default_name_unique": True,
                        "alive_uids": ["uid-old", "uid-bt-new"],
                        "uid_names": {"uid-old": "Old Mic", "uid-bt-new": "AirPods Pro"},
                    },
                }

            def _factory_c(_f: str, _s: str) -> list[str]:
                nonlocal spawn_n
                spawn_n += 1
                return [sys.executable, "-u", "-c", burst_src if spawn_n == 1 else voiced_src]

            plat_c = self._make_reopen_test_platform(tmp, rpc_side_effect=_rpc_bt_switch)
            plat_c._ff_rec = FfmpegWavRecorder(cmd_factory=_factory_c)
            try:
                plat_c.start_recording(rt, seq_id=403)
                self.assertEqual(spawn_n, 2)
                self.assertIsNotNone(plat_c._cur_session)
                assert plat_c._cur_session is not None
                self.assertEqual(plat_c._cur_session.active_uid, "uid-bt-new")
                self.assertEqual(plat_c._cur_session.active_name, "AirPods Pro")
                self.assertTrue(plat_c._cur_session.active_name_unique)
                self.assertEqual(plat_c.startup_stats().get("reopen_count"), 1)
                plat_c.stop_recording(drain=False)
            finally:
                plat_c.close()

            # Case D: rec_2.start() raises non-cancel error -> exception carries startup_reopen_count=1
            spawn_n = 0

            def _factory_d(_f: str, _s: str) -> list[str]:
                nonlocal spawn_n
                spawn_n += 1
                if spawn_n == 1:
                    return [sys.executable, "-u", "-c", burst_src]
                return [sys.executable, "-u", "-c", "import sys; sys.stderr.write('Input/output error\\n'); sys.exit(1)"]

            plat_d = self._make_reopen_test_platform(tmp)
            plat_d._ff_rec = FfmpegWavRecorder(cmd_factory=_factory_d)
            try:
                with self.assertRaises(MicrophoneUnavailableError) as cm_rec2:
                    plat_d.start_recording(rt, seq_id=404)
                self.assertEqual(getattr(cm_rec2.exception, "startup_reopen_count", 0), 1)
                self.assertEqual(plat_d._spawning_recs, {})
                self.assertFalse(plat_d.is_recording)
            finally:
                plat_d.close()

            # Case E: original default device disconnected from alive_uids with no new default_uid (other input exists) -> mic_unavailable
            rpc_calls = 0

            def _rpc_disc_other(payload: dict[str, Any], timeout_sec: float = 0.8, **_kw: Any) -> dict[str, Any]:
                nonlocal rpc_calls
                if payload.get("cmd") != "audio_status":
                    return {"ok": True}
                rpc_calls += 1
                if rpc_calls == 1:
                    return {"ok": True, "reply": True, "audio_status": dict(base_st)}
                return {
                    "ok": True,
                    "reply": True,
                    "audio_status": {
                        **base_st,
                        "default_uid": "",
                        "default_name": "",
                        "default_name_unique": False,
                        "alive_uids": ["uid-other"],
                        "uid_names": {"uid-other": "USB Mic"},
                    },
                }

            plat_e = self._make_reopen_test_platform(tmp, rpc_side_effect=_rpc_disc_other)
            plat_e._ff_rec = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-u", "-c", burst_src])
            try:
                with self.assertRaises(MicrophoneUnavailableError) as cm_disc:
                    plat_e.start_recording(rt, seq_id=405)
                self.assertEqual(cm_disc.exception.reason_code, "mic_unavailable")
                self.assertEqual(plat_e.last_audio_error, "coreaudio_device_disconnected")
                self.assertEqual(plat_e._spawning_recs, {})
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(pid_file.read_text(encoding="utf-8").strip()), 0)
            finally:
                plat_e.close()

    def test_macos_startup_soft_reopen_order_y_four_races_and_unexpected_exit_guard(self) -> None:
        """Race 3 (Order Y 4 collisions: cancel, close, pending_stop, <0.02s budget) + Race 4 (expected_rec guard)."""
        from agent_voice_input.cancel import CancelToken, OperationCancelled

        with tempfile.TemporaryDirectory(prefix="avi-mac-reopen-r34-") as td:
            tmp = Path(td)
            rt = tmp / "rt"
            rt.mkdir()
            burst_src = (
                "import os, time\n"
                "os.write(1, b'\\x00' * 80000)\n"
                "dl = time.monotonic() + 10.0\n"
                "while time.monotonic() < dl:\n"
                "    os.write(1, b'\\x00' * 320)\n"
                "    time.sleep(0.01)\n"
            )
            voiced_src = (
                "import os, struct, time\n"
                "os.write(1, struct.pack('<1600h', *([3500 if (i % 8 < 4) else -3500 for i in range(1600)])))\n"
                "time.sleep(5.0)\n"
            )
            slow_zero_src = (
                "import os, time\n"
                "dl = time.monotonic() + 10.0\n"
                "while time.monotonic() < dl:\n"
                "    os.write(1, b'\\x00' * 320)\n"
                "    time.sleep(0.01)\n"
            )

            # 1a) CancelToken inside the grace-window polling loop (_rec_cond.wait after 2nd RPC)
            pid1a_file = tmp / "rec1a.pid"
            slow_zero_pid_src = (
                "import os, pathlib, time\n"
                f"pathlib.Path({str(pid1a_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
                "dl = time.monotonic() + 10.0\n"
                "while time.monotonic() < dl:\n"
                "    os.write(1, b'\\x00' * 320)\n"
                "    time.sleep(0.01)\n"
            )
            plat1 = self._make_reopen_test_platform(tmp)
            spawn_n1 = 0

            def _factory1(_f: str, _s: str) -> list[str]:
                nonlocal spawn_n1
                spawn_n1 += 1
                return [sys.executable, "-u", "-c", slow_zero_pid_src]

            plat1._ff_rec = FfmpegWavRecorder(cmd_factory=_factory1)
            tok1 = CancelToken()
            entered_grace_wait = threading.Event()
            orig_query = plat1._query_live_audio_status
            q_calls = 0

            def _hook_query_count(*a: Any, **kw: Any) -> dict[str, Any] | None:
                nonlocal q_calls
                q_calls += 1
                return orig_query(*a, **kw)

            orig_cond_wait1 = plat1._rec_cond.wait

            def _spy_grace_wait(*a: Any, **kw: Any) -> bool:
                if q_calls >= 2 and not entered_grace_wait.is_set():
                    entered_grace_wait.set()
                    threading.Thread(
                        target=lambda: tok1.cancel("grace_poll_cancel"),
                        daemon=True,
                    ).start()
                return orig_cond_wait1(*a, **kw)

            plat1._query_live_audio_status = _hook_query_count  # type: ignore[method-assign]
            try:
                with (
                    mock.patch("agent_voice_input.platform_macos.MACOS_STARTUP_NONZERO_TIMEOUT_SEC", 0.12),
                    mock.patch.object(plat1._rec_cond, "wait", side_effect=_spy_grace_wait),
                ):
                    with self.assertRaises(OperationCancelled):
                        plat1.start_recording(rt, seq_id=501, cancel_token=tok1)
                self.assertTrue(entered_grace_wait.is_set())
                self.assertEqual(spawn_n1, 1)
                self.assertEqual(plat1._spawning_recs, {})
                self.assertFalse(plat1.is_recording)
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(pid1a_file.read_text(encoding="utf-8").strip()), 0)
            finally:
                plat1.close()

            # 1b) Order Y Collision #1: CancelToken during rec_1.stop(drain_sec=0.0) -> OperationCancelled, rec_2 never started
            orig_stop_cls = FfmpegWavRecorder.stop
            plat1b = self._make_reopen_test_platform(tmp)
            spawn_n1b = 0

            def _factory1b(_f: str, _s: str) -> list[str]:
                nonlocal spawn_n1b
                spawn_n1b += 1
                return [sys.executable, "-u", "-c", burst_src]

            plat1b._ff_rec = FfmpegWavRecorder(cmd_factory=_factory1b)
            tok1b = CancelToken()
            in_stop_1b = threading.Event()
            allow_stop_1b = threading.Event()

            def _spy_stop_1b(rec_self: FfmpegWavRecorder, *, drain_sec: float = 0.0) -> bytes:
                if not in_stop_1b.is_set():
                    in_stop_1b.set()
                    allow_stop_1b.wait(timeout=3.0)
                return orig_stop_cls(rec_self, drain_sec=drain_sec)

            exc_1b: list[BaseException] = []

            def _bg_start_1b() -> None:
                try:
                    plat1b.start_recording(rt, seq_id=5011, cancel_token=tok1b)
                except BaseException as exc:
                    exc_1b.append(exc)

            try:
                with mock.patch.object(FfmpegWavRecorder, "stop", autospec=True, side_effect=_spy_stop_1b):
                    th_s1b = threading.Thread(target=_bg_start_1b, daemon=True)
                    th_s1b.start()
                    self.assertTrue(in_stop_1b.wait(timeout=3.0))
                    tok1b.cancel("cancel_during_rec1_stop")
                    allow_stop_1b.set()
                    th_s1b.join(timeout=3.0)
                self.assertEqual(len(exc_1b), 1)
                self.assertIsInstance(exc_1b[0], OperationCancelled)
                self.assertEqual(spawn_n1b, 1)
                self.assertEqual(plat1b._spawning_recs, {})
                self.assertFalse(plat1b.is_recording)
            finally:
                plat1b.close()

            # 1c) Dynamic _abort_on_cancel targeting rec_2 while rec_2.start() is blocked waiting for first byte
            rec2_pid_file = tmp / "rec2_block.pid"
            rec2_pid_tmp = tmp / "rec2_block.pid.tmp"
            rec2_block_src = (
                "import os, pathlib, time\n"
                f"p_tmp = pathlib.Path({str(rec2_pid_tmp)!r})\n"
                f"p_dst = pathlib.Path({str(rec2_pid_file)!r})\n"
                "p_tmp.write_text(str(os.getpid()), encoding='utf-8')\n"
                "os.replace(p_tmp, p_dst)\n"
                "time.sleep(15.0)\n"
            )
            plat1c = self._make_reopen_test_platform(tmp)
            spawn_n1c = 0
            created_recs_1c: list[FfmpegWavRecorder] = []
            orig_new_rec_1c = plat1c._new_recorder

            def _capture_new_rec_1c() -> Any:
                r = orig_new_rec_1c()
                created_recs_1c.append(r)
                return r

            def _factory1c(_f: str, _s: str) -> list[str]:
                nonlocal spawn_n1c
                spawn_n1c += 1
                return [sys.executable, "-u", "-c", burst_src if spawn_n1c == 1 else rec2_block_src]

            aborted_recs_1c: list[Any] = []
            orig_abort_1c = plat1c._abort_recorder

            def _spy_abort_1c(rec_obj: Any) -> None:
                aborted_recs_1c.append(rec_obj)
                orig_abort_1c(rec_obj)

            plat1c._ff_rec = FfmpegWavRecorder(cmd_factory=_factory1c)
            plat1c._new_recorder = _capture_new_rec_1c  # type: ignore[method-assign]
            plat1c._abort_recorder = _spy_abort_1c  # type: ignore[method-assign]
            tok1c = CancelToken()
            exc_1c: list[BaseException] = []

            def _bg_start_1c() -> None:
                try:
                    plat1c.start_recording(rt, seq_id=5012, cancel_token=tok1c)
                except BaseException as exc:
                    exc_1c.append(exc)

            try:
                th_s1c = threading.Thread(target=_bg_start_1c, daemon=True)
                th_s1c.start()
                dl_1c = time.monotonic() + 4.0
                while time.monotonic() < dl_1c:
                    if rec2_pid_file.is_file() and len(created_recs_1c) == 2:
                        with plat1c._rec_cond:
                            if created_recs_1c[1] in plat1c._spawning_recs.values():
                                break
                    time.sleep(0.01)
                self.assertTrue(rec2_pid_file.is_file(), "rec_2 did not start blocking before cancel")
                self.assertEqual(len(created_recs_1c), 2)
                pid2 = int(rec2_pid_file.read_text(encoding="utf-8").strip())
                t_cancel = time.monotonic()
                tok1c.cancel("cancel_during_rec2_start")
                th_s1c.join(timeout=3.0)
                cancel_elapsed = time.monotonic() - t_cancel
                self.assertFalse(th_s1c.is_alive())
                self.assertLess(cancel_elapsed, 1.5)
                self.assertEqual(len(exc_1c), 1)
                self.assertIsInstance(exc_1c[0], OperationCancelled)
                self.assertIn(created_recs_1c[1], aborted_recs_1c)
                self.assertEqual(plat1c._spawning_recs, {})
                self.assertFalse(plat1c.is_recording)
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid2, 0)
            finally:
                plat1c.close()

            # 2) Order Y Collision #3: _pending_stop_gen == start_gen during rec_1.stop(drain_sec=0.0)
            # With non-zero tail_drain_sec=0.25, must NOT start rec_2, MUST use drain_sec=0.0 on stop_recording(),
            # and MUST return exact byte-for-byte WAV matching old_wav!
            plat2 = self._make_reopen_test_platform(tmp, tail_drain_sec=0.25)
            spawn_n2 = 0

            def _factory2(_f: str, _s: str) -> list[str]:
                nonlocal spawn_n2
                spawn_n2 += 1
                return [sys.executable, "-u", "-c", burst_src]

            plat2._ff_rec = FfmpegWavRecorder(cmd_factory=_factory2)
            in_rec1_stop = threading.Event()
            allow_rec1_stop = threading.Event()
            stop_calls_drain: list[float] = []
            captured_old_wav: list[bytes] = []

            def _spy_stop(rec_self: FfmpegWavRecorder, *, drain_sec: float = 0.0) -> bytes:
                stop_calls_drain.append(drain_sec)
                first_call = not in_rec1_stop.is_set()
                if first_call:
                    in_rec1_stop.set()
                    allow_rec1_stop.wait(timeout=3.0)
                out_wav = orig_stop_cls(rec_self, drain_sec=drain_sec)
                if first_call:
                    captured_old_wav.append(out_wav)
                return out_wav

            stop_result: dict[str, Any] = {}
            start_done2 = threading.Event()

            def _bg_start2() -> None:
                try:
                    plat2.start_recording(rt, seq_id=502)
                finally:
                    start_done2.set()

            def _bg_stop2() -> None:
                wav_s, src_s = plat2.stop_recording(drain=True)
                stop_result["wav"] = wav_s
                stop_result["src"] = src_s

            try:
                with mock.patch.object(FfmpegWavRecorder, "stop", autospec=True, side_effect=_spy_stop):
                    th_start = threading.Thread(target=_bg_start2, daemon=True)
                    th_start.start()
                    self.assertTrue(in_rec1_stop.wait(timeout=3.0))
                    th_stop = threading.Thread(target=_bg_stop2, daemon=True)
                    th_stop.start()
                    # Wait until stop_recording() registers _pending_stop_gen
                    dl = time.monotonic() + 3.0
                    while time.monotonic() < dl:
                        with plat2._rec_cond:
                            if plat2._pending_stop_gen > 0:
                                break
                        time.sleep(0.005)
                    with plat2._rec_cond:
                        self.assertGreater(plat2._pending_stop_gen, 0)
                    allow_rec1_stop.set()
                    th_start.join(timeout=3.0)
                    th_stop.join(timeout=3.0)
                self.assertEqual(spawn_n2, 1)  # rec_2 was NEVER started!
                self.assertEqual(stop_result.get("src"), "avfoundation")
                # Returned exact full all-zero WAV from old_wav (no duplication or truncation)
                self.assertEqual(len(captured_old_wav), 1)
                self.assertGreater(len(captured_old_wav[0]), 44 + 16000)
                self.assertEqual(stop_result.get("wav"), captured_old_wav[0])
                # Even with tail_drain_sec=0.25, BOTH rec_1.stop and stop_recording's idempotent stop used drain_sec=0.0
                self.assertGreaterEqual(len(stop_calls_drain), 2)
                self.assertTrue(all(d == 0.0 for d in stop_calls_drain))
                self.assertEqual(plat2._spawning_recs, {})
                self.assertFalse(plat2.is_recording)
            finally:
                plat2.close()

            # 2b) Order Y Collision #2: plat.close() during rec_1.stop(drain_sec=0.0) -> clean exit without spawning rec_2
            plat2b = self._make_reopen_test_platform(tmp)
            spawn_n2b = 0

            def _factory2b(_f: str, _s: str) -> list[str]:
                nonlocal spawn_n2b
                spawn_n2b += 1
                return [sys.executable, "-u", "-c", burst_src]

            plat2b._ff_rec = FfmpegWavRecorder(cmd_factory=_factory2b)
            in_stop_2b = threading.Event()
            release_stop_2b = threading.Event()

            def _spy_stop_2b(rec_self: FfmpegWavRecorder, *, drain_sec: float = 0.0) -> bytes:
                if not in_stop_2b.is_set():
                    in_stop_2b.set()
                    release_stop_2b.wait(timeout=3.0)
                return orig_stop_cls(rec_self, drain_sec=drain_sec)

            start_exc_2b: list[BaseException] = []

            def _bg_start_2b() -> None:
                try:
                    plat2b.start_recording(rt, seq_id=5020)
                except BaseException as exc:
                    start_exc_2b.append(exc)

            try:
                with mock.patch.object(FfmpegWavRecorder, "stop", autospec=True, side_effect=_spy_stop_2b):
                    th_s2b = threading.Thread(target=_bg_start_2b, daemon=True)
                    th_s2b.start()
                    self.assertTrue(in_stop_2b.wait(timeout=3.0))
                    th_close = threading.Thread(target=plat2b.close, daemon=True)
                    th_close.start()
                    dl = time.monotonic() + 3.0
                    while time.monotonic() < dl and not plat2b._closed:
                        time.sleep(0.005)
                    self.assertTrue(plat2b._closed)
                    release_stop_2b.set()
                    th_s2b.join(timeout=3.0)
                    th_close.join(timeout=3.0)
                self.assertEqual(start_exc_2b, [])
                self.assertEqual(spawn_n2b, 1)
                self.assertEqual(plat2b._spawning_recs, {})
                self.assertFalse(plat2b.is_recording)
            finally:
                plat2b.close()

            # 3) Order Y Collision #4: budget exhausted (<0.02s remaining) after rec_1.stop() -> raises mic_no_stream
            plat3 = self._make_reopen_test_platform(tmp)
            spawn_n3 = 0

            def _factory3(_f: str, _s: str) -> list[str]:
                nonlocal spawn_n3
                spawn_n3 += 1
                return [sys.executable, "-u", "-c", burst_src]

            plat3._ff_rec = FfmpegWavRecorder(cmd_factory=_factory3)
            real_mono = time.monotonic
            clock_shift = [0.0]

            def _shifted_mono() -> float:
                return real_mono() + clock_shift[0]

            def _slow_rec1_stop(rec_self: FfmpegWavRecorder, *, drain_sec: float = 0.0) -> bytes:
                out = orig_stop_cls(rec_self, drain_sec=drain_sec)
                if clock_shift[0] == 0.0:
                    clock_shift[0] = 10.0  # simulate slow stop exhausting overall_deadline
                return out

            try:
                with (
                    mock.patch.object(FfmpegWavRecorder, "stop", autospec=True, side_effect=_slow_rec1_stop),
                    mock.patch("agent_voice_input.platform_macos.time.monotonic", side_effect=_shifted_mono),
                ):
                    with self.assertRaises(MicrophoneUnavailableError) as cm_exh:
                        plat3.start_recording(rt, seq_id=503)
                self.assertEqual(cm_exh.exception.reason_code, "mic_no_stream")
                self.assertEqual(getattr(cm_exh.exception, "startup_reopen_count", 0), 0)
                self.assertEqual(spawn_n3, 1)
                self.assertFalse(plat3.is_recording)
                self.assertEqual(plat3._spawning_recs, {})
            finally:
                plat3.close()

            # 4) Race 4: discarded rec_1 fires _on_ffmpeg_unexpected_exit(session, rec_1) -> ignored, rec_2 unharmed!
            plat4 = self._make_reopen_test_platform(tmp)
            spawn_n4 = 0
            created_recs: list[FfmpegWavRecorder] = []
            orig_new_rec = plat4._new_recorder

            def _capture_new_rec() -> Any:
                r = orig_new_rec()
                created_recs.append(r)
                return r

            def _factory4(_f: str, _s: str) -> list[str]:
                nonlocal spawn_n4
                spawn_n4 += 1
                return [sys.executable, "-u", "-c", burst_src if spawn_n4 == 1 else voiced_src]

            plat4._ff_rec = FfmpegWavRecorder(cmd_factory=_factory4)
            plat4._new_recorder = _capture_new_rec  # type: ignore[method-assign]
            lost_calls: list[int | None] = []
            plat4.set_recorder_lost_callback(lambda seq: lost_calls.append(seq))
            try:
                plat4.start_recording(rt, seq_id=504)
                self.assertEqual(len(created_recs), 2)
                rec_1, rec_2 = created_recs[0], created_recs[1]
                sess = plat4._cur_session
                self.assertIsNotNone(sess)
                assert sess is not None
                self.assertIs(sess.rec, rec_2)

                # Simulate late unexpected_exit from discarded rec_1 (both direct & while session.busy)
                plat4._on_ffmpeg_unexpected_exit(sess, rec_1)
                self.assertTrue(plat4.is_recording)
                self.assertTrue(rec_2.is_running)
                self.assertEqual(lost_calls, [])
                self.assertFalse(sess.pending_exit)

                # Even while session.busy=True, stale rec_1 must NOT set pending_exit
                with plat4._rec_cond:
                    sess.busy = True
                try:
                    plat4._on_ffmpeg_unexpected_exit(sess, rec_1)
                    self.assertFalse(sess.pending_exit)
                finally:
                    with plat4._rec_cond:
                        sess.busy = False
                        plat4._rec_cond.notify_all()

                # And if rec_1 was waiting on _spawning_recs before session.rec swapped to rec_2,
                # deterministically prove the loop-condition identity guard exits even while
                # _spawning_recs STILL holds sess.gen (zero time.sleep guesswork).
                rec_1_in_wait = threading.Event()
                rec_1_wait_done = threading.Event()
                orig_wait4 = plat4._rec_cond.wait

                def _spy_wait4(*a: Any, **kw: Any) -> bool:
                    rec_1_in_wait.set()
                    return orig_wait4(*a, **kw)

                with plat4._rec_cond:
                    plat4._spawning_recs[sess.gen] = rec_1
                    sess.rec = rec_1
                try:
                    with mock.patch.object(plat4._rec_cond, "wait", side_effect=_spy_wait4):
                        t_exit = threading.Thread(
                            target=lambda: (plat4._on_ffmpeg_unexpected_exit(sess, rec_1), rec_1_wait_done.set()),
                            daemon=True,
                        )
                        t_exit.start()
                        self.assertTrue(rec_1_in_wait.wait(timeout=2.0))
                        # Acquiring _rec_cond guarantees t_exit has released it inside orig_wait4.
                        with plat4._rec_cond:
                            # Keep sess.gen in _spawning_recs (pointing to rec_2) so ONLY session.rec != rec_1 can wake & exit!
                            sess.rec = rec_2
                            plat4._spawning_recs[sess.gen] = rec_2
                            plat4._rec_cond.notify_all()
                        self.assertTrue(rec_1_wait_done.wait(timeout=2.0))
                finally:
                    with plat4._rec_cond:
                        plat4._spawning_recs.pop(sess.gen, None)
                        plat4._rec_cond.notify_all()
                self.assertTrue(plat4.is_recording)
                self.assertTrue(rec_2.is_running)
                self.assertEqual(lost_calls, [])
                plat4.stop_recording(drain=False)
            finally:
                plat4.close()

    def test_macos_startup_soft_reopen_skip_gates_and_budget_forwarding(self) -> None:
        """All skip gates (not_determined, remote, headless, loopback, reused double, <2.5s budget) + Attempt 0/1 timeout forwarding."""
        from agent_voice_input.platform_macos import MACOS_FFMPEG_STARTUP_TIMEOUT_SEC

        with tempfile.TemporaryDirectory(prefix="avi-mac-reopen-gates-") as td:
            tmp = Path(td)
            rt = tmp / "rt"
            rt.mkdir()
            burst_src = (
                "import os, time\n"
                "os.write(1, b'\\x00' * 80000)\n"
                "dl = time.monotonic() + 10.0\n"
                "while time.monotonic() < dl:\n"
                "    os.write(1, b'\\x00' * 320)\n"
                "    time.sleep(0.01)\n"
            )
            voiced_src = (
                "import os, struct, time\n"
                "os.write(1, struct.pack('<1600h', *([3500 if (i % 8 < 4) else -3500 for i in range(1600)])))\n"
                "time.sleep(5.0)\n"
            )

            # 1) Skip gates: each must stay at exactly 1 spawn and omit reopen_count
            gate_cases: list[tuple[str, dict[str, Any], bool]] = [
                ("not_determined", {"mic_auth": "not_determined"}, False),
                ("remote_session", {"is_remote_session": True}, False),
                ("headless_session", {"has_graphic_session": False}, False),
                ("loopback", {}, True),
            ]
            for label, st_override, is_lb in gate_cases:
                spawns = 0

                def _fac(_f: str, _s: str) -> list[str]:
                    nonlocal spawns
                    spawns += 1
                    return [sys.executable, "-u", "-c", burst_src]

                plat = self._make_reopen_test_platform(tmp, audio_status=st_override)
                plat._ff_rec = FfmpegWavRecorder(cmd_factory=_fac)
                try:
                    plat.start_recording(rt, loopback=is_lb, seq_id=601)
                    self.assertEqual(spawns, 1, msg=f"skip gate failed for {label}")
                    self.assertNotIn("reopen_count", plat.startup_stats(), msg=label)
                    plat.stop_recording(drain=False)
                finally:
                    plat.close()

            # 2) Test-double identity guard: _new_recorder() returning same rec_1 skips reopen
            spawns_dup = 0
            plat_dup = self._make_reopen_test_platform(tmp)
            shared_rec = FfmpegWavRecorder(
                cmd_factory=lambda _f, _s: [sys.executable, "-u", "-c", burst_src]
            )
            orig_start = FfmpegWavRecorder.start

            def _count_start(rec_self: FfmpegWavRecorder, *a: Any, **kw: Any) -> None:
                nonlocal spawns_dup
                spawns_dup += 1
                return orig_start(rec_self, *a, **kw)

            plat_dup._new_recorder = lambda: shared_rec  # type: ignore[method-assign]
            try:
                with mock.patch.object(FfmpegWavRecorder, "start", autospec=True, side_effect=_count_start):
                    plat_dup.start_recording(rt, seq_id=602)
                self.assertEqual(spawns_dup, 1)
                self.assertNotIn("reopen_count", plat_dup.startup_stats())
                plat_dup.stop_recording(drain=False)
            finally:
                plat_dup.close()

            # 3) Budget forwarding: Attempt 0 gets exact MACOS_FFMPEG_STARTUP_TIMEOUT_SEC (6.0), Attempt 1 gets remaining (< 6.0)
            seen_timeouts: list[float] = []
            spawns_b = 0

            def _fac_b(_f: str, _s: str) -> list[str]:
                nonlocal spawns_b
                spawns_b += 1
                return [sys.executable, "-u", "-c", burst_src if spawns_b == 1 else voiced_src]

            def _spy_timeouts(rec_self: FfmpegWavRecorder, *a: Any, **kw: Any) -> None:
                seen_timeouts.append(float(kw.get("startup_timeout_sec", 0.0)))
                return orig_start(rec_self, *a, **kw)

            plat_b = self._make_reopen_test_platform(tmp)
            plat_b._ff_rec = FfmpegWavRecorder(cmd_factory=_fac_b)
            try:
                with mock.patch.object(FfmpegWavRecorder, "start", autospec=True, side_effect=_spy_timeouts):
                    plat_b.start_recording(rt, seq_id=603)
                self.assertEqual(len(seen_timeouts), 2)
                self.assertEqual(seen_timeouts[0], MACOS_FFMPEG_STARTUP_TIMEOUT_SEC)
                self.assertGreater(seen_timeouts[1], 0.0)
                self.assertLess(seen_timeouts[1], MACOS_FFMPEG_STARTUP_TIMEOUT_SEC)
                plat_b.stop_recording(drain=False)
            finally:
                plat_b.close()

    def test_macos_startup_soft_reopen_non_default_device_identity_gating(self) -> None:
        """P1-1: Non-default reopen requires unique uid_names match; numeric index / duplicate names skip; unplug raises mic_unavailable."""
        with tempfile.TemporaryDirectory(prefix="avi-mac-reopen-nondef-") as td:
            tmp = Path(td)
            rt = tmp / "rt"
            rt.mkdir()
            pid_file = tmp / "nondef_rec1.pid"
            burst_src = (
                "import os, pathlib, time\n"
                f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
                "os.write(1, b'\\x00' * 80000)\n"
                "dl = time.monotonic() + 10.0\n"
                "while time.monotonic() < dl:\n"
                "    os.write(1, b'\\x00' * 320)\n"
                "    time.sleep(0.01)\n"
            )
            voiced_src = (
                "import os, struct, time\n"
                "os.write(1, struct.pack('<1600h', *([3500 if (i % 8 < 4) else -3500 for i in range(1600)])))\n"
                "time.sleep(5.0)\n"
            )

            # 1) Unique non-default device name -> resolves locked_uid and enables soft reopen
            st_unique = {
                "default_uid": "uid-builtin",
                "default_name": "MacBook Pro Microphone",
                "default_name_unique": True,
                "input_count": 2,
                "alive_uids": ["uid-builtin", "uid-usb"],
                "uid_names": {"uid-builtin": "MacBook Pro Microphone", "uid-usb": "USB Podcast Mic"},
            }
            spawns_1 = 0

            def _fac_1(_f: str, _s: str) -> list[str]:
                nonlocal spawns_1
                spawns_1 += 1
                return [sys.executable, "-u", "-c", burst_src if spawns_1 == 1 else voiced_src]

            plat_u = self._make_reopen_test_platform(tmp, audio_status=st_unique, audio_dev="USB Podcast Mic")
            plat_u._ff_rec = FfmpegWavRecorder(cmd_factory=_fac_1)
            try:
                plat_u.start_recording(rt, seq_id=701)
                self.assertEqual(spawns_1, 2)
                self.assertEqual(plat_u.startup_stats().get("reopen_count"), 1)
                assert plat_u._cur_session is not None
                self.assertEqual(plat_u._cur_session.active_uid, "uid-usb")
                self.assertEqual(plat_u._cur_session.active_name, "USB Podcast Mic")
                self.assertTrue(plat_u._cur_session.active_name_unique)
                plat_u.stop_recording(drain=False)
            finally:
                plat_u.close()

            # 2) Numeric index ("0") -> cannot bind CoreAudio UID -> skips soft reopen
            spawns_idx = 0

            def _fac_idx(_f: str, _s: str) -> list[str]:
                nonlocal spawns_idx
                spawns_idx += 1
                return [sys.executable, "-u", "-c", burst_src]

            plat_idx = self._make_reopen_test_platform(tmp, audio_status=st_unique, audio_dev="0")
            plat_idx._ff_rec = FfmpegWavRecorder(cmd_factory=_fac_idx)
            try:
                plat_idx.start_recording(rt, seq_id=702)
                self.assertEqual(spawns_idx, 1)
                self.assertNotIn("reopen_count", plat_idx.startup_stats())
                plat_idx.stop_recording(drain=False)
            finally:
                plat_idx.close()

            # 3) Duplicate names and prefix-colliding names -> skip soft reopen
            for dup_label, dup_uid_names, dup_alive in (
                (
                    "duplicate_name",
                    {"uid-usb-1": "USB Mic", "uid-usb-2": "USB Mic"},
                    ["uid-usb-1", "uid-usb-2"],
                ),
                (
                    "prefix_collision",
                    {"uid-usb-1": "USB Mic", "uid-usb-2": "USB Mic Pro"},
                    ["uid-usb-1", "uid-usb-2"],
                ),
            ):
                spawns_dup = 0

                def _fac_dup(_f: str, _s: str) -> list[str]:
                    nonlocal spawns_dup
                    spawns_dup += 1
                    return [sys.executable, "-u", "-c", burst_src]

                plat_dup = self._make_reopen_test_platform(
                    tmp,
                    audio_status={
                        "default_uid": "uid-usb-1",
                        "default_name": "USB Mic",
                        "default_name_unique": False,
                        "input_count": 2,
                        "alive_uids": dup_alive,
                        "uid_names": dup_uid_names,
                    },
                    audio_dev="USB Mic",
                )
                plat_dup._ff_rec = FfmpegWavRecorder(cmd_factory=_fac_dup)
                try:
                    plat_dup.start_recording(rt, seq_id=703)
                    self.assertEqual(spawns_dup, 1, msg=dup_label)
                    self.assertNotIn("reopen_count", plat_dup.startup_stats(), msg=dup_label)
                    plat_dup.stop_recording(drain=False)
                finally:
                    plat_dup.close()

            # 4) Unplugging uniquely-named non-default device before recheck (while built-in remains) ->
            #    MUST fail fast with mic_unavailable (never reopen or silently switch to built-in mic)
            rpc_calls_unplug = 0
            spawns_unplug = 0

            def _rpc_unplug_nondef(payload: dict[str, Any], timeout_sec: float = 0.8, **_kw: Any) -> dict[str, Any]:
                nonlocal rpc_calls_unplug
                if payload.get("cmd") != "audio_status":
                    return {"ok": True}
                rpc_calls_unplug += 1
                base = {
                    "hal_ok": True,
                    "list_complete": True,
                    "has_input": True,
                    "mic_auth": "authorized",
                    "has_graphic_session": True,
                    "is_remote_session": False,
                }
                if rpc_calls_unplug == 1:
                    return {"ok": True, "reply": True, "audio_status": {**base, **st_unique}}
                return {
                    "ok": True,
                    "reply": True,
                    "audio_status": {
                        **base,
                        "default_uid": "uid-builtin",
                        "default_name": "MacBook Pro Microphone",
                        "default_name_unique": True,
                        "input_count": 1,
                        "alive_uids": ["uid-builtin"],
                        "uid_names": {"uid-builtin": "MacBook Pro Microphone"},
                    },
                }

            def _fac_unplug(_f: str, _s: str) -> list[str]:
                nonlocal spawns_unplug
                spawns_unplug += 1
                return [sys.executable, "-u", "-c", burst_src]

            plat_unplug = self._make_reopen_test_platform(
                tmp, rpc_side_effect=_rpc_unplug_nondef, audio_dev="USB Podcast Mic"
            )
            plat_unplug._ff_rec = FfmpegWavRecorder(cmd_factory=_fac_unplug)
            try:
                with self.assertRaises(MicrophoneUnavailableError) as cm_unplug:
                    plat_unplug.start_recording(rt, seq_id=704)
                self.assertEqual(cm_unplug.exception.reason_code, "mic_unavailable")
                self.assertEqual(plat_unplug.last_audio_error, "coreaudio_device_disconnected")
                self.assertEqual(spawns_unplug, 1)
                self.assertEqual(plat_unplug._spawning_recs, {})
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(pid_file.read_text(encoding="utf-8").strip()), 0)
            finally:
                plat_unplug.close()

            # 5) Duplicate name appearing mid-startup on recheck -> keeps rec_1 instead of ambiguous reopen
            rpc_calls_amb = 0
            spawns_amb = 0

            def _rpc_ambiguous_recheck(payload: dict[str, Any], timeout_sec: float = 0.8, **_kw: Any) -> dict[str, Any]:
                nonlocal rpc_calls_amb
                if payload.get("cmd") != "audio_status":
                    return {"ok": True}
                rpc_calls_amb += 1
                base = {
                    "hal_ok": True,
                    "list_complete": True,
                    "has_input": True,
                    "mic_auth": "authorized",
                    "has_graphic_session": True,
                    "is_remote_session": False,
                }
                if rpc_calls_amb == 1:
                    return {"ok": True, "reply": True, "audio_status": {**base, **st_unique}}
                return {
                    "ok": True,
                    "reply": True,
                    "audio_status": {
                        **base,
                        "default_uid": "uid-builtin",
                        "default_name": "MacBook Pro Microphone",
                        "default_name_unique": True,
                        "input_count": 3,
                        "alive_uids": ["uid-builtin", "uid-usb", "uid-usb-2"],
                        "uid_names": {
                            "uid-builtin": "MacBook Pro Microphone",
                            "uid-usb": "USB Podcast Mic",
                            "uid-usb-2": "USB Podcast Mic",
                        },
                    },
                }

            def _fac_amb(_f: str, _s: str) -> list[str]:
                nonlocal spawns_amb
                spawns_amb += 1
                return [sys.executable, "-u", "-c", burst_src]

            plat_amb = self._make_reopen_test_platform(
                tmp, rpc_side_effect=_rpc_ambiguous_recheck, audio_dev="USB Podcast Mic"
            )
            plat_amb._ff_rec = FfmpegWavRecorder(cmd_factory=_fac_amb)
            try:
                plat_amb.start_recording(rt, seq_id=705)
                self.assertEqual(spawns_amb, 1)
                self.assertNotIn("reopen_count", plat_amb.startup_stats())
                plat_amb.stop_recording(drain=False)
            finally:
                plat_amb.close()

    def test_macos_startup_soft_reopen_default_switch_during_stop_refreshes_rec2_uid(self) -> None:
        """P1-2: Default input switch arriving via audio_devices_changed during grace/rec_1.stop refreshes rec_2 binding."""
        with tempfile.TemporaryDirectory(prefix="avi-mac-reopen-defsw-") as td:
            tmp = Path(td)
            rt = tmp / "rt"
            rt.mkdir()
            burst_src = (
                "import os, time\n"
                "os.write(1, b'\\x00' * 80000)\n"
                "dl = time.monotonic() + 10.0\n"
                "while time.monotonic() < dl:\n"
                "    os.write(1, b'\\x00' * 320)\n"
                "    time.sleep(0.01)\n"
            )
            voiced_src = (
                "import os, struct, time\n"
                "os.write(1, struct.pack('<1600h', *([3500 if (i % 8 < 4) else -3500 for i in range(1600)])))\n"
                "time.sleep(5.0)\n"
            )
            orig_stop_cls = FfmpegWavRecorder.stop

            # Case A: Old default A disappears & new default B arrives during rec_1.stop() ->
            # Phase 2 MUST NOT destroy healthy rec_2 (bound to B)!
            spawns_a = 0

            def _fac_a(_f: str, _s: str) -> list[str]:
                nonlocal spawns_a
                spawns_a += 1
                return [sys.executable, "-u", "-c", burst_src if spawns_a == 1 else voiced_src]

            plat_a = self._make_reopen_test_platform(
                tmp,
                audio_status={
                    "default_uid": "uid-old-a",
                    "default_name": "Old Mic A",
                    "default_name_unique": True,
                    "alive_uids": ["uid-old-a"],
                    "uid_names": {"uid-old-a": "Old Mic A"},
                },
            )
            plat_a._ff_rec = FfmpegWavRecorder(cmd_factory=_fac_a)
            injected_a = [False]

            def _stop_inject_switch_a(rec_self: FfmpegWavRecorder, *, drain_sec: float = 0.0) -> bytes:
                out = orig_stop_cls(rec_self, drain_sec=drain_sec)
                if not injected_a[0]:
                    injected_a[0] = True
                    plat_a._on_shim_internal_event(
                        {
                            "event": "audio_devices_changed",
                            "hal_ok": True,
                            "list_complete": True,
                            "has_input": True,
                            "default_uid": "uid-bt-b",
                            "default_name": "AirPods B",
                            "default_name_unique": True,
                            "alive_uids": ["uid-bt-b"],
                            "uid_names": {"uid-bt-b": "AirPods B"},
                        }
                    )
                return out

            try:
                with mock.patch.object(FfmpegWavRecorder, "stop", autospec=True, side_effect=_stop_inject_switch_a):
                    plat_a.start_recording(rt, seq_id=801)
                self.assertEqual(spawns_a, 2)
                self.assertTrue(plat_a.is_recording)
                assert plat_a._cur_session is not None
                self.assertEqual(plat_a._cur_session.active_uid, "uid-bt-b")
                self.assertEqual(plat_a._cur_session.active_name, "AirPods B")
                self.assertTrue(plat_a._cur_session.active_name_unique)
                self.assertEqual(plat_a.startup_stats().get("reopen_count"), 1)
                plat_a.stop_recording(drain=False)
            finally:
                plat_a.close()

            # Case B: Both A & B alive during switch, then A unplugged AFTER commit -> B stays recording (zero false disconnect)
            spawns_b = 0

            def _fac_b(_f: str, _s: str) -> list[str]:
                nonlocal spawns_b
                spawns_b += 1
                return [sys.executable, "-u", "-c", burst_src if spawns_b == 1 else voiced_src]

            plat_b = self._make_reopen_test_platform(
                tmp,
                audio_status={
                    "default_uid": "uid-old-a",
                    "default_name": "Old Mic A",
                    "default_name_unique": True,
                    "alive_uids": ["uid-old-a"],
                    "uid_names": {"uid-old-a": "Old Mic A"},
                },
            )
            plat_b._ff_rec = FfmpegWavRecorder(cmd_factory=_fac_b)
            lost_calls_b: list[int | None] = []
            plat_b.set_recorder_lost_callback(lambda seq: lost_calls_b.append(seq))
            injected_b = [False]

            def _stop_inject_switch_b(rec_self: FfmpegWavRecorder, *, drain_sec: float = 0.0) -> bytes:
                out = orig_stop_cls(rec_self, drain_sec=drain_sec)
                if not injected_b[0]:
                    injected_b[0] = True
                    plat_b._on_shim_internal_event(
                        {
                            "event": "audio_devices_changed",
                            "hal_ok": True,
                            "list_complete": True,
                            "has_input": True,
                            "default_uid": "uid-bt-b",
                            "default_name": "AirPods B",
                            "default_name_unique": True,
                            "alive_uids": ["uid-old-a", "uid-bt-b"],
                            "uid_names": {"uid-old-a": "Old Mic A", "uid-bt-b": "AirPods B"},
                        }
                    )
                return out

            try:
                with mock.patch.object(FfmpegWavRecorder, "stop", autospec=True, side_effect=_stop_inject_switch_b):
                    plat_b.start_recording(rt, seq_id=802)
                assert plat_b._cur_session is not None
                self.assertEqual(plat_b._cur_session.active_uid, "uid-bt-b")
                # Now unplug old device A -> must NOT kill active recording on B!
                plat_b._on_shim_internal_event(
                    {
                        "event": "audio_devices_changed",
                        "hal_ok": True,
                        "list_complete": True,
                        "has_input": True,
                        "default_uid": "uid-bt-b",
                        "default_name": "AirPods B",
                        "default_name_unique": True,
                        "alive_uids": ["uid-bt-b"],
                        "uid_names": {"uid-bt-b": "AirPods B"},
                    }
                )
                self.assertTrue(plat_b.is_recording)
                self.assertEqual(lost_calls_b, [])
                plat_b.stop_recording(drain=False)
            finally:
                plat_b.close()

    def test_macos_startup_soft_reopen_recheck_hal_error_and_pre_rpc_gates(self) -> None:
        """P1-3 (hal_ok=False preserves live stream but keeps TCC check), P2-2 (pre-RPC pending_stop skip), P2-3 (re_eff_st skip gates)."""
        with tempfile.TemporaryDirectory(prefix="avi-mac-reopen-hal-") as td:
            tmp = Path(td)
            rt = tmp / "rt"
            rt.mkdir()
            pid_file = tmp / "hal_rec1.pid"
            # Emits zeros past shortened 0.12s nonzero timeout, then turns voiced while recheck RPC runs
            recover_gate = tmp / "emit_voiced.gate"
            recovering_src = (
                "import os, pathlib, struct, time\n"
                f"gate = pathlib.Path({str(recover_gate)!r})\n"
                "dl = time.monotonic() + 10.0\n"
                "while time.monotonic() < dl and not gate.exists():\n"
                "    os.write(1, b'\\x00' * 320)\n"
                "    time.sleep(0.01)\n"
                "os.write(1, struct.pack('<1600h', *([3500 if (i % 8 < 4) else -3500 for i in range(1600)])))\n"
                "time.sleep(5.0)\n"
            )
            burst_src = (
                "import os, pathlib, time\n"
                f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
                "os.write(1, b'\\x00' * 80000)\n"
                "dl = time.monotonic() + 10.0\n"
                "while time.monotonic() < dl:\n"
                "    os.write(1, b'\\x00' * 320)\n"
                "    time.sleep(0.01)\n"
            )
            base_ok = {
                "hal_ok": True,
                "list_complete": True,
                "has_input": True,
                "input_count": 1,
                "default_uid": "uid-mic",
                "default_name": "Built-in Mic",
                "default_name_unique": True,
                "alive_uids": ["uid-mic"],
                "uid_names": {"uid-mic": "Built-in Mic"},
                "mic_auth": "authorized",
                "has_graphic_session": True,
                "is_remote_session": False,
            }

            # 1) P1-3a: Recheck returns hal_ok=False, has_input=False, mic_auth="authorized" while rec_1 recovers ->
            #    MUST keep live rec_1 without raising NoMicrophoneError!
            rpc_n1 = 0
            spawns_1 = 0

            def _rpc_hal_fail_auth(payload: dict[str, Any], timeout_sec: float = 0.8, **_kw: Any) -> dict[str, Any]:
                nonlocal rpc_n1
                if payload.get("cmd") != "audio_status":
                    return {"ok": True}
                rpc_n1 += 1
                if rpc_n1 == 1:
                    return {"ok": True, "reply": True, "audio_status": dict(base_ok)}
                # Trigger rec_1 to start emitting voiced PCM while transient HAL failure occurs
                recover_gate.write_text("go", encoding="utf-8")
                return {
                    "ok": True,
                    "reply": True,
                    "audio_status": {
                        "hal_ok": False,
                        "list_complete": False,
                        "has_input": False,
                        "input_count": 0,
                        "alive_uids": [],
                        "mic_auth": "authorized",
                        "has_graphic_session": True,
                        "is_remote_session": False,
                    },
                }

            def _fac_1(_f: str, _s: str) -> list[str]:
                nonlocal spawns_1
                spawns_1 += 1
                return [sys.executable, "-u", "-c", recovering_src]

            plat_1 = self._make_reopen_test_platform(tmp, rpc_side_effect=_rpc_hal_fail_auth)
            plat_1._ff_rec = FfmpegWavRecorder(cmd_factory=_fac_1)
            try:
                with mock.patch("agent_voice_input.platform_macos.MACOS_STARTUP_NONZERO_TIMEOUT_SEC", 0.12):
                    plat_1.start_recording(rt, seq_id=901)
                self.assertEqual(spawns_1, 1)
                self.assertEqual(rpc_n1, 2)
                self.assertTrue(plat_1.is_recording)
                self.assertNotIn("reopen_count", plat_1.startup_stats())
                dl_recover = time.monotonic() + 2.0
                while plat_1.startup_stats().get("deadzone_ms") is None and time.monotonic() < dl_recover:
                    time.sleep(0.01)
                self.assertIsNotNone(plat_1.startup_stats().get("deadzone_ms"))
                wav1, _ = plat_1.stop_recording(drain=False)
                self.assertGreater(len(wav1), 44)
                self.assertTrue(any(wav1[44:]))
            finally:
                plat_1.close()

            # 2) P1-3b: Recheck returns hal_ok=False, has_input=False, mic_auth="denied" ->
            #    TCC permission check STILL fails fast and reaps rec_1!
            rpc_n2 = 0

            def _rpc_hal_fail_denied(payload: dict[str, Any], timeout_sec: float = 0.8, **_kw: Any) -> dict[str, Any]:
                nonlocal rpc_n2
                if payload.get("cmd") != "audio_status":
                    return {"ok": True}
                rpc_n2 += 1
                if rpc_n2 == 1:
                    return {"ok": True, "reply": True, "audio_status": dict(base_ok)}
                return {
                    "ok": True,
                    "reply": True,
                    "audio_status": {
                        "hal_ok": False,
                        "list_complete": False,
                        "has_input": False,
                        "input_count": 0,
                        "alive_uids": [],
                        "mic_auth": "denied",
                        "has_graphic_session": True,
                        "is_remote_session": False,
                    },
                }

            plat_2 = self._make_reopen_test_platform(tmp, rpc_side_effect=_rpc_hal_fail_denied)
            plat_2._ff_rec = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-u", "-c", burst_src])
            try:
                with self.assertRaises(MicrophoneUnavailableError) as cm_hal_perm:
                    plat_2.start_recording(rt, seq_id=902)
                self.assertEqual(cm_hal_perm.exception.reason_code, "mic_permission")
                self.assertEqual(plat_2.last_audio_error, "macos_mic_permission")
                self.assertEqual(plat_2._spawning_recs, {})
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(pid_file.read_text(encoding="utf-8").strip()), 0)
            finally:
                plat_2.close()

            # 3) P2-2: Pre-RPC _pending_stop_gen check skips live audio_status RPC when stop_recording() already arrived
            rpc_n3 = 0
            spawns_3 = 0

            def _rpc_count_3(payload: dict[str, Any], timeout_sec: float = 0.8, **_kw: Any) -> dict[str, Any]:
                nonlocal rpc_n3
                if payload.get("cmd") == "audio_status":
                    rpc_n3 += 1
                    return {"ok": True, "reply": True, "audio_status": dict(base_ok)}
                return {"ok": True}

            in_attempt0_start = threading.Event()
            allow_attempt0_return = threading.Event()
            orig_start_cls = FfmpegWavRecorder.start

            def _spy_attempt0_start(rec_self: FfmpegWavRecorder, *a: Any, **kw: Any) -> None:
                orig_start_cls(rec_self, *a, **kw)
                in_attempt0_start.set()
                allow_attempt0_return.wait(timeout=3.0)

            def _fac_3(_f: str, _s: str) -> list[str]:
                nonlocal spawns_3
                spawns_3 += 1
                return [sys.executable, "-u", "-c", burst_src]

            plat_3 = self._make_reopen_test_platform(tmp, rpc_side_effect=_rpc_count_3)
            plat_3._ff_rec = FfmpegWavRecorder(cmd_factory=_fac_3)
            stop_out_3: dict[str, Any] = {}
            try:
                with mock.patch.object(FfmpegWavRecorder, "start", autospec=True, side_effect=_spy_attempt0_start):
                    th_s3 = threading.Thread(target=lambda: plat_3.start_recording(rt, seq_id=903), daemon=True)
                    th_s3.start()
                    self.assertTrue(in_attempt0_start.wait(timeout=3.0))
                    th_st3 = threading.Thread(
                        target=lambda: stop_out_3.update({"res": plat_3.stop_recording(drain=False)}),
                        daemon=True,
                    )
                    th_st3.start()
                    dl3 = time.monotonic() + 3.0
                    while time.monotonic() < dl3:
                        with plat_3._rec_cond:
                            if plat_3._pending_stop_gen > 0:
                                break
                        time.sleep(0.005)
                    with plat_3._rec_cond:
                        self.assertGreater(plat_3._pending_stop_gen, 0)
                    allow_attempt0_return.set()
                    th_s3.join(timeout=3.0)
                    th_st3.join(timeout=3.0)
                self.assertEqual(rpc_n3, 1)  # 2nd RPC skipped completely!
                self.assertEqual(spawns_3, 1)
                self.assertGreater(len(stop_out_3["res"][0]), 44)
            finally:
                plat_3.close()

            # 4) P2-3: Cold-start initial live_st=None followed by recheck revealing skip gates -> keeps rec_1
            for label4, re_override in (
                ("recheck_not_determined", {"mic_auth": "not_determined"}),
                ("recheck_remote_session", {"is_remote_session": True}),
                ("recheck_headless", {"has_graphic_session": False}),
            ):
                rpc_n4 = 0
                spawns_4 = 0

                def _rpc_cold4(
                    payload: dict[str, Any],
                    timeout_sec: float = 0.8,
                    _ov: dict[str, Any] = re_override,
                    **_kw: Any,
                ) -> dict[str, Any] | None:
                    nonlocal rpc_n4
                    if payload.get("cmd") != "audio_status":
                        return {"ok": True}
                    rpc_n4 += 1
                    if rpc_n4 == 1:
                        return None  # simulate cold-start RPC timeout with unknown cache
                    return {"ok": True, "reply": True, "audio_status": {**base_ok, **_ov}}

                def _fac_4(_f: str, _s: str) -> list[str]:
                    nonlocal spawns_4
                    spawns_4 += 1
                    return [sys.executable, "-u", "-c", burst_src]

                plat_4 = self._make_reopen_test_platform(tmp, rpc_side_effect=_rpc_cold4)
                plat_4._ff_rec = FfmpegWavRecorder(cmd_factory=_fac_4)
                try:
                    plat_4.start_recording(rt, seq_id=904)
                    self.assertEqual(rpc_n4, 2, msg=label4)
                    self.assertEqual(spawns_4, 1, msg=label4)
                    self.assertNotIn("reopen_count", plat_4.startup_stats(), msg=label4)
                    plat_4.stop_recording(drain=False)
                finally:
                    plat_4.close()

            # 5a) R2-P1-2a: Cold-start initial live_st=None followed by trusted recheck confirming input ->
            #     has_known_input=True propagates to rec_2 so generic I/O error classifies as mic_unavailable (not no_mic).
            rpc_n5a = 0
            spawns_5a = 0
            io_err_src = (
                "import sys\n"
                "sys.stderr.write('avfoundation: Input/output error\\n')\n"
                "sys.stderr.flush()\n"
                "sys.exit(1)\n"
            )

            def _rpc_cold5a(payload: dict[str, Any], timeout_sec: float = 0.8, **_kw: Any) -> dict[str, Any] | None:
                nonlocal rpc_n5a
                if payload.get("cmd") != "audio_status":
                    return {"ok": True}
                rpc_n5a += 1
                if rpc_n5a == 1:
                    return None
                return {"ok": True, "reply": True, "audio_status": dict(base_ok)}

            def _fac_5a(_f: str, _s: str) -> list[str]:
                nonlocal spawns_5a
                spawns_5a += 1
                return [sys.executable, "-u", "-c", burst_src if spawns_5a == 1 else io_err_src]

            plat_5a = self._make_reopen_test_platform(tmp, rpc_side_effect=_rpc_cold5a)
            plat_5a._ff_rec = FfmpegWavRecorder(cmd_factory=_fac_5a)
            try:
                with self.assertRaises(MicrophoneUnavailableError) as cm_5a:
                    plat_5a.start_recording(rt, seq_id=905)
                self.assertNotIsInstance(cm_5a.exception, NoMicrophoneError)
                self.assertEqual(cm_5a.exception.reason_code, "mic_unavailable")
                self.assertEqual(getattr(cm_5a.exception, "startup_reopen_count", None), 1)
                self.assertEqual(rpc_n5a, 2)
                self.assertEqual(spawns_5a, 2)
                self.assertEqual(plat_5a._spawning_recs, {})
            finally:
                plat_5a.close()

            # 5b) R2-P1-2b: Cold-start initial live_st=None followed by recheck returning not_determined ->
            #     keeps rec_1 and persists session.initial_mic_auth so stop_recording() rechecks TCC and raises mic_permission.
            rpc_n5b = 0
            spawns_5b = 0

            def _rpc_cold5b(payload: dict[str, Any], timeout_sec: float = 0.8, **_kw: Any) -> dict[str, Any] | None:
                nonlocal rpc_n5b
                if payload.get("cmd") != "audio_status":
                    return {"ok": True}
                rpc_n5b += 1
                if rpc_n5b == 1:
                    return None
                if rpc_n5b == 2:
                    return {"ok": True, "reply": True, "audio_status": {**base_ok, "mic_auth": "not_determined"}}
                return {"ok": True, "reply": True, "audio_status": {**base_ok, "mic_auth": "denied"}}

            def _fac_5b(_f: str, _s: str) -> list[str]:
                nonlocal spawns_5b
                spawns_5b += 1
                return [sys.executable, "-u", "-c", burst_src]

            plat_5b = self._make_reopen_test_platform(tmp, rpc_side_effect=_rpc_cold5b)
            plat_5b._ff_rec = FfmpegWavRecorder(cmd_factory=_fac_5b)
            try:
                plat_5b.start_recording(rt, seq_id=906)
                self.assertEqual(rpc_n5b, 2)
                self.assertEqual(spawns_5b, 1)
                self.assertNotIn("reopen_count", plat_5b.startup_stats())
                assert plat_5b._cur_session is not None
                self.assertEqual(plat_5b._cur_session.initial_mic_auth, "not_determined")
                with self.assertRaises(MicrophoneUnavailableError) as cm_5b:
                    plat_5b.stop_recording(drain=False)
                self.assertEqual(cm_5b.exception.reason_code, "mic_permission")
                self.assertEqual(plat_5b.last_audio_error, "macos_mic_permission")
                self.assertEqual(rpc_n5b, 3)
            finally:
                plat_5b.close()


class MacOSGrokBotDeferredClipboardTests(unittest.TestCase):
    """Comprehensive unit tests for deliver_text session_conflict split and deferred_paste_clipboard."""

    def _grok_win(self, *, hwnd: int = 200874, pid: int = 47344, app_instances: int = 1) -> ForegroundWindow:
        return ForegroundWindow(
            hwnd=hwnd,
            process="Grok Bot",
            title="Grok Bot",
            bundle_id="com.anysphere.sand",
            pid=pid,
            app_instances=app_instances,
        )

    def test_deliver_text_same_window_verifier_session_conflict_vs_focus_changed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plat = MacOSPlatform(Config(), env={"HOME": td}, cache_dir=Path(td) / "c")
            try:
                plat._has_managed_shim = lambda: True  # type: ignore[method-assign]
                plat._shim_caps = frozenset({"paste_clip"})
                plat._flush_shim_events = lambda timeout_sec=0.05: True  # type: ignore[method-assign]
                plat.beep = lambda _k: None  # type: ignore[method-assign]
                plat._shim_rpc = lambda payload, timeout_sec=5.0, **kw: (  # type: ignore[method-assign]
                    {"ok": True, "hotkey_held": False}
                    if payload.get("cmd") == "key_state"
                    else {"ok": True, "posted": False, "clipboard": True, "reason": "clipboard_only", "fg_process": "Grok Bot"}
                )
                orig = self._grok_win()

                # 1) First check: same hwnd + verifier explicit False -> session_conflict
                with mock.patch.object(plat, "_query_paste_foreground_window", return_value=orig):
                    out_sc1 = plat.deliver_text("a", seq_id=1, origin_window=orig, same_window_verifier=lambda _w: False)
                self.assertEqual((out_sc1.pasted, out_sc1.clipboard, out_sc1.reason), (False, True, "session_conflict"))

                # 2) First check: verifier raises exception -> focus_changed (never mislabelled session_conflict)
                def _boom(_w: ForegroundWindow) -> bool:
                    raise RuntimeError("disk_boom")

                with mock.patch.object(plat, "_query_paste_foreground_window", return_value=orig):
                    out_exc = plat.deliver_text("a", seq_id=2, origin_window=orig, same_window_verifier=_boom)
                self.assertEqual((out_exc.pasted, out_exc.clipboard, out_exc.reason), (False, True, "focus_changed"))

                # 3) First check: verifier exceeds first_fg_dl -> focus_changed
                clk = [100.0]

                def _slow_first(_w: ForegroundWindow, *, deadline: float | None = None) -> bool:
                    del deadline
                    clk[0] += 10.0
                    return False

                setattr(_slow_first, "_accepts_deadline", True)
                with (
                    mock.patch("agent_voice_input.platform_macos.time.monotonic", side_effect=lambda: clk[0]),
                    mock.patch("agent_voice_input.platform_common.time.monotonic", side_effect=lambda: clk[0]),
                    mock.patch.object(plat, "_query_paste_foreground_window", return_value=orig),
                ):
                    out_to1 = plat.deliver_text("a", seq_id=3, origin_window=orig, same_window_verifier=_slow_first)
                self.assertEqual((out_to1.pasted, out_to1.clipboard, out_to1.reason), (False, True, "focus_changed"))

                # 4) First check: focus left to another window -> focus_changed (even if verifier returns False)
                other_win = ForegroundWindow(hwnd=999, process="Ghostty", title="zsh", bundle_id="com.mitchellh.ghostty", pid=88)
                with mock.patch.object(plat, "_query_paste_foreground_window", return_value=other_win):
                    out_away = plat.deliver_text("a", seq_id=4, origin_window=orig, same_window_verifier=lambda _w: False)
                self.assertEqual((out_away.pasted, out_away.clipboard, out_away.reason), (False, True, "focus_changed"))

                # 5) First check: hwnd == 0 (closed/unknown window) -> focus_changed
                zero_win = self._grok_win(hwnd=0)
                with mock.patch.object(plat, "_query_paste_foreground_window", return_value=zero_win):
                    out_z = plat.deliver_text("a", seq_id=5, origin_window=zero_win, same_window_verifier=lambda _w: False)
                self.assertEqual((out_z.pasted, out_z.clipboard, out_z.reason), (False, True, "focus_changed"))

                # 6) Second recheck: verifier passes first check, raises on second -> focus_changed
                calls = [0]

                def _pass_then_boom(_w: ForegroundWindow) -> bool:
                    calls[0] += 1
                    if calls[0] == 1:
                        return True
                    raise RuntimeError("recheck_boom")

                with mock.patch.object(plat, "_query_paste_foreground_window", return_value=orig):
                    out_exc2 = plat.deliver_text("a", seq_id=6, origin_window=orig, same_window_verifier=_pass_then_boom)
                self.assertEqual((out_exc2.pasted, out_exc2.clipboard, out_exc2.reason), (False, True, "focus_changed"))

                # 7) Second recheck: verifier passes twice, post_fg drifts -> focus_changed
                fg_seq = iter([orig, orig, other_win])
                with mock.patch.object(plat, "_query_paste_foreground_window", side_effect=lambda *, deadline=None: next(fg_seq)):
                    out_post = plat.deliver_text("a", seq_id=7, origin_window=orig, same_window_verifier=lambda _w: True)
                self.assertEqual((out_post.pasted, out_post.clipboard, out_post.reason), (False, True, "focus_changed"))
            finally:
                plat.close()

    def test_deferred_paste_clipboard_caps_verifier_payload_and_error_matrix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plat = MacOSPlatform(Config(), env={"HOME": td}, cache_dir=Path(td) / "c")
            try:
                fake_writer = object()
                anchor = ("grokbot", "a1b2c3d4e5f6", "11111111-1111-4111-8111-111111111111")
                orig = self._grok_win()
                plat._has_managed_shim = lambda: True  # type: ignore[method-assign]
                plat._get_live_writer_for_instance = lambda sid: fake_writer if sid == 7 else None  # type: ignore[method-assign]

                # 1) Missing deferred_paste_clip cap -> fail closed shim_unavailable, zero RPCs
                rpcs: list[dict[str, Any]] = []
                plat._shim_caps = frozenset({"paste_clip", "deferred_paste"})
                plat._shim_rpc = lambda req, **kw: (rpcs.append(req), {"ok": True})[1]  # type: ignore[method-assign]
                details: list[str] = []
                res_cap = plat.deferred_paste_deliver(
                    "hello",
                    orig,
                    seq_id=1,
                    expected_fallback_id=789,
                    shim_instance_id=7,
                    desktop_session_anchor=anchor,
                    same_window_verifier=lambda _w, **_kw: True,
                    on_detail=details.append,
                )
                self.assertEqual(res_cap, ("aborted", False))
                self.assertEqual(details, ["shim_unavailable"])
                self.assertEqual(rpcs, [])

                # Enable protocol v6 cap
                plat._shim_caps = frozenset({"paste_clip", "deferred_paste", "deferred_paste_clip"})

                # 2) Ineligible target / empty text / cancelled / missing verifier
                details.clear()
                self.assertEqual(
                    plat.deferred_paste_deliver(
                        "", orig, seq_id=2, shim_instance_id=7, desktop_session_anchor=anchor,
                        same_window_verifier=lambda _w: True, on_detail=details.append,
                    ),
                    ("aborted", False),
                )
                self.assertEqual(details[-1], "empty_text")
                self.assertEqual(
                    plat.deferred_paste_deliver(
                        "hi", orig, seq_id=3, shim_instance_id=7, desktop_session_anchor=None,
                        same_window_verifier=lambda _w: True, on_detail=details.append,
                    ),
                    ("aborted", False),
                )
                self.assertEqual(details[-1], "ineligible_target")
                self.assertEqual(
                    plat.deferred_paste_deliver(
                        "hi", orig, seq_id=4, shim_instance_id=7, desktop_session_anchor=anchor,
                        same_window_verifier=None, on_detail=details.append,
                    ),
                    ("aborted", False),
                )
                self.assertEqual(details[-1], "ineligible_target")

                # 3) Verifier explicit mismatch before ver_dl -> aborted + session_conflict, ZERO RPCs
                details.clear()
                self.assertEqual(
                    plat.deferred_paste_deliver(
                        "hi", orig, seq_id=5, expected_fallback_id=789, shim_instance_id=7,
                        desktop_session_anchor=anchor, same_window_verifier=lambda _w: False,
                        on_detail=details.append,
                    ),
                    ("aborted", False),
                )
                self.assertEqual(details, ["session_conflict"])
                self.assertEqual(rpcs, [])

                # 4) Verifier exceeds ver_dl (1.0s) within eff_dl (8.0s) -> retry_later + transient_busy, ZERO RPCs
                clk = [500.0]

                def _slow_ver(_w: ForegroundWindow, *, deadline: float | None = None) -> bool:
                    del deadline
                    clk[0] += 1.2
                    return False

                setattr(_slow_ver, "_accepts_deadline", True)
                details.clear()
                with (
                    mock.patch("agent_voice_input.platform_macos.time.monotonic", side_effect=lambda: clk[0]),
                    mock.patch("agent_voice_input.platform_common.time.monotonic", side_effect=lambda: clk[0]),
                ):
                    self.assertEqual(
                        plat.deferred_paste_deliver(
                            "hi", orig, seq_id=6, expected_fallback_id=789, shim_instance_id=7,
                            desktop_session_anchor=anchor, same_window_verifier=_slow_ver,
                            on_detail=details.append,
                        ),
                        ("retry_later", False),
                    )
                self.assertEqual(details, ["transient_busy"])
                self.assertEqual(rpcs, [])

                # 5) Success path: exact v6 payload, pinned target_writer, 2.5s restore busy update
                sent_kw: list[dict[str, Any]] = []

                def _ok_rpc(req: dict[str, Any], **kw: Any) -> dict[str, Any]:
                    rpcs.append(dict(req))
                    sent_kw.append(dict(kw))
                    return {"ok": True, "posted": True, "clipboard": True, "reason": "ok"}

                plat._shim_rpc = _ok_rpc  # type: ignore[method-assign]
                plat._last_clipboard_paste_mono = 0.0
                plat.async_clipboard_restore_sec = 0.0
                ok_res = plat.deferred_paste_deliver(
                    "hello grok",
                    orig,
                    seq_id=7,
                    expected_fallback_id=789,
                    shim_instance_id=7,
                    expected_key_down_count=100,
                    expected_paste_shortcut_seq=3,
                    expected_mouse_down_count=42,
                    desktop_session_anchor=anchor,
                    same_window_verifier=lambda _w: True,
                )
                self.assertEqual(ok_res, ("pasted", True))
                self.assertGreater(plat._last_clipboard_paste_mono, 0.0)
                self.assertEqual(plat.async_clipboard_restore_sec, MACOS_CLIP_RESTORE_DELAY_SEC)
                self.assertEqual(len(rpcs), 1)
                req0 = rpcs[0]
                self.assertEqual(req0["cmd"], "paste_cmd_v")
                self.assertEqual(req0["text"], "hello grok")
                self.assertEqual(req0["expect_bundle_id"], "com.anysphere.sand")
                self.assertEqual(req0["expect_process"], "Grok Bot")
                self.assertEqual(req0["expect_pid"], 47344)
                self.assertEqual(req0["expect_hwnd"], 200874)
                self.assertTrue(req0["no_fallback_write"])
                self.assertTrue(req0["require_restorable_snapshot"])
                self.assertEqual(req0["clear_after_paste_if_fallback_id"], 789)
                self.assertEqual(req0["expected_key_down_count"], 100)
                self.assertEqual(req0["expected_paste_shortcut_seq"], 3)
                self.assertEqual(req0["expected_mouse_down_count"], 42)
                self.assertLessEqual(req0["deadline_ms"], 2800)
                self.assertGreaterEqual(req0["deadline_ms"], 300)
                self.assertNotIn("expect_title", req0)
                self.assertNotIn("expect_session_token", req0)
                self.assertNotIn("force_clipboard_only", req0)
                self.assertIs(sent_kw[0]["target_writer"], fake_writer)
                self.assertFalse(sent_kw[0]["allow_retry"])
                self.assertTrue(sent_kw[0]["raise_not_sent"])

                # 6) paste_shortcut_activity with matching vs non-matching consumed_fallback_ids
                seen_consumed: list[tuple[int, ...]] = []
                details.clear()
                plat._shim_rpc = lambda _req, **_kw: {  # type: ignore[method-assign]
                    "ok": True, "posted": False, "clipboard": False,
                    "reason": "paste_shortcut_activity", "consumed_fallback_ids": [789],
                }
                self.assertEqual(
                    plat.deferred_paste_deliver(
                        "x", orig, seq_id=8, expected_fallback_id=789, shim_instance_id=7,
                        desktop_session_anchor=anchor, same_window_verifier=lambda _w: True,
                        on_consumed_fallback_ids=seen_consumed.append, on_detail=details.append,
                    ),
                    ("aborted", False),
                )
                self.assertEqual(seen_consumed, [(789,)])
                self.assertEqual(details, ["consumed_fallback"])

                details.clear()
                plat._shim_rpc = lambda _req, **_kw: {  # type: ignore[method-assign]
                    "ok": True, "posted": False, "clipboard": False,
                    "reason": "paste_shortcut_activity", "consumed_fallback_ids": [999],
                }
                self.assertEqual(
                    plat.deferred_paste_deliver(
                        "x", orig, seq_id=9, expected_fallback_id=789, shim_instance_id=7,
                        desktop_session_anchor=anchor, same_window_verifier=lambda _w: True,
                        on_detail=details.append,
                    ),
                    ("retry_later", False),
                )
                self.assertEqual(details, ["paste_shortcut_activity"])

                # 7) unrestorable_snapshot -> retry_backoff
                details.clear()
                plat._shim_rpc = lambda _req, **_kw: {  # type: ignore[method-assign]
                    "ok": True, "posted": False, "clipboard": False, "reason": "unrestorable_snapshot",
                }
                self.assertEqual(
                    plat.deferred_paste_deliver(
                        "x", orig, seq_id=10, expected_fallback_id=789, shim_instance_id=7,
                        desktop_session_anchor=anchor, same_window_verifier=lambda _w: True,
                        on_detail=details.append,
                    ),
                    ("retry_backoff", False),
                )
                self.assertEqual(details, ["unrestorable_snapshot"])

                # 8) All transient retry_later reasons
                for retry_r in (
                    "focus_changed", "input_held", "key_held", "key_activity",
                    "mouse_activity", "clipboard_changed", "restore_pending", "paste_deadline_exceeded",
                ):
                    details.clear()
                    plat._shim_rpc = lambda _req, _r=retry_r, **_kw: {  # type: ignore[method-assign]
                        "ok": True, "posted": False, "clipboard": False, "reason": _r,
                    }
                    self.assertEqual(
                        plat.deferred_paste_deliver(
                            "x", orig, seq_id=11, expected_fallback_id=789, shim_instance_id=7,
                            desktop_session_anchor=anchor, same_window_verifier=lambda _w: True,
                            on_detail=details.append,
                        ),
                        ("retry_later", False),
                        msg=retry_r,
                    )
                    self.assertEqual(details, [retry_r])

                # 9) All permanent abort reasons
                for abort_r in (
                    "multi_instance", "accessibility_denied", "key_count_unavailable",
                    "cgevent_failed", "clipboard_failed",
                ):
                    details.clear()
                    plat._shim_rpc = lambda _req, _r=abort_r, **_kw: {  # type: ignore[method-assign]
                        "ok": True, "posted": False, "clipboard": False, "reason": _r,
                    }
                    self.assertEqual(
                        plat.deferred_paste_deliver(
                            "x", orig, seq_id=12, expected_fallback_id=789, shim_instance_id=7,
                            desktop_session_anchor=anchor, same_window_verifier=lambda _w: True,
                            on_detail=details.append,
                        ),
                        ("aborted", False),
                        msg=abort_r,
                    )
                    self.assertEqual(details, [abort_r])

                # 10) RPC not_sent vs post-send timeout / partial / None / BrokenPipeError / OperationCancelled
                from agent_voice_input.platform_common import _ShimWriteTimeout

                details.clear()
                plat._shim_rpc = mock.Mock(side_effect=_ShimWriteTimeout("ns", write_status="not_sent"))  # type: ignore[method-assign]
                self.assertEqual(
                    plat.deferred_paste_deliver(
                        "x", orig, seq_id=13, expected_fallback_id=789, shim_instance_id=7,
                        desktop_session_anchor=anchor, same_window_verifier=lambda _w: True,
                        on_detail=details.append,
                    ),
                    ("retry_later", False),
                )
                self.assertEqual(details, ["rpc_not_sent"])

                for exc_or_none, exp_detail in (
                    (_ShimWriteTimeout("pt", write_status="partial"), "rpc_partial_timeout"),
                    (None, "rpc_partial_timeout"),
                    (RuntimeError("eof"), "rpc_failed"),
                ):
                    details.clear()
                    plat._last_clipboard_paste_mono = 0.0
                    plat.async_clipboard_restore_sec = 0.0
                    if exc_or_none is None:
                        plat._shim_rpc = lambda _req, **_kw: None  # type: ignore[method-assign]
                    else:
                        plat._shim_rpc = mock.Mock(side_effect=exc_or_none)  # type: ignore[method-assign]
                    self.assertEqual(
                        plat.deferred_paste_deliver(
                            "x", orig, seq_id=14, expected_fallback_id=789, shim_instance_id=7,
                            desktop_session_anchor=anchor, same_window_verifier=lambda _w: True,
                            on_detail=details.append,
                        ),
                        ("aborted", True),
                    )
                    self.assertEqual(details, [exp_detail])
                    self.assertGreater(plat._last_clipboard_paste_mono, 0.0)
                    self.assertEqual(plat.async_clipboard_restore_sec, MACOS_CLIP_RESTORE_DELAY_SEC)

                details.clear()
                plat._shim_rpc = mock.Mock(side_effect=BrokenPipeError("dead"))  # type: ignore[method-assign]
                self.assertEqual(
                    plat.deferred_paste_deliver(
                        "x", orig, seq_id=15, expected_fallback_id=789, shim_instance_id=7,
                        desktop_session_anchor=anchor, same_window_verifier=lambda _w: True,
                        on_detail=details.append,
                    ),
                    ("aborted", False),
                )
                self.assertEqual(details, ["rpc_failed"])

                # 11) OperationCancelled: pre-send (last_sent_shim_id == 0) vs post-send (last_sent_shim_id > 0)
                from agent_voice_input.cancel import OperationCancelled

                details.clear()
                plat._last_clipboard_paste_mono = 0.0
                plat.async_clipboard_restore_sec = 0.0
                plat._shim_rpc = mock.Mock(side_effect=OperationCancelled("pre_send"))  # type: ignore[method-assign]
                self.assertEqual(
                    plat.deferred_paste_deliver(
                        "x", orig, seq_id=16, expected_fallback_id=789, shim_instance_id=7,
                        desktop_session_anchor=anchor, same_window_verifier=lambda _w: True,
                        on_detail=details.append,
                    ),
                    ("aborted", False),
                )
                self.assertEqual(details, ["pre_commit_aborted"])
                self.assertEqual(plat._last_clipboard_paste_mono, 0.0)

                def _cancel_after_send(_req: dict[str, Any], **_kw: Any) -> dict[str, Any]:
                    plat._rpc_tls.last_sent_shim_id = 7
                    raise OperationCancelled("post_send")

                details.clear()
                plat._last_clipboard_paste_mono = 0.0
                plat.async_clipboard_restore_sec = 0.0
                plat._shim_rpc = _cancel_after_send  # type: ignore[method-assign]
                self.assertEqual(
                    plat.deferred_paste_deliver(
                        "x", orig, seq_id=17, expected_fallback_id=789, shim_instance_id=7,
                        desktop_session_anchor=anchor, same_window_verifier=lambda _w: True,
                        on_detail=details.append,
                    ),
                    ("aborted", True),
                )
                self.assertEqual(details, ["rpc_failed"])
                self.assertGreater(plat._last_clipboard_paste_mono, 0.0)
                self.assertEqual(plat.async_clipboard_restore_sec, MACOS_CLIP_RESTORE_DELAY_SEC)

                # 12) ver_ok == False AND now_after_ver >= eff_dl -> aborted + deadline_exceeded, zero RPCs
                rpcs.clear()
                details.clear()
                clk2 = [700.0]

                def _ver_overruns_eff_dl(_w: ForegroundWindow, *, deadline: float | None = None) -> bool:
                    del deadline
                    clk2[0] += 10.0
                    return False

                setattr(_ver_overruns_eff_dl, "_accepts_deadline", True)
                plat._shim_rpc = lambda req, **kw: (rpcs.append(req), {"ok": True})[1]  # type: ignore[method-assign]
                with (
                    mock.patch("agent_voice_input.platform_macos.time.monotonic", side_effect=lambda: clk2[0]),
                    mock.patch("agent_voice_input.platform_common.time.monotonic", side_effect=lambda: clk2[0]),
                ):
                    self.assertEqual(
                        plat.deferred_paste_deliver(
                            "x", orig, seq_id=18, expected_fallback_id=789, shim_instance_id=7,
                            desktop_session_anchor=anchor, same_window_verifier=_ver_overruns_eff_dl,
                            deadline=705.0, on_detail=details.append,
                        ),
                        ("aborted", False),
                    )
                self.assertEqual(details, ["deadline_exceeded"])
                self.assertEqual(rpcs, [])
            finally:
                plat.close()

    def test_p1_1_real_production_grokbot_verifier_oserror_vs_session_switch(self) -> None:
        """Production _make_desktop_same_window_verifier distinguishes OSError/corrupt reads from real switch."""
        import urllib.parse
        from agent_voice_input.daemon_pipeline import _Stage1State, _make_desktop_same_window_verifier
        from agent_voice_input.deferred_paste import extract_desktop_session_anchor
        from agent_voice_input.session_ctx import SessionTracker
        from agent_voice_input.workspace_grokbot import encode_grokbot_kblob_name

        uuid_a = "11111111-1111-4111-8111-111111111111"
        uuid_b = "22222222-2222-4222-8222-222222222222"
        slot = "grok|acct_prod_test"
        acct_enc = urllib.parse.quote(slot, safe="!'()*")

        def _write_kblob(root: Path, key: str, value: object) -> Path:
            fname = encode_grokbot_kblob_name(key)
            assert fname is not None
            path = root / fname
            payload = json.dumps(key) + "\n" + json.dumps({"schemaVersion": 1, "value": value}) + "\n"
            path.write_text(payload, encoding="utf-8")
            return path

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = {"HOME": str(home)}
            persist = home / "Library" / "Application Support" / "Grok Bot" / "sand-client-persistence"
            persist.mkdir(parents=True)
            acct_path = _write_kblob(persist, "sand.client.slice.client-meta.account-slot", slot)
            sel_key = f"sand.client.slice.account.{acct_enc}.selection.last-agent"
            sel_path = _write_kblob(persist, sel_key, {"agentId": uuid_a})

            orig = self._grok_win()
            tracker = SessionTracker(home_dir=home, env=env)
            st = _Stage1State(
                t_total0=time.monotonic(),
                win=orig,
                grokbot_bound_sid=uuid_a,
                grokbot_bound_account=acct_enc,
            )
            prod_verifier = _make_desktop_same_window_verifier(st, tracker=tracker, env=env)
            self.assertIsNotNone(prod_verifier)
            assert prod_verifier is not None
            anchor = extract_desktop_session_anchor(prod_verifier)
            self.assertIsNotNone(anchor)
            assert anchor is not None

            plat = MacOSPlatform(Config(), env=env, cache_dir=home / "c")
            try:
                fake_writer = object()
                plat._has_managed_shim = lambda: True  # type: ignore[method-assign]
                plat._shim_caps = frozenset({"paste_clip", "deferred_paste", "deferred_paste_clip"})
                plat._get_live_writer_for_instance = lambda sid: fake_writer if sid == 7 else None  # type: ignore[method-assign]
                plat._flush_shim_events = lambda timeout_sec=0.05: True  # type: ignore[method-assign]
                plat.beep = lambda _k: None  # type: ignore[method-assign]

                rpcs: list[dict[str, Any]] = []
                plat._shim_rpc = lambda req, timeout_sec=5.0, **kw: (  # type: ignore[method-assign]
                    {"ok": True, "hotkey_held": False}
                    if req.get("cmd") == "key_state"
                    else (
                        rpcs.append(dict(req)),
                        {"ok": True, "posted": False, "clipboard": True, "reason": "clipboard_only", "fg_process": "Grok Bot"},
                    )[1]
                )

                # 1) Inject OSError at low-level os.open (real production verifier + real read_grokbot_selection):
                #    - Direct path deliver_text -> focus_changed (NEVER session_conflict!)
                #    - Deferred path deferred_paste_deliver -> retry_later + fg_probe_failed, ZERO paste_cmd_v RPCs!
                with (
                    mock.patch.object(plat, "_query_paste_foreground_window", return_value=orig),
                    mock.patch("agent_voice_input.workspace_grokbot.os.open", side_effect=OSError("disk_io_error")),
                ):
                    out_direct_err = plat.deliver_text("hello", seq_id=1, origin_window=orig, same_window_verifier=prod_verifier)
                    self.assertEqual((out_direct_err.pasted, out_direct_err.clipboard, out_direct_err.reason), (False, True, "focus_changed"))

                    rpcs.clear()
                    details: list[str] = []
                    res_def_err = plat.deferred_paste_deliver(
                        "hello", orig, seq_id=2, expected_fallback_id=789, shim_instance_id=7,
                        desktop_session_anchor=anchor, same_window_verifier=prod_verifier,
                        on_detail=details.append,
                    )
                    self.assertEqual(res_def_err, ("retry_later", False))
                    self.assertEqual(details, ["fg_probe_failed"])
                    self.assertEqual(rpcs, [])

                # 2) Inject OSError on read_grokbot_selection directly + corrupt JSON on disk -> same safe handling!
                with (
                    mock.patch.object(plat, "_query_paste_foreground_window", return_value=orig),
                    mock.patch("agent_voice_input.daemon_pipeline.read_grokbot_selection", side_effect=OSError("read_failed")),
                ):
                    out_direct_err2 = plat.deliver_text("hello", seq_id=3, origin_window=orig, same_window_verifier=prod_verifier)
                    self.assertEqual(out_direct_err2.reason, "focus_changed")
                    rpcs.clear()
                    details.clear()
                    res_def_err2 = plat.deferred_paste_deliver(
                        "hello", orig, seq_id=4, expected_fallback_id=789, shim_instance_id=7,
                        desktop_session_anchor=anchor, same_window_verifier=prod_verifier,
                        on_detail=details.append,
                    )
                    self.assertEqual(res_def_err2, ("retry_later", False))
                    self.assertEqual(details, ["fg_probe_failed"])
                    self.assertEqual(rpcs, [])

                saved_sel = sel_path.read_text(encoding="utf-8")
                sel_path.write_text("{truncated_json", encoding="utf-8")
                try:
                    with mock.patch.object(plat, "_query_paste_foreground_window", return_value=orig):
                        out_corrupt = plat.deliver_text("hello", seq_id=5, origin_window=orig, same_window_verifier=prod_verifier)
                        self.assertEqual(out_corrupt.reason, "focus_changed")
                    rpcs.clear()
                    details.clear()
                    res_corrupt = plat.deferred_paste_deliver(
                        "hello", orig, seq_id=6, expected_fallback_id=789, shim_instance_id=7,
                        desktop_session_anchor=anchor, same_window_verifier=prod_verifier,
                        on_detail=details.append,
                    )
                    self.assertEqual(res_corrupt, ("retry_later", False))
                    self.assertEqual(details, ["fg_probe_failed"])
                    self.assertEqual(rpcs, [])
                finally:
                    sel_path.write_text(saved_sel, encoding="utf-8")

                # 2b) P1-R2-1: Corrupt non-empty agentId / non-dict selection / invalid account-slot under
                #     real production verifier MUST be classified as focus_changed (direct) and
                #     retry_later + fg_probe_failed (deferred, zero RPCs) — NEVER session_conflict!
                saved_acct = acct_path.read_text(encoding="utf-8")
                try:
                    for bad_case, mutate in (
                        ("invalid_agent_uuid", lambda: _write_kblob(persist, sel_key, {"agentId": "not-a-uuid"})),
                        ("invalid_agent_type", lambda: _write_kblob(persist, sel_key, {"agentId": 12345})),
                        ("non_dict_selection", lambda: _write_kblob(persist, sel_key, "corrupt_selection")),
                        ("invalid_account_type", lambda: _write_kblob(persist, "sand.client.slice.client-meta.account-slot", 12345)),
                        ("invalid_account_ctrl", lambda: _write_kblob(persist, "sand.client.slice.client-meta.account-slot", "bad\nslot")),
                    ):
                        acct_path.write_text(saved_acct, encoding="utf-8")
                        sel_path.write_text(saved_sel, encoding="utf-8")
                        mutate()
                        with self.subTest(corrupt_identity=bad_case):
                            with mock.patch.object(plat, "_query_paste_foreground_window", return_value=orig):
                                out_bad = plat.deliver_text("hello", seq_id=61, origin_window=orig, same_window_verifier=prod_verifier)
                                self.assertEqual((out_bad.pasted, out_bad.clipboard, out_bad.reason), (False, True, "focus_changed"))
                            rpcs.clear()
                            details.clear()
                            res_bad = plat.deferred_paste_deliver(
                                "hello", orig, seq_id=62, expected_fallback_id=789, shim_instance_id=7,
                                desktop_session_anchor=anchor, same_window_verifier=prod_verifier,
                                on_detail=details.append,
                            )
                            self.assertEqual(res_bad, ("retry_later", False))
                            self.assertEqual(details, ["fg_probe_failed"])
                            self.assertEqual(rpcs, [])

                    # Valid empty / unselected agentId MUST still be classified as session_conflict (real leave)
                    acct_path.write_text(saved_acct, encoding="utf-8")
                    for empty_val in ({"agentId": None}, {"agentId": ""}):
                        _write_kblob(persist, sel_key, empty_val)
                        with mock.patch.object(plat, "_query_paste_foreground_window", return_value=orig):
                            out_emp = plat.deliver_text("hello", seq_id=63, origin_window=orig, same_window_verifier=prod_verifier)
                            self.assertEqual((out_emp.pasted, out_emp.clipboard, out_emp.reason), (False, True, "session_conflict"))
                        rpcs.clear()
                        details.clear()
                        res_emp = plat.deferred_paste_deliver(
                            "hello", orig, seq_id=64, expected_fallback_id=789, shim_instance_id=7,
                            desktop_session_anchor=anchor, same_window_verifier=prod_verifier,
                            on_detail=details.append,
                        )
                        self.assertEqual(res_emp, ("aborted", False))
                        self.assertEqual(details, ["session_conflict"])
                        self.assertEqual(rpcs, [])
                finally:
                    acct_path.write_text(saved_acct, encoding="utf-8")
                    sel_path.write_text(saved_sel, encoding="utf-8")

                # 3) End-to-end PendingDeliveryMailbox recovery: transient OSError yields retry_later (slot kept alive,
                #    zero Cmd+V), and once OSError clears the queued Grok Bot item automatically pastes!
                from agent_voice_input.cancel import CancelToken
                from agent_voice_input.deferred_paste import PendingDeliveryMailbox
                from agent_voice_input.platform_common import DeferredProbeResult

                io_fail = {"active": True}
                real_open = os.open
                mb_logs: list[str] = []
                saw_retry = threading.Event()
                saw_pasted = threading.Event()
                mb_phase = {"in_grok": False}

                def _flaky_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
                    if io_fail["active"] and str(path).startswith(str(persist)):
                        raise OSError("transient_disk_io")
                    return real_open(path, flags, *args, **kwargs)

                def _mb_probe(_sid: int, **_kw: Any) -> DeferredProbeResult:
                    if not mb_phase["in_grok"]:
                        return DeferredProbeResult(bundle_id="com.apple.Safari", hwnd=0, app_pid=55, app_instances=0, key_down_count=1, mouse_down_count=1, key_count_available=True)
                    return DeferredProbeResult(bundle_id="com.anysphere.sand", hwnd=200874, app_pid=47344, app_instances=1, key_down_count=1, mouse_down_count=1, key_count_available=True)

                def _mb_log(msg: str) -> None:
                    mb_logs.append(msg)
                    if "detail=fg_probe_failed" in msg:
                        saw_retry.set()
                    if "deferred_paste delivered" in msg:
                        saw_pasted.set()

                plat._shim_rpc = lambda req, **kw: (rpcs.append(dict(req)), {"ok": True, "posted": True, "clipboard": True, "reason": "ok"})[1]  # type: ignore[method-assign]
                rpcs.clear()
                mb = PendingDeliveryMailbox(
                    platform_kind="macos",
                    deliver_lock=threading.Lock(),
                    probe_fn=_mb_probe,
                    deliver_fn=plat.deferred_paste_deliver,
                    root_cancel_token=CancelToken(),
                    log_fn=_mb_log,
                    poll_interval_sec=0.01,
                    settle_sec=0.0,
                )
                try:
                    with mock.patch("agent_voice_input.workspace_grokbot.os.open", side_effect=_flaky_open):
                        self.assertTrue(
                            mb.enqueue(
                                origin_win=orig, text="recover_after_io", seq_id=9, fallback_id=789,
                                shim_instance_id=7, origin_shim_instance_id=7, timeout_sec=60,
                                desktop_session_anchor=anchor, same_window_verifier=prod_verifier,
                            )
                        )
                        mb_phase["in_grok"] = True
                        mb.wake()
                        self.assertTrue(saw_retry.wait(timeout=3.0))
                        # Slot MUST still be alive and zero paste_cmd_v RPC sent while OSError persists!
                        self.assertEqual(mb.pending_count(), 1)
                        self.assertEqual(rpcs, [])
                        # Clear transient OSError -> mailbox recovers and pastes automatically!
                        io_fail["active"] = False
                        mb.wake()
                        self.assertTrue(saw_pasted.wait(timeout=3.0))
                        self.assertEqual(mb.pending_count(), 0)
                        self.assertEqual(len(rpcs), 1)
                        self.assertEqual(rpcs[0]["text"], "recover_after_io")
                finally:
                    mb.close()

                # 3b) P1-R2-1 mailbox recovery: corrupt non-empty agentId keeps BOTH queued Grok Bot items alive
                #     (zero RPCs, no whole-slot revoke) and delivers both once valid selection is restored!
                rpcs.clear()
                mb_logs_c: list[str] = []
                saw_retry_c = threading.Event()
                pasted_seqs_c: list[int] = []
                all_pasted_c = threading.Event()
                mb_phase_c = {"in_grok": False}

                def _mb_probe_c(_sid: int, **_kw: Any) -> DeferredProbeResult:
                    if not mb_phase_c["in_grok"]:
                        return DeferredProbeResult(bundle_id="com.apple.Safari", hwnd=0, app_pid=55, app_instances=0, key_down_count=1, mouse_down_count=1, key_count_available=True)
                    return DeferredProbeResult(bundle_id="com.anysphere.sand", hwnd=200874, app_pid=47344, app_instances=1, key_down_count=1, mouse_down_count=1, key_count_available=True)

                def _mb_log_c(msg: str) -> None:
                    mb_logs_c.append(msg)
                    if "detail=fg_probe_failed" in msg:
                        saw_retry_c.set()

                def _on_after_c(seq_id: int, _win: ForegroundWindow) -> None:
                    pasted_seqs_c.append(seq_id)
                    if len(pasted_seqs_c) == 2:
                        all_pasted_c.set()

                mb_c = PendingDeliveryMailbox(
                    platform_kind="macos",
                    deliver_lock=threading.Lock(),
                    probe_fn=_mb_probe_c,
                    deliver_fn=plat.deferred_paste_deliver,
                    root_cancel_token=CancelToken(),
                    on_pasted_after=_on_after_c,
                    log_fn=_mb_log_c,
                    poll_interval_sec=0.01,
                    settle_sec=0.0,
                )
                try:
                    _write_kblob(persist, sel_key, {"agentId": "corrupt-not-a-uuid"})
                    self.assertTrue(
                        mb_c.enqueue(
                            origin_win=orig, text="keep_1", seq_id=11, fallback_id=790,
                            shim_instance_id=7, origin_shim_instance_id=7, timeout_sec=60,
                            desktop_session_anchor=anchor, same_window_verifier=prod_verifier,
                        )
                    )
                    self.assertTrue(
                        mb_c.enqueue(
                            origin_win=orig, text="keep_2", seq_id=12, fallback_id=791,
                            shim_instance_id=7, origin_shim_instance_id=7, timeout_sec=60,
                            force_same_slot=True, desktop_session_anchor=anchor, same_window_verifier=prod_verifier,
                        )
                    )
                    mb_phase_c["in_grok"] = True
                    mb_c.wake()
                    self.assertTrue(saw_retry_c.wait(timeout=3.0))
                    self.assertEqual(mb_c.pending_count(), 2)
                    self.assertEqual(rpcs, [])
                    # Restore valid selection -> both queued items paste automatically
                    sel_path.write_text(saved_sel, encoding="utf-8")
                    mb_c.wake()
                    self.assertTrue(all_pasted_c.wait(timeout=3.0))
                    self.assertEqual(mb_c.pending_count(), 0)
                    self.assertEqual([r["text"] for r in rpcs], ["keep_1", "keep_2"])
                finally:
                    sel_path.write_text(saved_sel, encoding="utf-8")
                    mb_c.close()

                # 4) Genuine session switch on disk to uuid_b -> BOTH paths accurately report session_conflict!
                plat._shim_rpc = lambda req, timeout_sec=5.0, **kw: (  # type: ignore[method-assign]
                    {"ok": True, "hotkey_held": False}
                    if req.get("cmd") == "key_state"
                    else (
                        rpcs.append(dict(req)),
                        {"ok": True, "posted": False, "clipboard": True, "reason": "clipboard_only", "fg_process": "Grok Bot"},
                    )[1]
                )
                _write_kblob(persist, sel_key, {"agentId": uuid_b})
                with mock.patch.object(plat, "_query_paste_foreground_window", return_value=orig):
                    out_sw = plat.deliver_text("hello", seq_id=7, origin_window=orig, same_window_verifier=prod_verifier)
                    self.assertEqual((out_sw.pasted, out_sw.clipboard, out_sw.reason), (False, True, "session_conflict"))
                rpcs.clear()
                details.clear()
                res_sw = plat.deferred_paste_deliver(
                    "hello", orig, seq_id=8, expected_fallback_id=789, shim_instance_id=7,
                    desktop_session_anchor=anchor, same_window_verifier=prod_verifier,
                    on_detail=details.append,
                )
                self.assertEqual(res_sw, ("aborted", False))
                self.assertEqual(details, ["session_conflict"])
                self.assertEqual(rpcs, [])
            finally:
                plat.close()


if __name__ == "__main__":
    unittest.main()
