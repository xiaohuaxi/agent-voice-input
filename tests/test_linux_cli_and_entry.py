"""Offline unit tests for native Linux CLI, fast _entry.py toggle/cancel path, OOBE, and install.sh."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from agent_voice_input import _entry, cli as cli_mod  # noqa: E402
from agent_voice_input.config import Config  # noqa: E402


def _make_linux_probe(
    *,
    session_kind: str = "wayland",
    desktop: str = "gnome",
    tools: dict[str, str] | None = None,
    pulse_ok: bool = True,
    has_physical_mic: bool = True,
    default_is_monitor: bool = False,
    default_source: str = "alsa_input.usb-mic",
    selected_source: str = "alsa_input.usb-mic",
    non_monitor_source_count: int = 1,
    hotkey_status: dict[str, object] | None = None,
    notify_ok: bool = True,
    tmux_clients: int = 1,
    tmux_panes: int = 2,
) -> dict[str, object]:
    base_tools = {
        "ffmpeg": "/usr/bin/ffmpeg",
        "pactl": "/usr/bin/pactl",
        "wl_copy": "/usr/bin/wl-copy",
        "xclip": "/usr/bin/xclip",
        "xdotool": "/usr/bin/xdotool",
        "xprop": "/usr/bin/xprop",
        "gdbus": "/usr/bin/gdbus",
        "gsettings": "/usr/bin/gsettings",
        "tmux": "/usr/bin/tmux",
        "pacat": "/usr/bin/pacat",
        "pw_cat": "",
    }
    if tools is not None:
        base_tools.update(tools)
    is_desktop = session_kind in ("wayland", "x11")
    hk = (
        hotkey_status
        if hotkey_status is not None
        else (
            {
                "ok": True,
                "gsettings_available": True,
                "configured": True,
                "toggle": {
                    "registered": True,
                    "binding": "<Super><Alt>v",
                    "command": "/usr/local/bin/agent-voice-input toggle --desktop-hotkey",
                    "command_valid": True,
                },
                "cancel": {
                    "registered": True,
                    "binding": "<Super><Alt>x",
                    "command": "/usr/local/bin/agent-voice-input cancel",
                    "command_valid": True,
                },
                "conflicts": [],
            }
            if (is_desktop and desktop == "gnome")
            else {"skipped": True, "reason": session_kind}
        )
    )
    return {
        "session_kind": session_kind,
        "desktop": desktop,
        "session_reason": session_kind,
        "wayland_display": "wayland-0" if session_kind == "wayland" else "",
        "x11_display": ":0" if session_kind == "x11" else "",
        "is_desktop": is_desktop,
        "delivery_mode": "wayland_clipboard_only" if session_kind == "wayland" else ("x11_auto_paste" if session_kind == "x11" else "non_desktop"),
        "tools": base_tools,
        "ui_lang": "en",
        "pulse_ok": pulse_ok,
        "pulse_error": "" if pulse_ok else "connection refused",
        "configured_source": "default",
        "default_source": default_source,
        "default_is_monitor": default_is_monitor,
        "selected_source": selected_source,
        "selected_reason": "default",
        "non_monitor_source_count": non_monitor_source_count,
        "audio_sources": [default_source] if default_source else [],
        "has_physical_mic": has_physical_mic,
        "hotkey_status": hk,
        "tmux_active": False,
        "tmux_clients": tmux_clients,
        "tmux_panes": tmux_panes,
        "notify_ok": notify_ok,
        "notify_skipped": not is_desktop,
        "notify_server": "('gnome-shell', 'GNOME', '42', '1.2')" if notify_ok else "",
        "notify_error": "" if notify_ok else "dbus session unreachable",
    }


class TestEntryFastPath(unittest.TestCase):
    def test_parse_fast_control_args_and_fallback_rejection(self) -> None:
        self.assertEqual(_entry._parse_fast_control_args(["cancel"]), ("cancel", {"cmd": "cancel"}))
        self.assertIsNone(_entry._parse_fast_control_args([]))
        self.assertIsNone(_entry._parse_fast_control_args(["status"]))
        self.assertIsNone(_entry._parse_fast_control_args(["cancel", "--seq", "1"]))
        self.assertIsNone(_entry._parse_fast_control_args(["cancel", "--json"]))
        self.assertIsNone(_entry._parse_fast_control_args(["toggle", "--json"]))
        self.assertIsNone(_entry._parse_fast_control_args(["toggle", "--config", "/tmp/c.toml"]))
        self.assertIsNone(_entry._parse_fast_control_args(["toggle", "--tmux-socket"]))
        self.assertIsNone(_entry._parse_fast_control_args(["toggle", "--tmux-pane"]))
        self.assertIsNone(_entry._parse_fast_control_args(["toggle", "--tmux-client-tty"]))
        self.assertIsNone(_entry._parse_fast_control_args(["toggle", "-h"]))

        self.assertEqual(
            _entry._parse_fast_control_args(
                [
                    "toggle",
                    "--desktop-hotkey",
                    "--tmux-socket=/tmp/t.sock",
                    "--tmux-pane=%9",
                    "--tmux-client-tty=/dev/pts/4",
                ]
            ),
            (
                "toggle",
                {
                    "cmd": "toggle",
                    "desktop_hotkey": True,
                    "tmux_socket": "/tmp/t.sock",
                    "tmux_pane": "%9",
                    "tmux_client_tty": "/dev/pts/4",
                },
            ),
        )

    def test_format_fast_control_line_matches_cli(self) -> None:
        cases = [
            ("toggle", {"ok": True, "state": "recording", "seq_id": 3}),
            ("toggle", {"ok": True, "state": "idle"}),
            ("toggle", {"ok": False, "ignored": "queue_full"}),
            ("toggle", {"ok": False, "ignored": "debounced"}),
            ("toggle", {"ok": False, "error": "mic busy"}),
            ("cancel", {"ok": True, "cancelled_ids": [1, 2], "state": "idle"}),
            ("cancel", {"ok": True, "reason": "nothing active", "state": "idle"}),
            ("cancel", {"ok": False, "ignored": "noop"}),
            ("cancel", {"ok": False, "error": "boom"}),
        ]
        for cmd, resp in cases:
            self.assertEqual(
                _entry._format_fast_control_line(cmd, resp),
                cli_mod._format_control_action_human(cmd, resp),
            )

    def test_fast_path_fallbacks_and_socket_errors(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-e-") as td:
            rt = Path(td)
            env = {"AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt)}
            # Missing socket -> None (fall back to cli.main)
            self.assertIsNone(_entry._try_fast_control_command(["toggle"], env=env))
            # Stale non-listening socket file -> None (fall back to cli.main)
            stale_sock = rt / "control.sock"
            stale_sock.write_text("", encoding="utf-8")
            self.assertIsNone(_entry._try_fast_control_command(["toggle"], env=env))
            stale_sock.unlink()

            # Malformed JSON reply after send -> rc=1 (never double-sends via cli.main)
            ready = threading.Event()

            def _serve_bad() -> None:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
                    srv.bind(str(stale_sock))
                    srv.listen(2)
                    srv.settimeout(3.0)
                    ready.set()
                    conn, _ = srv.accept()
                    with conn:
                        conn.recv(4096)
                        conn.sendall(b"not-json\n")

            th = threading.Thread(target=_serve_bad, daemon=True)
            th.start()
            self.assertTrue(ready.wait(timeout=2.0))
            err = io.StringIO()
            with mock.patch("sys.stderr", err):
                rc = _entry._try_fast_control_command(["cancel"], env=env)
            th.join(timeout=2.0)
            self.assertEqual(rc, 1)
            self.assertIn("malformed", err.getvalue())

    def test_bin_wrapper_points_to_entry_main(self) -> None:
        wrapper = (_REPO_ROOT / "bin" / "agent-voice-input").read_text(encoding="utf-8")
        self.assertIn("from agent_voice_input._entry import main", wrapper)


class TestLinuxCliSubcommands(unittest.TestCase):
    def test_toggle_cli_forwards_desktop_hotkey_and_tmux_args(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = {"HOME": td, "AGENT_VOICE_INPUT_RUNTIME_DIR": td}
            buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("agent_voice_input.control_ipc.send_control_command", return_value={"ok": True, "state": "recording", "seq_id": 11}) as m_send,
                mock.patch("sys.stdout", buf),
            ):
                rc = cli_mod.main(
                    [
                        "toggle",
                        "--desktop-hotkey",
                        "--tmux-socket",
                        "/tmp/tmux-1000/default",
                        "--tmux-pane",
                        "%3",
                        "--tmux-client-tty",
                        "/dev/pts/2",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(
                m_send.call_args.args[1],
                {
                    "cmd": "toggle",
                    "desktop_hotkey": True,
                    "tmux_socket": "/tmp/tmux-1000/default",
                    "tmux_pane": "%3",
                    "tmux_client_tty": "/dev/pts/2",
                },
            )
            self.assertEqual(json.loads(buf.getvalue())["seq_id"], 11)

    def test_hotkey_subcommand_gnome_kde_and_non_linux(self) -> None:
        # 1. GNOME setup / status / remove
        with tempfile.TemporaryDirectory() as td:
            wl_sock = Path(td) / "wayland-0"
            wl_sock.write_text("", encoding="utf-8")
            gnome_env = {
                "XDG_RUNTIME_DIR": td,
                "WAYLAND_DISPLAY": "wayland-0",
                "XDG_SESSION_TYPE": "wayland",
                "XDG_CURRENT_DESKTOP": "ubuntu:GNOME",
            }
            out_setup = io.StringIO()
            with (
                mock.patch.object(cli_mod.sys, "platform", "linux"),
                mock.patch.dict(os.environ, gnome_env, clear=True),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch(
                    "agent_voice_input.linux_hotkeys.setup_gnome_hotkeys",
                    return_value={
                        "ok": True,
                        "toggle_binding": "<Super><Shift>v",
                        "cancel_binding": "",
                        "toggle_command": "/usr/local/bin/agent-voice-input toggle --desktop-hotkey",
                        "cancel_command": "",
                        "paths": [],
                        "conflicts": [],
                        "error": "",
                    },
                ) as m_setup,
                mock.patch("sys.stdout", out_setup),
            ):
                rc = cli_mod.main(["hotkey", "setup", "--binding", "<Super><Shift>v", "--no-cancel", "--force"])
            self.assertEqual(rc, 0)
            m_setup.assert_called_once()
            self.assertEqual(m_setup.call_args.kwargs["binding"], "<Super><Shift>v")
            self.assertIsNone(m_setup.call_args.kwargs["cancel_binding"])
            self.assertTrue(m_setup.call_args.kwargs["force"])
            self.assertIn("disabled (--no-cancel)", out_setup.getvalue())

            # Conflict without --force -> rc=1
            err_conf = io.StringIO()
            with (
                mock.patch.object(cli_mod.sys, "platform", "linux"),
                mock.patch.dict(os.environ, gnome_env, clear=True),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch(
                    "agent_voice_input.linux_hotkeys.setup_gnome_hotkeys",
                    return_value={
                        "ok": False,
                        "error": "hotkey_conflict",
                        "conflicts": [{"slot": "toggle", "source": "wm.toggle", "binding": "<Super><Alt>v"}],
                        "paths": [],
                    },
                ),
                mock.patch("sys.stderr", err_conf),
            ):
                self.assertEqual(cli_mod.main(["hotkey", "setup"]), 1)
            self.assertIn("conflict", err_conf.getvalue().lower())

            # Status + remove
            out_st = io.StringIO()
            with (
                mock.patch.object(cli_mod.sys, "platform", "linux"),
                mock.patch.dict(os.environ, gnome_env, clear=True),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch(
                    "agent_voice_input.linux_hotkeys.get_gnome_hotkey_status",
                    return_value={
                        "ok": True,
                        "configured": True,
                        "toggle": {"registered": True, "binding": "<Super><Alt>v", "command": "/bin/avi", "command_valid": True},
                        "cancel": {"registered": True, "binding": "<Super><Alt>x", "command": "/bin/avi", "command_valid": True},
                        "conflicts": [],
                    },
                ),
                mock.patch("sys.stdout", out_st),
            ):
                self.assertEqual(cli_mod.main(["hotkey", "status"]), 0)
            self.assertIn("<Super><Alt>v", out_st.getvalue())

            out_rm = io.StringIO()
            with (
                mock.patch.object(cli_mod.sys, "platform", "linux"),
                mock.patch.dict(os.environ, gnome_env, clear=True),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch(
                    "agent_voice_input.linux_hotkeys.remove_gnome_hotkeys",
                    return_value={"ok": True, "removed_paths": ["/org/gnome/a/"], "remaining_paths": [], "error": ""},
                ),
                mock.patch("sys.stdout", out_rm),
            ):
                self.assertEqual(cli_mod.main(["hotkey", "remove"]), 0)
            self.assertIn("removed 1 GNOME custom shortcut", out_rm.getvalue())

            # 2. KDE Plasma prints System Settings instructions
            kde_env = {**gnome_env, "XDG_CURRENT_DESKTOP": "KDE"}
            out_kde = io.StringIO()
            with (
                mock.patch.object(cli_mod.sys, "platform", "linux"),
                mock.patch.dict(os.environ, kde_env, clear=True),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("sys.stdout", out_kde),
            ):
                self.assertEqual(cli_mod.main(["hotkey", "setup"]), 0)
            self.assertIn("KDE System Settings", out_kde.getvalue())
            self.assertIn("toggle --desktop-hotkey", out_kde.getvalue())

        # 3. macOS gives clear non-Linux message
        out_mac = io.StringIO()
        with (
            mock.patch.object(cli_mod.sys, "platform", "darwin"),
            mock.patch("sys.stdout", out_mac),
        ):
            self.assertEqual(cli_mod.main(["hotkey", "status"]), 0)
            self.assertEqual(cli_mod.main(["hotkey", "setup"]), 1)
        self.assertIn("native Linux desktop shortcuts", out_mac.getvalue())

    def test_restart_and_start_ssh_preflight_never_stops_running_daemon(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt_should_not_be_created"
            ssh_env = {
                "HOME": td,
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "SSH_CONNECTION": "10.0.0.1 55555 10.0.0.2 22",
            }
            err_rst = io.StringIO()
            with (
                mock.patch.object(cli_mod.sys, "platform", "linux"),
                mock.patch.dict(os.environ, ssh_env, clear=True),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch.object(cli_mod, "_cmd_stop") as m_stop,
                mock.patch("sys.stderr", err_rst),
            ):
                rc_rst = cli_mod.main(["restart"])
            self.assertEqual(rc_rst, 1)
            m_stop.assert_not_called()
            self.assertIn("SSH", err_rst.getvalue())
            self.assertFalse(rt.exists())

            err_st = io.StringIO()
            with (
                mock.patch.object(cli_mod.sys, "platform", "linux"),
                mock.patch.dict(os.environ, ssh_env, clear=True),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("sys.stderr", err_st),
            ):
                rc_st = cli_mod.main(["start"])
            self.assertEqual(rc_st, 1)
            self.assertIn("SSH", err_st.getvalue())
            self.assertFalse(rt.exists())

            # Already-running local daemon: `start` remains idempotent (read-only status report)
            rt_live = Path(td) / "rt_live"
            rt_live.mkdir(mode=0o700)
            out_alr = io.StringIO()
            with (
                mock.patch.object(cli_mod.sys, "platform", "linux"),
                mock.patch.dict(
                    os.environ,
                    {**ssh_env, "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_live)},
                    clear=True,
                ),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch(
                    "agent_voice_input.control_ipc.probe_daemon_status",
                    return_value={"ok": True, "pid": 4242, "state": "idle"},
                ),
                mock.patch("sys.stdout", out_alr),
            ):
                rc_alr = cli_mod.main(["start"])
            self.assertEqual(rc_alr, 0)
            self.assertIn("already running (pid=4242", out_alr.getvalue())

    def test_doctor_native_linux_wayland_x11_ssh_and_apt_oneliner(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base_env = {
                "HOME": td,
                "PATH": "/usr/bin",
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(Path(td) / "rt"),
                "DASHSCOPE_API_KEY": "sk-unit-dummy-0001",
            }
            # 1. Wayland missing wl-copy & pactl -> FAIL + single copyable apt install line
            probe_wl_miss = _make_linux_probe(
                session_kind="wayland",
                desktop="gnome",
                tools={"pactl": "", "wl_copy": "", "xclip": "", "gdbus": ""},
                pulse_ok=False,
                has_physical_mic=False,
                notify_ok=False,
                hotkey_status={"ok": True, "gsettings_available": True, "configured": False, "toggle": {}, "cancel": {}, "conflicts": []},
            )
            buf_wl = io.StringIO()
            with (
                mock.patch.object(cli_mod.sys, "platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.platform_linux.probe_linux_host", return_value=probe_wl_miss),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                mock.patch("sys.stdout", buf_wl),
            ):
                rc = cli_mod._cmd_doctor(Config(), base_env)
            self.assertEqual(rc, 1)
            out_wl = buf_wl.getvalue()
            self.assertIn("[platform]  OK Ubuntu/Linux (gnome / wayland", out_wl)
            self.assertIn("[audio]     FAIL pactl not found", out_wl)
            self.assertIn("[hotkey]    WARN GNOME custom shortcut not registered yet", out_wl)
            self.assertIn("[clipboard] FAIL wl-copy not found", out_wl)
            self.assertIn("[hud]       WARN", out_wl)
            self.assertIn("Fix: sudo apt install -y pulseaudio-utils wl-clipboard libglib2.0-bin", out_wl)

            # 2. X11 missing xprop & xdotool -> single X11 apt line; Next suggests hotkey setup + start
            probe_x11 = _make_linux_probe(
                session_kind="x11",
                desktop="gnome",
                tools={"xprop": "", "xdotool": ""},
                hotkey_status={"ok": True, "gsettings_available": True, "configured": False, "toggle": {}, "cancel": {}, "conflicts": []},
            )
            buf_x11 = io.StringIO()
            with (
                mock.patch.object(cli_mod.sys, "platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.platform_linux.probe_linux_host", return_value=probe_x11),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                mock.patch("sys.stdout", buf_x11),
            ):
                rc_x = cli_mod._cmd_doctor(Config(), base_env)
            self.assertEqual(rc_x, 0)
            out_x11 = buf_x11.getvalue()
            self.assertIn("Fix: sudo apt install -y x11-utils xdotool", out_x11)
            self.assertIn("Next: run 'agent-voice-input hotkey setup && agent-voice-input start'", out_x11)

            # 3. SSH session -> desktop items SKIP, rc=0, --json contains 'linux'
            probe_ssh = _make_linux_probe(
                session_kind="ssh",
                desktop="other",
                tools={"pactl": "", "wl_copy": "", "xclip": "", "gdbus": ""},
                pulse_ok=False,
                has_physical_mic=False,
                notify_ok=False,
            )
            buf_ssh = io.StringIO()
            with (
                mock.patch.object(cli_mod.sys, "platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.platform_linux.probe_linux_host", return_value=probe_ssh),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                mock.patch("sys.stdout", buf_ssh),
            ):
                rc_ssh = cli_mod._cmd_doctor(Config(), base_env, as_json=True)
            self.assertEqual(rc_ssh, 0)
            doc_json = json.loads(buf_ssh.getvalue())
            self.assertEqual(doc_json["linux"]["session_kind"], "ssh")
            joined = "\n".join(doc_json["lines"])
            self.assertIn("[platform]  SKIP native Linux (ssh", joined)
            self.assertIn("[hotkey]    SKIP (ssh", joined)
            self.assertIn("[clipboard] SKIP (ssh", joined)
            self.assertIn("[hud]       SKIP (ssh", joined)

    def test_init_gnome_setup_hotkey_and_idempotent_tmux_conf(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            home.mkdir()
            wl_dir = Path(td) / "xdg"
            wl_dir.mkdir()
            (wl_dir / "wayland-0").write_text("", encoding="utf-8")
            gnome_env = {
                "HOME": str(home),
                "PATH": "/usr/bin",
                "XDG_RUNTIME_DIR": str(wl_dir),
                "WAYLAND_DISPLAY": "wayland-0",
                "XDG_SESSION_TYPE": "wayland",
                "XDG_CURRENT_DESKTOP": "ubuntu:GNOME",
            }

            # 1. --no-setup-hotkey skips GNOME setup
            out_no = io.StringIO()
            with (
                mock.patch.object(cli_mod.sys, "platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.linux_hotkeys.setup_gnome_hotkeys") as m_hk,
                mock.patch("sys.stdout", out_no),
            ):
                rc = cli_mod._cmd_init(setup_hotkey=False, env=gnome_env, home_dir=home)
            self.assertEqual(rc, 0)
            m_hk.assert_not_called()

            # 2. --setup-hotkey registers GNOME shortcuts non-interactively and shows tmux snippet
            out_yes = io.StringIO()
            with (
                mock.patch.object(cli_mod.sys, "platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input._tmux.resolve_tmux_bin", return_value="/usr/bin/tmux"),
                mock.patch(
                    "agent_voice_input.linux_hotkeys.setup_gnome_hotkeys",
                    return_value={"ok": True, "toggle_binding": "<Super><Alt>v", "cancel_binding": "<Super><Alt>x"},
                ) as m_hk_yes,
                mock.patch("sys.stdout", out_yes),
            ):
                rc = cli_mod._cmd_init(setup_hotkey=True, env=gnome_env, home_dir=home)
            self.assertEqual(rc, 0)
            m_hk_yes.assert_called_once()
            self.assertIn("registered GNOME shortcuts", out_yes.getvalue())
            self.assertIn("--tmux-pane", out_yes.getvalue())
            self.assertIn("agent-voice-input integrate", out_yes.getvalue())

            # 3. Interactive init writes ~/.tmux.conf once; second run is idempotent (no duplicate line)
            answers = iter(["y", "y"])
            out_int = io.StringIO()
            with (
                mock.patch.object(cli_mod.sys, "platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input._tmux.resolve_tmux_bin", return_value="/usr/bin/tmux"),
                mock.patch(
                    "agent_voice_input.linux_hotkeys.setup_gnome_hotkeys",
                    return_value={"ok": True, "toggle_binding": "<Super><Alt>v", "cancel_binding": "<Super><Alt>x"},
                ),
                mock.patch("sys.stdout", out_int),
            ):
                self.assertEqual(
                    cli_mod._cmd_init(env=gnome_env, home_dir=home, input_fn=lambda _p: next(answers)),
                    0,
                )
            tmux_conf = home / ".tmux.conf"
            first_text = tmux_conf.read_text(encoding="utf-8")
            self.assertEqual(first_text.count(cli_mod._TMUX_SHORTCUT_MARKER), 1)
            self.assertIn("--tmux-socket", first_text)
            # Second idempotent call keeps file unchanged
            self.assertEqual(cli_mod._ensure_tmux_conf_hotkey(tmux_conf, gnome_env), "kept")
            self.assertEqual(tmux_conf.read_text(encoding="utf-8"), first_text)

    def test_key_test_native_linux_and_once_headless_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            headless_env = {"HOME": td, "AGENT_VOICE_INPUT_RUNTIME_DIR": td}
            out_kt = io.StringIO()
            with (
                mock.patch.object(cli_mod.sys, "platform", "linux"),
                mock.patch.dict(os.environ, headless_env, clear=True),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.platform_wsl.run_key_test") as m_wsl_kt,
                mock.patch("sys.stdout", out_kt),
            ):
                rc = cli_mod.main(["key-test", "--json"])
            self.assertEqual(rc, 0)
            m_wsl_kt.assert_not_called()
            kt_data = json.loads(out_kt.getvalue())
            self.assertEqual(kt_data["platform"], "linux")
            self.assertIn("agent-voice-input hotkey status", kt_data["next"])

            # once --file without --dry-run on headless Linux fails before create_platform / cloud API
            wav = Path(td) / "sample.wav"
            wav.write_bytes(b"RIFF")
            err_once = io.StringIO()
            with (
                mock.patch.object(cli_mod.sys, "platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.daemon.create_platform") as m_plat,
                mock.patch("sys.stderr", err_once),
            ):
                rc_once = cli_mod._run_wav_or_live(
                    wav_file=wav,
                    audio_source="file",
                    duration=1.0,
                    dry_run=False,
                    title=None,
                    cfg=Config(),
                    env=headless_env,
                )
            self.assertEqual(rc_once, 1)
            m_plat.assert_not_called()
            self.assertIn("--dry-run", err_once.getvalue())

    def test_install_sh_posix_syntax_and_linux_wayland_x11_apt_hint(self) -> None:
        script = _REPO_ROOT / "install.sh"
        chk = subprocess.run(["sh", "-n", str(script)], capture_output=True, text=True)
        self.assertEqual(chk.returncode, 0, chk.stderr)
        src = script.read_text(encoding="utf-8")
        self.assertNotIn("not supported yet", src)

        # Simulate native Linux Wayland & X11 in isolated PATH with fake uname/apt-get/uv
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            (fake_bin / "uname").write_text("#!/bin/sh\necho Linux\n", encoding="utf-8")
            (fake_bin / "apt-get").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (fake_bin / "uv").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            for name in ("uname", "apt-get", "uv"):
                (fake_bin / name).chmod(0o755)
            # Symlink minimal POSIX helpers needed by install.sh
            for helper in ("grep", "printf", "sed", "mktemp", "rm", "dirname"):
                real = subprocess.run(["which", helper], capture_output=True, text=True).stdout.strip()
                if real and not (fake_bin / helper).exists():
                    os.symlink(real, fake_bin / helper)

            wl_env = {
                "HOME": str(root / "h"),
                "PATH": str(fake_bin),
                "WAYLAND_DISPLAY": "wayland-0",
                "XDG_SESSION_TYPE": "wayland",
            }
            p_wl = subprocess.run(["/bin/sh", str(script), "--dry-run"], env=wl_env, capture_output=True, text=True)
            self.assertEqual(p_wl.returncode, 0, p_wl.stderr)
            self.assertIn("sudo apt install -y ffmpeg pulseaudio-utils wl-clipboard libglib2.0-bin", p_wl.stdout)
            self.assertIn("hotkey setup", p_wl.stdout)

            x11_env = {
                "HOME": str(root / "h"),
                "PATH": str(fake_bin),
                "DISPLAY": ":0",
                "XDG_SESSION_TYPE": "x11",
            }
            p_x11 = subprocess.run(["/bin/sh", str(script), "--dry-run"], env=x11_env, capture_output=True, text=True)
            self.assertEqual(p_x11.returncode, 0, p_x11.stderr)
            self.assertIn("sudo apt install -y ffmpeg pulseaudio-utils x11-utils xclip xdotool libglib2.0-bin", p_x11.stdout)

            # When all Wayland tools exist -> prints ready instead of sudo apt install
            for tool in ("ffmpeg", "pactl", "wl-copy", "gdbus", "gsettings", "tmux"):
                tp = fake_bin / tool
                tp.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                tp.chmod(0o755)
            p_ready = subprocess.run(["/bin/sh", str(script), "--dry-run"], env=wl_env, capture_output=True, text=True)
            self.assertEqual(p_ready.returncode, 0, p_ready.stderr)
            self.assertIn("Host dependencies (wayland): ready", p_ready.stdout)
            self.assertNotIn("sudo apt install -y", p_ready.stdout)


if __name__ == "__main__":
    unittest.main()
